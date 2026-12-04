[CmdletBinding()]
param([switch]$Force)

$ErrorActionPreference = "Stop"
$root = [IO.Path]::GetFullPath($PSScriptRoot)
$venv = Join-Path $root ".venv"
$venvPython = Join-Path $venv "Scripts\python.exe"

function Invoke-BasePython {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)

    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) {
        & $py.Source -3 @Arguments
        return
    }

    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($python) {
        & $python.Source @Arguments
        return
    }

    throw "Python 3.10 or newer was not found. Download the ready-to-run package https://github.com/Error2148/AI_Tools/releases/latest/download/AI_CAN-windows-x64.zip or install 64-bit Python."
}

if ($Force -and (Test-Path -LiteralPath $venv)) {
    $resolvedVenv = [IO.Path]::GetFullPath($venv)
    if (-not $resolvedVenv.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove a virtual environment outside the tool directory."
    }
    Remove-Item -Recurse -Force -LiteralPath $resolvedVenv
}

if (-not (Test-Path -LiteralPath $venvPython)) {
    Invoke-BasePython -Arguments @("-c", "import sys; assert sys.version_info >= (3, 10), sys.version")
    if ($LASTEXITCODE -ne 0) {
        throw "Python 3.10 or newer is required."
    }
    Invoke-BasePython -Arguments @("-m", "venv", $venv)
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create the local Python environment."
    }
}

& $venvPython -m pip install --disable-pip-version-check --upgrade pip
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

& $venvPython -m pip install --disable-pip-version-check -e $root
exit $LASTEXITCODE
