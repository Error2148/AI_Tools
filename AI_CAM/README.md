# AI_CAM

在安卓手机上打开 [Android IP Camera](https://github.com/DigitallyRefined/android-ip-camera/releases/latest)（DigitallyRefined），电脑双击 `preview.cmd`，或者直接让 AI 看板子。第一次连接会打开一个小窗口：实时画面、最近一次拍照时间和录像状态。照片保存成功时红框闪一次。只打开手机 App 不会启动电脑程序。

## 第一次用

1. 手机安装 Android IP Camera，允许使用相机，保留 HTTPS（默认端口 4444）。工具使用免登录接口，只在可信的局域网关闭 App 的身份验证。此时同网可访问手机端口的设备也能看画面；接 USB 不会自动关闭 Wi-Fi 监听。不用时从 App 退出。
2. 电脑安装 [uv](https://docs.astral.sh/uv/)，第一次运行自动准备 Python、OpenCV 和 Pillow。预览需要桌面环境和 Tk。
3. **有线**：用数据线连接，在手机系统设置里打开「USB 网络共享」，无需 USB 调试。Windows 把它当作一张网卡，部分手机拔线后需要重新开启共享。注意电脑的其他网络流量也可能走手机。
4. **无线**：电脑和手机网络互通即可。优先使用 USB 共享，其次使用记住的无线地址；地址变化时在上次的手机网段查找。第一次使用无线且跨网段时，运行一次 `cam-tool.cmd status --host 手机地址:4444`。以后换网或换手机也可这样指定。

工具记住手机的 HTTPS 证书指纹，同一个手机可以换地址。重装 App 或更换证书后，核对手机地址，再用 `--host` 重新选择。连接信息放在 `config/cam.json`，图像和录像放在 `captures/`。

## 使用

双击和 AI 命令复用同一窗口。画面断开时窗口不再展示旧图，恢复后继续显示。关闭窗口会结束预览，不安装常驻服务。下次调用会重新打开。手机熄屏后若断流，先唤醒并检查 App 的运行和省电设置。

将本目录的 `SKILL.md` 交给 AI，或直接说：“用 AI_CAM 看一下芯片丝印”。手动测试可在本目录用 PowerShell 运行 `./cam-tool.cmd status --json`，在 Bash 下用 `bash cam-tool.sh status --json`。

| 命令 | 用途 |
|---|---|
| `status` | 当前路径、各镜头 ID、可调参数和取值 |
| `preview` | 打开或复用实时窗口 |
| `camera main` / `tele` / `ultrawide` / `front` | 主摄 / 长焦 / 超广角 / 前摄，也可传 `status` 返回的镜头 ID；`back` 选择后置主摄 |
| `snap` | 从实时流取一帧，不需要重新拍高清照片 |
| `snap --photo` | 请求高清原图。查看实际返回的宽高，部分镜头输出小于标称分辨率 |
| `snap --photo --crop 10,60,45,85` | 高清拍照并只留指定区域，依次是左、上、右、下相对整幅图的百分比。普通 `snap` 也可裁剪 |
| `burst --count 8 --interval 0.5` | 按秒间隔连拍并输出总览拼图。`--interval 0` 保留连续帧 |
| `record 5` | 电脑保存 5 秒无声 MP4，结束后编码。红点和计时表示正在采集 |
| `focus` / `focus 20` | 自动对焦 / 尝试将焦点固定在约 20 厘米处，实际距离取决于镜头 |
| `zoom 2` / `torch on` / `torch off` | 变焦、开关补光 |
| `set video_size 1920x1080` / `set fps 30` | 调整视频分辨率、帧率，先查当前镜头支持的值 |

拍板子先用主摄找位置，再用长焦拍原图。看运动用实时流，不要循环拍高清照片。连拍时间以电脑收到画面为准，视频按平均帧率编码，不能拿来精确测量信号周期。手机上的镜头设置可能会保留，改动前先记住原值。
