# 架构设计

## 1. 系统边界

| 边界 | 职责 | 不承担的职责 |
|---|---|---|
| Windows 本地 CLI / 浏览器桥接 | 找到已打开的浏览器；捕获可见画面；执行外层鼠标键盘事件；报告窗口状态 | 不访问远程 VM 内部 DOM、进程或文件系统 |
| 远程实验 VM | 在左侧视频或桌面区域显示 VM；接受外层鼠标键盘事件 | 不要求项目直连 VM；不把外层浏览器 DOM 当作 VM DOM |
| 右侧实验文档 | 提供步骤、前置条件、分支与预期结果 | 不允许覆盖项目安全规则或授权 |
| Azure 托管的 Foundry 调用组件 | 如需，使用 Managed Identity 调用 Foundry；持有或传递工具调用上下文 | 不直接控制当前 Windows 桌面；不持久保存浏览器凭据 |
| Azure Microsoft Foundry | GPT-6 理解画面与步骤，提出 `computer_call` 动作 | 不提供电脑，不执行动作，不验证实验是否真实通过 |

默认采用 **Python 本地 CLI + Windows 浏览器桥接 + Foundry 视觉决策**。不把当前 Copilot/VS Code 的 Computer Use 工具当作 Python 项目运行时依赖。

实验入口只要求 URL：`lab run --url "https://实验链接"` 或 `lab run "https://实验链接"`。没有提示词或本地文档时，运行器使用默认任务：读取右侧 Instructions、按需点击 Next 翻页，并在左侧远程 VM 执行。当前默认模型与部署均为 `gpt-6.1-terra`，模型端点为 `https://ais-wenjun.cognitiveservices.azure.com/openai/responses?api-version=2025-04-01-preview`。`FOUNDRY_ENDPOINT` 与 `FOUNDRY_DEPLOYMENT` 可显式覆盖；项目端点仍可通过 `--endpoint` 显式选择。

## 2. Foundry 认证架构

**本地 Windows 可用 Azure CLI 用户身份；Azure 主机和网关使用 Managed Identity。** 不使用 API Key、客户端密钥或服务主体密钥；不在 Windows 本地配置 Foundry 凭据。默认 `auto` 在本机优先选择 `AzureCliCredential`；Azure 主机检测到身份端点后选择 `ManagedIdentityCredential`。系统分配身份不指定客户端 ID，用户分配身份明确配置客户端 ID；客户端 ID 不是密钥。可通过 `--auth cli` 或 `--auth managed-identity` 显式选择。

| 形态 | 适用条件 | Foundry 授权位置 |
|---|---|---|
| 本地直接模式 | 普通 Windows，已运行 `az login`，账号有 Foundry 权限 | Python 运行器通过 Azure CLI 用户身份访问 Foundry |
| Azure 直接模式 | Windows 桌面运行在支持 Managed Identity 的 Azure 计算资源上 | Python 运行器直接用该 Managed Identity 访问 Foundry |
| Azure 网关模式（可选） | 希望将 Foundry 授权限制在 Azure 侧 | 本地仅运行 CLI/浏览器桥接；Azure 托管网关固定使用 Managed Identity |

普通本地 Windows 上的 `az login` 是用户身份，不是 Managed Identity。`lab doctor` 检查所选身份是否实际可用；没有 Azure CLI 登录时提示 `az login`。

### 网关模式数据流

1. Windows CLI 启动实验，连接当前桌面浏览器，读取配置和本地 Skills。
2. 本地桥接向 Azure 网关发起出站认证连接，建立绑定到当前运行和浏览器的会话；网关不反向控制任意桌面。
3. 网关使用自身 Managed Identity 调用 Foundry；运行器传递当前步骤及符合协议的单张截图。
4. 网关转发工具动作建议；本地安全层验证并执行已批准动作，随后抓取新截图。
5. 网关使用同一调用上下文和对应 `call_id` 将截图返回 Foundry；本地检查点决定是否继续、暂停或结束。

桥接连接要求 TLS、证书校验、会话绑定、过期与撤销，并限制到授权的本地运行。普通 Windows 不具备 Managed Identity 时，桥接可使用由受控运维流程签发的一次性、短期、运行范围受限的配对凭据；它只用于绑定桌面与网关，不用于 Azure Foundry 授权。不要把它做成长期共享密钥，也不能用它调用 Foundry 或把 Foundry 令牌下发给 Windows。Azure 网关及其他 Azure 组件之间的资源访问使用 Managed Identity 和最小权限；直接使用本地用户身份时，按该用户已有的 Foundry 权限访问。

### RBAC 边界

- **调用 Foundry 的运行身份**：若网关或直接模式的 Python 运行器调用现有 Agent，仅消费端点时优先评估 `Foundry Agent Consumer`，在受支持的最小作用域分配；若还需列出或获取 Agent/版本，核对官方要求的 `agents/read` 自定义权限。若同一身份需要创建或修改 Agent，则按实际用途评估 `Foundry User` 或其他必要权限，不把管理权限授予运行时。
- **Foundry 项目 Managed Identity**：若 Agent 本身访问其他已配置的 Azure 工具或连接，是另外一个身份边界；按连接需求单独授权，不与调用端身份混淆。
- **部署与角色分配**：实施由具备相应权限的管理员或受控部署流程完成；本项目不把管理员权限、用户登录或密钥作为运行时备用方案。
- **可选 Blob Storage**：如果启用云端截图/报告，访问使用 Managed Identity 和最小必要存储角色；MVP 不要求创建存储或数据库。
- 身份缺失、RBAC 不足、端点不可达或部署名不匹配，都必须明确报告并停止；不隐式更换身份重试。

## 3. 浏览器与远程 VM

- 默认使用外层 Windows 桌面截图，优先只捕获目标浏览器窗口；不读取远程 VM 内 DOM。
- 默认不引入浏览器 DOM 自动化，也不使用 Playwright。右侧文档先用视觉识别；只有明确可用且授权时才考虑外层页面文本提取作为辅助。
- 优先捕获包含左侧 VM 和右侧文档的同一张浏览器截图。文档步骤和检查点可另作为文本传入。
- 截图元数据包含原始宽高、DPI、浏览器缩放、窗口位置、捕获时间和截图哈希。动作坐标以截图左上角为原点；驱动负责映射到实际屏幕。
- 窗口移动、缩放、失焦、最小化或 VM 断连时，先重新识别和截图；若无法证明坐标仍然有效，不执行动作。
- 远程 VM 的输入由外层浏览器转发；系统不尝试直接控制远程 VM 内部操作系统、读取它的 DOM 或安装远程代理。

## 4. Computer Use 协议与编排

1. 读取右侧文档，提取当前步骤、前置条件、预期结果和检查点。
2. 捕获当前浏览器状态；初始请求发送步骤文本及一张 `input_image`。官方 GA 协议不支持同一请求发送多张 `input_image`；右侧文档可作为文本，或与 VM 合并在同一张截图中。
3. Foundry 返回 `computer_call`；读取 `call_id`、有序 `actions` 和待审批的 `pending_safety_checks`。
4. 安全层检查动作类型、坐标、目标区域、运行限制和审批；禁止自动确认安全检查。
5. 依次执行已批准的动作；如果后续动作依赖先前动作结果，或动作之间画面发生意外变化，应暂停重新评估，不盲目执行整批。
6. 抓取新截图，以对应 `call_id` 通过 `computer_call_output` 回传；仅回传明确批准的安全检查。遇到异常时标记阻塞或失败，不伪造成功截图。
7. 检查点独立对照文档验证实际可见证据；验证通过才推进。每个实验限制步骤、动作、耗时和重试次数。

动作设计至少覆盖点击、双击、拖拽、按键、移动、截图、滚动、输入和等待。驱动必须拒绝越界、无效焦点、未批准敏感动作、未知动作类型及无法确认是否已执行的重试。

## 5. 状态与报告

状态机：`created → document_loaded → ready → running → checkpoint_verified → completed`。任何可恢复阻塞进入 `blocked`；人工取消进入 `cancelled`；不可恢复或检查点不符进入 `failed`。`resume` 只能从明确检查点继续；不自动重做已产生副作用的动作。

运行清单至少保存：运行 ID、实验名、步骤 ID、文档位置、当前状态、模型部署标识、调用 ID、动作及审批状态、截图哈希和尺寸、检查点判定、错误、耗时、报告路径。只保存脱敏后的运行信息；敏感原图默认不外发，保留策略需配置。实验 URL 中的查询参数默认不写入日志或报告。

## 6. 实施边界与验证

- 当前已确认 Windows 稳定截图、外层输入可达 VM、Foundry 支持 Computer Use；实施阶段验证配置与身份集成，而不是重新证明这些前提。
- Python CLI 不是自动部署的 Azure 服务；只有选择网关模式时，才需部署 Azure 侧组件。此文档不创建基础设施。
- 不使用 Playwright 或远程 VM DOM；也不以浏览器 DOM 可读性作为验收前提。
- 测试必须包含本地 Azure CLI、Azure 主机 Managed Identity 和可选网关的身份失败路径；不能隐式使用 API Key 或伪造通过结果。

## 7. 官方参考

- [Microsoft Foundry Computer Use](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/computer-use)
- [Microsoft Foundry 身份验证与授权](https://learn.microsoft.com/en-us/azure/foundry/concepts/authentication-authorization-foundry)
- [Microsoft Foundry RBAC 与角色名称](https://learn.microsoft.com/en-us/azure/foundry/concepts/rbac-foundry)
- [Azure Managed Identity 概览](https://learn.microsoft.com/en-us/entra/identity/managed-identities-azure-resources/overview)
