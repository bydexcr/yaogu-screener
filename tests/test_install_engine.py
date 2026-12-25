# -*- coding: utf-8 -*-
"""scripts/install_engine.py：把 engine/ 与 web/ 铺到运行目录

覆盖：
  · 铺设内容正确（engine/*.py、datasource/、web/ 运行时文件、strategy.py）
  · config.json 不存在时从 config.example.json 生成
  · 已存在的 config.json 绝不被覆盖（里面可能是 API Key / 令牌）
  · --check：一致返回 0；缺文件或内容漂移返回 1
  · 幂等：重复铺设不重复写
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import install_engine as IE   # noqa: E402


def test_engine_files_cover_all_modules():
    rels = {rel for _, rel in IE.engine_files()}
    for must in ("screener.py", "sector_flow.py", "notifier.py", "backtest.py",
                 "_selftest.py", "datasource/hithink_source.py",
                 "datasource/fallback_sources.py", "datasource/base.py"):
        assert must in rels, "engine_files() 缺少 " + must


def test_web_files_include_strategy_and_web():
    rels = {rel for _, rel in IE.web_files()}
    assert "strategy.py" in rels
    assert "web/dashboard.py" in rels
    assert "web/index.html" in rels


def test_mobile_files_include_rest_client():
    rels = {rel for _, rel in IE.mobile_files()}
    assert "mobile/rest_client.py" in rels
    assert "mobile/config_mobile.json" in rels


def test_install_into_empty_dir(tmp_path):
    assert IE.main(["--target", str(tmp_path)]) == 0
    for rel in ("screener.py", "datasource/hithink_source.py", "strategy.py",
                "mobile/rest_client.py", "web/dashboard.py", "config.json"):
        assert (tmp_path / rel).exists(), "没铺出 " + rel
    # config.json 由模板生成
    cfg = (tmp_path / "config.json").read_text(encoding="utf-8")
    assert '"strategy"' in cfg and '"notify"' in cfg


def test_existing_config_is_never_overwritten(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text('{"notify": {"key": "MY-SECRET"}, "web": {"token": "T"}}', encoding="utf-8")
    assert IE.main(["--target", str(tmp_path)]) == 0
    assert "MY-SECRET" in cfg.read_text(encoding="utf-8")     # 原有配置原样保留


def test_install_is_idempotent(tmp_path):
    IE.main(["--target", str(tmp_path)])
    stamp = (tmp_path / "screener.py").stat().st_mtime_ns
    assert IE.main(["--target", str(tmp_path)]) == 0
    assert (tmp_path / "screener.py").stat().st_mtime_ns == stamp   # 没重写


def test_check_reports_sync(tmp_path):
    IE.main(["--target", str(tmp_path)])
    assert IE.main(["--check", "--target", str(tmp_path)]) == 0


def test_check_detects_drift_and_missing(tmp_path, capsys):
    IE.main(["--target", str(tmp_path)])
    (tmp_path / "screener.py").write_text("# 被手改过\n", encoding="utf-8")
    (tmp_path / "web" / "dashboard.py").unlink()
    assert IE.main(["--check", "--target", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "screener.py" in out and "web/dashboard.py" in out


def test_crlf_is_normalized(tmp_path):
    IE.main(["--target", str(tmp_path)])
    data = (tmp_path / "strategy.py").read_bytes()
    assert b"\r\n" not in data          # 统一 LF，避免 git 每次都报改动
