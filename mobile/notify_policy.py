# -*- coding: utf-8 -*-
"""手机提醒策略：优先级、模式过滤、夜间降噪和分级冷却。"""
from __future__ import annotations

import datetime as dt

PRIORITY_RISK = "risk"
PRIORITY_EXEC = "exec"
PRIORITY_WATCH = "watch"
PRIORITY_DIGEST = "digest"

EVENT_PRIORITY = {
    "broken": PRIORITY_RISK,
    "risk": PRIORITY_RISK,
    "hit": PRIORITY_EXEC,
    "confirm": PRIORITY_EXEC,
    "deephit": PRIORITY_WATCH,
    "watch": PRIORITY_WATCH,
    "digest": PRIORITY_DIGEST,
}

DEFAULT_MODE = "all"
VALID_MODES = ("all", "important", "risk", "mute")
DEFAULT_COOLDOWN = {
    PRIORITY_RISK: 60,
    PRIORITY_EXEC: 180,
    PRIORITY_WATCH: 600,
    PRIORITY_DIGEST: 3600,
}


def normalize_mode(mode: str) -> str:
    s = str(mode or DEFAULT_MODE).strip().lower()
    return s if s in VALID_MODES else DEFAULT_MODE


def priority_of(etype: str) -> str:
    return EVENT_PRIORITY.get(str(etype or "").strip().lower(), PRIORITY_WATCH)


def is_quiet_time(now: dt.datetime | None = None) -> bool:
    """A 股休市后的非关键提醒进入免打扰：15:10~次日 08:45。"""
    now = now or dt.datetime.now()
    hhmm = now.strftime("%H:%M")
    return hhmm >= "15:10" or hhmm < "08:45"


def decide(etype: str, cfg_notify: dict | None = None,
           now: dt.datetime | None = None) -> dict:
    cfg = cfg_notify or {}
    priority = priority_of(etype)
    mode = normalize_mode(cfg.get("mode", DEFAULT_MODE))
    quiet = is_quiet_time(now)
    allow = True
    reason = "ok"
    if mode == "mute":
        allow, reason = False, "静音模式"
    elif mode == "risk" and priority != PRIORITY_RISK:
        allow, reason = False, "仅风险模式"
    elif mode == "important" and priority not in (PRIORITY_RISK, PRIORITY_EXEC):
        allow, reason = False, "重要提醒模式"
    elif quiet and priority != PRIORITY_RISK:
        allow, reason = False, "夜间免打扰"
    return {
        "allow": allow,
        "priority": priority,
        "mode": mode,
        "channel": "yaogu_" + priority,
        "group": "yaogu:" + priority,
        "quiet": quiet,
        "reason": reason,
    }


def cooldown_seconds(priority: str, cfg_notify: dict | None = None) -> int:
    cfg = cfg_notify or {}
    custom = cfg.get("cooldowns") or {}
    try:
        return max(0, int(custom.get(priority, DEFAULT_COOLDOWN.get(priority, 300))))
    except (TypeError, ValueError):
        return DEFAULT_COOLDOWN.get(priority, 300)
