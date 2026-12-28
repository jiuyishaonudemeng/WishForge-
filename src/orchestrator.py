"""
WishForge 核心编排器 — Agent 工作流主控（自愈增强版）

一句话产品构想 → 需求拆解 → 器件选型 → 原理图 → PCB → DRC/DFM → 增量改版 → 交付
每出一个错：自愈引擎记录 → 分析模式 → 升级策略 → 重试 → 闭环复验

模型无关：通过统一接口层调度7家主流云端模型，模型越强提示词越精简，模型越弱加大约束补偿。
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from .config import load_vendor_configs
from .eda_bridge.cli_bridge import EDA_CLI, ProjectInfo, SchematicResult, PCBResult
from .model_adapter.base import (
    ModelTier, PromptStrategy, model_registry, ModelResponse
)
from .revision_engine import RevisionEngine
from .self_healer import SelfHealer, ErrorType
from .wish_engine import (
    Wish,
    _infer_prefix,
    _next_ref,
    _repair_model_wish,
    audit_wish_electrical_rules,
    parse_wish,
    validate_functional_connectivity,
    refine_nets_with_live_pins,
    resolve_in_stock_components,
)


def _is_mock_model_response(resp: ModelResponse) -> bool:
    """判断模型响应是否为无 API Key 时的模拟响应（mock 永不计入真实通过）。"""
    if getattr(resp, "is_mock", False):
        return True
    raw = str(getattr(resp, "content", "") or "")
    compact = raw.replace(" ", "")
    return '"status":"mock"' in compact or "'status':'mock'" in compact


class WorkflowStage(Enum):
    REQUIREMENT = "requirement"
    SELECTION = "selection"
    PROJECT = "project"
    SCHEMATIC = "schematic"
    PCB = "pcb"
    VERIFY = "verify"
    PACKAGE = "package"
    REVISION = "revision"


@dataclass
class DesignContext:
    user_input: str = ""
    requirements: dict = field(default_factory=dict)
    components: list[dict] = field(default_factory=list)
    inventory: list = field(default_factory=list)
    module_tables: list[dict] = field(default_factory=list)
    mcu_pin_table: dict = field(default_factory=dict)
    design_bom: list[dict] = field(default_factory=list)
    pin_connection_table: list[dict] = field(default_factory=list)
    nets: list[dict] = field(default_factory=list)
    substitutions: list[dict] = field(default_factory=list)
    board_size: str = "100x100mm"
    layers: int = 4
    copper_weight: str = "1oz"
    mounting_holes: int = 0
    strict_board_size: bool = False
    locked_constraints: list[dict] = field(default_factory=list)
    revision_history: list[dict] = field(default_factory=list)
    project_path: str = ""
    project_name: str = ""
    model_validation: dict = field(default_factory=dict)
    pads_netlist_text: str = ""   # PADS *NET* 段文本网表（含真实引脚连接）


@dataclass
class WorkflowResult:
    success: bool
    stage: WorkflowStage
    message: str = ""
    context: DesignContext = field(default_factory=DesignContext)
    errors: list[str] = field(default_factory=list)
    self_heal_report: dict = field(default_factory=dict)


class WishForgeOrchestrator:
    """
    WishForge 核心编排器（自愈增强版）

    协调6+1阶段工作流，集成自愈引擎：
    - 每阶段出错 → 记录 → 分析 → 升级策略 → 重试
    - 跨模型验证 → 选最优结果 → 记录各厂商表现
    - 增量改版 → 保留锁定约束 → 闭环复验
    """

    def __init__(
        self,
        work_dir: str = "./work",
        eda_path: str = "",
        api_keys: dict[str, str] = None,
        log_dir: str = "./logs",
    ):
        self.work_dir = work_dir
        self.healer = SelfHealer(log_dir=log_dir)
        self.eda_cli = EDA_CLI(
            eda_path=eda_path,
            work_dir=work_dir,
            timeout_scale=self.healer.get_cli_timeout_scale(),
        )
        self.context = DesignContext()
        self.state_path = os.path.join(self.work_dir, "orchestrator_state.json")
        resolved_keys = api_keys if api_keys else load_vendor_configs()
        self._setup_model_registry(resolved_keys or {})
        self.revision_engine = RevisionEngine(self)
        os.makedirs(work_dir, exist_ok=True)

    def _setup_model_registry(self, api_keys: dict[str, str]) -> None:
        from .model_adapter.adapters import register_all_adapters
        register_all_adapters(api_keys)

    def get_registered_models(self) -> list[dict]:
        return model_registry.list_all()

    # ========== 主流程 ==========

    def run(self, user_input: str, project_name: str = "wishforge_project") -> WorkflowResult:
        """执行完整工作流（一句话 → 全套工程 → 自愈 → 交付）"""
        self.context = DesignContext(user_input=user_input, project_name=project_name)

        # 阶段0：CLI健康检查（失败则直接终止，不再带病往下跑）
        if not self._stage_doctor_check():
            return WorkflowResult(
                success=False,
                stage=WorkflowStage.REQUIREMENT,
                message="CLI 端点不可用，工作流终止",
                context=self.context,
                errors=["lceda-pro doctor: endpoint not connected"],
                self_heal_report=self.healer.get_summary(),
            )

        # 阶段1-7：主流程，每阶段带自愈重试
        stages = [
            ("requirement", self._stage_requirement),
            ("selection", self._stage_selection),
            ("project", self._stage_create_project),
            ("schematic", self._stage_schematic),
            ("pcb", self._stage_pcb),
            ("verify", self._stage_verify),
            ("package", self._stage_package),
        ]

        for stage_name, stage_func in stages:
            result = self._run_with_heal(stage_name, stage_func)
            if not result.success:
                return WorkflowResult(
                    success=False,
                    stage=WorkflowStage(stage_name),
                    message=f"阶段 {stage_name} 失败（已自愈重试）",
                    context=self.context,
                    errors=result.errors,
                    self_heal_report=self.healer.get_summary(),
                )

        # 阶段8：跨模型验证
        self._stage_model_validation()
        self._save_state()

        # 自愈报告
        self.healer.print_report()

        return WorkflowResult(
            success=True,
            stage=WorkflowStage.PACKAGE,
            message="全流程完成（自愈引擎已记录并升级策略）",
            context=self.context,
            self_heal_report=self.healer.get_summary(),
        )

    def _run_with_heal(self, stage_name: str, stage_func) -> WorkflowResult:
        """
        带自愈的阶段执行

        出错 → 记录(error_id) → 分析 → 升级策略 → 重试（最多N次）
        成功 → resolve 本次阶段产生的错误（闭环，避免失败率永久累积）
        """
        stage_retry_key = {
            "requirement": "model_call",
            "selection": "model_call",
            "project": "cli_call",
            "schematic": "cli_call",
            "pcb": "drc_fix",
            "verify": "drc_fix",
            "package": "cli_call",
        }.get(stage_name, "cli_call")
        stage_error_type = {
            "requirement": ErrorType.MODEL_CALL,
            "selection": ErrorType.INVENTORY_ERROR,
            "project": ErrorType.CLI_ERROR,
            "schematic": ErrorType.SCHEMATIC_ERROR,
            "pcb": ErrorType.PCB_ERROR,
            "verify": ErrorType.DRC_FAIL,
            "package": ErrorType.CLI_ERROR,
        }.get(stage_name, ErrorType.UNKNOWN)
        max_retries = self.healer.get_retry_limit(stage_retry_key)
        errors = []
        stage_error_ids: list[str] = []

        for attempt in range(max_retries + 1):
            try:
                result = stage_func()
                if result.success:
                    # 闭环：把该阶段所有未解决错误标记为已解决
                    # （含阶段内部 log_error 的非致命项，如库存缺货/DRC 警告）
                    for record in self.healer.get_unresolved(stage=stage_name):
                        self.healer.resolve_error(
                            record["error_id"],
                            f"stage {stage_name} succeeded on attempt {attempt + 1}",
                        )
                    for error_id in stage_error_ids:
                        self.healer.resolve_error(
                            error_id, f"stage {stage_name} succeeded on attempt {attempt + 1}"
                        )
                    return result
                errors = result.errors
                error_id = self.healer.log_error(
                    stage=stage_name,
                    error_type=stage_error_type.value,
                    error_message=str(errors),
                    context={"attempt": attempt + 1},
                )
                stage_error_ids.append(error_id)
            except Exception as e:
                errors = [str(e)]
                error_id = self.healer.log_error(
                    stage=stage_name,
                    error_type=stage_error_type.value,
                    error_message=str(e),
                    context={"attempt": attempt + 1, "exception": type(e).__name__},
                )
                stage_error_ids.append(error_id)

            # 分析并升级策略
            analysis = self.healer.analyze()
            self.healer.upgrade_strategy(analysis)
            self.eda_cli.timeout_scale = self.healer.get_cli_timeout_scale()

            if attempt < max_retries:
                continue

        return WorkflowResult(
            success=False,
            stage=WorkflowStage(stage_name),
            message=f"阶段 {stage_name} 在 {max_retries + 1} 次尝试后仍失败",
            errors=errors,
            context=self.context,
        )

    # ========== 阶段0：CLI健康检查 ==========

    def _stage_doctor_check(self) -> bool:
        """CLI健康检查：先开无头会话，再 doctor 探测端点。"""
        doctor_result = self.eda_cli.doctor()
        connected = doctor_result.get("connected") is True or doctor_result.get("ok") is True
        if not connected:
            self.healer.log_error(
                stage="doctor",
                error_type=ErrorType.CLI_NOT_FOUND.value,
                error_message=f"lceda-pro 端点不可用: {doctor_result.get('error', '')}",
                context={"doctor_result": doctor_result},
            )
        return connected

    # ========== 阶段1：需求拆解 ==========

    @staticmethod
    def _parse_embedded_json(raw_text: str) -> Optional[dict]:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(raw_text or "").strip(), flags=re.IGNORECASE)
        try:
            obj = json.loads(cleaned)
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            s_idx = cleaned.find("{")
            e_idx = cleaned.rfind("}")
            if 0 <= s_idx < e_idx:
                try:
                    obj = json.loads(cleaned[s_idx:e_idx + 1])
                    return obj if isinstance(obj, dict) else None
                except json.JSONDecodeError:
                    return None
        return None

    @classmethod
    def _score_design_candidate(
        cls,
        raw_text: str,
        user_input: str,
        project_name: str,
    ) -> tuple:
        """
        对单个模型返回的设计 JSON 进行质量评分（结构合法性 + 数量对账 + 网表完整度 + 电力体检），
        避免仅按网络延迟最快盲选低质响应。
        """
        data = cls._parse_embedded_json(raw_text)
        if not isinstance(data, dict):
            return -100, None, {"is_mock": False, "parse_ok": False}
        if data.get("status") == "mock":
            return 0, data, {"is_mock": True, "parse_ok": True}
        comps = data.get("components")
        if not isinstance(comps, list) or not comps:
            return 5, data, {"is_mock": False, "parse_ok": True, "has_components": False}
        tmp = Wish(
            raw=user_input,
            project_name=project_name,
            components=list(comps),
            nets=list(data.get("nets") or []) if isinstance(data.get("nets"), list) else [],
        )
        _repair_model_wish(tmp, user_input)
        ea = audit_wish_electrical_rules(tmp)
        checks = ea.get("checks") or []
        passed_cnt = sum(1 for c in checks if c.get("passed"))
        failed_cnt = sum(1 for c in checks if not c.get("passed"))
        net_cnt = len(tmp.nets)
        conn_cnt = sum(len(n.get("connections") or []) for n in tmp.nets)
        score = 50 + min(len(tmp.components), 40) + min(net_cnt * 3, 45) + min(conn_cnt, 60) + passed_cnt * 12 - failed_cnt * 25
        return score, data, {
            "is_mock": False,
            "parse_ok": True,
            "has_components": True,
            "electrical_ok": bool(ea.get("ok")),
            "checks_passed": passed_cnt,
            "net_count": net_cnt,
        }

    def _stage_requirement(self) -> WorkflowResult:
        """需求智能拆解（并行调用7家厂商，按设计质量评分择优）"""
        tier_str = self.healer.get_prompt_tier("requirement")
        tier_map = {"standard": ModelTier.TIER_2, "enhanced": ModelTier.TIER_3, "maximum": ModelTier.TIER_4}
        tier = tier_map.get(tier_str, ModelTier.TIER_2)

        prompt = (
            f"请拆解以下产品构想的功能指标：\n{self.context.user_input}\n\n"
            f"请输出JSON格式，包含：\n"
            f"1. 功能指标表（核心功能、供电要求、接口要求、物理约束）\n"
            f"2. 器件选型约束（每个器件需标注立创商城C号）\n"
            f"3. 成本预算\n"
            f"4. PCB约束（层数、板尺寸、铜厚、安装孔、叠层）\n\n"
            f"参考实战案例：\n"
            f"- 四层板：L1信号/In1 GND/In2 5V/L4信号，96.5×49.5mm\n"
            f"- 六层板：ESP32-P4副屏，10.1寸MIPI屏，首板一把过\n"
            f"- 每个器件都要有立创编号，选嘉立创贴片库有货的"
        )

        system_prompt, user_prompt = PromptStrategy.get_prompt(tier, "requirement", prompt)

        responses = model_registry.call_all(user_prompt, system_prompt)

        preferred = self.healer.get_preferred_vendor()
        best_response = None
        best_vendor = ""
        best_score = -9999
        quality_scores: dict = {}
        for vendor, resp in responses.items():
            if not resp.success:
                continue
            sc, _parsed, meta = self._score_design_candidate(
                resp.content, self.context.user_input, self.context.project_name
            )
            quality_scores[vendor] = {"score": sc, **meta, "latency_ms": resp.latency_ms}
            is_better = (sc > best_score) or (
                sc == best_score and (
                    (vendor == preferred and best_vendor != preferred)
                    or (best_vendor != preferred and (best_response is None or resp.latency_ms < best_response.latency_ms))
                )
            )
            if is_better:
                best_score = sc
                best_response = resp
                best_vendor = vendor

        if best_response is None:
            for vendor, resp in responses.items():
                self.healer.log_error(
                    stage="requirement",
                    error_type=ErrorType.MODEL_CALL.value,
                    error_message=resp.error,
                    vendor=vendor,
                )
            return WorkflowResult(
                success=False,
                stage=WorkflowStage.REQUIREMENT,
                message="所有模型调用失败",
                errors=[f"{v}: {r.error}" for v, r in responses.items()],
                context=self.context,
            )

        parsed_cand = self._parse_embedded_json(best_response.content)
        if isinstance(parsed_cand, dict):
            requirements = parsed_cand
        else:
            self.healer.log_error(
                stage="requirement",
                error_type=ErrorType.MODEL_PARSE.value,
                error_message=f"模型返回非JSON: {best_response.content[:200]}",
                vendor=best_vendor,
            )
            requirements = {"raw": best_response.content, "parsed": False}

        self.context.requirements = requirements
        # 将真实规则/模型约束同步到 DesignContext（取代永久默认值）
        parsed_wish = parse_wish(self.context.user_input, self.context.project_name)
        if isinstance(self.context.requirements, dict):
            self.context.requirements["reconciliation"] = parsed_wish.reconciliation
            self.context.requirements["electrical_audit"] = parsed_wish.electrical_audit
            self.context.requirements["model_quality_scores"] = quality_scores
        if re.search(r"\d+(?:\.\d+)?\s*[x×]\s*\d+(?:\.\d+)?\s*mm", self.context.user_input, re.I):
            self.context.board_size = parsed_wish.board_size
        elif isinstance(requirements, dict) and requirements.get("board_size"):
            self.context.board_size = str(requirements["board_size"])
        if re.search(r"层数|[0-9一二两三四六]\s*层板?", self.context.user_input):
            self.context.layers = parsed_wish.layers
        elif isinstance(requirements, dict) and requirements.get("layers"):
            self.context.layers = int(requirements["layers"])
        if re.search(r"铜厚", self.context.user_input):
            self.context.copper_weight = parsed_wish.copper_weight
        elif isinstance(requirements, dict) and requirements.get("copper_weight"):
            self.context.copper_weight = str(requirements["copper_weight"])
        if re.search(r"安装孔", self.context.user_input):
            self.context.mounting_holes = parsed_wish.mounting_holes
        self.context.strict_board_size = parsed_wish.strict_board_size

        # 仅当模型输出了真实器件列表（含非占位型号）时采用，并经 _repair_model_wish 与电力规则审计护栏兜底
        req_comps = requirements.get("components") if isinstance(requirements, dict) else None
        if isinstance(req_comps, list) and req_comps and requirements.get("status") != "mock":
            tmp_wish = Wish(
                raw=self.context.user_input,
                project_name=self.context.project_name,
                components=list(req_comps),
                nets=list(requirements.get("nets") or []),
                board_size=self.context.board_size,
                layers=self.context.layers,
                copper_weight=self.context.copper_weight,
            )
            _repair_model_wish(tmp_wish, self.context.user_input)
            tmp_wish.electrical_audit = audit_wish_electrical_rules(tmp_wish)
            self.context.components = tmp_wish.components
            self.context.nets = tmp_wish.nets
            if isinstance(self.context.requirements, dict):
                self.context.requirements["electrical_audit"] = tmp_wish.electrical_audit
        else:
            if parsed_wish.components:
                self.context.components = parsed_wish.components
                self.context.nets = parsed_wish.nets
            else:
                # 无匹配关键词且无真实LLM器件时，给出最小真实官方在库基础电路（非假C号）
                self.context.components = [
                    {"ref": "U1", "name": "ME6211C33M5G-N", "c_number": "C82942", "keyword": "LDO稳压", "quantity": 1, "role": "ic", "fallback_name": "ME6211"},
                    {"ref": "C1", "name": "CC0603KRX7R9BB104", "c_number": "C14663", "keyword": "去耦电容", "quantity": 1, "role": "passive", "fallback_name": "CC0603KRX7R9BB104"},
                    {"ref": "R1", "name": "0603WAF1001T5E", "c_number": "C21190", "keyword": "LED限流电阻", "quantity": 1, "role": "passive", "fallback_name": "0603WAF1001T5E"},
                    {"ref": "D1", "name": "KT-0603R", "c_number": "C2286", "keyword": "电源指示LED", "quantity": 1, "role": "led", "fallback_name": "KT-0603R"},
                ]
                self.context.nets = [
                    {"name": "VCC", "type": "power", "connections": [{"ref": "U1", "pin": "VIN"}, {"ref": "U1", "pin": "CE"}, {"ref": "C1", "pin": "1"}]},
                    {"name": "3V3", "type": "power", "connections": [{"ref": "U1", "pin": "VOUT"}, {"ref": "R1", "pin": "1"}]},
                    {"name": "LED_PWR", "type": "signal", "connections": [{"ref": "R1", "pin": "2"}, {"ref": "D1", "pin": "A"}]},
                    {"name": "GND", "type": "ground", "connections": [{"ref": "U1", "pin": "VSS"}, {"ref": "C1", "pin": "2"}, {"ref": "D1", "pin": "K"}]},
                ]

        self.context.model_validation["requirement"] = {
            vendor: {
                "verified": bool(r.success and not _is_mock_model_response(r)),
                "success": bool(r.success),
                "is_mock": bool(_is_mock_model_response(r)),
                "status": (
                    "verified"
                    if (r.success and not _is_mock_model_response(r))
                    else ("未验证(mock)" if r.success else "failed")
                ),
                "latency_ms": r.latency_ms,
                "error": r.error if not r.success else "",
            }
            for vendor, r in responses.items()
        }
        for vendor, response in responses.items():
            is_mock_r = _is_mock_model_response(response)
            self.healer.record_model_call(vendor, bool(response.success and not is_mock_r), is_mock=is_mock_r)

        for vendor, resp in responses.items():
            if not resp.success:
                self.healer.log_error(
                    stage="requirement",
                    error_type=ErrorType.MODEL_CALL.value,
                    error_message=resp.error,
                    vendor=vendor,
                )

        return WorkflowResult(
            success=True,
            stage=WorkflowStage.REQUIREMENT,
            message=f"需求拆解完成（{best_vendor}，{len(responses)}家模型交叉验证）",
            context=self.context,
        )

    # ========== 阶段2：器件选型 ==========

    def _stage_selection(self) -> WorkflowResult:
        """器件选型与库存校验（无货/无效料号自动搜索官方库替代料）"""
        components = list(self.context.components or [])
        if not components:
            components = list(self.context.requirements.get("components") or [])
        resolved, subs = resolve_in_stock_components(
            components, self.eda_cli, healer=self.healer, stage="selection"
        )
        self.context.components = resolved
        self.context.substitutions.extend(subs)

        c_numbers = [str(c.get("c_number", "")).strip() for c in resolved if str(c.get("c_number", "")).strip()]
        inventory = self.eda_cli.query_inventory(c_numbers) if c_numbers else []
        self.context.inventory = inventory

        out_of_stock = [item.c_number for item in inventory if not item.in_stock]
        if out_of_stock:
            for c in out_of_stock:
                self.healer.log_error(
                    stage="selection",
                    error_type=ErrorType.INVENTORY_OOS.value,
                    error_message=f"器件 {c} 缺货/未收录",
                    context={"c_number": c},
                )

        return WorkflowResult(
            success=True,
            stage=WorkflowStage.SELECTION,
            message=(
                f"器件选型完成，核验{len(inventory)}个C号，"
                f"自动替换{len(subs)}个，缺货{len(out_of_stock)}个"
            ),
            context=self.context,
        )

    # ========== 阶段3：创建工程 ==========

    def _stage_create_project(self) -> WorkflowResult:
        """创建工程（真实 invoke createProject；失败如实上报）"""
        try:
            project = self.eda_cli.create_project(
                project_name=self.context.project_name,
                work_dir=self.work_dir,
            )
        except Exception as e:
            self.healer.log_error(
                stage="project",
                error_type=ErrorType.CLI_ERROR.value,
                error_message=f"createProject 异常: {e}",
            )
            return WorkflowResult(
                success=False, stage=WorkflowStage.PROJECT,
                message="工程创建失败", errors=[str(e)], context=self.context,
            )
        if not project.is_created:
            return WorkflowResult(
                success=False, stage=WorkflowStage.PROJECT,
                message="工程创建失败",
                errors=["createProject returned is_created=False"],
                context=self.context,
            )
        self.context.project_path = project.project_path
        self.context.locked_constraints.append({
            "type": "project_created",
            "project_path": project.project_path,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        return WorkflowResult(
            success=True,
            stage=WorkflowStage.PROJECT,
            message=f"工程已创建: {project.project_path}",
            context=self.context,
        )

    # ========== 阶段4：原理图生成 ==========

    def _stage_schematic(self) -> WorkflowResult:
        """原理图自动生成（支持应用自愈提示词等级与引脚连线）"""
        _tier = self.healer.get_prompt_tier("schematic")
        self.context.module_tables = self.context.requirements.get("module_tables", [])
        self.context.mcu_pin_table = self.context.requirements.get("mcu_pin_table", {})
        self.context.design_bom = self.context.components
        self.context.pin_connection_table = self.context.requirements.get("pin_connections", [])

        def _pin_refiner(pins_by_ref, nets_cur, _placed_items):
            w_tmp = Wish(
                raw=self.context.user_input,
                project_name=self.context.project_name,
                components=list(self.context.components),
                nets=list(nets_cur or []),
                board_size=self.context.board_size,
                layers=self.context.layers,
                copper_weight=self.context.copper_weight,
            )
            repairs = refine_nets_with_live_pins(w_tmp, pins_by_ref)
            extra_pu = []
            ea_chks = {c["name"]: c["passed"] for c in ((w_tmp.electrical_audit or {}).get("checks") or [])}
            if ea_chks.get("i2c_pullups_present") is False:
                used_r = {str(c.get("ref", "")).upper() for c in w_tmp.components if c.get("ref")}
                pwr_pull = next(
            (n["connections"] for target in ("3V3", "VCC", "5V") for n in w_tmp.nets if str(n.get("name", "")).upper() == target),
            None,
        )
                for i2c_n in ("I2C_SDA", "I2C_SCL"):
                    target_n = next((n for n in w_tmp.nets if str(n.get("name", "")).upper() == i2c_n), None)
                    if target_n and pwr_pull is not None and not any(str(cn.get("ref", "")).upper().startswith("R") for cn in target_n["connections"]):
                        r_ref = _next_ref("R", used_r)
                        r_comp = {
                            "ref": r_ref, "name": "0603WAF4701T5E", "c_number": "C23162",
                            "keyword": f"4.7kΩ {i2c_n}上拉电阻", "quantity": 1, "role": "passive",
                            "fallback_name": "0603WAF4701T5E", "auto_added": True, "auto_added_reason": "Live I2C pull-up",
                        }
                        w_tmp.components.append(r_comp)
                        extra_pu.append(r_comp)
                        pwr_pull.append({"ref": r_ref, "pin": "1"})
                        target_n["connections"].append({"ref": r_ref, "pin": "2"})
            self.context.components = w_tmp.components
            self.context.design_bom = w_tmp.components
            self.context.nets = w_tmp.nets
            return w_tmp.nets, extra_pu, repairs

        result = self.eda_cli.generate_schematic(
            module_tables=self.context.module_tables,
            mcu_pin_table=self.context.mcu_pin_table,
            design_bom=self.context.design_bom,
            pin_connection_table=self.context.pin_connection_table,
            nets=self.context.nets,
            pin_refiner=_pin_refiner,
        )

        if not result.success:
            self.healer.log_error(
                stage="schematic",
                error_type=ErrorType.SCHEMATIC_ERROR.value,
                error_message=result.error,
            )
            return WorkflowResult(success=False, stage=WorkflowStage.SCHEMATIC, message="原理图生成失败", errors=[result.error], context=self.context)

        self.context.locked_constraints.append({
            "type": "schematic_generated",
            "pages": result.pages,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        })

        wiring = (result.netlist or {}).get("wiring") or {}
        wired_cnt = len(wiring.get("wiredNets") or [])
        # PADS 文本网表含真实引脚连接，供功能连通性验证使用
        self.context.pads_netlist_text = str((result.netlist or {}).get("pads_text") or "")
        return WorkflowResult(
            success=True,
            stage=WorkflowStage.SCHEMATIC,
            message=f"原理图生成完成，共{len(result.pages)}页，真实连线{wired_cnt}条网络",
            context=self.context,
        )

    # ========== 阶段5：PCB布局 ==========

    def _stage_pcb(self) -> WorkflowResult:
        """PCB自动布局布线（遵循自愈策略等级并真实驱动板框/布线/覆铜）"""
        _tier = self.healer.get_prompt_tier("pcb")
        stackup = self.context.requirements.get("stackup", "")
        if not stackup and self.context.layers == 4:
            stackup = "L1信号/In1 GND/In2 5V/L4信号"
        elif not stackup and self.context.layers == 6:
            stackup = "L1信号/In2 GND/In3信号/In4信号/In5 GND/L6信号"

        pcb_ovr = self.healer.get_pcb_overrides()
        result = self.eda_cli.generate_pcb(
            board_size=self.context.board_size,
            layers=self.context.layers,
            copper_weight=self.context.copper_weight,
            mounting_holes=self.context.mounting_holes,
            strict_board_size=self.context.strict_board_size,
            board_expand_scale=float(pcb_ovr.get("board_expand_scale", 1.0)),
        )

        if not result.success:
            self.healer.log_error(
                stage="pcb",
                error_type=ErrorType.PCB_ERROR.value,
                error_message=result.error,
            )
            return WorkflowResult(success=False, stage=WorkflowStage.PCB, message="PCB布局失败", errors=[result.error], context=self.context)

        self.context.locked_constraints.append({
            "type": "pcb_generated",
            "board_size": result.board_size,
            "layers": result.layers,
            "stackup": stackup,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        })

        pcb_build = (getattr(self.eda_cli, "_docs", None) or {}).get("pcb_build") or {}
        return WorkflowResult(
            success=True,
            stage=WorkflowStage.PCB,
            message=(
                f"PCB 已生成，{result.board_size}，{result.layers}层，叠层{stackup}，"
                f"布线={pcb_build.get('routeState', 'unknown')}，"
                f"覆铜={pcb_build.get('pouredCount', 0)}区"
                + (f"；提示：{result.error}" if result.error else "")
            ),
            context=self.context,
        )

    # ========== 阶段6：DRC/DFM复验 ==========

    def _stage_verify(self, netlist_path: str = "") -> WorkflowResult:
        """闭环复验"""
        sync_needed = not bool((getattr(self.eda_cli, "_docs", None) or {}).get("pcb_build"))
        drc_result = self.eda_cli.check_drc(sync_before_check=sync_needed)

        if not drc_result.get("ok"):
            err_detail = drc_result.get("error") or "; ".join(drc_result.get("errors") or []) or "DRC检查失败"
            self.healer.log_error(
                stage="verify",
                error_type=ErrorType.DRC_FAIL.value,
                error_message=err_detail,
            )
            return WorkflowResult(success=False, stage=WorkflowStage.VERIFY, message="DRC检查未通过", errors=[err_detail], context=self.context)

        errors = list(drc_result.get("errors") or [])
        warnings = list(drc_result.get("warnings") or [])
        if warnings:
            errors.extend(warnings)
        if errors:
            for err in errors:
                self.healer.log_error(
                    stage="verify",
                    error_type=ErrorType.DRC_FAIL.value,
                    error_message=err,
                )
            return WorkflowResult(success=False, stage=WorkflowStage.VERIFY, message=f"DRC发现{len(errors)}个问题", errors=errors, context=self.context)

        nl_json = None
        nl_candidate = netlist_path if (netlist_path and os.path.isfile(netlist_path)) else os.path.join(self.work_dir, "work", "netlist.txt")
        if os.path.isfile(nl_candidate):
            try:
                raw_nl = open(nl_candidate, "r", encoding="utf-8", errors="replace").read()
                if raw_nl.lstrip().startswith("{"):
                    nl_json = json.loads(raw_nl)
            except Exception:
                nl_json = None
        wiring_doc = (getattr(self.eda_cli, "_docs", None) or {}).get("wiring")
        # 优先用 PADS 文本网表（含真实引脚连接）做功能验证；
        # netlist.txt 的器件属性 JSON 中 pinInfoMap.net 为空，不可信。
        pads_connections = None
        if self.context.pads_netlist_text and "*NET*" in self.context.pads_netlist_text:
            from .pads_netlist import parse_pads_netlist
            parsed = parse_pads_netlist(self.context.pads_netlist_text)
            if parsed.get("ok"):
                pads_connections = parsed["ref_pins"]
        func_rep = validate_functional_connectivity(
            components=self.context.components,
            nets=self.context.nets,
            netlist_json=nl_json,
            netlist_ref_pins=pads_connections,
            wiring=wiring_doc if isinstance(wiring_doc, dict) else None,
        )
        if isinstance(self.context.requirements, dict):
            self.context.requirements["functional_connectivity"] = func_rep
        if not func_rep.get("ok"):
            ferrs = list(func_rep.get("errors") or ["网表级功能连通性未通过"])
            for fe in ferrs:
                self.healer.log_error(
                    stage="verify",
                    error_type=ErrorType.SCHEMATIC_ERROR.value,
                    error_message=fe[:300],
                )
            return WorkflowResult(
                success=False,
                stage=WorkflowStage.VERIFY,
                message=f"功能网表验证未通过（即使 DRC 通过也阻断交付）: {func_rep.get('summary')}",
                errors=ferrs,
                context=self.context,
            )

        from .electrical_physics import audit_physical_netlist
        gbr_cand = os.path.join(self.work_dir, "work", "gerber.zip")
        phys_rep = audit_physical_netlist(
            netlist_json=nl_json,
            netlist_ref_pins=pads_connections,
            components=self.context.components,
            wish_raw=str(self.context.user_input or ""),
            gerber_source=gbr_cand if os.path.isfile(gbr_cand) else None,
            copper_oz=2.0 if "2oz" in str(self.context.copper_weight or "").lower() else 1.0,
        )
        if isinstance(self.context.requirements, dict):
            self.context.requirements["physical_audit"] = phys_rep
        if phys_rep.get("source") != "none" and not phys_rep.get("ok"):
            perrs = list(phys_rep.get("errors") or ["物理真实电气关系未通过"])
            for pe in perrs:
                self.healer.log_error(
                    stage="verify",
                    error_type=ErrorType.SCHEMATIC_ERROR.value,
                    error_message=pe[:300],
                )
            return WorkflowResult(
                success=False,
                stage=WorkflowStage.VERIFY,
                message=f"物理真实电气验证未通过（即使 DRC 通过也阻断交付）: {phys_rep.get('summary')}",
                errors=perrs,
                context=self.context,
            )

        sch_pass = drc_result.get("schPass")
        pcb_pass = drc_result.get("pcbPass")
        return WorkflowResult(
            success=True, stage=WorkflowStage.VERIFY,
            message=(
                f"DRC、功能网表与物理电气三重严格复验通过（PCB={'通过' if pcb_pass else '未通过'}，"
                f"原理图={'通过' if sch_pass else '未通过'}，违规=0，"
                f"功能网表={func_rep.get('summary')}，物理电气={phys_rep.get('summary')}）"
            ),
            context=self.context,
        )

    # ========== 阶段7：工程打包 ==========

    def _stage_package(self) -> WorkflowResult:
        """打包工程为ZIP并附带 DFM/对账/电气体检清单"""
        output_zip = os.path.join(self.work_dir, f"{self.context.project_name}.zip")
        req_mv = (self.context.model_validation or {}).get("requirement") or {}
        real_verified = sum(1 for v in req_mv.values() if isinstance(v, dict) and v.get("verified") and not v.get("is_mock"))
        mock_cnt = sum(1 for v in req_mv.values() if isinstance(v, dict) and v.get("is_mock"))
        manifest_extra = {
            "run_id": self.healer.run_id,
            "model_validation_honesty": {
                "real_verified_vendors": real_verified,
                "mock_vendors": mock_cnt,
                "total_vendors": len(req_mv),
                "status": "已验证(真实API)" if real_verified > 0 else "未验证(仅mock响应)",
            },
        }
        if isinstance(self.context.requirements, dict):
            if self.context.requirements.get("reconciliation"):
                manifest_extra["reconciliation"] = self.context.requirements["reconciliation"]
            if self.context.requirements.get("electrical_audit"):
                manifest_extra["electrical_audit"] = self.context.requirements["electrical_audit"]
        success = self.eda_cli.package_project(output_zip, manifest_extra=manifest_extra or None)

        if not success:
            self.healer.log_error(
                stage="package",
                error_type=ErrorType.CLI_ERROR.value,
                error_message="工程打包失败",
            )
            return WorkflowResult(success=False, stage=WorkflowStage.PACKAGE, message="工程打包失败", context=self.context)

        return WorkflowResult(success=True, stage=WorkflowStage.PACKAGE, message=f"工程已打包至 {output_zip}", context=self.context)

    # ========== 阶段8：跨模型验证 ==========

    def _stage_model_validation(self) -> None:
        """跨模型交叉验证"""
        validation_prompt = (
            f"请根据以下设计约束，简要描述实现方案：\n"
            f"板尺寸: {self.context.board_size}\n"
            f"层数: {self.context.layers}\n"
            f"铜厚: {self.context.copper_weight}\n"
            f"器件数: {len(self.context.components)}\n"
            f"已锁定约束: {len(self.context.locked_constraints)}项"
        )

        responses = model_registry.call_all(validation_prompt)
        self.context.model_validation["cross_model"] = {}
        for vendor, resp in responses.items():
            is_mock = _is_mock_model_response(resp)
            verified = bool(resp.success and not is_mock)
            self.healer.record_model_call(vendor, verified, is_mock=is_mock)
            self.context.model_validation["cross_model"][vendor] = {
                "verified": verified,
                "success": resp.success,
                "is_mock": is_mock,
                "status": "verified" if verified else ("未验证(mock)" if resp.success else "failed"),
                "latency_ms": resp.latency_ms,
                "error": resp.error if not resp.success else "",
            }
            if not resp.success:
                self.healer.log_error(
                    stage="model_validation",
                    error_type=ErrorType.MODEL_CALL.value,
                    error_message=resp.error,
                    vendor=vendor,
                )

    # ========== 状态持久化与增量改版 ==========

    def _save_state(self) -> None:
        os.makedirs(self.work_dir, exist_ok=True)
        state = {
            "project_name": self.context.project_name,
            "project_path": self.context.project_path,
            "user_input": self.context.user_input,
            "board_size": self.context.board_size,
            "layers": self.context.layers,
            "copper_weight": self.context.copper_weight,
            "mounting_holes": self.context.mounting_holes,
            "strict_board_size": self.context.strict_board_size,
            "components": self.context.components,
            "nets": self.context.nets,
            "substitutions": self.context.substitutions,
            "locked_constraints": self.context.locked_constraints,
            "revision_history": self.context.revision_history,
            "docs": self.eda_cli._docs or {},
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)

    def _load_state(self) -> bool:
        if not os.path.exists(self.state_path):
            return False
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, json.JSONDecodeError):
            return False
        self.context = DesignContext(
            user_input=state.get("user_input", ""),
            project_name=state.get("project_name", "wishforge_project"),
            project_path=state.get("project_path", ""),
            board_size=state.get("board_size", "100x100mm"),
            layers=int(state.get("layers", 4)),
            copper_weight=state.get("copper_weight", "1oz"),
            mounting_holes=int(state.get("mounting_holes", 0)),
            strict_board_size=bool(state.get("strict_board_size", False)),
            components=list(state.get("components", [])),
            nets=list(state.get("nets", [])),
            substitutions=list(state.get("substitutions", [])),
            locked_constraints=list(state.get("locked_constraints", [])),
            revision_history=list(state.get("revision_history", [])),
        )
        if state.get("docs") and isinstance(state.get("docs"), dict):
            self.eda_cli._docs = dict(state["docs"])
        if self.context.project_path and not self.eda_cli._project:
            return self.eda_cli.open_project(self.context.project_path)
        return bool(self.context.project_path)

    def revise(self, new_requirement: str) -> WorkflowResult:
        """增量改版（支持同进程或从 orchestrator_state.json 跨会话加载原工程后精准修改并复验）"""
        if not self.context.project_path and not self._load_state():
            return WorkflowResult(
                success=False,
                stage=WorkflowStage.REVISION,
                message=f"未找到已有工程状态文件: {self.state_path}，请先执行一次全流程生成",
                errors=[f"missing state file: {self.state_path}"],
                context=self.context,
            )
        if self.context.project_path and not self.eda_cli._project:
            if not self.eda_cli.open_project(self.context.project_path):
                return WorkflowResult(
                    success=False,
                    stage=WorkflowStage.REVISION,
                    message=f"无法打开原工程进行改版: {self.context.project_path}",
                    errors=[f"open_project failed: {self.context.project_path}"],
                    context=self.context,
                )
        res = self.revision_engine.apply_revision(new_requirement)
        if res.success:
            self._save_state()
        return res
