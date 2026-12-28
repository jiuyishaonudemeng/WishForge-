"""
WishForge 模型统一接口层

定义所有模型适配器的统一抽象接口，支持7家主流云端模型厂商并行调度与热切换。
模型越强，提示词越精简；模型越弱，加大约束补偿。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class ModelTier(Enum):
    """模型智力分级，用于决定提示词策略"""
    TIER_1 = "tier_1"  # 顶级模型（GPT-5, Claude Opus）— 精简提示词
    TIER_2 = "tier_2"  # 强模型（GPT-4o, Claude Sonnet, Gemini Pro）— 标准提示词
    TIER_3 = "tier_3"  # 中等模型（DeepSeek, Qwen, GLM）— 加强约束
    TIER_4 = "tier_4"  # 轻量/小参数模型（经济型/小尺寸推理）— 最大约束+逐步引导


@dataclass
class ModelConfig:
    """模型配置"""
    vendor: str           # 厂商名称
    model_name: str       # 模型名称
    model_version: str    # 模型版本
    tier: ModelTier       # 智力分级
    api_key: str = ""     # API密钥（不提交到仓库）
    base_url: str = ""    # API基础URL


@dataclass
class ModelResponse:
    """模型返回结果"""
    success: bool
    content: str = ""
    error: str = ""
    tokens_used: int = 0
    latency_ms: int = 0
    is_mock: bool = False


class ModelAdapter(ABC):
    """
    模型适配器统一接口
    
    所有7家厂商的适配器都必须实现此接口。
    新增厂商只需继承此类并实现 generate 方法。
    """

    @abstractmethod
    def generate(self, prompt: str, system_prompt: str = "", **kwargs) -> ModelResponse:
        """调用模型生成内容"""
        ...

    @abstractmethod
    def get_config(self) -> ModelConfig:
        """返回当前适配器的模型配置"""
        ...

    @abstractmethod
    def validate(self) -> bool:
        """验证API连接是否正常"""
        ...


# ========== 提示词策略工厂 ==========

class PromptStrategy:
    """
    根据模型智力等级自动选择提示词策略
    
    Tier 1: 精简提示词 — 只给核心指令，信任模型能力
    Tier 2: 标准提示词 — 适度约束，明确输出格式
    Tier 3: 加强约束 — 详细步骤引导，强制输出结构
    Tier 4: 最大约束 — 逐步拆解，每步确认，分段引导
    """

    @staticmethod
    def get_prompt(tier: ModelTier, task_type: str, base_prompt: str) -> tuple:
        """
        根据模型等级返回 (system_prompt, user_prompt)
        
        Args:
            tier: 模型智力等级
            task_type: 任务类型（requirement/schematic/pcb/revision/verify）
            base_prompt: 基础提示词
        
        Returns:
            (system_prompt, user_prompt) 元组
        """
        strategies = {
            ModelTier.TIER_1: PromptStrategy._strategy_tier1,
            ModelTier.TIER_2: PromptStrategy._strategy_tier2,
            ModelTier.TIER_3: PromptStrategy._strategy_tier3,
            ModelTier.TIER_4: PromptStrategy._strategy_tier4,
        }
        return strategies[tier](task_type, base_prompt)

    @staticmethod
    def _strategy_tier1(task_type: str, base_prompt: str) -> tuple:
        """顶级模型：精简提示词"""
        system = (
            "你是一位资深硬件工程师，精通嘉立创EDA原理图、Pin-to-Net网表、基础电力电路规范与可制造PCB。\n"
            "硬规范：严格对齐用户要求的所有器件名称与数量；选用立创具体可搜型号与C号；"
            "Type-C CC1/CC2配5.1kΩ下拉、IC配100nF/10uF去耦、MCU与3.3V外设禁止5V/12V直灌、LED配限流电阻、无源晶振配22pF负载电容、I2C配4.7kΩ上拉、高电压大电流配续流/加宽走线；"
            "每条网络>=2脚，零DRC报错。严格按纯JSON输出，禁止Markdown代码块。"
        )
        return system, base_prompt

    @staticmethod
    def _strategy_tier2(task_type: str, base_prompt: str) -> tuple:
        """强模型：标准提示词"""
        system = (
            "你是一位资深硬件与电力电子工程师。\n"
            "请严格输出合法纯JSON（禁止 ``` 代码块），包含以下结构化数据：\n"
            "1. components: 器件清单（严格对齐用户输入中的名称与数量；具体嘉立创型号 search_name、c_number、唯一 ref、role；"
            "必须配齐Type-C CC1/CC2 5.1kΩ下拉、IC电源100nF+10uF去耦、LED串联限流电阻、I2C 4.7kΩ上拉、晶振22pF电容、电感/继电器续流二极管与高电压降压LDO/DC-DC）\n"
            "2. nets: 完整 Pin-to-Net 引脚连接表（name/type/connections，严禁5V/24V跨压直连3.3V芯片，每条网络至少2个引脚，杜绝 SHOWDANDLING/CHECKFLOATPIN）\n"
            "3. requirements / design_constraints: PCB约束（board_size、layers、copper_weight、mounting_holes、strict_board_size）与功能指标\n"
            "4. 若为改版任务，禁止修改已锁定尺寸与层数，避开已有 ref 与导线区（避免 OVERLAPPIN/FLAGTONET）。"
        )
        user = f"任务类型：{task_type}\n\n{base_prompt}"
        return system, user

    @staticmethod
    def _strategy_tier3(task_type: str, base_prompt: str) -> tuple:
        """中等模型：加强约束"""
        system = (
            "你是一位资深硬件与电力电路工程师。请按以下核对步骤推演并只输出最终纯JSON（禁止 ``` 标记）：\n"
            "步骤1：逐条核对用户输入的器件名称、型号、C号与准确数量（不允许漏配、多配或数量张冠李戴），明确电源电压域(24V/12V/5V/3V3)\n"
            "步骤2：依据基础电力电路规则补齐外围：USB-C配CC1/CC2 5.1kΩ下拉；LDO/Buck前后配10uF+100nF去耦（LM2596必配电感+SS34）；每颗IC配100nF退耦；LED按电压配1kΩ/4.7kΩ限流电阻；I2C配4.7kΩ上拉；晶振配双22pF；感性负载配续流二极管\n"
            "步骤3：生成完整 Pin-to-Net 连接表（power/ground/signal），确保无跨压直连且每条网络>=2脚，杜绝 CHECKFLOATPIN 与 SHOWDANDLING\n"
            "步骤4：确认改版或新布局不重叠、不产生 FLAGTONET/OVERLAPPIN\n"
            "步骤5：锁定并输出 PCB 约束（大电流/24V优先推荐2oz铜厚及 board_size/layers/mounting_holes/strict_board_size）。"
        )
        user = f"任务类型：{task_type}\n\n{base_prompt}"
        return system, user

    @staticmethod
    def _strategy_tier4(task_type: str, base_prompt: str) -> tuple:
        """弱模型/开源：最大约束+逐步引导"""
        system = (
            "你是一位硬件与电力电子工程师助手。请逐项核对以下铁律后只输出单个合法纯JSON对象（禁止解释文字、禁止 ``` 代码块）：\n"
            "【第1关 数量名称对齐】逐一核对用户要求的所有器件型号与数量（如几颗LED/几个按键/多种阻容），确保 components 数量名称100%对齐且 ref 全局唯一。\n"
            "【第2关 电力电路铁律】1)禁止5V/12V/24V直接接入3.3V器件，必须经过ME6211/AMS1117或LM2596降压；2)USB Type-C必须配CC1/CC2 5.1kΩ下拉到GND；"
            "3)每颗LED必须配串联限流电阻（严禁直接跨接电源与地）；4)每颗IC电源脚配100nF去耦电容，晶振配22pF负载电容，I2C配4.7kΩ上拉，感性负载配续流二极管。\n"
            "【第3关 Pin-to-Net 网表】列出每条电源(power)/地(ground)/信号(signal)网络及 connections([{\"ref\",\"pin\"}])；每条网络至少2个引脚，禁止单脚悬空 SHOWDANDLING/CHECKFLOATPIN。\n"
            "【第4关 布局与PCB约束】避开已有导线坐标（防 OVERLAPPIN / FLAGTONET），原样输出 board_size、layers、copper_weight、mounting_holes、strict_board_size。"
        )
        user = f"任务类型：{task_type}\n\n{base_prompt}"
        return system, user


# ========== 模型注册表 ==========

class ModelRegistry:
    """
    模型注册表 — 管理所有已接入的模型适配器
    
    支持动态注册、查询、跨模型调用。
    """

    def __init__(self):
        self._adapters: dict[str, ModelAdapter] = {}

    def register(self, vendor: str, adapter: ModelAdapter) -> None:
        """注册模型适配器"""
        self._adapters[vendor] = adapter

    def get(self, vendor: str) -> Optional[ModelAdapter]:
        """获取模型适配器"""
        return self._adapters.get(vendor)

    def list_all(self) -> list[dict]:
        """列出所有已注册模型"""
        results = []
        for vendor, adapter in self._adapters.items():
            cfg = adapter.get_config()
            results.append({
                "vendor": vendor,
                "model_name": cfg.model_name,
                "model_version": cfg.model_version,
                "tier": cfg.tier.value,
            })
        return results

    def call_all(self, prompt: str, system_prompt: str = "", **kwargs) -> dict[str, ModelResponse]:
        """
        跨模型并行调用 — 用同一提示词并发调用全部已注册模型

        用于多模型交叉验证：降低多厂商总延迟为单次最长耗时，对比产出质量。
        """
        if not self._adapters:
            return {}
        results: dict[str, ModelResponse] = {}
        with ThreadPoolExecutor(max_workers=len(self._adapters)) as pool:
            future_map = {
                pool.submit(adapter.generate, prompt, system_prompt, **kwargs): vendor
                for vendor, adapter in self._adapters.items()
            }
            for fut in as_completed(future_map):
                vendor = future_map[fut]
                try:
                    results[vendor] = fut.result()
                except Exception as e:
                    results[vendor] = ModelResponse(success=False, error=str(e))
        return {v: results[v] for v in self._adapters if v in results}


# 全局注册表实例
model_registry = ModelRegistry()
