import math
import time
import tkinter as tk
from io import BytesIO
from tkinter import font

from PIL import Image, ImageOps, ImageTk


_DARK = "#0c0e11"
_BAR = "#1b1e24"
_RED = "#ff3344"
_MINT = "#57efbd"
_WHITE = "#f2f6fb"
_POINTS = ("#ffd252", "#65ceff", "#86ed82", "#ff93e6", "#ffa278")
_RIM = 4


def _fit(size, bounds):
    width, height = size
    scale = min(bounds[0] / width, bounds[1] / height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _photo_text(timestamp):
    clock = time.strftime("%H:%M:%S", time.localtime(timestamp)) if timestamp is not None else "—"
    return f"最近拍照  {clock}"


def _image(master, jpeg, area, previous=None):
    with Image.open(BytesIO(jpeg), formats=("JPEG",)) as image:
        # JPEG draft works in stored axes; all subsequent geometry is upright.
        orientation = image.getexif().get(274, 1)
        swap = orientation in (5, 6, 7, 8)
        source = image.size[::-1] if swap else image.size
        size = _fit(source, area)
        image.draft("RGB", size[::-1] if swap else size)
        pixels = ImageOps.exif_transpose(image) if orientation != 1 else image
        if pixels.size != size:
            pixels = pixels.resize(size, Image.Resampling.BILINEAR)
        if previous is None or (previous.width(), previous.height()) != size:
            previous = ImageTk.PhotoImage(pixels, master=master)
        else:
            previous.paste(pixels)
        return previous, source


def _projection(rect, data):
    left, top, width, height = rect
    sx, sy = width / data["width"], height / data["height"]

    def point(x, y):
        return left + x * sx, top + y * sy

    return point


def _status(analysis, visible):
    if analysis is None:
        return ""
    detect = analysis["mode"] == "detect"
    name = "YOLO" if detect else "追踪"
    if "error" in analysis:
        error = " ".join(analysis["error"].split())
        detail = "错误：" + (error[:14] + "…" if len(error) > 14 else error)
    elif analysis.get("loading"):
        detail = "启动中…"
    elif not visible:
        detail = "等待画面"
    elif detect:
        name += " GPU" if analysis["backend"].startswith("DirectML") else " CPU"
        detail = len(analysis["detections"])
    else:
        points = analysis["points"]
        found = sum(p["xy"] is not None for p in points)
        detail = found if found == len(points) else f"{found}/{len(points)}"
    return f"{name} · {detail}"


class _CaptureRim(tk.Frame):
    def __init__(self, root, shots):
        super().__init__(root, bg=_DARK, width=640, height=360)
        self.shown = shots
        self.flash_until = None
        self.color = _DARK

    def indicate(self, shots, recording, now):
        # Separate even back-to-back shots by one redraw at the base color.
        if self.flash_until is not None:
            if now >= self.flash_until or shots > self.shown:
                self.flash_until = None
        elif shots > self.shown:
            self.shown += 1
            self.flash_until = now + 0.25

        color = _RED if recording else _DARK
        if self.flash_until is not None:
            color = "#ff9099" if recording else _RED
        if color != self.color:
            self.configure(bg=color)
            self.color = color


class _StreamInfo(tk.Label):
    """Measure frames actually drawn, not incoming frames or analysis updates."""
    def __init__(self, parent, caption):
        super().__init__(parent, bg=_BAR, fg=_WHITE, font=caption, text="— FPS")
        self.source = None

    def sample(self, screen, now):
        size = screen.source if screen.picture is not None and screen.winfo_ismapped() else None
        if size != self.source:
            self.source = size
            if size is None:
                self.configure(text="— FPS")
                return
            self.resolution = f"{size[0]}×{size[1]}"
            self.configure(text=f"{self.resolution}   — FPS")
            self.stamp = screen.rendered[0]
            self.start, self.count = now, 0
        elif size is not None:
            # Resizing can repaint the same JPEG several times.
            if self.stamp != screen.rendered[0]:
                self.stamp = screen.rendered[0]
                self.count += 1
            elapsed = now - self.start
            if elapsed >= 1:
                self.configure(text=f"{self.resolution}   {self.count / elapsed:.1f} FPS")
                self.start, self.count = now, 0


class _Screen(tk.Canvas):
    def __init__(self, rim, bounds):
        super().__init__(rim, bg=_DARK, bd=0, highlightthickness=0)
        self.bounds = bounds
        self.picture = self.source = self.rect = self.rendered = None
        self.frame_item = self.create_image(0, 0, anchor="nw")
        self.message = self.create_text(0, 0, fill="#c6cbd3", font=("Microsoft YaHei UI", 12))
        self.caption = font.Font(root=self, family="Microsoft YaHei UI", size=-12, weight="bold")
        self.label_height = self.caption.metrics("linespace") + 4
        self.layer = self.note_state = None
        self.inset = tk.Canvas(self, bg=_BAR, bd=0, highlightthickness=1, highlightbackground="#83909d")
        self.still = None

    def display(self, frame, disconnected, analysis, note):
        if not self.winfo_ismapped():
            return
        area = self.winfo_width(), self.winfo_height()
        key = (frame[0] if frame is not None else None, disconnected, area)
        if self.rendered != key:
            self.rendered = key
            self._frame(frame, disconnected, area)

        # Inference, video and captured notes can each change independently.
        data = analysis if self.picture is not None and analysis and "width" in analysis else None
        if data is not None and self.source != (data["width"], data["height"]):
            data = None  # A new stream size can arrive before its first analysis.
        if self.layer != (self.rect, data):
            self.layer = self.rect, data
            self.delete("marks")
            if data is not None:
                point = _projection(self.rect, data)
                if data["mode"] == "detect":
                    self._detections(data["detections"], point)
                else:
                    self._tracks(data["points"], point)
                self.tag_raise("labels")
        if self.note_state != (note, area):
            self.note_state = note, area
            self._note(note, area)

    def _frame(self, frame, disconnected, area):
        if disconnected or frame is None:
            message = "连接已断开，正在重连…" if disconnected else "连接中…"
        else:
            try:
                picture, source = _image(self, frame[1], area, self.picture)
            except OSError:  # A malformed JPEG must not stop the next poll.
                message = "画面暂不可用"
            else:
                if self.source != source:
                    self.source = source
                    w, h = _fit(source, self.bounds)
                    self.master.configure(width=w + 2 * _RIM, height=h + 2 * _RIM)
                if self.picture is not picture:
                    self.picture = picture
                    self.itemconfigure(self.frame_item, image=picture)
                    self.itemconfigure(self.message, text="")
                w, h = picture.width(), picture.height()
                rect = (area[0] - w) // 2, (area[1] - h) // 2, w, h
                if rect != self.rect:
                    self.rect = rect
                    self.coords(self.frame_item, rect[0], rect[1])
                return

        self.picture = self.rect = None
        self.itemconfigure(self.frame_item, image="")
        self.coords(self.message, area[0] // 2, area[1] // 2)
        self.itemconfigure(self.message, text=message)

    def _label(self, x, y, text, color, occupied, gap=0, below=False):
        left, top, width, height = self.rect
        w, h = self.caption.measure(text) + 10, self.label_height
        if below:
            x -= w / 2
        elif gap:
            x += gap if x + gap + w <= left + width else -gap - w
        x = max(left, min(x, left + width - w))
        above, under = y - gap - h, y + gap
        rows = (under, above) if below else (above, under)
        # Labels near the top edge often have room only below the box. Slide
        # over the actual occupied edges, not a fixed number of text rows.
        for t, b in sorted((t, b) for l, t, r, b in occupied if x < r and x + w > l):
            if under + h + 2 > t and under < b + 2:
                under = b + 2
        for row in (*rows, under):
            if top <= row <= top + height - h and all(
                    x + w <= l or x >= r or row + h <= t or row >= b for l, t, r, b in occupied):
                y = row
                break
        else:
            y = max(top, min(rows[0], top + height - h))
        occupied.append((x, y, x + w, y + h))
        tags = ("marks", "labels")
        self.create_rectangle(x, y, x + w, y + h, fill=_DARK, outline="", tags=tags)
        self.create_text(x + 5, y + h / 2, text=text, anchor="w", fill=color, font=self.caption, tags=tags)

    def _detections(self, detections, point):
        occupied = []
        for hit in detections:
            left, top, right, bottom = hit["xyxy"]
            a, b = point(left, top), point(right, bottom)
            self.create_rectangle(a, b, outline=_DARK, width=3, tags="marks")
            self.create_rectangle(a, b, outline=_MINT, width=2, tags="marks")
            self._label(*a, f"{hit['label']} {hit['confidence']:.1%}", _MINT, occupied)

    def _line(self, path, color, **options):
        self.create_line(path, fill=_DARK, width=4, tags="marks", **options)
        self.create_line(path, fill=color, width=2, tags="marks", **options)

    def _tracks(self, points, point):
        visible = {p["name"]: p["xy"] for p in points if p["xy"] is not None}
        occupied = []
        if "P1" in visible and "REF" in visible:
            target, ref = visible["P1"], visible["REF"]
            a, b = point(*target), point(*ref)
            self._line((a, b), _WHITE, arrow="both", dash=(5, 4))
            self._label((a[0] + b[0]) / 2, (a[1] + b[1]) / 2,
                        f"间距 {math.dist(target, ref):.1f} px", _WHITE, gap=8, below=True, occupied=occupied)

        for i, p in enumerate(points):
            xy, origin, trail = p["xy"], p["origin"], p["trail"]
            if xy is None:
                continue
            x, y = point(*xy)
            text = p["name"]
            color = _WHITE if text == "REF" else _POINTS[i % len(_POINTS)]
            if len(trail) > 1:
                self._line([point(*pos) for pos in trail], color)
            if origin is not None:
                text += f" 位移 {math.dist(origin, xy):.1f} px"
                if origin != xy:
                    start = point(*origin)
                    self._line((start, (x, y)), color, arrow="last", arrowshape=(10, 12, 4))
                    self.create_oval(start[0] - 3, start[1] - 3, start[0] + 3, start[1] + 3,
                                     outline=color, fill=_DARK, tags="marks")
            self._line((x - 8, y, x + 8, y), color)
            self._line((x, y - 8, x, y + 8), color)
            self._label(x, y, text, color, gap=10, occupied=occupied)

    def _note(self, note, area):
        self.inset.delete("all")
        self.still = None
        if note is None:
            self.inset.place_forget()
            return
        bounds = min(220, area[0] // 3), min(144, area[1] // 3)
        try:
            self.still, _ = _image(self.inset, note["jpeg"], bounds)
        except OSError:
            self.inset.place_forget()
            return
        title = f"快照 · {note['title']}"
        w, h = self.still.width(), self.still.height()
        width = max(w, min(bounds[0], self.caption.measure(title) + 12))
        left, top = (width - w) // 2, self.label_height + 2
        self.inset.configure(width=width, height=top + h)
        self.inset.create_text(6, top / 2, anchor="w", text=title, fill=_WHITE, font=self.caption)
        self.inset.create_image(left, top, image=self.still, anchor="nw")
        point = _projection((left, top, w, h), note)
        for l, t, r, b in note.get("boxes", ()):
            a, end = point(l, t), point(r, b)
            self.inset.create_rectangle(a, end, outline=_DARK, width=3, dash=(5, 3))
            self.inset.create_rectangle(a, end, outline=_POINTS[0], width=2, dash=(5, 3))
        self.inset.place(relx=1, rely=1, x=-8, y=-8, anchor="se")


def run(view, stop):
    """Run on the GUI thread. Both snapshot and stop callbacks must be nonblocking."""
    root = tk.Tk()
    root.title("AI Camera")
    root.minsize(320, 200)
    bounds = min(680, root.winfo_screenwidth() * 2 // 5), min(560, root.winfo_screenheight() // 2)
    shots, last_photo = view()[1]

    bar = tk.Frame(root, bg=_BAR, padx=10, pady=5)
    bar.pack(side="bottom", fill="x")
    bar.columnconfigure(1, weight=1)
    style = dict(bg=_BAR, fg="#c6cbd3", font=("Microsoft YaHei UI", -13))
    photo = tk.Label(bar, text=_photo_text(last_photo), **style)
    photo.grid(row=0, column=0, sticky="w")
    timer = tk.Frame(bar, bg=_BAR)
    timer.grid(row=0, column=2, sticky="e")
    dot = tk.Label(timer, bg=_BAR, fg=_RED, font=("Segoe UI", -13))
    dot.pack(side="left")
    record = tk.Label(timer, text="未录像", **style)
    record.pack(side="left")

    # Reserve the rim permanently so flashing never changes the image geometry.
    rim = _CaptureRim(root, shots)
    rim.pack(fill="both", expand=True)
    rim.pack_propagate(False)
    screen = _Screen(rim, bounds)
    screen.pack(fill="both", expand=True, padx=_RIM, pady=_RIM)

    middle = tk.Frame(bar, bg=_BAR)
    middle.columnconfigure(0, weight=1)
    stream = _StreamInfo(middle, screen.caption)
    stream.grid(row=0, column=0, sticky="w")
    # Reserve a full reading even during warm-up so the bar doesn't jump.
    stream_width = screen.caption.measure("0000×0000   00.0 FPS") + 6
    controls = tk.Frame(middle, bg=_BAR)
    status = tk.Label(controls, bg=_BAR, font=screen.caption, padx=6)
    button = tk.Button(controls, text="停止", command=stop, font=screen.caption,
                       bg="#37404c", fg=_WHITE, activebackground="#485463", activeforeground=_WHITE,
                       bd=0, highlightthickness=0, padx=8, pady=3, cursor="hand2")
    button.pack(side="right", padx=(0, 6))
    status.pack(side="left")
    button_width = button.winfo_reqwidth() + 6
    fixed_width = button_width + status.winfo_reqwidth()  # Empty label includes its padding.
    bar.rowconfigure(0, minsize=button.winfo_reqheight())
    root.bind("<Escape>", lambda event: stop() if controls.winfo_ismapped() else None)

    elapsed = control_state = None

    def poll():
        nonlocal last_photo, elapsed, control_state
        frame, (shots, saved), recording, disconnected, analysis, note = view()
        now = time.perf_counter()
        rim.indicate(shots, recording is not None, now)
        if saved != last_photo:
            last_photo = saved
            photo.configure(text=_photo_text(saved))

        seconds = None if recording is None else max(0, int(now - recording))
        if seconds != elapsed:
            elapsed = seconds
            if seconds is None:
                dot.configure(text="")
                record.configure(text="未录像")
            else:
                dot.configure(text="●")
                record.configure(text=f"录像中 {seconds // 60:02d}:{seconds % 60:02d}")

        screen.display(frame, disconnected, analysis, note)
        stream.sample(screen, time.perf_counter())
        text = _status(analysis, screen.picture is not None)
        state = (text, root.winfo_width(), recording is not None, saved is not None)
        if control_state != state:
            control_state = state
            available = root.winfo_width() - 20
            width = stream_width
            if not text:
                controls.grid_remove()
            else:
                status.configure(text=text, fg="#ff9688" if "error" in analysis else _MINT,
                                 wraplength=max(1, available - fixed_width))
                width += status.winfo_reqwidth() + button_width
                # Long analysis errors can need a row of their own.
                if width > available:
                    controls.grid(row=1, column=0)
                else:
                    controls.grid(row=0, column=1)
            clocks = photo.winfo_reqwidth() + record.winfo_reqwidth() + dot.winfo_reqwidth()
            if width + clocks > available:
                middle.grid(row=1, column=0, columnspan=3, sticky="ew" if text else "")
            else:
                middle.grid(row=0, column=1, columnspan=1, sticky="")
        root.after(max(1, 16 - int((time.perf_counter() - now) * 1000)), poll)

    root.after_idle(poll)
    root.mainloop()
