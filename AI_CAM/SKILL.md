---
name: cam
description: 用安卓手机看板子、仪表、指示灯和运动机构，或离线处理图片、视频、连拍和 WAV；可裁图、抽帧、追踪、分析抖动和局部变化、运行 YOLO。
---

# AI_CAM

**直接拍，不用先查 status。** 从本文件所在目录执行，PowerShell 用 `.\cam-tool.cmd snap --json`，Bash 用 `bash cam-tool.sh snap --json`。下面只列参数，均可加 `--json`。第一次运行由 uv 准备环境。已有文件就直接分析，不连手机。

| 想看什么 | 第一步 | 打开结果中的 `details` |
|---|---|---|
| 现在的画面、灯和读数 | `snap` | 读 `path` 图片，不凭连接状态猜 |
| 在预览中持续框出物体 | `detect --live` | `detections` 给首个结果。用 `preview --json` 读 `analysis` 里的当前框，不要循环调用 `detect` |
| 实时看某个点的运动或两点间距 | `snap` → `track --live --point 260,340 --reference 260,120` | 在普通 `snap` 原图上选有明显边缘的点，用实际坐标替换示例。`analysis.points` 里 `xy` 是当前位置，`origin` 是扣除参考点平移后的起点 |
| 小字、丝印、同一张照片多处细节 | `snap --photo`，再用 `crop` | `path` 是高清原图，`width`、`height` 是实际像素 |
| 两个位置的相对位移 | `burst --count 12 --interval 0.3` → `track` 加 `--reference` | 看 `sheet` 总览和 `first` 原图，传 `folder` 给追踪，自动出对齐图 |
| 运动、周期、抖动 | `record 12` → `track` 加 `--axis y` 或 `x` | 至少覆盖三次往返。先看 `sheet`，再用 `frames` 取首帧。必要时用 `burst --count 300 --interval 0` 保留连续原图 |
| 快速闪屏 | `record 5` → `frames` 加 `--changes --watch` | `path` 是无声 MP4。允许录完后编码 |
| 刚才错过的现象 | `replay 5` | 保存现有预览最近至多 5 秒，没开预览就没有历史 |

**区分一次识别和持续预览。** `detect` 取一帧并保存，`detect --live` 或 `track --live` 在窗口里持续运行，不写文件。新实时任务替换旧任务，命令返回后仍会运行。用户要持续看就保留并告诉他怎么停；只为分析临时开启，用完执行 `stop`。停止不关预览、不打断录制。`--live` 不接文件，`--every`、`--axis` 用于离线分析。失配时 `xy` 为空，参考点失配时不报校正位移。用实时流尺寸取点，不能直接用高清照片或缩略图的像素。

## 对已经拿到的文件操作

用实际路径替换示例文件名。区域是原图的左、上、右、下边界百分比，不是宽高。时间从首帧开始，单位秒。

- `crop photo.jpg --box 10,20,40,60 --box 60,60,90,90 --scale 2` → `images[].path`。可加 `--px` 改用像素，`--rotate 90` 顺时针旋转。**`snap --crop` 会重新拍。**
- `frames clip.mp4 --at 0,0.8,1.6` → `sheet`、抽出的 PNG 和完整 `index`。也可 `--every 0.2`、`--start 1 --end 3`、`--crop 10,20,40,60`。命令行只列部分样本。
- `frames clip.mp4 --changes --watch 10,20,50,40 --watch 70,55,90,80` → 逐帧检查两个独立区域，`watches[].transition_times_s` 是候选变化时刻；读 `sheet` 核实内容，`csv` 查每帧亮度、颜色、差值。不要从稀疏总览数闪烁次数。
- `track 连拍目录 --point 260,340 --reference 260,120` → 扣除参考点平移后，`comparison.path` 自动对齐首帧和第一目标离起点最远的有效帧，给位移和距离；看原图确认哪帧是哪种状态。选**首帧原图像素**，不用拼图坐标，模板里要有明显边缘。`csv` 的 `dx,dy` 相对首帧，右、下为正，空值表示失配。无标尺不能换算毫米。
- `track clip.mp4 --point 260,340 --point 500,320 --axis y` → 用 `frames clip.mp4 --at 0` 取首帧选点。`motion.targets` 给往返周期、经过中点时刻 `crossings_s`、分方向抖动 RMS、频率和波峰时刻。单点也可用。把要比较的两点放最前，`phase_pairs` 按滞后秒数对齐，给各方向同阶段连图 `path` 和逐帧坐标。检出振动时尽量覆盖一个振动周期，可直接看有无回弹。正滞后表示较晚，空值不是零。`frames`、`track`、`detect` 也接受连拍目录和索引。
- `sound clip.wav`；明确要使用麦克风才运行 `sound --seconds 3`。只保留数值和 CSV。`detect photo.jpg` 在本机检测常见物体，省略文件则取新画面；首次下载约 36 MB 模型，不能认芯片型号。
- 内置功能不够再用 `python -c "import cv2, numpy, PIL"` 或 `python script.py`（仍接在 cam-tool 后面，不加 `--json`）。不要另装依赖。

## 连接和调整

首次预览或采集时，自动低画质的手机会优先使用支持的 1600×1200、60 FPS 上限，实际帧率可能更低。不要为提高清晰度重复改手机设置。正常关窗会尝试恢复自动调整项。YOLO 自动选择 CPU 或更快的 GPU，`preview --json` 看 `details.analysis.backend`；不要为识别另装 CUDA。预览画面与框独立更新，框可能滞后；要准确匹配某一帧用 `detect 文件`，不要拿实时框测时序。

电脑预览自动打开，默认横屏，跟随手机视频方向。用普通 `snap` 的画面取裁剪、识别和追踪坐标。需要竖屏时用 `set orientation portrait`，恢复横屏用 `set orientation landscape`。已有预览时，单次识别、裁剪和文件追踪会短暂显示来源缩略图，不影响实时任务或原文件。时间是电脑收帧时间，不是曝光时间；保留 MP4 同名的 `.frames.json`。失败读 `error.code`、`error.message`，不要拿中断的录制做测量。

仅诊断或调整时用 `status` 看 `settings`、`allowed`、`cameras`。`camera main|tele|ultrawide|front|ID`、`focus` 自动或 `focus 20` 厘米、`zoom 2`、`torch on|off`、`set video_size 1920x1080`。先记原值，逐镜头恢复自己的改动，不覆盖用户的新设置。采集中不要切镜头。

手机打开 Android IP Camera，保持唤醒。优先 USB 网络共享，其次同一局域网。仅支持可信网络下免登录模式。不要擅改鉴权或换手机；只有用户确认地址后才用 `--host IP:4444` 重新信任证书。
