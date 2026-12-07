# -*- coding: utf-8 -*-
"""
notifier.py —— 命中/承接/走弱 消息推送（零依赖，urllib）
支持：serverchan(Server酱)、企业微信群机器人(webhook key)、任意自定义 webhook(JSON POST)。

config.json -> notify:
{
  "channel": "",                 # ""|"serverchan"|"wecom"|"webhook"
  "key": "",                     # serverchan: SCTxxxx / wecom: 机器人key / webhook: 完整URL
  "send_on": ["hit", "confirm", "broken"],   # 需要推送的事件
  "cooldown_sec": 300            # 同一代码同类事件冷却
}
未配置 key/channel 时为空操作，不产生任何网络请求。
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from typing import Dict, Optional

UA = {"User-Agent": "Mozilla/5.0 yaogu-screener/1.2"}


class Notifier:
    def __init__(self, cfg: Optional[dict]):
        cfg = cfg or {}
        self.channel = (cfg.get("channel") or "").strip().lower()
        self.key = (cfg.get("key") or "").strip()
        self.send_on = set(cfg.get("send_on") or [])
        self.cooldown = int(cfg.get("cooldown_sec", 300))
        self._last: Dict[tuple, float] = {}
        self.enabled = bool(self.channel and self.key and self.channel in
                            ("serverchan", "wecom", "webhook"))

    def _ok(self, etype: str, code: str) -> bool:
        if not self.enabled or etype not in self.send_on:
            return False
        key = (etype, code, time.strftime("%Y-%m-%d"))
        now = time.time()
        if now - self._last.get(key, 0) < self.cooldown:
            return False
        self._last[key] = now
        return True

    def send(self, etype: str, title: str, text: str = "", code: str = "") -> bool:
        if not self._ok(etype, code):
            return False
        try:
            if self.channel == "serverchan":
                data = urllib.parse.urlencode({"title": title, "desp": text}).encode()
                url = f"https://sctapi.ftqq.com/{self.key}.send"
                req = urllib.request.Request(url, data=data, headers=UA)
            elif self.channel == "wecom":
                content = f"{title}\n{text}"
                body = json.dumps({"msgtype": "text",
                                   "text": {"content": content, "mentioned_list": []}},
                                  ensure_ascii=False).encode("utf-8")
                url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={self.key}"
                req = urllib.request.Request(url, data=body, headers={**UA, "Content-Type": "application/json"})
            else:  # webhook: URL 直接放 key 字段，POST JSON
                body = json.dumps({"type": etype, "title": title, "text": text,
                                   "time": time.strftime("%Y-%m-%d %H:%M:%S")},
                                  ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(self.key, data=body,
                                             headers={**UA, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                _ = resp.read()
            return True
        except Exception as e:
            print(f"[推送] {self.channel} 发送失败({etype}): {e}", flush=True)
            return False
