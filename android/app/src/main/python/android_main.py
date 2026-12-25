# -*- coding: utf-8 -*-
"""android_main.py —— 安卓 App(Chaquopy) 内的 Python 入口：启动手机版主循环+看板。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from strategy import strategy_config  # noqa: E402

# 旧版 DashboardService.writeConfigIfNeeded() 首次启动时生成的签名。
# 只有键集合和值都完全吻合才迁移；设置页保存过的用户配置不动。
LEGACY_AUTOGEN_STRATEGY = {
    "t1_gain_min_pct": 8.0,
    "t1_volume_lt_t2": True,
    "high_ndays": 30,
    "t1_amount_min_yi": 5.0,
    "t_open_pct_range": [-8.0, -5.0],
    "deep_open_pct_range": [-10.0, -7.0],
}


def _base_config() -> dict:
    """仅提供 Config 外壳；策略参数始终来自 strategy.DEFAULT_STRATEGY_CONFIG。"""
    return {
        "interval_seconds": 30,
        "data_dir": "data_mobile",
        "web": {"enabled": True, "host": "127.0.0.1", "port": 8311, "token": ""},
        "strategy": strategy_config(),
        "intraday": {"confirm_above_open": True,
                     "broken_below_open_pct": -3.0,
                     "broken_below_prev_pct": -9.0},
        "notify": {"enabled": True, "sound": True},
        "exclude_st": True,
        "exclude_bj": True,
        "timezone": "Asia/Shanghai",
    }


def _bundled_config(path: Path) -> dict:
    """读取随包模板，并用唯一策略默认值补齐缺失键。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raw = {}
    except Exception:
        raw = {}
    out = _base_config()
    out.update(raw)
    overrides = raw.get("strategy") if isinstance(raw.get("strategy"), dict) else {}
    out["strategy"] = strategy_config(overrides)
    return out


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8", newline="\n")
    tmp.replace(path)


def _migrate_legacy_autogen_config(path: Path) -> bool:
    """仅迁移旧版自动生成的默认配置，返回是否发生迁移。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return False
    if not isinstance(raw, dict) or raw.get("strategy") != LEGACY_AUTOGEN_STRATEGY:
        return False
    migrated = _base_config()
    migrated.update(raw)
    migrated["strategy"] = strategy_config()
    _write_json_atomic(path, migrated)
    return True


def _ensure_config(data_dir: Path, config_file: str | Path | None = None,
                   bundled_file: str | Path | None = None) -> Path:
    """返回可写配置；首次从随包模板复制，仅迁移旧版自动生成的默认配置。"""
    env_file = (os.environ.get("YAOGU_CONFIG_FILE") or "").strip()
    target = Path(config_file or env_file or (data_dir / "config_mobile.json"))
    if target.exists():
        _migrate_legacy_autogen_config(target)
        return target

    template = Path(bundled_file) if bundled_file else (HERE / "config_mobile.json")
    data = _bundled_config(template)
    _write_json_atomic(target, data)
    return target


def main():
    data_dir = Path(os.environ.get("YAOGU_DATA_DIR") or (HERE / "data_mobile"))
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("YAOGU_DATA_DIR", str(data_dir))
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    sys.path.insert(0, str(HERE))            # strategy.py / web/
    sys.path.insert(0, str(HERE / "mobile"))  # live_mobile / rest_client / ...
    cfg = _ensure_config(data_dir)
    import live_mobile
    sys.argv = ["live_mobile.py", "--config", str(cfg), "--interval", "30", "--port", "8311"]
    live_mobile.main()


if __name__ == "__main__":
    main()
