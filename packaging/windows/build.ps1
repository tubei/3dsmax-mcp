#requires -Version 7.3
[CmdletBinding()]
param(
    [string] $DefaultOrigin = '',
    [string] $InnoCompiler = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if (-not $IsWindows -or [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64') {
    throw 'Build this installer on x64 Windows.'
}
if (-not (Test-Path -LiteralPath $InnoCompiler)) {
    throw 'Install Inno Setup 6 or pass -InnoCompiler.'
}
if ($DefaultOrigin -and $DefaultOrigin -notmatch '^https://[A-Za-z0-9.\-\[\]:]+$') {
    throw '-DefaultOrigin must be one HTTPS origin, without a path.'
}

Push-Location (Resolve-Path "$PSScriptRoot\..\..")
try {
    $repository = (Get-Location).Path
    $work = Join-Path $repository 'build\windows-web'
    $bundle = Join-Path $work 'bundle'
    $runtime = Join-Path $work 'runtime'
    $wheelDir = Join-Path $work 'wheel'
    $output = Join-Path $repository 'dist'
    $version = (Select-String -Path 'pyproject.toml' -Pattern '^version = "([^"]+)"').Matches[0].Groups[1].Value

    # Use a clean staging tree so an earlier build cannot supply missing binaries.
    if (Test-Path -LiteralPath $work) {
        Remove-Item -LiteralPath $work -Recurse -Force
    }
    New-Item -ItemType Directory -Path $work, $wheelDir, $runtime, $output -Force | Out-Null

    uv python install 3.9 3.10 3.11 3.13 --no-bin
    foreach ($year in 2023..2027) {
        cmake -S native -B "build/windows-web/max-$year" -G 'Visual Studio 17 2022' -A x64 "-DMAX_VERSION=$year"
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
    uv export --locked --no-dev --no-emit-project --output-file (Join-Path $work 'requirements.txt')

    $managedPython = (uv python find --managed-python --no-project 3.13).Trim()
    Copy-Item -Path ((Split-Path $managedPython) + '\*') -Destination $runtime -Recurse -Force
    $python = Join-Path $runtime 'python.exe'
    $sitePackages = Join-Path $runtime 'Lib\site-packages'
    uv pip install --python $python --target $sitePackages --require-hashes --no-deps -r (Join-Path $work 'requirements.txt')
    $wheel = Get-ChildItem -LiteralPath $wheelDir -Filter '*.whl'
    uv pip install --python $python --target $sitePackages --no-deps $wheel.FullName

    if ($DefaultOrigin) {
        $template = Join-Path $sitePackages 'maxmcp\assets\mcp_config.ini'
        $ini = (Get-Content -LiteralPath $template -Raw) -replace '(?m)^allowed_origins[ \t]*=[^\r\n]*', "allowed_origins = $DefaultOrigin"
        Set-Content -LiteralPath $template -Value $ini -Encoding utf8NoBOM
        & $python -I -c 'import sys; from pathlib import Path; from maxmcp.web.config import load_origins; assert len(load_origins(Path(sys.argv[1]))) == 1' (Join-Path $work 'fresh-mcp_config.ini')
    }
    & $python -I -c 'import sys; from pathlib import Path; from maxmcp.installer import stage_bundle; years, missing = stage_bundle(Path(sys.argv[1])); assert years == list(range(2023, 2028)) and not missing' $bundle
    & $python -I -m maxmcp.web.lifecycle --help | Out-Null
    & $InnoCompiler "/DBundleSource=$bundle" "/DRuntimeSource=$runtime" "/DOutDir=$output" "/DVersion=$version" "$PSScriptRoot\setup.iss"
} finally {
    Pop-Location
}
