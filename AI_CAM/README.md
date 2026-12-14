# AI_CAM

让 AI 通过手机摄像头看实物：板子、屏幕、LED、接线。手机装 IP Webcam（把手机变成 WiFi 网络摄像头的安卓 App），AI 用这里的命令行工具自己连接、拍照、定频连拍、录像、切前后摄像头、开手电、变焦、对焦。加 `--json` 后结果都是 JSON，图片和视频存在 `captures/`，AI 直接读图。

## 准备

| 哪边 | 做什么 |
|---|---|
| 手机 | 装 [IP Webcam](https://play.google.com/store/apps/details?id=com.pas.webcam)，打开后划到最下面点“启动服务器”，架好对准要看的东西 |
| 电脑 | 装好 [uv](https://docs.astral.sh/uv/)；第一次运行会联网下载 Python 和 OpenCV，约 20 秒 |

手机和电脑在同一个网段时，工具自动扫描找到手机。不在同一个网段时（比如电脑插网线、手机连 WiFi，两边地址前三段不一样），把手机屏幕上显示的地址告诉 AI 一次，之后会记住。

电脑开着 TUN 模式的代理（Clash、Mihomo 等）时，工具自己会绕开代理直连手机，不用改代理设置。

通过工具改的设置（画面方向、分辨率、对焦等）只在 App 这次运行期间有效，App 重启后回到它自己的默认值。手机竖着架的话，建议在 App 的视频设置里把方向直接设成竖屏。

想自己看实时画面摆机位：双击 `preview.cmd`。它用的是浏览器，开着 TUN 代理时要先在代理里把局域网设成直连，否则页面打不开。

## 交给 AI

> 你可以通过视觉进行调试，摄像头已经架好，工具在 C:\Users\PC\Desktop\Temp\AI_Tools\AI_CAM

AI 会读 `SKILL.md`：先连上手机，再按需要拍照、连拍或录像，看不清会自己变焦、对焦、开手电。

常用的话，把 `AI_CAM` 文件夹链接到 AI 工具的技能目录，以后不用说路径：

```powershell
# Claude Code
New-Item -ItemType Junction -Path "$HOME\.claude\skills\cam" -Target "C:\Users\PC\Desktop\Temp\AI_Tools\AI_CAM"
# omp
New-Item -ItemType Junction -Path "$HOME\.omp\agent\skills\cam" -Target "C:\Users\PC\Desktop\Temp\AI_Tools\AI_CAM"
```

可以这样说：

- “固件烧完了，看一眼屏幕显示对不对”
- “看看板子上哪几个灯亮着”
- “我按一下按键，你盯 5 秒看灯怎么变”
- “芯片丝印是什么型号，看不清就放大”
- “录 10 秒给我留个底”

## 命令

PowerShell 和 cmd 用 `cam-tool.cmd`，bash（包括 Windows 上的 Git Bash）用 `bash cam-tool.sh`，参数相同。

| 命令 | 作用 |
|---|---|
| `status` | 连接手机，列出当前设置和每项能取的值 |
| `snap` | 拍一张（取当前视频画面） |
| `snap --photo` | 拍一张最高分辨率的照片，先自动对焦（已设成手动对焦时保持手动的焦距） |
| `snap --photo --crop 10,60,45,85` | 拍一张最高分辨率的照片，只留指定的一块。四个数依次是左、上、右、下四条边，按整张照片宽高的百分比算（0 到 100），从左上角量起 |
| `burst --count 8 --interval 0.5` | 每隔 0.5 秒留一张，共 8 张，外加带序号和时间的总览拼图；`--interval 0` 是每帧都留 |
| `record 5` | 录 5 秒存成 mp4。只能事先指定时长，没有“先开始、之后再停” |
| `camera front` / `camera back` | 切前后摄像头。只有这两个：手机后面的广角、长焦等其他镜头，IP Webcam 不开放 |
| `torch on` / `torch off` | 开关手电（只有后摄有） |
| `zoom 3` | 放大到 3 倍（1 到 10），只能放大画面正中 |
| `focus` | 自动对焦一次（对画面正中的东西）；之前是手动对焦的话，先切回自动 |
| `focus 20` | 手动对焦，固定在离手机 20 厘米处（单位厘米，取镜头支持的最近一档）。近处的东西自动对焦对不上时用 |
| `set 设置名 值` | 改 `status` 里列出的任何设置，比如分辨率 `set video_size 3840x2160`、画质 `set quality 90` |
| `preview` | 在浏览器里打开手机的实时画面 |

`--host 手机地址` 手动指定手机，指定一次后会记在 `config/cam.json`。

时间精度：`burst` 标的时间是电脑收到画面的时刻，`record` 的帧按平均帧率均匀排。看先后顺序和大致节奏可以，精确测闪烁周期要用示波器或逻辑分析仪。

## 实测情况

| 项目 | 状态 |
|---|---|
| 真机（安卓手机，IP Webcam Server 0.4；Windows 11 电脑插网线，手机连 WiFi，两边不同网段，电脑开着 Mihomo TUN） | 已实测全部命令。视频流 640x480 到 3840x2160 都约 30 帧/秒；照片最大 4096x3072；录像 2/5/10 秒时长误差在 0.05 秒内；连拍间隔 0.1 到 2 秒，单帧最多晚 40 毫秒；手动对焦 20 厘米和 40 厘米都能对实 |
| `--crop` 裁剪、`focus 厘米数`（后加的两项） | 用本机模拟的 IP Webcam 测过，真机还没测。`focus 厘米数` 发给手机的就是上一行实测过的那两项手动对焦设置 |
| WiFi 掉线 | 实测中手机 WiFi 偶尔断 4 到 17 秒（ping 也不通）。拍照会自动重试；连拍和录像撞上会报 `stream_failed`，重跑即可 |
| 自动扫描到手机、扫到多台手机 | 用本机模拟的 IP Webcam 测过；真机因为不在同一网段没走到这一步 |
| `preview` 浏览器预览 | 命令能打开浏览器；这台电脑开着 TUN 代理，页面连不上手机 |
| Linux / macOS | 未测 |

## 文档

| 文件 | 内容 |
|---|---|
| [SKILL.md](SKILL.md) | AI 的操作步骤、命令、报错含义 |
