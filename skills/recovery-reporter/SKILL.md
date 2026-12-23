---
name: recovery-reporter
description: Classify interruptions, preserve safe checkpoints, and produce traceable redacted reports.
---

# 恢复与报告

## 输入

运行状态、错误、检查点、动作历史、截图标识和脱敏配置。

## 工作规则

- 区分可安全重试的加载或瞬时网络错误，与必须暂停的断连、失焦、弹窗、凭据缺失及审批阻塞。
- 不重复有副作用或无法确认结果的动作；仅从明确检查点恢复。
- 报告包含运行 ID、实验名、步骤、检查点、动作、原因、耗时和脱敏证据。
- 不把动作发送成功、模型声称完成或旧截图当作实验通过。
- URL 查询参数、令牌、密码及其他敏感信息不得进入报告或日志。

## 输出

返回恢复建议或人工接管原因、检查点位置、最终状态（`passed`、`failed`、`blocked` 或 `cancelled`）及报告摘要。
