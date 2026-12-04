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
$env:CAN_TOOL_HOME = $root

$portableExe = Join-Path $root "dist\can-tool\can-tool.exe"
if (Test-Path -LiteralPath $portableExe) {
    & $portableExe @toolArguments
    exit $LASTEXITCODE
}

$python = Join-Path $root ".venv\Scripts\python.exe"
$ready = $false
if (Test-Path -LiteralPath $python) {
    & $python -c "import portable_can" 2>$null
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

& $python -m portable_can @toolArguments
exit $LASTEXITCODE
