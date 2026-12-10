; Compile through build.ps1.
[Setup]
AppId={{56A47E4C-9E1D-488E-AF71-45A379AC1386}
AppName=3dsmax-mcp
AppVersion={#Version}
DefaultDirName={autopf}\3dsmax-mcp
DisableDirPage=yes
UsePreviousTasks=no
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName=3dsmax-mcp
OutputDir={#OutDir}
OutputBaseFilename=3dsmax-mcp-{#Version}-Web-Setup
SolidCompression=yes
Compression=lzma2

[Languages]
; Bundled from jrsoftware/issrc (is-7_1_1) for compilers without a Chinese translation.
Name: "zhCN"; MessagesFile: "inno\ChineseSimplified.isl"

[Messages]
WizardSelectTasks=选择桌面客户端
SelectTasksDesc=要为哪些桌面客户端配置 MCP？
SelectTasksLabel2=请勾选您使用的客户端。如果只通过网页连接，请取消所有勾选。
ReadyMemoTasks=要配置的桌面客户端：

[Tasks]
Name: "claude_code"; Description: "Claude Code（需将 claude 命令加入 PATH）"
Name: "codex"; Description: "Codex（需将 codex 命令加入 PATH）"
Name: "claude_desktop"; Description: "Claude Desktop"
Name: "cursor"; Description: "Cursor"
Name: "antigravity"; Description: "Antigravity"
Name: "opencode"; Description: "OpenCode"

[Files]
Source: "{#BundleSource}\*"; DestDir: "{commonappdata}\Autodesk\ApplicationPlugins\3dsmax-mcp"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "{#RuntimeSource}\*"; DestDir: "{app}\runtime"; Flags: recursesubdirs createallsubdirs ignoreversion

[Registry]
Root: HKLM64; Subkey: "Software\3dsmax-mcp"; ValueType: string; ValueName: "PythonExe"; ValueData: "{app}\runtime\python.exe"; Flags: uninsdeletevalue uninsdeletekeyifempty

[UninstallDelete]
Type: filesandordirs; Name: "{localappdata}\3dsmax-mcp\web"

[Code]
var
  ProfilePage: TInputOptionWizardPage;

procedure InitializeWizard();
var
  Profile: String;
begin
  ProfilePage := CreateInputOptionPage(wpWelcome, '选择 MCP 工具模式',
    '您希望在 MCP 客户端中显示哪些工具？',
    '此设置同时适用于桌面客户端和网页连接。', True, False);
  ProfilePage.Add('代码模式（Code）— 运行 Python 脚本，选择 3ds Max 实例');
  ProfilePage.Add('完整模式（Full）— 直接列出所有工具');
  ProfilePage.Add('保留当前设置（首次安装时使用代码模式）');
  Profile := ExpandConstant('{param:TOOLPROFILE|}');
  if Profile = 'full' then
    ProfilePage.SelectedValueIndex := 1
  else
    ProfilePage.SelectedValueIndex := 0;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Params, Clients: String;
  Code: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    Clients := WizardSelectedTasks(False);
    if Clients = '' then
      Clients := 'none';
    Params := '-I -m maxmcp.installer --package-staged --skip-skill --clients ' + Clients;
    case ProfilePage.SelectedValueIndex of
      0: Params := Params + ' --tool-profile code';
      1: Params := Params + ' --tool-profile full';
    end;
    if not ExecAsOriginalUser(ExpandConstant('{app}\runtime\python.exe'), Params, '',
        SW_HIDE, ewWaitUntilTerminated, Code) then
      RaiseException('无法启动当前用户的 3dsmax-mcp 配置程序。Windows 错误代码为 ' + IntToStr(Code) + '。');
    if Code <> 0 then
      RaiseException('为当前用户配置 3dsmax-mcp 失败，退出代码为 ' + IntToStr(Code) + '。');
  end;
end;

function IsWebServiceRunning(): Boolean;
var
  Locator, Services, Processes, Process: Variant;
  I: Integer;
  CommandLine: String;
begin
  Result := False;
  try
    Locator := CreateOleObject('WbemScripting.SWbemLocator');
    Services := Locator.ConnectServer('.', 'root\CIMV2');
    Processes := Services.ExecQuery(
      'SELECT CommandLine FROM Win32_Process WHERE Name = ''python.exe''');
    for I := 0 to Processes.Count - 1 do
    begin
      Process := Processes.ItemIndex(I);
      if not VarIsNull(Process.CommandLine) then
      begin
        CommandLine := Process.CommandLine;
        if (Pos('maxmcp.web.http', CommandLine) > 0) and
           (Pos(' serve', CommandLine) > 0) then
        begin
          Result := True;
          Exit;
        end;
      end;
    end;
  except
    Result := False;
  end;
end;

function ProductRunning(): Boolean;
var
  Locator, Services, Processes: Variant;
begin
  try
    Locator := CreateOleObject('WbemScripting.SWbemLocator');
    Services := Locator.ConnectServer('.', 'root\CIMV2');
    Processes := Services.ExecQuery(
      'SELECT Name FROM Win32_Process WHERE Name = ''3dsmax.exe''');
    Result := Processes.Count > 0;
  except
    Result := True;
  end;
end;

function WaitForWebService(): Boolean;
var
  I: Integer;
begin
  for I := 1 to 16 do
  begin
    if not IsWebServiceRunning() then
    begin
      Result := True;
      Exit;
    end;
    Sleep(500);
  end;
  Result := not IsWebServiceRunning();
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Profile: String;
begin
  Profile := ExpandConstant('{param:TOOLPROFILE|}');
  if (Profile <> '') and (Profile <> 'code') and (Profile <> 'full') then
    Result := '工具模式参数 /TOOLPROFILE 只能设为 code 或 full。'
  else if ProductRunning() then
    Result := '安装或升级 3dsmax-mcp 前，请先关闭所有 3ds Max 窗口。'
  else if not WaitForWebService() then
    Result := '3dsmax-mcp 网页服务仍在运行，请等服务退出后重试。'
  else
    Result := '';
end;

function InitializeUninstall(): Boolean;
begin
  Result := not ProductRunning();
  if not Result then
    MsgBox('卸载 3dsmax-mcp 前，请先关闭所有 3ds Max 窗口。', mbError, MB_OK)
  else
  begin
    Result := WaitForWebService();
    if not Result then
      MsgBox('3dsmax-mcp 网页服务仍在运行，请等服务退出后重试。', mbError, MB_OK);
  end;
end;
