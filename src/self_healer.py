"""
WishForge 自愈引擎 — 错误日志 + 模式分析 + 策略升级

核心理念：每出一个错，保留问题，不断更新。
- 记录每个错误的完整上下文（阶段、类型、消息、尝试次数）
- 分析错误模式（哪个阶段最容易出错、哪个模型效果最好、哪种提示词策略有效）
- 自动升级策略（失败阶段加大约束、切换模型、调整提示词）
- 持久化错误日志，跨会话积累经验
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Optional


class ErrorType(Enum):
    """错误类型"""
    MODEL_CALL = "model_call"          # 模型调用失败
    MODEL_PARSE = "model_parse"        # 模型返回解析失败
    CLI_NOT_FOUND = "cli_not_found"    # CLI未找到
    CLI_TIMEOUT = "cli_timeout"        # CLI超时
    CLI_ERROR = "cli_error"            # CLI返回错误
    DRC_FAIL = "drc_fail"              # DRC未通过
    INVENTORY_OOS = "inventory_oos"    # 库存缺货
    SCHEMATIC_ERROR = "schematic_error"  # 原理图错误
    PCB_ERROR = "pcb_error"            # PCB错误
    REVISION_FAIL = "revision_fail"   # 改版失败
    UNKNOWN = "unknown"


@dataclass
class ErrorRecord:
    """错误记录"""
    error_id: str
    timestamp: str
    stage: str                    # 工作流阶段
    error_type: str               # 错误类型
    error_message: str            # 错误消息
    vendor: str = ""             # 调用的模型厂商
    model_name: str = ""          # 模型名称
    prompt_hash: str = ""        # 提示词哈希（用于关联同类错误）
    retry_count: int = 0         # 重试次数
    resolved: bool = False       # 是否已解决
    resolution: str = ""         # 解决方式
    run_id: str = ""             # 单次运行批次 ID（避免跨次运行日志混为一谈）
    context: dict = field(default_factory=dict)  # 上下文信息


@dataclass
class PatternAnalysis:
    """模式分析结果"""
    stage_failure_rate: dict = field(default_factory=dict)    # 各阶段失败率
    vendor_success_rate: dict = field(default_factory=dict)  # 各厂商成功率
    error_type_distribution: dict = field(default_factory=dict)  # 错误类型分布
    top_errors: list = field(default_factory=list)           # 最高频错误
    strategy_suggestions: list = field(default_factory=list)  # 策略升级建议


class SelfHealer:
    """
    自愈引擎
    
    1. 记录每个错误（持久化到 logs/error_log.json）
    2. 分析错误模式（哪个阶段/厂商/类型最容易出错）
    3. 自动升级策略（加大约束、切换模型、调整提示词）
    4. 跨会话积累经验（日志只增不删，持续学习）
    """

    def __init__(self, log_dir: str = "./logs", run_id: str = ""):
        self.log_dir = log_dir
        self.run_id = run_id or f"run_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self.log_file = os.path.join(log_dir, "error_log.json")
        self.strategy_file = os.path.join(log_dir, "strategy.json")
        self._records: list[ErrorRecord] = []
        self._strategy: dict = self._load_strategy()
        # 厂商调用结果单独记录，严格区分真实调用（real_success/real_fail）与模拟调用（mock_calls）
        self._vendor_calls: dict[str, dict] = {}
        self._vendor_calls_file = os.path.join(log_dir, "vendor_calls.json")
        os.makedirs(log_dir, exist_ok=True)
        self._load_log()
        self._load_vendor_calls()

    # 允许的提示词阶段白名单（防止 doctor/selection/verify 污染策略）
    PROMPT_STAGES = {"requirement", "schematic", "pcb", "revision"}

    @staticmethod
    def _normalize_vendor_entry(raw: dict) -> dict:
        if not isinstance(raw, dict):
            return {
                "real_success": 0, "real_fail": 0, "mock_calls": 0,
                "success": 0, "fail": 0, "is_mock_only": False, "last_run_id": "",
            }
        # 兼容历史旧格式（缺少 real_success 字段时不把历史未标记记录误算成真实调用）
        if "real_success" in raw or "mock_calls" in raw:
            rs = int(raw.get("real_success", 0) or 0)
            rf = int(raw.get("real_fail", 0) or 0)
            mc = int(raw.get("mock_calls", 0) or 0)
            return {
                "real_success": rs,
                "real_fail": rf,
                "mock_calls": mc,
                "success": rs,
                "fail": rf,
                "is_mock_only": bool(mc > 0 and (rs + rf) == 0),
                "last_run_id": str(raw.get("last_run_id", "")),
            }
        legacy_s = int(raw.get("success", 0) or 0)
        legacy_f = int(raw.get("fail", 0) or 0)
        return {
            "real_success": 0,
            "real_fail": 0,
            "mock_calls": 0,
            "legacy_unclassified_success": legacy_s,
            "legacy_unclassified_fail": legacy_f,
            "success": 0,
            "fail": 0,
            "is_mock_only": False,
            "last_run_id": "",
        }

    def _load_vendor_calls(self) -> None:
        if os.path.exists(self._vendor_calls_file):
            try:
                with open(self._vendor_calls_file, "r", encoding="utf-8") as f:
                    raw_map = json.load(f)
                if isinstance(raw_map, dict):
                    self._vendor_calls = {
                        k: self._normalize_vendor_entry(v)
                        for k, v in raw_map.items()
                        if isinstance(v, dict)
                    }
            except (json.JSONDecodeError, OSError) as e:
                print(f"[SelfHealer] 加载厂商调用记录失败 {self._vendor_calls_file}: {e}", file=sys.stderr)
                self._vendor_calls = {}

    def _save_vendor_calls(self) -> None:
        with open(self._vendor_calls_file, "w", encoding="utf-8") as f:
            json.dump(self._vendor_calls, f, ensure_ascii=False, indent=2)

    def record_model_call(self, vendor: str, success: bool, is_mock: bool = False) -> None:
        """记录一次模型调用结果：严格区分真实 API 调用与 mock 调用（mock 永不计入真实成功数）。"""
        if not vendor:
            return
        entry = self._vendor_calls.setdefault(vendor, self._normalize_vendor_entry({}))
        if is_mock:
            entry["mock_calls"] = int(entry.get("mock_calls", 0)) + 1
        else:
            if success:
                entry["real_success"] = int(entry.get("real_success", 0)) + 1
            else:
                entry["real_fail"] = int(entry.get("real_fail", 0)) + 1
        entry["success"] = int(entry.get("real_success", 0))
        entry["fail"] = int(entry.get("real_fail", 0))
        entry["is_mock_only"] = bool(entry.get("mock_calls", 0) > 0 and (entry["success"] + entry["fail"]) == 0)
        entry["last_run_id"] = self.run_id
        self._save_vendor_calls()

    # ========== 日志管理 ==========

    def _load_log(self) -> None:
        """加载历史错误日志"""
        if os.path.exists(self.log_file):
            try:
                with open(self.log_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    valid_fields = set(ErrorRecord.__dataclass_fields__.keys())
                    self._records = [
                        ErrorRecord(**{k: v for k, v in r.items() if k in valid_fields})
                        for r in data.get("records", [])
                        if isinstance(r, dict)
                    ]
            except (json.JSONDecodeError, KeyError) as e:
                print(f"[SelfHealer] 加载错误日志失败 {self.log_file}: {e}", file=sys.stderr)
                self._records = []

    def _save_log(self) -> None:
        """保存错误日志（只增不删）"""
        data = {
            "last_run_id": self.run_id,
            "total_errors": len(self._records),
            "resolved_errors": sum(1 for r in self._records if r.resolved),
            "last_updated": time.strftime("%Y-%m-%d %H:%M:%S"),
            "records": [asdict(r) for r in self._records],
        }
        with open(self.log_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def _load_strategy(self) -> dict:
        """加载策略配置；清理历史污染的非提示词阶段键。"""
        default = self._default_strategy()
        if os.path.exists(self.strategy_file):
            try:
                with open(self.strategy_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                allowed = default["prompt_strategy"]
                existing = loaded.get("prompt_strategy", {})
                # 只保留白名单阶段，缺失的用默认值补齐
                loaded["prompt_strategy"] = {
                    k: existing.get(k, v) for k, v in allowed.items()
                }
                for key, value in default.items():
                    loaded.setdefault(key, value)
                return loaded
            except (json.JSONDecodeError, KeyError) as e:
                print(f"[SelfHealer] 加载策略配置失败 {self.strategy_file}: {e}", file=sys.stderr)
        return default

    def _default_strategy(self) -> dict:
        """默认策略"""
        return {
            "prompt_strategy": {
                "requirement": "standard",    # standard / enhanced / maximum
                "schematic": "standard",
                "pcb": "standard",
                "revision": "standard",
            },
            "preferred_vendor": "",           # 优先使用的模型厂商
            "vendor_fallback_order": [],     # 厂商回退顺序
            "retry_limits": {
                "model_call": 3,              # 模型调用最大重试
                "cli_call": 2,                # CLI调用最大重试
                "drc_fix": 2,                 # DRC修复最大重试
            },
            "constraint_tightening": {        # 约束收紧规则
                "after_model_parse_fail": True,   # 模型解析失败后收紧提示词
                "after_drc_fail": True,            # DRC失败后收紧PCB约束
                "after_cli_timeout": True,          # CLI超时后增加超时时间
            },
            "pcb_tuning": {
                "board_expand_scale": 1.0,         # DRC频繁失败时自动扩框冗余倍率
                "clearance_relax_steps": 0,        # 已升级扩展步数
            },
            "cli_timeout_scale": 1.0,              # CLI超时自动倍增系数
            "model_experience": {},            # 各模型历史表现
        }

    def _save_strategy(self) -> None:
        """保存策略配置"""
        with open(self.strategy_file, "w", encoding="utf-8") as f:
            json.dump(self._strategy, f, ensure_ascii=False, indent=2)

    # ========== 错误记录 ==========

    def log_error(
        self,
        stage: str,
        error_type: str,
        error_message: str,
        vendor: str = "",
        model_name: str = "",
        context: dict = None,
    ) -> str:
        """
        记录一个错误
        
        Args:
            stage: 工作流阶段
            error_type: 错误类型
            error_message: 错误消息
            vendor: 模型厂商
            model_name: 模型名称
            context: 上下文信息
        
        Returns:
            错误ID
        """
        error_id = f"err_{len(self._records) + 1:04d}_{int(time.time())}"
        record = ErrorRecord(
            error_id=error_id,
            timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
            stage=stage,
            error_type=error_type,
            error_message=error_message,
            vendor=vendor,
            model_name=model_name,
            retry_count=0,
            resolved=False,
            run_id=self.run_id,
            context=context or {},
        )
        self._records.append(record)
        self._save_log()
        return error_id

    def resolve_error(self, error_id: str, resolution: str) -> bool:
        """标记错误已解决"""
        for record in self._records:
            if record.error_id == error_id:
                record.resolved = True
                record.resolution = resolution
                self._save_log()
                return True
        return False

    def increment_retry(self, error_id: str) -> int:
        """增加重试计数"""
        for record in self._records:
            if record.error_id == error_id:
                record.retry_count += 1
                self._save_log()
                return record.retry_count
        return 0

    # ========== 模式分析 ==========

    def analyze(self) -> PatternAnalysis:
        """
        分析错误模式
        
        Returns:
            PatternAnalysis 包含失败率、厂商表现、策略建议
        """
        analysis = PatternAnalysis()

        # 各阶段失败率
        stage_counts = Counter(r.stage for r in self._records if not r.resolved)
        stage_totals = Counter(r.stage for r in self._records)
        for stage in stage_totals:
            failed = stage_counts.get(stage, 0)
            analysis.stage_failure_rate[stage] = {
                "failed": failed,
                "total": stage_totals[stage],
                "rate": round(failed / stage_totals[stage], 2) if stage_totals[stage] > 0 else 0,
            }

        # 各厂商成功率：仅统计真实 API 调用，mock 调用单独列示绝不混入成功率
        vendor_results = defaultdict(lambda: {"success": 0, "fail": 0, "mock_calls": 0})
        if self._vendor_calls:
            for vendor, counts in self._vendor_calls.items():
                vendor_results[vendor]["success"] = int(counts.get("real_success", 0) or 0)
                vendor_results[vendor]["fail"] = int(counts.get("real_fail", 0) or 0)
                vendor_results[vendor]["mock_calls"] = int(counts.get("mock_calls", 0) or 0)
        else:
            for record in self._records:
                if record.vendor:
                    if record.resolved:
                        vendor_results[record.vendor]["success"] += 1
                    else:
                        vendor_results[record.vendor]["fail"] += 1
        for vendor, counts in vendor_results.items():
            total = counts["success"] + counts["fail"]
            analysis.vendor_success_rate[vendor] = {
                "success": counts["success"],
                "fail": counts["fail"],
                "mock_calls": counts["mock_calls"],
                "is_mock_only": bool(counts["mock_calls"] > 0 and total == 0),
                "rate": round(counts["success"] / total, 2) if total > 0 else 0,
            }

        # 错误类型分布
        analysis.error_type_distribution = dict(
            Counter(r.error_type for r in self._records)
        )

        # 最高频错误
        error_messages = Counter(r.error_message for r in self._records)
        analysis.top_errors = [
            {"message": msg, "count": count}
            for msg, count in error_messages.most_common(10)
        ]

        # 策略升级建议
        analysis.strategy_suggestions = self._generate_suggestions(analysis)

        return analysis

    def _generate_suggestions(self, analysis: PatternAnalysis) -> list[str]:
        """根据分析结果生成策略升级建议"""
        suggestions = []

        # 阶段失败率高 → 加大该阶段提示词约束（仅提示词阶段）
        for stage, info in analysis.stage_failure_rate.items():
            if stage not in self.PROMPT_STAGES:
                continue
            if info["rate"] > 0.5:
                suggestions.append(
                    f"阶段 '{stage}' 失败率 {info['rate']:.0%}，建议将提示词策略升级为 enhanced"
                )

        # 找出最佳厂商
        if analysis.vendor_success_rate:
            best_vendor = max(
                analysis.vendor_success_rate.items(),
                key=lambda x: x[1]["rate"]
            )
            if best_vendor[1]["success"] > 0:
                suggestions.append(
                    f"厂商 '{best_vendor[0]}' 成功率最高 ({best_vendor[1]['rate']:.0%})，建议设为首选"
                )

        # DRC频繁失败 → 收紧PCB约束
        drc_fails = analysis.error_type_distribution.get("drc_fail", 0)
        if drc_fails > 3:
            suggestions.append(
                f"DRC失败 {drc_fails} 次，建议收紧PCB约束：增加间距裕量、降低线宽要求"
            )

        # CLI超时频繁 → 增加超时时间
        cli_timeouts = analysis.error_type_distribution.get("cli_timeout", 0)
        if cli_timeouts > 2:
            suggestions.append(
                f"CLI超时 {cli_timeouts} 次，建议增加超时时间至 300s"
            )

        # 模型解析失败频繁 → 要求模型输出更简单的格式
        parse_fails = analysis.error_type_distribution.get("model_parse", 0)
        if parse_fails > 2:
            suggestions.append(
                f"模型解析失败 {parse_fails} 次，建议要求模型输出纯JSON而非markdown代码块"
            )

        return suggestions

    # ========== 策略升级 ==========

    def upgrade_strategy(self, analysis: PatternAnalysis) -> dict:
        """
        根据分析结果自动升级策略
        
        Returns:
            更新后的策略配置
        """
        changed = False

        # 阶段失败率高 → 升级提示词策略；全部历史错误闭环归零后逐步回退至 standard
        for stage, info in analysis.stage_failure_rate.items():
            if stage not in self.PROMPT_STAGES:
                continue
            current = self._strategy["prompt_strategy"].get(stage, "standard")
            if info["rate"] > 0.5:
                if current == "standard":
                    self._strategy["prompt_strategy"][stage] = "enhanced"
                    changed = True
                elif current == "enhanced":
                    self._strategy["prompt_strategy"][stage] = "maximum"
                    changed = True
            elif info["rate"] == 0.0 and info["total"] >= 3:
                if current == "maximum":
                    self._strategy["prompt_strategy"][stage] = "enhanced"
                    changed = True
                elif current == "enhanced":
                    self._strategy["prompt_strategy"][stage] = "standard"
                    changed = True

        # 设置最佳厂商为首选
        if analysis.vendor_success_rate:
            best_vendor = max(
                analysis.vendor_success_rate.items(),
                key=lambda x: x[1]["rate"]
            )
            if best_vendor[1]["success"] >= 3 and self._strategy["preferred_vendor"] != best_vendor[0]:
                self._strategy["preferred_vendor"] = best_vendor[0]
                changed = True

        # 真实动态参数闭环调节（DRC失败 -> 适度扩框冗余；清零后逐步回落至 1.0，避免永久虚增板框）
        unresolved_drc = sum(1 for r in self._records if not r.resolved and r.error_type == "drc_fail")
        tuning = self._strategy.setdefault("pcb_tuning", {"board_expand_scale": 1.0, "clearance_relax_steps": 0})
        cur_scale = float(tuning.get("board_expand_scale", 1.0) or 1.0)
        if unresolved_drc > 0 and self.should_tighten_constraint("after_drc_fail"):
            if cur_scale < 1.15:
                tuning["board_expand_scale"] = round(min(1.15, cur_scale + 0.05), 2)
                tuning["clearance_relax_steps"] = int(tuning.get("clearance_relax_steps", 0)) + 1
                changed = True
        elif unresolved_drc == 0 and (cur_scale > 1.0 or int(tuning.get("clearance_relax_steps", 0)) > 0):
            tuning["board_expand_scale"] = round(max(1.0, cur_scale - 0.05), 2)
            tuning["clearance_relax_steps"] = max(0, int(tuning.get("clearance_relax_steps", 0)) - 1)
            changed = True

        unresolved_timeout = sum(1 for r in self._records if not r.resolved and r.error_type == "cli_timeout")
        cur_ts = float(self._strategy.get("cli_timeout_scale", 1.0) or 1.0)
        if unresolved_timeout > 0 and self.should_tighten_constraint("after_cli_timeout"):
            if cur_ts < 1.8:
                self._strategy["cli_timeout_scale"] = round(min(1.8, cur_ts + 0.25), 2)
                changed = True
        elif unresolved_timeout == 0 and cur_ts > 1.0:
            self._strategy["cli_timeout_scale"] = round(max(1.0, cur_ts - 0.25), 2)
            changed = True

        if changed:
            self._save_strategy()

        return self._strategy

    def get_pcb_overrides(self) -> dict:
        """返回生效中的自愈 PCB 调节参数，传入 build_pcb 实操。"""
        return dict(self._strategy.get("pcb_tuning") or {"board_expand_scale": 1.0, "clearance_relax_steps": 0})

    def get_cli_timeout_scale(self) -> float:
        """返回生效中的 CLI 超时放大系数。"""
        return float(self._strategy.get("cli_timeout_scale", 1.0) or 1.0)

    def get_prompt_tier(self, stage: str) -> str:
        """获取指定阶段的提示词策略等级"""
        return self._strategy["prompt_strategy"].get(stage, "standard")

    def get_preferred_vendor(self) -> str:
        """获取首选模型厂商"""
        return self._strategy["preferred_vendor"]

    def get_retry_limit(self, error_type: str) -> int:
        """获取指定错误类型的重试上限"""
        return self._strategy["retry_limits"].get(error_type, 3)

    def should_tighten_constraint(self, trigger: str) -> bool:
        """判断是否需要收紧约束"""
        return self._strategy["constraint_tightening"].get(trigger, False)

    # ========== 报告 ==========

    def get_summary(self) -> dict:
        """获取错误日志与厂商真/伪调用摘要"""
        real_total = sum(int(v.get("real_success", 0)) + int(v.get("real_fail", 0)) for v in self._vendor_calls.values())
        real_ok = sum(int(v.get("real_success", 0)) for v in self._vendor_calls.values())
        mock_total = sum(int(v.get("mock_calls", 0)) for v in self._vendor_calls.values())
        return {
            "run_id": self.run_id,
            "total_errors": len(self._records),
            "run_errors": sum(1 for r in self._records if r.run_id == self.run_id),
            "resolved": sum(1 for r in self._records if r.resolved),
            "unresolved": sum(1 for r in self._records if not r.resolved),
            "vendor_calls_summary": {
                "real_total": real_total,
                "real_success": real_ok,
                "mock_calls": mock_total,
                "has_real_verification": real_ok > 0,
            },
            "current_strategy": self._strategy,
        }

    def get_recent_errors(self, n: int = 10) -> list[dict]:
        """获取最近n条错误"""
        return [asdict(r) for r in self._records[-n:]]

    def get_unresolved(self, stage: str = "") -> list[dict]:
        """获取未解决错误（可按阶段过滤），用于成功后闭环。"""
        return [
            asdict(r) for r in self._records
            if not r.resolved and (not stage or r.stage == stage)
        ]

    def print_report(self) -> None:
        """打印错误分析报告"""
        analysis = self.analyze()
        summary = self.get_summary()

        print("\n" + "=" * 60)
        print("WishForge 自愈引擎报告 / Self-Healer Report")
        print("=" * 60)
        print(f"总错误数: {summary['total_errors']}")
        print(f"已解决: {summary['resolved']}")
        print(f"未解决: {summary['unresolved']}")
        print()

        if analysis.stage_failure_rate:
            print("各阶段失败率:")
            for stage, info in analysis.stage_failure_rate.items():
                print(f"  {stage}: {info['rate']:.0%} ({info['failed']}/{info['total']})")
            print()

        if analysis.vendor_success_rate:
            print("各厂商调用统计（仅真实 API 计入成功率，mock 单独标出）:")
            for vendor, info in analysis.vendor_success_rate.items():
                mc = info.get("mock_calls", 0)
                if info.get("is_mock_only"):
                    print(f"  {vendor}: 未验证 (0 真实调用 / {mc} mock)")
                else:
                    print(f"  {vendor}: {info['rate']:.0%} ({info['success']}真实成功/{info['fail']}真实失败, {mc} mock)")
            print()

        if analysis.error_type_distribution:
            print("错误类型分布:")
            for etype, count in analysis.error_type_distribution.items():
                print(f"  {etype}: {count}次")
            print()

        if analysis.strategy_suggestions:
            print("策略升级建议:")
            for suggestion in analysis.strategy_suggestions:
                print(f"  → {suggestion}")
            print()

        print("当前策略:")
        print(f"  提示词策略: {self._strategy['prompt_strategy']}")
        print(f"  首选厂商: {self._strategy['preferred_vendor'] or '(未设置)'}")
        print(f"  重试限制: {self._strategy['retry_limits']}")
        print("=" * 60)
