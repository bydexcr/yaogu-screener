# -*- coding: utf-8 -*-
"""统一策略命中账本：按命中日期写 JSONL，供 PC/手机持久化与重启恢复。

旧版低吸日志（alerts_*.csv / session_hits_*.json）继续保留，不破坏已有数据；
新账本额外记录 strategy / zone / hit_time 等完整字段，低吸与 S2/S3 共用同一口径。
"""
from __future__ import annotations

import json
import pathlib
from typing import List, Optional

PREFIX = "strategy_hits_"
SUFFIX = ".jsonl"


def hit_date(rec: dict, fallback: str = "") -> str:
    for key in ("hit_time", "hit_date", "date"):
        s = str((rec or {}).get(key) or "")[:10]
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            return s
    return str(fallback or "")[:10]


def ledger_path(directory: str | pathlib.Path, day: str) -> pathlib.Path:
    return pathlib.Path(directory) / f"{PREFIX}{str(day)[:10]}{SUFFIX}"


def append_hit(directory: str | pathlib.Path, rec: dict,
               fallback_date: str = "") -> Optional[pathlib.Path]:
    row = dict(rec or {})
    day = hit_date(row, fallback_date)
    if not day:
        return None
    row["hit_date"] = day
    row.setdefault("strategy", "low_open")
    if row["strategy"] == "low_open":
        row.setdefault("zone", "main")
    p = ledger_path(directory, day)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    return p


def load_day(directory: str | pathlib.Path, day: str) -> List[dict]:
    p = ledger_path(directory, day)
    if not p.exists():
        return []
    out: List[dict] = []
    try:
        with open(p, "r", encoding="utf-8-sig") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if isinstance(rec, dict) and rec.get("thscode"):
                    out.append(rec)
    except OSError:
        return out
    return out
