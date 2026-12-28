"""
WishForge 离线单元测试（不依赖本地启动嘉立创 EDA 或真实 API Key）

覆盖：
1. wish.md 多段落完整解析（我想要 + 关键器件 + PCB 约束 + 截断示例区）
2. 统一 api_keys.json 解析（扁平单模型 / 多厂商字典 / 厂商对象 / 环境变量）
3. 路径解析无硬编码个人目录
4. Pin-to-Net 真实电路网络合成与增量改版增量解析
5. Orchestrator + RevisionEngine + SelfHealer 集成完整性
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.config import (
    get_default_projects_dir,
    load_active_model_config,
    load_vendor_api_keys,
    resolve_eda_cli_exe,
)
from src.model_adapter.base import ModelTier, PromptStrategy, model_registry
from src.orchestrator import WishForgeOrchestrator
from src.revision_engine import RevisionEngine
from src.self_healer import ErrorType, SelfHealer
from src.wish_engine import (
    MODEL_SYSTEM_PROMPTS,
    REVISION_SYSTEM_PROMPTS,
    Wish,
    WishEngine,
    _call_llm_json,
    WishResult,
    _repair_model_wish,
    audit_wish_electrical_rules,
    parse_wish,
    read_wish_file,
    refine_nets_with_live_pins,
)


def test_read_wish_md_full_sections():
    root = Path(__file__).resolve().parent.parent
    wish = read_wish_file(str(root / "wish.md"), use_model=False)
    names = [c["name"] for c in wish.components]
    assert "NE555" in names, f"缺少 NE555: {names}"
    assert any("18650" in n for n in names), f"漏读关键器件 18650: {names}"
    assert any("TYPE-C" in n for n in names), f"漏读 Type-C: {names}"
    assert any("KT-0603R" in n or "LED" in n for n in names), f"漏读 LED: {names}"
    assert any("0603WAF" in n for n in names), f"漏读 电阻 0603: {names}"
    assert any("CC0603" in n for n in names), f"漏读 电容 0603: {names}"
    assert "CH32V203C8T6" not in names, f"示例段落污染了正式解析: {names}"

    assert wish.board_size == "50x30mm", f"板尺寸应为 50x30mm，实际: {wish.board_size}"
    assert wish.layers == 2, f"层数应为 2，实际: {wish.layers}"
    assert wish.copper_weight == "1oz", f"铜厚应为 1oz，实际: {wish.copper_weight}"

    net_names = {n["name"] for n in wish.nets}
    for expected in ("VBUS", "VBAT", "GND", "DISCH_NODE", "TRIG_THRES", "LED_DRV", "LED_ANODE"):
        assert expected in net_names, f"缺少真实网络 {expected}: {net_names}"
    for net in wish.nets:
        assert len(net["connections"]) >= 2, f"发现单脚悬空网络 {net['name']}: {net['connections']}"


def test_unified_api_keys():
    with tempfile.TemporaryDirectory() as tmp:
        # 1) 多厂商字典格式
        f1 = os.path.join(tmp, "multi.json")
        Path(f1).write_text(json.dumps({
            "OpenAI": "sk-openai-123",
            "DeepSeek": "sk-ds-456",
            "preferred": "DeepSeek",
        }), encoding="utf-8")
        vendors = load_vendor_api_keys(f1)
        assert vendors.get("OpenAI") == "sk-openai-123"
        assert vendors.get("DeepSeek") == "sk-ds-456"
        active = load_active_model_config(f1)
        assert active["vendor"] == "DeepSeek" and active["api_key"] == "sk-ds-456"

        # 2) 单模型扁平格式
        f2 = os.path.join(tmp, "flat.json")
        Path(f2).write_text(json.dumps({
            "api_key": "sk-flat-789",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
        }), encoding="utf-8")
        vendors2 = load_vendor_api_keys(f2)
        assert vendors2.get("DeepSeek") == "sk-flat-789"
        active2 = load_active_model_config(f2)
        assert active2["api_key"] == "sk-flat-789" and active2["model"] == "deepseek-chat"


def test_dynamic_paths_no_hardcoded_user():
    proj_dir = get_default_projects_dir()
    assert isinstance(proj_dir, Path)
    exe = resolve_eda_cli_exe()
    assert isinstance(exe, str) and len(exe) > 0
    # 确保源码中不再有硬编码个人用户目录路径
    import re
    root = Path(__file__).resolve().parent.parent
    user_path_re = re.compile(r"[A-Za-z]:[/\\]+Users[/\\]+(?!<|your|example)[A-Za-z0-9._-]+", re.I)
    for rel in ("src/wish_engine.py", "src/eda_bridge/cli_bridge.py"):
        content = (root / rel).read_text(encoding="utf-8")
        assert not user_path_re.search(content), f"{rel} 仍包含硬编码个人路径"


def test_wish_engine_revision_and_orchestrator_integration():
    with tempfile.TemporaryDirectory() as tmp:
        engine = WishEngine(work_dir=tmp, log_dir=os.path.join(tmp, "logs"))
        wish = parse_wish("做一块锂电池供电的 555 呼吸灯板，要能 Type-C 充电，50x30mm，2层板", "t_proj")
        new_comps, new_nets = engine._parse_revision_delta("增加状态指示LED和限流电阻", wish)
        assert new_comps, "改版delta未解析出新增器件"
        assert new_nets, "改版delta未生成新增网络连接"
        existing_refs = {c["ref"] for c in wish.components}
        assert all(c["ref"] not in existing_refs for c in new_comps), "改版新增位号与已有位号冲突"

        orch = WishForgeOrchestrator(work_dir=tmp, log_dir=os.path.join(tmp, "logs"))
        assert isinstance(orch.revision_engine, RevisionEngine)
        assert len(orch.get_registered_models()) == 7
        assert all(m["vendor"] != "Meta" for m in orch.get_registered_models())


def test_strict_board_size_holes_copper_and_badge():
    w = parse_wish("做一块555闪烁灯板，4个安装孔，50x30mm，2层板，铜厚2oz，严格板尺寸", "hole_test")
    assert w.mounting_holes == 4, f"安装孔解析错误: {w.mounting_holes}"
    assert w.copper_weight.lower() == "2oz", f"铜厚解析错误: {w.copper_weight}"
    assert w.layers == 2
    assert w.board_size == "50x30mm"
    assert w.strict_board_size is True
    assert sum(1 for c in w.components if c["name"] == "NE555") == 1, f"4个安装孔不应误判为NE555数量: {w.components}"

    badge_text = (
        "做一块「提示符徽章」：32×8 红色 LED 点阵（0402，256 颗），\n"
        "两颗 HT16K33A 各管半屏，各走一路 I²C 上拉接 5V；\n"
        "主控 CH32V203C8T6 + 12MHz 晶振；USB-C 供电兼通信，\n"
        "0.75A 自恢复保险丝，ME6211 出 3V3；\n"
        "LSM6DS3TR-C 六轴 IMU 走 SPI；RESET/BOOT/MODE 三个按键；1×4 SWD 排针；\n"
        "四层板 96.5×49.5mm：L1信号 / In1 GND / In2 5V / L4信号；\n"
        "每颗料都要有立创编号，选嘉立创贴片库有货的。"
    )
    bw = parse_wish(badge_text, "badge")
    assert bw.layers == 4, f"四层板解析错误: {bw.layers}"
    assert bw.board_size == "96.5x49.5mm", f"板尺寸解析错误: {bw.board_size}"
    by_name = {c["name"]: c for c in bw.components}
    assert "CH32V203C8T6" in by_name and by_name["CH32V203C8T6"]["c_number"] == "C3001172"
    assert "HT16K33A-28SSOP" in by_name and by_name["HT16K33A-28SSOP"]["c_number"] == "C5444738"
    assert sum(1 for c in bw.components if c["name"] == "HT16K33A-28SSOP") == 2
    assert "LSM6DS3TR-C" in by_name and by_name["LSM6DS3TR-C"]["c_number"] == "C967633"
    assert "0402LED" in by_name and by_name["0402LED"]["c_number"] == "C9900023982"
    assert by_name["0402LED"]["quantity"] == 256
    assert "KT-0603R" not in by_name, f"点阵0402LED不应产生多余KT-0603R: {bw.components}"
    assert "ABM10AIG-12.000MHZ-4Z-T3" in by_name and by_name["ABM10AIG-12.000MHZ-4Z-T3"]["c_number"] == "C1985574"
    assert "SMD1206P075TF/16_C545217" in by_name and by_name["SMD1206P075TF/16_C545217"]["c_number"] == "C545217"
    assert len(bw.nets) >= 5, f"badge 合成网络过少: {bw.nets}"
    for net in bw.nets:
        assert len(net["connections"]) >= 2, f"发现单脚悬空网络: {net}"


def test_prompts_and_tiers():
    for tier_key in ("standard", "enhanced", "maximum"):
        assert tier_key in MODEL_SYSTEM_PROMPTS
        assert tier_key in REVISION_SYSTEM_PROMPTS
        assert "Pin-to-Net" in MODEL_SYSTEM_PROMPTS[tier_key] or "nets" in MODEL_SYSTEM_PROMPTS[tier_key]
        assert "nets" in REVISION_SYSTEM_PROMPTS[tier_key]
    for mt in (ModelTier.TIER_1, ModelTier.TIER_2, ModelTier.TIER_3, ModelTier.TIER_4):
        sys_p, usr_p = PromptStrategy.get_prompt(mt, "requirement", "测试需求")
        assert "JSON" in sys_p and "测试需求" in usr_p


def test_passives_differentiation_and_orchestrator_state_and_env():
    # 1) 验证 NE555/TP4056 阻容差异化（10k定时 / 1k LED限流 / 2k PROG / 10uF定时 / 100nF去耦）
    w = read_wish_file(os.path.join(os.path.dirname(__file__), "..", "wish.md"), use_model=False)
    c_nums = {c["c_number"] for c in w.components}
    assert "C21190" in c_nums, f"缺少 1kΩ LED限流电阻 C21190: {w.components}"
    assert "C22975" in c_nums, f"缺少 2kΩ TP4056 PROG电阻 C22975: {w.components}"
    assert "C19702" in c_nums, f"缺少 10uF 定时电容 C19702: {w.components}"
    assert "C14663" in c_nums, f"缺少 100nF 去耦电容 C14663: {w.components}"

    # 2) 验证 LCEDA_CLI_EXE 环境变量支持
    with tempfile.NamedTemporaryFile(suffix=".exe", delete=False) as tf:
        dummy_exe = tf.name
    old_env = os.environ.get("LCEDA_CLI_EXE")
    try:
        os.environ["LCEDA_CLI_EXE"] = dummy_exe
        assert resolve_eda_cli_exe() == dummy_exe
    finally:
        if old_env is None:
            os.environ.pop("LCEDA_CLI_EXE", None)
        else:
            os.environ["LCEDA_CLI_EXE"] = old_env
        try:
            os.remove(dummy_exe)
        except OSError:
            pass

    # 3) 验证 Orchestrator 状态持久化与跨实例恢复（不再有 C12345 假料号占位）
    with tempfile.TemporaryDirectory() as tmp:
        o1 = WishForgeOrchestrator(work_dir=tmp, log_dir=os.path.join(tmp, "logs"))
        o1.context.project_name = "state_demo"
        o1.context.project_path = ""
        o1.context.user_input = "做一块555板，50x30mm，2层板，铜厚2oz，4个安装孔"
        o1.context.board_size = "50x30mm"
        o1.context.layers = 2
        o1.context.copper_weight = "2oz"
        o1.context.mounting_holes = 4
        o1.context.components = w.components
        o1.context.nets = w.nets
        o1._save_state()
        assert os.path.exists(o1.state_path)
        o2 = WishForgeOrchestrator(work_dir=tmp, log_dir=os.path.join(tmp, "logs"))
        loaded = o2._load_state()
        assert loaded is False  # project_path="" returns False cleanly after restoring fields
        assert o2.context.board_size == "50x30mm" and o2.context.copper_weight == "2oz"
        assert o2.context.layers == 2 and o2.context.mounting_holes == 4
        assert len(o2.context.nets) == len(w.nets)
        assert not any(c.get("c_number") == "C12345" for c in o2.context.components)


def test_quantity_name_reconciliation_and_multi_model_electrical_rules():
    # 1) 杜绝跨子句数量误抢（Type-C 1个, LED 3颗, 按键 4个, 50x30mm, 2层）
    w1 = parse_wish("做一块 Type-C 接口，3颗 LED，4个按键，50x30mm，2层板", "anti_steal")
    assert sum(1 for c in w1.components if "TYPE-C" in c["name"]) == 1, w1.components
    assert sum(1 for c in w1.components if c["role"] == "led") == 3, w1.components
    assert sum(1 for c in w1.components if c["role"] == "switch") == 4, w1.components
    assert w1.electrical_audit["ok"] is True, w1.electrical_audit

    # 2) NE555 (C504549) 同子句绑定去重，绝不拆成 U1+U2
    w_dedup = parse_wish("用 NE555 (C504549) 做 LED 闪烁电路，2层板 40x30mm", "dedup_test")
    assert sum(1 for c in w_dedup.components if c["c_number"] == "C504549") == 1, w_dedup.components

    # 3) 固定模板多规格 BOM 精确对账（同阻值多规格 1k/10k + 多颜色 LED + STM32 + CH340 + 12MHz + OLED）
    tpl = """# 通用许愿单
## 我想要
做一块 STM32F103C8T6 最小系统板，Type-C 供电并带 CH340C 串口下载，I2C 接 OLED 屏幕。

## 关键器件
- STM32F103C8T6 (C8734) x1
- Type-C 接口 x1
- CH340C 串口芯片 *1
- AMS1117-3.3 ×1
- 12MHz 晶振 数量: 1
- OLED 屏幕 x1
- 1k 电阻 x2
- 10k 电阻 x3
- 红色 LED x2
- 绿色 LED x1
- 470Ω 电阻 x2

## PCB 约束
- 层数：2
- 板尺寸：60x40mm
- 铜厚：1oz
- 4个安装孔
"""
    wt = parse_wish(tpl, "stm32_tpl")
    rec_map = {r["requested_name"]: r for r in wt.reconciliation}
    assert len(wt.reconciliation) == 11, f"应精确保留全部11条BOM条目: {[r['requested_name'] for r in wt.reconciliation]}"
    assert all(r["requested_qty"] == r["planned_qty"] for r in wt.reconciliation), wt.reconciliation
    assert any("1k 电阻" in k and v["planned_qty"] == 2 for k, v in rec_map.items()), rec_map
    assert any("10k 电阻" in k and v["planned_qty"] == 3 for k, v in rec_map.items()), rec_map
    assert any("红色 LED" in k and v["planned_qty"] == 2 for k, v in rec_map.items()), rec_map
    assert any("绿色 LED" in k and v["planned_qty"] == 1 for k, v in rec_map.items()), rec_map
    assert any("470Ω" in c["name"] for c in wt.components), wt.components
    assert sum(1 for c in wt.components if "470Ω" in c["name"]) == 2
    assert wt.electrical_audit["ok"] is True, wt.electrical_audit
    chk_map = {c["name"]: c["passed"] for c in wt.electrical_audit["checks"]}
    for required_chk in (
        "typec_cc_pulldown_present",
        "no_direct_led_short",
        "power_domains_isolated",
        "ic_decoupling_present",
        "i2c_pullups_present",
        "crystal_load_caps_present",
        "no_single_pin_nets",
        "name_quantity_reconciled",
    ):
        assert chk_map.get(required_chk) is True, f"{required_chk} 失败: {wt.electrical_audit}"

    # 4) ESP32-C3、RP2040（1.1V 内核隔离）与 24V大电流功率+CAN+继电器多型号验证 + 未知芯片保留
    w_esp = parse_wish("ESP32-C3 Type-C 联网板，带 十二颗 WS2812，2个按键，ATmega328P", "esp_ws")
    assert sum(1 for c in w_esp.components if "WS2812" in c["name"]) == 12
    assert any(c["name"] == "ATmega328P" for c in w_esp.components)
    assert w_esp.electrical_audit["ok"] is True, w_esp.electrical_audit

    w_rp = parse_wish("RP2040 主控板，Type-C 供电，12MHz 晶振，2颗状态 LED", "rp_test")
    assert any(n["name"] == "1V1_CORE" for n in w_rp.nets), w_rp.nets
    assert w_rp.electrical_audit["ok"] is True, w_rp.electrical_audit

    w_hv = parse_wish("24V 大电流 FOC 电机控制与 CAN 通信板，STM32F103C8T6 + TJA1050 + 继电器 + 蜂鸣器 + DRV8301", "hv_can")
    assert w_hv.copper_weight == "2oz", f"24V大电流未自动升级2oz: {w_hv.copper_weight}"
    hv_names = " ".join(c["name"] for c in w_hv.components)
    assert "LM2596S-5.0" in hv_names and ("SS34" in hv_names or "SS36" in hv_names) and "AMS1117-3.3" in hv_names, hv_names
    assert any(c["name"] in ("SWPA5040S470MT", "SWPA8040S470MT") and c["ref"].startswith("L") for c in w_hv.components), w_hv.components
    assert "1N4148W" in hv_names and "AO3400A" in hv_names and "0603WAF1200T5E" in hv_names, hv_names
    assert "DRV8301" in hv_names, hv_names
    assert w_hv.electrical_audit["ok"] is True, w_hv.electrical_audit

    # 5) 反向拦截测试：审计器必须捕获 LED 直连短接、Type-C 缺 CC 下拉、STM32 误接 5V
    bad = Wish(
        raw="bad board",
        components=[
            {"ref": "J1", "name": "TYPE-C-31-M-12", "c_number": "C165948", "keyword": "Type-C", "quantity": 1, "role": "connector"},
            {"ref": "U1", "name": "STM32F103C8T6", "c_number": "C8734", "keyword": "STM32", "quantity": 1, "role": "ic"},
            {"ref": "D1", "name": "KT-0603R", "c_number": "C2286", "keyword": "LED", "quantity": 1, "role": "led"},
        ],
        nets=[
            {"name": "5V", "type": "power", "connections": [{"ref": "J1", "pin": "VBUS"}, {"ref": "U1", "pin": "VDD"}, {"ref": "D1", "pin": "A"}]},
            {"name": "GND", "type": "ground", "connections": [{"ref": "J1", "pin": "GND"}, {"ref": "U1", "pin": "VSS"}, {"ref": "D1", "pin": "K"}]},
        ],
    )
    bad_audit = audit_wish_electrical_rules(bad)
    assert bad_audit["ok"] is False
    bad_map = {c["name"]: c["passed"] for c in bad_audit["checks"]}
    assert bad_map["no_direct_led_short"] is False
    assert bad_map["typec_cc_pulldown_present"] is False
    assert bad_map["power_domains_isolated"] is False


def test_live_pin_refinement_model_repair_revision_and_dfm():
    # 1) 未知冷门芯片实测引脚自省自适应：MPU6050 与 W25Q32（单字母前缀与"与"拆分）
    w_cold = parse_wish("STM32F103C8T6 + Type-C + 外接 MPU6050 与 W25Q32", "cold_chip")
    cold_names = {c["name"] for c in w_cold.components}
    assert "MPU6050" in cold_names and "W25Q32" in cold_names, cold_names
    ref_by_name = {c["name"]: c["ref"] for c in w_cold.components}
    fake_live_pins = {
        ref_by_name["STM32F103C8T6"]: {
            "ref": ref_by_name["STM32F103C8T6"], "name": "STM32F103C8T6",
            "pins": [
                {"pinNumber": "1", "pinName": "VBAT"}, {"pinNumber": "24", "pinName": "VDD_1"},
                {"pinNumber": "23", "pinName": "VSS_1"}, {"pinNumber": "42", "pinName": "PB6"},
                {"pinNumber": "43", "pinName": "PB7"}, {"pinNumber": "15", "pinName": "PA5"},
                {"pinNumber": "16", "pinName": "PA6"}, {"pinNumber": "17", "pinName": "PA7"},
                {"pinNumber": "14", "pinName": "PA4"},
            ],
        },
        ref_by_name["MPU6050"]: {
            "ref": ref_by_name["MPU6050"], "name": "MPU6050",
            "pins": [
                {"pinNumber": "8", "pinName": "VLOGIC"},
                {"pinNumber": "13", "pinName": "VDD"}, {"pinNumber": "18", "pinName": "GND"},
                {"pinNumber": "23", "pinName": "SCL"}, {"pinNumber": "24", "pinName": "SDA"},
            ],
        },
        ref_by_name["W25Q32"]: {
            "ref": ref_by_name["W25Q32"], "name": "W25Q32",
            "pins": [
                {"pinNumber": "B4", "pinName": "VCC"}, {"pinNumber": "B3", "pinName": "GND"},
                {"pinNumber": "C2", "pinName": "CS#"}, {"pinNumber": "D2", "pinName": "DO(IO1)"},
                {"pinNumber": "D3", "pinName": "DI(IO0)"}, {"pinNumber": "B2", "pinName": "CLK"},
                {"pinNumber": "C4", "pinName": "WP#(IO2)"}, {"pinNumber": "D4", "pinName": "HOLD#(IO3)"},
            ],
        },
    }
    repairs = refine_nets_with_live_pins(w_cold, fake_live_pins)
    assert any("MPU6050" in str(r) or "I2C" in str(r) for r in repairs), repairs
    assert any("SPI" in str(r) for r in repairs), repairs
    net_map_cold = {n["name"]: n["connections"] for n in w_cold.nets}
    assert {"I2C_SDA", "I2C_SCL", "SPI_SCK", "SPI_MOSI", "SPI_MISO", "SPI_CS"}.issubset(net_map_cold.keys()), net_map_cold.keys()
    assert any(c["pin"] == "VLOGIC" for c in net_map_cold["3V3"]), net_map_cold["3V3"]
    assert any(c["pin"] == "CS#" for c in net_map_cold["SPI_CS"]), net_map_cold["SPI_CS"]
    assert any(c["pin"] == "DI(IO0)" for c in net_map_cold["SPI_MOSI"]), net_map_cold["SPI_MOSI"]
    assert any(c["pin"] == "DO(IO1)" for c in net_map_cold["SPI_MISO"]), net_map_cold["SPI_MISO"]

    # 2) 大模型半成品电路自动电气修复（LLM 漏掉 CC 5.1kΩ、LED 限流电阻、STM32 误接 5V、缺去耦）
    llm_wish = Wish(
        raw="STM32F103C8T6 + Type-C + 2颗红色LED",
        components=[
            {"ref": "J1", "name": "TYPE-C-31-M-12", "c_number": "C165948", "keyword": "Type-C", "quantity": 1, "role": "connector"},
            {"ref": "U1", "name": "STM32F103C8T6", "c_number": "C8734", "keyword": "STM32", "quantity": 1, "role": "ic"},
            {"ref": "D1", "name": "KT-0603R", "c_number": "C2286", "keyword": "红色LED", "quantity": 1, "role": "led"},
            {"ref": "D2", "name": "KT-0603R", "c_number": "C2286", "keyword": "红色LED", "quantity": 1, "role": "led"},
        ],
        nets=[
            {"name": "5V", "type": "power", "connections": [{"ref": "J1", "pin": "VBUS"}, {"ref": "U1", "pin": "VDD"}, {"ref": "D1", "pin": "A"}, {"ref": "D2", "pin": "A"}]},
            {"name": "GND", "type": "ground", "connections": [{"ref": "J1", "pin": "GND"}, {"ref": "U1", "pin": "VSS"}, {"ref": "D1", "pin": "K"}, {"ref": "D2", "pin": "K"}]},
            {"name": "DANGLING_BAD", "type": "signal", "connections": [{"ref": "U1", "pin": "PA0"}]},
        ],
    )
    fixes = _repair_model_wish(llm_wish, llm_wish.raw)
    llm_wish.electrical_audit = audit_wish_electrical_rules(llm_wish)
    assert len(fixes) >= 4, fixes
    assert llm_wish.electrical_audit["ok"] is True, llm_wish.electrical_audit
    assert not any(n["name"] == "DANGLING_BAD" for n in llm_wish.nets)
    assert any("AMS1117" in c["name"] for c in llm_wish.components)

    # 3) 增量改版升级：多数量 LED、感性负载、高压 4.7kΩ 限流、禁止盲目把电阻短接电源-地
    with tempfile.TemporaryDirectory() as tmp:
        eng = WishEngine(work_dir=tmp, log_dir=os.path.join(tmp, "logs"))
        w_base = parse_wish("做一块555闪烁灯板，50x30mm，2层板", "rev_qty")
        nc_leds, nn_leds = eng._parse_revision_delta("增加 3 颗红色 LED", w_base)
        assert sum(1 for c in nc_leds if c["role"] == "led") == 3, nc_leds
        assert sum(1 for c in nc_leds if c["c_number"] == "C21190") == 3, nc_leds

        w_hv = parse_wish("LM2596 24V降压板", "rev_hv")
        w_hv.nets = [{"name": "24V", "type": "power", "connections": [{"ref": "U1", "pin": "VIN"}]}, {"name": "GND", "type": "ground", "connections": [{"ref": "U1", "pin": "GND"}]}]
        nc_hv, _ = eng._parse_revision_delta("增加 1 颗 LED", w_hv)
        assert any(c["c_number"] == "C25804" for c in nc_hv), f"24V 改版 LED 应配 10kΩ (C25804, 48mW，避开 4.7kΩ 103mW 过功耗): {nc_hv}"

        nc_bz, nn_bz = eng._parse_revision_delta("增加 1 个蜂鸣器", w_base)
        assert any("AO3400A" in c["name"] for c in nc_bz) and any("1N4148W" in c["name"] for c in nc_bz), nc_bz

        nc_r, nn_r = eng._parse_revision_delta("增加 10k 电阻", w_base)
        assert sum(1 for c in nc_r if c["ref"].startswith("R")) == 1
        assert not any(n["name"] in ("VCC", "VBAT") for n in nn_r), f"普通电阻不可跨接电源地: {nn_r}"

        # 4) DFM 导出完整性检查
        out_d = os.path.join(tmp, "deliv")
        os.makedirs(out_d, exist_ok=True)
        Path(os.path.join(out_d, "BOM.csv")).write_text("ref,name\nU1,NE555\n", encoding="utf-8")
        Path(os.path.join(out_d, "PnP.csv")).write_text("ref,x,y\nU1,10,10\n", encoding="utf-8")
        Path(os.path.join(out_d, "netlist.txt")).write_text("(net (code 1) (name VCC) (node (ref U1) (pin VCC)))\n(net (code 2) (name GND) (node (ref U1) (pin GND)))\n", encoding="utf-8")
        import zipfile as zf_mod
        with zf_mod.ZipFile(os.path.join(out_d, "gerber.zip"), "w") as gz:
            gz.writestr("Gerber_TopLayer.GTL", "G04 test*")
        dfm = eng._inspect_export_dfm(out_d, w_base, WishResult(success=True, pcb={"routed": True}))
        assert dfm["all_exports_ready"] is True and dfm["bom_rows"] == 1 and dfm["gerber_layer_files"] == 1 and dfm["netlist_nets"] == 2, dfm
        Path(os.path.join(out_d, "netlist.txt")).write_text(
            json.dumps({"components": {"gge1": {"pinInfoMap": {"1": {"net": "VCC"}, "2": {"net": "GND"}, "3": {"net": "LED_DRV"}}}}}),
            encoding="utf-8",
        )
        dfm_json_net = eng._inspect_export_dfm(out_d, w_base, WishResult(success=True, pcb={"routed": True}))
        assert dfm_json_net["netlist_nets"] == 3, dfm_json_net

    # 5) 扩展 MCU (ATmega328P) 与电源稳压 (XL4015) / 感性续流 / CAN 120R 修复
    w_avr = parse_wish("做一块 ATmega328P 传感器板，Type-C供电，外接 BME280 与 1 个蜂鸣器", "avr_test")
    assert any("ATmega328P" in c["name"] for c in w_avr.components), w_avr.components
    avr_checks = {c["name"]: c["passed"] for c in w_avr.electrical_audit["checks"]}
    assert avr_checks.get("inductive_flyback_present") is True, avr_checks
    assert w_avr.electrical_audit["ok"] is True, w_avr.electrical_audit

    w_xl = parse_wish("做一块 XL4015 24V降压供电板，带 2 颗红色 LED，50x40mm，2层板", "xl_test")
    xl_checks = {c["name"]: c["passed"] for c in w_xl.electrical_audit["checks"]}
    assert xl_checks.get("buck_inductor_diode_present") is True, xl_checks
    assert not any("LM2596" in c["name"] for c in w_xl.components), "指定 XL4015 时不应硬塞 LM2596"
    assert w_xl.copper_weight == "2oz" and w_xl.electrical_audit["ok"] is True, w_xl.electrical_audit

    # 大模型重复脚去重 + CAN 120Ω 修复
    can_llm = Wish(
        raw="STM32 + TJA1050 CAN板",
        components=[
            {"ref": "U1", "name": "STM32F103C8T6", "c_number": "C8734", "role": "ic"},
            {"ref": "U2", "name": "TJA1050T", "c_number": "C55090143", "role": "ic"},
        ],
        nets=[
            {"name": "CANH", "type": "signal", "connections": [{"ref": "U2", "pin": "CANH"}, {"ref": "U2", "pin": "CANH"}]},
            {"name": "CANL", "type": "signal", "connections": [{"ref": "U2", "pin": "CANL"}]},
        ],
    )
    can_fixes = _repair_model_wish(can_llm, can_llm.raw)
    assert any("120R" in fx for fx in can_fixes), can_fixes
    canh_net = next(n for n in can_llm.nets if n["name"] == "CANH")
    assert len(canh_net["connections"]) == 2 and any(cn["ref"].startswith("R") for cn in canh_net["connections"]), canh_net


def test_mcu_gpio_collision_prevention_and_multi_spi():
    # 1) 同一 MCU 同时接 WS2812 + 3 LED + 1 蜂鸣器 + 1 继电器 + 2 按键，绝不能产生复用信号脚冲突
    w_combo = parse_wish(
        "STM32F103C8T6 + Type-C + 1颗WS2812 + 3颗红色LED + 1个蜂鸣器 + 1个继电器 + 2个按键，12V供电",
        "gpio_combo",
    )
    mcu_sig_pins = []
    for nn in w_combo.nets:
        if nn.get("type") == "signal":
            for cn in (nn.get("connections") or []):
                if str(cn.get("ref", "")).upper() == "U1":
                    mcu_sig_pins.append(str(cn["pin"]).upper())
    assert len(mcu_sig_pins) == len(set(mcu_sig_pins)), f"STM32 U1 出现复用信号脚冲突: {mcu_sig_pins}"

    # 2) 多 SPI 从器件：LSM6DS3TR-C 已占 SPI_CS (PA4) 且 LED_IO_1 已占 PA1 时，第二颗 SPI_CS_U* 自动避开 PA1
    w_multi_spi = parse_wish(
        "STM32F103C8T6 + LSM6DS3TR-C + W25Q32 + 1颗红色LED",
        "multi_spi",
    )
    w25_comp = next(c for c in w_multi_spi.components if "W25Q32" in c["name"].upper())
    u1_ref = next(c["ref"] for c in w_multi_spi.components if "STM32" in c["name"].upper())
    fake_pins = {
        w25_comp["ref"]: {
            "ref": w25_comp["ref"],
            "name": "W25Q32FV-SO8",
            "pins": [
                {"pinNumber": "8", "pinName": "VCC"}, {"pinNumber": "4", "pinName": "GND"},
                {"pinNumber": "1", "pinName": "/CS"}, {"pinNumber": "2", "pinName": "DO"},
                {"pinNumber": "5", "pinName": "DI"}, {"pinNumber": "6", "pinName": "CLK"},
            ],
        }
    }
    rep = refine_nets_with_live_pins(w_multi_spi, fake_pins)
    assert any("SPI" in r for r in rep), rep
    u1_sig = [
        (nn["name"], str(cn["pin"]).upper())
        for nn in w_multi_spi.nets if nn.get("type") == "signal"
        for cn in (nn.get("connections") or []) if str(cn.get("ref", "")).upper() == u1_ref.upper()
    ]
    u1_pin_only = [p for _nm, p in u1_sig]
    assert len(u1_pin_only) == len(set(u1_pin_only)), f"多 SPI CS 冲突: {u1_sig}"


def test_no_meta_parallel_scoring_rs485_selfhealer_and_llm_json():
    # 1) 验证已彻底移除 Meta/Llama，剩余 7 家云端适配器并行调用全部通过
    with tempfile.TemporaryDirectory() as tmp:
        orch = WishForgeOrchestrator(work_dir=tmp, log_dir=os.path.join(tmp, "logs"))
        models = orch.get_registered_models()
        vendors = [m["vendor"] for m in models]
        assert len(vendors) == 7 and "Meta" not in vendors, vendors
        resps = model_registry.call_all("测试提示")
        assert len(resps) == 7 and "Meta" not in resps and all(r.success for r in resps.values()), resps

        # 2) 验证 Orchestrator 需求质量打分（合规完整电路得分严格高于残缺/裸接 LED JSON）
        bad_json = json.dumps({
            "components": [{"ref": "D1", "search_name": "KT-0603R", "c_number": "C2286", "role": "led"}],
            "nets": [{"name": "5V", "type": "power", "connections": [{"ref": "D1", "pin": "A"}]}],
        })
        good_json = '以下是设计结果：\n```json\n' + json.dumps({
            "components": [
                {"ref": "U1", "search_name": "STM32F103C8T6", "c_number": "C8734", "role": "ic"},
                {"ref": "U2", "search_name": "AMS1117-3.3", "c_number": "C2891839", "role": "ic"},
                {"ref": "C1", "search_name": "CC0603KRX7R9BB104", "c_number": "C14663", "role": "passive"},
                {"ref": "R1", "search_name": "0603WAF1001T5E", "c_number": "C21190", "role": "passive"},
                {"ref": "D1", "search_name": "KT-0603R", "c_number": "C2286", "role": "led"},
            ],
            "nets": [
                {"name": "5V", "type": "power", "connections": [{"ref": "U2", "pin": "VIN"}]},
                {"name": "3V3", "type": "power", "connections": [{"ref": "U2", "pin": "VOUT"}, {"ref": "U1", "pin": "VDD"}, {"ref": "C1", "pin": "1"}, {"ref": "R1", "pin": "1"}]},
                {"name": "LED_A", "type": "signal", "connections": [{"ref": "R1", "pin": "2"}, {"ref": "D1", "pin": "A"}]},
                {"name": "GND", "type": "ground", "connections": [{"ref": "U2", "pin": "GND"}, {"ref": "U1", "pin": "VSS"}, {"ref": "C1", "pin": "2"}, {"ref": "D1", "pin": "K"}]},
            ],
        }, ensure_ascii=False) + '\n```'
        sc_bad, _, meta_bad = orch._score_design_candidate(bad_json, "STM32板", "demo")
        sc_good, parsed_good, meta_good = orch._score_design_candidate(good_json, "STM32板", "demo")
        assert meta_good["parse_ok"] is True and parsed_good is not None and sc_good > sc_bad, (sc_good, sc_bad, meta_bad, meta_good)

        # 3) 验证 SelfHealer 真实参数反馈（DRC/超时未解时触发扩框与超时倍增，传入 EDA_CLI）
        healer = orch.healer
        healer.log_error("verify", ErrorType.DRC_FAIL.value, "Clearance error")
        healer.log_error("pcb", ErrorType.CLI_TIMEOUT.value, "CLI timeout")
        analysis = healer.analyze()
        healer.upgrade_strategy(analysis)
        assert healer.get_pcb_overrides()["board_expand_scale"] > 1.0, healer.get_pcb_overrides()
        assert healer.get_cli_timeout_scale() > 1.0, healer.get_cli_timeout_scale()

    # 4) 验证 RS485 (DE/RE + 120Ω) 与 FOC 驱动拓扑及电力体检
    w_485 = parse_wish("STM32F103C8T6 + MAX485 RS485通信板 + 1颗红色LED，60x40mm，2层板", "rs485_test")
    assert any("MAX485" in c["name"].upper() for c in w_485.components), w_485.components
    chk_485 = {c["name"]: c["passed"] for c in w_485.electrical_audit["checks"]}
    assert chk_485.get("rs485_termination_present") is True, chk_485
    assert any(n["name"] == "RS485_DE" and len(n["connections"]) == 3 for n in w_485.nets), w_485.nets
    assert w_485.electrical_audit["ok"] is True, w_485.electrical_audit

    w_foc = parse_wish("DRV8301 24V无刷电机FOC驱动板 + STM32F103C8T6 + CAN，80x60mm，4层板", "foc_drv")
    assert any("DRV8301" in c["name"].upper() for c in w_foc.components), w_foc.components
    assert w_foc.copper_weight == "2oz" and w_foc.electrical_audit["ok"] is True, w_foc.electrical_audit

    # 5) Mock HTTP 验证 _call_llm_json 对杂乱解说包裹 JSON 的提取容错
    from unittest import mock

    class _FakeResp:
        def __init__(self, payload_bytes: bytes):
            self._data = payload_bytes
        def read(self) -> bytes:
            return self._data
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    noisy_reply = json.dumps({
        "choices": [{
            "message": {
                "content": '这是设计方案说明：\n{"components": [{"ref": "U1", "search_name": "NE555"}], "nets": []}\n请查收！'
            }
        }]
    }).encode("utf-8")
    with mock.patch("urllib.request.urlopen", return_value=_FakeResp(noisy_reply)):
        parsed_http = _call_llm_json("sys", "usr", {"vendor": "DeepSeek", "api_key": "sk-test", "base_url": "https://example.com/v1", "model": "deepseek-chat"})
        assert isinstance(parsed_http, dict) and parsed_http["components"][0]["ref"] == "U1", parsed_http


def test_strict_drc_and_non_mock_assertions():
    from src.eda_bridge.cli_bridge import EDA_CLI, ProjectInfo
    from src.model_adapter.adapters import OpenAIAdapter
    from tests.assertions import assert_model_validation

    # 1) mock 适配器响应必须携带 is_mock=True，且 assert_model_validation 绝不计入通过
    mock_resp = OpenAIAdapter(api_key="").generate("hello")
    assert mock_resp.is_mock is True
    mv = assert_model_validation({
        "requirement": {
            "OpenAI": {"verified": False, "success": True, "is_mock": True, "status": "未验证(mock)"},
            "DeepSeek": {"verified": False, "success": True, "is_mock": True, "status": "未验证(mock)"},
        }
    })
    assert mv["status"] == "未验证" and mv["passed"] == 0 and mv["mock_count"] == 2, mv
    try:
        assert_model_validation({"requirement": {"OpenAI": {"verified": False, "is_mock": True}}}, require_real=True)
        raise AssertionError("mock-only with require_real=True must fail")
    except AssertionError as e:
        assert "未验证" in str(e)

    # 2) check_drc 严格口径：pcbViolations 非空 / schWarnings 非空一律判 False
    cli = EDA_CLI()
    cli._project = ProjectInfo(project_uuid="uuid_1", project_name="p1", project_path="", run_mode="ONLINE")
    orig_invoke = cli._invoke
    try:
        cli._invoke = lambda *a, **kw: {
            "ok": True,
            "value": {
                "pcbPass": True, "schPass": True, "pcbTotalCount": 1,
                "violations": ["Clearance Error: U1 <-> C1"],
                "schErrors": [], "schWarnings": [], "schAttrWarnings": [],
            },
        }
        drc1 = cli.check_drc(sync_before_check=False)
        assert drc1["ok"] is False and drc1["pcbTotalCount"] == 1, drc1

        cli._invoke = lambda *a, **kw: {
            "ok": True,
            "value": {
                "pcbPass": True, "schPass": False, "pcbTotalCount": 0,
                "violations": [], "schErrors": [], "schWarnings": ["SHOWDANDLING: $1N35"],
                "schAttrWarnings": ["ATTRMATCHCODE: C1"],
            },
        }
        drc2 = cli.check_drc(sync_before_check=False)
        assert drc2["ok"] is False and drc2["schWarnings"], drc2

        cli._invoke = lambda *a, **kw: {
            "ok": True,
            "value": {
                "pcbPass": True, "schPass": True, "pcbTotalCount": 0,
                "violations": [], "schErrors": [], "schWarnings": [],
                "schAttrWarnings": ["ATTRMATCHCODE: C1"],
            },
        }
        drc3 = cli.check_drc(sync_before_check=False)
        assert drc3["ok"] is True, drc3
    finally:
        cli._invoke = orig_invoke




def test_badge_matrix_functional_connectivity_and_honesty():
    import copy
    import tempfile
    from src.wish_engine import (
        parse_wish,
        validate_functional_connectivity,
        assert_functional_connectivity,
    )
    from tests.assertions import assert_functional_connectivity as assert_func_deliverable
    from src.self_healer import SelfHealer

    # 1) Step 1: badge 完整 LED 矩阵网络合成（双 HT16K33A 各 16x8 = 256 LED，双独立 I2C）
    badge_text = (
        "做一块「提示符徽章」：32×8 红色 LED 点阵（0402，256 颗），\n"
        "两颗 HT16K33A 各管半屏，各走一路 I²C 上拉接 5V；\n"
        "主控 CH32V203C8T6 + 12MHz 晶振；USB-C 供电兼通信，\n"
        "0.75A 自恢复保险丝，ME6211 出 3V3；\n"
        "LSM6DS3TR-C 六轴 IMU 走 SPI；RESET/BOOT/MODE 三个按键；1×4 SWD 排针；\n"
        "四层板 96.5×49.5mm：L1信号 / In1 GND / In2 5V / L4信号；\n"
        "每颗料都要有立创编号，选嘉立创贴片库有货的。"
    )
    bw = parse_wish(badge_text, "badge_matrix_test")
    net_names = {n["name"] for n in bw.nets}
    # 必须包含 48 条矩阵网 + 双路独立 I2C
    for prefix in ("M1", "M2"):
        for r_i in range(16):
            assert f"{prefix}_ROW{r_i}" in net_names, f"缺少矩阵行网 {prefix}_ROW{r_i}"
        for c_i in range(8):
            assert f"{prefix}_COM{c_i}" in net_names, f"缺少矩阵列网 {prefix}_COM{c_i}"
    assert {"I2C_SDA", "I2C_SCL", "I2C2_SDA", "I2C2_SCL"}.issubset(net_names), f"双 HT16K33A 必须拆分双路 I2C: {net_names}"
    assert len(bw.pin_connection_table) >= 600, f"pin_connection_table 连接数过少: {len(bw.pin_connection_table)}"
    assert bw.electrical_audit.get("ok") is True, f"badge 电气审计失败: {bw.electrical_audit}"

    # 2) Step 2: 网表级功能连通性断言 — 正常矩阵必须转绿
    ok_rep = assert_functional_connectivity(wish=bw)
    assert ok_rep["ok"] is True
    assert ok_rep["metrics"]["led_count"] == 256
    assert ok_rep["metrics"]["matrix_crosspoints"] == 256
    assert ok_rep["metrics"]["matrix_row_nets"] == 32
    assert ok_rep["metrics"]["matrix_com_nets"] == 16

    # 2b) 反例：剔除矩阵网（模拟旧版 LED 全 NC 但 DRC=0 的假通过）-> 必须报红抛 AssertionError
    broken_bw = copy.deepcopy(bw)
    broken_bw.nets = [n for n in broken_bw.nets if not n["name"].startswith(("M1_", "M2_"))]
    bad_rep = validate_functional_connectivity(wish=broken_bw)
    assert bad_rep["ok"] is False, "LED 矩阵未连时必须判定功能验证失败"
    try:
        assert_functional_connectivity(wish=broken_bw)
        raise AssertionError("未连矩阵却通过了 assert_functional_connectivity")
    except AssertionError as e:
        assert "led_two_pin_connected" in str(e) and "driver_ic_outputs_connected" in str(e), str(e)

    # 2c) 反例：导出网表 JSON 校验（模拟旧版 work_badge 导出网表 256 LED + ROW/COM net 为空）-> 必须报红
    fake_broken_nl = {
        "components": {
            "g_u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "HT16K33A-28SSOP", "Supplier Part": "C5444738"},
                "pinInfoMap": {
                    "1": {"name": "VSS", "number": "1", "net": "GND"},
                    "2": {"name": "COM0/AD", "number": "2", "net": ""},
                    "25": {"name": "ROW0/A2", "number": "25", "net": ""},
                    "26": {"name": "SCL", "number": "26", "net": "I2C_SCL"},
                    "27": {"name": "SDA", "number": "27", "net": "I2C_SDA"},
                    "28": {"name": "VDD", "number": "28", "net": "5V"},
                },
            },
            "g_d1": {
                "props": {"Designator": "D1", "Manufacturer Part": "0402LED", "Supplier Part": "C9900023982"},
                "pinInfoMap": {
                    "1": {"name": "-", "number": "1", "net": ""},
                    "2": {"name": "+", "number": "2", "net": ""},
                },
            },
        }
    }
    try:
        assert_func_deliverable(netlist_json=fake_broken_nl)
        raise AssertionError("导出网表 LED/HT16K33A 未连却未拦截")
    except AssertionError as e:
        assert "led_two_pin_connected" in str(e), str(e)

    # 3) Step 3: 数据诚实性（vendor_calls 区分 is_mock，error_log 记录 run_id）
    with tempfile.TemporaryDirectory() as td:
        healer = SelfHealer(log_dir=td, run_id="run_test_honesty_001")
        healer.record_model_call("OpenAI", False, is_mock=True)
        healer.record_model_call("OpenAI", True, is_mock=True)  # 即使传 True，is_mock=True 绝不计入真实成功
        healer.record_model_call("DeepSeek", True, is_mock=False)
        eid = healer.log_error(stage="verify", error_type="drc_fail", error_message="synthetic test")
        assert eid

        an = healer.analyze()
        assert an.vendor_success_rate["OpenAI"]["success"] == 0
        assert an.vendor_success_rate["OpenAI"]["mock_calls"] == 2
        assert an.vendor_success_rate["OpenAI"]["is_mock_only"] is True
        assert an.vendor_success_rate["DeepSeek"]["success"] == 1
        assert an.vendor_success_rate["DeepSeek"]["mock_calls"] == 0

        healer.upgrade_strategy(an)
        assert healer.get_preferred_vendor() != "OpenAI", "mock 厂商绝不可升为首选"

        err_data = json.loads(open(os.path.join(td, "error_log.json"), encoding="utf-8").read())
        assert err_data["last_run_id"] == "run_test_honesty_001"
        assert err_data["records"][-1]["run_id"] == "run_test_honesty_001"
        vc_data = json.loads(open(os.path.join(td, "vendor_calls.json"), encoding="utf-8").read())
        assert vc_data["OpenAI"]["is_mock_only"] is True and vc_data["OpenAI"]["real_success"] == 0




def test_foc_esp32_revisions_and_strict_ic_floor_gates():
    from src.wish_engine import parse_wish, assert_functional_connectivity, validate_functional_connectivity
    from src.orchestrator import WishForgeOrchestrator
    from src.revision_engine import RevisionEngine, RevisionPlan

    def _mk_plan(rev_id: str, req: str) -> RevisionPlan:
        return RevisionPlan(
            revision_id=rev_id,
            new_requirement=req,
            affected_modules=[],
            preserved_constraints=[],
            new_constraints=[],
            verification_targets=[],
        )

    # 1) FOC 24V 驱动板：必须合成真实 24V Buck + STM32 + DRV8301 + 信号线，并通过功能连通性硬断言
    fw = parse_wish("从零设计一块用于840型永磁同步电机的24V有感FOC驱动板", "foc_driver_840")
    f_names = " ".join(c["name"].upper() for c in fw.components)
    assert "DRV8301" in f_names and "STM32F103" in f_names and "LM2596" in f_names, f"FOC 缺少核心器件: {fw.components}"
    foc_rep = assert_functional_connectivity(wish=fw)
    assert foc_rep["ok"] is True and foc_rep["metrics"]["total_connected_pins"] >= len(fw.components) * 2

    # 2) ESP32-P4 副屏板：必须给 VDDPST/VDD_HP 供电、CHIP_PU 上拉、HDMI I2C+5V+GND 连通
    ew = parse_wish("设计一块ESP32-P4驱动的副屏板，含HDMI输入和SPI显示输出", "esp32_subscreen")
    esp_rep = assert_functional_connectivity(wish=ew)
    assert esp_rep["ok"] is True, esp_rep

    # 3) RevisionEngine 改版专项验证：CAN 改版 120Ω 接 CANH/CANL，USB-C PD 改版双 5.1kΩ 接 CC1/CC2（严禁跨接 VCC-GND）
    with tempfile.TemporaryDirectory() as td_rev:
        orch = WishForgeOrchestrator(work_dir=os.path.join(td_rev, "foc"), log_dir=os.path.join(td_rev, "logs1"))
        orch.context.components = list(fw.components)
        orch.context.nets = list(fw.nets)
        re_eng = RevisionEngine(orch)

        can_comps, can_nets = re_eng._extract_components_and_nets(
            _mk_plan("r1", "增加CAN总线通信接口 C12345，支持与上位机实时通信")
        )
        can_net_names = {n["name"].upper() for n in can_nets}
        assert {"CANH", "CANL"}.issubset(can_net_names), f"CAN改版缺少 CANH/CANL: {can_nets}"
        merged_c = list(fw.components) + can_comps
        merged_n = list(fw.nets) + can_nets
        assert_functional_connectivity(components=merged_c, nets=merged_n)

        ot_comps, ot_nets = re_eng._extract_components_and_nets(
            _mk_plan("r2", "增加过温保护 C33333，阈值85°C，自动降频")
        )
        assert ot_comps and ot_nets
        assert not any(str(c.get("c_number", "")).upper() == "C33333" or str(c.get("name", "")).upper() == "C33333" for c in ot_comps), (
            f"占位符 C33333 不得泄漏为真实器件: {ot_comps}"
        )
        assert_functional_connectivity(components=merged_c + ot_comps, nets=merged_n + ot_nets)

        # 确认三个在线测试脚本均显式接入 assert_functional_connectivity
        for tc_rel in (
            "tests/test_case_1_555_breathing_led/test_555_breathing_led.py",
            "tests/test_case_2_esp32_subscreen/test_esp32_subscreen.py",
            "tests/test_case_3_foc_driver/test_foc_driver.py",
        ):
            tc_txt = (Path(__file__).resolve().parent.parent / tc_rel).read_text(encoding="utf-8")
            assert "assert_functional_connectivity(" in tc_txt, f"{tc_rel} 未显式调用 assert_functional_connectivity" 

        orch2 = WishForgeOrchestrator(work_dir=os.path.join(td_rev, "esp"), log_dir=os.path.join(td_rev, "logs2"))
        orch2.context.components = list(ew.components)
        orch2.context.nets = list(ew.nets)
        re_eng2 = RevisionEngine(orch2)
        pd_comps, pd_nets = re_eng2._extract_components_and_nets(
            _mk_plan("r1", "增加USB-C PD充电支持 C12345，充电功率15W")
        )
        pd_net_names = {n["name"].upper() for n in pd_nets}
        assert {"USB_CC1_REV", "USB_CC2_REV"}.issubset(pd_net_names), f"USB-C改版缺少 CC 下拉网: {pd_nets}"
        assert_functional_connectivity(components=list(ew.components) + pd_comps, nets=list(ew.nets) + pd_nets)

    # 4) 硬红灯反例：0 连线 / IC 缺电源 / IC 缺信号 / 电阻短接 VCC-GND 全部必须判红
    zero_wire_nl = {
        "components": {
            "g1": {
                "props": {"Designator": "U1", "Manufacturer Part": "TJA1050T"},
                "pinInfoMap": {"1": {"name": "TXD", "net": ""}, "2": {"name": "GND", "net": ""}, "3": {"name": "VCC", "net": ""}},
            }
        }
    }
    r0 = validate_functional_connectivity(netlist_json=zero_wire_nl, wiring={"wiredCount": 0, "ncCount": 8})
    assert r0["ok"] is False
    err_blob0 = " ".join(r0["errors"])
    assert "min_connected_pins_floor" in err_blob0 and "ic_power_ground_signal_connected" in err_blob0 and "wiring_metrics_guard" in err_blob0

    bad_ic_and_res_nl = {
        "components": {
            "g1": {
                "props": {"Designator": "U1", "Manufacturer Part": "ESP32-P4"},
                "pinInfoMap": {
                    "4": {"name": "GPIO4", "net": "I2C_SDA"},
                    "5": {"name": "GPIO5", "net": "I2C_SCL"},
                    "105": {"name": "GND", "net": "GND"},
                    "9": {"name": "VDDPST_1", "net": ""},
                },
            },
            "g2": {
                "props": {"Designator": "R2", "Manufacturer Part": "0603WAF1200T5E"},
                "pinInfoMap": {"1": {"name": "1", "net": "VCC"}, "2": {"name": "2", "net": "GND"}},
            },
        }
    }
    r1 = validate_functional_connectivity(netlist_json=bad_ic_and_res_nl)
    assert r1["ok"] is False
    err_blob1 = " ".join(r1["errors"])
    assert "ic_power_ground_signal_connected" in err_blob1 and "no_resistor_power_short" in err_blob1


def test_upgrade_regressions():
    import zipfile as zf_mod
    from unittest import mock
    from src.config import load_vendor_configs
    from src.eda_bridge.cli_bridge import EDA_CLI, ProjectInfo
    from src.model_adapter.adapters import OpenAIAdapter, register_all_adapters
    from src.model_adapter.base import model_registry
    from src.pads_netlist import count_pads_signals, latest_pads_name
    from src.revision_engine import RevisionEngine, RevisionPlan
    from src.self_healer import SelfHealer, ErrorType
    from src.wish_engine import (
        WishEngine,
        WishResult,
        _merge_wiring_results,
        parse_wish,
        validate_functional_connectivity,
    )
    from scripts.audit_all_deliverables import audit_root
    from scripts.package_competition import verify_deliverable_zips

    # 1) STM32 2颗10k + 2个按键：R4/R5 必须接入 NRST 上拉 / BOOT0 下拉，零悬空阻容
    w_stm = parse_wish(
        "做一块基于 STM32F103C8T6 的物联网调试板，Type-C 供电并带 CH340C USB转串口自动下载，"
        "带 12MHz 晶振和 0.96寸 OLED I2C 显示屏，配 2颗红色 LED、1颗绿色 LED、"
        "3颗 1k 限流电阻、2颗 10k 上拉电阻和 2个轻触按键。",
        "stm32_strapping_test",
    )
    fc_stm = validate_functional_connectivity(wish=w_stm)
    assert fc_stm["ok"] is True, fc_stm
    assert not any(c["name"] == "passive_components_connected" for c in fc_stm["checks"]), fc_stm
    net_map_stm = {n["name"]: n["connections"] for n in w_stm.nets}
    r10k_refs = {
        c["ref"] for c in w_stm.components
        if c.get("c_number") == "C25804" and not c.get("auto_added")
    }
    assert len(r10k_refs) == 2, w_stm.components
    nrst_refs = {cn["ref"] for cn in net_map_stm.get("KEY_NRST", [])}
    boot_refs = {cn["ref"] for cn in net_map_stm.get("KEY_BOOT0", [])}
    assert r10k_refs & nrst_refs, f"NRST 缺 10k 上拉: {net_map_stm.get('KEY_NRST')}"
    assert r10k_refs & boot_refs, f"BOOT0 缺 10k 下拉: {net_map_stm.get('KEY_BOOT0')}"
    assert any(cn["ref"] in (r10k_refs & nrst_refs) for cn in net_map_stm.get("3V3", [])), net_map_stm.get("3V3")
    assert any(cn["ref"] in (r10k_refs & boot_refs) for cn in net_map_stm.get("GND", [])), net_map_stm.get("GND")

    # 2) _merge_wiring_results 去重与累计计数
    merged_w = _merge_wiring_results(
        {"wiredCount": 10, "ncCount": 4, "wiredNets": [{"name": "GND", "pins": [{"ref": "U1", "pinNumber": "1"}]}]},
        {"wiredCount": 4, "ncCount": 1, "wiredNets": [{"name": "GND", "pins": [{"ref": "U1", "pinNumber": "1"}, {"ref": "D2", "pinNumber": "K"}]}]},
    )
    assert merged_w["wiredCount"] == 14 and merged_w["ncCount"] == 5 and merged_w["lastDeltaWiredCount"] == 4, merged_w
    assert len(merged_w["wiredNets"][0]["pins"]) == 2, merged_w

    # 3) _inspect_export_dfm 支持最新 *_pads.net 与 PADS 格式 netlist.txt
    assert latest_pads_name(["netlist_pads.net", "netlist_rev2_pads.net", "netlist_rev1_pads.net"]) == "netlist_rev2_pads.net"
    assert count_pads_signals("*NET*\n*SIGNAL* VCC\nU1.1 R1.1\n*SIGNAL* GND\nU1.2 R1.2\n*END*\n") == 2
    with tempfile.TemporaryDirectory() as td:
        eng = WishEngine(work_dir=td, log_dir=os.path.join(td, "logs"))
        deliv = os.path.join(td, "deliv")
        os.makedirs(deliv, exist_ok=True)
        Path(os.path.join(deliv, "BOM.csv")).write_text("ref,name\nU1,NE555\n", encoding="utf-8")
        Path(os.path.join(deliv, "PnP.csv")).write_text("ref,x,y\nU1,10,10\n", encoding="utf-8")
        Path(os.path.join(deliv, "netlist.txt")).write_text(
            json.dumps({
                "components": {
                    "g1": {"props": {"Designator": "U1", "Manufacturer Part": "NE555"}, "pinInfoMap": {"1": {"name": "GND", "net": ""}, "8": {"name": "VCC", "net": ""}}},
                    "g2": {"props": {"Designator": "R1", "Manufacturer Part": "0603WAF1001T5E"}, "pinInfoMap": {"1": {"name": "1", "net": ""}, "2": {"name": "2", "net": ""}}},
                }
            }),
            encoding="utf-8",
        )
        # 故意放一份 rev1 (缺连接) 与一份 rev2 (完整连接)，必须选中 rev2
        Path(os.path.join(deliv, "netlist_rev1_pads.net")).write_text(
            "*NET*\n*SIGNAL* GND\nU1.1\n*END*\n", encoding="utf-8"
        )
        Path(os.path.join(deliv, "netlist_rev2_pads.net")).write_text(
            "*NET*\n*SIGNAL* VCC\nU1.8 R1.1\n*SIGNAL* GND\nU1.1 R1.2\n*SIGNAL* OUT\nU1.3 R1.2\n*END*\n",
            encoding="utf-8",
        )
        with zf_mod.ZipFile(os.path.join(deliv, "gerber.zip"), "w") as gz:
            gz.writestr("Top.GTL", "G04 test*")
        w_dfm = Wish(
            raw="NE555",
            components=[{"ref": "U1", "name": "NE555", "role": "ic"}, {"ref": "R1", "name": "0603WAF1001T5E", "role": "passive"}],
        )
        dfm_pads = eng._inspect_export_dfm(deliv, w_dfm, WishResult(success=True, wiring={"wiredCount": 5}, pcb={"routed": True}))
        assert dfm_pads["pads_netlist_present"] is True and dfm_pads["netlist_nets"] == 3 and dfm_pads["netlist_connected_pins"] == 6, dfm_pads
        assert dfm_pads["functional_connectivity_ok"] is True and dfm_pads["all_exports_ready"] is True, dfm_pads

    # 4) WishEngine.revise() 4层板必须使用 route_optimization=2，wire 失败必须拦截，引脚修正必须回写已有网
    with tempfile.TemporaryDirectory() as td:
        eng = WishEngine(work_dir=td, log_dir=os.path.join(td, "logs"))
        w4 = parse_wish("做一块 555 呼吸灯板，50x30mm，4层板", "four_layer_rev")
        state_file = os.path.join(td, "wish_state.json")
        Path(state_file).write_text(json.dumps({
            "project_name": "four_layer_rev",
            "project_path": "fake.eprj3",
            "mode": "HALF_OFFLINE",
            "wish": {
                "raw": w4.raw, "project_name": w4.project_name,
                "components": w4.components, "nets": w4.nets,
                "board_size": "50x30mm", "layers": 4, "copper_weight": "1oz",
            },
            "placed": [{"ref": "U1", "primitiveId": "p1"}],
            "wiring": {"wiredCount": 20, "ncCount": 2, "wiredNets": [{"name": "GND", "pins": [{"ref": "U1", "pinNumber": "1"}]}]},
            "pcb": {"boardSize": "50x30mm"},
            "locked_constraints": [],
            "revision_history": [],
        }, ensure_ascii=False), encoding="utf-8")

        captured = {}
        eng.cli.doctor = lambda: {"ok": True, "connected": True}
        eng.cli.open_project = lambda _p: True
        eng.cli.close_session = lambda: True
        eng.cli.place_by_name = lambda plan, clear_existing=False: {
            "ok": True,
            "value": {"placed": [{"ref": it["ref"], "primitiveId": f"pid_{it['ref']}"} for it in plan], "skipped": []},
        }
        eng.cli.inspect_placed_pins = lambda refs=None: {
            "ok": True,
            "value": {"pinsByRef": {r: {"ref": r, "pins": [{"pinNumber": "1", "pinName": "A"}, {"pinNumber": "2", "pinName": "K"}]} for r in (refs or [])}},
        }
        def _fake_wire(nets, placed, **kw):
            captured["wire_nets"] = nets
            return {"ok": False, "error": "simulated wire failure", "value": {"wiredCount": 0, "ncCount": 0, "wiredNets": []}}
        eng.cli.wire_schematic = _fake_wire
        def _fake_build_pcb(**kw):
            captured["route_opt"] = kw.get("route_optimization")
            return {"ok": True, "value": {"boardSize": "50x30mm", "routed": True, "pouredCount": 2}}
        eng.cli.build_pcb = _fake_build_pcb
        eng.cli.check_drc = lambda **kw: {"ok": True, "pcbPass": True, "schPass": True, "pcbTotalCount": 0}
        eng.cli.export_all = lambda _d: {"ok": True, "value": {"exports": []}}

        rev_res = eng.revise("增加 1 颗红色 LED", state_path=state_file)
        assert captured.get("route_opt") == 2, captured
        assert rev_res.success is False and any("连线失败" in e for e in rev_res.errors), rev_res

        # RevisionEngine 4层板同步 PCB 也必须使用 route_optimization=2
        orch = WishForgeOrchestrator(work_dir=td, log_dir=os.path.join(td, "logs2"))
        orch.context.layers = 4
        orch.context.components = list(w4.components)
        orch.context.nets = list(w4.nets)
        orch.eda_cli._project = ProjectInfo(project_path="fake.eprj3", project_name="p4", project_uuid="u1", run_mode="HALF_OFFLINE")
        orch.eda_cli._docs = {"pcbUuid": "pcb1", "placement": {"placed": []}}
        orch.eda_cli.place_by_name = lambda plan, clear_existing=False: {
            "ok": True,
            "value": {"placed": [{"ref": it["ref"], "primitiveId": f"pid_{it['ref']}"} for it in plan], "skipped": []},
        }
        orch.eda_cli.wire_schematic = lambda **kw: {"ok": True, "value": {"wiredCount": 4, "ncCount": 0, "wiredNets": []}}
        rev_opts = []
        orch.eda_cli.build_pcb = lambda **kw: (rev_opts.append(kw.get("route_optimization")) or {"ok": True, "value": {"routed": True}})
        re_eng = RevisionEngine(orch)
        re_eng._execute_incremental(RevisionPlan("rev_001", "增加 1 颗红色 LED", [], [], [], []))
        assert rev_opts == [2], rev_opts

        # EDA_CLI.apply_revision 在 wire_schematic 失败时必须返回 ok=False
        orch.eda_cli.wire_schematic = lambda **kw: {"ok": False, "error": "wire boom", "value": {}}
        bad_apply = orch.eda_cli.apply_revision(
            components=[{"ref": "D9", "name": "KT-0603R", "c_number": "C2286", "role": "led"}],
            nets=[{"name": "GND", "type": "ground", "connections": [{"ref": "D9", "pin": "K"}]}],
        )
        assert bad_apply["ok"] is False and "连线失败" in bad_apply.get("error", ""), bad_apply

    # 5) SelfHealer 闭环回落：未解错误拉升 -> 全部解决后回落至 1.0 / standard
    with tempfile.TemporaryDirectory() as td:
        h = SelfHealer(log_dir=td)
        e1 = h.log_error("pcb", ErrorType.DRC_FAIL.value, "drc")
        e2 = h.log_error("pcb", ErrorType.CLI_TIMEOUT.value, "timeout")
        e3 = h.log_error("pcb", ErrorType.DRC_FAIL.value, "drc2")
        h.upgrade_strategy(h.analyze())
        assert h.get_pcb_overrides()["board_expand_scale"] > 1.0
        assert h.get_cli_timeout_scale() > 1.0
        assert h.get_prompt_tier("pcb") == "enhanced"
        h.resolve_error(e1, "fixed")
        h.resolve_error(e2, "fixed")
        h.resolve_error(e3, "fixed")
        h.upgrade_strategy(h.analyze())
        assert h.get_pcb_overrides()["board_expand_scale"] == 1.0, h.get_pcb_overrides()
        assert h.get_cli_timeout_scale() == 1.0, h.get_cli_timeout_scale()
        assert h.get_prompt_tier("pcb") == "standard", h.get_prompt_tier("pcb")

    # 6) load_vendor_configs + adapters 透传自定义 base_url / model / temperature / max_tokens
    with tempfile.TemporaryDirectory() as td:
        kf = os.path.join(td, "keys.json")
        Path(kf).write_text(json.dumps({
            "OpenAI": {"api_key": "sk-custom", "base_url": "https://proxy.example.com/v1", "model": "gpt-custom"},
        }), encoding="utf-8")
        cfgs = load_vendor_configs(kf)
        assert cfgs["OpenAI"]["base_url"] == "https://proxy.example.com/v1" and cfgs["OpenAI"]["model"] == "gpt-custom", cfgs
        register_all_adapters(cfgs)
        oai = model_registry.get("OpenAI")
        assert isinstance(oai, OpenAIAdapter) and oai.get_config().model_name == "gpt-custom"
        seen_req = {}
        class _FakeResp2:
            def read(self):
                return json.dumps({"choices": [{"message": {"content": "ok"}}], "usage": {"total_tokens": 7}}).encode("utf-8")
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def _fake_urlopen(req, timeout=None):
            seen_req["url"] = req.full_url
            seen_req["timeout"] = timeout
            seen_req["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp2()
        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            r = oai.generate("hi", "sys", timeout=19, temperature=0.2, max_tokens=256)
        assert r.success is True and r.tokens_used == 7, r
        assert seen_req["url"] == "https://proxy.example.com/v1/chat/completions", seen_req
        assert seen_req["timeout"] == 19 and seen_req["body"]["temperature"] == 0.2 and seen_req["body"]["max_tokens"] == 256, seen_req
        # 恢复无 Key 状态以免污染同进程其他测试
        register_all_adapters({})

    # 7) 审计脚本覆盖全部 4 个交付 ZIP 且全绿；打包脚本强校验通过
    root_dir = Path(__file__).resolve().parent.parent
    shipped_rows = [r for r in audit_root(root_dir) if r.get("group") == "shipped"]
    assert len(shipped_rows) == 4 and all(r["func_ok"] and r["drc_ok"] for r in shipped_rows), shipped_rows
    pkg_rep = verify_deliverable_zips(root_dir)
    assert len(pkg_rep) == 4 and all(item["drc_ok"] for item in pkg_rep), pkg_rep


def test_jlcpcb_dfm_and_ci_sanity():
    import zipfile as zf_mod
    from src.dfm_check import inspect_jlcpcb_dfm

    with tempfile.TemporaryDirectory() as td:
        # 1) 完整 4 层 TSV 交付包必须 pcba_ready=True（机械孔 MH1 允许仅出现在 PnP）
        Path(os.path.join(td, "BOM.csv")).write_text(
            "No.\tQuantity\tComment\tDesignator\tFootprint\tValue\tSupplier Part\n"
            "1\t2\t100nF\tC1,C2\tC0603\t100nF\tC14663\n"
            "2\t1\tNE555\tU1\tSOP-8\tNE555\tC504549\n",
            encoding="utf-8",
        )
        Path(os.path.join(td, "PnP.csv")).write_text(
            'Designator\tFootprint\tMid X\tMid Y\tLayer\tRotation\n'
            '"C1"\t"C0603"\t"10mm"\t"10mm"\t"T"\t"0"\n'
            '"C2"\t"C0603"\t"12mm"\t"10mm"\t"T"\t"0"\n'
            '"U1"\t"SOP-8"\t"20mm"\t"15mm"\t"T"\t"0"\n'
            '"MH1"\t"HOLE"\t"3mm"\t"3mm"\t"T"\t"0"\n',
            encoding="utf-8",
        )
        gbr_layers = [
            "Gerber_TopLayer.GTL", "Gerber_BottomLayer.GBL",
            "Gerber_TopSolderMaskLayer.GTS", "Gerber_BottomSolderMaskLayer.GBS",
            "Gerber_TopPasteMaskLayer.GTP",
            "Gerber_TopSilkscreenLayer.GTO", "Gerber_BottomSilkscreenLayer.GBO",
            "Gerber_BoardOutlineLayer.GKO", "Drill_PTH_Through.DRL",
            "Gerber_InnerLayer1.G1", "Gerber_InnerLayer2.G2",
        ]
        with zf_mod.ZipFile(os.path.join(td, "gerber.zip"), "w") as gz:
            for fn in gbr_layers:
                gz.writestr(fn, "G04 ok*")
        ok_dfm = inspect_jlcpcb_dfm(td, layers=4, board_size="96.5x49.5mm")
        assert ok_dfm["pcba_ready"] is True and ok_dfm["has_paste_layer"] is True and ok_dfm["assembly_tier"] == "Economic (single-sided)" and not ok_dfm["warnings"], ok_dfm

        # 2) 反例：PnP 多出 BOM 缺失的 R99 + BOM 缺 C 号 + 4 层缺内电层 -> 必须拦截
        Path(os.path.join(td, "BOM.csv")).write_text(
            "Comment,Designator,Footprint,LCSC Part #\n"
            "NE555,U1,SOP-8,\n",
            encoding="utf-8",
        )
        Path(os.path.join(td, "PnP.csv")).write_text(
            "Designator,Mid X,Mid Y\nU1,10,10\nR99,12,12\n",
            encoding="utf-8",
        )
        with zf_mod.ZipFile(os.path.join(td, "gerber.zip"), "w") as gz:
            gz.writestr("Gerber_TopLayer.GTL", "G04 only top*")
        bad_dfm = inspect_jlcpcb_dfm(td, layers=4, board_size="600x450mm")
        assert bad_dfm["pcba_ready"] is False, bad_dfm
        assert "R99" in bad_dfm["pnp_only_refs"], bad_dfm
        assert "U1" in bad_dfm["missing_lcsc_refs"], bad_dfm
        assert bad_dfm["board_size_ok"] is False, bad_dfm
        assert any("inner_copper" in x for x in bad_dfm["gerber_missing_layers"]), bad_dfm

    # 3) CI workflow 安全基线校验（least-privilege, no pull_request_target, persist-credentials: false）
    ci_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"
    ci_txt = ci_path.read_text(encoding="utf-8")
    assert "permissions:\n  contents: read" in ci_txt
    assert "persist-credentials: false" in ci_txt
    assert "pull_request_target" not in ci_txt and "workflow_run" not in ci_txt


def test_physical_electrical_audit_and_drv8301_isolation():
    from src.electrical_physics import audit_physical_netlist
    from src.orchestrator import WishForgeOrchestrator
    from src.revision_engine import RevisionEngine, RevisionPlan
    from src.wish_engine import parse_wish

    # 1) DRV8301 24V 物理电压域隔离：GVDD/AVDD/DVDD 只接本地退耦电容到 GND，VDD-SPI 接 3V3，绝不进 24V
    fw = parse_wish("从零设计一块用于840型永磁同步电机的24V有感FOC驱动板", "foc_phys_test")
    net_map = {n["name"]: n["connections"] for n in fw.nets}
    hv_u1_pins = {cn["pin"].upper() for cn in net_map.get("24V", []) if cn["ref"].upper().startswith("U1")}
    assert "PVDD" in hv_u1_pins, hv_u1_pins
    assert not (hv_u1_pins & {"GVDD", "AVDD", "DVDD", "VDD-SPI"}), hv_u1_pins
    v33_pins = {(cn["ref"], cn["pin"].upper()) for cn in net_map.get("3V3", [])}
    assert any(p == "VDD-SPI" for _r, p in v33_pins), v33_pins
    assert {"DRV_GVDD", "DRV_AVDD", "DRV_DVDD"}.issubset(net_map.keys()), net_map.keys()

    # wire_schematic.js 绝不得把 GVDD/AVDD/VDD-SPI 并入 PVDD
    ws_js = (Path(__file__).resolve().parent.parent / "src/eda_bridge/js/wire_schematic.js").read_text(encoding="utf-8")
    assert "if (target === 'PVDD' && /^PVDD\\d*$/i.test(raw))" in ws_js

    # 2) 反例：真实导出的网表存在冒烟/反接/短路/孤岛错误 -> 必须全部判红
    bad_nl = {
        "components": {
            "u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "DRV8301DCAR"},
                "pinInfoMap": {
                    "13": {"number": "13", "name": "GVDD"},
                    "27": {"number": "27", "name": "AVDD"},
                    "29": {"number": "29", "name": "PVDD1"},
                    "49": {"number": "49", "name": "VDD-SPI"},
                },
            },
            "u2": {
                "props": {"Designator": "U2", "Manufacturer Part": "AMS1117-3.3"},
                "pinInfoMap": {
                    "1": {"number": "1", "name": "GND"},
                    "2": {"number": "2", "name": "VOUT"},
                    "3": {"number": "3", "name": "VIN"},
                },
            },
            "d1": {
                "props": {"Designator": "D1", "Manufacturer Part": "KT-0603R", "LCSC Part Name": "发光二极管"},
                "pinInfoMap": {"1": {"number": "1", "name": "A"}, "2": {"number": "2", "name": "K"}},
            },
            "sw1": {
                "props": {"Designator": "SW1", "Manufacturer Part": "KEY"},
                "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}},
            },
            "j1": {
                "props": {"Designator": "J1", "Manufacturer Part": "TYPE-C-31-M-12"},
                "pinInfoMap": {"A5": {"number": "A5", "name": "CC1"}, "B5": {"number": "B5", "name": "CC2"}, "A4B9": {"number": "A4B9", "name": "VBUS"}},
            },
            "r1": {
                "props": {"Designator": "R1", "Manufacturer Part": "0603WAF1001T5E"},
                "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}},
            },
        }
    }
    bad_pads = {
        "U1": [("13", "24V"), ("27", "24V"), ("29", "24V"), ("49", "24V")],
        "U2": [("1", "GND"), ("2", "5V"), ("3", "5V")],
        "D1": [("1", "GND"), ("2", "5V")],
        "SW1": [("1", "3V3"), ("2", "GND")],
        "J1": [("A4B9", "VBUS"), ("A5", "CC1")],
        "R1": [("1", "5V"), ("2", "5V")],
    }
    bad_rep = audit_physical_netlist(bad_nl, bad_pads)
    assert bad_rep["ok"] is False
    eb = " ".join(bad_rep["errors"])
    for key in (
        "no_hv_on_lv_or_reg_out_pins",
        "no_two_pin_self_short",
        "no_single_pin_exported_net",
        "led_polarity_and_limiting",
        "regulator_pin_integrity",
        "typec_cc_real_pulldown",
        "no_button_power_short",
    ):
        assert key in eb, f"物理审计漏报 {key}: {eb}"

    # 3) 正例：经 F1 保险丝 VBUS -> 5V -> U2(AMS1117) -> 3V3 + CC 双 5.1kΩ 下拉 + 正常限流 LED -> 全绿
    good_nl = {
        "components": {
            "j1": {
                "props": {"Designator": "J1", "Manufacturer Part": "TYPE-C-31-M-12"},
                "pinInfoMap": {
                    "A4B9": {"number": "A4B9", "name": "VBUS"},
                    "A5": {"number": "A5", "name": "CC1"},
                    "B5": {"number": "B5", "name": "CC2"},
                    "A1B12": {"number": "A1B12", "name": "GND"},
                },
            },
            "f1": {"props": {"Designator": "F1", "Manufacturer Part": "SMD1206"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
            "r1": {"props": {"Designator": "R1", "Manufacturer Part": "0603WAF5101T5E", "Supplier Part": "C23186"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
            "r2": {"props": {"Designator": "R2", "Manufacturer Part": "0603WAF5101T5E", "Supplier Part": "C23186"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
            "u1": {"props": {"Designator": "U1", "Manufacturer Part": "ME6211C33M5G-N"}, "pinInfoMap": {"1": {"number": "1", "name": "VIN"}, "2": {"number": "2", "name": "VSS"}, "5": {"number": "5", "name": "VOUT"}}},
            "r3": {"props": {"Designator": "R3", "Manufacturer Part": "0603WAF1001T5E"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
            "d1": {"props": {"Designator": "D1", "Manufacturer Part": "KT-0603R", "LCSC Part Name": "发光二极管"}, "pinInfoMap": {"1": {"number": "1", "name": "A"}, "2": {"number": "2", "name": "K"}}},
        }
    }
    good_pads = {
        "J1": [("A4B9", "VBUS"), ("A5", "CC1"), ("B5", "CC2"), ("A1B12", "GND")],
        "F1": [("1", "VBUS"), ("2", "5V")],
        "R1": [("1", "CC1"), ("2", "GND")],
        "R2": [("1", "CC2"), ("2", "GND")],
        "U1": [("1", "5V"), ("2", "GND"), ("5", "3V3")],
        "R3": [("1", "3V3"), ("2", "LED_A")],
        "D1": [("1", "LED_A"), ("2", "GND")],
    }
    good_rep = audit_physical_netlist(good_nl, good_pads)
    assert good_rep["ok"] is True, good_rep

    # 4) RevisionEngine 改版防孤岛：USB-C 加到仅含 3V3 的板子自动补 LDO；过充保护自动接现有电源轨并补电池座
    with tempfile.TemporaryDirectory() as td:
        orch = WishForgeOrchestrator(work_dir=td, log_dir=os.path.join(td, "logs"))
        orch.context.components = [{"ref": "U1", "name": "ESP32-P4", "role": "ic"}]
        orch.context.nets = [{"name": "3V3", "type": "power", "connections": [{"ref": "U1", "pin": "VDDPST"}]}]
        re_eng = RevisionEngine(orch)
        uc, un = re_eng._extract_components_and_nets(RevisionPlan("r1", "增加USB-C PD充电支持", [], [], [], []))
        assert any("AMS1117-3.3" in c["name"] for c in uc), uc
        assert any(n["name"] == "3V3" for n in un), un

        orch.context.components = [{"ref": "U1", "name": "NE555", "role": "ic"}]
        orch.context.nets = [{"name": "VCC", "type": "power", "connections": [{"ref": "U1", "pin": "VCC"}]}]
        tc, tn = re_eng._extract_components_and_nets(RevisionPlan("r2", "增加过充保护电路", [], [], [], []))
        assert any("18650" in c["name"] for c in tc), tc
        assert any(n["name"] == "VCC" for n in tn) and any(n["name"] == "VBAT" for n in tn), tn

    # 5) 物理硬件合成修复验证：0.75A 保险丝、24V 输入端子 KF301-5.0-2P、VBAT->3V3、BOOT0 按键接 3V3+10k下拉、LSM6DS3 SDx/SCx->GND
    badge = parse_wish(
        "做一块「提示符徽章」：32×8 红色 LED 点阵（0402，256 颗），"
        "两颗 HT16K33A 各管半屏，各走一路 I²C 上拉接 5V；"
        "主控 CH32V203C8T6 + 12MHz 晶振；USB-C 供电兼通信，"
        "0.75A 自恢复保险丝，ME6211 出 3V3；"
        "LSM6DS3TR-C 六轴 IMU 走 SPI；RESET/BOOT/MODE 三个按键；1×4 SWD 排针；"
        "四层板 96.5×49.5mm：L1信号 / In1 GND / In2 5V / L4信号；",
        "badge_phys_v2",
    )
    assert any(c.get("c_number") == "C545217" for c in badge.components), badge.components
    bnm = {n["name"]: n["connections"] for n in badge.nets}
    assert any(cn["pin"] == "VBAT" for cn in bnm["3V3"]), bnm["3V3"]
    assert any(cn["pin"] == "SDx" for cn in bnm["GND"]) and any(cn["pin"] == "SCx" for cn in bnm["GND"]), bnm["GND"]
    sw2_ref = next(c["ref"] for c in badge.components if c["role"] == "switch" and any(cn["ref"] == c["ref"] for cn in bnm["KEY_BOOT0"]))
    assert any(cn["ref"] == sw2_ref and cn["pin"] == "4" for cn in bnm["3V3"]), bnm["3V3"]
    assert any(cn["ref"].startswith("R") for cn in bnm["KEY_BOOT0"]), bnm["KEY_BOOT0"]
    # 验证全部4脚轻触开关采用对角脚 1 与 4（避开 C9900024939 内部 1-2 / 3-4 短接）
    for sw_c in badge.components:
        if sw_c["role"] == "switch":
            sw_pins = {cn["pin"] for n in badge.nets for cn in n["connections"] if cn["ref"] == sw_c["ref"]}
            assert sw_pins == {"1", "4"}, f"{sw_c['ref']} 未接对角脚 1-4: {sw_pins}"

    # 5b) live_pins 自动纠偏：4脚开关 1-2 -> 1-4，2脚开关 1-4 -> 1-2
    from src.wish_engine import refine_nets_with_live_pins
    w_sw = parse_wish("按键 SW1 与 LED", "sw_repair")
    w_sw.components = [{"ref": "SW1", "name": "按键", "role": "switch"}, {"ref": "SW2", "name": "SW-2P", "role": "switch"}]
    w_sw.nets = [
        {"name": "KEY_NRST", "type": "signal", "connections": [{"ref": "SW1", "pin": "1"}, {"ref": "SW2", "pin": "1"}]},
        {"name": "GND", "type": "ground", "connections": [{"ref": "SW1", "pin": "2"}, {"ref": "SW2", "pin": "4"}]},
    ]
    sw_repairs = refine_nets_with_live_pins(
        w_sw,
        {
            "SW1": {"ref": "SW1", "pins": [{"number": str(i), "name": str(i)} for i in (1, 2, 3, 4)]},
            "SW2": {"ref": "SW2", "pins": [{"number": "1", "name": "1"}, {"number": "2", "name": "2"}]},
        },
    )
    assert any("SW1.pin 2->4" in r for r in sw_repairs), sw_repairs
    assert any("SW2.pin 4->2" in r for r in sw_repairs), sw_repairs
    gnd_sw = {cn["ref"]: cn["pin"] for n in w_sw.nets if n["name"] == "GND" for cn in n["connections"]}
    assert gnd_sw == {"SW1": "4", "SW2": "2"}, gnd_sw

    assert any(c.get("c_number") == "C474881" and c["role"] == "connector" for c in fw.components), fw.components
    assert any(cn["ref"].startswith("J") for cn in net_map["24V"]), net_map["24V"]

    # 6) v2 物理审计反例：LED 过流(>20mA)、ME6211 12V 超耐压、UART TX-TX 未交叉、Type-C 单面 DP、续流管反接、NE555 RESET 接地
    v2_bad_nl = {
        "components": {
            "u1": {"props": {"Designator": "U1", "Manufacturer Part": "ME6211C33M5G-N"}, "pinInfoMap": {"1": {"number": "1", "name": "VIN"}, "2": {"number": "2", "name": "VSS"}, "5": {"number": "5", "name": "VOUT"}}},
            "u2": {"props": {"Designator": "U2", "Manufacturer Part": "STM32F103C8T6"}, "pinInfoMap": {"30": {"number": "30", "name": "PA9/TX"}, "31": {"number": "31", "name": "PA10/RX"}, "44": {"number": "44", "name": "BOOT0"}}},
            "u3": {"props": {"Designator": "U3", "Manufacturer Part": "CH340C"}, "pinInfoMap": {"2": {"number": "2", "name": "TXD"}, "3": {"number": "3", "name": "RXD"}}},
            "u4": {"props": {"Designator": "U4", "Manufacturer Part": "NE555"}, "pinInfoMap": {"2": {"number": "2", "name": "TRIG"}, "4": {"number": "4", "name": "RESET"}, "6": {"number": "6", "name": "THRES"}}},
            "d1": {"props": {"Designator": "D1", "Manufacturer Part": "KT-0603R", "LCSC Part Name": "发光二极管"}, "pinInfoMap": {"1": {"number": "1", "name": "A"}, "2": {"number": "2", "name": "K"}}},
            "r1": {"props": {"Designator": "R1", "Manufacturer Part": "0603WAF1000T5E"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
            "d2": {"props": {"Designator": "D2", "Manufacturer Part": "1N4148W"}, "pinInfoMap": {"1": {"number": "1", "name": "K"}, "2": {"number": "2", "name": "A"}}},
            "j1": {"props": {"Designator": "J1", "Manufacturer Part": "TYPE-C-31-M-12"}, "pinInfoMap": {"A6": {"number": "A6", "name": "DP1"}, "B6": {"number": "B6", "name": "DP2"}, "A7": {"number": "A7", "name": "DN1"}, "B7": {"number": "B7", "name": "DN2"}}},
            "f1": {"props": {"Designator": "F1", "Manufacturer Part": "SMD1206-400-12V"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
            "sw1": {"props": {"Designator": "SW1", "Supplier Part": "C9900024939"}, "pinInfoMap": {str(i): {"number": str(i), "name": str(i)} for i in (1, 2, 3, 4)}},
            "k1": {"props": {"Designator": "K1", "Manufacturer Part": "HT46F-DC12V-SHAG"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
            "bz1": {"props": {"Designator": "BZ1", "Manufacturer Part": "有源蜂鸣器直径9*5.5mm3V"}, "pinInfoMap": {"1": {"number": "1", "name": "+"}, "2": {"number": "2", "name": "-"}}},
        }
    }
    v2_bad_pads = {
        "U1": [("1", "12V"), ("2", "GND"), ("5", "3V3")],
        "U2": [("30", "UART_TX"), ("44", "KEY_BOOT0")],
        "U3": [("2", "UART_TX")],
        "U4": [("2", "TR"), ("4", "GND"), ("6", "TH")],
        "D1": [("1", "LED_A"), ("2", "GND")],
        "R1": [("1", "5V"), ("2", "LED_A")],
        "D2": [("1", "DRV_DRAIN"), ("2", "12V")],
        "J1": [("A6", "USB_DP"), ("A7", "USB_DM")],
        "F1": [("1", "VBUS"), ("2", "5V")],
        "SW1": [("1", "KEY_NRST"), ("2", "GND")],
        "K1": [("1", "24V"), ("2", "DRV_DRAIN_2")],
        "BZ1": [("1", "5V"), ("2", "DRV_DRAIN_1")],
    }
    v2_rep = audit_physical_netlist(v2_bad_nl, v2_bad_pads, wish_raw="配 0.75A 自恢复保险丝")
    v2_err_blob = " ".join(v2_rep["errors"])
    v2_warn_blob = " ".join(v2_rep["warnings"])
    for expected_err in (
        "led_current_safe",
        "regulator_vin_abs_max",
        "uart_tx_rx_crossover",
        "typec_reversible_pairs",
        "flyback_diode_polarity",
        "ne555_topology_valid",
        "boot0_strapping_valid",
        "tact_switch_no_internal_short",
        "coil_buzzer_voltage_safe",
    ):
        assert expected_err in v2_err_blob, f"v2 物理审计漏报 {expected_err}: {v2_err_blob}"
    assert "fuse_rating_matches_wish" in v2_warn_blob, v2_warn_blob

    # 6b) 24V 工业控制板自动升级 24V 继电器 C182929(线圈1-6)、3V 蜂鸣器接 3V3、STM32 CAN PB9=TX/PB8=RX
    pw_w = parse_wish(
        "24V 直流供电，LM2596S-5.0 出 5V 再转 3.3V 给 STM32F103C8T6；TJA1050 ×1，继电器 ×1，蜂鸣器 ×1，TYPE-C ×1",
        "pw_v_match",
    )
    pnm = {n["name"]: n["connections"] for n in pw_w.nets}
    k_comp = next(c for c in pw_w.components if c["ref"].startswith("K"))
    bz_comp = next(c for c in pw_w.components if c["ref"].startswith("BZ"))
    assert k_comp["c_number"] == "C182929", k_comp
    assert any(cn["ref"] == k_comp["ref"] and cn["pin"] == "6" for n in pw_w.nets if n["name"].startswith("DRV_DRAIN_") for cn in n["connections"]), pw_w.nets
    assert any(cn["ref"] == bz_comp["ref"] and cn["pin"] == "1" for cn in pnm["3V3"]), pnm["3V3"]
    assert any(cn["pin"] == "PB9" for cn in pnm["CAN_TX"]), pnm["CAN_TX"]
    assert any(cn["pin"] == "PB8" for cn in pnm["CAN_RX"]), pnm["CAN_RX"]
    # 验证 stm32_can_pin_direction 拦截 PB8=CAN_TX / PB9=CAN_RX 接反
    can_bad_rep = audit_physical_netlist(
        {"components": {"u1": {"props": {"Designator": "U1", "Manufacturer Part": "STM32F103C8T6"}, "pinInfoMap": {"45": {"number": "45", "name": "PB8"}, "46": {"number": "46", "name": "PB9"}}}}},
        {"U1": [("45", "CAN_TX"), ("46", "CAN_RX")]},
    )
    assert any("stm32_can_pin_direction" in e for e in can_bad_rep["errors"]), can_bad_rep["errors"]
    # 6c) 24V 系统强制 50V MLCC (C54916841)、60V MOS (C5122015)、SS36 (C9900010124)、SWPA8040S470MT (C83466) 及 Type-C EH 接地
    assert any(c.get("c_number") == "C54916841" for c in pw_w.components), pw_w.components
    assert any(c.get("c_number") == "C5122015" for c in pw_w.components), pw_w.components
    assert any(c.get("c_number") == "C9900010124" for c in pw_w.components), pw_w.components
    assert any(c.get("c_number") == "C83466" for c in pw_w.components), pw_w.components
    assert any(cn["pin"] == "EH" for cn in pnm["GND"]), pnm["GND"]

    # 6d) v3 耐压/降额/热分析/晶振CL 反例：10V CL10A106KP8NNNC 挂 24V、30V AO3400A 控 24V 继电器
    v3_bad_rep = audit_physical_netlist(
        {
            "components": {
                "c1": {"props": {"Designator": "C1", "Manufacturer Part": "CL10A106KP8NNNC", "Supplier Part": "C19702"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
                "q1": {"props": {"Designator": "Q1", "Manufacturer Part": "AO3400A", "Supplier Part": "C700953"}, "pinInfoMap": {"1": {"number": "1", "name": "G"}, "2": {"number": "2", "name": "S"}, "3": {"number": "3", "name": "D"}}},
                "k1": {"props": {"Designator": "K1", "Manufacturer Part": "HF46F/24-HS1T"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "6": {"number": "6", "name": "6"}}},
                "c2": {"props": {"Designator": "C2", "Manufacturer Part": "CC0603JRNPO9BN220"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
                "c3": {"props": {"Designator": "C3", "Manufacturer Part": "CC0603JRNPO9BN220"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
                "y1": {"props": {"Designator": "Y1", "Manufacturer Part": "ABM10AIG-12MHz"}, "pinInfoMap": {"1": {"number": "1", "name": "OSC1"}, "3": {"number": "3", "name": "OSC2"}}},
            }
        },
        {
            "C1": [("1", "24V"), ("2", "GND")],
            "Q1": [("1", "GATE"), ("2", "GND"), ("3", "DRV_DRAIN")],
            "K1": [("1", "24V"), ("6", "DRV_DRAIN")],
            "C2": [("1", "HSE_IN"), ("2", "GND")],
            "C3": [("1", "HSE_OUT"), ("2", "GND")],
            "Y1": [("1", "HSE_IN"), ("3", "HSE_OUT")],
        },
    )
    assert any("capacitor_voltage_derating" in e for e in v3_bad_rep["errors"]), v3_bad_rep["errors"]
    assert any("mosfet_vds_derating" in w for w in v3_bad_rep["warnings"]), v3_bad_rep["warnings"]
    assert v3_bad_rep["metrics"].get("crystal_cl_pf") == 15.0, v3_bad_rep["metrics"]

    # 6e) v4 规则：CAN 120Ω 终端、CH340C V3 禁短 5V、LM2596 ON_OFF / ME6211 CE 使能逻辑、TJA1050 不误挂载 UART
    v4_bad_rep = audit_physical_netlist(
        {
            "components": {
                "u1": {"props": {"Designator": "U1", "Manufacturer Part": "TJA1050T"}, "pinInfoMap": {"6": {"number": "6", "name": "CANL"}, "7": {"number": "7", "name": "CANH"}}},
                "u2": {"props": {"Designator": "U2", "Manufacturer Part": "CH340C"}, "pinInfoMap": {"4": {"number": "4", "name": "V3"}, "16": {"number": "16", "name": "VCC"}}},
                "u3": {"props": {"Designator": "U3", "Manufacturer Part": "LM2596S-5.0"}, "pinInfoMap": {"5": {"number": "5", "name": "ON_OFF"}}},
                "u4": {"props": {"Designator": "U4", "Manufacturer Part": "ME6211C33M5G-N"}, "pinInfoMap": {"3": {"number": "3", "name": "CE"}}},
            }
        },
        {
            "U1": [("6", "CANL"), ("7", "CANH")],
            "U2": [("4", "5V"), ("16", "5V")],
            "U3": [("5", "24V")],
            "U4": [("3", "GND")],
        },
    )
    v4_eb = " ".join(v4_bad_rep["errors"])
    for key_v4 in ("can_termination_present", "ch340_v3_cap_check", "regulator_en_connected"):
        assert key_v4 in v4_eb, f"v4 物理审计漏报 {key_v4}: {v4_eb}"

    w_can = parse_wish("24V 供电，STM32F103C8T6 + TJA1050", "can_no_uart")
    can_rep = refine_nets_with_live_pins(
        w_can,
        {
            "U3": {
                "ref": "U3",
                "pins": [{"number": "1", "name": "TXD"}, {"number": "4", "name": "RXD"}, {"number": "6", "name": "CANL"}, {"number": "7", "name": "CANH"}],
            }
        },
    )
    assert not any("UART" in r for r in can_rep), f"TJA1050 不应被误挂载 UART: {can_rep}"
    # 6f) DRV8301DCAR (C98969) 官方脚名 NSCS / EN-GATE 对齐与审计拦截
    foc_check = parse_wish("DRV8301 24V无刷电机FOC驱动板 + STM32F103C8T6 + CAN，80x60mm，4层板", "foc_pin_check")
    foc_c = next(c for c in foc_check.components if "DRV8301" in c["name"].upper())
    assert foc_c["c_number"] == "C98969", foc_c
    fnm = {n["name"]: n["connections"] for n in foc_check.nets}
    assert any(cn["pin"] == "NSCS" for cn in fnm["FOC_SCS"]), fnm["FOC_SCS"]
    assert any(cn["pin"] == "EN-GATE" for cn in fnm["FOC_EN_1"]), fnm["FOC_EN_1"]
    drv_bad_rep = audit_physical_netlist(
        {"components": {"u1": {"props": {"Designator": "U1", "Manufacturer Part": "DRV8301DCAR"}, "pinInfoMap": {"8": {"number": "8", "name": "NSCS"}, "16": {"number": "16", "name": "EN-GATE"}, "29": {"number": "29", "name": "PVDD1"}}}}},
        {"U1": [("29", "24V")]},
    )
    assert any("drv8301_spi_en_connected" in e for e in drv_bad_rep["errors"]), drv_bad_rep["errors"]
    # 6g) v7 规则：DRV8301 VDD-SPI 独立 100nF 去耦、STM32 NRST POR 电容、buck_fb_valid、tp4056_temp_and_charge_safe、ne555_cont_bypass_cap、stm32_nrst_por_cap
    assert any("VDD-SPI" in c.get("keyword", "") or "VDD-SPI" in c.get("name", "") for c in foc_check.components if c["ref"].startswith("C")), foc_check.components
    w_nrst_v7 = parse_wish("STM32F103C8T6 + 1个按键 + 1颗红色LED", "nrst_por_v7")
    nrst_refs_v7 = {cn["ref"] for n in w_nrst_v7.nets if n["name"] == "KEY_NRST" for cn in n["connections"]}
    gnd_refs_v7 = {cn["ref"] for n in w_nrst_v7.nets if n["name"] == "GND" for cn in n["connections"]}
    assert any(r.startswith("C") and r in gnd_refs_v7 for r in nrst_refs_v7), (nrst_refs_v7, gnd_refs_v7)
    v7_bad_rep = audit_physical_netlist(
        {
            "components": {
                "u1": {"props": {"Designator": "U1", "Manufacturer Part": "LM2596S-5.0"}, "pinInfoMap": {"4": {"number": "4", "name": "FB"}}},
                "u2": {"props": {"Designator": "U2", "Manufacturer Part": "TP4056"}, "pinInfoMap": {"1": {"number": "1", "name": "TEMP"}, "2": {"number": "2", "name": "PROG"}}},
                "r1": {"props": {"Designator": "R1", "Manufacturer Part": "0603WAF5100T5E"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
                "u3": {"props": {"Designator": "U3", "Manufacturer Part": "NE555"}, "pinInfoMap": {"4": {"number": "4", "name": "RESET"}, "5": {"number": "5", "name": "CONT"}}},
                "u4": {"props": {"Designator": "U4", "Manufacturer Part": "STM32F103C8T6"}, "pinInfoMap": {"7": {"number": "7", "name": "NRST"}}},
            }
        },
        {
            "U1": [("4", "GND")],
            "U2": [("2", "PROG_NET")],
            "R1": [("1", "PROG_NET"), ("2", "GND")],
            "U3": [("4", "5V")],
            "U4": [("7", "KEY_NRST")],
        },
    )
    v7_eb = " ".join(v7_bad_rep["errors"])
    v7_wb = " ".join(v7_bad_rep["warnings"])
    assert "buck_fb_valid" in v7_eb and "tp4056_temp_and_charge_safe" in v7_eb, v7_eb
    assert "ne555_cont_bypass_cap" in v7_wb and "stm32_nrst_por_cap" in v7_wb, v7_wb
    # 6h) v8 规则：STM32F1/F4 每组 VDD/VDDA 独立 100nF 去耦（ST AN2586 §2.1）与 mcu_multi_vdd_decoupling 告警
    v33_refs_v8 = {cn["ref"] for n in w_nrst_v7.nets if n["name"] == "3V3" for cn in n["connections"]}
    stm_caps_v8 = [
        c for c in w_nrst_v7.components
        if c["ref"].startswith("C") and c["ref"] in v33_refs_v8 and c["ref"] in gnd_refs_v7
        and ("104" in c.get("name", "") or c.get("c_number") == "C14663")
    ]
    assert len(stm_caps_v8) >= 4, stm_caps_v8
    v8_multi_rep = audit_physical_netlist(
        {
            "components": {
                "u1": {
                    "props": {"Designator": "U1", "Manufacturer Part": "STM32F103C8T6"},
                    "pinInfoMap": {
                        "9": {"number": "9", "name": "VDDA"},
                        "24": {"number": "24", "name": "VDD_1"},
                        "36": {"number": "36", "name": "VDD_2"},
                        "48": {"number": "48", "name": "VDD_3"},
                    },
                },
                "c1": {"props": {"Designator": "C1", "Manufacturer Part": "CC0603KRX7R9BB104"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
            }
        },
        {"U1": [("9", "3V3"), ("24", "3V3"), ("36", "3V3"), ("48", "3V3")], "C1": [("1", "3V3"), ("2", "GND")]},
    )
    assert any("mcu_multi_vdd_decoupling" in w for w in v8_multi_rep["warnings"]), v8_multi_rep["warnings"]
    # 6i) v9 规则：I2C 上拉阻值越界告警与固定版 LM2596S-5.0 FB 错接 3V3 硬拦截
    v9_bad_rep = audit_physical_netlist(
        {
            "components": {
                "u1": {"props": {"Designator": "U1", "Manufacturer Part": "LM2596S-5.0"}, "pinInfoMap": {"4": {"number": "4", "name": "FB"}}},
                "u2": {"props": {"Designator": "U2", "Manufacturer Part": "STM32F103C8T6"}, "pinInfoMap": {"42": {"number": "42", "name": "PB6"}}},
                "r1": {"props": {"Designator": "R1", "Manufacturer Part": "0603WAF1003T5E"}, "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}}},
            }
        },
        {"U1": [("4", "3V3")], "U2": [("42", "I2C_SCL")], "R1": [("1", "I2C_SCL"), ("2", "3V3")]},
    )
    assert any("buck_fb_valid" in e for e in v9_bad_rep["errors"]), v9_bad_rep["errors"]
    assert any("i2c_pullup_resistance_safe" in w for w in v9_bad_rep["warnings"]), v9_bad_rep["warnings"]
    # 6j) v10 规则：EP 散热焊盘悬空硬拦截 + JLCPCB 最小钻孔/线宽 + 跨器件窄焊盘间距告警
    v10_ep_rep = audit_physical_netlist(
        {"components": {"u1": {"props": {"Designator": "U1", "Manufacturer Part": "TP4056"}, "pinInfoMap": {"1": {"number": "1", "name": "TEMP"}, "9": {"number": "9", "name": "EP"}}}}},
        {"U1": [("1", "GND")]},
    )
    assert any("epad_connected_to_gnd" in e for e in v10_ep_rep["errors"]), v10_ep_rep["errors"]
    # 6k) v13 规则：从 LCSC Description/DeviceName 提取真实耐压与 Vgs(th) + MOSFET 栅极下拉与 3.3V 逻辑电平驱动检查
    v13_mos_rep = audit_physical_netlist(
        {
            "components": {
                "u1": {"props": {"Designator": "U1", "Manufacturer Part": "STM32F103C8T6"}, "pinInfoMap": {"10": {"number": "10", "name": "PA0"}}},
                "q1": {"props": {"Designator": "Q1", "Name": "", "DeviceName": "IRF540N", "Description": "漏源电压(Vdss):30V;阈值电压(Vgs(th)):3.0V;"}, "pinInfoMap": {"1": {"number": "1", "name": "G"}, "2": {"number": "2", "name": "S"}, "3": {"number": "3", "name": "D"}}},
            }
        },
        {"U1": [("10", "DRV_G")], "Q1": [("1", "DRV_G"), ("2", "GND"), ("3", "24V")]},
    )
    v13_wb = " ".join(v13_mos_rep["warnings"])
    assert "mosfet_vds_derating" in v13_wb and "mosfet_gate_pulldown_present" in v13_wb and "mosfet_logic_level_drive" in v13_wb, v13_wb

    # 7) Gerber/FlyingProbeTesting.json PCB 物理布局审计
    import io as _io, json as _json, zipfile as _zf
    from src.electrical_physics import audit_pcb_geometry_from_gerber
    buf = _io.BytesIO()
    with _zf.ZipFile(buf, "w") as gzf:
        gzf.writestr(
            "Gerber_BoardOutlineLayer.GKO",
            "%FSLAX45Y45*%\n%MOMM*%\nG01X0Y0D02*\nG01X5000000Y3000000D01*\nM02*\n",
        )
        gzf.writestr(
            "Gerber_TopLayer.GTL",
            "%FSLAX45Y45*%\n%MOMM*%\n%ADD10C,0.254*%\nG54D10*\n"
            "G01X0Y0D02*\nG01X100000Y0D01*\n"
            "G01X2540000Y2540000D02*\nG01X2740000Y2540000D01*\n"
            "G01X2540000Y2640000D02*\nG01X4540000Y2640000D01*\n"
            "M02*\n",
        )
        gzf.writestr(
            "Gerber_BottomLayer.GBL",
            "%MOMM*%\nM02*\n",
        )
        gzf.writestr(
            "Drill_PTH_Through_Via.DRL",
            "M48\nMETRIC,LZ,0000.00000\nT01C0.10000\n%\nG05\nG90\nT01\nX5.0000Y5.0000\nM30\n",
        )
        gzf.writestr(
            "FlyingProbeTesting.json",
            _json.dumps({
                "lengthUnit": "mil",
                "pins": {
                    "fields": ["PIN_NO", "PIN_NAME", "PIN_X", "PIN_Y", "LAYER", "PIN_TYPE", "NET_NAME", "PAD_SIZEX", "PAD_SIZEY"],
                    "rows": [
                        [1, "Y1_1", 1000, 1000, "T", "SMD", "HSE_IN", 20, 20],
                        [2, "C7_1", 2000, 1000, "T", "SMD", "HSE_IN", 20, 20],
                        [3, "U1_1", 1000, 1000, "T", "SMD", "3V3", 20, 20],
                        [4, "C1_1", 1800, 1000, "T", "SMD", "3V3", 20, 20],
                        [5, "C1_2", 1850, 1000, "T", "SMD", "GND", 20, 20],
                        [6, "C9_1", 10, 1000, "T", "SMD", "GND", 20, 20],
                        [7, "J1_1", 0, 1000, "T", "SMD", "GND", 20, 20],
                        [8, "U4_1", 100, 100, "T", "SMD", "24V", 20, 20],
                        [9, "C10_1", 1200, 100, "T", "SMD", "24V", 20, 20],
                        [10, "C10_2", 1250, 100, "T", "SMD", "GND", 20, 20],
                        [11, "U4_2", 100, 150, "T", "SMD", "BUCK_SW", 20, 20],
                        [12, "L1_1", 900, 150, "T", "SMD", "BUCK_SW", 20, 20],
                        [13, "D1_1", 900, 200, "T", "SMD", "BUCK_SW", 20, 20],
                        [14, "R1_1", 1500, 500, "T", "SMD", "NETA", 20, 20],
                        [15, "R2_1", 1523, 500, "T", "SMD", "NETB", 20, 20],
                        [16, "U9_6", 800, 800, "T", "SMD", "GND", 200, 200],
                        [17, "U1_20", 1000, 1000, "T", "SMD", "USB_DP", 20, 20],
                        [18, "U1_21", 1000, 1039.37, "T", "SMD", "USB_DM", 20, 20],
                    ],
                },
            }),
        )
    geo = audit_pcb_geometry_from_gerber(
        buf.getvalue(), copper_oz=2.0, buck_refs={"U4"}, expected_layers=4, sensitive_refs={"U1"}
    )
    assert geo["metrics"]["board_outline_mm"] == [50.0, 30.0], geo
    assert geo["metrics"]["xtal_cap_max_mm"] > 20.0, geo
    assert geo["metrics"]["ic_decoupling_max_mm"] > 15.0, geo
    assert geo["metrics"]["min_trace_width_mm"] == 0.254 and geo["metrics"]["ipc2221_min_trace_a"] > 1.3, geo
    assert geo["metrics"]["pad_collision_pairs"] >= 1, geo
    assert geo["ok"] is False and any("pcb_pad_collision" in e for e in geo["errors"]), geo
    assert geo["metrics"]["min_edge_clearance_mm"] < 0.5, geo
    assert geo["metrics"]["copper_layer_count"] == 2 and geo["metrics"]["via_count"] == 1, geo
    assert geo["metrics"]["min_drill_mm"] == 0.1, geo
    assert geo["metrics"]["decap_via_max_mm"] > 8.0 and geo["metrics"]["buck_in_cap_max_mm"] > 10.0, geo
    assert geo["metrics"]["cavity_resonance_mhz"] > 1000.0 and geo["metrics"]["buck_sw_loop_max_mm"] > 12.0, geo
    assert geo["metrics"]["inductor_leakage_min_mm"] < 10.0 or geo["metrics"]["xtal_conn_min_mm"] >= 0, geo
    assert geo["metrics"]["epad_thermal_vias"]["U9_6"] == 0, geo["metrics"]
    assert geo["metrics"]["diff_pair_skew"]["USB"]["skew_mm"] > 15.0, geo["metrics"]
    geo_warns = " ".join(geo["warnings"])
    for key_gw in (
        "pcb_xtal_cap_distance", "pcb_decoupling_distance", "pcb_pad_collision",
        "pcb_edge_clearance", "pcb_inner_copper_layers", "pcb_decap_via_distance",
        "pcb_buck_in_cap_distance", "pcb_buck_sw_loop_distance",
        "dfm_min_drill", "pcb_tight_pad_gap",
        "pcb_epad_thermal_vias", "pcb_diff_pair_skew",
    ):
        assert key_gw in geo_warns, (key_gw, geo_warns)
    assert "J1_1" not in geo_warns, geo_warns

    # 8) 即使 DRC=0 且功能网表通过，物理电气致命错误也必须在编排器 _stage_verify() 硬阻断交付；USB-C 改版必须接地 EH
    with tempfile.TemporaryDirectory() as td:
        orch_g = WishForgeOrchestrator(work_dir=td, log_dir=os.path.join(td, "logs"))
        orch_g.context.components = [
            {"ref": "U1", "name": "DRV8301DCAR", "role": "ic"},
            {"ref": "R1", "name": "0603WAF1002T5E", "role": "passive"},
        ]
        orch_g.context.nets = [{"name": "24V", "type": "power", "connections": [{"ref": "U1", "pin": "PVDD1"}]}]
        orch_g.context.pads_netlist_text = (
            "*PADS-PCB*\n*PART*\nU1 DRV8301DCAR\nR1 0603WAF1002T5E\n*NET*\n"
            "*SIGNAL* 24V\nU1.13 U1.29\n"
            "*SIGNAL* GND\nU1.28\n"
            "*SIGNAL* FOC_SCLK\nU1.11 R1.1\n"
            "*SIGNAL* FOC_REF\nR1.2 U1.24\n"
            "*END*\n"
        )
        nl_p = os.path.join(td, "netlist.txt")
        with open(nl_p, "w", encoding="utf-8") as nf:
            _json.dump(
                {
                    "components": {
                        "u1": {
                            "props": {"Designator": "U1", "Manufacturer Part": "DRV8301DCAR"},
                            "pinInfoMap": {
                                "11": {"number": "11", "name": "SCLK"},
                                "13": {"number": "13", "name": "GVDD"},
                                "24": {"number": "24", "name": "REF"},
                                "28": {"number": "28", "name": "AGND"},
                                "29": {"number": "29", "name": "PVDD1"},
                            },
                        },
                        "r1": {
                            "props": {"Designator": "R1", "Manufacturer Part": "0603WAF1002T5E"},
                            "pinInfoMap": {"1": {"number": "1", "name": "1"}, "2": {"number": "2", "name": "2"}},
                        },
                    }
                },
                nf,
            )
        orch_g.eda_cli.check_drc = lambda sync_before_check=False: {"ok": True, "pcbPass": True, "schPass": True, "errors": [], "warnings": []}
        orch_g.eda_cli._docs = {"pcb_build": {"ok": True}, "wiring": {"wiredCount": 10, "ncCount": 0}}
        vr = orch_g._stage_verify(netlist_path=nl_p)
        assert vr.success is False, vr
        assert "物理真实电气" in vr.message and any("no_hv_on_lv_or_reg_out_pins" in e for e in vr.errors), vr

        orch_g.context.components = [{"ref": "U1", "name": "STM32F103C8T6", "role": "ic"}]
        orch_g.context.nets = [{"name": "3V3", "type": "power", "connections": [{"ref": "U1", "pin": "VDD"}]}]
        uc_eh, un_eh = RevisionEngine(orch_g)._extract_components_and_nets(RevisionPlan("r_eh", "增加USB-C PD充电支持", [], [], [], []))
        gnd_eh = next(n["connections"] for n in un_eh if n["name"] == "GND")
        assert any(cn["pin"] == "EH" for cn in gnd_eh), gnd_eh
        # v12: 仅 24V 电源轨的板子做“增加状态指示LED”改版时，必须选用 10kΩ(C25804) 而非 1kΩ(C21190, 484mW烧毁0603)
        orch_g.context.nets = [{"name": "24V", "type": "power", "connections": [{"ref": "U1", "pin": "PVDD"}]}]
        hv_rc, hv_rn = RevisionEngine(orch_g)._extract_components_and_nets(RevisionPlan("r_hvled", "增加状态保护指示LED", [], [], [], []))
        r_hv = next(c for c in hv_rc if c["ref"].startswith("R"))
        assert r_hv["c_number"] == "C25804" and "1002" in r_hv["name"], r_hv
        # v12: 24V 轨道显式加 LED 亦必须升级 10kΩ
        hv_rc2, _ = RevisionEngine(orch_g)._extract_components_and_nets(RevisionPlan("r_hvled2", "增加LED", ["LED"], [], [], []))
        r_hv2 = next(c for c in hv_rc2 if c["ref"].startswith("R"))
        assert r_hv2["c_number"] == "C25804", r_hv2


if __name__ == "__main__":
    test_read_wish_md_full_sections()
    test_unified_api_keys()
    test_dynamic_paths_no_hardcoded_user()
    test_wish_engine_revision_and_orchestrator_integration()
    test_strict_board_size_holes_copper_and_badge()
    test_prompts_and_tiers()
    test_passives_differentiation_and_orchestrator_state_and_env()
    test_quantity_name_reconciliation_and_multi_model_electrical_rules()
    test_live_pin_refinement_model_repair_revision_and_dfm()
    test_strict_drc_and_non_mock_assertions()
    test_mcu_gpio_collision_prevention_and_multi_spi()
    test_no_meta_parallel_scoring_rs485_selfhealer_and_llm_json()
    test_badge_matrix_functional_connectivity_and_honesty()
    test_foc_esp32_revisions_and_strict_ic_floor_gates()
    test_upgrade_regressions()
    test_jlcpcb_dfm_and_ci_sanity()
    test_physical_electrical_audit_and_drv8301_isolation()
    print("ALL OFFLINE TESTS PASSED")
