# 实战经验整合

## 来源

1. **四层板AI教学** — [oshwhub.com/article/article_lbarnkya](https://oshwhub.com/article/article_lbarnkya)
   - 标题：【教程】用 AI 调用嘉立创EDA专业版 CLI 设计 PCB
   - 案例：提示符徽章（32×8红色LED点阵，HT16K33A×2驱动，CH32V203C8T6主控，四层板96.5×49.5mm）
   - 1.2万阅读，21赞

2. **六层板AI教训** — [oshwhub.com/li-chuang-kai-fa-ban/project_tboybngb](https://oshwhub.com/li-chuang-kai-fa-ban/project_tboybngb)
   - 案例：ESP32-P4副屏（10.1寸MIPI屏，立创泰山派）
   - 用户原话："我就向 AI 许了个愿，把手头的立创泰山派10.1英寸MIPI屏做成电脑副屏。PCB怎么排、线怎么走，我没给任何专项提示词。但首板一把过。"

## 关键经验提炼

### 1. CLI命令

| 项目 | 错误认知 | 实战确认 |
|------|----------|----------|
| CLI命令名 | easyeda-cli.exe | **lceda-pro** |
| CLI位置 | 独立可执行文件 | 内置于嘉立创EDA专业版桌面客户端（4.1.70+） |
| 模式 | 需登录 | 默认半离线模式，无需登录 |
| 健康检查 | 无 | **lceda-pro doctor** 确认端点状态 |

### 2. 工作流实战步骤

```
检查CLI (lceda-pro doctor)
    ↓
新建/打开工程
    ↓
原理图设计
    ↓
PCB布局布线
    ↓
DRC清零
    ↓
导出Gerber、BOM、坐标文件
    ↓
PCB下单
```

### 3. 提示词结构（实战验证）

**准备提示词**（发送给Agent的第一个提示词）：
```
请协助我通过嘉立创EDA专业版客户端的命令行（lceda-pro）完成设计任务，要求如下：
1.严格遵循https://prodocs.lceda.cn/storage/texts/api/guide/cli-for-ai.md中的步骤执行；
2.动手前先通过lceda-pro doctor确认端点连接状态，并向我确认工程名称等信息;
3.关键命令执行后需检查返回值的ok字段与磁盘产物，
完成后汇报工程目录、导出产物路径与会话关闭情况。
```

**设计提示词**（第二个提示词，包含具体设计要求）：
```
用嘉立创EDA 专业版的命令行 lceda-pro，从零做一块「提示符徽章」：
1. 32×8 红色 LED 点阵（0402，256 颗），两颗 HT16K33A 各管半屏，各走一路 I²C，上拉接 5V
2. 主控 CH32V203C8T6 + 12 MHz 晶振；USB-C 供电兼通信，0.75 A 自恢复保险丝，ME6211 出 3V3
3. LSM6DS3TR-C 六轴 IMU 走 SPI；RESET、BOOT、MODE 三个按键；1×4 SWD 排针
4. 四层板 96.5 × 49.5 mm：L1 信号 / In1 GND / In2 5V / L4 信号
5. 每颗料都要有立创编号，选嘉立创贴片库有货的
6. 大体流程：工程创建 → 原理图创建 → 器件选型 → 原理图布局布线 → PCB创建 → 导入变更 → PCB布局布线 → DRC 清零 → 导出 Gerber、BOM、坐标文件 → PCB下单
```

### 4. 四层板叠层标准

```
L1  信号层
In1 GND 层（完整地平面）
In2 5V  层（电源层）
L4  信号层
```

### 5. 已知限制（实战踩坑）

| 限制 | 说明 | 应对 |
|------|------|------|
| AI生成原理图需人工检查 | 每次生成的网表和 BOM 可能不一样 | 必须人工核对网表是否正确 |
| CLI不支持SPICE仿真 | lceda-pro 没有直接执行SPICE仿真的命令 | 仿真需在编辑器里手动完成，或配合外部工具 |
| 不支持PCB电磁热仿真 | 嘉立创EDA目前不支持 | 导出设计后使用外部仿真工具（如KiPI） |
| 3D光追渲染需手动打开 | CLI不支持直接输出3D光追图片 | 在嘉立创EDA客户端里手动打开3D光追预览 |

### 6. 路径要求

- 工程路径必须是**纯英文短路径**，不要有空格
- 不要重命名或移动工程目录
- 不要手动改工程文件——文件夹工程和编辑器是双向同步的

### 7. 模型能力建议

实战经验表明：AI生成的工程强依赖大模型自身能力。
- 最强模型：Claude Opus 5.5, Fable 5.2, GPT 6.2 sol 等
- 国产模型：DeepSeek Harness, WorkBuddy, MiniMax-4 等也可用
- 模型越强，提示词可越精简；模型越弱，需加大约束

## 对WishForge的改进

1. ✅ CLI命令名从 `easyeda-cli.exe` 修正为 `lceda-pro`
2. ✅ 新增 `doctor()` 健康检查方法
3. ✅ 新增阶段0：CLI健康检查
4. ✅ 需求拆解提示词加入实战案例参考
5. ✅ PCB阶段加入四层/六层叠层标准
6. ✅ 原理图阶段加入"AI生成原理图需人工核对网表"实战教训
7. ✅ 工程路径纯英文短路径要求

> AI生成
