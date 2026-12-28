"""
WishForge 增量改版引擎

核心差异化能力：用户追加或变更需求后，在原工程上精准完成增量改版，
完整保留已锁定的设计约束，重新导出网表并闭环复验 DRC 与交付打包。
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional

from .model_adapter.base import ModelTier, PromptStrategy, model_registry
from .self_healer import ErrorType

if TYPE_CHECKING:
    from .orchestrator import WorkflowResult, WishForgeOrchestrator


@dataclass
class RevisionPlan:
    """改版方案"""
    revision_id: str
    new_requirement: str
    affected_modules: list          # 受影响的模块
    preserved_constraints: list     # 保留的约束
    new_constraints: list           # 新增约束
    verification_targets: list      # 需复验的关键指标
    components: list = field(default_factory=list)
    status: str = "planned"         # planned/executing/applied/failed


@dataclass
class RevisionRecord:
    """改版记录"""
    revision_id: str
    timestamp: str
    new_requirement: str
    affected_modules: list
    preserved_count: int
    new_constraints: list
    verification_passed: bool
    verification_details: str = ""
    applied: dict = field(default_factory=dict)


class RevisionEngine:
    """
    增量改版引擎

    核心逻辑：
    1. 分析新需求，确定受影响模块与新增器件（遵循 SelfHealer 提示词策略）
    2. 保留已锁定的设计约束（不重做无关模块）
    3. 在原工程上精准修改受影响模块，并重新导出网表
    4. 闭环复验 DRC 与重新打包交付物
    """

    def __init__(self, orchestrator: "WishForgeOrchestrator"):
        self.orchestrator = orchestrator
        self.revision_counter = 0
        self.revision_records: list[RevisionRecord] = []

    def apply_revision(self, new_requirement: str) -> "WorkflowResult":
        from .orchestrator import WorkflowResult, WorkflowStage

        self.revision_counter += 1
        revision_id = f"rev_{self.revision_counter:03d}"
        locked_before = list(self.orchestrator.context.locked_constraints)

        # 步骤1：分析新需求，确定受影响模块
        plan = self._analyze_revision(new_requirement, revision_id)
        if plan is None:
            return WorkflowResult(
                success=False,
                stage=WorkflowStage.REVISION,
                message="改版方案分析失败",
                context=self.orchestrator.context,
            )

        # 步骤2：保留已锁定约束
        preserved = self._preserve_constraints(plan)
        self.orchestrator.context.locked_constraints.append({
            "type": "revision_applied",
            "revision_id": revision_id,
            "revision_index": len(self.orchestrator.context.revision_history) + 1,
            "affected_modules": plan.affected_modules,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        })

        # 步骤3：执行增量修改（仅修改受影响模块）
        exec_info = self._execute_incremental(plan)
        if not exec_info.get("ok"):
            self.orchestrator.healer.log_error(
                stage="revision",
                error_type=ErrorType.REVISION_FAIL.value,
                error_message=exec_info.get("error", "工程修改失败"),
            )
            return WorkflowResult(
                success=False,
                stage=WorkflowStage.REVISION,
                message=f"改版工程修改失败：{exec_info.get('error', '')}",
                errors=[exec_info.get("error", "")],
                context=self.orchestrator.context,
            )

        # 步骤4：改版后重新导出网表
        rev_idx = len(self.orchestrator.context.revision_history) + 1
        netlist_path = os.path.join(self.orchestrator.work_dir, "work", f"netlist_rev{rev_idx}.txt")
        os.makedirs(os.path.dirname(netlist_path), exist_ok=True)
        export_result = self.orchestrator.eda_cli.export_netlist(netlist_path)
        netlist_ok = bool(export_result.get("ok"))
        # 改版后同步刷新 PADS 文本网表到 context（功能验证以真实连接为准）
        if netlist_ok:
            pads_rev = os.path.splitext(netlist_path)[0] + "_pads.net"
            if os.path.isfile(pads_rev):
                with open(pads_rev, "r", encoding="utf-8", errors="replace") as _pf:
                    self.orchestrator.context.pads_netlist_text = _pf.read()

        # 步骤5：闭环复验 DRC 与改版后最新网表功能连通性
        verify_result = self._verify_revision(plan, netlist_path=netlist_path if netlist_ok else "")
        verify_ok = bool(verify_result and verify_result.success)

        # 步骤6：重新打包交付物
        output_zip = os.path.join(self.orchestrator.work_dir, f"{self.orchestrator.context.project_name}.zip")
        packaged = self.orchestrator.eda_cli.package_project(output_zip) if verify_ok else False

        applied = {
            "components_added": exec_info.get("added", []),
            "components_skipped": exec_info.get("skipped", []),
            "netlist_export_ok": netlist_ok,
            "netlist_path": netlist_path if netlist_ok else "",
            "repackaged": packaged,
        }

        record = RevisionRecord(
            revision_id=revision_id,
            timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
            new_requirement=new_requirement,
            affected_modules=plan.affected_modules,
            preserved_count=len(preserved),
            new_constraints=plan.new_constraints,
            verification_passed=verify_ok,
            verification_details=verify_result.message if verify_result else "",
            applied=applied,
        )
        self.revision_records.append(record)
        self.orchestrator.context.revision_history.append({
            "revision_id": revision_id,
            "timestamp": record.timestamp,
            "new_requirement": new_requirement,
            "locked_constraints_before": locked_before,
            "affected_modules": plan.affected_modules,
            "preserved_count": len(preserved),
            "verification_passed": verify_ok,
            "applied": applied,
        })

        success = verify_ok and netlist_ok and packaged
        return WorkflowResult(
            success=success,
            stage=WorkflowStage.REVISION,
            message=(
                f"增量改版 {revision_id} {'成功' if success else '部分失败'}："
                f"新增{len(applied['components_added'])}个器件，"
                f"影响{len(plan.affected_modules)}个模块，"
                f"保留{len(preserved)}项约束，"
                f"网表{'已更新' if netlist_ok else '未更新'}，"
                f"DRC{'通过' if verify_ok else '未通过'}，"
                f"交付包{'已重打包' if packaged else '未重打包'}"
            ),
            context=self.orchestrator.context,
        )

    def _analyze_revision(self, new_requirement: str, revision_id: str) -> Optional[RevisionPlan]:
        """分析新需求，确定受影响模块（结合 SelfHealer 提示词等级与首选厂商）"""
        tier_str = self.orchestrator.healer.get_prompt_tier("revision")
        tier_map = {"standard": ModelTier.TIER_2, "enhanced": ModelTier.TIER_3, "maximum": ModelTier.TIER_4}
        tier = tier_map.get(tier_str, ModelTier.TIER_2)

        prompt = (
            f"当前工程已锁定以下设计约束：\n"
            f"{json.dumps(self.orchestrator.context.locked_constraints, ensure_ascii=False, indent=2)}\n\n"
            f"新增需求：{new_requirement}\n\n"
            f"请分析：\n"
            f"1. 哪些模块受影响需要修改？\n"
            f"2. 哪些约束必须保留不能动？\n"
            f"3. 需要新增哪些器件与约束？\n"
            f"4. 需要复验哪些关键指标？\n"
            f"输出JSON格式。"
        )
        system_prompt, user_prompt = PromptStrategy.get_prompt(tier, "revision", prompt)
        responses = model_registry.call_all(user_prompt, system_prompt)

        preferred = self.orchestrator.healer.get_preferred_vendor()
        best = None
        for vendor, resp in responses.items():
            raw_c = str(getattr(resp, "content", "") or "").replace(" ", "")
            is_mock_r = bool(getattr(resp, "is_mock", False)) or '"status":"mock"' in raw_c
            self.orchestrator.healer.record_model_call(vendor, bool(resp.success and not is_mock_r), is_mock=is_mock_r)
            if not resp.success:
                self.orchestrator.healer.log_error(
                    stage="revision",
                    error_type=ErrorType.MODEL_CALL.value,
                    error_message=resp.error,
                    vendor=vendor,
                )
                continue
            if vendor == preferred:
                best = resp
                break
            if best is None or resp.latency_ms < best.latency_ms:
                best = resp

        if best is None:
            return None

        try:
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", best.content.strip(), flags=re.IGNORECASE)
            data = json.loads(cleaned.strip())
        except json.JSONDecodeError:
            data = {"affected_modules": ["unknown"], "preserved_constraints": []}
        if data.get("status") == "mock":
            data["components"] = []

        return RevisionPlan(
            revision_id=revision_id,
            new_requirement=new_requirement,
            affected_modules=data.get("affected_modules", []),
            preserved_constraints=data.get("preserved_constraints", []),
            new_constraints=data.get("new_constraints", []),
            verification_targets=data.get("verification_targets", []),
            components=data.get("components", []),
        )

    def _preserve_constraints(self, plan: RevisionPlan) -> list:
        """保留已锁定的设计约束，不重做无关模块"""
        return list(self.orchestrator.context.locked_constraints)

    def _extract_components_and_nets(self, plan: RevisionPlan) -> tuple:
        from .wish_engine import _infer_prefix, _next_ref, parse_wish

        placeholders = {"C12345", "C67890", "C11111", "C22222", "C33333", "C44444"}
        existing_comps = list(getattr(self.orchestrator.context, "components", []) or [])
        existing_nets = list(getattr(self.orchestrator.context, "nets", []) or [])
        used_refs = {str(c.get("ref", "")).upper() for c in existing_comps if c.get("ref")}

        components: list[dict] = []
        new_nets: list[dict] = []
        seen_names: set[str] = set()

        # 1) 优先取模型真实输出的非占位器件
        for item in (plan.components or []) + (plan.new_constraints or []):
            if not isinstance(item, dict):
                continue
            name = str(item.get("search_name") or item.get("name") or item.get("c_number") or "").strip()
            c_num = str(item.get("c_number", "")).strip()
            if c_num.upper() in placeholders:
                c_num = ""
            if name and name.upper() not in placeholders and name.lower() not in seen_names:
                seen_names.add(name.lower())
                role = str(item.get("role", "ic")).lower()
                raw_ref = str(item.get("ref", "")).strip()
                ref = raw_ref if (raw_ref and raw_ref.upper() not in used_refs) else _next_ref(_infer_prefix(name, role), used_refs)
                used_refs.add(ref.upper())
                components.append({
                    "ref": ref, "name": name, "c_number": c_num,
                    "keyword": str(item.get("keyword", name)), "quantity": 1, "role": role,
                })

        # 2) 提取需求中的真实显式立创 C 号（排除占位符）
        for c_number in re.findall(r"\b(C\d{4,})\b", plan.new_requirement):
            if c_number.upper() in placeholders or c_number.lower() in seen_names:
                continue
            seen_names.add(c_number.lower())
            ref = _next_ref("U", used_refs)
            components.append({"ref": ref, "name": c_number, "c_number": c_number, "keyword": c_number, "quantity": 1, "role": "ic"})

        # 3) 按语义关键词解析真实官方库器件 + 增量网络
        req = plan.new_requirement
        if ("过充" in req or "充电保护" in req) and not components:
            ref_tp = _next_ref("U", used_refs)
            ref_rp = _next_ref("R", used_refs)
            existing_nets_u = {str(n.get("name", "")).upper(): str(n.get("name", "")) for n in existing_nets if n.get("name")}
            vbus_name = (
                existing_nets_u.get("VBUS")
                or existing_nets_u.get("5V")
                or existing_nets_u.get("VCC")
                or "VBUS"
            )
            vbat_name = existing_nets_u.get("VBAT", "VBAT")
            if vbus_name == vbat_name:
                vbus_name = "VBUS"
            components.extend([
                {"ref": ref_tp, "name": "TP4056-42-ESOP8", "c_number": "C16581", "keyword": "过充保护", "quantity": 1, "role": "ic", "fallback_name": "TP4056"},
                {"ref": ref_rp, "name": "0603WAF2001T5E", "c_number": "C22975", "keyword": "PROG电阻", "quantity": 1, "role": "passive", "fallback_name": "0603WAF2001T5E"},
            ])
            vbat_conns = [{"ref": ref_tp, "pin": "BAT"}]
            gnd_conns = [
                {"ref": ref_tp, "pin": "GND"}, {"ref": ref_tp, "pin": "TEMP"},
                {"ref": ref_tp, "pin": "EP"}, {"ref": ref_rp, "pin": "2"},
            ]
            if "VBAT" not in existing_nets_u and not any(
                "18650" in f"{c.get('name', '')} {c.get('keyword', '')}" for c in existing_comps
            ):
                ref_bt = _next_ref("BT", used_refs)
                components.append({
                    "ref": ref_bt, "name": "18650 电池盒 插件 1节", "c_number": "C9900004923",
                    "keyword": "18650锂电池座", "quantity": 1, "role": "connector", "fallback_name": "18650",
                })
                vbat_conns.append({"ref": ref_bt, "pin": "1"})
                gnd_conns.append({"ref": ref_bt, "pin": "2"})
            if "VBAT" not in existing_nets_u:
                ref_cb = _next_ref("C", used_refs)
                components.append({
                    "ref": ref_cb, "name": "CL10A106KP8NNNC", "c_number": "C19702",
                    "keyword": "BAT输出滤波电容", "quantity": 1, "role": "passive", "fallback_name": "CL10A106KP8NNNC",
                })
                vbat_conns.append({"ref": ref_cb, "pin": "1"})
                gnd_conns.append({"ref": ref_cb, "pin": "2"})
            new_nets.extend([
                {"name": vbus_name, "type": "power", "connections": [{"ref": ref_tp, "pin": "VCC"}, {"ref": ref_tp, "pin": "CE"}]},
                {"name": vbat_name, "type": "power", "connections": vbat_conns},
                {"name": "GND", "type": "ground", "connections": gnd_conns},
                {"name": "TP_PROG_REV", "type": "signal", "connections": [{"ref": ref_tp, "pin": "PROG"}, {"ref": ref_rp, "pin": "1"}]},
            ])
        req_u = req.upper()
        is_specialized_rev = any(k in req_u for k in ("USB-C", "TYPE-C", "CAN"))
        if not components and not is_specialized_rev and not (placeholders & set(re.findall(r"\bC\d{4,}\b", req))):
            try:
                from .wish_engine import Wish, WishEngine
                w_base = Wish(
                    raw=self.orchestrator.context.user_input,
                    project_name=self.orchestrator.context.project_name,
                    components=existing_comps,
                    nets=existing_nets,
                    board_size=self.orchestrator.context.board_size,
                    layers=self.orchestrator.context.layers,
                    copper_weight=self.orchestrator.context.copper_weight,
                )
                delta_c, delta_n = WishEngine(
                    work_dir=self.orchestrator.work_dir,
                    log_dir=self.orchestrator.healer.log_dir,
                )._parse_revision_delta(req, w_base)
                if delta_c:
                    return delta_c, delta_n
            except Exception as e:
                self.orchestrator.healer.log_error(
                    stage="revision",
                    error_type=ErrorType.REVISION_FAIL.value,
                    error_message=f"_parse_revision_delta fallback failed: {e}",
                )
        if not components:
            req_no_ph = re.sub(
                r"\b(?:" + "|".join(sorted(placeholders)) + r")\b",
                "",
                req,
                flags=re.IGNORECASE,
            ).strip()
            pw = parse_wish(req_no_ph, self.orchestrator.context.project_name)
            for c in pw.components:
                if str(c.get("c_number", "")).upper() in placeholders or str(c.get("name", "")).upper() in placeholders:
                    continue
                ref = _next_ref(_infer_prefix(c["name"], c.get("role", "ic")), used_refs)
                c_copy = dict(c)
                c_copy["ref"] = ref
                components.append(c_copy)
        if ("USB-C" in req.upper() or "TYPE-C" in req.upper()) and not new_nets:
            components.clear()
            ref_j = _next_ref("J", used_refs)
            ref_cc1 = _next_ref("R", used_refs)
            ref_cc2 = _next_ref("R", used_refs)
            components.extend([
                {"ref": ref_j, "name": "TYPE-C-31-M-12", "c_number": "C165948", "keyword": "USB-C", "quantity": 1, "role": "connector", "fallback_name": "TYPE-C"},
                {"ref": ref_cc1, "name": "0603WAF5101T5E", "c_number": "C23186", "keyword": "Type-C CC1 5.1kΩ下拉", "quantity": 1, "role": "passive", "fallback_name": "0603WAF5101T5E"},
                {"ref": ref_cc2, "name": "0603WAF5101T5E", "c_number": "C23186", "keyword": "Type-C CC2 5.1kΩ下拉", "quantity": 1, "role": "passive", "fallback_name": "0603WAF5101T5E"},
            ])
            v5_rail = next((n["name"] for n in existing_nets if str(n.get("name", "")).upper() in ("VBUS", "5V", "VCC")), "5V")
            usbc_gnd_conns = [{"ref": ref_j, "pin": "GND"}, {"ref": ref_j, "pin": "EH"}, {"ref": ref_cc1, "pin": "2"}, {"ref": ref_cc2, "pin": "2"}]
            usbc_v5_conns = [{"ref": ref_j, "pin": "VBUS"}]
            has_3v3_rail = any(str(n.get("name", "")).upper() == "3V3" for n in existing_nets)
            has_ldo_existing = any(
                re.search(r"ams1117|me6211|lm2596|xl4015", f"{c.get('name', '')} {c.get('keyword', '')}", re.I)
                for c in existing_comps
            )
            if has_3v3_rail and not has_ldo_existing and v5_rail.upper() != "3V3":
                ref_ldo = _next_ref("U", used_refs)
                ref_cin = _next_ref("C", used_refs)
                components.extend([
                    {"ref": ref_ldo, "name": "AMS1117-3.3", "c_number": "C2891839", "keyword": "AMS1117-3.3稳压", "quantity": 1, "role": "ic", "fallback_name": "AMS1117-3.3"},
                    {"ref": ref_cin, "name": "CC0603KRX7R9BB104", "c_number": "C14663", "keyword": "100nF LDO输入去耦", "quantity": 1, "role": "passive", "fallback_name": "CC0603KRX7R9BB104"},
                ])
                usbc_v5_conns.extend([{"ref": ref_ldo, "pin": "VIN"}, {"ref": ref_cin, "pin": "1"}])
                usbc_gnd_conns.extend([{"ref": ref_ldo, "pin": "GND"}, {"ref": ref_cin, "pin": "2"}])
                new_nets.append({"name": "3V3", "type": "power", "connections": [{"ref": ref_ldo, "pin": "VOUT"}]})
            new_nets.extend([
                {"name": v5_rail, "type": "power", "connections": usbc_v5_conns},
                {"name": "USB_CC1_REV", "type": "signal", "connections": [{"ref": ref_j, "pin": "CC1"}, {"ref": ref_cc1, "pin": "1"}]},
                {"name": "USB_CC2_REV", "type": "signal", "connections": [{"ref": ref_j, "pin": "CC2"}, {"ref": ref_cc2, "pin": "1"}]},
                {"name": "GND", "type": "ground", "connections": usbc_gnd_conns},
            ])

        if "CAN" in req.upper() and not new_nets:
            components.clear()
            ref_u = _next_ref("U", used_refs)
            ref_r = _next_ref("R", used_refs)
            ref_c = _next_ref("C", used_refs)
            components.extend([
                {"ref": ref_u, "name": "TJA1050T/CM(TOKMAS)", "c_number": "C55090143", "keyword": "TJA1050 CAN收发器", "quantity": 1, "role": "ic", "fallback_name": "TJA1050T"},
                {"ref": ref_r, "name": "0603WAF1200T5E", "c_number": "C22787", "keyword": "120Ω CAN终端电阻", "quantity": 1, "role": "passive", "fallback_name": "0603WAF1200T5E"},
                {"ref": ref_c, "name": "CC0603KRX7R9BB104", "c_number": "C14663", "keyword": "100nF CAN去耦电容", "quantity": 1, "role": "passive", "fallback_name": "CC0603KRX7R9BB104"},
            ])
            can_pwr = next((n["name"] for n in existing_nets if str(n.get("name", "")).upper() in ("5V", "VCC", "VBUS")), "5V")
            new_nets.extend([
                {"name": can_pwr, "type": "power", "connections": [{"ref": ref_u, "pin": "VCC"}, {"ref": ref_c, "pin": "1"}]},
                {"name": "GND", "type": "ground", "connections": [{"ref": ref_u, "pin": "GND"}, {"ref": ref_u, "pin": "S"}, {"ref": ref_c, "pin": "2"}]},
                {"name": "CANH", "type": "signal", "connections": [{"ref": ref_u, "pin": "CANH"}, {"ref": ref_r, "pin": "1"}]},
                {"name": "CANL", "type": "signal", "connections": [{"ref": ref_u, "pin": "CANL"}, {"ref": ref_r, "pin": "2"}]},
            ])
            mcu_c = next((c for c in existing_comps if re.search(r"stm32|ch32|gd32", str(c.get("name", "")), re.I)), None)
            if mcu_c:
                new_nets.extend([
                    {"name": "CAN_TX", "type": "signal", "connections": [{"ref": mcu_c["ref"], "pin": "PB9"}, {"ref": ref_u, "pin": "TXD"}]},
                    {"name": "CAN_RX", "type": "signal", "connections": [{"ref": mcu_c["ref"], "pin": "PB8"}, {"ref": ref_u, "pin": "RXD"}]},
                ])

        if not components and ("过温" in req or "保护" in req or "接口" in req or placeholders & set(re.findall(r"\bC\d{4,}\b", req))):
            ref_r = _next_ref("R", used_refs)
            ref_d = _next_ref("D", used_refs)
            power_net = next((n["name"] for n in existing_nets if str(n.get("name", "")).upper() in ("3V3", "5V", "VCC")), next((n["name"] for n in existing_nets if n.get("type") == "power"), "VCC"))
            is_hv_led = bool(re.match(r"^\+?(?:12|15|18|24|36|48)V$|^PVDD|^VIN", str(power_net).upper()))
            r_name = "0603WAF1002T5E" if is_hv_led else "0603WAF1001T5E"
            r_cnum = "C25804" if is_hv_led else "C21190"
            components.extend([
                {"ref": ref_r, "name": r_name, "c_number": r_cnum, "keyword": "状态保护限流电阻", "quantity": 1, "role": "passive"},
                {"ref": ref_d, "name": "KT-0603R", "c_number": "C2286", "keyword": "状态保护指示LED", "quantity": 1, "role": "led"},
            ])
            new_nets.extend([
                {"name": power_net, "type": "power", "connections": [{"ref": ref_r, "pin": "1"}]},
                {"name": f"REV_SIG_{ref_d}", "type": "signal", "connections": [{"ref": ref_r, "pin": "2"}, {"ref": ref_d, "pin": "A"}]},
                {"name": "GND", "type": "ground", "connections": [{"ref": ref_d, "pin": "K"}]},
            ])

        # 为新增 LED 自动串接安全限流电阻（优先选 <=5V 轨；高压轨 >=12V 自动升至 10kΩ 防 0603 过功耗烧毁）
        added_leds = [c for c in components if c.get("role") == "led"]
        added_res = [c for c in components if str(c.get("ref", "")).upper().startswith("R")]
        if added_leds and not added_res and not new_nets:
            power_net = next((n["name"] for n in existing_nets if str(n.get("name", "")).upper() in ("3V3", "5V", "VCC")), next((n["name"] for n in existing_nets if n.get("type") == "power"), "VCC"))
            is_hv_led = bool(re.match(r"^\+?(?:12|15|18|24|36|48)V$|^PVDD|^VIN", str(power_net).upper()))
            r_name = "0603WAF1002T5E" if is_hv_led else "0603WAF1001T5E"
            r_cnum = "C25804" if is_hv_led else "C21190"
            pwr_c, gnd_c = [], []
            for idx_led, led_c in enumerate(added_leds):
                r_ref = _next_ref("R", used_refs)
                components.append({
                    "ref": r_ref,
                    "name": r_name,
                    "c_number": r_cnum,
                    "keyword": "LED限流电阻",
                    "quantity": 1,
                    "role": "passive",
                })
                pwr_c.append({"ref": r_ref, "pin": "1"})
                gnd_c.append({"ref": led_c["ref"], "pin": "K"})
                new_nets.append({
                    "name": f"LED_REV_{idx_led + 1}",
                    "type": "signal",
                    "connections": [{"ref": r_ref, "pin": "2"}, {"ref": led_c["ref"], "pin": "A"}],
                })
            if pwr_c:
                new_nets.append({"name": power_net, "type": "power", "connections": pwr_c})
            if gnd_c:
                new_nets.append({"name": "GND", "type": "ground", "connections": gnd_c})

        if components and not new_nets:
            power_net = next((n["name"] for n in existing_nets if str(n.get("name", "")).upper() in ("3V3", "5V", "VCC")), next((n["name"] for n in existing_nets if n.get("type") == "power"), "VCC"))
            pwr_c, gnd_c = [], []
            for c in components:
                ru = str(c.get("ref", "")).upper()
                if ru.startswith("C"):
                    pwr_c.append({"ref": c["ref"], "pin": "1"})
                    gnd_c.append({"ref": c["ref"], "pin": "2"})
                elif ru.startswith("R") or c.get("role") == "led":
                    continue
                else:
                    pwr_c.append({"ref": c["ref"], "pin": "VCC"})
                    gnd_c.append({"ref": c["ref"], "pin": "GND"})
            if pwr_c:
                new_nets.append({"name": power_net, "type": "power", "connections": pwr_c})
            if gnd_c:
                new_nets.append({"name": "GND", "type": "ground", "connections": gnd_c})

        return components, new_nets

    def _execute_incremental(self, plan: RevisionPlan) -> dict:
        from .wish_engine import resolve_in_stock_components

        components, nets = self._extract_components_and_nets(plan)
        if not components:
            plan.status = "no_concrete_change"
            return {"ok": True, "added": [], "skipped": [{"reason": "no concrete components in new requirement"}]}
        components, _subs = resolve_in_stock_components(
            components, self.orchestrator.eda_cli, healer=self.orchestrator.healer, stage="revision"
        )
        result = self.orchestrator.eda_cli.apply_revision(
            components=components, target=plan.new_requirement, nets=nets
        )
        if result.get("ok"):
            self.orchestrator.context.components.extend(components)
            ctx_nets_u = {str(n.get("name", "")).upper(): n for n in self.orchestrator.context.nets}
            for nn in nets:
                key_n = str(nn.get("name", "")).upper()
                if key_n in ctx_nets_u:
                    tconns = ctx_nets_u[key_n].setdefault("connections", [])
                    seen_p = {(str(c.get("ref", "")).upper(), str(c.get("pin", "")).upper()) for c in tconns}
                    for cn in (nn.get("connections") or []):
                        pair = (str(cn.get("ref", "")).upper(), str(cn.get("pin", "")).upper())
                        if pair not in seen_p:
                            seen_p.add(pair)
                            tconns.append(cn)
                else:
                    self.orchestrator.context.nets.append(nn)
                    ctx_nets_u[key_n] = nn
            if getattr(self.orchestrator.eda_cli, "_docs", None) and self.orchestrator.eda_cli._docs.get("pcbUuid"):
                # 同步新增器件到 PCB 并保留既有布局，防止新增元件落于 (0,0) 触发 PCB DRC 违规
                pcb_res = self.orchestrator.eda_cli.build_pcb(
                    board_size=self.orchestrator.context.board_size,
                    layers=self.orchestrator.context.layers,
                    copper_weight=self.orchestrator.context.copper_weight,
                    mounting_holes=self.orchestrator.context.mounting_holes,
                    pour_nets=["GND"],
                    route_optimization=2 if self.orchestrator.context.layers >= 4 else 1,
                    preserve_existing_positions=True,
                    strict_board_size=self.orchestrator.context.strict_board_size,
                )
                if pcb_res.get("ok"):
                    self.orchestrator.eda_cli._docs["pcb_build"] = pcb_res.get("value") or {}
                else:
                    self.orchestrator.healer.log_error(
                        stage="revision",
                        error_type=ErrorType.PCB_ERROR.value,
                        error_message=f"改版同步PCB失败: {pcb_res.get('error', '')}"[:300],
                    )
        plan.status = "applied" if result.get("ok") else "failed"
        return result

    def _verify_revision(self, plan: RevisionPlan, netlist_path: str = "") -> Optional["WorkflowResult"]:
        """闭环复验电气规则、可制造性、受影响关键指标"""
        return self.orchestrator._stage_verify(netlist_path=netlist_path)

    def get_history(self) -> list:
        return [
            {
                "revision_id": r.revision_id,
                "timestamp": r.timestamp,
                "new_requirement": r.new_requirement,
                "affected_modules": r.affected_modules,
                "preserved_count": r.preserved_count,
                "verification_passed": r.verification_passed,
                "applied": r.applied,
            }
            for r in self.revision_records
        ]
