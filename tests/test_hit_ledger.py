# -*- coding: utf-8 -*-
"""统一命中账本：多策略持久化、重启恢复、旧日志兼容与策略分组统计。"""
import datetime as dt

from engine import screener as SC
from mobile import live_mobile as LM
from strategy import Candidate
from web import hit_ledger as HLedger
from web import hit_log as HLog


def _rec(code, strategy, zone="", when="2026-12-25 09:31:00", **extra):
    row = {"thscode": code, "name": code, "strategy": strategy,
           "hit_time": when, "open_pct": -5.2, "open_price": 10.4,
           "t1_pct": 9.9, "score": 80.0}
    if zone:
        row["zone"] = zone
    row.update(extra)
    return row


def test_ledger_round_trip_all_strategies(tmp_path):
    HLedger.append_hit(tmp_path, _rec("600000.SH", "low_open", "main"))
    HLedger.append_hit(tmp_path, _rec("300750.SZ", "low_open", "deep"))
    HLedger.append_hit(tmp_path, _rec("002594.SZ", "limit_break"))
    rows = HLedger.load_day(tmp_path, "2026-12-25")
    assert [(r["strategy"], r.get("zone")) for r in rows] == [
        ("low_open", "main"), ("low_open", "deep"), ("limit_break", None)]


def test_pc_engine_restores_all_hits_without_retriggering(tmp_path):
    day = "2026-12-25"
    HLedger.append_hit(tmp_path, _rec("600000.SH", "low_open", "main", hit_time=day + " 09:31:00"))
    HLedger.append_hit(tmp_path, _rec("300750.SZ", "low_open", "deep", hit_time=day + " 09:32:00"))
    HLedger.append_hit(tmp_path, _rec("002594.SZ", "limit_break", hit_time=day + " 09:33:00"))

    eng = object.__new__(SC.ScreenerEngine)
    eng.t_date, eng.t1_date, eng.cache_dir = day, "2026-12-24", tmp_path
    eng.hit_code_set, eng.deep_code_set = set(), set()
    eng.hits, eng.deep_hits = [], []
    eng.strategy_hits, eng._strat_hit_sets = {}, {}
    eng._restore_strategy_hits()

    assert [r["thscode"] for r in eng.hits] == ["600000.SH"]
    assert [r["thscode"] for r in eng.deep_hits] == ["300750.SZ"]
    assert [r["thscode"] for r in eng.strategy_hits["limit_break"]] == ["002594.SZ"]
    assert eng.hit_code_set == {"600000.SH"}
    assert eng.deep_code_set == {"300750.SZ"}
    assert eng._strat_hit_sets["limit_break"] == {"002594.SZ"}


def test_mobile_engine_persists_and_restores_strategy_hits(tmp_path, monkeypatch):
    day = "2026-12-25"
    monkeypatch.setattr(LM, "now_str", lambda: day + " 10:00:00")
    eng = object.__new__(LM.MobileEngine)
    eng.t_date, eng.data_dir, eng.errors = day, tmp_path, []
    eng._notify_on = False
    eng.strategy_hits, eng._strat_hit_sets = {}, {}
    cand = Candidate(
        thscode="002594.SZ", name="比亚迪", board="main",
        t1_date="2026-12-24", t2_date="2026-12-23",
        t1_pct=6.0, t1_limitup=False, t1_close=10.0,
        t1_volume=1.0, t2_volume=1.0, t1_amount_yi=12.0,
        volume_ratio=1.0, high_ndays=30, high30_margin_pct=0.0,
        strategy="limit_break", open_price=9.7, last_price=9.8,
        last_pct=-2.0, open_pct=-3.0, hit=True,
    )
    eng._record_strategy_hit(cand, {}, "limit_break")
    saved = HLedger.load_day(tmp_path, day)
    assert len(saved) == 1 and saved[0]["strategy"] == "limit_break"

    restored = object.__new__(LM.MobileEngine)
    restored.data_dir, restored.strategy_hits, restored._strat_hit_sets = tmp_path, {}, {}
    restored.hits, restored.deep_hits = [], []
    restored._restore_strategy_hits(day)
    assert [r["thscode"] for r in restored.strategy_hits["limit_break"]] == ["002594.SZ"]


def test_hit_log_reads_ledger_dedups_legacy_and_groups_by_strategy(tmp_path):
    today = dt.date.today()
    day = (today - dt.timedelta(days=1)).isoformat()
    HLedger.append_hit(tmp_path, _rec("600000.SH", "low_open", "main",
                                      when=day + " 09:31:00", score=None))
    HLedger.append_hit(tmp_path, _rec("002594.SZ", "limit_break",
                                      when=day + " 09:32:00"))
    # 旧 CSV 与账本记录同一笔低吸，必须按 (date, code, zone, strategy) 去重
    (tmp_path / ("alerts_" + day + ".csv")).write_text(
        "hit_time,thscode,name,score,open_pct,open_price\n"
        f"{day} 09:31:00,600000.SH,浦发银行,88,-5.0,10.4\n",
        encoding="utf-8-sig")

    rows, meta = HLog.load_hits(30, [tmp_path])
    assert len(rows) == 2
    by = {r["thscode"]: r for r in rows}
    assert by["600000.SH"]["score"] == 88.0           # 合并后保留信息更全的旧记录
    assert by["002594.SZ"]["strategy"] == "limit_break"
    assert meta["found"] == 2

    bars = [{"date": day, "open": 10.4, "high": 10.8, "low": 10.1, "close": 10.6},
            {"date": (today).isoformat(), "open": 10.6, "high": 10.9,
             "low": 10.4, "close": 10.8}]
    _, _, groups, _ = HLog.summarize(rows, {"600000.SH": bars, "002594.SZ": bars}, 1)
    keys = [g["key"] for g in groups]
    assert "strategy:low_open" in keys and "strategy:limit_break" in keys


def test_hit_log_strategy_groups_keep_strategies_separate(tmp_path):
    today = dt.date.today()
    day = (today - dt.timedelta(days=1)).isoformat()
    HLedger.append_hit(tmp_path, _rec("600000.SH", "low_open", "main", when=day + " 09:31:00"))
    HLedger.append_hit(tmp_path, _rec("600000.SH", "limit_break", when=day + " 09:32:00"))
    rows, _ = HLog.load_hits(30, [tmp_path])
    assert len(rows) == 2
    assert {r["strategy"] for r in rows} == {"low_open", "limit_break"}
