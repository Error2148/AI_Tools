#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
test -f build/board.pid || exit 0
powershell.exe -NoProfile -NonInteractive -Command '
    $ErrorActionPreference = "Stop"
    $pidFile = Join-Path (Get-Location).Path "build\board.pid"
    $image = Join-Path (Get-Location).Path "build\run\firmware.exe"
    $value = Get-Content -LiteralPath $pidFile -TotalCount 1
    if ($value -match "^[1-9][0-9]*$") {
        $process = Get-Process -Id $value -ErrorAction SilentlyContinue
        if ($process -and ($process.Path -eq $image)) {
            try { $process.Kill() } catch { if (!$process.HasExited) { throw } }
            $process.WaitForExit()
        }
    }
    Remove-Item -LiteralPath $pidFile
'
