# -*- coding: utf-8 -*-
"""生成 Android 原生通知提示音 WAV（零依赖，可重复生成）。"""
from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "android" / "app" / "src" / "main" / "res" / "raw"
RATE = 44100
AMP = 0.32
GAP = 0.045

SPECS = {
    "notify_soft.wav": [(660, 0.24)],
    "notify_standard.wav": [(1200, 0.18), (1600, 0.18)],
    "notify_alert.wav": [(900, 0.13), (1300, 0.13), (1800, 0.24)],
}


def tone(freq: float, seconds: int) -> bytes:
    total = int(seconds * RATE)
    out = bytearray()
    for i in range(total):
        env = min(1.0, i / (RATE * 0.012), (total - i) / (RATE * 0.018))
        sample = int(32767 * AMP * math.sin(2 * math.pi * freq * i / RATE) * env)
        out.extend(struct.pack("<h", sample))
    return bytes(out)


def main() -> None:
    RAW.mkdir(parents=True, exist_ok=True)
    silence = b"\x00\x00" * int(GAP * RATE)
    for name, parts in SPECS.items():
        pcm = silence.join(tone(freq, sec) for freq, sec in parts)
        path = RAW / name
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(RATE)
            wf.writeframes(pcm)
        print(f"[sound] {path.name} {len(pcm) / 2 / RATE:.2f}s {path.stat().st_size} bytes")


if __name__ == "__main__":
    main()
