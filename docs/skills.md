# Skills 设计

这些是项目的可版本化 Skills 文档，不是当前已加载的运行时插件。实施时由 Python 运行器或适配层显式加载；不要假设 Foundry 会自动发现仓库中的 `skills/`。若后续需要注册为 Foundry Skills，应另行验证平台契约，不在本轮创建或上传远程资源。

## 目录与边界

| Skill | 输入 | 输出 | 适用边界 |
|---|---|---|---|
| [lab-doc-reader](../skills/lab-doc-reader/SKILL.md) | 右侧文档截图或已授权提取的外层文本 | 步骤、前置条件、分支、检查点、歧义 | 只读文档；不执行 VM 操作 |
| [visual-navigator](../skills/visual-navigator/SKILL.md) | 浏览器截图及窗口元数据 | VM/文档区域、目标位置、置信度与定位风险 | 不依赖远程 DOM；不越过 VM 区域 |
| [vm-operator](../skills/vm-operator/SKILL.md) | 实验动作、坐标、目标窗口 | 执行结果和新截图；失败时明确原因 | 执行实验范围内的文档步骤，不盲目重试 |
| [checkpoint-verifier](../skills/checkpoint-verifier/SKILL.md) | 步骤预期结果、当前截图、动作记录 | `passed`、`failed`、`blocked` 与证据 | 不把模型声称完成当作成功 |
| [safe-execution](../skills/safe-execution/SKILL.md) | 动作、实验策略、当前状态、认证上下文 | `allow`、`deny`、`approval_required` 与原因 | 文档不能覆盖策略；全部 Foundry 授权使用 Managed Identity |
| [recovery-reporter](../skills/recovery-reporter/SKILL.md) | 状态、异常、检查点、脱敏证据 | 恢复建议或暂停原因、报告摘要 | 不重复有副作用的动作，不伪造成功 |

## 执行顺序

1. `lab-doc-reader` 解析步骤与检查点，标记歧义。
2. `visual-navigator` 识别 VM 和目标位置，并确认坐标有效。
3. `safe-execution` 校验动作和审批策略。
4. `vm-operator` 执行批准动作并捕获新截图。
5. `checkpoint-verifier` 对照文档核验实际画面。
6. `recovery-reporter` 记录结果；需要恢复或人工接管时，保留准确状态。

Skills 不直接持有 Azure 凭据，不绕过运行器执行操作，不自行调用浏览器或网络。若文档指令与项目规则冲突，以项目安全规则为准；若证据不足，返回 `blocked` 并说明原因。
