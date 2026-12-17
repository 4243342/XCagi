# AIOPEN 开放智控 — 接入指南

> 「我是 AI 的工具」。AIOPEN 由原「Qclaw龙虾生态」toA 升级而来：让任何外部
> AI Agent（Cursor、Claude、OpenClaw、自研程序…）通过 **MCP** 或 **REST API**
> 调用 XCAGI 的业务能力，并以 **虚拟光标** 真实操作 XCAGI 前端页面。
>
> 产品版本与发布身份以 [VERSION.md](../VERSION.md) 和实际部署回执为准。

## 端点总览

| 端点 | 说明 | 鉴权 |
|---|---|---|
| `GET /api/aiopen/guide` | **接入说明**（供其他 AI 阅读后自行配置 MCP；`?format=markdown` 纯文本） | 公开 |
| `GET /api/aiopen/install` | **MCP 安装包**（Cursor deep link / stdio / mcp-remote） | 公开 |
| `GET /api/aiopen/manifest` | 协议工具说明（业务能力须按账号另行发现） | 公开 |
| `POST /api/aiopen/mcp` | MCP Streamable HTTP（JSON-RPC 2.0） | `X-AIOPEN-Key` |
| `POST /api/aiopen/invoke` | REST 通用工具调用 `{tool, args}` | `X-AIOPEN-Key` |
| `GET /api/aiopen/catalog/operations` | **系统地图**：运行时能力目录（关键字/风险/工具集过滤、分页） | `X-AIOPEN-Key` |
| `GET /api/aiopen/catalog/operations/{operation_id}` | 单个 operation 的语义卡片 | `X-AIOPEN-Key` |
| `GET /api/aiopen/catalog/schema/{entity}` | 实体字段字典（来自 OpenAPI） | `X-AIOPEN-Key` |
| `GET /api/aiopen/coverage` | 开放面覆盖度（规模、风险分布、语义覆盖率） | `X-AIOPEN-Key` |
| `GET /api/aiopen/panel` 等 | 控制台（Key / 会话 / 开关） | LAN 门禁及管理身份 |
| `WS /api/aiopen/ws` | 前端 screen 端（虚拟光标）连接 | 有效会话、来源及屏幕归属 |

旧 `/api/ai/qclaw/*` 路由、`api_call` 工具和 OpenClaw 独立聊天代理入口已删除；客户端须使用本页统一契约。

## API Key

- 在有效登录会话中，由管理员在 **AI生态应用 → AIOPEN 开放智控** 面板生成业务 Key；绑定真实账号、租户与当前会话授权，凭据记录沿用现有持久仓储。
- 环境变量 `AIOPEN_API_KEY` 和历史未绑定身份的 Key 只认证传输，不授予业务或屏幕权限。业务调用须重新签发身份绑定的 Key。
- 未配置 Key 时拒绝匿名调用。账号停用、会话过期/注销、权限变化和 Key 撤销都会在执行前重新检查。

请求头：`X-AIOPEN-Key: <你的 Key>`。

## 发给其他 AI（推荐小白用法）

在 AIOPEN 面板点 **「复制说明链接」** 或 **「复制给 AI 的提示语」**，粘贴给任意 AI。
对方会打开 `GET /api/aiopen/guide?format=markdown` 阅读完整步骤，并向你索取连接口令后自行写入 MCP 配置。

示例提示语（面板一键复制）：

```
请打开并阅读以下 XCAGI AIOPEN 接入说明，然后帮我完成 MCP 配置并验证连接：
http://<主机>/api/aiopen/guide?format=markdown
```

## MCP 接入（Cursor / Claude）

**推荐**：在 AIOPEN 面板 **选择 AI 软件**（Cursor / Claude / VS Code 等）一键安装或复制配置；
或 `GET /api/aiopen/install` 取 `clients[]` 完整安装包。

三种传输方式（install 端点均返回），**六种 AI 客户端**（`clients` 数组）：

| 客户端 | 方式 | 说明 |
|---|---|---|
| **Cursor** | 一键 deep link | `~/.cursor/mcp.json` |
| **Claude Desktop** | 复制 JSON | `claude_desktop_config.json` + npx mcp-remote |
| **VS Code** | 一键 / 复制 | MCP 扩展 |
| **Windsurf** | 复制 JSON | `mcp_config.json` |
| **Trae** | 复制 JSON | Trae MCP 设置 |
| **其他** | 复制 JSON | Cherry Studio / Chatbox 等 |

传输方式：

| 方式 | 适用 | 说明 |
|---|---|---|
| **url** | Cursor / Windsurf / Trae | 原生 HTTP MCP，`url` + `headers` |
| **mcp-remote** | Claude / VS Code / 通用 | `npx -y mcp-remote <mcp_url> --header X-AIOPEN-Key:...` |
| **stdio** | 无 npx 环境 | `python3 xc/scripts/dev/aiopen_mcp_stdio.py` 本地桥接 |

手动 `mcp.json` 示例（Cursor：`~/.cursor/mcp.json`）：

```json
{
  "mcpServers": {
    "xcagi-aiopen": {
      "url": "http://<XCAGI主机>:5100/api/aiopen/mcp",
      "headers": { "X-AIOPEN-Key": "<你的 API Key>" }
    }
  }
}
```

支持的 JSON-RPC 方法：`initialize`、`tools/list`、`tools/call`、`ping`、
`notifications/initialized`（notification 返回 202），以及只读资源
`resources/list`、`resources/templates/list`、`resources/read`。

响应头：`MCP-Protocol-Version`、`Mcp-Session-Id`（initialize 时下发）。
`tools/call` 返回人类可读文本（非原始 JSON  dump）。

## REST 接入

```bash
# 列出工具
curl http://localhost:5000/api/aiopen/manifest

# 调用工具
curl -X POST http://localhost:5000/api/aiopen/invoke \
  -H 'Content-Type: application/json' \
  -H 'X-AIOPEN-Key: <你的 API Key>' \
  -d '{"tool": "chat", "args": {"message": "查询我有权查看的任务", "request_id": "client-turn-001"}}'
```

## 工具清单

| 工具 | 说明 |
|---|---|
| `api_catalog` | 列出当前账号真正可用的能力与员工 |
| `knowledge_search` | 在系统地图中按关键字检索 operation（含风险、scope、使用时机） |
| `operation_describe` | 读取单个 operation 的完整语义卡片 |
| `operation_call` | 按权威能力 ID 和 params 进入共享权限、审批、幂等与核验链 |
| `chat` | 用稳定请求 ID 登记自然语言任务，由固定 Codex 运行时执行并沿原任务链核验 |
| `capability_loop` | 发现并抽样执行当前账号可用的明确只读能力，核对原执行回执；不证明写入或 UI 完整就绪 |
| `ui_sessions` | 列出在线虚拟光标 screen 会话 |
| `ui_snapshot` | 可访问性树快照：每个节点分配稳定 `ref`，附角色 / 可访问名称 / 状态 / 位置；`selector` 仅作兼容回退 |
| `ui_navigate` | 前端路由跳转（router.push） |
| `ui_click` | 虚拟光标移动并真实点击（`ref` 优先，兼容 selector / 可见文本） |
| `ui_type` | 输入框写值（原型 setter + input/change 事件，兼容 v-model） |
| `ui_select` | 下拉选择：原生 select 按 value/文本选中，自定义下拉点开后按 label 匹配 |
| `ui_upload` | 向 file input 投放文件（同源 Agent 产物 url / base64 / 纯文本），派发 input/change |
| `ui_wait` | 轮询等待元素出现/消失、页面文本或 URL 变化（最长 15s） |
| `ui_verify` | 校验元素存在、控件值、页面文本与 URL，逐项返回结论 |
| `ui_screenshot` | DOM 重绘截图（html-to-image，MIT），返回 data_url 与尺寸；不含跨域 iframe/视频 |
| `ui_scroll` | 滚动页面或将元素滚动到可见区域 |

`POST /api/aiopen/loop/verify` 运行与 `capability_loop` 相同的只读自检。历史白名单配置不会授予能力权限，也不会创建独立执行入口。

## 系统地图（知）

可执行目录在运行时投影权威 `ToolActionSpecV2`，按当前账号有效授权筛选。
每条能力带原始工具、动作、参数 schema、风险、幂等/只读属性与
`scope=capability.<tool_id>.<action>`。OpenAPI 只补 HTTP 资源和字段说明；
`app/application/aiopen/overlay/operations.yaml` 只补语义，不授予执行权限。
这里的系统能力地图不是企业业务数据地图。

MCP 只读资源：

| URI | 内容 |
|---|---|
| `xcmax://catalog/operations` | 当前账号可见的能力及非执行资源说明 |
| `xcmax://catalog/operation/{operation_id}` | 单个 operation 语义卡片 |
| `xcmax://catalog/schema/{entity}` | 实体字段字典（OpenAPI components.schemas） |

推荐顺序：`knowledge_search` → `operation_describe` → `operation_call`。

### 统一能力执行契约

ToolSpec 是工具、动作、Schema、权限与风险的唯一事实源。AIOPEN、Workflow 与小C读取同一目录；OpenAPI 路径只是 `http_resource` 元数据，不能据路径猜测能力或直接执行写入。

`api_catalog` / `knowledge_search` 按当前有效账号、租户、Mod、员工授权和 API Key scope 返回可用能力。执行用 `operation_call`：`operation_id=capability.<tool_id>.<action>`、`params`、稳定 `request_id`。REST 客户端使用 `POST /api/tools/execute` 的同一契约；原 `api_call` 工具与任意路径 HTTP 执行器已删除。

业务 Key 在已登录会话签发时绑定原身份，权限降级、注销、过期或撤销后不能继续执行。旧无身份 Key 和环境 Key 只认证传输，不授予企业业务权限；在有效登录下重新签发。查询目录不是授权，执行仍复核权限。Key scope 使用 `capability.<tool_id>.<action>`，限制同时进入审批摘要和持久任务。

原 AIOPEN 独立写开关、自动批准危险动作、审批消费实现和初始化脚本已删除。审批、幂等、队列与核验复用 AgentTask → AgentRun → AgentStep；同号改参数/授权范围冲突，审批通过只续原任务。REST/MCP 保留业务 run_id、task_id、approval_request_id，追踪不能覆盖它们。`chat` 同样要求 request_id，原子登记后由既有队列执行。

语义 overlay 仅补使用说明，不改变能力权限、Schema、风险或是否可执行。未取得独立业务证据的写入保持待核验；unknown 不自动重新提交。

OpenClaw 聊天使用 `openclaw.chat` 能力，经原任务审批后只调用批准的当前网关；网络响应不能代替最终业务证据。客来来能力同样绑定当前账号连接及授权范围，重新配对或撤销后原审批失效。对原运行的核验使用 `GET /api/agent/runs/{run_id}/verification` 与 `POST /api/agent/runs/{run_id}/verify`，只读核对原业务结果，不重新发送副作用。

## 虚拟光标（AI 模拟操作）

页面加载后自动静默待命，**不需要用户先点任何开关**：

1. 打开 XCAGI 页面即在后台连接 `WS /api/aiopen/ws` 并登记为受控屏幕
2. 待命期间不显示光标和徽标；外部 Agent 下发 `ui_*` 指令时才出现
3. 执行 `ui_click` / `ui_type` 时出现蓝色虚拟光标与「AI 点击/输入」标签，并短暂显示「AI 正在操作本页」徽标
4. 用户可在 **AIOPEN 开放智控 → 更多设置** 关闭「本页待命」，关闭状态会持久化（`localStorage`）

安全边界不变：仍需服务端「允许 AI 远程操控」总开关与有效 `X-AIOPEN-Key`，屏幕按用户与租户授权。

典型流程：`ui_snapshot` 取节点 `ref` → `ui_click {"ref": "e3"}` 或
`ui_click {"text": "员工商店"}` → `ui_wait` 等待结果 → `ui_verify` 校验 → 必要时
`ui_screenshot` 留证。`ref` 只在下一次 `ui_snapshot` 前有效，页面重渲染后会自动失效，
需重新快照；找不到时会明确提示。输入后可用 `ui_verify {"ref": "e5", "value": "..."}`
确认写值生效。

`ui_select` 对原生 `select` 直接按 `value`/文本选中；对 Element Plus / Ant 等自定义
下拉，会真实点开再按 `label` 匹配可见选项。`ui_upload` 的 `url` 仅支持同源
`/api/agent/runs/{run_id}/artifacts/{artifact_id}` 文件产物下载地址（不含查询或片段），沿用服务端用户、租户和文件摘要校验；其他文件使用 `base64` 或 `text`，由浏览器合成 `File` 后写入 `input.files`。

### 指令协议（screen 端 WS）

服务端 → 前端：

```json
{ "type": "command", "id": "<hex>", "action": "click", "timeout_ms": 10000, "params": { "selector": "#btn" } }
```

前端 → 服务端回执：

```json
{ "type": "result", "id": "<hex>", "result": { "success": true, "clicked": "保存" } }
```

`action ∈ snapshot | navigate | click | type | select | upload | wait | verify | screenshot | scroll`；
普通操作回执超时 10s，`wait`/`upload` 20s，`screenshot` 30s。

## Computer Use：桌面与浏览器执行器

智能聊天的既有 `desktop_automation` 工具增加 `computer_status`、`computer_observe`、`computer_execute`、`computer_stop`、`computer_result` 动作。执行沿用统一 Agent 的身份、审批和 `run_id`；本节不为外部 AIOPEN Key 增加直接桌面控制权限。先观察、再执行、再读回检查，回执区分动作执行与结果核验。写动作结果未知时不自动重放。

在 `xc/` 的运行环境安装锁定的可选执行器：

```bash
uv sync --frozen --extra server-api --extra computer-use
uv run --frozen --extra server-api --extra computer-use python -m playwright install chromium
```

| 服务端配置 | 作用 |
|---|---|
| `XCAGI_COMPUTER_USE_ENABLED=1` | 显式开启 Computer Use；默认关闭 |
| `XCAGI_COMPUTER_USE_USER_ID`、`XCAGI_COMPUTER_USE_TENANT_ID` | 将桌面与浏览器执行器绑定到一个用户和租户；桌面操作还必须处于 `desktop_mode` |
| `XCAGI_COMPUTER_USE_ALLOWED_ORIGINS` | 浏览器允许访问的 origin JSON 数组，例如 `["https://example.com"]`；按实际目标配置 |
| `XCAGI_COMPUTER_USE_BROWSER_EXECUTABLE` | 可选：受控、已安装 Chromium 的可执行文件路径；不读取已有用户 profile |
| `XCAGI_COMPUTER_USE_HEADFUL=1` | 可选：浏览器显示窗口，与桌面输入/观察共用设备锁；默认无界面，需要浏览器沙箱可用 |

例如，提交 `desktop_automation.computer_execute` 的参数如下；必须由既有 Agent 审批后执行，不能把 `approved` 或身份字段加进参数自行放行。服务端允许的 origin 需包含示例站点。

```json
{
  "request_id": "browser-check-001",
  "target": "browser",
  "steps": [{"action": "navigate", "url": "https://example.com/"}],
  "verification": {"kind": "url", "expected": "https://example.com/"}
}
```

在 Computer Use 浏览器任务中，`{"kind":"checked","target":{"label":"已保存的选择"},"expected":false}` 使用 JSON 布尔值。核验提交结果时，定位服务器返回的回单控件。Agent 冻结预期，执行器读取实际选中状态，`computer_result` 可按原 `request_id` 查回。

浏览器每次调用使用新的隔离 Context，首步必须为 `navigate`，不接管已有登录浏览器。支持按角色、标签、测试 ID 或 CSS 定位后点击、填值、按键、选择和勾选；使用 Playwright 的可操作性等待与后置断言。当前拦截全部 HTTP 重定向、WebSocket、Service Worker、弹窗和下载，因此依赖登录跳转或流式长连接的网站不在本版已验证范围内。单次最多 20 步、浏览器总时限 60 秒，执行后返回截图与标记为不可信外部内容的 ARIA 快照。

桌面通过 PyAutoGUI 操作主显示器，保留四角 FailSafe 与任务停止；当前控制范围为已解锁的主显示器。先执行 `computer_observe`，将返回的 `snapshot_id` 传入桌面执行参数；快照 120 秒有效、只使用一次，执行前画面或尺寸变化会拒绝原坐标动作，需重新观察和审批。输入坐标使用 `input_width/input_height`，像素核验使用截图的物理尺寸。macOS 需要本机录屏和辅助功能授权；Linux 需要可用的 X11 会话与截图系统依赖。ASCII 使用键盘输入，Unicode 借助经格式检查的纯文本剪贴板；图片、文件、富文本或格式无法可靠确定时拒绝这一路径，不覆盖原内容。Linux Unicode 输入需 `xclip` 能枚举 `TARGETS`。批次前、每次复制及恢复前均重查格式；检测到剪贴板被其他程序替换时不强行恢复。

桌面文字点击支持一次一个目标。例如先执行 `computer_observe {"grounding_query":"保存"}`，查看截图并用它的 `snapshot_id` 审批 `steps: [{"action":"click_text","text":"保存"}]`。执行时重新读取控件或 OCR，再检查截图。对 Windows 和 macOS 原生按钮核对原窗口、进程、按钮 ID 和名称；对 OCR 目标核对唯一文字、屏幕尺寸和输入坐标。若画面变化但仍找到同一文字目标，执行器记录零输入并返回 `recovery.snapshot_id`。服务即时响应含新截图，持久化回执保留快照 ID。Agent 对照本机回执确认零输入后，既有规划器可在原任务修订步骤，再用新的请求 ID 与审批执行。目标重复、来源变化或原生窗口更换时需要重新观察。出现可能已点击的回执时应从业务系统核对原结果。

图标定位可在 `computer_observe` 中传入 `{"grounding_query":"工具栏上的打印机图标","grounding_mode":"visual"}`。在执行桌面宿主安装项目的 `ml` 依赖，准备与 UI-TARS-1.5-7B 兼容的完整本地模型目录，并将 `XCAGI_COMPUTER_USE_VLM_PATH` 设为其绝对路径。显式选择视觉模式时，执行器依次检查原生控件、OCR 和本地模型。若返回 `source=local_ui_tars` 和唯一候选，审阅截图后，用原 `snapshot_id` 审批单步 `{"action":"click_visual","query":"工具栏上的打印机图标","x":318,"y":146}`。示例中的坐标须换成该次观察返回的输入坐标。执行前重新推理并核对原截图与候选，位置变化时需要审阅新观察并重新审批。下面的专项验收在两张交换图标位置的合成画面上运行真实权重，经过同一审批和回执链，用测试输入设备记录点击。

```bash
XCAGI_COMPUTER_USE_VLM_LIVE=1 uv run --locked --extra dev --extra ml --with torchvision==0.28.0 python -m pytest -q -o addopts= tests/test_computer_use_vlm_live.py
```

`computer_observe({"app_id":"erp"})` 请求只观察宿主已登记的 ERP 应用。当前各平台适配器仅提供主屏捕获，工具返回 `computer_application_capture_unsupported`。该次调用不捕获图像、控件或文字，不签发可供 `computer_execute` 使用的快照。`computer_status.application_capture_supported` 返回本宿主对此模式的支持状态。

在安装 `computer-use` 可选依赖并授予所需权限的 Windows 或 macOS 桌面，`computer_observe {"include_controls":true}` 同时返回前台窗口的 `native_controls`。界面标签是外部应用提供的数据。由 Agent 审批一个独立步骤，例如 `{"action":"invoke_button","automation_id":"SaveOrder"}`，并在原 `computer_execute` 请求中携带观察返回的 `snapshot_id`。执行器复查原进程、前台窗口、完整扫描及唯一可用的按钮，Windows 通过 UI Automation 的 InvokePattern 执行，macOS 通过 Accessibility 的 AXPress 执行。提供单次整屏捕获接口的 macOS 使用 ScreenCaptureKit 获取完整主显示器，观察结果中的 `capture_method` 为 `screencapturekit`。旧系统沿用原截图方式。定位和执行前均核对完整画面，画面发生变化时需要重新观察。控件不可用或观察截断时可重新观察。提交结果仍需按业务单号回读。

若目标是确认销售订单，可在原请求声明 `"verification":{"sales_order_state":{"order_id":42,"from":"quote","to":"confirmed"}}`。执行器以当前用户的销售权限在所属租户读取指定订单，先核对起始状态，动作后再读目标状态。回执证明这笔订单在两次读取间发生了指定变化。涉及并发操作时，确认唯一变更来源还需要独立审计记录。

桌面“另存为”支持导出内容已知的 TXT 或 CSV。Windows 和 Linux X11 需先聚焦可接收绝对路径的文件名框并观察。macOS 需在独立的系统保存面板内聚焦文件名框，执行 `computer_observe {"include_controls":true}`，确认 `native_controls.native_save_panel` 为 `true`。三端使用相同审批步骤 `"steps":[{"action":"type_output_path"},{"action":"press","keys":["enter"]}]`。同时在 `verification.output_file` 声明文件名 `name`、预期字节数 `size_bytes` 和原始字节的 `sha256`（64 位小写十六进制）。支持范围为 1 字节至 1 MiB。宿主为本次调用分配新路径，保存后重新读取文件，校验大小和摘要，通过后归档到原任务。再次读取同一请求的回执可取得产物记录。macOS 会在原进程的文件夹导航面板输入宿主生成的专用目录，返回原保存面板核对目录和文件名后确认保存。应用工作文件保留在该专用目录。普通窗口、应用自定义对话框以及未能识别的面板布局会停止操作。

`verification` 缺失或不成立时，动作即使已发出也不返回成功；桌面像素条件仅证明视觉状态，不能代替业务结果核验。发生中断或回执未知时保留原 `request_id`，用 `computer_result {"request_id":"..."}` 读取回执并核对实际效果，不生成新请求重放原输入。`computer_stop` 记录停止请求，在执行检查点生效，返回 `stop_requested` 不代表操作系统已经停止。额外防重放回执只保存摘要和效果元数据；完整工具输出仍遵循既有 Agent 任务审计存储规则，可能包含截图和页面内容。

可选包缺失、权限未满足或没有活动桌面时应报告能力不可用。macOS 默认随包安装桌面驱动和 RapidOCR，可通过 `XCAGI_BUNDLE_COMPUTER_USE=0` 关闭。其他平台通过 `XCAGI_BUNDLE_COMPUTER_USE=1` 启用打包。Mac 管理中心点「本机小X」并在线登录管理员账号，企业用户直接登录小C工作台。选择「本机控制」并确认本次授权。管理端小X在「全权限自动」对话内可按本次授权直接操作键鼠，手动和普通自动仍逐次审批。电脑指令在本机对话提交，远端管理页面无法调用本机 IPC。退出登录、重启桌面端或点击「停止控制」后授权失效。已有设备策略优先。此开关不下载或内嵌 Chromium：运行时使用已部署的匹配浏览器，或通过上述可执行文件路径配置受控 Chromium。源码回归和打包配置检查不代表 Windows/macOS 安装包真机验收通过。组件来源、固定版本和许可见 [README 开源组件选型](../README.md#开源组件选型)。

同一连接按 FIFO 串行执行。超时或调用取消时，服务端发送 `{"type":"cancel","id":"<hex>"}`；前端在下一次副作用前检查取消与截止时间，上传取文件使用可取消请求。已经发出的点击或网络请求不能撤销，超时必须先核对，不能自动重放。回执必须包含布尔 `success`；缺失或类型错误不能当成功。`ref` 失效时拒绝调用，不回退到 `selector`/`text` 猜另一个控件。输入值、口令、验证码与私密字段不进入光标操作日志。

## Agent 浏览器执行闭环

### 入口与复用边界

现有 Agent 的工具目录提供三条入口，继续使用现有模型网关和规划器：

| 入口 | 执行位置 | 完成依据 |
|---|---|---|
| `aiopen.ui_*` | 当前账号和租户的 XCAGI 页面 | 写操作只说明动作已执行；批准计划必须包含同屏幕、依赖于写操作的 `ui_verify` 回读 |
| `browser.observe` / `browser.execute` | 每任务新建的 Playwright Chromium context | observe 返回未信任页面快照；execute 必须执行 `verify`，核验全通过才能 `verified=true` |
| 本地已配置的 Playwright MCP | 原账号、租户、任务所属的持久 worker 与浏览器代次 | 写前冻结具体后置条件，写后只读新快照；整体目标仍由原循环末端等待与快照核验 |

三条入口均从 `AgentToolExecutor` 到现有 dispatcher，验证签名会话、运行归属、完整存储计划、当前步骤、标准幂等键、租约与审批记录。spawn 通过独立服务端参数传递租约代次，并恢复调用方 workflow 数据库，模型字段不能冒充租约。写操作先落现有幂等账本，未知结果保留原任务待核对；手工调用 dispatcher、模型自带身份字段或页面文字都不能授权。内部光标由 HTTP 进程持有，因此隔离 Agent 子进程通过仅限 loopback 的 HTTP 桥接调用原有 `/api/aiopen/invoke`，使用按账号/租户、单动作、单次配额、短期有效的临时 Key，调用结束撤销。原任务编号不被 HTTP 子轨迹覆盖。

独立核验接入原 `result_verification`：执行前冻结原调用身份、参数和具体断言，执行后先持久化原回执再回查。原生浏览器与 `computer_execute` 读取原制品或效果记录，核对观察摘要、时间及文件字节，只证明记录时的 DOM、像素或文件完整性，不宣称当前页面仍相同。AIOPEN 通过原屏幕的 `ui_verify`、MCP 通过原 worker 的只读快照核对新状态；会话丢失不新建浏览器。点击等动作没有可区分的后置条件、权限已撤销或回查失败时保持 `inconclusive`。所有这些证据均明确 `business_effect_verified=false`，业务交易仍需原业务来源核验；重新核验不会重放输入。

内部 Agent 的 `ui_*` 写操作 Schema 要求非空白 `session_id`，计划只接受不含 `branches` 的依赖图；后续同屏幕 `ui_verify` 必须同时存在于尚可执行的持久化步骤中。外部 REST/MCP 原有定义不受这项 Agent 约束修改。

`browser.execute` 一次包含最多 30 步。支持 role/name、label、text、selector 与 frame 定位，动作包括 click、fill、select、check、press、upload、download；locator 不唯一时拒绝。每步可附 `verify` 等待业务回执，再执行下一步；任务末尾 `verify` 必填，支持 text、value、visible、checked、url。checked 读取复选框或单选按钮的选中状态，expected 须显式填写字符串 "true" 或 "false"。页面 DOM 成功不替代业务事实，调用方应核验订单号、明确状态或下载内容等与目标有关的证据。

### 安装与配置

在运行 Agent 子进程的宿主安装锁定依赖和官方浏览器：

```bash
cd FHD
uv sync --frozen --extra server-api --extra browser
.venv/bin/python -m playwright install --with-deps chromium
export XCAGI_BROWSER_ALLOWED_ORIGINS='{"7":["https://erp.example.com"]}'
export XCAGI_AIOPEN_INTERNAL_URL='http://127.0.0.1:5000'
```

`7` 是示例租户，域名应替换为实际授权站点。配置没有对应租户时拒绝执行；不接受通配符、路径、账号口令或模型传入白名单。资源域名、登录跳转域名必须逐项显式批准。可通过宿主配置 `XCAGI_BROWSER_EXECUTABLE` 指定受维护的 Chromium；模型不能指定二进制、启动参数、本地文件路径、任意 JavaScript 或共享浏览器 profile。Chromium sandbox 保持开启，无法启动时失败。

浏览器任务复用 psutil 7.2.2 对 worker、驱动和已观测浏览器后代合计 RSS，预算取 `XCAGI_TOOL_MEMORY_MB`，默认 2048 MiB。父进程在启动放行、运行等待、流式排空和接受回执前检查；不可观察或超额均停止，已放行的任务标记结果未知并禁止自动重放。子进程放行前仍用原地址空间限制，确认受监督后仅恢复继承的地址空间上限；默认 CPU 60 秒、句柄 256 及 Chromium sandbox 保留。其他工具沿用原地址空间限制。采样 RSS 会重复计共享页，也有采样间短时超额和未观测后代的边界；需要内核硬限制的部署应使用 [cgroup v2 memory controller](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory)，不将轮询当作内核隔离。

以下仅为进入现有审批流程的计划参数示例，不是直接执行端点：

```json
{
  "tool_id": "browser",
  "action": "execute",
  "params": {
    "url": "https://erp.example.com/orders/new",
    "steps": [
      {"action": "fill", "locator": {"label": "客户名称"}, "value": "示例客户"},
      {"action": "click", "locator": {"role": "button", "name": "保存"},
       "verify": [{"kind": "text", "locator": {"selector": "#receipt"}, "expected": "保存成功"}]},
      {"action": "download", "locator": {"role": "link", "name": "下载回执"}}
    ],
    "verify": [{"kind": "text", "locator": {"selector": "#receipt"}, "expected": "保存成功"}],
    "screenshot": true
  }
}
```

上传只接受已有 Agent 文件产物的 `run_id` / `artifact_id`，服务端复验所属账号、租户、摘要和 25 MiB 总大小后读取。下载在点击前注册监听，关闭 context 前保存，产物总接受大小最多 25 MiB；文件名由系统生成并保留安全后缀，随后写入现有不可变产物存储，返回原有账号/租户受控下载 URI。支持现有 xls/xlsm/xlsx/csv/pdf/docx/pptx 与新增 png/json/txt，格式清单复用同一产物存储契约。不支持或保存失败的附件逐项标记 `not_saved`，已观察的执行结果、步骤及核验仍写入回执；整体交付不报告成功、不自动重放。公共执行器保留已保存附件和原失败信息，供任务关联与受控下载；回执本身无法保存时明确报告失败。截图遮罩表单输入区域，JSON 回执避免重复保存输入值；任意页面正文与下载内容仍按用户业务数据处理。

### 已发现缺口与当前处理

此表覆盖本次实际审查的内部页面、Agent 执行器、MCP 适配和 Codex 接入，不表示已对全仓所有业务或任意网站做完生产验收。

| 缺口 | 对应组件与当前处理 | 保留边界 |
|---|---|---|
| 工具目录有 ui_*，统一 dispatcher 没有 aiopen 路由 | 接入现有 Agent dispatcher 与 HTTP 桥接 | 只接受受信任务上下文 |
| spawn 子进程读不到内存 WebSocket hub | 复用现有 REST/Key 注册表抵达持屏进程 | 当前要求单持屏服务实例；跨 worker 路由未实现 |
| 子进程丢失队列代次与审批数据库绑定 | 复用受信租约传递/恢复及调用方 workflow 会话 | 租约失效后拒绝新动作；已经发出的外站请求不能撤销 |
| 缺失 success 被当成功、MCP 错误字段漏读 | 严格布尔回执；兼容固定 MCP SDK 的 snake_case/camelCase | 外部服务器的语义仍是不可信声明 |
| MCP schema 在注册时丢失 | 保留完整嵌套 input_schema；工具契约透传 | readonly 需本地配置与服务器标注同时满足 |
| 指令并发、失效 ref 退回模糊定位 | FIFO、不可复用引用、失效拒绝 | 动态页面应重新 snapshot |
| 超时后动作继续排队、上传阻塞后续任务 | 截止时间、cancel 协议、AbortController；前端命令预算最多 30 秒，非法时长立即过期 | 已发生的事件不能撤销 |
| 账号/租户/审批与任务未完整绑定 | 复用签名会话、持久化审批、步骤与计划、标准幂等键 | 页面不能提升权限 |
| 已执行写入在失败后可能重放 | 任务写前占用；异常回执 unknown 且不重试 | 外部站点不提供原子事务，不能宣称恰好一次 |
| 点击完成等同业务成功 | 当前页面要求依赖回读；外站必填 verify 与可选步骤断言 | 断言内容需要与业务目标相关 |
| 无外站浏览器执行层 | 薄适配复用 Playwright 1.65.1 | 操作限批准来源和固定动作，不支持任意脚本 |
| 逐调用 MCP 会话丢失页面状态 | Playwright MCP 按原账号、租户和任务保留同一 worker/会话代次；原生 browser.execute 在一次 context 内执行 | 原浏览器丢失后禁止替换会话继续，未实现跨宿主页面恢复 |
| 上传路径与下载临时文件缺乏归属，附件失败丢失原核验 | 复用现有摘要校验与产物下载权限；逐附件保存并保留原执行证据，公共执行器传递可下载回执 | 未支持格式标记未保存；交付不完整时保留待核对并禁止重放 |
| Cookie/profile 跨任务污染 | 每任务独立 context，禁止共享 profile | 登录持久化、MFA/验证码及人工接管尚未实现 |
| 脱敏仅覆盖日志，快照/截图仍可泄露输入 | 内部光标与外站表单快照/截图分别处理 | 任意网页文本不能自动证明无敏感信息 |
| iframe 内输入未被顶层截图遮罩 | 截图保守遮罩整个 iframe/frame/object/embed 区域 | frame 内核验沿用 locator，截图不展示嵌入页面正文 |
| 站点跳转/子资源可越过初始 URL 限制 | 每跳 exact-origin 校验，阻断 WebSocket/Service Worker；observe 仅 GET/HEAD | 来源限制不是 OS 网络沙箱；未实现 DNS/IP 钉住与流式传输配额 |
| 外部 AIOPEN 客户端只有事后轨迹 | 本次受控 Agent 入口复用写前账本 | 直接外部 REST/MCP 多次调用不具备端到端幂等保证 |
| Codex CLI 错误可能被直接回复/流式链路当完成 | 非零/未知退出、超时或缺终态保留部分输出并显式失败；直答、fallback、消息回填和开发循环不再提升为完成 | 已验证真实子进程协议边界；Codex 原生 JSONL 全部事件、实际模型及业务任务仍需分别验收 |
| 生产 2 GiB 虚拟地址上限阻止 Chromium 启动 | 真实 CPU/FD 与 AS-only 对照定位，复用 psutil 的整树 RSS 预算与已有握手、截止和回收器 | RSS 采样不是内核硬限制；保留外部继承的限制，严格隔离依赖宿主 cgroup 等机制 |
| 单测可通过但没有真实浏览器验收 | 专项 CI 强制真实 Chromium，缺依赖/启动失败/skip 均失败 | CI 成功只证明合成站点集成，实际模型、业务站点与生产仍需验收 |

### 验证与回滚

`tests/test_application/test_aiopen_agent_bridge.py` 使用真实 SQLite、会话签名、审批消耗、Agent executor 与 FastAPI route 验证身份和幂等；只替换 HTTP 传输与 screen。`test_browser_tool.py` 核对授权与实际产物存储；`test_surface_worker.py` 经真实 spawn 验证租约、原 workflow 数据库和默认资源限制下的 Playwright 驱动，页面效果仍为替身。`test_mcp_tools.py` 使用固定 SDK 的真实 stdio 子进程。`tests/test_infrastructure/test_browser_runtime.py` 在合成 HTTP 站点上验证表单、上传、提交、下载、回读、隔离、超时、iframe 截图遮罩和默认资源限制下的真实 Chromium。

`test_browser_agent_e2e.py` 复用真实会话、审批和产物夹具，经原 AgentToolExecutor 启动真实 Chromium，完成表单、归属文件上传、提交及下载回执，再以新子进程读取同一幂等结果并断言网站只收到一次提交。专项 CI 为此使用独立 JUnit，缺报告或跳过均失败，并记录服务器依赖锁摘要及实际版本。

真实浏览器门禁设置 `XCMAX_BROWSER_REQUIRE_REAL=1`，本地依赖缺失或 sandbox 启动失败时的 skip 不算通过。线上启用需另外核对安装版本、租户站点、真实模型任务、实际业务回执与生产 SHA；可先移除对应租户的站点配置以停止新外站任务，未知旧任务仍须回读核对。

`test_codex_cli_receipts.py` 用实际子进程验证非零退出、stdout/输出文件部分内容、硬截止和流结束；失败只记录一次，不进入开发循环的验证、修复或发布。与既有 Codex/Claude/Cursor 和权限用例合计 916 项本地通过；这证明 Python CLI 适配的失败传播，不代表已连接真实模型或完成 Codex 原生 JSONL 工具事件的验收。
## 安全模型

- 公开 manifest 只描述协议；invoke/mcp 需要有效 Key，企业业务执行还要有仍有效的账号绑定、当前权限及契约 scope。
- 任意 URL、请求体身份或白名单不能替代能力授权；不同传输最终进入同一执行链。
- `ui_*` 受双重开关约束：服务端「远程操控总开关」+ 浏览器端「本页待命」开关
  （默认开启、静默待命；用户明确关闭后以 localStorage 持久化为准）
- 面板与 keys 管理端点同时核对管理身份；签发业务 Key 必须有真实会话。

## 技术方案

开放面的能力模型、权限矩阵与分期落地见
[`docs/architecture/AIOPEN_FULL_SURFACE.md`](architecture/AIOPEN_FULL_SURFACE.md)。

## 相关代码

- 后端：`app/application/capability_catalog.py` · `app/application/tools/registered_capabilities.py` ·
  `app/application/aiopen/service.py` · `app/fastapi_routes/ai_open.py` · `app/infrastructure/aiopen/cursor_hub.py`
- 前端：`src/components/aiopen/AIOpenPanel.vue` ·
  `src/components/aiopen/VirtualCursorOverlay.vue` · `src/composables/useAiOpenCursor.ts`
- 测试：`tests/test_aiopen.py`

### 本机员工定时登记及补跑

管理端既有本机 cron 执行接口可提交 JSON `{"schedule_enabled": true}`
登记当前已登录、已获员工执行权限的账号，或提交 `{"schedule_enabled": false}`
撤销后续自动轮次。登记不执行员工、不创建审批、不借用其他账号；
账号绑定失效时仅可在原签名及授权范围不变的有效会话续绑，否则重新登记，撤销不取消已进入原任务队列的业务。
启用登记时可传 `effective_start`、`effective_end`。两项为含明确时区偏移的 ISO 8601 时间，
例如 `2027-01-01T00:00:00+08:00`，宿主统一按 UTC 保存。起始瞬间包含在内，结束瞬间除外。
未提供的边界沿用原值，显式传 `null` 清除该边界。旧登记默认长期有效。期限变更更新登记代际，
计划槽与实际入账时间必须同时在有效期内。已入队业务保留原生命周期。员工空间的详情可编辑 UTC 有效期。
列表返回 `effective_start`、`effective_end` 及宿主计算的 `registration_status`（active、upcoming、expired、disabled、invalid）。
列表中的 `registration_enabled` / `registration_required` 区分显式登记、停用、历史运行绑定和未登记。
管理端启动最多补当天已到期的一轮；若已有延后登记的冻结轮次，则继续核对该轮。登记前的轮次不会派发；
原 SQL 任务、审批、执行租约和未知副作用仍是唯一执行权威。
员工协作关系 `depends_on` 与定时前置依赖不同；仅在 manifest
`employee_config_v2.metadata.schedule.depends_on` 显式声明定时前置时，
自动执行才会等待同账号、对应上游最近到期轮次且不晚于本轮次的完成回执。上游时区或排期不同可以跨日。
