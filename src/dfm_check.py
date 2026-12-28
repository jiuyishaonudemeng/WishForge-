"""
WishForge JLCPCB 制造/PCBA 就绪度检查（离线可测，零外部依赖）。

基于 JLCPCB PCBA 常见拒单规则：
1. BOM / PnP（CPL）位号一致性：PnP 中不得出现 BOM 缺失的非机械位号（防止上传被拒）；
2. LCSC 立创编号覆盖率：检查 BOM 行是否具备有效的 Cxxxxx 编号；
3. Gerber 层完整性：校验双层板必备层（GTL/GBL/GTS/GBS/GTO/GBO/GKO或GM1/DRL）
   及四层以上内电铜箔层（G1/G2...）；
4. 板框尺寸范围：对照 JLCPCB 能力边界（6x6mm ~ 500x400mm）。
"""

from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from pathlib import Path
from typing import Dict, List, Set, Tuple

_MECH_REF_RE = re.compile(r"^(?:MH|H|FID|TP)\d*$", re.I)
_LCSC_RE = re.compile(r"^C\d{3,}$", re.I)
_RANGE_RE = re.compile(r"^([A-Za-z]+)(\d+)\s*-\s*([A-Za-z]+)?(\d+)$")
_SIZE_RE = re.compile(r"^([\d.]+)\s*[x×]\s*([\d.]+)\s*mm$", re.I)

_BOM_DES_HEADERS = ("designator", "designators", "reference", "ref", "位号")
_BOM_LCSC_HEADERS = ("supplier part", "lcsc part #", "lcsc part number", "lcsc", "lcsc part", "立创编号")
_PNP_DES_HEADERS = ("designator", "reference", "ref", "位号")
_PNP_LAYER_HEADERS = ("layer", "side", "面", "层")

_REQUIRED_2L_EXTS = {
    "top_copper": (".gtl",),
    "bottom_copper": (".gbl",),
    "top_soldermask": (".gts",),
    "bottom_soldermask": (".gbs",),
    "top_silk": (".gto",),
    "bottom_silk": (".gbo",),
    "outline": (".gko", ".gm1"),
    "drill": (".drl", ".xln", ".exc"),
}


def _expand_designators(raw: str) -> Set[str]:
    out: Set[str] = set()
    for token in re.split(r"[,;\s]+", str(raw or "").strip()):
        tok = token.strip().strip('"').strip("'").upper()
        if not tok:
            continue
        m = _RANGE_RE.match(tok)
        if m:
            p1, n1, p2, n2 = m.group(1), int(m.group(2)), m.group(3) or m.group(1), int(m.group(4))
            if p1 == p2 and n1 <= n2 and (n2 - n1) <= 512:
                for idx in range(n1, n2 + 1):
                    out.add(f"{p1}{idx}")
                continue
        out.add(tok)
    return out


def _read_delimited_rows(text: str) -> Tuple[List[str], List[Dict[str, str]]]:
    cleaned = text.lstrip("\ufeff")
    lines = [ln for ln in cleaned.splitlines() if ln.strip()]
    if not lines:
        return [], []
    delimiter = "\t" if "\t" in lines[0] else ","
    reader = csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter)
    parsed = list(reader)
    if not parsed:
        return [], []
    headers = [str(h).strip() for h in parsed[0]]
    rows: List[Dict[str, str]] = []
    for raw_row in parsed[1:]:
        if not any(str(cell).strip() for cell in raw_row):
            continue
        row = {
            headers[i]: str(raw_row[i]).strip() if i < len(raw_row) else ""
            for i in range(len(headers))
        }
        rows.append(row)
    return headers, rows


def _pick_header(headers: List[str], candidates: Tuple[str, ...]) -> str:
    low_map = {h.strip().lower(): h for h in headers}
    for cand in candidates:
        if cand in low_map:
            return low_map[cand]
    return ""


def _read_bundle_files(source: str) -> Tuple[str, str, List[str]]:
    p = Path(source)
    if p.is_file() and p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p, "r") as zf:
            names = zf.namelist()
            bom_txt = zf.read("BOM.csv").decode("utf-8", errors="replace") if "BOM.csv" in names else ""
            pnp_txt = zf.read("PnP.csv").decode("utf-8", errors="replace") if "PnP.csv" in names else ""
            gbr_entries: List[str] = []
            if "gerber.zip" in names:
                raw_gbr = zf.read("gerber.zip")
                if zipfile.is_zipfile(io.BytesIO(raw_gbr)):
                    with zipfile.ZipFile(io.BytesIO(raw_gbr), "r") as gzf:
                        gbr_entries = gzf.namelist()
            return bom_txt, pnp_txt, gbr_entries

    bom_p = p / "BOM.csv"
    pnp_p = p / "PnP.csv"
    gbr_p = p / "gerber.zip"
    bom_txt = bom_p.read_text(encoding="utf-8", errors="replace") if bom_p.is_file() else ""
    pnp_txt = pnp_p.read_text(encoding="utf-8", errors="replace") if pnp_p.is_file() else ""
    gbr_entries = []
    if gbr_p.is_file() and zipfile.is_zipfile(gbr_p):
        with zipfile.ZipFile(gbr_p, "r") as gzf:
            gbr_entries = gzf.namelist()
    return bom_txt, pnp_txt, gbr_entries


def inspect_jlcpcb_dfm(
    source: str,
    layers: int = 2,
    board_size: str = "",
) -> dict:
    """检查交付目录或交付 ZIP 的 JLCPCB PCBA/制板就绪度。"""
    bom_txt, pnp_txt, gbr_entries = _read_bundle_files(source)
    warnings: List[str] = []

    bom_headers, bom_rows = _read_delimited_rows(bom_txt)
    pnp_headers, pnp_rows = _read_delimited_rows(pnp_txt)

    bom_des_col = _pick_header(bom_headers, _BOM_DES_HEADERS)
    bom_lcsc_col = _pick_header(bom_headers, _BOM_LCSC_HEADERS)
    pnp_des_col = _pick_header(pnp_headers, _PNP_DES_HEADERS)
    pnp_layer_col = _pick_header(pnp_headers, _PNP_LAYER_HEADERS)

    bom_refs: Set[str] = set()
    lcsc_matched = 0
    missing_lcsc_refs: List[str] = []
    for row in bom_rows:
        refs = _expand_designators(row.get(bom_des_col, "")) if bom_des_col else set()
        bom_refs.update(refs)
        lcsc_val = row.get(bom_lcsc_col, "").strip() if bom_lcsc_col else ""
        if _LCSC_RE.match(lcsc_val):
            lcsc_matched += 1
        elif refs:
            missing_lcsc_refs.extend(sorted(refs))

    pnp_refs: Set[str] = set()
    pnp_sides: Set[str] = set()
    for row in pnp_rows:
        if pnp_des_col:
            pnp_refs.update(_expand_designators(row.get(pnp_des_col, "")))
        if pnp_layer_col:
            lv = row.get(pnp_layer_col, "").strip().lower()
            if lv.startswith(("t", "顶")):
                pnp_sides.add("Top")
            elif lv.startswith(("b", "底")):
                pnp_sides.add("Bottom")
    assembly_tier = "Standard (double-sided)" if len(pnp_sides) >= 2 else "Economic (single-sided)"

    # 机械孔/测试点/Mark 点允许仅出现在 PnP 中而不计入 BOM 缺失
    pnp_non_mech = {r for r in pnp_refs if not _MECH_REF_RE.match(r)}
    pnp_only_refs = sorted(pnp_non_mech - bom_refs) if (bom_refs and pnp_des_col) else []
    bom_only_refs = sorted(bom_refs - pnp_refs) if (pnp_refs and bom_des_col) else []

    if bom_rows and bom_lcsc_col and missing_lcsc_refs:
        warnings.append(f"BOM 缺少立创 C 号: {missing_lcsc_refs[:8]}")
    elif bom_rows and not bom_lcsc_col:
        warnings.append("BOM 缺少 LCSC Part # / Supplier Part 列")
    if pnp_only_refs:
        warnings.append(f"PnP 含 BOM 缺失位号（JLCPCB PCBA 会拒单）: {pnp_only_refs[:8]}")
    if bom_only_refs:
        warnings.append(f"BOM 含 PnP 缺失位号（确认是否为手焊插件/缺贴片）: {bom_only_refs[:8]}")

    gbr_lower = [n.lower() for n in gbr_entries]
    missing_layers: List[str] = []
    for label, exts in _REQUIRED_2L_EXTS.items():
        if not any(any(fn.endswith(ext) for ext in exts) for fn in gbr_lower):
            missing_layers.append(label)
    has_paste = any(fn.endswith(".gtp") or fn.endswith(".gbp") for fn in gbr_lower)
    if gbr_entries and pnp_rows and not has_paste:
        warnings.append("Gerber 缺少钢网锡膏层(.GTP/.GBP)，影响 SMT 钢网制作")

    inner_copper_count = sum(
        1 for fn in gbr_lower
        if re.search(r"\.g\d+$", fn) or re.search(r"\.gp\d+$", fn)
    )
    expected_inner = max(0, int(layers or 2) - 2)
    if expected_inner > 0 and inner_copper_count < expected_inner:
        missing_layers.append(f"inner_copper({inner_copper_count}/{expected_inner})")
    if gbr_entries and missing_layers:
        warnings.append(f"Gerber 缺少关键层: {missing_layers}")

    board_size_ok = True
    if board_size:
        m = _SIZE_RE.match(str(board_size).strip())
        if m:
            w_mm, h_mm = float(m.group(1)), float(m.group(2))
            if w_mm < 6 or h_mm < 6 or max(w_mm, h_mm) > 500 or min(w_mm, h_mm) > 400:
                board_size_ok = False
                warnings.append(f"板尺寸超出 JLCPCB 常规双层板范围(6x6~500x400mm): {board_size}")

    pcba_ready = bool(
        bom_rows
        and pnp_rows
        and bom_lcsc_col
        and not missing_lcsc_refs
        and not pnp_only_refs
        and not missing_layers
        and board_size_ok
    )
    return {
        "pcba_ready": pcba_ready,
        "bom_lines": len(bom_rows),
        "bom_refs_count": len(bom_refs),
        "pnp_refs_count": len(pnp_refs),
        "lcsc_column": bom_lcsc_col,
        "lcsc_matched_lines": lcsc_matched,
        "missing_lcsc_refs": missing_lcsc_refs[:20],
        "pnp_only_refs": pnp_only_refs[:20],
        "bom_only_refs": bom_only_refs[:20],
        "gerber_missing_layers": missing_layers,
        "gerber_inner_layers": inner_copper_count,
        "board_size_ok": board_size_ok,
        "assembly_tier": assembly_tier,
        "has_paste_layer": has_paste,
        "warnings": warnings,
    }
