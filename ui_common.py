"""Shared look and small helpers for the GUI. Adapted from Stream Timestamper (MIT License)."""
from __future__ import annotations

import os
import subprocess
import sys
import tkinter

import customtkinter as ctk

APP_NAME = "Taleshine"

# (light, dark) pairs
SIDEBAR_BG = ("#e8ecf2", "#14161b")
CONTENT_BG = ("#f4f6f9", "#1a1d23")
CARD_BG = ("#ffffff", "#22262e")
CARD_BORDER = ("#dce1e9", "#2d323c")
TEXT = ("#1f2328", "#e6e8eb")
MUTED = ("#5b6472", "#8c95a3")
ACCENT = ("#2f6fe0", "#3b82f6")
ACCENT_HOVER = ("#2558b8", "#2f6fd6")
NAV_HOVER = ("#dbe1ea", "#20242c")
NAV_SELECTED = ("#d3e2fb", "#23314a")
NAV_SELECTED_TEXT = ("#1d4fb0", "#8fb8ff")
SECONDARY = ("#e3e7ee", "#2c313b")
SECONDARY_HOVER = ("#d4dae3", "#363c48")
DANGER = ("#c93c37", "#b8403a")
DANGER_HOVER = ("#a8302c", "#99342f")
OK = ("#1a7f37", "#3fb950")
WARN = ("#9a6700", "#d29922")
ERROR = ("#cf222e", "#f85149")
BANNER_WARN = ("#fff4dc", "#3a2f15")
BANNER_ERROR = ("#ffebe9", "#3d1f1f")

STATE_COLORS = {"ok": OK, "warn": WARN, "error": ERROR, "info": MUTED}

_fonts: dict = {}


def font(size: int = 14, weight: str = "normal", family: str | None = None) -> ctk.CTkFont:
    key = (size, weight, family)
    if key not in _fonts:
        _fonts[key] = ctk.CTkFont(family=family, size=size, weight=weight) if family else ctk.CTkFont(
            size=size, weight=weight)
    return _fonts[key]


def mono(size: int = 13) -> ctk.CTkFont:
    return font(size, family="Consolas" if sys.platform.startswith("win") else "DejaVu Sans Mono")


def is_dark() -> bool:
    return ctk.get_appearance_mode().lower() == "dark"


def pick(pair) -> str:
    """Single color for plain-tk things (text tags) that can't take a (light, dark) pair."""
    return pair[1] if is_dark() else pair[0]


def button(parent, text, command, kind="primary", **kw) -> ctk.CTkButton:
    colors = {
        "primary": dict(fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color="#ffffff"),
        "secondary": dict(fg_color=SECONDARY, hover_color=SECONDARY_HOVER, text_color=TEXT),
        "danger": dict(fg_color=DANGER, hover_color=DANGER_HOVER, text_color="#ffffff"),
        "ghost": dict(fg_color="transparent", hover_color=NAV_HOVER, text_color=TEXT),
    }[kind]
    colors.update(kw)
    colors.setdefault("height", 36)
    colors.setdefault("corner_radius", 8)
    colors.setdefault("font", font(14, "bold" if kind == "primary" else "normal"))
    return ctk.CTkButton(parent, text=text, command=command, **colors)


def label(parent, text, size=14, weight="normal", color=None, wrap=0, **kw) -> ctk.CTkLabel:
    return ctk.CTkLabel(parent, text=text, font=font(size, weight), text_color=color or TEXT, anchor="w",
                        justify="left", wraplength=wrap, **kw)


def hint(parent, text, wrap=560) -> ctk.CTkLabel:
    return label(parent, text, size=12, color=MUTED, wrap=wrap)


class _Tip:
    """A small text box that shows while the mouse is on a widget, or after clicking it."""

    def __init__(self, widget, text):
        self.widget, self.text, self.window = widget, text, None
        for event in ("<Enter>", "<Button-1>"):
            widget.bind(event, self.show, add="+")
        for event in ("<Leave>", "<Destroy>", "<MouseWheel>"):
            widget.bind(event, self.hide, add="+")

    def show(self, _event=None):
        if self.window:
            return
        w = self.widget
        self.window = top = tkinter.Toplevel(w)
        top.withdraw()
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        scale = window_scale(w.winfo_toplevel())
        box = tkinter.Frame(top, bg=pick(CARD_BG), highlightthickness=1, highlightbackground=pick(MUTED))
        box.pack()
        tkinter.Label(box, text=self.text, bg=pick(CARD_BG), fg=pick(TEXT), justify="left",
                      wraplength=round(330 * scale), font=("Segoe UI", -round(13 * scale)),
                      padx=round(12 * scale), pady=round(9 * scale)).pack()
        top.update_idletasks()
        left, above, right, below = work_area(w.winfo_toplevel())
        x = max(left, min(w.winfo_rootx(), right - top.winfo_reqwidth() - 8))
        y = w.winfo_rooty() + w.winfo_height() + 6
        if y + top.winfo_reqheight() > below:
            y = w.winfo_rooty() - top.winfo_reqheight() - 6
        top.geometry("+%d+%d" % (x, max(above, y)))
        top.deiconify()

    def hide(self, _event=None):
        if self.window:
            self.window.destroy()
            self.window = None


def info(parent, text) -> ctk.CTkLabel:
    """A small "?" that explains something when pointed at."""
    mark = ctk.CTkLabel(parent, text="?", width=20, height=20, corner_radius=10, font=font(12, "bold"),
                        fg_color=SECONDARY, text_color=MUTED, cursor="question_arrow")
    mark.tip = _Tip(mark, text)
    return mark


def card(parent, title: str | None = None, subtitle: str | None = None, wrap: int = 760):
    """Rounded panel. Returns (outer, inner); put widgets in `inner` using grid (column 1 stretches)."""
    outer = ctk.CTkFrame(parent, fg_color=CARD_BG, corner_radius=14, border_width=1, border_color=CARD_BORDER)
    outer.grid_columnconfigure(0, weight=1)
    r = 0
    if title:
        label(outer, title, 16, "bold").grid(row=r, column=0, sticky="ew", padx=20, pady=(16, 0))
        r += 1
    if subtitle:
        hint(outer, subtitle, wrap=wrap).grid(row=r, column=0, sticky="ew", padx=20, pady=(2, 0))
        r += 1
    inner = ctk.CTkFrame(outer, fg_color="transparent")
    inner.grid(row=r, column=0, sticky="nsew", padx=20, pady=(12, 18))
    outer.grid_rowconfigure(r, weight=1)
    inner.grid_columnconfigure(1, weight=1)
    return outer, inner


WHEEL_STEP = 90  # logical px the page moves per mouse-wheel notch
GLIDE_MS = 16  # time between glide frames (about 60 a second)
GLIDE_SHARE = 0.4  # share of the remaining distance covered each frame
SMOOTH_SCROLL = True
SHIFT_MASK = 0x0001  # the Shift bit of a Tk event's state


class _NoRedraw:
    """Windows only: while a scrolling page moves, stop Windows painting it, then repaint it all at once.

    Every box and button on a page is its own little window. When the page moves, Windows normally repaints each
    one separately as it goes, so for a moment pieces show in their old and new places at once (the smeared,
    doubled boxes). With painting paused, everything moves first and the page is drawn once at the new place.
    Anything that goes wrong here just means the old behaviour."""

    _api = None

    def __init__(self, widget):
        self.hwnd = 0
        if not sys.platform.startswith("win"):
            return
        try:
            if _NoRedraw._api is None:
                import ctypes
                _NoRedraw._api = ctypes.windll.user32
            self.hwnd = int(widget.winfo_id())
        except Exception:  # noqa: BLE001
            self.hwnd = 0

    def __enter__(self):
        if self.hwnd:
            try:
                self._api.SendMessageW(self.hwnd, 0x000B, 0, 0)  # WM_SETREDRAW off
            except Exception:  # noqa: BLE001
                self.hwnd = 0
        return self

    def __exit__(self, *exc):
        if self.hwnd:
            try:
                self._api.SendMessageW(self.hwnd, 0x000B, 1, 0)  # WM_SETREDRAW on
                # RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN | RDW_UPDATENOW | RDW_FRAME
                self._api.RedrawWindow(self.hwnd, None, None, 0x0001 | 0x0004 | 0x0080 | 0x0100 | 0x0400)
            except Exception:  # noqa: BLE001
                pass
        return False


class ScrollFrame(ctk.CTkScrollableFrame):
    """CTkScrollableFrame with better mouse-wheel scrolling.

    CustomTkinter's own handler moves about 20 px per wheel notch on Windows, redrawing in many tiny jumps, and
    ignores the wheel completely while the pointer is over any text box. This one moves WHEEL_STEP per notch with
    a short glide, and only lets a text box keep the wheel when it actually has more text to scroll.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._glide_target: float | None = None
        self._glide_job = None
        try:
            self._parent_canvas.configure(yscrollincrement=1)
        except Exception:  # noqa: BLE001
            pass

    # CustomTkinter binds this name to the mouse wheel for the whole app (bind_all), so overriding it is enough.
    def _mouse_wheel_all(self, event):
        try:
            self._on_wheel(event)
        except Exception:  # noqa: BLE001  (a scroll problem must never break the app)
            pass

    def _wheel_is_mine(self, widget) -> bool:
        w = widget
        while w is not None and not isinstance(w, str):
            if w is self or w is getattr(self, "_parent_canvas", None):
                return True
            if isinstance(w, (ctk.CTkScrollbar, ctk.CTkSlider)):
                return False
            if isinstance(w, ctk.CTkTextbox):
                first, last = w.yview()
                if first > 0.0 or last < 1.0:
                    return False  # the text box has its own text to scroll
            elif isinstance(w, ctk.CTkScrollableFrame):
                return False  # another scrolling area inside this one
            w = getattr(w, "master", None)
        return False

    def _on_wheel(self, event):
        # Shift+wheel is sideways scrolling. Read Shift from the event itself: CustomTkinter's own flag misses a
        # Shift let go while another window had focus (Win+Shift+S, Alt+Shift), and the wheel then stopped working.
        if int(getattr(event, "state", 0) or 0) & SHIFT_MASK or not self._wheel_is_mine(event.widget):
            return
        canvas = self._parent_canvas
        if tuple(canvas.yview()) == (0.0, 1.0):
            return
        if sys.platform.startswith("win"):
            notches = -event.delta / 120
        elif sys.platform == "darwin":
            notches = -event.delta / 3
        else:
            notches = -1 if getattr(event, "num", 5) == 4 else 1
        self.scroll_by(notches * WHEEL_STEP * window_scale(self))

    def _content_height(self) -> float:
        box = self._parent_canvas.bbox("all")
        return float(box[3] - box[1]) if box else 0.0

    def scroll_by(self, pixels: float) -> None:
        canvas = self._parent_canvas
        total = self._content_height()
        room = total - canvas.winfo_height()
        if total <= 0 or room <= 0:
            return
        start = self._glide_target if self._glide_target is not None else canvas.canvasy(0)
        self._glide_target = max(0.0, min(room, start + pixels))
        if not SMOOTH_SCROLL:
            target, self._glide_target = self._glide_target, None
            self._move_to(target / total)
            return
        if self._glide_job is None:
            self._glide()

    def _move_to(self, fraction: float) -> None:
        canvas = self._parent_canvas
        with _NoRedraw(canvas):
            canvas.yview_moveto(fraction)
            canvas.update_idletasks()  # move everything before anything is painted
        canvas.update_idletasks()  # then draw it all at the new place

    def _glide(self):
        self._glide_job = None
        canvas = self._parent_canvas
        target, total = self._glide_target, self._content_height()
        if target is None or total <= 0:
            self._glide_target = None
            return
        cur = canvas.canvasy(0)
        left = target - cur
        if abs(left) <= 1.5:
            self._move_to(target / total)
            self._glide_target = None
            return
        step = left * GLIDE_SHARE
        if abs(step) < 1:
            step = 1 if left > 0 else -1
        self._move_to((cur + step) / total)
        self._glide_job = self.after(GLIDE_MS, self._glide)


def work_area(win) -> tuple[int, int, int, int]:
    """(left, top, width, height) in screen pixels of the usable desktop (without the taskbar)."""
    if sys.platform.startswith("win"):
        try:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
                w, h = rect.right - rect.left, rect.bottom - rect.top
                if w > 0 and h > 0:
                    return rect.left, rect.top, w, h
        except Exception:  # noqa: BLE001
            pass
    try:
        return 0, 0, int(win.winfo_screenwidth()), int(win.winfo_screenheight()) - 48
    except Exception:  # noqa: BLE001
        return 0, 0, 1280, 720


def window_scale(win) -> float:
    try:
        return float(win._get_window_scaling())
    except Exception:  # noqa: BLE001
        return 1.0


def fit_window(win, width: int, height: int, min_width: int, min_height: int) -> None:
    """Size a window (logical px, like CTk's geometry) so it fits the usable screen, centered, and let it shrink
    to at least min_width x min_height (or the screen, if smaller). Matters on small laptops at 125-150%."""
    scale = window_scale(win)
    x0, y0, sw, sh = work_area(win)
    title_bar = int(32 * scale)
    w = int(min(width, sw * 0.94 / scale))
    h = int(min(height, (sh * 0.94 - title_bar) / scale))
    win.minsize(min(min_width, w), min(min_height, h))
    x = x0 + max(0, int((sw - w * scale) / 2))
    y = y0 + max(0, int((sh - h * scale - title_bar) / 2))
    win.geometry(f"{w}x{h}+{x}+{y}")


def open_path(p: str) -> None:
    if sys.platform.startswith("win"):
        os.startfile(p)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", p])
    else:
        subprocess.Popen(["xdg-open", p])


def show_in_folder(p: str) -> None:
    if sys.platform.startswith("win") and '"' not in p:  # explorer needs this exact quoting; a path can't hold "
        subprocess.Popen(f'explorer /select,"{os.path.normpath(p)}"')
    elif sys.platform.startswith("win"):
        open_path(os.path.dirname(p))
    else:
        open_path(os.path.dirname(p))


def resource_path(rel: str) -> str:
    """Path to a bundled file, both from source and inside the PyInstaller build."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


ICON_ICO = resource_path(os.path.join("assets", "icon.ico"))
ICON_PNG = resource_path(os.path.join("assets", "icon.png"))


def set_app_id() -> None:
    """Group the window under our own taskbar icon on Windows (instead of Python's)."""
    if sys.platform.startswith("win"):
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Taleshine.App")
        except Exception:  # noqa: BLE001
            pass


def apply_window_icon(win) -> None:
    """Title-bar/taskbar icon. CustomTkinter sets its own icon ~200 ms after a window opens unless we set one."""
    if not os.path.exists(ICON_ICO):
        return

    def _set():
        try:
            if sys.platform.startswith("win"):
                win.iconbitmap(ICON_ICO)
            elif os.path.exists(ICON_PNG):
                from PIL import Image, ImageTk

                img = ImageTk.PhotoImage(Image.open(ICON_PNG).resize((64, 64)))
                win._icon_ref = img  # keep a reference
                win.iconphoto(True, img)
        except Exception:  # noqa: BLE001
            pass

    _set()
    win.after(300, _set)  # CTkToplevel resets its icon at ~200 ms


def icon_image(size: int):
    """CTkImage of the app icon, or None if Pillow/the file is missing."""
    try:
        from PIL import Image

        img = Image.open(ICON_PNG)
        return ctk.CTkImage(light_image=img, dark_image=img, size=(size, size))
    except Exception:  # noqa: BLE001
        return None


def notify(win, title: str, text: str) -> None:
    """A small Windows notification. Does nothing if it can't be shown."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        from ctypes import wintypes

        class DATA(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                        ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT),
                        ("hIcon", wintypes.HANDLE), ("szTip", wintypes.WCHAR * 128),
                        ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                        ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT),
                        ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
                        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wintypes.HANDLE)]

        user32 = ctypes.WinDLL("user32")
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                      ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.DestroyIcon.argtypes = [wintypes.HANDLE]
        send = ctypes.WinDLL("shell32").Shell_NotifyIconW
        send.argtypes = [wintypes.DWORD, ctypes.POINTER(DATA)]
        icon = user32.LoadImageW(None, ICON_ICO, 1, 32, 32, 0x10)   # an icon, loaded from a file
        d = DATA(cbSize=ctypes.sizeof(DATA), hWnd=win.winfo_id(), uID=1, uFlags=0x2 | 0x4 | 0x10,
                 hIcon=icon, szTip=APP_NAME, szInfo=text[:255], szInfoTitle=title[:63],
                 dwInfoFlags=0x4 | 0x20)                             # our own icon, large
        d.hBalloonIcon = icon
        send(0, ctypes.byref(d))

        def remove():
            send(2, ctypes.byref(d))
            user32.DestroyIcon(icon)
        win.after(10000, remove)
    except Exception:  # noqa: BLE001
        pass
