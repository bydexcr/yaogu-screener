# -*- coding: utf-8 -*-
"""手机提醒策略：优先级、模式过滤、夜间免打扰与分级冷却。"""
import datetime as dt

from mobile import notify_policy as P


def test_event_priority_mapping():
    assert P.priority_of("broken") == P.PRIORITY_RISK
    assert P.priority_of("hit") == P.PRIORITY_EXEC
    assert P.priority_of("confirm") == P.PRIORITY_EXEC
    assert P.priority_of("deephit") == P.PRIORITY_WATCH


def test_reminder_modes_filter_by_priority():
    noon = dt.datetime(2026, 12, 28, 10, 30)
    assert P.decide("deephit", {"mode": "all"}, noon)["allow"] is True
    assert P.decide("deephit", {"mode": "important"}, noon)["allow"] is False
    assert P.decide("hit", {"mode": "important"}, noon)["allow"] is True
    assert P.decide("confirm", {"mode": "risk"}, noon)["allow"] is False
    assert P.decide("broken", {"mode": "risk"}, noon)["allow"] is True
    assert P.decide("broken", {"mode": "mute"}, noon)["allow"] is False


def test_quiet_hours_only_suppress_non_risk_events():
    evening = dt.datetime(2026, 12, 28, 20, 0)
    assert P.decide("hit", {"mode": "all"}, evening)["allow"] is False
    assert P.decide("broken", {"mode": "all"}, evening)["allow"] is True
    morning = dt.datetime(2026, 12, 28, 10, 0)
    assert P.decide("hit", {"mode": "all"}, morning)["allow"] is True


def test_priority_cooldowns_are_configurable():
    cfg = {"cooldowns": {"risk": 30, "watch": "bad"}}
    assert P.cooldown_seconds("risk", cfg) == 30
    assert P.cooldown_seconds("watch", cfg) == P.DEFAULT_COOLDOWN["watch"]
    assert P.normalize_mode("unknown") == "all"
