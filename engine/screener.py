# -*- coding: utf-8 -*-
"""
screener.py —— 妖股低吸选股工具（主程序 v1.1）
  - 交易时段自动按阶段(盘前/竞价/连续竞价/午休/收盘)调度轮询
  - C1~C4 基于 T-1/T-2 本地日线全市场扫描（候选池带 JSON 缓存，跨进程复用）
  - C5 实时校验 T 日开盘涨跌幅（同花顺快照→东财/腾讯降级）
  - P1 增强：T-1 涨停池质量标签(连板/封板时间/封单/题材) + 市场情绪 + 评分排序
  - --as-of 支持用本地历史K线回放任意交易日

用法：
  python -X utf8 screener.py                   # 循环运行（默认30s，看板 http://127.0.0.1:8321）
  python -X utf8 screener.py --once            # 只扫一轮（今日/最近交易日）
  python -X utf8 screener.py --once --as-of 2026-09-08   # 回放 09-08（C5 用当日真实开盘）
  python -X utf8 screener.py --refresh-pool     # 强制重算候选池(忽略缓存)
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # 无 tzdata 时退化为本地时区
    TZ = None

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from strategy import (Candidate, CycleResult, DailyBar, apply_cond5,  # noqa: E402
                      apply_trigger, evaluate_limit_break, evaluate_sector_lead,
                      evaluate_trend_pullback,
                      STRATEGIES, strategy_config, strategy_meta,
                      enrich_with_limit_pool, evaluate_stock, execution_state,
                      intraday_flags, market_filter_state)
from datasource.base import SourceError  # noqa: E402
from datasource.hithink_source import HithinkSource  # noqa: E402
from datasource import fallback_sources  # noqa: E402
from notifier import Notifier  # noqa: E402
from web import hit_ledger  # noqa: E402

try:  # v1.4 板块资金矩阵（可选模块，缺失时主流程不受影响）
    from sector_flow import SectorFlowEngine, render_recheck_md  # noqa: E402
except Exception:  # pragma: no cover
    SectorFlowEngine = None      # type: ignore
    render_recheck_md = None     # type: ignore

BOLD = "\033[1m"; DIM = "\033[2m"; RESET = "\033[0m"
RED = "\033[91m"; YELLOW = "\033[93m"; CYAN = "\033[96m"
GREEN = "\033[92m"          # 承接确认 / 数据就绪提示用；此前漏定义，跑到就抛 NameError


def now_str() -> str:
    return dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S") if TZ else dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def now_local() -> dt.datetime:
    return dt.datetime.now(TZ) if TZ else dt.datetime.now()


SOUND_MODES = ("off", "soft", "standard", "alert")


def normalize_sound_mode(mode) -> str:
    s = str(mode or "standard").strip().lower()
    return s if s in SOUND_MODES else "standard"


def beep(ok: bool = True, mode: str = "standard"):
    mode = normalize_sound_mode(mode)
    if mode == "off":
        return
    if mode == "soft":
        pattern = [(660, 170)] if ok else [(520, 190)]
    elif mode == "alert":
        pattern = [(900, 130), (1300, 130), (1800, 220)] if ok else [(700, 150), (500, 150), (700, 180)]
    else:
        pattern = [(1200, 200), (1600, 200)] if ok else [(900, 150)]
    if sys.platform == "win32":
        try:
            import winsound
            for freq, ms in pattern:
                winsound.Beep(freq, ms)
        except Exception:
            pass
    else:
        print("\a", end="", flush=True)


def phase_of(engine: "ScreenerEngine", now: dt.datetime, interval: int):
    """返回 (阶段名, 是否执行轮询, 休眠秒)。"""
    if engine.offline:
        return "回放", True, 5
    tday = now.strftime("%Y-%m-%d")
    if tday != engine.t_date:
        return "非交易日", False, 120
    hhmm = now.strftime("%H:%M")
    if hhmm < "08:45":
        return "盘前静默", False, 120
    if hhmm < "09:15":
        return "盘前准备", False, 30
    if hhmm < "09:30":
        return "集合竞价", True, 10
    if hhmm < "11:30":
        return "连续竞价", True, interval
    if hhmm < "13:00":
        return "午间休市", False, 120
    if hhmm < "15:00":
        return "连续竞价", True, interval
    return "已收盘", False, 300


class ScreenerEngine:
    def __init__(self, cfg: dict, db_path: Optional[str] = None, cache_dir: str = "output",
                 config_path: Optional[str] = None):
        self.cfg = cfg
        self.strat = strategy_config(cfg.get("strategy"))
        self.config_path = Path(config_path).resolve() if config_path else None
        self.sound_mode = normalize_sound_mode(cfg.get("sound_mode", "standard"))
        self.sound_enabled = bool(cfg.get("sound", True)) and self.sound_mode != "off"
        self.sound_cli_disabled = False
        self.cache_dir = BASE / cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cfg_db = cfg.get("db_path", "data/market.duckdb")
        db_abs = Path(db_path).resolve() if db_path else (BASE / cfg_db).resolve()
        self.db_path = str(db_abs)
        self.hs = HithinkSource(db_path=str(self.db_path), cache_dir=str(self.cache_dir))
        self.priority = cfg.get("data_source_priority", ["hithink", "eastmoney", "tencent", "netease"])

        self.name_map: Dict[str, str] = {}
        self.calendar: List[str] = []          # 升序 YYYY-MM-DD
        self.t_date = ""; self.t1_date = ""; self.t2_date = ""
        self.pool: List[Candidate] = []          # 低吸反包（兼容既有逻辑）
        self.pools: dict = {}                    # {策略id: [Candidate]} 全策略
        self.strategy_hits: dict = {}            # {策略id: [命中记录]}
        self._strat_hit_sets: dict = {}          # {策略id: set(代码)} 去重
        self.pool_notes: dict = {}               # {策略id: 不可用原因}
        self.pool_key = ""
        self.offline = False                   # 回放模式（as-of）
        self.cycle_no = 0
        self.hits: List[dict] = []
        self.hit_code_set = set()
        self.deep_hits: List[dict] = []      # 深水低吸(7~10%)命中时间线
        self.deep_code_set = set()
        mr = self.strat.get("main_open_pct_range") or [-7.0, -3.0]
        self.main_range = [float(mr[0]), float(mr[1])] if mr and len(mr) == 2 else None
        dr = self.strat.get("deep_open_pct_range") or [-10.0, -7.0]
        self.deep_range = [float(dr[0]), float(dr[1])] if dr and len(dr) == 2 else None
        self.watch: Dict[str, dict] = {}       # code -> {'confirm','broken'}
        self.events: List[dict] = []           # 承接/走弱事件（含离线回放）
        self._last_event_count = 0
        self.errors: List[str] = []
        self.source_label = ""
        self.sentiment: dict = {}
        self.market_filter_cfg = dict(cfg.get("market_filter") or {})
        self.market_filter = {"risk_off": False, "reasons": [], "label": "正常"}
        self.auto_sync_day = ""
        self.data_ready = True            # T-1 数据是否就绪（未就绪时看板保持在线并自动重试同步）
        self.notify = Notifier(cfg.get("notify"))
        self.state: dict = {}
        self._lock = threading.Lock()
        self._pool_lock = threading.RLock()
        # ---- v1.4 板块资金矩阵（后台线程刷新，不阻塞主轮询） ----
        self.sf_cfg = dict(cfg.get("sector_flow") or {})
        self.sector = None
        self._sf_state: dict = {}
        self._sf_thread: Optional[threading.Thread] = None
        if SectorFlowEngine and self.sf_cfg.get("enabled", True):
            sfc = dict(self.sf_cfg)
            sfc.setdefault("exclude_st", bool(cfg.get("exclude_st", True)))
            try:
                self.sector = SectorFlowEngine(sfc, hs=self.hs, cache_dir=self.cache_dir)
            except Exception as e:
                print(f"[警告] 板块资金模块初始化失败: {e}", flush=True)

    # ------------------------------------------------------------ 基础数据
    def load_calendar(self) -> None:
        try:
            self.calendar = self.hs.trading_calendar()
        except SourceError as e:
            print(f"[警告] 交易日历获取失败({e})，退回本地库日期推断")
            self.calendar = self.hs.local_distinct_dates()

    def load_symbols(self) -> None:
        try:
            syms = self.hs.fetch_symbols(exchanges=self.cfg.get("exchanges", ["SH", "SZ"]))
            self.name_map = {k: v.name for k, v in syms.items()}
        except SourceError as e:
            print(f"[警告] 同花顺名称表获取失败({e})，ST 过滤退化为代码规则(仅剔除北交所)")
            self.name_map = {}

    def resolve_dates(self, as_of: Optional[str] = None) -> bool:
        """确定 T / T-1 / T-2。默认 T=今天(交易日历内)；as_of 指定回放日期。"""
        if as_of:
            if as_of not in self.calendar:
                return False
            self.t_date = as_of
            self.offline = True
        else:
            today = (dt.datetime.now(TZ).date() if TZ else dt.date.today()).isoformat()
            self.t_date = today if today in self.calendar else \
                ([d for d in self.calendar if d < today][-1] if [d for d in self.calendar if d < today] else today)
            self.offline = False
        idx = self.calendar.index(self.t_date) if self.t_date in self.calendar else -1
        if idx < 2:
            return False
        self.t1_date = self.calendar[idx - 1]
        self.t2_date = self.calendar[idx - 2]
        return True

    def local_max_date(self) -> Optional[str]:
        dates = self.hs.local_distinct_dates()
        return dates[-1] if dates else None

    def local_max_date_safe(self) -> Optional[str]:
        """读本地库最新日期；库被占用/CLI 异常时返回 None 而不是抛异常（避免进程崩溃）。"""
        try:
            return self.local_max_date()
        except SourceError as e:
            msg = f"{now_str()} 本地库读取失败: {e}"
            if msg not in self.errors[-3:]:
                self.errors.append(msg)
            return None

    def data_is_ready(self) -> bool:
        if self.offline:
            return True
        mx = self.local_max_date_safe()
        return bool(mx and mx >= self.t1_date)

    def ensure_local_data(self, sync_timeout: int = 1800) -> bool:
        mx = self.local_max_date_safe()
        if mx and mx >= self.t1_date:
            return True
        print(f"[数据] 本地库最新 {mx}，T-1={self.t1_date}，缺少数据，尝试增量同步…", flush=True)
        try:
            from datasource.hithink_source import _cli
            _cli(["--db", str(self.db_path), "data", "sync"], timeout=sync_timeout)
        except Exception as e:
            print(f"[数据] 同步失败（稍后自动重试）：{e}", flush=True)
            return False
        return self.data_is_ready()

    # ------------------------------------------------------------ 候选池 C1~C4
    def _pool_cache_path(self) -> Path:
        return self.cache_dir / f"pool_{self.t1_date}.json"

    def _pool_bar_window(self):
        """返回构建策略池所需的本地日线窗口；数据未覆盖 T-1 时返回 None。"""
        ndays = max(int(self.strat.get("high_ndays", 30)), 65)  # 趋势回踩需 MA60 + 回调窗口
        dates = [d for d in self.hs.local_distinct_dates(until=self.t1_date)]
        if not dates or dates[-1] < self.t1_date:
            return None
        start = dates[max(0, len(dates) - (ndays + 15))]  # 45个交易日窗口，容忍停牌
        return start, self.t1_date

    def _load_market_bars(self, reuse_csv: bool = False):
        """读取全市场窗口日线。后台刷新 S3 时优先复用同日 CSV，避免重复查 DuckDB。"""
        window = self._pool_bar_window()
        if not window:
            return None
        start, end = window
        csv_file = self.cache_dir / f"bars_{start}_{end}.csv"
        if reuse_csv and csv_file.exists():
            return self.hs._parse_bars_csv(csv_file)
        return self.hs.local_bar_rows(start, end)

    def _write_pool_cache(self) -> None:
        """原子写入多策略候选池缓存，避免后台刷新时留下半截 JSON。"""
        cache = self._pool_cache_path()
        tmp = cache.with_name(cache.name + ".tmp")
        tmp.write_text(json.dumps(
            {"t1_date": self.t1_date,
             "candidates": [c.to_dict() for c in self.pool],
             "pools": {k: [c.to_dict() for c in v] for k, v in self.pools.items()}},
            ensure_ascii=False), encoding="utf-8")
        tmp.replace(cache)

    def compute_pool(self, force: bool = False) -> bool:
        """构建 C1~C4 候选池。有当日缓存则直接复用（除非 force）。返回是否有池。"""
        if force:
            # 强制重算期间先撤销“已就绪”标记，阻止后台 S3 刷新把半成品写回缓存。
            with self._pool_lock:
                self.pool_key = ""
            self.pool = []
            self.pools = {}
        elif self.pool and self.pool_key == self.t1_date:
            return True
        cache = self._pool_cache_path()
        if not force and cache.exists():
            try:
                data = json.loads(cache.read_text(encoding="utf-8"))
                if (data.get("t1_date") == self.t1_date and data.get("pools") is not None
                        and "trend_pullback" in (data.get("pools") or {})):
                    self.pool = [Candidate(**e) for e in data.get("candidates", [])]
                    self.pools = {k: [Candidate(**e) for e in v]
                                  for k, v in (data.get("pools") or {}).items()}
                    self.pools.setdefault("low_open", self.pool)
                    self._reset_day_state()
                    print(f"[缓存] 候选池 {len(self.pool)} 只（三策略共 {sum(len(v) for v in self.pools.values())} 只）"
                          f"来自 {cache.name}", flush=True)
                    self.refresh_pool_tags()
                    with self._pool_lock:
                        self.pool_key = self.t1_date
                    # 后台资金线程若已先完成，立即用最新 S3 状态覆盖缓存中的旧结果。
                    if self._sector_flow_ready():
                        self._rebuild_sector_lead_pool()
                    return True
                if data.get("t1_date") == self.t1_date:
                    print("[缓存] 旧格式缓存（无趋势回踩池），重新扫描", flush=True)
            except Exception as e:
                print(f"[警告] 候选池缓存读取失败({e})，重新扫描", flush=True)
        # 全市场扫描窗口
        window = self._pool_bar_window()
        if window is None:
            print(f"[数据] 本地库尚无 T-1({self.t1_date}) 日线，请先 data sync", flush=True)
            return False
        start, end = window
        print(f"[扫描] 拉取本地日线 {start} ~ {end} …", flush=True)
        bars_map = self.hs.local_bar_rows(start, end)
        self.pool = []
        missing_name = 0
        for thscode, rows in bars_map.items():
            if thscode not in self.name_map:
                missing_name += 1
                continue
            name = self.name_map.get(thscode, thscode)
            bars = [DailyBar(date=r.date, open=r.open, high=r.high, low=r.low,
                             close=r.close, volume=r.volume, amount=r.amount) for r in rows]
            cand = evaluate_stock(
                bars, thscode, name, self.t1_date, self.t2_date, self.strat,
                exclude_st=bool(self.cfg.get("exclude_st", True)),
                exclude_bj=bool(self.cfg.get("exclude_bj", True)),
            )
            if cand:
                self.pool.append(cand)
        if missing_name:
            print(f"[提示] {missing_name} 只不在沪深名称表内，已跳过(含北交所)", flush=True)
        self._reset_day_state()
        self.refresh_pool_tags()
        self.pools = {"low_open": self.pool}
        self._build_extra_pools(bars_map)
        with self._pool_lock:
            self.pool_key = self.t1_date
            self._write_pool_cache()
        self._write_pool_csv()
        print(f"[结果] C1~C4 候选 {len(self.pool)} 只 (T-1={self.t1_date})", flush=True)
        for c in self.pool[:20]:
            col = c.continue_text or ("涨停" if c.t1_limitup else "大涨")
            print(f"   {c.thscode:11s} {c.name:<8s} 评分{c.score:>5.1f} {col:>4}"
                  f"{c.limit_up_time:>6} 封单{c.seal_money_yi if c.seal_money_yi is not None else 0:>6.1f}亿 "
                  f"T-1涨幅{c.t1_pct:+.2f}% 额{c.t1_amount_yi:.1f}亿 量比{c.volume_ratio:.2f}", flush=True)
        return True

    def _bars_from_rows(self, rows) -> list:
        return [DailyBar(date=r.date, open=r.open, high=r.high, low=r.low,
                         close=r.close, volume=r.volume, amount=r.amount) for r in rows]

    def _build_extra_pools(self, bars_map) -> None:
        """构建「炸板回封」与「板块资金先行」两个策略池（复用同一次全市场日线）。

        任一策略的数据源不可用时，池留空并把原因记在 self.pool_notes 里，
        页面据此显示「该策略数据暂不可用」，而不是显示 0 只当作"没机会"。
        """
        self._build_limit_break_pool(bars_map)
        self._build_trend_pullback_pool(bars_map)
        self._build_sector_lead_pool(bars_map)

    def _build_limit_break_pool(self, bars_map) -> None:
        notes = getattr(self, "pool_notes", None)
        if notes is None:
            notes = self.pool_notes = {}
        excl_st = bool(self.cfg.get("exclude_st", True))
        excl_bj = bool(self.cfg.get("exclude_bj", True))
        pool = []
        try:
            bk = self.hs.limit_break_pool_map(self.t1_date)
        except SourceError as e:
            bk = {}
            notes["limit_break"] = f"炸板池获取失败：{e}"
        for code, info in bk.items():
            rows = bars_map.get(code)
            name = self.name_map.get(code)
            if not rows or not name:
                continue
            cand = evaluate_limit_break(
                self._bars_from_rows(rows), code, name, self.t1_date, self.t2_date,
                self.strat, break_info=info, exclude_st=excl_st, exclude_bj=excl_bj)
            if cand:
                pool.append(cand)
        pool.sort(key=lambda c: (c.t1_pct, c.t1_amount_yi), reverse=True)
        self.pools["limit_break"] = pool
        if bk:
            notes.pop("limit_break", None)
            print(f"[策略] 炸板回封：炸板池 {len(bk)} 只 → 候选 {len(pool)} 只", flush=True)

    def _sector_flow_ready(self) -> bool:
        sf = getattr(self, "_sf_state", None) or {}
        return isinstance(sf.get("resonance"), dict)

    def _build_trend_pullback_pool(self, bars_map) -> None:
        excl_st = bool(self.cfg.get("exclude_st", True))
        excl_bj = bool(self.cfg.get("exclude_bj", True))
        pool = []
        for code, rows in bars_map.items():
            name = self.name_map.get(code)
            if not rows or not name:
                continue
            cand = evaluate_trend_pullback(
                self._bars_from_rows(rows), code, name, self.t1_date, self.t2_date,
                self.strat, exclude_st=excl_st, exclude_bj=excl_bj)
            if cand:
                pool.append(cand)
        pool.sort(key=lambda c: (c.score, c.t1_amount_yi), reverse=True)
        self.pools["trend_pullback"] = pool
        if pool:
            print(f"[策略] 趋势回踩：候选 {len(pool)} 只", flush=True)

    def _build_sector_lead_pool(self, bars_map) -> None:
        """用当前资金先行象限重建 S3 候选池；未就绪时保留原因而不冒充空结果。"""
        notes = getattr(self, "pool_notes", None)
        if notes is None:
            notes = self.pool_notes = {}
        excl_st = bool(self.cfg.get("exclude_st", True))
        excl_bj = bool(self.cfg.get("exclude_bj", True))
        sf = getattr(self, "_sf_state", None) or {}
        if not isinstance(sf.get("resonance"), dict):
            notes["sector_lead"] = "板块资金矩阵尚未就绪（等后台扫描完成）"
            self.pools.setdefault("sector_lead", [])
            return

        pool3 = []
        res = (sf.get("resonance") or {}).get("q2") or []      # q2 = 资金先行
        pen = sf.get("penetration") or {}
        # 「资金先行」板块的个股映射：优先用 penetration（字段更全），
        # 但 penetration 只覆盖 Top N 板块，可能与 q2 零交集 —— 那就退回 q2 自带的个股名反查代码。
        rev_name = {}
        for code, nm in self.name_map.items():
            if nm:
                rev_name.setdefault(nm, code)
        seen, seeded, unresolved = set(), 0, 0
        for sec in res:
            sname = sec.get("name") or ""
            codes_sec = [r.get("thscode") for r in (pen.get(sname) or []) if r.get("thscode")]
            if not codes_sec:
                codes_sec = []
                for nm in (sec.get("names") or []):
                    code = rev_name.get(nm)
                    if code:
                        codes_sec.append(code)
                    else:
                        unresolved += 1
            for code in codes_sec:
                if code in seen:
                    continue
                seeded += 1
                bars = bars_map.get(code)
                name = self.name_map.get(code)
                if not bars or not name:
                    continue
                cand = evaluate_sector_lead(
                    self._bars_from_rows(bars), code, name, self.t1_date, self.t2_date,
                    self.strat, sector_name=sname, sector_info=sec,
                    exclude_st=excl_st, exclude_bj=excl_bj)
                if cand:
                    seen.add(code)
                    pool3.append(cand)
        pool3.sort(key=lambda c: c.t1_pct, reverse=True)
        self.pools["sector_lead"] = pool3
        notes.pop("sector_lead", None)
        print(f"[策略] 板块资金先行：资金先行板块 {len(res)} 个 / 映射个股 {seeded} 只"
              f"（未识别名字 {unresolved}）→ 候选 {len(pool3)} 只", flush=True)

    def _rebuild_sector_lead_pool(self) -> bool:
        """资金线程就绪/刷新后重建 S3 池并原子回写缓存。"""
        if not self._sector_flow_ready():
            return False
        with self._pool_lock:
            if self.pool_key != self.t1_date or not self.t1_date:
                return False
        try:
            bars_map = self._load_market_bars(reuse_csv=True)
        except Exception as e:  # noqa: BLE001 - 后台刷新失败不能拖垮主循环
            self.pool_notes["sector_lead"] = f"板块候选池刷新失败：{type(e).__name__}: {e}"
            return False
        if not bars_map:
            self.pool_notes["sector_lead"] = "本地日线尚未覆盖 T-1，板块候选池等待重试"
            return False
        with self._pool_lock:
            if self.pool_key != self.t1_date:
                return False
            self._build_sector_lead_pool(bars_map)
            self._write_pool_cache()
        if getattr(self, "state", None):
            with self._lock:
                self.state["strategies"] = self._strategy_state()
                self.state["sector_flow"] = self.sector_state_min()
        return True

    def _apply_sector_flow_state(self, st: dict) -> bool:
        """写入后台扫描结果，并触发 S3 策略池重建与看板状态同步。"""
        with self._lock:
            self._sf_state = st
            if self.state:
                self.state["sector_flow"] = self.sector_state_min()
        return self._rebuild_sector_lead_pool()

    def refresh_pool_tags(self) -> None:
        """合并 T-1 涨停池标签(连板/封板/题材/封单)并评分排序；接口失败则静默降级。"""
        try:
            lu = self.hs.limit_up_pool_map(self.t1_date, want_codes={c.thscode for c in self.pool})
            enrich_with_limit_pool(self.pool, lu)
            if lu:
                print(f"[标签] 已合并同花顺 T-1({self.t1_date}) 涨停池明细 {len(lu)} 条", flush=True)
        except SourceError as e:
            print(f"[警告] T-1 涨停池标签获取失败({e})，候选无标签/评分", flush=True)
            enrich_with_limit_pool(self.pool, {})
        self.pool.sort(key=lambda c: (c.score, c.t1_pct), reverse=True)

    def _write_pool_csv(self) -> None:
        f = self.cache_dir / f"pool_{self.t1_date}.csv"
        with open(f, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["thscode", "name", "board", "score", "t1_pct", "t1_limitup",
                        "continue_text", "limit_up_time", "seal_money_yi", "t1_amount_yi",
                        "volume_ratio", "high30_margin_pct", "limit_up_reason"])
            for c in self.pool:
                w.writerow([c.thscode, c.name, c.board, c.score, c.t1_pct, c.t1_limitup,
                            c.continue_text, c.limit_up_time, c.seal_money_yi, c.t1_amount_yi,
                            c.volume_ratio, c.high30_margin_pct, c.limit_up_reason])
        print(f"[文件] 候选池已写 {f}", flush=True)

    # ------------------------------------------------------------ 情绪
    def maybe_sentiment(self, force: bool = False) -> dict:
        if self.offline:
            return {}
        ttl = int(self.cfg.get("sentiment_refresh_seconds", 60))
        if force or not self.sentiment or (time.time() - self.sentiment.get("ts", 0)) > ttl:
            try:
                self.sentiment = self.hs.today_sentiment()
            except SourceError:
                pass
        return self.sentiment

    # ------------------------------------------------------------ 板块资金矩阵(v1.4)
    def sector_anchor(self) -> str:
        """锚定日：今天非交易日或已收盘(>=15:05)用 T 日；盘中用 T-1（保证涨停池/龙虎榜完整）。"""
        now = now_local()
        today = now.strftime("%Y-%m-%d")
        if today != self.t_date:
            return self.t_date                      # 周末/节假日：T 日即最近完整交易日
        if (now.hour * 60 + now.minute) >= 15 * 60 + 5:
            return self.t_date                      # 已收盘：T 日数据完整
        return self.t1_date or self.t_date          # 盘中：用 T-1

    def start_sector_flow(self) -> None:
        if not self.sector or self._sf_thread:
            return
        self._sf_thread = threading.Thread(target=self._sf_loop, name="sector-flow", daemon=True)
        self._sf_thread.start()

    def _sf_loop(self) -> None:
        interval = max(60, int(self.sf_cfg.get("light_refresh_seconds", 300)))
        while True:
            try:
                if self.offline:
                    time.sleep(interval)
                    continue
                anchor = self.sector_anchor()
                st = self.sector.run(anchor=anchor)
                self.sector.save(st, quiet=True)
                # 将扫描结果同步到看板，并重建依赖资金象限的 S3 候选池。
                self._apply_sector_flow_state(st)
                # 非交易日主循环不跑 one_cycle，这里主动落一次快照，保证 latest.html 含板块数据
                try:
                    from web.dashboard import save_snapshot_html
                    with self._lock:
                        cur = dict(self.state)
                    if cur:
                        (self.cache_dir / "latest.html").write_text(save_snapshot_html(cur), encoding="utf-8")
                except Exception:
                    pass
                em = st.get("emotion") or {}
                print(f"[板块资金] {anchor} 扫描{st.get('scan_count')} 潜伏{len(st.get('ambush') or [])} "
                      f"流出{len(st.get('outflow') or [])} 弱势{len(st.get('weak') or [])} "
                      f"涨停{em.get('limit_up', '-')} 耗时{st.get('elapsed_sec')}s", flush=True)
            except Exception as e:
                print(f"[警告] 板块资金刷新异常: {e}", flush=True)
            time.sleep(interval)

    def _strategy_state(self) -> List[dict]:
        """页面渲染用的三策略状态：注册表文案 + 各自候选池 + 命中 + 不可用原因。"""
        pools = self.pools if self.pools else {"low_open": self.pool}
        notes = getattr(self, "pool_notes", {}) or {}
        out = []
        for meta in STRATEGIES:
            sid = meta.get("id")
            lst = pools.get(sid) or []
            if sid == "low_open":
                hits = self.hits                     # 复用既有命中时间线
            else:
                hits = (self.strategy_hits or {}).get(sid) or []
            out.append({
                "id": sid,
                "name": meta.get("name"),
                "logic": meta.get("logic"),
                "cond": meta.get("cond"),
                "trigger": meta.get("trigger"),
                "exit": meta.get("exit"),
                "data": meta.get("data"),
                "accent": meta.get("accent") or "",
                "validated": bool(meta.get("validated", True)),
                "evidence": meta.get("evidence") or "",
                "pool_size": len(lst),
                "hit_count": len(hits),
                "deep_count": len([c for c in lst if c.zone == "deep"]) if sid == "low_open" else 0,
                "confirm": sum(1 for c in lst if c.sig == "confirm"),
                "broken": sum(1 for c in lst if c.sig == "broken"),
                "unavailable": notes.get(sid) or "",
                "pool": [c.to_dict() for c in lst],
                "hits": list(hits[-30:]),
            })
        return out

    def sector_state_min(self) -> dict:
        """看板用精简状态（去掉 150 条 metrics 明细，控制 payload 体积）。"""
        st = dict(self._sf_state or {})
        st.pop("metrics", None)
        return st

    def recheck_sector_flow(self, prev_date: str) -> Optional[dict]:
        if not self.sector:
            return None
        return self.sector.recheck(prev_date, anchor=self.sector_anchor())

    # ------------------------------------------------------------ 实时/回放报价
    def _note_error(self, msg: str, key: str = "") -> None:
        """错误去重 + 限频：同一条错误 60 秒内只记一次，避免 30 秒轮询把同一个红字刷满。

        快照过期（FUYAO_5003）这类可恢复错误在 _run 里已经短退避重试过，
        真正走到这里说明重试也没拿到；此时仍然只记一条，别让页面看起来像挂了。
        """
        import time as _t
        now = _t.time()
        last = getattr(self, "_err_seen", None)
        if last is None:
            self._err_seen = {}
            last = self._err_seen
        k = key or msg[:60]
        if now - last.get(k, 0) < 60:
            return
        last[k] = now
        self.errors.append(f"{now_str()} {msg}")

    def _fetch_quotes(self, codes: List[str]) -> dict:
        err: Optional[Exception] = None
        try:
            q = self.hs.snapshots(codes)
            self.source_label = "同花顺"
            return q
        except SourceError as e:
            err = e
        # 主源失败：先试降级源。降级成功就只留一条软提示（不算错误），
        # 因为数据仍然可用，用户没必要看到红字。
        try:
            q = fallback_sources.fallback_quotes(self.priority, codes)
            self.source_label = "东财/腾讯(降级)"
            self._note_error(f"同花顺快照不可用，已切降级源（{type(err).__name__}）",
                             key="fallback-quotes")
            return q
        except SourceError as e2:
            self._note_error(f"行情快照获取失败（主源与降级源都失败）：{e2}", key="quotes-down")
            return {}

    def _offline_quotes(self, pool: List[Candidate]) -> dict:
        """回放模式：从本地K线取 T 日 open/close 作为 C5 依据。"""
        if not pool:
            return {}
        quoted = {}
        try:
            import csv as _csv
            # 用一次小窗口导出（T 日单日，全市场行数可控后按需过滤）
            key = f"bars_day_{self.t_date}"
            f = self.cache_dir / f"{key}.csv"
            sql = ("SELECT thscode, CAST(date AS VARCHAR) AS date, open, high, low, close, volume, amount "
                   f"FROM v_daily WHERE date = DATE '{self.t_date}' ORDER BY thscode")
            env = self.hs._run(self.hs._db_args() + ["db", "export", "--sql", sql,
                                                     "--output", str(f), "--file-format", "csv"])
            rows = {}
            with open(f, "r", encoding="utf-8-sig", newline="") as fh:
                for r in _csv.DictReader(fh):
                    rows[r["thscode"]] = r
            for c in pool:
                row = rows.get(c.thscode)
                if not row:
                    continue
                try:
                    quoted[c.thscode] = {
                        "open": float(row["open"]), "close": float(row["close"]),
                        "high": float(row["high"]), "low": float(row["low"]),
                    }
                except (TypeError, ValueError):
                    continue
        except SourceError as e:
            self.errors.append(f"{now_str()} 回放K线导出失败: {e}")
        return quoted

    def _collect_quotes(self):
        """统一报价行：离线=本地K线；在线=同花顺快照(+竞价)。返回 (rows, label, missing)。"""
        all_cands = self._all_candidates()
        if self.offline:
            raw = self._offline_quotes(all_cands)
            rows = {}
            for cand in all_cands:
                r = raw.get(cand.thscode)
                if not r:
                    continue
                prev = cand.t1_close
                lp = (r["close"] / prev - 1.0) * 100.0 if prev and prev > 0 else None
                rows[cand.thscode] = {"open": r["open"], "prev": prev,
                                      "last": r["close"], "pct": lp}
            return rows, "本地回放", len(all_cands) - len(raw)
        codes = [c.thscode for c in all_cands]
        qs = self._fetch_quotes(codes)
        hhmm = now_local().strftime("%H:%M")
        if "09:15" <= hhmm <= "09:35":
            auc = self.hs.auction_quotes(codes)
            for code, q in auc.items():
                qs.setdefault(code, q)
        rows = {code: {"open": q.open_price, "prev": q.prev_close,
                       "last": q.last_price, "pct": q.change_pct}
                for code, q in qs.items()}
        return rows, self.source_label, 0

    def _all_candidates(self) -> List[Candidate]:
        """所有策略池里的候选（去重，保持顺序）。"""
        pools = self.pools if self.pools else {"low_open": self.pool}
        out, seen = [], set()
        for lst in pools.values():
            for c in lst or []:
                if c.thscode not in seen:
                    seen.add(c.thscode)
                    out.append(c)
        return out

    def _record_strategy_hit(self, cand: Candidate, res: CycleResult,
                             beep_on_hit: bool, sid: str) -> None:
        """非低吸反包策略的命中记录（按策略分别累计、按代码去重）。"""
        if cand.blocked_reason or cand.execution_state == "pending":
            return
        sets = self._strat_hit_sets.setdefault(sid, set())
        if cand.thscode in sets:
            return
        sets.add(cand.thscode)
        now = now_str()
        cand.hit_time = now               # 写回候选，供详情弹窗显示
        rec = cand.to_dict()
        rec["hit_time"] = now
        rec["strategy"] = sid
        self.strategy_hits.setdefault(sid, []).append(rec)
        self._persist_hit(rec, sid)
        self._notify_strategy_hit(cand, sid)
        if self._beep_allowed(beep_on_hit):
            beep(True, mode=getattr(self, "sound_mode", "standard"))

    def _persist_hit(self, rec: dict, strategy: str, zone: str = "") -> None:
        try:
            row = dict(rec)
            row["strategy"] = strategy
            if strategy == "low_open":
                row["zone"] = zone or row.get("zone") or "main"
            hit_ledger.append_hit(self.cache_dir, row, self.t_date)
        except Exception as e:  # noqa: BLE001 - 账本写失败不能阻断实时信号
            self.errors.append(f"{now_str()} 命中账本写入失败: {e}")

    def _notify_strategy_hit(self, cand: Candidate, sid: str) -> None:
        notifier = getattr(self, "notify", None)
        if notifier is None or not notifier.enabled:
            return
        meta = strategy_meta(sid)
        op = f"{cand.open_pct:+.2f}%" if cand.open_pct is not None else "-"
        lp = f"{cand.last_pct:+.2f}%" if cand.last_pct is not None else "-"
        title = f"★{meta.get('name', sid)}命中 {cand.name}({cand.thscode}) 开盘{op}"
        text = (f"T-1 {cand.t1_pct:+.2f}% 成交额{cand.t1_amount_yi}亿\n"
                f"开盘价 {cand.open_price}，现价 {cand.last_price}（{lp}）")
        notifier.send("hit", title, text, code=cand.thscode)

    def _apply_zone(self, cand: Candidate) -> None:
        """命中区间归属：主栏 −7%~−3%，深水 −10%~−7%，合并区间仍为 −10%~−3%。"""
        if cand.open_pct is None:
            cand.zone, cand.hit = "", False
            return
        lo, hi = self.main_range or [-7.0, -3.0]
        if lo <= cand.open_pct <= hi:
            cand.zone, cand.hit = "main", True
            return
        if self.deep_range:
            dlo, dhi = self.deep_range
            if dlo <= cand.open_pct <= dhi:
                cand.zone, cand.hit = "deep", True
                return
        cand.zone, cand.hit = "", False

    def _execution_gate(self, cand: Candidate, quote: dict, sid: str) -> None:
        if not cand.hit:
            cand.execution_state = ""
            cand.blocked_reason = ""
            return
        cand.execution_state = execution_state(cand, quote.get("last"), self.strat)
        if self.market_filter.get("risk_off"):
            reasons = self.market_filter.get("reasons") or []
            cand.blocked_reason = "市场退潮过滤：" + "；".join(reasons)
            cand.execution_state = "blocked"
        else:
            cand.blocked_reason = ""

    def _record_zone_hit(self, cand: Candidate, res: CycleResult,
                         beep_on_hit: bool, zone: str) -> None:
        now = now_str()
        if cand.blocked_reason:
            cand.hit_since = None
            return
        if zone != "main" and cand.thscode in self.hit_code_set:
            self.hit_code_set.discard(cand.thscode)
        if zone != "deep" and cand.thscode in self.deep_code_set:
            self.deep_code_set.discard(cand.thscode)
        if zone not in ("main", "deep"):
            cand.hit_since = None
            return
        if zone == "main":
            if cand.thscode in self.hit_code_set:
                return
            self.hit_code_set.add(cand.thscode)
            cand.hit_time = now
            rec = cand.to_dict(); rec["hit_time"] = now
            self.hits.append(rec); res.new_hits.append(rec)
            self._append_alert_csv(rec, suffix="")
            self._persist_hit(rec, "low_open", "main")
            if self._beep_allowed(beep_on_hit):
                beep(True, mode=getattr(self, "sound_mode", "standard"))
            self._notify("hit", cand)
        else:
            if cand.thscode in self.deep_code_set:
                return
            self.deep_code_set.add(cand.thscode)
            rec = cand.to_dict(); rec["hit_time"] = now
            self.deep_hits.append(rec); res.deep_new.append(rec)
            self._append_alert_csv(rec, suffix="_deep")
            self._persist_hit(rec, "low_open", "deep")
            if self._beep_allowed(beep_on_hit):
                beep(True, mode=getattr(self, "sound_mode", "standard"))
            self._notify("hit", cand)
        cand.hit_since = now
        cand.alert_round = self.cycle_no

    def run_cycle(self, beep_on_hit: bool = True) -> CycleResult:
        self.cycle_no += 1
        res = CycleResult(ts=now_str(), t_date=self.t_date, t1_date=self.t1_date,
                          t2_date=self.t2_date, pool_size=len(self.pool))
        pools = self.pools if self.pools else {"low_open": self.pool}
        if not any(lst for lst in pools.values()):
            res.errors = list(self.errors[-3:])
            self._update_state(res)
            return res
        rows, label, missing = self._collect_quotes()
        self.source_label = label
        self.market_filter = market_filter_state(self.sentiment, self.market_filter_cfg)
        for sid, lst in pools.items():
            for cand in lst or []:
                q = rows.get(cand.thscode)
                if not q:
                    if sid == "low_open":       # 只有主策略缺数据才报错，避免刷屏
                        res.errors.append(f"{now_str()} {cand.thscode} 无实时数据")
                    continue
                if sid == "low_open":
                    apply_cond5(cand, open_price=q["open"], prev_close=q["prev"],
                                last_price=q["last"], last_pct=q["pct"],
                                cfg_strategy=self.strat)
                    if cand.open_price is None:
                        cand.open_pct = None
                    self._apply_zone(cand)
                    self._execution_gate(cand, q, sid)
                    self._record_zone_hit(cand, res, beep_on_hit, cand.zone)
                else:
                    apply_trigger(cand, open_price=q["open"], prev_close=q["prev"],
                                  last_price=q["last"], last_pct=q["pct"],
                                  cfg_strategy=self.strat, strategy_id=sid)
                    if cand.hit:
                        self._execution_gate(cand, q, sid)
                        if not cand.blocked_reason and cand.execution_state != "pending":
                            self._record_strategy_hit(cand, res, beep_on_hit, sid)
        if missing:
            self.errors.append(f"{now_str()} 回放缺 {missing} 只 T 日({self.t_date})K线(数据未覆盖该日)")
        for cand in self.pool:
            self._track_sig(cand)
        res.pool_list = [c.to_dict() for c in self.pool]
        res.hit_list = [c.to_dict() for c in self.pool if c.hit]
        res.errors = list(self.errors[-5:])
        self._update_state(res)
        return res

    def _beep_allowed(self, beep_on_hit: bool = True) -> bool:
        return bool(beep_on_hit and getattr(self, "sound_enabled", True)
                    and getattr(self, "sound_mode", "standard") != "off"
                    and not getattr(self, "sound_cli_disabled", False))

    def _persist_sound_config(self) -> None:
        cfg_path = getattr(self, "config_path", None)
        if cfg_path is None:
            return
        try:
            tmp = cfg_path.with_name(cfg_path.name + ".tmp")
            tmp.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8", newline="\n")
            tmp.replace(cfg_path)
        except Exception as e:  # noqa: BLE001
            self.errors.append(f"{now_str()} 声音设置保存失败: {e}")

    def set_sound_mode(self, mode: str) -> str:
        """切换 off/soft/standard/alert 并原子写回配置。"""
        mode = normalize_sound_mode(mode)
        if getattr(self, "sound_cli_disabled", False):
            mode = "off"
        with self._lock:
            self.sound_mode = mode
            self.sound_enabled = mode != "off"
            self.cfg["sound_mode"] = mode
            self.cfg["sound"] = self.sound_enabled
            if getattr(self, "state", None):
                self.state["sound"] = self.sound_enabled
                self.state["sound_mode"] = mode
        self._persist_sound_config()
        return mode

    def set_sound_enabled(self, enabled: bool) -> bool:
        """兼容旧 on/off API。"""
        cur = getattr(self, "sound_mode", "standard")
        mode = "off" if not enabled else (cur if cur != "off" else "standard")
        return self.set_sound_mode(mode) != "off"

    def _append_alert_csv(self, rec: dict, suffix: str = "") -> None:
        if not self.cfg.get("log_file", True):
            return
        f = self.cache_dir / f"alerts{suffix}_{self.t1_date}.csv"
        header = ["hit_time", "thscode", "name", "board", "score", "t1_pct", "t1_limitup",
                  "continue_text", "limit_up_time", "seal_money_yi", "t1_amount_yi",
                  "volume_ratio", "high30_margin_pct", "open_pct", "open_price",
                  "prev_close", "last_price", "last_pct"]
        new = not f.exists()
        with open(f, "a", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=header)
            if new:
                w.writeheader()
            w.writerow({k: rec.get(k) for k in header})

    def _reset_day_state(self) -> None:
        """换日/重算候选时重置日内状态机与事件游标。"""
        self.watch = {}
        self.hits = []
        self.deep_hits = []
        self.hit_code_set.clear()
        self.deep_code_set.clear()
        self.strategy_hits = {}
        self._strat_hit_sets = {}
        for c in self._all_candidates():
            c.sig = ""
            c.sig_since = None
            c.zone = ""
        self._last_event_count = len(self.events)
        self._restore_strategy_hits()

    def _restore_strategy_hits(self) -> None:
        """从统一账本恢复当日命中，避免进程重启后重复提醒或丢掉 S2/S3 记录。"""
        day = self.t_date or self.t1_date
        if not day:
            return
        for rec in hit_ledger.load_day(self.cache_dir, day):
            code = str(rec.get("thscode") or "").strip()
            if not code:
                continue
            sid = rec.get("strategy") or "low_open"
            if sid == "low_open":
                zone = rec.get("zone") or "main"
                if zone == "deep":
                    if code not in self.deep_code_set:
                        self.deep_code_set.add(code)
                        self.deep_hits.append(rec)
                elif code not in self.hit_code_set:
                    self.hit_code_set.add(code)
                    self.hits.append(rec)
            else:
                sets = self._strat_hit_sets.setdefault(sid, set())
                if code not in sets:
                    sets.add(code)
                    self.strategy_hits.setdefault(sid, []).append(rec)

    def _push_event(self, etype: str, cand: Candidate) -> None:
        rec = {"ts": now_str(), "type": etype, "thscode": cand.thscode, "name": cand.name,
               "open_pct": cand.open_pct, "last_pct": cand.last_pct, "last_price": cand.last_price}
        self.events.append(rec)
        self.events = self.events[-500:]
        try:
            f = self.cache_dir / f"events_{self.t1_date}.csv"
            new = not f.exists()
            with open(f, "a", newline="", encoding="utf-8-sig") as fh:
                w = csv.DictWriter(fh, fieldnames=["type", "ts", "thscode", "name",
                                                   "open_pct", "last_pct", "last_price"])
                if new:
                    w.writeheader()
                w.writerow(rec)
        except Exception:
            pass
        self._notify(etype, cand)
        if self.offline:
            print(f"[回放] {etype} {cand.name}({cand.thscode}) 现价{cand.last_price} 开盘{cand.open_price}", flush=True)
        elif etype == "confirm":
            print(f"{GREEN}✅ 承接确认 {cand.name}({cand.thscode}) 现价{cand.last_price} 收复开盘价 {cand.open_price}{RESET}",
                  flush=True)
            if self._beep_allowed(True):
                beep(True, mode=getattr(self, "sound_mode", "standard"))
        elif etype == "broken":
            print(f"{YELLOW}⚠ 走弱预警 {cand.name}({cand.thscode}) 现价{cand.last_price}"
                  f"({cand.last_pct:+.2f}% 较开盘再跌){RESET}", flush=True)
            if self._beep_allowed(True):
                beep(False, mode=getattr(self, "sound_mode", "standard"))

    def _track_sig(self, cand: Candidate) -> None:
        """P2 日内状态机：命中股在盘中按报价演变 承接确认/走弱预警。"""
        if not cand.hit:
            cand.sig = ""
            return
        cf, bk = intraday_flags(self.cfg.get("intraday"), cand.hit,
                                cand.open_price, cand.last_price, cand.last_pct)
        w = self.watch.setdefault(cand.thscode, {"confirm": False, "broken": False})
        if cf and not w["confirm"]:
            w["confirm"] = True
            self._push_event("confirm", cand)
        if bk and not w["broken"]:
            w["broken"] = True
            self._push_event("broken", cand)
        cand.sig = "confirm" if w["confirm"] else ("broken" if w["broken"] else "hit")
        if cand.sig_since is None:
            cand.sig_since = now_str()

    def _notify(self, etype: str, cand: Candidate) -> None:
        """命中/承接/走弱 → 推送（未配置渠道为空操作）。"""
        if not self.notify.enabled:
            return
        op = f"{cand.open_pct:+.2f}%" if cand.open_pct is not None else "-"
        lp = f"{cand.last_pct:+.2f}%" if cand.last_pct is not None else "-"
        if etype == "hit":
            tag = "💧深水低吸" if getattr(cand, "zone", "") == "deep" else "★低开命中"
            title = f"{tag} {cand.name}({cand.thscode}) 开盘{op}"
            text = (f"T-1 {cand.t1_pct:+.2f}% {cand.continue_text or '涨停/大涨'}，成交额{cand.t1_amount_yi}亿\n"
                    f"开盘价 {cand.open_price}，现价 {cand.last_price}（{lp}）")
        elif etype == "confirm":
            title = f"✅承接确认 {cand.name}({cand.thscode})"
            text = f"低开{op}后现价 {cand.last_price} 收复开盘价 {cand.open_price}（{lp}）"
        elif etype == "broken":
            title = f"⚠走弱预警 {cand.name}({cand.thscode})"
            text = f"低开{op}后现价 {cand.last_price}（{lp}），较开盘走弱"
        else:
            return
        self.notify.send(etype, title, text, code=cand.thscode)

    def _update_state(self, res: CycleResult, phase: str = "") -> None:
        ph = phase or getattr(self, "_phase", "") or ("回放" if self.offline else "")
        st = {
            "updated": res.ts, "cycle": self.cycle_no, "source": self.source_label,
            "phase": ph,
            "data_ready": bool(getattr(self, "data_ready", True)),
            "offline": self.offline,
            "t_date": self.t_date, "t1_date": self.t1_date, "t2_date": self.t2_date,
            "pool_size": res.pool_size, "interval": self.cfg.get("interval_seconds", 30),
            "sound": bool(getattr(self, "sound_enabled", True)
                          and not getattr(self, "sound_cli_disabled", False)),
            "sound_mode": getattr(self, "sound_mode", "standard"),
            "strategies": self._strategy_state(),
            # 口径说明：电脑端是本地全市场日线扫描，手机端只用 T-1 涨停池∪炸板池做种子，
            # 两边候选数量天然不同，页面要把来源标出来（见 mobile/live_mobile.py 同名键）
            "pool_source": "全市场日线扫描",
            "open_range": self.strat.get("t_open_pct_range", [-8, -5]),
            "sentiment": self.sentiment,
            "market_filter": self.market_filter,
            "sector_flow": self.sector_state_min(),
            "zones": {
                "main": self.main_range or [-7, -3],
                "deep": self.deep_range or [-10, -7],
                "deep_enabled": bool(self.deep_range),
            },
            "watch": {
                "hit": sum(1 for c in self.pool if c.zone == "main" and not c.blocked_reason),
                "deep": sum(1 for c in self.pool if c.zone == "deep" and not c.blocked_reason),
                "confirm": sum(1 for c in self.pool if c.sig == "confirm"),
                "broken": sum(1 for c in self.pool if c.sig == "broken"),
            },
            "deep_hits": list(reversed(self.deep_hits[-200:])),
            "events": list(reversed(self.events[-80:])),
            "candidates": res.pool_list,
            "hits": list(reversed(self.hits[-200:])),
            "new_hits": res.new_hits,
            "errors": res.errors,
        }
        with self._lock:
            self.state = st

    def state_json(self) -> str:
        with self._lock:
            return json.dumps(self.state, ensure_ascii=False, default=str)


# ---------------------------------------------------------------- 展示
def render_console(engine: ScreenerEngine, res: CycleResult, phase: str) -> None:
    senti = engine.sentiment
    s = ""
    if senti:
        br = senti.get("break_ratio_pct")
        s = (f" 情绪:涨停{senti.get('limit_up','-')} 炸板{senti.get('break','-')}"
             f"({br}%炸板率)" if br is not None else f"涨停{senti.get('limit_up')} 炸板{senti.get('break')}")
    m_hit = sum(1 for c in engine.pool if c.zone == "main")
    d_hit = sum(1 for c in engine.pool if c.zone == "deep")
    line = (f"[{res.ts}] {phase} 轮询#{engine.cycle_no} 源:{engine.source_label} "
            f"候选:{res.pool_size} 低开:{m_hit} 深水:{d_hit}{s}")
    print(line, flush=True)
    for rec in res.new_hits:
        print(f"{BOLD}{RED}★ 命中(低开区间) {rec['name']}({rec['thscode']}) "
              f"T-1 {rec['t1_pct']:+.2f}% {rec.get('continue_text') or ('涨停' if rec['t1_limitup'] else '大涨')} "
              f"成交额{rec['t1_amount_yi']:.1f}亿 开盘{rec.get('open_pct')}% "
              f"现价{rec.get('last_price')} @ {rec['hit_time']}{RESET}")
    for rec in res.deep_new:
        print(f"{BOLD}{RED}💧 深水命中 {rec['name']}({rec['thscode']}) "
              f"T-1 {rec['t1_pct']:+.2f}% 开盘{rec.get('open_pct')}% "
              f"现价{rec.get('last_price')} ({rec.get('last_pct')}%) @ {rec['hit_time']}{RESET}")
    if res.errors:
        print(f"{DIM}{res.errors[-1]}{RESET}")
    hits = [c for c in engine.pool if c.hit]
    if hits:
        print(f"{CYAN}{'=' * 108}{RESET}")
        hdr = (f"{'代码':<11}{'名称':<8}{'评分':>5}{'成色':>8}{'T-1涨幅':>8}{'额(亿)':>8}"
               f"{'量比':>7}{'开盘':>8}%{'最新':>9}{'现涨':>8}")
        print(hdr)
        for c in hits:
            col = c.continue_text or ("涨停" if c.t1_limitup else "大涨")
            lp_s = f"{c.last_pct:+.2f}%" if c.last_pct is not None else "-"
            print(f"{c.thscode:<11}{c.name:<8}{c.score:>5.1f}{col:>8}{c.t1_pct:>7.2f}"
                  f"{c.t1_amount_yi:>8.1f}{c.volume_ratio:>7.2f}{c.open_pct or 0:>8.2f}"
                  f"{c.last_price or 0:>9.2f}{lp_s:>10}")
        print(f"{CYAN}{'=' * 108}{RESET}")


def colorize(enable: bool):
    global BOLD, DIM, RESET, RED, YELLOW, CYAN
    if not enable:
        BOLD = DIM = RESET = RED = YELLOW = CYAN = GREEN = ""


def lan_ip() -> str:
    """探测本机在局域网中的 IPv4（用于手机访问地址提示）。"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return ""
    finally:
        s.close()


def write_snapshot(engine: ScreenerEngine) -> None:
    try:
        from web.dashboard import save_snapshot_html
        with engine._lock:
            st = engine.state
        if not st:
            return
        (BASE / "output" / "latest.html").write_text(save_snapshot_html(st), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------- 主循环
# ---------------------------------------------------------------- 单实例保护
# DuckDB 是单写锁：两个 screener 同时跑必然互相锁死（表现为
# "Cannot open file ... 另一个程序正在使用此文件"）。看板默认严格绑定固定端口，
# 这里再用「独占字节锁」保证同一时间只有一个引擎在用这个运行目录。
_INSTANCE_LOCK = None      # 必须保持引用，否则文件句柄被回收、锁就释放了


def acquire_instance_lock(lock_path: Path, pid_path: Optional[Path] = None) -> bool:
    global _INSTANCE_LOCK
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        f = open(lock_path, "a+")
    except OSError as e:
        print(f"[警告] 单实例锁无法打开({e})，跳过检查", flush=True)
        return True
    try:
        # 必须在 0 位置加锁：'a+' 打开时文件指针在末尾，
        # 直接 locking 会各锁各的字节，两个实例都能"加锁成功"（踩过）。
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = ""
        try:                                  # 锁住的字节读不出来，改读单独的 pid 文件
            if pid_path and pid_path.exists():
                holder = (pid_path.read_text(encoding="utf-8") or "").strip()
        except Exception:
            holder = ""
        f.close()
        print(f"{RED}[退出] 已有引擎实例在运行（PID {holder or '未知'}，锁文件 {lock_path}）。"
              f"{RESET}\n        两个引擎同时扫同一个 DuckDB 会互相锁死，请先关闭旧实例。",
              flush=True)
        return False
    try:
        if pid_path:
            pid_path.parent.mkdir(parents=True, exist_ok=True)
            pid_path.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass
    _INSTANCE_LOCK = f
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="妖股低吸选股工具(30s轮询, 同花顺主源)")
    ap.add_argument("--config", default=str(BASE / "config.json"))
    ap.add_argument("--db", default=None)
    ap.add_argument("--interval", type=int, default=None)
    ap.add_argument("--once", action="store_true", help="只跑一轮即退出")
    ap.add_argument("--as-of", default=None, metavar="YYYY-MM-DD",
                    help="回放模式：把指定日期当作 T 日，用本地K线校验 C5")
    ap.add_argument("--no-web", action="store_true")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--no-sound", action="store_true")
    ap.add_argument("--no-color", action="store_true")
    ap.add_argument("--refresh-pool", action="store_true", help="强制重算候选池(忽略缓存)")
    ap.add_argument("--no-sector", action="store_true", help="关闭板块资金矩阵模块")
    ap.add_argument("--sector-recheck", nargs="?", const="", default=None, metavar="YYYY-MM-DD",
                    help="与指定日期的板块资金快照做复核对比后退出（留空则自动取上一个快照）")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if args.interval:
        cfg["interval_seconds"] = args.interval
    interval = max(5, int(cfg.get("interval_seconds", 30)))
    colorize(not args.no_color)

    # 单实例锁：抢不到就直接退出，避免两个进程抢 DuckDB 写锁
    if not args.as_of:
        if not acquire_instance_lock(BASE / "output" / f"engine{args.port or ''}.lock",
                                     BASE / "output" / f"engine{args.port or ''}.pid"):
            return 3

    engine = ScreenerEngine(cfg, db_path=args.db, config_path=args.config)
    engine.sound_cli_disabled = bool(args.no_sound)
    if args.no_sound:
        engine.sound_enabled = False
        engine.sound_mode = "off"
    web = None
    if cfg.get("web", {}).get("enabled", True) and not args.no_web and not args.as_of:
        from web.dashboard import start_dashboard
        web = start_dashboard(engine, host=cfg["web"].get("host", "127.0.0.1"),
                              port=args.port or cfg["web"].get("port", 8321),
                              token=cfg["web"].get("token", ""), strict_port=True)
        if not web:
            # 端口被占：几乎一定是已经有一个引擎在跑（或用别的程序占着端口）。
            # 这时继续启动只会两个进程同时打开 DuckDB → 互相锁死、报
            # "Cannot open file ... 另一个程序正在使用此文件"。宁可立刻退出。
            print(f"{RED}[退出] 看板端口被占用（{args.port or cfg['web'].get('port', 8321)}），"
                  f"疑似已有引擎在运行。请先关闭旧实例；若只想无看板跑回测，加 --no-web。{RESET}",
                  flush=True)
            return 3
        if web:
            ip = lan_ip()
            if ip and cfg["web"].get("host", "127.0.0.1") not in ("127.0.0.1", "localhost"):
                url = f"http://{ip}:{web.port}" + (f"?token={web.token}" if web.token else "")
                print(f"[看板] 手机/局域网访问: {url}", flush=True)
                try:
                    (BASE / "output" / "lan_url.txt").write_text(url, encoding="utf-8")
                except Exception:
                    pass
            print(f"[看板] 本机访问: http://127.0.0.1:{web.port}"
                  + (f"?token={web.token}" if web.token else ""))

    mode = "回放 " + args.as_of if args.as_of else "实时"
    print(BOLD + f"妖股低吸选股工具 v1.1 [{mode}]".center(72, "=") + RESET)
    print("条件: T-1涨停或>8% | 缩量 | 30日新高 | 成交额>=5亿 | T日低开5%~8% | 剔除ST/北交所")
    print("数据源: 同花顺(主) → 东财 → 腾讯 → 网易(辅)；仅供研究，非投资建议")
    print("=" * 72)

    engine.load_calendar()
    engine.load_symbols()
    if not engine.resolve_dates(as_of=args.as_of):
        print(f"[错误] 交易日历中不存在 {args.as_of or '当前日期'}，无法确定 T-1/T-2")
        return 1
    print(f"[日期] T={engine.t_date}  T-1={engine.t1_date}  T-2={engine.t2_date}"
          + (" [回放模式]" if engine.offline else ""), flush=True)

    lm = engine.local_max_date_safe()
    engine.data_ready = engine.offline or bool(lm and lm >= engine.t1_date)
    if not engine.offline and not engine.data_ready:
        print(f"[数据] 本地库最新 {lm}，缺 T-1({engine.t1_date})；看板保持在线并自动重试同步（不退出）", flush=True)
    if engine.offline and (lm or "") < engine.t_date:
        print(f"[警告] 本地库最新 {lm} < T={engine.t_date}，回放可能缺 T 日数据", flush=True)

    last_phase = ""
    err_streak = 0
    last_msg = [0.0]
    sync_wait = [time.time()]      # 下次尝试 data sync 的时间戳（首次立即试）
    sync_backoff = [300]           # 失败退避秒数，上限 1800

    # 板块资金复核模式：与历史快照对比后退出（不做实时轮询）
    if args.sector_recheck is not None and engine.sector:
        prev = args.sector_recheck
        if not prev:
            snaps = sorted((engine.cache_dir).glob("sector_flow_2*.json"))
            prev = snaps[-1].name.split("sector_flow_")[1].split(".json")[0] if snaps else ""
        if not prev:
            print("[错误] 没有可用的板块资金快照，请先正常运行一次生成 output/sector_flow_<日期>.json")
            return 1
        try:
            rep = engine.recheck_sector_flow(prev)
        except FileNotFoundError as e:
            print(f"[错误] {e}")
            return 1
        if not rep:
            print("[错误] 板块资金模块不可用")
            return 1
        print(render_recheck_md(rep) if render_recheck_md else json.dumps(rep, ensure_ascii=False))
        for f in rep.get("files", []):
            print(f"[文件] 已写 {f}")
        return 0

    if engine.sector and not args.no_sector and not args.as_of:
        engine.start_sector_flow()
        print(f"[板块资金] 后台刷新已启动（{engine.sf_cfg.get('light_refresh_seconds', 300)}s 间隔，"
              f"扫描 Top{engine.sf_cfg.get('scan_top_n', 150)} 板块）", flush=True)

    # 启动态先落一次状态，避免页面在加载名称表/扫描期间显示空白
    engine._phase = "数据未就绪" if not engine.data_ready else "启动中"
    engine._update_state(CycleResult(ts=now_str(), t_date=engine.t_date, t1_date=engine.t1_date,
                                     t2_date=engine.t2_date, pool_size=0), phase=engine._phase)
    write_snapshot(engine)

    def one_cycle():
        nonlocal err_streak
        try:
            engine.maybe_sentiment()
            engine.compute_pool(force=args.refresh_pool)
            args.refresh_pool = False
            res = engine.run_cycle(beep_on_hit=not args.no_sound)
            render_console(engine, res, engine.state.get("phase", ""))
            write_snapshot(engine)
            err_streak = 0
            return res
        except Exception as e:
            err_streak += 1
            print(f"{RED}[错误] 第 {err_streak} 次连续异常: {e}{RESET}", flush=True)
            return None

    if args.once:
        one_cycle()
        if web:
            web.stop()
        return 0

    while True:
        now = now_local()
        engine.load_calendar()
        if not engine.resolve_dates(as_of=args.as_of):
            time.sleep(60)
            continue
        # 数据未就绪：保持看板在线，按指数退避自动重试同步（不退出进程）
        engine.data_ready = engine.data_is_ready()
        if not engine.data_ready:
            # 先刷新看板状态（页面立即可读），再做同步尝试（同步可能耗时数分钟）
            engine._phase = "数据未就绪"
            engine._update_state(CycleResult(ts=now_str(), t_date=engine.t_date, t1_date=engine.t1_date,
                                             t2_date=engine.t2_date, pool_size=0), phase="数据未就绪")
            write_snapshot(engine)
            ts_now = time.time()
            if ts_now >= sync_wait[0]:
                ok = engine.ensure_local_data(sync_timeout=900)
                if ok:
                    print(f"{GREEN}[数据] 同步完成，T-1({engine.t1_date}) 已就绪，恢复扫描{RESET}", flush=True)
                    engine.data_ready = True
                    engine.pool, engine.pool_key = [], ""
                    sync_backoff[0] = 300
                else:
                    delay = min(1800, max(300, int(sync_backoff[0] * 1.5)))
                    sync_backoff[0] = delay
                    sync_wait[0] = ts_now + delay
                    print(f"{YELLOW}[等待数据] 同步未成功（可能上游尚未发布或限流），{delay}s 后自动重试；看板保持在线{RESET}",
                          flush=True)
            time.sleep(60)
            continue

        phase, active, sleep_s = phase_of(engine, now, interval)
        engine._phase = phase
        if not engine.offline:
            engine.maybe_sentiment()
        if engine.pool_key != engine.t1_date:      # 首轮/换日后无条件先建池，看板立即可用
            if not engine.compute_pool(force=args.refresh_pool or engine.pool_key == ""):
                pass
            args.refresh_pool = False
        engine._update_state(CycleResult(ts=now_str(), t_date=engine.t_date, t1_date=engine.t1_date,
                                         t2_date=engine.t2_date, pool_size=len(engine.pool)), phase=phase)
        if phase != last_phase and (last_phase != "" or active):
            if last_phase != "":
                print(f"{CYAN}── 阶段切换: {last_phase} → {phase}{RESET}", flush=True)
            last_phase = phase

        # 收盘后(>=15:02)每日一次可选自动同步，为次日做准备
        if (not engine.offline and phase == "已收盘" and cfg.get("auto_sync_daily", False)
                and engine.auto_sync_day != engine.t_date
                and now.hour * 60 + now.minute >= 15 * 60 + 2):
            print("[同步] 收盘后增量同步本地日线…", flush=True)
            if engine.ensure_local_data():
                engine.auto_sync_day = engine.t_date
                engine.pool = []
                engine.compute_pool(force=True)

        if active:
            one_cycle()
            time.sleep(sleep_s if active else interval)
        else:
            same_day = now.strftime("%Y-%m-%d") == engine.t_date
            if same_day and phase in ("午间休市", "已收盘"):
                one_cycle()          # 休市也按节奏刷新候选行，看板数据常可用
            if not same_day:
                if time.time() - last_msg[0] > 900:
                    print(f"[等待] 今日({now.strftime('%Y-%m-%d')})非交易日，下一交易日 {engine.t_date}",
                          flush=True)
                    last_msg[0] = time.time()
            elif phase in ("盘前静默", "午间休市", "已收盘"):
                if time.time() - last_msg[0] > 600:
                    print(f"[{phase}] 休市中，{sleep_s}s 后重试（盘前 8:45 起自动唤醒）", flush=True)
                    last_msg[0] = time.time()
            time.sleep(sleep_s)
    if web:
        web.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
