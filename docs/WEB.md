# Windows 本机网页连接

本 fork 为 3ds Max 2023–2027 提供独立的浏览器 MCP 入口。桌面客户端仍通过原有的 stdio 命令启动服务。网页默认连接 `http://127.0.0.1:9765/mcp`。原项目的可选 TCP 监听使用 8765。

## 安装与使用

1. 关闭 3ds Max，运行本 fork 构建的 Windows Setup。先选工具模式，再勾选要注册的桌面客户端。

   - 安装和升级时默认选中**代码模式（Code）**，通过 Python 调用工具。选择**完整模式（Full）**可在客户端直接列出所有工具。选择**保留当前设置**可沿用当前 Windows 用户的配置。此设置同时作用于网页和桌面客户端。
   - 每次安装默认勾选全部六个客户端。只用网页时可以取消全部勾选。重装时取消某项会跳过该客户端，已有注册会保留。Claude Code 和 Codex 需要各自的 CLI 已在当前用户的 PATH 中。
2. 在 `%LOCALAPPDATA%\3dsmax-mcp\mcp_config.ini` 的 `[web]` 段配置允许访问的网站和本机 HTTP 端口。每项填写浏览器地址栏中的协议、主机和必要的端口。用逗号分隔多个来源。网站使用 HTTPS，本地开发网页可使用显式配置的回环 HTTP 地址，例如 `localhost`、`127.0.0.1` 或 `[::1]`。

   ```ini
   [web]
   port = 9765
   allowed_origins = https://flint-ai.cn, http://127.0.0.1:3002
   ```

   `port` 可设为 1–65535 的整数。省略时使用 9765。`allowed_origins` 使用现有配置或发行包默认值，可在打包时指定，显式留空会关闭网页接入。修改配置后关闭所有 Max 窗口，等本机服务退出，再启动 Max。若改了端口，网页连接地址也要使用新端口。
3. 在 Max 的自定义用户界面中找到 **MCP → MCP Web Connection** 动作，可绑定为工具栏按钮或快捷键。打开面板，查看场景、服务状态和连接地址。
4. 从已允许的网站直接连接面板显示的 `/mcp` 地址。Chrome 若提示访问本机网络，请在浏览器中授权。白名单中的网站可以以当前 Windows 用户身份调用脚本工具。要撤销某个网站的访问权限，从白名单移除该来源，然后重启所有 Max 实例。

同一 Windows 用户的多个 Max 共用一个服务。配置的端口已被占用时，面板会显示错误详情。网页连接后，可在当前 MCP 会话中选择要操作的 Max 实例。

## 本机接口

浏览器通过 Streamable HTTP 直连本机服务，使用来源白名单授权。所有请求均校验本机 Host 和精确 Origin。网页关闭后，本机可能完成已提交的操作。

| 请求 | 行为 |
| --- | --- |
| `GET /health` | 返回服务名、协议和版本，用于初步诊断。 |
| `/mcp` | 直接初始化 MCP 会话，无需 token。初始化后，后续请求带上服务返回的 `Mcp-Session-Id`。 |

### 桌面工具与会话

`/mcp` 为每个 MCP 会话启动独立的桌面服务进程。使用相同配置时，两种传输的初始化说明、工具名称、参数、返回值、资源和提示词由同一份实现提供。一个浏览器窗口选择 Max 实例只影响其自己的 MCP 会话。客户端断开连接后可以用原会话 ID 继续；服务重启或会话过期返回 404 时需重新初始化并重新选择目标。

网页端和桌面端都读取 `mcp_config.ini` 的 `[mcp]` 段。默认的 `tool_profile = code` 提供 `run_python` 和实例路由工具，脚本可通过 `mx.tools` 调用建模工具。要在 `tools/list` 里直接显示完整工具集，请设置 `tool_profile = full`，然后初始化新会话。`tool_docs` 控制工具说明的详略。若某个桌面客户端单独设置了 `MCP_TOOL_PROFILE` 或 `MCP_TOOL_DOCS`，该环境覆盖只作用于继承它的服务进程。

桌面工具沿用 stdio 的返回格式和执行语义。例如直接截图工具可能返回 Windows 文件路径，`run_python` 可以通过 `mx.show` 返回图像。断线后应先核实已提交的写入，自动重发可能重复修改场景。

旧版网页升级时，将连接步骤改为直接初始化 `/mcp`，移除调用 `/pair` 和发送 Bearer token 的逻辑。

## 2.1.0 多实例联调

原有 Web 可以继续调用 `select_max_instance(pid)`。新 Web 从列表读取 `instance_key`，在选择时原样传入可选参数 `expected_instance_key`。两种调用使用相同的绑定和发送校验。不要根据标题、场景路径或前台窗口推断身份。

| 字段 | 使用方式 |
| --- | --- |
| `pid` / `target_pid` | 选择时只要求一个正整数 PID。查询时没有目标则返回 `null`。 |
| `instance_key` / `selectable` | 进程标识是 PID 和十进制 Windows 创建时间组成的字符串。请按不透明字符串保存。无法核实时列表返回 `null` 和 `false`，不能选择。 |
| `expected_instance_key` | 可选字符串。省略或传 `null` 时绑定选择当下核实的进程。空串、过期或不匹配的标识会被拒绝，原绑定和代次不变。 |
| `available` / `target_source` / `selection_generation` | 可用性为布尔值，来源为字符串或未选择时的 `null`，代次是会话内的非负整数。环境预选可为 0，显式选择后重新查询。目标失效时旧标识可保留，务必检查可用性。 |
| `expected_pid` | 场景工具可传入选定的整数 PID。每次发送前另行核实命名管道真实对端及进程创建时间，包括重试和控制命令。 |

下列 JSON 来自自动化测试的模拟 Max，会话按顺序执行了旧版选择、新版选择、复核、脚本和过期标识测试。实际连接时任选一种选择方式。逐项将 `request` 作为 `tools/call` 的 `params`，对照 `structuredContent`。示例省略顶层空字段，脚本结果由测试替身返回。

```json
[
    {"request": {"name": "list_max_instances", "arguments": {}},
     "response": {"ok": true, "result": {"instances": [{"pid": 1101, "pipe": "\\\\.\\pipe\\3dsmax-mcp-pid-1101", "updated": 1, "instance_key": "1101-134567890123456789", "selectable": true, "default": true, "selected": false}]}}},
    {"request": {"name": "select_max_instance", "arguments": {"pid": 1101}},
     "response": {"ok": true, "result": {"target_pid": 1101, "target_pipe": "\\\\.\\pipe\\3dsmax-mcp-pid-1101", "target_source": "explicit", "pinned": true, "instance_key": "1101-134567890123456789", "selection_generation": 1, "available": true}}},
    {"request": {"name": "select_max_instance", "arguments": {"pid": 1101, "expected_instance_key": "1101-134567890123456789"}},
     "response": {"ok": true, "result": {"target_pid": 1101, "target_pipe": "\\\\.\\pipe\\3dsmax-mcp-pid-1101", "target_source": "explicit", "pinned": true, "instance_key": "1101-134567890123456789", "selection_generation": 2, "available": true}}},
    {"request": {"name": "get_selected_max_instance", "arguments": {}},
     "response": {"ok": true, "result": {"selection_generation": 2, "target_pid": 1101, "target_pipe": "\\\\.\\pipe\\3dsmax-mcp-pid-1101", "target_source": "explicit", "pinned": true, "instance_key": "1101-134567890123456789", "available": true}}},
    {"request": {"name": "run_python", "arguments": {"code": "result = 1 + 2", "where": "max", "expected_pid": 1101}},
     "response": {"ok": true, "result": {"ran_in": "max", "result": 3}}},
    {"request": {"name": "select_max_instance", "arguments": {"pid": 1101, "expected_instance_key": "stale"}},
     "response": {"ok": false, "error": {"type": "MaxTargetMismatchError", "message": "The 3ds Max process identity does not match the expected target. Nothing was sent. Refresh the instance list and reselect.", "code": "TARGET_MISMATCH", "retryable": false, "details": {"request_sent": false, "target_pid": 1101, "reason": "identity_mismatch"}}}}
]
```

**失败与恢复**

- `TARGET_MISMATCH` 表示未发送。可从 `error.details.reason` 区分身份不符（`identity_mismatch`）与无法核实（`identity_unverified`）。普通 `expected_pid` 冲突会给出预期 PID。禁止去掉标识重试。
- 已绑定的进程退出或同 PID 换进程时，查询返回 `available: false` 和 `exited: true`，派发返回 `TARGET_UNAVAILABLE`。身份校验失败的 `request_sent` 为 `false`。繁忙时保留绑定。收到 `REQUEST_OUTCOME_UNKNOWN` 时请求已发出，先核对场景，禁止自动重放。
- `run_python(where="auto")` 仅在确认用户脚本尚未开始、Max 端无法启动时回退到服务端。嵌套调用失败时查看原始错误码和步骤记录。前面步骤可能已修改场景，不要因最后一步未发送而重跑整段脚本。
- Cosmos 导入后若恢复对象选择失败，先查看导入状态和 `selection_restore_error`。临时连接释放失败会另报 `temporary_client_release_error`。`import_unknown` 或 `repeat_safe: false` 时须先核对场景，不能直接重新导入。
- `mx.tools` 和 `mx.call()` 禁止脚本选择或释放目标。工作台仍须拦截模型发起的顶层改选。入口限制不提供 Python 沙箱，也不改变嵌套 PID 参数的语义。脚本报错前可能已有步骤执行。
- 原会话失效后，新版 Web 只用保存的原标识确认目标，再核实项目和场景。若已有不同选择，停止恢复。旧 Web 只传 PID，不能识别从展示列表到选择之间或新会话重选前发生的 PID 复用。升级使工具目录变化时，旧页面可能需要手动重连。迁移历史任务、未确认写入和渲染记录时，需核对新旧标识是否对应同一目标。

## 构建与验证

工具下载、五套 SDK 的路径检查、完整构建、默认来源配置和从 wheel 续跑见[在 Windows 上编译并打包](WINDOWS_BUILD.md)。

装好后打开 Max，使用包含本仓库锁定依赖的 Python 运行下列测试。脚本从本机配置读取 HTTP 端口，也可用 `--port` 指定。传入的 Origin 必须与白名单中的一项匹配。

```powershell
uv sync --locked --no-install-project
uv run --no-sync python packaging/windows/smoke_web.py --origin http://127.0.0.1:3002 --handshake-only
uv run --no-sync python packaging/windows/smoke_web.py --origin http://127.0.0.1:3002 --pid 1101
```

默认先将 `/mcp` 与直接启动的 stdio 对比，检查初始化信息、完整工具定义、提示词、资源和实例查询结果。随后在同一 `/mcp` 会话选择 Max 实例，通过 `run_python` 读取当前场景并检查视口截图。只比较两种传输时可加 `--handshake-only`。要分别验收 `code` 和 `full`，先切换本机配置，再用相应的 `--profile code` 或 `--profile full` 执行一次。

将示例中的 1101 替换为测试实例 A 的 PID。在**尚未保存的空白测试场景**上追加 `--table --check-undo`，脚本会创建一张五部件桌子，把桌子从 1200 mm 加长到 1600 mm，检查腿的位置和所有尺寸，再提示在 Max 中撤销一次并验证还原。

发布时应按年份分别记录构建与运行结果。另需在 Windows 上检查双实例同时启动、最后一个实例退出、端口被占用、多会话分别选择实例、非白名单来源被拒绝，以及使用既有桌面配置进行 stdio 回归。


### 2.1.0 Windows 实机验收清单

1. 在源码根目录运行 `build-windows.cmd`，安装生成的 Web Setup。使用实际白名单来源，分别检查 Code 和 Full。记录 Max 年份、MCP 和 Web 版本、工具配置、A/B 的 PID、预期及实际结果。
2. 用未经修改的旧 Web 验证单实例自动连接、多实例选择、切换、断开与重连。打开两个同名测试场景，选择 A 后切前台、另存 A，确认所有操作仍落在 A。候选 B 取消或失败时 A 仍可用。
3. 对比 2.0.1，在 A 创建和修改几何体、赋材质、运行 MAXScript、查询、截图、渲染及另存副本。验证 Python 的 max、server、auto 和可用的回退路径。尝试经 mx 改选或释放后，A 仍能建模，B 不变。若已配置 Chaos Cosmos，导入素材并检查主连接和代次不变。缺少环境的项记录为待验。
4. 关闭 A 并重启，确认旧连接不能操作 B 或新进程。在新会话用旧标识恢复应失败。PID 复用由自动化模拟。核实异常断线后没有重复写入。未完成验收前不分发安装包。
