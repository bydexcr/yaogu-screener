# -*- coding: utf-8 -*-
"""install_engine.py —— 把仓库里的 PC 引擎代码铺到一个可运行的运行目录

为什么要有这个脚本
    引擎（screener.py / datasource/ …）历史上只存在于本机运行目录，没进版本库，
    换机或重装就丢，也不知道运行时那份和源码漂移了多少。
    现在源码在仓库 engine/ 下，用本脚本铺出去：

        python scripts/install_engine.py                 # 铺到默认运行目录
        python scripts/install_engine.py --target D:\\xxx # 指定运行目录
        python scripts/install_engine.py --check         # 只对比，不写盘（漂移检测）

铺什么
    engine/*.py           → <target>/*.py
    engine/datasource/*   → <target>/datasource/
    mobile/*.py + config  → <target>/mobile/       ← PC 网页数据层复用 rest_client
    web/（运行时清单）    → <target>/web/        ← 与 web/ 保持唯一源，不复制两份
    strategy.py           → <target>/strategy.py

不碰什么
    config.json（不存在才从 config.example.json 生成，绝不覆盖已有配置，避免抹掉 key）
    data/  output/  等本机数据与产物
"""
from __future__ import annotations

import argparse
import filecmp
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "engine"
DEFAULT_TARGET = Path(r"D:\DeepSeek_workspace\yaogu_screener")

sys.path.insert(0, str(ROOT / "scripts"))
from check_sync import RUNTIME_WEB        # noqa: E402  与 web/ 同步共用同一份清单


def engine_files() -> list[tuple[Path, str]]:
    """返回 [(源文件, 相对目标路径)]，覆盖 engine/ 下的 py 与 datasource/。"""
    out: list[tuple[Path, str]] = []
    for p in sorted(ENGINE.glob("*.py")):
        out.append((p, p.name))
    ds = ENGINE / "datasource"
    if ds.is_dir():
        for p in sorted(ds.glob("*.py")):
            out.append((p, "datasource/" + p.name))
    return out


def web_files() -> list[tuple[Path, str]]:
    """仓库 web/ 的运行时文件 + strategy.py（与 sync_all 的口径一致）。"""
    out: list[tuple[Path, str]] = []
    for name in RUNTIME_WEB:
        src = ROOT / "web" / name
        if src.exists():
            out.append((src, "web/" + name))
    st = ROOT / "strategy.py"
    if st.exists():
        out.append((st, "strategy.py"))
    return out


def mobile_files() -> list[tuple[Path, str]]:
    """返回 mobile 运行时文件；PC 版 stock_data 也依赖 mobile/rest_client.py。"""
    out: list[tuple[Path, str]] = []
    mobile = ROOT / "mobile"
    for p in sorted(mobile.glob("*.py")):
        out.append((p, "mobile/" + p.name))
    cfg = mobile / "config_mobile.json"
    if cfg.exists():
        out.append((cfg, "mobile/config_mobile.json"))
    return out


def _same(a: Path, b: Path) -> bool:
    try:
        return a.exists() and b.exists() and filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="把 engine/ 与 web/ 铺到运行目录")
    ap.add_argument("--target", default=str(DEFAULT_TARGET), help="运行目录（引擎工作目录）")
    ap.add_argument("--check", action="store_true", help="只对比不写盘；有漂移返回 1")
    ap.add_argument("--init-config", action="store_true",
                    help="config.json 不存在时从 config.example.json 生成（默认也会做）")
    args = ap.parse_args(argv)

    target = Path(args.target).expanduser().resolve()
    jobs = engine_files() + mobile_files() + web_files()

    if args.check:
        drift = []
        missing = []
        for src, rel in jobs:
            dst = target / rel
            if not dst.exists():
                missing.append(rel)
            elif not _same(src, dst):
                drift.append(rel)
        print("检查目录：%s" % target)
        if missing:
            print("\n运行目录缺少 %d 个文件：" % len(missing))
            for m in missing:
                print("   -", m)
        if drift:
            print("\n与仓库不一致 %d 个文件（运行时可能被手改过）：" % len(drift))
            for d in drift:
                print("   *", d)
        if not missing and not drift:
            print("\n[OK] 运行目录与仓库源码一致（%d 个文件）" % len(jobs))
            return 0
        return 1

    target.mkdir(parents=True, exist_ok=True)
    written = 0
    for src, rel in jobs:
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        data = src.read_bytes().replace(b"\r\n", b"\n")      # 统一 LF
        if dst.exists() and dst.read_bytes() == data:
            continue
        dst.write_bytes(data)
        written += 1

    cfg = target / "config.json"
    if not cfg.exists():
        ex = ENGINE / "config.example.json"
        if ex.exists():
            shutil.copyfile(ex, cfg)
            print("[配置] 已从 config.example.json 生成 %s（记得填 API Key / 令牌）" % cfg)

    print("铺设完成，实际写入 %d 个文件（共 %d 个目标）→ %s" % (written, len(jobs), target))
    if written == 0:
        print("（全部已是最新）")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
