# 跨模型验证报告

## 验证方法

使用同一组测试样例（555 呼吸灯板需求拆解），通过 `ModelRegistry.call_all()` 以同一提示词调用全部已注册厂商，记录每家调用是否成功、延迟与 Token 数。

## 实测记录（2026-12-10，无 API Key 环境）

| 厂商 | 配置项 | 等级 | 实测结果 | 说明 |
|------|--------|:---:|:---:|------|
| OpenAI | gpt-4o | tier_2 | ✓ mock | 无 Key，返回模拟 JSON |
| Anthropic | claude-sonnet-4-20250514 | tier_2 | ✓ mock | 无 Key，返回模拟 JSON |
| Google | gemini-2.5-pro | tier_2 | ✓ mock | 无 Key，返回模拟 JSON |
| DeepSeek | deepseek-chat | tier_3 | ✓ mock | 无 Key，返回模拟 JSON |
| MiniMax | MiniMax-4 | tier_3 | ✓ mock | 无 Key，返回模拟 JSON |
| Alibaba | qwen3-max | tier_3 | ✓ mock | 无 Key，返回模拟 JSON |
| ZhipuAI | glm-4.6 | tier_3 | ✓ mock | 无 Key，返回模拟 JSON |

**本环境适配器连通数：7/7。** "通过"仅代表适配器返回了可解析的响应，**不代表产出了高质量电路设计**——无 Key 时返回的是固定 mock JSON，内容不含真实器件选型或引脚连接。

## 待补真实验证

竞赛交付前必须完成以下验证，否则不得声称"7 家真实能力验证通过"：

1. 在 `api_keys.json` 填入真实 API Key（OpenAI / Anthropic / Google / DeepSeek / MiniMax / Alibaba / ZhipuAI），重新运行三个测试案例，把 `context.model_validation` 的成功率、延迟、Token 数与电路质量评分导出到本报告；
2. 对每家产出做自动电气评分与人工复核（JSON 完整性、选型合理性、引脚表正确性），附测试样例、预期结果与运行命令。

## API 调用方式

全部通过 `urllib.request` 调用，零外部依赖：

- OpenAI / DeepSeek / MiniMax / Alibaba / ZhipuAI：OpenAI 兼容接口（`/chat/completions`）
- Anthropic：`/v1/messages`
- Google：`/models/{model}:generateContent`

无 Key 时适配器返回 mock JSON，用于开发调试；**mock 结果不构成模型能力验证证据**。

## 机制升级说明

- `ModelRegistry.call_all()` 已升级为线程池并行调用 7 家厂商，消除串行等待累加延迟。
- 需求拆解阶段引入基于数量对账、Pin-to-Net 网络完整性与基础电力规则的多维度质量评分择优（而非仅按响应时间最快选优）。
- 跨模型验证仍受环境变量/密钥制约：未填真实 Key 时仅验证接口与调度链路。

## 数据诚实性保障（防 mock 误导）

- `SelfHealer.record_model_call(vendor, success, is_mock=...)` 强制隔离真实 API 调用（`real_success`/`real_fail`）与模拟调用（`mock_calls`），mock 响应永不计入厂商成功率，也不会触发 `preferred_vendor` 升级。
- `error_log.json` 每条记录均附带单次运行标识 `run_id`，防止历史调试错误与当次运行结果混淆。
- 交付包 `manifest.json` 显式写入 `model_validation_honesty` 字段，无真实 Key 时标明 `未验证(仅mock响应)`。
