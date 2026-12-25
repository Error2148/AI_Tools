# AI_Tools

给 AI 编程助手（Claude Code、omp、Codex 等）用的嵌入式调试工具。用户插好设备，把这个仓库地址发给 AI，AI 按下面的步骤自己安装、识别设备并完成操作。

| 工具 | 用途 |
|---|---|
| [AI_CAN](AI_CAN/) | 禾华盛 USB 适配器的 CAN / CAN-FD / LIN：自动识别通道和波特率、监听、统计、发帧、DBC 解码，输出 JSON |
| [AI_CAM](AI_CAM/SKILL.md) | 用运行 Android IP Camera 的安卓手机看实物，或分析已有图片、视频、WAV。拍照、录像、回看、裁图、抽帧、运动追踪、声音分析和 YOLO 检测。 |
| [AI_PID](AI_PID/) | 真机 PID 调参：AI 往固件里加采集模块，经串口或调试器（J-Link、ST-Link、OpenOCD）做试验，辨识被控对象、算参数并上机验证，输出 JSON 和报告。AI 读 `AI_PID/SKILL.md` |

用户这样说就行：

> 设备插好了，用 https://github.com/Error2148/AI_Tools 看看 CAN 总线上有什么

## 给 AI：从这里开始

使用摄像头或分析已有影像时，直接按 [AI_CAM/SKILL.md](AI_CAM/SKILL.md) 操作。下面的安装和检测步骤仅适用于 AI_CAN。

1. **安装到固定位置**（已经装过就直接用，不要重复下载）。

   Windows（PowerShell，不需要 Python）：

   ```powershell
   $root = "$env:USERPROFILE\AI_Tools"
   $can = "$root\AI_CAN\dist\can-tool\can-tool.exe"
   if (-not (Test-Path -LiteralPath $can)) {
       $zip = Join-Path $env:TEMP "AI_CAN-windows-x64.zip"
       Invoke-WebRequest "https://github.com/Error2148/AI_Tools/releases/latest/download/AI_CAN-windows-x64.zip" -OutFile $zip
       Expand-Archive $zip -DestinationPath $root -Force
   }
   & $can doctor --json
   ```

   Linux（x86_64、ARM64、ARM32；需要 Python 3.10+，首次运行联网安装依赖）：

   ```bash
   if [ -d ~/AI_Tools ]; then git -C ~/AI_Tools pull --ff-only; else git clone https://github.com/Error2148/AI_Tools ~/AI_Tools; fi
   can="bash $HOME/AI_Tools/AI_CAN/can-tool.sh"
   $can doctor --json
   ```

   Linux 下 `scan` 能找到设备但打开失败（`hhs_open_failed`），而当前用户不是 root 时，征得用户同意后安装 USB 权限规则，然后让用户重插设备：

   ```bash
   sudo cp ~/AI_Tools/AI_CAN/src/portable_can/vendor/hhs/hcanbus.rules /etc/udev/rules.d/
   sudo udevadm control --reload-rules && sudo udevadm trigger
   ```

2. **读 `AI_CAN/SKILL.md`**，用上面的 `$can` 作为工具命令，按它的步骤执行：`self-test` → `doctor` → `scan` → `detect`（自动找出接线的通道和波特率，只听不发）→ 按用户需求监听、统计或解码。
3. **默认只听不发。** 发帧、开终端电阻、开 LIN 12V 供电前，先向用户确认。命令都加 `--json`，并给工具调用留足超时：`detect` 在没有流量的通道上要约 35 秒。
