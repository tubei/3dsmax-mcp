; Compile through build.ps1 with Inno Setup 6.
[Setup]
AppId={{56A47E4C-9E1D-488E-AF71-45A379AC1386}
AppName=3dsmax-mcp
AppVersion={#Version}
DefaultDirName={autopf}\3dsmax-mcp
DisableDirPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName=3dsmax-mcp
OutputDir={#OutDir}
OutputBaseFilename=3dsmax-mcp-{#Version}-Web-Setup
SolidCompression=yes
Compression=lzma2

[Files]
Source: "{#BundleSource}\*"; DestDir: "{commonappdata}\Autodesk\ApplicationPlugins\3dsmax-mcp"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "{#RuntimeSource}\*"; DestDir: "{app}\runtime"; Flags: recursesubdirs createallsubdirs ignoreversion

[Registry]
Root: HKLM64; Subkey: "Software\3dsmax-mcp"; ValueType: string; ValueName: "InstallId"; ValueData: "{code:NewInstallId}"; Flags: createvalueifdoesntexist uninsdeletevalue
Root: HKLM64; Subkey: "Software\3dsmax-mcp"; ValueType: string; ValueName: "PythonExe"; ValueData: "{app}\runtime\python.exe"; Flags: uninsdeletevalue uninsdeletekeyifempty

[UninstallDelete]
Type: filesandordirs; Name: "{localappdata}\3dsmax-mcp\web"

[Code]
type
  TInstallGuid = record
    Data: array[0..15] of Byte;
  end;

function CoCreateGuid(var Guid: TInstallGuid): Integer;
  external 'CoCreateGuid@ole32.dll stdcall';

function NewInstallId(Param: String): String;
var
  Guid: TInstallGuid;
  I: Integer;
begin
  if CoCreateGuid(Guid) <> 0 then
    RaiseException('Could not generate the 3dsmax-mcp installation identifier.');
  Result := '';
  for I := 0 to 15 do
    Result := Result + Format('%.2x', [Integer(Guid.Data[I])]);
  Result := Lowercase(Result);
end;

function PreserveProfile: String;
begin
  Result := ExpandConstant('{param:TOOLPROFILE|}');
  if (Result <> '') and (Result <> 'code') and (Result <> 'full') then
    RaiseException('Tool profile must be code or full.');
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Params, Profile: String;
  Code: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    Params := '-I -m maxmcp.installer --package-staged --skip-skill';
    Profile := PreserveProfile();
    if Profile <> '' then
      Params := Params + ' --tool-profile ' + Profile;
    if not ExecAsOriginalUser(ExpandConstant('{app}\runtime\python.exe'), Params, '',
        SW_HIDE, ewWaitUntilTerminated, Code) then
      RaiseException('Could not start per-user 3dsmax-mcp setup. Windows error ' + IntToStr(Code));
    if Code <> 0 then
      RaiseException('Per-user 3dsmax-mcp setup failed (exit ' + IntToStr(Code) + ').');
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
    Result := 'Tool profile must be code or full.'
  else if ProductRunning() then
    Result := 'Close 3ds Max before installing or upgrading 3dsmax-mcp.'
  else if not WaitForWebService() then
    Result := 'The 3dsmax-mcp web service is still active. Retry after it exits.'
  else
    Result := '';
end;

function InitializeUninstall(): Boolean;
begin
  Result := not ProductRunning();
  if not Result then
    MsgBox('Close 3ds Max before uninstalling 3dsmax-mcp.', mbError, MB_OK)
  else
  begin
    Result := WaitForWebService();
    if not Result then
      MsgBox('The 3dsmax-mcp web service is still active. Retry after it exits.', mbError, MB_OK);
  end;
end;
