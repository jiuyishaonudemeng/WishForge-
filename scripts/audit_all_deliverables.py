#!/usr/bin/env python3
"""
WishForge 全交付包功能连通性审计脚本

用法：
    python scripts/audit_all_deliverables.py
    python scripts/audit_all_deliverables.py --root .
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from src.dfm_check import inspect_jlcpcb_dfm  # noqa: E402
from src.electrical_physics import audit_physical_netlist  # noqa: E402
from src.pads_netlist import latest_pads_name, parse_pads_netlist  # noqa: E402
from src.wish_engine import validate_functional_connectivity  # noqa: E402


def _pads_refs_from_text(text: str):
    """从 PADS 文本网表解析真实引脚连接；失败返回 None。"""
    if not text or "*NET*" not in text:
        return None
    try:
        parsed = parse_pads_netlist(text)
        return parsed["ref_pins"] if parsed.get("ok") else None
    except Exception:
        return None


def _audit_one_zip(label: str, zip_path: Path, group: str = "shipped") -> dict:
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        manifest = json.loads(zf.read("manifest.json").decode("utf-8")) if "manifest.json" in names else {}
        nl_names = [n for n in names if n.startswith("netlist") and n.endswith(".txt")]
        nl_json = None
        if nl_names:
            raw = zf.read(nl_names[0]).decode("utf-8", errors="replace")
            if raw.lstrip().startswith("{"):
                nl_json = json.loads(raw)
        # 优先 PADS 真实连接；取 rev 编号最大的最新网表
        latest_pads = latest_pads_name(names)
        pads_refs = _pads_refs_from_text(zf.read(latest_pads).decode("utf-8", errors="replace")) if latest_pads else None
        gbr_bytes = zf.read("gerber.zip") if "gerber.zip" in names else None
    wiring = manifest.get("wiring") if isinstance(manifest, dict) else None
    drc = manifest.get("drc") if isinstance(manifest, dict) else {}
    rep = validate_functional_connectivity(netlist_json=nl_json, netlist_ref_pins=pads_refs, wiring=wiring)
    phys = audit_physical_netlist(
        netlist_json=nl_json,
        netlist_ref_pins=pads_refs,
        components=manifest.get("components_wished") or manifest.get("components"),
        wish_raw=str(manifest.get("wish", "")),
        gerber_source=gbr_bytes,
        copper_oz=2.0 if "2oz" in str(manifest.get("copper_weight") or (manifest.get("pcb") or {}).get("copperWeight") or "").lower() else 1.0,
    )
    jlc = inspect_jlcpcb_dfm(
        str(zip_path),
        layers=int(manifest.get("layers") or (manifest.get("pcb") or {}).get("layers") or 2),
        board_size=str(manifest.get("board_size") or (manifest.get("pcb") or {}).get("boardSize") or ""),
    )
    return {
        "case": label,
        "group": group,
        "source": str(zip_path),
        "drc_ok": bool(drc.get("ok")),
        "manifest_wired": int((wiring or {}).get("wiredCount", 0) or 0),
        "manifest_nc": int((wiring or {}).get("ncCount", 0) or 0),
        "netlist_connected_pins": rep["metrics"]["total_connected_pins"],
        "total_components": rep["metrics"]["total_components"],
        "func_ok": rep["ok"],
        "phys_ok": bool(phys.get("ok")),
        "phys_summary": phys.get("summary", ""),
        "phys_errors": list(phys.get("errors") or []),
        "pcba_ok": bool(jlc.get("pcba_ready")),
        "pcba_warnings": list(jlc.get("warnings") or []),
        "summary": rep["summary"],
        "errors": rep["errors"],
    }


def _audit_one_dir(label: str, deliv_dir: Path, group: str = "local") -> dict:
    m_p = deliv_dir / "manifest.json"
    nl_p = deliv_dir / "netlist.txt"
    manifest = json.loads(m_p.read_text(encoding="utf-8")) if m_p.is_file() else {}
    nl_json = None
    if nl_p.is_file():
        raw = nl_p.read_text(encoding="utf-8", errors="replace")
        if raw.lstrip().startswith("{"):
            nl_json = json.loads(raw)
    # 优先 PADS 真实连接（目录内可能已有 netlist_pads.net）
    latest_pads = latest_pads_name([f.name for f in deliv_dir.glob("*_pads.net")])
    pads_refs = _pads_refs_from_text((deliv_dir / latest_pads).read_text(encoding="utf-8", errors="replace")) if latest_pads else None
    wiring = manifest.get("wiring") if isinstance(manifest, dict) else None
    drc = manifest.get("drc") if isinstance(manifest, dict) else {}
    rep = validate_functional_connectivity(netlist_json=nl_json, netlist_ref_pins=pads_refs, wiring=wiring)
    phys = audit_physical_netlist(
        netlist_json=nl_json,
        netlist_ref_pins=pads_refs,
        components=manifest.get("components_wished") or manifest.get("components"),
        wish_raw=str(manifest.get("wish", "")),
        gerber_source=str(deliv_dir / "gerber.zip") if (deliv_dir / "gerber.zip").is_file() else None,
        copper_oz=2.0 if "2oz" in str(manifest.get("copper_weight") or (manifest.get("pcb") or {}).get("copperWeight") or "").lower() else 1.0,
    )
    jlc = inspect_jlcpcb_dfm(
        str(deliv_dir),
        layers=int(manifest.get("layers") or (manifest.get("pcb") or {}).get("layers") or 2),
        board_size=str(manifest.get("board_size") or (manifest.get("pcb") or {}).get("boardSize") or ""),
    )
    return {
        "case": label,
        "group": group,
        "source": str(deliv_dir),
        "drc_ok": bool(drc.get("ok")),
        "manifest_wired": int((wiring or {}).get("wiredCount", 0) or 0),
        "manifest_nc": int((wiring or {}).get("ncCount", 0) or 0),
        "netlist_connected_pins": rep["metrics"]["total_connected_pins"],
        "total_components": rep["metrics"]["total_components"],
        "func_ok": rep["ok"],
        "phys_ok": bool(phys.get("ok")),
        "phys_summary": phys.get("summary", ""),
        "phys_errors": list(phys.get("errors") or []),
        "pcba_ok": bool(jlc.get("pcba_ready")),
        "pcba_warnings": list(jlc.get("warnings") or []),
        "summary": rep["summary"],
        "errors": rep["errors"],
    }


def audit_root(root: Path) -> list[dict]:
    results: list[dict] = []
    zip_cases = [
        ("case1_555_orch", root / "tests/test_case_1_555_breathing_led/work/555_breathing_led.zip"),
        ("case2_esp32_orch", root / "tests/test_case_2_esp32_subscreen/work/esp32_subscreen.zip"),
        ("case3_foc_orch", root / "tests/test_case_3_foc_driver/work/foc_driver_840.zip"),
        ("badge_v16_wish", root / "work_badge/badge_v16_wish.zip"),
    ]
    for label, zp in zip_cases:
        if zp.is_file():
            results.append(_audit_one_zip(label, zp, group="shipped"))

    dir_cases = [
        ("wish_555_rev", root / "work/deliverables"),
        ("wish_stm32", root / "work_gen/deliverables"),
        ("wish_hv_power", root / "work_power/deliverables"),
        ("wish_cold_chip", root / "work_cold/deliverables"),
        ("wish_badge", root / "work_badge/deliverables"),
    ]
    for label, dp in dir_cases:
        if (dp / "netlist.txt").is_file():
            results.append(_audit_one_dir(label, dp, group="local"))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="WishForge 全交付包功能连通性审计")
    parser.add_argument("--root", default=str(ROOT_DIR), help="项目根目录")
    parser.add_argument("--shipped-only", action="store_true", help="仅审计竞赛交付白名单 ZIP（4 个）")
    parser.add_argument("--strict-physics", action="store_true", help="将物理真实电气关系失败也计入退出码")
    args = parser.parse_args()
    rows = audit_root(Path(args.root).resolve())
    if args.shipped_only:
        rows = [r for r in rows if r.get("group") == "shipped"]
    if not rows:
        print("未找到任何可审计的交付包。")
        return 1
    failed = 0
    phys_failed = 0
    shipped_rows = [r for r in rows if r.get("group") == "shipped"]
    shipped_fail = sum(1 for r in shipped_rows if not r["func_ok"])
    print(f"{'分组':8s} | {'案例':18s} | {'DRC':5s} | {'功能':4s} | {'物理电气':8s} | {'PCBA':4s} | {'器件':4s} | {'连脚':5s} | 结果/首条物理风险")
    print("-" * 136)
    for r in rows:
        if not r["func_ok"]:
            failed += 1
        if not r.get("phys_ok"):
            phys_failed += 1
        drc_s = "PASS" if r["drc_ok"] else "FAIL"
        fn_s = "PASS" if r["func_ok"] else "FAIL"
        ph_s = "PASS" if r.get("phys_ok") else "FAIL"
        pcba_s = "PASS" if r.get("pcba_ok") else "WARN"
        detail = (
            r["errors"][0][:56] if r["errors"]
            else (r["phys_errors"][0][:56] if r.get("phys_errors") else f"func={r['summary']} phys={r.get('phys_summary', '')}")
        )
        print(
            f"{r.get('group', 'local'):8s} | {r['case']:18s} | {drc_s:5s} | {fn_s:4s} | {ph_s:8s} | {pcba_s:4s} | "
            f"{r['total_components']:4d} | {r['netlist_connected_pins']:5d} | {detail}"
        )
    print("-" * 136)
    print(
        f"交付ZIP功能: {len(shipped_rows) - shipped_fail}/{len(shipped_rows)} 通过 | "
        f"物理真实电气: {len(rows) - phys_failed}/{len(rows)} 通过 | "
        f"功能失败 {failed} 项"
    )
    if args.strict_physics and phys_failed > 0:
        return 3
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
