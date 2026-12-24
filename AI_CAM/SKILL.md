---
name: cam
description: Inspect the user's real board, display, wiring, LEDs or moving hardware through an Android phone running DigitallyRefined Android IP Camera. Take photos, sequences or silent video; select physical lenses, focus, zoom and light.
---

# Phone Camera Tool

Use the launchers in the directory containing this file. Windows PowerShell: `& "$TOOL_ROOT\cam-tool.cmd" status --json`; Bash: `bash "$TOOL_ROOT/cam-tool.sh" status --json`. Requires `uv`, a desktop with Tk, and a phone with Android IP Camera open. The first run prepares Python, OpenCV and Pillow. No permanent PC service or QR pairing.

## Connection

1. Start with `status --json`. On Windows the tool tries Android USB tethering first, then the saved wireless endpoint, then app discovery in the remembered phone subnet or local subnets. Do not start by asking the user for an IP. `details.url` and `details.link` identify the route. A small desktop preview opens automatically. `preview` or double-clicking `preview.cmd` opens the same window. It shows live video, last successful photo time and recording state. Successful saves flash a red border; bursts flash once on completion.
2. If the app is asleep or not reachable, have the user wake the phone and leave the app open. USB means the system's **USB tethering** option, not USB debugging. A charging-only cable cannot carry the connection. For wireless use, routing between the computer and phone must work. On first use across subnets or a move to a different network, supply `--host IP:PORT` once (default HTTPS port 4444). An explicit address selects a phone and trusts its certificate; verify the address before replacing an existing phone. Never select a different camera just to bypass a certificate mismatch.
3. Only the app's unauthenticated mode is supported. With authentication off other devices able to reach the phone may view it too. Use a trusted network. Do not change access settings for the user.

## Taking a look

- `snap` saves a fresh frame from the shared live stream. Read `details.path` with the image tool; do not infer board state from a connection result or an old frame.
- `snap --photo` requests a full-resolution still. Use the returned `details.width` and `details.height`, not the list of advertised sizes. Add `--crop LEFT,TOP,RIGHT,BOTTOM` to either kind of shot; percentages from the top-left, e.g. `snap --photo --crop 10,60,45,85`. Crop takes a new shot. Inspect the marking before claiming a part number.
- `camera main` for context, `camera tele` for markings, `camera ultrawide` for the workbench, `camera front` for the selfie camera. `camera back` chooses the rear main camera. `camera ID` selects a specific ID from `details.cameras`. Do not hardcode IDs. Switching lenses can change framing and interrupt the stream briefly; get a fresh image afterwards.
- `zoom 2` changes the current lens zoom ratio. `focus` returns to autofocus; `focus 20` requests approximately 20 cm if manual focus is supported. `torch on` and `torch off` control the light. Use `status` for the active lens's `details.settings` and `details.allowed`, then `set KEY VALUE` (e.g. `set video_size 1920x1080`, `set fps 30`). Record settings before changing them, restore the values you changed on each lens, then restore the initial camera. Do not overwrite a user's intervening changes.
- `burst --count 8 --interval 0.5` captures a sequence; `--interval 0` keeps every frame delivered. Read `details.sheets` first, then individual `details.frames` as needed. Times are measured at PC receipt and include network jitter. For true timing of fast pulses use an oscilloscope or logic analyzer.
- `record 5` captures five seconds to a silent local MP4. Allow time for encoding after capture. Playback uses the observed average rate. For analysis of individual events, prefer a burst. Avoid changing camera or stream resolution during recording.

`--host` and `--json` work before or after the command. The JSON result has `status`, `action`, `summary`, `details` on success or `error.code` and `error.message` on failure. Files are in `captures/`. A failed command is not evidence of a successful shot. If the link drops, check `status` and obtain a new frame after the preview recovers. A partial burst or interrupted recording is not a valid measurement.
