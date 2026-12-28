"""
WishForge 许愿引擎 — 通用硬件设计自动化（真电路 + 真PCB + 自愈 + 增量改版）

核心流程：
  自然语言愿望（wish.md / --text / --demo）
    ↓ 规则/大模型解析出器件清单 + Pin-to-Net 引脚网络表 + PCB 约束
    ↓ 官方库精确搜件与原理图放置（place_by_name.js）
    ↓ 原理图引脚级真实连线、电源/地符号、网络标签与 NC 标记（wire_schematic.js）
    ↓ 四层/双层叠层配置（configure_stackup.js）
    ↓ PCB 板框绘制 + 导入变更 + 分区布局 + 自动布线 + GND 覆铜（build_pcb.js）
    ↓ 原理图 + PCB 双重 DRC 闭环自愈复验
    ↓ 导出 BOM / netlist / gerber / PnP + 打包交付 ZIP + 持久化工程状态支持增量改版
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import load_active_model_config
from .dfm_check import inspect_jlcpcb_dfm
from .eda_bridge.cli_bridge import EDA_CLI
from .electrical_physics import audit_physical_netlist
from .model_adapter.adapters import _call_anthropic, _call_google, _call_openai_compatible
from .pads_netlist import count_pads_signals, latest_pads_name, parse_pads_netlist
from .self_healer import ErrorType, SelfHealer


_PWR_NET_RE = re.compile(
    r"^(?:VCC|VDD|VBUS|VBAT|VIN|VOUT|PVDD|AVDD|DVDD|1V1_CORE|\+?1V\d|\+?3V3|\+?3\.3V|\+?5V|\+?12V|\+?24V|PWR)$",
    re.I,
)
_GND_NET_RE = re.compile(r"^(?:GND|VSS|AGND|PGND|DGND|GND_\w+)$", re.I)


def _merge_wiring_results(prev_wiring: dict, delta_wiring: dict) -> dict:
    """合并增量连线结果：按 (ref, pinNumber) 去重 wiredNets 引脚并累加计数。"""
    prev = prev_wiring if isinstance(prev_wiring, dict) else {}
    delta = delta_wiring if isinstance(delta_wiring, dict) else {}
    merged_nets: Dict[str, dict] = {}
    seen_pins: Dict[str, set] = {}

    for src in (prev, delta):
        for net_entry in (src.get("wiredNets") or []):
            if not isinstance(net_entry, dict) or not net_entry.get("name"):
                continue
            nu = str(net_entry["name"]).upper()
            if nu not in merged_nets:
                merged_nets[nu] = {**net_entry, "pins": []}
                seen_pins[nu] = set()
            for p in (net_entry.get("pins") or []):
                if not isinstance(p, dict):
                    continue
                pk = (
                    str(p.get("ref", "")).strip().upper(),
                    str(p.get("pinNumber") or p.get("pin") or "").strip().upper(),
                )
                if pk not in seen_pins[nu]:
                    seen_pins[nu].add(pk)
                    merged_nets[nu]["pins"].append(p)

    return {
        **delta,
        "wiredCount": int(prev.get("wiredCount", 0) or 0) + int(delta.get("wiredCount", 0) or 0),
        "ncCount": int(prev.get("ncCount", 0) or 0) + int(delta.get("ncCount", 0) or 0),
        "lastDeltaWiredCount": int(delta.get("wiredCount", 0) or 0),
        "lastDeltaNcCount": int(delta.get("ncCount", 0) or 0),
        "wiredNets": list(merged_nets.values()),
    }


# ========== 数据结构 ==========

@dataclass
class Wish:
    """解析后的硬件设计愿望"""
    raw: str
    project_name: str = "wishforge_board"
    components: List[dict] = field(default_factory=list)   # {ref, name, c_number, keyword, quantity, role, fallback_name}
    nets: List[dict] = field(default_factory=list)         # {name, type, connections: [{ref, pin}]}
    board_size: str = "100x100mm"
    layers: int = 4
    copper_weight: str = "1oz"
    mounting_holes: int = 0
    strict_board_size: bool = False
    constraints: List[str] = field(default_factory=list)
    parse_mode: str = "rules"                              # rules / model
    model_vendor: str = ""
    model_name: str = ""
    reconciliation: List[dict] = field(default_factory=list)
    electrical_audit: dict = field(default_factory=dict)
    pin_connection_table: List[dict] = field(default_factory=list)


@dataclass
class WishResult:
    success: bool
    message: str = ""
    project_path: str = ""
    output_dir: str = ""
    placed: List[dict] = field(default_factory=list)
    skipped: List[dict] = field(default_factory=list)
    wiring: dict = field(default_factory=dict)
    stackup: dict = field(default_factory=dict)
    pcb: dict = field(default_factory=dict)
    exports: List[dict] = field(default_factory=list)
    drc: dict = field(default_factory=dict)
    zip_path: str = ""
    state_path: str = ""
    self_heal_report: dict = field(default_factory=dict)
    substitutions: List[dict] = field(default_factory=list)
    dfm_summary: dict = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)


# ========== 官方库映射与器件规则 ==========

# (愿望关键词, 搜索名, 优先立创C号, 角色, 位号前缀, 备用搜索名)
KNOWN_PARTS: List[Tuple[str, str, str, str, str, str]] = [
    ("TP4056", "TP4056-42-ESOP8", "C16581", "ic", "U", "TP4056"),
    ("NE555", "NE555", "C504549", "ic", "U", "NE555"),
    ("555定时器", "NE555", "C504549", "ic", "U", "NE555"),
    ("555", "NE555", "C504549", "ic", "U", "NE555"),
    ("HT16K33A", "HT16K33A-28SSOP", "C5444738", "ic", "U", "HT16K33A"),
    ("CH32V203C8T6", "CH32V203C8T6", "C3001172", "ic", "U", "CH32V203C8T6"),
    ("STM32F103C8T6", "STM32F103C8T6", "C8734", "ic", "U", "STM32F103C8T6"),
    ("STM32F103", "STM32F103C8T6", "C8734", "ic", "U", "STM32F103C8T6"),
    ("STM32F407VGT6", "STM32F407VGT6", "", "ic", "U", "STM32F407VGT6"),
    ("ESP32-S3", "ESP32-S3-WROOM-1", "C9900163599", "ic", "U", "ESP32-S3-WROOM-1"),
    ("ESP32-C3", "ESP32-C3", "C2838500", "ic", "U", "ESP32-C3"),
    ("ESP32-P4", "ESP32-P4", "", "ic", "U", "ESP32-P4"),
    ("ESP32", "ESP32-C3", "C2838500", "ic", "U", "ESP32"),
    ("RP2040", "RP2040", "C2961140", "ic", "U", "RP2040"),
    ("CH340C", "CH340C", "C84681", "ic", "U", "CH340"),
    ("CH340", "CH340C", "C84681", "ic", "U", "CH340"),
    ("AMS1117", "AMS1117-3.3", "C2891839", "ic", "U", "AMS1117-3.3"),
    ("ME6211", "ME6211C33M5G-N", "C82942", "ic", "U", "ME6211"),
    ("LM2596", "LM2596S-5.0", "C2980820", "ic", "U", "LM2596S-5.0"),
    ("XL4015", "XL4015E1", "C51661", "ic", "U", "XL4015"),
    ("DRV8301", "DRV8301DCAR", "C98969", "ic", "U", "DRV8301"),
    ("FOC驱动", "DRV8301DCAR", "C98969", "ic", "U", "DRV8301"),
    ("FOC", "DRV8301DCAR", "C98969", "ic", "U", "DRV8301"),
    ("SP3485", "SP3485EN-L/TR", "", "ic", "U", "SP3485"),
    ("MAX485", "MAX485ESA+", "", "ic", "U", "MAX485"),
    ("RS485", "MAX485ESA+", "", "ic", "U", "MAX485"),
    ("LSM6DS3TR-C", "LSM6DS3TR-C", "C967633", "ic", "U", "LSM6DS3TR-C"),
    ("TJA1050", "TJA1050T/CM(TOKMAS)", "C55090143", "ic", "U", "TJA1050T"),
    ("SN65HVD230", "SN65HVD230QD", "C2864310", "ic", "U", "SN65HVD230"),
    ("CAN收发器", "TJA1050T/CM(TOKMAS)", "C55090143", "ic", "U", "TJA1050T"),
    ("CAN总线", "TJA1050T/CM(TOKMAS)", "C55090143", "ic", "U", "TJA1050T"),
    ("CAN接口", "TJA1050T/CM(TOKMAS)", "C55090143", "ic", "U", "TJA1050T"),
    ("CAN", "TJA1050T/CM(TOKMAS)", "C55090143", "ic", "U", "TJA1050T"),
    ("Type-C", "TYPE-C-31-M-12", "C165948", "connector", "J", "TYPE-C"),
    ("USB-C", "TYPE-C-31-M-12", "C165948", "connector", "J", "TYPE-C"),
    ("18650", "18650 电池盒 插件 1节", "C9900004923", "connector", "BT", "18650"),
    ("SPI OLED", "1.30OLED_7P", "C9900102405", "connector", "U", "1.30OLED_7P"),
    ("1.30OLED", "1.30OLED_7P", "C9900102405", "connector", "U", "1.30OLED_7P"),
    ("7P OLED", "1.30OLED_7P", "C9900102405", "connector", "U", "1.30OLED_7P"),
    ("I2C OLED", "0.96OLED_4P_MODULE_JX", "C9900004566", "connector", "U", "0.96OLED_4P_MODULE_JX"),
    ("0.96OLED", "0.96OLED_4P_MODULE_JX", "C9900004566", "connector", "U", "0.96OLED_4P_MODULE_JX"),
    ("OLED", "0.96OLED_4P_MODULE_JX", "C9900004566", "connector", "U", "0.96OLED_4P_MODULE_JX"),
    ("SWD", "HMT-2.54-1*4PM", "C54620387", "connector", "J", "1*4P"),
    ("排针 1x4", "HMT-2.54-1*4PM", "C54620387", "connector", "J", "1*4P"),
    ("排针", "HMT-2.54-1*4PM", "C54620387", "connector", "J", "1*4P"),
    ("HDMI", "HDMI", "", "connector", "J", "HDMI"),
    ("WS2812", "WS2812B", "C9900011976", "led", "D", "WS2812B"),
    ("0402LED", "0402LED", "C9900023982", "led", "D", "LED 0402"),
    ("0402", "0402LED", "C9900023982", "led", "D", "LED 0402"),
    ("绿色 LED", "KT-0603G", "C12624", "led", "D", "KT-0603G"),
    ("绿色LED", "KT-0603G", "C12624", "led", "D", "KT-0603G"),
    ("绿光 LED", "KT-0603G", "C12624", "led", "D", "KT-0603G"),
    ("蓝色 LED", "KT-0603B", "C2288", "led", "D", "KT-0603B"),
    ("蓝色LED", "KT-0603B", "C2288", "led", "D", "KT-0603B"),
    ("黄色 LED", "KT-0603Y", "C2287", "led", "D", "KT-0603Y"),
    ("黄色LED", "KT-0603Y", "C2287", "led", "D", "KT-0603Y"),
    ("红色 LED", "KT-0603R", "C2286", "led", "D", "KT-0603R"),
    ("红色LED", "KT-0603R", "C2286", "led", "D", "KT-0603R"),
    ("LED 0603", "KT-0603R", "C2286", "led", "D", "LED 0603"),
    ("LED", "KT-0603R", "C2286", "led", "D", "LED"),
    ("AO3400", "AO3400A", "C700953", "ic", "Q", "AO3400A"),
    ("MOSFET", "AO3400A", "C700953", "ic", "Q", "AO3400A"),
    ("MOS管", "AO3400A", "C700953", "ic", "Q", "AO3400A"),
    ("SS34", "SS34", "C9900023345", "diode", "D", "SS34"),
    ("肖特基", "SS34", "C9900023345", "diode", "D", "SS34"),
    ("1N4148", "1N4148W", "C2892570", "diode", "D", "1N4148W"),
    ("续流二极管", "1N4148W", "C2892570", "diode", "D", "1N4148W"),
    ("蜂鸣器", "有源蜂鸣器直径9*5.5mm3V", "C9900012728", "passive", "BZ", "蜂鸣器"),
    ("继电器", "HT46F-DC12V-SHAG", "C9900113369", "switch", "K", "继电器"),
    ("按键", "按键", "", "switch", "SW", "按键"),
    ("12MHz", "ABM10AIG-12.000MHZ-4Z-T3", "C1985574", "crystal", "Y", "12MHz"),
    ("晶振", "ABM10AIG-12.000MHZ-4Z-T3", "C1985574", "crystal", "Y", "晶振"),
    ("自恢复保险丝", "SMD1206P075TF/16_C545217", "C545217", "passive", "F", "0.75A自恢复保险丝"),
    ("功率电感", "SWPA5040S470MT", "C86617", "passive", "L", "SWPA5040S470MT"),
    ("47uH", "SWPA5040S470MT", "C86617", "passive", "L", "SWPA5040S470MT"),
    ("电感", "SWPA5040S470MT", "C86617", "passive", "L", "SWPA5040S470MT"),
    ("5.1k", "0603WAF5101T5E", "C23186", "passive", "R", "0603WAF5101T5E"),
    ("4.7k", "0603WAF4701T5E", "C23162", "passive", "R", "0603WAF4701T5E"),
    ("120Ω", "0603WAF1200T5E", "C22787", "passive", "R", "0603WAF1200T5E"),
    ("120欧", "0603WAF1200T5E", "C22787", "passive", "R", "0603WAF1200T5E"),
    ("10k", "0603WAF1002T5E", "C25804", "passive", "R", "0603WAF1002T5E"),
    ("2k", "0603WAF2001T5E", "C22975", "passive", "R", "0603WAF2001T5E"),
    ("1k", "0603WAF1001T5E", "C21190", "passive", "R", "0603WAF1001T5E"),
    ("电阻 0603", "0603WAF1002T5E", "C25804", "passive", "R", "0603WAF1002T5E"),
    ("电阻", "0603WAF1002T5E", "C25804", "passive", "R", "0603WAF1002T5E"),
    ("22pF", "CC0603JRNPO9BN220", "C105620", "passive", "C", "CC0603JRNPO9BN220"),
    ("10uF", "CL10A106KP8NNNC", "C19702", "passive", "C", "CL10A106KP8NNNC"),
    ("10µF", "CL10A106KP8NNNC", "C19702", "passive", "C", "CL10A106KP8NNNC"),
    ("100nF", "CC0603KRX7R9BB104", "C14663", "passive", "C", "CC0603KRX7R9BB104"),
    ("0.1uF", "CC0603KRX7R9BB104", "C14663", "passive", "C", "CC0603KRX7R9BB104"),
    ("电容 0603", "CC0603KRX7R9BB104", "C14663", "passive", "C", "CC0603KRX7R9BB104"),
    ("电容", "CC0603KRX7R9BB104", "C14663", "passive", "C", "CC0603KRX7R9BB104"),
]

_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _parse_int_or_cn(token: str, default: int = 1) -> int:
    t = str(token or "").strip()
    if t.isdigit():
        return int(t)
    return _CN_NUM.get(t, default)


def _next_ref(prefix: str, used: set) -> str:
    idx = 1
    while f"{prefix}{idx}".upper() in used:
        idx += 1
    ref = f"{prefix}{idx}"
    used.add(ref.upper())
    return ref


def _infer_prefix(name: str, role: str) -> str:
    upper = name.upper()
    if role == "led" or "LED" in upper or "WS2812" in upper:
        return "D"
    if role == "diode" or upper in ("SS34", "SS36", "1N4148", "1N4148W") or "肖特基" in name or "二极管" in name:
        return "D"
    if any(k in upper for k in ("AO3400", "DMN6075", "2N7002", "SI2306", "SI2312", "BSS123", "MOS")):
        return "Q"
    if role == "connector":
        return "BT" if "18650" in name else "J"
    if "蜂鸣" in name:
        return "BZ"
    if "继电器" in name:
        return "K"
    if role == "switch":
        return "SW"
    if role == "crystal":
        return "Y"
    if role == "passive":
        if any(k in upper for k in ("CAP", "CC0402", "CC0603", "CC0805", "CC1206", "CC1210", "CL05", "CL10", "CL21", "CL31", "104", "106", "UF", "µF", "NF", "PF")) or "电容" in name:
            return "C"
        if "电感" in name or upper.startswith("IND") or any(k in upper for k in ("SWPA", "CD54", "UH", "MH")):
            return "L"
        if "保险丝" in name or "SMD1206" in upper:
            return "F"
        return "R"
    return "U"


def _mcu_profile_for_comp(mcu_comp: dict) -> dict:
    m_name = f"{mcu_comp.get('name', '')} {mcu_comp.get('keyword', '')}".lower()
    if "esp32-p4" in m_name:
        return {
            "vdd": ["VDDPST", "VDD_HP_0", "VDDA"], "gnd": ["GND"], "en": "CHIP_PU", "xtal": ("XTAL_N", "XTAL_P"),
            "i2c": ("GPIO4", "GPIO5"), "spi": ("GPIO6", "GPIO7", "GPIO8", "GPIO9"),
            "usb": ("GPIO24", "GPIO25"), "uart": ("GPIO37", "GPIO38"), "swd": None,
            "keys": ["GPIO1", "GPIO2", "GPIO3"], "leds": ["GPIO10", "GPIO11", "GPIO12", "GPIO13"],
        }
    if "esp32-s3" in m_name:
        return {
            "vdd": ["3V3"], "gnd": ["GND"], "en": "EN", "xtal": None,
            "i2c": ("IO8", "IO9"), "spi": ("IO12", "IO13", "IO11", "IO10"),
            "usb": ("IO20", "IO19"), "uart": ("TXD0", "RXD0"), "swd": None,
            "keys": ["IO0", "IO1", "IO2"], "leds": ["IO4", "IO5", "IO6", "IO7"],
        }
    if "esp32" in m_name:
        return {
            "vdd": ["VDD", "VDD_SPI"], "gnd": ["EP"], "en": "CHIP_EN", "xtal": ("XTAL_N", "XTAL_P"),
            "i2c": ("GPIO4", "GPIO5"), "spi": ("GPIO6", "GPIO2", "GPIO7", "GPIO10"),
            "usb": ("GPIO19", "GPIO18"), "uart": ("U0TXD", "U0RXD"), "swd": None,
            "keys": ["GPIO9", "GPIO0", "GPIO1"], "leds": ["GPIO8", "GPIO3", "GPIO12", "GPIO13"],
        }
    if "rp2040" in m_name:
        return {
            "vdd": ["VDD"], "gnd": ["GND", "TESTEN"], "core_out": "VREG_VOUT", "core_in": "DVDD",
            "en": "RUN", "xtal": ("XIN", "XOUT"),
            "i2c": ("GPIO4", "GPIO5"), "spi": ("GPIO18", "GPIO16", "GPIO19", "GPIO17"),
            "usb": ("USB_DP", "USB_DM"), "uart": ("GPIO0", "GPIO1"), "swd": ("SWD", "SWCLK"),
            "keys": ["GPIO2", "GPIO3", "GPIO10"], "leds": ["GPIO25", "GPIO6", "GPIO7", "GPIO8"],
        }
    if "nrf52" in m_name:
        return {
            "vdd": ["VDD"], "gnd": ["GND", "VSS"], "en": "RESET", "xtal": ("XC1", "XC2"),
            "i2c": ("P0.26", "P0.27"), "spi": ("P0.15", "P0.14", "P0.13", "P0.12"),
            "usb": None, "uart": ("P0.06", "P0.08"), "swd": ("SWDIO", "SWDCLK"),
            "keys": ["P0.11", "P0.16", "P0.17"], "leds": ["P0.18", "P0.19", "P0.20"],
        }
    if "atmega" in m_name or "arduino" in m_name:
        return {
            "vdd": ["VCC", "AVCC"], "gnd": ["GND"], "en": "RESET", "xtal": ("XTAL1", "XTAL2"),
            "i2c": ("PC4", "PC5"), "spi": ("PB5", "PB4", "PB3", "PB2"),
            "usb": None, "uart": ("PD1", "PD0"), "swd": None,
            "keys": ["PD2", "PD3", "PD4"], "leds": ["PD5", "PD6", "PD7", "PB0"],
        }
    if "stm32" in m_name or "gd32" in m_name:
        return {
            "vdd": ["VDD", "VBAT"], "gnd": ["VSS"], "xtal": ("PD0", "PD1"),
            "i2c": ("PB7", "PB6"), "i2c2": ("PB11", "PB10"), "spi": ("PA5", "PA6", "PA7", "PA4"),
            "usb": ("PA12", "PA11"), "uart": ("PA9", "PA10"), "can": ("PB9", "PB8"), "swd": ("PA13", "PA14"),
            "keys": ["NRST", "BOOT0", "PA0"], "leds": ["PA1", "PA2", "PA3", "PB0", "PB1"],
        }
    return {
        "vdd": ["VDD", "VBAT"], "gnd": ["VSS"], "xtal": ("PD0", "PD1"),
        "i2c": ("PB7", "PB6"), "i2c2": ("PB11", "PB10"), "spi": ("PA5", "PA6", "PA7", "PA4"),
        "usb": ("PA12", "PA11"), "uart": ("PA9", "PA10"), "can": ("PB9", "PB8"), "swd": ("PA13", "PA14"),
        "keys": ["NRST", "BOOT0", "PA0"], "leds": ["PA1", "PA2", "PA3", "PB0", "PB1"],
    }


def _synthesize_rule_nets(wish: Wish) -> None:
    """
    为规则模式解析出的器件生成真实的 Pin-to-Net 引脚连接表，并自动补全基础电力/保护器件：
    - Type-C CC1/CC2 强制 5.1kΩ 下拉到 GND
    - 多电源域严格隔离（24V/12V -> LM2596 -> 5V -> AMS1117/ME6211 -> 3V3）
    - 每个离散 LED 强制串联限流电阻（<=5V 用 1kΩ，>=12V 用 4.7kΩ），杜绝直接跨接电源与地
    - I2C 总线自动配置双 4.7kΩ 上拉电阻，无源晶振自动配置双 22pF 负载电容
    - 每颗 IC 与稳压电源轨配置 100nF 去耦与 10uF 滤波电容；感性负载配续流二极管
    """
    if wish.nets:
        return

    comps = wish.components
    if not comps:
        return

    used_refs = {str(c.get("ref", "")).upper() for c in comps if c.get("ref")}
    lower_raw = wish.raw.lower()

    def find_by_kw(pattern: str) -> List[dict]:
        return [
            c for c in comps
            if re.search(pattern, f"{c.get('name', '')} {c.get('keyword', '')}", re.I)
        ]

    def _add_auto_comp(
        name: str,
        c_number: str,
        keyword: str,
        role: str,
        reason: str,
        fallback: str = "",
    ) -> dict:
        ref = _next_ref(_infer_prefix(name, role), used_refs)
        allocated_passives.add(ref.upper())
        c = {
            "ref": ref,
            "name": name,
            "c_number": c_number,
            "keyword": keyword,
            "quantity": 1,
            "role": role,
            "fallback_name": fallback or name,
            "auto_added": True,
            "auto_added_reason": reason,
        }
        comps.append(c)
        return c

    allocated_passives = set()

    def _claim_resistor(prefer_pattern: str, default_name: str, default_c: str, default_kw: str, reason: str, allow_generic_fallback: bool = True) -> dict:
        for c in comps:
            ref = str(c.get("ref", "")).upper()
            if ref in allocated_passives or not ref.startswith("R") or c.get("auto_added"):
                continue
            blob = f"{c.get('name', '')} {c.get('keyword', '')} {c.get('c_number', '')}".lower()
            if re.search(prefer_pattern, blob, re.I):
                allocated_passives.add(ref)
                return c
        if allow_generic_fallback:
            for c in comps:
                ref = str(c.get("ref", "")).upper()
                if ref in allocated_passives or not ref.startswith("R") or c.get("auto_added"):
                    continue
                blob = f"{c.get('name', '')} {c.get('keyword', '')} {c.get('c_number', '')}".lower()
                if not re.search(r"5\.1k|5101|c23186|4\.7k|4701|c23162|120ω|1200|c22787|2k|2001|c22975", blob, re.I):
                    allocated_passives.add(ref)
                    return c
        return _add_auto_comp(default_name, default_c, default_kw, "passive", reason, fallback=default_name)

    def _claim_cap(prefer_pattern: str, default_name: str, default_c: str, default_kw: str, reason: str, allow_generic_fallback: bool = True) -> dict:
        for c in comps:
            ref = str(c.get("ref", "")).upper()
            if ref in allocated_passives or not ref.startswith("C") or c.get("auto_added"):
                continue
            blob = f"{c.get('name', '')} {c.get('keyword', '')} {c.get('c_number', '')}".lower()
            if re.search(prefer_pattern, blob, re.I):
                allocated_passives.add(ref)
                return c
        if allow_generic_fallback:
            for c in comps:
                ref = str(c.get("ref", "")).upper()
                if ref in allocated_passives or not ref.startswith("C") or c.get("auto_added"):
                    continue
                blob = f"{c.get('name', '')} {c.get('keyword', '')} {c.get('c_number', '')}".lower()
                if not re.search(r"22pf|c105620|bn220|10uf|10µf|106|c19702", blob, re.I):
                    allocated_passives.add(ref)
                    return c
        return _add_auto_comp(default_name, default_c, default_kw, "passive", reason, fallback=default_name)

    def _wire_typec_cc(typec_comps: List[dict], nets: List[dict], gnd_conns: List[dict]) -> None:
        for idx_j, j in enumerate(typec_comps):
            r_cc1 = _claim_resistor(r"5\.1k|5101|c23186", "0603WAF5101T5E", "C23186", "Type-C CC1 5.1kΩ下拉", "Type-C CC1 5.1k pull-down", allow_generic_fallback=False)
            r_cc2 = _claim_resistor(r"5\.1k|5101|c23186", "0603WAF5101T5E", "C23186", "Type-C CC2 5.1kΩ下拉", "Type-C CC2 5.1k pull-down", allow_generic_fallback=False)
            suffix = "" if len(typec_comps) == 1 else f"_{idx_j + 1}"
            nets.append({
                "name": f"USB_CC1{suffix}", "type": "signal",
                "connections": [{"ref": j["ref"], "pin": "CC1"}, {"ref": r_cc1["ref"], "pin": "1"}],
            })
            nets.append({
                "name": f"USB_CC2{suffix}", "type": "signal",
                "connections": [{"ref": j["ref"], "pin": "CC2"}, {"ref": r_cc2["ref"], "pin": "1"}],
            })
            gnd_conns.append({"ref": r_cc1["ref"], "pin": "2"})
            gnd_conns.append({"ref": r_cc2["ref"], "pin": "2"})
            # Type-C 金属外壳屏蔽脚 EH 接地以改善 ESD/EMI 与安装槽孔同网间距
            gnd_conns.append({"ref": j["ref"], "pin": "EH"})

    # ---------- 场景1：NE555 呼吸灯 / 定时器电路 ----------
    ne555_list = find_by_kw(r"ne555|555")
    if ne555_list:
        u555 = ne555_list[0]
        typec_list = find_by_kw(r"type-c|usb-c")
        bat_list = find_by_kw(r"18650|锂电池")
        tp4056_list = find_by_kw(r"tp4056")
        led_list = [c for c in comps if c.get("role") == "led" or re.search(r"led", c.get("name", ""), re.I)]

        if typec_list and bat_list and not tp4056_list and ("充电" in lower_raw or "过充" in lower_raw):
            tp_comp = _add_auto_comp("TP4056-42-ESOP8", "C16581", "TP4056锂电池充电管理", "ic", "Li-ion charging IC")
            tp4056_list = [tp_comp]

        if not led_list:
            led_list.append(_add_auto_comp("KT-0603R", "C2286", "LED 0603", "led", "indicator LED"))

        r1 = _claim_resistor(r"10k|1002|c25804|电阻", "0603WAF1002T5E", "C25804", "10kΩ 定时电阻", "555 timing R1")
        r2 = _claim_resistor(r"10k|1002|c25804|电阻", "0603WAF1002T5E", "C25804", "10kΩ 定时分压电阻", "555 timing R2")
        r3 = _claim_resistor(r"1k|1001|c21190|330|470", "0603WAF1001T5E", "C21190", "1kΩ LED限流电阻", "LED series limiting R", allow_generic_fallback=False)
        c1 = _claim_cap(r"10u|10µ|106|c19702", "CL10A106KP8NNNC", "C19702", "10uF 0603定时电容", "555 timing C1", allow_generic_fallback=False)
        c2 = _claim_cap(r"100n|0\.1u|104|c14663|电容", "CC0603KRX7R9BB104", "C14663", "100nF CONT旁路电容", "555 CONT decoupling")
        c_dec = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF VCC去耦电容", "555 VCC decoupling")
        d1 = led_list[0]

        vcc_conns = [
            {"ref": u555["ref"], "pin": "VCC"},
            {"ref": u555["ref"], "pin": "RESET"},
            {"ref": r1["ref"], "pin": "1"},
            {"ref": c_dec["ref"], "pin": "1"},
        ]
        gnd_conns = [
            {"ref": u555["ref"], "pin": "GND"},
            {"ref": c1["ref"], "pin": "2"},
            {"ref": c2["ref"], "pin": "2"},
            {"ref": c_dec["ref"], "pin": "2"},
            {"ref": d1["ref"], "pin": "K"},
        ]

        nets: List[dict] = []

        if tp4056_list and typec_list:
            tp = tp4056_list[0]
            j1 = typec_list[0]
            r_prog = _claim_resistor(r"2k|2001|c22975|prog", "0603WAF2001T5E", "C22975", "2kΩ PROG充电电阻", "TP4056 PROG R", allow_generic_fallback=False)
            c_vbus = _claim_cap(r"10u|10µ|106|c19702", "CL10A106KP8NNNC", "C19702", "10uF VBUS滤波电容", "VBUS bulk decoupling", allow_generic_fallback=False)
            nets.append({
                "name": "VBUS",
                "type": "power",
                "connections": [
                    {"ref": j1["ref"], "pin": "VBUS"},
                    {"ref": tp["ref"], "pin": "VCC"},
                    {"ref": tp["ref"], "pin": "CE"},
                    {"ref": c_vbus["ref"], "pin": "1"},
                ],
            })
            nets.append({
                "name": "TP_PROG",
                "type": "signal",
                "connections": [{"ref": tp["ref"], "pin": "PROG"}, {"ref": r_prog["ref"], "pin": "1"}],
            })
            vcc_conns.append({"ref": tp["ref"], "pin": "BAT"})
            gnd_conns.extend([
                {"ref": j1["ref"], "pin": "GND"},
                {"ref": tp["ref"], "pin": "GND"},
                {"ref": tp["ref"], "pin": "TEMP"},
                {"ref": tp["ref"], "pin": "EP"},
                {"ref": r_prog["ref"], "pin": "2"},
                {"ref": c_vbus["ref"], "pin": "2"},
            ])
            pwr_name = "VBAT"
        else:
            if typec_list:
                vcc_conns.append({"ref": typec_list[0]["ref"], "pin": "VBUS"})
                gnd_conns.append({"ref": typec_list[0]["ref"], "pin": "GND"})
            pwr_name = "VCC"

        if typec_list:
            _wire_typec_cc(typec_list, nets, gnd_conns)

        if bat_list:
            vcc_conns.append({"ref": bat_list[0]["ref"], "pin": "1"})
            gnd_conns.append({"ref": bat_list[0]["ref"], "pin": "2"})

        for extra_idx, extra_led in enumerate(led_list[1:], start=2):
            r_ex = _claim_resistor(r"1k|1001|c21190", "0603WAF1001T5E", "C21190", "1kΩ LED限流电阻", "LED series limiting R")
            vcc_conns.append({"ref": r_ex["ref"], "pin": "1"})
            gnd_conns.append({"ref": extra_led["ref"], "pin": "K"})
            nets.append({
                "name": f"LED_ANODE_{extra_idx}",
                "type": "signal",
                "connections": [{"ref": r_ex["ref"], "pin": "2"}, {"ref": extra_led["ref"], "pin": "A"}],
            })

        nets.extend([
            {"name": pwr_name, "type": "power", "connections": vcc_conns},
            {"name": "GND", "type": "ground", "connections": gnd_conns},
            {
                "name": "DISCH_NODE", "type": "signal",
                "connections": [{"ref": u555["ref"], "pin": "DISCH"}, {"ref": r1["ref"], "pin": "2"}, {"ref": r2["ref"], "pin": "1"}],
            },
            {
                "name": "TRIG_THRES", "type": "signal",
                "connections": [{"ref": u555["ref"], "pin": "THRES"}, {"ref": u555["ref"], "pin": "TRIG"}, {"ref": r2["ref"], "pin": "2"}, {"ref": c1["ref"], "pin": "1"}],
            },
            {
                "name": "CONT_BYPASS", "type": "signal",
                "connections": [{"ref": u555["ref"], "pin": "CONT"}, {"ref": c2["ref"], "pin": "1"}],
            },
            {
                "name": "LED_DRV", "type": "signal",
                "connections": [{"ref": u555["ref"], "pin": "OUT"}, {"ref": r3["ref"], "pin": "1"}],
            },
            {
                "name": "LED_ANODE", "type": "signal",
                "connections": [{"ref": r3["ref"], "pin": "2"}, {"ref": d1["ref"], "pin": "A"}],
            },
        ])
        wish.nets = [n for n in nets if len(n.get("connections", [])) >= 2]
        wish.pin_connection_table = _build_pin_connection_table(wish.nets)
        return

    # ---------- 场景2：多型号 MCU / 驱动 / 物联网主控板 ----------
    mcu_list = find_by_kw(r"ch32|stm32|gd32|esp32|rp2040|atmega|nrf52")
    ldo_list = find_by_kw(r"me6211|ams1117")
    buck_list = find_by_kw(r"lm2596|xl4015")
    lin_reg_list = find_by_kw(r"l7805|lm7805|7805")
    typec_list = find_by_kw(r"type-c|usb-c")
    fuse_list = find_by_kw(r"保险丝|smd1206")
    ht_list = find_by_kw(r"ht16k33")
    imu_list = find_by_kw(r"lsm6ds3")
    usb_uart_list = find_by_kw(r"ch340|cp2102|ch343|ft232")
    can_list = find_by_kw(r"tja1050|sn65hvd230")
    rs485_list = find_by_kw(r"max485|sp3485|rs485")
    foc_drv_list = find_by_kw(r"drv8301|eg2133|fd6288|ir2104|foc驱动|三相半桥")
    swd_list = find_by_kw(r"swd|1\*4p|hmt-2\.54")
    xtal_list = find_by_kw(r"12mhz|abm10aig|晶振")
    bat_list = find_by_kw(r"18650|锂电池")
    tp4056_list = find_by_kw(r"tp4056")
    oled_list = find_by_kw(r"oled")
    ws_list = find_by_kw(r"ws2812")
    led_list = [c for c in comps if c.get("role") == "led" and "ws2812" not in c.get("name", "").lower()]
    mos_list = find_by_kw(r"ao3400|mosfet|mos管")
    relay_list = find_by_kw(r"继电器|ht46f")
    buzzer_list = find_by_kw(r"蜂鸣器")
    sw_list = [c for c in comps if (c.get("role") == "switch" or str(c.get("ref", "")).upper().startswith("SW")) and "继电器" not in c.get("keyword", "")]

    def _switch_other_pin(sw_comp: dict) -> str:
        """4脚SMD轻触开关(如 C9900024939 / TS-1187A)实测 1-2 与 3-4 内部常短，必须接对角脚 1 与 4；仅显式2脚开关用 2。"""
        blob_s = f"{sw_comp.get('name', '')} {sw_comp.get('keyword', '')} {sw_comp.get('c_number', '')}".upper()
        if re.search(r"\b2P\b|SW[-_]?2P|2PIN|2脚", blob_s):
            return "2"
        return "4"
    diode_list = [c for c in comps if c.get("role") == "diode" or re.search(r"ss34|ss36|1n4148|肖特基|续流", f"{c.get('name', '')} {c.get('keyword', '')}", re.I)]
    ind_list = [c for c in comps if str(c.get("ref", "")).upper().startswith("L") or "电感" in c.get("keyword", "")]

    has_hv = bool(re.search(r"(?<![A-Za-z0-9])(?:24|12)\s*v(?![A-Za-z0-9])|dc12v", lower_raw)) or bool(buck_list) or bool(lin_reg_list) or bool(relay_list)
    hv_name = "24V" if re.search(r"(?<![A-Za-z0-9])24\s*v(?![A-Za-z0-9])", lower_raw) else ("12V" if has_hv else "")
    mcu_3v3_list = [m for m in mcu_list if "atmega" not in f"{m.get('name', '')} {m.get('keyword', '')}".lower()]
    needs_3v3 = bool(mcu_3v3_list or imu_list or swd_list or oled_list or any("sn65hvd230" in c.get("name", "").lower() for c in can_list) or any("sp3485" in c.get("name", "").lower() for c in rs485_list))

    if mcu_list or ldo_list or buck_list or lin_reg_list or ht_list or can_list or rs485_list or foc_drv_list or usb_uart_list or relay_list or mos_list or ws_list or led_list or typec_list:
        nets = []
        hv_conns: List[dict] = []
        vbus_conns: List[dict] = []
        v5_conns: List[dict] = []
        v33_conns: List[dict] = []
        gnd_conns: List[dict] = []

        # 高压输入 (24V / 12V -> 5V Switching Buck 或 7805 线性稳压)
        if hv_name:
            # 若愿望未显式提供电源连接器，自动补 2P 螺丝接线端子作为真实高压输入来源（避免 24V/12V 轨无供电口）
            hv_input_conns = [
                c for c in comps
                if c.get("role") == "connector"
                and not re.search(r"type-c|usb-c|swd|oled|hdmi|18650|锂电池", f"{c.get('name', '')} {c.get('keyword', '')}", re.I)
            ]
            if not hv_input_conns:
                j_pwr = _add_auto_comp("KF301-5.0-2P", "C474881", f"{hv_name}电源输入端子", "connector", f"{hv_name} power input terminal", fallback="KF301-5.0-2P")
                hv_conns.append({"ref": j_pwr["ref"], "pin": "1"})
                gnd_conns.append({"ref": j_pwr["ref"], "pin": "2"})
            else:
                hv_conns.append({"ref": hv_input_conns[0]["ref"], "pin": "1"})
                gnd_conns.append({"ref": hv_input_conns[0]["ref"], "pin": "2"})
            if lin_reg_list and not buck_list:
                u_lin = lin_reg_list[0]
                c_hv = _claim_cap(r"50v|35v|c54916841|c53084452|c46867109", "CC1206X7R50V106KN", "C54916841", "10uF 50V 输入滤波电容", "7805 HV input cap", allow_generic_fallback=False)
                c_5v_bulk = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF 5V输出电容", "7805 output cap")
                hv_conns.extend([{"ref": u_lin["ref"], "pin": "VIN"}, {"ref": c_hv["ref"], "pin": "1"}])
                gnd_conns.extend([{"ref": u_lin["ref"], "pin": "GND"}, {"ref": c_hv["ref"], "pin": "2"}, {"ref": c_5v_bulk["ref"], "pin": "2"}])
                v5_conns.extend([{"ref": u_lin["ref"], "pin": "VOUT"}, {"ref": c_5v_bulk["ref"], "pin": "1"}])
            else:
                if not buck_list:
                    buck_list.append(_add_auto_comp("LM2596S-5.0", "C2980820", "LM2596S-5.0降压", "ic", f"{hv_name}->5V buck converter"))
                u_buck = buck_list[0]
                is_xl4015 = "xl4015" in f"{u_buck.get('name', '')} {u_buck.get('keyword', '')}".lower()
                if ind_list:
                    l_buck = ind_list[0]
                elif hv_name == "24V":
                    l_buck = _add_auto_comp("SWPA8040S470MT", "C83466", "47uH 1.55A功率电感", "passive", "Buck inductor (1.75A Isat)")
                else:
                    l_buck = _add_auto_comp("SWPA5040S470MT", "C86617", "47uH功率电感", "passive", "Buck inductor")
                d_catch = next((d for d in diode_list if any(k in d.get("name", "").lower() for k in ("ss34", "ss36")) or "肖特基" in d.get("keyword", "")), None)
                if not d_catch:
                    if hv_name == "24V":
                        d_catch = _add_auto_comp("SS36", "C9900010124", "SS36 60V肖特基续流二极管", "diode", "Buck catch diode (60V)")
                    else:
                        d_catch = _add_auto_comp("SS34", "C9900023345", "SS34肖特基续流二极管", "diode", "Buck catch diode")
                # 高压输入(12V/24V)严禁使用 10V MLCC (C19702)，强制选用 50V X7R 1206 (C54916841)
                c_hv = _claim_cap(r"50v|35v|c54916841|c53084452|c46867109", "CC1206X7R50V106KN", "C54916841", "10uF 50V 输入滤波电容", "Buck HV input cap", allow_generic_fallback=False)
                c_5v_bulk = _claim_cap(r"10u|10µ|106|c19702", "CL10A106KP8NNNC", "C19702", "10uF 5V输出电容", "Buck output cap", allow_generic_fallback=False)
                hv_conns.extend([{"ref": u_buck["ref"], "pin": "VIN"}, {"ref": c_hv["ref"], "pin": "1"}])
                gnd_conns.extend([
                    {"ref": u_buck["ref"], "pin": "GND"},
                    {"ref": d_catch["ref"], "pin": "A"},
                    {"ref": c_hv["ref"], "pin": "2"},
                    {"ref": c_5v_bulk["ref"], "pin": "2"},
                ])
                if not is_xl4015:
                    gnd_conns.append({"ref": u_buck["ref"], "pin": "ON_OFF"})
                nets.append({
                    "name": "BUCK_SW", "type": "signal",
                    "connections": [
                        {"ref": u_buck["ref"], "pin": "SW" if is_xl4015 else "OUTPUT"},
                        {"ref": d_catch["ref"], "pin": "K"},
                        {"ref": l_buck["ref"], "pin": "1"},
                    ],
                })
                v5_conns.extend([
                    {"ref": l_buck["ref"], "pin": "2"},
                    {"ref": u_buck["ref"], "pin": "FB"},
                    {"ref": c_5v_bulk["ref"], "pin": "1"},
                ])

        if typec_list:
            j1 = typec_list[0]
            gnd_conns.append({"ref": j1["ref"], "pin": "GND"})
            _wire_typec_cc(typec_list, nets, gnd_conns)
            if fuse_list:
                vbus_conns.extend([{"ref": j1["ref"], "pin": "VBUS"}, {"ref": fuse_list[0]["ref"], "pin": "1"}])
                v5_conns.append({"ref": fuse_list[0]["ref"], "pin": "2"})
            else:
                v5_conns.append({"ref": j1["ref"], "pin": "VBUS"})

        if bat_list and tp4056_list and typec_list:
            tp = tp4056_list[0]
            r_prog = _claim_resistor(r"2k|2001|c22975|prog", "0603WAF2001T5E", "C22975", "2kΩ PROG充电电阻", "TP4056 PROG R")
            v5_conns.extend([{"ref": tp["ref"], "pin": "VCC"}, {"ref": tp["ref"], "pin": "CE"}])
            gnd_conns.extend([
                {"ref": tp["ref"], "pin": "GND"},
                {"ref": tp["ref"], "pin": "TEMP"},
                {"ref": tp["ref"], "pin": "EP"},
                {"ref": r_prog["ref"], "pin": "2"},
                {"ref": bat_list[0]["ref"], "pin": "2"},
            ])
            nets.append({"name": "TP_PROG", "type": "signal", "connections": [{"ref": tp["ref"], "pin": "PROG"}, {"ref": r_prog["ref"], "pin": "1"}]})
            nets.append({"name": "VBAT", "type": "power", "connections": [{"ref": tp["ref"], "pin": "BAT"}, {"ref": bat_list[0]["ref"], "pin": "1"}]})
        elif bat_list and not v5_conns and not hv_conns:
            v5_conns.append({"ref": bat_list[0]["ref"], "pin": "1"})
            gnd_conns.append({"ref": bat_list[0]["ref"], "pin": "2"})

        if needs_3v3 and (v5_conns or typec_list or buck_list) and not ldo_list:
            ldo_list.append(_add_auto_comp("AMS1117-3.3", "C2891839", "AMS1117-3.3稳压", "ic", "5V->3V3 LDO isolation"))

        if ldo_list:
            ldo = ldo_list[0]
            ldo_name = ldo.get("name", "").lower()
            v5_conns.append({"ref": ldo["ref"], "pin": "VIN"})
            if "me6211" in ldo_name:
                v5_conns.append({"ref": ldo["ref"], "pin": "CE"})
                gnd_conns.append({"ref": ldo["ref"], "pin": "VSS"})
            else:
                gnd_conns.append({"ref": ldo["ref"], "pin": "GND"})
            v33_conns.append({"ref": ldo["ref"], "pin": "VOUT"})
            c_ldo_in = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF LDO输入去耦", "LDO VIN decoupling")
            c_ldo_out = _claim_cap(r"10u|10µ|106|c19702", "CL10A106KP8NNNC", "C19702", "10uF 3V3输出稳压电容", "3V3 output bulk cap", allow_generic_fallback=False)
            v5_conns.append({"ref": c_ldo_in["ref"], "pin": "1"})
            v33_conns.append({"ref": c_ldo_out["ref"], "pin": "1"})
            gnd_conns.extend([{"ref": c_ldo_in["ref"], "pin": "2"}, {"ref": c_ldo_out["ref"], "pin": "2"}])

        for ht in ht_list:
            v5_conns.append({"ref": ht["ref"], "pin": "VDD"})
            gnd_conns.append({"ref": ht["ref"], "pin": "VSS"})
            c_ht = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF HT16K33去耦电容", "HT16K33 decoupling")
            v5_conns.append({"ref": c_ht["ref"], "pin": "1"})
            gnd_conns.append({"ref": c_ht["ref"], "pin": "2"})

        for u_uart in usb_uart_list:
            pwr_u = v5_conns if (v5_conns or typec_list) else v33_conns
            pwr_u.append({"ref": u_uart["ref"], "pin": "VCC"})
            gnd_conns.append({"ref": u_uart["ref"], "pin": "GND"})
            c_uart = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF CH340去耦电容", "CH340 decoupling")
            pwr_u.append({"ref": c_uart["ref"], "pin": "1"})
            gnd_conns.append({"ref": c_uart["ref"], "pin": "2"})
            if pwr_u is v5_conns:
                c_v3 = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF CH340 V3电容", "CH340 V3 bypass")
                gnd_conns.append({"ref": c_v3["ref"], "pin": "2"})
                nets.append({"name": "CH340_V3", "type": "signal", "connections": [{"ref": u_uart["ref"], "pin": "V3"}, {"ref": c_v3["ref"], "pin": "1"}]})
            else:
                v33_conns.append({"ref": u_uart["ref"], "pin": "V3"})

        for ws in ws_list:
            (v5_conns if (v5_conns or typec_list) else v33_conns).append({"ref": ws["ref"], "pin": "VDD"})
            gnd_conns.append({"ref": ws["ref"], "pin": "GND"})
        if ws_list:
            c_ws = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF WS2812去耦电容", "WS2812 decoupling")
            (v5_conns if (v5_conns or typec_list) else v33_conns).append({"ref": c_ws["ref"], "pin": "1"})
            gnd_conns.append({"ref": c_ws["ref"], "pin": "2"})

        for can_ic in can_list:
            is_33_can = "sn65hvd230" in can_ic.get("name", "").lower()
            can_pwr = v33_conns if is_33_can else (v5_conns if (v5_conns or typec_list) else v33_conns)
            can_pwr.append({"ref": can_ic["ref"], "pin": "VCC"})
            gnd_conns.append({"ref": can_ic["ref"], "pin": "GND"})
            gnd_conns.append({"ref": can_ic["ref"], "pin": "RS" if is_33_can else "S"})
            c_can = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF CAN去耦电容", "CAN decoupling")
            can_pwr.append({"ref": c_can["ref"], "pin": "1"})
            gnd_conns.append({"ref": c_can["ref"], "pin": "2"})
            r_term = _claim_resistor(r"120ω|120欧|1200|c22787", "0603WAF1200T5E", "C22787", "120Ω CAN终端电阻", "CAN 120R termination", allow_generic_fallback=False)
            nets.append({"name": "CANH", "type": "signal", "connections": [{"ref": can_ic["ref"], "pin": "CANH"}, {"ref": r_term["ref"], "pin": "1"}]})
            nets.append({"name": "CANL", "type": "signal", "connections": [{"ref": can_ic["ref"], "pin": "CANL"}, {"ref": r_term["ref"], "pin": "2"}]})

        for r485 in rs485_list:
            is_33_485 = "sp3485" in r485.get("name", "").lower()
            p485 = v33_conns if (is_33_485 and v33_conns) else (v5_conns if (v5_conns or typec_list or buck_list) else v33_conns)
            p485.append({"ref": r485["ref"], "pin": "VCC"})
            gnd_conns.append({"ref": r485["ref"], "pin": "GND"})
            c_485 = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF RS485去耦电容", "RS485 decoupling")
            p485.append({"ref": c_485["ref"], "pin": "1"})
            gnd_conns.append({"ref": c_485["ref"], "pin": "2"})
            r_485_term = _claim_resistor(r"120ω|120欧|1200|c22787", "0603WAF1200T5E", "C22787", "120Ω RS485终端电阻", "RS485 120R termination", allow_generic_fallback=False)
            nets.append({"name": "RS485_A", "type": "signal", "connections": [{"ref": r485["ref"], "pin": "A"}, {"ref": r_485_term["ref"], "pin": "1"}]})
            nets.append({"name": "RS485_B", "type": "signal", "connections": [{"ref": r485["ref"], "pin": "B"}, {"ref": r_485_term["ref"], "pin": "2"}]})

        if foc_drv_list and not mcu_list:
            mcu_foc = _add_auto_comp("STM32F103C8T6", "C8734", "STM32F103C8T6主控", "ic", "FOC controller MCU")
            mcu_list.append(mcu_foc)
            mcu_3v3_list.append(mcu_foc)
            needs_3v3 = True
            if not ldo_list:
                ldo_list.append(_add_auto_comp("AMS1117-3.3", "C2891839", "AMS1117-3.3稳压", "ic", "5V->3V3 LDO for FOC MCU"))
                ldo = ldo_list[-1]
                v5_conns.append({"ref": ldo["ref"], "pin": "VIN"})
                gnd_conns.append({"ref": ldo["ref"], "pin": "GND"})
                v33_conns.append({"ref": ldo["ref"], "pin": "VOUT"})
                c_ldo_in = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF LDO输入去耦", "LDO VIN decoupling")
                c_ldo_out = _claim_cap(r"10u|10µ|106|c19702", "CL10A106KP8NNNC", "C19702", "10uF 3V3输出稳压电容", "3V3 output bulk cap", allow_generic_fallback=False)
                v5_conns.append({"ref": c_ldo_in["ref"], "pin": "1"})
                v33_conns.append({"ref": c_ldo_out["ref"], "pin": "1"})
                gnd_conns.extend([{"ref": c_ldo_in["ref"], "pin": "2"}, {"ref": c_ldo_out["ref"], "pin": "2"}])

        for idx_fdrv, fdrv in enumerate(foc_drv_list):
            is_drv8301 = "drv8301" in fdrv.get("name", "").lower()
            fpwr = hv_conns if hv_conns else (v5_conns if v5_conns else v33_conns)
            fpwr.append({"ref": fdrv["ref"], "pin": "PVDD" if is_drv8301 else "VCC"})
            gnd_conns.append({"ref": fdrv["ref"], "pin": "GND"})
            c_foc_bulk = (
                _claim_cap(r"50v|35v|c54916841|c53084452|c46867109", "CC1206X7R50V106KN", "C54916841", "10uF 50V 栅极驱动储能电容", "Driver HV bulk cap", allow_generic_fallback=False)
                if hv_conns
                else _claim_cap(r"10u|10µ|106|c19702", "CL10A106KP8NNNC", "C19702", "10uF 栅极驱动储能电容", "Driver bulk cap", allow_generic_fallback=False)
            )
            c_foc_dec = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF 驱动去耦电容", "Driver decoupling cap")
            fpwr.extend([{"ref": c_foc_bulk["ref"], "pin": "1"}, {"ref": c_foc_dec["ref"], "pin": "1"}])
            gnd_conns.extend([{"ref": c_foc_bulk["ref"], "pin": "2"}, {"ref": c_foc_dec["ref"], "pin": "2"}])
            if is_drv8301:
                # DRV8301 物理电压域隔离：VDD-SPI 接 3V3（与 STM32 SPI 逻辑电平一致），
                # GVDD(11V)/AVDD(6.5V)/DVDD(3.3V) 均为内部稳压输出脚，只能接本地退耦电容到 GND，严禁并入 24V
                # GVDD 达 11V，必须选用 50V X7R (C54916841) 而非 10V C19702
                spi_pwr = v33_conns if (needs_3v3 or v33_conns) else v5_conns
                spi_pwr.append({"ref": fdrv["ref"], "pin": "VDD-SPI"})
                sfx = "" if len(foc_drv_list) == 1 else f"_{idx_fdrv + 1}"
                c_spi = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF DRV8301 VDD-SPI去耦", "DRV8301 VDD-SPI decoupling")
                spi_pwr.append({"ref": c_spi["ref"], "pin": "1"})
                c_gvdd = _claim_cap(r"50v|35v|c54916841|c53084452|c46867109", "CC1206X7R50V106KN", "C54916841", "10uF 50V DRV8301 GVDD去耦", "DRV8301 GVDD reg cap", allow_generic_fallback=False)
                c_avdd = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF DRV8301 AVDD去耦", "DRV8301 AVDD reg cap")
                c_dvdd = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF DRV8301 DVDD去耦", "DRV8301 DVDD reg cap")
                gnd_conns.extend([
                    {"ref": c_spi["ref"], "pin": "2"},
                    {"ref": c_gvdd["ref"], "pin": "2"},
                    {"ref": c_avdd["ref"], "pin": "2"},
                    {"ref": c_dvdd["ref"], "pin": "2"},
                ])
                nets.extend([
                    {"name": f"DRV_GVDD{sfx}", "type": "signal", "connections": [{"ref": fdrv["ref"], "pin": "GVDD"}, {"ref": c_gvdd["ref"], "pin": "1"}]},
                    {"name": f"DRV_AVDD{sfx}", "type": "signal", "connections": [{"ref": fdrv["ref"], "pin": "AVDD"}, {"ref": c_avdd["ref"], "pin": "1"}]},
                    {"name": f"DRV_DVDD{sfx}", "type": "signal", "connections": [{"ref": fdrv["ref"], "pin": "DVDD"}, {"ref": c_dvdd["ref"], "pin": "1"}]},
                ])

        primary_mcu = mcu_list[0] if mcu_list else None
        primary_prof = _mcu_profile_for_comp(primary_mcu) if primary_mcu else {}
        used_mcu_pins: set = set()

        def _alloc_mcu_pin(candidates: List[str]) -> str:
            if not primary_mcu:
                return ""
            m_u = str(primary_mcu["ref"]).upper()
            currently_used = set(used_mcu_pins)
            for nn in nets:
                for cn in (nn.get("connections") or []):
                    if str(cn.get("ref", "")).upper() == m_u:
                        currently_used.add(str(cn.get("pin", "")).strip().upper())
            for cand in candidates:
                if cand and cand.upper() not in currently_used:
                    used_mcu_pins.add(cand.upper())
                    return cand
            return ""
        for mcu in mcu_list:
            prof = _mcu_profile_for_comp(mcu)
            mcu_pwr_target = v5_conns if ("atmega" in f"{mcu.get('name', '')} {mcu.get('keyword', '')}".lower() and (v5_conns or typec_list or not needs_3v3)) else (v33_conns if needs_3v3 else (v5_conns if (v5_conns or typec_list or not hv_name) else hv_conns))
            for vp in prof["vdd"]:
                mcu_pwr_target.append({"ref": mcu["ref"], "pin": vp})
            for gp in prof["gnd"]:
                gnd_conns.append({"ref": mcu["ref"], "pin": gp})
            c_mcu = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF MCU去耦电容", "MCU VDD decoupling")
            mcu_pwr_target.append({"ref": c_mcu["ref"], "pin": "1"})
            gnd_conns.append({"ref": c_mcu["ref"], "pin": "2"})
            # ST AN2586 §2.1: STM32F1/F4、GD32F1/F3 (LQFP多电源脚) 每组 VDD/VDDA 需独立 100nF 去耦电容（共 4 颗）
            mcu_blob_v8 = f"{mcu.get('name', '')} {mcu.get('keyword', '')}".lower()
            if re.search(r"stm32f1|stm32f4|gd32f1|gd32f3", mcu_blob_v8):
                for idx_d in range(3):
                    c_extra = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", f"100nF MCU去耦电容#{idx_d + 2}", "MCU VDD/VDDA per-pin decoupling")
                    mcu_pwr_target.append({"ref": c_extra["ref"], "pin": "1"})
                    gnd_conns.append({"ref": c_extra["ref"], "pin": "2"})
            if prof.get("core_out") and prof.get("core_in"):
                c_core = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF RP2040 1V1电容", "RP2040 1V1 core cap")
                gnd_conns.append({"ref": c_core["ref"], "pin": "2"})
                nets.append({
                    "name": "1V1_CORE", "type": "power",
                    "connections": [
                        {"ref": mcu["ref"], "pin": prof["core_out"]},
                        {"ref": mcu["ref"], "pin": prof["core_in"]},
                        {"ref": c_core["ref"], "pin": "1"},
                    ],
                })
            if prof.get("en"):
                r_en = _claim_resistor(r"10k|1002|c25804", "0603WAF1002T5E", "C25804", "10kΩ EN上拉电阻", "MCU EN pull-up")
                mcu_pwr_target.append({"ref": r_en["ref"], "pin": "1"})
                nets.append({
                    "name": f"{mcu['ref']}_EN", "type": "signal",
                    "connections": [{"ref": mcu["ref"], "pin": prof["en"]}, {"ref": r_en["ref"], "pin": "2"}],
                })

        for imu in imu_list:
            v33_conns.extend([{"ref": imu["ref"], "pin": "VDD"}, {"ref": imu["ref"], "pin": "VDDIO"}])
            # ST LSM6DS3TR-C 手册：SPI 模式下未使用的 SDx/SCx 辅助引脚建议固定到 GND 防浮空漏电
            gnd_conns.extend([
                {"ref": imu["ref"], "pin": "GND"},
                {"ref": imu["ref"], "pin": "SDx"},
                {"ref": imu["ref"], "pin": "SCx"},
            ])
            c_imu = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF IMU去耦电容", "IMU decoupling")
            v33_conns.append({"ref": c_imu["ref"], "pin": "1"})
            gnd_conns.append({"ref": c_imu["ref"], "pin": "2"})

        i2c_oleds = [o for o in oled_list if "7p" not in o.get("name", "").lower() and "1.30" not in o.get("name", "").lower()]
        spi_oleds = [o for o in oled_list if o not in i2c_oleds]

        for oled in oled_list:
            v33_conns.append({"ref": oled["ref"], "pin": "VCC"})
            gnd_conns.append({"ref": oled["ref"], "pin": "GND"})

        for swd in swd_list:
            v33_conns.append({"ref": swd["ref"], "pin": "1"})
            gnd_conns.append({"ref": swd["ref"], "pin": "4"})

        # 按键另一脚在下方 key_pins 循环内按真实电平语义与4脚对角防短接规则接线（BOOT* 拉高至 3V3，NRST/GPIO 接 GND）
        if not primary_mcu:
            for sw in sw_list:
                gnd_conns.append({"ref": sw["ref"], "pin": _switch_other_pin(sw)})

        i2c_pull_conns = v5_conns if (ht_list or "上拉接 5v" in lower_raw or "上拉接5v" in lower_raw) and (v5_conns or typec_list) else v33_conns
        if primary_mcu and (ht_list or i2c_oleds):
            sda_pin, scl_pin = primary_prof["i2c"]
            used_mcu_pins.update({sda_pin.upper(), scl_pin.upper()})
            # 两颗及以上 HT16K33A 时若 MCU 具备第二路 I2C，各走一路独立 I2C 并各自配 5V 4.7kΩ 上拉，彻底消除 0x70 地址冲突
            split_dual_i2c = len(ht_list) >= 2 and bool(primary_prof.get("i2c2"))
            ht_bus1 = ht_list[:1] if split_dual_i2c else ht_list
            ht_bus2 = ht_list[1:] if split_dual_i2c else []

            sda_conns = [{"ref": primary_mcu["ref"], "pin": sda_pin}] + [{"ref": h["ref"], "pin": "SDA"} for h in ht_bus1] + [{"ref": o["ref"], "pin": "SDA"} for o in i2c_oleds]
            scl_conns = [{"ref": primary_mcu["ref"], "pin": scl_pin}] + [{"ref": h["ref"], "pin": "SCL"} for h in ht_bus1] + [{"ref": o["ref"], "pin": "SCL"} for o in i2c_oleds]
            r_sda = _claim_resistor(r"4\.7k|4701|c23162", "0603WAF4701T5E", "C23162", "4.7kΩ I2C SDA上拉电阻", "I2C SDA 4.7k pull-up", allow_generic_fallback=False)
            r_scl = _claim_resistor(r"4\.7k|4701|c23162", "0603WAF4701T5E", "C23162", "4.7kΩ I2C SCL上拉电阻", "I2C SCL 4.7k pull-up", allow_generic_fallback=False)
            i2c_pull_conns.extend([{"ref": r_sda["ref"], "pin": "1"}, {"ref": r_scl["ref"], "pin": "1"}])
            sda_conns.append({"ref": r_sda["ref"], "pin": "2"})
            scl_conns.append({"ref": r_scl["ref"], "pin": "2"})
            nets.append({"name": "I2C_SDA", "type": "signal", "connections": sda_conns})
            nets.append({"name": "I2C_SCL", "type": "signal", "connections": scl_conns})

            if ht_bus2:
                sda2_pin, scl2_pin = primary_prof["i2c2"]
                used_mcu_pins.update({sda2_pin.upper(), scl2_pin.upper()})
                sda2_conns = [{"ref": primary_mcu["ref"], "pin": sda2_pin}] + [{"ref": h["ref"], "pin": "SDA"} for h in ht_bus2]
                scl2_conns = [{"ref": primary_mcu["ref"], "pin": scl2_pin}] + [{"ref": h["ref"], "pin": "SCL"} for h in ht_bus2]
                r_sda2 = _claim_resistor(r"4\.7k|4701|c23162", "0603WAF4701T5E", "C23162", "4.7kΩ I2C2 SDA上拉电阻", "I2C2 SDA 4.7k pull-up", allow_generic_fallback=False)
                r_scl2 = _claim_resistor(r"4\.7k|4701|c23162", "0603WAF4701T5E", "C23162", "4.7kΩ I2C2 SCL上拉电阻", "I2C2 SCL 4.7k pull-up", allow_generic_fallback=False)
                i2c_pull_conns.extend([{"ref": r_sda2["ref"], "pin": "1"}, {"ref": r_scl2["ref"], "pin": "1"}])
                sda2_conns.append({"ref": r_sda2["ref"], "pin": "2"})
                scl2_conns.append({"ref": r_scl2["ref"], "pin": "2"})
                nets.append({"name": "I2C2_SDA", "type": "signal", "connections": sda2_conns})
                nets.append({"name": "I2C2_SCL", "type": "signal", "connections": scl2_conns})

        if primary_mcu and (imu_list or spi_oleds):
            sck_p, miso_p, mosi_p, cs_p = primary_prof["spi"]
            sck_conns = [{"ref": primary_mcu["ref"], "pin": sck_p}] + [{"ref": im["ref"], "pin": "SCL"} for im in imu_list] + [{"ref": o["ref"], "pin": "CLK"} for o in spi_oleds]
            mosi_conns = [{"ref": primary_mcu["ref"], "pin": mosi_p}] + [{"ref": im["ref"], "pin": "SDA"} for im in imu_list] + [{"ref": o["ref"], "pin": "MOSI"} for o in spi_oleds]
            nets.extend([
                {"name": "SPI_SCK", "type": "signal", "connections": sck_conns},
                {"name": "SPI_MOSI", "type": "signal", "connections": mosi_conns},
            ])
            if imu_list:
                imu = imu_list[0]
                nets.extend([
                    {"name": "SPI_MISO", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": miso_p}, {"ref": imu["ref"], "pin": "SDO"}]},
                    {"name": "SPI_CS", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": cs_p}, {"ref": imu["ref"], "pin": "CS"}]},
                ])
            if spi_oleds:
                so = spi_oleds[0]
                cs_net_pin = cs_p if not imu_list else primary_prof["leds"][-1]
                nets.append({"name": "OLED_CS", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": cs_net_pin}, {"ref": so["ref"], "pin": "CS"}]})

        if primary_mcu and foc_drv_list:
            sck_f, miso_f, mosi_f, cs_f = primary_prof["spi"]
            for idx_f, fdrv in enumerate(foc_drv_list):
                en_pin = _alloc_mcu_pin(primary_prof.get("leds") or [])
                nets.extend([
                    {"name": "FOC_SCLK", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": sck_f}, {"ref": fdrv["ref"], "pin": "SCLK"}]},
                    {"name": "FOC_SDI", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": mosi_f}, {"ref": fdrv["ref"], "pin": "SDI"}]},
                    {"name": "FOC_SDO", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": miso_f}, {"ref": fdrv["ref"], "pin": "SDO"}]},
                    {"name": "FOC_SCS", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": cs_f}, {"ref": fdrv["ref"], "pin": "NSCS"}]},
                ])
                if en_pin:
                    nets.append({"name": f"FOC_EN_{idx_f + 1}", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": en_pin}, {"ref": fdrv["ref"], "pin": "EN-GATE"}]})

        hdmi_list = find_by_kw(r"hdmi")
        if hdmi_list:
            for hm in hdmi_list:
                (v5_conns if (v5_conns or typec_list) else v33_conns).append({"ref": hm["ref"], "pin": "+5VPower"})
                gnd_conns.append({"ref": hm["ref"], "pin": "DDC/CECGround"})
            if primary_mcu and not (ht_list or i2c_oleds):
                sda_h, scl_h = primary_prof["i2c"]
                r_hsda = _claim_resistor(r"4\.7k|4701|c23162", "0603WAF4701T5E", "C23162", "4.7kΩ HDMI DDC SDA上拉", "HDMI DDC SDA pull-up", allow_generic_fallback=False)
                r_hscl = _claim_resistor(r"4\.7k|4701|c23162", "0603WAF4701T5E", "C23162", "4.7kΩ HDMI DDC SCL上拉", "HDMI DDC SCL pull-up", allow_generic_fallback=False)
                i2c_pull_conns.extend([{"ref": r_hsda["ref"], "pin": "1"}, {"ref": r_hscl["ref"], "pin": "1"}])
                nets.extend([
                    {"name": "I2C_SDA", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": sda_h}, {"ref": r_hsda["ref"], "pin": "2"}] + [{"ref": hm["ref"], "pin": "SDA"} for hm in hdmi_list]},
                    {"name": "I2C_SCL", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": scl_h}, {"ref": r_hscl["ref"], "pin": "2"}] + [{"ref": hm["ref"], "pin": "SCL"} for hm in hdmi_list]},
                ])

        if primary_mcu and xtal_list and primary_prof.get("xtal"):
            xt = xtal_list[0]
            xin_p, xout_p = primary_prof["xtal"]
            c_xt1 = _claim_cap(r"22pf|bn220|c105620", "CC0603JRNPO9BN220", "C105620", "22pF 晶振负载电容", "Crystal load cap 1", allow_generic_fallback=False)
            c_xt2 = _claim_cap(r"22pf|bn220|c105620", "CC0603JRNPO9BN220", "C105620", "22pF 晶振负载电容", "Crystal load cap 2", allow_generic_fallback=False)
            gnd_conns.extend([{"ref": xt["ref"], "pin": "2"}, {"ref": xt["ref"], "pin": "4"}, {"ref": c_xt1["ref"], "pin": "2"}, {"ref": c_xt2["ref"], "pin": "2"}])
            nets.extend([
                {"name": "HSE_IN", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": xin_p}, {"ref": xt["ref"], "pin": "1"}, {"ref": c_xt1["ref"], "pin": "1"}]},
                {"name": "HSE_OUT", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": xout_p}, {"ref": xt["ref"], "pin": "3"}, {"ref": c_xt2["ref"], "pin": "1"}]},
            ])

        if typec_list and usb_uart_list:
            j1 = typec_list[0]
            u_uart = usb_uart_list[0]
            nets.extend([
                {"name": "USB_DP", "type": "signal", "connections": [{"ref": u_uart["ref"], "pin": "DP"}, {"ref": j1["ref"], "pin": "A6"}, {"ref": j1["ref"], "pin": "B6"}]},
                {"name": "USB_DM", "type": "signal", "connections": [{"ref": u_uart["ref"], "pin": "DM"}, {"ref": j1["ref"], "pin": "A7"}, {"ref": j1["ref"], "pin": "B7"}]},
            ])
            if primary_mcu:
                tx_p, rx_p = primary_prof["uart"]
                nets.extend([
                    {"name": "UART_TX", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": tx_p}, {"ref": u_uart["ref"], "pin": "RXD"}]},
                    {"name": "UART_RX", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": rx_p}, {"ref": u_uart["ref"], "pin": "TXD"}]},
                ])
        elif primary_mcu and typec_list and primary_prof.get("usb"):
            j1 = typec_list[0]
            dp_p, dm_p = primary_prof["usb"]
            nets.extend([
                {"name": "USB_DP", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": dp_p}, {"ref": j1["ref"], "pin": "A6"}, {"ref": j1["ref"], "pin": "B6"}]},
                {"name": "USB_DM", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": dm_p}, {"ref": j1["ref"], "pin": "A7"}, {"ref": j1["ref"], "pin": "B7"}]},
            ])

        if primary_mcu and can_list:
            can_ic = can_list[0]
            tx_c, rx_c = primary_prof.get("can") or primary_prof["uart"]
            is_ti = "sn65hvd230" in can_ic.get("name", "").lower()
            nets.extend([
                {"name": "CAN_TX", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": tx_c}, {"ref": can_ic["ref"], "pin": "D" if is_ti else "TXD"}]},
                {"name": "CAN_RX", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": rx_c}, {"ref": can_ic["ref"], "pin": "R" if is_ti else "RXD"}]},
            ])

        if primary_mcu and rs485_list and primary_prof.get("uart"):
            r485 = rs485_list[0]
            tx_u, rx_u = primary_prof["uart"]
            nets.extend([
                {"name": "RS485_TX", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": tx_u}, {"ref": r485["ref"], "pin": "DI"}]},
                {"name": "RS485_RX", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": rx_u}, {"ref": r485["ref"], "pin": "RO"}]},
            ])
            de_pin = _alloc_mcu_pin(primary_prof.get("leds") or primary_prof.get("keys") or [])
            if de_pin:
                nets.append({
                    "name": "RS485_DE", "type": "signal",
                    "connections": [{"ref": primary_mcu["ref"], "pin": de_pin}, {"ref": r485["ref"], "pin": "DE"}, {"ref": r485["ref"], "pin": "RE"}],
                })

        if primary_mcu and sw_list:
            key_pins = primary_prof["keys"]
            is_5v_mcu = "atmega" in f"{primary_mcu.get('name', '')} {primary_mcu.get('keyword', '')}".lower() and (v5_conns or typec_list or not needs_3v3)
            key_pull_rail = v5_conns if is_5v_mcu else (v33_conns if needs_3v3 else (v5_conns if (v5_conns or typec_list or not hv_name) else hv_conns))
            for sw_idx, sw in enumerate(sw_list):
                sw_pin_b = _switch_other_pin(sw)
                kp = _alloc_mcu_pin(key_pins) if sw_idx < len(key_pins) else ""
                if not kp:
                    gnd_conns.append({"ref": sw["ref"], "pin": sw_pin_b})
                    continue
                is_boot = kp.upper().startswith("BOOT")
                key_conns = [{"ref": primary_mcu["ref"], "pin": kp}, {"ref": sw["ref"], "pin": "1"}]
                if is_boot:
                    # STM32/CH32/GD32 BOOT0 为高电平进 ISP：按键必须拉高至 3V3，同时必配 10kΩ 下拉电阻到 GND
                    key_pull_rail.append({"ref": sw["ref"], "pin": sw_pin_b})
                    r_boot = _claim_resistor(r"10k|1002|c25804", "0603WAF1002T5E", "C25804", "10kΩ BOOT0下拉电阻", "MCU BOOT0 pull-down", allow_generic_fallback=False)
                    key_conns.append({"ref": r_boot["ref"], "pin": "2"})
                    gnd_conns.append({"ref": r_boot["ref"], "pin": "1"})
                else:
                    # NRST / 普通 GPIO 按键低电平有效：按键接 GND；复用用户显式空闲 10kΩ 上拉到电源轨
                    gnd_conns.append({"ref": sw["ref"], "pin": sw_pin_b})
                    spare_10k = next(
                        (
                            c for c in comps
                            if str(c.get("ref", "")).upper() not in allocated_passives
                            and str(c.get("ref", "")).upper().startswith("R")
                            and not c.get("auto_added")
                            and re.search(r"10k|1002|c25804", f"{c.get('name', '')} {c.get('keyword', '')} {c.get('c_number', '')}", re.I)
                        ),
                        None,
                    )
                    if spare_10k:
                        allocated_passives.add(str(spare_10k["ref"]).upper())
                        key_conns.append({"ref": spare_10k["ref"], "pin": "2"})
                        key_pull_rail.append({"ref": spare_10k["ref"], "pin": "1"})
                    if str(kp).upper() == "NRST" and primary_mcu and re.search(r"stm32|ch32|gd32", f"{primary_mcu.get('name', '')} {primary_mcu.get('keyword', '')}", re.I):
                        c_nrst = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", "100nF NRST上电复位电容", "MCU NRST POR cap")
                        key_conns.append({"ref": c_nrst["ref"], "pin": "1"})
                        gnd_conns.append({"ref": c_nrst["ref"], "pin": "2"})
                nets.append({
                    "name": f"KEY_{kp}", "type": "signal",
                    "connections": key_conns,
                })

        if primary_mcu and swd_list and primary_prof.get("swd"):
            swd_p, swc_p = primary_prof["swd"]
            nets.extend([
                {"name": "SWDIO", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": swd_p}, {"ref": swd_list[0]["ref"], "pin": "2"}]},
                {"name": "SWCLK", "type": "signal", "connections": [{"ref": primary_mcu["ref"], "pin": swc_p}, {"ref": swd_list[0]["ref"], "pin": "3"}]},
            ])

        if ws_list and primary_mcu:
            ws_pin = _alloc_mcu_pin(primary_prof.get("leds") or [])
            if ws_pin:
                prev_ref, prev_pin = primary_mcu["ref"], ws_pin
                for idx_w, ws in enumerate(ws_list):
                    nets.append({
                        "name": "WS2812_DIN" if idx_w == 0 else f"WS2812_D{idx_w}",
                        "type": "signal",
                        "connections": [{"ref": prev_ref, "pin": prev_pin}, {"ref": ws["ref"], "pin": "4"}],
                    })
                    prev_ref, prev_pin = ws["ref"], "2"

        # HT16K33A LED 矩阵拓扑合成：每颗 HT16K33A 提供 16×ROW(阳极) × 8×COM(阴极) = 128 像素
        # 两颗芯片合驱 32×8 = 256 颗 0402LED（48 条矩阵网、560 条引脚连接进入 pin_connection_table 由 wire_schematic.js 实连）
        matrix_leds = [d for d in led_list if int(d.get("quantity", 1)) > 12]
        if ht_list and matrix_leds:
            expanded_matrix_refs: List[str] = []
            for ml in matrix_leds:
                qty_m = max(1, int(ml.get("quantity", 1)))
                base_ref = str(ml.get("ref", "D1"))
                if qty_m == 1:
                    expanded_matrix_refs.append(base_ref)
                else:
                    stem = re.sub(r"\d+$", "", base_ref) or "D"
                    for k in range(qty_m):
                        expanded_matrix_refs.append(f"{stem}{k + 1}")

            n_ht = len(ht_list)
            total_leds = len(expanded_matrix_refs)
            row_net_map: Dict[tuple, List[dict]] = {}
            com_net_map: Dict[tuple, List[dict]] = {}

            # HT16K33A 28SSOP 真实引脚号（来自实放符号 pinInfoMap）：
            #   ROW15=pin10, ROW14=11, ..., ROW0=pin25（ROWn -> pin(25-n)）
            #   COM0=pin2, COM1=pin3, ..., COM7=pin9（COMn -> pin(2+n)）
            # 真实脚名是复合名（如 ROW10/K8、ROW0/A2、COM1/KS0），按名称匹配会被
            # byToken/byAlias 误配（A0/A1/A2/KS0 等别名串到别的网），导致同一颗芯片的
            # ROW 脚被接到另一颗芯片的网（交叉点只覆盖 56/256）。改用引脚号后
            # wire_schematic.js 的 byNum 精确匹配，彻底消除名称歧义。
            def _ht_row_pin(r_i: int) -> str:
                return str(25 - int(r_i))       # ROW0->25 ... ROW15->10

            def _ht_com_pin(cm_i: int) -> str:
                return str(2 + int(cm_i))       # COM0->2 ... COM7->9

            for c_idx, ht in enumerate(ht_list):
                for r_i in range(16):
                    row_net_map[(c_idx, r_i)] = [{"ref": ht["ref"], "pin": _ht_row_pin(r_i)}]
                for cm_i in range(8):
                    com_net_map[(c_idx, cm_i)] = [{"ref": ht["ref"], "pin": _ht_com_pin(cm_i)}]

            # 32x8 双半屏物理网格对齐（cols=32, rows=8，与 place_by_name.js / build_pcb.js 一一对应）
            if n_ht == 2 and total_leds == 256:
                for idx_led, led_ref in enumerate(expanded_matrix_refs):
                    screen_col = idx_led % 32
                    screen_row = idx_led // 32
                    chip_idx = 0 if screen_col < 16 else 1
                    local_row = screen_col if screen_col < 16 else (screen_col - 16)
                    local_com = screen_row
                    row_net_map[(chip_idx, local_row)].append({"ref": led_ref, "pin": "+"})
                    com_net_map[(chip_idx, local_com)].append({"ref": led_ref, "pin": "-"})
            else:
                max_cap = n_ht * 128
                for idx_led, led_ref in enumerate(expanded_matrix_refs[:max_cap]):
                    chip_idx = idx_led // 128
                    within = idx_led % 128
                    local_row = within % 16
                    local_com = within // 16
                    row_net_map[(chip_idx, local_row)].append({"ref": led_ref, "pin": "+"})
                    com_net_map[(chip_idx, local_com)].append({"ref": led_ref, "pin": "-"})

            for c_idx in range(n_ht):
                prefix_m = f"M{c_idx + 1}"
                for r_i in range(16):
                    conns_r = row_net_map[(c_idx, r_i)]
                    if len(conns_r) >= 2:
                        nets.append({"name": f"{prefix_m}_ROW{r_i}", "type": "signal", "connections": conns_r})
                for cm_i in range(8):
                    conns_c = com_net_map[(c_idx, cm_i)]
                    if len(conns_c) >= 2:
                        nets.append({"name": f"{prefix_m}_COM{cm_i}", "type": "signal", "connections": conns_c})

        discrete_leds = [d for d in led_list if int(d.get("quantity", 1)) <= 12]
        led_drv_rail = v33_conns if (needs_3v3 and v33_conns) else (v5_conns if (v5_conns or typec_list or buck_list) else hv_conns)
        led_is_hv = (led_drv_rail is hv_conns) and bool(hv_name)
        led_is_24v = led_is_hv and bool(re.search(r"18|24|36|48", str(hv_name)))
        for idx_l, led_c in enumerate(discrete_leds):
            r_lim = _claim_resistor(
                r"10k|1002|c25804" if led_is_24v else (r"4\.7k|4701|c23162" if led_is_hv else r"1k|1001|c21190|330|470"),
                "0603WAF1002T5E" if led_is_24v else ("0603WAF4701T5E" if led_is_hv else "0603WAF1001T5E"),
                "C25804" if led_is_24v else ("C23162" if led_is_hv else "C21190"),
                "10kΩ 24V LED限流" if led_is_24v else ("4.7kΩ 高压LED限流" if led_is_hv else "1kΩ LED限流电阻"),
                "LED series current limit",
            )
            gnd_conns.append({"ref": led_c["ref"], "pin": "K"})
            nets.append({
                "name": f"LED_A_{idx_l + 1}", "type": "signal",
                "connections": [{"ref": r_lim["ref"], "pin": "2"}, {"ref": led_c["ref"], "pin": "A"}],
            })
            gpio_pin = _alloc_mcu_pin(primary_prof.get("leds") or []) if primary_mcu else ""
            if gpio_pin:
                nets.append({
                    "name": f"LED_IO_{idx_l + 1}", "type": "signal",
                    "connections": [{"ref": primary_mcu["ref"], "pin": gpio_pin}, {"ref": r_lim["ref"], "pin": "1"}],
                })
            else:
                led_drv_rail.append({"ref": r_lim["ref"], "pin": "1"})

        auto_drv_mos: List[dict] = []
        for idx_b, bz in enumerate(buzzer_list + relay_list):
            is_relay = bz in relay_list
            bz_blob = f"{bz.get('name', '')} {bz.get('keyword', '')} {bz.get('c_number', '')}".lower()
            # 24V 系统自动将默认 12V 继电器升级为 24V HF46F/24-HS1T (C182929)，其线圈脚实测为 1 与 6（2/3为常开触点）
            if is_relay and hv_name == "24V" and bz.get("c_number") == "C9900113369" and "dc12v" not in lower_raw:
                bz["name"] = "HF46F/24-HS1T"
                bz["c_number"] = "C182929"
                bz_blob = f"{bz['name']} {bz.get('keyword', '')} {bz['c_number']}".lower()
            coil_b = "6" if (is_relay and ("c182929" in bz_blob or "hf46f/24" in bz_blob)) else "2"
            if idx_b < len(mos_list):
                q_drv = mos_list[idx_b]
            elif is_relay and hv_name == "24V":
                # 24V 继电器低边驱动选用 60V DMN6075S (C5122015, Vgs(th)=0.5V) 以保留 >=2.5× 电压裕量
                q_drv = _add_auto_comp("DMN6075S", "C5122015", "DMN6075S 60V驱动MOS", "ic", "Low-side 60V MOSFET driver")
            else:
                q_drv = _add_auto_comp("AO3400A", "C700953", "AO3400A驱动MOS", "ic", "Low-side MOSFET driver")
            auto_drv_mos.append(q_drv)
            d_fly = next((d for d in diode_list if "1n4148" in d.get("name", "").lower() and str(d.get("ref", "")).upper() not in allocated_passives), None)
            if not d_fly:
                d_fly = _add_auto_comp("1N4148W", "C2892570", "1N4148W续流二极管", "diode", "Inductive load flyback diode")
            allocated_passives.add(str(d_fly["ref"]).upper())
            r_pd = _claim_resistor(r"10k|1002|c25804", "0603WAF1002T5E", "C25804", "10kΩ MOS栅极下拉", "Gate pull-down R")
            is_3v_bz = (not is_relay) and bool(re.search(r"(?<![0-9])3(?:\.3)?\s*v", bz_blob, re.I))
            if is_relay:
                load_pwr = hv_conns if hv_conns else (v5_conns if v5_conns else v33_conns)
            elif is_3v_bz and v33_conns:
                load_pwr = v33_conns
            else:
                load_pwr = v5_conns if v5_conns else v33_conns
            load_pwr.extend([{"ref": bz["ref"], "pin": "1"}, {"ref": d_fly["ref"], "pin": "K"}])
            gnd_conns.extend([{"ref": q_drv["ref"], "pin": "S"}, {"ref": r_pd["ref"], "pin": "2"}])
            nets.append({
                "name": f"DRV_DRAIN_{idx_b + 1}", "type": "signal",
                "connections": [{"ref": q_drv["ref"], "pin": "D"}, {"ref": bz["ref"], "pin": coil_b}, {"ref": d_fly["ref"], "pin": "A"}],
            })
            gate_conns = [{"ref": q_drv["ref"], "pin": "G"}, {"ref": r_pd["ref"], "pin": "1"}]
            g_pin = _alloc_mcu_pin(list(reversed(primary_prof.get("leds") or [])) + list(reversed(primary_prof.get("keys") or []))) if primary_mcu else ""
            if g_pin:
                gate_conns.append({"ref": primary_mcu["ref"], "pin": g_pin})
            nets.append({"name": f"DRV_GATE_{idx_b + 1}", "type": "signal", "connections": gate_conns})

        handled_ics = set(
            id(x) for x in (mcu_list + ldo_list + buck_list + lin_reg_list + ht_list + imu_list + usb_uart_list + can_list + rs485_list + foc_drv_list + tp4056_list + mos_list + auto_drv_mos)
        )
        for c in comps:
            if c.get("role") == "ic" and id(c) not in handled_ics:
                pwr_target = v33_conns if (needs_3v3 and v33_conns) else (v5_conns if v5_conns else hv_conns)
                pwr_target.append({"ref": c["ref"], "pin": "VCC"})
                gnd_conns.append({"ref": c["ref"], "pin": "GND"})
                c_ex = _claim_cap(r"100n|0\.1u|104|c14663", "CC0603KRX7R9BB104", "C14663", f"100nF {c['ref']}去耦电容", "IC decoupling cap")
                pwr_target.append({"ref": c_ex["ref"], "pin": "1"})
                gnd_conns.append({"ref": c_ex["ref"], "pin": "2"})

        main_pwr = v33_conns if v33_conns else (v5_conns if v5_conns else hv_conns)
        for c in comps:
            ref = str(c.get("ref", "")).upper()
            if ref not in allocated_passives and ref.startswith("C"):
                allocated_passives.add(ref)
                main_pwr.append({"ref": c["ref"], "pin": "1"})
                gnd_conns.append({"ref": c["ref"], "pin": "2"})

        if hv_conns and hv_name and len(hv_conns) >= 2:
            nets.append({"name": hv_name, "type": "power", "connections": hv_conns})
        if len(vbus_conns) >= 2:
            nets.append({"name": "VBUS", "type": "power", "connections": vbus_conns})
        if len(v5_conns) >= 2:
            nets.append({"name": "5V", "type": "power", "connections": v5_conns})
        if len(v33_conns) >= 2:
            nets.append({"name": "3V3", "type": "power", "connections": v33_conns})
        elif len(v33_conns) == 1 and v5_conns and not needs_3v3:
            v5_conns.extend(v33_conns)
        if len(gnd_conns) >= 2:
            nets.append({"name": "GND", "type": "ground", "connections": gnd_conns})

        wish.nets = [n for n in nets if len(n.get("connections", [])) >= 2]
        wish.pin_connection_table = _build_pin_connection_table(wish.nets)
        return

    # ---------- 场景3：通用兜底（严格符合基础电力设计，严禁无电阻直连 LED） ----------
    if len(comps) >= 2:
        nets = []
        vcc_conns = []
        gnd_conns = []
        for idx_c, c in enumerate(comps):
            role = c.get("role", "")
            ref = c["ref"]
            if role == "led" and int(c.get("quantity", 1)) <= 12:
                r_lim = _claim_resistor(r"1k|1001|c21190", "0603WAF1001T5E", "C21190", "1kΩ LED限流电阻", "LED series limiting R")
                vcc_conns.append({"ref": r_lim["ref"], "pin": "1"})
                gnd_conns.append({"ref": ref, "pin": "K"})
                nets.append({
                    "name": f"LED_ANODE_{idx_c + 1}", "type": "signal",
                    "connections": [{"ref": r_lim["ref"], "pin": "2"}, {"ref": ref, "pin": "A"}],
                })
            elif str(ref).upper().startswith("C"):
                vcc_conns.append({"ref": ref, "pin": "1"})
                gnd_conns.append({"ref": ref, "pin": "2"})
            elif role in ("ic", "connector"):
                vcc_conns.append({"ref": ref, "pin": "VCC"})
                gnd_conns.append({"ref": ref, "pin": "GND"})
        if len(vcc_conns) >= 2:
            nets.append({"name": "VCC", "type": "power", "connections": vcc_conns})
        if len(gnd_conns) >= 2:
            nets.append({"name": "GND", "type": "ground", "connections": gnd_conns})
        wish.nets = [n for n in nets if len(n.get("connections", [])) >= 2]
        wish.pin_connection_table = _build_pin_connection_table(wish.nets)


def _build_pin_connection_table(nets: List[dict]) -> List[dict]:
    """将 Pin-to-Net 列表展开为扁平逐脚连接表 pin_connection_table。"""
    table: List[dict] = []
    for n in (nets or []):
        nname = str(n.get("name", "")).strip()
        ntype = str(n.get("type", "signal")).strip()
        for cn in (n.get("connections") or []):
            ref = str(cn.get("ref", "")).strip()
            pin = str(cn.get("pin", "")).strip()
            if nname and ref and pin:
                table.append({"net": nname, "type": ntype, "ref": ref, "pin": pin})
    return table


def expand_component_refs(components: List[dict]) -> List[dict]:
    """按 place_by_name.js 同款位号规则展开 quantity > 1 批量器件（如 D1×256 -> D1..D256）。"""
    expanded: List[dict] = []
    used: set = set()
    for c in (components or []):
        qty = max(1, int(c.get("quantity", 1) or 1))
        base_ref = str(c.get("ref", "")).strip()
        if qty == 1 or not base_ref:
            item = dict(c)
            item["quantity"] = 1
            item["parent_ref"] = base_ref
            expanded.append(item)
            if base_ref:
                used.add(base_ref.upper())
            continue
        stem = re.sub(r"\d+$", "", base_ref) or "W"
        for k in range(qty):
            cand = f"{stem}{k + 1}"
            idx = k + 1
            while cand.upper() in used:
                idx += 1
                cand = f"{stem}{idx}"
            used.add(cand.upper())
            item = dict(c)
            item["ref"] = cand
            item["quantity"] = 1
            item["parent_ref"] = base_ref
            expanded.append(item)
    return expanded


def validate_functional_connectivity(
    wish: Optional[Wish] = None,
    components: Optional[List[dict]] = None,
    nets: Optional[List[dict]] = None,
    netlist_json: Optional[dict] = None,
    wiring: Optional[dict] = None,
    netlist_ref_pins: Optional[Dict[str, List[tuple]]] = None,
) -> dict:
    """
    网表级功能连通性验证层（独立于 DRC，防止全标 NC 骗过 DRC 导致板子点不亮）：
    1) led_two_pin_connected：每颗 LED（离散与点阵）两脚必须均连入互异有效非空网络，严禁 NC/单脚/自短接；
    2) driver_ic_outputs_connected：HT16K33A 等矩阵驱动 IC 必须有 ROW/COM 输出脚连线，严禁空转；
    3) led_matrix_crosspoints_complete：点阵 LED 必须 100% 唯一覆盖驱动芯片的 (ROW, COM) 交叉点；
    4) i2c_multi_slave_no_conflict：多颗同型号 HT16K33A 不得在无地址区分情况下共用同一组 I2C；
    5) active_components_connected：核心功能器件（IC/LED/晶振/连接器/开关/二极管）不得全脚悬空；
    6) wiring_metrics_guard：存在实连结果 wiring 时，检查无关键器件未解析引脚且连线数达标。
    """
    raw_comps = components if components is not None else (wish.components if wish is not None else [])
    raw_nets = nets if nets is not None else (wish.nets if wish is not None else [])
    expanded_comps = expand_component_refs(raw_comps)

    ref_pins: Dict[str, List[tuple]] = {}
    net_endpoints: Dict[str, List[tuple]] = {}
    comp_meta: Dict[str, dict] = {}

    for c in expanded_comps:
        r = str(c.get("ref", "")).strip().upper()
        if r:
            comp_meta[r] = {
                "ref": r,
                "name": str(c.get("name", "")),
                "keyword": str(c.get("keyword", "")),
                "c_number": str(c.get("c_number", "")),
                "role": str(c.get("role", "")).lower(),
            }

    source_mode = "planned"
    if isinstance(netlist_json, dict) and isinstance(netlist_json.get("components"), dict) and netlist_json.get("components"):
        source_mode = "exported_netlist"
        for comp_v in netlist_json["components"].values():
            if not isinstance(comp_v, dict):
                continue
            props = comp_v.get("props") or {}
            des = str(props.get("Designator", "")).strip().upper()
            if not des:
                continue
            part_name = str(props.get("Manufacturer Part") or props.get("Name") or "")
            lcsc = str(props.get("Supplier Part") or "")
            desc = str(props.get("LCSC Part Name") or "")
            existing_meta = comp_meta.get(des, {})
            role = existing_meta.get("role", "")
            if not role:
                blob = f"{part_name} {desc}".lower()
                if des.startswith("U"):
                    role = "ic"
                elif (des.startswith("D") and ("led" in blob or "发光" in blob)) or ("led" in blob and "驱动" not in blob and "driver" not in blob):
                    role = "led"
                elif des.startswith(("H", "FID", "TP", "MH")):
                    role = "mechanical"
                elif des.startswith(("R", "C", "L", "F")):
                    role = "passive"
                elif des.startswith(("J", "P", "USB")):
                    role = "connector"
                elif des.startswith(("SW", "K")):
                    role = "switch"
                elif des.startswith(("Y", "X")):
                    role = "crystal"
                elif des.startswith("D"):
                    role = "diode"
            comp_meta[des] = {
                "ref": des,
                "name": part_name or existing_meta.get("name", ""),
                "keyword": desc or existing_meta.get("keyword", ""),
                "c_number": lcsc or existing_meta.get("c_number", ""),
                "role": role,
            }
            for p_key, pv in (comp_v.get("pinInfoMap") or {}).items():
                if not isinstance(pv, dict):
                    continue
                net_s = str(pv.get("net", "")).strip()
                pin_name = str(pv.get("name") or pv.get("number") or p_key).strip()
                if net_s and not net_s.startswith("$"):
                    ref_pins.setdefault(des, []).append((pin_name, net_s))
                    net_endpoints.setdefault(net_s.upper(), []).append((des, pin_name))
        # PADS 文本网表解析出的真实引脚连接优先覆盖（getNetlistFile 的 net 多为空串）
        if netlist_ref_pins:
            source_mode = "exported_netlist"  # PADS 文本网表同属真实导出连接
            ref_pins = {str(k).strip().upper(): list(v) for k, v in netlist_ref_pins.items()}
            net_endpoints = {}
            for r, pins in ref_pins.items():
                for pname, nname in pins:
                    net_endpoints.setdefault(str(nname).strip().upper(), []).append((r, pname))
    else:
        for n in (raw_nets or []):
            nname = str(n.get("name", "")).strip()
            if not nname:
                continue
            for cn in (n.get("connections") or []):
                r = str(cn.get("ref", "")).strip().upper()
                p = str(cn.get("pin", "")).strip()
                if r and p:
                    ref_pins.setdefault(r, []).append((p, nname))
                    net_endpoints.setdefault(nname.upper(), []).append((r, p))

    # 兜底：只要提供了 PADS 真实连接，就以它为准（优先级高于 planned nets 与空 net 的制造网表）
    if netlist_ref_pins:
        source_mode = "exported_netlist"
        ref_pins = {str(k).strip().upper(): list(v) for k, v in netlist_ref_pins.items()}
        net_endpoints = {}
        for r, pins in ref_pins.items():
            for pname, nname in pins:
                net_endpoints.setdefault(str(nname).strip().upper(), []).append((r, pname))

    checks: List[dict] = []
    errors: List[str] = []
    warnings: List[str] = []

    def _rec(name: str, passed: bool, detail: str, warn_only: bool = False) -> None:
        checks.append({"name": name, "passed": passed, "detail": detail})
        if not passed:
            if warn_only:
                warnings.append(f"[{name}] {detail}")
            else:
                errors.append(f"[{name}] {detail}")

    led_refs: List[str] = []
    ht_refs: List[str] = []
    for ref, meta in comp_meta.items():
        blob = f"{meta.get('name', '')} {meta.get('keyword', '')}".lower()
        if meta.get("role") == "led" and "ws2812" not in blob:
            led_refs.append(ref)
        if "ht16k33" in blob and (meta.get("role") == "ic" or (not meta.get("role") and ref.startswith("U"))):
            ht_refs.append(ref)

    # 1) LED 两脚连通性检查（每颗 LED 两脚都必须接入互异有效网络，严禁 NC）
    bad_leds: List[str] = []
    for lr in led_refs:
        conns = ref_pins.get(lr, [])
        distinct_pins = {str(p).strip().upper() for p, _ in conns}
        distinct_nets = {str(nn).strip().upper() for _, nn in conns}
        if len(conns) < 2 or len(distinct_pins) < 2:
            bad_leds.append(f"{lr}(connected={len(conns)})")
        elif len(distinct_nets) < 2:
            bad_leds.append(f"{lr}(shorted_same_net={list(distinct_nets)})")

    if led_refs:
        _rec(
            "led_two_pin_connected",
            len(bad_leds) == 0,
            f"全部 {len(led_refs)} 颗 LED 两脚均已接入互异有效网络"
            if not bad_leds
            else f"{len(bad_leds)}/{len(led_refs)} 颗 LED 未完整连线或自短接（板子点不亮）: {bad_leds[:8]}",
        )

    # 2) 矩阵驱动芯片输出连通检查
    ht_row_nets: Dict[str, set] = {}
    ht_com_nets: Dict[str, set] = {}
    if ht_refs:
        bad_drivers: List[str] = []
        # 从网名 M{n}_ROW{r} / M{n}_COM{c} 归属驱动芯片，不依赖引脚名。
        # 合成端已改用引脚号（HT16K33A 真实脚名是 ROW10/K8 等复合名），引脚名不再含纯 ROWn/COMn。
        for idx_ht, hr in enumerate(ht_refs):
            rows_used = set()
            coms_used = set()
            for _pname, n_name in ref_pins.get(hr, []):
                nu = str(n_name).upper()
                m_row = re.match(r"^(?:M(\d+)[_])?ROW(\d+)$", nu)
                m_com = re.match(r"^(?:M(\d+)[_])?COM(\d+)$", nu)
                if m_row:
                    rows_used.add(nu)
                if m_com:
                    coms_used.add(nu)
            # 网名带 M 前缀时，按前缀序号严格归属（M1->ht_refs[0], M2->ht_refs[1]）
            prefix = f"M{idx_ht + 1}_"
            rows_used = {n for n in rows_used if n.startswith(prefix) or not re.match(r"^M\d+_", n)}
            coms_used = {n for n in coms_used if n.startswith(prefix) or not re.match(r"^M\d+_", n)}
            ht_row_nets[hr] = rows_used
            ht_com_nets[hr] = coms_used
            if not rows_used or not coms_used:
                bad_drivers.append(f"{hr}(ROW={len(rows_used)},COM={len(coms_used)})")
        _rec(
            "driver_ic_outputs_connected",
            len(bad_drivers) == 0,
            f"全部 {len(ht_refs)} 颗矩阵驱动芯片 ROW/COM 输出已有效连线"
            if not bad_drivers
            else f"矩阵驱动芯片输出脚空转（ROW/COM 未连）: {bad_drivers}",
        )

    # 3) LED 矩阵全交叉点覆盖检查
    matrix_crosspoints: set = set()
    duplicate_crosspoints: List[str] = []
    unmapped_matrix_leds: List[str] = []
    if ht_refs and len(led_refs) > 12:
        row_net_owner: Dict[str, str] = {}
        com_net_owner: Dict[str, str] = {}
        for hr in ht_refs:
            for rn in ht_row_nets.get(hr, set()):
                row_net_owner[rn] = hr
            for cn in ht_com_nets.get(hr, set()):
                com_net_owner[cn] = hr

        for lr in led_refs:
            conns = ref_pins.get(lr, [])
            r_net = ""
            c_net = ""
            for p_name, n_name in conns:
                nu = n_name.upper()
                if nu in row_net_owner and not r_net:
                    r_net = nu
                elif nu in com_net_owner and not c_net:
                    c_net = nu
            if not r_net or not c_net:
                unmapped_matrix_leds.append(lr)
                continue
            owner_r = row_net_owner[r_net]
            owner_c = com_net_owner[c_net]
            if owner_r != owner_c:
                unmapped_matrix_leds.append(f"{lr}(cross_driver:{owner_r}!={owner_c})")
                continue
            cell = (owner_r, r_net, c_net)
            if cell in matrix_crosspoints:
                duplicate_crosspoints.append(f"{lr}@{cell}")
            else:
                matrix_crosspoints.add(cell)

        expected_cells = len(led_refs)
        mat_ok = (
            len(unmapped_matrix_leds) == 0
            and len(duplicate_crosspoints) == 0
            and len(matrix_crosspoints) == expected_cells
        )
        _rec(
            "led_matrix_crosspoints_complete",
            mat_ok,
            f"LED 矩阵交叉点 100% 完整覆盖 ({len(matrix_crosspoints)}/{expected_cells} 独立 ROW×COM 像素)"
            if mat_ok
            else (
                f"LED 矩阵交叉点不完整: 有效={len(matrix_crosspoints)}/{expected_cells}, "
                f"未映射={unmapped_matrix_leds[:6]}, 重复={duplicate_crosspoints[:6]}"
            ),
        )

    # 4) 多颗 HT16K33A I2C 地址冲突检查
    if len(ht_refs) >= 2:
        bus_pairs: Dict[tuple, List[str]] = {}
        for hr in ht_refs:
            sda_n = ""
            scl_n = ""
            for p_name, n_name in ref_pins.get(hr, []):
                pu = str(p_name).upper()
                if pu == "SDA":
                    sda_n = n_name.upper()
                elif pu == "SCL":
                    scl_n = n_name.upper()
            if sda_n and scl_n:
                bus_pairs.setdefault((sda_n, scl_n), []).append(hr)
        conflicts = [f"{pair}:{refs}" for pair, refs in bus_pairs.items() if len(refs) >= 2]
        _rec(
            "i2c_multi_slave_no_conflict",
            len(conflicts) == 0,
            f"{len(ht_refs)} 颗 HT16K33A 已分配独立 I2C 总线，无 0x70 地址冲突"
            if not conflicts
            else f"多颗 HT16K33A 共用同一 I2C 总线存在地址冲突: {conflicts}",
        )

    # 5) IC 电源 / 地 / 信号（或输出轨）三要素完整性检查
    pwr_net_rx = _PWR_NET_RE
    gnd_net_rx = _GND_NET_RE
    ic_refs = [
        ref for ref, meta in comp_meta.items()
        if (meta.get("role") == "ic" or ref.startswith("U"))
        and not re.search(r"ao3400|mosfet|mos管|oled", f"{meta.get('name', '')} {meta.get('keyword', '')}", re.I)
        and not ref.startswith("Q")
    ]
    if ic_refs:
        bad_ics: List[str] = []
        for ir in ic_refs:
            conns = ref_pins.get(ir, [])
            meta_i = comp_meta.get(ir, {})
            name_i = f"{meta_i.get('name', '')} {meta_i.get('keyword', '')}".lower()
            is_reg = bool(re.search(r"me6211|ams1117|7805|lm2596|xl4015|ldo|稳压|降压", name_i))
            is_opto = bool(re.search(r"pc817|el817|光耦", name_i))
            net_set = {str(nn).strip().upper() for _, nn in conns}
            pwr_nets_ic = {nn for nn in net_set if pwr_net_rx.match(nn)}
            gnd_nets_ic = {nn for nn in net_set if gnd_net_rx.match(nn)}
            sig_nets_ic = net_set - pwr_nets_ic - gnd_nets_ic

            if is_opto:
                if len(conns) < 4 or len(net_set) < 2:
                    bad_ics.append(f"{ir}(光耦连接不足:{len(conns)}脚)")
                continue

            missing = []
            if not pwr_nets_ic:
                missing.append("缺电源脚")
            if not gnd_nets_ic:
                missing.append("缺地脚")
            is_known_signal_ic = bool(re.search(
                r"ch32|stm32|gd32|esp32|rp2040|atmega|nrf52|ht16k33|drv8301|tja1050|sn65hvd230|max485|sp3485|ne555|tp4056|ch340|lsm6ds3",
                name_i,
            ))
            if is_reg:
                if len(pwr_nets_ic) < 2 and not sig_nets_ic:
                    missing.append("缺输出轨/反馈脚")
            else:
                if not sig_nets_ic and (source_mode == "exported_netlist" or is_known_signal_ic):
                    missing.append("缺信号/输出脚")
            if missing:
                bad_ics.append(f"{ir}({'+'.join(missing)})")
        _rec(
            "ic_power_ground_signal_connected",
            len(bad_ics) == 0,
            f"全部 {len(ic_refs)} 颗 IC 均满足电源/地/信号(或输出轨)三要素连通"
            if not bad_ics
            else f"{len(bad_ics)}/{len(ic_refs)} 颗 IC 电源/地/信号不完整（芯片无法工作）: {bad_ics[:8]}",
        )

    # 6) 禁止电阻直接跨接电源与地（典型错误：120Ω CAN终端或 5.1kΩ CC电阻误接 VCC-GND）
    shorted_resistors: List[str] = []
    for ref, meta in comp_meta.items():
        if not ref.startswith("R"):
            continue
        conns = ref_pins.get(ref, [])
        r_nets = {str(nn).strip().upper() for _, nn in conns}
        if len(r_nets) == 2 and any(pwr_net_rx.match(x) for x in r_nets) and any(gnd_net_rx.match(x) for x in r_nets):
            shorted_resistors.append(f"{ref}({sorted(r_nets)})")
    if any(ref.startswith("R") for ref in comp_meta):
        _rec(
            "no_resistor_power_short",
            len(shorted_resistors) == 0,
            "无电阻直接跨接电源与地"
            if not shorted_resistors
            else f"检测到电阻直接跨接电源-地（疑似网络合成/改版错连）: {shorted_resistors[:8]}",
        )

    # 7) 核心功能器件不得全脚悬空，且总连线脚数须 >= 非机械器件数 × 2（0 连线必红）
    non_mech_comps = [
        ref for ref, meta in comp_meta.items()
        if meta.get("role") != "mechanical" and not re.match(r"^(?:H|MH|FID|TP)\d*$", ref)
    ]
    total_conn_pins = sum(len(v) for v in ref_pins.values())
    if non_mech_comps:
        no_mcu_switches = 0 if (ic_refs or source_mode == "exported_netlist") else sum(
            1 for r in non_mech_comps if comp_meta.get(r, {}).get("role") == "switch"
        )
        min_pin_floor = max(2, len(non_mech_comps) * 2 - no_mcu_switches)
        floor_ok = total_conn_pins >= min_pin_floor
        _rec(
            "min_connected_pins_floor",
            floor_ok,
            f"有效连线脚数={total_conn_pins} >= 下限 {min_pin_floor} ({len(non_mech_comps)}器件×2)"
            if floor_ok
            else f"有效连线脚数过低: {total_conn_pins} < 下限 {min_pin_floor} ({len(non_mech_comps)}器件×2，疑似空板或大面积未连)",
        )

    if comp_meta and (raw_nets or source_mode == "exported_netlist"):
        active_orphans: List[str] = []
        passive_orphans: List[str] = []
        active_roles = {"ic", "led", "crystal", "connector", "switch", "diode"}
        for ref, meta in comp_meta.items():
            role = meta.get("role", "")
            if role == "mechanical" or re.match(r"^(?:H|MH|FID|TP)\d*$", ref):
                continue
            if len(ref_pins.get(ref, [])) == 0:
                if role in active_roles or ref.startswith(("U", "D", "Y", "J", "SW", "Q")):
                    active_orphans.append(ref)
                else:
                    passive_orphans.append(ref)
        _rec(
            "active_components_connected",
            len(active_orphans) == 0,
            "全部核心功能器件（IC/LED/晶振/连接器/开关/二极管）均已接入网络"
            if not active_orphans
            else f"发现 {len(active_orphans)} 个全脚悬空/全 NC 核心器件: {active_orphans[:10]}",
        )
        if passive_orphans:
            _rec(
                "passive_components_connected",
                False,
                f"存在 {len(passive_orphans)} 个未分配网络的阻容件（请确认是否为预留件）: {passive_orphans[:10]}",
                warn_only=True,
            )

    # 8) 实连 wiring 指标防线（拒绝 wiredCount == 0 或低于器件数×2/矩阵下限）
    if isinstance(wiring, dict) and wiring:
        wired_cnt = int(wiring.get("wiredCount", 0) or 0)
        unres = list(wiring.get("unresolvedConnections") or [])
        critical_refs = set(led_refs) | set(ht_refs)
        critical_unres = [
            u for u in unres
            if isinstance(u, dict) and str(u.get("ref", "")).upper() in critical_refs
        ]
        min_by_comps = len(non_mech_comps) * 2 if non_mech_comps else 2
        min_by_matrix = (len(led_refs) * 2 + len(ht_refs) * 24) if (ht_refs and len(led_refs) > 12) else (len(led_refs) * 2)
        min_expected = max(2, min_by_comps, min_by_matrix)
        wiring_ok = (wired_cnt > 0) and (len(critical_unres) == 0) and (wired_cnt >= min_expected)
        _rec(
            "wiring_metrics_guard",
            wiring_ok,
            f"原理图实连引脚数={wired_cnt}（达到功能下限 {min_expected}，无关键器件未解析引脚）"
            if wiring_ok
            else f"原理图实连不达标: wiredCount={wired_cnt} < 下限 {min_expected} 或关键器件未解析={len(critical_unres)}",
        )

    passed_cnt = sum(1 for ch in checks if ch["passed"])
    return {
        "ok": len(errors) == 0,
        "source": source_mode,
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
        "metrics": {
            "total_components": len(comp_meta),
            "led_count": len(led_refs),
            "ht16k33_count": len(ht_refs),
            "matrix_crosspoints": len(matrix_crosspoints),
            "matrix_row_nets": sum(len(v) for v in ht_row_nets.values()),
            "matrix_com_nets": sum(len(v) for v in ht_com_nets.values()),
            "total_connected_pins": sum(len(v) for v in ref_pins.values()),
            "total_nets": len(net_endpoints),
        },
        "summary": f"{passed_cnt}/{len(checks)} passed",
    }


def assert_functional_connectivity(
    wish: Optional[Wish] = None,
    components: Optional[List[dict]] = None,
    nets: Optional[List[dict]] = None,
    netlist_json: Optional[dict] = None,
    wiring: Optional[dict] = None,
    netlist_ref_pins: Optional[Dict[str, List[tuple]]] = None,
) -> dict:
    """网表级功能连通性硬断言：功能未连通即抛 AssertionError（无视 DRC 是否通过）。"""
    report = validate_functional_connectivity(
        wish=wish,
        components=components,
        nets=nets,
        netlist_json=netlist_json,
        wiring=wiring,
        netlist_ref_pins=netlist_ref_pins,
    )
    if not report["ok"]:
        raise AssertionError(
            f"网表级功能验证失败 ({report['summary']}, source={report['source']}): "
            + " | ".join(report["errors"])
        )
    return report


def audit_wish_electrical_rules(wish: Wish) -> dict:
    """
    静态电力与硬件工程规则审计（超越 DRC 的基础电路正确性校核）：
    检查 LED 限流电阻、Type-C CC 5.1kΩ 下拉、5V/3V3/1V1 多电源域隔离、
    IC 去耦电容、I2C 上拉电阻、晶振负载电容、网络连通性与器件数量对账。
    """
    comps = wish.components or []
    nets = wish.nets or []
    comp_map = {str(c.get("ref", "")).upper(): c for c in comps if c.get("ref")}
    blob_all = " ".join(f"{c.get('name', '')} {c.get('keyword', '')} {c.get('c_number', '')}" for c in comps).lower()

    ref_nets: Dict[str, List[dict]] = {}
    power_net_names = set()
    for n in nets:
        ntype = str(n.get("type", "")).lower()
        nname = str(n.get("name", "")).upper()
        if ntype == "power" or _PWR_NET_RE.match(nname):
            power_net_names.add(nname)
        for conn in (n.get("connections") or []):
            r = str(conn.get("ref", "")).upper()
            ref_nets.setdefault(r, []).append(n)

    checks: List[dict] = []
    warnings: List[str] = []
    errors: List[str] = []

    def _add_check(name: str, passed: bool, detail: str, warn_only: bool = False) -> None:
        checks.append({"name": name, "passed": passed, "detail": detail})
        if not passed:
            if warn_only:
                warnings.append(f"[{name}] {detail}")
            else:
                errors.append(f"[{name}] {detail}")

    single_pins = [n.get("name", "") for n in nets if len(n.get("connections", [])) < 2]
    _add_check(
        "no_single_pin_nets",
        len(single_pins) == 0,
        "全部网络至少 2 个引脚连接" if not single_pins else f"存在单脚网络: {single_pins}",
    )

    shorted_leds: List[str] = []
    for c in comps:
        ref = str(c.get("ref", "")).upper()
        if c.get("role") == "led" and int(c.get("quantity", 1)) <= 12 and "ws2812" not in c.get("name", "").lower():
            for n in ref_nets.get(ref, []):
                nname = str(n.get("name", "")).upper()
                if nname in power_net_names:
                    for conn in (n.get("connections") or []):
                        if str(conn.get("ref", "")).upper() == ref and str(conn.get("pin", "")).upper() in ("A", "1", "+"):
                            shorted_leds.append(f"{ref}({nname})")
    _add_check(
        "no_direct_led_short",
        len(shorted_leds) == 0,
        "全部离散 LED 均有串联限流电阻保护" if not shorted_leds else f"LED 阳极直接接电源无串联限流电阻: {shorted_leds}",
    )

    typec_refs = [
        str(c.get("ref", "")).upper()
        for c in comps
        if c.get("role") == "connector" and re.search(r"type-c|usb-c", f"{c.get('name', '')} {c.get('keyword', '')}", re.I)
    ]
    if typec_refs:
        r_cc_ok = True
        for jr in typec_refs:
            cc_nets = [n for n in ref_nets.get(jr, []) if "CC1" in str(n.get("name", "")).upper() or "CC2" in str(n.get("name", "")).upper() or any(str(cn.get("ref", "")).upper() == jr and str(cn.get("pin", "")).upper() in ("CC1", "CC2", "A5", "B5") for cn in (n.get("connections") or []))]
            cc_res_refs = set()
            for n in cc_nets:
                for cn in (n.get("connections") or []):
                    r_ref = str(cn.get("ref", "")).upper()
                    comp_cn = comp_map.get(r_ref, {})
                    if re.search(r"5\.1k|5101|c23186", f"{comp_cn.get('name', '')} {comp_cn.get('keyword', '')} {comp_cn.get('c_number', '')}", re.I):
                        cc_res_refs.add(r_ref)
            if len(cc_nets) < 2 or len(cc_res_refs) < 2:
                r_cc_ok = False
        _add_check(
            "typec_cc_pulldown_present",
            r_cc_ok,
            "Type-C CC1/CC2 已配置双 5.1kΩ 独立下拉到 GND" if r_cc_ok else f"Type-C {typec_refs} 缺少双 5.1kΩ CC1/CC2 独立下拉电阻",
        )

    bad_rails: List[str] = []
    for c in comps:
        ref = str(c.get("ref", "")).upper()
        name_l = f"{c.get('name', '')} {c.get('keyword', '')}".lower()
        if re.search(r"ch32|stm32|gd32|esp32|rp2040|lsm6ds3|sn65hvd230|nrf52", name_l):
            for n in ref_nets.get(ref, []):
                nname = str(n.get("name", "")).upper()
                if nname in ("VBUS", "5V", "12V", "24V", "+5V", "+12V", "+24V"):
                    for cn in (n.get("connections") or []):
                        if str(cn.get("ref", "")).upper() == ref and re.search(r"VDD|VCC|IOVDD", str(cn.get("pin", "")), re.I):
                            bad_rails.append(f"{ref}.{cn.get('pin')}->{nname}")
        if "rp2040" in name_l:
            for n in ref_nets.get(ref, []):
                nname = str(n.get("name", "")).upper()
                if nname in ("3V3", "5V", "VCC", "VBUS"):
                    for cn in (n.get("connections") or []):
                        if str(cn.get("ref", "")).upper() == ref and str(cn.get("pin", "")).upper() in ("DVDD", "VREG_VOUT"):
                            bad_rails.append(f"{ref}.{cn.get('pin')}->{nname}")
    _add_check(
        "power_domains_isolated",
        len(bad_rails) == 0,
        "多电压域严格隔离（3V3/5V/高压/内核互不短路）" if not bad_rails else f"电压域越级短接: {bad_rails}",
    )

    ic_refs = [str(c.get("ref", "")).upper() for c in comps if c.get("role") == "ic" and not re.search(r"ao3400|mos", c.get("name", ""), re.I)]
    if ic_refs and nets:
        cap_on_power = False
        for n in nets:
            if str(n.get("name", "")).upper() in power_net_names:
                for cn in (n.get("connections") or []):
                    if str(cn.get("ref", "")).upper().startswith("C"):
                        cap_on_power = True
        _add_check(
            "ic_decoupling_present",
            cap_on_power,
            "电源轨与 IC 已配置去耦/滤波电容" if cap_on_power else "存在 IC 但电源轨缺少去耦电容",
        )

    i2c_nets = [n for n in nets if str(n.get("name", "")).upper() in ("I2C_SDA", "I2C_SCL", "I2C1_SDA", "I2C1_SCL", "I2C2_SDA", "I2C2_SCL")]
    if i2c_nets:
        i2c_ok = all(
            any(str(cn.get("ref", "")).upper().startswith("R") for cn in (n.get("connections") or []))
            for n in i2c_nets
        )
        _add_check(
            "i2c_pullups_present",
            i2c_ok,
            "I2C SDA/SCL 已配置 4.7kΩ 上拉电阻" if i2c_ok else "I2C 总线缺少上拉电阻",
        )

    xtal_refs = [str(c.get("ref", "")).upper() for c in comps if c.get("role") == "crystal"]
    if xtal_refs and nets:
        hse_nets = [n for n in nets if str(n.get("name", "")).upper() in ("HSE_IN", "HSE_OUT")]
        xt_caps_ok = len(hse_nets) == 2 and all(
            any(str(cn.get("ref", "")).upper().startswith("C") for cn in (n.get("connections") or []))
            for n in hse_nets
        )
        _add_check(
            "crystal_load_caps_present",
            xt_caps_ok,
            "无源晶振已配置双 22pF 负载电容" if xt_caps_ok else "无源晶振缺少双负载电容到 GND",
        )

    if wish.reconciliation:
        mismatches = [r for r in wish.reconciliation if int(r.get("planned_qty", 0)) != int(r.get("requested_qty", 0))]
        _add_check(
            "name_quantity_reconciled",
            len(mismatches) == 0,
            f"全部 {len(wish.reconciliation)} 项需求器件名称与数量 100% 对齐" if not mismatches else f"数量不一致: {mismatches}",
        )

    has_buck_ic = any(re.search(r"lm2596|xl4015", f"{c.get('name', '')} {c.get('keyword', '')}", re.I) for c in comps)
    if has_buck_ic and nets:
        has_ind = any(str(c.get("ref", "")).upper().startswith("L") or "电感" in c.get("keyword", "") for c in comps)
        has_catch = any(c.get("role") == "diode" or re.search(r"ss34|1n5819|肖特基|续流", f"{c.get('name', '')} {c.get('keyword', '')}", re.I) for c in comps)
        _add_check(
            "buck_inductor_diode_present",
            has_ind and has_catch,
            "开关降压芯片已配置功率电感与肖特基续流二极管" if (has_ind and has_catch) else "开关降压芯片缺少功率电感或肖特基续流二极管",
        )

    has_inductive_load = any(re.search(r"继电器|ht46f|蜂鸣器", f"{c.get('name', '')} {c.get('keyword', '')}", re.I) for c in comps)
    if has_inductive_load and nets:
        has_flyback = any(re.search(r"1n4148|ss34|续流", f"{c.get('name', '')} {c.get('keyword', '')}", re.I) or c.get("role") == "diode" for c in comps)
        has_drv = any(str(c.get("ref", "")).upper().startswith("Q") or re.search(r"ao3400|mos", f"{c.get('name', '')} {c.get('keyword', '')}", re.I) for c in comps)
        _add_check(
            "inductive_flyback_present",
            has_flyback and has_drv,
            "继电器/蜂鸣器感性负载已配置驱动管与续流二极管" if (has_flyback and has_drv) else "继电器/蜂鸣器缺少续流二极管或开关驱动管",
        )

    has_rs485 = any(re.search(r"max485|sp3485|rs485", f"{c.get('name', '')} {c.get('keyword', '')}", re.I) for c in comps)
    if has_rs485 and nets:
        rs485_a = next((n for n in nets if str(n.get("name", "")).upper() in ("RS485_A", "A")), None)
        rs485_b = next((n for n in nets if str(n.get("name", "")).upper() in ("RS485_B", "B")), None)
        term_ok = bool(
            rs485_a and rs485_b
            and any(str(cn.get("ref", "")).upper().startswith("R") for cn in (rs485_a.get("connections") or []))
            and any(str(cn.get("ref", "")).upper().startswith("R") for cn in (rs485_b.get("connections") or []))
        )
        _add_check(
            "rs485_termination_present",
            term_ok,
            "RS485 总线 A/B 已配置 120Ω 终端电阻" if term_ok else "RS485 总线 A/B 缺少 120Ω 终端电阻",
        )

    is_hp = bool(re.search(r"(?<![A-Za-z0-9])24\s*v(?![A-Za-z0-9])|大电流|foc|电机驱动|大功率", f"{wish.raw} {blob_all}".lower()))
    if is_hp:
        cu_ok = "2oz" in str(wish.copper_weight).lower()
        _add_check(
            "power_copper_weight",
            cu_ok,
            "高压/大电流场景已使用 2oz 铜厚" if cu_ok else f"高压/大电流设计当前铜厚为 {wish.copper_weight}（建议 2oz 或加宽走线）",
            warn_only=True,
        )

    func_report = validate_functional_connectivity(wish=wish)
    for fc in (func_report.get("checks") or []):
        is_warn_only = fc["name"] == "passive_components_connected"
        _add_check(fc["name"], fc["passed"], fc["detail"], warn_only=is_warn_only)

    passed_cnt = sum(1 for ch in checks if ch["passed"])
    return {
        "ok": len(errors) == 0,
        "checks": checks,
        "warnings": warnings,
        "errors": errors,
        "functional_connectivity": func_report,
        "summary": f"{passed_cnt}/{len(checks)} passed",
    }


def _pin_matches_spec(pins: List[dict], pin_spec: str) -> bool:
    """离线镜像 wire_schematic.js 的引脚匹配逻辑，用于判断预设引脚名在真实符号上是否命中。"""
    target = str(pin_spec or "").strip().upper()
    if not target or not pins:
        return False
    alias_groups = [
        {"VCC", "VDD", "V+", "VIN", "5V", "3V3", "PWR", "VI"},
        {"GND", "VSS", "V-", "AGND", "PGND", "EP", "PAD"},
        {"VOUT", "VO", "OUTPUT"},
        {"A", "ANODE", "+"},
        {"K", "CATHODE", "-"},
        {"VBUS", "VCC", "VIN"},
        {"BAT", "VBAT", "+"},
        {"RESET", "RST", "NRST", "NRESET"},
        {"EN", "CHIP_EN", "CE", "RUN"},
        {"CC1", "A5"},
        {"CC2", "B5"},
        {"DP", "D+", "UDP", "USBDP", "USB1DP", "USB_DP", "DP1", "DP2"},
        {"DM", "D-", "UDM", "USBDM", "USB1DM", "USB_DM", "DN1", "DN2"},
        {"SWDIO", "SWD", "JTMS"},
        {"SWCLK", "TCK", "JTCK"},
        {"TXD", "TX", "U0TXD", "TXD0"},
        {"RXD", "RX", "U0RXD", "RXD0"},
        {"S", "GND"},
    ]
    aliases = {target}
    for grp in alias_groups:
        if target in grp:
            aliases.update(grp)

    for p in pins:
        pnum = str(p.get("pinNumber", "")).strip().upper()
        pname = str(p.get("pinName", "")).strip().upper()
        if pnum == target or pname == target:
            return True
        tokens = [t for t in re.split(r"[-/,\s()]+", pname) if t]
        if target in tokens:
            return True
        if target == "VDD" and re.match(r"^(?:VDD(?:3P3)?(?:_\w+|A|\d+)?|IOVDD|ADC_AVDD|VREG_IN|USB_VDD|AVDD)$", pname):
            return True
        if target == "DVDD" and re.match(r"^(?:DVDD|VREG_VOUT)$", pname):
            return True
        if target in ("VSS", "GND") and re.match(r"^(?:VSS|GND|EP)(?:_\w+|A|\d+)?$", pname):
            return True
        if pnum in aliases or pname in aliases:
            return True
    if len(pins) == 2 and target in ("1", "P1", "+", "POS", "A", "2", "P2", "-", "NEG", "K"):
        return True
    return False


def _pick_pin_name(pins: List[dict], regex_pat: str, exclude_pat: str = "") -> str:
    for p in pins:
        pname = str(p.get("pinName", "")).strip()
        pnum = str(p.get("pinNumber", "")).strip()
        cand = pname or pnum
        if not cand:
            continue
        if exclude_pat and re.search(exclude_pat, cand, re.I):
            continue
        if re.search(regex_pat, cand, re.I):
            return pname or pnum
        for tok in re.split(r"[-/,\s()#]+", cand):
            if tok and re.search(regex_pat, tok, re.I):
                return pname or pnum
    return ""


def refine_nets_with_live_pins(wish: Wish, pins_by_ref: Dict[str, dict]) -> List[str]:
    """
    依据原理图实放器件的真实引脚定义（inspect_pins.js 返回），
    修复未知/冷门芯片的猜测引脚名、纠偏电压域，并自动挂载未连接的 I2C / SPI / UART 总线。
    """
    if not pins_by_ref:
        return []
    pin_map: Dict[str, List[dict]] = {}
    for k, entry in pins_by_ref.items():
        if isinstance(entry, dict) and isinstance(entry.get("pins"), list) and entry["pins"]:
            pin_map[str(entry.get("ref") or k).upper()] = entry["pins"]
    if not pin_map:
        return []

    comps = wish.components or []
    comp_by_ref = {str(c.get("ref", "")).upper(): c for c in comps if c.get("ref")}
    repairs: List[str] = []

    nets_by_name: Dict[str, dict] = {}
    for n in wish.nets:
        nets_by_name[str(n.get("name", "")).upper()] = n

    def _get_or_create_net(name: str, ntype: str) -> dict:
        key = name.upper()
        if key not in nets_by_name:
            nd = {"name": name, "type": ntype, "connections": []}
            wish.nets.append(nd)
            nets_by_name[key] = nd
        return nets_by_name[key]

    def _has_conn(net_dict: dict, ref_u: str) -> bool:
        return any(str(cn.get("ref", "")).upper() == ref_u for cn in (net_dict.get("connections") or []))

    # 1) 修复已有网络里与真实引脚不匹配的占位电源/地/接口脚，以及 3.3V 引脚错接高压网
    v33_net = nets_by_name.get("3V3")
    moves_to_3v3: List[dict] = []
    for n in wish.nets:
        nname_u = str(n.get("name", "")).upper()
        new_conns = []
        for cn in (n.get("connections") or []):
            r_u = str(cn.get("ref", "")).upper()
            p_spec = str(cn.get("pin", "")).strip()
            pins = pin_map.get(r_u)
            if not pins:
                new_conns.append(cn)
                continue

            if not _pin_matches_spec(pins, p_spec):
                p_u = p_spec.upper()
                fixed_pin = ""
                if p_u in ("VCC", "VDD", "VIN", "VBUS", "VDDIO"):
                    fixed_pin = _pick_pin_name(
                        pins,
                        r"^(?:VDD(?:3P3)?(?:_\w+|A|\d+)?|IOVDD|VDDIO|VCC(?:_\w+|\d+)?|VIN|AVDD|3V3|5V)$",
                        exclude_pat=r"^(?:DVDD|VREG_VOUT|VCAP)$",
                    )
                elif p_u in ("GND", "VSS"):
                    fixed_pin = _pick_pin_name(pins, r"^(?:GND|VSS|AGND|PGND|DGND|EP|PAD)(?:_\w+|\d+)?$")
                elif p_u in ("SDA", "SCL", "TXD", "RXD"):
                    fixed_pin = _pick_pin_name(pins, rf"^{re.escape(p_u)}$")
                elif p_u in ("SCK", "SCLK", "CLK"):
                    fixed_pin = _pick_pin_name(pins, r"^(?:SCK|SCLK|CLK)$")
                elif p_u in ("MOSI", "SDI", "DI"):
                    fixed_pin = _pick_pin_name(pins, r"^(?:MOSI|SDI|DI)$")
                elif p_u in ("MISO", "SDO", "DO"):
                    fixed_pin = _pick_pin_name(pins, r"^(?:MISO|SDO|DO)$")
                elif p_u in ("CS", "NSS", "NCS"):
                    fixed_pin = _pick_pin_name(pins, r"^(?:CS|NSS|nCS|SS)$")
                if fixed_pin:
                    repairs.append(f"{r_u}.{p_spec}->{fixed_pin}")
                    cn = {"ref": cn["ref"], "pin": fixed_pin}

            # 若实际引脚明确标为 3V3 / VDD3P3 / IOVDD，且错挂在 5V/12V/24V，移回 3V3
            if v33_net is not None and nname_u in ("5V", "12V", "24V", "VBUS"):
                if re.search(r"(?:^|[-/,\s()])(?:3V3|3\.3V|VDD3P3|IOVDD|VDD_SPI)\b", str(cn["pin"]).upper()):
                    moves_to_3v3.append(cn)
                    repairs.append(f"{r_u}.{cn['pin']} rail {nname_u}->3V3")
                    continue

            new_conns.append(cn)
        n["connections"] = new_conns

    if v33_net is not None and moves_to_3v3:
        v33_net["connections"].extend(moves_to_3v3)

    # 1.5) 轻触开关物理防短接修复：4脚开关(1,2,3,4)禁接同侧短接脚 1-2 或 3-4，改用对角脚 1-4；2脚开关将 4 回退为 2
    sw_net_pins: Dict[str, List[Tuple[dict, str, str]]] = {}
    for n in wish.nets:
        nu_sw = str(n.get("name", "")).upper()
        for cn in (n.get("connections") or []):
            ru_sw = str(cn.get("ref", "")).upper()
            if ru_sw.startswith("SW"):
                sw_net_pins.setdefault(ru_sw, []).append((cn, nu_sw, str(cn.get("pin", "")).strip()))
    for ru_sw, entries in sw_net_pins.items():
        pins_sw = pin_map.get(ru_sw) or []
        pnums = {str(p.get("number") or p.get("name") or "").strip() for p in pins_sw if isinstance(p, dict)}
        if not pnums:
            continue
        if {"1", "2", "3", "4"}.issubset(pnums):
            used_p = {p for _c, _n, p in entries}
            distinct_nets = {nn for _c, nn, _p in entries}
            if len(distinct_nets) >= 2 and used_p == {"1", "2"}:
                for cn_obj, _nn, p_cur in entries:
                    if p_cur == "2":
                        cn_obj["pin"] = "4"
                        repairs.append(f"{ru_sw}.pin 2->4 (avoid 1-2 internal short)")
            elif len(distinct_nets) >= 2 and used_p == {"3", "4"}:
                for cn_obj, _nn, p_cur in entries:
                    if p_cur == "4":
                        cn_obj["pin"] = "2"
                        repairs.append(f"{ru_sw}.pin 4->2 (avoid 3-4 internal short)")
        elif pnums == {"1", "2"}:
            for cn_obj, _nn, p_cur in entries:
                if p_cur == "4":
                    cn_obj["pin"] = "2"
                    repairs.append(f"{ru_sw}.pin 4->2 (2-pin switch)")

    # 2) 为未录入 KNOWN_PARTS / 未显式连线的冷门芯片按真实引脚自动接入 I2C / SPI / UART 与电源
    wired_refs_sig: Dict[str, set] = {}
    wired_pins_by_ref: Dict[str, set] = {}
    for n in wish.nets:
        nu = str(n.get("name", "")).upper()
        for cn in (n.get("connections") or []):
            ru = str(cn.get("ref", "")).upper()
            wired_refs_sig.setdefault(ru, set()).add(nu)
            wired_pins_by_ref.setdefault(ru, set()).add(str(cn.get("pin", "")).strip().upper())

    primary_mcu = next(
        (c for c in comps if re.search(r"ch32|stm32|esp32|rp2040|atmega|gd32|nrf52", f"{c.get('name', '')} {c.get('keyword', '')}", re.I)),
        None,
    )
    mcu_pins = pin_map.get(str(primary_mcu["ref"]).upper(), []) if primary_mcu else []
    mcu_prof = _mcu_profile_for_comp(primary_mcu) if primary_mcu else {}

    for r_u, pins in pin_map.items():
        comp = comp_by_ref.get(r_u)
        if not comp or comp.get("role") in ("passive", "led", "crystal", "switch", "diode"):
            continue
        if primary_mcu and r_u == str(primary_mcu["ref"]).upper():
            continue

        # 探测电源引脚并补齐缺失的电源与地
        existing_nets = wired_refs_sig.get(r_u, set())
        if not (existing_nets & {"3V3", "5V", "VCC", "VBAT", "VBUS", "12V", "24V"}):
            p_v33 = _pick_pin_name(pins, r"^(?:3V3|3\.3V|VDD3P3|IOVDD)$")
            p_pwr = p_v33 or _pick_pin_name(pins, r"^(?:VDD|VCC|VIN|AVDD)$", exclude_pat=r"^(?:DVDD|VREG_VOUT)$")
            p_gnd = _pick_pin_name(pins, r"^(?:GND|VSS|EP|PGND|AGND)$")
            if p_pwr:
                target_pwr = (
                    "3V3" if (p_v33 or "3V3" in nets_by_name)
                    else ("5V" if "5V" in nets_by_name else ("VBAT" if "VBAT" in nets_by_name else "VCC"))
                )
                n_pwr = _get_or_create_net(target_pwr, "power")
                if not _has_conn(n_pwr, r_u):
                    n_pwr["connections"].append({"ref": comp["ref"], "pin": p_pwr})
                    wired_pins_by_ref.setdefault(r_u, set()).add(p_pwr.upper())
                    existing_nets.add(target_pwr.upper())
                    repairs.append(f"{r_u}.{p_pwr}->{target_pwr}")
            if p_gnd:
                n_gnd = _get_or_create_net("GND", "ground")
                if not _has_conn(n_gnd, r_u):
                    n_gnd["connections"].append({"ref": comp["ref"], "pin": p_gnd})
                    wired_pins_by_ref.setdefault(r_u, set()).add(p_gnd.upper())

        # 若器件额外带有 VLOGIC / VDDIO / IOVDD 独立逻辑电平脚且未连接，并入对应电源域
        p_vio = _pick_pin_name(pins, r"^(?:VLOGIC|VDDIO|IOVDD|VDD_IO)$")
        if p_vio and p_vio.upper() not in wired_pins_by_ref.get(r_u, set()):
            vio_rail = (
                "3V3" if "3V3" in nets_by_name
                else next((rn for rn in ("5V", "VCC", "VBAT") if rn in existing_nets), "")
            )
            if vio_rail:
                n_vio = _get_or_create_net(vio_rail, "power")
                n_vio["connections"].append({"ref": comp["ref"], "pin": p_vio})
                wired_pins_by_ref.setdefault(r_u, set()).add(p_vio.upper())
                repairs.append(f"{r_u}.{p_vio}->{vio_rail}")

        # 探测独立 I2C 从器件（存在 SDA & SCL 且不存在 SPI CS）
        p_sda = _pick_pin_name(pins, r"^(?:SDA|I2C_SDA)$")
        p_scl = _pick_pin_name(pins, r"^(?:SCL|I2C_SCL)$")
        p_cs = _pick_pin_name(pins, r"^(?:CS|NSS|nCS|SS|SDO|MISO)$")
        if p_sda and p_scl and not p_cs and "I2C_SDA" not in existing_nets:
            if "I2C_SDA" in nets_by_name and "I2C_SCL" in nets_by_name:
                nets_by_name["I2C_SDA"]["connections"].append({"ref": comp["ref"], "pin": p_sda})
                nets_by_name["I2C_SCL"]["connections"].append({"ref": comp["ref"], "pin": p_scl})
                repairs.append(f"{r_u}({p_sda}/{p_scl})->I2C")
            elif primary_mcu and mcu_prof.get("i2c"):
                m_sda, m_scl = mcu_prof["i2c"]
                n_sda = _get_or_create_net("I2C_SDA", "signal")
                n_scl = _get_or_create_net("I2C_SCL", "signal")
                if not _has_conn(n_sda, str(primary_mcu["ref"]).upper()):
                    n_sda["connections"].append({"ref": primary_mcu["ref"], "pin": m_sda})
                    n_scl["connections"].append({"ref": primary_mcu["ref"], "pin": m_scl})
                n_sda["connections"].append({"ref": comp["ref"], "pin": p_sda})
                n_scl["connections"].append({"ref": comp["ref"], "pin": p_scl})
                repairs.append(f"{r_u}({p_sda}/{p_scl})<->{primary_mcu['ref']}.I2C")
            elif primary_mcu and mcu_pins:
                ms = _pick_pin_name(mcu_pins, r"^SDA")
                mc = _pick_pin_name(mcu_pins, r"^SCL")
                if ms and mc:
                    n_sda = _get_or_create_net("I2C_SDA", "signal")
                    n_scl = _get_or_create_net("I2C_SCL", "signal")
                    n_sda["connections"].extend([{"ref": primary_mcu["ref"], "pin": ms}, {"ref": comp["ref"], "pin": p_sda}])
                    n_scl["connections"].extend([{"ref": primary_mcu["ref"], "pin": mc}, {"ref": comp["ref"], "pin": p_scl}])
                    repairs.append(f"{r_u}<->{primary_mcu['ref']}({ms}/{mc}).I2C")

        # 探测独立 SPI 从器件（同时有 SCK/CLK、MISO/DO/SDO、MOSI/DI/SDA、CS/CS#/NSS）
        p_sck = _pick_pin_name(pins, r"^(?:SCK|SCLK|CLK)$")
        p_miso = _pick_pin_name(pins, r"^(?:MISO|SDO|DO|SO)$")
        p_mosi = _pick_pin_name(pins, r"^(?:MOSI|SDI|DI|SI|SDA)$")
        p_ncs = _pick_pin_name(pins, r"^(?:CS|NSS|nCS|SS|SPI_CS)$")
        spi_mcu_pins = mcu_prof.get("spi")
        if not spi_mcu_pins and primary_mcu and mcu_pins:
            m_sck_fb = _pick_pin_name(mcu_pins, r"^(?:SCK|SCLK|SPI\d*_SCK)$")
            m_miso_fb = _pick_pin_name(mcu_pins, r"^(?:MISO|SPI\d*_MISO)$")
            m_mosi_fb = _pick_pin_name(mcu_pins, r"^(?:MOSI|SPI\d*_MOSI)$")
            m_cs_fb = _pick_pin_name(mcu_pins, r"^(?:NSS|CS|nCS|SPI\d*_NSS)$")
            if m_sck_fb and m_miso_fb and m_mosi_fb and m_cs_fb:
                spi_mcu_pins = (m_sck_fb, m_miso_fb, m_mosi_fb, m_cs_fb)
        if p_sck and p_mosi and p_ncs and "SPI_SCK" not in existing_nets and not (existing_nets & {"FOC_SCLK", "FOC_SDI", "FOC_SDO", "FOC_SCS"}) and primary_mcu and spi_mcu_pins:
            m_sck, m_miso, m_mosi, m_cs = spi_mcu_pins
            n_sck = _get_or_create_net("SPI_SCK", "signal")
            n_mosi = _get_or_create_net("SPI_MOSI", "signal")
            if not _has_conn(n_sck, str(primary_mcu["ref"]).upper()):
                n_sck["connections"].append({"ref": primary_mcu["ref"], "pin": m_sck})
                n_mosi["connections"].append({"ref": primary_mcu["ref"], "pin": m_mosi})
            n_sck["connections"].append({"ref": comp["ref"], "pin": p_sck})
            n_mosi["connections"].append({"ref": comp["ref"], "pin": p_mosi})
            if p_miso:
                n_miso = _get_or_create_net("SPI_MISO", "signal")
                if not _has_conn(n_miso, str(primary_mcu["ref"]).upper()):
                    n_miso["connections"].append({"ref": primary_mcu["ref"], "pin": m_miso})
                n_miso["connections"].append({"ref": comp["ref"], "pin": p_miso})
            cs_net_name = "SPI_CS" if "SPI_CS" not in nets_by_name else f"SPI_CS_{r_u}"
            mcu_u = str(primary_mcu["ref"]).upper()
            mcu_used = wired_pins_by_ref.setdefault(mcu_u, set())
            if "SPI_CS" not in nets_by_name:
                cs_pin = m_cs
            else:
                pool_cs = list(mcu_prof.get("leds") or []) + list(mcu_prof.get("keys") or [])
                cs_pin = next((gp for gp in pool_cs if gp.upper() not in mcu_used), m_cs)
            mcu_used.add(str(cs_pin).upper())
            n_cs = _get_or_create_net(cs_net_name, "signal")
            n_cs["connections"].extend([{"ref": primary_mcu["ref"], "pin": cs_pin}, {"ref": comp["ref"], "pin": p_ncs}])
            repairs.append(f"{r_u}<->{primary_mcu['ref']}.SPI")

        # 探测独立 UART 芯片（有 TXD/TX 与 RXD/RX；排除已接入 CAN/RS485 总线的收发器）
        p_tx = _pick_pin_name(pins, r"^(?:TXD|TX|U0TXD|TXD0)$")
        p_rx = _pick_pin_name(pins, r"^(?:RXD|RX|U0RXD|RXD0)$")
        comp_low_u = f"{comp.get('name', '')} {comp.get('keyword', '')}".lower()
        is_fieldbus_xcvr = bool(
            re.search(r"tja1050|sn65hvd230|max485|sp3485|can|rs485", comp_low_u)
            or (existing_nets & {"CAN_TX", "CAN_RX", "CANH", "CANL", "RS485_TX", "RS485_RX"})
        )
        if p_tx and p_rx and not is_fieldbus_xcvr and "UART_TX" not in existing_nets and "UART_RX" not in existing_nets and primary_mcu and mcu_prof.get("uart"):
            m_tx, m_rx = mcu_prof["uart"]
            if "UART_TX" not in nets_by_name and "UART_RX" not in nets_by_name:
                n_utx = _get_or_create_net("UART_TX", "signal")
                n_urx = _get_or_create_net("UART_RX", "signal")
                n_utx["connections"].extend([{"ref": primary_mcu["ref"], "pin": m_tx}, {"ref": comp["ref"], "pin": p_rx}])
                n_urx["connections"].extend([{"ref": primary_mcu["ref"], "pin": m_rx}, {"ref": comp["ref"], "pin": p_tx}])
                repairs.append(f"{r_u}<->{primary_mcu['ref']}.UART")

    wish.nets = [n for n in wish.nets if len(n.get("connections", [])) >= 2]
    wish.pin_connection_table = _build_pin_connection_table(wish.nets)
    wish.electrical_audit = audit_wish_electrical_rules(wish)
    return repairs


def _repair_model_wish(wish: Wish, baseline_text: str) -> List[str]:
    """
    校验并自动修复大模型输出电路 JSON 的常见电气/规范缺失：
    - 剔除单脚悬空网（SHOWDANDLING）
    - 对照基础解析保留 reconciliation 核对清单
    - 自动补齐 LED 串联限流电阻、Type-C CC 5.1kΩ、5V->3V3 LDO 隔离、IC 去耦电容、I2C 上拉与晶振负载电容
    """
    fixes: List[str] = []
    baseline = parse_wish(baseline_text, wish.project_name)
    if baseline.reconciliation and not wish.reconciliation:
        wish.reconciliation = baseline.reconciliation

    _repairable_buses = {"CANH", "CANL", "I2C_SDA", "I2C_SCL", "HSE_IN", "HSE_OUT"}
    wish.nets = [
        n for n in (wish.nets or [])
        if len(n.get("connections") or []) >= 2 or str(n.get("name", "")).upper() in _repairable_buses
    ]
    comps = wish.components
    used_refs = {str(c.get("ref", "")).upper() for c in comps if c.get("ref")}
    comp_map = {str(c.get("ref", "")).upper(): c for c in comps if c.get("ref")}

    def _add_comp(name: str, c_number: str, keyword: str, role: str, reason: str) -> dict:
        ref = _next_ref(_infer_prefix(name, role), used_refs)
        c = {
            "ref": ref, "name": name, "c_number": c_number, "keyword": keyword,
            "quantity": 1, "role": role, "fallback_name": name,
            "auto_added": True, "auto_added_reason": reason,
        }
        comps.append(c)
        comp_map[ref.upper()] = c
        return c

    def _find_or_create_net(name: str, ntype: str) -> dict:
        for n in wish.nets:
            if str(n.get("name", "")).upper() == name.upper():
                return n
        nd = {"name": name, "type": ntype, "connections": []}
        wish.nets.append(nd)
        return nd

    gnd_net = _find_or_create_net("GND", "ground")

    # 1) 拦截并修复 LLM 将离散 LED 阳极直接挂接在电源轨的情况
    for n in wish.nets:
        nname_u = str(n.get("name", "")).upper()
        is_pwr = str(n.get("type", "")).lower() == "power" or re.match(r"^(?:VCC|VDD|VBUS|VBAT|5V|3V3|12V|24V)$", nname_u)
        if not is_pwr:
            continue
        is_hv = nname_u in ("12V", "24V", "+12V", "+24V")
        is_24v = nname_u in ("24V", "+24V")
        updated_conns = []
        for idx_c, cn in enumerate(list(n.get("connections") or [])):
            ru = str(cn.get("ref", "")).upper()
            pu = str(cn.get("pin", "")).upper()
            comp = comp_map.get(ru)
            if comp and comp.get("role") == "led" and int(comp.get("quantity", 1)) <= 12 and "ws2812" not in comp.get("name", "").lower() and pu in ("A", "1", "+"):
                r_ser = _add_comp(
                    "0603WAF1002T5E" if is_24v else ("0603WAF4701T5E" if is_hv else "0603WAF1001T5E"),
                    "C25804" if is_24v else ("C23162" if is_hv else "C21190"),
                    "10kΩ LED限流电阻" if is_24v else ("4.7kΩ LED限流电阻" if is_hv else "1kΩ LED限流电阻"),
                    "passive",
                    "Auto-repaired LED series resistor",
                )
                updated_conns.append({"ref": r_ser["ref"], "pin": "1"})
                wish.nets.append({
                    "name": f"LED_R_{ru}_{idx_c}", "type": "signal",
                    "connections": [{"ref": r_ser["ref"], "pin": "2"}, {"ref": comp["ref"], "pin": cn["pin"]}],
                })
                fixes.append(f"inserted series R {r_ser['ref']} for {ru}")
            else:
                updated_conns.append(cn)
        n["connections"] = updated_conns

    # 2) 修复 Type-C 缺少 CC1/CC2 5.1kΩ 下拉
    typec_comps = [c for c in comps if c.get("role") == "connector" and re.search(r"type-c|usb-c", f"{c.get('name', '')} {c.get('keyword', '')}", re.I)]
    for jc in typec_comps:
        ju = str(jc["ref"]).upper()
        has_cc = any(
            str(cn.get("ref", "")).upper() == ju and str(cn.get("pin", "")).upper() in ("CC1", "CC2", "A5", "B5")
            for n in wish.nets for cn in (n.get("connections") or [])
        )
        if not has_cc:
            r1 = _add_comp("0603WAF5101T5E", "C23186", "Type-C CC1 5.1kΩ下拉", "passive", "Auto-repaired CC1")
            r2 = _add_comp("0603WAF5101T5E", "C23186", "Type-C CC2 5.1kΩ下拉", "passive", "Auto-repaired CC2")
            wish.nets.extend([
                {"name": f"USB_CC1_{ju}", "type": "signal", "connections": [{"ref": jc["ref"], "pin": "CC1"}, {"ref": r1["ref"], "pin": "1"}]},
                {"name": f"USB_CC2_{ju}", "type": "signal", "connections": [{"ref": jc["ref"], "pin": "CC2"}, {"ref": r2["ref"], "pin": "1"}]},
            ])
            gnd_net["connections"].extend([{"ref": r1["ref"], "pin": "2"}, {"ref": r2["ref"], "pin": "2"}])
            fixes.append(f"added dual 5.1k CC pull-down for {ju}")

    # 3) 修复 3.3V MCU/传感器误接 5V/12V/24V/VBUS
    moved_3v3: List[dict] = []
    for n in wish.nets:
        nu = str(n.get("name", "")).upper()
        if nu in ("5V", "12V", "24V", "VBUS", "+5V", "+12V", "+24V"):
            kept = []
            for cn in (n.get("connections") or []):
                ru = str(cn.get("ref", "")).upper()
                comp = comp_map.get(ru) or {}
                nl = f"{comp.get('name', '')} {comp.get('keyword', '')}".lower()
                if re.search(r"ch32|stm32|esp32|rp2040|lsm6ds3|sn65hvd230", nl) and re.search(r"VDD|VCC|IOVDD", str(cn.get("pin", "")), re.I):
                    moved_3v3.append(cn)
                    fixes.append(f"isolated {ru}.{cn.get('pin')} from {nu} to 3V3")
                else:
                    kept.append(cn)
            n["connections"] = kept
    if moved_3v3:
        n33 = _find_or_create_net("3V3", "power")
        n33["connections"].extend(moved_3v3)
        has_ldo = any(re.search(r"ams1117|me6211", c.get("name", ""), re.I) for c in comps)
        if not has_ldo:
            ldo = _add_comp("AMS1117-3.3", "C2891839", "AMS1117-3.3稳压", "ic", "Auto-repaired 5V->3V3 LDO")
            n5 = _find_or_create_net("5V" if any(str(x.get("name", "")).upper() == "5V" for x in wish.nets) else "VBUS", "power")
            n5["connections"].append({"ref": ldo["ref"], "pin": "VIN"})
            n33["connections"].append({"ref": ldo["ref"], "pin": "VOUT"})
            gnd_net["connections"].append({"ref": ldo["ref"], "pin": "GND"})

    # 4) 修复缺少 IC 去耦电容、I2C 上拉与晶振双 22pF
    has_cap = any(str(c.get("ref", "")).upper().startswith("C") for c in comps)
    if not has_cap and any(c.get("role") == "ic" for c in comps):
        c_dec = _add_comp("CC0603KRX7R9BB104", "C14663", "100nF 去耦电容", "passive", "Auto-repaired decoupling")
        pwr = next((n for n in wish.nets if str(n.get("type", "")).lower() == "power" and len(n.get("connections") or []) >= 2), None)
        if pwr:
            pwr["connections"].append({"ref": c_dec["ref"], "pin": "1"})
            gnd_net["connections"].append({"ref": c_dec["ref"], "pin": "2"})
            fixes.append(f"added 100nF decoupling {c_dec['ref']}")

    for i2c_name in ("I2C_SDA", "I2C_SCL"):
        n_i2c = next((n for n in wish.nets if str(n.get("name", "")).upper() == i2c_name), None)
        if n_i2c and not any(str(cn.get("ref", "")).upper().startswith("R") for cn in (n_i2c.get("connections") or [])):
            r_pu = _add_comp("0603WAF4701T5E", "C23162", f"4.7kΩ {i2c_name}上拉", "passive", "Auto-repaired I2C pull-up")
            n_pwr = next(
                (n for target in ("3V3", "VCC", "5V") for n in wish.nets if str(n.get("name", "")).upper() == target),
                None,
            )
            if n_pwr:
                n_pwr["connections"].append({"ref": r_pu["ref"], "pin": "1"})
                n_i2c["connections"].append({"ref": r_pu["ref"], "pin": "2"})
                fixes.append(f"added 4.7k pull-up {r_pu['ref']} on {i2c_name}")

    for hse_name in ("HSE_IN", "HSE_OUT"):
        n_hse = next((n for n in wish.nets if str(n.get("name", "")).upper() == hse_name), None)
        if n_hse and not any(str(cn.get("ref", "")).upper().startswith("C") for cn in (n_hse.get("connections") or [])):
            c_xt = _add_comp("CC0603JRNPO9BN220", "C105620", "22pF 晶振负载电容", "passive", "Auto-repaired crystal load cap")
            n_hse["connections"].append({"ref": c_xt["ref"], "pin": "1"})
            gnd_net["connections"].append({"ref": c_xt["ref"], "pin": "2"})
            fixes.append(f"added 22pF load cap {c_xt['ref']} on {hse_name}")

    # 5) 若 CAN 总线缺少 120Ω 终端电阻则自动补齐；剔除网络内重复引脚条目
    n_canh = next((n for n in wish.nets if str(n.get("name", "")).upper() == "CANH"), None)
    n_canl = next((n for n in wish.nets if str(n.get("name", "")).upper() == "CANL"), None)
    if n_canh and n_canl and not any(str(cn.get("ref", "")).upper().startswith("R") for cn in (n_canh.get("connections") or [])):
        r_can = _add_comp("0603WAF1200T5E", "C22787", "120Ω CAN终端电阻", "passive", "Auto-repaired CAN termination")
        n_canh["connections"].append({"ref": r_can["ref"], "pin": "1"})
        n_canl["connections"].append({"ref": r_can["ref"], "pin": "2"})
        fixes.append(f"added 120R CAN termination {r_can['ref']}")

    pwr_names_u = {"VCC", "VDD", "VBUS", "VBAT", "5V", "3V3", "12V", "24V", "1V1_CORE", "GND", "VSS"}
    mcu_comps_r = [
        c for c in comps
        if c.get("role") == "ic" and re.search(r"ch32|stm32|gd32|esp32|rp2040|atmega|nrf52", f"{c.get('name', '')} {c.get('keyword', '')}", re.I)
    ]
    for mcu_r in mcu_comps_r:
        mu = str(mcu_r["ref"]).upper()
        has_sig = any(
            str(cn.get("ref", "")).upper() == mu
            and str(n.get("name", "")).upper() not in pwr_names_u
            and str(n.get("type", "")).lower() not in ("power", "ground")
            for n in wish.nets
            for cn in (n.get("connections") or [])
        )
        if not has_sig:
            prof_r = _mcu_profile_for_comp(mcu_r)
            if typec_comps and prof_r.get("usb"):
                dp_p, dm_p = prof_r["usb"]
                jc0 = typec_comps[0]
                wish.nets.extend([
                    {"name": "USB_DP", "type": "signal", "connections": [{"ref": mcu_r["ref"], "pin": dp_p}, {"ref": jc0["ref"], "pin": "A6"}, {"ref": jc0["ref"], "pin": "B6"}]},
                    {"name": "USB_DM", "type": "signal", "connections": [{"ref": mcu_r["ref"], "pin": dm_p}, {"ref": jc0["ref"], "pin": "A7"}, {"ref": jc0["ref"], "pin": "B7"}]},
                ])
                fixes.append(f"connected {mu} USB DP/DM to {jc0['ref']}")

    dedup_nets: List[dict] = []
    for n in wish.nets:
        seen_c: set = set()
        uniq_c = []
        for cn in (n.get("connections") or []):
            key_c = (str(cn.get("ref", "")).strip().upper(), str(cn.get("pin", "")).strip().upper())
            if key_c[0] and key_c[1] and key_c not in seen_c:
                seen_c.add(key_c)
                uniq_c.append(cn)
        if len(uniq_c) >= 2:
            n["connections"] = uniq_c
            dedup_nets.append(n)
    wish.nets = dedup_nets
    wish.pin_connection_table = _build_pin_connection_table(wish.nets)
    return fixes


# ========== 愿望解析（子句/条目精确对账 + 通用器件库映射） ==========

_CN_BIG_NUM = {**_CN_NUM}
_IGNORED_MODEL_TOKENS = {
    "DRC", "PCB", "BOM", "PNP", "GERBER", "GPIO", "UART", "I2C", "IIC", "SPI", "PWM",
    "ADC", "DAC", "SWD", "JTAG", "CAN", "USB", "VBUS", "GND", "VCC", "VDD", "VSS",
    "VDDIO", "VDDA", "VSSA", "VOUT", "VIN", "VBAT", "3V3", "5V", "12V", "24V", "1V8",
    "MM", "OZ", "MHZ", "KHZ", "HZ", "FOC", "MCU", "LDO", "DCDC", "BUCK", "BOOST",
    "IMU", "LED", "RGB", "SMD", "SMT", "LCSC", "EDA", "LCEDA", "RESET", "BOOT", "BOOT0",
    "NRST", "MODE", "TX", "RX", "TXD", "RXD", "SDA", "SCL", "SCK", "MISO", "MOSI",
    "CS", "OUT", "IN", "EN", "NC", "HSE", "LSE", "CC", "CC1", "CC2", "DP", "DM",
    "RF", "BLE", "WIFI", "TTL", "RS485", "RS232", "SOP8", "ESOP8", "QFN", "LQFP",
    "SOT23", "TO252", "DFN", "DO214", "0402", "0603", "0805", "1206", "USB2", "USB3",
    "TYPE", "PRO", "MAX", "MIN", "DC12V", "DC24V", "AC220V", "NONE", "NULL", "TRUE", "FALSE",
}
_QTY_UNIT_RE = r"(?:颗|个|只|片|枚|粒|条|根|套|组)"
_CN_TOKEN_RE = r"(?:[一二两三四五六七八九十]+)"


def _parse_int_or_cn_ext(token: str, default: int = 1) -> int:
    t = str(token or "").strip()
    if not t:
        return default
    if t.isdigit():
        return int(t)
    if t in _CN_BIG_NUM:
        return _CN_BIG_NUM[t]
    # 支持 十一..九十九
    if "十" in t:
        parts = t.split("十", 1)
        tens = 1 if not parts[0] else _CN_BIG_NUM.get(parts[0], 0)
        ones = 0 if not parts[1] else _CN_BIG_NUM.get(parts[1], 0)
        val = tens * 10 + ones
        if val > 0:
            return val
    return default


def _split_wish_clauses(text: str) -> List[str]:
    """按顶层分隔符拆分子句，保留括号内信息（如（0402，256 颗））并保护 数量:4。"""
    norm = text.replace("\r\n", "\n")
    raw_clauses: List[str] = []
    for line in norm.split("\n"):
        line_clean = re.sub(r"^\s*(?:[-*+•]|\d+[.)、])\s*", "", line).strip()
        if not line_clean or line_clean.startswith("#"):
            continue
        depth = 0
        buf: List[str] = []
        i = 0
        while i < len(line_clean):
            ch = line_clean[i]
            if ch in "(（[【":
                depth += 1
                buf.append(ch)
            elif ch in ")）]】":
                depth = max(0, depth - 1)
                buf.append(ch)
            elif depth == 0:
                if ch in ";；。!！？?，,、":
                    seg = "".join(buf).strip()
                    if seg:
                        raw_clauses.append(seg)
                    buf = []
                elif ch in "：:":
                    prefix_s = "".join(buf).strip()
                    if re.search(r"(?:数量|qty|层数|板尺寸|铜厚|安装孔|name)$", prefix_s, re.I):
                        buf.append(ch)
                    else:
                        if prefix_s:
                            raw_clauses.append(prefix_s)
                        buf = []
                elif ch == "+" and i > 0 and line_clean[i - 1].isspace() and i + 1 < len(line_clean) and (line_clean[i + 1].isspace() or not line_clean[i + 1].isascii()):
                    seg = "".join(buf).strip()
                    if seg:
                        raw_clauses.append(seg)
                    buf = []
                else:
                    buf.append(ch)
            else:
                buf.append(ch)
            i += 1
        tail = "".join(buf).strip()
        if tail:
            raw_clauses.append(tail)

    # 谨慎拆分 "A 和 B" / "A 以及 B"（仅当两侧均包含可识别器件）
    final_clauses: List[str] = []
    for rc in raw_clauses:
        parts = re.split(r"\s*(?:以及|外加|并配|配以)\s*", rc)
        for p in parts:
            sub = re.split(r"(?<=[\u4e00-\u9fffA-Za-z0-9)）])\s*(?:和|与)\s*", p)
            if len(sub) > 1 and all(_clause_has_part_hint(s) for s in sub):
                final_clauses.extend([s.strip() for s in sub if s.strip()])
            elif p.strip():
                final_clauses.append(p.strip())
    return final_clauses


def _match_keyword_spans(clause: str) -> List[dict]:
    """在子句内以严格边界规则查找不重叠的 KNOWN_PARTS 命中项。"""
    lower_c = clause.lower()
    has_led_hint = ("led" in lower_c or "灯" in clause or "点阵" in clause)
    candidates: List[dict] = []

    for idx, (keyword, search_name, c_num, role, prefix, fallback_name) in enumerate(KNOWN_PARTS):
        if keyword == "0402" and not has_led_hint:
            continue
        if keyword.startswith("CAN") and re.search(r"tja1050|sn65hvd230", lower_c):
            continue
        kw_esc = re.escape(keyword)
        pat_prefix = r"(?<![A-Za-z0-9.])" if keyword[0].isalnum() else ""
        # 对阻容值与纯数字型号禁止右侧紧接数字，避免 5.1k 误吞或 555 误配 C504549
        is_val_kw = bool(re.match(r"^\d+(?:\.\d+)?\s*(?:k|ω|欧|nf|uf|µf|pf)?$", keyword, re.I))
        pat_suffix = r"(?!\d)" if (is_val_kw or keyword.isdigit()) else ""
        if keyword in ("555", "0402", "CAN"):
            pat_suffix = r"(?![A-Za-z0-9])"
        regex = re.compile(pat_prefix + kw_esc + pat_suffix, 0 if keyword == "CAN" else re.I)
        for m in regex.finditer(clause):
            candidates.append({
                "idx": idx,
                "start": m.start(),
                "end": m.end(),
                "len": m.end() - m.start(),
                "keyword": keyword,
                "search_name": search_name,
                "c_number": c_num,
                "role": role,
                "prefix": prefix,
                "fallback_name": fallback_name,
            })

    # 自定义阻容感数值（如 330Ω / 470Ω / 4.7uF / 22uH）优先生效，屏蔽同子句通用"电阻/电容"
    has_custom_r = bool(re.search(r"\b\d+(?:\.\d+)?\s*(?:kω|mω|ω|ohm|欧|k\b)\s*(?:的)?\s*(?:贴片|0402|0603|0805)?\s*电阻", clause, re.I))
    has_custom_c = bool(re.search(r"\b\d+(?:\.\d+)?\s*(?:uf|µf|nf|pf)\s*(?:的)?\s*(?:贴片|0402|0603|0805)?\s*电容", clause, re.I))

    has_specific_led_pkg = any(
        c["role"] == "led" and ("0402" in c["keyword"].lower() or "ws2812" in c["keyword"].lower())
        for c in candidates
    )

    candidates.sort(key=lambda x: (-x["len"], x["idx"], x["start"]))
    chosen: List[dict] = []
    for cand in candidates:
        if any(not (cand["end"] <= ch["start"] or cand["start"] >= ch["end"]) for ch in chosen):
            continue
        if any(
            ch["search_name"].lower() == cand["search_name"].lower() and ch["role"] == cand["role"]
            for ch in chosen
        ):
            continue
        if has_specific_led_pkg and cand["role"] == "led" and cand["keyword"] in ("红色 LED", "红色LED", "LED 0603", "LED"):
            continue
        if cand["keyword"] in ("电阻", "电阻 0603") and (
            any(ch["role"] == "passive" and ch["prefix"] == "R" for ch in chosen) or has_custom_r
        ):
            continue
        if cand["keyword"] in ("电容", "电容 0603") and (
            any(ch["role"] == "passive" and ch["prefix"] == "C" for ch in chosen) or has_custom_c
        ):
            continue
        chosen.append(cand)

    chosen.sort(key=lambda x: x["start"])
    return chosen


def _extract_unknown_model_hits(clause: str, covered_spans: List[Tuple[int, int]], prior_hits: Optional[List[dict]] = None) -> List[dict]:
    """抽取未录入 KNOWN_PARTS 的通用芯片型号/自定义阻容值，确保任意型号均可交由官方库检索。"""
    hits: List[dict] = []
    existing_c = {str(h.get("c_number", "")).upper() for h in (prior_hits or []) if h.get("c_number")}

    def _overlaps(s: int, e: int) -> bool:
        return any(not (e <= cs or s >= ce) for cs, ce in covered_spans)

    # 1) 自定义阻容感（如 470Ω 电阻、4.7uF 电容、22uH 电感）
    for m in re.finditer(r"(\d+(?:\.\d+)?\s*(?:kω|k\b|mω|ω|ohm|欧|uf|µf|nf|pf|uh|mh))\s*(?:贴片|0402|0603|0805|功率)?\s*(电阻|电容|电感)", clause, re.I):
        if _overlaps(m.start(), m.end()):
            continue
        val = re.sub(r"\s+", "", m.group(1))
        kind = m.group(2)
        pref = "C" if "电容" in kind else ("L" if "电感" in kind else "R")
        hits.append({
            "start": m.start(),
            "end": m.end(),
            "keyword": f"{val} {kind}",
            "search_name": f"{val} {kind}" if pref == "L" else f"0603 {val}",
            "c_number": "",
            "role": "passive",
            "prefix": pref,
            "fallback_name": "0603WAF1002T5E" if pref == "R" else ("CC0603KRX7R9BB104" if pref == "C" else kind),
        })
        covered_spans.append((m.start(), m.end()))

    # 2) 英文+数字半导体型号（如 DRV8301, INA240A2, ATmega328P, W25Q32, L7805, LM358, XL4015）
    for m in re.finditer(r"\b([A-Za-z][A-Za-z0-9_-]*\d+[A-Za-z0-9_.-]*)\b", clause):
        tok = m.group(1)
        if len(tok) < 4 or _overlaps(m.start(), m.end()):
            continue
        up = tok.upper()
        if up in _IGNORED_MODEL_TOKENS or re.match(r"^(?:C\d{4,}|IN\d+|L\d+|M\d+(?:X\d+)?|X\d+|QTY\d+|P[A-H]\d+|GPIO\d+|IO\d+|CH\d+|U\d+|R\d+|D\d+|J\d+|Q\d+|K\d+|SW\d+|Y\d+|F\d+|BZ\d+|\d+V\d*|\d+(?:\.\d+)?(?:MHZ|KHZ|HZ|UF|NF|PF|MM|OZ))$", up):
            continue
        # 排除紧随 x / * / mm 的尺寸前缀
        if re.match(r"^\d+x\d+$", up, re.I):
            continue
        role = "ic"
        pref = "U"
        if re.search(r"LED", up):
            role, pref = "led", "D"
        elif re.search(r"^(?:USB|RJ|XH|PH|JST|DF|SMA)", up):
            role, pref = "connector", "J"
        hits.append({
            "start": m.start(),
            "end": m.end(),
            "keyword": tok,
            "search_name": tok,
            "c_number": "",
            "role": role,
            "prefix": pref,
            "fallback_name": tok,
        })
        covered_spans.append((m.start(), m.end()))

    # 3) 显式立创 C 号（仅当未被同子句内其他命中吸收时保留）
    for m in re.finditer(r"\b(C\d{4,})\b", clause, re.I):
        if _overlaps(m.start(), m.end()):
            continue
        c_num = m.group(1).upper()
        if c_num in existing_c:
            continue
        if not hits and not prior_hits:
            hits.append({
                "start": m.start(),
                "end": m.end(),
                "keyword": c_num,
                "search_name": c_num,
                "c_number": c_num,
                "role": "ic",
                "prefix": "U",
                "fallback_name": c_num,
            })
            covered_spans.append((m.start(), m.end()))
    return hits


def _clause_has_part_hint(clause: str) -> bool:
    return bool(_match_keyword_spans(clause) or _extract_unknown_model_hits(clause, []))


def _mask_non_qty_tokens(text: str, extra_strip: Optional[List[str]] = None) -> str:
    s = text
    for tok in (extra_strip or []):
        if tok:
            s = re.sub(re.escape(tok), " ", s, flags=re.I)
    # 剔除 LCSC C 号与板框/阵型尺寸、安装孔、层数、电气单位，防止误当成数量
    s = re.sub(r"\bC\d{4,}\b", " ", s, flags=re.I)
    s = re.sub(r"\b\d+(?:\.\d+)?\s*[x×*]\s*\d+(?:\.\d+)?\s*(?:mm|cm|m|p|阵|点阵)?\b", " ", s, flags=re.I)
    s = re.sub(r"\d+\s*个?\s*安装孔", " ", s)
    s = re.sub(r"(?:层数\s*[：:]?\s*)?(?:\d+|" + _CN_TOKEN_RE + r")\s*层板?", " ", s)
    s = re.sub(r"做[一两]?\s*块", " ", s)
    s = re.sub(
        r"\d+(?:\.\d+)?\s*(?:oz|v\d*|mv|kv|a|ma|ua|w|mw|ω|ohm|欧|kω|mω|k\b|mhz|khz|hz|uf|µf|nf|pf|uh|mh|nh|mm|cm|节|轴|路|位|pin|pins|p)(?!\s*" + _QTY_UNIT_RE + ")",
        " ",
        s,
        flags=re.I,
    )
    return s


def _extract_qty_from_window(window: str, strip_tokens: Optional[List[str]] = None) -> int:
    cleaned = _mask_non_qty_tokens(window, strip_tokens)
    for pat in (
        r"(?:数量|qty)\s*[：:=]\s*(\d+|" + _CN_TOKEN_RE + r")",
        r"(?<![A-Za-z0-9])[x×*]\s*(\d+)\b",
        r"(\d+)\s*pcs\b",
        r"(\d+|" + _CN_TOKEN_RE + r")\s*" + _QTY_UNIT_RE,
    ):
        m = re.search(pat, cleaned, re.I)
        if m:
            return min(max(_parse_int_or_cn_ext(m.group(1), 1), 1), 256)
    return 1


def _parse_clause_items(clause: str, source: str) -> List[dict]:
    """解析单个子句内的所有器件与精确数量、C号与配色语义。"""
    c_numbers = [c.upper() for c in re.findall(r"\b(C\d{4,})\b", clause, re.I)]
    known_hits = _match_keyword_spans(clause)
    covered = [(h["start"], h["end"]) for h in known_hits]
    unknown_hits = _extract_unknown_model_hits(clause, covered, prior_hits=known_hits)

    all_hits = sorted(known_hits + unknown_hits, key=lambda h: h["start"])

    # 在 ## 关键器件 段落中，若存在未命中已知词或型号的纯中文条目（如 "- 电压传感器"），保留供库检索
    if not all_hits and source == "parts_section":
        if not re.search(r"可选|板尺寸|层数|铜厚|安装孔|drc|gerber|bom|坐标", clause, re.I):
            name_clean = re.sub(r"(?:数量|qty)\s*[：:=]\s*\S+|(?<![A-Za-z0-9])[x×*]\s*\d+\b|\b\d+\s*pcs\b|(\d+|" + _CN_TOKEN_RE + r")\s*" + _QTY_UNIT_RE, "", clause, flags=re.I).strip(" ：:-")
            if name_clean and len(name_clean) >= 2:
                all_hits = [{
                    "start": 0, "end": len(clause), "keyword": name_clean, "search_name": name_clean,
                    "c_number": c_numbers[0] if c_numbers else "", "role": "ic",
                    "prefix": _infer_prefix(name_clean, "ic"), "fallback_name": name_clean,
                }]

    if not all_hits:
        return []

    parsed: List[dict] = []
    for idx, hit in enumerate(all_hits):
        if len(all_hits) == 1:
            qty = _extract_qty_from_window(clause, [hit["keyword"], hit["search_name"]])
            assigned_c = hit["c_number"] or (c_numbers[0] if c_numbers else "")
            label = clause if source == "parts_section" else hit["keyword"]
        else:
            prev_end = all_hits[idx - 1]["end"] if idx > 0 else 0
            next_start = all_hits[idx + 1]["start"] if idx + 1 < len(all_hits) else len(clause)
            left_win = clause[prev_end:hit["start"]]
            right_win = clause[hit["end"]:next_start]
            # 对多命中子句，优先看紧挨左侧前缀数量（如 "3颗 LED"），再看紧挨右侧后缀（如 "LED x3"）
            m_left = re.search(r"(\d+|" + _CN_TOKEN_RE + r")\s*" + _QTY_UNIT_RE + r"\s*(?:的)?\s*$", _mask_non_qty_tokens(left_win))
            if m_left:
                qty = min(max(_parse_int_or_cn_ext(m_left.group(1), 1), 1), 256)
            else:
                # 剔除右侧末尾可能属于下一项的 "3颗" 前缀
                right_trimmed = re.sub(r"(\d+|" + _CN_TOKEN_RE + r")\s*" + _QTY_UNIT_RE + r"\s*(?:的)?\s*$", "", right_win)
                qty = _extract_qty_from_window(right_trimmed, [hit["keyword"], hit["search_name"]])
            c_local = re.findall(r"\b(C\d{4,})\b", clause[prev_end:next_start], re.I)
            assigned_c = hit["c_number"] or (c_local[0].upper() if c_local else "")
            label = hit["keyword"]

        search_name = hit["search_name"]
        c_num = assigned_c
        # 显式指明非红色 LED 时，不沿用红色 KT-0603R 的 C2286，交给官方库搜对应色温器件
        local_slice = clause if len(all_hits) == 1 else clause[max(0, hit["start"] - 6):min(len(clause), hit["end"] + 6)]
        if hit["role"] == "led" and search_name == "KT-0603R":
            m_col = re.search(r"(绿色|绿光|蓝色|蓝光|黄色|黄光|白色|白光|橙色|双色|RGB)", local_slice, re.I)
            if m_col:
                col_word = m_col.group(1)
                search_name = f"0603 {col_word} LED"
                c_num = ""

        parsed.append({
            "source": source,
            "raw_clause": clause,
            "requested_name": label,
            "keyword": hit["keyword"],
            "search_name": search_name,
            "c_number": c_num,
            "quantity": qty,
            "role": hit["role"],
            "prefix": hit["prefix"],
            "fallback_name": hit["fallback_name"],
        })
    return parsed


def parse_wish(wish_text: str, project_name: str = "") -> Wish:
    """
    从愿望文本解析出精确对齐的器件清单、reconciliation 对账表、Pin-to-Net 网络表、
    PCB 约束与静态电气工程审计结果（支持固定模板段落、任意型号与多规格清单）。
    """
    norm_text = wish_text.replace("\r\n", "\n")
    has_sections = bool(re.search(r"(?:^|\n)##\s*(?:我想要|关键器件|核心器件|BOM|器件清单|PCB\s*约束)", norm_text))
    if has_sections:
        sections = extract_wish_sections(norm_text)
        parts_text = sections["parts_text"]
        goal_text = sections["goal"]
        pcb_text = sections["pcb_text"]
        meta_text = "\n".join(x for x in (goal_text, pcb_text, sections["acceptance_text"]) if x)
        if sections["project_name"] and not project_name:
            project_name = sections["project_name"]
    else:
        parts_text = ""
        goal_text = norm_text
        pcb_text = norm_text
        meta_text = norm_text

    wish = Wish(raw=goal_text or norm_text, project_name=project_name or "wishforge_board")
    used_refs: set = set()
    parsed_items: List[dict] = []

    # 1) 优先解析 "## 关键器件" 显式 BOM（逐行精确保留不同阻值/容值/颜色与数量，绝不互相吞并）
    if parts_text:
        for cl in _split_wish_clauses(parts_text):
            parsed_items.extend(_parse_clause_items(cl, "parts_section"))

    parts_covered_names = {p["search_name"].lower() for p in parsed_items}
    parts_covered_c = {p["c_number"].upper() for p in parsed_items if p["c_number"]}
    parts_covered_roles = {p["role"] for p in parsed_items if p["role"] in ("led", "connector", "crystal", "switch")}
    parts_has_passive_r = any(p["prefix"] == "R" for p in parsed_items)
    parts_has_passive_c = any(p["prefix"] == "C" for p in parsed_items)

    # 2) 解析 "## 我想要"（若已在 关键器件 覆盖则不重复添加，缺项则自动补充）
    goal_seen_ic: set = set()
    for cl in _split_wish_clauses(goal_text):
        for item in _parse_clause_items(cl, "goal"):
            sname_l = item["search_name"].lower()
            c_u = item["c_number"].upper()
            if parts_text:
                if sname_l in parts_covered_names or (c_u and c_u in parts_covered_c):
                    continue
                if item["keyword"] in ("LED", "LED 0603", "0402", "0402LED") and "led" in parts_covered_roles:
                    continue
                if item["keyword"] in ("电阻", "电阻 0603") and parts_has_passive_r:
                    continue
                if item["keyword"] in ("电容", "电容 0603") and parts_has_passive_c:
                    continue
            else:
                # 纯 prose 模式防止同一颗主控/连接器/晶振被正反两句话重复生成两次
                if item["role"] in ("ic", "connector", "crystal") and item["quantity"] == 1 and sname_l in goal_seen_ic:
                    continue
            goal_seen_ic.add(sname_l)
            parsed_items.append(item)

    # 3) 展开器件清单并生成 100% 数量与名称对账单 reconciliation
    for item in parsed_items:
        qty = item["quantity"]
        refs_for_item: List[str] = []
        if qty <= 12:
            for _ in range(qty):
                ref = _next_ref(item["prefix"], used_refs)
                refs_for_item.append(ref)
                wish.components.append({
                    "ref": ref,
                    "name": item["search_name"],
                    "c_number": item["c_number"],
                    "keyword": item["keyword"],
                    "quantity": 1,
                    "role": item["role"],
                    "fallback_name": item["fallback_name"],
                })
        else:
            ref = _next_ref(item["prefix"], used_refs)
            refs_for_item.append(ref)
            wish.components.append({
                "ref": ref,
                "name": item["search_name"],
                "c_number": item["c_number"],
                "keyword": item["keyword"],
                "quantity": qty,
                "role": item["role"],
                "fallback_name": item["fallback_name"],
            })

        wish.reconciliation.append({
            "source": item["source"],
            "raw_clause": item["raw_clause"],
            "requested_name": item["requested_name"],
            "matched_name": item["search_name"],
            "c_number": item["c_number"],
            "requested_qty": qty,
            "planned_qty": qty,
            "refs": refs_for_item,
            "status": "matched" if item["c_number"] else "model_lookup_needed",
        })

    # 4) 提取板尺寸、层数、铜厚、安装孔（优先读取 PCB 约束段落）
    pcb_src = pcb_text or meta_text
    m_size = re.search(r"(\d+(?:\.\d+)?)\s*[x×]\s*(\d+(?:\.\d+)?)\s*mm", pcb_src, re.I) or re.search(r"(\d+(?:\.\d+)?)\s*[x×]\s*(\d+(?:\.\d+)?)\s*mm", norm_text, re.I)
    if m_size:
        wish.board_size = f"{m_size.group(1)}x{m_size.group(2)}mm"

    m_layers = re.search(r"(?:层数\s*[：:]?\s*(\d+|" + _CN_TOKEN_RE + r")|(\d+|" + _CN_TOKEN_RE + r")\s*层板?)", pcb_src) or re.search(r"(?:层数\s*[：:]?\s*(\d+|" + _CN_TOKEN_RE + r")|(\d+|" + _CN_TOKEN_RE + r")\s*层板?)", norm_text)
    if m_layers:
        wish.layers = _parse_int_or_cn_ext(m_layers.group(1) or m_layers.group(2), wish.layers)

    explicit_cu = False
    m_cu = re.search(r"铜厚\s*[：:]?\s*([0-9.]+\s*oz|[^\s\n，,;；]+)", pcb_src, re.I) or re.search(r"铜厚\s*[：:]?\s*([0-9.]+\s*oz|[^\s\n，,;；]+)", norm_text, re.I)
    if m_cu:
        wish.copper_weight = m_cu.group(1).strip()
        explicit_cu = True
    elif re.search(r"(?<![A-Za-z0-9])24\s*v(?![A-Za-z0-9])|大电流|foc|电机驱动|大功率", norm_text, re.I):
        wish.copper_weight = "2oz"

    m_mh = re.search(r"(?:安装孔\s*[：:]?\s*(\d+)|(\d+)\s*个?\s*安装孔)", pcb_src) or re.search(r"(?:安装孔\s*[：:]?\s*(\d+)|(\d+)\s*个?\s*安装孔)", norm_text)
    if m_mh:
        wish.mounting_holes = int(m_mh.group(1) or m_mh.group(2))

    if re.search(r"--strict-board-size|严格板尺寸|严格尺寸|禁止扩框|不扩框", norm_text, re.I):
        wish.strict_board_size = True
    if explicit_cu:
        wish.constraints.append(f"铜厚:{wish.copper_weight}")

    # 5) 约束关键词
    for kw in ["DRC", "四层", "六层", "立创编号", "贴片库有货", "功率回流", "大电流", "Gerber", "BOM"]:
        if kw.lower() in meta_text.lower() and kw not in wish.constraints:
            wish.constraints.append(kw)

    # 6) 为规则模式合成满足电力电子规则的 Pin-to-Net 电路网络表并执行静态审核
    _synthesize_rule_nets(wish)
    wish.electrical_audit = audit_wish_electrical_rules(wish)
    wish.parse_mode = "rules"
    return wish


def extract_wish_sections(text: str) -> dict:
    """
    解析 wish.md 的全部有效段落（截断于 --- 分隔线或 ## 示例 之前，防止示例内容污染真实需求）。
    """
    norm = text.replace("\r\n", "\n")
    body = re.split(r"\n---\s*\n|\n##\s*示例", norm, maxsplit=1)[0]

    name = ""
    m_name = re.search(r"^name:\s*(\S+)", body, re.M)
    if m_name:
        name = m_name.group(1).strip()

    def _section(title_regex: str) -> str:
        pat = rf"(?:^|\n)##\s*{title_regex}[^\n]*\n+(.*?)(?=\n##\s|\Z)"
        m = re.search(pat, body, re.S)
        return m.group(1).strip() if m else ""

    goal = _section(r"我想要")
    parts_sec = _section(r"(?:关键器件|核心器件|BOM|器件清单)")
    pcb_sec = _section(r"PCB\s*约束")
    accept_sec = _section(r"验收标准")

    labeled = []
    if goal:
        labeled.append(f"## 我想要\n{goal}")
    if parts_sec:
        labeled.append(f"## 关键器件\n{parts_sec}")
    if pcb_sec:
        labeled.append(f"## PCB 约束\n{pcb_sec}")
    if accept_sec:
        labeled.append(f"## 验收标准\n{accept_sec}")
    combined = "\n\n".join(labeled) if labeled else body.strip()

    return {
        "project_name": name,
        "goal": goal or body.strip(),
        "parts_text": parts_sec,
        "pcb_text": pcb_sec,
        "acceptance_text": accept_sec,
        "combined": combined,
    }


def read_wish_file(
    path: str,
    project_name: str = "",
    use_model: bool = True,
    key_file: Optional[str] = None,
    healer: Optional[SelfHealer] = None,
) -> Wish:
    """
    读取 wish.md（完整包含 我想要 + 关键器件 + PCB 约束 + 验收标准），并智能解析。
    """
    if not os.path.exists(path):
        raise FileNotFoundError(f"许愿文件不存在: {path}")
    text = Path(path).read_text(encoding="utf-8")
    sections = extract_wish_sections(text)
    effective_name = project_name or sections["project_name"] or "wishforge_board"

    if use_model:
        wish = parse_wish_smart(
            sections["combined"],
            project_name=effective_name,
            key_file=key_file,
            healer=healer,
        )
    else:
        wish = parse_wish(sections["combined"], effective_name)

    # 显式保留 "## PCB 约束" 中的硬约束（防止模型遗漏或擅自改层数/板尺寸）
    if sections["pcb_text"]:
        m_size = re.search(r"(\d+(?:\.\d+)?)\s*[x×]\s*(\d+(?:\.\d+)?)\s*mm", sections["pcb_text"], re.I)
        if m_size:
            wish.board_size = f"{m_size.group(1)}x{m_size.group(2)}mm"
        m_layers = re.search(r"(?:层数\s*[：:]?\s*(\d+|" + _CN_TOKEN_RE + r")|(\d+|" + _CN_TOKEN_RE + r")\s*层)", sections["pcb_text"])
        if m_layers:
            wish.layers = _parse_int_or_cn_ext(m_layers.group(1) or m_layers.group(2), wish.layers)
        m_cu = re.search(r"铜厚\s*[：:]?\s*([0-9.]+\s*oz|[^\s\n，,;；]+)", sections["pcb_text"], re.I)
        if m_cu:
            wish.copper_weight = m_cu.group(1).strip()
        m_mh = re.search(r"(?:安装孔\s*[：:]?\s*(\d+)|(\d+)\s*个?\s*安装孔)", sections["pcb_text"])
        if m_mh:
            wish.mounting_holes = int(m_mh.group(1) or m_mh.group(2))
        if re.search(r"严格板尺寸|严格尺寸|禁止扩框|不扩框", sections["pcb_text"]):
            wish.strict_board_size = True

    wish.raw = sections["goal"]
    wish.electrical_audit = audit_wish_electrical_rules(wish)
    return wish


# ========== 真实模型解析（支持全部配置格式） ==========

MODEL_SYSTEM_PROMPTS = {
    "standard": """你是资深硬件工程师。把用户的电路板愿望（固定模板：我想要 / 关键器件 / PCB约束 / 验收标准）解析为完整可连线的电路 JSON，只输出纯 JSON（禁止 ``` 代码块和多余解释）。
输出格式：
{
  "components": [
    {"ref": "U1", "keyword": "主控/芯片", "search_name": "嘉立创库具体器件型号", "c_number": "立创C号", "quantity": 1, "role": "ic|connector|passive|led|switch|crystal|diode"}
  ],
  "nets": [
    {"name": "VCC", "type": "power", "connections": [{"ref": "J1", "pin": "VBUS"}, {"ref": "U1", "pin": "VCC"}]},
    {"name": "GND", "type": "ground", "connections": [{"ref": "J1", "pin": "GND"}, {"ref": "U1", "pin": "GND"}]},
    {"name": "SIG_OUT", "type": "signal", "connections": [{"ref": "U1", "pin": "OUT"}, {"ref": "R1", "pin": "1"}]}
  ],
  "board_size": "50x30mm",
  "layers": 2,
  "copper_weight": "1oz",
  "mounting_holes": 0,
  "strict_board_size": false,
  "constraints": ["DRC", "贴片库有货"]
}
严格规则（同时满足数量对账与基础电力电路规则）：
1. 器件名称与数量必须严格对齐用户清单，不遗漏不重复；search_name 必须是嘉立创器件库具体型号，禁止写“电阻”“电容”等泛称；
2. Type-C 接口（TYPE-C）CC1(A5) 与 CC2(B5) 必须各自通过 5.1kΩ(C23186) 下拉到 GND；
3. 电源域严格隔离：24V/12V 需经 Buck(如 LM2596S-5.0 + 电感 + SS34 续流) 降为 5V，3.3V 主控必须经 LDO(AMS1117-3.3/ME6211) 降为 3V3，严禁高压直接灌入 3.3V 芯片；
4. 每个离散 LED 必须串联限流电阻(<=5V 用 1kΩ C21190，12V/24V 用 4.7kΩ C23162)，每颗 IC 配置 100nF(C14663) 去耦电容，I2C 总线配双 4.7kΩ 上拉，无源晶振配双 22pF(C105620) 负载电容到 GND；感性负载(蜂鸣器/继电器)配续流二极管(1N4148W)；24V/大电流未指定铜厚时默认 2oz；
5. 每条 net 至少包含 2 个 connections（杜绝单脚悬空 SHOWDANDLING），ref 唯一不重复。""",
    "enhanced": """你是硬件电路设计专家。请严格核对数量并满足基础电力规则，仅输出单个纯 JSON 对象（禁止 ``` 与解释）：
1) 按固定模板（我想要/关键器件）逐项核对器件型号、C号与数量，给出唯一 ref（多器件 <=12 颗拆分独立 ref）；
2) 强制电气补全：USB-C CC1/CC2 各接 5.1kΩ 到 GND；24V/12V->5V Buck 及 5V->3V3 LDO 隔离；离散 LED 串限流电阻；IC 配 100nF 去耦；I2C 配双 4.7kΩ 上拉；晶振配双 22pF 负载电容；感性负载配续流二极管；
3) 输出完整 nets（每条 >=2 connections）、board_size、layers、copper_weight（大电流/24V 默认 2oz）、mounting_holes、strict_board_size、constraints。""",
    "maximum": """只输出合法 JSON 对象，严禁任何解释或 ```。必须包含: components, nets, board_size, layers, copper_weight, mounting_holes, strict_board_size, constraints。
强制检查: 1. 器件名称和数量 100% 匹配需求；2. LED 必须串限流电阻；3. Type-C 必须有 CC1/CC2 5.1kΩ 下拉；4. 3.3V 芯片禁止直连 5V/12V/24V；5. IC 必配 100nF 去耦电容、I2C 配 4.7kΩ 上拉、晶振配 22pF 负载电容；6. 每条 net 满足 len(connections) >= 2。""",
}

REVISION_SYSTEM_PROMPTS = {
    "standard": """你是资深硬件改版工程师。根据“已有器件、已有网络、已锁定约束与新增需求”，只规划本次增量修改并输出纯 JSON（禁止 ``` 代码块与解释）：
{
  "components": [
    {"ref": "D2", "keyword": "电源指示LED", "search_name": "KT-0603R", "c_number": "C2286", "quantity": 1, "role": "led"}
  ],
  "nets": [
    {"name": "VCC", "type": "power", "connections": [{"ref": "R5", "pin": "1"}]},
    {"name": "LED_PWR_SIG", "type": "signal", "connections": [{"ref": "R5", "pin": "2"}, {"ref": "D2", "pin": "A"}]},
    {"name": "GND", "type": "ground", "connections": [{"ref": "D2", "pin": "K"}]}
  ]
}
严格规则：
1. 禁止重复列出已有器件，禁止更改已锁定的板尺寸/层数/铜厚；
2. 新增器件 ref 不得与已有位号冲突；新增 LED 必须配串联限流电阻；
3. 每个新增器件必须完整连入 nets，电源/地网络复用已有电源名（VCC/VBAT/5V/3V3/GND），禁止留下单脚悬空信号网。""",
    "enhanced": """你是硬件增量改版专家。只输出新增增量纯 JSON（禁止 markdown ``` 代码块）：
1) components 仅包含新增器件及具体立创型号/C号，ref 必须避开所有已有位号；LED 自动配串联电阻；
2) nets 必须把新增器件每个关键引脚接入已有电源/地（VCC/VBAT/5V/3V3/GND）或成对互联，保证无 SHOWDANDLING/OVERLAPPIN；
3) 严禁修改已锁定板尺寸与层数约束。""",
    "maximum": """仅输出合法 JSON，含 keys: components, nets，严禁 ``` 或解释文字。
components 只能放新增器件（含唯一 ref、具体 search_name、c_number、role）；LED 必须带限流电阻；
nets 必须为新增器件全部电源/地/信号建立连接（power/ground 可挂接已有电源地名，signal 须 >=2 个脚）。""",
}


def _call_llm_json(
    system_prompt: str,
    user_prompt: str,
    config: Dict[str, str],
    timeout: int = 60,
) -> dict:
    """调用真实 LLM 接口并解析 JSON 响应（支持 OpenAI 兼容 / Anthropic / Google）。"""
    vendor = config.get("vendor", "")
    api_key = config.get("api_key", "")
    base_url = config.get("base_url", "")
    model = config.get("model", "")

    if vendor == "Anthropic":
        content, _tokens = _call_anthropic(
            api_key, model, system_prompt, user_prompt,
            timeout=timeout, base_url=base_url,
        )
    elif vendor == "Google":
        content, _tokens = _call_google(
            api_key, model, system_prompt, user_prompt,
            timeout=timeout, base_url=base_url,
        )
    else:
        content, _tokens = _call_openai_compatible(
            api_key, base_url, model,
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            timeout=timeout,
            temperature=0.1,
        )

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.IGNORECASE)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start_idx = cleaned.find("{")
        end_idx = cleaned.rfind("}")
        if 0 <= start_idx < end_idx:
            return json.loads(cleaned[start_idx:end_idx + 1])
        raise


def parse_with_model(
    wish_text: str,
    api_key: str,
    base_url: str,
    model: str,
    project_name: str,
    vendor: str = "",
    prompt_tier: str = "standard",
) -> Optional[Wish]:
    """
    用真实模型理解愿望并生成器件清单 + Pin-to-Net 网络表。
    失败返回 None（由调用方记录错误并降级到规则模式）。
    """
    if not api_key or not api_key.strip():
        return None
    sys_prompt = MODEL_SYSTEM_PROMPTS.get(prompt_tier, MODEL_SYSTEM_PROMPTS["standard"])
    parsed = _call_llm_json(
        sys_prompt,
        wish_text,
        {"vendor": vendor, "api_key": api_key, "base_url": base_url, "model": model},
    )
    if not isinstance(parsed, dict):
        return None

    wish = Wish(
        raw=wish_text,
        project_name=project_name or "wishforge_board",
        model_vendor=vendor,
        model_name=model,
    )
    used_refs: set = set()
    for item in (parsed.get("components") or []):
        name = str(item.get("search_name") or item.get("name") or "").strip()
        if not name:
            continue
        role = str(item.get("role", "ic")).lower()
        raw_ref = str(item.get("ref", "")).strip()
        if raw_ref and raw_ref.upper() not in used_refs:
            used_refs.add(raw_ref.upper())
            ref = raw_ref
        else:
            ref = _next_ref(_infer_prefix(name, role), used_refs)

        wish.components.append({
            "ref": ref,
            "name": name,
            "c_number": str(item.get("c_number", "")).strip(),
            "keyword": str(item.get("keyword", name)),
            "quantity": min(max(int(item.get("quantity", 1)), 1), 256),
            "role": role,
            "fallback_name": name,
        })

    for net in (parsed.get("nets") or []):
        net_name = str(net.get("name", "")).strip()
        conns = []
        for c in (net.get("connections") or []):
            if isinstance(c, dict) and c.get("ref") and c.get("pin"):
                conns.append({"ref": str(c["ref"]).strip(), "pin": str(c["pin"]).strip()})
        if net_name and conns:
            wish.nets.append({
                "name": net_name,
                "type": str(net.get("type", "signal")).lower(),
                "connections": conns,
            })

    if parsed.get("board_size"):
        wish.board_size = str(parsed["board_size"])
    if parsed.get("layers"):
        wish.layers = int(parsed["layers"])
    if parsed.get("copper_weight"):
        wish.copper_weight = str(parsed["copper_weight"])
    if parsed.get("mounting_holes") is not None:
        wish.mounting_holes = int(parsed["mounting_holes"])
    if parsed.get("strict_board_size") is not None:
        wish.strict_board_size = bool(parsed["strict_board_size"])
    wish.constraints = [str(c) for c in (parsed.get("constraints") or [])]

    if not wish.components:
        return None
    if not wish.nets:
        _synthesize_rule_nets(wish)
    else:
        _repair_model_wish(wish, wish_text)
    wish.parse_mode = "model"
    wish.electrical_audit = audit_wish_electrical_rules(wish)
    return wish


def load_model_config(
    key_file: Optional[str] = None,
    preferred_vendor: str = "",
) -> Dict[str, str]:
    """统一读取模型配置（环境变量 > api_keys.json 扁平/多厂商格式）。"""
    return load_active_model_config(key_file=key_file, preferred_vendor=preferred_vendor)


def parse_wish_smart(
    wish_text: str,
    project_name: str = "",
    key_file: Optional[str] = None,
    healer: Optional[SelfHealer] = None,
) -> Wish:
    """智能解析：有真实模型配置时调用模型（带自愈提示词分级重试），否则降级到规则模式。"""
    preferred = healer.get_preferred_vendor() if healer else ""
    config = load_model_config(key_file=key_file, preferred_vendor=preferred)
    if config.get("api_key"):
        tier = healer.get_prompt_tier("requirement") if healer else "standard"
        for attempt in range(2):
            try:
                result = parse_with_model(
                    wish_text,
                    config["api_key"],
                    config["base_url"],
                    config["model"],
                    project_name,
                    vendor=config.get("vendor", ""),
                    prompt_tier=tier,
                )
                if result is not None:
                    if healer and config.get("vendor"):
                        healer.record_model_call(config["vendor"], True, is_mock=False)
                    print(f"[愿望解析] 使用真实模型 {config['vendor'] or 'Custom'}:{config['model']} (tier={tier})")
                    return result
            except Exception as e:
                if healer:
                    if config.get("vendor"):
                        healer.record_model_call(config["vendor"], False, is_mock=False)
                    healer.log_error(
                        stage="requirement",
                        error_type=ErrorType.MODEL_PARSE.value,
                        error_message=str(e)[:200],
                        vendor=config.get("vendor", ""),
                        model_name=config.get("model", ""),
                        context={"attempt": attempt + 1, "tier": tier},
                    )
                    analysis = healer.analyze()
                    healer.upgrade_strategy(analysis)
                    tier = healer.get_prompt_tier("requirement")
        print("[愿望解析] 模型解析失败，降级到规则与标准拓扑合成")

    wish = parse_wish(wish_text, project_name)
    wish.parse_mode = "rules"
    return wish


# ========== 许愿引擎（全闭环 + 自愈 + 增量改版） ==========


def resolve_in_stock_components(
    components: List[dict],
    cli: EDA_CLI,
    healer: Optional[SelfHealer] = None,
    stage: str = "selection",
) -> Tuple[List[dict], List[dict]]:
    """
    真实库存与可用性校验：对 C 号调用 query_inventory，
    若无货/查不到则按关键词自动检索官方在库替代料并回填。
    """
    if not components:
        return [], []
    substitutions: List[dict] = []
    c_nums = sorted({str(c.get("c_number", "")).strip() for c in components if str(c.get("c_number", "")).strip()})
    inv_map = {}
    if c_nums:
        try:
            for item in cli.query_inventory(c_nums):
                inv_map[item.c_number] = item
        except Exception as e:
            msg = f"query_inventory 失败: {e}"
            print(f"[选型核验] {msg}", file=sys.stderr)
            if healer:
                healer.log_error(stage=stage, error_type=ErrorType.CLI_ERROR.value, error_message=msg)

    updated: List[dict] = []
    for comp in components:
        copy = dict(comp)
        c_num = str(copy.get("c_number", "")).strip()
        inv = inv_map.get(c_num) if c_num else None
        needs_sub = (not c_num) or (inv is not None and (not inv.query_ok or not inv.in_stock))
        if needs_sub:
            kw = str(copy.get("name") or copy.get("keyword") or copy.get("fallback_name") or "").strip()
            if kw and not re.match(r"^C\d+$", kw, re.I):
                res = cli.search_device(kw, role=str(copy.get("role", "")))
                if not res.get("ok") and copy.get("fallback_name") and copy.get("fallback_name") != kw:
                    res = cli.search_device(str(copy["fallback_name"]), role=str(copy.get("role", "")))
                if res.get("ok") and isinstance(res.get("device"), dict):
                    dev = res["device"]
                    new_name = str(dev.get("name") or copy.get("name") or "")
                    new_c = str(dev.get("lcsc") or "")
                    if new_name and (new_c or new_name != copy.get("name")):
                        substitutions.append({
                            "ref": copy.get("ref", ""),
                            "original_name": copy.get("name", ""),
                            "original_c": c_num,
                            "new_name": new_name,
                            "new_c": new_c,
                            "part_class": dev.get("partClass", ""),
                            "reason": "missing c_number" if not c_num else "out_of_stock_or_invalid_c_number",
                        })
                        if healer and c_num:
                            eid = healer.log_error(
                                stage=stage,
                                error_type=ErrorType.INVENTORY_OOS.value,
                                error_message=f"{c_num} ({copy.get('name', '')}) 缺货/无效，已替换为 {new_name} [{new_c}]",
                            )
                            healer.resolve_error(eid, f"substituted with {new_name} [{new_c}]")
                        copy["name"] = new_name
                        copy["fallback_name"] = new_name
                        if new_c:
                            copy["c_number"] = new_c
        updated.append(copy)
    return updated, substitutions


class WishEngine:
    """通用许愿硬件设计引擎"""

    def __init__(
        self,
        work_dir: str = "./work",
        base_project: str = "",
        log_dir: str = "./logs",
        eda_path: str = "",
        api_keys_file: Optional[str] = None,
    ):
        self.work_dir = work_dir
        self.base_project = base_project
        self.api_keys_file = api_keys_file
        self.healer = SelfHealer(log_dir=log_dir)
        self.cli = EDA_CLI(
            eda_path=eda_path,
            work_dir=work_dir,
            timeout_scale=self.healer.get_cli_timeout_scale(),
        )
        self.state_path = os.path.join(self.work_dir, "wish_state.json")
        os.makedirs(work_dir, exist_ok=True)

    def _capture_demo_screenshot(self, filename: str, view_kind: str = "", project_hint: str = "") -> str:
        """若设置了 WISHFORGE_CAPTURE_DIR，聚焦 EDA 视图并仅抓取 JLCEDA Pro 窗口截图。"""
        cap_dir = os.environ.get("WISHFORGE_CAPTURE_DIR", "").strip()
        if not cap_dir:
            return ""
        os.makedirs(cap_dir, exist_ok=True)
        out_path = os.path.abspath(os.path.join(cap_dir, filename))
        try:
            if view_kind:
                self.cli.zoom_view(view_kind)
            self.cli.activate_window()
            time.sleep(2.5)
            scripts_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            from capture_lceda_window import save_lceda_window_png
            hint = project_hint or (self.cli._project.project_name if getattr(self.cli, "_project", None) else "")
            if not save_lceda_window_png(out_path, maximize=True, project_hint=hint):
                raise RuntimeError("未检测到可见的 JLCEDA Pro 窗口句柄")
            print(f"[演示截图] 已保存 {out_path}")
            return out_path
        except Exception as e:
            print(f"[演示截图] 抓屏失败 {filename}: {e}", file=sys.stderr)
            return ""

    # ---------- 工程准备 ----------

    def _ensure_board_docs(self) -> None:
        """确保工程已包含 Board/Schematic/PCB 文档（HALF_OFFLINE 新建空工程后自动补建）。"""
        from .eda_bridge.cli_bridge import JS_CREATE_DOCS
        check = self.cli._invoke(
            "await eda.dmt_Project.waitForReady(undefined, 15000).catch(() => {}); "
            "const i = await eda.dmt_Project.getCurrentProjectInfo(); "
            "const hasBoard = !!(i && Array.isArray(i.data) && i.data.some(d => d.itemType === 'Board' && d.schematic && d.pcb)); "
            "return { ok: true, hasBoard };"
        )
        if not (check.get("value") or {}).get("hasBoard"):
            self.cli._invoke(JS_CREATE_DOCS, timeout_ms=120000)

    def _prepare_project(self, project_name: str) -> Tuple[str, str]:
        """准备工程：HALF_OFFLINE 下新建；ONLINE 下把本地模板克隆到工作区后打开。"""
        if self.base_project and os.path.exists(self.base_project):
            if not self.cli.open_project(self.base_project):
                raise RuntimeError(f"打开指定工程失败: {self.base_project}")
            self._ensure_board_docs()
            mode = self.cli.get_run_mode()
            return self.base_project, f"{mode}(base_project)"

        project = self.cli.create_project(project_name, self.work_dir)
        self._ensure_board_docs()
        if os.environ.get("WISHFORGE_EDA_VISIBLE") == "1":
            self.cli.activate_window()
        if self.cli._project and self.cli._project.project_path:
            return self.cli._project.project_path, self.cli._project.run_mode
        return project.project_path, project.run_mode

    def _build_place_plan(self, components: List[dict], start_index: int = 0) -> List[dict]:
        # 标准 A4 原理图图框安全区（10-mil 网格对齐，留足横向走线空间并避免悬空网格警告）
        singles = [c for c in components if int(c.get("quantity", 1)) <= 12]
        batches = [c for c in components if int(c.get("quantity", 1)) > 12]
        ordered = singles + batches
        single_total = max(1, start_index + len(singles))
        cols = 3 if single_total <= 12 else 4
        rows = max(1, (single_total + cols - 1) // cols)
        step_x = (min(310, max(200, 660 // max(cols - 1, 1))) // 10) * 10 if cols > 1 else 310
        step_y = (min(160, max(110, 500 // max(rows - 1, 1))) // 10) * 10 if rows > 1 else 160
        plan = []
        for i, c in enumerate(ordered):
            idx = start_index + i
            plan.append({
                "name": c["name"],
                "cNumber": c.get("c_number", ""),
                "fallbackName": c.get("fallback_name", c["name"]),
                "ref": c.get("ref", ""),
                "role": c.get("role", ""),
                "quantity": c.get("quantity", 1),
                "x": 180 + (idx % cols) * step_x,
                "y": 150 + (idx // cols) * step_y,
            })
        return plan

    def _run_stage_with_heal(self, stage: str, error_type: ErrorType, fn, retries: int = 1):
        last_err = None
        recorded_ids: List[str] = []
        for attempt in range(retries + 1):
            try:
                res = fn(attempt)
                ok = res.get("ok") if isinstance(res, dict) else bool(res)
                if ok:
                    for eid in recorded_ids:
                        self.healer.resolve_error(eid, f"stage {stage} succeeded on attempt {attempt + 1}")
                    for rec in self.healer.get_unresolved(stage=stage):
                        self.healer.resolve_error(rec["error_id"], f"stage {stage} healed")
                    return res
                err_msg = str((res or {}).get("error") or f"{stage} failed")
                last_err = err_msg
                eid = self.healer.log_error(
                    stage=stage,
                    error_type=error_type.value,
                    error_message=err_msg[:300],
                    context={"attempt": attempt + 1},
                )
                recorded_ids.append(eid)
            except Exception as e:
                last_err = str(e)
                eid = self.healer.log_error(
                    stage=stage,
                    error_type=error_type.value,
                    error_message=last_err[:300],
                    context={"attempt": attempt + 1, "exception": type(e).__name__},
                )
                recorded_ids.append(eid)

            analysis = self.healer.analyze()
            self.healer.upgrade_strategy(analysis)
            self.cli.timeout_scale = self.healer.get_cli_timeout_scale()
        return {"ok": False, "error": last_err or f"{stage} failed"}

    @staticmethod
    def _inspect_export_dfm(output_dir: str, wish: Wish, result: WishResult) -> dict:
        bom_rows = 0
        pnp_rows = 0
        netlist_bytes = 0
        netlist_nets = 0
        gerber_valid_zip = False
        gerber_files = 0

        bom_p = os.path.join(output_dir, "BOM.csv")
        if os.path.isfile(bom_p):
            lines = [ln for ln in Path(bom_p).read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            bom_rows = max(0, len(lines) - 1)

        pnp_p = os.path.join(output_dir, "PnP.csv")
        if os.path.isfile(pnp_p):
            lines = [ln for ln in Path(pnp_p).read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            pnp_rows = max(0, len(lines) - 1)

        net_p = os.path.join(output_dir, "netlist.txt")
        netlist_parse_error = ""
        parsed_netlist_json = None
        if os.path.isfile(net_p):
            txt = Path(net_p).read_text(encoding="utf-8", errors="replace")
            netlist_bytes = len(txt.encode("utf-8", errors="replace"))
            parsed_nets = set()
            if txt.lstrip().startswith("{"):
                try:
                    nj = json.loads(txt)
                    parsed_netlist_json = nj
                    for comp_v in (nj.get("components") or {}).values():
                        if not isinstance(comp_v, dict):
                            continue
                        for pv in (comp_v.get("pinInfoMap") or {}).values():
                            if isinstance(pv, dict) and str(pv.get("net", "")).strip():
                                parsed_nets.add(str(pv["net"]).strip())
                except Exception as e:
                    parsed_nets = set()
                    netlist_parse_error = str(e)
                    print(f"[DFM自检] 解析网表失败: {e}", file=sys.stderr)
            netlist_nets = (
                len(parsed_nets)
                or count_pads_signals(txt)
                or len(re.findall(r"\(net\s+", txt, re.I))
                or len(result.wiring.get("wiredNets", []) if isinstance(result.wiring, dict) else [])
            )

        # 优先读取最新 PADS 文本网表（含真实引脚连接，覆盖空 net 的制造网表 JSON）
        pads_refs = None
        pads_connected_pins = 0
        pads_present = False
        if os.path.isdir(output_dir):
            latest_pads = latest_pads_name(os.listdir(output_dir))
            if latest_pads:
                try:
                    pads_txt = Path(os.path.join(output_dir, latest_pads)).read_text(encoding="utf-8", errors="replace")
                    parsed_pads = parse_pads_netlist(pads_txt)
                    if parsed_pads.get("ok"):
                        pads_refs = parsed_pads["ref_pins"]
                        pads_connected_pins = int(parsed_pads["connection_count"] or 0)
                        netlist_nets = int(parsed_pads["net_count"] or netlist_nets)
                        pads_present = True
                except Exception as e:
                    netlist_parse_error = netlist_parse_error or f"PADS parse error: {e}"
        if pads_refs is None and os.path.isfile(net_p):
            raw_net_txt = Path(net_p).read_text(encoding="utf-8", errors="replace")
            if "*NET*" in raw_net_txt:
                parsed_pads = parse_pads_netlist(raw_net_txt)
                if parsed_pads.get("ok"):
                    pads_refs = parsed_pads["ref_pins"]
                    pads_connected_pins = int(parsed_pads["connection_count"] or 0)
                    netlist_nets = int(parsed_pads["net_count"] or netlist_nets)
                    pads_present = True

        func_conn = validate_functional_connectivity(
            wish=wish,
            netlist_json=parsed_netlist_json,
            netlist_ref_pins=pads_refs,
            wiring=result.wiring if isinstance(result.wiring, dict) else None,
        )
        if not pads_connected_pins:
            pads_connected_pins = int((func_conn.get("metrics") or {}).get("total_connected_pins", 0) or 0)

        gbr_p = os.path.join(output_dir, "gerber.zip")
        gerber_parse_error = ""
        if os.path.isfile(gbr_p) and zipfile.is_zipfile(gbr_p):
            try:
                with zipfile.ZipFile(gbr_p, "r") as gzf:
                    gerber_files = len(gzf.namelist())
                    gerber_valid_zip = gerber_files > 0
            except Exception as e:
                gerber_valid_zip = False
                gerber_parse_error = str(e)
                print(f"[DFM自检] 解析 Gerber ZIP 失败: {e}", file=sys.stderr)

        jlcpcb_dfm = inspect_jlcpcb_dfm(
            output_dir,
            layers=wish.layers,
            board_size=str((result.pcb or {}).get("boardSize") or wish.board_size),
        )
        physical_audit = audit_physical_netlist(
            netlist_json=parsed_netlist_json,
            netlist_ref_pins=pads_refs,
            components=wish.components,
            wish_raw=wish.raw,
            gerber_source=gbr_p if gerber_valid_zip else None,
            copper_oz=2.0 if "2oz" in str(wish.copper_weight).lower() else 1.0,
        )
        return {
            "bom_rows": bom_rows,
            "pnp_rows": pnp_rows,
            "netlist_bytes": netlist_bytes,
            "netlist_nets": netlist_nets,
            "netlist_connected_pins": pads_connected_pins,
            "pads_netlist_present": pads_present,
            "gerber_valid_zip": gerber_valid_zip,
            "gerber_layer_files": gerber_files,
            "netlist_parse_error": netlist_parse_error,
            "gerber_parse_error": gerber_parse_error,
            "pcb_routed": bool((result.pcb or {}).get("routed")),
            "electrical_audit_ok": bool((wish.electrical_audit or {}).get("ok")),
            "functional_connectivity_ok": bool(func_conn.get("ok")),
            "functional_connectivity": func_conn,
            "physical_audit_ok": bool(physical_audit.get("ok")),
            "physical_audit": physical_audit,
            "jlcpcb_dfm": jlcpcb_dfm,
            "all_exports_ready": bool(
                bom_rows > 0 and pnp_rows > 0 and netlist_bytes > 50 and gerber_valid_zip
                and func_conn.get("ok")
            ),
        }

    def _package_deliverables(
        self,
        wish: Wish,
        result: WishResult,
        mode: str,
        locked_constraints: List[dict],
        revision_history: List[dict],
    ) -> None:
        output_dir = os.path.join(self.work_dir, "deliverables")
        os.makedirs(output_dir, exist_ok=True)
        dfm_summary = self._inspect_export_dfm(output_dir, wish, result)
        result.dfm_summary = dfm_summary
        manifest = {
            "wish": wish.raw,
            "parse_mode": wish.parse_mode,
            "model_vendor": wish.model_vendor,
            "model_name": wish.model_name,
            "project_name": wish.project_name,
            "project_path": result.project_path,
            "mode": mode,
            "components_wished": wish.components,
            "nets_planned": wish.nets,
            "pin_connection_table": wish.pin_connection_table or _build_pin_connection_table(wish.nets),
            "functional_connectivity": dfm_summary.get("functional_connectivity", {}),
            "placed": result.placed,
            "skipped": result.skipped,
            "substitutions": result.substitutions,
            "wiring": result.wiring,
            "stackup": result.stackup,
            "pcb": result.pcb,
            "exports": result.exports,
            "dfm_summary": dfm_summary,
            "drc": result.drc,
            "board_size": wish.board_size,
            "layers": wish.layers,
            "copper_weight": wish.copper_weight,
            "reconciliation": wish.reconciliation,
            "electrical_audit": wish.electrical_audit,
            "locked_constraints": locked_constraints,
            "revision_history": revision_history,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "note": "components from official LCEDA library; schematic wired & PCB routed/poured",
        }
        def _redact_local_paths(val):
            if isinstance(val, str):
                s = re.sub(r"[A-Za-z]:[/\\]Users[/\\](?!<)[^/\\]+", "<USER_HOME>", val)
                s = re.sub(r"[A-Za-z]:[/\\]UserData[/\\]Desktop", "<DESKTOP>", s, flags=re.I)
                return s
            if isinstance(val, list):
                return [_redact_local_paths(x) for x in val]
            if isinstance(val, dict):
                return {k: _redact_local_paths(v) for k, v in val.items()}
            return val

        manifest_path = os.path.join(output_dir, "manifest.json")
        Path(manifest_path).write_text(
            json.dumps(_redact_local_paths(manifest), ensure_ascii=False, indent=2), encoding="utf-8"
        )

        zip_path = os.path.join(self.work_dir, f"{wish.project_name}_wish.zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(os.listdir(output_dir)):
                full = os.path.join(output_dir, f)
                if os.path.isfile(full):
                    zf.write(full, f)

        result.zip_path = zip_path
        result.output_dir = output_dir

        state = {
            "project_name": wish.project_name,
            "project_path": result.project_path,
            "mode": mode,
            "wish": asdict(wish),
            "placed": result.placed,
            "wiring": result.wiring,
            "pcb": result.pcb,
            "locked_constraints": locked_constraints,
            "revision_history": revision_history,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        Path(self.state_path).write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        result.state_path = self.state_path

    # ---------- 主流程 ----------

    def run(self, wish: Wish) -> WishResult:
        result = WishResult(success=False)
        locked_constraints: List[dict] = []
        revision_history: List[dict] = []

        try:
            # 1) CLI 健康检查
            doctor = self.cli.doctor()
            if not (doctor.get("connected") or doctor.get("ok")):
                self.healer.log_error(
                    stage="doctor",
                    error_type=ErrorType.CLI_NOT_FOUND.value,
                    error_message=f"EDA 端点不可用: {doctor}",
                )
                raise RuntimeError(f"EDA 端点不可用: {doctor}")

            # 2) 准备工程
            project_path, mode = self._prepare_project(wish.project_name)
            result.project_path = project_path
            locked_constraints.append({
                "type": "project",
                "project_name": wish.project_name,
                "project_path": project_path,
            })
            print(f"[1/6] 工程就绪: {os.path.basename(project_path)} (mode={mode})")

            # 3) 库存/在库核验 + 搜索并放置真实器件
            if wish.components:
                wish.components, subs = resolve_in_stock_components(
                    wish.components, self.cli, healer=self.healer, stage="selection"
                )
                wish.electrical_audit = audit_wish_electrical_rules(wish)
                result.substitutions = subs
                if subs:
                    print(f"[选型核验] 已自动补齐/替换 {len(subs)} 项器件: {[s['ref'] + '->' + s['new_c'] for s in subs]}")
                if wish.electrical_audit:
                    print(f"[电气审核] {wish.electrical_audit.get('summary', '')} | ok={wish.electrical_audit.get('ok')}")
                plan = self._build_place_plan(wish.components)
                placed_res = self._run_stage_with_heal(
                    "schematic",
                    ErrorType.SCHEMATIC_ERROR,
                    lambda _attempt: self.cli.place_by_name(plan, clear_existing=True),
                    retries=1,
                )
                if placed_res.get("ok"):
                    val = placed_res.get("value") or {}
                    result.placed = val.get("placed", [])
                    result.skipped = val.get("skipped", [])
                else:
                    result.errors.append(f"器件放置失败: {placed_res.get('error')}")
                print(f"[2/6] 器件放置: 成功 {len(result.placed)}，跳过 {len(result.skipped)}")
                self._capture_demo_screenshot("01_placement.png", "sch")

                # 3.5) 对非超大阵列工程读取实际原理图引脚并自愈未定义芯片引脚/I2C/SPI/UART连接
                if result.placed and len(result.placed) <= 60:
                    try:
                        pin_res = self.cli.inspect_placed_pins()
                        pins_by_ref = (pin_res.get("value") or {}).get("pinsByRef") if pin_res.get("ok") else None
                        if isinstance(pins_by_ref, dict) and pins_by_ref:
                            pin_repairs = refine_nets_with_live_pins(wish, pins_by_ref)
                            # 若引脚自省新发现了 I2C 总线但尚无 4.7kΩ 上拉电阻，自动追加放置并接入
                            ea_chks = {c["name"]: c["passed"] for c in (wish.electrical_audit.get("checks") or [])}
                            if ea_chks.get("i2c_pullups_present") is False:
                                used_r = {str(c.get("ref", "")).upper() for c in wish.components if c.get("ref")}
                                extra_pu = []
                                pwr_pull = next(
                                    (n["connections"] for target in ("3V3", "VCC", "5V") for n in wish.nets if str(n.get("name", "")).upper() == target),
                                    None,
                                )
                                for i2c_n in ("I2C_SDA", "I2C_SCL"):
                                    target_n = next((n for n in wish.nets if str(n.get("name", "")).upper() == i2c_n), None)
                                    if target_n and pwr_pull is not None and not any(str(cn.get("ref", "")).upper().startswith("R") for cn in target_n["connections"]):
                                        r_ref = _next_ref("R", used_r)
                                        r_comp = {
                                            "ref": r_ref, "name": "0603WAF4701T5E", "c_number": "C23162",
                                            "keyword": f"4.7kΩ {i2c_n}上拉电阻", "quantity": 1, "role": "passive",
                                            "fallback_name": "0603WAF4701T5E", "auto_added": True, "auto_added_reason": "Live I2C pull-up",
                                        }
                                        extra_pu.append((r_comp, target_n, pwr_pull))
                                if extra_pu:
                                    pu_comps = [t[0] for t in extra_pu]
                                    extra_plan = self._build_place_plan(pu_comps, start_index=len(result.placed))
                                    ex_placed = self.cli.place_by_name(extra_plan, clear_existing=False)
                                    ex_list = (ex_placed.get("value") or {}).get("placed", []) if ex_placed.get("ok") else []
                                    ex_refs_u = {str(p.get("ref", "")).upper() for p in ex_list if p.get("ref")}
                                    if ex_placed.get("ok") and ex_list:
                                        result.placed.extend(ex_list)
                                    committed_pu = 0
                                    for r_comp, target_n, pwr_pull in extra_pu:
                                        r_ref = r_comp["ref"]
                                        if r_ref.upper() in ex_refs_u:
                                            wish.components.append(r_comp)
                                            pwr_pull.append({"ref": r_ref, "pin": "1"})
                                            target_n["connections"].append({"ref": r_ref, "pin": "2"})
                                            committed_pu += 1
                                        else:
                                            self.healer.log_error(
                                                stage="schematic",
                                                error_type=ErrorType.SCHEMATIC_ERROR.value,
                                                error_message=f"自动补放 I2C 上拉电阻失败或跳过: {r_ref}",
                                            )
                                    wish.electrical_audit = audit_wish_electrical_rules(wish)
                                    if committed_pu:
                                        pin_repairs.append(f"added {committed_pu} I2C 4.7k pull-ups")
                            if pin_repairs:
                                print(f"[引脚自省] 已按官方库实有引脚自适应 {len(pin_repairs)} 项连接: {pin_repairs[:6]}")
                    except Exception as e:
                        msg = f"实放引脚自省失败: {e}"
                        print(f"[引脚自省] {msg}", file=sys.stderr)
                        self.healer.log_error(stage="schematic", error_type=ErrorType.SCHEMATIC_ERROR.value, error_message=msg)

            # 4) 原理图真连线（电源/地符号 + 导线 + 网络标签 + NC + 原理图 DRC 自愈）
            if result.placed and wish.nets:
                wire_res = self._run_stage_with_heal(
                    "schematic",
                    ErrorType.SCHEMATIC_ERROR,
                    lambda _attempt: self.cli.wire_schematic(
                        nets=wish.nets,
                        placed=result.placed,
                        mark_unused_nc=True,
                        auto_heal_drc=True,
                        append=False,
                    ),
                    retries=1,
                )
                if wire_res.get("ok"):
                    result.wiring = wire_res.get("value") or {}
                else:
                    result.wiring = wire_res.get("value") or {"ok": False, "error": wire_res.get("error")}
                    result.errors.append(f"原理图连线警告/失败: {wire_res.get('error')}")
                print(
                    f"[3/6] 原理图连线: 已连 {result.wiring.get('wiredCount', 0)} 引脚, "
                    f"网络 {len(result.wiring.get('wiredNets', []))} 条, "
                    f"NC {result.wiring.get('ncCount', 0)} 脚, "
                    f"原理图DRC={'通过' if result.wiring.get('drcPassed') else '有提示'}"
                )
                self._capture_demo_screenshot("02_wiring.png", "sch")

            # 5) 叠层配置 + PCB 真实生成（板框 + 导入变更 + 分区布局 + 自动布线 + GND 覆铜）
            stackup_res = self.cli.configure_stackup(wish.layers)
            result.stackup = (
                stackup_res.get("value") if stackup_res.get("ok")
                else {"ok": False, "error": stackup_res.get("error")}
            )

            pcb_ovr = self.healer.get_pcb_overrides()
            pcb_res = self._run_stage_with_heal(
                "pcb",
                ErrorType.PCB_ERROR,
                lambda attempt: self.cli.build_pcb(
                    board_size=wish.board_size,
                    layers=wish.layers,
                    copper_weight=wish.copper_weight,
                    mounting_holes=wish.mounting_holes,
                    pour_nets=["GND"],
                    route_optimization=2 if (wish.layers >= 4 or attempt > 0) else 1,
                    preserve_existing_positions=False,
                    strict_board_size=wish.strict_board_size,
                    board_expand_scale=float(pcb_ovr.get("board_expand_scale", 1.0)) if attempt == 0 else max(1.08, float(pcb_ovr.get("board_expand_scale", 1.0))),
                ),
                retries=1,
            )
            if pcb_res.get("ok"):
                result.pcb = pcb_res.get("value") or {}
            else:
                result.pcb = {"ok": False, "error": pcb_res.get("error")}
                result.errors.append(f"PCB 生成失败: {pcb_res.get('error')}")
            locked_constraints.append({
                "type": "pcb",
                "board_size": wish.board_size,
                "layers": wish.layers,
                "copper_weight": wish.copper_weight,
            })
            print(
                f"[4/6] PCB生成: {wish.board_size}, {wish.layers}层, "
                f"导入={result.pcb.get('importedCount', 0)}器件, "
                f"布线={result.pcb.get('routeState', 'unknown')}, "
                f"覆铜={result.pcb.get('pouredCount', 0)}区"
            )
            self._capture_demo_screenshot("03_pcb_pour.png", "pcb")

            # 6) DRC 复验（若失败自愈重布一次再验）
            def _verify_fn(attempt: int) -> dict:
                if attempt > 0:
                    retry_board_size = str((result.pcb or {}).get("boardSize") or wish.board_size)
                    retry_pcb = self.cli.build_pcb(
                        board_size=retry_board_size,
                        layers=wish.layers,
                        copper_weight=wish.copper_weight,
                        mounting_holes=wish.mounting_holes,
                        pour_nets=["GND"],
                        route_optimization=2 if wish.layers >= 4 else 1,
                        preserve_existing_positions=True,
                        strict_board_size=wish.strict_board_size,
                    )
                    if retry_pcb.get("ok") and isinstance(retry_pcb.get("value"), dict):
                        result.pcb = retry_pcb["value"]
                drc = self.cli.check_drc(sync_before_check=False)
                result.drc = drc
                if not drc.get("ok"):
                    return {"ok": False, "error": "; ".join(drc.get("errors") or ["DRC failed"])}
                return {"ok": True, **drc}

            drc_heal = self._run_stage_with_heal("verify", ErrorType.DRC_FAIL, _verify_fn, retries=1)
            if not drc_heal.get("ok") and not result.drc:
                result.drc = {"ok": False, "errors": [drc_heal.get("error", "DRC failed")]}
            if not result.drc.get("ok"):
                for err in (result.drc.get("errors") or [drc_heal.get("error", "DRC failed")]):
                    if err and err not in result.errors:
                        result.errors.append(str(err))
            print(
                f"[5/6] DRC 复验: ok={result.drc.get('ok')}, "
                f"PCB={'通过' if result.drc.get('pcbPass') else '未通过'}({result.drc.get('pcbTotalCount', 0)} issues), "
                f"原理图={'通过' if result.drc.get('schPass') else '未通过'}"
            )
            self._capture_demo_screenshot("04_drc_clean.png", "pcb")

            # 7) 导出全部制造文件 + 打包 + 状态落盘
            output_dir = os.path.join(self.work_dir, "deliverables")
            export_res = self.cli.export_all(output_dir)
            if export_res.get("ok"):
                result.exports = (export_res.get("value") or {}).get("exports", [])
            else:
                result.errors.append(f"导出失败: {export_res.get('error')}")

            self._package_deliverables(wish, result, mode, locked_constraints, revision_history)
            result.self_heal_report = self.healer.get_summary()
            print(f"[6/6] 制造文件导出与打包: {len(result.exports)} 项 -> {result.zip_path}")
            self._capture_demo_screenshot("05_deliverables.png", "pcb")

            func_conn = (result.dfm_summary or {}).get("functional_connectivity") or {}
            func_ok = bool((result.dfm_summary or {}).get("functional_connectivity_ok", False))
            if not func_ok:
                for ferr in (func_conn.get("errors") or ["网表级功能连通性验证未通过"]):
                    if ferr not in result.errors:
                        result.errors.append(f"功能验证失败: {ferr}")
                self.healer.log_error(
                    stage="verify",
                    error_type=ErrorType.SCHEMATIC_ERROR.value,
                    error_message="; ".join(func_conn.get("errors") or ["functional connectivity failed"])[:300],
                )
            all_exports_ready = bool((result.dfm_summary or {}).get("all_exports_ready", False))
            phys_audit = (result.dfm_summary or {}).get("physical_audit") or {}
            phys_ok = bool((result.dfm_summary or {}).get("physical_audit_ok", False))
            if not phys_ok:
                for perr in (phys_audit.get("errors") or ["物理真实电气关系验证未通过"]):
                    msg_pe = f"物理电气失败: {perr}"
                    if msg_pe not in result.errors:
                        result.errors.append(msg_pe)
                self.healer.log_error(
                    stage="verify",
                    error_type=ErrorType.SCHEMATIC_ERROR.value,
                    error_message="; ".join(phys_audit.get("errors") or ["physical audit failed"])[:300],
                )
            result.success = (
                bool(result.placed)
                and all_exports_ready
                and bool(result.pcb.get("outline"))
                and bool(result.drc.get("ok"))
                and func_ok
                and phys_ok
            )
            result.message = (
                f"{'许愿完成' if result.success else '许愿未通过验收'}：放置 {len(result.placed)} 个器件，"
                f"连线 {result.wiring.get('wiredCount', 0)} 引脚 / {len(result.wiring.get('wiredNets', []))} 网络，"
                f"PCB {result.pcb.get('routeState', 'n/a')}（覆铜 {result.pcb.get('pouredCount', 0)} 区），"
                f"导出 {len(result.exports)} 项制造文件，"
                f"DRC {'通过' if result.drc.get('ok') else '未通过'}，"
                f"功能网表 {'通过' if func_ok else '未通过'}，"
                f"物理电气 {'通过' if phys_ok else '未通过'}"
            )
        except Exception as e:
            result.errors.append(str(e))
            result.message = f"许愿失败: {e}"
            result.self_heal_report = self.healer.get_summary()
        finally:
            try:
                self.cli.close_session()
            except Exception as e:
                print(f"[WishEngine] 关闭 EDA 会话失败: {e}", file=sys.stderr)
        return result

    # ---------- 增量改版 ----------

    def _parse_revision_delta(self, new_requirement: str, existing_wish: Wish) -> Tuple[List[dict], List[dict]]:
        """解析增量改版需要新增的器件与增量网络连接（保留已有器件和约束）。"""
        used_refs = {str(c.get("ref", "")).upper() for c in existing_wish.components if c.get("ref")}
        new_components: List[dict] = []
        new_nets: List[dict] = []

        # 1) 若配置了真实模型，优先用模型规划增量器件与增量连接
        preferred = self.healer.get_preferred_vendor()
        config = load_model_config(key_file=self.api_keys_file, preferred_vendor=preferred)
        if config.get("api_key"):
            try:
                prompt = (
                    f"当前已有器件：{json.dumps(existing_wish.components, ensure_ascii=False)}\n"
                    f"当前已有网络：{json.dumps(existing_wish.nets, ensure_ascii=False)}\n"
                    f"已锁定约束：{existing_wish.board_size}, {existing_wish.layers}层\n"
                    f"新增需求：{new_requirement}\n"
                    f"请只输出本次新增器件与新增网络连接（可引用已有器件位号或VCC/VBAT/GND电源地名）。"
                )
                rev_tier = self.healer.get_prompt_tier("revision")
                parsed = _call_llm_json(
                    REVISION_SYSTEM_PROMPTS.get(rev_tier, REVISION_SYSTEM_PROMPTS["standard"]),
                    prompt,
                    config,
                )
                for item in (parsed.get("components") or []):
                    name = str(item.get("search_name") or item.get("name") or "").strip()
                    if not name:
                        continue
                    role = str(item.get("role", "ic")).lower()
                    raw_ref = str(item.get("ref", "")).strip()
                    ref = raw_ref if (raw_ref and raw_ref.upper() not in used_refs) else _next_ref(_infer_prefix(name, role), used_refs)
                    if raw_ref and raw_ref.upper() not in used_refs:
                        used_refs.add(raw_ref.upper())
                    new_components.append({
                        "ref": ref,
                        "name": name,
                        "c_number": str(item.get("c_number", "")).strip(),
                        "keyword": str(item.get("keyword", name)),
                        "quantity": 1,
                        "role": role,
                        "fallback_name": name,
                    })
                for net in (parsed.get("nets") or []):
                    n_name = str(net.get("name", "")).strip()
                    conns = [
                        {"ref": str(c["ref"]).strip(), "pin": str(c["pin"]).strip()}
                        for c in (net.get("connections") or [])
                        if isinstance(c, dict) and c.get("ref") and c.get("pin")
                    ]
                    if n_name and conns:
                        new_nets.append({
                            "name": n_name,
                            "type": str(net.get("type", "signal")).lower(),
                            "connections": conns,
                        })
                if new_components:
                    return new_components, new_nets
            except Exception as e:
                self.healer.log_error(
                    stage="revision",
                    error_type=ErrorType.MODEL_PARSE.value,
                    error_message=str(e)[:200],
                    vendor=config.get("vendor", ""),
                )

        # 2) 规则增量解析：复用意图子句解析器，支持数量(3颗/x3)、未知型号、防同阻值短路及高压限流
        if not new_components:
            existing_ic_names = {
                str(c.get("name", "")).lower()
                for c in existing_wish.components
                if c.get("role") in ("ic", "connector")
            }
            for cl in _split_wish_clauses(new_requirement):
                for item in _parse_clause_items(cl, "revision"):
                    sname = item["search_name"]
                    # 避免把原主需求名词（如"在555板上加LED"里的"555"）误当成重复追加芯片
                    if item["role"] in ("ic", "connector") and sname.lower() in existing_ic_names and item["quantity"] == 1:
                        continue
                    qty = item["quantity"]
                    for _ in range(min(qty, 12)):
                        ref = _next_ref(item["prefix"], used_refs)
                        new_components.append({
                            "ref": ref,
                            "name": sname,
                            "c_number": item["c_number"],
                            "keyword": item["keyword"],
                            "quantity": 1,
                            "role": item["role"],
                            "fallback_name": item["fallback_name"],
                        })

        # 若提到过充保护且尚未有 TP4056，自动加入 TP4056 + PROG 电阻
        if ("过充" in new_requirement or "充电保护" in new_requirement) and not any(
            "TP4056" in c.get("name", "").upper() for c in existing_wish.components + new_components
        ):
            ref_tp = _next_ref("U", used_refs)
            ref_rp = _next_ref("R", used_refs)
            new_components.extend([
                {
                    "ref": ref_tp, "name": "TP4056-42-ESOP8", "c_number": "C16581",
                    "keyword": "过充保护", "quantity": 1, "role": "ic", "fallback_name": "TP4056",
                },
                {
                    "ref": ref_rp, "name": "0603WAF2001T5E", "c_number": "C22975",
                    "keyword": "PROG电阻", "quantity": 1, "role": "passive", "fallback_name": "0603WAF2001T5E",
                },
            ])
            vbus_net = "VBUS" if any(str(n.get("name", "")).upper() == "VBUS" for n in existing_wish.nets) else "5V"
            new_nets.extend([
                {"name": vbus_net, "type": "power", "connections": [{"ref": ref_tp, "pin": "VCC"}, {"ref": ref_tp, "pin": "CE"}]},
                {"name": "VBAT", "type": "power", "connections": [{"ref": ref_tp, "pin": "BAT"}]},
                {"name": "GND", "type": "ground", "connections": [{"ref": ref_tp, "pin": "GND"}, {"ref": ref_tp, "pin": "TEMP"}, {"ref": ref_tp, "pin": "EP"}, {"ref": ref_rp, "pin": "2"}]},
                {"name": "TP_PROG_REV", "type": "signal", "connections": [{"ref": ref_tp, "pin": "PROG"}, {"ref": ref_rp, "pin": "1"}]},
            ])

        power_net = next(
            (n["name"] for n in existing_wish.nets if str(n.get("name", "")).upper() in ("VBAT", "3V3", "5V", "VCC")),
            next((n["name"] for n in existing_wish.nets if n.get("type") == "power"), "VCC"),
        )
        is_hv_rail = str(power_net).upper() in ("12V", "24V", "+12V", "+24V")
        is_24v_rail = str(power_net).upper() in ("24V", "+24V")
        paired_refs = {str(cn.get("ref", "")).upper() for nn in new_nets for cn in (nn.get("connections") or [])}

        # 为新增指示 LED 自动配对或补齐串联限流电阻（禁止直接挂电源；12V用4.7kΩ，24V升至10kΩ防0603过功耗）
        added_leds = [c for c in new_components if c.get("role") == "led" and str(c["ref"]).upper() not in paired_refs]
        spare_res = [
            c for c in new_components
            if str(c.get("ref", "")).upper().startswith("R") and str(c["ref"]).upper() not in paired_refs
        ]
        if added_leds:
            r_led_name = "0603WAF1002T5E" if is_24v_rail else ("0603WAF4701T5E" if is_hv_rail else "0603WAF1001T5E")
            r_led_cnum = "C25804" if is_24v_rail else ("C23162" if is_hv_rail else "C21190")
            r_led_kw = "10kΩ LED限流电阻" if is_24v_rail else ("4.7kΩ LED限流电阻" if is_hv_rail else "1kΩ LED限流电阻")
            pwr_conns: List[dict] = []
            gnd_conns: List[dict] = []
            for idx_led, led_c in enumerate(added_leds):
                if idx_led < len(spare_res):
                    r_c = spare_res[idx_led]
                    if r_c.get("keyword") in ("电阻", "电阻 0603"):
                        r_c["name"] = r_led_name
                        r_c["c_number"] = r_led_cnum
                    r_ref = r_c["ref"]
                else:
                    r_ref = _next_ref("R", used_refs)
                    new_components.append({
                        "ref": r_ref,
                        "name": r_led_name,
                        "c_number": r_led_cnum,
                        "keyword": r_led_kw,
                        "quantity": 1,
                        "role": "passive",
                        "fallback_name": r_led_name,
                    })
                paired_refs.update({r_ref.upper(), str(led_c["ref"]).upper()})
                pwr_conns.append({"ref": r_ref, "pin": "1"})
                gnd_conns.append({"ref": led_c["ref"], "pin": "K"})
                new_nets.append({
                    "name": f"LED_REV_A_{idx_led + 1}", "type": "signal",
                    "connections": [{"ref": r_ref, "pin": "2"}, {"ref": led_c["ref"], "pin": "A"}],
                })
            if pwr_conns:
                new_nets.append({"name": power_net, "type": "power", "connections": pwr_conns})
            if gnd_conns:
                new_nets.append({"name": "GND", "type": "ground", "connections": gnd_conns})

        # 感性负载（蜂鸣器/继电器）配 AO3400A + 1N4148W 续流二极管
        added_ind_loads = [
            c for c in new_components
            if any(k in f"{c.get('name', '')} {c.get('keyword', '')}" for k in ("蜂鸣", "继电器"))
            and str(c["ref"]).upper() not in paired_refs
        ]
        for idx_il, il in enumerate(added_ind_loads):
            q_ref = _next_ref("Q", used_refs)
            d_ref = _next_ref("D", used_refs)
            r_ref = _next_ref("R", used_refs)
            new_components.extend([
                {"ref": q_ref, "name": "AO3400A", "c_number": "C700953", "keyword": "MOS驱动", "quantity": 1, "role": "ic", "fallback_name": "AO3400A"},
                {"ref": d_ref, "name": "1N4148W", "c_number": "C2892570", "keyword": "续流二极管", "quantity": 1, "role": "diode", "fallback_name": "1N4148W"},
                {"ref": r_ref, "name": "0603WAF1002T5E", "c_number": "C25804", "keyword": "10kΩ 栅极下拉", "quantity": 1, "role": "passive", "fallback_name": "0603WAF1002T5E"},
            ])
            paired_refs.update({str(il["ref"]).upper(), q_ref.upper(), d_ref.upper(), r_ref.upper()})
            new_nets.extend([
                {"name": power_net, "type": "power", "connections": [{"ref": il["ref"], "pin": "1"}, {"ref": d_ref, "pin": "K"}]},
                {"name": f"DRV_REV_DRAIN_{idx_il + 1}", "type": "signal", "connections": [{"ref": q_ref, "pin": "D"}, {"ref": il["ref"], "pin": "2"}, {"ref": d_ref, "pin": "A"}]},
                {"name": f"DRV_REV_GATE_{idx_il + 1}", "type": "signal", "connections": [{"ref": q_ref, "pin": "G"}, {"ref": r_ref, "pin": "1"}]},
                {"name": "GND", "type": "ground", "connections": [{"ref": q_ref, "pin": "S"}, {"ref": r_ref, "pin": "2"}]},
            ])

        # 为剩余未连接器件接入安全网络（电容去耦 power<->GND；IC 接 VDD/GND；严禁把普通电阻直接跨接 VCC-GND）
        rem_pwr: List[dict] = []
        rem_gnd: List[dict] = []
        for c in new_components:
            ru = str(c["ref"]).upper()
            if ru in paired_refs:
                continue
            if ru.startswith("C"):
                rem_pwr.append({"ref": c["ref"], "pin": "1"})
                rem_gnd.append({"ref": c["ref"], "pin": "2"})
            elif ru.startswith("R"):
                continue
            elif c.get("role") == "switch":
                rem_gnd.append({"ref": c["ref"], "pin": "2"})
            else:
                rem_pwr.append({"ref": c["ref"], "pin": "VCC"})
                rem_gnd.append({"ref": c["ref"], "pin": "GND"})
        if rem_pwr:
            new_nets.append({"name": power_net, "type": "power", "connections": rem_pwr})
        if rem_gnd:
            new_nets.append({"name": "GND", "type": "ground", "connections": rem_gnd})

        return new_components, new_nets

    def revise(self, new_requirement: str, state_path: str = "") -> WishResult:
        """
        基于已保存的 wish_state.json 在原工程上执行增量改版：
        保留已锁定板尺寸/层数/铜厚与已有器件，仅追加新器件与新连线，同步 PCB 并复验 DRC。
        """
        sp = state_path or self.state_path
        result = WishResult(success=False)
        if not os.path.exists(sp):
            result.errors.append(f"未找到工程状态文件: {sp}，请先运行一次许愿生成")
            result.message = result.errors[0]
            return result

        state = json.loads(Path(sp).read_text(encoding="utf-8"))
        wish_data = state.get("wish", {})
        wish = Wish(
            raw=wish_data.get("raw", ""),
            project_name=state.get("project_name", wish_data.get("project_name", "wishforge_board")),
            components=list(wish_data.get("components", [])),
            nets=list(wish_data.get("nets", [])),
            board_size=wish_data.get("board_size", "100x100mm"),
            layers=int(wish_data.get("layers", 4)),
            copper_weight=wish_data.get("copper_weight", "1oz"),
            mounting_holes=int(wish_data.get("mounting_holes", 0)),
            strict_board_size=bool(wish_data.get("strict_board_size", False)),
            constraints=list(wish_data.get("constraints", [])),
            parse_mode=wish_data.get("parse_mode", "rules"),
            reconciliation=list(wish_data.get("reconciliation", [])),
            electrical_audit=dict(wish_data.get("electrical_audit", {})),
        )
        project_path = state.get("project_path", "")
        locked_constraints = list(state.get("locked_constraints", []))
        revision_history = list(state.get("revision_history", []))
        mode = state.get("mode", "ONLINE")

        new_components, new_nets = self._parse_revision_delta(new_requirement, wish)
        if not new_components:
            result.errors.append("未能从改版需求中识别可新增的器件（请给出型号名、功能关键词或 C 号）")
            result.message = result.errors[0]
            return result

        try:
            doctor = self.cli.doctor()
            if not (doctor.get("connected") or doctor.get("ok")):
                raise RuntimeError(f"EDA 端点不可用: {doctor}")
            if not project_path or not self.cli.open_project(project_path):
                raise RuntimeError(f"无法打开原工程进行改版: {project_path}")

            result.project_path = project_path
            start_idx = len(wish.components)
            plan = self._build_place_plan(new_components, start_index=start_idx)

            placed_res = self._run_stage_with_heal(
                "revision",
                ErrorType.REVISION_FAIL,
                lambda _a: self.cli.place_by_name(plan, clear_existing=False),
                retries=1,
            )
            if not placed_res.get("ok"):
                raise RuntimeError(f"改版放置新器件失败: {placed_res.get('error')}")
            val = placed_res.get("value") or {}
            newly_placed = val.get("placed", [])
            result.placed = list(state.get("placed", [])) + newly_placed
            result.skipped = val.get("skipped", [])

            if newly_placed and len(newly_placed) <= 20:
                try:
                    pin_res = self.cli.inspect_placed_pins([p.get("ref", "") for p in newly_placed if p.get("ref")])
                    pins_by_ref = (pin_res.get("value") or {}).get("pinsByRef") if pin_res.get("ok") else None
                    if isinstance(pins_by_ref, dict) and pins_by_ref:
                        w_shadow = Wish(
                            raw=wish.raw,
                            project_name=wish.project_name,
                            components=list(wish.components) + list(new_components),
                            nets=list(wish.nets) + list(new_nets),
                        )
                        refine_nets_with_live_pins(w_shadow, pins_by_ref)
                        # 把针对新增器件的引脚修复（含新增网与已有网的引脚修正）同步回 new_nets
                        new_nets_by_u = {str(n.get("name", "")).upper(): n for n in new_nets if n.get("name")}
                        new_refs_u = {str(c.get("ref", "")).upper() for c in new_components}
                        for sh_n in w_shadow.nets:
                            sh_u = str(sh_n.get("name", "")).upper()
                            rel_conns = [cn for cn in (sh_n.get("connections") or []) if str(cn.get("ref", "")).upper() in new_refs_u]
                            if not rel_conns:
                                continue
                            if sh_u in new_nets_by_u:
                                kept = [cn for cn in (new_nets_by_u[sh_u].get("connections") or []) if str(cn.get("ref", "")).upper() not in new_refs_u]
                                new_nets_by_u[sh_u]["connections"] = kept + rel_conns
                            else:
                                new_nets.append(sh_n)
                                new_nets_by_u[sh_u] = sh_n
                except Exception as e:
                    msg = f"改版引脚自省失败: {e}"
                    print(f"[改版引脚自省] {msg}", file=sys.stderr)
                    self.healer.log_error(stage="revision", error_type=ErrorType.REVISION_FAIL.value, error_message=msg)

            prev_wiring = state.get("wiring") if isinstance(state.get("wiring"), dict) else {}
            wire_ok_rev = True
            if newly_placed and new_nets:
                wire_res = self.cli.wire_schematic(
                    nets=new_nets,
                    placed=newly_placed,
                    mark_unused_nc=True,
                    auto_heal_drc=True,
                    append=True,
                )
                wire_ok_rev = bool(wire_res.get("ok"))
                delta_w = wire_res.get("value") or {}
                if not wire_ok_rev:
                    werr = str(wire_res.get("error") or "改版增量连线失败")
                    result.errors.append(f"改版原理图连线失败: {werr}")
                    self.healer.log_error(
                        stage="revision",
                        error_type=ErrorType.SCHEMATIC_ERROR.value,
                        error_message=werr[:300],
                    )
                result.wiring = _merge_wiring_results(prev_wiring, delta_w)
            else:
                result.wiring = dict(prev_wiring)

            # 保留既有板尺寸与层数（locked_constraints），增量同步 PCB 并重新布线覆铜
            effective_board_size = (state.get("pcb") or {}).get("boardSize") or wish.board_size
            pcb_res = self.cli.build_pcb(
                board_size=effective_board_size,
                layers=wish.layers,
                copper_weight=wish.copper_weight,
                mounting_holes=wish.mounting_holes,
                pour_nets=["GND"],
                route_optimization=2 if wish.layers >= 4 else 1,
                preserve_existing_positions=True,
                strict_board_size=wish.strict_board_size,
            )
            result.pcb = pcb_res.get("value") or {}

            def _rev_verify(attempt: int) -> dict:
                if attempt > 0:
                    retry_pcb_rev = self.cli.build_pcb(
                        board_size=effective_board_size,
                        layers=wish.layers,
                        copper_weight=wish.copper_weight,
                        mounting_holes=wish.mounting_holes,
                        pour_nets=["GND"],
                        route_optimization=2 if wish.layers >= 4 else 1,
                        preserve_existing_positions=True,
                        strict_board_size=wish.strict_board_size,
                    )
                    if retry_pcb_rev.get("ok") and isinstance(retry_pcb_rev.get("value"), dict):
                        result.pcb = retry_pcb_rev["value"]
                drc_chk = self.cli.check_drc(sync_before_check=False)
                result.drc = drc_chk
                if not drc_chk.get("ok"):
                    return {"ok": False, "error": "; ".join(drc_chk.get("errors") or ["DRC failed"])}
                return {"ok": True, **drc_chk}

            self._run_stage_with_heal("verify", ErrorType.DRC_FAIL, _rev_verify, retries=1)

            output_dir = os.path.join(self.work_dir, "deliverables")
            export_res = self.cli.export_all(output_dir)
            if export_res.get("ok"):
                result.exports = (export_res.get("value") or {}).get("exports", [])

            wish.components.extend(new_components)
            nets_by_u = {str(n.get("name", "")).upper(): n for n in wish.nets}
            for nn in new_nets:
                key_n = str(nn.get("name", "")).upper()
                if key_n in nets_by_u:
                    target_conns = nets_by_u[key_n].setdefault("connections", [])
                    seen_pair = {(str(c.get("ref", "")).upper(), str(c.get("pin", "")).upper()) for c in target_conns}
                    for cn in (nn.get("connections") or []):
                        pair = (str(cn.get("ref", "")).upper(), str(cn.get("pin", "")).upper())
                        if pair not in seen_pair:
                            seen_pair.add(pair)
                            target_conns.append(cn)
                else:
                    wish.nets.append(nn)
                    nets_by_u[key_n] = nn
            wish.electrical_audit = audit_wish_electrical_rules(wish)
            revision_history.append({
                "revision_id": f"rev_{len(revision_history) + 1:03d}",
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "requirement": new_requirement,
                "added_components": [c["ref"] + ":" + c["name"] for c in new_components],
                "added_nets": [n["name"] for n in new_nets],
                "drc_ok": bool(result.drc.get("ok")),
            })
            locked_constraints.append({
                "type": "revision",
                "revision_id": revision_history[-1]["revision_id"],
                "timestamp": revision_history[-1]["timestamp"],
            })

            wish.pin_connection_table = _build_pin_connection_table(wish.nets)
            self._package_deliverables(wish, result, mode, locked_constraints, revision_history)
            result.self_heal_report = self.healer.get_summary()
            func_ok_rev = bool((result.dfm_summary or {}).get("functional_connectivity_ok", False))
            if not func_ok_rev:
                fc_errs = ((result.dfm_summary or {}).get("functional_connectivity") or {}).get("errors") or ["改版后网表功能连通性未通过"]
                for fe in fc_errs:
                    if fe not in result.errors:
                        result.errors.append(f"功能验证失败: {fe}")
            all_exports_ready_rev = bool((result.dfm_summary or {}).get("all_exports_ready", False))
            phys_audit_rev = (result.dfm_summary or {}).get("physical_audit") or {}
            phys_ok_rev = bool((result.dfm_summary or {}).get("physical_audit_ok", False))
            if not phys_ok_rev:
                for pe in (phys_audit_rev.get("errors") or ["改版后物理真实电气关系未通过"]):
                    msg_pr = f"物理电气失败: {pe}"
                    if msg_pr not in result.errors:
                        result.errors.append(msg_pr)
            result.success = (
                bool(newly_placed)
                and wire_ok_rev
                and all_exports_ready_rev
                and bool(result.drc.get("ok"))
                and func_ok_rev
                and phys_ok_rev
            )
            result.message = (
                f"{'增量改版完成' if result.success else '增量改版未通过验收'}：新增 {len(newly_placed)} 个器件，"
                f"累计连线 {result.wiring.get('wiredCount', 0)} 引脚，"
                f"保留 {len(locked_constraints)} 项锁定约束，"
                f"PCB {result.pcb.get('routeState', 'n/a')}，"
                f"DRC {'通过' if result.drc.get('ok') else '未通过'}，"
                f"功能网表 {'通过' if func_ok_rev else '未通过'}，"
                f"物理电气 {'通过' if phys_ok_rev else '未通过'}"
            )
        except Exception as e:
            self.healer.log_error(
                stage="revision",
                error_type=ErrorType.REVISION_FAIL.value,
                error_message=str(e)[:300],
            )
            result.errors.append(str(e))
            result.message = f"增量改版失败: {e}"
            result.self_heal_report = self.healer.get_summary()
        finally:
            try:
                self.cli.close_session()
            except Exception as e:
                print(f"[WishEngine] 关闭 EDA 会话失败: {e}", file=sys.stderr)
        return result
