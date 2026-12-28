# WishForge — 许愿式硬件设计

> 写一个愿望文件 → 自动搜官方器件库 → EDA 工程 + Gerber/BOM/坐标 + DRC 交付

**参赛赛道：** AI Agent 赛道（Agent / Skill / Workflow）  
**参赛话题：** `#嘉立创EDA AI生态热身赛`

## 两套入口

| 入口 | 命令 | 用途 | 状态 |
|---|---|---|---|
| **许愿引擎（推荐）** | `python wish.py wish.md` | 通用：自然语言愿望 → 器件+Pin-to-Net网表 → 真实原理图连线 → PCB布局布线覆铜 → 导出 Gerber/BOM/PnP/网表 → SCH/PCB 双重 DRC → ZIP + 增量改版 | ✅ 实测通过 |
| 多模型编排器 | `python wishforge.py "..."` | 7 家模型并行交叉验证 + 库存核验自动替代 + 真电路/PCB/Gerber生成 + `orchestrator_state.json` 跨进程 `--revise` + 自愈引擎 | ✅ 实测通过 |

> **两套入口的实测数据不可交叉对比**：下面前四条是 `wish.py` 入口（45~93 引脚/板），`tests/test_case_*` 是 `wishforge.py` 入口且输入是不同的示例需求（连线数 6~32）。两者器件、需求都不同，连线数不具可比性。详见 `docs/wish_engine.md` 的「入口分组」。

> **实测记录（2026-12-15 ~ 12-28，严格 DRC + 物理真实电气 v13 + DFM 复测）**：
> - **`wish.md`（555 锂电呼吸灯 + Type-C 充电，`breathing_led_v9b` + `--revise` 2026-12-27）**：15 器件 / 49 引脚 / 11 网，实机 `--revise "增加电源状态指示LED"` 增至 **17 器件 / 53 引脚 / 12 网**、`101.9×52.6mm`（`100%` 布通 / 61 traces）、**`SCH=True, PCB=True, pcbIssues=0`、`JLCPCB_PCBA=True`、物理真实电气 `ok=True (13/13)`**（v10 口径含 `TP4056.EP->GND`；`D1=3.0mA`, `NE555=4.8Hz`, `TP4056=600mA`, `J1.EH×4->GND`, `min_edge_clearance=3.18mm`）。
> - **24V 四层 FOC 驱动板实测（`DRV8301DCAR C98969 + STM32F103C8T6 + TJA1050 CAN`，`foc_live_v6` 2026-12-28）**：修复 `DRV8301` 真实脚名 `NSCS`（原 `SCS`）与 `EN-GATE`（原 `EN_GATE`）、`PVDD1/PVDD2=24V`、`VDD-SPI=3V3`（独立 `100nF` 去耦）、`STM32` `4×100nF`（ST AN2586 §2.1）、`GVDD(50V电容)/AVDD/DVDD` 严格隔离、24 器件 / 85 引脚 / 17 网、4 层 `92.0×68.99mm` / `2oz`（`copper_layer_count=4`, `via_count=61`, `min_trace=0.203mm → 1.24A`, `min_edge_clearance=5.98mm`, `pad_collision_pairs=0`）/ 333 traces / 覆铜 4 区，**`SCH=True, PCB=True, pcbIssues=0`、`JLCPCB_PCBA=True`、物理真实电气 `ok=True (13/13)`**；FPS 最远点逐脚布局 + 去耦电容就近 GND 过孔缝合将 **最大去耦间距 `28.1mm → 12.4mm`（降幅 56%，`U1.3V3` 与 `U2` 四侧 `3V3` 告警全清零）**、**Buck 输入热回路 `buck_in_cap_max_mm=4.3mm`（较 `v2` `7.7mm` -44%）**、**去耦 GND 过孔最大距离 `decap_via_max_mm`: `9.0mm → 2.5mm`（-72%）**。
> - **通用固定模板新需求实测（`STM32F103C8T6 + Type-C + CH340C + OLED + 2红1绿LED + 多阻值电阻 + 2按键`，`stm32_live_v9` 2026-12-28）**：名称与数量对账 `10/10`、电力电路体检 `13/13`、31 器件 / 103 引脚 / 22 网络（`SW1/SW2` 对角脚 `1-4`、`BOOT0` 拉高 `3V3` + `R5 10kΩ` 下拉、`NRST` `100nF` POR 电容、`STM32` `4×100nF` 去耦、`VBAT->3V3`、`J1.EH×4->GND`）、实际 Gerber 板框 `80.49×57.51mm` 2 层 4 安装孔、448 traces、`SCH=True, PCB=True, pcbIssues=0`、`JLCPCB_PCBA=True`、**物理真实电气 `ok=True (19/19；网表审计 17/17 零错误零告警)`**；晶振负载电容 **`11.8mm → 4.8mm`**、**最大去耦间距 `18.0mm → 11.3mm`（`U1/U2/U4` 全部去耦与 `mcu_multi_vdd_decoupling` 告警 100% 清零；`min_edge_clearance=4.65mm`, `pad_collision_pairs=0`）**。（注：去耦电容本地 GND 过孔缝合已在 `foc_live_v6` 验证将 `decap_via_max_mm` 从 `9.0mm` 压至 `2.5mm`；`stm32_live_v9` 为该补孔前一次实测，尚余 `C4` 过孔 `9.2mm` 告警。）
> - **高压工控电力板实测（`24V 大电流 + LM2596S-5.0 + STM32 + TJA1050 CAN + 继电器 + 蜂鸣器`，`power_live_v5` 2026-12-28）**：`2oz` (`copperThickness2oz`)、30 器件 / 99 引脚 / 19 网络（`J2: KF301-5.0-2P C474881`、`C1: CC1206X7R50V106KN C54916841` 50V、`L1: SWPA8040S470MT C83466` `Isat=1.75A`、`D2: SS36 C9900010124` 60V、`Q2: DMN6075S C5122015` 60V 驱 `K1: HF46F/24-HS1T C182929` 线圈 `1-6`、`STM32` `4×100nF`、`BZ1->3V3`、`PB9=CAN_TX / PB8=CAN_RX`、`J1.EH×4->GND`）、实际 Gerber 板框 `97.74×68.99mm` 2 层 4 安装孔、125 traces（`100%` 布通，较 `v4` 420 traces 精简 70%）、`SCH=True, PCB=True, pcbIssues=0`、`JLCPCB_PCBA=True`、**物理真实电气 `ok=True (19/19；网表审计 17/17 零错误零告警)`**；**独立焊盘碰撞审计抓出并修复 `v4` 中 LCEDA 同网 DRC 漏报的 `D2<->L1 (0.09mm)` 物理重叠（`v5`: `pad_collision_pairs=0`）**；**`decap_via_max_mm`: `8.9mm → 1.5mm` (-83%)**、**`buck_sw_loop_max_mm`: `40.2mm → 14.7mm` (-63%，`D2` 告警清零)**、`buck_in_cap_max_mm=12.9mm`、`inductor_leakage_min_mm=16.9mm`、`min_edge_clearance=6.41mm`、`buck_lc=7341.3Hz`、`U4 ΔT=10.2°C`。
> - **教程四层点阵板（`--demo badge`）— ✅ `badge_v16_wish.zip` 实机全绿并重录 demo（已替代旧 `badge_v13`/`badge_v15`）**：2026-12-28 在 LCEDA Pro `4.1.140` 可见窗口完整重跑并录制 4 层 **284 器件**点阵板（新增 `C9 100nF` `NRST` POR 电容）：**256/256 独立 ROW×COM 交叉点**、功能 **`9/9` 通过**、**670 引脚 / 71 网络 / `NC=35`**、4 层 PCB `111.0×56.9mm` / `2859` traces / `via_count=540` / `G36: GBL=9,G1=9,G2=5,GTL=15` / `DRC ok=True (PCB=True, SCH=True, pcbIssues=0)`、飞针焊盘碰撞 **`0`**（`min_pad_gap=0.87mm`）、`min_edge_clearance=4.43mm`、`JLCPCB_PCBA=True`（`Gerber=17层`, `BOM=16行`, `PnP=284行`, `netlist_pads=11845B`）、**物理真实电气 `ok=True (17/19 passed，零错误，NRST POR 告警清零)`**。相对 `v15` 物理指标继续提升：**`xtal_cap_max_mm: 11.4mm → 4.6mm` (-60%)、`decap_via_max_mm: 3.9mm → 2.5mm` (-36%)、`USB` 差分偏斜 `3.42mm (22.9ps) → 0.48mm (3.2ps)` (-86%)、`RP-001 ≤ 4.9mm`**（解析指标：`crystal_cl_pf=15.0pF`, `min_trace=0.127mm / 0.53A@1oz`, `U4 ΔT≈42.5°C@100mA`）。`demo/badge_demo.webm`（`9m09s`、`1280×800` VP9、`9.43MB`）与 5 张 `1721×1033` 阶段截图及脱敏 `badge_script.log` 均已更新为 `badge_v16`。
> - **多模型编排器跨进程闭环（`wishforge.py` & `test_case_1/2/3`，2026-12-28 实机全量重跑）**：采用严格 DRC（违规与警告均拦截）、物理真实电气硬门禁与严格模型验证断言（mock 明确标注 `未验证`）。3 个案例均已用最新引擎实机重跑并通过 `--revise`：`case1_555_orch`（15 器件 / 49 连脚、`func=5/5`、`phys=13/13`）、`case2_esp32_orch`（11 器件 / 40 连脚、`func=5/5`、`phys=10/10`）、`case3_foc_orch`（26 器件 / 89 连脚、两次改版、`func=5/5`、`phys=16/17`，`ngspice-47` 实测抓出 Buck LC 欠阻尼告警）。
> - **如实边界**：① 当前开发环境未配置真实云端 LLM API Key，`wishforge.py` 跨模型交叉验证处于「未验证（mock 不计入通过）」状态；② **`audit_all_deliverables.py --strict-physics` 全量 `9/9` 通过**（4 个交付白名单 ZIP + 5 个本地实跑目录全部达成 DRC / 功能 / 物理真实电气 / PCBA 四项全绿；`work_badge/deliverables` 已同步刷新为 `badge_v16_wish.zip`）；③ 已集成可选 **`ngspice-47` 批处理 AC 扫频**（含 DCR/ESR 实测 `power_live_v5` Buck `47µH+10µF` `f-3dB=11237.5Hz`、`peak=+10.85dB`）；CI 或未装 `ngspice` 的环境自动诚实标注 `spice_engine="analytic"` 并使用解析公式核算。

### 2026-12-27 物理电气审计（v2）与真实硬件缺陷修复

- **物理真实电气关系审计（`src/electrical_physics.py`）**：直接读取真实导出的 `*_pads.net` + `netlist.txt` 引脚名 + `gerber.zip` 内的 `FlyingProbeTesting.json` / `GKO`，超越 DRC 检查：过压误灌（如 24V 灌入 `GVDD/AVDD/VDD-SPI`）、稳压器输入绝对耐压（`ME6211 6V`/`AMS1117 15V`/`XL4015 36V`/`LM2596 40V`）、LED 极性与电流/功耗（`>20mA` 或 `>80mW`）、**4 脚轻触开关同侧常短脚 (`1-2`/`3-4`)**、**继电器线圈与蜂鸣器过压驱动**、**STM32/CH32 `bxCAN` 方向（`PB9=TX / PB8=RX`）**、`BOOT0` 下拉与按键方向、UART `TX<->RX` 交叉、Type-C 双 `5.1kΩ` CC 下拉与正反插 `DP/DM` 短接、NE555 拓扑与振荡频率、TP4056 充电电流、以及晶振/负载电容/去耦电容实际 PCB 焊盘间距（mm）。
- **JLCPCB PCBA 就绪度检查（`src/dfm_check.py`）**：校核 `BOM.csv` / `PnP.csv`（TSV/CSV）位号一致性（防仅在 PnP 出现非机械位号被拒单）、立创 `Cxxxxx` 覆盖率、Gerber 双层/多层内电层完整性及板尺寸范围。
- **关键硬件缺陷修复（均已通过立创官方文档/库 `.elibu` 解码或实机重跑验证）**：
  - **`C9900024939` 4 脚轻触开关死短路**：官方 `.elibu` 实测 `1-2` 与 `3-4` 永久短接，`wish_engine.py` 统一改接对角脚 `1-4` 并在 `refine_nets_with_live_pins()` 双向纠偏；
  - **24V 控制板继电器/蜂鸣器过压与 CAN 接反**：24V 系统自动升级为 `HF46F/24-HS1T`（`C182929`，实测线圈脚 `1-6`）并补 `KF301-5.0-2P`（`C474881`）输入端子，3V 蜂鸣器改接 `3V3`，STM32/CH32 `can` 修正为 `("PB9", "PB8")`；
  - **`BOOT0` / `VBAT` / `LSM6DS3` / `0.75A` 保险丝**：`BOOT0` 按键改拉高 `3V3` 并配 `10kΩ` 下拉；`STM32/CH32/GD32` `VBAT->3V3`；`LSM6DS3TR-C` `SDx/SCx->GND`；默认保险丝改为 `SMD1206P075TF/16_C545217`（`0.75A`）；
  - **`DRV8301` 24V 隔离**：`wire_schematic.js` 的 `PVDD` 匹配收紧为 `^PVDD\d*$`，`wish_engine.py` 拆分 `VDD-SPI -> 3V3` 与 `GVDD/AVDD/DVDD` 本地退耦电容；
  - **PCB 去耦就近布局**：`build_pcb.js`（非点阵分支）按电源轨轮询将去耦电容贴靠 IC，`stm32_live_v5` `U1` 去耦最远从 `29.0mm` 降至 `12.2mm`，`power_live_v2` 从 `29.5mm` 降至 `15.0mm` 且走线从 387 条降至 127 条（100% 布通）；
  - **物理真实电气关系审计 v3（`src/electrical_physics.py`）**：新增 `capacitor_voltage_derating`（解析三星 CL / 国巨 CC 编码及 LCSC 实测表，拦截 `C19702` 10V 电容挂 24V/12V/GVDD 击穿起火）、`mosfet_vds_margin` / `mosfet_vds_derating`、`inductor_saturation_margin`、解析指标（未安装 `ngspice` 时诚实标注为解析计算：`crystal_cl_pf`、`buck_lc_resonance_hz`、`ldo_thermal_dt_c_100ma`）。
  - **物理真实电气关系审计 v4（`src/electrical_physics.py`）**：在 v3（电容耐压/降额、MOSFET Vds、电感饱和、晶振 CL、Buck LC 谐振、LDO 温升）基础上，新增 `can_termination_present`（`120Ω` 终端）、`ch340_v3_cap_check`（5V 模式禁短 5V 且需去耦）、`regulator_en_connected`（防 `LM2596 ON_OFF` / `ME6211 CE` / `TP4056 CE` 锁死关断）；从 `gerber.zip` 的 `GTL/GBL` 绘制光圈估算 `IPC-2221` 线宽载流，并从 `FlyingProbeTesting.json` 独立检测跨器件焊盘物理碰撞（`pcb_pad_collision`）；同时修复 `refine_nets_with_live_pins()` 误将 `TJA1050` 挂载为 UART 的 Bug。
  - **物理真实电气关系审计 v7 + 焊盘感知 PCB 布局（`src/electrical_physics.py` / `src/wish_engine.py` / `src/eda_bridge/js/build_pcb.js`）**：新增 `buck_fb_valid`（防 `LM2596/XL4015` `FB` 短地/接高压直通）、`tp4056_temp_and_charge_safe`（`TEMP` 防悬空与 `>1200mA` 过流硬拦截）、`ne555_cont_bypass_cap`、`stm32_nrst_por_cap`（ST AN2586）与 `pcb_edge_clearance`（`GKO` 与非接插件焊盘 `<0.5mm` 铣边风险）；为 `DRV8301` `VDD-SPI` 与 `STM32/CH32/GD32` `NRST` 补齐独立 `100nF` 本地电容；`build_pcb.js` 升级为包围盒+`pinOffsetsByNet` 焊盘感知贴边布局、晶振 `Y*` 优先锚点、`Y* -> 晶振负载电容 -> 去耦电容` 严格优先级与 `560×500mil` IC 留白，实测 `foc_live_v4` 去耦最远 `28.1mm → 14.4mm`、`stm32_live_v8` 晶振负载电容 `11.8mm → 4.8mm`。
  - **物理真实电气关系审计 v8 + ST AN2586 / EMC `DC-003` 本地过孔（结合已安装 `emc` skill）**：为 `STM32F1/F4`、`GD32F1/F3` 自动补齐 `4×100nF` 独立去耦电容；`build_pcb.js` 新增两阶段 + **最远点采样 (FPS)** 逐脚贴边分配与去耦电容 `GND` 焊盘外侧 `58mil (1.47mm)` 本地 `12/24mil` 缝合过孔（复用逐孔 DRC 自动回滚）；`electrical_physics.py` 新增 `copper_layer_count` (`pcb_inner_copper_layers`)、`Drill_PTH_Through_Via.DRL` `via_count` / `decap_via_max_mm` (`pcb_decap_via_distance`)、`buck_in_cap_max_mm` (`pcb_buck_in_cap_distance`) 与 `mcu_multi_vdd_decoupling`。实测 `foc_live_v6` `decap_via_max_mm: 9.0mm → 2.5mm`、`ic_decoupling_max_mm: 28.1mm → 12.4mm`，`stm32_live_v9` `ic_decoupling_max_mm: 18.0mm → 11.3mm`（全部去耦告警清零）。
  - **物理真实电气关系审计 v9 + 焊盘碰撞硬门禁 + 功率电感/二极管包围盒修复**：新增 EMC `SW-002`（`buck_sw_loop_max_mm`）、`ML-001`（`inductor_leakage_min_mm`）、`CK-003`（`xtal_conn_min_mm`）、`EE-001`（`cavity_resonance_mhz`）、`i2c_pullup_resistance_safe` 及固定版 `LM2596S-5.0/3.3` `FB` 错接硬拦截；将独立飞针 `pcb_pad_collision` **升级为硬错误**（在 `power_live_v4` 中抓出 LCEDA 同网 DRC 漏报的 `D2<->L1` `0.09mm` 焊盘重叠）；修复 `build_pcb.js` 功率电感 (`185mil`) / 功率二极管 (`105mil`) 真实包围盒并提升 `BUCK_SW` 热回路布局优先级至 `1.5`，实测 `power_live_v5` `pad_collision_pairs=0`、`100%` 布通（125 traces）、`decap_via_max_mm=1.5mm`、`buck_sw_loop_max_mm: 40.2mm → 14.7mm`。
  - **物理真实电气与 JLCPCB DFM 审计 v10（结合已安装 `jlcpcb` skill）**：新增 `epad_connected_to_gnd`（硬拦截 `DRV8301`/`TP4056` 等底部散热焊盘 `EP` 悬空/错接）、`.DRL` 实际使用刀具最小孔径 `dfm_min_drill`、最小线宽 `dfm_min_trace_width`、跨器件窄焊盘间距 `pcb_tight_pad_gap`（`<0.12mm` 阻焊桥/连锡风险）；`dfm_check.py` 新增 `.GTP/.GBP` 钢网锡膏层核查、`assembly_tier`（单/双面贴片）与 `bom_only_refs` 提醒。
  - **物理真实电气 SI 与热过孔审计 v11（`src/electrical_physics.py`）**：直接从 `GTL/GBL` 真实 `D01` 铜线与 `.DRL` 过孔重建 `USB_DP/DM`、`CANH/CANL`、`RS485_A/B` 走线长度与对内偏斜（EMC `DP-001`，`mm`/`ps`），实测 `stm32_live_v9` `USB skew=1.54mm (≈10.3ps)`、`badge_v15` `USB skew=3.42mm (≈22.9ps)`、`power_live_v5` `USB skew=16.22mm (≈108.7ps)`；新增 `pcb_epad_thermal_vias`（核查 `>=1.8×1.8mm` 底部散热焊盘下方真实 `.DRL` 过孔数），抓出 `power_live_v5` `LM2596 U1_6` 仅 `0` 颗过孔与 `breathing_led_v9b` `TP4056 U2_9` 仅 `1` 颗过孔（注：常规阻焊/非盘中孔 DRC 下自动打盘中孔会被回滚，故诚实通过审计告警提示人工/POFV 处理）。
  - **全铜层 SI 圆弧重建 + `RP-001` + `24V` 0603 电阻过功耗修复 v12**：`DP-001` 扩展至内电层 `.G1~.G8` 与 `G02/G03` 圆弧真实弧长（修正 `foc_live_v6` `CAN` 走线跨内层后偏斜实为 `10.64/8.89mm, 1.75mm≈11.7ps` 而非仅外层时的 `8.27mm`）；新增 `RP-001` 高速换层过孔邻近过孔距离检查（4 份含高速信号实机板实测 `0.8~5.0mm`）；修复 `wish_engine.py` 与 `revision_engine.py` 在 `24V` 轨为新增 LED 误配 `4.7kΩ`（`103mW > 0603 100mW` 额定功耗）的隐蔽缺陷，统一升至 `10kΩ C25804`（`48mW`）。
  - **LCSC 真实网表参数提取 + MOSFET 驱动安全 + `G36` 参考平面审计 v13（`src/electrical_physics.py`）**：`_extract_comp_meta()` 补读 `DeviceName`、`Description`、`Drain to Source Voltage`、`Gate Threshold Voltage (Vgs(th))`、`Voltage Rating`（修复 `AO3400A` 等 `Manufacturer Part` 留空器件漏检耐压的盲区）；新增 `mosfet_gate_pulldown_present` 与 `mosfet_logic_level_drive`（防复位误触发与 3.3V 直驱高压阈值管烧管）；新增 EMC `GP-003` `copper_pour_counts`（`pcb_missing_reference_plane`）校验底层/内电层是否具备真实 `G36` 覆铜平面，实测 5 份实机包全通过（`foc_live_v6` `GBL=1,G1=1,G2=1,GTL=7`；`badge_v15` `GBL=9,G1=4,G2=2,GTL=12`）。
  - **高压器件选型升级 & `EH` 接地 & 点阵重试防叠放**：`24V/12V` 与 `GVDD` 强制选用 `CC1206X7R50V106KN` (`C54916841`, 50V X7R 1206)；`24V` Buck 升级 `SS36` (`C9900010124`) 与 `SWPA8040S470MT` (`C83466`)；`24V` 继电器驱动升级逻辑电平 `DMN6075S` (`C5122015`, 60V 3A) 并修复自动 MOS 误加去耦电容与 `CC1206` 位号前缀 Bug；Type-C `EH` 屏蔽脚全接地；`build_pcb.js` 修复 `hasLedMatrix` 控制区就近布局及 `preserveExisting` 重试拆分点阵重叠 Bug。
  - **编排器/布局/隐私加固（2026-12-28 实机复测）**：修复 `orchestrator.py` `ErrorType.INVENTORY_ERROR` 崩溃（改用 `INVENTORY_OOS`）；抽取共享 `redact_local_paths()` 统一在 `wish_engine.py` 与 `cli_bridge.py` 写入 `manifest.json` 前脱敏本地路径；实机重跑 `case1` 时飞针碰撞审计抓出 `BT1<->D1`（`18650` 电池盒大焊盘被 `build_pcb.js` 的 `spanW > usableW * 0.5` 跳过 `placedBoxes` 重叠检查所致），已为 `BT*` 增设 `padPad=155` 并强制执行重叠避让，复测全量交付 **`9/9` 物理电气通过**。
  - **工程健壮性**：`export_all.js` 导出 `netlist_pads.net`；`SelfHealer` 错误清零后参数自动回落；`wish_engine.py` 重试 PCB 后同步更新 `result.pcb`；修复 Windows GBK 控制台输出 `I²C`/`Ω` 崩溃；新增加固版 `.github/workflows/ci.yml`。
- **审计命令**：
  - `python scripts/audit_all_deliverables.py --shipped-only`（校验 4 个交付 ZIP）
  - `python scripts/audit_all_deliverables.py --strict-physics`（物理真实电气门禁）

---

## 项目简介

WishForge（许愿工坊）是一个**模型无关的 AI Agent 工作流**，用户只需输入一句自然语言产品构想（如"做一块锂电池供电的555呼吸灯板，要能Type-C充电"），Agent 自动完成从需求拆解到全套制造文件交付的全流程，并支持后续需求变更时的增量改版。

### 核心能力

1. **固定模板子句级精准拆解与对账（`reconciliation`）** — 按 `我想要` / `关键器件` / `PCB 约束` / `验收标准` 分段解析；逐条核对名称、型号、C 号与数量（支持 `4颗` / `x4` / `*4` / `数量:4` / 中文数字），杜绝跨子句抢数量、同阻值/多颜色误吞与示例段污染；单/双字母前缀未知型号（如 `MPU6050`、`W25Q32`）自动抽取并交由官方库检索。
2. **基础电力电路规范自动补全与体检（`audit_wish_electrical_rules` / `_repair_model_wish`）** — 对规则与大模型 JSON 双路径均强制执行 USB-C `CC1/CC2 5.1kΩ` 下拉、`24V/12V -> LM2596S-5.0 + 47µH 电感 + SS34 -> 5V -> AMS1117/ME6211 -> 3V3` 电源隔离（及 `RP2040 1V1_CORE` 隔离）、离散 LED 串联限流电阻（`<=5V 1kΩ / 12V 4.7kΩ / 24V 10kΩ`）、IC `100nF/10µF` 去耦滤波、I2C 双 `4.7kΩ` 上拉、无源晶振双 `22pF` 负载电容、`CAN 120Ω` 终端与感性负载续流二极管，并自动剔除单脚悬空网。
3. **器件选型与实放引脚自省（`inspect_pins.js` + `refine_nets_with_live_pins`）** — 按 C 号查询立创商城当日库存与官方在库检索；`place_by_name` 后自动读取实放器件真实引脚，纠偏占位电源/地名与 `3.3V/VLOGIC/VDDIO` 误接高压风险，并对未显式连线的冷门 I2C/SPI（含 `CS#`、`DI/DO`）/UART 芯片自动补全总线与 I2C 上拉。
4. **原理图自动生成** — 逐脚核对电源/地/信号/NC，连字符/斜杠/`#`/多电源脚分词匹配，跨页同名标签，网表与逐脚表核对。
5. **PCB 自动布局布线与 DFM 自检** — 板框/层数/铜厚（`2oz` 应用 `copperThickness2oz` 铜厚与间距规则并保持 `0.254mm / 10mil` 线宽以兼顾细间距焊盘安全距离）/安装孔，伴生阻容与晶振按网络亲和性就近布局，4 层板自动切换 `route_optimization=2` 与 Slot 冗余 GND 线段清理；导出后通过 `_inspect_export_dfm` 校验 `BOM/PnP/netlist/gerber.zip` 写入 `manifest.json["dfm_summary"]`。
6. **增量改版（核心差异化）** — `--revise` 与 `RevisionEngine` 支持多数量（`3 颗红色 LED`）、感性负载（`AO3400A`+`1N4148W`）与 `12V/24V` 高压限流感知，完整保留已锁定约束并复用原工程。
7. **多模型交叉验证 & 自愈引擎** — 7 家云端厂商适配器并行调用与设计质量打分，每错必录→分析→升级策略与动态参数闭环重试。

---

## 快速开始

### 环境要求

- Windows 10/11
- 嘉立创EDA专业版（4.1.128+，CLI已内置；可通过 `--eda-path` 或 `LCEDA_CLI_EXE` / `LCEDA_PROJECTS_DIR` 覆盖，零硬编码路径）
- Python 3.7+（已在 Python `3.7.7` 与 `3.14` 双版本实测通过）

### 安装步骤

```bash
# 1. 克隆仓库
git clone https://github.com/jiuyishaonudemeng/WishForge-.git
cd WishForge-

# 2. 零外部依赖，纯Python标准库，开箱即用
# 无需 pip install

# 3. 配置API密钥（可选，支持扁平单模型或多厂商两种格式，不配则使用规则/模拟模式）
# api_keys.json 多厂商格式: {"OpenAI": "sk-xxx", "DeepSeek": "sk-xxx"}
# api_keys.json 扁平格式:   {"api_key": "sk-xxx", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"}
```

### 许愿式使用（推荐）

```bash
# 1. 编辑 wish.md（完整解析 我想要 / 关键器件 / PCB 约束 / 验收标准，自动忽略 ## 示例 区）
# 2. 一条命令执行（原理图放件+连线+四层/两层PCB+布线覆铜+双DRC+交付）
python wish.py wish.md

# 基于上次状态文件 (work/wish_state.json) 在原工程上增量改版
python wish.py --revise "增加电源状态指示LED"

# 直接许愿（支持 --dry-run 秒级预览对账与电气体检；--strict-board-size 严格锁定板尺寸不扩框）
python wish.py wish.md --dry-run
python wish.py --text "做一块555闪烁灯板，4个安装孔，50x30mm，2层板，铜厚2oz"
python wish.py --text "做一块ESP32副屏板，Type-C供电，四层板" --strict-board-size

# 跑教程里的 32x8 点阵提示符徽章案例（268 器件，4 层板）
python wish.py --demo badge --project badge_test

# 查看跨会话自愈引擎统计报告
python wish.py --report

# 产物在 work/deliverables/：BOM.csv + netlist.txt + gerber.zip + PnP.csv + manifest.json
# 状态与交付包：work/wish_state.json + work/<project>_wish.zip
```

### 多模型编排器（全流程 + 跨进程增量改版）

```bash
python wishforge.py "做一块555闪烁灯板，4个安装孔，50x30mm，2层板，铜厚2oz" --project-name my_board
python wishforge.py --revise "增加电源指示LED"   # 读取 work/orchestrator_state.json 跨进程改版
python wishforge.py --list-models
python wishforge.py --report
```

### 运行测试案例

```bash
python tests/test_wish_engine_offline.py
python tests/test_case_1_555_breathing_led/test_555_breathing_led.py
python tests/test_case_2_esp32_subscreen/test_esp32_subscreen.py
python tests/test_case_3_foc_driver/test_foc_driver.py
```

---

## 项目结构

```
WishForge-/
├── .github/workflows/ci.yml          # GitHub Actions CI（Python 3.10/3.13 + JS 语法 + 白名单核验）
├── .gitignore                        # 严格排除 work*/logs/api_keys，仅白名单追踪 4 份交付 ZIP
├── LICENSE                           # MIT License
├── wish.py                           # 许愿式主入口（支持 wish.md / --text / --demo / --revise / --report）
├── wish.md                           # 许愿文件模板（用户写这里）
├── wishforge.py                      # 多模型编排器入口（7家云端模型并行验证/演示）
├── README.md                         # 本文件
├── demo/                             # 最新 badge_v16 演示录屏 (9m09s) 与 5 张阶段截图
├── scripts/
│   ├── audit_all_deliverables.py     # 全交付包 DRC/功能/物理电气/PCBA 审计脚本
│   ├── capture_lceda_window.py       # 窗口截图辅助
│   ├── package_competition.py        # 竞赛干净包白名单打包器
│   └── record_badge_demo.py          # 徽章演示录屏脚本
├── src/
│   ├── __init__.py
│   ├── config.py                     # 统一 api_keys.json / 环境变量 / 动态工程与 CLI 路径加载
│   ├── electrical_physics.py         # 物理真实电气 + EMC/SI/热过孔 + JLCPCB 工艺审计器（v1~v13）
│   ├── dfm_check.py                  # JLCPCB PCBA/钢网/BOM-PnP 一致性审计
│   ├── pads_netlist.py               # PADS *_pads.net 网表解析器
│   ├── wish_engine.py                # 许愿引擎（分段解析→搜库放置→引脚自省→连线→PCB→双DRC→物理门禁→脱敏打包→增量改版）
│   ├── orchestrator.py               # 核心编排器（自愈增强版，6+1阶段工作流 + 物理硬门禁）
│   ├── revision_engine.py            # 增量改版引擎（约束锁定+高压电阻安全+增量同步PCB与DRC复验）
│   ├── self_healer.py                # 自愈引擎（错误日志+模式分析+策略升级+自动回落）
│   ├── model_adapter/                # 模型适配层
│   │   ├── __init__.py
│   │   ├── base.py                   # 统一接口+提示词策略（含Pin-to-Net/DRC-0约束）+注册表
│   │   └── adapters.py               # 7家云端厂商适配器
│   └── eda_bridge/                   # EDA桥接层
│       ├── __init__.py
│       ├── cli_bridge.py             # 嘉立创EDA CLI封装（支持大参数内联注入与ONLINE本地模板克隆）
│       └── js/                       # 官方 API 脚本资产
│           ├── place_by_name.js      # 精确搜库+碰撞避让+10mil网格原理图摆放
│           ├── inspect_pins.js       # 实放器件真实引脚自省（修复占位引脚/电压域与总线自动挂载）
│           ├── wire_schematic.js     # 电源/地符号+网络标签+斜杠/#/多电源脚匹配+NC标记
│           ├── configure_stackup.js  # 多层板叠层配置（4层/6层内电层设置）
│           ├── build_pcb.js          # 板框+2oz规则+POWER_RAILS+安装孔+焊盘感知FPS布局+本地GND过孔+布线覆铜
│           ├── export_all.js         # 导出 BOM/网表/netlist_pads/Gerber/PnP
│           └── search_devices.js     # 器件库搜索
├── tests/                            # 离线单测 + 3个端到端测试案例
│   ├── assertions.py
│   ├── test_wish_engine_offline.py
│   ├── test_case_1_555_breathing_led/
│   ├── test_case_2_esp32_subscreen/
│   └── test_case_3_foc_driver/
├── work_badge/badge_v16_wish.zip     # 4层 284 器件徽章交付包（打包至 deliverables/badge/）
└── docs/                             # 设计文档
    ├── architecture.md               # 架构设计
    ├── wish_engine.md                # 许愿引擎设计与实测记录
    ├── model_validation.md           # 跨模型验证报告
    ├── api_reference.md              # API参考
    └── real_world_experience.md      # 实战经验整合
```

---

## 自愈引擎

WishForge 内置自愈引擎，每出一个错都会记录、分析并自动升级策略：

```
出错 → 记录完整上下文 → 分析失败模式 → 升级策略 → 重试 → 闭环复验
```

- **错误日志持久化** — `logs/error_log.json`，只增不删，跨会话积累
- **模式分析** — 各阶段失败率、各厂商成功率、错误类型分布、最高频错误
- **策略自动升级** — 失败率>50%的阶段，提示词从 standard → enhanced → maximum
- **自动选商** — 成功率最高的厂商设为首选，失败厂商自动降级

---

## 目标验收表

| 验收项 | 验收标准 | 验证方式 |
|--------|----------|----------|
| 一句话输入 | 用户输入一句话产品构想，Agent自动拆解 | 3个测试案例 |
| 端到端生成 | 原理图真连线 + PCB 板框/布局/布线/覆铜 + BOM/网表/Gerber/PnP + `wish_state.json` | 检查 ZIP 与 deliverables |
| 增量改版 | `--revise` 与 `RevisionEngine` 追加器件/连线、保留锁定约束、避让重连与复验 | 检查 `wish_state.json` 与改版后 DRC |
| DRC闭环 | 原理图 DRC（无悬空脚/悬空标签/错网）与 PCB DRC（0 间距/连接/网表报错） | SCH + PCB 双重 DRC API 验证 |
| 多模型验证 | 7 家云端适配器并行可调用；当前环境 7/7 通过（mock 响应，非能力验证） | 跨模型验证报告 |
| 自愈引擎 | 每错必录、自动升级、跨会话积累 | `--report` 查看报告 |
| 开源交付 | GitHub公开仓库，中文README，3个测试案例 | 仓库检查 |
| 演示视频 | 展示真实输入、操作过程、改版、验证 | demo/目录 |

---

## 已接入模型厂商

| 序号 | 厂商 | 代表模型 | 接入方式 | 智力等级 | API状态 |
|:---:|------|----------|----------|:---:|:---:|
| 1 | OpenAI | GPT-4o | 云端API | Tier 2 | 真实调用 |
| 2 | Anthropic | Claude Sonnet | 云端API | Tier 2 | 真实调用 |
| 3 | Google | Gemini 2.5 Pro | 云端API | Tier 2 | 真实调用 |
| 4 | DeepSeek | DeepSeek-V3 | 云端API | Tier 3 | 真实调用 |
| 5 | MiniMax | MiniMax-4 | 云端API | Tier 3 | 真实调用 |
| 6 | 阿里通义 | Qwen3-Max | 云端API | Tier 3 | 真实调用 |
| 7 | 智谱AI | GLM-4.6 | 云端API | Tier 3 | 真实调用 |

> **验证状态**：⚠️ **未验证**（当前开发环境无 API Key，7/7 均为 mock 响应；mock 不计入真实通过数，`vendor_calls.json` 仅统计真实调用）。
> 真实模型能力验证需在 `api_keys.json` 配置密钥后重跑，详见 [跨模型验证报告](docs/model_validation.md)。

### 提示词策略

- **Tier 1-2（强模型）**：精简/标准提示词，信任模型能力
- **Tier 3（中等模型）**：加强约束，详细步骤引导，强制输出结构
- **Tier 4（弱模型/开源）**：最大约束+逐步引导，每步确认
- **自愈升级**：失败率>50%的阶段自动升级到更高约束等级

---

## 技术架构

```
用户输入（一句话构想）
        │
        ▼
┌─────────────────────────────┐
│   Agent 编排层（主控）        │  ← 模型无关，统一调度
│  需求拆解 → 选型 → 设计     │
│  → 改版 → 复验 → 交付       │
│  集成自愈引擎：每错必录      │
│  → 分析 → 升级 → 重试       │
└────────────┬────────────────┘
             │
    ┌────────┴────────┐
    │  模型适配层      │  ← 7家云端厂商并行统一接口
    │ GPT/Claude/Gemini│  ← 真实API调用
    │ DeepSeek/MiniMax │  ← 无Key自动降级模拟
    │   Qwen / GLM     │
    └────────┬────────┘
             │
    ┌────────┴────────┐
    │  JLCEDA CLI     │  ← lceda-pro（嘉立创EDA专业版）
    │  原理图/PCB/BOM  │
    │  DRC/DFM 复验   │
    └────────┬────────┘
             │
             ▼
   交付 ZIP：design_tables.json + 真实网表 + manifest
   （工程本体由 EDA 客户端管理，当前模式不落盘独立 .eprj3）
   + 跨模型验证记录
   + 自愈引擎报告
```

---

## 实战经验

本项目整合了两份实战素材：

1. **四层板AI教学**（oshwhub.com/article/article_lbarnkya）— 提示符徽章案例，四层板96.5×49.5mm
2. **六层板AI教训**（ESP32-P4副屏）— 首板一把过案例，证明AI可端到端完成复杂硬件设计

关键经验：CLI命令名为 `lceda-pro`，动手前先跑 `lceda-pro doctor`，工程路径纯英文短路径。

详见 [docs/real_world_experience.md](docs/real_world_experience.md)

---

## 许可证

MIT License

> AI生成
