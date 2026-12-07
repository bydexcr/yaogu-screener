# -*- coding: utf-8 -*-
"""
sector_flow.py —— 板块资金矩阵（妖股低吸雷达 v1.4 扩展）

三类真实证据交叉验证，定位「资金悄悄铺垫」与「资金流出」板块，并穿透到成分股：

  ① 龙虎榜（真实成交）：近 N 个交易日榜单按概念聚合净买入 / 机构净额
  ② 板块指数（量价）：概念+行业指数快照 + 近 55 交易日日线 → 量比、5/10/20 日涨跌
  ③ 情绪结构：涨停/跌停/炸板家数、连板天梯、涨停原因题材

重要口径（勿混淆）：
  - 同花顺 API **没有**官方“主力/大单资金流向”指标；本模块用上述代理指标推导。
  - 龙虎榜仅覆盖每日上榜个股（约 55~70 只，偏异动/题材股），不代表全市场资金。
  - 概念聚合时同一只股票会计入其所有概念 → 概念间金额**不可加总**，仅用于横向排序。
  - 板块量价来自指数接口（推导），非官方资金流。

输出：
  output/sector_flow_<T>.json     完整结果快照（供复核 diff）
  output/sector_flow_<T>.csv      板块矩阵（Excel 可看）
  output/sector_flow.html         自包含看板（双击即看）
  output/recheck_sector_flow_<prev>_<T>.md / .html   节后（或任意两日）复核报告

用法：
  python -X utf8 sector_flow.py --once                 # 跑一轮并落盘
  python -X utf8 sector_flow.py --once --top-n 40      # 缩小量价扫描范围（快速试跑）
  python -X utf8 sector_flow.py --as-of 2026-09-30     # 指定 T 日（复盘/回放）
  python -X utf8 sector_flow.py --recheck --prev 2026-09-30   # 与指定日快照对比复核
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from datasource.base import SourceError                      # noqa: E402
from datasource.hithink_source import HithinkSource, _cli     # noqa: E402

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Shanghai")
except Exception:                                             # pragma: no cover
    TZ = None

CACHE = "sf_cache"          # 板块资金专用缓存目录（放 output 下）
CONCEPT_TAG = "cn_concept"
INDUSTRY_TAG = "industry"

DEFAULT_CFG = {
    "enabled": True,
    "scan_top_n": 150,            # 量价扫描：按成交额取前 N 个板块（需 N 次 index history 调用）
    "dragon_tiger_days": 6,
    "light_refresh_seconds": 300,
    "history_days": 55,           # 日线窗口（自然日）
    "penetrate_top_n": 6,         # 穿透前 N 个「潜伏」板块
    "penetrate_stocks": 12,       # 每个板块展示前 N 只
    "pools_page_size": 200,
    "exclude_st": True,           # 穿透个股时剔除 ST（与主策略口径一致）
    "thresholds": {
        "ambush_min_vol_ratio": 1.08,
        "ambush_ret5_min": -3.0, "ambush_ret5_max": 9.0, "ambush_ret20_max": 22.0,
        "outflow_ret5_max": -2.5, "outflow_vol_ratio_min": 1.0, "outflow_runup_ret20": 25.0,
        "outflow_drop_ret5": -6.0, "outflow_drop_runup_ret20": 8.0,
        "strong_ret5_min": 5.0, "strong_vol_ratio_min": 1.1,
        "weak_ret5_max": -6.0,
    },
}


# ------------------------------------------------------------------ 小工具
def now_str() -> str:
    return (dt.datetime.now(TZ) if TZ else dt.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return (dt.datetime.now(TZ).date() if TZ else dt.date.today()).isoformat()


def asia_midnight_ms(date_str: str) -> int:
    """'YYYY-MM-DD' -> 当日 00:00 (Asia/Shanghai) 毫秒戳。"""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Shanghai")
    except Exception:                                          # pragma: no cover
        tz = dt.timezone(dt.timedelta(hours=8))
    d = dt.datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=tz)
    return int(d.timestamp() * 1000)


def _f(v) -> Optional[float]:
    if v is None or v == "" or v == "-":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _items(env: dict) -> list:
    data = env.get("data")
    if isinstance(data, dict):
        return data.get("item") or []
    return data or []


def _stock_items(env: dict) -> list:
    """龙虎榜等接口的个股明细在 data.stock_items（而非 data.item）。"""
    data = env.get("data")
    if isinstance(data, dict):
        return data.get("stock_items") or data.get("item") or []
    return data or []


def _yi(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(v / 1e8, 2)


# 资金共振四象限：龙虎榜真实资金（X 轴）× 板块量价（Y 轴）
RESONANCE_LABELS = {
    "q1": ("🟥 共振流入", "龙虎榜净买入 + 板块上涨：真实资金与价格同向"),
    "q2": ("⏳ 资金先行", "龙虎榜净买入 + 板块未涨：钱先进、价未动，潜伏首选"),
    "q3": ("⚠ 上涨派发", "板块上涨但龙虎榜净卖出：借涨出货，追高风险"),
    "q4": ("🟩 资金撤离", "龙虎榜净卖出 + 板块下跌：量价与资金同向走弱"),
}


def build_resonance(metrics: Sequence[dict], concept_flow: dict) -> dict:
    """把「龙虎榜真实资金」与「板块量价」交叉成四象限（仅覆盖有龙虎榜数据的板块）。"""
    inflow = {r["concept"]: r for r in (concept_flow.get("inflow") or [])}
    outflow = {r["concept"]: r for r in (concept_flow.get("outflow") or [])}
    q: Dict[str, List[dict]] = {"q1": [], "q2": [], "q3": [], "q4": []}
    uncovered = 0
    for m in metrics or []:
        hit = inflow.get(m.get("name")) or outflow.get(m.get("name"))
        if not hit:
            uncovered += 1
            continue
        net = hit.get("net") or 0.0
        org = hit.get("org") or 0.0
        ret5 = m.get("ret5") or 0.0
        row = {
            "name": m.get("name"), "kind": m.get("kind"), "thscode": m.get("thscode"),
            "net_yi": _yi(net), "org_yi": _yi(org), "lhb_stocks": hit.get("stocks"),
            "lhb_days": hit.get("days"), "names": (hit.get("names") or [])[:4],
            "ret5": ret5, "ret10": m.get("ret10"), "ret20": m.get("ret20"),
            "vol_ratio": m.get("vol_ratio"), "turnover5_yi": m.get("turnover5_yi"),
        }
        if net > 0 and ret5 > 0:
            q["q1"].append(row)
        elif net > 0:
            q["q2"].append(row)
        elif ret5 > 0:
            q["q3"].append(row)
        else:
            q["q4"].append(row)
    q["q1"].sort(key=lambda r: -(r["net_yi"] or 0))
    q["q2"].sort(key=lambda r: -(r["net_yi"] or 0))
    q["q3"].sort(key=lambda r: -(r["ret5"] or 0))
    q["q4"].sort(key=lambda r: (r["ret5"] or 0))
    for k in ("q1", "q2", "q3", "q4"):
        q[k] = q[k][:20]
    return {"q1": q["q1"], "q2": q["q2"], "q3": q["q3"], "q4": q["q4"],
            "uncovered": uncovered, "labels": {k: list(v) for k, v in RESONANCE_LABELS.items()}}


# ------------------------------------------------------------------ 引擎
class SectorFlowEngine:
    """板块资金矩阵引擎（全部数据来自同花顺 CLI；本地库仅用于成分股穿透）。"""

    def __init__(self, cfg: dict, hs: Optional[HithinkSource] = None,
                 cache_dir: Optional[Path] = None):
        self.cfg = {**DEFAULT_CFG, **(cfg or {})}
        self.th = {**DEFAULT_CFG["thresholds"], **((cfg or {}).get("thresholds") or {})}
        self.cache_dir = Path(cache_dir) if cache_dir else (BASE / "output")
        self.sf_dir = self.cache_dir / CACHE
        self.sf_dir.mkdir(parents=True, exist_ok=True)
        self.hs = hs or HithinkSource(db_path=str(BASE / "data" / "market.duckdb"),
                                      cache_dir=str(self.cache_dir))
        self.state: dict = {"enabled": True, "status": "未运行", "trade_date": "", "errors": []}
        self._catalog: Optional[List[dict]] = None
        self._stock_names: Dict[str, str] = {}

    # -------------------------------------------------------- 基础
    def anchor_trading_day(self, as_of: Optional[str] = None) -> str:
        """最新完整交易日。as_of 指定时直接采用；
        盘中（交易日 <15:05）默认回退到上一交易日，因为当日 K 线未完成且龙虎榜尚未发布。"""
        if as_of:
            return as_of
        try:
            cal = self.hs.trading_calendar()
        except SourceError:
            cal = []
        now = (dt.datetime.now(TZ) if TZ else dt.datetime.now())
        today = now.strftime("%Y-%m-%d")
        past = [d for d in cal if d <= today]
        if not past:
            return today
        if past[-1] == today and bool(self.cfg.get("intraday_use_prev_day", True)) \
                and (now.hour * 60 + now.minute) < 15 * 60 + 5 and len(past) >= 2:
            return past[-2]
        return past[-1]

    def recent_trading_days(self, anchor: str, n: int) -> List[str]:
        try:
            cal = self.hs.trading_calendar()
        except SourceError:
            cal = []
        past = [d for d in cal if d <= anchor]
        if not past:
            return [anchor]
        return past[-n:]

    def stock_names(self) -> Dict[str, str]:
        if self._stock_names:
            return self._stock_names
        try:
            syms = self.hs.fetch_symbols(exchanges=("SH", "SZ"))
            self._stock_names = {k: v.name for k, v in syms.items()}
        except SourceError:
            self._stock_names = {}
        return self._stock_names

    # -------------------------------------------------------- 缓存读写
    def _cache_json(self, name: str, force: bool = False):
        p = self.sf_dir / name
        if p.exists() and not force:
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    def _write_cache(self, name: str, obj) -> None:
        try:
            (self.sf_dir / name).write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _cli_output(self, args: Sequence[str], name: str, force: bool = False) -> Optional[dict]:
        """调用 CLI 并通过 --output 落盘缓存（大结果走文件，避免 stdout 爆量）。"""
        if not force:
            cached = self._cache_json(name)
            if cached is not None:
                return cached
        tmp = self.sf_dir / f"{name}.tmp"
        try:
            self.hs._run([*args, "--output", str(tmp)])
        except SourceError:
            return None
        if not tmp.exists():
            return None
        try:
            env = json.loads(tmp.read_text(encoding="utf-8"))
        except Exception:
            return None
        try:
            tmp.replace(self.sf_dir / name)
        except Exception:
            pass
        return env

    # -------------------------------------------------------- 板块目录
    def sector_catalog(self, force: bool = False) -> List[dict]:
        if self._catalog is not None and not force:
            return self._catalog
        out: List[dict] = []
        for tag, kind in ((CONCEPT_TAG, "概念"), (INDUSTRY_TAG, "行业")):
            env = self._cli_output(["index", "catalog", "--tag", tag],
                                   f"catalog_{tag}.json", force=force)
            for it in _items(env or {}):
                code, name = it.get("thscode"), it.get("name")
                if code and name:
                    out.append({"thscode": code, "name": name, "kind": kind})
        self._catalog = out
        return out

    # -------------------------------------------------------- 龙虎榜聚合
    def concept_flow(self, days: Sequence[str]) -> dict:
        agg: Dict[str, dict] = {}
        day_sum = []
        for d in days:
            try:
                env = self.hs._run(["special", "dragon-tiger", "--board-type", "all", "--date", d])
            except SourceError as e:
                day_sum.append({"date": d, "error": str(e)[:120]})
                continue
            data = env.get("data") or {}
            items = data.get("stock_items") or []
            net_sum = 0.0
            org_sum = 0.0
            for it in items:
                net = _f(it.get("net_value")) or 0.0
                org = _f(it.get("org_net_value")) or 0.0
                net_sum += net
                org_sum += org
                for c in (it.get("concept_list") or []):
                    cname = c.get("name") if isinstance(c, dict) else str(c)
                    if not cname:
                        continue
                    a = agg.setdefault(cname, {"concept": cname, "net": 0.0, "org": 0.0,
                                               "stocks": set(), "days": set(), "reasons": set()})
                    a["net"] += net
                    a["org"] += org
                    if it.get("name"):
                        a["stocks"].add(it["name"])
                    a["days"].add(d)
                    if it.get("limit_reason"):
                        a["reasons"].add(it["limit_reason"])
            day_sum.append({"date": d, "trade_date": data.get("trade_date"),
                            "stock_count": data.get("stock_count"), "net": net_sum, "org": org_sum})
        rows = [{"concept": a["concept"], "net": a["net"], "org": a["org"],
                 "stocks": len(a["stocks"]), "days": len(a["days"]),
                 "names": sorted(a["stocks"])[:6], "reasons": sorted(a["reasons"])[:2]}
                for a in agg.values()]
        rows_multi = [r for r in rows if r["stocks"] >= 2]
        inflow = sorted(rows_multi, key=lambda r: -r["net"])[:18]
        outflow = sorted(rows_multi, key=lambda r: r["net"])[:18]
        return {"days": list(days), "day_summary": day_sum, "inflow": inflow,
                "outflow": outflow, "concept_count": len(rows_multi)}

    # -------------------------------------------------------- 情绪结构
    def emotion(self, anchor: str) -> dict:
        ms = asia_midnight_ms(anchor)
        size = int(self.cfg["pools_page_size"])
        reasons: Dict[str, int] = {}
        seal_top: List[dict] = []
        up_total = 0
        page = 1
        while page <= 6:
            env = self._cli_output(["special", "limit-up-pool", "--date-ms", str(ms),
                                    "--page", str(page), "--size", str(size),
                                    "--sort-field", "seal_money", "--sort-dir", "desc"],
                                   f"limit_up_{anchor}_p{page}.json")
            if not env:
                break
            data = env.get("data") or {}
            up_total = int((data.get("pagination") or {}).get("total") or 0)
            items = data.get("item") or []
            for it in items:
                r = it.get("limit_up_reason")
                if r:
                    for tok in [t.strip() for t in str(r).replace("，", "+").replace("、", "+").split("+")]:
                        if len(tok) >= 2:
                            reasons[tok] = reasons.get(tok, 0) + 1
                seal_top.append({"name": it.get("name"), "seal_money": _f(it.get("seal_money")),
                                 "reason": r, "continue": it.get("continue_day_text")})
            if len(items) < size:
                break
            page += 1
        seal_top = sorted([s for s in seal_top if s.get("seal_money")],
                          key=lambda s: -(s["seal_money"] or 0))[:10]

        def _total(cmd: str) -> int:
            env = self._cli_output(["special", cmd, "--date-ms", str(ms), "--page", "1", "--size", "1"],
                                   f"{cmd}_{anchor}.json")
            if not env:
                return -1
            return int(((env.get("data") or {}).get("pagination") or {}).get("total", -1))

        down_total = _total("limit-down-pool")
        break_total = _total("limit-break-pool")
        ladder = {"caps": {}, "tail": []}
        env = self._cli_output(["special", "limit-up-ladder"], f"ladder_{anchor}.json")
        if env:
            data = env.get("data") or {}
            ladder["caps"] = (data.get("window") or {}).get("board_caps") or {}
            for x in (data.get("item") or [])[:12]:
                boards = x.get("boards") or {}
                ladder["tail"].append({"date": x.get("date"),
                                       "counts": {k: len(v or []) for k, v in boards.items()}})
        top_reasons = sorted(reasons.items(), key=lambda kv: -kv[1])[:25]
        denom = up_total + break_total
        return {"trade_date": anchor, "limit_up": up_total, "limit_down": down_total,
                "limit_break": break_total,
                "break_ratio_pct": round(break_total / denom * 100, 1) if denom > 0 else None,
                "top_reasons": top_reasons, "seal_top": seal_top, "ladder": ladder}

    # -------------------------------------------------------- 板块量价
    def _index_snapshot(self, codes: Sequence[str], anchor: str, force: bool) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        for i in range(0, len(codes), 30):
            chunk = list(codes[i:i + 30])
            env = self._cli_output(["index", "snapshot", "--thscodes", ",".join(chunk)],
                                   f"idx_snap_{anchor}_{i}.json", force=force)
            for it in _items(env or {}):
                if it.get("thscode"):
                    out[it["thscode"]] = it
        return out

    def _index_history(self, code: str, anchor: str, hist_days: int,
                       force: bool = False) -> Optional[List[dict]]:
        name = f"idx_hist_{anchor}_{code}.json"
        # 注意：日线以「当日 00:00 Asia/Shanghai」打戳，末端必须 -1ms，
        # 否则 anchor+1 日的 K 线会被包含进来（历史锚定会退化成最新一日）。
        env = self._cli_output(["index", "history", "--thscode", code,
                                "--start-ms", str(asia_midnight_ms(anchor) - hist_days * 86400000),
                                "--end-ms", str(asia_midnight_ms(anchor) + 86400000 - 1)], name,
                               force=force)
        if not env:
            return None
        rows = [r for r in _items(env) if _f(r.get("close_price")) is not None]
        return rows or None

    def _metrics_cache_name(self, anchor: str) -> str:
        """盘中锚定当日时用独立缓存名：收盘后（日K已定格）不会误用盘中未完成的K线。"""
        n = int(self.cfg["scan_top_n"])
        now = dt.datetime.now(TZ) if TZ else dt.datetime.now()
        intraday_live = (anchor == now.strftime("%Y-%m-%d")
                         and (now.hour * 60 + now.minute) < 15 * 60 + 5)
        return f"metrics_{anchor}_{n}{'_live' if intraday_live else ''}.json"

    def sector_metrics(self, anchor: str, force: bool = False) -> List[dict]:
        """量价指标：量比(5日/20日均额)、5/10/20 日涨跌幅。重扫描按日落缓存。"""
        cache_name = self._metrics_cache_name(anchor)
        cached = self._cache_json(cache_name)
        if cached and not force:
            return cached
        catalog = self.sector_catalog(force=force)
        if not catalog:
            return self._cache_json(cache_name) or []
        snaps = self._index_snapshot([c["thscode"] for c in catalog], anchor, force=force)
        ranked = sorted(catalog, key=lambda c: -(_f((snaps.get(c["thscode"]) or {}).get("turnover")) or 0.0))
        scan = ranked[: int(self.cfg["scan_top_n"])]
        out: List[dict] = []
        for c in scan:
            rows = self._index_history(c["thscode"], anchor, int(self.cfg["history_days"]), force=force)
            if not rows or len(rows) < 25:
                continue
            closes = [_f(r["close_price"]) for r in rows]
            amounts = [_f(r.get("turnover")) or 0.0 for r in rows]
            n = len(closes)

            def ret(k: int) -> Optional[float]:
                if n <= k or not closes[n - 1 - k]:
                    return None
                return (closes[-1] - closes[n - 1 - k]) / closes[n - 1 - k] * 100

            def mean_amt(k: int) -> float:
                seg = amounts[-k:]
                return sum(seg) / len(seg) if seg else 0.0

            a5, a20 = mean_amt(5), mean_amt(20)
            out.append({
                "thscode": c["thscode"], "name": c["name"], "kind": c["kind"],
                "bars": n, "close": closes[-1], "last_date": anchor,
                "ret1": ret(1), "ret5": ret(5), "ret10": ret(10), "ret20": ret(20),
                "vol_ratio": round(a5 / a20, 3) if a20 else None,
                "turnover5_yi": _yi(a5), "turnover20_yi": _yi(a20),
                "high20": max(closes[-20:]), "low20": min(closes[-20:]),
            })
        self._write_cache(cache_name, out)
        return out

    # -------------------------------------------------------- 分类
    def classify(self, metrics: Sequence[dict], concept_flow: dict) -> dict:
        """三个名单互斥：先判流出，再从剩余里挑潜伏（避免同一板块同时上榜）。"""
        th = self.th
        outflow = [m for m in metrics
                   if ((m.get("ret5") or 0) <= th["outflow_ret5_max"]
                       and (m.get("vol_ratio") or 0) >= th["outflow_vol_ratio_min"])
                   or ((m.get("ret20") or 0) >= th["outflow_runup_ret20"]
                       and (m.get("ret5") or 0) <= 0
                       and (m.get("vol_ratio") or 0) >= th["ambush_min_vol_ratio"])
                   or ((m.get("ret5") or 0) <= th["outflow_drop_ret5"]
                       and (m.get("ret20") or 0) >= th["outflow_drop_runup_ret20"])]
        outflow.sort(key=lambda m: (m.get("ret5") or 0))
        for m in outflow:
            m["outflow_type"] = (
                "放量下跌" if ((m.get("ret5") or 0) <= th["outflow_ret5_max"]
                            and (m.get("vol_ratio") or 0) >= th["outflow_vol_ratio_min"])
                else ("高位放量滞涨" if (m.get("ret20") or 0) >= th["outflow_runup_ret20"]
                      else "高位急跌退潮"))
        outflow_names = {m["name"] for m in outflow}
        ambush = [m for m in metrics
                  if m["name"] not in outflow_names
                  and (m.get("vol_ratio") or 0) >= th["ambush_min_vol_ratio"]
                  and th["ambush_ret5_min"] <= (m.get("ret5") or 0) <= th["ambush_ret5_max"]
                  and (m.get("ret20") or 0) < th["ambush_ret20_max"]]
        ambush.sort(key=lambda m: -(m.get("vol_ratio") or 0))
        strong = [m for m in metrics if (m.get("ret5") or 0) >= th["strong_ret5_min"]
                  and (m.get("vol_ratio") or 0) >= th["strong_vol_ratio_min"]]
        strong.sort(key=lambda m: -(m.get("ret5") or 0))
        weak = [m for m in metrics if (m.get("ret5") or 0) <= th["weak_ret5_max"]]
        weak.sort(key=lambda m: (m.get("ret5") or 0))

        # 与龙虎榜共振标注
        inflow_map = {r["concept"]: r for r in concept_flow.get("inflow", [])}
        outflow_map = {r["concept"]: r for r in concept_flow.get("outflow", [])}
        for grp, cmap, key in ((ambush, inflow_map, "lhb"), (outflow, outflow_map, "lhb")):
            for m in grp:
                hit = cmap.get(m["name"])
                if hit:
                    m["lhb"] = {"net_yi": _yi(hit["net"]), "org_yi": _yi(hit["org"]),
                                "stocks": hit["stocks"], "days": hit["days"]}
                    m["resonance"] = True
        return {"ambush": ambush, "outflow": outflow, "strong": strong, "weak": weak}

    # -------------------------------------------------------- 成分股穿透
    def penetrate(self, sectors: Sequence[dict], anchor: str, concept_flow: dict,
                  force: bool = False) -> Dict[str, List[dict]]:
        """对指定板块拉成分股，用本地日线算个股量价，并交叉龙虎榜/涨停标签。"""
        if not sectors:
            return {}
        names = self.stock_names()
        # 本地日线窗口（复用工具既有导出与缓存）
        try:
            cal = self.recent_trading_days(anchor, 45)
            start = cal[0] if cal else anchor
            bars_map = self.hs.local_bar_rows(start, anchor)
        except SourceError as e:
            self._push_err(f"本地日线导出失败，穿透降级: {e}")
            bars_map = {}
        # 龙虎榜个股标签
        lhb_map: Dict[str, dict] = {}
        for d in concept_flow.get("days", []):
            env = self._cli_output(["special", "dragon-tiger", "--board-type", "all", "--date", d],
                                   f"dragon_tiger_{d}.json")
            for it in _stock_items(env or {}):
                code = it.get("thscode")
                if not code:
                    continue
                cur = lhb_map.setdefault(code, {"net": 0.0, "org": 0.0, "days": 0})
                cur["net"] += _f(it.get("net_value")) or 0.0
                cur["org"] += _f(it.get("org_net_value")) or 0.0
                cur["days"] += 1
        # 涨停标签
        ms = asia_midnight_ms(anchor)
        up_map: Dict[str, dict] = {}
        env = self._cli_output(["special", "limit-up-pool", "--date-ms", str(ms), "--page", "1",
                                "--size", str(self.cfg["pools_page_size"])], f"lu_pen_{anchor}.json")
        for it in _items(env or {}):
            if it.get("thscode"):
                up_map[it["thscode"]] = it

        result: Dict[str, List[dict]] = {}
        seen_members: Dict[str, str] = {}          # 成分指纹 -> 已展示板块名（去重：元件/印制电路板等常为同一批股票）
        exclude_st = bool(self.cfg.get("exclude_st", True))
        for sec in sectors:
            env = self._cli_output(["index", "constituents", "--thscode", sec["thscode"]],
                                   f"const_{anchor}_{sec['thscode']}.json", force=force)
            members = [it.get("thscode") for it in _items(env or {}) if it.get("thscode")]
            if not members:
                continue
            fp = ",".join(sorted(members)[:80])
            if fp in seen_members:
                continue
            seen_members[fp] = sec["name"]
            rows: List[dict] = []
            for code in members:
                nm = names.get(code, code)
                if exclude_st and "ST" in nm.upper():
                    continue
                bars = bars_map.get(code) or []
                closes = [b.close for b in bars if b.close]
                amts = [b.amount for b in bars if b.amount is not None]
                if len(closes) < 21:
                    continue

                def sret(k: int) -> Optional[float]:
                    if len(closes) <= k or not closes[-1 - k]:
                        return None
                    return (closes[-1] - closes[-1 - k]) / closes[-1 - k] * 100

                a5 = sum(amts[-5:]) / 5 if len(amts) >= 5 else 0.0
                a20 = sum(amts[-20:]) / 20 if len(amts) >= 20 else 0.0
                vr = (a5 / a20) if a20 else None
                lhb = lhb_map.get(code)
                up = up_map.get(code)
                score = 0.0
                score += (vr or 0) * 10
                r5 = sret(5) or 0
                score += max(0.0, r5) * 1.2 - max(0.0, -r5) * 0.6
                if lhb and lhb["net"] > 0:
                    score += 3 + min(lhb["net"] / 1e8, 6)
                if lhb and lhb["org"] > 0:
                    score += 2
                if up:
                    score += 2 + (up.get("continue_day_cnt") or 0) * 2
                if (a5 or 0) >= 2e8:
                    score += 1
                rows.append({
                    "thscode": code, "name": nm,
                    "close": closes[-1], "ret5": r5, "ret10": sret(10), "ret20": sret(20),
                    "vol_ratio": round(vr, 3) if vr else None,
                    "amount5_yi": _yi(a5),
                    "lhb_net_yi": _yi(lhb["net"]) if lhb else None,
                    "lhb_org_yi": _yi(lhb["org"]) if lhb else None,
                    "limit_up": (up.get("continue_day_text") if up else None),
                    "limit_reason": (up.get("limit_up_reason") if up else None),
                    "score": round(score, 1),
                })
            rows.sort(key=lambda r: -r["score"])
            result[sec["name"]] = rows[: int(self.cfg["penetrate_stocks"])]
        return result

    # -------------------------------------------------------- 主流程
    def _push_err(self, msg: str) -> None:
        errs = self.state.setdefault("errors", [])
        if msg not in errs[-5:]:
            errs.append(msg)
        del errs[:-10]

    def run(self, anchor: Optional[str] = None, force: bool = False,
            do_penetrate: bool = True) -> dict:
        t0 = time.time()
        anchor = anchor or self.anchor_trading_day()
        days = self.recent_trading_days(anchor, int(self.cfg["dragon_tiger_days"]))
        st: dict = {"enabled": True, "status": "运行中", "updated": now_str(),
                    "trade_date": anchor, "errors": list(self.state.get("errors", []))}
        try:
            st["emotion"] = self.emotion(anchor)
        except SourceError as e:
            st["emotion"] = {}
            self._push_err(f"情绪面获取失败: {e}")
        try:
            st["concept_flow"] = self.concept_flow(days)
        except SourceError as e:
            st["concept_flow"] = {}
            self._push_err(f"龙虎榜获取失败: {e}")
        metrics = self.sector_metrics(anchor, force=force)
        st["scan_count"] = len(metrics)
        cls = self.classify(metrics, st.get("concept_flow") or {})
        st.update(cls)
        st["metrics"] = metrics
        st["resonance"] = build_resonance(metrics, st.get("concept_flow") or {})
        st["thresholds"] = dict(self.th)
        if do_penetrate:
            try:
                targets = (cls["ambush"][: int(self.cfg["penetrate_top_n"])]
                           + cls["outflow"][:2])
                st["penetration"] = self.penetrate(targets, anchor,
                                                   st.get("concept_flow") or {}, force=force)
            except SourceError as e:
                st["penetration"] = {}
                self._push_err(f"成分股穿透失败: {e}")
        st["status"] = "就绪"
        st["elapsed_sec"] = round(time.time() - t0, 1)
        st["stats"] = {
            "scan": len(metrics), "ambush": len(cls["ambush"]), "outflow": len(cls["outflow"]),
            "strong": len(cls["strong"]), "weak": len(cls["weak"]),
            "concept_inflow": len((st.get("concept_flow") or {}).get("inflow") or []),
            "concept_outflow": len((st.get("concept_flow") or {}).get("outflow") or []),
        }
        self.state = st
        return st

    # -------------------------------------------------------- 落盘
    def save(self, st: Optional[dict] = None, quiet: bool = False) -> List[str]:
        st = st or self.state
        date = st.get("trade_date") or today_str()
        files: List[str] = []
        jf = self.cache_dir / f"sector_flow_{date}.json"
        jf.write_text(json.dumps(st, ensure_ascii=False, default=str), encoding="utf-8")
        files.append(str(jf))
        cf = self.cache_dir / f"sector_flow_{date}.csv"
        with open(cf, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["分组", "板块", "类型", "量比", "5日%", "10日%", "20日%", "5日均额(亿)",
                        "龙虎榜净额(亿)", "机构净额(亿)", "共振"])
            for grp, key in (("潜伏", "ambush"), ("流出", "outflow"),
                             ("强势", "strong"), ("弱势", "weak")):
                for m in st.get(key) or []:
                    lhb = m.get("lhb") or {}
                    w.writerow([grp, m.get("name"), m.get("kind"), m.get("vol_ratio"),
                                m.get("ret5"), m.get("ret10"), m.get("ret20"), m.get("turnover5_yi"),
                                lhb.get("net_yi"), lhb.get("org_yi"), bool(m.get("resonance"))])
        files.append(str(cf))
        hf = self.cache_dir / "sector_flow.html"
        hf.write_text(render_html(st), encoding="utf-8")
        files.append(str(hf))
        if not quiet:
            for f in files:
                print(f"[文件] 已写 {f}", flush=True)
        return files

    # -------------------------------------------------------- 复核 diff
    def recheck(self, prev_date: str, anchor: Optional[str] = None) -> dict:
        prev_path = self.cache_dir / f"sector_flow_{prev_date}.json"
        if not prev_path.exists():
            raise FileNotFoundError(f"缺少 {prev_date} 快照：{prev_path}（请先在当日运行一次）")
        prev = json.loads(prev_path.read_text(encoding="utf-8"))
        cur = self.run(anchor=anchor, force=False, do_penetrate=False)
        rep = build_recheck(prev, cur, self.th)
        md = render_recheck_md(rep)
        mf = self.cache_dir / f"recheck_sector_flow_{prev_date}_{cur.get('trade_date')}.md"
        mf.write_text(md, encoding="utf-8")
        hf = self.cache_dir / f"recheck_sector_flow_{prev_date}_{cur.get('trade_date')}.html"
        hf.write_text(render_html(rep_to_dashboard_state(rep), title=f"板块资金复核 {prev_date} → {cur.get('trade_date')}"),
                      encoding="utf-8")
        rep["files"] = [str(mf), str(hf)]
        return rep


# ------------------------------------------------------------------ 复核
def _idx(items: Sequence[dict]) -> Dict[str, dict]:
    return {m.get("name"): m for m in items or []}


def build_recheck(prev: dict, cur: dict, th: Optional[dict] = None) -> dict:
    """对比两次快照：潜伏是否延续、流出是否止跌、情绪与题材是否切换。"""
    th = {**DEFAULT_CFG["thresholds"], **(th or {})}
    out: dict = {"prev_date": prev.get("trade_date"), "cur_date": cur.get("trade_date"),
                 "ambush": [], "outflow": [], "emotion": {}, "theme": {}}
    prev_a, cur_a = _idx(prev.get("ambush")), _idx(cur.get("ambush"))
    prev_o, cur_o = _idx(prev.get("outflow")), _idx(cur.get("outflow"))
    prev_all = {**{m["name"]: m for m in prev.get("metrics") or []}}
    cur_all = {m["name"]: m for m in cur.get("metrics") or []}

    def _delta(name: str, m_prev: dict, m_cur: Optional[dict]) -> dict:
        if not m_cur:
            return {"name": name, "status": "退出扫描范围", "ret5_prev": m_prev.get("ret5"),
                    "ret5_cur": None, "vol_prev": m_prev.get("vol_ratio"), "vol_cur": None}
        d5 = None
        if m_prev.get("ret5") is not None and m_cur.get("ret5") is not None:
            # 5 日窗口滚动：用「区间收益差」近似判断信号是否延续
            d5 = round(m_cur["ret5"] - m_prev["ret5"], 2)
        return {"name": name, "status": "延续", "ret5_prev": m_prev.get("ret5"),
                "ret5_cur": m_cur.get("ret5"), "ret5_delta": d5,
                "vol_prev": m_prev.get("vol_ratio"), "vol_cur": m_cur.get("vol_ratio"),
                "ret20_cur": m_cur.get("ret20"), "kind": m_cur.get("kind")}

    for name, m in prev_a.items():
        cur_m = cur_all.get(name) or cur_a.get(name)
        row = _delta(name, m, cur_m)
        still = name in cur_a
        if still:
            row["status"] = "潜伏延续"
        elif cur_m:
            vr = cur_m.get("vol_ratio")
            if vr is not None and vr < float(th["ambush_min_vol_ratio"]):
                row["status"] = f"缩量退出(量比{vr:.2f})"
            elif (cur_m.get("ret5") or 0) > 3:
                row["status"] = "已启动(涨幅扩大)"
            else:
                row["status"] = "降级(仍在扫描)"
        row["still_ambush"] = still
        out["ambush"].append(row)
    for name, m in prev_o.items():
        cur_m = cur_all.get(name) or cur_o.get(name)
        row = _delta(name, m, cur_m)
        if name in cur_o:
            row["status"] = "仍在流出名单"
        elif cur_m is None:
            row["status"] = "退出扫描范围"
        elif name in cur_a:
            row["status"] = "⏫反转 → 转为资金潜伏"
        elif (cur_m.get("ret5") or 0) > 0:
            row["status"] = "止跌反弹"
        else:
            row["status"] = "缩量续跌(未止跌)" if (row.get("ret5_delta") or 0) < 0 else "跌势收敛"
        row["still_outflow"] = name in cur_o
        out["outflow"].append(row)

    pe, ce = prev.get("emotion") or {}, cur.get("emotion") or {}
    out["emotion"] = {
        "limit_up": [pe.get("limit_up"), ce.get("limit_up")],
        "limit_break": [pe.get("limit_break"), ce.get("limit_break")],
        "limit_down": [pe.get("limit_down"), ce.get("limit_down")],
        "break_ratio_pct": [pe.get("break_ratio_pct"), ce.get("break_ratio_pct")],
    }
    pr = {k: v for k, v in (pe.get("top_reasons") or [])}
    cr = {k: v for k, v in (ce.get("top_reasons") or [])}
    out["theme"] = {
        "persist": sorted([k for k in cr if k in pr], key=lambda k: -cr[k])[:12],
        "new": sorted([k for k in cr if k not in pr], key=lambda k: -cr[k])[:12],
        "dropped": sorted([k for k in pr if k not in cr], key=lambda k: -pr[k])[:12],
    }
    pn = {r["concept"]: r for r in (prev.get("concept_flow") or {}).get("inflow", [])}
    cn_ = {r["concept"]: r for r in (cur.get("concept_flow") or {}).get("inflow", [])}
    out["lhb_inflow"] = {
        "persist": sorted([k for k in cn_ if k in pn], key=lambda k: -cn_[k]["net"])[:10],
        "new": sorted([k for k in cn_ if k not in pn], key=lambda k: -cn_[k]["net"])[:10],
        "dropped": sorted([k for k in pn if k not in cn_], key=lambda k: -pn[k]["net"])[:10],
    }
    return out


def render_recheck_md(rep: dict) -> str:
    L: List[str] = []
    L.append(f"# 板块资金信号复核：{rep['prev_date']} → {rep['cur_date']}")
    L.append("")
    L.append(f"> 生成时间 {now_str()}｜数据源 同花顺金融数据 API｜**不构成投资建议**")
    L.append("")
    e = rep.get("emotion") or {}
    L.append("## 一、市场情绪变化")
    L.append("")
    L.append(f"| 指标 | {rep['prev_date']} | {rep['cur_date']} |")
    L.append("|---|---|---|")
    for k, label in (("limit_up", "涨停家数"), ("limit_break", "炸板家数"),
                     ("limit_down", "跌停家数"), ("break_ratio_pct", "炸板率%") ):
        v = e.get(k) or [None, None]
        L.append(f"| {label} | {v[0]} | {v[1]} |")
    L.append("")
    tm = rep.get("theme") or {}
    L.append("## 二、题材（涨停原因）迁移")
    L.append("")
    L.append(f"- **延续**：{'、'.join(tm.get('persist') or []) or '无'}")
    L.append(f"- **新增**：{'、'.join(tm.get('new') or []) or '无'}")
    L.append(f"- **消失**：{'、'.join(tm.get('dropped') or []) or '无'}")
    L.append("")
    L.append("## 三、原「资金潜伏」板块的延续性")
    L.append("")
    L.append("| 板块 | 前5日% | 现5日% | 5日变化 | 量比(前→现) | 结论 |")
    L.append("|---|---|---|---|---|---|")
    for r in rep.get("ambush") or []:
        L.append(f"| {r['name']} | {r.get('ret5_prev')} | {r.get('ret5_cur')} | "
                 f"{r.get('ret5_delta')} | {r.get('vol_prev')} → {r.get('vol_cur')} | {r['status']} |")
    if not rep.get("ambush"):
        L.append("| - | - | - | - | - | 无历史潜伏名单 |")
    L.append("")
    L.append("## 四、原「资金流出」板块是否止跌")
    L.append("")
    L.append("| 板块 | 前5日% | 现5日% | 5日变化 | 量比(前→现) | 结论 |")
    L.append("|---|---|---|---|---|---|")
    for r in rep.get("outflow") or []:
        L.append(f"| {r['name']} | {r.get('ret5_prev')} | {r.get('ret5_cur')} | "
                 f"{r.get('ret5_delta')} | {r.get('vol_prev')} → {r.get('vol_cur')} | {r['status']} |")
    if not rep.get("outflow"):
        L.append("| - | - | - | - | - | 无历史流出名单 |")
    L.append("")
    li = rep.get("lhb_inflow") or {}
    L.append("## 五、龙虎榜净买入概念迁移")
    L.append("")
    L.append(f"- **延续**：{'、'.join(li.get('persist') or []) or '无'}")
    L.append(f"- **新进**：{'、'.join(li.get('new') or []) or '无'}")
    L.append(f"- **掉出**：{'、'.join(li.get('dropped') or []) or '无'}")
    L.append("")
    L.append("---")
    L.append("")
    L.append("**口径提醒**：龙虎榜仅覆盖每日异动上榜个股；板块量价为指数量价推导；"
             "同花顺 API 无官方“主力资金流向”指标。信号仅供研究，非投资建议。")
    return "\n".join(L)


def rep_to_dashboard_state(rep: dict) -> dict:
    """把复核结果整理成看板可渲染的状态结构。"""
    return {"enabled": True, "status": "复核", "updated": now_str(),
            "trade_date": f"{rep['prev_date']} → {rep['cur_date']}",
            "recheck": rep, "errors": []}


# ------------------------------------------------------------------ HTML
def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            if s is not None else "")


def _num(v, nd=2, plus=False) -> str:
    if v is None or v == "":
        return "-"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return _esc(v)
    s = f"{x:+.{nd}f}" if plus else f"{x:.{nd}f}"
    return s


def _sec_table(items: Sequence[dict], cls: str, show_lhb: bool = True) -> str:
    if not items:
        return '<tr><td colspan="9" class="dim">无</td></tr>'
    rows = []
    for m in items:
        lhb = m.get("lhb") or {}
        lhb_cell = (f'<span class="pos">{_num(lhb.get("net_yi"), 2, True)}亿</span>'
                    if lhb.get("net_yi") is not None and lhb["net_yi"] > 0 else
                    (f'<span class="neg">{_num(lhb.get("net_yi"), 2, True)}亿</span>'
                     if lhb.get("net_yi") is not None else '<span class="dim">-</span>'))
        org = (f'<span class="pos">{_num(lhb.get("org_yi"), 2, True)}</span>'
               if (lhb.get("org_yi") or 0) > 0 else _num(lhb.get("org_yi"), 2, True))
        rows.append(
            f'<tr class="{cls}"><td class="nm">{_esc(m.get("name"))}'
            + (f'<span class="tag">{_esc(m["outflow_type"])}</span>' if m.get("outflow_type") else "")
            + '</td>'
            f'<td class="dim">{_esc(m.get("kind"))}</td>'
            f'<td>{_num(m.get("vol_ratio"), 2)}</td>'
            f'<td>{_num(m.get("ret5"), 2, True)}</td>'
            f'<td>{_num(m.get("ret10"), 2, True)}</td>'
            f'<td>{_num(m.get("ret20"), 2, True)}</td>'
            f'<td>{_num(m.get("turnover5_yi"), 0)}</td>'
            + (f'<td>{lhb_cell}</td><td>{org}</td>' if show_lhb else '<td>-</td><td>-</td>')
            + f'<td>{"● 共振" if m.get("resonance") else ""}</td></tr>')
    return "\n".join(rows)


def _pen_table(stocks: Sequence[dict]) -> str:
    if not stocks:
        return '<tr><td colspan="8" class="dim">无</td></tr>'
    rows = []
    for s in stocks:
        tag = []
        if s.get("limit_up"):
            tag.append(f'<span class="tag up">{_esc(s["limit_up"])}</span>')
        if s.get("lhb_net_yi") is not None and s["lhb_net_yi"] > 0:
            tag.append(f'<span class="tag lhb">龙虎榜+{_num(s["lhb_net_yi"], 2)}亿</span>')
        if s.get("lhb_org_yi") is not None and s["lhb_org_yi"] > 0:
            tag.append('<span class="tag org">机构</span>')
        rows.append(
            f'<tr><td class="nm">{_esc(s.get("name"))}<span class="dim"> {_esc(s.get("thscode"))}</span></td>'
            f'<td>{_num(s.get("score"), 1)}</td><td>{_num(s.get("close"), 2)}</td>'
            f'<td>{_num(s.get("vol_ratio"), 2)}</td>'
            f'<td>{_num(s.get("ret5"), 2, True)}</td><td>{_num(s.get("ret20"), 2, True)}</td>'
            f'<td>{_num(s.get("amount5_yi"), 1)}</td><td>{" ".join(tag)}</td></tr>')
    return "\n".join(rows)


def _quad_table(items: Sequence[dict], empty: str = "无") -> str:
    """共振象限表（板块 / 龙虎榜资金 / 机构 / 量价 / 上榜股）。"""
    if not items:
        return f'<tr><td colspan="7" class="dim">{_esc(empty)}</td></tr>'
    rows = []
    for r in items:
        net = r.get("net_yi")
        net_s = (f'<span class="{"pos" if (net or 0) > 0 else "neg"}">'
                 f'{_num(net, 2, True)}亿</span>' if net is not None else '<span class="dim">-</span>')
        org = r.get("org_yi")
        org_s = (f'<span class="pos">{_num(org, 2, True)}</span>' if (org or 0) > 0
                 else _num(org, 2, True))
        rows.append(
            f'<tr><td class="nm">{_esc(r.get("name"))}<span class="dim"> {_esc(r.get("kind"))}</span></td>'
            f'<td>{net_s}</td><td>{org_s}</td>'
            f'<td class="{"pos" if (r.get("ret5") or 0) >= 0 else "neg"}">{_num(r.get("ret5"), 2, True)}</td>'
            f'<td>{_num(r.get("ret10"), 2, True)}</td>'
            f'<td>{_num(r.get("vol_ratio"), 2)}</td>'
            f'<td>{_num(r.get("turnover5_yi"), 0)}</td>'
            f'<td class="dim" title="{_esc("/".join(r.get("names") or []))}">'
            f'{_esc(r.get("lhb_stocks"))}只/{_esc(r.get("lhb_days"))}天</td></tr>')
    return "\n".join(rows)


def _summary_chips(st: dict) -> str:
    """精简摘要条（模式 A）：一行看清潜伏 / 流出 / 共振 / 情绪。"""
    em = st.get("emotion") or {}
    res = st.get("resonance") or {}
    amb = st.get("ambush") or []
    of = st.get("outflow") or []
    q1, q2 = res.get("q1") or [], res.get("q2") or []

    def names(items, n=4):
        return "、".join(f'{m.get("name")}({_num(m.get("vol_ratio"), 2)})' for m in items[:n]) or "无"

    chips = [
        f'<span class="chip amb"><b>🟥 潜伏 {len(amb)}</b> {_esc(names(amb))}</span>',
        f'<span class="chip out"><b>🟩 流出 {len(of)}</b> {_esc(names(of))}</span>',
        f'<span class="chip res"><b>🎯 共振流入 {len(q1)}</b>'
        f'{_esc("、".join(m.get("name") for m in q1[:3])) or " 无"}</span>',
        f'<span class="chip res"><b>⏳ 资金先行 {len(q2)}</b>'
        f'{_esc("、".join(m.get("name") for m in q2[:3])) or " 无"}</span>',
        f'<span class="chip">涨停 <b class="pos">{_esc(em.get("limit_up", "-"))}</b></span>',
        f'<span class="chip">炸板 <b>{_esc(em.get("limit_break", "-"))}'
        f'({_esc(em.get("break_ratio_pct", "-"))}%)</b></span>',
        f'<span class="chip">跌停 <b class="neg">{_esc(em.get("limit_down", "-"))}</b></span>',
    ]
    return "\n".join(chips)


def _bar_chart(rows: Sequence[tuple], mode: str = "diverge", unit: str = "亿",
               digits: int = 2, threshold: Optional[float] = None,
               scale_max: Optional[float] = None, empty: str = "无数据") -> str:
    """CSS 横向柱状图（零依赖）。rows = [(label, value, tip)]。
    mode='diverge'：以中线为零轴，正向右（红）/ 负向左（绿）；mode='single'：自左向右，负值也用正向长度。
    threshold：单向模式下画一条虚线阈值（取 0~100 的百分比位置）。"""
    rows = [r for r in rows if r[1] is not None]
    if not rows:
        return f'<div class="dim" style="padding:6px 0">{_esc(empty)}</div>'
    mx = scale_max or max((abs(r[1]) for r in rows), default=1) or 1
    half = mode == "diverge"
    out: List[str] = []
    for label, val, tip in rows:
        pct = min(abs(val) / mx, 1.0) * (50.0 if half else 100.0)
        cls = "pos" if val >= 0 else "neg"
        if half:
            left = 50.0 if val >= 0 else 50.0 - pct
            style = f"left:{left:.2f}%;width:{max(pct, 0.6):.2f}%"
        else:
            style = f"left:0;width:{max(pct, 0.6):.2f}%"
        sign = "+" if val > 0 else ""
        out.append(
            f'<div class="bar-row"><div class="bar-name" title="{_esc(tip)}">{_esc(label)}</div>'
            f'<div class="bar-track">'
            + ('<div class="bar-zero"></div>' if half else "")
            + f'<div class="bar-fill {cls}" style="{style}"></div>'
            + (f'<div class="bar-thr" style="left:{threshold:.2f}%"></div>'
               if threshold is not None else "")
            + f'</div><div class="bar-val {cls}">{sign}{val:.{digits}f}{_esc(unit)}</div></div>')
    return '<div class="bars">' + "".join(out) + '</div>'


def build_charts(st: dict) -> Dict[str, str]:
    """三张柱状图：龙虎榜概念资金（发散）／板块量比（单向+阈值）／板块 5 日涨跌幅（发散）。"""
    cf = st.get("concept_flow") or {}
    th = {**DEFAULT_CFG["thresholds"]}
    amb = st.get("ambush") or []
    of = st.get("outflow") or []

    flow_rows: List[tuple] = []
    for r in (cf.get("inflow") or [])[:10]:
        flow_rows.append((r.get("concept"), (r.get("net") or 0) / 1e8,
                          f'净买入 {_num((r.get("net") or 0) / 1e8, 2, True)}亿 · 机构 '
                          f'{_num((r.get("org") or 0) / 1e8, 2, True)}亿 · {"、".join((r.get("names") or [])[:5])}'))
    for r in (cf.get("outflow") or [])[:10]:
        flow_rows.append((r.get("concept"), (r.get("net") or 0) / 1e8,
                          f'净卖出 {_num((r.get("net") or 0) / 1e8, 2, True)}亿 · 机构 '
                          f'{_num((r.get("org") or 0) / 1e8, 2, True)}亿 · {"、".join((r.get("names") or [])[:5])}'))
    flow_max = max([abs(v) for _, v, _ in flow_rows] or [1])
    chart_flow = _bar_chart(flow_rows, "diverge", "亿", 2, scale_max=flow_max,
                            empty="无龙虎榜数据")

    vol_rows: List[tuple] = []
    for grp, tag in ((amb, "潜伏"), (of, "流出")):
        for m in grp[:9]:
            vol_rows.append((m.get("name"), m.get("vol_ratio") or 0,
                             f'{tag} · {m.get("kind")} · 5日{_num(m.get("ret5"), 2, True)}% '
                             f'· 5日均额{_num(m.get("turnover5_yi"), 0)}亿'))
    vol_max = max([v for _, v, _ in vol_rows] + [1.3])
    thr_pct = min(max(th["ambush_min_vol_ratio"] / vol_max * 100, 1.0), 99.0)
    chart_vol = _bar_chart(vol_rows, "single", "", 2, threshold=thr_pct, scale_max=vol_max,
                           empty="当前无潜伏/流出板块")

    mov_rows: List[tuple] = []
    for m in (amb[:8] + of[:8]):
        mov_rows.append((m.get("name"), m.get("ret5") or 0,
                         f'{m.get("kind")} · 量比{_num(m.get("vol_ratio"), 2)} '
                         f'· 10日{_num(m.get("ret10"), 2, True)}% · 20日{_num(m.get("ret20"), 2, True)}%'))
    mov_max = max([abs(v) for _, v, _ in mov_rows] or [1])
    chart_mov = _bar_chart(mov_rows, "diverge", "%", 2, scale_max=mov_max,
                           empty="当前无潜伏/流出板块")
    return {"flow": chart_flow, "vol": chart_vol, "mov": chart_mov,
            "thr": thr_pct, "thr_val": th["ambush_min_vol_ratio"]}


def render_html(st: dict, title: Optional[str] = None) -> str:
    date = st.get("trade_date") or ""
    em = st.get("emotion") or {}
    cf = st.get("concept_flow") or {}
    pen = st.get("penetration") or {}
    stats = st.get("stats") or {}
    ttl = title or f"板块资金矩阵 · {date}"

    def cards() -> str:
        out = []
        for label, val, sub in (
            ("涨停", em.get("limit_up", "-"), f"炸板 {em.get('limit_break', '-')}"),
            ("跌停", em.get("limit_down", "-"), f"炸板率 {em.get('break_ratio_pct', '-')}%"),
            ("扫描板块", stats.get("scan", len(st.get("metrics") or [])), "按成交额排序"),
            ("潜伏候选", stats.get("ambush", len(st.get("ambush") or [])), "放量+涨幅温和"),
            ("流出警示", stats.get("outflow", len(st.get("outflow") or [])), "放量下跌/高位滞涨"),
        ):
            out.append(f'<div class="card"><div class="k">{_esc(label)}</div>'
                       f'<div class="v">{_esc(val)}</div><div class="s">{_esc(sub)}</div></div>')
        return "\n".join(out)

    def concept_rows(items: Sequence[dict], neg: bool = False) -> str:
        if not items:
            return '<tr><td colspan="4" class="dim">无</td></tr>'
        rows = []
        for r in items:
            net = r.get("net") or 0
            cls = "neg" if net < 0 else "pos"
            rows.append(f'<tr><td class="nm">{_esc(r.get("concept"))}</td>'
                        f'<td class="{cls}">{_num(net / 1e8, 2, True)}亿</td>'
                        f'<td>{_num((r.get("org") or 0) / 1e8, 2, True)}</td>'
                        f'<td class="dim">{_esc("/".join((r.get("names") or [])[:3]))} · {r.get("stocks")}只/{r.get("days")}天</td></tr>')
        return "\n".join(rows)

    reasons = " ".join(f'<span class="tag">{_esc(k)}({v})</span>' for k, v in (em.get("top_reasons") or [])[:15])
    seal = " ".join(f'<span class="tag seal">{_esc(s.get("name"))} {_num((s.get("seal_money") or 0) / 1e8, 2)}亿</span>'
                    for s in (em.get("seal_top") or [])[:8])
    ladder_rows = "\n".join(
        f'<tr><td>{_esc(x.get("date"))}</td>' + "".join(
            f'<td>{v}</td>' for v in list((x.get("counts") or {}).values())) + "</tr>"
        for x in ((em.get("ladder") or {}).get("tail") or [])[:10])

    pen_html = []
    for name, stocks in pen.items():
        pen_html.append(f'<h3>🔎 {_esc(name)} · 成分股资金信号 TOP{len(stocks)}</h3>'
                        '<table class="grid"><thead><tr><th>名称/代码</th><th>评分</th><th>现价</th>'
                        '<th>量比</th><th>5日%</th><th>20日%</th><th>5日均额(亿)</th><th>标签</th></tr></thead>'
                        f'<tbody>{_pen_table(stocks)}</tbody></table>')

    res = st.get("resonance") or {}
    labels = res.get("labels") or {k: list(v) for k, v in RESONANCE_LABELS.items()}

    def quad_box(key: str) -> str:
        lab, sub = labels.get(key, ("", ""))
        items = res.get(key) or []
        return (f'<div class="qbox"><h4>{_esc(lab)} <span class="dim">({len(items)})</span></h4>'
                f'<div class="qsub">{_esc(sub)}</div>'
                '<table class="grid"><thead><tr><th>板块</th><th>龙虎榜净额</th><th>机构</th>'
                '<th>5日%</th><th>10日%</th><th>量比</th><th>5日均额</th><th>上榜</th></tr></thead>'
                f'<tbody>{_quad_table(items)}</tbody></table></div>')

    quad_html = ('<div class="quad">' + quad_box("q1") + quad_box("q2") + quad_box("q3")
                 + quad_box("q4") + '</div>'
                 + '<div class="qsub" style="margin-top:8px">未覆盖龙虎榜的板块 '
                 + f'{_esc(res.get("uncovered", 0))} 个（龙虎榜仅覆盖每日异动上榜个股，'
                   '故多数板块没有量资金数据）。</div>')
    charts = build_charts(st)
    summary_chips = _summary_chips(st)

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(ttl)}</title>
<style>
 :root{{--bg:#0e1116;--panel:#151a21;--line:#242c37;--txt:#e6edf3;--dim:#8b98a8;
        --pos:#ff5c5c;--neg:#28c76f;--acc:#f2ad63;}}
 *{{box-sizing:border-box}}
 body{{margin:0;background:var(--bg);color:var(--txt);font:14px/1.55 -apple-system,"Segoe UI",
      "Microsoft YaHei",sans-serif}}
 .wrap{{max-width:1280px;margin:0 auto;padding:18px 16px 60px}}
 h1{{font-size:20px;margin:6px 0 2px}} h3{{font-size:15px;margin:22px 0 8px;color:var(--acc)}}
 .sub{{color:var(--dim);font-size:12px;margin-bottom:14px}}
 .cards{{display:flex;gap:10px;flex-wrap:wrap;margin:14px 0}}
 .card{{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 14px;min-width:112px}}
 .card .k{{color:var(--dim);font-size:12px}} .card .v{{font-size:22px;font-weight:600;margin:2px 0}}
 .card .s{{color:var(--dim);font-size:11px}}
 .cols{{display:grid;grid-template-columns:1fr 1fr;gap:14px}}
 @media(max-width:900px){{.cols{{grid-template-columns:1fr}}}}
 table.grid{{width:100%;border-collapse:collapse;background:var(--panel);
      border:1px solid var(--line);border-radius:10px;overflow:hidden;font-size:13px}}
 table.grid th{{background:#1b222b;color:var(--dim);font-weight:500;text-align:left;padding:7px 9px;font-size:12px}}
 table.grid td{{padding:6px 9px;border-top:1px solid var(--line);white-space:nowrap}}
 td.nm{{font-weight:600}} td.dim,.dim{{color:var(--dim)}} .pos{{color:var(--pos)}} .neg{{color:var(--neg)}}
 tr.ambush td:first-child{{border-left:3px solid var(--pos)}}
 tr.outflow td:first-child{{border-left:3px solid var(--neg)}}
 .tag{{display:inline-block;background:#1f2833;border:1px solid var(--line);border-radius:6px;
      padding:1px 6px;margin:1px 2px;font-size:11px;color:var(--dim)}}
 .tag.up{{color:var(--pos);border-color:#5a2a2a}} .tag.lhb{{color:var(--acc);border-color:#5a452a}}
 .tag.org{{color:#7fb3ff;border-color:#2a3d5a}} .tag.seal{{color:#e6edf3}}
 .warn{{background:#1d1a14;border:1px solid #4a3c22;color:#e8c98a;border-radius:8px;
      padding:9px 12px;font-size:12px;margin:12px 0}}
 footer{{color:var(--dim);font-size:11px;margin-top:26px;border-top:1px solid var(--line);padding-top:10px}}
 /* ---- 显示模式：摘要条 / Tab / 共振象限 ---- */
 .sumbar{{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:12px 0 6px}}
 .chip{{font-size:12px;color:var(--dim);background:var(--panel);border:1px solid var(--line);
      border-radius:12px;padding:4px 11px}}
 .chip b{{color:var(--txt)}} .chip.amb{{border-color:#5a2a2a}} .chip.out{{border-color:#1f5a3a}}
 .chip.res{{border-color:var(--acc)}}
 .tabs{{display:flex;gap:6px;flex-wrap:wrap;margin:14px 0 10px;border-bottom:1px solid var(--line);padding-bottom:8px}}
 .tabbtn{{background:var(--panel);color:var(--dim);border:1px solid var(--line);border-radius:9px;
      padding:5px 13px;font-size:13px;cursor:pointer;font-family:inherit}}
 .tabbtn.on{{color:var(--acc);border-color:var(--acc);background:#1b2430}}
 .quad{{display:grid;grid-template-columns:1fr 1fr;gap:14px}}
 @media(max-width:1000px){{.quad{{grid-template-columns:1fr}}}}
 .qbox{{border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:var(--panel)}}
 .qbox h4{{margin:0 0 4px;font-size:13.5px}}
 .qbox .qsub{{color:var(--dim);font-size:11.5px;margin-bottom:8px}}
 /* ---- CSS 柱状图（零依赖） ---- */
 .bars{{display:flex;flex-direction:column;gap:5px;margin:6px 0 4px}}
 .bar-row{{display:grid;grid-template-columns:136px 1fr 74px;align-items:center;gap:8px;font-size:12px}}
 @media(max-width:700px){{.bar-row{{grid-template-columns:96px 1fr 62px}}}}
 .bar-name{{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--txt)}}
 .bar-track{{position:relative;height:16px;background:#101620;border:1px solid var(--line);
      border-radius:4px;overflow:hidden}}
 .bar-zero{{position:absolute;left:50%;top:0;bottom:0;width:1px;background:#3d4a5e;z-index:2}}
 .bar-fill{{position:absolute;top:3px;bottom:3px;border-radius:3px}}
 .bar-fill.pos{{background:linear-gradient(90deg,#7d2734,#ff5c5c)}}
 .bar-fill.neg{{background:linear-gradient(90deg,#1c7a46,#28c76f)}}
 .bar-thr{{position:absolute;top:0;bottom:0;width:0;border-left:1px dashed var(--acc);z-index:3}}
 .bar-val{{text-align:right;font-variant-numeric:tabular-nums;font-size:11.5px}}
 .bar-val.pos{{color:var(--pos)}} .bar-val.neg{{color:var(--neg)}}
</style></head><body><div class="wrap">
<h1>{_esc(ttl)}</h1>
<div class="sub">数据源：同花顺金融数据 API ｜ 更新 {_esc(st.get('updated', ''))} ｜
 状态 {_esc(st.get('status', ''))} ｜ 耗时 {_esc(st.get('elapsed_sec', '-'))}s</div>
<div class="cards">{cards()}</div>

<div class="sumbar">{summary_chips}</div>

<div class="tabs">
 <button class="tabbtn on" data-t="list" onclick="sfTab('list',this)">📋 名单</button>
 <button class="tabbtn" data-t="chart" onclick="sfTab('chart',this)">📊 柱状图</button>
 <button class="tabbtn" data-t="quad" onclick="sfTab('quad',this)">🎯 资金共振</button>
 <button class="tabbtn" data-t="pen" onclick="sfTab('pen',this)">🔎 成分股穿透</button>
 <button class="tabbtn" data-t="emo" onclick="sfTab('emo',this)">🌡️ 情绪题材</button>
</div>

<div class="sf-panel" id="sf-list">

<div class="warn">⚠️ <b>口径说明</b>：同花顺 API 无官方“主力资金流向”指标。本页用三类代理证据交叉验证——
①<b>龙虎榜</b>净买入（真实成交，但仅覆盖每日约 55~70 只异动上榜股）②<b>板块指数量价</b>（量比=近5日均额/近20日均额，推导）
③<b>涨停/连板结构</b>。概念金额因一股多概念<b>不可加总</b>，仅供横向排序。<b>不构成投资建议</b>。</div>

<div class="cols">
 <div>
  <h3>🟥 资金悄悄铺垫（放量 + 涨幅温和 + 位置不高）</h3>
  <table class="grid"><thead><tr><th>板块</th><th>类型</th><th>量比</th><th>5日%</th><th>10日%</th>
   <th>20日%</th><th>5日均额(亿)</th><th>龙虎榜净额</th><th>机构净额</th><th></th></tr></thead>
   <tbody>{_sec_table(st.get('ambush') or [], 'ambush')}</tbody></table>
 </div>
 <div>
  <h3>🟩 资金流出警示（放量下跌 / 高位放量滞涨）</h3>
  <table class="grid"><thead><tr><th>板块</th><th>类型</th><th>量比</th><th>5日%</th><th>10日%</th>
   <th>20日%</th><th>5日均额(亿)</th><th>龙虎榜净额</th><th>机构净额</th><th></th></tr></thead>
   <tbody>{_sec_table(st.get('outflow') or [], 'outflow')}</tbody></table>
 </div>
</div>

<div class="cols">
 <div>
  <h3>💰 龙虎榜概念资金 · 净买入 TOP</h3>
  <table class="grid"><thead><tr><th>概念</th><th>净买入</th><th>机构净额(亿)</th><th>上榜个股</th></tr></thead>
   <tbody>{concept_rows(cf.get('inflow') or [])}</tbody></table>
 </div>
 <div>
  <h3>📉 龙虎榜概念资金 · 净卖出 TOP</h3>
  <table class="grid"><thead><tr><th>概念</th><th>净卖出</th><th>机构净额(亿)</th><th>上榜个股</th></tr></thead>
   <tbody>{concept_rows(cf.get('outflow') or [], neg=True)}</tbody></table>
 </div>
</div>

</div><!-- /sf-list -->

<div class="sf-panel" id="sf-chart" style="display:none">
<h3>📊 柱状图（零依赖 CSS 绘制）</h3>

<div class="cols">
 <div>
  <div class="qsub">💰 龙虎榜概念资金 · 净买入（右／红）vs 净卖出（左／绿），单位亿元</div>
  {charts['flow']}
 </div>
 <div>
  <div class="qsub">📊 板块量比（近5日均额 / 近20日均额）· 橙色虚线 = 潜伏阈值 {_num(charts['thr_val'], 2)}</div>
  {charts['vol']}
 </div>
</div>

<h3>📉 板块 5 日涨跌幅对比（潜伏 vs 流出，%）</h3>
{charts['mov']}
</div>

<div class="sf-panel" id="sf-quad" style="display:none">
<h3>🎯 资金共振四象限（龙虎榜真实资金 × 板块量价）</h3>
{quad_html}
</div>

<div class="sf-panel" id="sf-pen" style="display:none">
{'<h3>🔬 板块成分股穿透（资金流入个股）</h3>' + "".join(pen_html) if pen_html else '<h3>🔬 成分股穿透</h3><div class="qsub">本次运行未生成穿透明细（可用 --no-penetrate 关闭）。</div>'}
</div>

<div class="sf-panel" id="sf-emo" style="display:none">
<h3>🌡️ 情绪与题材</h3>
<table class="grid"><thead><tr><th>指标</th><th>数值</th><th>说明</th></tr></thead><tbody>
 <tr><td class="nm">涨停家数</td><td>{_esc(em.get('limit_up', '-'))}</td><td class="dim">全市场（含各板）</td></tr>
 <tr><td class="nm">炸板 / 跌停</td><td>{_esc(em.get('limit_break', '-'))} / {_esc(em.get('limit_down', '-'))}</td>
   <td class="dim">炸板率 {_esc(em.get('break_ratio_pct', '-'))}%</td></tr>
 <tr><td class="nm">连板梯队上限</td><td colspan="2" class="dim">{_esc((em.get('ladder') or {}).get('caps'))}</td></tr>
 <tr><td class="nm">涨停原因 TOP</td><td colspan="2">{reasons or '<span class="dim">无</span>'}</td></tr>
 <tr><td class="nm">封单额 TOP</td><td colspan="2">{seal or '<span class="dim">无</span>'}</td></tr>
</tbody></table>

<h3>🪜 连板天梯（近 10 日各档家数：2/3/4/5/6/7+）</h3>
<table class="grid"><thead><tr><th>日期</th><th>2板</th><th>3板</th><th>4板</th><th>5板</th><th>6板</th><th>7板+</th></tr></thead>
 <tbody>{ladder_rows or '<tr><td colspan="7" class="dim">无</td></tr>'}</tbody></table>
</div><!-- /sf-emo -->

<script>
function sfTab(id, btn){{
  document.querySelectorAll('.sf-panel').forEach(function(p){{ p.style.display='none'; }});
  document.querySelectorAll('.tabbtn').forEach(function(b){{ b.classList.remove('on'); }});
  var el = document.getElementById('sf-' + id);
  if (el) el.style.display = '';
  if (btn) btn.classList.add('on');
  try {{ localStorage.setItem('sfTab', id); }} catch(e) {{}}
}}
document.addEventListener('DOMContentLoaded', function(){{
  var t = 'list';
  try {{ t = localStorage.getItem('sfTab') || 'list'; }} catch(e) {{}}
  var b = document.querySelector('.tabbtn[data-t="' + t + '"]');
  sfTab(t, b || document.querySelector('.tabbtn'));
}});
</script>

<footer>生成 {_esc(now_str())} ｜ 妖股低吸雷达 · 板块资金矩阵模块 ｜ 仅供研究，非投资建议</footer>
</div></body></html>"""


# ------------------------------------------------------------------ CLI
def main() -> int:
    ap = argparse.ArgumentParser(description="板块资金矩阵（同花顺 CLI 数据源）")
    ap.add_argument("--config", default=str(BASE / "config.json"))
    ap.add_argument("--db", default=None)
    ap.add_argument("--once", action="store_true", help="跑一轮并落盘（默认行为）")
    ap.add_argument("--as-of", default=None, metavar="YYYY-MM-DD", help="指定 T 日")
    ap.add_argument("--top-n", type=int, default=None, help="覆盖量价扫描板块数")
    ap.add_argument("--refresh", action="store_true", help="忽略当日缓存强制重算")
    ap.add_argument("--no-penetrate", action="store_true", help="跳过成分股穿透")
    ap.add_argument("--recheck", action="store_true", help="与历史快照对比复核")
    ap.add_argument("--prev", default=None, metavar="YYYY-MM-DD", help="复核基准日快照")
    args = ap.parse_args()

    cfg = {}
    try:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    except Exception:
        pass
    sf_cfg = dict(cfg.get("sector_flow") or {})
    if args.top_n:
        sf_cfg["scan_top_n"] = args.top_n
    cache_dir = BASE / cfg.get("cache_dir", "output")
    hs = HithinkSource(db_path=args.db or str(BASE / cfg.get("db_path", "data/market.duckdb")),
                       cache_dir=str(cache_dir))
    eng = SectorFlowEngine(sf_cfg, hs=hs, cache_dir=cache_dir)

    if args.recheck:
        prev = args.prev or ""
        if not prev:
            snaps = sorted(p.name for p in cache_dir.glob("sector_flow_2*.json"))
            if not snaps:
                print("[错误] 没有历史快照可用于复核（先跑一次 --once 生成）")
                return 1
            prev = snaps[-2].split("sector_flow_")[1].split(".json")[0] if len(snaps) > 1 \
                else snaps[-1].split("sector_flow_")[1].split(".json")[0]
        try:
            rep = eng.recheck(prev, anchor=args.as_of)
        except FileNotFoundError as e:
            print(f"[错误] {e}")
            return 1
        print(render_recheck_md(rep))
        for f in rep.get("files", []):
            print(f"[文件] 已写 {f}")
        return 0

    st = eng.run(anchor=args.as_of, force=args.refresh, do_penetrate=not args.no_penetrate)
    eng.save(st)
    stt = st.get("stats") or {}
    print(f"[板块资金] T={st.get('trade_date')} 扫描{stt.get('scan')} 潜伏{stt.get('ambush')} "
          f"流出{stt.get('outflow')} 强势{stt.get('strong')} 弱势{stt.get('weak')} "
          f"耗时{st.get('elapsed_sec')}s", flush=True)
    for m in (st.get("ambush") or [])[:8]:
        print(f"   🟥 潜伏 {m['name']:<12s} 量比{m.get('vol_ratio')} 5日{m.get('ret5')}% "
              f"10日{m.get('ret10')}%" + ("  [龙虎榜共振]" if m.get("resonance") else ""), flush=True)
    for m in (st.get("outflow") or [])[:8]:
        print(f"   🟩 流出 {m['name']:<12s} 量比{m.get('vol_ratio')} 5日{m.get('ret5')}% "
              f"20日{m.get('ret20')}%", flush=True)
    if st.get("errors"):
        print(f"[提示] {st['errors'][-1]}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
