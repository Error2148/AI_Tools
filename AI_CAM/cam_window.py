import time
import tkinter as tk
from io import BytesIO

from PIL import Image, ImageTk


_DARK = "#0c0e11"
_BAR = "#1b1e24"
_RED = "#ff3344"
_RIM = 4


def _fit(size, bounds):
    width, height = size
    scale = min(bounds[0] / width, bounds[1] / height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _photo_text(timestamp):
    clock = time.strftime("%H:%M:%S", time.localtime(timestamp)) if timestamp is not None else "—"
    return f"最近拍照  {clock}"


def run(view):
    """Run on the GUI thread; view() returns the latest nonblocking preview snapshot."""
    root = tk.Tk()
    root.title("AI Camera")
    root.minsize(320, 200)
    bounds = min(680, root.winfo_screenwidth() * 2 // 5), min(560, root.winfo_screenheight() // 2)
    last_photo = view()[1]

    bar = tk.Frame(root, bg=_BAR, padx=12, pady=6)
    bar.pack(side="bottom", fill="x")
    style = dict(bg=_BAR, fg="#c6cbd3", font=("Microsoft YaHei UI", 10))
    photo = tk.Label(bar, text=_photo_text(last_photo), **style)
    photo.pack(side="left")
    record = tk.Label(bar, text="未录像", **style)
    record.pack(side="right")
    dot = tk.Label(bar, bg=_BAR, fg=_RED, font=("Segoe UI", 10))
    dot.pack(side="right")

    # Reserve the rim permanently so flashing never changes the image geometry.
    rim = tk.Frame(root, bg=_DARK, width=640, height=360)
    rim.pack(fill="both", expand=True)
    rim.pack_propagate(False)
    screen = tk.Label(rim, bg=_DARK, fg="#c6cbd3", font=("Microsoft YaHei UI", 12),
                      text="连接中…", bd=0, padx=0, pady=0)
    screen.pack(fill="both", expand=True, padx=_RIM, pady=_RIM)

    rendered = source_size = picture = None

    def display(frame, disconnected):
        nonlocal rendered, source_size, picture
        if not screen.winfo_ismapped():
            return
        if disconnected or frame is None:
            message = "连接已断开，正在重连…" if disconnected else "连接中…"
            if rendered != message:
                screen.configure(image="", text=message)
                rendered, picture = message, None
            return

        stamp, jpeg = frame
        area = screen.winfo_width(), screen.winfo_height()
        if rendered == (stamp, area):
            return
        rendered = stamp, area
        try:
            with Image.open(BytesIO(jpeg), formats=("JPEG",)) as image:
                if source_size != image.size:
                    source_size = image.size
                    width, height = _fit(source_size, bounds)
                    rim.configure(width=width + 2 * _RIM, height=height + 2 * _RIM)
                size = _fit(source_size, area)
                image.draft("RGB", size)
                pixels = image if image.size == size else image.resize(size, Image.Resampling.BILINEAR)
                if picture is None or (picture.width(), picture.height()) != size:
                    picture = ImageTk.PhotoImage(pixels, master=root)
                    screen.configure(image=picture, text="")
                else:
                    picture.paste(pixels)
        except OSError:  # A malformed JPEG must not stop the next poll.
            screen.configure(image="", text="画面暂不可用")
            picture = None

    elapsed = flash_until = None

    def poll():
        nonlocal last_photo, elapsed, flash_until
        frame, saved, recording, disconnected = view()
        now = time.monotonic()
        if saved != last_photo:
            last_photo = saved
            photo.configure(text=_photo_text(saved))
            if saved is not None:
                rim.configure(bg=_RED)
                flash_until = now + 0.25
        if flash_until is not None and now >= flash_until:
            rim.configure(bg=_DARK)
            flash_until = None

        seconds = None if recording is None else max(0, int(now - recording))
        if seconds != elapsed:
            elapsed = seconds
            if seconds is None:
                dot.configure(text="")
                record.configure(text="未录像")
            else:
                dot.configure(text="●")
                record.configure(text=f"录像中 {seconds // 60:02d}:{seconds % 60:02d}")

        display(frame, disconnected)
        root.after(max(1, 16 - int((time.monotonic() - now) * 1000)), poll)

    root.after_idle(poll)
    root.mainloop()
