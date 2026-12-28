# -*- coding: utf-8 -*-
"""引擎回测工具：统一参数、低吸/炸板口径、日线重建与不可回测边界。"""
import datetime as dt

from engine import backtest as BT
from engine import grid_search as GS
from strategy import DailyBar, strategy_config


def _bars(limit_break=False):
    base = dt.date(2026, 9, 1)
    out = []
    for i in range(38):
        d = (base + dt.timedelta(days=i)).isoformat()
        out.append(DailyBar(d, 10.0, 10.1, 9.9, 10.0, 1_000_000.0, 5e8))
    d2 = (base + dt.timedelta(days=38)).isoformat()
    d1 = (base + dt.timedelta(days=39)).isoformat()
    dt_ = (base + dt.timedelta(days=40)).isoformat()
    out.append(DailyBar(d2, 10.0, 10.1, 9.9, 10.0, 1_000_000.0, 5e8))
    if limit_break:
        out.append(DailyBar(d1, 10.2, 11.0, 10.0, 10.6, 1_000_000.0, 12e8))
        out.append(DailyBar(dt_, 10.3, 10.9, 10.1, 10.7, 1_000_000.0, 5e8))
    else:
        out.append(DailyBar(d1, 10.5, 11.0, 10.4, 11.0, 3_000_000.0, 12e8))
        out.append(DailyBar(dt_, 10.45, 10.9, 10.3, 10.8, 1_000_000.0, 5e8))
    return out, d2, d1, dt_


def test_backtest_uses_current_strategy_defaults_not_legacy_rules():
    cfg = strategy_config()
    assert cfg["t1_volume_lt_t2"] is False
    assert cfg["only_main_board"] is True
    assert cfg["t1_amount_min_yi"] == 10.0
    assert GS.STRAT_CFG == cfg


def test_limit_up_price_uses_board_limit_and_cent_rounding():
    assert BT.limit_up_price(10.0, "600000.SH") == 11.0
    assert BT.limit_up_price(10.0, "300750.SZ") == 12.0
    assert BT.limit_up_price(7.85, "600000.SH") == 8.64


def test_daily_limit_break_info_requires_touch_and_unsealed_close():
    bars, _, d1, _ = _bars(limit_break=True)
    info = BT.daily_limit_break_info(bars, "600000.SH", d1)
    assert info and info["reconstructed"] is True
    bars[-2].close = 11.0
    assert BT.daily_limit_break_info(bars, "600000.SH", d1) is None
    bars[-2].close = 10.6
    bars[-2].high = 10.99
    assert BT.daily_limit_break_info(bars, "600000.SH", d1) is None


def test_low_open_signal_uses_tuned_thresholds():
    bars, d2, d1, t = _bars()
    got = BT.evaluate_signal("low_open", bars, "600000.SH", "测试股份",
                             d1, d2, t, strategy_config())
    assert got is not None
    cand, bt, open_pct = got
    assert cand.strategy == "low_open" and cand.hit is True
    assert round(open_pct, 2) == -5.0


def test_limit_break_signal_uses_edge_logic_and_reconstructed_break():
    bars, d2, d1, t = _bars(limit_break=True)
    got = BT.evaluate_signal("limit_break", bars, "600000.SH", "测试股份",
                             d1, d2, t, strategy_config())
    assert got is not None
    cand, bt, open_pct = got
    assert cand.strategy == "limit_break" and cand.hit is True
    assert cand.t1_low == 10.0 and cand.extra["reconstructed"] is True
    assert round(open_pct, 2) == -2.83


def test_forward_row_computes_stop_loss_caliber():
    bars, _, _, t = _bars()
    cand = type("C", (), {"thscode": "600000.SH", "name": "测试", "strategy": "low_open",
                          "t1_pct": 10.0, "t1_amount_yi": 12.0})()
    bt = DailyBar(t, 10.0, 10.2, 9.5, 10.3, 1.0, 1.0)
    fwd = [DailyBar("2026-10-11", 10.2, 10.4, 10.0, 10.3, 1.0, 1.0)]
    row = BT._forward_row(cand, bt, -5.0, fwd, 1)
    assert row["r0_close"] == 3.0
    assert row["dd_low"] == -5.0
    assert row["r0_stop"] == -3.0
    assert row["r1"] == 3.0
    net = BT._forward_row(cand, bt, -5.0, fwd, 1, cost_bps=15.0)
    assert net["r0_close"] == 2.85
    assert net["r0_stop"] == -3.15


def test_sector_lead_cli_refuses_fake_daily_backtest(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["backtest.py", "--strategy", "sector_lead"])
    assert BT.main() == 2
    assert "前向评估" in capsys.readouterr().out
