"""
PADS 格式网表解析器。

嘉立创eda的 sch_Netlist.getNetlist('PADS') 返回含真实引脚连接的文本网表，
而 sch_ManufactureData.getNetlistFile() 返回的器件属性 JSON 中 pinInfoMap[].net 全空
（无法用于功能连通性验证）。本模块把 PADS 文本解析成统一结构。

PADS 格式（示例）：
    *PART*       ITEMS
    U1      SOP-8
    ...
    *NET*
    *SIGNAL* VCC
    U1.8 U1.4 J1.A4B9 R1.1
    C3.1
    *SIGNAL* GND
    U1.1 D1.2 C1.2
    *END*     OF ASCII OUTPUT FILE
"""

from __future__ import annotations

import re
from typing import Dict, List, Tuple


def parse_pads_netlist(text: str) -> dict:
    """
    解析 PADS 网表文本，返回：
    {
      "ok": bool,
      "components": {ref: footprint},
      "nets": {net_name: [(ref, pin), ...]},
      "ref_pins": {ref: [(pin, net_name), ...]},   # 功能验证直接消费
      "net_count": int,
      "connection_count": int,
    }
    """
    result = {
        "ok": False,
        "components": {},
        "nets": {},
        "ref_pins": {},
        "net_count": 0,
        "connection_count": 0,
    }
    if not text or "*NET*" not in text:
        return result

    lines = text.splitlines()
    section = ""
    current_net = ""

    # REF.PIN：REF 可含字母数字/下划线，PIN 可含字母数字/斜杠/#/下划线
    pin_token = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)\.([A-Za-z0-9_/#$-]+)$")

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("*PART*"):
            section = "PART"
            continue
        if line.startswith("*NET*"):
            section = "NET"
            continue
        if line.startswith("*END*"):
            section = ""
            current_net = ""
            continue
        if line.startswith("*SIGNAL*"):
            current_net = line[len("*SIGNAL*"):].strip()
            if current_net:
                result["nets"].setdefault(current_net, [])
            continue
        if line.startswith("*"):
            # 其它 PADS 段（*REMARK* 等）忽略
            continue

        if section == "PART":
            parts = line.split()
            if len(parts) >= 2:
                result["components"][parts[0]] = " ".join(parts[1:])
        elif section == "NET" and current_net:
            for token in line.split():
                m = ref_pin = pin_token.match(token)
                if not m:
                    continue
                ref, pin = m.group(1), m.group(2)
                result["nets"][current_net].append((ref, pin))
                result["ref_pins"].setdefault(ref, []).append((pin, current_net))
                result["connection_count"] += 1

    result["net_count"] = len(result["nets"])
    result["ok"] = result["connection_count"] > 0
    return result


def pads_rev_key(name: str) -> int:
    """从 netlist_revN_pads.net 文件名提取改版序号，无序号返回 0。"""
    m = re.search(r"rev(\d+)", str(name or ""), re.I)
    return int(m.group(1)) if m else 0


def latest_pads_name(names) -> str:
    """从路径/文件名集合中选出改版序号最大的 *_pads.net（无则返回空串）。"""
    cands = [str(n) for n in (names or []) if str(n).endswith("_pads.net")]
    if not cands:
        return ""
    cands.sort(key=pads_rev_key)
    return cands[-1]


def count_pads_signals(text: str) -> int:
    """统计 PADS 文本网表中 *SIGNAL* 网络数量。"""
    if not text or "*NET*" not in text:
        return 0
    return len(re.findall(r"^\s*\*SIGNAL\*\s+\S+", text, re.M))


def ref_pins_for_validation(text: str) -> Dict[str, List[Tuple[str, str]]]:
    """便捷函数：直接返回 {ref: [(pin, net), ...]}。"""
    return parse_pads_netlist(text)["ref_pins"]
