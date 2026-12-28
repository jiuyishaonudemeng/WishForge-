#!/usr/bin/env python3
"""
WishForge 竞赛干净包白名单打包脚本（Step 4）

严格采用白名单制，只装入交付必需的源码、测试脚本、文档、演示素材与 3 个测试案例交付 ZIP；
彻底排除 .git/、__pycache__/、*.pyc、logs/、work*/ 中间产物与临时文件。

用法：
    python scripts/package_competition.py
    python scripts/package_competition.py --output WishForge_competition_clean.zip
"""

from __future__ import annotations

import argparse
import os
import sys
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent

# 根目录允许打包的顶层文件（白名单）
WHITELIST_ROOT_FILES = [
    "README.md",
    "LICENSE",
    "wish.py",
    "wishforge.py",
    "wish.md",
    ".gitignore",
]

# 允许递归打包的目录及后缀白名单
WHITELIST_DIRS = {
    "src": {".py", ".js"},
    "docs": {".md"},
    "scripts": {".py"},
    "demo": {".webm", ".mp4", ".png", ".jpg", ".jpeg", ".gif", ".log", ".md"},
}

# tests/ 白名单：仅测试脚本 .py 与 3 个测试案例的最终交付 ZIP（排除中间 work/work/、_projects/、_eda_js/）
WHITELIST_TEST_DELIVERABLE_ZIPS = {
    "tests/test_case_1_555_breathing_led/work/555_breathing_led.zip",
    "tests/test_case_2_esp32_subscreen/work/esp32_subscreen.zip",
    "tests/test_case_3_foc_driver/work/foc_driver_840.zip",
}

# 徽章案例交付 ZIP（256/256 交叉点、DRC 全绿，随 demo 一起交付）
WHITELIST_BADGE_DELIVERABLE_ZIPS = {
    "work_badge/badge_v16_wish.zip",
}

FORBIDDEN_PARTS = {".git", "__pycache__", "logs"}
FORBIDDEN_SUFFIXES = {".pyc", ".pyo"}


def collect_whitelist_files(root: Path) -> list[tuple[Path, str]]:
    """按严格白名单收集待打包文件，返回 (绝对路径, ZIP 内相对路径) 列表。"""
    collected: list[tuple[Path, str]] = []

    for rel in WHITELIST_ROOT_FILES:
        p = root / rel
        if p.is_file():
            collected.append((p, f"WishForge/{rel}"))

    for dir_name, allowed_exts in WHITELIST_DIRS.items():
        base = root / dir_name
        if not base.is_dir():
            continue
        for dp, dn, fns in os.walk(base):
            dn[:] = sorted(d for d in dn if d not in FORBIDDEN_PARTS and not d.startswith("."))
            for fn in sorted(fns):
                p = Path(dp) / fn
                if p.suffix.lower() in allowed_exts and p.suffix.lower() not in FORBIDDEN_SUFFIXES:
                    rel_posix = p.relative_to(root).as_posix()
                    collected.append((p, f"WishForge/{rel_posix}"))

    # tests/ 下仅收集 .py 文件
    tests_dir = root / "tests"
    if tests_dir.is_dir():
        for dp, dn, fns in os.walk(tests_dir):
            dn[:] = sorted(
                d for d in dn
                if d not in FORBIDDEN_PARTS and d not in ("work", "_projects", "_eda_js") and not d.startswith(".")
            )
            for fn in sorted(fns):
                p = Path(dp) / fn
                if p.suffix.lower() == ".py":
                    rel_posix = p.relative_to(root).as_posix()
                    collected.append((p, f"WishForge/{rel_posix}"))

    # 明确加入 3 个测试案例交付 ZIP
    for rel_zip in sorted(WHITELIST_TEST_DELIVERABLE_ZIPS):
        p = root / rel_zip
        if p.is_file():
            collected.append((p, f"WishForge/{rel_zip}"))

    # 明确加入徽章案例交付 ZIP（放 deliverables/ 下，避免 work_ 前缀）与 demo
    for rel_zip in sorted(WHITELIST_BADGE_DELIVERABLE_ZIPS):
        p = root / rel_zip
        if p.is_file():
            collected.append((p, f"WishForge/deliverables/badge/{p.name}"))

    return collected


def verify_clean_zip(zip_path: Path) -> dict:
    """强校验生成的 ZIP 不含任何黑名单污染文件。"""
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
    violations = []
    for n in names:
        parts = [pt for pt in n.split("/") if pt]
        if any(pt in FORBIDDEN_PARTS for pt in parts):
            violations.append(f"forbidden_dir:{n}")
        if any(n.lower().endswith(sfx) for sfx in FORBIDDEN_SUFFIXES):
            violations.append(f"forbidden_ext:{n}")
        # 顶层 work / work_* 中间产物禁止出现
        if len(parts) >= 2 and (parts[1] == "work" or parts[1].startswith("work_")):
            violations.append(f"forbidden_work:{n}")
    if violations:
        raise RuntimeError(f"竞赛包白名单校验失败，发现禁止项: {violations[:10]}")
    return {
        "file_count": len(names),
        "zip_bytes": zip_path.stat().st_size,
        "entries": names,
    }


def verify_deliverable_zips(root: Path) -> list[dict]:
    """打包前强校验白名单内全部交付 ZIP 的 DRC 与功能连通性。"""
    sys.path.insert(0, str(root))
    from tests.assertions import assert_functional_connectivity
    import json as _json

    results = []
    all_zips = sorted(WHITELIST_TEST_DELIVERABLE_ZIPS | WHITELIST_BADGE_DELIVERABLE_ZIPS)
    for rel_zip in all_zips:
        zp = root / rel_zip
        if not zp.is_file():
            raise RuntimeError(f"交付白名单 ZIP 缺失: {zp}")
        with zipfile.ZipFile(zp, "r") as zf:
            if "manifest.json" not in zf.namelist():
                raise RuntimeError(f"交付 ZIP 缺少 manifest.json: {rel_zip}")
            manifest = _json.loads(zf.read("manifest.json").decode("utf-8"))
        drc = manifest.get("drc") or {}
        if drc.get("ok") is not True:
            raise RuntimeError(f"交付 ZIP DRC 未通过 ({rel_zip}): {drc.get('errors')}")
        rep = assert_functional_connectivity(zip_path=str(zp), manifest=manifest)
        results.append({"zip": rel_zip, "summary": rep["summary"], "drc_ok": True})
    return results


def build_package(output_path: Path, root: Path = ROOT_DIR, verify_deliverables: bool = True) -> dict:
    if verify_deliverables:
        verify_deliverable_zips(root)
    files = collect_whitelist_files(root)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for src_p, arcname in files:
            zf.write(src_p, arcname)
    report = verify_clean_zip(output_path)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="WishForge 白名单干净竞赛包打包脚本")
    parser.add_argument(
        "-o", "--output",
        default=str(ROOT_DIR.parent / "WishForge_competition_clean.zip"),
        help="输出 ZIP 路径",
    )
    parser.add_argument("--skip-verify", action="store_true", help="跳过打包前交付 ZIP 功能连通性/DRC 强校验")
    args = parser.parse_args()
    out_p = Path(args.output).resolve()
    rep = build_package(out_p, ROOT_DIR, verify_deliverables=not args.skip_verify)
    print(f"[OK] 已生成干净竞赛包: {out_p}")
    print(f"     文件数: {rep['file_count']} | 体积: {rep['zip_bytes'] / 1024 / 1024:.2f} MB ({rep['zip_bytes']} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
