"""
WishForge 物理真实电气关系审计器（基于真实导出网表，独立于 DRC）。

只看 DRC=0 无法发现“会冒烟/不上电/点不亮/按键失效/反接/参数超限”的真实物理错误。
本模块直接基于导出的真实连接（PADS *NET* 文本网表 + getNetlistFile 的真实引脚名/器件属性）
逐项验证硬件上电前必须成立的物理电气关系，并计算关键物理工作点指标（LED 电流、
电阻功耗、NE555 振荡频率、TP4056 充电电流、稳压器耐压裕量）：

硬错误（ok=False）：
 1. no_hv_on_lv_or_reg_out_pins — 严禁 12V/24V/PVDD 灌入 GVDD/AVDD/DVDD/VDD-SPI/3V3 等低压或内部稳压输出脚；
                                  严禁 5V/12V/24V/VBUS 灌入 3.3V MCU/传感器电源脚。
 2. no_two_pin_self_short       — 电阻/电容/电感/二极管两脚严禁短接在同一网络。
 3. no_single_pin_exported_net  — 导出网表严禁单脚悬空网络。
 4. no_resistor_rail_short      — 电阻不得直接跨接电源-地或两个不同电源轨。
 5. power_rail_source_connected — 支持经保险丝 F* 传导；输入孤岛或无来源负载轨判红。
 6. led_polarity_and_limiting   — 离散 LED 极性与限流；点阵 LED 极性（A->ROW, K->COM）。
 7. led_current_safe            — 估算离散 LED 正向电流 I_F 与限流电阻功耗，超 20mA 或 0.08W(0603) 判红。
 8. regulator_pin_integrity     — LDO VIN/VOUT/GND 互异且接地；Buck SW 接电感与阴极朝 SW 的续流管。
 9. regulator_vin_abs_max       — 检查 ME6211(6V)/AMS1117(15V)/XL4015(36V)/LM2596(40V) 输入耐压。
10. typec_cc_real_pulldown      — USB Type-C CC1/CC2 经两颗独立 ~5.1kΩ 电阻下拉到 GND。
11. typec_reversible_pairs      — 若 USB DP/DM 已接，校验 A6/B6 同网、A7/B7 同网（防正反插失效）。
12. i2c_real_pullup_to_power    — I2C SDA/SCL 必须经电阻上拉到有效电源轨（3V3/5V/VCC）。
13. crystal_real_load_caps      — 无源晶振 HSE_IN/HSE_OUT 必须各经电容接 GND。
14. uart_tx_rx_crossover        — UART_TX/RX 连接双 IC 时必须 TX<->RX 交叉，严禁 TX-TX / RX-RX。
15. boot0_strapping_valid       — STM32/CH32/GD32 BOOT0 按键严禁接 GND（应拉高至 3V3）且不得悬空。
16. flyback_diode_polarity      — 感性负载续流二极管阴极接正电源轨、阳极接低边开关节点（严禁反接）。
17. no_button_power_short       — 按键开关不得直接跨接电源轨与 GND。
18. ne555_topology_valid        — NE555 RESET 不得接地，TRIG/THRES 需连通并计算真实振荡频率。

工程告警（warn_only=True，不阻断功能但必须人工复核）：
- mcu_vbat_connected            — STM32/CH32/GD32 VBAT 脚建议接 3V3（ST AN2586）。
- ic_decoupling_real_netlist    — 校验各电源轨有真实去耦电容跨接电源-地。
- i2c_5v_level_compatibility    — 3.3V 主控 + 5V 从机 I2C 上拉至 5V 时提示核查 FT 5V 耐压。
- lsm6ds3_spi_mode_pins         — SPI 模式下 SDx/SCx 建议接 GND/VDDIO。
- typec_eh_shield_emc           — Type-C 金属外壳脚 EH 全浮空（ESD/EMI 风险）。
- fuse_rating_matches_wish      — 愿望指定小电流（如 0.75A）但选型为大电流 PTC（如 4.0A）。
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple, Union

def _find_ngspice() -> Optional[str]:
    """查找本地可用的 ngspice 可执行文件（零硬编码个人用户名）。"""
    env_exe = os.environ.get("NGSPICE_EXE", "").strip()
    if env_exe and os.path.isfile(env_exe):
        return env_exe
    for name in ("ngspice_con", "ngspice"):
        found = shutil.which(name)
        if found:
            return found
    home_cand = Path.home() / "tools" / "ngspice" / "Spice64" / "bin" / "ngspice_con.exe"
    if home_cand.is_file():
        return str(home_cand)
    return None


def _simulate_buck_lc_ngspice(l_h: float, c_f: float, r_load_ohm: float = 10.0) -> Optional[Dict[str, float]]:
    """使用 ngspice -b 对实际提取的 Buck L/C 参数执行 AC 扫频（含 DCR/ESR）。"""
    exe = _find_ngspice()
    if not exe or l_h <= 0 or c_f <= 0:
        return None
    cir_text = (
        "* WishForge Buck LC AC check\n"
        "V1 in 0 AC 1\n"
        f"L1 in sw {l_h:.9g}\n"
        "R_dcr sw out 0.1\n"
        f"C1 out esr_n {c_f:.9g}\n"
        "R_esr esr_n 0 0.05\n"
        f"R_load out 0 {r_load_ohm:.6g}\n"
        ".ac dec 40 50 500k\n"
        ".control\n"
        "run\n"
        "meas ac f3db when vdb(out)=-3 fall=1\n"
        "meas ac peak_db max vdb(out)\n"
        "quit 0\n"
        ".endc\n"
        ".end\n"
    )
    cir_path = ""
    try:
        fd, cir_path = tempfile.mkstemp(prefix="wf_lc_", suffix=".cir")
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(cir_text)
        proc = subprocess.run(
            [exe, "-b", cir_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=6,
            check=False,
        )
        out_txt = (proc.stdout or b"").decode("utf-8", errors="ignore") + "\n" + (proc.stderr or b"").decode("utf-8", errors="ignore")
        m_f3 = re.search(r"f3db\s*=\s*([0-9.eE+-]+)", out_txt, re.I)
        m_pk = re.search(r"peak_db\s*=\s*([0-9.eE+-]+)", out_txt, re.I)
        res: Dict[str, float] = {}
        if m_f3:
            res["f3db_hz"] = round(float(m_f3.group(1)), 1)
        if m_pk:
            res["peak_db"] = round(float(m_pk.group(1)), 2)
        return res if res else None
    except Exception:
        return None
    finally:
        if cir_path and os.path.isfile(cir_path):
            try:
                os.remove(cir_path)
            except OSError:
                pass


_PWR_RE = re.compile(
    r"^(?:VCC|VDD|VBUS|VBAT|VIN|VOUT|PVDD|1V1_CORE|\+?1V\d|\+?3V3|\+?3\.3V|\+?5V|\+?12V|\+?24V|PWR)$",
    re.I,
)
_HV_RE = re.compile(r"^(?:\+?12V|\+?24V|PVDD)$", re.I)
_MID_OR_HV_RE = re.compile(r"^(?:\+?5V|VBUS|\+?12V|\+?24V|PVDD)$", re.I)
_GND_RE = re.compile(r"^(?:GND|VSS|AGND|PGND|DGND|GND_\w+)$", re.I)
_LV_OR_REGOUT_PIN_RE = re.compile(
    r"^(?:VDD[-_]?SPI|VDDIO|VLOGIC|IOVDD|VDD3P3|GVDD|AVDD|DVDD|VREG_VOUT|VCAP)$",
    re.I,
)
_IC_3V3_RE = re.compile(r"ch32|stm32|gd32|esp32|rp2040|lsm6ds3|sn65hvd230|nrf52", re.I)
_STM_CH_RE = re.compile(r"stm32|ch32|gd32", re.I)
_LDO_RE = re.compile(r"ams1117|me6211", re.I)
_BUCK_RE = re.compile(r"lm2596|xl4015", re.I)
_TYPEC_RE = re.compile(r"type-c|usb-c", re.I)
_R_5K1_RE = re.compile(r"5\.1k|5101|c23186", re.I)
_I2C_NET_RE = re.compile(r"^I2C\d*_(?:SDA|SCL)$", re.I)
_XTAL_NET_RE = re.compile(r"^(?:HSE_IN|HSE_OUT|XTAL1|XTAL2|XIN|XOUT)$", re.I)

_RAIL_VOLTAGES: Dict[str, float] = {
    "1V1_CORE": 1.1, "1V8": 1.8, "+1V8": 1.8,
    "3V3": 3.3, "+3V3": 3.3, "3.3V": 3.3, "+3.3V": 3.3,
    "VBAT": 3.7,
    "5V": 5.0, "+5V": 5.0, "VBUS": 5.0,
    "12V": 12.0, "+12V": 12.0,
    "24V": 24.0, "+24V": 24.0, "PVDD": 24.0,
}

_REG_VIN_ABS_MAX: List[Tuple[str, float]] = [
    ("me6211", 6.0),
    ("ams1117", 15.0),
    ("xl4015", 36.0),
    ("lm2596", 40.0),
]

# 实测核验自 LCSC 官方参数表的关键耐压/耐流参数（单位：V / A / °C/W）
_KNOWN_CAP_VMAX: Dict[str, float] = {
    "c19702": 10.0,     # CL10A106KP8NNNC 10uF 0603 X5R 10V
    "c14663": 50.0,     # CC0603KRX7R9BB104 100nF 0603 X7R 50V
    "c105620": 50.0,    # CC0603JRNPO9BN220 22pF 0603 NP0 50V
    "c54916841": 50.0,  # CC1206X7R50V106KN 10uF 1206 X7R 50V
    "c54916851": 50.0,  # CC1206X5R50V106MN 10uF 1206 X5R 50V
    "c53084452": 50.0,  # CC1210X7R50V106KN 10uF 1210 X7R 50V
    "c46867109": 50.0,  # 10UF50VC110GL 50V
    "c2836438": 50.0,   # RVT22UF50V
}
_KNOWN_MOS_VDS: Dict[str, float] = {
    "si2312": 20.0, "irlml2502": 20.0,
    "ao3400": 30.0, "c700953": 30.0, "ao3406": 30.0, "si2306": 30.0,
    "dmn6075": 60.0, "c5122015": 60.0, "2n7002": 60.0, "c727149": 60.0, "nce6005": 60.0,
    "bss123": 100.0, "c2903845": 100.0,
}


def _parse_cap_vmax(blob: str) -> Optional[float]:
    """从 LCSC C 号、三星 CL / 国巨 CC 命名编码或显式文本解析电容额定耐压（V）。"""
    low = blob.lower()
    for c_key, vmax in _KNOWN_CAP_VMAX.items():
        if c_key in low:
            return vmax
    m_exp = re.search(r"(\d+(?:\.\d+)?)\s*v(?:dc)?(?![a-z])", blob, re.I)
    if m_exp:
        v = float(m_exp.group(1))
        if 2.5 <= v <= 1000.0:
            return v
    # 三星 CL: CL10A106KP8NNNC -> 字母 Q=6.3, P=10, O=16, A=25, L=35, B=50, C=100
    m_sam = re.search(r"\bCL\d{2}[A-Z]\d{3}[A-Z]([QPOALBC])", blob, re.I)
    if m_sam:
        return {"Q": 6.3, "P": 10.0, "O": 16.0, "A": 25.0, "L": 35.0, "B": 50.0, "C": 100.0}.get(m_sam.group(1).upper())
    # 国巨 CC: CC0603KRX7R9BB104 -> 5=6.3, 6=10, 7=16, 8=25, 9=50, 0=100
    m_yag = re.search(r"\bCC\d{4}[A-Z]{2}(?:X[57]R|NP0|C0G)([567890])", blob, re.I)
    if m_yag:
        return {"5": 6.3, "6": 10.0, "7": 16.0, "8": 25.0, "9": 50.0, "0": 100.0}.get(m_yag.group(1))
    return None


def _parse_henries(blob: str) -> Optional[float]:
    """从型号(如 SWPA5040S470MT -> 47uH)或文本解析电感值（H）。"""
    m_txt = re.search(r"(\d+(?:\.\d+)?)\s*(u|µ|m|n)?h\b", blob, re.I)
    if m_txt:
        val = float(m_txt.group(1))
        unit = (m_txt.group(2) or "").lower()
        return val * (1e-6 if unit in ("u", "µ") else (1e-3 if unit == "m" else (1e-9 if unit == "n" else 1.0)))
    m_swpa = re.search(r"SWPA\d{4}[A-Z](\d{2})(\d)", blob, re.I)
    if m_swpa:
        return float(int(m_swpa.group(1)) * (10 ** int(m_swpa.group(2)))) * 1e-6
    return None


def _parse_mos_vds(blob: str) -> Optional[float]:
    low = blob.lower()
    for key_m, vds in _KNOWN_MOS_VDS.items():
        if key_m in low:
            return vds
    m_vds = re.search(r"vdss\)?\s*[:：=\s]\s*(\d+(?:\.\d+)?)\s*v", blob, re.I)
    if m_vds:
        return float(m_vds.group(1))
    m_dt = re.search(r"drain to source voltage\s*[:：=\s]\s*(\d+(?:\.\d+)?)\s*v", blob, re.I)
    if m_dt:
        return float(m_dt.group(1))
    return None


def _parse_mos_vgsth(blob: str) -> Optional[float]:
    m_vt = re.search(r"vgs\(th\)(?:@[^:;]+)?\)?\s*[:：=\s]\s*(\d+(?:\.\d+)?)\s*(m)?v", blob, re.I)
    if m_vt:
        val = float(m_vt.group(1))
        return val / 1000.0 if m_vt.group(2) else val
    return None


def _parse_ohms(blob: str) -> Optional[float]:
    """从厚声料号(如 0603WAF1001T5E/4701/2001/1002/5101/1200)或值文本解析阻值（Ω）。"""
    m_code = re.search(r"0\d{3}WAF(\d{3})(\d)T5E", blob, re.I)
    if m_code:
        return float(int(m_code.group(1)) * (10 ** int(m_code.group(2))))
    m_val = re.search(r"(\d+(?:\.\d+)?)\s*(k|m|ω|ohm)?(?:\b|(?=\s|$))", blob, re.I)
    if m_val:
        num = float(m_val.group(1))
        unit = (m_val.group(2) or "").lower()
        if unit == "k":
            return num * 1000.0
        if unit == "m":
            return num * 1_000_000.0
        if unit in ("ω", "ohm") and num > 0:
            return num
    return None


def _parse_farads(blob: str) -> Optional[float]:
    """从电容料号/值文本解析容值（F）。"""
    m_val = re.search(r"(\d+(?:\.\d+)?)\s*(p|n|u|µ)f", blob, re.I)
    if m_val:
        num = float(m_val.group(1))
        unit = m_val.group(2).lower()
        mult = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6}.get(unit, 0.0)
        return num * mult if mult else None
    if re.search(r"cl10a106|c19702", blob, re.I):
        return 10e-6
    if re.search(r"krx7r9bb104|c14663", blob, re.I):
        return 100e-9
    if re.search(r"bn220|c105620", blob, re.I):
        return 22e-12
    return None


def _rail_voltage(net_u: str) -> Optional[float]:
    return _RAIL_VOLTAGES.get(net_u.upper())


def _extract_pin_directory(netlist_json: Optional[dict]) -> Dict[str, Dict[str, str]]:
    """返回 {REF_U: {PIN_NUM_U: PIN_NAME_U}}。"""
    pin_dir: Dict[str, Dict[str, str]] = {}
    if not isinstance(netlist_json, dict):
        return pin_dir
    for cv in (netlist_json.get("components") or {}).values():
        if not isinstance(cv, dict):
            continue
        props = cv.get("props") or {}
        des = str(props.get("Designator", "")).strip().upper()
        if not des:
            continue
        pmap: Dict[str, str] = {}
        for pk, pv in (cv.get("pinInfoMap") or {}).items():
            if not isinstance(pv, dict):
                continue
            pnum = str(pv.get("number") or pk).strip().upper()
            pname = str(pv.get("name") or pnum).strip().upper()
            if pnum:
                pmap[pnum] = pname
        if pmap:
            pin_dir[des] = pmap
    return pin_dir


def _extract_comp_meta(
    netlist_json: Optional[dict],
    components: Optional[List[dict]] = None,
) -> Dict[str, dict]:
    meta: Dict[str, dict] = {}
    for c in (components or []):
        ref = str(c.get("ref", "")).strip().upper()
        if ref:
            meta[ref] = {
                "ref": ref,
                "name": str(c.get("name", "")),
                "keyword": str(c.get("keyword", "")),
                "c_number": str(c.get("c_number", "")),
                "role": str(c.get("role", "")).lower(),
                "value": "",
            }
    if isinstance(netlist_json, dict):
        for cv in (netlist_json.get("components") or {}).values():
            if not isinstance(cv, dict):
                continue
            props = cv.get("props") or {}
            des = str(props.get("Designator", "")).strip().upper()
            if not des:
                continue
            part = str(props.get("Manufacturer Part") or props.get("Name") or props.get("DeviceName") or "")
            if part.startswith("="):
                part = str(props.get("DeviceName") or "")
            desc_parts = [
                str(props.get("LCSC Part Name") or ""),
                str(props.get("Description") or ""),
                f"drain to source voltage:{props.get('Drain to Source Voltage')}" if props.get("Drain to Source Voltage") else "",
                f"vgs(th):{props.get('Gate Threshold Voltage (Vgs(th))')}" if props.get("Gate Threshold Voltage (Vgs(th))") else "",
                str(props.get("Voltage Rating") or ""),
            ]
            desc = " ".join(x for x in desc_parts if x)
            lcsc = str(props.get("Supplier Part") or "")
            val = str(props.get("Value") or "")
            old = meta.get(des, {})
            meta[des] = {
                "ref": des,
                "name": part or old.get("name", ""),
                "keyword": desc or old.get("keyword", ""),
                "c_number": lcsc or old.get("c_number", ""),
                "role": old.get("role", ""),
                "value": val or old.get("value", ""),
            }
    return meta


def _collect_connections(
    netlist_json: Optional[dict],
    netlist_ref_pins: Optional[Dict[str, List[tuple]]],
) -> Tuple[Dict[str, List[Tuple[str, str]]], Dict[str, List[Tuple[str, str]]], str]:
    """返回 (ref_pins={REF:[(pin_num, net)]}, net_eps={NET_U:[(REF, pin_num)]}, source)。"""
    ref_pins: Dict[str, List[Tuple[str, str]]] = {}
    net_eps: Dict[str, List[Tuple[str, str]]] = {}
    source = "none"

    if netlist_ref_pins:
        source = "pads_netlist"
        for ref, pairs in netlist_ref_pins.items():
            ru = str(ref).strip().upper()
            for pin, net in pairs:
                pu = str(pin).strip().upper()
                ns = str(net).strip()
                if ru and pu and ns and not ns.startswith("$"):
                    ref_pins.setdefault(ru, []).append((pu, ns))
                    net_eps.setdefault(ns.upper(), []).append((ru, pu))
        return ref_pins, net_eps, source

    if isinstance(netlist_json, dict) and isinstance(netlist_json.get("components"), dict):
        for cv in netlist_json["components"].values():
            if not isinstance(cv, dict):
                continue
            des = str((cv.get("props") or {}).get("Designator", "")).strip().upper()
            if not des:
                continue
            for pk, pv in (cv.get("pinInfoMap") or {}).items():
                if not isinstance(pv, dict):
                    continue
                ns = str(pv.get("net", "")).strip()
                pnum = str(pv.get("number") or pk).strip().upper()
                if ns and not ns.startswith("$") and pnum:
                    ref_pins.setdefault(des, []).append((pnum, ns))
                    net_eps.setdefault(ns.upper(), []).append((des, pnum))
        if ref_pins:
            source = "json_netlist"
    return ref_pins, net_eps, source


def audit_pcb_geometry_from_gerber(
    gerber_source: Union[str, bytes],
    copper_oz: float = 1.0,
    buck_refs: Optional[Set[str]] = None,
    expected_layers: int = 0,
    sensitive_refs: Optional[Set[str]] = None,
) -> dict:
    """从 gerber.zip 内的 GKO、GTL/GBL/G1/G2、DRL 与 FlyingProbeTesting.json 提取真实 PCB 物理布局、EMC/过孔、IPC-2221 线宽载流与焊盘碰撞。"""
    out: dict = {"ok": True, "metrics": {}, "warnings": [], "errors": []}
    if not gerber_source:
        return out
    try:
        zf_ctx = (
            zipfile.ZipFile(io.BytesIO(gerber_source), "r")
            if isinstance(gerber_source, (bytes, bytearray))
            else zipfile.ZipFile(str(gerber_source), "r")
        )
    except Exception:
        return out

    with zf_ctx as gzf:
        names = gzf.namelist()
        # 1) 从 Gerber_BoardOutlineLayer.GKO 读取真实板框尺寸（mm）
        gko_bounds: Optional[Tuple[float, float, float, float]] = None
        gko_name = next((n for n in names if "BoardOutline" in n or n.upper().endswith(".GKO")), None)
        if gko_name:
            try:
                gko_txt = gzf.read(gko_name).decode("utf-8", errors="replace")
                m_fmt = re.search(r"%FSLAX(\d)(\d)Y(\d)(\d)\*%", gko_txt)
                dec_x = int(m_fmt.group(2)) if m_fmt else 5
                dec_y = int(m_fmt.group(4)) if m_fmt else 5
                scale = 1.0 if "%MOMM*%" in gko_txt else 25.4
                pts_x: List[float] = []
                pts_y: List[float] = []
                for mx, my in re.findall(r"G01X(-?\d+)Y(-?\d+)D0[12]\*", gko_txt):
                    pts_x.append(int(mx) / (10 ** dec_x) * scale)
                    pts_y.append(int(my) / (10 ** dec_y) * scale)
                if pts_x and pts_y:
                    gko_bounds = (min(pts_x), min(pts_y), max(pts_x), max(pts_y))
                    bw_mm = round(gko_bounds[2] - gko_bounds[0], 2)
                    bh_mm = round(gko_bounds[3] - gko_bounds[1], 2)
                    out["metrics"]["board_outline_mm"] = [bw_mm, bh_mm]
                    # EMC EE-001: FR-4 (εr≈4.3) 矩形板腔体最低谐振频率解析估算 f10 = c / (2 * L * sqrt(εr))
                    max_dim = max(bw_mm, bh_mm)
                    if max_dim > 5.0:
                        out["metrics"]["cavity_resonance_mhz"] = round(150000.0 / (max_dim * math.sqrt(4.3)), 1)
            except Exception:
                pass

        # 1b) 从 GTL/GBL 实际绘制(D01)圆形光圈提取最细铜走线宽度并按 IPC-2221 估算载流能力（ΔT=10°C 外层）
        draw_widths_mm: List[float] = []
        for g_name in names:
            if not (g_name.upper().endswith(".GTL") or g_name.upper().endswith(".GBL")):
                continue
            try:
                g_txt = gzf.read(g_name).decode("utf-8", errors="replace")
                g_scale = 1.0 if "%MOMM*%" in g_txt else 25.4
                c_ap: Dict[str, float] = {}
                for dcode, dia in re.findall(r"%ADD(\d+)C,([\d.]+)\*%", g_txt):
                    c_ap[dcode] = float(dia) * g_scale
                cur_d = ""
                for ln in g_txt.splitlines():
                    m_sel = re.match(r"^(?:G54)?D(\d+)\*$", ln.strip())
                    if m_sel and int(m_sel.group(1)) >= 10:
                        cur_d = m_sel.group(1)
                    elif cur_d in c_ap and "D01*" in ln:
                        w_mm = c_ap[cur_d]
                        if 0.05 <= w_mm <= 3.0:
                            draw_widths_mm.append(w_mm)
            except Exception:
                pass
        if draw_widths_mm:
            min_w_mm = min(draw_widths_mm)
            w_mil = min_w_mm / 0.0254
            t_mil = 1.37 * max(0.5, float(copper_oz or 1.0))
            area_mil2 = w_mil * t_mil
            i_max_a = 0.048 * (10.0 ** 0.44) * (area_mil2 ** 0.725)  # IPC-2221 外层 ΔT=10°C
            out["metrics"]["min_trace_width_mm"] = round(min_w_mm, 3)
            out["metrics"]["ipc2221_min_trace_a"] = round(i_max_a, 2)
            out["metrics"]["copper_oz"] = float(copper_oz or 1.0)

        # 1c) 实际铜层数校验（EMC GP-003/SU-001）与 Excellon 过孔坐标提取（VS-001 / DC-003）
        cu_layers = [
            n for n in names
            if re.search(r"\.(?:GTL|GBL|G[1-8]|GL\d+|GP\d+)$", n, re.I)
        ]
        if cu_layers:
            out["metrics"]["copper_layer_count"] = len(cu_layers)
            if expected_layers and expected_layers >= 4 and len(cu_layers) < expected_layers:
                out["warnings"].append(
                    f"[pcb_inner_copper_layers] 预期 {expected_layers} 层板但 Gerber 仅检出 {len(cu_layers)} 层铜皮（缺内电层/参考地平面）: {sorted(cu_layers)}"
                )
            # EMC GP-003: 校验底层/内电层是否真实存在 G36 覆铜参考平面（防空层伪装4层板）
            pour_counts: Dict[str, int] = {}
            empty_ref_planes: List[str] = []
            for cl_name in sorted(cu_layers):
                try:
                    cl_txt = gzf.read(cl_name).decode("utf-8", errors="replace")
                    cnt_g36 = len(re.findall(r"^G36\*", cl_txt, re.M))
                    ext = cl_name.rsplit(".", 1)[-1].upper()
                    pour_counts[ext] = cnt_g36
                    if cnt_g36 == 0 and ext in ("GBL", "G1", "G2", "G3", "G4", "GP1", "GP2"):
                        empty_ref_planes.append(ext)
                except Exception:
                    pass
            if pour_counts:
                out["metrics"]["copper_pour_counts"] = pour_counts
            if empty_ref_planes:
                out["warnings"].append(
                    f"[pcb_missing_reference_plane] 以下参考铜层未检出 G36 覆铜多边形（EMC GP-003 缺完整地/电源平面）: {empty_ref_planes}"
                )
        via_pts_mm: List[Tuple[float, float]] = []
        via_drl = next((n for n in names if "Through_Via" in n and n.upper().endswith(".DRL")), None)
        if not via_drl:
            via_drl = next((n for n in names if "PTH_Through" in n and n.upper().endswith(".DRL")), None)
        if via_drl:
            try:
                drl_txt = gzf.read(via_drl).decode("utf-8", errors="replace")
                drl_scale = 25.4 if "INCH" in drl_txt.upper() else 1.0
                tool_dia: Dict[str, float] = {}
                in_hdr = True
                cur_tool = ""
                for raw_ln in drl_txt.splitlines():
                    ln = raw_ln.strip()
                    if not ln or ln.startswith(";"):
                        continue
                    if ln == "%":
                        in_hdr = False
                        continue
                    m_td = re.match(r"^(T\d+)C([\d.]+)", ln, re.I)
                    if in_hdr and m_td:
                        tool_dia[m_td.group(1).upper()] = float(m_td.group(2)) * drl_scale
                    elif not in_hdr:
                        m_ts = re.match(r"^(T\d+)$", ln, re.I)
                        if m_ts:
                            cur_tool = m_ts.group(1).upper()
                        else:
                            m_xy = re.match(r"^X(-?[\d.]+)Y(-?[\d.]+)$", ln, re.I)
                            if m_xy and ("Through_Via" in via_drl or tool_dia.get(cur_tool, 99.0) <= 0.55):
                                via_pts_mm.append((float(m_xy.group(1)) * drl_scale, float(m_xy.group(2)) * drl_scale))
            except Exception:
                pass
        out["metrics"]["via_count"] = len(via_pts_mm)
        # 1d) JLCPCB 最小钻孔与最小线宽能力校核（源自 .DRL 实际使用刀具与 GTL/GBL 绘制光圈）
        eff_layers = len(cu_layers) if cu_layers else (expected_layers or 2)
        all_used_drills: List[float] = []
        for dn in names:
            if not dn.upper().endswith(".DRL"):
                continue
            try:
                d_txt = gzf.read(dn).decode("utf-8", errors="replace")
                d_sc = 25.4 if "INCH" in d_txt.upper() else 1.0
                d_tools: Dict[str, float] = {}
                in_h = True
                cur_t = ""
                for raw_l in d_txt.splitlines():
                    ln = raw_l.strip()
                    if not ln or ln.startswith(";"):
                        continue
                    if ln == "%":
                        in_h = False
                        continue
                    mt = re.match(r"^(T\d+)C([\d.]+)", ln, re.I)
                    if in_h and mt:
                        d_tools[mt.group(1).upper()] = float(mt.group(2)) * d_sc
                    elif not in_h:
                        ms = re.match(r"^(T\d+)$", ln, re.I)
                        if ms:
                            cur_t = ms.group(1).upper()
                        elif re.match(r"^X(-?[\d.]+)Y(-?[\d.]+)$", ln, re.I) and cur_t in d_tools:
                            all_used_drills.append(d_tools[cur_t])
            except Exception:
                pass
        if all_used_drills:
            min_drl = min(all_used_drills)
            out["metrics"]["min_drill_mm"] = round(min_drl, 3)
            jlcpcb_min_drl = 0.15 if eff_layers >= 4 else 0.20
            if min_drl < jlcpcb_min_drl - 0.005:
                out["warnings"].append(
                    f"[dfm_min_drill] 最小钻孔 {min_drl:.3f}mm 小于 JLCPCB {eff_layers}层板常规下限 {jlcpcb_min_drl:.2f}mm"
                )
        if draw_widths_mm:
            jlcpcb_min_w = 0.09 if eff_layers >= 4 else 0.127
            if out["metrics"]["min_trace_width_mm"] < jlcpcb_min_w - 0.005:
                out["warnings"].append(
                    f"[dfm_min_trace_width] 最小线宽 {out['metrics']['min_trace_width_mm']:.3f}mm 小于 JLCPCB {eff_layers}层板常规下限 {jlcpcb_min_w:.3f}mm"
                )

        # 2) 从 FlyingProbeTesting.json 提取全部焊盘物理坐标与所属网络
        fpt_name = next((n for n in names if "FlyingProbeTesting.json" in n), None)
        if not fpt_name:
            return out
        try:
            fpt = json.loads(gzf.read(fpt_name).decode("utf-8", errors="replace"))
        except Exception:
            return out

    unit_mm = 0.0254 if str(fpt.get("lengthUnit", "mil")).lower() == "mil" else 1.0
    pins_tbl = fpt.get("pins") or {}
    fields = pins_tbl.get("fields") or []
    rows = pins_tbl.get("rows") or []
    if not fields or not rows:
        return out
    try:
        idx_name = fields.index("PIN_NAME")
        idx_x = fields.index("PIN_X")
        idx_y = fields.index("PIN_Y")
        idx_net = fields.index("NET_NAME")
    except ValueError:
        return out

    pads_by_ref: Dict[str, List[Tuple[str, float, float, str]]] = {}
    pads_by_net: Dict[str, List[Tuple[str, float, float]]] = {}
    for row in rows:
        if len(row) <= max(idx_name, idx_x, idx_y, idx_net):
            continue
        pname = str(row[idx_name] or "").strip()
        if "_" not in pname:
            continue
        ref_u, pin_u = pname.split("_", 1)
        ref_u = ref_u.upper()
        try:
            x_mm = float(row[idx_x]) * unit_mm
            y_mm = float(row[idx_y]) * unit_mm
        except (TypeError, ValueError):
            continue
        net_u = str(row[idx_net] or "").strip().upper()
        pads_by_ref.setdefault(ref_u, []).append((pin_u, x_mm, y_mm, net_u))
        if net_u and not re.match(r"^NET_\d+$", net_u):
            pads_by_net.setdefault(net_u, []).append((ref_u, x_mm, y_mm))

    def _dist(ax: float, ay: float, bx: float, by: float) -> float:
        return math.hypot(ax - bx, ay - by)

    # 2a) 晶振 <-> MCU 与晶振 <-> 负载电容物理距离
    xtal_cap_worst = 0.0
    xtal_cap_details: List[str] = []
    xtal_mcu_worst = 0.0
    xtal_mcu_details: List[str] = []
    for yr in sorted(r for r in pads_by_ref if r.startswith("Y")):
        for _p, yx, yy, yn in pads_by_ref[yr]:
            if not _XTAL_NET_RE.match(yn):
                continue
            cap_dists = [
                (_dist(yx, yy, cx, cy), cr)
                for cr, cx, cy in pads_by_net.get(yn, [])
                if cr.startswith("C")
            ]
            if cap_dists:
                d_min, c_near = min(cap_dists, key=lambda t: t[0])
                if d_min > xtal_cap_worst:
                    xtal_cap_worst = d_min
                if d_min > 10.0:
                    xtal_cap_details.append(f"{yr}.{yn}->{c_near}({d_min:.1f}mm)")
            mcu_dists = [
                (_dist(yx, yy, ux, uy), ur)
                for ur, ux, uy in pads_by_net.get(yn, [])
                if ur.startswith("U")
            ]
            if mcu_dists:
                d_min, u_near = min(mcu_dists, key=lambda t: t[0])
                if d_min > xtal_mcu_worst:
                    xtal_mcu_worst = d_min
                if d_min > 15.0:
                    xtal_mcu_details.append(f"{yr}.{yn}->{u_near}({d_min:.1f}mm)")

    if xtal_cap_worst > 0:
        out["metrics"]["xtal_cap_max_mm"] = round(xtal_cap_worst, 1)
    if xtal_mcu_worst > 0:
        out["metrics"]["xtal_mcu_max_mm"] = round(xtal_mcu_worst, 1)
    if xtal_cap_details:
        out["warnings"].append(
            f"[pcb_xtal_cap_distance] 晶振负载电容过远(>10mm，易引入寄生电容致起振困难/EMI): {sorted(set(xtal_cap_details))[:6]}"
        )
    if xtal_mcu_details:
        out["warnings"].append(
            f"[pcb_xtal_mcu_distance] 晶振距主控引脚过远(>15mm，建议紧贴 MCU 布置): {sorted(set(xtal_mcu_details))[:6]}"
        )

    # 2b) IC 电源脚 -> 同轨真实去耦电容（另一脚接地）最小物理距离
    gnd_caps: Set[str] = {
        ref for ref, plist in pads_by_ref.items()
        if ref.startswith("C") and any(_GND_RE.match(pn) for _p, _x, _y, pn in plist)
    }
    decap_worst = 0.0
    decap_far: List[str] = []
    for ur in sorted(r for r in pads_by_ref if r.startswith("U")):
        for _p, ux, uy, un in pads_by_ref[ur]:
            if un not in ("3V3", "5V", "VCC", "12V", "24V", "+3V3", "+5V"):
                continue
            cand = [
                (_dist(ux, uy, cx, cy), cr)
                for cr, cx, cy in pads_by_net.get(un, [])
                if cr in gnd_caps
            ]
            if not cand:
                continue
            d_min, c_near = min(cand, key=lambda t: t[0])
            if d_min > decap_worst:
                decap_worst = d_min
            if d_min > 12.0:
                decap_far.append(f"{ur}.{un}->{c_near}({d_min:.1f}mm)")

    if decap_worst > 0:
        out["metrics"]["ic_decoupling_max_mm"] = round(decap_worst, 1)
    if decap_far:
        out["warnings"].append(
            f"[pcb_decoupling_distance] IC 去耦电容过远(>12mm，高频去耦失效/地弹加剧): {sorted(set(decap_far))[:6]}"
        )

    # 2c) 跨器件焊盘物理重叠碰撞检查（独立于 EDA DRC，直接从飞针坐标抓出叠放器件）
    if all(col in fields for col in ("LAYER", "PAD_SIZEX", "PAD_SIZEY")):
        idx_l = fields.index("LAYER")
        idx_sx = fields.index("PAD_SIZEX")
        idx_sy = fields.index("PAD_SIZEY")
        pad_boxes: List[Tuple[str, str, float, float, float, float]] = []
        for row in rows:
            if len(row) <= max(idx_name, idx_x, idx_y, idx_l, idx_sx, idx_sy):
                continue
            pname = str(row[idx_name] or "").strip()
            if "_" not in pname:
                continue
            ref_u = pname.split("_", 1)[0].upper()
            try:
                cx = float(row[idx_x]) * unit_mm
                cy = float(row[idx_y]) * unit_mm
                hx = max(0.05, float(row[idx_sx]) * unit_mm * 0.5)
                hy = max(0.05, float(row[idx_sy]) * unit_mm * 0.5)
            except (TypeError, ValueError):
                continue
            layer = str(row[idx_l] or "T").upper()
            pad_boxes.append((ref_u, layer, cx - hx, cy - hy, cx + hx, cy + hy))
        # 按 X1 排序进行扫描线碰撞与极近阻焊桥检测 O(N log N)
        pad_boxes.sort(key=lambda b: b[2])
        collisions: Set[Tuple[str, str]] = set()
        tight_gaps: List[Tuple[float, str, str]] = []
        min_pad_gap = float("inf")
        eps = 0.02
        for i in range(len(pad_boxes)):
            ra, la, ax1, ay1, ax2, ay2 = pad_boxes[i]
            for j in range(i + 1, len(pad_boxes)):
                rb, lb, bx1, by1, bx2, by2 = pad_boxes[j]
                if bx1 - ax2 > 0.12:
                    break
                if ra == rb or la != lb:
                    continue
                if ay1 < by2 - eps and ay2 > by1 + eps and bx1 < ax2 - eps:
                    pair = (ra, rb) if ra < rb else (rb, ra)
                    collisions.add(pair)
                    min_pad_gap = 0.0
                    if len(collisions) >= 20:
                        break
                else:
                    dx_g = max(0.0, bx1 - ax2, ax1 - bx2)
                    dy_g = max(0.0, by1 - ay2, ay1 - by2)
                    gap = math.hypot(dx_g, dy_g)
                    if gap < min_pad_gap:
                        min_pad_gap = gap
                    if 0.0 < gap < 0.12 and len(tight_gaps) < 20:
                        tight_gaps.append((gap, ra, rb))
            if len(collisions) >= 20:
                break
        if min_pad_gap < float("inf"):
            out["metrics"]["min_pad_gap_mm"] = round(min_pad_gap, 3)
        if tight_gaps:
            tight_gaps.sort(key=lambda t: t[0])
            sg = [f"{a}<->{b}({g:.3f}mm)" for g, a, b in tight_gaps[:6]]
            out["warnings"].append(
                f"[pcb_tight_pad_gap] 跨器件焊盘间距过窄(<0.12mm，JLCPCB 阻焊桥断裂/连锡风险): {sg}"
            )
        out["metrics"]["pad_collision_pairs"] = len(collisions)
        if collisions:
            sample = [f"{a}<->{b}" for a, b in sorted(collisions)[:6]]
            msg_col = f"[pcb_pad_collision] 飞针焊盘坐标检测到跨器件焊盘物理重叠（{len(collisions)}+ 对，EDA同网DRC会漏报！）: {sample}"
            out["ok"] = False
            out["errors"].append(msg_col)
            out["warnings"].append(msg_col)
        # 2d) 非接插件 SMD 焊盘到板框(GKO)边缘最小间距检查（JLCPCB V-cut/铣边建议 >= 0.5mm）
        if gko_bounds is not None:
            gx1, gy1, gx2, gy2 = gko_bounds
            min_edge = float("inf")
            edge_near: List[Tuple[float, str]] = []
            for row in rows:
                if len(row) <= max(idx_name, idx_x, idx_y, idx_sx, idx_sy):
                    continue
                pname = str(row[idx_name] or "").strip()
                if "_" not in pname:
                    continue
                ref_u = pname.split("_", 1)[0].upper()
                if ref_u.startswith(("J", "P", "MH", "USB", "CON")):
                    continue
                try:
                    cx = float(row[idx_x]) * unit_mm
                    cy = float(row[idx_y]) * unit_mm
                    hx = max(0.05, float(row[idx_sx]) * unit_mm * 0.5)
                    hy = max(0.05, float(row[idx_sy]) * unit_mm * 0.5)
                except (TypeError, ValueError):
                    continue
                clr = min(cx - hx - gx1, gx2 - (cx + hx), cy - hy - gy1, gy2 - (cy + hy))
                if clr < min_edge:
                    min_edge = clr
                if clr < 0.5:
                    edge_near.append((clr, pname))
            if min_edge < float("inf"):
                out["metrics"]["min_edge_clearance_mm"] = round(min_edge, 2)
            if edge_near:
                edge_near.sort(key=lambda t: t[0])
                sample_e = [f"{n}({c:.2f}mm)" for c, n in edge_near[:6]]
                out["warnings"].append(
                    f"[pcb_edge_clearance] 非接插件焊盘距板边过近(<0.5mm，JLCPCB 分板/铣边易损): {sample_e}"
                )

    # 2e) EMC DC-003: 去耦电容 GND 焊盘到最近真实过孔距离 & Buck 输入电容热回路 (SW-003)
    if len(pads_by_ref) >= 10 and out["metrics"].get("via_count", 0) == 0:
        out["warnings"].append("[pcb_no_vias_detected] 超过 10 个器件但未检出过孔（地平面回流路径不足）")
    if via_pts_mm and gnd_caps:
        cap_via_worst = 0.0
        cap_via_far: List[str] = []
        for cr in sorted(gnd_caps):
            g_pads = [(px, py) for _p, px, py, pn in pads_by_ref.get(cr, []) if _GND_RE.match(pn)]
            if not g_pads:
                continue
            d_min = min(_dist(gx, gy, vx, vy) for gx, gy in g_pads for vx, vy in via_pts_mm)
            if d_min > cap_via_worst:
                cap_via_worst = d_min
            if d_min > 8.0:
                cap_via_far.append(f"{cr}({d_min:.1f}mm)")
        if cap_via_worst > 0:
            out["metrics"]["decap_via_max_mm"] = round(cap_via_worst, 1)
        if cap_via_far:
            out["warnings"].append(
                f"[pcb_decap_via_distance] 去耦电容 GND 焊盘距最近过孔过远(>8mm，EMC DC-003 回路电感增大): {cap_via_far[:6]}"
            )
    if buck_refs:
        bk_worst = 0.0
        bk_far: List[str] = []
        for br in sorted(buck_refs):
            for _p, bx, by, bn in pads_by_ref.get(br, []):
                if bn not in ("12V", "24V", "+12V", "+24V", "VIN"):
                    continue
                cand = [(_dist(bx, by, cx, cy), cr) for cr, cx, cy in pads_by_net.get(bn, []) if cr in gnd_caps]
                if not cand:
                    continue
                d_min, c_near = min(cand, key=lambda t: t[0])
                if d_min > bk_worst:
                    bk_worst = d_min
                if d_min > 10.0:
                    bk_far.append(f"{br}.{bn}->{c_near}({d_min:.1f}mm)")
        if bk_worst > 0:
            out["metrics"]["buck_in_cap_max_mm"] = round(bk_worst, 1)
        if bk_far:
            out["warnings"].append(
                f"[pcb_buck_in_cap_distance] Buck 输入电容距 VIN 脚过远(>10mm，EMC SW-003 开关热回路辐射加剧): {bk_far[:6]}"
            )
        # 2f) EMC SW-002: Buck 开关节点 (BUCK_SW/SW) 至续流管 D* / 功率电感 L* 热回路距离
        sw_worst = 0.0
        sw_far: List[str] = []
        sw_inductors: Set[str] = set()
        for br in sorted(buck_refs):
            for _p, bx, by, bn in pads_by_ref.get(br, []):
                if not re.search(r"(?:^|_)SW$|^BUCK_SW", bn):
                    continue
                for tr_pfx in ("D", "L"):
                    cand_sw = [(_dist(bx, by, tx, ty), tr) for tr, tx, ty in pads_by_net.get(bn, []) if tr.startswith(tr_pfx)]
                    if not cand_sw:
                        continue
                    d_min, t_near = min(cand_sw, key=lambda t: t[0])
                    if tr_pfx == "L":
                        sw_inductors.add(t_near)
                    if d_min > sw_worst:
                        sw_worst = d_min
                    if d_min > 12.0:
                        sw_far.append(f"{br}.{bn}->{t_near}({d_min:.1f}mm)")
        if sw_worst > 0:
            out["metrics"]["buck_sw_loop_max_mm"] = round(sw_worst, 1)
        if sw_far:
            out["warnings"].append(
                f"[pcb_buck_sw_loop_distance] Buck SW 节点至电感/续流管过远(>12mm，EMC SW-002 开关辐射环路偏大): {sorted(set(sw_far))[:6]}"
            )
        # 2g) EMC ML-001: 开关电感漏磁耦合（距晶振 Y* 或敏感 MCU/传感器/ADC < 10mm）
        sens_targets = {r for r in pads_by_ref if r.startswith("Y")} | (set(sensitive_refs) if sensitive_refs else set())
        if sw_inductors and sens_targets:
            lk_min = float("inf")
            lk_hits: List[str] = []
            for lr in sorted(sw_inductors):
                l_pts = [(px, py) for _p, px, py, _n in pads_by_ref.get(lr, [])]
                if not l_pts:
                    continue
                for sr in sorted(sens_targets):
                    s_pts = [(px, py) for _p, px, py, _n in pads_by_ref.get(sr, [])]
                    if not s_pts:
                        continue
                    d_ls = min(_dist(lx, ly, sx, sy) for lx, ly in l_pts for sx, sy in s_pts)
                    if d_ls < lk_min:
                        lk_min = d_ls
                    if d_ls < 10.0:
                        lk_hits.append(f"{lr}<->{sr}({d_ls:.1f}mm)")
            if lk_min < float("inf"):
                out["metrics"]["inductor_leakage_min_mm"] = round(lk_min, 1)
            if lk_hits:
                out["warnings"].append(
                    f"[pcb_inductor_leakage] 开关电感距晶振/敏感IC过近(<10mm，EMC ML-001 漏磁耦合风险): {lk_hits[:6]}"
                )

    # 2h) EMC CK-003: 晶振距外部接插件 J* 间距（防时钟谐波经线缆辐射）
    xtal_refs_g = sorted(r for r in pads_by_ref if r.startswith("Y"))
    conn_refs_g = sorted(r for r in pads_by_ref if r.startswith("J"))
    if xtal_refs_g and conn_refs_g:
        xc_min = float("inf")
        xc_hits: List[str] = []
        for yr in xtal_refs_g:
            y_pts = [(px, py) for _p, px, py, _n in pads_by_ref.get(yr, [])]
            for jr in conn_refs_g:
                j_pts = [(px, py) for _p, px, py, _n in pads_by_ref.get(jr, [])]
                if not y_pts or not j_pts:
                    continue
                d_yj = min(_dist(yx, yy, jx, jy) for yx, yy in y_pts for jx, jy in j_pts)
                if d_yj < xc_min:
                    xc_min = d_yj
                if d_yj < 8.0:
                    xc_hits.append(f"{yr}<->{jr}({d_yj:.1f}mm)")
        if xc_min < float("inf"):
            out["metrics"]["xtal_conn_min_mm"] = round(xc_min, 1)
        if xc_hits:
            out["warnings"].append(
                f"[pcb_xtal_connector_distance] 晶振距外部接口过近(<8mm，EMC CK-003 时钟谐波易耦合线缆辐射): {xc_hits[:6]}"
            )

    # 2i) 功率散热焊盘(EPAD >= 1.8x1.8mm)下方真实散热过孔数量检查（DRL 坐标落点）
    if all(col in fields for col in ("PAD_SIZEX", "PAD_SIZEY")):
        idx_sx2 = fields.index("PAD_SIZEX")
        idx_sy2 = fields.index("PAD_SIZEY")
        ep_via_counts: Dict[str, int] = {}
        ep_low: List[str] = []
        for row in rows:
            if len(row) <= max(idx_name, idx_x, idx_y, idx_net, idx_sx2, idx_sy2):
                continue
            pname = str(row[idx_name] or "").strip()
            if "_" not in pname:
                continue
            ref_u = pname.split("_", 1)[0].upper()
            net_u = str(row[idx_net] or "").strip().upper()
            if not ref_u.startswith("U") or not _GND_RE.match(net_u):
                continue
            try:
                ex = float(row[idx_x]) * unit_mm
                ey = float(row[idx_y]) * unit_mm
                sx = float(row[idx_sx2]) * unit_mm
                sy = float(row[idx_sy2]) * unit_mm
            except (TypeError, ValueError):
                continue
            if min(sx, sy) < 1.8:
                continue
            vc = sum(1 for vx, vy in via_pts_mm if abs(vx - ex) <= sx * 0.55 and abs(vy - ey) <= sy * 0.55)
            ep_via_counts[pname] = vc
            if vc < 2:
                ep_low.append(f"{pname}({sx:.1f}x{sy:.1f}mm,仅{vc}颗散热过孔)")
        if ep_via_counts:
            out["metrics"]["epad_thermal_vias"] = ep_via_counts
        if ep_low:
            out["warnings"].append(
                f"[pcb_epad_thermal_vias] 功率芯片底部散热焊盘过孔不足(<2颗，热阻升高): {ep_low[:6]}"
            )

    # 2j) EMC DP-001 (全铜层 GTL/GBL/G1..G8 + G02/G03 圆弧) 差分对长度偏斜与 RP-001 高速换层过孔回流检查
    diff_pairs = [("USB", "USB_DP", "USB_DM"), ("CAN", "CANH", "CANL"), ("RS485", "RS485_A", "RS485_B")]
    present_diff = [(tag, n1, n2) for tag, n1, n2 in diff_pairs if n1 in pads_by_net and n2 in pads_by_net]
    hs_re = re.compile(r"^(?:USB_DP|USB_DM|CANH|CANL|RS485_A|RS485_B|HSE_IN|HSE_OUT|FOC_SCLK|SPI_CLK|SWCLK)$")
    present_hs = sorted(n for n in pads_by_net if hs_re.match(n))
    if present_diff or present_hs:
        try:
            with (
                zipfile.ZipFile(io.BytesIO(gerber_source), "r")
                if isinstance(gerber_source, (bytes, bytearray))
                else zipfile.ZipFile(str(gerber_source), "r")
            ) as gzf2:
                segs_by_lay: Dict[str, List[Tuple[float, float, float, float, float]]] = {}
                for gn in gzf2.namelist():
                    gu = gn.upper()
                    if gu.endswith(".GTL"):
                        lay = "T"
                    elif gu.endswith(".GBL"):
                        lay = "B"
                    else:
                        m_in = re.search(r"\.(G[1-8]|GL\d+|GP\d+)$", gu)
                        if not m_in:
                            continue
                        lay = m_in.group(1)
                    txt = gzf2.read(gn).decode("utf-8", errors="replace")
                    m_fmt = re.search(r"%FSLAX(\d)(\d)Y(\d)(\d)\*%", txt)
                    dx_d = int(m_fmt.group(2)) if m_fmt else 5
                    dy_d = int(m_fmt.group(4)) if m_fmt else 5
                    sc_g = 1.0 if "%MOMM*%" in txt else 25.4
                    c_ap_ok = {dc for dc, dia in re.findall(r"%ADD(\d+)C,([\d.]+)\*%", txt) if float(dia) * sc_g <= 1.0}
                    segs_l: List[Tuple[float, float, float, float, float]] = []
                    cx_g: Optional[float] = None
                    cy_g: Optional[float] = None
                    cur_gmode = 1
                    in_tr = False
                    for raw_l in txt.splitlines():
                        ln = raw_l.strip()
                        if ln.startswith(("%LP", "%ADD")):
                            continue
                        if ln.startswith("G36"):
                            in_tr = False
                            continue
                        if ln.startswith("G37"):
                            in_tr = True
                            continue
                        ms = re.match(r"^(?:G54)?D(\d+)\*$", ln)
                        if ms and int(ms.group(1)) >= 10:
                            in_tr = ms.group(1) in c_ap_ok
                            continue
                        if ln in ("G01*", "G02*", "G03*"):
                            cur_gmode = int(ln[2])
                            continue
                        mxy = re.match(
                            r"^(?:G0([123]))?(?:X(-?\d+))?(?:Y(-?\d+))?(?:I(-?\d+))?(?:J(-?\d+))?D0([12])\*$",
                            ln,
                        )
                        if mxy:
                            gmode = int(mxy.group(1)) if mxy.group(1) else cur_gmode
                            if mxy.group(1):
                                cur_gmode = gmode
                            nx = int(mxy.group(2)) / (10 ** dx_d) * sc_g if mxy.group(2) is not None else cx_g
                            ny = int(mxy.group(3)) / (10 ** dy_d) * sc_g if mxy.group(3) is not None else cy_g
                            if mxy.group(6) == "1" and in_tr and cx_g is not None and cy_g is not None and nx is not None and ny is not None and (nx != cx_g or ny != cy_g):
                                seg_len = math.hypot(nx - cx_g, ny - cy_g)
                                if gmode in (2, 3) and (mxy.group(4) is not None or mxy.group(5) is not None):
                                    ioff = int(mxy.group(4)) / (10 ** dx_d) * sc_g if mxy.group(4) is not None else 0.0
                                    joff = int(mxy.group(5)) / (10 ** dy_d) * sc_g if mxy.group(5) is not None else 0.0
                                    r_arc = math.hypot(ioff, joff)
                                    if r_arc > 1e-4:
                                        ox_a, oy_a = cx_g + ioff, cy_g + joff
                                        a1 = math.atan2(cy_g - oy_a, cx_g - ox_a)
                                        a2 = math.atan2(ny - oy_a, nx - ox_a)
                                        da = (a1 - a2) % (2.0 * math.pi) if gmode == 2 else (a2 - a1) % (2.0 * math.pi)
                                        if da > 1e-5:
                                            seg_len = r_arc * da
                                segs_l.append((cx_g, cy_g, nx, ny, seg_len))
                            cx_g, cy_g = nx, ny
                    segs_by_lay[lay] = segs_l
            def _qk(x: float, y: float) -> Tuple[int, int]:
                return (round(x * 20), round(y * 20))
            adj: Dict[Tuple[str, Tuple[int, int]], List[Tuple[Tuple[str, Tuple[int, int]], float]]] = {}
            for lay, segs_l in segs_by_lay.items():
                for x1, y1, x2, y2, seg_len in segs_l:
                    a_n, b_n = (lay, _qk(x1, y1)), (lay, _qk(x2, y2))
                    adj.setdefault(a_n, []).append((b_n, seg_len))
                    adj.setdefault(b_n, []).append((a_n, seg_len))
            via_by_qk: Dict[Tuple[int, int], Tuple[float, float]] = {}
            for vx, vy in via_pts_mm:
                vk = _qk(vx, vy)
                via_by_qk[vk] = (vx, vy)
                touching = [lay for lay in segs_by_lay if (lay, vk) in adj]
                if len(touching) >= 2:
                    for i_l in range(len(touching)):
                        for j_l in range(i_l + 1, len(touching)):
                            a_v = (touching[i_l], vk)
                            b_v = (touching[j_l], vk)
                            adj[a_v].append((b_v, 0.0))
                            adj[b_v].append((a_v, 0.0))
            idx_l_dp = fields.index("LAYER") if "LAYER" in fields else -1
            pad_layer_by_net: Dict[str, List[Tuple[str, float, float]]] = {}
            target_set = set(present_hs) | {n for _t, n1, n2 in present_diff for n in (n1, n2)}
            if idx_l_dp >= 0:
                for row in rows:
                    if len(row) <= max(idx_x, idx_y, idx_net, idx_l_dp):
                        continue
                    nu_d = str(row[idx_net] or "").strip().upper()
                    if nu_d in target_set:
                        try:
                            pad_layer_by_net.setdefault(nu_d, []).append((str(row[idx_l_dp] or "T").upper(), float(row[idx_x]) * unit_mm, float(row[idx_y]) * unit_mm))
                        except (TypeError, ValueError):
                            pass
            def _trace_info(net_u: str) -> Tuple[float, Set[Tuple[int, int]]]:
                pts_d = pad_layer_by_net.get(net_u) or [("T", px, py) for _r, px, py in pads_by_net.get(net_u, [])]
                seeds = set()
                for lay_p, px, py in pts_d:
                    pk = _qk(px, py)
                    for dxx in (-1, 0, 1):
                        for dyy in (-1, 0, 1):
                            cand = (lay_p, (pk[0] + dxx, pk[1] + dyy))
                            if cand in adj:
                                seeds.add(cand)
                if not seeds:
                    return 0.0, set()
                vis = set(seeds)
                stk = list(seeds)
                seen_e: Set[Tuple[Tuple[str, Tuple[int, int]], Tuple[str, Tuple[int, int]]]] = set()
                trans_vias: Set[Tuple[int, int]] = set()
                tot = 0.0
                while stk:
                    cur = stk.pop()
                    for nxt, sl in adj.get(cur, ()):
                        if cur[0] != nxt[0] and cur[1] == nxt[1] and cur[1] in via_by_qk:
                            trans_vias.add(cur[1])
                        ek = (cur, nxt) if cur < nxt else (nxt, cur)
                        if ek not in seen_e:
                            seen_e.add(ek)
                            tot += sl
                        if nxt not in vis:
                            vis.add(nxt)
                            stk.append(nxt)
                return round(tot, 2), trans_vias
            diff_metrics: Dict[str, dict] = {}
            diff_warns: List[str] = []
            for tag, n1, n2 in present_diff:
                l1, _v1 = _trace_info(n1)
                l2, _v2 = _trace_info(n2)
                if l1 > 0 and l2 > 0:
                    skew_mm = round(abs(l1 - l2), 2)
                    skew_ps = round(skew_mm * 6.7, 1)  # FR-4 微带典型传播延迟 ~6.7 ps/mm
                    diff_metrics[tag] = {"n1_mm": l1, "n2_mm": l2, "skew_mm": skew_mm, "skew_ps": skew_ps}
                    if skew_mm > 15.0:
                        diff_warns.append(f"{tag}({n1}={l1}mm, {n2}={l2}mm, 偏斜={skew_mm}mm≈{skew_ps}ps)")
            if diff_metrics:
                out["metrics"]["diff_pair_skew"] = diff_metrics
            if diff_warns:
                out["warnings"].append(
                    f"[pcb_diff_pair_skew] 差分对实测 Gerber 铜线长度偏斜偏大(>15mm，EMC DP-001 高速模式注意等长): {diff_warns}"
                )
            # 2k) EMC RP-001: 高速/时钟/差分网络换层过孔邻近过孔距离检查（DRL无网络名，仅提示核查是否含回流地孔）
            hs_trans_vias: Dict[str, Tuple[float, float]] = {}
            for hn in present_hs:
                _hl, hv = _trace_info(hn)
                for vk in hv:
                    hs_trans_vias.setdefault(f"{hn}@{via_by_qk[vk][0]:.1f},{via_by_qk[vk][1]:.1f}", via_by_qk[vk])
            if hs_trans_vias and len(via_pts_mm) >= 2:
                rp_worst = 0.0
                rp_far: List[str] = []
                for lbl, (vx, vy) in sorted(hs_trans_vias.items()):
                    others = [_dist(vx, vy, ox, oy) for ox, oy in via_pts_mm if _dist(vx, vy, ox, oy) > 0.1]
                    if not others:
                        continue
                    d_near = min(others)
                    if d_near > rp_worst:
                        rp_worst = d_near
                    if d_near > 8.0:
                        rp_far.append(f"{lbl}({d_near:.1f}mm)")
                out["metrics"]["hs_transition_via_count"] = len(hs_trans_vias)
                if rp_worst > 0:
                    out["metrics"]["rp_nearest_via_max_mm"] = round(rp_worst, 1)
                if rp_far:
                    out["warnings"].append(
                        f"[pcb_return_path_via_gap] 高速换层过孔距最近其他过孔过远(>8mm，EMC RP-001 请核查是否缺回流地孔): {rp_far[:6]}"
                    )
        except Exception:
            pass

    return out


def audit_physical_netlist(
    netlist_json: Optional[dict] = None,
    netlist_ref_pins: Optional[Dict[str, List[tuple]]] = None,
    components: Optional[List[dict]] = None,
    wish_raw: str = "",
    gerber_source: Optional[Union[str, bytes]] = None,
    copper_oz: float = 1.0,
) -> dict:
    """
    基于真实导出网表执行物理电气关系审计（独立于 DRC）。
    返回 {ok, source, checks, errors, warnings, metrics, summary}。
    """
    pin_dir = _extract_pin_directory(netlist_json)
    comp_meta = _extract_comp_meta(netlist_json, components)
    ref_pins, net_eps, source = _collect_connections(netlist_json, netlist_ref_pins)

    if source == "none":
        return {
            "ok": False,
            "source": "none",
            "checks": [],
            "errors": ["[no_exported_netlist] 缺少真实导出网表，无法做物理电气验证"],
            "warnings": [],
            "metrics": {},
            "summary": "0/0 passed",
        }

    def _pin_name(ref_u: str, pin_u: str) -> str:
        return pin_dir.get(ref_u, {}).get(pin_u, pin_u)

    def _other_nets(ref_u: str, exclude_net_u: str) -> Set[str]:
        return {ns.upper() for _p, ns in ref_pins.get(ref_u, []) if ns.upper() != exclude_net_u}

    def _meta_blob(ref_u: str) -> str:
        m = comp_meta.get(ref_u, {})
        return f"{m.get('name', '')} {m.get('keyword', '')} {m.get('value', '')} {m.get('c_number', '')}".lower()

    def _all_declared_pins(ref_u: str) -> Dict[str, str]:
        return pin_dir.get(ref_u, {})

    def _connected_pin_nums(ref_u: str) -> Set[str]:
        return {p for p, _n in ref_pins.get(ref_u, [])}

    checks: List[dict] = []
    errors: List[str] = []
    warnings: List[str] = []
    metrics: Dict[str, object] = {}

    def _rec(name: str, passed: bool, detail: str, warn_only: bool = False) -> None:
        checks.append({"name": name, "passed": passed, "detail": detail, "severity": "warn" if warn_only else "error"})
        if not passed:
            if warn_only:
                warnings.append(f"[{name}] {detail}")
            else:
                errors.append(f"[{name}] {detail}")

    # 1) 高压 / 5V 误灌低压引脚或内部稳压输出脚（防冒烟核心）
    hv_violations: List[str] = []
    for ref_u, pairs in ref_pins.items():
        blob = _meta_blob(ref_u)
        is_3v3_ic = bool(_IC_3V3_RE.search(blob)) and (ref_u.startswith("U") or comp_meta.get(ref_u, {}).get("role") == "ic")
        for pin_u, net_s in pairs:
            nu = net_s.upper()
            pn = _pin_name(ref_u, pin_u)
            if _HV_RE.match(nu) and _LV_OR_REGOUT_PIN_RE.match(pn):
                hv_violations.append(f"{ref_u}.{pn}(pin{pin_u})<-{nu}")
            elif is_3v3_ic and _MID_OR_HV_RE.match(nu) and re.search(r"^(?:VDD|VCC|IOVDD|VLOGIC|VDD3P3)", pn, re.I):
                hv_violations.append(f"{ref_u}.{pn}(pin{pin_u})<-{nu}")
    _rec(
        "no_hv_on_lv_or_reg_out_pins",
        len(hv_violations) == 0,
        "无高压/5V 灌入低压供电脚或内部稳压输出脚"
        if not hv_violations
        else f"致命过压连接（实板会烧毁芯片）: {hv_violations[:8]}",
    )

    # 2) 两脚无源件/二极管自短接检查
    self_shorted: List[str] = []
    for ref_u, pairs in ref_pins.items():
        if re.match(r"^(?:R|C|L|D)\d+$", ref_u) and len(pairs) == 2:
            if pairs[0][1].upper() == pairs[1][1].upper():
                self_shorted.append(f"{ref_u}({pairs[0][1]})")
    _rec(
        "no_two_pin_self_short",
        len(self_shorted) == 0,
        "无两脚器件自身两端短接"
        if not self_shorted
        else f"两脚器件两端短接在同一网络: {self_shorted[:8]}",
    )

    # 3) 导出网表严禁单脚网络
    single_nets = [f"{nu}:{eps}" for nu, eps in sorted(net_eps.items()) if len(eps) < 2]
    _rec(
        "no_single_pin_exported_net",
        len(single_nets) == 0,
        "全部导出网络 >= 2 个引脚连接"
        if not single_nets
        else f"导出网表存在单脚悬空网络: {single_nets[:8]}",
    )

    # 4) 电阻不得跨接电源-地或两不同电源轨
    bad_res: List[str] = []
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("R"):
            continue
        r_nets = {ns.upper() for _p, ns in pairs}
        pwr_hits = {x for x in r_nets if _PWR_RE.match(x)}
        gnd_hits = {x for x in r_nets if _GND_RE.match(x)}
        if pwr_hits and gnd_hits:
            bad_res.append(f"{ref_u}({sorted(r_nets)})")
        elif len(pwr_hits) >= 2:
            bad_res.append(f"{ref_u}({sorted(pwr_hits)})")
    _rec(
        "no_resistor_rail_short",
        len(bad_res) == 0,
        "无电阻直接跨接电源-地或不同电源轨"
        if not bad_res
        else f"电阻误跨接电源轨: {bad_res[:8]}",
    )

    # 5) 电源轨来源/孤岛检查（支持经保险丝 F* 串联传导）
    rail_issues: List[str] = []
    pwr_adj: Dict[str, Set[str]] = {}
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("F"):
            continue
        p_nets = {ns.upper() for _p, ns in pairs if _PWR_RE.match(ns.upper())}
        if len(p_nets) >= 2:
            for a in p_nets:
                pwr_adj.setdefault(a, set()).update(p_nets - {a})

    rail_direct_source: Dict[str, bool] = {}
    rail_direct_load: Dict[str, bool] = {}
    rail_has_connector: Dict[str, bool] = {}
    rail_has_cap: Dict[str, bool] = {}
    for nu, eps in sorted(net_eps.items()):
        if not _PWR_RE.match(nu):
            continue
        refs_on_rail = {r for r, _p in eps}
        has_connector = any(re.match(r"^(?:J|BT|CN|P)\d+$", r) for r in refs_on_rail)
        has_source = has_connector
        has_load = False
        for r, pnum in eps:
            pn = _pin_name(r, pnum)
            blob = _meta_blob(r)
            if r.startswith("L") and any(
                "BUCK" in n2 or "SW" in n2 for n2 in _other_nets(r, nu)
            ):
                has_source = True
            if _LDO_RE.search(blob) and re.search(r"VOUT|VO", pn, re.I):
                has_source = True
            if _LDO_RE.search(blob) and re.search(r"VIN|VI", pn, re.I):
                has_load = True
            if _BUCK_RE.search(blob) and re.search(r"VIN|VI", pn, re.I):
                has_load = True
            if "tp4056" in blob and re.search(r"BAT", pn, re.I):
                has_source = True
            if "tp4056" in blob and re.search(r"VCC|CE", pn, re.I):
                has_load = True
            if r.startswith("U") and not _LDO_RE.search(blob) and not _BUCK_RE.search(blob) and "tp4056" not in blob:
                has_load = True
            if r.startswith(("R", "Q", "BZ", "K")) or (r.startswith("U") and "oled" in blob):
                has_load = True
            if "tp4056" in blob and re.search(r"BAT", pn, re.I) and not has_connector:
                non_passive = {x for x in refs_on_rail if not x.startswith("C")}
                if len(non_passive) <= 1:
                    rail_issues.append(f"{nu}:仅充电芯片与电容({sorted(refs_on_rail)})，无电池/后级负载")
        rail_direct_source[nu] = has_source
        rail_direct_load[nu] = has_load
        rail_has_connector[nu] = has_connector
        rail_has_cap[nu] = any(r.startswith("C") for r in refs_on_rail)

    def _reachable_rails(start: str) -> Set[str]:
        seen: Set[str] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            for nxt in pwr_adj.get(cur, ()):
                if nxt not in seen:
                    stack.append(nxt)
        return seen

    for nu, eps in sorted(net_eps.items()):
        if not _PWR_RE.match(nu):
            continue
        refs_on_rail = {r for r, _p in eps}
        reach = _reachable_rails(nu)
        has_source = any(rail_direct_source.get(rn, False) for rn in reach)
        has_load = any(rail_direct_load.get(rn, False) for rn in reach)
        if rail_has_connector.get(nu) and not has_load and not rail_has_cap.get(nu) and nu in ("5V", "VBUS"):
            rail_issues.append(f"{nu}:电源输入孤岛({sorted(refs_on_rail)})，未接任何负载或稳压器")
        elif rail_direct_load.get(nu) and not has_source:
            rail_issues.append(f"{nu}:有负载无供电来源({sorted(refs_on_rail)[:6]})")
    _rec(
        "power_rail_source_connected",
        len(rail_issues) == 0,
        "全部电源轨均有真实供电来源且无输入孤岛"
        if not rail_issues
        else f"电源轨拓扑断链/孤岛: {rail_issues[:6]}",
    )

    # 6) 离散 LED / 点阵 LED 极性、限流与电流功耗估算
    led_issues: List[str] = []
    led_current_issues: List[str] = []
    led_currents_ma: Dict[str, float] = {}
    all_led_refs = [
        r for r in ref_pins
        if (r.startswith("D") and ("led" in _meta_blob(r) or "发光" in _meta_blob(r) or comp_meta.get(r, {}).get("role") == "led"))
        and "ws2812" not in _meta_blob(r)
    ]
    if 0 < len(all_led_refs) <= 12:
        for lr in all_led_refs:
            a_nets: Set[str] = set()
            k_nets: Set[str] = set()
            for pnum, ns in ref_pins.get(lr, []):
                pn = _pin_name(lr, pnum)
                if pn in ("A", "ANODE", "+"):
                    a_nets.add(ns.upper())
                elif pn in ("K", "CATHODE", "-"):
                    k_nets.add(ns.upper())
            if a_nets and k_nets:
                if any(_PWR_RE.match(x) for x in k_nets) and any(_GND_RE.match(x) for x in a_nets):
                    led_issues.append(f"{lr}(极性反接:K->{sorted(k_nets)},A->{sorted(a_nets)})")
                if any(_PWR_RE.match(x) for x in a_nets):
                    led_issues.append(f"{lr}(阳极直挂电源无串联限流:{sorted(a_nets)})")
                # 估算限流电流与 0603 电阻功耗
                for an in a_nets:
                    if _PWR_RE.match(an):
                        continue
                    for rr, _rp in net_eps.get(an, []):
                        if not rr.startswith("R"):
                            continue
                        r_ohm = _parse_ohms(_meta_blob(rr))
                        if not r_ohm or r_ohm <= 0:
                            continue
                        for n_src in _other_nets(rr, an):
                            v_src = _rail_voltage(n_src)
                            if v_src is None and any(r2.startswith("U") for r2, _ in net_eps.get(n_src, [])):
                                # MCU GPIO 驱动默认 3.3V（若板上无 3V3 则 5V）
                                v_src = 3.3 if "3V3" in net_eps else 5.0
                            if v_src is None:
                                continue
                            vf = 2.8 if re.search(r"0603g|绿|0603b|蓝|白", _meta_blob(lr), re.I) else 2.0
                            i_ma = max(0.0, (v_src - vf) / r_ohm * 1000.0)
                            p_w = (i_ma / 1000.0) ** 2 * r_ohm
                            led_currents_ma[lr] = round(i_ma, 2)
                            if i_ma > 20.0 or p_w > 0.08:
                                led_current_issues.append(f"{lr}/{rr}(If={i_ma:.1f}mA,Pr={p_w*1000:.0f}mW)")
        _rec(
            "led_polarity_and_limiting",
            len(led_issues) == 0,
            f"全部 {len(all_led_refs)} 颗离散 LED 极性正确且已串联限流"
            if not led_issues
            else f"LED 物理极性/限流异常: {led_issues[:8]}",
        )
        if led_currents_ma:
            metrics["led_currents_ma"] = led_currents_ma
            _rec(
                "led_current_safe",
                len(led_current_issues) == 0,
                f"LED 电流与限流电阻功耗安全 ({led_currents_ma})"
                if not led_current_issues
                else f"LED 过流或电阻超功耗(>20mA 或 >80mW): {led_current_issues[:6]}",
            )
    elif len(all_led_refs) > 12:
        mat_pol_bad: List[str] = []
        for lr in all_led_refs:
            for pnum, ns in ref_pins.get(lr, []):
                pn = _pin_name(lr, pnum)
                nu = ns.upper()
                if re.match(r"^M\d+_ROW\d+$", nu) and pn in ("K", "CATHODE", "-"):
                    mat_pol_bad.append(f"{lr}(K->{nu})")
                elif re.match(r"^M\d+_COM\d+$", nu) and pn in ("A", "ANODE", "+"):
                    mat_pol_bad.append(f"{lr}(A->{nu})")
        _rec(
            "matrix_led_polarity",
            len(mat_pol_bad) == 0,
            f"全部 {len(all_led_refs)} 颗点阵 LED 极性正确（阳极接 ROW，阴极接 COM）"
            if not mat_pol_bad
            else f"{len(mat_pol_bad)} 处点阵 LED 极性反接（无法点亮）: {mat_pol_bad[:8]}",
        )

    # 7) LDO / Buck 引脚拓扑与输入绝对最大耐压检查
    reg_issues: List[str] = []
    vin_max_issues: List[str] = []
    has_any_reg = False
    for ref_u, pairs in ref_pins.items():
        blob = _meta_blob(ref_u)
        is_ldo = bool(_LDO_RE.search(blob))
        is_buck = bool(_BUCK_RE.search(blob))
        if not is_ldo and not is_buck:
            continue
        has_any_reg = True
        vin_n = {ns.upper() for p, ns in pairs if re.search(r"^(?:VIN|VI)$", _pin_name(ref_u, p), re.I)}
        for key_r, vmax in _REG_VIN_ABS_MAX:
            if key_r in blob:
                for vn in vin_n:
                    vval = _rail_voltage(vn)
                    if vval is not None and vval > vmax:
                        vin_max_issues.append(f"{ref_u}.{vn}({vval}V > abs_max {vmax}V)")
        if is_ldo:
            vout_n = {ns.upper() for p, ns in pairs if re.search(r"VOUT|VO", _pin_name(ref_u, p), re.I)}
            gnd_n = {ns.upper() for p, ns in pairs if re.search(r"GND|VSS|ADJ", _pin_name(ref_u, p), re.I)}
            if not vin_n or not vout_n or not gnd_n:
                reg_issues.append(f"{ref_u}(LDO缺脚:VIN={sorted(vin_n)},VOUT={sorted(vout_n)},GND={sorted(gnd_n)})")
            elif vin_n & vout_n:
                reg_issues.append(f"{ref_u}(LDO输入输出直短:{sorted(vin_n & vout_n)})")
            elif not any(_GND_RE.match(x) for x in gnd_n):
                reg_issues.append(f"{ref_u}(LDO地脚未接GND:{sorted(gnd_n)})")
        elif is_buck:
            sw_nets = {ns.upper() for p, ns in pairs if re.search(r"^(?:OUTPUT|SW)$", _pin_name(ref_u, p), re.I)}
            for sn in sw_nets:
                eps_sw = net_eps.get(sn, [])
                has_ind = any(r.startswith("L") for r, _p in eps_sw)
                catch_d = [(r, _pin_name(r, p)) for r, p in eps_sw if r.startswith("D")]
                if not has_ind:
                    reg_issues.append(f"{ref_u}.{sn}(Buck开关脚缺功率电感)")
                if not catch_d:
                    reg_issues.append(f"{ref_u}.{sn}(Buck开关脚缺续流二极管)")
                else:
                    for dr, dpn in catch_d:
                        if dpn in ("A", "ANODE", "+"):
                            reg_issues.append(f"{dr}(Buck续流管反接:阳极接{sn})")
    if has_any_reg:
        _rec(
            "regulator_pin_integrity",
            len(reg_issues) == 0,
            "全部 LDO/Buck 电源转换芯片引脚与续流拓扑物理正确"
            if not reg_issues
            else f"稳压/降压芯片拓扑异常: {reg_issues[:6]}",
        )
        _rec(
            "regulator_vin_abs_max",
            len(vin_max_issues) == 0,
            "全部稳压/降压芯片输入电压均在器件绝对最大耐压内"
            if not vin_max_issues
            else f"稳压/降压芯片输入超绝对耐压（上电即炸）: {vin_max_issues[:6]}",
        )

    # 8) Type-C CC 双 5.1kΩ 真实接地、正反插 DP/DM 对称与外壳 EH EMC 检查
    typec_refs = [r for r in ref_pins if r.startswith("J") and _TYPEC_RE.search(_meta_blob(r))]
    if typec_refs:
        cc_issues: List[str] = []
        flip_issues: List[str] = []
        eh_floating: List[str] = []
        for jr in typec_refs:
            cc_res_found: Set[str] = set()
            dp_nets: Set[str] = set()
            dn_nets: Set[str] = set()
            eh_connected = False
            for pnum, ns in ref_pins.get(jr, []):
                pn = _pin_name(jr, pnum)
                nu = ns.upper()
                if pn in ("CC1", "CC2", "A5", "B5"):
                    for rr, _rp in net_eps.get(nu, []):
                        if rr.startswith("R") and _R_5K1_RE.search(_meta_blob(rr)):
                            other_n = _other_nets(rr, nu)
                            if any(_GND_RE.match(x) for x in other_n):
                                cc_res_found.add(rr)
                            else:
                                cc_issues.append(f"{jr}.{pn}->{rr}另一端未接地({sorted(other_n)})")
                elif pn in ("DP1", "DP2") or pnum in ("A6", "B6"):
                    dp_nets.add(nu)
                elif pn in ("DN1", "DN2") or pnum in ("A7", "B7"):
                    dn_nets.add(nu)
                elif pn == "EH":
                    eh_connected = True
            if len(cc_res_found) < 2:
                cc_issues.append(f"{jr}(仅检测到 {len(cc_res_found)}/2 颗独立 5.1kΩ CC 下拉到 GND)")
            if dp_nets or dn_nets:
                dp_pins = {p for p, _n in ref_pins.get(jr, []) if p in ("A6", "B6") or _pin_name(jr, p) in ("DP1", "DP2")}
                dn_pins = {p for p, _n in ref_pins.get(jr, []) if p in ("A7", "B7") or _pin_name(jr, p) in ("DN1", "DN2")}
                if len(dp_pins) < 2 or len(dp_nets) > 1:
                    flip_issues.append(f"{jr}(DP1/DP2未短接:{sorted(dp_pins)}->{sorted(dp_nets)})")
                if len(dn_pins) < 2 or len(dn_nets) > 1:
                    flip_issues.append(f"{jr}(DN1/DN2未短接:{sorted(dn_pins)}->{sorted(dn_nets)})")
            has_eh_declared = any(pn == "EH" for pn in _all_declared_pins(jr).values())
            if has_eh_declared and not eh_connected:
                eh_floating.append(jr)
        _rec(
            "typec_cc_real_pulldown",
            len(cc_issues) == 0,
            f"全部 {len(typec_refs)} 个 Type-C 接口 CC1/CC2 均经独立 5.1kΩ 下拉到 GND"
            if not cc_issues
            else f"Type-C CC 物理下拉异常: {cc_issues[:6]}",
        )
        if flip_issues or any(
            p in ("A6", "B6", "A7", "B7") for jr in typec_refs for p, _n in ref_pins.get(jr, [])
        ):
            _rec(
                "typec_reversible_pairs",
                len(flip_issues) == 0,
                "Type-C DP1/DP2 与 DN1/DN2 已双面短接（支持正反插）"
                if not flip_issues
                else f"Type-C 正反插 USB 差分脚未短接: {flip_issues[:6]}",
            )
        if eh_floating:
            _rec(
                "typec_eh_shield_emc",
                False,
                f"Type-C 外壳屏蔽脚 EH 悬空（建议单点/RC 接地以改善 ESD/EMI）: {eh_floating}",
                warn_only=True,
            )

    # 9) I2C 真实上拉到电源轨 + 3.3V/5V 混压兼容性提示
    i2c_nets = [nu for nu in net_eps if _I2C_NET_RE.match(nu)]
    if i2c_nets:
        i2c_issues: List[str] = []
        mixed_5v_notes: List[str] = []
        for nu in sorted(i2c_nets):
            pull_rails: Set[str] = set()
            for rr, _rp in net_eps[nu]:
                if rr.startswith("R"):
                    pull_rails.update(x for x in _other_nets(rr, nu) if _PWR_RE.match(x))
            if not pull_rails:
                i2c_issues.append(nu)
            else:
                has_3v3_mcu = any(_IC_3V3_RE.search(_meta_blob(r)) for r, _p in net_eps[nu])
                has_5v_pull = any(x in ("5V", "+5V", "VBUS") for x in pull_rails)
                if has_3v3_mcu and has_5v_pull:
                    mixed_5v_notes.append(f"{nu}(上拉至{sorted(pull_rails)}，请确认MCU引脚支持5V容忍FT)")
        _rec(
            "i2c_real_pullup_to_power",
            len(i2c_issues) == 0,
            f"全部 {len(i2c_nets)} 条 I2C 总线均经上拉电阻接到有效电源轨"
            if not i2c_issues
            else f"I2C 总线缺少连接到电源轨的真实上拉电阻: {i2c_issues}",
        )
        if mixed_5v_notes:
            _rec(
                "i2c_5v_level_compatibility",
                False,
                f"I2C 跨电压域上拉核查: {mixed_5v_notes[:4]}",
                warn_only=True,
            )
        i2c_r_warns: List[str] = []
        for nu in sorted(i2c_nets):
            for rr, _rp in net_eps[nu]:
                if rr.startswith("R") and any(_PWR_RE.match(x) for x in _other_nets(rr, nu)):
                    rv = _parse_ohms(_meta_blob(rr))
                    if rv is not None and (rv < 1000.0 or rv > 10000.0):
                        i2c_r_warns.append(f"{nu}/{rr}={rv:g}Ω(建议1kΩ-10kΩ，典型4.7kΩ)")
        if i2c_r_warns:
            _rec("i2c_pullup_resistance_safe", False, f"I2C 上拉阻值超出典型安全区间: {i2c_r_warns[:4]}", warn_only=True)

    # 10) 无源晶振真实负载电容接地检查
    xtal_nets = [nu for nu in net_eps if _XTAL_NET_RE.match(nu)]
    if xtal_nets:
        xt_issues: List[str] = []
        for nu in sorted(xtal_nets):
            cap_to_gnd = any(
                rr.startswith("C") and any(_GND_RE.match(x) for x in _other_nets(rr, nu))
                for rr, _rp in net_eps[nu]
            )
            if not cap_to_gnd:
                xt_issues.append(nu)
        _rec(
            "crystal_real_load_caps",
            len(xt_issues) == 0,
            f"全部 {len(xtal_nets)} 条晶振脚均经负载电容接地"
            if not xt_issues
            else f"晶振脚缺少真实接地负载电容: {xt_issues}",
        )

    # 11) UART TX <-> RX 交叉检查
    uart_nets = [nu for nu in net_eps if re.match(r"^UART\d*_(?:TX|RX)$", nu)]
    if uart_nets:
        uart_bad: List[str] = []
        for nu in sorted(uart_nets):
            ic_pin_dirs: List[str] = []
            for r, pnum in net_eps[nu]:
                if not r.startswith("U"):
                    continue
                pn = _pin_name(r, pnum)
                if re.search(r"TXD|TX\b", pn, re.I) or pnum == "30":
                    ic_pin_dirs.append("TX")
                elif re.search(r"RXD|RX\b", pn, re.I) or pnum == "31":
                    ic_pin_dirs.append("RX")
            if len(ic_pin_dirs) >= 2 and len(set(ic_pin_dirs)) == 1:
                uart_bad.append(f"{nu}({ic_pin_dirs})")
        _rec(
            "uart_tx_rx_crossover",
            len(uart_bad) == 0,
            "UART TX/RX 已正确交叉互联"
            if not uart_bad
            else f"UART 疑似直连未交叉（无法通信）: {uart_bad}",
        )

    # 11b) STM32 / CH32 / GD32 bxCAN 复用脚方向检查（PB8=CAN_RX, PB9=CAN_TX，反接无法通信）
    can_bad: List[str] = []
    has_stm_can = False
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("U") or not _STM_CH_RE.search(_meta_blob(ref_u)):
            continue
        for pnum, ns in pairs:
            nu = ns.upper()
            pn = _pin_name(ref_u, pnum)
            if nu in ("CAN_TX", "CAN_RX"):
                has_stm_can = True
                if (pn == "PB8" or pnum == "45") and nu == "CAN_TX":
                    can_bad.append(f"{ref_u}.PB8(实为CAN_RX却接CAN_TX)")
                elif (pn == "PB9" or pnum == "46") and nu == "CAN_RX":
                    can_bad.append(f"{ref_u}.PB9(实为CAN_TX却接CAN_RX)")
    if has_stm_can:
        _rec(
            "stm32_can_pin_direction",
            len(can_bad) == 0,
            "STM32/CH32 CAN 复用脚方向正确（PB9=TX, PB8=RX）"
            if not can_bad
            else f"CAN 复用脚 TX/RX 接反（固件无法改线，通信完全失效）: {can_bad}",
        )

    # 11c) CAN 总线 120Ω 终端电阻检查
    has_can_xcvr = any(re.search(r"tja1050|sn65hvd230", _meta_blob(r)) for r in ref_pins if r.startswith("U"))
    if has_can_xcvr:
        can_h_nets = {ns.upper() for r, pairs in ref_pins.items() if re.search(r"tja1050|sn65hvd230", _meta_blob(r)) for p, ns in pairs if _pin_name(r, p) in ("CANH", "7")}
        can_l_nets = {ns.upper() for r, pairs in ref_pins.items() if re.search(r"tja1050|sn65hvd230", _meta_blob(r)) for p, ns in pairs if _pin_name(r, p) in ("CANL", "6")}
        term_ok = False
        term_detail = ""
        for chn in can_h_nets:
            for rr, _rp in net_eps.get(chn, []):
                if rr.startswith("R") and (can_l_nets & _other_nets(rr, chn)):
                    rv_ohm = _parse_ohms(_meta_blob(rr))
                    if rv_ohm is not None and 100.0 <= rv_ohm <= 150.0:
                        term_ok = True
                        term_detail = f"{rr}={rv_ohm:g}Ω"
                        break
                    term_detail = f"{rr}阻值异常({rv_ohm}Ω，需约120Ω)"
        _rec(
            "can_termination_present",
            term_ok,
            f"CAN 总线具备 120Ω 差分终端电阻 ({term_detail})"
            if term_ok
            else f"CAN 收发器缺 120Ω 差分终端电阻（高速反射通信异常）: {term_detail or 'CANH/CANL间无电阻'}",
        )

    # 11d) CH340C V3 退耦与防 5V 误短检查
    ch340_issues: List[str] = []
    has_ch340 = False
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("U") or "ch340" not in _meta_blob(ref_u):
            continue
        has_ch340 = True
        vcc_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("VCC", "16")}
        v3_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("V3", "4")}
        is_5v_mode = any(x in ("5V", "+5V", "VBUS") for x in vcc_nets)
        if is_5v_mode:
            if not v3_nets:
                ch340_issues.append(f"{ref_u}.V3 悬空（5V供电须接100nF去耦电容到GND）")
            for vn in v3_nets:
                if vn in ("5V", "+5V", "VBUS"):
                    ch340_issues.append(f"{ref_u}.V3 误短接 5V（损坏内置 3.3V LDO）")
                elif not any(rr.startswith("C") and any(_GND_RE.match(g) for g in _other_nets(rr, vn)) for rr, _rp in net_eps.get(vn, [])):
                    ch340_issues.append(f"{ref_u}.V3({vn}) 缺到 GND 的去耦电容")
    if has_ch340:
        _rec(
            "ch340_v3_cap_check",
            len(ch340_issues) == 0,
            "CH340C V3 脚去耦电容与供电模式正确"
            if not ch340_issues
            else f"CH340C V3 物理配置异常: {ch340_issues}",
        )

    # 11e) 电源管理芯片 EN/CE/ON_OFF 使能脚防常闭检查
    en_issues: List[str] = []
    has_en_ic = False
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("U"):
            continue
        blob_u = _meta_blob(ref_u)
        if "lm2596" in blob_u:
            has_en_ic = True
            onoff = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("ON_OFF", "ON/OFF", "5")}
            if any(_PWR_RE.match(x) for x in onoff):
                en_issues.append(f"{ref_u}.ON_OFF(低有效)误接电源轨{sorted(onoff)}（芯片永久关断无输出！）")
        elif "me6211" in blob_u:
            has_en_ic = True
            ce_n = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("CE", "3")}
            if any(_GND_RE.match(x) for x in ce_n):
                en_issues.append(f"{ref_u}.CE(高有效)误接GND（LDO永久关断无输出！）")
        elif "tp4056" in blob_u:
            has_en_ic = True
            ce_n = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("CE", "8")}
            if any(_GND_RE.match(x) for x in ce_n):
                en_issues.append(f"{ref_u}.CE(高有效)误接GND（TP4056永久禁充！）")
    if has_en_ic:
        _rec(
            "regulator_en_connected",
            len(en_issues) == 0,
            "电源/充电芯片使能脚(ON_OFF/CE)电平逻辑正确"
            if not en_issues
            else f"电源/充电芯片被使能脚锁死: {en_issues}",
        )

    # 11e2) Buck (LM2596/XL4015) 反馈脚 FB 防短路地/输入电源检查（100% 占空比直通必烧全板）
    fb_issues: List[str] = []
    has_buck_fb = False
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("U") or not _BUCK_RE.search(_meta_blob(ref_u)):
            continue
        fb_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("FB", "FEEDBACK", "4")}
        if fb_nets:
            has_buck_fb = True
        for fn in fb_nets:
            if _GND_RE.match(fn):
                fb_issues.append(f"{ref_u}.FB 误短接 GND（占空比锁死100%，VIN直通烧毁后级！）")
            elif fn in ("VIN", "24V", "12V", "+24V", "+12V"):
                fb_issues.append(f"{ref_u}.FB 误接高压输入 {fn}（稳压失控/关断）")
            elif "lm2596s-5.0" in _meta_blob(ref_u) and fn in ("3V3", "+3V3", "3.3V"):
                fb_issues.append(f"{ref_u}(固定5.0V版).FB 误接 {fn}（将输出过压至 ~7.5V！）")
            elif "lm2596s-3.3" in _meta_blob(ref_u) and fn in ("5V", "+5V"):
                fb_issues.append(f"{ref_u}(固定3.3V版).FB 误接 {fn}（输出欠压失控！）")
    if has_buck_fb:
        _rec(
            "buck_fb_valid",
            len(fb_issues) == 0,
            "Buck 反馈脚(FB)未短接 GND 或高压输入轨"
            if not fb_issues
            else f"Buck 反馈脚严重错接: {fb_issues}",
        )

    # 11f) DRV8301 关键控制脚(NSCS / EN-GATE)未悬空检查（防止因 SCS/EN_GATE 命名不一致导致静默断线）
    drv_issues: List[str] = []
    has_drv8301 = False
    for ref_u in ref_pins:
        if not ref_u.startswith("U") or "drv8301" not in _meta_blob(ref_u):
            continue
        has_drv8301 = True
        conn_names = {_pin_name(ref_u, p).upper() for p, _ns in ref_pins.get(ref_u, [])}
        conn_nums = _connected_pin_nums(ref_u)
        if "NSCS" not in conn_names and "8" not in conn_nums:
            drv_issues.append(f"{ref_u}.NSCS(pin8)未连接（SPI片选悬空）")
        if "EN-GATE" not in conn_names and "EN_GATE" not in conn_names and "16" not in conn_nums:
            drv_issues.append(f"{ref_u}.EN-GATE(pin16)未连接（栅极驱动永久禁能）")
    if has_drv8301:
        _rec(
            "drv8301_spi_en_connected",
            len(drv_issues) == 0,
            "DRV8301 NSCS 与 EN-GATE 关键控制脚已真实连接"
            if not drv_issues
            else f"DRV8301 关键控制脚悬空: {drv_issues}",
        )

    # 11g) 功率/散热芯片底部裸露焊盘(EP/EPAD/EXP/THERMAL)必须真实接地，防热阻飙升3-4×或芯片失稳
    ep_issues: List[str] = []
    has_ep_ic = False
    for ref_u in sorted(pin_dir):
        if not ref_u.startswith("U"):
            continue
        declared = _all_declared_pins(ref_u)
        ep_nums = [p for p, pn in declared.items() if pn.upper() in ("EP", "EPAD", "EXP", "THERMAL")]
        if not ep_nums:
            continue
        has_ep_ic = True
        for ep_n in ep_nums:
            ep_nets = [ns.upper() for p, ns in ref_pins.get(ref_u, []) if p == ep_n]
            if not ep_nets:
                ep_issues.append(f"{ref_u}.EP(pin{ep_n})悬空（散热焊盘未接地）")
            elif not any(_GND_RE.match(x) for x in ep_nets):
                ep_issues.append(f"{ref_u}.EP(pin{ep_n})误接非地网络{ep_nets}")
    if has_ep_ic:
        _rec(
            "epad_connected_to_gnd",
            len(ep_issues) == 0,
            "全部芯片底部散热焊盘(EP)均已真实接地"
            if not ep_issues
            else f"散热焊盘(EP)未接地或错接（严重过热/短路风险）: {ep_issues}",
        )

    # 12) STM32 / CH32 / GD32 BOOT0 电平与按键方向 + VBAT 检查
    boot_issues: List[str] = []
    vbat_floating: List[str] = []
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("U") or not _STM_CH_RE.search(_meta_blob(ref_u)):
            continue
        declared = _all_declared_pins(ref_u)
        conn_nums = _connected_pin_nums(ref_u)
        for pnum, pname in declared.items():
            if pname == "VBAT" and pnum not in conn_nums:
                vbat_floating.append(ref_u)
            if pname == "BOOT0" or pnum == "44":
                boot_nets = [ns.upper() for p, ns in pairs if p == pnum]
                for bn in boot_nets:
                    has_pulldown = any(
                        rr.startswith("R") and any(_GND_RE.match(x) for x in _other_nets(rr, bn))
                        for rr, _rp in net_eps.get(bn, [])
                    )
                    if not has_pulldown:
                        boot_issues.append(f"{ref_u}.BOOT0({bn})缺下拉电阻到GND（上电启动状态不确定）")
                    for swr, _sp in net_eps.get(bn, []):
                        if swr.startswith("SW"):
                            other_sw = _other_nets(swr, bn)
                            if any(_GND_RE.match(x) for x in other_sw):
                                boot_issues.append(f"{swr}把BOOT0接向GND而非3V3（按键无效，无法进ISP）")
    if boot_issues or any(
        _STM_CH_RE.search(_meta_blob(r)) and any(pn == "BOOT0" or p == "44" for p, pn in ((p, _pin_name(r, p)) for p, _ in ref_pins.get(r, [])))
        for r in ref_pins if r.startswith("U")
    ):
        _rec(
            "boot0_strapping_valid",
            len(boot_issues) == 0,
            "MCU BOOT0 具备真实下拉且按键拉高至 3V3"
            if not boot_issues
            else f"MCU BOOT0 启动电路缺陷: {boot_issues[:6]}",
        )
    if vbat_floating:
        _rec(
            "mcu_vbat_connected",
            False,
            f"MCU VBAT 脚悬空（无后备电池时 ST/WCH 建议接 3V3）: {vbat_floating}",
            warn_only=True,
        )

    # 12b) STM32/CH32/GD32 NRST 100nF 上电复位电容检查（ST AN2586 抗ESD/毛刺）
    nrst_no_cap: List[str] = []
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("U") or not _STM_CH_RE.search(_meta_blob(ref_u)):
            continue
        nrst_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("NRST", "7")}
        if nrst_nets and not any(
            rr.startswith("C") and any(_GND_RE.match(g) for g in _other_nets(rr, nn))
            for nn in nrst_nets for rr, _rp in net_eps.get(nn, [])
        ):
            nrst_no_cap.append(ref_u)
    if nrst_no_cap:
        _rec(
            "stm32_nrst_por_cap",
            False,
            f"MCU NRST 脚缺对地滤波电容（ST AN2586 建议 100nF 防上电毛刺/ESD误复位）: {nrst_no_cap}",
            warn_only=True,
        )

    # 13) 感性负载续流二极管极性（阳极接开关节点，阴极接正电源轨）
    fly_issues: List[str] = []
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("D") or "1n4148" not in _meta_blob(ref_u):
            continue
        a_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("A", "ANODE", "+")}
        k_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("K", "CATHODE", "-")}
        if a_nets and k_nets and any(_PWR_RE.match(x) for x in a_nets):
            fly_issues.append(f"{ref_u}(续流管反接:A->{sorted(a_nets)},K->{sorted(k_nets)})")
    if any(r.startswith("D") and "1n4148" in _meta_blob(r) for r in ref_pins):
        _rec(
            "flyback_diode_polarity",
            len(fly_issues) == 0,
            "全部续流二极管极性正确（阴极接正轨，阳极接漏极/低边）"
            if not fly_issues
            else f"续流二极管反接（导通时直接短路电源）: {fly_issues}",
        )

    # 13b) 继电器线圈 / 有源蜂鸣器额定电压与供电轨耐压匹配检查（防 12V 继电器接 24V / 3V 蜂鸣器接 5V 烧毁）
    cv_issues: List[str] = []
    has_coil_or_bz = False
    for ref_u, pairs in ref_pins.items():
        if not (ref_u.startswith("K") or ref_u.startswith("BZ")):
            continue
        blob_cb = _meta_blob(ref_u)
        m_v = re.search(r"(?:dc)?(\d+(?:\.\d+)?)\s*v(?:dc)?(?![a-z0-9])|(?:/|-)(\d{2})-", blob_cb, re.I)
        if not m_v:
            continue
        has_coil_or_bz = True
        rated_v = float(m_v.group(1) or m_v.group(2))
        for _p, ns in pairs:
            nu = ns.upper()
            rv = _rail_voltage(nu)
            if rv is not None and rated_v > 0 and rv > rated_v * 1.35:
                cv_issues.append(f"{ref_u}(额定{rated_v:g}V 错接 {nu}={rv:g}V)")
    if has_coil_or_bz:
        _rec(
            "coil_buzzer_voltage_safe",
            len(cv_issues) == 0,
            "全部继电器线圈/蜂鸣器供电电压均在额定范围内"
            if not cv_issues
            else f"继电器线圈/蜂鸣器过压驱动（发热烧毁风险）: {cv_issues[:6]}",
        )

    # 14) 按键不得直连电源轨与 GND（按下即短路），且 4 脚轻触开关严禁误接同侧内部短接脚 (1-2 / 3-4)
    sw_issues: List[str] = []
    sw_short_pair_issues: List[str] = []
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("SW"):
            continue
        snets = {ns.upper() for _p, ns in pairs}
        if any(_PWR_RE.match(x) for x in snets) and any(_GND_RE.match(x) for x in snets):
            sw_issues.append(f"{ref_u}({sorted(snets)})")
        decl_nums = set(_all_declared_pins(ref_u).keys())
        blob_sw = _meta_blob(ref_u)
        is_4p_tact = {"1", "2", "3", "4"}.issubset(decl_nums) or bool(
            re.search(r"c9900024939|sw-smd_4p|ts-1187", blob_sw, re.I)
        )
        if is_4p_tact:
            conn_nums = {p for p, _n in pairs}
            if len(snets) >= 2 and conn_nums in ({"1", "2"}, {"3", "4"}):
                sw_short_pair_issues.append(
                    f"{ref_u}({sorted(conn_nums)}->{sorted(snets)}，同侧脚内部常短！应改接对角脚 1 与 4)"
                )
    if any(r.startswith("SW") for r in ref_pins):
        _rec(
            "no_button_power_short",
            len(sw_issues) == 0,
            "全部按键开关均未跨接电源轨与地"
            if not sw_issues
            else f"按键按下会直接短路电源与地: {sw_issues}",
        )
        if any(
            {"1", "2", "3", "4"}.issubset(set(_all_declared_pins(r).keys()))
            or re.search(r"c9900024939|sw-smd_4p|ts-1187", _meta_blob(r), re.I)
            for r in ref_pins if r.startswith("SW")
        ):
            _rec(
                "tact_switch_no_internal_short",
                len(sw_short_pair_issues) == 0,
                "全部4脚轻触开关均已避开同侧内部短接脚"
                if not sw_short_pair_issues
                else f"4脚轻触开关误接同侧常短脚（实板死短路）: {sw_short_pair_issues}",
            )

    # 15) NE555 物理拓扑与真实振荡频率 / TP4056 充电电流估算
    for ref_u, pairs in ref_pins.items():
        blob = _meta_blob(ref_u)
        if "555" in blob and ref_u.startswith("U"):
            n_issues: List[str] = []
            rst_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("RESET", "RST", "4")}
            trig_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("TRIG", "TR", "2")}
            thres_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("THRES", "THR", "6")}
            disch_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("DISCH", "DIS", "7")}
            if any(_GND_RE.match(x) for x in rst_nets):
                n_issues.append(f"{ref_u}.RESET 接地（器件被永久复位）")
            if trig_nets and thres_nets and not (trig_nets & thres_nets):
                n_issues.append(f"{ref_u}.TRIG 与 THRES 未短接（无稳态不振荡）")
            _rec(
                "ne555_topology_valid",
                len(n_issues) == 0,
                f"{ref_u} NE555 RESET 拉高且 TRIG/THRES 连通"
                if not n_issues
                else f"NE555 物理拓扑异常: {n_issues}",
            )
            # 估算 f = 1.44 / ((R1 + 2*R2) * C1)
            r1_val = r2_val = c1_val = None
            for dn in disch_nets:
                for rr, _ in net_eps.get(dn, []):
                    if rr.startswith("R"):
                        val = _parse_ohms(_meta_blob(rr))
                        if val:
                            if any(_PWR_RE.match(x) for x in _other_nets(rr, dn)):
                                r1_val = val
                            elif trig_nets & _other_nets(rr, dn):
                                r2_val = val
            for tn in trig_nets:
                for cc, _ in net_eps.get(tn, []):
                    if cc.startswith("C") and any(_GND_RE.match(x) for x in _other_nets(cc, tn)):
                        c1_val = _parse_farads(_meta_blob(cc))
            if r1_val and r2_val and c1_val:
                freq = 1.44 / ((r1_val + 2.0 * r2_val) * c1_val)
                metrics["ne555_freq_hz"] = round(freq, 2)
            cont_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("CONT", "CV", "5")}
            has_cont_cap = any(
                rr.startswith("C") and any(_GND_RE.match(g) for g in _other_nets(rr, cn))
                for cn in cont_nets for rr, _rp in net_eps.get(cn, [])
            )
            if not has_cont_cap:
                _rec(
                    "ne555_cont_bypass_cap",
                    False,
                    f"{ref_u}.CONT(pin5) 缺对地旁路电容（建议 10nF-100nF 抑制电源纹波抖动）",
                    warn_only=True,
                )

        if "tp4056" in blob and ref_u.startswith("U"):
            tp_errs: List[str] = []
            tp_warns: List[str] = []
            temp_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) == "TEMP" or p == "1"}
            if not temp_nets:
                tp_errs.append(f"{ref_u}.TEMP(pin1)悬空（无NTC热敏电阻时必须接地，否则充电状态不确定）")
            prog_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) == "PROG" or p == "2"}
            chg_ma = None
            for pn in prog_nets:
                for rr, _ in net_eps.get(pn, []):
                    if rr.startswith("R") and any(_GND_RE.match(x) for x in _other_nets(rr, pn)):
                        r_prog = _parse_ohms(_meta_blob(rr))
                        if r_prog and r_prog > 0:
                            chg_ma = round(1200.0 / (r_prog / 1000.0), 1)
                            metrics["tp4056_charge_ma"] = chg_ma
            if chg_ma is not None:
                if chg_ma > 1200.0:
                    tp_errs.append(f"{ref_u} 充电电流 {chg_ma}mA 超 TP4056 极限 1200mA（过热烧毁）")
                elif chg_ma > 1000.0:
                    tp_warns.append(f"{ref_u} 充电电流 {chg_ma}mA 高于推荐上限 1000mA")
                elif chg_ma < 100.0:
                    tp_warns.append(f"{ref_u} 充电电流仅 {chg_ma}mA（偏小，确认是否符合电池容量）")
            _rec(
                "tp4056_temp_and_charge_safe",
                len(tp_errs) == 0,
                f"{ref_u} TEMP 脚已连接且充电电流在安全区间"
                if not tp_errs
                else f"TP4056 物理配置异常: {tp_errs}",
            )
            if tp_warns:
                _rec("tp4056_charge_current_warn", False, "; ".join(tp_warns), warn_only=True)

    # 16) LSM6DS3TR-C SPI 模式下 SDx/SCx 悬空告警（ST 官方手册建议接地或接 VDDIO）
    lsm_float: List[str] = []
    for ref_u in ref_pins:
        if "lsm6ds3" in _meta_blob(ref_u):
            decl = _all_declared_pins(ref_u)
            conn = _connected_pin_nums(ref_u)
            missing = [f"{ref_u}.{pn}" for p, pn in decl.items() if pn in ("SDX", "SCX") and p not in conn]
            lsm_float.extend(missing)
    if lsm_float:
        _rec(
            "lsm6ds3_spi_mode_pins",
            False,
            f"LSM6DS3TR-C SPI 模式下辅助脚未固定电平（ST 手册建议接 GND 或 VDDIO）: {lsm_float}",
            warn_only=True,
        )

    # 17) 电源轨真实去耦电容告警
    rails_no_cap = [
        nu for nu, eps in sorted(net_eps.items())
        if _PWR_RE.match(nu) and nu in ("3V3", "5V", "VCC", "12V", "24V")
        and any(r.startswith("U") for r, _p in eps)
        and not any(
            r.startswith("C") and any(_GND_RE.match(x) for x in _other_nets(r, nu))
            for r, _p in eps
        )
    ]
    if rails_no_cap:
        _rec(
            "ic_decoupling_real_netlist",
            False,
            f"以下电源轨带 IC 但缺跨接至 GND 的真实去耦电容: {rails_no_cap}",
            warn_only=True,
        )

    # 17b) ST AN2586 §2.1: STM32/GD32 多 VDD/VDDA 脚 MCU 应配多颗本地去耦电容
    multi_vdd_warns: List[str] = []
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("U") or not re.search(r"stm32f1|stm32f4|gd32f1|gd32f3", _meta_blob(ref_u)):
            continue
        vdd_pins = {
            p for p, ns in pairs
            if re.match(r"^(?:VDD(?:A|_\d+)?)$", _pin_name(ref_u, p), re.I)
        }
        vdd_rails = {ns.upper() for p, ns in pairs if p in vdd_pins and _PWR_RE.match(ns.upper())}
        if len(vdd_pins) >= 3 and vdd_rails:
            rail_caps: Set[str] = set()
            for vr in vdd_rails:
                for rr, _rp in net_eps.get(vr, []):
                    if rr.startswith("C") and any(_GND_RE.match(g) for g in _other_nets(rr, vr)):
                        rail_caps.add(rr)
            if len(rail_caps) < 3:
                multi_vdd_warns.append(f"{ref_u}({len(vdd_pins)}个VDD/VDDA脚仅配{len(rail_caps)}颗去耦电容，ST AN2586建议>=3-4颗)")
    if multi_vdd_warns:
        _rec(
            "mcu_multi_vdd_decoupling",
            False,
            f"多电源脚 MCU 本地去耦电容数量偏少: {multi_vdd_warns}",
            warn_only=True,
        )

    # 18) 愿望要求的小电流保险丝与实选大电流 PTC 不匹配告警
    if wish_raw:
        m_fuse = re.search(r"(\d+(?:\.\d+)?)\s*A\s*(?:自恢复)?保险丝", wish_raw, re.I)
        if m_fuse:
            want_a = float(m_fuse.group(1))
            for ref_u in ref_pins:
                if ref_u.startswith("F"):
                    m_part = re.search(r"SMD1206-(\d{3})", _meta_blob(ref_u), re.I)
                    if m_part:
                        actual_a = int(m_part.group(1)) / 100.0
                        if actual_a > want_a * 2.0:
                            _rec(
                                "fuse_rating_matches_wish",
                                False,
                                f"{ref_u} 实选保持电流约 {actual_a:.2f}A，远高于愿望要求 {want_a:.2f}A（过流保护失效）",
                                warn_only=True,
                            )

    # 18b) 电容耐压与降额检查（防 10V CL10A106KP8NNNC 挂在 24V/12V 轨介质击穿起火）
    cap_ov_errs: List[str] = []
    cap_derate_warns: List[str] = []
    checked_caps = False
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("C"):
            continue
        cap_vmax = _parse_cap_vmax(_meta_blob(ref_u))
        if cap_vmax is None:
            continue
        checked_caps = True
        rail_vs = []
        for _p, ns in pairs:
            nu = ns.upper()
            rv = _rail_voltage(nu)
            if rv is not None:
                rail_vs.append((nu, rv))
            elif "GVDD" in nu:
                rail_vs.append((nu, 11.0))  # DRV8301 内部 GVDD ≈ 11V
        for nu, rv in rail_vs:
            if rv > cap_vmax:
                cap_ov_errs.append(f"{ref_u}(耐压{cap_vmax:g}V 接 {nu}={rv:g}V，必击穿短路！)")
            elif cap_vmax < rv * 1.5:
                cap_derate_warns.append(f"{ref_u}(耐压{cap_vmax:g}V / {nu}={rv:g}V，裕量<1.5×)")
    if checked_caps:
        _rec(
            "capacitor_voltage_derating",
            len(cap_ov_errs) == 0,
            "全部已识别电容额定耐压均覆盖所在电源轨电压"
            if not cap_ov_errs
            else f"电容严重过压（上电介质击穿/起火）: {cap_ov_errs[:6]}",
        )
        if cap_derate_warns:
            _rec(
                "capacitor_derating_margin",
                False,
                f"电容耐压裕量偏低(<1.5×，MLCC直流偏置衰减严重): {cap_derate_warns[:6]}",
                warn_only=True,
            )

    # 18c) 低边开关 MOSFET Vds 耐压裕量检查（含感性负载 DRV_DRAIN_* 节点电压追踪）
    mos_errs: List[str] = []
    mos_warns: List[str] = []
    checked_mos = False
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("Q"):
            continue
        vds_max = _parse_mos_vds(_meta_blob(ref_u))
        if vds_max is None:
            continue
        checked_mos = True
        d_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("D", "DRAIN", "3")}
        max_seen_v = 0.0
        max_src = ""
        for dn in d_nets:
            rv = _rail_voltage(dn)
            if rv is not None and rv > max_seen_v:
                max_seen_v, max_src = rv, dn
            for rr, _rp in net_eps.get(dn, []):
                if rr == ref_u:
                    continue
                if rr.startswith(("K", "BZ", "D", "L")):
                    for other_n in _other_nets(rr, dn):
                        orv = _rail_voltage(other_n)
                        if orv is not None and orv > max_seen_v:
                            max_seen_v, max_src = orv, f"{rr}:{other_n}"
        if max_seen_v > 0:
            if max_seen_v >= vds_max:
                mos_errs.append(f"{ref_u}(Vdss={vds_max:g}V <= {max_src}={max_seen_v:g}V)")
            elif vds_max < max_seen_v * 1.5:
                mos_warns.append(f"{ref_u}(Vdss={vds_max:g}V 对 {max_src}={max_seen_v:g}V 裕量仅 {vds_max / max_seen_v:.2f}×，建议 >=40V/60V)")
    if checked_mos:
        _rec(
            "mosfet_vds_margin",
            len(mos_errs) == 0,
            "全部开关 MOSFET 漏源耐压高于工作轨电压"
            if not mos_errs
            else f"MOSFET 耐压不足（击穿风险）: {mos_errs[:6]}",
        )
        if mos_warns:
            _rec(
                "mosfet_vds_derating",
                False,
                f"MOSFET 耐压裕量偏低(<1.5×，感性尖峰易雪崩击穿): {mos_warns[:6]}",
                warn_only=True,
            )

    # 18c2) MOSFET 栅极下拉电阻与 3.3V 逻辑电平驱动兼容性检查（防上电误触发/半导通烧管）
    mos_no_pd: List[str] = []
    mos_non_logic: List[str] = []
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("Q"):
            continue
        blob_q = _meta_blob(ref_u)
        g_nets = {ns.upper() for p, ns in pairs if _pin_name(ref_u, p) in ("G", "GATE", "1")}
        if not g_nets:
            continue
        has_pd = any(
            rr.startswith("R") and any(_GND_RE.match(x) for x in _other_nets(rr, gn))
            for gn in g_nets for rr, _rp in net_eps.get(gn, [])
        )
        if not has_pd:
            mos_no_pd.append(f"{ref_u}({sorted(g_nets)})")
        driven_by_3v3 = any(
            _IC_3V3_RE.search(_meta_blob(rr)) for gn in g_nets for rr, _rp in net_eps.get(gn, []) if rr.startswith("U")
        )
        if driven_by_3v3:
            vt = _parse_mos_vgsth(blob_q)
            if (vt is not None and vt >= 2.2) or re.search(r"irf540|irfz44|irf3205|irf640|irf840|stp55nf", blob_q, re.I):
                mos_non_logic.append(f"{ref_u}(Vgs(th)={vt}V，3.3V GPIO 无法充分导通)")
    if mos_no_pd:
        _rec(
            "mosfet_gate_pulldown_present",
            False,
            f"MOSFET 栅极缺对地下拉电阻（MCU复位高阻期易误触发继电器/蜂鸣器）: {mos_no_pd[:6]}",
            warn_only=True,
        )
    if mos_non_logic:
        _rec(
            "mosfet_logic_level_drive",
            False,
            f"3.3V MCU 直驱非逻辑电平 MOSFET（半导通发热烧管风险）: {mos_non_logic[:6]}",
            warn_only=True,
        )

    # 18d) 解析计算指标（未安装 ngspice 时的诚实解析物理核算：晶振负载电容 CL、Buck LC 谐振、LDO 热升估算、电感饱和电流裕量）
    if xtal_nets:
        cl_vals: List[float] = []
        for nu in sorted(xtal_nets):
            for rr, _rp in net_eps.get(nu, []):
                if rr.startswith("C"):
                    cv = _parse_farads(_meta_blob(rr))
                    if cv and cv < 1e-9:
                        cl_vals.append(cv * 1e12)
        if len(cl_vals) >= 2:
            c1_pf, c2_pf = cl_vals[0], cl_vals[1]
            c_load_pf = round((c1_pf * c2_pf) / (c1_pf + c2_pf) + 4.0, 1)  # 计入约 4pF PCB/MCU 杂散电容
            metrics["crystal_cl_pf"] = c_load_pf
            if abs(c1_pf - c2_pf) > 1.0 or not (6.0 <= c_load_pf <= 25.0):
                _rec(
                    "crystal_cl_range",
                    False,
                    f"晶振负载电容异常(C1={c1_pf:g}pF, C2={c2_pf:g}pF, 含4pF杂散等效CL={c_load_pf}pF)",
                    warn_only=True,
                )

    ind_warns: List[str] = []
    ldo_therm: Dict[str, float] = {}
    for ref_u, pairs in ref_pins.items():
        if not ref_u.startswith("U"):
            continue
        blob_u = _meta_blob(ref_u)
        if _BUCK_RE.search(blob_u):
            sw_nets = {ns.upper() for p, ns in pairs if re.search(r"^(?:OUTPUT|SW)$", _pin_name(ref_u, p), re.I)}
            for sn in sw_nets:
                for lr, _lp in net_eps.get(sn, []):
                    if not lr.startswith("L"):
                        continue
                    l_blob = _meta_blob(lr)
                    l_h = _parse_henries(l_blob)
                    out_rails = [x for x in _other_nets(lr, sn) if _PWR_RE.match(x)]
                    if l_h and out_rails:
                        for orail in out_rails:
                            c_out = next(
                                (_parse_farads(_meta_blob(cr)) for cr, _cp in net_eps.get(orail, []) if cr.startswith("C") and _parse_farads(_meta_blob(cr))),
                                None,
                            )
                            if c_out and c_out > 0:
                                metrics["buck_lc_resonance_hz"] = round(1.0 / (2.0 * math.pi * math.sqrt(l_h * c_out)), 1)
                                sp = _simulate_buck_lc_ngspice(l_h, c_out)
                                if sp:
                                    metrics["spice_engine"] = "ngspice"
                                    if "f3db_hz" in sp:
                                        metrics["buck_lc_spice_f3db_hz"] = sp["f3db_hz"]
                                    if "peak_db" in sp:
                                        metrics["buck_lc_spice_peak_db"] = sp["peak_db"]
                                        if sp["peak_db"] > 6.0:
                                            _rec(
                                                "spice_buck_lc_peaking",
                                                False,
                                                f"ngspice AC扫频显示Buck LC欠阻尼谐振峰 +{sp['peak_db']}dB（f-3dB={sp.get('f3db_hz')}Hz，建议核查阻尼/ESR或补偿网络）",
                                                warn_only=True,
                                            )
                                else:
                                    metrics.setdefault("spice_engine", "analytic")
                    if "swpa5040s470" in l_blob.lower() or "c86617" in l_blob.lower():
                        ind_warns.append(f"{lr}(SWPA5040S470MT Isat=1.1A 低于 Buck 峰值输出能力，重载建议 >=3A)")
        if _LDO_RE.search(blob_u):
            vin_v = max((_rail_voltage(ns.upper()) or 0.0 for p, ns in pairs if re.search(r"^(?:VIN|VI)$", _pin_name(ref_u, p), re.I)), default=0.0)
            vout_v = max((_rail_voltage(ns.upper()) or 0.0 for p, ns in pairs if re.search(r"VOUT|VO", _pin_name(ref_u, p), re.I)), default=0.0)
            if vin_v > vout_v > 0:
                rth = 60.0 if "ams1117" in blob_u else 250.0  # 典型 SOT-223 / SOT-23-5 热阻 °C/W
                dt_c = round((vin_v - vout_v) * 0.1 * rth, 1)  # 按典型 100mA 负载估算温升
                ldo_therm[ref_u] = dt_c
    if ind_warns:
        _rec("inductor_saturation_margin", False, f"功率电感饱和电流裕量告警: {ind_warns[:4]}", warn_only=True)
    if ldo_therm:
        metrics["ldo_thermal_dt_c_100ma"] = ldo_therm
        hot = {k: v for k, v in ldo_therm.items() if v > 40.0}
        if hot:
            _rec("ldo_thermal_estimate", False, f"LDO 按 100mA 负载估算温升较高(°C，注意铺铜散热): {hot}", warn_only=True)

    # 19) 若提供 gerber.zip，提取真实 PCB 物理布局指标、EMC/过孔、IPC-2221 线宽载流与焊盘碰撞
    if gerber_source:
        buck_refs_set = {r for r in ref_pins if r.startswith("U") and _BUCK_RE.search(_meta_blob(r))}
        sens_refs_set = {
            r for r in ref_pins
            if r.startswith("U") and re.search(r"stm32|esp32|gd32|ch32|rp2040|lsm6ds|bme280|mpu6050|ina219", _meta_blob(r))
        }
        pcb_geo = audit_pcb_geometry_from_gerber(
            gerber_source, copper_oz=copper_oz, buck_refs=buck_refs_set, sensitive_refs=sens_refs_set
        )
        if pcb_geo.get("metrics"):
            metrics["pcb_geometry"] = pcb_geo["metrics"]
        for ge in (pcb_geo.get("errors") or []):
            errors.append(ge)
        for gw in (pcb_geo.get("warnings") or []):
            warnings.append(gw)

    passed_cnt = sum(1 for c in checks if c["passed"])
    return {
        "ok": len(errors) == 0,
        "source": source,
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
        "metrics": metrics,
        "summary": f"{passed_cnt}/{len(checks)} passed",
    }
