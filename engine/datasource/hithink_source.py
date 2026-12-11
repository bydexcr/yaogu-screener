# -*- coding: utf-8 -*-
"""
hithink_source.py —— 主数据源：同花顺
  - 历史日线：本地 DuckDB（hithink-finance CLI db export，一次拉取全市场窗口）
  - 实时快照：同花顺远端 market snapshot / auction-snapshot
  - 股票名称：同花顺远端 symbol list（缓存到本地文件）
任何一步失败抛 SourceError，由上层切换到 东财/腾讯/网易 降级源。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .base import DailyBarRow, Quote, SourceError, SymbolInfo

# 可重试的上游错误码
#   FUYAO_5003：快照超过硬过期（PT30S）——上游快照缓存过期，等一下就能拿到新的，
#               必须用「秒级短退避」快速重试；用长退避会白等十几秒，早盘尤其难受。
#   FUYAO_429 / FUYAO_4001：限流/配额，需要长退避。
# 本地库被别的进程占用（DuckDB 是单写锁）——CLI 会报 CLI_INTERNAL_ERROR + "Cannot open file"。
# 这类错误等对方释放就好，按短退避重试；仍失败时给出人话提示。
_LOCK_HINTS = ("Cannot open file", "另一个程序正在使用", "Conflicting lock",
               "could not set lock", "database is locked", "being used by another process")


def _is_db_lock_error(msg: str) -> bool:
    m = (msg or "").lower()
    return any(h.lower() in m for h in _LOCK_HINTS)


_RETRY_CODES = {"FUYAO_429", "FUYAO_4001", "FUYAO_5003", "CLI_NO_OUTPUT", "DB_LOCKED"}
_FAST_RETRY_CODES = {"FUYAO_5003", "DB_LOCKED"}   # 短退避
_SLOW_BACKOFF = (8, 13, 21)                 # 限流：越等越久
_FAST_BACKOFF = (1.5, 3, 5)                 # 快照过期 / 库被占用：秒级重试

_cli_prefix: Optional[List[str]] = None


def _resolve_cli_prefix() -> List[str]:
    """定位 hithink-finance 可执行入口（Windows 下 npm 只有 .cmd shim，
    Python 无法直接 CreateProcess，需经 node 运行其真实 JS 入口）。"""
    global _cli_prefix
    if _cli_prefix:
        return _cli_prefix
    exe = shutil.which("hithink-finance")
    if not exe:
        raise SourceError("未找到 hithink-finance 命令，请先 npm i -g @hithink-tech/hithink-finance-cli 并加入 PATH")
    if os.name != "nt" or not exe.lower().endswith((".cmd", ".bat")):
        _cli_prefix = [exe]
        return _cli_prefix
    # Windows .cmd shim：解析到 npm 全局包的真实 bin
    try:
        npm_dir = Path(exe).resolve().parent
        pkg_dir = npm_dir / "node_modules" / "@hithink-tech" / "hithink-finance-cli"
        pkg_json = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8"))
        bin_cfg = pkg_json.get("bin") or {}
        entry = bin_cfg if isinstance(bin_cfg, str) else bin_cfg.get("hithink-finance")
        node = shutil.which("node")
        if not node or not entry:
            raise SourceError("定位 hithink-finance bin 失败")
        _cli_prefix = [node, str(pkg_dir / entry)]
        return _cli_prefix
    except SourceError:
        raise
    except Exception as e:
        raise SourceError(f"解析 hithink-finance 入口失败: {e}")


def _cli(args: Sequence[str], timeout: int = 90) -> dict:
    """运行 hithink-finance CLI，返回解析后的 JSON 信封。失败抛 SourceError。"""
    try:
        proc = subprocess.run(
            [*_resolve_cli_prefix(), *args, "--format", "json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        raise SourceError("未找到 hithink-finance 命令，请先安装并加入 PATH")
    except subprocess.TimeoutExpired:
        raise SourceError(f"hithink-finance 命令超时: {' '.join(args[:6])} ...")

    out = (proc.stdout or "").strip()
    if not out:
        # CLI 有时把错误信封打到 stderr、stdout 为空。这里尽量把真实错误码捞出来，
        # 否则一律记成 CLI_NO_OUTPUT，就没法按「快照过期」做短退避重试。
        tail = (proc.stderr or "").strip()[-800:]
        real_code, real_msg = "CLI_NO_OUTPUT", ""
        brace = tail.find("{")
        if brace >= 0:
            try:
                env = json.loads(tail[brace:])
                err = env.get("error") or {}
                real_code = err.get("code") or real_code
                real_msg = err.get("message") or ""
            except Exception:
                pass
        if real_code != "CLI_NO_OUTPUT":
            if real_code == "CLI_INTERNAL_ERROR" and _is_db_lock_error(real_msg or tail):
                raise SourceError(
                    "本地日线库被占用（可能正在同步数据或另有引擎实例在跑）：%s"
                    % (real_msg or tail)[:160], code="DB_LOCKED")
            raise SourceError("同花顺接口失败 %s: %s" % (real_code, real_msg or tail[:200]),
                              code=real_code)
        raise SourceError(f"hithink-finance 无输出(CLI 异常){'：' + tail if tail else ''}",
                          code="CLI_NO_OUTPUT")
    try:
        env = json.loads(out)
    except json.JSONDecodeError:
        raise SourceError("hithink-finance 输出非 JSON")
    if not env.get("ok"):
        code = (env.get("error") or {}).get("code", "UNKNOWN")
        msg = (env.get("error") or {}).get("message", out)
        if code == "CLI_INTERNAL_ERROR" and _is_db_lock_error(msg):
            # 本地库被占用：不当作接口故障，改用可重试的 DB_LOCKED
            raise SourceError(
                "本地日线库被占用（可能正在同步数据或另有引擎实例在跑）：%s" % msg[:160],
                code="DB_LOCKED")
        raise SourceError(f"同花顺接口失败 {code}: {msg}", code=code)
    return env


class HithinkSource:
    name = "hithink"

    def __init__(self, db_path: Optional[str] = None, cache_dir: str = "output",
                 cli_timeout: int = 180, max_retry: int = 3):
        self.db_path = db_path
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cli_timeout = cli_timeout
        self.max_retry = max_retry

    # ------------------------------------------------------------------ 工具
    def _run(self, args: Sequence[str], timeout: Optional[int] = None) -> dict:
        last_err: Optional[Exception] = None
        for attempt in range(self.max_retry):
            try:
                return _cli(args, timeout=timeout or self.cli_timeout)
            except SourceError as e:
                last_err = e
                if e.code not in _RETRY_CODES or attempt == self.max_retry - 1:
                    raise
                table = _FAST_BACKOFF if e.code in _FAST_RETRY_CODES else _SLOW_BACKOFF
                time.sleep(table[min(attempt, len(table) - 1)])
                if e.code in _FAST_RETRY_CODES:
                    print("[行情] 快照过期(%s)，%.1fs 后重试 (%d/%d)"
                          % (e.code, table[min(attempt, len(table) - 1)], attempt + 1, self.max_retry),
                          flush=True)
        raise last_err  # pragma: no cover

    def _db_args(self) -> List[str]:
        return ["--db", str(self.db_path)] if self.db_path else []

    # ------------------------------------------------------------------ 名称表
    def fetch_symbols(self, exchanges: Sequence[str] = ("SH", "SZ")) -> Dict[str, SymbolInfo]:
        """同花顺远端股票目录（含名称），缓存一天。返回 {thscode: SymbolInfo}。"""
        today = date.today().isoformat()
        cache = self.cache_dir / f"symbols_{today}.json"
        if cache.exists():
            return self._load_symbols_file(cache)
        cache_tmp = self.cache_dir / f"symbols_{today}.tmp.json"
        args = ["symbol", "list", "--exchange", ",".join(exchanges),
                "--limit", "10000", "--offset", "0", "--output", str(cache_tmp)]
        self._run(args)
        if not cache_tmp.exists():
            raise SourceError("symbol list 结果未落盘")
        cache_tmp.replace(cache)
        return self._load_symbols_file(cache)

    @staticmethod
    def _load_symbols_file(path: Path) -> Dict[str, SymbolInfo]:
        with open(path, "r", encoding="utf-8") as f:
            env = json.load(f)
        items = env.get("data", {}).get("item", []) if isinstance(env.get("data"), dict) else env.get("data", [])
        out: Dict[str, SymbolInfo] = {}
        for it in items or []:
            code = it.get("thscode")
            if not code:
                continue
            out[code] = SymbolInfo(thscode=code, ticker=it.get("ticker") or "",
                                   name=it.get("name") or "", exchange=it.get("exchange") or "")
        return out

    # ------------------------------------------------------------------ 本地日线
    def local_distinct_dates(self, until: Optional[str] = None) -> List[str]:
        """本地库中全部交易日（升序）。until 形如 'YYYY-MM-DD'。"""
        sql = "SELECT DISTINCT date FROM v_daily"
        if until:
            sql += f" WHERE date <= DATE '{until}'"
        sql += " ORDER BY date"
        env = self._run(self._db_args() + ["db", "query", "--sql", sql])
        rows = env.get("data") or []
        return [r["date"] for r in rows]

    def local_bar_rows(self, start: str, end: str) -> Dict[str, List[DailyBarRow]]:
        """一次导出全市场 [start, end] 日线(不复权)，返回 {thscode: [升序 DailyBarRow]}。
        volume 单位：股；amount 单位：元。"""
        key = f"bars_{start}_{end}"
        csv_file = self.cache_dir / f"{key}.csv"
        sql = (
            "SELECT thscode, CAST(date AS VARCHAR) AS date, open, high, low, close, volume, amount "
            "FROM v_daily "
            f"WHERE date BETWEEN DATE '{start}' AND DATE '{end}' "
            "ORDER BY thscode, date"
        )
        env = self._run(self._db_args() + ["db", "export", "--sql", sql,
                                            "--output", str(csv_file), "--file-format", "csv"])
        if not csv_file.exists():
            raise SourceError("本地日线导出未生成文件")
        return self._parse_bars_csv(csv_file)

    @staticmethod
    def _parse_bars_csv(path: Path) -> Dict[str, List[DailyBarRow]]:
        import csv
        out: Dict[str, List[DailyBarRow]] = {}
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                code = (row.get("thscode") or "").strip()
                try:
                    bar = DailyBarRow(
                        date=(row.get("date") or "").strip(),
                        open=float(row["open"]), high=float(row["high"]),
                        low=float(row["low"]), close=float(row["close"]),
                        volume=float(row["volume"]), amount=float(row["amount"]),
                    )
                except (TypeError, ValueError, KeyError):
                    continue
                out.setdefault(code, []).append(bar)
        return out

    # ------------------------------------------------------------------ 交易日历
    def trading_calendar(self) -> List[str]:
        """同花顺远端一年交易日历(升序)，缓存一天。"""
        today = date.today().isoformat()
        cache = self.cache_dir / f"calendar_{today}.json"
        if cache.exists():
            return self._read_calendar(cache)
        cache_tmp = self.cache_dir / f"calendar_{today}.tmp.json"
        self._run(["market", "calendar", "--output", str(cache_tmp)])
        if not cache_tmp.exists():
            raise SourceError("交易日历未落盘")
        cache_tmp.replace(cache)
        return self._read_calendar(cache)

    @staticmethod
    def _read_calendar(path: Path) -> List[str]:
        with open(path, "r", encoding="utf-8") as f:
            env = json.load(f)
        data = env.get("data")
        items = data.get("item", []) if isinstance(data, dict) else data
        dates = []
        for it in items or []:
            val = ""
            if isinstance(it, str):
                val = it
            elif isinstance(it, dict):
                for k in ("date", "trade_date", "day"):
                    if it.get(k):
                        val = str(it[k])
                        break
            if not val:
                continue
            # 兼容 '20260909' / '2026-09-09' / 带时间的字符串
            if len(val) >= 8 and val[:4].isdigit() and val[4:8].isdigit() and val[4] != "-":
                val = f"{val[:4]}-{val[4:6]}-{val[6:8]}"
            val = val[:10]
            if val not in dates:
                dates.append(val)
        return sorted(dates)

    # ------------------------------------------------------------------ 涨停池/情绪
    @staticmethod
    def _asia_midnight_ms(date_str: str) -> int:
        """'2026-09-08' -> 当日 00:00 Asia/Shanghai 的 epoch 毫秒（涨停池 --date-ms 参数）。"""
        import datetime as _dt
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo("Asia/Shanghai")
        except Exception:
            tz = _dt.timezone(_dt.timedelta(hours=8))
        d = _dt.datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=tz)
        return int(d.timestamp() * 1000)

    def limit_up_pool_map(self, date_dstr: Optional[str] = None,
                          want_codes: Optional[set] = None,
                          page_size: int = 200, max_pages: int = 10) -> Dict[str, dict]:
        """某交易日的涨停池明细，用于 T-1 涨停质量标签。
        返回 {thscode: {continue_day_cnt, continue_day_text, limit_up_time,
                        seal_money, max_seal_money, limit_up_reason}}。
        date_dstr=None 表示今日；want_codes 提供时命中即提前停止翻页。"""
        base = ["special", "limit-up-pool"]
        if date_dstr:
            base += ["--date-ms", str(self._asia_midnight_ms(date_dstr))]
        out: Dict[str, dict] = {}
        want = set(want_codes or [])
        for page in range(1, max_pages + 1):
            env = self._run(base + ["--page", str(page), "--size", str(page_size)])
            data = env.get("data") or {}
            items = data.get("item") or []
            if not items:
                break
            for it in items:
                code = it.get("thscode")
                if not code:
                    continue
                out[code] = {
                    "continue_day_cnt": it.get("continue_day_cnt"),
                    "continue_day_text": it.get("continue_day_text") or "",
                    "limit_up_time": it.get("limit_up_time") or "",
                    "limit_up_reason": it.get("limit_up_reason") or "",
                    "seal_money": it.get("seal_money"),
                    "max_seal_money": it.get("max_seal_money"),
                }
            if want and want.issubset(out.keys()):
                break
        return out

    def limit_break_pool_map(self, date_dstr: Optional[str] = None,
                             page_size: int = 200, max_pages: int = 10) -> Dict[str, dict]:
        """某交易日的炸板池（曾涨停但被砸）。返回 {thscode: {...}}。

        字段来自 CLI 契约：first_seal_time / last_seal_time / open_times /
        price_change_ratio_pct / turnover / turnover_ratio_pct。
        """
        base = ["special", "limit-break-pool"]
        if date_dstr:
            base += ["--date-ms", str(self._asia_midnight_ms(date_dstr))]
        out: Dict[str, dict] = {}
        for page in range(1, max_pages + 1):
            env = self._run(base + ["--page", str(page), "--size", str(page_size)])
            data = env.get("data") or {}
            items = data.get("item") or []
            if not items:
                break
            for it in items:
                code = it.get("thscode")
                if not code:
                    continue
                out[code] = {
                    "name": it.get("name") or "",
                    "t1_pct": it.get("price_change_ratio_pct"),
                    "first_time": it.get("first_seal_time") or "",
                    "break_time": it.get("last_seal_time") or "",
                    "open_times": it.get("open_times"),
                    "turnover": it.get("turnover"),
                    "turnover_ratio_pct": it.get("turnover_ratio_pct"),
                }
            if len(out) >= int((data.get("pagination") or {}).get("total") or 0) > 0:
                break
        return out

    def today_sentiment(self) -> dict:
        """今日市场情绪：涨停/炸板/跌停家数 + 炸板率（size=1 只取 pagination.total）。"""

        def _total(cmd: str) -> int:
            try:
                env = self._run(["special", cmd, "--page", "1", "--size", "1"])
                data = env.get("data") or {}
                return int((data.get("pagination") or {}).get("total", -1))
            except SourceError:
                return -1

        lu = _total("limit-up-pool")
        bk = _total("limit-break-pool")
        ld = _total("limit-down-pool")
        denom = (lu + bk) if (lu >= 0 and bk >= 0) else 0
        ratio = round(bk / denom * 100.0, 1) if denom > 0 else None
        return {"limit_up": lu, "break": bk, "limit_down": ld,
                "break_ratio_pct": ratio, "ts": int(time.time())}

    # ------------------------------------------------------------------ 实时快照
    def snapshots(self, thscodes: Sequence[str]) -> Dict[str, Quote]:
        """同花顺远端快照（100只/批，429自动退避重试）。"""
        if not thscodes:
            return {}
        codes = list(thscodes)
        out: Dict[str, Quote] = {}
        for i in range(0, len(codes), 100):
            chunk = codes[i:i + 100]
            env = self._run(["market", "snapshot", "--thscodes", ",".join(chunk)])
            data = env.get("data")
            items = data.get("item", []) if isinstance(data, dict) else []
            for it in items or []:
                code = it.get("thscode")
                if not code:
                    continue
                out[code] = Quote(
                    thscode=code,
                    name="",
                    open_price=_num(it.get("open_price")),
                    prev_close=_num(it.get("prev_price")),
                    last_price=_num(it.get("last_price")),
                    change_pct=_num(it.get("price_change_ratio_pct")),
                    high=_num(it.get("high_price")),
                    low=_num(it.get("low_price")),
                    amount=_num(it.get("turnover")),
                    ts=data.get("timestamp") if isinstance(data, dict) else None,
                    source=self.name,
                )
        return out

    def auction_quotes(self, thscodes: Sequence[str], stage: str = "live") -> Dict[str, Quote]:
        """集合竞价快照（同花顺 today-only），用作盘前开盘参考。失败仅告警不致命。"""
        if not thscodes:
            return {}
        codes = list(thscodes)
        out: Dict[str, Quote] = {}
        try:
            for i in range(0, len(codes), 100):
                env = self._run(["market", "auction-snapshot", "--thscodes", ",".join(codes[i:i + 100]),
                                 "--stage", stage])
                data = env.get("data")
                items = data.get("item", []) if isinstance(data, dict) else []
                for it in items or []:
                    code = it.get("thscode")
                    if not code:
                        continue
                    out[code] = Quote(thscode=code, open_price=_num(it.get("auction_price") or it.get("price")),
                                      prev_close=_num(it.get("prev_close")),
                                      change_pct=_num(it.get("price_change_ratio_pct")),
                                      source=self.name + ":auction")
        except SourceError:
            return {}
        return out


def _num(v) -> Optional[float]:
    if v is None or v == "" or v == "-":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
