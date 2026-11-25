# Windows 本机网页连接

本 fork 为 3ds Max 2023–2027 提供独立的浏览器 MCP 入口。桌面客户端仍通过原有的 stdio 命令启动服务。网页使用 `http://127.0.0.1:8766/mcp`。原项目的可选 TCP 监听使用 8765。

## 安装与使用

1. 关闭 3ds Max，运行本 fork 构建的 Windows Setup。安装包携带 Python、本机服务、Max 插件和启动脚本。
2. 在 `%LOCALAPPDATA%\3dsmax-mcp\mcp_config.ini` 配置允许访问的网址。每项只写 HTTPS 协议、域名和必要的端口。示例域名需替换为实际网站。

   ```ini
   [web]
   allowed_origins = https://app.example.com, https://studio.example.com:8443
   ```

   已有配置优先。缺少此项时使用发行包默认值。显式留空会关闭网页接入。本仓库模板的默认值为空，可在打包时指定。修改后关闭所有 Max 窗口，等本机服务退出，再启动 Max。
3. 在 Max 的自定义用户界面中找到 **MCP → MCP Web Connection** 动作，可绑定为工具栏按钮或快捷键。打开面板，查看本机服务状态和场景，生成六位配对码。
4. 在已允许的网站点击连接，按 Chrome 提示授权本机访问，并输入配对码。新配对的网站可以调用与桌面端一样的脚本工具，以当前 Windows 用户身份执行脚本。同一配对码最多有六次尝试机会，有效期五分钟。需要切断浏览器授权时，在 Max 面板撤销配对。

同一 Windows 用户的多个 Max 共用一个服务。固定端口已被占用时，面板会显示错误详情。端口可达只说明有进程监听。配对、身份验证、实例选择和场景绑定分别进行。

## 本机接口

浏览器直连本机服务，网站后端无需持有本机凭证。所有请求均校验 Host 和精确 Origin。网页关闭后，本机可能完成已提交的操作。

| 请求 | 行为 |
| --- | --- |
| `GET /health` | 返回服务名、协议和版本，用于初步诊断。 |
| `POST /pair` | 发送 JSON `{"code":"012345"}`，取得 `token`、`token_type`、`device_id`。凭证只对配对时的网站来源有效。 |
| `GET /health?device_id=…&nonce=…` | 已配对设备可在发送长期凭证前验证服务。生成 32 字节随机数，转为小写十六进制 nonce。用 ASCII 字符串 `3dsmax-mcp:health-key:v1:` 拼接 token 后计算 SHA-256，以摘要字节为 HMAC 密钥，对原始随机字节计算 HMAC-SHA256。比较返回的十六进制 `proof`。请求中只携带设备 ID 和 nonce。 |
| `/mcp` | 使用标准 Streamable HTTP 连接桌面 MCP 服务。每次请求带 `Authorization: Bearer <token>`，初始化后也带上服务器返回的 `Mcp-Session-Id`。 |
| `/scene/mcp` | 提供场景绑定、操作编号和建模回执的兼容入口。同样要求配对。 |

### 桌面工具与会话

`/mcp` 为每个 MCP 会话启动独立的桌面服务进程。使用相同配置时，两种传输的初始化说明、工具名称、参数、返回值、资源和提示词由同一份实现提供。一个浏览器窗口选择 Max 实例只影响其自己的 MCP 会话。客户端断开连接后可以用原会话 ID 继续；服务重启或会话过期返回 404 时需重新初始化并重新选择目标。

网页端和桌面端都读取 `mcp_config.ini` 的 `[mcp]` 段。默认的 `tool_profile = code` 提供 `run_python` 和实例路由工具，脚本可通过 `mx.tools` 调用建模工具。要在 `tools/list` 里直接显示完整工具集，请设置 `tool_profile = full`，然后初始化新会话。`tool_docs` 控制工具说明的详略。若某个桌面客户端单独设置了 `MCP_TOOL_PROFILE` 或 `MCP_TOOL_DOCS`，该环境覆盖只作用于继承它的服务进程。

桌面工具沿用 stdio 的返回格式和执行语义。例如直接截图工具可能返回 Windows 文件路径，`run_python` 可以通过 `mx.show` 返回图像。断线后应先核实已提交的写入，自动重发可能重复修改场景。

### 原有六工具的兼容入口

使用 `bind_scene`、`apply_scene_edits` 或 `get_operation_status` 的客户端请将地址改为 `/scene/mcp`。旧版配对凭证可继续用于此入口；要使用 `/mcp` 的桌面脚本权限，需要从 Max 生成新的配对码。以下工具及回执规则适用于 `/scene/mcp`。

| 工具 | 用法 |
| --- | --- |
| `list_max_instances` | 列出可连接的 Max 进程。多个实例时让用户选择窗口。 |
| `bind_scene` | 用 PID 绑定当前场景，取得当前设备专用的 `binding`。在对话中保存该值。切换文件、重置场景或重启 Max 后需重新绑定。 |
| `query_scene` | 读取对象句柄、选择、世界包围盒、位置和尺寸。结果有数量上限，需检查 `truncated`。目标有歧义时，请用户在 Max 选中对象，再读取选择。 |
| `capture_viewport` | 返回当前场景活动视口的 PNG 图像内容。 |
| `apply_scene_edits` | 一次提交 1–128 个 `create_box` 或 `update_box` 编辑，成功时合并为一次 Max 撤销。用句柄更新对象。位置是世界坐标下包围盒底面中心，单位为毫米。写入的尺寸是 Box 自身的 X/Y/Z 尺寸，查询中的 `box_size_mm` 对应这些参数，`size_mm` 是世界包围盒尺寸。 |
| `get_operation_status` | 按原 `binding` 和 `operation_id` 查询结果，适用于刷新、断线和服务重启。 |

每次新写操作在首次发送前保存唯一的 `operation_id`、绑定和参数。重复提交相同内容会复用已有记录，同一编号提交不同内容会报错。修改工具返回 `running`、`succeeded`、`failed` 或 `unknown`。遇到 `unknown` 时查询原编号，本机会尝试读取 Max 回执。若 Max 已退出、场景已替换或回执已过期，则查询原场景并由用户核实。创建新编号会成为一次新的写入。

## 构建与验证

Windows x64 构建环境需要 Visual Studio 2022 的 C++ 工作负载、CMake、uv、PowerShell 7.3 或更新版本、Inno Setup 6，以及 2023–2027 各年份的 3ds Max SDK。从仓库根目录运行以下命令。将示例来源替换为发布域名。

```powershell
pwsh -File packaging/windows/build.ps1 -DefaultOrigin 'https://app.example.com'
```

打包脚本依次编译五个年份的原生插件和 Python 扩展，并将安装程序生成到 `dist`。只有单个年份 SDK 的开发机可以按高级指南先编译该年份，使用源码安装，然后运行实机测试。[单年份构建步骤](ADVANCED.md#building-the-native-bridge)

装好后打开 Max，使用包含本仓库锁定依赖的 Python 运行下列测试。脚本只连接本机，通过命令行提示接收 Max 的一次性配对码；传入 Origin 不会访问对应网站。

```powershell
uv run --locked --no-install-project python packaging/windows/smoke_web.py --origin https://app.example.com
```

默认先将 `/mcp` 与直接启动的 stdio 对比，检查初始化信息、完整工具定义、提示词、资源和实例查询结果。随后通过 `/scene/mcp` 验证绑定、场景读取和真实截图。只比较两种传输时可加 `--handshake-only`。要分别验收 `code` 和 `full`，先切换本机配置，再用相应的 `--profile code` 或 `--profile full` 执行一次。

若打开多个 Max，追加 `--pid <PID>`。在**空白测试场景**上追加 `--table --check-undo`，脚本会创建一张五部件桌子，重复同一请求以验证去重，把桌子从 1200 mm 加长到 1600 mm，检查腿的位置和所有尺寸，再提示在 Max 中撤销一次并验证还原。

发布时应按年份分别记录构建与运行结果。另需在 Windows 上检查双实例同时启动、最后一个实例退出、端口被占用、写入前切换文件和撤销配对，以及使用既有桌面配置进行 stdio 回归。
