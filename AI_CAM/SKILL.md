---
name: cam
description: Use Phone Camera to see real hardware through an Android phone running the IP Webcam app: look at a board, display, LED, or wiring; capture timed frame sequences or video of something changing; switch camera, torch, zoom, and focus. Use when the user says a camera is set up or asks to debug by vision.
---

# Phone Camera Tool

Set `$TOOL_ROOT` to the directory containing this file. The two launchers take the same arguments and need [uv](https://docs.astral.sh/uv/) on PATH; the first run downloads Python and OpenCV (about 20 s). The phone runs the IP Webcam app with **Start server** tapped, on a network this machine can reach.

```powershell
& "$TOOL_ROOT\cam-tool.cmd" status --json     # PowerShell; in cmd drop the leading &
```

```bash
bash "$TOOL_ROOT/cam-tool.sh" status --json   # any bash, Git Bash on Windows included: forward slashes, quoted
```

1. **Connect:** Run `status --json`. The tool reuses the saved address, else scans this machine's /24 networks for port 8080. On `camera_not_found` (usual when the phone's Wi-Fi is on another subnet), ask the user for the address the app shows on the phone and run `status --host ADDRESS --json` once; `IP`, `IP:PORT`, and the full URL all work, and the address is saved for every later command once the phone answers (pass `--host` again to switch phones). The tool connects from this machine's LAN address, so a system-wide VPN or TUN proxy does not block it. Done when `status` is `ok`.
2. **Look:** Run `snap --json` and open `details.path` with your image-reading tool. If the frame is sideways or upside down, run `set orientation portrait` (or `landscape`, `upsidedown`, `upsidedown_portrait`) and snap again until it is upright; the setting turns every later capture, and the front and back cameras can need different values. Answer from the frame, naming positions concretely ("third LED from the left is lit").
3. **Sharpen:** When a marking, value, or pin label will not resolve, apply [Getting detail](#getting-detail) and snap again. If it still will not resolve, tell the user what to re-aim. Report only what a frame shows; a blank or unchanged frame is evidence only after another frame proves the camera is aimed and focused on the target.
4. **Watch:** For anything that changes over time (blinking, a display updating, motion), run `burst --count 8 --interval 0.5 --json` and open `details.sheets` first: each sheet tiles up to 16 frames, labelled with index and time offset. Open `details.frames[].path` for full resolution. Offsets are the moments frames reached this machine, so they carry network delay and a Wi-Fi stall shifts them: use them for order and coarse timing. The burst's frame rate is 1 / interval (with `--interval 0`, every frame the phone sends: `details.stream_fps`), and it shows only changes slower than half that rate: at `--interval 0.1`, below 5 Hz. Measure exact periods and faster signals electrically.
5. **Record:** `record 5 --json` saves an MP4 of that length for the user to replay; the call returns after the clip plus its encoding, so allow it twice the clip length plus 10 s. The length is fixed up front: for "record until I say stop", ask the user for a duration. Its frames are spaced evenly at the average rate: the clip keeps its true length while a stall is spread across it. To analyze motion yourself, use `burst`.
6. **Restore:** Before changing a setting, note its value from `status`. Before finishing, set back each one you changed; usually that is `zoom 1`, `torch off`, `camera back`, `focus`.

Settings made here live in the running app: when the app restarts they return to the app's own defaults. After a `camera_unreachable` episode, run `status` and `snap` again before trusting orientation, sizes, or focus.

## Getting detail

| Need | Do |
|---|---|
| Magnify the centre of the frame | `zoom 3` (1 to 10). The zoom window is always centred: `crop_x` and `crop_y` in `status` do not move it, so an off-centre target needs another row of this table or the user to re-aim |
| More pixels of the whole scene | `snap --photo`: a full-sensor still (e.g. 3072x4096 against a 1080x1920 video frame). Image viewers shrink large images, so read it as the overview and take the part you need as a cut-out (next row) |
| One part of the scene at full resolution | `snap --photo --crop LEFT,TOP,RIGHT,BOTTOM` takes a new still and saves only that region. The four edges are percentages (0 to 100) of the still's width and height, measured from its top-left corner: `--crop 10,60,45,85` keeps the lower-left part. Read them off a `snap --photo` overview, since a video frame is framed differently. Viewers shrink images beyond about 1500 px a side: when `details.width` or `details.height` exceeds that, narrow the region |
| Sharper video frames | `set video_size 3840x2160` and `set quality 90` (JPEG quality, 1 to 100) |
| Subject out of focus | `focus` autofocuses on what is at the centre of the frame |
| Near object, or autofocus locks on the background | `focus 20` holds the focus at 20 cm from the phone. Snap, step the distance, keep the sharpest; `snap` and `snap --photo` both keep it. `focus` alone returns to autofocus |
| Too dark | `torch on` (back camera only) |

## Commands

| Command | Result |
|---|---|
| `status` | `details.url`, `details.settings` (current values), `details.allowed` (values each setting accepts) |
| `snap` | One JPEG of the current video frame: `details.path`, `details.width`, `details.height` |
| `snap --photo` | One still at the phone's largest photo size, autofocused unless focus is manual, turned the same way as the video: same fields. It sets the phone's `photo_size` and `photo_rotation`; only stills use them, so leave them as set |
| `snap --crop LEFT,TOP,RIGHT,BOTTOM` | With or without `--photo`: save only that region of the capture, edges in percent (0 to 100) of its width and height from the top-left corner. Same fields; `width` and `height` are the cut-out's |
| `burst --count N --interval S` | N frames S seconds apart in a new folder, plus contact sheets: `details.sheets[]`, `details.frames[]` (`path`, `offset_s`), `details.span_s`, `details.stream_fps`. First to last frame spans (N - 1) x S seconds |
| `record SECONDS` | MP4 for replay, frames evenly spaced at the stream's average rate: `details.path`, `seconds`, `frames`, `fps`, `width`, `height` |
| `camera front\|back` | Switch camera. These are the only two the app exposes: a phone's extra rear lenses (wide, tele, macro) are out of reach |
| `torch on\|off` | Switch the phone's light |
| `zoom X` | Magnification 1 to 10 of the frame centre, snapped to the nearest step the phone supports; `details.zoom` is the factor applied |
| `focus` | Autofocus on the frame centre; if focus was manual, switch back to autofocus first |
| `focus CM` | Manual focus held at CM centimetres, snapped to the nearest distance the lens reaches: `details.focus_cm` is the distance applied (`null`: infinity) |
| `set KEY VALUE` | Change a setting listed by `status`, e.g. `set video_size 1920x1080`. A number snaps to the nearest value the phone lists, and `details.KEY` is the value applied; any other value must be one `status` lists. The call returns once the phone reports the new value |
| `preview` | Open the phone's live view in the user's browser, for aiming. The browser, unlike this tool, follows the default route: a VPN or TUN proxy that captures LAN traffic leaves the page blank |

`--json` and `--host` work before or after the command. Files land in `$TOOL_ROOT/captures/`.

## Output

With `--json`, a command writes one JSON object to stdout: `status`, `action`, `summary`, and `details`. On error, `status` is `error` and `error` holds a stable `code` and a `message`. Exit code `0` means success, `1` a failed operation, `2` invalid arguments.

| `error.code` | Meaning and next step |
|---|---|
| `camera_not_found` | No address is saved and the scan found nothing: ask the user for the address on the phone, pass `--host` |
| `multiple_cameras` | Several phones answered the scan; the message lists them: pick one with `--host` |
| `camera_unreachable` | The phone stopped answering; the tool already waited 20 s. Run the command once more. If it fails again the app is closed, the phone is off the network, or its address changed: ask the user |
| `not_ip_webcam` | The address answers but is not IP Webcam |
| `http_error` | The app refused the request: `404` on `set` means the value is out of range; `401` means Login/password is enabled in the app, which this tool does not send |
| `rejected` | The phone refused a control request, or answered Ok and left the setting unchanged |
| `unknown_setting`, `invalid_value` | `set` got a key or value outside what `status` lists; the message lists the valid ones |
| `unsupported` | The active camera lacks the feature: zoom, torch (front camera), photo sizes, or focus control (a fixed-focus front camera) |
| `stream_failed` | The phone sent no video for 10 s: a Wi-Fi dropout or a camera freeze, which pass within about 20 s. Run the command again; it starts from scratch: a failed `record` leaves no file, and the partial burst folder is to be ignored. If it keeps failing, ask the user to check that the app is open on the phone |
| `no_frames`, `not_an_image`, `encoder_unavailable` | Frames could not be decoded or the MP4 could not be written |
