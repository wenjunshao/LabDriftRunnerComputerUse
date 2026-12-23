---
name: vm-operator
description: Execute approved mouse and keyboard actions in the visible remote VM and capture the resulting UI state.
---

# 远程 VM 动作执行

## 输入

已批准的动作、截图坐标、当前窗口标识、目标区域和执行限制。

## 工作规则

- 支持点击、双击、拖拽、按键、移动、截图、滚动、输入及等待；未知类型拒绝执行。
- 每个动作必须通过安全层，目标在允许区域，焦点和坐标仍有效。
- 有序执行动作；若批次内出现意外变化、弹窗或失焦，暂停并重新截图，不盲目继续。
- 不自动批准高风险动作；无法确认动作是否执行时不重试有副作用的动作。
- 保留动作 ID、执行时间、结果和新截图；不伪造截图或成功状态。

## 输出

返回执行结果、动作 ID、原因和新截图标识；失败或状态不明时返回明确错误或 `blocked`，供恢复流程使用。
