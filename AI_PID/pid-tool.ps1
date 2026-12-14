# Windows PowerShell can turn redirected native stderr into error records.
$ErrorActionPreference = "Continue"
$PSNativeCommandUseErrorActionPreference = $false

if ($PSVersionTable.PSVersion -ge [version]"7.3") {
    $PSNativeCommandArgumentPassing = "Standard"
    $toolArguments = $args
} else {
    # Legacy argument passing drops empty strings and does not escape quotes.
    $toolArguments = foreach ($argument in $args) {
        '"' + ([string]$argument -replace '(\\*)"', '$1$1""' -replace '(\\+)$', '$1$1') + '"'
    }
}
$root = $PSScriptRoot

$portableExe = Join-Path $root "dist\pid-tool\pid-tool.exe"
if (Test-Path -LiteralPath $portableExe) {
    & $portableExe @toolArguments
    exit $LASTEXITCODE
}

$python = Join-Path $root ".venv\Scripts\python.exe"
$ready = $false
if (Test-Path -LiteralPath $python) {
    & $python -c "import pid_tool" 2>$null
    $ready = $LASTEXITCODE -eq 0
}

if (-not $ready) {
    # Keep bootstrap's Stop preference isolated from the caller's stderr redirection.
    $shell = if ($PSVersionTable.PSEdition -eq "Desktop") { "powershell.exe" } else { "pwsh.exe" }
    & (Join-Path $PSHOME $shell) -NoProfile -File (Join-Path $root "bootstrap.ps1")
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}

& $python -m pid_tool @toolArguments
exit $LASTEXITCODE
