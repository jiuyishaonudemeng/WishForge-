# WishForge 许愿引擎

## 设计来源

来自两份官方实战素材：
- [四层板 AI 教学](https://oshwhub.com/article/article_lbarnkya)：一段提示词 → Agent 自主调 `lceda-pro` → 294 器件、DRC=0、可下单
- [六层板 AI 教训](https://oshwhub.com/li-chuang-kai-fa-ban/project_tboybngb)："许个愿，首板一把过"

核心理念：**不固化设计流程，让愿望驱动器件搜索与工程生成**。

## 工作流程

```
wish.md（我想要 + 关键器件 + PCB 约束 + 验收标准，自动截断 ## 示例）
    ↓ parse_wish_smart() + _repair_model_wish() + audit_wish_electrical_rules()
器件清单 + Pin-to-Net 引脚网络表 + 名称数量对账单 + 板尺寸/层数/铜厚/安装孔/strict_board_size
    ↓ resolve_in_stock_components() + place_by_name.js（封装评分选型 + 10mil网格对齐 + 包围盒避让防叠）
    ↓ inspect_pins.js + refine_nets_with_live_pins()（实放引脚自省 + 纠偏3.3V/VLOGIC域 + 自动补挂 I2C/SPI/UART）
    ↓ wire_schematic.js（短引线 + Power/Ground符号 + NetLabel + NC标定）
    ↓ configure_stackup.js（多层板内层叠层设置）
    ↓ build_pcb.js（板框 + 2oz加宽线 + POWER_RAILS + 安装孔 + 边缘隔离/伴生就近布局 + 自动布线 + GND覆铜）
    ↓ JS_DRC + SelfHealer 闭环复验（原理图 SCH + PCB 双重 DRC）
    ↓ export_all.js（BOM.csv + netlist.txt + gerber.zip + PnP.csv）+ _inspect_export_dfm()
    ↓ ZIP 打包 + manifest.json["dfm_summary"] + wish_state.json 状态落盘（支持 --revise 多数量/高压/感性改版）
```

## 实测记录（2026-12-15，严格 DRC 口径复测）

> 严格口径：`pcb_violations` 非空、`pcbTotalCount > 0`、`schErrors` 非空或非属性类 `schWarnings` 非空一律判定 `ok=False`；无真实 API Key 时跨模型验证显式标为「未验证」。

### 入口分组（避免混淆）

本项目有**两个独立入口**，下面的案例只属于 `wish.py` 入口，不要与测试案例混为一谈：

| 入口 | 命令 | 对应案例 | 连线数范围 |
|---|---|---|---|
| **A. wish.py 许愿引擎** | `python wish.py <愿望文件>` | 本文案例一~五 | 单板 45~93 引脚 / 11~22 网络 |
| **B. wishforge.py 编排器** | `python wishforge.py "..."` 或 `tests/test_case_*` | `tests/` 下三个测试案例 | 示例需求 6~32 引脚（不同输入，非同一板） |

> **重要**：`tests/test_case_2`（ESP32 副屏板，6 引脚）与本文"案例二"（STM32 板，86 引脚）输入完全不同，属不同入口，**不可交叉对比连线数**。

### 复现验证（2026-12-15）

本文"案例二"已原样重跑验证：`python -u wish.py ./work_gen/stm32_wish.md --project stm32_gen_v2_reverify --work-dir ./work_gen` → **86 引脚 / 22 网络 / NC=52 / 27 器件 / 386 traces / pcbIssues=0**，与下表记录一致。

### 案例一：wish.md（555 锂电呼吸灯板 + 增量改版）

命令：
- 初始生成：`python -u wish.py wish.md --project breathing_led_v8`
- 增量改版：`python -u wish.py --revise "增加电源状态指示LED"`

| 项 | 初始生成 (`breathing_led_v8`) | 增量改版 (`--revise`) |
|---|---|---|
| 放置器件 | **15/15 成功**（NE555/TYPE-C/18650/TP4056/阻容/5.1kΩ CC1/2/LED） | **17/17**（新增 D2 + 1kΩ R7 限流电阻） |
| 原理图连线 | 45 引脚 / 11 网络（含 `USB_CC1/2`、NC=12），**SCH=True** | 追加 4 引脚 / 3 网络，**SCH=True（NC=0）** |
| PCB 生成 | 自动扩框 `102×52.6mm`，2 层 `1oz`，100% 布通（56 traces），2 区 GND 覆铜 | 保留 `102×52.6mm` 约束，100% 布通（64 traces），2 区 GND 覆铜 |
| 制造文件 | BOM(910B/11行)、网表(48185B/49285B, 11网)、Gerber(15层)、PnP(3184B/15行) | BOM(916B/11行)、网表(53690B/55050B, 12网)、Gerber(15层)、PnP(3584B/17行) |
| DRC 校验 | **PCB=True, SCH=True, pcbIssues=0** | **PCB=True, SCH=True, pcbIssues=0** |

### 案例二：通用固定模板多型号新需求（STM32F103 + CH340 + OLED + 多色LED）

命令：`python -u wish.py ./work_gen/stm32_wish.md --project stm32_gen_v2 --work-dir ./work_gen`

| 项 | 结果 |
|---|---|
| 名称数量对账 | **10/10 精确对齐**（`STM32F103C8T6`×1、`TYPE-C`×1、`CH340C`×1、`12MHz`×1、`0.96OLED_4P_MODULE_JX`×1、`KT-0603R`×2、`KT-0603G`×1、`1k`×3、`10k`×2、`按键`×2） |
| 电气补全与体检 | **8/8 passed**（自动补齐 `AMS1117-3.3`、`CC1/CC2 5.1kΩ`、I2C 双 `4.7kΩ` 上拉、12MHz 双 `22pF`、IC 去耦，无直接 LED 短路） |
| 放置与原理图 | **27/27 成功**，86 引脚 / 22 网络（NC=52），**SCH=True** |
| PCB / DFM / DRC | 自动扩框 `80.5×57.5mm`（2 层 `1oz`，4 安装孔），`completed`，2 区 GND 覆铜，BOM(16行/1323B)、网表(22网/98536B/100459B)、Gerber(15层)、PnP(27行/5674B)，**PCB=True, SCH=True, pcbIssues=0**，**DFM ready=True** |

### 案例三：高压电力工业板（24V Buck + STM32 + CAN + 继电器 + 蜂鸣器）

命令：`python -u wish.py ./work_power/power_wish.md --project hv_can_power_v2 --work-dir ./work_power`

| 项 | 结果 |
|---|---|
| 电力拓扑与铜厚 | **7/7 对账，9/9 电气审计通过**，自动配置 `2oz` (`copperThickness2oz`)、`LM2596S-5.0` + `SWPA5040S470MT` (`C86617`) + `SS34`（`1:K, 2:A`）→ `5V` → `AMS1117-3.3` → `3V3`、`TJA1050` 配 `120Ω`、`AO3400A` + `1N4148W` 续流 |
| 放置/连线/DFM/DRC | **28/28 成功**，90 引脚 / 19 网络（NC=42，**SCH=True**），自动扩框 `97.7×69mm`（2 层 `2oz`，4 安装孔），`completed`（387 traces），2 区 GND 覆铜，BOM(18行/1527B)、网表(19网/96551B/98195B)、Gerber(15层)、PnP(28行/5925B)，**PCB=True, SCH=True, pcbIssues=0**，**DFM ready=True** |

### 案例四：教程提示符徽章（32×8 红色点阵 4 层板 — ✅ 实机重跑全绿）

> **状态（2026-12-28 实机重跑 `badge_v16`）**：
> - **2026-12-15 历史批次 (`badge_v6`)**：DRC 通过但功能不完整（LED 矩阵未连、点不亮）——93 引脚、NC=604、双 HT16K33A 共用 I²C 地址冲突。
> - **2026-12-28 最新重录 (`badge_v16`)**：**284/284 器件（含 `NRST 100nF` POR 电容 `C9`）、256/256 交叉点全覆盖、功能 `9/9` 通过、物理真实电气 `17/19`（零错误）、DRC 全绿（`pcbIssues=0`）、JLCPCB PCBA 就绪**；`xtal_cap=4.6mm`、`decap_via=2.5mm`、`USB` 偏斜 `0.48mm (3.2ps)`。`demo/badge_demo.webm`（`9m09s`、`9.43MB`）与 5 张 `1721×1033` 阶段截图已用最新代码重录（`exit=0`，日志已脱敏）。

命令：`py -3.14 -u scripts/record_badge_demo.py`（内部调用 `python -u wish.py --demo badge --project badge_v16 --work-dir ./work_badge`）

| 项 | 历史批次 (`badge_v6`，点不亮) | 最新实录 (`badge_v16`，✅ 全绿) |
|---|---|---|
| 功能验收结论 | ❌ 空矩阵、点不亮 | ✅ **交叉点 256/256、功能 9/9、物理 17/19、DRC 全绿、PCBA ready** |
| 器件放置 | 280/280，10/10 对账 | 284 器件（含 I2C2 双 `4.7kΩ` 上拉 + `NRST 100nF` `C9`） |
| 原理图连线 | 93 引脚 / 21 网，NC=604 | 670 引脚 / 71 网，NC=35；256 LED 两脚均接入互异网 ✅、双 I²C 无冲突 ✅ |
| LED 矩阵交叉点 | 未连 | ✅ **256/256 独立 ROW×COM 像素全覆盖** |
| PCB / DRC | `pcbIssues=0`（空矩阵假绿） | `111.0×56.9mm` 4 层 / `2859` traces / `540` 过孔，✅ `DRC ok=True (pcbIssues=0)` |
| 交付演示证据 | 旧录屏（点不亮） | ✅ `demo/badge_demo.webm`（`9m09s`）+ 5 张截图已重录（2026-12-28，exit=0） |

**修复历程（关键排错，供复盘）**：
- `badge_v7`：ROW 改引脚号 → 交叉点 56→168。发现 `wiring.wiredNets` 正确但 PADS 网表错位（EDA 标签串位）。
- `badge_v8`：stub 阶梯化(50+20*i) → 168→248。剩余 8 颗：U2 的 `ROW9` 标签因 `sideIdx` 按网络遍历序累加拿到 330mil 超长 stub，横穿到 U1 区域串网。
- `badge_v9`：stub 改按引脚物理位置派生 → 248→240，但 LED 避让盒加大后 PCB DRC 684→0。
- `badge_v10`（已回退）：导线末端取整 → DRC 全绿但交叉点崩 0/256（取整让驱动脚断连，是"没连线"的假绿）。
- `badge_v11`：只取整标签锚点（导线不动）+ 避让盒 90x70mil → PCB DRC=0，但 SCH `NETOBJECTONGRID` 警告 + 240/256。
- `badge_v12/v13`（最终）：标签锚点栅格化 + phase×20 拉大阶梯 → **256/256、DRC 全绿、重录 demo**。

**教训**：DRC=0 若伴随连线数骤降必是假绿，必须用 PADS 功能网表交叉验证；netLabel 坐标只能取整标签锚点，取整导线末端会断开引脚连接。

### 案例五：未预设冷门芯片 + 实放引脚自省自适应（STM32 + MPU6050 + W25Q32）

命令：`python -u wish.py --text "做一块 STM32F103C8T6 控制板，Type-C供电，外接 MPU6050 与 W25Q32，带 12MHz 晶振，2颗红色 LED，65x45mm，2层板，4个安装孔" --project cold_chip_v5 --work-dir ./work_cold`

| 项 | 结果 |
|---|---|
| 抽词与标准封装选型 | **6/6 名称数量对账**，`resolve_in_stock_components` + 封装评分自动命中 `U2->C9900042518 (MPU6050)` 与 **`U3->C19548707 (W25Q32BVSFIG)`**（SOP 封装，避开 BGA 误选） |
| 实放引脚自省与补连 | `inspect_pins.js` + `refine_nets_with_live_pins` 自动识别 4 项连接：`U2.VLOGIC->3V3`、`U2(SDA/SCL)<->U1.I2C`、`U3<->U1.SPI`、并补放 **2 颗 `4.7kΩ` I2C 上拉** |
| 原理图/PCB/DFM/DRC | 放置 **21/21**，连线 **79 引脚 / 19 网络**（`NC=63`，`SCH=True`）；自动扩框 `74.8×51.8mm`（2 层 `1oz`，4 安装孔）`completed`（385 traces）+ 2 区 GND 覆铜，**`PCB=True, SCH=True, pcbIssues=0`**；DFM 自检 **`ready=True`**（BOM=13行/1131B、PnP=21行/4582B、netlist=19网/89072B/90503B、Gerber=15层） |

## 真实模型接入（可选，统一配置加载）

通过 `src/config.py` 统一加载模型配置，优先级：**环境变量 > api_keys.json**：

**方式一：环境变量（推荐，不落盘）**
```bash
export WISHFORGE_API_KEY="sk-xxx"
export WISHFORGE_BASE_URL="https://api.deepseek.com/v1"
export WISHFORGE_MODEL="deepseek-chat"
python wish.py --text "做一块..."
```

**方式二：api_keys.json（支持扁平格式与多厂商格式，已在 .gitignore）**
```json
{
  "OpenAI": "sk-openai-xxx",
  "DeepSeek": {"api_key": "sk-ds-xxx", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"}
}
```
或扁平格式：
```json
{
  "api_key": "sk-xxx",
  "base_url": "https://api.deepseek.com/v1",
  "model": "deepseek-chat"
}
```

无 Key 或模型调用失败时通过 `SelfHealer` 记录并升级策略，自动降级到规则与拓扑合成模式，输出会标注 `解析模式: rules/model`。
**密钥绝不写入 manifest、状态文件、日志或交付包。**

## 已知边界与工程要点（如实）

1. **大批量参数注入与会话恢复**：超过 4KB 的 `--args` 由 `cli_bridge.py` 自动内联注入临时 JS 文件，绕开 Windows CreateProcess 32KB 命令行限制（WinError 206）；会话失效时自动重建会话并重试。
2. **严格尺寸与真实阻容选型**：默认封装超框自动扩框；`--strict-board-size` 或愿望中写"严格板尺寸/禁止扩框"时拒绝扩框并报错；NE555/TP4056 电路区分 `10kΩ` 定时（`C25804`）、`1kΩ` LED 限流（`C21190`）、`2kΩ` PROG（`C22975`）、`10µF` 定时（`C19702`）与 `100nF` 去耦（`C14663`），并通过 `resolve_in_stock_components` 自动查库替换无效料号。
3. **环境变量与跨平台路径**：支持 `LCEDA_CLI_EXE` 与 `LCEDA_PROJECTS_DIR` 环境变量覆盖默认安装目录，零个人硬编码路径；`ONLINE` 模式自动克隆本地模板至工作区打开。
4. **通用型号与基础电力规范覆盖**：内置多型号芯片引脚轮廓（`CH32V203C8T6`、`STM32F103C8T6`、`ESP32-C3`、`ESP32-S3-WROOM-1`、`RP2040`）与开关/线性电源/CAN/USB串口/显示屏/MOSFET/继电器官方库映射；无 LLM API Key 时，未知冷门芯片可通过显式型号/立创 C 号经 `resolve_in_stock_components` 触发官方库在线检索；`audit_wish_electrical_rules` 在解析阶段与 `manifest.json` 输出全项对账与电气规范审计结果。
5. **复杂 4 层板快速布线与自愈**：`layers >= 4` 默认采用 `route_optimization=2`（显式信号层路由 + 内电层铺铜，280 器件 4 层徽章全流程耗时约 `2m26s`），并通过 `build_pcb.js` Step 9A/9B 自动清理穿过连接器槽孔的冗余 GND 线段及避让异形模块间隙，实现 `pcbIssues=0`。
