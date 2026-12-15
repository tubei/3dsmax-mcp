# 在 Windows 上编译并打包 3ds Max MCP

本指南从源码生成 `dist\3dsmax-mcp-<版本>-Web-Setup.exe`。完整安装包支持 **3ds Max 2023–2027**，包含五个年份的原生插件、Python 扩展、MCP 服务和安装向导。编译使用 **Windows x64**。可以在 Mac 上开发，然后把源码传到 Windows 构建。工具已装好的机器可以直接从第 2 节开始。

## 一键构建

按第 1 节安装工具和五套 SDK 后，在 Windows 上解压完整源码，双击根目录的 [build-windows.cmd](../build-windows.cmd)。脚本先查找 PowerShell、uv、CMake 和 Inno Setup，再调用项目的完整构建流程，重建 `build\windows-web` 目录。成功后自动打开 `dist` 文件夹，失败时窗口会停留在报错处。

右键选择“编辑”即可调整脚本开头的两项设置。`INNO_COMPILER` 留空时依次查找 Inno Setup 7 和 6，也可填写 `ISCC.exe` 的完整路径。`DEFAULT_ORIGIN` 留空时保留 INI 模板的全部来源，填写单个来源时会覆盖模板名单。需要复用已有 wheel 时请按第 4 节操作。

## 1. 下载并安装工具

| 工具 | 安装时如何选择 | 官方下载 |
| --- | --- | --- |
| Visual Studio Build Tools 2022 | 在安装器选择 **使用 C++ 的桌面开发**。在安装详细信息中确认 **MSVC v143 – VS 2022 C++ x64/x86 生成工具**、一个 Windows 10 或 11 SDK，以及 **用于 Windows 的 C++ CMake 工具**。Build Tools 足以编译；已有 VS 2022 IDE 的机器可在 Visual Studio Installer 中添加同一工作负载。 | [下载 VS 2022 Build Tools 安装器](https://aka.ms/vs/17/release/vs_buildtools.exe) · [微软 2022 版本列表](https://learn.microsoft.com/en-us/visualstudio/releases/2022/release-history) |
| CMake | 优先使用上一步安装的 CMake。单独安装时选择稳定版 **Windows x64 Installer**，并勾选将 CMake 加入 PATH。项目声明的最低版本是 3.20，打包使用的 VS 2022 生成器从 **3.21** 起提供，推荐使用较新的稳定版。 | [CMake 下载](https://cmake.org/download/) · [VS 2022 生成器说明](https://cmake.org/cmake/help/latest/generator/Visual%20Studio%2017%202022.html) |
| PowerShell 7 | 安装 **7.3 或更新的稳定版**，Windows x64。安装后使用 `pwsh.exe`。也可运行 `winget install --id Microsoft.PowerShell --exact`。 | [微软 Windows 安装说明与下载](https://learn.microsoft.com/en-us/powershell/scripting/install/install-powershell-on-windows) |
| uv | 安装 Windows 版，例如运行 `winget install --id astral-sh.uv --exact`。完整构建脚本会用 uv 下载 Python 3.9、3.10、3.11、3.13 和锁定的依赖，首次构建请保持联网。 | [Astral 官方安装说明](https://docs.astral.sh/uv/getting-started/installation/) |
| Inno Setup | 可使用 **Inno Setup 7 x64**。记下安装目录中的 `ISCC.exe` 路径。下文按 `C:\Program Files\Inno Setup 7\ISCC.exe` 编写。脚本也支持安装在默认位置的 Inno Setup 6。 | [Inno Setup 下载](https://jrsoftware.org/inno-setup/downloads) |
| Autodesk 3ds Max SDK | 分别下载并安装 **2023、2024、2025、2026、2027** 的 **3ds Max SDK**。在 Autodesk 页面的 **SDKs and tools → 3ds Max SDK** 下载当前年份，在 **Download previous 3ds Max SDK releases** 选择其余年份。留意页面上另列的 USD SDK，本项目需要的是 Max C++ SDK。 | [Autodesk 3ds Max SDK 各年份下载](https://aps.autodesk.com/developer/overview/3ds-max-api) |

完整构建脚本会查找每一年的 SDK。若只安装一个年份的 3ds Max 主程序，仍可用五套 SDK 打出完整安装包，并在已有的 Max 上实测对应年份。只有一套 **SDK** 时，可按高级指南构建该年份的插件。[单年份原生插件构建](ADVANCED.md#building-the-native-bridge)

## 2. 准备源码并检查环境

将这个 fork 中含有 `packaging\windows\build.ps1` 的**完整源码**放到 Windows，例如 `C:\src\3dsmax-mcp`。若从 Mac 传输，可在已提交修改的项目根目录执行 `git archive --format=zip --output=../3dsmax-mcp-web-src.zip HEAD`，再将 ZIP 解压到 Windows 的新目录。该命令打包当前提交，尚未提交的改动需另行同步。

安装工具后重新打开终端。若使用 Build Tools 自带的 CMake，可从开始菜单打开 **Developer PowerShell for VS 2022** 或 **x64 Native Tools Command Prompt for VS 2022**，输入 `pwsh` 进入 PowerShell 7，继承已配置的工具路径。以下命令均在同一个 PowerShell 7 窗口执行。

```powershell
Set-Location 'C:\src\3dsmax-mcp'   # 替换为实际解压目录
Test-Path .\packaging\windows\build.ps1
pwsh --version
uv --version
cmake --version
cmake --help | Select-String 'Visual Studio 17 2022'

$inno = 'C:\Program Files\Inno Setup 7\ISCC.exe'
Test-Path -LiteralPath $inno -PathType Leaf

foreach ($year in 2023..2027) {
    $sdk = "C:\Program Files\Autodesk\3ds Max $year SDK\maxsdk"
    [pscustomobject]@{
        Year    = $year
        Headers = Test-Path "$sdk\include\max.h"
        Library = Test-Path "$sdk\lib\x64\Release\core.lib"
    }
}
```

确认脚本和 ISCC 路径返回 `True`，CMake 列出 `Visual Studio 17 2022`，五行 SDK 的两列都是 `True`。生成器出现在列表中仅说明 CMake 认识它，VS 2022 的 C++ 工作负载也要装好。如果终端仍找不到 Build Tools 自带的 CMake，可使用第 1 节的 x64 MSI 并启用 PATH 选项。

SDK 示例路径为 `C:\Program Files\Autodesk\3ds Max 2023 SDK\maxsdk`。当前完整打包脚本按这个目录格式逐年查找。如果某行是 `False`，先确认该年份 SDK 已装到上述默认位置，且 `maxsdk` 下一级就是 `include` 和 `lib`。单独编译某一年时可用 CMake 参数 `-DMAXSDK_PATH=...` 指定其他位置。

## 3. 从零生成 EXE

先按发行需要检查源码模板中的 `[web]`。当前配置允许正式网站和本地开发网页，端口默认是 9765。[配置模板](../maxmcp/assets/mcp_config.ini)

```ini
[web]
port = 9765
allowed_origins = https://flint-ai.cn,http://127.0.0.1:3002
```

要把模板中的**多个来源**一起打进 EXE，从源码根目录执行这条完整构建命令：

```powershell
pwsh -File .\packaging\windows\build.ps1 -InnoCompiler $inno
```

如果某次发行只允许一个网站，可在同一命令末尾追加 `-DefaultOrigin 'https://flint-ai.cn'`。该参数用一个来源覆盖包内模板的整份名单。普通网站使用 HTTPS，本地回环网页也可显式指定 HTTP。安装到已有配置的机器时，会沿用该 Windows 用户的 INI。

完整构建会重建源码目录下的 `build\windows-web`，依次完成以下工作：

1. uv 准备 Python，CMake 和 MSBuild 按年份编译 x64 Release 的 `.gup` 和 `_mx.*.pyd`。代码生成器使用 Python 3.13；Max 2023 的扩展用 3.9，2024 用 3.10，2025/2026 用 3.11，2027 用 3.13。
2. 脚本把五组原生文件放入 `native\bin`，准备 Max 内运行的 Python 依赖，构建项目 wheel。
3. 在 `build\windows-web` 下组装独立的 Python 运行时与 Autodesk 插件包，校验年份和导入路径，最后调用 Inno Setup 生成 EXE。[打包脚本](../packaging/windows/build.ps1)

打包成功后查看文件和生成时间。当前项目版本 2.1.0 对应 `dist\3dsmax-mcp-2.1.0-Web-Setup.exe`，文件名的版本来自项目配置。[项目版本](../pyproject.toml)

```powershell
Get-ChildItem -Path .\dist -Filter '*-Web-Setup.exe'
```

## 4. 根据改动选择重新打包方式

以下命令都在**上一次构建的 Windows 源码目录**执行。手动同步中文安装向导时，请一起复制 `packaging\windows\setup.iss` 和同目录的 `inno` 文件夹。如果使用了自定义 `-InnoCompiler` 或 `-DefaultOrigin`，续跑时传入相同参数。

| 场景 | 执行方式 |
| --- | --- |
| 新源码目录、修改 C++ 或 SDK、原生编译失败、尚未生成 wheel | 运行第 3 节的完整构建。 |
| 当前版本的 wheel 已成功生成，只在组装运行时或调用 Inno Setup 时失败；或仅修改了 `setup.iss` | 运行下面的**从 wheel 续跑**命令。 |
| 只改 Python、`install.py`、Max 启动脚本或 INI 模板，且上次完整构建的 `native\bin` 与 `maxmcp\inmax\site\cp*` 依赖目录都还在 | 先**重新生成 wheel**，再**从 wheel 续跑**。源码变更要先进入 wheel，安装器才能带上它。 |

**重新生成 wheel**（仅第三种场景需要）

```powershell
uv build --wheel --out-dir .\build\windows-web\wheel
```

**从 wheel 续跑**

```powershell
pwsh -File .\packaging\windows\build.ps1 -ResumeFromWheel -InnoCompiler $inno
```

## 5. 安装后验证

关闭所有 3ds Max 实例，运行刚生成的 EXE。首次安装和覆盖安装都默认选中**代码模式（Code）**和全部六个客户端。要沿用已有工具模式，可选**保留当前设置**。只用网页时可取消全部客户端勾选。安装完成后，以日常使用的 Windows 账号打开 3ds Max，查看 **MCP → MCP Web Connection** 面板中的服务地址和状态。

在同一台 Windows 上用下面的命令检查默认配置。如果改过端口或来源，替换为安装后实际使用的值。返回 HTTP 200 且 JSON 包含 `"service":"3dsmax-mcp"`，表示服务已启动并接受该来源。浏览器地址栏直接打开 `/health` 通常缺少 `Origin`，会收到 403。

```powershell
curl.exe --noproxy "*" -i -H "Origin: http://127.0.0.1:3002" http://127.0.0.1:9765/health
```

从白名单中的网页使用 Streamable HTTP 直连 `http://127.0.0.1:9765/mcp`，无需 token。若要验证 MCP 初始化和工具列表与 stdio 一致，可在源码根目录、Max 已打开时运行下列命令。场景操作和多实例验收见连接指南。[Windows 网页连接与验收](WEB.md#构建与验证)

```powershell
uv sync --locked --no-install-project
uv run --no-sync python packaging/windows/smoke_web.py --origin http://127.0.0.1:3002 --handshake-only
```

## 常见问题

| 现象 | 处理方法 |
| --- | --- |
| 找不到 `pwsh`，或提示 `Failed to spawn: pwsh` | 安装 PowerShell 7，重开终端，先确认 `pwsh --version` 为 7.3 或更高。 |
| 找不到 `cmake`，或 CMake 找不到 VS 2022 实例 | 前者检查 CMake 是否在当前 PATH，使用第 2 节的开发者终端；后者在 Visual Studio Installer 中检查 **2022** 实例和 C++ 工作负载。 |
| `Cannot find max.h` | 按错误中显示的年份核对第 2 节的 SDK 路径和头文件。 |
| `Could NOT find Python3 (missing: Python3_EXECUTABLE Interpreter)` | 使用当前分支的打包脚本，它把 uv 管理的 Python 3.13 绝对路径传给 CMake。可执行 `uv python install 3.13 --no-bin`，再用 `uv python find --system --managed-python --no-project 3.13` 确认路径，随后重跑完整构建。 |
| `Install Inno Setup 6 or pass -InnoCompiler` | 检查 `$inno` 指向实际的 **ISCC.exe** 文件，尤其是 Inno Setup 7，然后按第 3 或第 4 节带上该参数。 |
| 组装运行时时出现 `ModuleNotFoundError: No module named 'maxmcp'` | 使用当前打包脚本，其中会检查复制的 Python 和导入目录。若当前版本 wheel 已成功生成且包含 `maxmcp`，按第 4 节续跑即可。 |
| 编译输出最后只有 `cmake.exe` 返回代码 1，前面有 C4819/C4828 警告 | 向前查找 MSBuild 输出中的第一条 `error C…`、`fatal error` 或 `error LNK…`。当前项目对自身的原生目标启用 `/utf-8`，SDK 头文件仍可能给出编码警告。 |
| EXE 已生成，Inno 提示 `PrivilegesRequired=admin` 与 `localappdata` 混用 | 这是安装范围警告。插件安装到机器级目录，配置属于 Windows 用户；安装后在实际运行 Max 的账号下检查 `%LOCALAPPDATA%\3dsmax-mcp\mcp_config.ini`。 |
| 安装后 `/health` 返回 403 或连接失败 | 403 时检查测试命令使用的来源与用户 INI 是否一致。连接失败时保持 Max 打开，检查面板状态与 `%LOCALAPPDATA%\3dsmax-mcp\web\service.log`。 |
