# -*- coding: utf-8 -*-
"""PC 引擎多策略调度回归：主策略为空不阻断 S2，资金线程完成后自动重建 S3。"""
import datetime as dt
import json
import threading

from engine import screener as SC
from strategy import Candidate, DailyBar, strategy_config


def _candidate(strategy="limit_break"):
    return Candidate(
        thscode="600000.SH", name="浦发银行", board="main",
        t1_date="2026-12-01", t2_date="2026-11-28",
        t1_pct=6.0, t1_limitup=False, t1_close=10.0,
        t1_volume=1.0, t2_volume=2.0, t1_amount_yi=12.0,
        volume_ratio=0.5, high_ndays=30, high30_margin_pct=1.0,
        strategy=strategy, t1_low=9.0,
    )


def _engine_shell():
    eng = object.__new__(SC.ScreenerEngine)
    eng.cycle_no = 0
    eng.t_date = "2026-12-02"
    eng.t1_date = "2026-12-01"
    eng.t2_date = "2026-11-28"
    eng.pool = []
    eng.pools = {}
    eng.strat = strategy_config()
    eng.main_range = [-7.0, -3.0]
    eng.deep_range = [-10.0, -7.0]
    eng.sentiment = {}
    eng.market_filter_cfg = {}
    eng.market_filter = {"risk_off": False, "reasons": [], "label": "正常"}
    eng.errors = []
    eng.strategy_hits = {}
    eng._strat_hit_sets = {}
    eng.source_label = ""
    eng.pool_notes = {}
    eng.state = {}
    eng._lock = threading.Lock()
    eng._pool_lock = threading.RLock()
    return eng


def test_run_cycle_keeps_running_when_only_low_open_is_empty():
    eng = _engine_shell()
    cand = _candidate("limit_break")
    eng.pools = {"low_open": [], "limit_break": [cand]}
    calls = []
    eng._collect_quotes = lambda: ({cand.thscode: {"open": 9.7, "prev": 10.0,
                                                   "last": 9.8, "pct": -2.0}}, "fake", 0)
    eng._record_strategy_hit = lambda c, res, beep, sid: calls.append((sid, c.thscode))
    eng._update_state = lambda res: setattr(eng, "last_result", res)

    res = eng.run_cycle(beep_on_hit=False)

    assert calls == [("limit_break", "600000.SH")]
    assert res.pool_size == 0
    assert res.pool_list == []


def test_run_cycle_exits_early_only_when_every_strategy_pool_is_empty():
    eng = _engine_shell()
    eng.pools = {"low_open": [], "limit_break": [], "sector_lead": []}
    eng._collect_quotes = lambda: (_ for _ in ()).throw(AssertionError("不应取行情"))
    eng._update_state = lambda res: setattr(eng, "last_result", res)

    res = eng.run_cycle(beep_on_hit=False)

    assert res.hit_list == []


def test_market_risk_off_blocks_new_records_but_keeps_technical_signal():
    eng = _engine_shell()
    cand = _candidate("limit_break")
    eng.pools = {"low_open": [], "limit_break": [cand]}
    eng.sentiment = {"break_ratio_pct": 52.0, "limit_up": 30, "limit_down": 4}
    eng._collect_quotes = lambda: ({cand.thscode: {"open": 9.7, "prev": 10.0,
                                                   "last": 9.9, "pct": -1.0}}, "fake", 0)
    calls = []
    eng._record_strategy_hit = lambda *a: calls.append(a)
    eng._update_state = lambda res: None
    eng.run_cycle(False)
    assert cand.hit is True and cand.execution_state == "blocked"
    assert "市场退潮过滤" in cand.blocked_reason
    assert calls == []


def test_zone_split_keeps_combined_ten_to_three_coverage():
    eng = _engine_shell()
    c1 = _candidate("low_open")
    c1.open_pct = -5.0
    eng._apply_zone(c1)
    assert c1.zone == "main" and c1.hit is True
    c2 = _candidate("low_open")
    c2.open_pct = -8.0
    eng._apply_zone(c2)
    assert c2.zone == "deep" and c2.hit is True
    c3 = _candidate("low_open")
    c3.open_pct = -2.0
    eng._apply_zone(c3)
    assert c3.zone == "" and c3.hit is False


def _sector_lead_bars():
    bars = []
    base = dt.date(2025, 10, 1)
    for i in range(38):
        day = (base + dt.timedelta(days=i)).isoformat()
        bars.append(DailyBar(date=day, open=10.0, high=10.2,
                             low=9.8, close=10.0, volume=1_000_000.0, amount=5e8))
    bars.append(DailyBar(date="2026-11-28", open=10.0, high=10.1, low=9.9,
                         close=10.0, volume=1_000_000.0, amount=5e8))
    bars.append(DailyBar(date="2026-12-01", open=10.1, high=10.5, low=10.0,
                         close=10.4, volume=1_000_000.0, amount=5e8))
    return bars


def test_rebuild_sector_lead_pool_updates_pool_notes_and_cache(tmp_path):
    eng = _engine_shell()
    eng.cfg = {"exclude_st": True, "exclude_bj": True}
    eng.cache_dir = tmp_path
    eng.pool_key = eng.t1_date
    eng.pool_notes = {"sector_lead": "板块资金矩阵尚未就绪（等后台扫描完成）"}
    eng.pools = {"low_open": []}
    eng.name_map = {"600000.SH": "浦发银行"}
    eng._sf_state = {
        "resonance": {"q2": [{"name": "测试板块", "names": ["浦发银行"]}]},
        "penetration": {},
    }
    bars_map = {"600000.SH": _sector_lead_bars()}
    eng._load_market_bars = lambda reuse_csv=True: bars_map

    assert eng._rebuild_sector_lead_pool() is True

    assert [c.thscode for c in eng.pools["sector_lead"]] == ["600000.SH"]
    assert "sector_lead" not in eng.pool_notes
    cached = json.loads((tmp_path / f"pool_{eng.t1_date}.json").read_text(encoding="utf-8"))
    assert [c["thscode"] for c in cached["pools"]["sector_lead"]] == ["600000.SH"]


def test_apply_sector_flow_state_triggers_sector_pool_rebuild():
    eng = _engine_shell()
    called = []
    eng._rebuild_sector_lead_pool = lambda: called.append(True) or True
    st = {"resonance": {"q2": []}, "penetration": {}}

    assert eng._apply_sector_flow_state(st) is True

    assert eng._sf_state is st
    assert called == [True]
