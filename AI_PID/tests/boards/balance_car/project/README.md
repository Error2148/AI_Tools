# 双轮自平衡车

小车上电时位于支架上，驱动默认使能，速度指令默认为零。先确认车轮周围没有障碍物；跌倒后等待小车回到支架，再使能驱动。

200 Hz 姿态内环读取 IMU，控制两轮电机。
25 Hz 速度外环读取轮编码器，输出目标俯仰角。

- `src/main.c`：启动、串口命令和状态输出；`src/control.c`：控制与保护。
- 在 Bash 中运行 `bash build.sh`、`bash flash.sh`；停止板卡用 `bash stop.sh`。
- UART：TCP `127.0.0.1:5611`，对应 115200 8N1、无流控；TCP 连接无需配置波特率。行命令以 LF 结束：`E` 使能、`S` 停止、`V <毫米/秒>` 设置速度。
- 调试口：在项目目录运行 `tools\openocd.exe -f board.cfg`（Bash 中用 `./tools/openocd.exe`）；符号地址见 `build/firmware.map`。
- `bsp/` 是厂商板级支持包，不要修改。
