@echo off
setlocal EnableExtensions DisableDelayedExpansion

rem Optional overrides. Leave both empty for automatic detection and the INI allowlist.
rem Example: set "INNO_COMPILER=C:\Program Files\Inno Setup 7\ISCC.exe"
rem Example: set "DEFAULT_ORIGIN=https://flint-ai.cn"
set "INNO_COMPILER="
set "DEFAULT_ORIGIN="

pushd "%~dp0" || (
    echo [ERROR] Cannot open the project directory.
    pause
    exit /b 1
)
if not exist "packaging\windows\build.ps1" (
    echo [ERROR] Extract the complete project before starting the build.
    goto :failed
)

rem Explorer does not inherit the Visual Studio developer shell's PATH.
set "PATH=%PATH%;%ProgramFiles%\PowerShell\7;%USERPROFILE%\.local\bin;%ProgramFiles%\CMake\bin"
where.exe /q cmake.exe
if errorlevel 1 (
    for /d %%D in ("%ProgramFiles%\Microsoft Visual Studio\2022\*" "%ProgramFiles(x86)%\Microsoft Visual Studio\2022\*") do (
        if exist "%%~D\Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe" (
            set "PATH=%%~D\Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin;%PATH%"
        )
    )
)
for %%T in (pwsh.exe uv.exe cmake.exe) do (
    where.exe /q %%T || (
        echo [ERROR] Cannot find %%T. Check your installation and PATH.
        goto :failed
    )
)

for %%V in (7 6) do (
    for %%D in ("%ProgramFiles%" "%ProgramFiles(x86)%" "%LOCALAPPDATA%\Programs") do (
        if not defined INNO_COMPILER if exist "%%~D\Inno Setup %%V\ISCC.exe" (
            set "INNO_COMPILER=%%~D\Inno Setup %%V\ISCC.exe"
        )
    )
)
if not exist "%INNO_COMPILER%" (
    echo [ERROR] Set INNO_COMPILER at the top of this file to the full path of ISCC.exe.
    goto :failed
)

echo Building 3ds Max MCP for 2023-2027 with "%INNO_COMPILER%"
if defined DEFAULT_ORIGIN (
    pwsh.exe -NoLogo -NoProfile -File ".\packaging\windows\build.ps1" -InnoCompiler "%INNO_COMPILER%" -DefaultOrigin "%DEFAULT_ORIGIN%"
) else (
    pwsh.exe -NoLogo -NoProfile -File ".\packaging\windows\build.ps1" -InnoCompiler "%INNO_COMPILER%"
)
if not "%ERRORLEVEL%"=="0" goto :failed

echo Build complete. Installer directory: "%CD%\dist"
start "" explorer.exe "%CD%\dist"
popd
exit /b 0

:failed
echo Build failed. See the error above and docs\WINDOWS_BUILD.md.
popd
pause
exit /b 1
