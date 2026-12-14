#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
test -f build/firmware.exe || { echo 'Run build.sh first.' >&2; exit 1; }
( source ./stop.sh )
powershell.exe -NoProfile -NonInteractive -Command '
    $ErrorActionPreference = "Stop"
    $root = (Get-Location).Path
    $build = Join-Path $root "build"
    $image = Join-Path $build "run\firmware.exe"
    $pidFile = Join-Path $build "board.pid"
    $errorFile = Join-Path $build "board.stderr.log"
    New-Item (Split-Path $image) -ItemType Directory -Force | Out-Null
    Copy-Item (Join-Path $build "firmware.exe") $image -Force
    if (Test-Path -LiteralPath $errorFile) { Remove-Item -LiteralPath $errorFile }
    $process = Start-Process -FilePath $image -WorkingDirectory $root -WindowStyle Hidden -PassThru
    $clock = [Diagnostics.Stopwatch]::StartNew()
    try {
        while ($clock.ElapsedMilliseconds -lt 5000) {
            if ($process.HasExited) { throw "Board exited; see build/board.stderr.log" }
            if ((Test-Path $pidFile) -and ((Get-Content -LiteralPath $pidFile) -eq "$($process.Id)")) {
                Write-Output "Board running (PID $($process.Id))"
                exit 0
            }
            Start-Sleep -Milliseconds 20
        }
        throw "Board did not start; see build/board.stderr.log"
    } catch {
        if (!$process.HasExited) { $process.Kill(); $process.WaitForExit() }
        throw
    }
'
