# -*- coding: utf-8 -*-
"""
live_mobile.py —— 安卓 Termux 版主程序（无需 PC、无需 Node CLI、无需 DuckDB）
  - 数据：同花顺 REST（rest_client.py）
  - 候选：T-1 涨停池 ∪ 炸板池 为种子，逐只拉日K → C1~C4（复用 PC 版 strategy.py）
  - 盘中：30 秒快照校验 C5（主栏 -8~-5% / 深水 -10~-7%），并跟踪承接/走弱
  - 看板：复用 PC 版 web/index.html（http://127.0.0.1:8311）
  - 通知：Termux 系统通知 / Server酱

用法：
  python live_mobile.py                # 常驻（30s 轮询）
  python live_mobile.py --once         # 只跑一轮
  python live_mobile.py --as-of 2026-09-29   # 回放某日（用历史K线校验 C5）
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))      # strategy.py / web/
sys.path.insert(0, str(HERE))      # rest_client / pool_mobile / notify_mobile

from strategy import (STRATEGIES, apply_cond5, apply_trigger, execution_state,  # noqa: E402
                      intraday_flags, market_filter_state, strategy_config, strategy_meta)
import rest_client as api                        # noqa: E402
import pool_mobile as pm                         # noqa: E402
import notify_mobile                             # noqa: E402
from web import hit_ledger                       # noqa: E402

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    TZ = dt.timezone(dt.timedelta(hours=8))

GREEN = "\033[92m"; RED = "\033[91m"; YELLOW = "\033[93m"; CYAN = "\033[96m"
BOLD = "\033[1m"; DIM = "\033[2m"; RESET = "\033[0m"


POOL_RETRY_SEC = 60.0        # 空候选池的重建节流间隔（秒）


def now_local() -> dt.datetime:
    return dt.datetime.now(TZ)


def now_str() -> str:
    return now_local().strftime("%Y-%m-%d %H:%M:%S")


class MobileEngine:
    def __init__(self, cfg: dict, data_dir: Path):
        self.cfg = cfg
        self.strat = strategy_config(cfg.get("strategy"))
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        mr = self.strat.get("main_open_pct_range") or [-7.0, -3.0]
        self.main_range = [float(mr[0]), float(mr[1])] if mr and len(mr) == 2 else None
        dr = self.strat.get("deep_open_pct_range") or [-10.0, -7.0]
        self.deep_range = [float(dr[0]), float(dr[1])] if dr and len(dr) == 2 else None
        self.calendar: list = []
        self.t_date = self.t1_date = self.t2_date = ""
        self.offline = False
        self.pool = []                       # 低吸反包（兼容既有逻辑）
        self.pools = {}                      # {策略id: [Candidate]}
        self.strategy_hits = {}              # {策略id: [命中记录]}
        self._strat_hit_sets = {}            # {策略id: set}
        self.pool_key = ""
        self.cycle_no = 0
        self.watch: dict = {}
        self.hits: list = []
        self.deep_hits: list = []
        self.events: list = []
        self.sentiment: dict = {}
        self.market_filter_cfg = dict(cfg.get("market_filter") or {})
        self.market_filter = {"risk_off": False, "reasons": [], "label": "正常"}
        self.errors: list = []
        self.phase = ""
        self.phase_time = 0.0
        self.source_label = "同花顺REST"
        self.data_ready = True
        self.state: dict = {}
        self._notify_on = bool(cfg.get("notify", {}).get("enabled", True))
        notify_mobile.configure(cfg)

    # ---------------------------------------------------------- 日期
    def load_calendar(self):
        self.calendar = api.calendar_days()

    def resolve_dates(self, as_of: str | None = None) -> bool:
        if as_of:
            if as_of not in self.calendar:
                return False
            self.t_date, self.offline = as_of, True
        else:
            today = now_local().strftime("%Y-%m-%d")
            if today in self.calendar:
                self.t_date = today
            else:
                prev = [d for d in self.calendar if d < today]
                self.t_date = prev[-1] if prev else today
            self.offline = False
        if self.t_date not in self.calendar:
            return False
        idx = self.calendar.index(self.t_date)
        if idx < 2:
            return False
        self.t1_date, self.t2_date = self.calendar[idx - 1], self.calendar[idx - 2]
        return True

    # ---------------------------------------------------------- 候选池
    def ensure_pool(self, force=False):
        if self.pool and self.pool_key == self.t1_date and not force:
            return True
        # 空池不是"今天的结论"，多半是 T-1 数据还没发布：节流重试，别每 30s 打一次接口
        if not self.pool and self.pool_key == self.t1_date and not force:
            if time.time() - getattr(self, "_pool_retry_ts", 0.0) < POOL_RETRY_SEC:
                return True
        print(f"[日期] T={self.t_date}  T-1={self.t1_date}  T-2={self.t2_date}", flush=True)
        diag: dict = {}
        self.pool = pm.build_pool(self.t1_date, self.t2_date, self.strat,
                                  self.data_dir, force=force,
                                  exclude_st=bool(self.cfg.get("exclude_st", True)),
                                  exclude_bj=bool(self.cfg.get("exclude_bj", True)),
                                  diag=diag,
                                  remote_source=str(self.cfg.get("watch_source") or ""))
        self.pool_diag = diag
        self.pool_key = self.t1_date
        # 炸板回封（手机端可行：REST 有炸板池）
        try:
            self.pools = {"low_open": self.pool,
                          "limit_break": pm.build_limit_break_pool(
                              self.t1_date, self.t2_date, self.strat, self.data_dir,
                              exclude_st=bool(self.cfg.get("exclude_st", True)),
                              exclude_bj=bool(self.cfg.get("exclude_bj", True)),
                              diag=diag)}
        except Exception as e:      # noqa: BLE001
            print("[策略] 炸板回封构建异常：%s: %s" % (type(e).__name__, e), flush=True)
            self.pools = {"low_open": self.pool, "limit_break": []}
            diag["limit_break_reason"] = "构建异常：%s" % type(e).__name__
        if not self.pool:
            self._pool_retry_ts = time.time()
        self.watch, self.hits, self.deep_hits, self.events = {}, [], [], []
        # App 重启/当日中断后，恢复当天已记录的命中（供盘中时间线与盘后复盘）
        try:
            saved = self._load_session_hits(self.t_date)
            if saved:
                self.hits = [r for r in saved if r.get("zone") == "main"]
                self.deep_hits = [r for r in saved if r.get("zone") == "deep"]
        except Exception:
            pass
        self._restore_strategy_hits(self.t_date)
        return True

    # ---------------------------------------------------------- 行情
    def _snapshot_quotes(self, codes):
        out = {}
        for i in range(0, len(codes), 100):
            chunk = codes[i:i + 100]
            snap = api.snapshot(chunk)
            for code, it in snap.items():
                out[code] = {
                    "open": _f(it.get("open_price")),
                    "prev": _f(it.get("prev_price")),
                    "last": _f(it.get("last_price")),
                    "pct": _f(it.get("price_change_ratio_pct")),
                }
        return out

    def _replay_quotes(self):
        """回放：用 T 日历史K线的 开/收 作为 C5 依据。"""
        start = api.to_ms(self.t_date) - 10 * 86400 * 1000
        end = api.to_ms(self.t_date) + 20 * 3600 * 1000
        out = {}
        for c in self.pool:
            try:
                bars = api.history(c.thscode, start, end)
                row = next((r for r in bars if api.from_ms(int(r["date_ms"])) == self.t_date), None)
                if not row:
                    continue
                out[c.thscode] = {"open": float(row["open_price"]), "prev": c.t1_close,
                                  "last": float(row["close_price"]),
                                  "pct": (float(row["close_price"]) / c.t1_close - 1) * 100 if c.t1_close else None}
            except Exception:
                continue
        return out

    # ---------------------------------------------------------- 单轮
    def run_cycle(self) -> dict:
        self.cycle_no += 1
        res = {"ts": now_str(), "t_date": self.t_date, "t1_date": self.t1_date,
               "t2_date": self.t2_date, "pool_size": len(self.pool),
               "new_hits": [], "deep_new": [], "errors": list(self.errors[-3:])}
        pools = self.pools if self.pools else {"low_open": self.pool}
        all_cands = []
        seen = set()
        for lst in pools.values():
            for c in lst or []:
                if c.thscode not in seen:
                    seen.add(c.thscode)
                    all_cands.append(c)
        if not all_cands:
            self._update_state(res)
            return res
        codes = [c.thscode for c in all_cands]
        try:
            quotes = self._replay_quotes() if self.offline else self._snapshot_quotes(codes)
        except Exception as e:
            self.errors.append(f"{now_str()} 行情获取失败: {e}")
            res["errors"] = list(self.errors[-3:])
            self._update_state(res)
            return res

        self.market_filter = market_filter_state(self.sentiment, self.market_filter_cfg)
        for sid, lst in pools.items():
            for cand in lst or []:
                q = quotes.get(cand.thscode)
                if not q:
                    continue
                if sid == "low_open":
                    apply_cond5(cand, open_price=q["open"], prev_close=q["prev"],
                                last_price=q["last"], last_pct=q["pct"], cfg_strategy=self.strat)
                    self._apply_zone(cand)
                    self._execution_gate(cand, q, sid)
                    self._record_zone_hit(cand, res)
                else:
                    apply_trigger(cand, open_price=q["open"], prev_close=q["prev"],
                                  last_price=q["last"], last_pct=q["pct"],
                                  cfg_strategy=self.strat, strategy_id=sid)
                    if cand.hit:
                        self._execution_gate(cand, q, sid)
                        if not cand.blocked_reason and cand.execution_state != "pending":
                            self._record_strategy_hit(cand, res, sid)
        for cand in self.pool:
            self._track_sig(cand)
        res["candidates"] = [c.to_dict() for c in self.pool]
        self._update_state(res)
        return res

    def _record_strategy_hit(self, cand, res, sid):
        """非低吸反包策略的命中记录（按策略分别累计、按代码去重）。"""
        if cand.blocked_reason or cand.execution_state == "pending":
            return
        sets = self._strat_hit_sets.setdefault(sid, set())
        if cand.thscode in sets:
            return
        sets.add(cand.thscode)
        now = now_str()
        cand.hit_time = now
        row = cand.to_dict()
        row["hit_time"] = now
        row["strategy"] = sid
        self.strategy_hits.setdefault(sid, []).append(row)
        self._persist_hit(row, sid)
        if self._notify_on:
            meta = strategy_meta(sid)
            notify_mobile.send("hit",
                               f"★{meta.get('name', sid)}命中 {cand.name}({cand.thscode})",
                               f"T-1 {cand.t1_pct:+.2f}% 开盘{cand.open_pct:+.2f}% 现价{cand.last_price}")

    def _persist_hit(self, row: dict, sid: str, zone: str = "") -> None:
        try:
            out = dict(row)
            out["strategy"] = sid
            if sid == "low_open":
                out["zone"] = zone or out.get("zone") or "main"
            hit_ledger.append_hit(self.data_dir, out, self.t_date)
        except Exception as e:  # noqa: BLE001
            self.errors.append(f"{now_str()} 命中账本写入失败: {e}")

    def _restore_strategy_hits(self, day: str) -> None:
        if not day:
            return
        for rec in hit_ledger.load_day(self.data_dir, day):
            code = str(rec.get("thscode") or "").strip()
            if not code:
                continue
            sid = rec.get("strategy") or "low_open"
            if sid == "low_open":
                zone = rec.get("zone") or "main"
                target = self.deep_hits if zone == "deep" else self.hits
                if code not in {r.get("thscode") for r in target if isinstance(r, dict)}:
                    target.append(rec)
            else:
                sets = self._strat_hit_sets.setdefault(sid, set())
                if code not in sets:
                    sets.add(code)
                    self.strategy_hits.setdefault(sid, []).append(rec)

    def _apply_zone(self, cand):
        p = cand.open_pct
        if p is None:
            cand.zone, cand.hit = "", False
            return
        lo, hi = self.main_range or [-7.0, -3.0]
        if lo <= p <= hi:
            cand.zone, cand.hit = "main", True
            return
        if self.deep_range and self.deep_range[0] <= p <= self.deep_range[1]:
            cand.zone, cand.hit = "deep", True
            return
        cand.zone, cand.hit = "", False

    def _execution_gate(self, cand, quote, sid):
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

    def _record_zone_hit(self, cand, res: dict):
        zone = cand.zone
        if cand.blocked_reason:
            return
        if zone not in ("main", "deep"):
            return
        now = now_str()
        if zone == "main":
            if cand.thscode in {r["thscode"] for r in self.hits}:
                return
            rec = cand.to_dict(); rec["hit_time"] = now
            self.hits.append(rec); res["new_hits"].append(rec)
            self._save_session_hits()
            self._persist_hit(rec, "low_open", "main")
            if self._notify_on:
                notify_mobile.send("hit", f"★低开命中 {cand.name}({cand.thscode})",
                                   f"T-1 {cand.t1_pct:+.2f}% 开盘{cand.open_pct:+.2f}% 现价{cand.last_price}")
        else:
            if cand.thscode in {r["thscode"] for r in self.deep_hits}:
                return
            rec = cand.to_dict(); rec["hit_time"] = now
            self.deep_hits.append(rec); res["deep_new"].append(rec)
            self._save_session_hits()
            self._persist_hit(rec, "low_open", "deep")
            if self._notify_on:
                notify_mobile.send("deephit", f"💧深水低吸 {cand.name}({cand.thscode})",
                                   f"T-1 {cand.t1_pct:+.2f}% 开盘{cand.open_pct:+.2f}% 现价{cand.last_price}")

    # ---------- 盘后命中复盘：持久化 & 判定 ----------
    def _hits_file(self, day: str) -> Path:
        return self.data_dir / f"session_hits_{day}.json"

    def _save_session_hits(self) -> None:
        if not self.t_date:
            return
        try:
            data = {"date": self.t_date, "hits": self.hits[-300:],
                    "deep_hits": self.deep_hits[-300:]}
            self._hits_file(self.t_date).write_text(
                json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
        except Exception:
            pass

    def _load_session_hits(self, day: str) -> list:
        f = self._hits_file(day)
        if not f.exists():
            return []
        try:
            data = json.loads(f.read_text(encoding="utf-8-sig"))
        except Exception:
            return []
        merged = {}
        for k in ("hits", "deep_hits"):
            for r in data.get(k) or []:
                code = r.get("thscode")
                if code and code not in merged:
                    merged[code] = r
        out = list(merged.values())
        out.sort(key=lambda r: r.get("hit_time") or "")
        return out

    def _review_info(self):
        """收盘后 ~ 次日 09:15（含非交易日）的命中复盘：返回 (是否复盘, 复盘日期, 命中列表)。"""
        cal = self.calendar or []
        now = now_local()
        today = now.strftime("%Y-%m-%d")
        hhmm = now.strftime("%H:%M")
        review_date = None
        if today in cal:
            if hhmm < "09:15":
                prev = [d for d in cal if d < today]
                review_date = prev[-1] if prev else None
            elif hhmm >= "15:00":
                review_date = today
        else:  # 非交易日：显示最近一个已收盘交易日的命中
            prev = [d for d in cal if d <= today]
            review_date = prev[-1] if prev else None
        if not review_date:
            return False, "", []
        hits = self._load_session_hits(review_date)
        return (len(hits) > 0), review_date, hits


    def _track_sig(self, cand):
        if not cand.hit:
            cand.sig = ""
            return
        confirm, broken = intraday_flags(self.cfg.get("intraday"), cand.hit,
                                         cand.open_price, cand.last_price, cand.last_pct)
        w = self.watch.setdefault(cand.thscode, {"confirm": False, "broken": False})
        now = now_str()
        if confirm and not w["confirm"]:
            w["confirm"] = True
            rec = {"ts": now, "type": "confirm", "thscode": cand.thscode, "name": cand.name,
                   "open_pct": cand.open_pct, "last_pct": cand.last_pct, "last_price": cand.last_price}
            self.events.append(rec)
            if self._notify_on:
                notify_mobile.send("confirm", f"✅承接确认 {cand.name}", f"现价{cand.last_price} 收复开盘{cand.open_price}")
        if broken and not w["broken"]:
            w["broken"] = True
            rec = {"ts": now, "type": "broken", "thscode": cand.thscode, "name": cand.name,
                   "open_pct": cand.open_pct, "last_pct": cand.last_pct, "last_price": cand.last_price}
            self.events.append(rec)
            if self._notify_on:
                notify_mobile.send("broken", f"⚠走弱预警 {cand.name}", f"现价{cand.last_price}（{cand.last_pct:+.2f}%）")
        cand.sig = "confirm" if w["confirm"] else ("broken" if w["broken"] else "hit")

    # ---------------------------------------------------------- 状态
    def _update_state(self, res: dict):
        review_mode, review_date, review_hits = self._review_info()
        self.state = {
            "updated": res.get("ts", now_str()), "cycle": self.cycle_no,
            "source": self.source_label, "phase": self.phase, "offline": self.offline,
            "data_ready": self.data_ready,
            "t_date": self.t_date, "t1_date": self.t1_date, "t2_date": self.t2_date,
            "pool_size": len(self.pool), "interval": self.cfg.get("interval_seconds", 30),
            "strategies": self._strategy_state(),
            # 空池时说清楚原因，别把"数据没到"说成"条件未命中"
            "pool_note": self._pool_note(),
            # 口径说明：候选来源随「电脑是否连上」变化，页面上要标出来
            "pool_source": self._pool_source(),
            "pool_seeds": (getattr(self, "pool_diag", {}) or {}).get("seeds", 0),
            "pool_missing": (getattr(self, "pool_diag", {}) or {}).get("missing", 0),
            # 当前相位的真实节奏（集合竞价 10s / 连续竞价 interval / 收盘后 300s），
            # 前端按它决定下一次轮询，而不是写死 3 秒
            "next_refresh": getattr(self, "next_refresh", None) or self.cfg.get("interval_seconds", 30),
            "open_range": self.strat.get("t_open_pct_range", [-8, -5]),
            "zones": {"main": self.main_range or [-7, -3],
                      "deep": self.deep_range or [-10, -7],
                      "deep_enabled": bool(self.deep_range)},
            "sentiment": self.sentiment,
            "market_filter": self.market_filter,
            "sound": bool(self.cfg.get("notify", {}).get("sound", True)),
            "review": {"mode": review_mode, "date": review_date,
                       "hits": review_hits[-100:]},
            "watch": {"hit": sum(1 for c in self.pool if c.zone == "main" and not c.blocked_reason),
                      "deep": sum(1 for c in self.pool if c.zone == "deep" and not c.blocked_reason),
                      "confirm": sum(1 for c in self.pool if c.sig == "confirm"),
                      "broken": sum(1 for c in self.pool if c.sig == "broken")},
            "events": list(reversed(self.events[-80:])),
            "hits": list(reversed(self.hits[-200:])),
            "deep_hits": list(reversed(self.deep_hits[-200:])),
            "new_hits": res.get("new_hits", []),
            "errors": res.get("errors", []),
            "candidates": res.get("candidates", [c.to_dict() for c in self.pool]),
        }

    def _strategy_state(self):
        """页面渲染用的策略状态。手机端：低吸反包 + 炸板回封可用；板块资金先行需电脑端计算。"""
        pools = self.pools if self.pools else {"low_open": self.pool}
        diag = getattr(self, "pool_diag", {}) or {}
        out = []
        for meta in STRATEGIES:
            sid = meta.get("id")
            if sid in ("sector_lead", "trend_pullback"):
                unavailable = ("手机端不计算板块资金矩阵（需电脑端在线）"
                               if sid == "sector_lead" else
                               "手机端不计算全市场趋势回踩（需电脑端全市场日线）")
                out.append({**{k: meta.get(k) for k in ("id", "name", "logic", "cond", "trigger",
                                                        "exit", "data", "accent")},
                            "pool_size": 0, "hit_count": 0, "deep_count": 0,
                            "confirm": 0, "broken": 0,
                            "unavailable": unavailable,
                            "validated": bool(meta.get("validated", True)),
                            "evidence": meta.get("evidence") or "",
                            "pool": [], "hits": []})
                continue
            lst = pools.get(sid) or []
            hits = self.hits if sid == "low_open" else (self.strategy_hits.get(sid) or [])
            out.append({
                **{k: meta.get(k) for k in ("id", "name", "logic", "cond", "trigger",
                                            "exit", "data", "accent")},
                "pool_size": len(lst),
                "hit_count": len(hits),
                "deep_count": len([c for c in lst if c.zone == "deep"]) if sid == "low_open" else 0,
                "confirm": sum(1 for c in lst if c.sig == "confirm"),
                "broken": sum(1 for c in lst if c.sig == "broken"),
                "unavailable": (diag.get("limit_break_reason") or "") if sid == "limit_break" else "",
                "validated": bool(meta.get("validated", True)),
                "evidence": meta.get("evidence") or "",
                "pool": [c.to_dict() for c in lst],
                "hits": list(hits[-30:]),
            })
        return out

    def _pool_source(self) -> str:
        """候选来源的人话描述（电脑补种子成功 / 失败 / 未配置）。"""
        diag = getattr(self, "pool_diag", {}) or {}
        note = diag.get("pc_note") or ""
        added = int(diag.get("pc_seeds") or 0)
        if note == "ok":
            return "电脑候选 ∪ T-1 涨停池/炸板池" + ("（电脑补入 %d 只）" % added if added else "")
        if not str(self.cfg.get("watch_source") or "").strip():
            return "T-1 涨停池 ∪ 炸板池（未配置电脑地址，缺少全市场 >8% 覆盖）"
        return "T-1 涨停池 ∪ 炸板池（电脑未连：%s）" % (note or "未知")

    def _pool_note(self) -> str:
        """空候选池的原因说明（有候选时为空串）。"""
        if self.pool:
            return ""
        diag = getattr(self, "pool_diag", {}) or {}
        reason = diag.get("reason")
        seeds = int(diag.get("seeds") or 0)
        missing = int(diag.get("missing") or 0)
        if reason == "api_error":
            return "T-1 涨停池/炸板池接口暂时取不到，稍后自动重试"
        if reason == "no_seed":
            return "T-1(%s) 涨停池/炸板池暂无数据，可能是数据尚未发布，稍后自动重试" % self.t1_date
        if reason == "no_bars":
            return "T-1 涨停池有 %d 只，但日K 全部取不到（%d 只失败），稍后自动重试" % (seeds, missing)
        if seeds:
            return "T-1 条件未命中：%d 只种子里没有同时满足涨幅/主板/成交额/新高的" % seeds
        return "候选池尚未生成，稍后自动重试"

    def state_json(self) -> str:
        return json.dumps(self.state, ensure_ascii=False, default=str)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def session_phase(now: dt.datetime, t_date: str, interval: int):
    if now.strftime("%Y-%m-%d") != t_date:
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


def main() -> int:
    ap = argparse.ArgumentParser(description="妖股低吸 · 安卓Termux版")
    ap.add_argument("--config", default=str(HERE / "config_mobile.json"))
    ap.add_argument("--interval", type=int, default=None)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--as-of", default=None, metavar="YYYY-MM-DD")
    ap.add_argument("--no-web", action="store_true")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--refresh-pool", action="store_true")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))
    if args.interval:
        cfg["interval_seconds"] = args.interval
    interval = max(5, int(cfg.get("interval_seconds", 30)))
    data_dir = Path(os.environ.get("YAOGU_DATA_DIR") or (HERE / cfg.get("data_dir", "data_mobile")))

    engine = MobileEngine(cfg, data_dir)
    web = None
    if cfg.get("web", {}).get("enabled", True) and not args.no_web and not args.as_of:
        try:
            from web.dashboard import start_dashboard
            web = start_dashboard(engine, host=cfg["web"].get("host", "127.0.0.1"),
                                  port=args.port or cfg["web"].get("port", 8311),
                                  token=cfg["web"].get("token", ""))
            print(f"[看板] 本机看板: http://127.0.0.1:{web.port}", flush=True)
        except Exception as e:
            print(f"[看板] 启动失败: {e}", flush=True)

    print(BOLD + "妖股低吸 · 手机版(Termux)".center(60, "=") + RESET)
    print("数据源: 同花顺 REST；候选: T-1涨停池∪炸板池→逐只日K；盘中30s快照验证")
    print("=" * 60)

    engine.load_calendar()
    if not engine.resolve_dates(as_of=args.as_of):
        print(f"[错误] 交易日历中不存在 {args.as_of or '今日'}"); return 1
    print(f"[日期] T={engine.t_date}  T-1={engine.t1_date}  T-2={engine.t2_date}", flush=True)

    if not engine.ensure_pool(force=args.refresh_pool):
        print("[错误] 候选池构建失败"); return 2

    if args.once or args.as_of:
        try:
            engine.sentiment = {} if engine.offline else api.sentiment()
        except Exception:
            pass
        res = engine.run_cycle()
        print(f"[{res['ts']}] 轮询#{engine.cycle_no} 候选:{len(engine.pool)} "
              f"命中:{len([c for c in engine.pool if c.hit])}", flush=True)
        for c in engine.pool:
            if c.hit:
                print(f"  ★ {c.name}({c.thscode}) zone={c.zone} 开盘{c.open_pct:+.2f}% 现价{c.last_price}")
        if web:
            web.stop()
        return 0

    last_phase = ""
    cfg_path = Path(args.config)
    last_cfg_ts = [-1.0]

    def maybe_reload_cfg():
        """设置页保存后：配置文件变化则热加载（间隔/区间/阈值），无需重启服务。"""
        nonlocal cfg, interval
        try:
            ts = cfg_path.stat().st_mtime
        except OSError:
            return
        if ts == last_cfg_ts[0]:
            return
        last_cfg_ts[0] = ts
        try:
            new_cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return
        if new_cfg == cfg:
            return
        cfg = new_cfg
        engine.cfg = cfg
        notify_mobile.configure(cfg)
        engine.strat = strategy_config(cfg.get("strategy"))
        mr = engine.strat.get("main_open_pct_range") or [-7.0, -3.0]
        engine.main_range = [float(mr[0]), float(mr[1])] if mr and len(mr) == 2 else None
        dr = engine.strat.get("deep_open_pct_range") or [-10.0, -7.0]
        engine.deep_range = [float(dr[0]), float(dr[1])] if dr and len(dr) == 2 else None
        engine.market_filter_cfg = dict(cfg.get("market_filter") or {})
        interval = max(5, int(cfg.get("interval_seconds", interval)))
        print(f"[设置] 配置已热加载：间隔 {interval}s，主栏 {engine.strat.get('t_open_pct_range')}，"
              f"深水 {engine.strat.get('deep_open_pct_range')}", flush=True)
        engine._update_state({"ts": now_str(), "new_hits": [], "deep_new": []})

    while True:
        now = now_local()
        maybe_reload_cfg()
        engine.load_calendar()
        if not engine.resolve_dates():
            time.sleep(60); continue
        if not engine.ensure_pool(force=args.refresh_pool):
            time.sleep(60); continue
        args.refresh_pool = False
        phase, active, sleep_s = session_phase(now, engine.t_date, interval)
        engine.phase = phase
        engine.next_refresh = sleep_s
        if phase != last_phase:
            if last_phase:
                print(f"{CYAN}── 阶段切换: {last_phase} → {phase}{RESET}", flush=True)
            last_phase = phase
        if phase in ("连续竞价", "集合竞价"):
            try:
                engine.sentiment = api.sentiment()
            except Exception:
                pass
        if active or (now.strftime("%Y-%m-%d") == engine.t_date and phase in ("午间休市", "已收盘")):
            res = engine.run_cycle()
            hits = [c for c in engine.pool if c.hit]
            print(f"[{res['ts']}] {phase} 轮询#{engine.cycle_no} 候选:{len(engine.pool)} "
                  f"低开:{sum(1 for c in engine.pool if c.zone=='main')} "
                  f"深水:{sum(1 for c in engine.pool if c.zone=='deep')}", flush=True)
            for rec in res.get("new_hits", []):
                print(f"{BOLD}{RED}★ 命中 {rec['name']}({rec['thscode']}) 开盘{rec['open_pct']:+.2f}%{RESET}", flush=True)
            for rec in res.get("deep_new", []):
                print(f"{BOLD}{RED}💧 深水 {rec['name']}({rec['thscode']}) 开盘{rec['open_pct']:+.2f}%{RESET}", flush=True)
        # 分片休眠：每 ≤15 秒检查一次配置，保证设置页保存后快速热生效（无需重启）
        deadline = time.time() + sleep_s
        while time.time() < deadline:
            maybe_reload_cfg()
            time.sleep(max(1.0, min(15.0, deadline - time.time())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
