# WishForge API参考

## 核心类

### WishForgeOrchestrator

核心编排器（自愈增强版），协调6+1阶段工作流。

```python
from src.orchestrator import WishForgeOrchestrator

# 初始化
orchestrator = WishForgeOrchestrator(
    work_dir="./work",
    eda_path=r"C:\Program Files\lceda-pro",
    api_keys={"OpenAI": "sk-xxx", "DeepSeek": "sk-xxx"},
    log_dir="./logs",
)

# 执行全流程（自愈引擎自动守护）
result = orchestrator.run(
    user_input="做一块锂电池供电的555呼吸灯板，要能Type-C充电",
    project_name="555_breathing_led",
)

# 增量改版
revision_result = orchestrator.revise("增加过充保护电路")
```

**方法：**

| 方法 | 参数 | 返回 | 说明 |
|------|------|------|------|
| `run()` | user_input, project_name | WorkflowResult | 执行完整工作流（自愈守护） |
| `revise()` | new_requirement | WorkflowResult | 增量改版 |
| `get_registered_models()` | — | list[dict] | 获取已注册模型列表 |

### SelfHealer

自愈引擎：错误日志 + 模式分析 + 策略升级。

```python
from src.self_healer import SelfHealer

healer = SelfHealer(log_dir="./logs")

# 记录错误
error_id = healer.log_error(
    stage="requirement",
    error_type="model_call",
    error_message="API timeout",
    vendor="OpenAI",
)

# 分析模式
analysis = healer.analyze()
# analysis.stage_failure_rate  — 各阶段失败率
# analysis.vendor_success_rate — 各厂商成功率
# analysis.error_type_distribution — 错误类型分布
# analysis.top_errors — 最高频错误
# analysis.strategy_suggestions — 策略升级建议

# 升级策略
strategy = healer.upgrade_strategy(analysis)
# strategy.prompt_strategy — 各阶段提示词等级
# strategy.preferred_vendor — 首选厂商

# 获取当前策略
tier = healer.get_prompt_tier("requirement")  # standard/enhanced/maximum
vendor = healer.get_preferred_vendor()
retry_limit = healer.get_retry_limit("model_call")

# 查看报告
healer.print_report()
```

**SelfHealer 方法：**

| 方法 | 参数 | 返回 | 说明 |
|------|------|------|------|
| `log_error()` | stage, error_type, error_message, vendor... | str(错误ID) | 记录错误 |
| `resolve_error()` | error_id, resolution | bool | 标记已解决 |
| `analyze()` | — | PatternAnalysis | 分析错误模式 |
| `upgrade_strategy()` | analysis | dict | 自动升级策略 |
| `get_prompt_tier()` | stage | str | 获取提示词等级 |
| `get_preferred_vendor()` | — | str | 获取首选厂商 |
| `get_retry_limit()` | error_type | int | 获取重试上限 |
| `get_summary()` | — | dict | 获取摘要 |
| `print_report()` | — | None | 打印报告 |

### RevisionEngine

增量改版引擎。

```python
from src.revision_engine import RevisionEngine

engine = RevisionEngine(orchestrator)
result = engine.apply_revision("增加CAN总线通信接口")
history = engine.get_history()
```

### WishEngine & 配置解析 (`src/wish_engine.py`, `src/config.py`)

许愿引擎端到端驱动：分段读取愿望 → Pin-to-Net 合成/模型解析 → 原理图放件与真连线 → 叠层/PCB/自动布线/覆铜 → SCH/PCB 双 DRC → 导出打包 + `--revise` 增量改版。

```python
from src.config import load_active_model_config, load_vendor_api_keys, get_default_projects_dir, resolve_eda_cli_exe
from src.wish_engine import Wish, WishEngine, audit_wish_electrical_rules, extract_wish_sections, parse_wish, parse_wish_smart, read_wish_file

wish = read_wish_file("wish.md", use_model=True)
engine = WishEngine(work_dir="./work", log_dir="./logs")
result = engine.run(wish)
rev_result = engine.revise("增加电源状态指示LED")
```

**核心字段与函数：**
- `Wish`: `raw`, `project_name`, `components`, `nets`, `board_size`, `layers`, `copper_weight`, `mounting_holes`, `strict_board_size`, `constraints`, `parse_mode`, `model_vendor`, `model_name`, `reconciliation`, `electrical_audit`
- `extract_wish_sections(text)`: 提取 `我想要` / `关键器件` / `PCB 约束` / `验收标准`（截断于 `---` / `## 示例` 前）
- `refine_nets_with_live_pins(wish, pins_by_ref)`: 基于原理图实放器件真实引脚修复占位引脚、3.3V/5V 域隔离与 VLOGIC/VDDIO，并自动挂载 I2C（含 4.7kΩ 上拉）/ SPI（含 `CS#`、`DI/DO`）/ UART 总线
- `_repair_model_wish(wish, baseline_text)`: 对模型 JSON 输出剔除单脚悬空网、保留对账清单并自动补全 CC 5.1kΩ、LED 限流电阻、LDO 隔离、去耦、I2C 上拉与晶振负载电容
- `audit_wish_electrical_rules(wish)`: 执行基础电力电路体检（`no_single_pin_nets`、`no_direct_led_short`、`typec_cc_pulldown_present`、`power_domains_isolated`、`ic_decoupling_present`、`i2c_pullups_present`、`crystal_load_caps_present`、`name_quantity_reconciled`、`power_copper_weight`）
- `WishEngine._inspect_export_dfm(deliverables_dir, wish, result)`: 检查导出产物完整性（`BOM.csv`/`PnP.csv`/`netlist.txt` 行数与网络数、`gerber.zip` 合法性与图层数、`all_exports_ready`）并写入 `manifest.json["dfm_summary"]`
- `read_wish_file(path, ...)`, `parse_wish(wish_text, ...)`, `parse_wish_smart(wish_text, ...)`: 支持模型 JSON + 子句级对账规则与电力电路合成
- `load_vendor_api_keys(key_file)` / `load_active_model_config(key_file, preferred_vendor)`: 统一读取扁平/多厂商 `api_keys.json` 与环境变量
- `get_default_projects_dir()` / `resolve_eda_cli_exe(eda_path)`: 动态解析工程目录与 `lceda-pro` 路径

### EDA_CLI

嘉立创EDA CLI调用封装（lceda-pro，大于 4KB 的 `--args` 自动内联注入 JS 绕过 Windows 命令行长度限制）。

```python
from src.eda_bridge.cli_bridge import EDA_CLI

cli = EDA_CLI()  # 自动探测安装路径或读取 LCEDA_CLI_EXE

# 健康检查（动手前先确认端点状态）
doctor = cli.doctor()

# 工程管理（ONLINE 模式自动克隆本地模板工程至 work_dir）
project = cli.create_project("my_project", "./work")
cli.open_project("path/to/project.eprj3")
cli.save_and_close()
cli.reopen_project()

# 许愿引擎真实原理图 / PCB / 导出接口
cli.place_by_name(plan=[...], clear_existing=True)
cli.inspect_placed_pins(refs=None)  # 自省已放置原理图器件真实引脚名与几何位置
cli.wire_schematic(nets=[...], placed=[...], mark_unused_nc=True, auto_heal_drc=True, append=False)
cli.configure_stackup(layers=4)
cli.build_pcb(
    board_size="50x30mm",
    layers=2,
    copper_weight="2oz",
    mounting_holes=4,
    pour_nets=["GND"],
    route_optimization=1,
    preserve_existing_positions=False,
    strict_board_size=False,
)
cli.export_all("./work/deliverables")

# 兼容编排器高层接口（支持传入 pin_refiner 在放置后实时自省并补挂总线）
result = cli.generate_schematic(
    module_tables=[...],
    mcu_pin_table={...},
    design_bom=[...],
    pin_connection_table=[...],
    pin_refiner=...,
)
pcb_result = cli.generate_pcb(
    board_size="100x100mm",
    layers=4,
    copper_weight="2oz",
    mounting_holes=4,
)

# DRC双检（同时检查原理图与 PCB）
drc = cli.check_drc(sync_before_check=False)

# 库存与器件查询
inventory = cli.query_inventory(["C504549", "C21190"])
sub = cli.search_device("0603WAF1001T5E", role="passive")

# 工程打包（同步导出 BOM.csv / PnP.csv / gerber.zip / netlist.txt 与 design_tables.json）
cli.package_project("./work/output.zip")
```
```

### ModelRegistry

模型注册表，管理7家云端适配器并支持并行调度。

```python
from src.model_adapter.base import model_registry, PromptStrategy, ModelTier

# 注册（init时自动完成）
models = model_registry.list_all()

# 跨模型调用（同一提示词调用所有已注册模型）
responses = model_registry.call_all(prompt="设计一块555呼吸灯板", system_prompt="...")

# 提示词策略
system, user = PromptStrategy.get_prompt(
    tier=ModelTier.TIER_3,
    task_type="requirement",
    base_prompt="做一块555呼吸灯板",
)
```

## 数据结构

### DesignContext

贯穿全流程的设计上下文。

| 字段 | 类型 | 说明 |
|------|------|------|
| user_input | str | 用户一句话构想 |
| requirements | dict | 功能指标/约束 |
| components | list[dict] | 器件清单 |
| inventory | list | 库存查询结果 |
| module_tables | list[dict] | 模块电路设计表 |
| mcu_pin_table | dict | MCU引脚表 |
| design_bom | list[dict] | 设计BOM |
| pin_connection_table | list[dict] | 引脚连接表 |
| board_size | str | 板尺寸 |
| layers | int | 层数 |
| copper_weight | str | 铜厚 |
| mounting_holes | int | 安装孔数 |
| locked_constraints | list[dict] | 已锁定的设计约束 |
| revision_history | list[dict] | 改版历史 |
| project_path | str | 工程文件路径 |
| model_validation | dict | 跨模型验证记录 |

### WorkflowResult

工作流执行结果。

| 字段 | 类型 | 说明 |
|------|------|------|
| success | bool | 是否成功 |
| stage | WorkflowStage | 最终阶段 |
| message | str | 结果消息 |
| context | DesignContext | 设计上下文 |
| errors | list[str] | 错误列表 |
| self_heal_report | dict | 自愈引擎报告 |

### ErrorRecord

错误记录（自愈引擎）。

| 字段 | 类型 | 说明 |
|------|------|------|
| error_id | str | 错误ID |
| timestamp | str | 时间戳 |
| stage | str | 工作流阶段 |
| error_type | str | 错误类型 |
| error_message | str | 错误消息 |
| vendor | str | 模型厂商 |
| retry_count | int | 重试次数 |
| resolved | bool | 是否已解决 |
| resolution | str | 解决方式 |
| context | dict | 上下文信息 |

> AI生成
