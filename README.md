# Lab Drift Runner

基于 Azure Microsoft Foundry GPT-6 和 Computer Use 的 Python 实验自动化项目。目标是：按实验名称运行，按右侧操作文档在左侧远程虚拟机中操作，并生成可追溯的测试报告。

**当前状态：已实现可直接从终端启动的 Python CLI、真实 Windows 浏览器驱动、Foundry Computer Use 循环、离线演示及可选 Azure 网关。没有创建 Azure 资源。**

## 直接从命令行运行

在 Windows PowerShell 中，进入项目目录后：

```powershell
python -m pip install -e .
lab --help
lab windows
lab demo
```

也可以不安装依赖直接启动离线演示：`.\lab.cmd demo` 或 `python lab.py demo`。真实 Foundry 模式需要安装项目依赖，并使用 Azure CLI 用户登录或 Azure 主机的 Managed Identity。

真实实验：只传 URL 即可。浏览器会打开或激活实验页面；模型读取右侧操作文档，按需点击 `Next` 翻页，并在左侧远程虚拟机执行。无需另传提示词或文档文件。

```powershell
lab run --url "https://你的实验链接"
lab run "https://你的实验链接"
lab doctor
```

如需额外提示词或本地文档，可选传 `--prompt`、`--doc ".\my-lab.md"` 或 `--doc-text "..."`。`lab windows` 列出当前可见浏览器窗口；`--window "标题的一部分"` 可选，不是网页 DOM。只传 URL 时，程序会打开/激活实验页面，并选择前台浏览器；如果无法唯一识别，会明确提示指定窗口。默认运行会真正执行模型建议的动作；加 `--read-only` 可只截图和等待，或 `--confirm-each` 逐项确认。模型返回的安全检查始终需要人工批准。可选 `--save-screenshots` 才保存原图；默认遮住顶部 110 像素以隐藏地址栏，若浏览器缩放不同可使用 `--redact-top 140` 调整。

运行实验即授权按文档执行实验范围内的步骤，包括翻页、在虚拟机中访问实验所需网站及操作实验资源；程序不会仅因为访问外部网站或输入内容包含特定关键词而要求再次批准。请确认使用可信的实验文档和隔离的实验环境；平台返回的安全检查仍须人工批准。

输入文档中的多行文本或代码时，程序会指示模型优先使用文本块旁的 `Copy`，再聚焦虚拟机输入框并使用 `Ctrl+V`；提交前检查粘贴结果，而不是点击文档的 `Type` 按钮。此流程依赖模型正确执行及实验环境支持跨虚拟机剪贴板；无法确认粘贴完整时应尝试恢复或报告阻塞。

运行时会输出当前轮次，真实实验不设轮数上限；模型应继续执行直至全部步骤完成，或说明无法继续的原因。如果某个按键或动作暂时不被驱动支持，程序会把错误和最新截图回传给模型，让它重新规划，而不是直接结束。模型未给出动作或明确结果时会重新检查画面；连续三次刷新后仍没有动作或明确结果时，报告阻塞，避免空转。这是模型交互无法继续，不代表实验步骤一定有问题。未获批准的安全检查仍会停止运行。是否真正完成或无法继续依赖模型对画面和文档的判断。

遇到可恢复的错误时，模型应根据最新截图和文档主动制定并执行恢复步骤，然后检查实际结果；例如授权码被拒绝时，可重新发起授权并验证新码，而不是反复提交旧码。模型报告实验步骤失败或阻塞时，无论原因位于结果标记之前还是之后，程序都会重新截图并请求模型分析、执行恢复方案，每个步骤最多重试三次；仍无法完成时停止并报告可能的原因。步骤通过模型返回的文档步骤标识区分；缺少标识时按同一未知步骤计数。模型可用 `LAB_RECOVERY_NOTE` 简要记录问题、可能原因、恢复方法和可见结果；可能原因不等于已验证的根因，记录是否完整取决于模型输出。

真实运行开始时会打印 `runs\<运行ID>\events.jsonl` 的位置；该文件在运行过程中逐行追加恢复记录和动作开始、执行事件。动作执行事件只表示驱动已执行输入，不代表页面操作成功；是否成功需由后续截图和模型核实。启用 `--save-screenshots` 时，截图也会在运行中写入同一目录；最终报告仍为 `report.json`。

报告和截图可能包含登录信息或其他敏感内容，尤其是启用 `--save-screenshots` 时。请妥善保管，不要直接分享；模型被要求不在恢复记录中包含凭据，但不能保证完全脱敏。

模型请求等待时，单次等待最长为 20 秒；未指定时长时默认等待 1 秒。

为避免会话历史超过图片数量限制，程序在单个会话累计约 40 张截图时生成实验进度摘要，然后用原任务、摘要和最新截图开启新会话；步骤重试次数继续保留。摘要由模型生成，仍需依靠模型正确识别进度；若摘要无法解析或不完整，程序会停止而不是盲目重复操作。新会话不代表实验中断后可自动恢复。

## 从 Skillable Studio 无人值守启动实验

```powershell
python -m pip install -e '.[launch]'
lab run "https://labondemand.com/LabProfile/228892"
```

传入 Skillable `LabProfile` 链接会自动开启无人值守流程，无需额外开关：最大化专用 Edge，点击 **Entra ID**，按显示顺序选择微软登录网页中可见的 `@microsoft.com` 工作账号。选择账号前会在原有启动时限内重新确认同一账号，合并同一账号行的嵌套控件，并在最新坐标能命中唯一账号行时点击。真正重复的账号行或被遮挡的点击点不会自动点击；超时日志会记录最后等待原因及各原因的次数，不记录账号。只有 Skillable 在 Launch 前明确拒绝访问、且重新显示账号选择页时，才尝试下一个账号。实验主页就绪后只点击一次 **Launch**，定位并最大化打开的实验窗口，再执行实验。

不读取或配置日常 Edge 用户数据，不选择其他域名的账号。仅支持网页中的账号选择器；如果 Windows 显示独立的系统账号对话框、网页没有可选账号、需要密码/MFA，或 Foundry 要求人工批准，则停止而不等待输入。直接传 `LabClient` URL 的原有流程不变。`LabProfile` 模式不支持 `--window`、`--read-only` 或 `--confirm-each`。

如果指定实验主页已经显示唯一可点击的 **Launch**，优先直接启动，即使另有微软登录标签页。真实运行结束后会生成中文简明日志 `run.log`：先显示结果、问题汇总和动作计数，再列出启动、重试、失焦等关键事件，不逐条打印点击和等待，也不展示账号、动作输入值、页面 URL 或自由文本备注。日志和 HTML 报告按生成机器的系统时区显示时间，并标注 UTC 偏移。原始 `events.jsonl` 实时追加，和 `report.json` 一样保留 UTC 时间供程序分析。`report.json` 的 `issues` 按类别汇总问题，`startup` 保留启动页诊断和主机名（不包含 URL 路径、查询参数或用户信息）。

使用 LabProfile 启动的实验如果 Edge 失焦，每次运行最多自动恢复 3 次：验证仍是本次启动的原标签页和实验客户端 URL，获取前台截图并丢弃当前批次剩余动作，不重放旧坐标。如果实验标签页被关闭、替换或 URL 已变化，宁可停止也不接管另一个会话。普通等待不要求窗口处于前台，但鼠标、键盘和桌面截图仍检查目标窗口。手动选窗的运行不自动抢回焦点。

排查失焦时可用 `lab run "<实验 URL>" --save-screenshots`。简明日志和 HTML 关键时间线以同一个失焦事件编号关联检测和恢复，记录目标与前台 HWND，以及能读取到的进程名、PID、窗口类和所属窗口，不记录窗口标题。专用 Edge 的目标 URL 仅显示站点和 `/LabClient/` 路由，隐藏会话路径、查询参数和片段；不能可靠获取的前台 URL 标为未知。`--save-screenshots` 关联失焦前最后一张有效目标截图、恢复后第一张有效目标截图及采集时间；没有可用截图时不会补拍抢焦窗口或整个桌面。诊断记录不会加入模型请求，旧报告不会补齐未采集的证据。

## Foundry 认证

默认模型与部署均为 `gpt-6.1-terra`。默认使用 Azure AI Foundry Responses v1 端点：`https://aif-labrunner-prod-wus3.cognitiveservices.azure.com/openai/v1/responses`。可用 `--endpoint`、`--model`（或 `--deployment`）覆盖。`--agent` 仅可配合现有 Foundry 项目端点使用已存在的 Agent，不会自动创建。使用 OpenAI 原生 Responses API 与 `computer` 工具；不使用 Playwright，也不读取虚拟机内 DOM。LabProfile 启动和窗口重新确认会通过 CDP 读取外层 Edge 页面。

- 本地 Windows 默认使用当前 Azure CLI 登录身份（`az login`），不要求本机是 Azure VM，也不要求你手动提供密钥。运行 `lab doctor` 检查；若没有登录，先运行 `az login`，再重试。
- Azure 主机自动使用 Managed Identity；也可用 `--auth managed-identity` 强制选择。需要显式本地用户身份时使用 `--auth cli`。不使用 API Key、客户端密钥或服务主体密钥。
- 可选：在 Azure 上运行 `lab gateway --host 0.0.0.0 --port 8765`，网关固定使用 Managed Identity。网关设置 `LAB_GATEWAY_TOKEN`，本机使用同名环境变量及 `--gateway https://你的网关`；这个短期桥接凭据不用于 Foundry 授权。生产应使用 HTTPS 与受控网络。
- 用户分配身份可设置 `AZURE_CLIENT_ID`；系统分配身份不设置。运行身份需要相应的 Foundry 权限；网关与本地桥接的认证是不同边界。
- `lab demo` 不调用 Foundry：打开自带的本地双栏页面，用真实 Windows 鼠标点击按钮，并核验绿色成功标记。它是可在没有 Azure 身份时运行的演示，不冒充真实模型运行。

报告保存在 `runs/`。人工查看请打开运行目录里的 `report.html`，默认显示关键时间线和恢复备注，可展开完整操作时间线。`lab report` 仍输出 JSON；`lab report --summary [报告路径]` 可直接查看最新或指定报告的中文简报，包括旧报告，无需重新运行。传 `--save-screenshots` 时，完整时间线会显示动作后的真实 PNG 缩略图，点击可打开原图；JSON 的 `screenshot` 是相对于报告目录的文件路径，原有 `screenshot_sha256` 仍表示动作前画面的指纹。未启用截图保存时不会写入图片。实验状态为 `passed`、`failed`、`blocked` 或 `cancelled`。真实模式要求模型返回 `LAB_RESULT` 及可见证据，不能只说“完成”。`lab capture --window "标题" --output capture.png` 可只截图。命名实验保存在被 Git 忽略的 `labs.local.json`，其中的实验链接若含令牌不要提交。没有实际的实验链接或运行身份时，不会声称已操作用户实验。

真实运行的实时终端消息会在每轮 Foundry 响应后显示工具调用数、输入、输出、本轮合计、已记录的累计 Token 以及可用的缓存输入量；缺少用量或未收到响应时明确标为未知。`run.log` 和 `report.html` 会汇总 Foundry 返回的输入、输出及总 Token，并显示输入占比、峰值轮次和用量覆盖情况。`events.jsonl` 和 `report.json` 的 `foundry_request` 事件保留逐轮用量与请求阶段，不复制请求正文、截图或鉴权凭据。缓存输入和推理输出是细分项，不重复计入总量。请求计数指运行器调用次数，不包含 SDK 内部重试次数；无响应或响应未提供用量时记为未知而不是零。没有用量记录的旧报告无法回算实际 Token。

## 文档入口

| 文档 | 内容 |
|---|---|
| [开发计划](docs/development-plan.md) | 运行方式、技术栈、实施顺序、里程碑、验收与风险 |
| [架构设计](docs/architecture.md) | 本地浏览器、远程 VM、Foundry、Managed Identity、状态和协议 |
| [Skills 目录](docs/skills.md) | 六个 Skills、输入输出、加载方式、安全边界 |
| [需求记录](.azure/requirements.json) | 需求与已确认的约束 |

## 已确认的约束

- 实验页面可在当前 Windows 桌面稳定截图；远程 VM 可接受外层鼠标键盘事件。
- 目标 Foundry 部署支持 Computer Use；具体部署名、项目端点和身份配置在实施前确认。
- **本地使用 Azure CLI 用户身份，Azure 主机使用 Managed Identity**；不使用 API Key、客户端密钥或服务主体密钥。
- 不使用 Playwright；不读取、注入或依赖远程 VM 内的 DOM。外层浏览器与远程 VM 是两层不同的边界。
- MVP 优先复用已打开的浏览器；支持实验名称和可选 URL。

## 运行形态

本地 Windows 可直接使用 Azure CLI 登录身份；Azure 主机可使用 Managed Identity。可选网关也使用 Managed Identity，Windows 端不保存 Foundry 令牌。三种形态共用同一份实验配置、Skills 和驱动接口，详见[架构设计](docs/architecture.md)。
