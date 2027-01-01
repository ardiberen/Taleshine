"""Taleshine window. All audio work is in core.py and runs on a worker thread."""
from __future__ import annotations

import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import wave
from dataclasses import asdict, replace
from tkinter import filedialog, messagebox

import customtkinter as ctk
from PIL import Image

import chapters as finder
import core
import settings as store
import ui_common as ui
import updater
from version import APP_VERSION, GITHUB_REPO

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:
    TkinterDnD = None

NAV = [("run", "▶", "Run"), ("audio", "♪", "Audio"), ("preview", "◉", "Preview"),
       ("chapters", "❡", "Chapters"), ("details", "✎", "Details"),
       ("results", "☰", "Results"), ("settings", "⚙", "Settings")]
PAGE_TEXT = {
    "run": ("Run", "Add your books and press Start. The originals are never changed."),
    "audio": ("Audio", "What happens to the sound. Each switch works on its own."),
    "preview": ("Preview", "Hear 30 seconds before and after, without processing the whole book."),
    "chapters": ("Chapters", "Add chapters to a book that has none, or change the ones it has."),
    "details": ("Details", "The title, author and cover that your player shows."),
    "results": ("Results", "Finished books, newest first."),
    "settings": ("Settings", "Where files go, speed and tools."),
}
LEVELER = {"light": "Light", "medium": "Medium", "strong": "Strong"}
VOLUME = {"off": "Off", "fixed": "Fixed", "auto": "Auto"}
BITRATES = {0: "Match the original", 64: "64k", 96: "96k", 128: "128k"}
BESIDE = "Beside the original"
FOLDER = "In one folder"
PREVIEW_SECONDS = 30
RESULTS_SHOWN = 40
CHAPTER_ROWS = 250
CLIP_SECONDS = 8
DETAIL_ROWS = (("title", "Title"), ("artist", "Author"), ("narrator", "Narrator"), ("series", "Series"),
               ("part", "Number in series"), ("year", "Year"))
COVER_SIZE = 190
ASK_CHAPTERS_FROM = 30 * 60    # seconds; shorter books are not asked about when they have no chapters
STATUS_COLORS = {"PASS": ui.OK, "SKIPPED": ui.MUTED, "FAIL": ui.ERROR, "CANCELLED": ui.WARN}


def clock(seconds):
    s = int(max(0, seconds))
    return "%d:%02d:%02d" % (s // 3600, s // 60 % 60, s % 60)


def lufs(value):
    return "n/a" if value is None else "%.1f" % value


def about(seconds):
    """A rough time in words."""
    minutes = seconds / 60
    if minutes < 1:
        return "less than a minute"
    if minutes < 60:
        return "%d min" % round(minutes)
    return "%d h %02d min" % divmod(round(minutes), 60)


def verdict(value, target):
    """How a book's loudness compares with the target."""
    if value < target - 3:
        return "quiet"
    return "loud" if value > target + 3 else "good level"


def keep_awake(on):
    """Stop Windows going to sleep in the middle of a long book."""
    if sys.platform.startswith("win"):
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if on else 0x80000000)


class Book:
    """One row of the queue."""

    def __init__(self, path):
        self.path = path
        self.status = "Waiting"    # Waiting, Working, PASS, FAIL, CANCELLED
        self.length = 0.0
        self.loudness = None
        self.files = 1
        self.checked = False       # length and loudness were looked up
        self.chapters = None       # how many the original has; None if unknown
        self.no_chapters = False   # the user chose to clean it without any
        self.label = self.bar = self.remove = self.detail = None


class App(*((ctk.CTk, TkinterDnD.DnDWrapper) if TkinterDnD else (ctk.CTk,))):
    def __init__(self):
        self.s = store.load()
        ctk.set_appearance_mode(self.s["appearance"].lower())
        ctk.set_default_color_theme("blue")
        theme = ctk.ThemeManager.theme
        theme["CTkOptionMenu"].update(fg_color=ui.SECONDARY, button_color=ui.SECONDARY_HOVER,
                                      button_hover_color=ui.ACCENT, text_color=ui.TEXT)
        theme["CTkSegmentedButton"].update(
            fg_color=ui.SECONDARY, unselected_color=ui.SECONDARY,
            unselected_hover_color=ui.SECONDARY_HOVER, selected_color=("#a9c8f9", "#2f5aa8"),
            selected_hover_color=("#a9c8f9", "#2f5aa8"), text_color=ui.TEXT)
        ui.set_app_id()
        super().__init__()
        self.title(ui.APP_NAME + " Audiobook Cleaner")
        ui.apply_window_icon(self)
        ui.fit_window(self, 1100, 780, 860, 560)
        self.configure(fg_color=ui.CONTENT_BG)

        self.q = queue.Queue()     # functions for the window thread to run
        self.books = []
        self.history = store.load_history()
        self.tools = None
        self.ffmpeg_version = ""
        self.runner = None         # set while a run or preview is going
        self.scan_runner = core.Runner()   # the quick loudness check of newly added books
        self.scanning = None
        self.log_file = None
        self.sound = ""            # which preview sound is playing
        self.sound_began = 0.0
        self.sound_from = 0.0
        self.worker = None
        self.closing = False
        self.pages, self.nav_buttons = {}, {}
        self.current_page = ""
        self.preview_dir = tempfile.mkdtemp(prefix="abclean_preview_")
        self.preview_book = ""
        self.preview_length = 0.0
        self.gain_cache = {}
        self.chosen = store.load_chapters()      # book path -> chapter list made on the Chapters page
        self.ch_book, self.ch_rows, self.ch_length = "", [], 0.0
        self.details = store.load_details()      # book path -> changes made on the Details page
        self.dt_book, self.dt_base, self.dt_cover, self.dt_picture = "", None, "", None
        self.ch_todo = []          # books whose chapters are being checked before a run
        self.start_waiting = False # Start was pressed while books were still being looked up

        self._init_vars()
        self._build()
        self._setup_drop()
        self.show_page("run")
        self.refresh_tools()
        self._refresh_queue()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(60, self._poll)

    # ------------------------------------------------------------ settings <-> widgets
    def _init_vars(self):
        o = self.s["options"]
        self.v = {}
        for key in ("highpass_on", "lowmid_on", "denoise_on", "hum_on", "buzz_on", "leveler_on", "allow_above_source", "multicore",
                    "repair_only"):
            self.v[key] = ctk.BooleanVar(self, bool(o[key]))
        for key in ("highpass_hz", "lowmid_db", "denoise_nr", "buzz_strength", "volume_db", "target_lufs"):
            self.v[key] = ctk.DoubleVar(self, float(o[key]))
        self.v["volume_mode"] = ctk.StringVar(self, VOLUME[o["volume_mode"]])
        self.v["bitrate_kbps"] = ctk.StringVar(self, BITRATES.get(o["bitrate_kbps"], BITRATES[0]))
        self.v["leveler"] = ctk.StringVar(self, LEVELER[o["leveler"]])
        self.v["hum_hz"] = ctk.StringVar(self, "50 Hz" if o["hum_hz"] == 50 else "60 Hz")
        self.v_skip = ctk.BooleanVar(self, self.s["skip_done"])
        self.v_notify = ctk.BooleanVar(self, self.s["notify"])
        self.v_updates = ctk.BooleanVar(self, self.s["check_updates"])
        self.v_match = ctk.BooleanVar(self, self.s["match_volume"])
        self.v["jobs"] = ctk.IntVar(self, int(o["jobs"]))
        self.v_where = ctk.StringVar(self, FOLDER if o["output_dir"] else BESIDE)
        self.v_out = ctk.StringVar(self, o["output_dir"])
        self.v_temp = ctk.StringVar(self, o["temp_dir"])
        self.v_preset = ctk.StringVar(self, "")
        self.v_spot = ctk.DoubleVar(self, 0.25)
        self.v_preview = ctk.StringVar(self, "")
        self.v_ch_book = ctk.StringVar(self, "")
        self.v_dt_book = ctk.StringVar(self)
        self.v_dt = {key: ctk.StringVar(self) for key, _ in DETAIL_ROWS}
        self.readouts = []         # functions that refresh the number beside each slider
        for var in self.v.values():
            var.trace_add("write", lambda *_: self._options_changed())

    def options(self):
        v = self.v
        mode = next(k for k, t in VOLUME.items() if t == v["volume_mode"].get())
        rate = next(k for k, t in BITRATES.items() if t == v["bitrate_kbps"].get())
        return core.Options(
            highpass_on=v["highpass_on"].get(), highpass_hz=round(v["highpass_hz"].get()),
            lowmid_on=v["lowmid_on"].get(), lowmid_db=round(v["lowmid_db"].get(), 1),
            denoise_on=v["denoise_on"].get(), denoise_nr=round(v["denoise_nr"].get()),
            hum_on=v["hum_on"].get(), buzz_on=v["buzz_on"].get(),
            buzz_strength=round(v["buzz_strength"].get()), hum_hz=int(v["hum_hz"].get().split()[0]),
            leveler_on=v["leveler_on"].get(), leveler=v["leveler"].get().lower(),
            volume_mode=mode, volume_db=round(v["volume_db"].get(), 1),
            target_lufs=round(v["target_lufs"].get(), 1), bitrate_kbps=rate,
            allow_above_source=v["allow_above_source"].get(), multicore=v["multicore"].get(),
            jobs=int(v["jobs"].get()), repair_only=v["repair_only"].get(),
            output_dir=self.v_out.get().strip() if self.v_where.get() == FOLDER else "",
            temp_dir=self.v_temp.get().strip())

    def _options_changed(self):
        if not self.pages:
            return
        for refresh in self.readouts:
            refresh()
        current = store.preset_from(self.options())
        # The 60 or 50 Hz choice depends on the country, so a built-in preset fits either.
        names = [n for n, p in self._all_presets().items() if store.same_sound(
            dict(p, hum_hz=current["hum_hz"]) if n in store.BUILTIN_PRESETS else p, current)]
        if self.v_preset.get() not in names:
            self.v_preset.set(names[0] if names else "Custom")
        self._mark_preset()
        self._refresh_summary()
        self._refresh_enabled()

    def persist(self):
        self.s["options"] = asdict(self.options())
        self.s.update(skip_done=self.v_skip.get(), notify=self.v_notify.get(),
                      match_volume=self.v_match.get(), check_updates=self.v_updates.get())
        try:
            store.save(self.s)
        except OSError as e:
            self.log("Could not save settings: %s" % e, "warn")

    def summary(self):
        o = self.options()
        if o.repair_only:
            return "Repair only: no re-encode, puts chapters, cover and tags back on CLEANED_ files."
        clean = [n for on, n in ((o.highpass_on, "rumble"), (o.lowmid_on, "boominess"),
                                 (o.denoise_on, "hiss"), (o.hum_on, "hum"),
                                 (o.buzz_on, "buzz")) if on]
        parts = ["Reduce " + ", ".join(clean) if clean else "No cleaning"]
        if o.leveler_on:
            parts.append("even out")
        parts.append({"off": "volume unchanged", "fixed": "volume %+.1f dB" % o.volume_db,
                      "auto": "volume to %.1f LUFS" % o.target_lufs}[o.volume_mode])
        parts.append("same bitrate" if not o.bitrate_kbps else "%dk" % o.bitrate_kbps)
        parts.append("multi-core" if o.multicore else "single-core")
        return self.v_preset.get() + ":  " + "  •  ".join(parts)

    # ------------------------------------------------------------ layout
    def _build(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self._build_sidebar()
        self.banner = ctk.CTkFrame(self, corner_radius=12, fg_color=ui.BANNER_WARN)
        self.banner.grid_columnconfigure(0, weight=1)
        self.banner_lbl = ui.label(self.banner, "", 14, wrap=520)
        self.banner_lbl.grid(row=0, column=0, sticky="w", padx=16, pady=12)
        self.banner_btn = ui.button(self.banner, "", lambda: None, width=130)
        self.banner_btn.grid(row=0, column=1, padx=(8, 4))
        ui.button(self.banner, "✕", self.banner.grid_remove, kind="ghost", width=36).grid(
            row=0, column=2, padx=(0, 8))
        for key, build in (("run", self._build_run), ("audio", self._build_audio),
                           ("preview", self._build_preview), ("chapters", self._build_chapters),
                           ("details", self._build_details),
                           ("results", self._build_results),
                           ("settings", self._build_settings)):
            title, sub = PAGE_TEXT[key]
            page = ctk.CTkFrame(self, fg_color=ui.CONTENT_BG, corner_radius=0)
            page.grid_columnconfigure(0, weight=1)
            page.grid_rowconfigure(1, weight=1)
            head = ctk.CTkFrame(page, fg_color="transparent")
            head.grid(row=0, column=0, sticky="ew", padx=32, pady=(24, 0))
            ui.label(head, title, 26, "bold").pack(anchor="w")
            ui.label(head, sub, 14, color=ui.MUTED).pack(anchor="w", pady=(2, 0))
            build(page)
            self.pages[key] = page
        self._options_changed()

    def _build_sidebar(self):
        sb = ctk.CTkFrame(self, width=220, corner_radius=0, fg_color=ui.SIDEBAR_BG)
        sb.grid(row=0, column=0, rowspan=2, sticky="nsw")
        sb.grid_propagate(False)
        sb.grid_columnconfigure(0, weight=1)
        brand = ctk.CTkFrame(sb, fg_color="transparent")
        brand.grid(row=0, column=0, sticky="ew", padx=18, pady=(24, 26))
        image = ui.icon_image(44)
        if image:
            ctk.CTkLabel(brand, text="", image=image, width=44, height=44).pack(side="left")
        name = ctk.CTkFrame(brand, fg_color="transparent")
        name.pack(side="left", padx=12)
        ui.label(name, ui.APP_NAME, 18, "bold").pack(anchor="w")
        ui.label(name, "Audiobook Cleaner", 12, color=ui.MUTED).pack(anchor="w")
        for i, (key, icon, text) in enumerate(NAV):
            b = ctk.CTkButton(sb, text="  %s    %s" % (icon, text), anchor="w", height=46,
                              corner_radius=10, fg_color="transparent", hover_color=ui.NAV_HOVER,
                              text_color=ui.TEXT, font=ui.font(15),
                              command=lambda k=key: self.show_page(k))
            b.grid(row=i + 1, column=0, sticky="ew", padx=12, pady=3)
            self.nav_buttons[key] = b
        sb.grid_rowconfigure(len(NAV) + 1, weight=1)
        self.side_tools = ctk.CTkButton(sb, text="", anchor="w", height=30, fg_color="transparent",
                                        hover_color=ui.NAV_HOVER, font=ui.font(13),
                                        command=lambda: self.show_page("settings"))
        ui.label(sb, "Version " + APP_VERSION, 11, color=ui.MUTED).grid(
            row=len(NAV) + 3, column=0, sticky="ew", padx=20, pady=(6, 16))

    def show_page(self, key):
        for k, page in self.pages.items():
            if k != key:
                page.grid_remove()
        self.pages[key].grid(row=1, column=1, sticky="nsew")
        for k, b in self.nav_buttons.items():
            sel = k == key
            b.configure(fg_color=ui.NAV_SELECTED if sel else "transparent",
                        text_color=ui.NAV_SELECTED_TEXT if sel else ui.TEXT,
                        font=ui.font(15, "bold" if sel else "normal"))
        if self.current_page and self.current_page != key:
            self.persist()
        self.current_page = key
        if key == "results":
            self._refresh_results()
        if key == "preview":
            self._refresh_preview_books()
        if key == "chapters":
            self._refresh_chapter_books()
        if key == "details":
            self._refresh_detail_books()

    def show_banner(self, text, button, command, error=False):
        self.banner.configure(fg_color=ui.BANNER_ERROR if error else ui.BANNER_WARN)
        self.banner_lbl.configure(text=text)
        self.banner_btn.configure(text=button, command=command)
        self.banner.grid(row=0, column=1, sticky="ew", padx=32, pady=(18, 0))

    # ------------------------------------------------------------ FFmpeg download and updates
    def get_ffmpeg(self):
        """Download, test and switch to the newest FFmpeg. Uses the Run page's progress and Cancel."""
        if self.busy():
            return
        self.runner = runner = core.Runner()
        self.banner.grid_remove()
        self.show_page("run")
        self._refresh_enabled()

        def progress(fraction, text):
            now = time.monotonic()
            if now - progress.last > 0.1:
                progress.last = now
                self.q.put(lambda: (self.progress.set(fraction), self.status_lbl.configure(
                    text="%s  •  %d%%" % (text, fraction * 100), text_color=ui.MUTED)))
        progress.last = 0.0

        def work():
            error = cancelled = None
            try:
                updater.install_ffmpeg(updater.latest_ffmpeg(), runner, progress)
            except core.Cancelled:
                cancelled = True
            except Exception as e:  # noqa: BLE001
                cancelled, error = runner.cancelled, str(e)

            def show():
                self.runner = None
                self.progress.set(0)
                if error or cancelled:
                    self.status_lbl.configure(text="Cancelled." if cancelled else "FFmpeg was not changed.",
                                              text_color=ui.WARN)
                    if error and not cancelled:
                        self.log("Problem: " + error)
                    if not self.closing:
                        self.show_banner("The download was cancelled." if cancelled else error, "Try again",
                                         self.get_ffmpeg, error=not cancelled)
                else:
                    self.s["tools_dir"] = ""
                    self.status_lbl.configure(text="FFmpeg is ready.", text_color=ui.OK)
                    self.log("FFmpeg was downloaded, tested and is ready.", "ok")
                self.refresh_tools()
            self.q.put(show)
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def check_updates(self, asked=False):
        """Look for a new FFmpeg or app version. Only ever offers; never installs by itself."""
        now = time.time()
        if not asked and (not self.v_updates.get()
                          or 0 <= now - self.s["last_check"] < updater.CHECK_EVERY):
            return
        self.s["last_check"] = int(now)
        have = updater.installed_version(self.ffmpeg_version)
        if asked:
            self.update_lbl.configure(text="Checking…", text_color=ui.MUTED)

        def work():
            app, ffmpeg, error = "", "", ""
            try:
                if GITHUB_REPO:
                    app = updater.latest_app(GITHUB_REPO)
                ffmpeg = updater.latest_ffmpeg().version
            except core.CleanerError as e:
                error = str(e)
            self.q.put(lambda: self._updates_found(app, ffmpeg, have, error))
        threading.Thread(target=work, daemon=True).start()

    def _updates_found(self, app, ffmpeg, have, error):
        self.update_lbl.configure(text=error or "FFmpeg %s and app %s are up to date." % (have, APP_VERSION),
                                  text_color=ui.ERROR if error else ui.OK)
        if updater.is_newer(app, APP_VERSION):
            text = "Taleshine %s is out (you have %s)." % (app, APP_VERSION)
            self.show_banner(text, "Get it", lambda: os.startfile(
                "https://github.com/%s/releases/latest" % GITHUB_REPO))
        elif updater.is_newer(ffmpeg, have):
            text = "FFmpeg %s is out (you have %s). It is tested before it replaces yours." % (ffmpeg, have)
            self.show_banner(text, "Update", self.get_ffmpeg)
        else:
            return
        self.update_lbl.configure(text=text, text_color=ui.WARN)

    # ------------------------------------------------------------ Run page
    def _build_run(self, page):
        body = ctk.CTkFrame(page, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=32, pady=(16, 18))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=3)
        body.grid_rowconfigure(3, weight=2)

        outer, inner = ui.card(body)
        outer.grid(row=0, column=0, sticky="nsew")
        inner.grid_columnconfigure(0, weight=1)
        inner.grid_columnconfigure(1, weight=0)
        inner.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(inner, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.queue_title = ui.label(bar, "Books", 16, "bold")
        self.queue_title.pack(side="left")
        ui.info(bar, "Each book shows its length and loudness. LUFS is a measure of loudness: closer to 0 is louder.\n\n"
                     "PASS: the cleaned copy was checked from start to end and is good.\n"
                     "SKIPPED: it already had a good cleaned copy.\n"
                     "FAIL: something was wrong, so nothing was kept. Activity below says why.").pack(
            side="left", padx=8)
        self.btn_clear = ui.button(bar, "Clear", self.clear_books, kind="ghost", width=60, height=32)
        self.btn_clear.pack(side="right", padx=(6, 0))
        self.btn_folder = ui.button(bar, "Add folder…", self.add_folder, kind="secondary", height=32)
        self.btn_folder.pack(side="right", padx=(6, 0))
        self.btn_files = ui.button(bar, "Add files…", self.add_files, kind="secondary", height=32)
        self.btn_files.pack(side="right")
        self.queue_box = ui.ScrollFrame(inner, fg_color="transparent", height=120)
        self.queue_box.grid(row=1, column=0, sticky="nsew")
        self.queue_box.grid_columnconfigure(0, weight=1)
        self.empty_lbl = ui.label(self.queue_box, "Drop audiobooks or folders here (.m4b, .m4a, .mp3)", 16,
                                  color=ui.MUTED)

        ctl = ctk.CTkFrame(body, fg_color="transparent")
        ctl.grid(row=1, column=0, sticky="ew", pady=(14, 10))
        ctl.grid_columnconfigure(2, weight=1)
        self.btn_start = ui.button(ctl, "▶  Start", self.start, width=150, height=44,
                                   font=ui.font(16, "bold"))
        self.btn_start.grid(row=0, column=0)
        self.btn_cancel = ui.button(ctl, "■  Cancel", self.cancel, kind="danger", width=110,
                                    height=44, state="disabled")
        self.btn_cancel.grid(row=0, column=1, padx=10)
        self.summary_lbl = ui.label(ctl, "", 13, color=ui.MUTED, wrap=400)
        self.summary_lbl.grid(row=0, column=2, sticky="ew", padx=(6, 10))
        ui.button(ctl, "Change", lambda: self.show_page("audio"), kind="secondary", width=80,
                  height=36).grid(row=0, column=3)

        skip = ctk.CTkFrame(ctl, fg_color="transparent")
        skip.grid(row=1, column=0, columnspan=4, sticky="w", pady=(10, 0))
        ctk.CTkCheckBox(skip, text="Skip books that already have a cleaned copy", variable=self.v_skip,
                        font=ui.font(13), checkbox_width=20, checkbox_height=20).pack(side="left")
        ui.info(skip, "Untick this to clean a book again, for example after changing the Audio settings. The new copy "
                      "replaces the old one once it has passed its check.").pack(side="left", padx=8)

        prog = ctk.CTkFrame(body, fg_color="transparent")
        prog.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        prog.grid_columnconfigure(0, weight=1)
        self.progress = ctk.CTkProgressBar(prog, height=10, corner_radius=5,
                                           progress_color=ui.ACCENT)
        self.progress.set(0)
        self.progress.grid(row=0, column=0, sticky="ew")
        self.status_lbl = ui.label(prog, "Ready.", 13, color=ui.MUTED)
        self.status_lbl.grid(row=1, column=0, sticky="ew", pady=(4, 0))

        lo, li = ui.card(body, "Activity")
        lo.grid(row=3, column=0, sticky="nsew")
        ui.button(lo, "Open log folder", self.open_logs, kind="ghost", height=28,
                  font=ui.font(13)).grid(row=0, column=0, sticky="e", padx=16, pady=(12, 0))
        li.grid_columnconfigure(0, weight=1)
        li.grid_rowconfigure(0, weight=1)
        self.log_box = ctk.CTkTextbox(li, height=60, state="disabled", font=ui.mono(12),
                                      fg_color="transparent", wrap="word")
        self.log_box.grid(row=0, column=0, columnspan=2, sticky="nsew")
        self._color_log()

    def _color_log(self):
        for tag, pair in (("warn", ui.WARN), ("error", ui.ERROR), ("ok", ui.OK)):
            self.log_box.tag_config(tag, foreground=ui.pick(pair))

    def open_logs(self):
        folder = os.path.join(store.app_dir(), "logs")
        os.makedirs(folder, exist_ok=True)
        ui.open_path(folder)

    def log(self, text, level=""):
        if self.log_file:
            try:
                self.log_file.write(time.strftime("%H:%M:%S  ") + text + "\n")
                self.log_file.flush()
            except OSError:
                self.log_file = None
        if not level:
            level = ("ok" if text.startswith("PASS") else "error" if text.startswith(("FAIL", "Problem"))
                     else "warn" if text.startswith(("Warning", "CANCELLED")) else "")
        self.log_box.configure(state="normal")
        if int(self.log_box.index("end-1c").split(".")[0]) > 2000:
            self.log_box.delete("1.0", "500.0")
        self.log_box.insert("end", text + "\n", level or None)
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _setup_drop(self):
        if not TkinterDnD:
            return
        try:
            self.TkdndVersion = TkinterDnD._require(self)
            self.drop_target_register(DND_FILES)
            self.dnd_bind("<<Drop>>", self._on_drop)
        except Exception:  # noqa: BLE001  (the Add buttons still work)
            self.empty_lbl.configure(text="Add audiobooks or a folder to begin")

    def _on_drop(self, event):
        self.show_page("run")
        self.add_paths(self.tk.splitlist(event.data))

    def add_files(self):
        self._add_picked(filedialog.askopenfilenames(
            parent=self, title="Add books", initialdir=self.s["last_folder"] or None,
            filetypes=[("Audiobooks", "*.m4b *.m4a *.mp3"), ("All files", "*.*")]))

    def add_folder(self):
        folder = filedialog.askdirectory(parent=self, title="Add every book in a folder",
                                         initialdir=self.s["last_folder"] or None)
        self._add_picked([folder] if folder else [])

    def _add_picked(self, paths):
        if paths:
            first = os.path.abspath(paths[0])
            self.s["last_folder"] = first if os.path.isdir(first) else os.path.dirname(first)
            self.add_paths(paths)

    def _expand(self, paths):
        """The books in these files and folders. Asks when a folder could hold one book or several."""
        separate = []
        for folder in core.collect_books(paths):
            if not os.path.isdir(folder) or not core.maybe_several(folder):
                continue
            names = [os.path.basename(p) for p in core.folder_parts(folder)]
            shown = "\n".join(names[:6]) + ("\nand %d more" % (len(names) - 6) if len(names) > 6 else "")
            answer = messagebox.askyesnocancel(
                ui.APP_NAME, "Are these %d files parts of one book?\n\n%s\n\nYes = join them into one book.\n"
                "No = each file is its own book." % (len(names), shown), parent=self)
            if answer is None:
                return []
            if not answer:
                separate.append(folder)
        return core.collect_books(paths, separate)

    def add_paths(self, paths, found=None):
        """found: the books in paths, if _expand() was already called."""
        if self.busy():
            self.log("Wait for the current job to finish before adding books.", "warn")
            return
        if found is None:
            found = self._expand(paths)
            if not found and core.collect_books(paths):
                return          # the question was cancelled
        have = {os.path.normcase(b.path) for b in self.books}
        if not found:
            self.log("No original audiobooks found there.", "warn")
        for path in found:
            if os.path.normcase(path) in have:
                continue
            try:
                core.check_input(path)
            except core.CleanerError as e:
                self.log(str(e), "warn")
                continue
            self.books.append(Book(path))
        self._refresh_queue()
        self._scan_books()

    def _scan_books(self):
        """Look up runtime and loudness of new books in the background (about a second each)."""
        todo = [b for b in self.books if not b.checked]
        if not todo and self.start_waiting:
            self.start_waiting = False
            self.start()
        if self.scanning or not self.tools or not todo:
            return
        book, tools, runner = todo[0], self.tools, self.scan_runner

        def work():
            length, loudness = 0.0, None
            try:
                info = core.open_book(book.path, tools, runner)
                length, book.files, book.chapters = info.duration, len(info.parts), len(info.chapters)
                loudness = core.measure_loudness(info.parts, length, tools, runner)
            except (core.CleanerError, core.Cancelled):
                pass        # the run itself reports what is wrong with a book

            def show():
                self.scanning = None
                book.checked, book.length, book.loudness = True, length, loudness
                if book in self.books:
                    self._show_detail(book)
                if not self.closing:
                    self._scan_books()
            self.q.put(show)
        self.scanning = threading.Thread(target=work, daemon=True)
        self.scanning.start()

    def _show_detail(self, book):
        parts = [clock(book.length)] if book.length else []
        if book.files > 1:
            parts.append("%d files" % book.files)
        if book.loudness is not None:
            parts.append("%.1f LUFS, %s" % (book.loudness, verdict(
                book.loudness, round(self.v["target_lufs"].get(), 1))))
        if self._chosen(book.path):
            parts.append("%d chapters chosen" % len(self._chosen(book.path)))
        elif self._lacks_chapters(book):
            parts.append("no chapters")
        book.detail.configure(text="   •   ".join(parts + [os.path.dirname(book.path)]))

    def clear_books(self):
        if not self.busy():
            self.books = []
            self.start_waiting = False
            self._refresh_queue()
            self.progress.set(0)
            self.status_lbl.configure(text="Ready.", text_color=ui.MUTED)

    def _remove_book(self, book):
        if not self.busy() and book in self.books:
            self.books.remove(book)
            self._refresh_queue()

    def _refresh_queue(self):
        for w in self.queue_box.winfo_children():
            if w is not self.empty_lbl:
                w.destroy()
        if self.books:
            self.empty_lbl.grid_remove()
        else:
            self.empty_lbl.grid(row=0, column=0, pady=40)
        for i, book in enumerate(self.books):
            row = ctk.CTkFrame(self.queue_box, fg_color=ui.CONTENT_BG, corner_radius=8)
            row.grid(row=i, column=0, sticky="ew", pady=(0, 6), padx=(0, 6))
            row.grid_columnconfigure(0, weight=1)
            ui.label(row, os.path.basename(book.path), 14).grid(row=0, column=0, sticky="ew",
                                                                padx=12, pady=(6, 0))
            book.detail = ui.label(row, "", 12, color=ui.MUTED)
            book.detail.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 6))
            self._show_detail(book)
            book.bar = ctk.CTkProgressBar(row, width=120, height=6, progress_color=ui.ACCENT)
            book.bar.set(0)
            book.label = ui.label(row, "", 13, "bold", width=90)
            book.label.grid(row=0, column=2, rowspan=2, padx=8)
            book.remove = ui.button(row, "✕", lambda b=book: self._remove_book(b), kind="ghost",
                                    width=32, height=28)
            book.remove.grid(row=0, column=3, rowspan=2, padx=(0, 6))
            self._show_book(book)
        n = len(self.books)
        self.queue_title.configure(text="Books" if not n else "%d book%s" % (n, "" if n == 1 else "s"))
        self._refresh_enabled()

    def _show_book(self, book):
        book.label.configure(text=book.status, text_color=STATUS_COLORS.get(
            book.status, ui.ACCENT if book.status == "Working" else ui.MUTED))
        if book.status == "Working":
            book.bar.grid(row=0, column=1, rowspan=2, padx=8)
        else:
            book.bar.grid_remove()

    def _refresh_summary(self):
        self.summary_lbl.configure(text=self.summary())

    def busy(self):
        return self.runner is not None

    def _refresh_enabled(self):
        busy = self.busy()
        idle = "disabled" if busy else "normal"
        for b in (self.btn_files, self.btn_folder, self.btn_clear):
            b.configure(state=idle)
        for book in self.books:
            if book.remove:
                book.remove.configure(state=idle)
        ready = not busy and self.tools and self.books
        self.btn_start.configure(state="normal" if ready else "disabled",
                                 fg_color=ui.ACCENT if ready else ui.SECONDARY)
        self.btn_cancel.configure(state="normal" if busy else "disabled",
                                  fg_color=ui.DANGER if busy else ui.SECONDARY)
        self.btn_preview.configure(state="normal" if not busy and self.tools and self.preview_length
                                   else "disabled")
        ready = not busy and self.tools and self.ch_length
        for b in (self.btn_find, self.btn_paste, self.btn_add_row):
            b.configure(state="normal" if ready else "disabled")
        self.btn_use.configure(state="normal" if ready and self.ch_rows else "disabled",
                               text="Use these chapters" if self.ch_book not in self.ch_todo
                               else "Use these, next book" if len(self.ch_todo) > 1 else "Use these and start")
        self.btn_own.configure(state="normal" if ready and self._chosen(self.ch_book) else "disabled")
        ready = not busy and self.tools and self.dt_base is not None
        for w in (self.btn_dt_save, self.btn_dt_cover, *self.dt_entries):
            w.configure(state="normal" if ready else "disabled")
        self.btn_ch_stop.configure(state="normal" if busy else "disabled")
        mode = self.v["volume_mode"].get()
        for frame, name in ((self.fixed_row, "Fixed"), (self.auto_row, "Auto")):
            if mode == name:
                frame.grid()
            else:
                frame.grid_remove()

    # ------------------------------------------------------------ running
    def start(self):
        if self.busy() or not self.tools or not self.books:
            return
        o = self.options()
        if o.output_dir == "" and self.v_where.get() == FOLDER:
            messagebox.showwarning(ui.APP_NAME, "Pick an output folder in Settings first.", parent=self)
            self.show_page("settings")
            return
        todo = [b for b in self.books if b.status != "PASS"] or list(self.books)
        clashes = core.output_clashes([b.path for b in todo], o)
        if clashes:
            messagebox.showwarning(
                ui.APP_NAME, "These books have the same file name as another book in the list, so one "
                "would replace the other in the output folder:\n\n" + "\n".join(clashes[:5])
                + "\n\nRun them separately, or set the output to '%s'." % BESIDE, parent=self)
            return
        if not all(b.checked for b in todo):
            self.start_waiting = True        # _scan_books presses Start again
            self.status_lbl.configure(text="Looking at the books first…", text_color=ui.MUTED)
            self._scan_books()
            return
        self.ch_todo = []
        lacking = [b for b in todo if self._lacks_chapters(b) and not b.no_chapters and not self._chosen(b.path)]
        if lacking and not o.repair_only:
            names = "\n".join(os.path.basename(b.path) for b in lacking[:5])
            if len(lacking) > 5:
                names += "\nand %d more" % (len(lacking) - 5)
            answer = messagebox.askyesnocancel(
                ui.APP_NAME, "No chapters in:\n\n%s\n\nFind them now? You can check the list before cleaning "
                "starts.\n\nNo = clean without chapters." % names, parent=self)
            if answer is None:
                self.status_lbl.configure(text="Ready.", text_color=ui.MUTED)
                return
            if answer:
                self.ch_todo = [b.path for b in lacking]
                self._next_chapter_book()
                return
            for b in lacking:
                b.no_chapters = True
        self.persist()
        for b in todo:
            b.status = "Waiting"
            b.bar.set(0)
            self._show_book(b)
        self.progress.set(0)
        self.runner = core.Runner()
        self._refresh_enabled()
        try:
            self.log_file = open(store.new_log(), "w", encoding="utf-8")
            self.log_file.write("Taleshine %s\n%s\n%s\n" % (APP_VERSION, self.ffmpeg_version, o))
        except OSError:
            self.log_file = None
        self.worker = threading.Thread(target=self._run_books,
                                       args=(todo, o, self.tools, self.runner, self.v_skip.get(),
                                             {b.path: self._chosen(b.path) for b in todo},
                                             {b.path: self._detail_changes(b.path) for b in todo}),
                                       daemon=True)
        self.worker.start()

    @staticmethod
    def _lacks_chapters(book):
        return book.chapters is not None and book.chapters < 2 and book.length >= ASK_CHAPTERS_FROM

    def _next_chapter_book(self):
        """Before a run: check the chapters of the next book that has none, or start if all are done."""
        queued = [b.path for b in self.books]
        self.ch_todo = [p for p in self.ch_todo if p in queued and not self._chosen(p)]
        if not self.ch_todo:
            self.show_page("run")
            self.start()
            return
        path = self.ch_todo[0]
        if path == self.ch_book and self.ch_rows:      # a list is already there, maybe edited
            self._say_chapters("Check the list, then press the blue button below.")
            self._refresh_enabled()
        else:
            self._pick_chapter_book(path, find=True)
        self.show_page("chapters")

    def _run_books(self, todo, options, tools, runner, skip, chosen, details):
        """Worker thread. Only touches the window through self.q."""
        keep_awake(True)
        cancelled = False
        try:
            for i, book in enumerate(todo):
                if runner.cancelled:
                    cancelled = True
                    break
                self.q.put(lambda b=book, n=i: self._book_started(b, n, len(todo)))
                o, rows = options, chosen[book.path]
                if skip and not options.repair_only:
                    done = core.already_done(book.path, options, tools, runner, rows)
                    if done == "chapters":     # already cleaned: only its chapters are out of date
                        o = replace(options, repair_only=True)
                    elif done:
                        self.q.put(lambda b=book, n=i: self._book_skipped(b, n, len(todo)))
                        continue
                last, began = [0.0], time.monotonic()

                def progress(fraction, text, b=book, n=i, last=last, began=began):
                    now = time.monotonic()
                    if now - last[0] > 0.1 or fraction >= 1:
                        last[0] = now
                        left = core.time_left(now - began, fraction, b.length,
                                              [x.length for x in todo[n + 1:]])
                        self.q.put(lambda: self._book_progress(b, n, len(todo), fraction, text, left))
                result = core.process_book(book.path, o, tools, runner,
                                           lambda t: self.q.put(lambda: self.log(t)), progress, rows,
                                           details[book.path])
                self.q.put(lambda b=book, r=result: self._book_done(b, r))
                if result.status == "CANCELLED":
                    cancelled = True
                    break
        except core.Cancelled:
            cancelled = True
        except Exception as e:  # noqa: BLE001
            self.q.put(lambda e=e: self.log("Problem: %s: %s" % (type(e).__name__, e), "error"))
        finally:
            keep_awake(False)
            self.q.put(lambda: self._run_done(todo, cancelled))

    def _book_started(self, book, n, total):
        book.status = "Working"
        self._show_book(book)
        self.log("[%d/%d] %s" % (n + 1, total, book.path))

    def _book_skipped(self, book, n, total):
        book.status = "SKIPPED"
        self._show_book(book)
        self.progress.set((n + 1) / total)
        self.log("SKIPPED: %s already has a good cleaned copy." % os.path.basename(book.path))

    def _book_progress(self, book, n, total, fraction, text, left=None):
        book.bar.set(fraction)
        self.progress.set((n + fraction) / total)
        status = "Book %d of %d  •  %s  •  %d%%" % (n + 1, total, text, fraction * 100)
        if left:
            status += "  •  about %s left" % about(left[0])
            if n + 1 < total:
                status += ", %s for all books" % about(left[1])
        self.status_lbl.configure(text=status, text_color=ui.MUTED)

    def _book_done(self, book, result):
        book.status = result.status
        self._show_book(book)
        if result.status != "CANCELLED":
            self._remember(result)

    def _remember(self, result):
        self.history.insert(0, dict(asdict(result), when=time.strftime("%Y-%m-%d %H:%M")))
        try:
            store.save_history(self.history)
        except OSError as e:
            self.log("Could not save the results list: %s" % e, "warn")

    def _run_done(self, todo, cancelled):
        self.runner = None
        good = sum(b.status == "PASS" for b in todo)
        bad = sum(b.status == "FAIL" for b in todo)
        if cancelled:
            text, color = "Cancelled. %d finished, nothing half-done was kept." % good, ui.WARN
            for b in todo:
                if b.status in ("Waiting", "Working"):
                    b.status = "CANCELLED"
                    self._show_book(b)
        else:
            self.progress.set(1)
            skipped = sum(b.status == "SKIPPED" for b in todo)
            text = "Done: %d passed, %d failed." % (good, bad)
            if skipped:
                text += " %d skipped (untick the box above to redo)." % skipped
            color = ui.ERROR if bad else ui.OK
        self.status_lbl.configure(text=text, text_color=color)
        self.log(text)
        if self.log_file:
            self.log_file.close()
            self.log_file = None
        if self.v_notify.get() and not cancelled and self.focus_displayof() is None:
            ui.notify(self, "Audiobooks finished", text)
        self._refresh_enabled()
        if self.current_page == "results":
            self._refresh_results()

    def cancel(self):
        if self.runner:
            self.btn_cancel.configure(state="disabled")
            self.status_lbl.configure(text="Cancelling…", text_color=ui.WARN)
            threading.Thread(target=self.runner.cancel, daemon=True).start()

    # ------------------------------------------------------------ Audio page
    def _scroll(self, page):
        sc = ui.ScrollFrame(page, fg_color="transparent")
        sc.grid(row=1, column=0, sticky="nsew", padx=18, pady=(12, 16))
        sc.grid_columnconfigure(0, weight=1)
        return sc

    def _card(self, parent, row, title, subtitle=None):
        outer, inner = ui.card(parent, title, subtitle)
        outer.grid(row=row, column=0, sticky="ew", padx=14, pady=(0, 14))
        return inner

    def _switch(self, parent, key, text):
        return ctk.CTkSwitch(parent, text=text, variable=self.v[key], font=ui.font(14),
                             progress_color=ui.ACCENT)

    def _slider(self, parent, key, low, high, step, show):
        frame = ctk.CTkFrame(parent, fg_color="transparent")
        ctk.CTkSlider(frame, from_=low, to=high, number_of_steps=round((high - low) / step),
                      variable=self.v[key], width=240, progress_color=ui.ACCENT,
                      button_color=ui.ACCENT, button_hover_color=ui.ACCENT_HOVER).pack(side="left")
        value = ui.label(frame, "", 14, width=110)
        value.pack(side="left", padx=(12, 0))
        self.readouts.append(lambda: value.configure(text=show(self.v[key].get())))
        return frame

    def _build_audio(self, page):
        sc = self._scroll(page)

        i = self._card(sc, 0, "Presets", "Pick what sounds most like your book. Not sure? Use Recommended, then "
                       "compare before and after on the Preview page.")
        self.preset_box = ctk.CTkFrame(i, fg_color="transparent")
        self.preset_box.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.preset_box.grid_columnconfigure((0, 1), weight=1, uniform="tiles")
        self.preset_tiles = {}
        row = ctk.CTkFrame(i, fg_color="transparent")
        row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        ui.button(row, "Save as…", self.save_preset, kind="secondary", width=90, height=34).pack(side="left")
        ui.button(row, "Delete", self.delete_preset, kind="ghost", width=70, height=34).pack(side="left", padx=8)
        self.preset_lbl = ui.label(row, "", 13, color=ui.MUTED)
        self.preset_lbl.pack(side="left", padx=(6, 0))
        self._show_presets()

        i = self._card(sc, 1, "Clean")
        for r, (key, text, slider, tip) in enumerate((
                ("highpass_on", "Remove rumble",
                 ("highpass_hz", 50, 150, 5, lambda x: "below %d Hz" % x),
                 "Cuts deep sounds such as traffic, air conditioning and bumps. Too high makes the voice thin."),
                ("lowmid_on", "Reduce boominess",
                 ("lowmid_db", -8, 0, 0.5, lambda x: "%.1f dB" % x),
                 "Makes a muddy or chesty voice clearer. Further left cuts more."),
                ("denoise_on", "Reduce hiss",
                 ("denoise_nr", 3, 30, 1, lambda x: "%d dB" % x),
                 "Softens steady background noise, like a fan. Lower is gentler on the voice; above 12 adds very little."))):
            self._switch(i, key, text).grid(row=r * 2, column=0, sticky="w", pady=(6, 0), padx=(0, 24))
            self._slider(i, *slider).grid(row=r * 2, column=1, sticky="w", pady=(6, 0))
            ui.hint(i, tip).grid(row=r * 2 + 1, column=1, sticky="w", padx=6, pady=(0, 6))
        self._switch(i, "hum_on", "Remove electrical hum").grid(row=6, column=0, sticky="w",
                                                                pady=(6, 0), padx=(0, 24))
        ctk.CTkSegmentedButton(i, values=["60 Hz", "50 Hz"], variable=self.v["hum_hz"], height=30,
                               font=ui.font(13)).grid(row=6, column=1, sticky="w", padx=6, pady=(6, 0))
        ui.hint(i, "Only for a steady low hum. 60 Hz in the Americas, 50 Hz in most other places.").grid(
            row=7, column=1, sticky="w", padx=6, pady=(0, 6))
        self._switch(i, "buzz_on", "Remove electrical buzz").grid(row=8, column=0, sticky="w",
                                                                  pady=(6, 0), padx=(0, 24))
        self._slider(i, "buzz_strength", 1, 10, 1, lambda x: "%d of 10" % round(x)).grid(
            row=8, column=1, sticky="w", pady=(6, 0))
        ui.hint(i, "For a thin, springy buzz that comes and goes with the voice. Higher removes more but can "
                   "sound robotic. Uses the 60 or 50 Hz choice above; hiss at about 6 dB suits it.").grid(
            row=9, column=1, sticky="w", padx=6, pady=(0, 6))

        i = self._card(sc, 2, "Volume", "A limiter stops loud parts from distorting.")
        ctk.CTkSegmentedButton(i, values=list(VOLUME.values()), variable=self.v["volume_mode"],
                               height=34, width=240, font=ui.font(14)).grid(
            row=0, column=0, sticky="w", padx=(0, 24))
        self.fixed_row = self._slider(i, "volume_db", -10, 20, 0.5, lambda x: "%+.1f dB" % x)
        self.fixed_row.grid(row=0, column=1, sticky="w")
        self.auto_row = self._slider(i, "target_lufs", -24, -12, 0.5, lambda x: "%.1f LUFS" % x)
        self.auto_row.grid(row=0, column=1, sticky="w")
        ui.hint(i, "Off keeps the book's volume. Fixed adds the same amount to any book. Auto makes every book equally "
                   "loud. LUFS is a measure of loudness: closer to 0 is louder, and -16.5 suits most listening.").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self._switch(i, "leveler_on", "Even out loud and quiet").grid(row=2, column=0, sticky="w",
                                                                      padx=(0, 24), pady=(16, 0))
        ctk.CTkSegmentedButton(i, values=list(LEVELER.values()), variable=self.v["leveler"], height=30,
                               font=ui.font(13)).grid(row=2, column=1, sticky="w", padx=6, pady=(16, 0))
        ui.hint(i, "Raises whispers and lowers shouts. Stronger does more, but can also bring up background noise.").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))

        i = self._card(sc, 3, "File size and speed")
        ui.label(i, "Bitrate").grid(row=0, column=0, sticky="w", padx=(0, 24))
        ctk.CTkOptionMenu(i, values=list(BITRATES.values()), variable=self.v["bitrate_kbps"],
                          width=200, height=34).grid(row=0, column=1, sticky="w")
        self._switch(i, "allow_above_source", "Allow higher than the original").grid(
            row=1, column=1, sticky="w", pady=(10, 0))
        ui.hint(i, "Bitrate decides the file size. Matching the original is best: higher only makes a bigger "
                   "file, not better sound. Very low bitrate books use 64k.").grid(row=2, column=1, sticky="w")
        self._switch(i, "multicore", "Multi-core (faster)").grid(row=3, column=1, sticky="w",
                                                               pady=(12, 0))
        ui.hint(i, "Splits the book at chapter starts and works on the parts at the same time.").grid(
            row=4, column=1, sticky="w")

        i = self._card(sc, 4, "Repair only")
        self._switch(i, "repair_only", "Only fix chapters, cover and tags").grid(row=0, column=0,
                                                                              sticky="w")
        ui.hint(i, "For a CLEANED_ file that lost them. Add the original book; the sound is not "
                   "touched. Turns itself off when the app closes.").grid(row=1, column=0, sticky="w",
                                                                        pady=(4, 0))

    def _all_presets(self):
        return {**store.BUILTIN_PRESETS, **self.s["presets"]}

    def _show_presets(self):
        """One clickable tile for each preset."""
        for w in self.preset_box.winfo_children():
            w.destroy()
        self.preset_tiles = {}
        for n, name in enumerate(self._all_presets()):
            tile = ctk.CTkFrame(self.preset_box, fg_color=ui.CONTENT_BG, corner_radius=10, border_width=2,
                                border_color=ui.CARD_BORDER, cursor="hand2")
            tile.grid(row=n // 2, column=n % 2, sticky="nsew", padx=(0, 8) if n % 2 == 0 else 0, pady=(0, 8))
            tile.grid_columnconfigure(0, weight=1)
            title = ui.label(tile, name, 14, "bold")
            title.grid(row=0, column=0, sticky="ew", padx=14, pady=(9, 0))
            tip = ui.hint(tile, store.PRESET_TIPS.get(name, "Your own preset."), wrap=285)
            tip.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 9))
            for w in (tile, title, tip):
                w.bind("<Button-1>", lambda _e, name=name: self.apply_preset(name))
            self.preset_tiles[name] = tile
        self._mark_preset()

    def _mark_preset(self):
        now = self.v_preset.get()
        for name, tile in self.preset_tiles.items():
            tile.configure(border_color=ui.ACCENT if name == now else ui.CARD_BORDER,
                           fg_color=ui.NAV_SELECTED if name == now else ui.CONTENT_BG)
        self.preset_lbl.configure(text="Custom: you changed something below. Save it to use it again."
                                  if now == "Custom" else "")

    def apply_preset(self, name):
        builtin = name in store.BUILTIN_PRESETS
        for key, value in self._all_presets().get(name, {}).items():
            if key == "hum_hz" and builtin:
                continue                 # depends on the country, not on the book
            if key == "volume_mode":
                value = VOLUME[value]
            elif key == "bitrate_kbps":
                value = BITRATES.get(value, BITRATES[0])
            elif key == "leveler":
                value = LEVELER[value]
            elif key == "hum_hz":
                value = "50 Hz" if value == 50 else "60 Hz"
            self.v[key].set(value)
        if name in self._all_presets():  # two presets can be the same, so show the one that was picked
            self.v_preset.set(name)
            self._options_changed()

    def save_preset(self):
        name = (ctk.CTkInputDialog(title="Save preset", text="Preset name:").get_input() or "").strip()
        if not name:
            return
        if name in store.BUILTIN_PRESETS or name == "Custom":
            messagebox.showwarning(ui.APP_NAME, "That name is taken. Pick another.", parent=self)
            return
        if name in self.s["presets"] and not messagebox.askyesno(
                ui.APP_NAME, "Replace the preset '%s'?" % name, parent=self):
            return
        self.s["presets"][name] = store.preset_from(self.options())
        self._presets_changed(name)

    def delete_preset(self):
        name = self.v_preset.get()
        if name not in self.s["presets"]:
            messagebox.showinfo(ui.APP_NAME, "Only presets you saved can be deleted.", parent=self)
        elif messagebox.askyesno(ui.APP_NAME, "Delete the preset '%s'?" % name, parent=self):
            del self.s["presets"][name]
            self._presets_changed(None)

    def _presets_changed(self, name):
        if name:
            self.v_preset.set(name)
        self._show_presets()
        self._options_changed()
        self.persist()

    # ------------------------------------------------------------ Preview page
    def _build_preview(self, page):
        sc = self._scroll(page)
        i = self._card(sc, 0, "Book")
        i.grid_columnconfigure(0, weight=1)
        i.grid_columnconfigure(1, weight=0)
        self.preview_menu = ctk.CTkOptionMenu(i, variable=self.v_preview, values=[""], height=36,
                                              dynamic_resizing=False, command=self._preview_picked)
        self.preview_menu.grid(row=0, column=0, sticky="ew")
        ui.button(i, "Browse…", self._preview_browse, kind="secondary", width=100).grid(
            row=0, column=1, padx=(10, 0))
        self.spot = ctk.CTkSlider(i, from_=0, to=1, variable=self.v_spot, progress_color=ui.ACCENT,
                                  command=lambda _v: self._show_spot())
        self.spot.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(18, 4))
        self.spot_lbl = ui.label(i, "Pick a book first.", 13, color=ui.MUTED)
        self.spot_lbl.grid(row=2, column=0, columnspan=2, sticky="w")

        i = self._card(sc, 1, "Listen", "Uses the settings on the Audio page. Switch between "
                       "Before and After while it plays to compare the same moment.")
        row = ctk.CTkFrame(i, fg_color="transparent")
        row.grid(row=0, column=0, columnspan=2, sticky="w")
        self.btn_preview = ui.button(row, "Make preview", self.make_preview, width=140, height=40)
        self.btn_preview.pack(side="left")
        self.btn_before = ui.button(row, "▶  Before", lambda: self.play("before"), kind="secondary",
                                    width=110, height=40, state="disabled")
        self.btn_before.pack(side="left", padx=(16, 8))
        self.btn_after = ui.button(row, "▶  After", lambda: self.play("after"), kind="secondary",
                                   width=110, height=40, state="disabled")
        self.btn_after.pack(side="left")
        ui.button(row, "■  Stop", self.stop_sound, kind="ghost", width=80, height=40).pack(
            side="left", padx=8)
        row = ctk.CTkFrame(i, fg_color="transparent")
        row.grid(row=1, column=0, columnspan=2, sticky="w", pady=(14, 0))
        ctk.CTkCheckBox(row, text="Match volume (judge the cleaning, not the loudness)",
                        variable=self.v_match, font=ui.font(13), checkbox_width=20, checkbox_height=20,
                        command=lambda: self.sound == "after" and self.play("after")).pack(side="left")
        ui.info(row, "Louder nearly always seems better. This plays both equally loud, so you hear only what the cleaning "
                     "did. Untick it to hear the real volume of the finished book.").pack(side="left", padx=8)
        self.preview_lbl = ui.label(i, "", 13, color=ui.MUTED, wrap=640)
        self.preview_lbl.grid(row=2, column=0, columnspan=2, sticky="w", pady=(12, 0))

    def _preview_names(self):
        paths = [b.path for b in self.books]
        if self.preview_book and self.preview_book not in paths:
            paths.append(self.preview_book)
        names = {}
        for p in paths:
            name = os.path.basename(p)
            names[p if name in names else name] = p
        return names

    def _refresh_preview_books(self):
        names = self._preview_names()
        self.preview_menu.configure(values=list(names) or [""])
        if names and not self.preview_book:
            self._pick_preview_book(next(iter(names.values())))

    def _preview_picked(self, name):
        path = self._preview_names().get(name)
        if path:
            self._pick_preview_book(path)

    def _preview_browse(self):
        path = filedialog.askopenfilename(parent=self, title="Pick a book",
                                          initialdir=self.s["last_folder"] or None,
                                          filetypes=[("Audiobooks", "*.m4b *.m4a *.mp3")])
        if path:
            found = self._expand([path])
            if found:
                self._pick_preview_book(found[0])
            self._refresh_preview_books()

    def _pick_preview_book(self, path):
        self.preview_book, self.preview_length = path, 0.0
        self.v_preview.set(os.path.basename(path))
        self._preview_stale()
        self.spot_lbl.configure(text="Reading…" if self.tools else "The tools are missing. See Settings.")
        self._refresh_enabled()
        if not self.tools:
            return
        tools = self.tools

        def work():
            try:
                length, text = core.open_book(path, tools, core.Runner()).duration, ""
            except core.CleanerError as e:
                length, text = 0.0, str(e)

            def show():
                if path == self.preview_book:
                    self.preview_length = length
                    self._show_spot()
                    if text:
                        self.spot_lbl.configure(text=text)
                    self._refresh_enabled()
            self.q.put(show)
        threading.Thread(target=work, daemon=True).start()

    def _spot_seconds(self):
        return self.v_spot.get() * max(0.0, self.preview_length - PREVIEW_SECONDS)

    def _show_spot(self):
        if self.preview_length:
            self.spot_lbl.configure(text="30 seconds from %s of %s" % (
                clock(self._spot_seconds()), clock(self.preview_length)))

    def _preview_stale(self):
        self.stop_sound()
        self.btn_before.configure(state="disabled")
        self.btn_after.configure(state="disabled")
        self.preview_lbl.configure(text="")

    def make_preview(self):
        if self.busy() or not self.tools or not self.preview_length:
            return
        self._preview_stale()   # also lets go of the old sound files
        self.runner = runner = core.Runner()
        self._refresh_enabled()
        self.preview_lbl.configure(text="Working…", text_color=ui.MUTED)
        o, path, at, tools = self.options(), self.preview_book, self._spot_seconds(), self.tools

        def work():
            try:
                n = core.make_preview(path, o, at, PREVIEW_SECONDS, self.preview_dir, tools,
                                      runner, self.gain_cache)
                text, good = "Ready, from %s. Volume %+.1f dB, loudness here %s → %s LUFS." % (
                    clock(at), n["gain"], lufs(n["before"]), lufs(n["after"])), True
            except core.Cancelled:
                text, good = "Cancelled.", False
            except Exception as e:  # noqa: BLE001
                text, good = str(e), False

            def show():
                self.runner = None
                self.preview_lbl.configure(text=text, text_color=ui.OK if good else ui.ERROR)
                if good:
                    self.btn_before.configure(state="normal")
                    self.btn_after.configure(state="normal")
                self._refresh_enabled()
            self.q.put(show)
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def play(self, which):
        """Play Before or After. If one is already playing, carry on from the same moment."""
        import winsound
        name = "matched" if which == "after" and self.v_match.get() else which
        at = self.sound_from + time.monotonic() - self.sound_began if self.sound else 0.0
        self.stop_sound()
        try:
            with wave.open(os.path.join(self.preview_dir, name + ".wav"), "rb") as src:
                rate, frames = src.getframerate(), src.getnframes()
                if at >= frames / rate - 0.3:
                    at = 0.0
                src.setpos(int(at * rate))
                self.sound_file = 1 - getattr(self, "sound_file", 0)
                part = os.path.join(self.preview_dir, "play%d.wav" % self.sound_file)
                with wave.open(part, "wb") as out:
                    out.setparams(src.getparams())
                    out.writeframes(src.readframes(frames))
            winsound.PlaySound(part, winsound.SND_FILENAME | winsound.SND_ASYNC
                               | winsound.SND_NODEFAULT)
        except (RuntimeError, OSError, wave.Error) as e:
            self.preview_lbl.configure(text="Could not play it: %s" % e, text_color=ui.ERROR)
            return
        self.sound, self.sound_from, self.sound_began = which, at, time.monotonic()

    def stop_sound(self):
        self.sound = ""
        if sys.platform.startswith("win"):
            import winsound
            winsound.PlaySound(None, 0)

    # ------------------------------------------------------------ Chapters page
    def _build_chapters(self, page):
        sc = self._scroll(page)
        i = self._card(sc, 0, "Book")
        i.grid_columnconfigure(0, weight=1)
        i.grid_columnconfigure(1, weight=0)
        self.ch_menu = ctk.CTkOptionMenu(i, variable=self.v_ch_book, values=[""], height=36,
                                         dynamic_resizing=False, command=self._chapter_book_picked)
        self.ch_menu.grid(row=0, column=0, sticky="ew")
        ui.button(i, "Browse…", self._chapter_browse, kind="secondary", width=100).grid(
            row=0, column=1, padx=(10, 0))
        row = ctk.CTkFrame(i, fg_color="transparent")
        row.grid(row=1, column=0, columnspan=2, sticky="w", pady=(14, 0))
        self.btn_find = ui.button(row, "Find chapters", self.find_chapters, width=140, height=40)
        self.btn_find.pack(side="left")
        self.btn_paste = ui.button(row, "Paste a list…", self._paste_chapters, kind="secondary", width=120,
                                   height=40)
        self.btn_paste.pack(side="left", padx=8)
        self.btn_ch_stop = ui.button(row, "Cancel", self.cancel, kind="ghost", width=80, height=40)
        self.btn_ch_stop.pack(side="left")
        ui.info(row, "Find chapters looks for long pauses and listens for words like \"Chapter Five\" or just \"Five\". "
                     "It takes a few minutes, runs on this PC and works for books in English.\n\n"
                     "Paste a list is for chapter times you already have, such as from a website. They must come from "
                     "the same recording.").pack(side="left", padx=8)
        self.ch_bar = ctk.CTkProgressBar(i, height=8, progress_color=ui.ACCENT)
        self.ch_bar.set(0)
        self.ch_lbl = ui.label(i, "Pick a book first.", 13, color=ui.MUTED, wrap=640)
        self.ch_lbl.grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 0))

        i = self._card(sc, 1, "Chapters", "Only ticked rows are used. Press ▶ to hear a spot, and click a time or "
                       "title to change it.")
        i.grid_columnconfigure(0, weight=1)
        row = ctk.CTkFrame(i, fg_color="transparent")
        row.grid(row=0, column=0, sticky="w")
        self.btn_use = ui.button(row, "Use these chapters", self.use_chapters, width=170, height=38)
        self.btn_use.pack(side="left")
        self.btn_add_row = ui.button(row, "Add a row", self._add_chapter_row, kind="secondary", width=100, height=38)
        self.btn_add_row.pack(side="left", padx=8)
        self.btn_own = ui.button(row, "Go back to the book's own", self._own_chapters, kind="ghost", width=190,
                                 height=38)
        self.btn_own.pack(side="left")
        self.ch_box = ctk.CTkFrame(i, fg_color="transparent")
        self.ch_box.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self.ch_box.grid_columnconfigure(2, weight=1)

    def _chosen(self, path):
        return next((self.chosen[k] for k in self._chapter_keys(path) if k in self.chosen), None)

    def _chapter_keys(self, path):
        """A book and its finished copy share one chapter list, whichever of them was picked."""
        if not path:
            return []
        other = core.original_of(path) if core.is_ours(path) else core.output_path(path, self.options())
        return [os.path.normcase(p) for p in (path, other) if p]

    def _say_chapters(self, text, color=ui.MUTED):
        self.ch_lbl.configure(text=text, text_color=color)

    def _chapter_names(self):
        paths = [b.path for b in self.books]
        if self.ch_book and self.ch_book not in paths:
            paths.append(self.ch_book)
        names = {}
        for p in paths:
            name = os.path.basename(p)
            names[p if name in names else name] = p
        return names

    def _refresh_chapter_books(self):
        names = self._chapter_names()
        self.ch_menu.configure(values=list(names) or [""])
        if names and not self.ch_book:
            self._pick_chapter_book(next(iter(names.values())))

    def _chapter_book_picked(self, name):
        path = self._chapter_names().get(name)
        if path and not self.busy():
            self.ch_todo = []
            self._pick_chapter_book(path)
        elif self.ch_book:
            self.v_ch_book.set(os.path.basename(self.ch_book))

    def _chapter_browse(self):
        if self.busy():
            return
        path = filedialog.askopenfilename(parent=self, title="Pick a book",
                                          initialdir=self.s["last_folder"] or None,
                                          filetypes=[("Audiobooks", "*.m4b *.m4a *.mp3")])
        if path:
            found = self._expand([path])
            if not found:
                return
            self.ch_todo = []
            if not core.is_ours(path):
                self.add_paths([path], found)
            self._pick_chapter_book(found[0])
            self._refresh_chapter_books()

    def _pick_chapter_book(self, path, find=False):
        self.ch_book, self.ch_length = path, 0.0
        self.v_ch_book.set(os.path.basename(path))
        self._show_chapter_rows([])
        self._say_chapters("Reading…" if self.tools else "The tools are missing. See Settings.")
        if not self.tools:
            return
        tools = self.tools

        def work():
            info, error = None, ""
            try:
                info = core.open_book(path, tools, core.Runner())
            except core.CleanerError as e:
                error = str(e)

            def show():
                if path != self.ch_book:
                    return
                if error:
                    self._say_chapters(error, ui.ERROR)
                    return
                self.ch_length = info.duration
                mine = self._chosen(path)
                rows = mine or [(c.start, c.title) for c in info.chapters]
                if mine:
                    text = "%d chapters chosen for this book." % len(mine)
                elif len(rows) > 1:
                    text = "The book already has these %d chapters." % len(rows)
                else:
                    text = "This book has no chapters yet. Find them, or paste a list with times."
                    rows = []
                self._say_chapters(text)
                self._show_chapter_rows([finder.Found(at, title) for at, title in rows])
                if find:
                    self.find_chapters()
            self.q.put(show)
        threading.Thread(target=work, daemon=True).start()

    def _show_chapter_rows(self, found):
        for w in self.ch_box.winfo_children():
            w.destroy()
        self.ch_rows = []
        for f in found[:CHAPTER_ROWS]:
            self._chapter_row(f)
        self._refresh_enabled()

    def _chapter_row(self, f):
        n = len(self.ch_rows)
        on, at, title = (ctk.BooleanVar(self, f.sure), ctk.StringVar(self, finder.show_time(f.start)),
                         ctk.StringVar(self, f.title))
        ctk.CTkCheckBox(self.ch_box, text="", variable=on, width=28, checkbox_width=20, checkbox_height=20).grid(
            row=n, column=0, pady=3)
        ctk.CTkEntry(self.ch_box, textvariable=at, width=84, height=32).grid(row=n, column=1, padx=(0, 8))
        ctk.CTkEntry(self.ch_box, textvariable=title, height=32).grid(row=n, column=2, sticky="ew")
        # The exact time is kept unless the text is changed.
        row = dict(on=on, at=at, title=title, exact=f.start, shown=at.get())
        ui.button(self.ch_box, "▶", lambda: self._play_chapter(row), kind="ghost", width=36, height=30).grid(
            row=n, column=3, padx=(6, 0))
        self.ch_rows.append(row)

    @staticmethod
    def _row_time(row):
        text = row["at"].get()
        return row["exact"] if text == row["shown"] else finder.parse_time(text)

    def _add_chapter_row(self):
        times = [t for t in map(self._row_time, self.ch_rows) if t is not None]
        self._chapter_row(finder.Found(max(times, default=0.0), "New chapter"))
        self._say_chapters("Added at the bottom. Set its time; the list is put in order when you use it.")
        self._refresh_enabled()

    def _play_chapter(self, row):
        at, tools, book = self._row_time(row), self.tools, self.ch_book
        if at is None or not tools:
            self._say_chapters("That time isn't valid. Write it like 1:02:03.", ui.ERROR)
            return
        self.stop_sound()
        self.sound_file = 1 - getattr(self, "sound_file", 0)
        clip = os.path.join(self.preview_dir, "chapter%d.wav" % self.sound_file)
        self.clip_wanted = clip_id = object()

        def work():
            error = ""
            try:
                finder.make_clip(core.open_book(book, tools, core.Runner()), at, CLIP_SECONDS, clip, tools,
                                 core.Runner())
            except core.CleanerError as e:
                error = str(e)

            def show():
                if self.clip_wanted is not clip_id or self.closing:
                    return
                if error:
                    self._say_chapters(error, ui.ERROR)
                    return
                import winsound
                try:
                    winsound.PlaySound(clip, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
                except RuntimeError as e:
                    self._say_chapters("Could not play it: %s" % e, ui.ERROR)
            self.q.put(show)
        threading.Thread(target=work, daemon=True).start()

    def _paste_chapters(self):
        win = ctk.CTkToplevel(self)
        win.title("Paste a chapter list")
        win.geometry("560x480")
        win.transient(self)
        win.grid_columnconfigure(0, weight=1)
        win.grid_rowconfigure(1, weight=1)
        ui.label(win, "One chapter per line with its start time, such as:\n0:00 Opening\n12:30 Chapter 1\n"
                      "The times must come from the same recording as your book.", 13).grid(
            row=0, column=0, sticky="w", padx=18, pady=(16, 8))
        box = ctk.CTkTextbox(win, font=ui.mono(13))
        box.grid(row=1, column=0, sticky="nsew", padx=18)

        def use():
            if self.take_list(box.get("1.0", "end")):
                win.destroy()
            else:
                messagebox.showwarning(ui.APP_NAME, "No times were found. Each line needs one, like 12:30.",
                                       parent=win)
        ui.button(win, "Use this list", use, width=140).grid(row=2, column=0, sticky="e", padx=18, pady=14)
        win.after(150, lambda: (win.grab_set(), box.focus_set()))

    def take_list(self, text):
        found = finder.parse_list(text)
        late = [f for f in found if f.start >= self.ch_length]
        for f in late:
            f.sure = False
        if found:
            self._show_chapter_rows(found)
            self._say_chapters("%d chapters read. Play a few to check that the times fit." % len(found)
                               + (" %d are past the end of this book, so the list may be for another recording."
                                  % len(late) if late else ""), ui.WARN if late else ui.OK)
        return bool(found)

    def find_chapters(self):
        """Look for chapters in the background. Offers the speech download the first time."""
        if self.busy() or not self.tools or not self.ch_length:
            return
        download = False
        if not updater.model_path():
            answer = messagebox.askyesnocancel(
                ui.APP_NAME, "The app can listen for spoken chapter names and numbers, in English books. That needs "
                "a one-time download of up to %d MB. Nothing you play is sent anywhere.\n\nDownload it?\n\n"
                "No = only look for long pauses, which finds many wrong spots."
                % (updater.MODEL_MB + updater.FFMPEG_MB), parent=self)
            if answer is None:
                return
            download = answer
        self.runner = runner = core.Runner()
        self._refresh_enabled()
        self.ch_bar.set(0)
        self.ch_bar.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(14, 0))
        path, tools, last, temp = self.ch_book, self.tools, [0.0], self.v_temp.get().strip()
        workers = max(2, min(6, (os.cpu_count() or 4) // 3))

        def progress(fraction, text):
            now = time.monotonic()
            if now - last[0] > 0.1:
                last[0] = now
                self.q.put(lambda: (self.ch_bar.set(fraction), self._say_chapters(
                    "%s  •  %d%%" % (text, fraction * 100))))

        def work():
            found, error, now_tools, new_tools = [], "", tools, False
            keep_awake(True)
            try:
                model = updater.model_path()
                if download:
                    model = updater.install_model(runner, progress)
                if model and not finder.has_speech(tools, runner):
                    folder = updater.install_ffmpeg(updater.latest_ffmpeg(), runner, progress)
                    now_tools, new_tools = core.find_tools(folder), True
                info = core.open_book(path, now_tools, runner)
                found = finder.find(info, now_tools, runner, model, progress, workers, temp)
            except core.Cancelled:
                error = "Cancelled."
            except Exception as e:  # noqa: BLE001
                error = "Cancelled." if runner.cancelled else str(e)
            finally:
                keep_awake(False)

            def show():
                self.runner = None
                self.ch_bar.grid_remove()
                if new_tools:
                    self.s["tools_dir"] = ""
                    self.tools = now_tools
                    self.refresh_tools()
                if error:
                    self._say_chapters(error, ui.WARN if error == "Cancelled." else ui.ERROR)
                elif not found:
                    self._say_chapters("No likely chapters were found. You can paste a list instead.", ui.WARN)
                else:
                    self._show_chapter_rows(found)
                    sure = sum(f.sure for f in found)
                    self._say_chapters("Found %d chapters%s. Check the list, then press %s." % (
                        sure, " and %d possible ones (not ticked)" % (len(found) - sure) if sure < len(found) else "",
                        self.btn_use.cget("text")), ui.OK)
                self._refresh_enabled()
            self.q.put(show)
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def use_chapters(self):
        rows = []
        for row in self.ch_rows:
            if row["on"].get():
                at = self._row_time(row)
                if at is None or at >= self.ch_length:
                    self._say_chapters("'%s' isn't a time inside this book. Write it like 1:02:03."
                                       % row["at"].get(), ui.ERROR)
                    return
                rows.append((at, row["title"].get().strip() or "Chapter"))
        if not rows:
            self._say_chapters("Tick at least one chapter.", ui.ERROR)
            return
        self._keep_chapters(sorted(rows))
        if self.ch_book in self.ch_todo:
            self._next_chapter_book()
        else:
            self._add_to_finished(self.ch_book, sorted(rows))

    def _add_to_finished(self, path, rows):
        """If the book is already cleaned, put the chapters on that file now. Nothing is cleaned again."""
        o, tools = self.options(), self.tools
        finished = path if core.is_ours(path) else core.output_path(path, o)
        saved = "Saved %d chapters. They are added when you clean the book: press Start on the Run page." % len(rows)
        if not os.path.isfile(finished):
            self._say_chapters(saved, ui.OK)
            return
        self.runner = runner = core.Runner()
        self._refresh_enabled()
        self.ch_bar.set(0)
        self.ch_bar.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(14, 0))
        self._say_chapters("Adding the chapters to the finished book…")
        last = [0.0]

        def progress(fraction, text):
            now = time.monotonic()
            if now - last[0] > 0.1:
                last[0] = now
                self.q.put(lambda: (self.ch_bar.set(fraction), self._say_chapters(
                    "%s  •  %d%%" % (text, fraction * 100))))

        def work():
            result, error, state = None, "", "chapters"
            keep_awake(True)
            try:
                if path != finished:       # the copy may be of another recording
                    state = core.already_done(path, o, tools, runner, rows)
                if state == "chapters":
                    result = core.add_chapters(finished, rows, tools, runner,
                                               lambda t: self.q.put(lambda: self.log(t)), progress)
            except core.Cancelled:
                error = "Cancelled."
            except Exception as e:  # noqa: BLE001
                error = str(e)
            finally:
                keep_awake(False)

            def show():
                self.runner = None
                self.ch_bar.grid_remove()
                name = os.path.basename(finished)
                if result and result.status == "FAIL":
                    self._say_chapters("Not added, and the finished book is unchanged: " + " ".join(result.issues),
                                       ui.ERROR)
                elif error or (result and result.status == "CANCELLED"):
                    self._say_chapters(error or "Cancelled. The finished book is unchanged.", ui.WARN)
                elif not state:
                    self._say_chapters(saved + " (%s doesn't fit this book, so it was left alone.)" % name, ui.WARN)
                else:
                    self._say_chapters("Done. %s has these chapters now. You don't need to clean it again." % name,
                                       ui.OK)
                    for b in self.books:
                        if finished in (b.path, core.output_path(b.path, o)):
                            b.status = "PASS"
                            self._show_book(b)
                if result and result.status != "CANCELLED":
                    self._remember(result)
                self._refresh_enabled()
            self.q.put(show)
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _own_chapters(self):
        self._keep_chapters(None)
        self._pick_chapter_book(self.ch_book)

    def _keep_chapters(self, rows):
        for key in self._chapter_keys(self.ch_book):
            self.chosen.pop(key, None)
        if rows:
            self.chosen[os.path.normcase(self.ch_book)] = rows
        try:
            store.save_chapters(self.chosen)
        except OSError as e:
            self.log("Could not save the chapters: %s" % e, "warn")
        if not core.is_ours(self.ch_book) and not any(b.path == self.ch_book for b in self.books):
            self.add_paths([self.ch_book], [self.ch_book])
        for b in self.books:
            if b.path == self.ch_book:
                b.status = "Waiting"
                self._show_book(b)
                self._show_detail(b)
        self._refresh_enabled()

    # ------------------------------------------------------------ Details page
    def _build_details(self, page):
        sc = self._scroll(page)
        i = self._card(sc, 0, "Book")
        i.grid_columnconfigure(0, weight=1)
        i.grid_columnconfigure(1, weight=0)
        self.dt_menu = ctk.CTkOptionMenu(i, variable=self.v_dt_book, values=[""], height=36,
                                         dynamic_resizing=False, command=self._detail_book_picked)
        self.dt_menu.grid(row=0, column=0, sticky="ew")
        ui.button(i, "Browse…", self._detail_browse, kind="secondary", width=100).grid(
            row=0, column=1, padx=(10, 0))
        self.dt_lbl = ui.label(i, "Pick a book first.", 13, color=ui.MUTED, wrap=640)
        self.dt_lbl.grid(row=1, column=0, columnspan=2, sticky="w", pady=(10, 0))

        i = self._card(sc, 1, "Details", "Anything you leave alone stays as it is in the book.")
        i.grid_columnconfigure(0, weight=0)
        i.grid_columnconfigure(1, weight=1)
        side = ctk.CTkFrame(i, fg_color="transparent")
        side.grid(row=0, column=0, rowspan=len(DETAIL_ROWS) + 1, sticky="n", padx=(0, 22))
        frame = ctk.CTkFrame(side, width=COVER_SIZE, height=COVER_SIZE, fg_color=ui.SECONDARY, corner_radius=8)
        frame.pack()
        frame.pack_propagate(False)
        self.dt_image = ctk.CTkLabel(frame, text="No cover", text_color=ui.MUTED, font=ui.font(13))
        self.dt_image.pack(expand=True)
        self.btn_dt_cover = ui.button(side, "Change cover…", self._pick_cover, kind="secondary",
                                      width=COVER_SIZE, height=34)
        self.btn_dt_cover.pack(pady=(10, 0))
        self.dt_entries = []
        fields = ctk.CTkFrame(i, fg_color="transparent")
        fields.grid(row=0, column=1, sticky="new")
        fields.grid_columnconfigure(1, weight=1)
        for n, (key, text) in enumerate(DETAIL_ROWS):
            name = ctk.CTkFrame(fields, fg_color="transparent")
            name.grid(row=n, column=0, sticky="w", padx=(0, 14), pady=4)
            ui.label(name, text, 14).pack(side="left")
            if key == "series":
                ui.info(name, "Some players group books by series and sort them by number. Leave both empty for a book "
                              "that stands alone.").pack(side="left", padx=8)
            entry = ctk.CTkEntry(fields, textvariable=self.v_dt[key], height=34)
            entry.grid(row=n, column=1, sticky="ew", pady=4)
            self.dt_entries.append(entry)
        self.btn_dt_save = ui.button(fields, "Save details", self.save_details, width=140, height=38)
        self.btn_dt_save.grid(row=len(DETAIL_ROWS), column=1, sticky="w", pady=(10, 0))

    def _detail_names(self):
        paths = [b.path for b in self.books]
        if self.dt_book and self.dt_book not in paths:
            paths.append(self.dt_book)
        names = {}
        for p in paths:
            name = os.path.basename(p)
            names[p if name in names else name] = p
        return names

    def _refresh_detail_books(self):
        names = self._detail_names()
        self.dt_menu.configure(values=list(names) or [""])
        if names and not self.dt_book:
            self._pick_detail_book(next(iter(names.values())))

    def _detail_book_picked(self, name):
        path = self._detail_names().get(name)
        if path and not self.busy():
            self._pick_detail_book(path)
        elif self.dt_book:
            self.v_dt_book.set(os.path.basename(self.dt_book))

    def _detail_browse(self):
        if self.busy():
            return
        path = filedialog.askopenfilename(parent=self, title="Pick a book",
                                          initialdir=self.s["last_folder"] or None,
                                          filetypes=[("Audiobooks", "*.m4b *.m4a *.mp3")])
        found = self._expand([path]) if path else []
        if found:
            if not core.is_ours(path):
                self.add_paths([path], found)
            self._pick_detail_book(found[0])
            self._refresh_detail_books()

    def _say_details(self, text, color=ui.MUTED):
        self.dt_lbl.configure(text=text, text_color=color)

    def _detail_changes(self, path):
        """What was changed for a book, without a cover that is gone."""
        changes = dict(self.details.get(os.path.normcase(path), {}))
        if not os.path.isfile(changes.get("cover", "")):
            changes.pop("cover", None)
        return changes

    def _pick_detail_book(self, path):
        self.dt_book, self.dt_base, self.dt_cover = path, None, ""
        self.v_dt_book.set(os.path.basename(path))
        for var in self.v_dt.values():
            var.set("")
        self._show_cover("")
        self._refresh_enabled()
        self._say_details("Reading…" if self.tools else "The tools are missing. See Settings.")
        if not self.tools:
            return
        tools = self.tools

        def work():
            base, cover, error = None, "", ""
            try:
                info = core.open_book(path, tools, core.Runner())
                base = core.read_details(info)
                try:
                    cover = core.read_cover(info, tools, core.Runner(), self.preview_dir)
                except core.CleanerError:
                    pass          # an unreadable picture only means nothing to show
            except (core.CleanerError, OSError) as e:
                error = str(e)

            def show():
                if path != self.dt_book or self.closing:
                    return
                if error:
                    self._say_details(error, ui.ERROR)
                    return
                changes = self._detail_changes(path)
                self.dt_base = base
                for key, var in self.v_dt.items():
                    var.set(changes.get(key, base[key]))
                self.dt_cover = changes.get("cover", "")
                self._show_cover(self.dt_cover or cover)
                self._say_details("You changed some details of this book." if changes else
                                  "These are the details in the file.")
                self._refresh_enabled()
            self.q.put(show)
        threading.Thread(target=work, daemon=True).start()

    def _show_cover(self, picture):
        image = None
        if picture:
            try:
                with Image.open(picture) as im:
                    im = im.convert("RGB")
                    im.thumbnail((COVER_SIZE * 2, COVER_SIZE * 2))
                scale = COVER_SIZE / max(im.size)
                image = ctk.CTkImage(im, size=(round(im.width * scale), round(im.height * scale)))
            except (OSError, ValueError):
                pass
        # A new label each time: CustomTkinter cannot take a picture off a label again.
        frame = self.dt_image.master
        self.dt_image.destroy()
        self.dt_picture = image
        self.dt_image = ctk.CTkLabel(frame, text="" if image else "No cover", image=image, text_color=ui.MUTED,
                                     font=ui.font(13))
        self.dt_image.pack(expand=True)

    def _pick_cover(self):
        path = filedialog.askopenfilename(parent=self, title="Pick a picture",
                                          filetypes=[("Pictures", "*.jpg *.jpeg *.png *.webp *.bmp")])
        if path:
            self.take_cover(path)

    def take_cover(self, path):
        dest = store.new_cover()
        try:
            core.prepare_cover(path, dest, self.tools, core.Runner())
        except core.CleanerError:
            self._say_details("That picture can't be read. Try a JPG or PNG.", ui.ERROR)
            return
        self.dt_cover = dest
        self._show_cover(dest)
        self._say_details("New cover picked. Press Save details to use it.")

    def save_details(self):
        """Keep the changes for the next run, and put them on the finished book if there is one."""
        if self.busy() or not self.tools or self.dt_base is None:
            return
        path, o, tools = self.dt_book, self.options(), self.tools
        values = {key: var.get().strip() for key, var in self.v_dt.items()}
        if not values["title"]:
            self._say_details("The book needs a title.", ui.ERROR)
            return
        cover = self.dt_cover
        changes = {k: v for k, v in values.items() if v != self.dt_base[k]}
        if cover:
            changes["cover"] = cover
        ours = core.is_ours(path)
        original = core.original_of(path) if ours else path
        if original:
            key = os.path.normcase(original)
            kept = dict(self.details.get(key, {}), **changes) if ours else changes
            self.details.pop(key, None)
            if kept:
                self.details[key] = kept
            try:
                store.save_details(self.details)
            except OSError as e:
                self.log("Could not save the details: %s" % e, "warn")
        finished = path if ours else core.output_path(path, o)
        saved = "Saved. The details are added when you clean the book: press Start on the Run page."
        if not os.path.isfile(finished):
            self._say_details(saved, ui.OK)
            return
        rows = self._chosen(path)
        self.runner = runner = core.Runner()
        self._refresh_enabled()
        self._say_details("Adding the details to the finished book…")

        def work():
            result, error, fits = None, "", True
            try:
                fits = ours or core.already_done(path, o, tools, runner, rows)
                if fits:
                    now = core.read_details(core.probe(finished, tools, runner))
                    todo = {k: v for k, v in values.items() if v != now[k]}
                    if cover:
                        todo["cover"] = cover
                    if todo:
                        result = core.set_details(finished, todo, tools, runner,
                                                  lambda t: self.q.put(lambda: self.log(t)))
            except Exception as e:  # noqa: BLE001
                error = str(e) or "Cancelled."

            def show():
                self.runner = None
                name = os.path.basename(finished)
                if error or (result and not result.ok):
                    self._say_details("Not changed, and the finished book is as it was: "
                                      + (error or " ".join(result.issues) or "cancelled."), ui.ERROR)
                elif not fits:
                    self._say_details(saved + " (%s doesn't fit this book, so it was left alone.)" % name, ui.WARN)
                else:
                    if ours:
                        self.dt_base = values
                    self._say_details("Done. %s has these details now. You don't need to clean it again." % name,
                                      ui.OK)
                self._refresh_enabled()
            self.q.put(show)
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    # ------------------------------------------------------------ Results page
    def _build_results(self, page):
        self.results_box = self._scroll(page)

    def _refresh_results(self):
        box = self.results_box
        for w in box.winfo_children():
            w.destroy()
        if not self.history:
            ui.label(box, "Nothing finished yet.", 15, color=ui.MUTED).grid(row=0, column=0, pady=40)
            return
        for n, r in enumerate(self.history[:RESULTS_SHOWN]):
            outer, i = ui.card(box)
            outer.grid(row=n, column=0, sticky="ew", padx=14, pady=(0, 10))
            i.grid_columnconfigure(0, weight=1)
            i.grid_columnconfigure(1, weight=0)
            status = r.get("status", "")
            head = ctk.CTkFrame(i, fg_color="transparent")
            head.grid(row=0, column=0, sticky="w")
            ui.label(head, status, 14, "bold", color=STATUS_COLORS.get(status)).pack(side="left")
            ui.label(head, os.path.basename(r.get("source", "")), 15, "bold").pack(side="left", padx=10)
            ui.label(head, r.get("when", ""), 12, color=ui.MUTED).pack(side="left")
            lines = []
            if status == "PASS":
                if r.get("bitrate"):
                    lines.append("Loudness %s → %s LUFS" % (lufs(r.get("loudness_before")),
                                                           lufs(r.get("loudness_after"))))
                lines.append("Size %.0f → %.0f MB" % (r.get("size_before", 0) / 1e6,
                                                     r.get("size_after", 0) / 1e6))
                lines.append("Runtime %s (%+.2fs)" % (
                    clock(r.get("runtime_after", 0)),
                    r.get("runtime_after", 0) - r.get("runtime_before", 0)))
                lines.append("Took %s" % clock(r.get("elapsed", 0)))
            text = ["   •   ".join(lines)] if lines else []
            text += list(r.get("issues", [])) + ["Note: " + w for w in r.get("warnings", [])]
            ui.label(i, "\n".join(text), 13, color=ui.MUTED, wrap=620).grid(
                row=1, column=0, sticky="w", pady=(4, 0))
            out = r.get("output", "")
            if out:
                ui.button(i, "Open folder", lambda p=out: self._show_file(p), kind="secondary",
                          width=100, height=32).grid(row=0, column=1, rowspan=2, padx=(10, 0))
        ui.button(box, "Clear this list", self._clear_history, kind="ghost", height=32).grid(
            row=RESULTS_SHOWN + 1, column=0, pady=6)

    def _show_file(self, path):
        if os.path.exists(path):
            ui.show_in_folder(path)
        else:
            messagebox.showinfo(ui.APP_NAME, "That file has been moved or deleted.", parent=self)

    def _clear_history(self):
        if messagebox.askyesno(ui.APP_NAME, "Clear the results list? Your books are not touched.",
                               parent=self):
            self.history = []
            store.save_history(self.history)
            self._refresh_results()

    # ------------------------------------------------------------ Settings page
    def _folder_row(self, parent, var, title):
        frame = ctk.CTkFrame(parent, fg_color="transparent")
        frame.grid_columnconfigure(0, weight=1)
        ctk.CTkEntry(frame, textvariable=var, height=34, font=ui.font(13)).grid(row=0, column=0,
                                                                                sticky="ew")

        def browse():
            folder = filedialog.askdirectory(parent=self, title=title, initialdir=var.get() or None)
            if folder:
                var.set(os.path.normpath(folder))
        ui.button(frame, "Browse…", browse, kind="secondary", width=90, height=34).grid(
            row=0, column=1, padx=(8, 0))
        return frame

    def _build_settings(self, page):
        sc = self._scroll(page)
        i = self._card(sc, 0, "Where cleaned books go", "Saved as CLEANED_ plus the original name. One folder "
                       "makes it easy to copy only the cleaned books to your phone.")
        ctk.CTkSegmentedButton(i, values=[BESIDE, FOLDER], variable=self.v_where, height=34,
                               font=ui.font(14), command=lambda _v: self._show_out_row()).grid(
            row=0, column=0, columnspan=2, sticky="w")
        self.out_row = self._folder_row(i, self.v_out, "Folder for cleaned books")
        self.out_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        self._show_out_row()

        i = self._card(sc, 1, "Speed")
        cores = os.cpu_count() or 4
        ui.label(i, "Parts at once").grid(row=0, column=0, sticky="w", padx=(0, 24))
        self._slider(i, "jobs", 1, 16, 1, lambda x: "%d" % x).grid(row=0, column=1, sticky="w")
        ui.hint(i, "How many pieces of a book are cleaned at the same time. More is faster. This PC can run %d; "
                   "lower it if the PC feels slow." % cores
                ).grid(row=1, column=1, sticky="w", padx=6)

        i = self._card(sc, 2, "Temporary files", "Needs room for about one book and is emptied afterwards. Leave empty to use the "
                       "Windows temp folder.")
        self._folder_row(i, self.v_temp, "Temporary folder").grid(row=0, column=0, columnspan=2,
                                                                sticky="ew")

        i = self._card(sc, 3, "FFmpeg and updates", "FFmpeg is the free tool that does the audio work.")
        self.tools_lbl = ui.label(i, "", 13, wrap=640)
        self.tools_lbl.grid(row=0, column=0, columnspan=2, sticky="w")
        row = ctk.CTkFrame(i, fg_color="transparent")
        row.grid(row=1, column=0, columnspan=2, sticky="w", pady=(12, 0))
        ui.button(row, "Check for updates", lambda: self.check_updates(asked=True), kind="secondary", height=34).pack(side="left")
        ui.button(row, "Use another folder…", self._pick_tools, kind="secondary", height=34).pack(
            side="left", padx=8)
        ui.button(row, "Use the default", lambda: self._set_tools_dir(""), kind="ghost",
                  height=34).pack(side="left")

        self.update_lbl = ui.label(i, "", 13, color=ui.MUTED, wrap=640)
        self.update_lbl.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ctk.CTkSwitch(i, text="Check for updates once a day", variable=self.v_updates, font=ui.font(14),
                      progress_color=ui.ACCENT).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ui.hint(i, "Asks GitHub for the newest version numbers. Nothing is installed until you click.").grid(
            row=4, column=0, columnspan=2, sticky="w")

        i = self._card(sc, 4, "Look and messages")
        self.look = ctk.CTkSegmentedButton(i, values=["System", "Light", "Dark"], height=34,
                                           font=ui.font(14), command=self._set_look)
        self.look.set(self.s["appearance"] if self.s["appearance"] in ("Light", "Dark") else "System")
        self.look.grid(row=0, column=0, sticky="w")
        ctk.CTkSwitch(i, text="Show a message when a run finishes", variable=self.v_notify,
                      font=ui.font(14), progress_color=ui.ACCENT).grid(row=1, column=0, sticky="w",
                                                                       pady=(12, 0))

    def _show_out_row(self):
        if self.v_where.get() == FOLDER:
            self.out_row.grid()
        else:
            self.out_row.grid_remove()

    def _set_look(self, value):
        self.s["appearance"] = value
        ctk.set_appearance_mode(value.lower())
        self._color_log()
        self.persist()

    def _pick_tools(self):
        folder = filedialog.askdirectory(parent=self, title="Folder with ffmpeg.exe and ffprobe.exe")
        if folder:
            self._set_tools_dir(os.path.normpath(folder))

    def _set_tools_dir(self, folder):
        if not self.busy():
            self.banner.grid_remove()
            self.s["tools_dir"] = folder
            self.persist()
            self.refresh_tools()

    def refresh_tools(self):
        """Look for the tools and run each once (in the background)."""
        if self.busy():
            return
        self.tools = None
        self._refresh_enabled()
        folder = self.s["tools_dir"] or updater.installed_dir() or None

        def work():
            try:
                tools = core.find_tools(folder)
                versions = core.check_tools(tools)
                text = "%s\n%s" % (versions["ffmpeg"].split(" Copyright")[0],
                                   os.path.dirname(tools.ffmpeg))
            except core.CleanerError as e:
                tools, text = None, str(e)
            self.q.put(lambda: self._tools_checked(tools, text))
        threading.Thread(target=work, daemon=True).start()

    def _tools_checked(self, tools, text):
        self.tools = tools
        self.ffmpeg_version = text
        self.side_tools.configure(text="● FFmpeg is missing", text_color=ui.ERROR)
        if tools:
            self.side_tools.grid_remove()
        else:
            self.side_tools.grid(row=len(NAV) + 2, column=0, sticky="ew", padx=12)
        self.tools_lbl.configure(text=text, text_color=ui.TEXT if tools else ui.ERROR)
        if tools:
            self.check_updates()
        elif self.s["tools_dir"]:
            self.show_banner("FFmpeg was not found in the folder chosen in Settings.", "Use the default",
                             lambda: self._set_tools_dir(""), error=True)
        elif self.banner_btn.cget("text") != "Try again":
            self.show_banner("One more step: this app needs FFmpeg, a free audio tool. "
                             "The download is about %d MB and only happens once." % updater.FFMPEG_MB, "Download",
                             self.get_ffmpeg)
        self._refresh_enabled()
        self._scan_books()
        if tools and self.preview_book and not self.preview_length:
            self._pick_preview_book(self.preview_book)
        if tools and self.ch_book and not self.ch_length:
            self._pick_chapter_book(self.ch_book)
        if tools and self.dt_book and self.dt_base is None:
            self._pick_detail_book(self.dt_book)

    # ------------------------------------------------------------ window
    def _poll(self):
        try:
            while True:
                self.q.get_nowait()()
        except queue.Empty:
            pass
        if self.closing and not any(t and t.is_alive() for t in (self.worker,
                                                                          self.scanning)):
            self._finish_close()
            return
        self.after(60, self._poll)

    def _on_close(self):
        if self.closing:
            return
        if self.busy():
            if not messagebox.askyesno(ui.APP_NAME, "A job is running. Cancel it and close?",
                                       parent=self):
                return
            self.cancel()   # the worker cleans up its temporary files, then _poll closes the window
        self.closing = True
        self.scan_runner.cancel()
        self.persist()

    def _finish_close(self):
        self.stop_sound()
        shutil.rmtree(self.preview_dir, ignore_errors=True)
        self.destroy()


def selftest(report):
    """Taleshine.exe --selftest report.txt: is everything packed? Used by the build."""
    problems = []
    try:
        import certifi
        if not os.path.isfile(certifi.where()):
            problems.append("certificates are missing")
        if not os.path.isfile(ui.ICON_ICO) or not os.path.isfile(ui.ICON_PNG):
            problems.append("icon is missing")
        root = TkinterDnD.Tk()
        root.withdraw()
        ctk.CTkButton(root, text="x")
        root.destroy()
        folder = updater.installed_dir() or os.path.join(core.app_dir(), "tools")
        if os.path.isdir(folder):
            updater.self_test(core.find_tools(folder), core.Runner())
    except Exception as e:  # noqa: BLE001
        problems.append("%s: %s" % (type(e).__name__, e))
    with open(report, "w", encoding="utf-8") as f:
        f.write(("\n".join(problems) or "ok") + "\n")
    return 1 if problems else 0


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--selftest":
        sys.exit(selftest(sys.argv[2]))
    App().mainloop()


if __name__ == "__main__":
    main()
