# Windows 本机网页连接

本 fork 为 3ds Max 2023–2027 提供独立的浏览器 MCP 入口。桌面客户端仍通过原有的 stdio 命令启动服务。网页默认连接 `http://127.0.0.1:9765/mcp`。原项目的可选 TCP 监听使用 8765。

## 安装与使用

1. 关闭 3ds Max，运行本 fork 构建的 Windows Setup。先选工具模式，再勾选要注册的桌面客户端。

   - **Code** 通过 Python 调用工具，**Full** 在客户端直接列出每个工具。默认的 **Keep my current setting** 沿用当前 Windows 用户的配置，首次安装使用 Code。此设置同时作用于网页和桌面客户端。
   - 客户端可多选。只用网页时可以取消全部勾选。重装时取消某项会跳过该客户端，已有注册会保留。Claude Code 和 Codex 需要各自的 CLI 已在当前用户的 PATH 中。
2. 在 `%LOCALAPPDATA%\3dsmax-mcp\mcp_config.ini` 的 `[web]` 段配置允许访问的网站和本机 HTTP 端口。每个网站只写 HTTPS 协议、域名和必要的端口。示例域名需替换为实际网站。

   ```ini
   [web]
   port = 9765
   allowed_origins = https://app.example.com, https://studio.example.com:8443
   ```

   `port` 可设为 1–65535 的整数。省略时使用 9765。`allowed_origins` 使用现有配置或发行包默认值，可在打包时指定，显式留空会关闭网页接入。修改配置后关闭所有 Max 窗口，等本机服务退出，再启动 Max。若改了端口，网页连接地址也要使用新端口。
3. 在 Max 的自定义用户界面中找到 **MCP → MCP Web Connection** 动作，可绑定为工具栏按钮或快捷键。打开面板，查看本机服务状态和场景，生成六位配对码。
4. 在已允许的网站点击连接，按 Chrome 提示授权本机访问，并输入配对码。新配对的网站可以调用与桌面端一样的脚本工具，以当前 Windows 用户身份执行脚本。同一配对码最多有六次尝试机会，有效期五分钟。需要切断浏览器授权时，在 Max 面板撤销配对。

同一 Windows 用户的多个 Max 共用一个服务。配置的端口已被占用时，面板会显示错误详情。网页配对后，可在当前 MCP 会话中选择要操作的 Max 实例。

## 本机接口

浏览器直连本机服务，网站后端无需持有本机凭证。所有请求均校验 Host 和精确 Origin。网页关闭后，本机可能完成已提交的操作。

| 请求 | 行为 |
| --- | --- |
| `GET /health` | 返回服务名、协议和版本，用于初步诊断。 |
| `POST /pair` | 发送 JSON `{"code":"012345"}`，取得 `token`、`token_type`、`device_id`。凭证只对配对时的网站来源有效。 |
| `GET /health?device_id=…&nonce=…` | 已配对设备可在发送长期凭证前验证服务。生成 32 字节随机数，转为小写十六进制 nonce。用 ASCII 字符串 `3dsmax-mcp:health-key:v1:` 拼接 token 后计算 SHA-256，以摘要字节为 HMAC 密钥，对原始随机字节计算 HMAC-SHA256。比较返回的十六进制 `proof`。请求中只携带设备 ID 和 nonce。 |
| `/mcp` | 使用标准 Streamable HTTP 连接桌面 MCP 服务。每次请求带 `Authorization: Bearer <token>`，初始化后也带上服务器返回的 `Mcp-Session-Id`。 |

### 桌面工具与会话

`/mcp` 为每个 MCP 会话启动独立的桌面服务进程。使用相同配置时，两种传输的初始化说明、工具名称、参数、返回值、资源和提示词由同一份实现提供。一个浏览器窗口选择 Max 实例只影响其自己的 MCP 会话。客户端断开连接后可以用原会话 ID 继续；服务重启或会话过期返回 404 时需重新初始化并重新选择目标。

网页端和桌面端都读取 `mcp_config.ini` 的 `[mcp]` 段。默认的 `tool_profile = code` 提供 `run_python` 和实例路由工具，脚本可通过 `mx.tools` 调用建模工具。要在 `tools/list` 里直接显示完整工具集，请设置 `tool_profile = full`，然后初始化新会话。`tool_docs` 控制工具说明的详略。若某个桌面客户端单独设置了 `MCP_TOOL_PROFILE` 或 `MCP_TOOL_DOCS`，该环境覆盖只作用于继承它的服务进程。

桌面工具沿用 stdio 的返回格式和执行语义。例如直接截图工具可能返回 Windows 文件路径，`run_python` 可以通过 `mx.show` 返回图像。断线后应先核实已提交的写入，自动重发可能重复修改场景。

从旧版六工具接口升级时，请在 Max 面板生成新的配对码，再连接 `/mcp`。

## 构建与验证

Windows x64 构建环境需要 Visual Studio 2022 的 C++ 工作负载、CMake、uv、PowerShell 7.3 或更新版本、Inno Setup 6，以及 2023–2027 各年份的 3ds Max SDK。从仓库根目录运行以下命令。将示例来源替换为发布域名。

```powershell
pwsh -File packaging/windows/build.ps1 -DefaultOrigin 'https://app.example.com'
```

打包脚本依次编译五个年份的原生插件和 Python 扩展，并将安装程序生成到 `dist`。只有单个年份 SDK 的开发机可以按高级指南先编译该年份，使用源码安装，然后运行实机测试。[单年份构建步骤](ADVANCED.md#building-the-native-bridge)

如果当前这次构建已在 `build\windows-web\wheel` 生成 wheel，之后组装 Python 运行时或生成安装包失败，可以给原命令加上 `-ResumeFromWheel`。脚本会用该 wheel 重建运行时和安装包，复用已经编译好的插件。续跑时沿用原来的 `-DefaultOrigin` 和 `-InnoCompiler` 参数。

如果只修改了 Python 安装逻辑（`install.py`）和安装向导（`setup.iss`），在上次完整构建成功的 Windows 源码目录先运行 `uv build --wheel --out-dir .\build\windows-web\wheel`，再用 `-ResumeFromWheel` 打包。这样会将新版 Python 安装逻辑装入运行时，并复用 `native\bin` 中五个年份的插件及已打包的 Max 依赖。修改原生插件后应重新执行完整构建。

装好后打开 Max，使用包含本仓库锁定依赖的 Python 运行下列测试。脚本从本机配置读取 HTTP 端口，也可用 `--port` 指定，通过命令行提示接收 Max 的一次性配对码。传入的 Origin 用于本机服务的来源校验。

```powershell
uv run --locked --no-install-project python packaging/windows/smoke_web.py --origin https://app.example.com
```

默认先将 `/mcp` 与直接启动的 stdio 对比，检查初始化信息、完整工具定义、提示词、资源和实例查询结果。随后在同一 `/mcp` 会话选择 Max 实例，通过 `run_python` 读取当前场景并检查视口截图。只比较两种传输时可加 `--handshake-only`。要分别验收 `code` 和 `full`，先切换本机配置，再用相应的 `--profile code` 或 `--profile full` 执行一次。

若打开多个 Max，追加 `--pid <PID>`。在**尚未保存的空白测试场景**上追加 `--table --check-undo`，脚本会创建一张五部件桌子，把桌子从 1200 mm 加长到 1600 mm，检查腿的位置和所有尺寸，再提示在 Max 中撤销一次并验证还原。

发布时应按年份分别记录构建与运行结果。另需在 Windows 上检查双实例同时启动、最后一个实例退出、端口被占用、多会话分别选择实例和撤销配对，以及使用既有桌面配置进行 stdio 回归。
