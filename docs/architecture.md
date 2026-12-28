# WishForge 架构设计

## 1. 整体架构

WishForge 采用四层架构：Agent编排层（自愈增强）→ 模型适配层 → EDA桥接层 → 自愈引擎。

### 1.1 Agent编排层（orchestrator.py）

核心职责：协调6+1阶段工作流，模型无关调度，集成自愈引擎。

```
工作流阶段：
  阶段0: CLI健康检查（lceda-pro doctor）
  阶段1: 需求拆解（REQUIREMENT）
  阶段2: 器件选型（SELECTION）
  阶段3: 创建工程（PROJECT）
  阶段4: 原理图生成（SCHEMATIC）
  阶段5: PCB布局（PCB）
  阶段6: DRC/DFM复验（VERIFY）
  阶段7: 工程打包（PACKAGE）
  阶段8: 跨模型验证（MODEL_VALIDATION）
```

每个阶段通过 `_run_with_heal()` 执行：出错 → 记录 → 分析 → 升级策略 → 重试。

### 1.2 自愈引擎（self_healer.py）

核心理念：每出一个错，保留问题，不断更新。

```
出错 → 记录完整上下文 → 分析失败模式 → 升级策略 → 重试 → 闭环复验
```

- **错误日志持久化** — `logs/error_log.json`，只增不删，跨会话积累
- **模式分析** — 各阶段失败率、各厂商成功率、错误类型分布、最高频错误
- **策略自动升级** — 失败率>50%的阶段，提示词从 standard → enhanced → maximum
- **自动选商** — 成功率最高的厂商设为首选

### 1.3 模型适配层（model_adapter/）

- `base.py`：统一接口 `ModelAdapter`、模型配置 `ModelConfig`、提示词策略工厂 `PromptStrategy`、模型注册表 `ModelRegistry`
- `adapters.py`：7家云端厂商适配器，真实API调用（urllib零依赖），无Key自动降级模拟模式

**提示词策略**：
- Tier 1-2：精简提示词，信任模型能力
- Tier 3：加强约束，详细步骤引导
- Tier 4：最大约束+逐步引导，每步确认
- 自愈升级：失败率>50%的阶段自动升级到更高约束等级

### 1.4 EDA桥接层（eda_bridge/）

通过PowerShell后台调用嘉立创EDA专业版CLI（`lceda-pro`）：

- `EDA_CLI` 类封装所有CLI操作
- `doctor()` 健康检查（动手前先确认端点状态）
- 工程管理：创建/打开/保存/关闭/重开
- 原理图生成：设计表→逐脚核对→绘制→网表核对
- PCB布局：板框/层数/铜厚→布局→布线→铺铜→DRC
- 库存查询：按C号查询立创商城
- 工程打包：打包ZIP→解压→重开验证

### 1.5 增量改版引擎（revision_engine.py）

核心差异化能力：
1. 分析新需求，确定受影响模块
2. 保留已锁定的设计约束（不重做无关模块）
3. 在原工程上精准修改受影响模块
4. 闭环复验电气规则、可制造性、受影响关键指标

## 2. 数据流

```
用户输入 → DesignContext.user_input
    ↓
阶段0: CLI健康检查 → doctor_result
    ↓
阶段1: 需求拆解 → context.requirements（跨模型交叉验证）
    ↓
阶段2: 器件选型 → context.components + context.inventory
    ↓
阶段3: 创建工程 → context.project_path
    ↓
阶段4: 原理图 → context.module_tables + mcu_pin_table + design_bom + pin_connection_table
    ↓
阶段5: PCB → context.board_size + layers + copper_weight + stackup
    ↓
阶段6: DRC复验 → drc_result（自愈记录DRC失败）
    ↓
阶段7: 打包 → output_zip
    ↓
阶段8: 跨模型验证 → context.model_validation
    ↓
自愈报告 → healer.get_summary() + healer.print_report()
```

## 3. 自愈引擎工作流

```
阶段执行
    ↓
出错？ → 是 → log_error() 记录完整上下文
    ↓                ↓
    否               analyze() 分析失败模式
    ↓                ↓
    ↓           upgrade_strategy() 升级策略
    ↓                ↓
    ↓           get_prompt_tier() 获取新提示词等级
    ↓                ↓
    ↓           重试（最多N次）
    ↓                ↓
    ↓           仍失败 → 返回失败结果
    ↓
成功 → 下一阶段
```

## 4. 跨模型验证机制

- 同一任务用多家模型分别跑
- 弱模型加大约束（提示词更详细），强模型精简提示词
- 自愈引擎记录各厂商表现，自动选择成功率最高的厂商
- 最终交付质量一致的工程，附带跨模型验证报告
- 以提交作品时的验证记录为准，实测通过的厂商越多，兼容性加分越多

## 5. 设计约束锁定机制

每次工作流阶段完成后，将关键约束写入 `context.locked_constraints`：

- 工程创建后锁定：project_path
- 原理图完成后锁定：pages, netlist
- PCB完成后锁定：board_size, layers, copper_weight, stackup
- 改版后锁定：revision_id, affected_modules

增量改版时只修改受影响模块，完整保留已锁定约束。

> AI生成
