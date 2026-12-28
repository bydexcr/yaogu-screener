# -*- coding: utf-8 -*-
"""notify_mobile.py —— 手机通知：分级、过滤、冷却后走 Android/系统通知或 Server酱。"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
import urllib.parse
import urllib.request

import notify_policy as policy

_last: dict = {}
_config: dict = {}


def configure(cfg: dict | None) -> None:
    global _config
    _config = dict(cfg or {})


def _cooldown_ok(key: str, seconds: int) -> bool:
    now = time.time()
    if seconds > 0 and now - _last.get(key, 0) < seconds:
        return False
    _last[key] = now
    return True


def _sound_silent(notify_cfg: dict) -> bool:
    env = str(os.environ.get("YAOGU_SOUND", "")).strip().lower()
    if env in ("0", "false", "off", "no"):
        return True
    return not bool(notify_cfg.get("sound", True))


def send(etype: str, title: str, text: str, code: str = "") -> None:
    """按 notify_policy 过滤后发送；同优先级+代码使用分级冷却。"""
    notify_cfg = (_config.get("notify") or {}) if isinstance(_config, dict) else {}
    decision = policy.decide(etype, notify_cfg)
    if not decision["allow"]:
        print(f"[提醒跳过:{decision['reason']}] {title}", flush=True)
        return
    priority = decision["priority"]
    group = decision["group"] + ":" + (code or "market")
    cd = policy.cooldown_seconds(priority, notify_cfg)
    if not _cooldown_ok(priority + ":" + (code or etype), cd):
        return
    silent = _sound_silent(notify_cfg)
    sound_mode = str(notify_cfg.get("sound_mode") or "standard").strip().lower()
    if sound_mode not in ("soft", "standard", "alert"):
        sound_mode = "standard"

    # 1) 安卓 App：原生通知桥按优先级创建渠道、分组并复用通知 ID
    try:
        from java import jclass
        try:
            jclass("com.yaogu.radar.Notifier").callAttr(
                "postPriority", title, text, priority, group, silent, sound_mode)
        except Exception:
            try:
                jclass("com.yaogu.radar.Notifier").callAttr(
                    "postPriority", title, text, priority, group, silent)
            except Exception:
                jclass("com.yaogu.radar.Notifier").callAttr("post", title, text, silent)
        print(f"[通知:{priority}] {title}", flush=True)
        return
    except ImportError:
        pass
    except Exception:
        pass

    # 2) Termux 系统通知
    if shutil.which("termux-notification"):
        try:
            pr = "high" if priority in (policy.PRIORITY_RISK, policy.PRIORITY_EXEC) else "low"
            cmd = ["termux-notification", "--title", title, "--content", text, "--priority", pr]
            if priority == policy.PRIORITY_RISK:
                cmd += ["--vibrate", "300"]
            subprocess.run(cmd, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print(f"[通知:{priority}] {title}", flush=True)
            return
        except Exception:
            pass

    # 3) Server酱：只作为风险/执行提醒的远程兜底，普通观察事件不刷屏
    key = os.environ.get("SERVERCHAN_KEY", "").strip()
    if key and priority in (policy.PRIORITY_RISK, policy.PRIORITY_EXEC):
        try:
            data = urllib.parse.urlencode({"title": title, "desp": text}).encode()
            req = urllib.request.Request(f"https://sctapi.ftqq.com/{key}.send", data=data)
            urllib.request.urlopen(req, timeout=10).read()
            print(f"[推送:{priority}] {title}", flush=True)
            return
        except Exception as e:
            print(f"[推送失败] {e}", flush=True)
    print(f"[提醒:{priority}] {title} | {text}", flush=True)
