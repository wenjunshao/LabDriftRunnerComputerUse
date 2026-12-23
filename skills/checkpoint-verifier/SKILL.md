---
name: checkpoint-verifier
description: Verify visible evidence against documented experiment checkpoints instead of trusting model completion claims.
---

# 检查点验证

## 输入

当前步骤的文档预期、截图、动作记录和已保存的检查点。

## 工作规则

- 按文档预期检查可见结果；保存截图标识、文档定位及判断理由。
- 模型输出“已完成”不等于通过；动作已发送也不等于实验步骤成功。
- 加载中、遮挡、画面不明确或文档预期缺失时返回 `blocked`，不猜测。
- 可见结果与文档明确不符时返回 `failed`，并标注偏差及证据。
- 不把历史截图当作当前证据；不把同一截图用于多个互不相关的检查点。

## 输出

返回 `passed`、`failed` 或 `blocked`，附检查点、证据、原因及建议后续动作。
