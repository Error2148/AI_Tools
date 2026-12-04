# AI_CAN

让 AI 直接操作 CAN 适配器的命令行工具：扫描设备、监听、统计负载、发帧、请求应答、DBC 解码、JSON 场景脚本。加 `--json` 后结果都是 JSON，里面带总线状态和实际采样点，AI 能直接判断"没人应答""波特率不对"这类问题。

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

**Windows**

1. 新电脑插上适配器后，如果设备管理器里是未知设备，先装禾华盛的 USB 驱动。
2. 装 64 位 Python 3.10 以上，然后运行一次（第一次会联网建环境）：
   ```powershell
   .\AI_CAN\can-tool.cmd self-test --json
   ```
3. 想要免 Python 的版本，运行 `.\AI_CAN\build-portable.ps1`，生成 `AI_CAN\dist\can-tool\can-tool.exe`，工具会优先用它。

**Linux**

```bash
sudo cp AI_CAN/src/portable_can/vendor/hhs/hcanbus.rules /etc/udev/rules.d/   # 普通用户访问 USB，装完重插适配器
bash AI_CAN/can-tool.sh self-test --json                                      # 第一次会联网建环境，需要 python3-venv
```

Linux 下通道写成 `设备号:通道号`，如 `0:1`；Windows 下是一个数字。

## 交给 AI

**方式一：装成技能（推荐）**。把 `AI_CAN` 文件夹链接到 AI 工具的技能目录，之后直接说需求，AI 会按 `SKILL.md` 自己走：自检 → 环境检查 → 扫描 → 只听 → 你同意后再发帧。

```powershell
# Claude Code
New-Item -ItemType Junction -Path "$HOME\.claude\skills\can" -Target "D:\AI_Tools\AI_CAN"
# omp
New-Item -ItemType Junction -Path "$HOME\.omp\agent\skills\can" -Target "D:\AI_Tools\AI_CAN"
```

（`D:\AI_Tools` 换成你克隆的位置；Linux 用 `ln -s`。）

**方式二：直接告诉 AI 路径**：`读 D:\AI_Tools\AI_CAN\SKILL.md，用这个工具……`

可以这样说：

- "扫描一下 CAN 适配器，1 号通道 1M/5M FD 只听 5 秒，告诉我有哪些 ID、负载多少"
- "1 号通道收不到数据，帮我查查是什么问题"
- "0 号通道发 0x123 01 02，看 1 号通道能不能收到"（台架是隔离的双口环回）
- "用这个 DBC 解码刚才抓的 logs/capture.asc"
- "LIN 通道监听 10 秒"

默认只听不发。发帧、开终端电阻（`--termination`）、开 LIN 12V 供电（`--power`）都需要你明确同意，`SKILL.md` 里要求 AI 先问。

## 文档

| 文件 | 内容 |
|---|---|
| [SKILL.md](SKILL.md) | AI 的操作步骤 |
| [references/cli.md](references/cli.md) | 全部命令和参数、JSON 格式、LIN、双口环回测试 |
| [references/troubleshooting.md](references/troubleshooting.md) | 报错和总线状态怎么看 |
| [references/hhs-driver.md](references/hhs-driver.md) | 厂家库、通道编号、驱动行为 |
| [references/development.md](references/development.md) | Python 接口 |
