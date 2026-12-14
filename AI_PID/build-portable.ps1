[CmdletBinding()]
param([switch]$Clean)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $python)) {
    & (Join-Path $root "bootstrap.ps1")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

& $python -m pip install --disable-pip-version-check -e "${root}[dev]"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($Clean) {
    foreach ($name in @("build", "dist")) {
        $candidate = [IO.Path]::GetFullPath((Join-Path $root $name))
        if (Test-Path -LiteralPath $candidate) {
            if (-not $candidate.StartsWith([IO.Path]::GetFullPath($root), [StringComparison]::OrdinalIgnoreCase)) {
                throw "Refusing to remove a build path outside the tool directory."
            }
            Remove-Item -Recurse -Force -LiteralPath $candidate
        }
    }
}

& $python -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --name pid-tool `
    --distpath (Join-Path $root "dist") `
    --workpath (Join-Path $root "build") `
    --specpath $root `
    --paths (Join-Path $root "src") `
    --collect-submodules pid_tool `
    --collect-submodules serial `
    --exclude-module tkinter `
    --exclude-module PyQt5 `
    --exclude-module PySide6 `
    (Join-Path $root "scripts\entrypoint.py")
exit $LASTEXITCODE
