# -*- coding: utf-8 -*-
"""PC 引擎声音开关：运行时生效、写入配置、关闭后不再触发 winsound。"""
import json
import threading
from pathlib import Path
from http.server import ThreadingHTTPServer
import urllib.request

from engine import screener as SC
from strategy import Candidate, CycleResult
from web import dashboard as D


def _sound_engine(tmp_path=None):
    eng = object.__new__(SC.ScreenerEngine)
    eng._lock = threading.Lock()
    eng.cfg = {"sound": True, "interval_seconds": 30}
    eng.state = {"sound": True}
    eng.sound_enabled = True
    eng.sound_cli_disabled = False
    eng.config_path = (tmp_path / "config.json") if tmp_path else None
    eng.errors = []
    eng.strategy_hits = {}
    eng._strat_hit_sets = {}
    return eng


def _cand(strategy="limit_break"):
    return Candidate(
        thscode="600000.SH", name="浦发银行", board="main",
        t1_date="2026-12-01", t2_date="2026-11-28",
        t1_pct=6.0, t1_limitup=False, t1_close=10.0,
        t1_volume=1.0, t2_volume=2.0, t1_amount_yi=12.0,
        volume_ratio=0.5, high_ndays=30, high30_margin_pct=1.0,
        strategy=strategy,
    )


def test_set_sound_enabled_updates_state_and_config_atomically(tmp_path):
    eng = _sound_engine(tmp_path)

    assert eng.set_sound_enabled(False) is False
    assert eng.sound_enabled is False
    assert eng.cfg["sound"] is False
    assert eng.state["sound"] is False
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["sound"] is False
    assert saved["interval_seconds"] == 30
    assert not (tmp_path / "config.json.tmp").exists()

    assert eng.set_sound_enabled(True) is True
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["sound"] is True


def test_cli_no_sound_cannot_be_overridden_by_web_toggle():
    eng = _sound_engine()
    eng.sound_cli_disabled = True
    eng.sound_enabled = False

    assert eng.set_sound_enabled(True) is False
    assert eng._beep_allowed(True) is False


def test_strategy_hit_beeps_only_when_sound_is_enabled():
    eng = _sound_engine()
    eng.sound_enabled = False
    res = CycleResult(ts="now", t_date="2026-12-02", t1_date="2026-12-01",
                      t2_date="2026-11-28", pool_size=0)
    original = SC.beep
    calls = []
    SC.beep = lambda ok=True: calls.append(ok)
    try:
        eng._record_strategy_hit(_cand(), res, True, "limit_break")
        assert calls == []

        eng.sound_enabled = True
        eng._strat_hit_sets.clear()
        eng._record_strategy_hit(_cand(), res, True, "limit_break")
        assert calls == [True]
    finally:
        SC.beep = original


def test_all_five_pages_expose_the_sound_toggle():
    web = Path(__file__).resolve().parent.parent / "web"
    for name in ("overview.html", "stock.html", "index.html", "watchlist.html", "review.html"):
        html = (web / name).read_text(encoding="utf-8")
        assert 'id="soundSeg"' in html, name
        assert 'data-sound="1"' in html and 'data-sound="0"' in html, name
    js = (web / "theme.js").read_text(encoding="utf-8")
    assert "/api/sound" in js and "window.__sound" in js


def test_sound_api_reads_and_updates_engine():
    class FakeEngine:
        sound_enabled = True
        sound_cli_disabled = False

        def set_sound_enabled(self, on):
            self.sound_enabled = bool(on)
            return self.sound_enabled

    eng = FakeEngine()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), D._Handler)
    srv.dashboard_state = lambda: "{}"
    srv.dashboard_html = "<html/>"
    srv.dashboard_token = ""
    srv.dashboard_engine = eng
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d/api/sound" % srv.server_address[1]
    try:
        with urllib.request.urlopen(base, timeout=3) as r:
            assert json.loads(r.read().decode("utf-8")) == {"ok": True, "sound": True}
        with urllib.request.urlopen(base + "?on=0", timeout=3) as r:
            assert json.loads(r.read().decode("utf-8")) == {"ok": True, "sound": False}
        assert eng.sound_enabled is False
    finally:
        srv.shutdown()
        srv.server_close()
