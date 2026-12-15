#requires -Version 7.3
[CmdletBinding()]
param(
    [string] $DefaultOrigin = '',
    [string] $InnoCompiler = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    [switch] $ResumeFromWheel
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if (-not $IsWindows -or [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64') {
    throw 'Build this installer on x64 Windows.'
}
if (-not (Test-Path -LiteralPath $InnoCompiler)) {
    throw 'Install Inno Setup 6 or pass -InnoCompiler.'
}
Push-Location (Resolve-Path "$PSScriptRoot\..\..")
try {
    if ($DefaultOrigin) {
        # Validate the override before the SDK builds, using the HTTP service's origin rules.
        uv run --no-project --python 3.13 python -c 'import sys; from maxmcp.web.config import normalize_origin; normalize_origin(sys.argv[1])' $DefaultOrigin
    }
    $repository = (Get-Location).Path
    $work = Join-Path $repository 'build\windows-web'
    $bundle = Join-Path $work 'bundle'
    $runtime = Join-Path $work 'runtime'
    $wheelDir = Join-Path $work 'wheel'
    $output = Join-Path $repository 'dist'
    $version = (Select-String -Path 'pyproject.toml' -Pattern '^version = "([^"]+)"').Matches[0].Groups[1].Value

    if (-not $ResumeFromWheel) {
        uv python install 3.9 3.10 3.11 3.13 --no-bin
    }
    # The code generators and packaged runtime use standalone Python, even with .venv active.
    $managedPython = (uv python find --system --managed-python --no-project 3.13).Trim()

    if (-not $ResumeFromWheel) {
        # Use a clean staging tree so an earlier build cannot supply missing binaries.
        if (Test-Path -LiteralPath $work) {
            Remove-Item -LiteralPath $work -Recurse -Force
        }
        New-Item -ItemType Directory -Path $wheelDir -Force | Out-Null

        foreach ($year in 2023..2027) {
            cmake -S native -B "build/windows-web/max-$year" -G 'Visual Studio 17 2022' -A x64 `
                "-DMAX_VERSION=$year" "-DPython3_EXECUTABLE:FILEPATH=$managedPython"
            cmake --build "build/windows-web/max-$year" --config Release
            $sdkModule = "native\bin\mx_$year"
            New-Item -ItemType Directory -Path $sdkModule -Force | Out-Null
            Copy-Item -LiteralPath "build\windows-web\max-$year\Release\mcp_bridge.gup" -Destination "native\bin\mcp_bridge_$year.gup"
            Copy-Item -Path "build\windows-web\max-$year\Release\python\_mx.*.pyd" -Destination $sdkModule
            $module = @(Get-ChildItem -LiteralPath $sdkModule -Filter '_mx.*.pyd')
            if ($module.Count -ne 1) {
                throw "Expected exactly one _mx module in $sdkModule. Check for an older build."
            }
        }

        uv run --locked python scripts/release/vendor_inmax.py
        uv build --wheel --out-dir $wheelDir
    }

    $wheels = @(Get-ChildItem -Path (Join-Path $wheelDir "3dsmax_mcp-$version-*.whl") -File -ErrorAction SilentlyContinue)
    if ($wheels.Count -ne 1) {
        throw "Expected one 3dsmax-mcp $version wheel in $wheelDir. Run a full build first."
    }
    $wheel = $wheels[0]
    uv export --locked --no-dev --no-emit-project --output-file (Join-Path $work 'requirements.txt')

    $pythonHome = (& $managedPython -I -c 'import sys; print(sys.base_prefix)').Trim()
    if (-not (Test-Path -LiteralPath (Join-Path $pythonHome 'Lib\os.py') -PathType Leaf)) {
        throw "Missing Python standard library in $pythonHome"
    }
    foreach ($staged in @($runtime, $bundle)) {
        if (Test-Path -LiteralPath $staged) {
            Remove-Item -LiteralPath $staged -Recurse -Force
        }
    }
    New-Item -ItemType Directory -Path $runtime, $output -Force | Out-Null
    Copy-Item -Path (Join-Path $pythonHome '*') -Destination $runtime -Recurse -Force
    $python = Join-Path $runtime 'python.exe'
    # Check the copied interpreter before installing packages or building the installer.
    $checkRuntime = @'
import sys, sysconfig
from pathlib import Path

root = Path(sys.argv[1]).resolve()
executable = Path(sys.executable).resolve()
base = Path(sys.base_prefix).resolve()
prefix = Path(sys.prefix).resolve()
packages = Path(sysconfig.get_path("purelib")).resolve()
if base != root or prefix != root or not executable.is_relative_to(root) or not packages.is_relative_to(root):
    sys.exit(f"Staged Python is not self-contained: executable={executable}, base={base}, prefix={prefix}, purelib={packages}")
print(packages)
'@
    $sitePackages = (& $python -I -c $checkRuntime $runtime).Trim()
    uv pip install --python $python --target $sitePackages --require-hashes --no-deps -r (Join-Path $work 'requirements.txt')
    uv pip install --python $python --target $sitePackages --no-deps $wheel.FullName

    if ($DefaultOrigin) {
        $template = Join-Path $sitePackages 'maxmcp\assets\mcp_config.ini'
        $ini = (Get-Content -LiteralPath $template -Raw) -replace '(?m)^allowed_origins[ \t]*=[^\r\n]*', "allowed_origins = $DefaultOrigin"
        Set-Content -LiteralPath $template -Value $ini -Encoding utf8NoBOM
        & $python -I -c 'import sys; from pathlib import Path; from maxmcp.web.config import load_origins; assert len(load_origins(Path(sys.argv[1]))) == 1' (Join-Path $work 'fresh-mcp_config.ini')
    }
    $stageBundle = @'
import sys
from pathlib import Path
from maxmcp import installer

if not Path(installer.__file__).resolve().is_relative_to(Path(sys.argv[2]).resolve()):
    sys.exit(f"Installer imported from outside the staged runtime: {installer.__file__}")
years, missing = installer.stage_bundle(Path(sys.argv[1]))
if years != list(range(2023, 2028)) or missing:
    sys.exit(f"Wheel is missing native bridges: expected 2023-2027, found {years}")
'@
    & $python -I -c $stageBundle $bundle $sitePackages
    & $python -I -m maxmcp.web.lifecycle --help | Out-Null
    & $python -I -m maxmcp.web.http --help | Out-Null
    & $InnoCompiler "/DBundleSource=$bundle" "/DRuntimeSource=$runtime" "/DOutDir=$output" "/DVersion=$version" "$PSScriptRoot\setup.iss"
} finally {
    Pop-Location
}
