# AI_CAN

让 AI 直接操作 CAN 适配器的命令行工具：自动识别接线的通道和波特率、监听、统计负载、发帧、请求应答、DBC 解码、JSON 场景脚本。加 `--json` 后结果都是 JSON，里面带总线状态和实际采样点，AI 能直接判断"没人应答""波特率不对"这类问题。

## 支持的设备

| 设备 | 状态 |
|---|---|
| 禾华盛（HHS）USB 转 CAN-FD 适配器 | 已实测：HCANFD Mini-II（双路 CAN-FD，硬件 V1.12，固件 V1.5.106），经典帧、FD+BRS 64 字节、扩展帧、批量 130 帧、请求应答均通过 |
| 禾华盛带 LIN 通道的适配器 | 已支持 `lin monitor / slave / send / request`，未上真机 |
| 禾华盛只有经典 CAN 的型号 | 不支持（厂家库只允许 CAN-FD 通道走工具用的接口） |
| 其他 python-can 接口 | 用 `--interface` 指定；只测过 `virtual` |

| 系统 | 状态 |
|---|---|
| Windows x64 | 已实测 |
| Linux x86_64 | 库能加载（WSL 验证），未接设备 |
| Linux ARM64（树莓派 5、Jetson、RK3588）/ ARM32（armv7l） | 内置厂家库，未测 |

厂家驱动库已内置在 `src/portable_can/vendor/hhs/`，来自禾华盛官方二次开发包（接口说明 V1.3）。

## 安装

**Windows**：从 [Releases](https://github.com/Error2148/AI_Tools/releases/latest) 下载 `AI_CAN-windows-x64.zip`，解压即用，不需要 Python。工具是 `AI_CAN\dist\can-tool\can-tool.exe`。本机的适配器用的是 Windows 10/11 自带的 WinUSB 通用驱动，一般不用另装驱动；如果设备管理器里显示未知设备，再装禾华盛的 USB 驱动。

也可以克隆源码，用 `AI_CAN\can-tool.cmd`（需要 64 位 Python 3.10+，第一次运行会联网建环境），或运行 `AI_CAN\build-portable.ps1` 自己打包 exe。

**Linux**：需要 Python 3.10+（Debian/Ubuntu 还要 `python3-venv`），第一次运行会联网建环境。

```bash
git clone https://github.com/Error2148/AI_Tools ~/AI_Tools
sudo cp ~/AI_Tools/AI_CAN/src/portable_can/vendor/hhs/hcanbus.rules /etc/udev/rules.d/   # 普通用户访问 USB，装完重插适配器
bash ~/AI_Tools/AI_CAN/can-tool.sh self-test --json
```

Linux 下通道写成 `设备号:通道号`，如 `0:1`；Windows 下是一个数字。

## 交给 AI

**最简单**：插好设备，把仓库地址发给 AI，例如"设备插好了，用 https://github.com/Error2148/AI_Tools 看看 CAN 总线上有什么"。AI 会按[仓库首页的步骤](../README.md#给-ai从这里开始)下载安装，再按 `SKILL.md` 依次自检、扫描、自动识别通道和波特率、监听。

**常用的话**：把 `AI_CAN` 文件夹链接到 AI 工具的技能目录，以后直接说需求即可：

```powershell
# Claude Code
New-Item -ItemType Junction -Path "$HOME\.claude\skills\can" -Target "$HOME\AI_Tools\AI_CAN"
# omp
New-Item -ItemType Junction -Path "$HOME\.omp\agent\skills\can" -Target "$HOME\AI_Tools\AI_CAN"
```

（Linux 用 `ln -s`。）

可以这样说：

- "看看 CAN 总线上有什么，负载多少"（AI 会先用 `detect` 自动找通道和波特率）
- "1 号通道收不到数据，帮我查查是什么问题"
- "0 号通道发 0x123 01 02，看 1 号通道能不能收到"（台架是隔离的双口环回）
- "用这个 DBC 解码刚才抓的 logs/capture.asc"
- "LIN 通道监听 10 秒"

默认只听不发；`detect` 也只听。发帧、开终端电阻（`--termination`）、开 LIN 12V 供电（`--power`）都需要你明确同意，`SKILL.md` 里要求 AI 先问。

## 文档

| 文件 | 内容 |
|---|---|
| [SKILL.md](SKILL.md) | AI 的操作步骤 |
| [references/cli.md](references/cli.md) | 全部命令和参数、JSON 格式、LIN、双口环回测试 |
| [references/troubleshooting.md](references/troubleshooting.md) | 报错和总线状态怎么看 |
| [references/hhs-driver.md](references/hhs-driver.md) | 厂家库、通道编号、驱动行为 |
| [references/development.md](references/development.md) | Python 接口 |
