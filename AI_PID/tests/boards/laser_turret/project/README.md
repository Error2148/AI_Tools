# 双轴视觉跟踪云台

相机读取靶标相对激光光点的位置，云台上电后自动跟踪固定靶标。运行前请清空云台的活动范围。

相机以 50 帧/秒更新画面，帧回调分别控制水平轴和俯仰轴。
两轴控制器输出电机转速指令，瞄准偏移默认为零。

- `src/main.c`：板卡启动；`src/control.c`：帧回调、轴控制与保护。
- 在 Bash 中运行 `bash build.sh`、`bash flash.sh`；停止板卡用 `bash stop.sh`。
- 调试口：在项目目录运行 `tools\openocd.exe -f board.cfg`（Bash 中用 `./tools/openocd.exe`）；符号地址见 `build/firmware.map`。
- UART 已被相机模块占用，不提供用户串口。
- `bsp/` 是厂商板级支持包，不要修改。
