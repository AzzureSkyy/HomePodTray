"""macOS-flavoured UI: a dark popover control panel and dialogs, all on one Tk thread."""

from __future__ import annotations

import base64
import ctypes
import io
import logging
import math
import queue
import threading
import time
import tkinter as tk
from concurrent.futures import Future
from tkinter import font as tkfont
from typing import Callable, Optional

from . import APP_NAME, __version__
from .icons import speaker_icon

_LOGGER = logging.getLogger(__name__)

# macOS dark palette
BG = "#1e1e20"
CARD = "#2c2c2e"
CARD_HOVER = "#38383b"
BORDER = "#3a3a3d"
TEXT = "#f5f5f7"
SUB = "#98989d"
ACCENT = "#0a84ff"
ACCENT_HOVER = "#2b95ff"
GREEN = "#30d158"
RED = "#ff453a"
YELLOW = "#ffd60a"
GRAY = "#636366"

STATE_COLORS = {"idle": GRAY, "connecting": YELLOW, "streaming": GREEN, "error": RED}


# --------------------------------------------------------------------------- thread


class UIThread:
    """Owns the hidden Tk root and runs its mainloop on a dedicated thread."""

    _instance: Optional["UIThread"] = None
    _lock = threading.Lock()

    @classmethod
    def get(cls) -> "UIThread":
        with cls._lock:
            if cls._instance is None:
                cls._instance = UIThread()
            return cls._instance

    def __init__(self) -> None:
        self.root: Optional[tk.Tk] = None
        self.scale = 1.0
        self.family = "Segoe UI"
        self.photo = None
        self._queue: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()
        self._ready = threading.Event()
        self.thread = threading.Thread(target=self._run, name="ui", daemon=True)
        self.thread.start()
        self._ready.wait(10)

    def _run(self) -> None:
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_NAME)
        try:
            self.scale = self.root.winfo_fpixels("1i") / 96.0
        except tk.TclError:
            pass
        families = set(tkfont.families())
        for fam in ("SF Pro Text", "Segoe UI Variable Text", "Segoe UI"):
            if fam in families:
                self.family = fam
                break
        try:
            buf = io.BytesIO()
            speaker_icon("streaming", 64).save(buf, format="PNG")
            self.photo = tk.PhotoImage(data=base64.b64encode(buf.getvalue()))
            self.root.iconphoto(True, self.photo)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("icon photo failed", exc_info=True)
        self.root.after(30, self._pump)
        self._ready.set()
        self.root.mainloop()

    def _pump(self) -> None:
        # Re-arm first so a modal dialog's nested wait_window loop keeps pumping the queue.
        self.root.after(30, self._pump)
        for _ in range(50):
            try:
                fn = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("UI callback failed")

    def call_soon(self, fn: Callable, *args) -> None:
        self._queue.put(lambda: fn(*args))

    def call(self, fn: Callable, *args):
        """Run fn on the UI thread and return its result (inline if already there)."""
        if threading.current_thread() is self.thread:
            return fn(*args)
        fut: Future = Future()

        def runner():
            try:
                fut.set_result(fn(*args))
            except BaseException as ex:  # noqa: BLE001
                fut.set_exception(ex)

        self._queue.put(runner)
        return fut.result()

    def stop(self) -> None:
        if self.root is not None:
            self._queue.put(self.root.quit)

    # helpers
    def px(self, n: float) -> int:
        return int(round(n * self.scale))

    def font(self, size: int = 13, weight: str = "normal") -> tuple:
        return (self.family, -self.px(size), weight)


def style_window(win: tk.Misc, rounded: bool = True) -> None:
    """Dark title bar + rounded corners via DWM (Windows 11; silently ignored elsewhere)."""
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetAncestor(win.winfo_id(), 2)  # GA_ROOT
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)  # dark mode
        if rounded:
            dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)  # round
        dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(ctypes.c_int(0x3D3A3A)), 4)  # border
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- widgets


def _round_rect(canvas: tk.Canvas, x1, y1, x2, y2, r, **kw):
    pts = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
        x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, splinesteps=12, **kw)


class Toggle(tk.Canvas):
    """macOS-style pill switch."""

    def __init__(self, master, ui: UIThread, value: bool, command: Callable[[bool], None]) -> None:
        self.ui = ui
        self.w, self.h = ui.px(40), ui.px(24)
        super().__init__(master, width=self.w, height=self.h, bg=master["bg"], highlightthickness=0, bd=0, cursor="hand2")
        self.value = value
        self.command = command
        self.bind("<Button-1>", self._click)
        self._draw()

    def _draw(self) -> None:
        self.delete("all")
        w, h = self.w, self.h
        color = GREEN if self.value else GRAY
        _round_rect(self, 0, 0, w, h, h // 2, fill=color, outline=color)
        pad = self.ui.px(2)
        x = w - h + pad if self.value else pad
        self.create_oval(x, pad, x + h - 2 * pad, h - pad, fill="white", outline="white")

    def set(self, value: bool) -> None:
        self.value = value
        self._draw()

    def _click(self, _event) -> None:
        self.value = not self.value
        self._draw()
        self.command(self.value)


class Button(tk.Canvas):
    """Rounded flat button (primary = accent blue, secondary = card gray)."""

    def __init__(self, master, ui: UIThread, text: str, command: Callable[[], None], kind: str = "secondary", min_width: int = 0) -> None:
        self.ui = ui
        self.command = command
        self.kind = kind
        f = ui.font(13, "bold" if kind == "primary" else "normal")
        tw = tkfont.Font(font=f).measure(text)
        self.w = max(tw + ui.px(28), ui.px(min_width))
        self.h = ui.px(28)
        super().__init__(master, width=self.w, height=self.h, bg=master["bg"], highlightthickness=0, bd=0, cursor="hand2")
        self.text = text
        self.font_ = f
        self._hover = False
        self._draw()
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<Button-1>", lambda e: self.command())

    def _colors(self):
        if self.kind == "primary":
            return (ACCENT_HOVER if self._hover else ACCENT), "white"
        if self.kind == "danger":
            return (CARD_HOVER if self._hover else CARD), RED
        return (CARD_HOVER if self._hover else CARD), TEXT

    def _draw(self) -> None:
        self.delete("all")
        bg, fg = self._colors()
        _round_rect(self, 0, 0, self.w, self.h, self.ui.px(7), fill=bg, outline=bg)
        self.create_text(self.w // 2, self.h // 2, text=self.text, fill=fg, font=self.font_)

    def _set_hover(self, hover: bool) -> None:
        self._hover = hover
        self._draw()


class Slider(tk.Canvas):
    """Thin macOS slider with white knob."""

    def __init__(self, master, ui: UIThread, value: float, width: int, on_change: Callable[[float], None], on_release: Callable[[float], None]) -> None:
        self.ui = ui
        self.w, self.h = ui.px(width), ui.px(24)
        self.r = ui.px(9)
        super().__init__(master, width=self.w, height=self.h, bg=master["bg"], highlightthickness=0, bd=0, cursor="hand2")
        self.value = max(0.0, min(100.0, value))
        self.on_change = on_change
        self.on_release = on_release
        self.bind("<Button-1>", self._drag)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", lambda e: self.on_release(self.value))
        self._draw()

    def _x(self) -> float:
        return self.r + (self.w - 2 * self.r) * self.value / 100.0

    def _draw(self) -> None:
        self.delete("all")
        cy, t = self.h // 2, self.ui.px(4)
        x = self._x()
        _round_rect(self, self.r, cy - t // 2, self.w - self.r, cy + t // 2, t // 2, fill=GRAY, outline=GRAY)
        if x > self.r + t:
            _round_rect(self, self.r, cy - t // 2, x, cy + t // 2, t // 2, fill=ACCENT, outline=ACCENT)
        self.create_oval(x - self.r, cy - self.r, x + self.r, cy + self.r, fill="white", outline="#d0d0d5")

    def _drag(self, event) -> None:
        frac = (event.x - self.r) / max(1, self.w - 2 * self.r)
        self.value = max(0.0, min(100.0, frac * 100.0))
        self._draw()
        self.on_change(self.value)

    def set(self, value: float) -> None:
        self.value = max(0.0, min(100.0, value))
        self._draw()


class Knob(tk.Canvas):
    """Rotary volume knob: drag up/down or scroll to change, 270° arc shows the level."""

    START, SWEEP = 225.0, 270.0

    def __init__(self, master, ui: UIThread, value: float, size: int, on_change: Callable[[float], None], on_release: Callable[[float], None], show_value: bool = True) -> None:
        self.ui = ui
        self.s = ui.px(size)
        super().__init__(master, width=self.s, height=self.s, bg=master["bg"], highlightthickness=0, bd=0, cursor="sb_v_double_arrow")
        self.value = max(0.0, min(100.0, value))
        self.on_change = on_change
        self.on_release = on_release
        self.show_value = show_value
        self._y0 = 0
        self._v0 = self.value
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", lambda e: self.on_release(self.value))
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<Double-Button-1>", self._reset)
        self._draw()

    def _draw(self) -> None:
        self.delete("all")
        s = self.s
        ring = max(3, s // 11)
        pad = ring // 2 + 1
        box = (pad, pad, s - pad, s - pad)
        self.create_arc(box, start=self.START, extent=-self.SWEEP, style="arc", outline=GRAY, width=ring)
        if self.value > 0:
            self.create_arc(box, start=self.START, extent=-self.SWEEP * self.value / 100.0, style="arc", outline=ACCENT, width=ring)
        c = s / 2
        r_cap = c - ring - pad - 1
        self.create_oval(c - r_cap, c - r_cap, c + r_cap, c + r_cap, fill=CARD_HOVER, outline=BORDER)
        self.create_oval(c - r_cap + 1, c - r_cap + 1, c + r_cap - 1, c + r_cap - 1, fill=CARD, outline="")
        theta = math.radians(self.START - self.SWEEP * self.value / 100.0)
        x1, y1 = c + r_cap * 0.45 * math.cos(theta), c - r_cap * 0.45 * math.sin(theta)
        x2, y2 = c + r_cap * 0.85 * math.cos(theta), c - r_cap * 0.85 * math.sin(theta)
        self.create_line(x1, y1, x2, y2, fill=TEXT, width=max(2, ring // 2), capstyle="round")
        if self.show_value:
            self.create_text(c, s - pad - ring * 0.2, text=f"{int(round(self.value))}", fill=SUB, font=self.ui.font(9))

    def set(self, value: float) -> None:
        self.value = max(0.0, min(100.0, value))
        self._draw()

    def _press(self, event) -> None:
        self._y0, self._v0 = event.y, self.value

    def _drag(self, event) -> None:
        self.value = max(0.0, min(100.0, self._v0 + (self._y0 - event.y) / self.ui.px(120) * 100.0))
        self._draw()
        self.on_change(self.value)

    def _wheel(self, event) -> None:
        self.value = max(0.0, min(100.0, self.value + (2 if event.delta > 0 else -2)))
        self._draw()
        self.on_change(self.value)
        self.on_release(self.value)

    def _reset(self, _event) -> None:
        self.set(50)
        self.on_change(self.value)
        self.on_release(self.value)


def _label(master, ui: UIThread, text: str, size: int = 13, color: str = TEXT, weight: str = "normal", **kw) -> tk.Label:
    return tk.Label(master, text=text, font=ui.font(size, weight), fg=color, bg=master["bg"], anchor="w", **kw)


def _dot(master, ui: UIThread, color: str, size: int = 10) -> tk.Canvas:
    s = ui.px(size)
    c = tk.Canvas(master, width=s, height=s, bg=master["bg"], highlightthickness=0, bd=0)
    c.create_oval(1, 1, s - 1, s - 1, fill=color, outline=color)
    return c


def _separator(master, ui: UIThread) -> tk.Frame:
    return tk.Frame(master, bg=BORDER, height=1)


# --------------------------------------------------------------------------- dialogs


class _Dialog(tk.Toplevel):
    def __init__(self, ui: UIThread, title: str, message: str, *, entry: bool = False, secret: bool = False, buttons=(("OK", True), ("Cancel", None)), accent: str = ACCENT) -> None:
        super().__init__(ui.root, bg=BG)
        self.ui = ui
        self.result = None
        self.withdraw()
        self.title(title)
        self.resizable(False, False)
        self.attributes("-topmost", True)
        p = ui.px

        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True, padx=p(22), pady=(p(20), p(16)))

        icon = tk.Canvas(body, width=p(48), height=p(48), bg=BG, highlightthickness=0, bd=0)
        if ui.photo is not None:
            icon.create_image(p(24), p(24), image=ui.photo.subsample(max(1, int(64 / p(44)))))
        icon.grid(row=0, column=0, rowspan=3, sticky="n", padx=(0, p(16)))

        _label(body, ui, title, 15, weight="bold").grid(row=0, column=1, sticky="w")
        _label(body, ui, message, 13, color="#d8d8dc", justify="left", wraplength=p(330)).grid(row=1, column=1, sticky="w", pady=(p(6), 0))

        self.entry: Optional[tk.Entry] = None
        if entry:
            self.entry = tk.Entry(
                body, font=ui.font(13), bg=CARD, fg=TEXT, insertbackground=TEXT, relief="flat",
                highlightthickness=1, highlightbackground=BORDER, highlightcolor=accent, show="•" if secret else "",
            )
            self.entry.grid(row=2, column=1, sticky="ew", pady=(p(12), 0), ipady=p(5))
            body.columnconfigure(1, weight=1)

        row = tk.Frame(self, bg=BG)
        row.pack(fill="x", padx=p(22), pady=(0, p(18)))
        for idx, (text, value) in enumerate(reversed(buttons)):
            kind = "primary" if idx == len(buttons) - 1 else "secondary"
            Button(row, ui, text, (lambda v=value: self._finish(v)), kind=kind, min_width=84).pack(side="right", padx=(p(8), 0))

        self.bind("<Return>", lambda e: self._finish(buttons[0][1]))
        self.bind("<Escape>", lambda e: self._finish(None))
        self.protocol("WM_DELETE_WINDOW", lambda: self._finish(None))

        self.update_idletasks()
        w, h = self.winfo_reqwidth(), self.winfo_reqheight()
        x = (self.winfo_screenwidth() - w) // 2
        y = (self.winfo_screenheight() - h) // 2 - p(60)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.deiconify()
        style_window(self)
        self.lift()
        self.focus_force()
        if self.entry is not None:
            self.entry.focus_set()
        self.grab_set()
        self.wait_window()

    def _finish(self, value) -> None:
        if value is True and self.entry is not None:
            value = self.entry.get()
        self.result = value
        self.grab_release()
        self.destroy()


def ask_text(title: str, prompt: str, secret: bool = False) -> Optional[str]:
    ui = UIThread.get()
    return ui.call(lambda: _Dialog(ui, title, prompt, entry=True, secret=secret).result)


def show_info(title: str, message: str) -> None:
    ui = UIThread.get()
    ui.call(lambda: _Dialog(ui, title, message, buttons=(("OK", True),)).result)


def show_error(title: str, message: str) -> None:
    ui = UIThread.get()
    ui.call(lambda: _Dialog(ui, title, message, buttons=(("OK", True),), accent=RED).result)


def ask_yes_no(title: str, message: str) -> bool:
    ui = UIThread.get()
    return bool(ui.call(lambda: _Dialog(ui, title, message, buttons=(("Yes", True), ("No", None))).result))


# --------------------------------------------------------------------------- popover panel


class Panel:
    """Borderless dark popover shown on left-click of the tray icon."""

    WIDTH = 330

    def __init__(self, ui: UIThread, app) -> None:
        self.ui = ui
        self.app = app
        self.win: Optional[tk.Toplevel] = None
        self.body: Optional[tk.Frame] = None
        self.slider: Optional[Slider] = None
        self.vol_label: Optional[tk.Label] = None
        self._hidden_at = 0.0
        self._menu_open = False

    # public (thread-safe)
    def toggle(self) -> None:
        self.ui.call_soon(self._toggle)

    def refresh(self) -> None:
        self.ui.call_soon(self._refresh)

    # internals (UI thread)
    def _visible(self) -> bool:
        return bool(self.win is not None and self.win.winfo_viewable())

    def _toggle(self) -> None:
        if self._visible():
            self._hide()
        elif time.monotonic() - self._hidden_at > 0.4:  # click on tray just hid us
            self._show()

    def _ensure(self) -> None:
        if self.win is not None:
            return
        self.win = tk.Toplevel(self.ui.root, bg=BG)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.bind("<Escape>", lambda e: self._hide())
        self.win.bind("<FocusOut>", lambda e: self.win.after(150, self._check_focus))
        self.body = tk.Frame(self.win, bg=BG)
        self.body.pack(fill="both", expand=True, padx=self.ui.px(16), pady=self.ui.px(14))

    def _check_focus(self) -> None:
        if self.win is None or self._menu_open or not self._visible():
            return
        try:
            focused = self.win.focus_get()
        except (KeyError, tk.TclError):
            focused = None
        if focused is None or focused.winfo_toplevel() is not self.win:
            self._hide()

    def _hide(self) -> None:
        if self.win is not None and self._visible():
            self.win.withdraw()
            self._hidden_at = time.monotonic()

    def _show(self) -> None:
        self._ensure()
        self.app._scan_if_stale()
        self._build()
        self.win.update_idletasks()
        w, h = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        px_, py_ = self.ui.root.winfo_pointerxy()
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        x = min(max(px_ - w // 2, 8), sw - w - 8)
        y = py_ - h - self.ui.px(18)
        if y < 8:
            y = min(py_ + self.ui.px(18), sh - h - 8)
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.win.deiconify()
        style_window(self.win)
        self.win.lift()
        self.win.focus_force()

    def _refresh(self) -> None:
        if self._visible():
            self._build()
            self.win.update_idletasks()
            x, y = self.win.winfo_x(), self.win.winfo_y()
            self.win.geometry(f"{self.win.winfo_reqwidth()}x{self.win.winfo_reqheight()}+{x}+{y}")

    def _bg(self, fn, *args) -> None:
        self.app._run_bg(fn, *args)

    # layout
    def _build(self) -> None:
        for child in self.body.winfo_children():
            child.destroy()
        ui, p, app = self.ui, self.ui.px, self.app
        body = self.body
        overall = app.worker.overall_state
        width = p(self.WIDTH)

        # header
        head = tk.Frame(body, bg=BG, width=width)
        head.pack(fill="x")
        head.pack_propagate(False)
        head.configure(height=p(44))
        _dot(head, ui, STATE_COLORS[overall], 12).pack(side="left", padx=(0, p(10)), pady=p(2))
        titles = tk.Frame(head, bg=BG)
        titles.pack(side="left", fill="x", expand=True)
        _label(titles, ui, APP_NAME, 15, weight="bold").pack(anchor="w")
        _label(titles, ui, self._status_text(), 11, color=SUB).pack(anchor="w")
        Button(head, ui, "Quit", app.quit, kind="danger").pack(side="right", pady=p(6))

        _separator(body, ui).pack(fill="x", pady=(p(10), p(8)))

        # speakers
        sp_head = tk.Frame(body, bg=BG)
        sp_head.pack(fill="x", pady=(0, p(4)))
        _label(sp_head, ui, "MY HOMEPODS", 11, color=SUB, weight="bold").pack(side="left")
        speakers = app.config.speakers
        if len(speakers) > 1:
            Toggle(sp_head, ui, app.everywhere_on(), lambda v: self._bg(app._set_everywhere, v)).pack(side="right")
            _label(sp_head, ui, "Everywhere", 11, color=SUB).pack(side="right", padx=(0, p(8)))
        if not speakers:
            hint = "Looking for HomePods…" if app._busy else "No HomePods yet – pick one below."
            _label(body, ui, hint, 13, color=SUB).pack(anchor="w", pady=(p(4), p(8)))
        for identifier, info in sorted(speakers.items(), key=lambda kv: kv[1]["name"].lower()):
            self._speaker_row(body, identifier, info)

        nearby = [s for s in app.nearby if s.identifier not in speakers]
        if nearby:
            _label(body, ui, "NEARBY", 11, color=SUB, weight="bold").pack(anchor="w", pady=(p(8), p(4)))
            for sp in nearby:
                self._nearby_row(body, sp)
        elif speakers and not app._busy:
            _label(body, ui, "No other HomePods nearby.", 11, color=SUB).pack(anchor="w", pady=(p(6), 0))

        actions = tk.Frame(body, bg=BG)
        actions.pack(fill="x", pady=(p(6), 0))
        Button(actions, ui, "Scanning…" if app._busy else "Scan again", lambda: self._bg(app._scan), kind="primary").pack(side="left")

        _separator(body, ui).pack(fill="x", pady=(p(12), p(8)))

        # master volume
        volrow = tk.Frame(body, bg=BG)
        volrow.pack(fill="x")
        master = float(app.config.get("volume"))
        texts = tk.Frame(volrow, bg=BG)
        texts.pack(side="left", fill="x", expand=True)
        _label(texts, ui, "MASTER VOLUME", 11, color=SUB, weight="bold").pack(anchor="w")
        self.vol_label = _label(texts, ui, f"{int(master)}%", 22, weight="bold")
        self.vol_label.pack(anchor="w")
        _label(texts, ui, "Drag up/down · scroll · double-click = 50%", 10, color=SUB).pack(anchor="w")
        self.master_knob = Knob(
            volrow, ui, master, 72,
            on_change=lambda v: self.vol_label.configure(text=f"{int(round(v))}%"),
            on_release=lambda v: self._bg(app._set_volume, int(round(v))),
            show_value=False,
        )
        self.master_knob.pack(side="right")

        _separator(body, ui).pack(fill="x", pady=(p(10), p(8)))

        # options
        for text, value, setter in (
            ("Connect on launch", bool(app.config.get("autoconnect")), lambda v: app.config.set("autoconnect", v)),
            ("Start with Windows", app._autostart_enabled(), lambda v: self._bg(app._set_autostart, v)),
        ):
            row = tk.Frame(body, bg=BG)
            row.pack(fill="x", pady=p(3))
            _label(row, ui, text, 13).pack(side="left")
            Toggle(row, ui, value, setter).pack(side="right")

        # footer
        foot = tk.Frame(body, bg=BG)
        foot.pack(fill="x", pady=(p(10), 0))
        for text, cmd in (("Audio source ▾", self._audio_menu), ("Data folder", app._open_data_folder), ("Log", app._open_log)):
            lbl = _label(foot, ui, text, 11, color=ACCENT, cursor="hand2")
            lbl.pack(side="left", padx=(0, p(14)))
            lbl.bind("<Button-1>", lambda e, c=cmd: c())
        _label(foot, ui, f"v{__version__}", 11, color=SUB).pack(side="right")

    def _status_text(self) -> str:
        app = self.app
        overall = app.worker.overall_state
        if overall == "streaming":
            names = [app._speaker_name(i) for i in app.worker.active_sessions]
            return "Streaming to " + ", ".join(names)
        if overall == "connecting":
            return "Connecting…"
        if overall == "error":
            for i in app.config.active:
                s, d = app.worker.session_state(i)
                if s == "error":
                    return d
            return "Error"
        src = app.audio_device.display_name if app.audio_device else "no audio device"
        return f"Idle · {src}"

    def _card(self, parent) -> tk.Frame:
        p = self.ui.px
        outer = tk.Frame(parent, bg=CARD)
        outer.pack(fill="x", pady=p(3))
        inner = tk.Frame(outer, bg=CARD)
        inner.pack(fill="x", padx=p(12), pady=p(8))
        return inner

    def _speaker_row(self, parent, identifier: str, info: dict) -> None:
        ui, p, app = self.ui, self.ui.px, self.app
        state, detail = app.worker.session_state(identifier)
        row = self._card(parent)
        _dot(row, ui, STATE_COLORS.get(state, GRAY), 8).pack(side="left", padx=(0, p(10)))
        col = tk.Frame(row, bg=CARD)
        col.pack(side="left", fill="x", expand=True)
        _label(col, ui, info["name"], 13, weight="bold").pack(anchor="w")
        sub = detail if detail else info.get("model", "")
        if state == "streaming":
            sub = "Streaming · " + info.get("model", "")
        _label(col, ui, sub[:44], 11, color=SUB).pack(anchor="w")
        Toggle(row, ui, identifier in app.config.active, lambda v, i=identifier: self._bg(app._toggle_speaker, i)).pack(side="right")
        Knob(
            row, ui, float(info.get("volume", app.config.get("volume"))), 40,
            on_change=lambda v: None,
            on_release=lambda v, i=identifier: self._bg(app._set_volume, int(round(v)), i),
        ).pack(side="right", padx=(0, p(10)))
        more = _label(row, ui, "⋯", 15, color=SUB, cursor="hand2")
        more.pack(side="right", padx=(0, p(8)))
        more.bind("<Button-1>", lambda e, i=identifier, n=info["name"]: self._speaker_menu(e, i, n))

    def _nearby_row(self, parent, sp) -> None:
        ui, p, app = self.ui, self.ui.px, self.app
        row = self._card(parent)
        col = tk.Frame(row, bg=CARD)
        col.pack(side="left", fill="x", expand=True)
        _label(col, ui, sp.name, 13, weight="bold").pack(anchor="w")
        _label(col, ui, sp.model, 11, color=SUB).pack(anchor="w")
        Button(row, ui, "Connect", lambda s=sp: self._bg(app._connect_nearby, s), kind="primary").pack(side="right")

    def _popup(self, event, items) -> None:
        menu = tk.Menu(self.win, tearoff=0, bg=CARD, fg=TEXT, activebackground=ACCENT, activeforeground="white", relief="flat", bd=0, font=self.ui.font(12))
        for text, cmd in items:
            if text is None:
                menu.add_separator()
            else:
                menu.add_command(label=text, command=cmd)
        self._menu_open = True
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
            self.win.after(250, self._menu_closed)

    def _menu_closed(self) -> None:
        self._menu_open = False
        if self._visible():
            self.win.focus_force()

    def _speaker_menu(self, event, identifier: str, name: str) -> None:
        app = self.app
        self._popup(event, [
            ("Re-pair…", lambda: self._bg(app._repair, identifier)),
            (None, None),
            (f"Forget {name}", lambda: self._bg(app._forget, identifier)),
        ])

    def _audio_menu(self) -> None:
        app = self.app
        app._refresh_audio_devices()
        items = []
        for dev in app.audio_devices:
            mark = "●  " if app.audio_device and app.audio_device.index == dev.index else "    "
            items.append((mark + dev.display_name + (" (default)" if dev.is_default else ""), lambda d=dev: app._select_audio(d)))
        x = self.win.winfo_pointerx()
        y = self.win.winfo_pointery()
        self._popup(type("E", (), {"x_root": x, "y_root": y})(), items)
