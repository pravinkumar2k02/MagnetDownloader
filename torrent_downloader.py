# -*- coding: utf-8 -*-
"""
Magnet Downloader - desktop app (Tkinter + libtorrent)
======================================================
Double-click MagnetDownloader.exe (or run `python torrent_downloader.py`).

  torrent_downloader.py   this file: the window, dialogs, tray icon, start-up
  torrent_engine.py       libtorrent engine + settings + saved state (no GUI)
  torrent_stream.py       watching a video while it downloads (local web server for VLC)
  win_integration.py      Windows glue: DPI, single instance, magnet: links

Everything the app remembers (torrent list, progress, settings, log) lives in
%LOCALAPPDATA%\\MagnetDownloader - nothing is written into your download folders
except the downloads themselves.
"""
from __future__ import annotations

import logging
import math
import os
import queue
import re
import sys
import threading
import time
import traceback
import tkinter as tk
from collections import deque
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

# A windowed build (no console) has no stdout/stderr - make stray print()s harmless.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

import win_integration as win

win.enable_dpi_awareness()                    # must happen before the first window exists
win.set_app_user_model_id("MagnetDownloader")

try:
    import torrent_engine as eng
    _ENGINE_ERROR = None
except Exception as _exc:                     # libtorrent missing or broken
    eng = None
    _ENGINE_ERROR = _exc

try:                                          # optional: tray icon, crisp header logo
    import pystray
    from PIL import Image as PILImage
    from PIL import ImageTk as PILImageTk
except Exception:
    pystray = PILImage = PILImageTk = None

APP_NAME = "Magnet Downloader"
APP_ID = "MagnetDownloader"
APP_VERSION = "1.1.0"            # also read by tools/make_version_info.py for the .exe's file properties
log = logging.getLogger(APP_ID)

# ── Palette ──────────────────────────────────────────────────────────────
BG         = "#12121c"
BG_PANEL   = "#1b1b2b"
BORDER     = "#2c2c42"
FG         = "#e4e4f0"
FG_DIM     = "#8a8aa3"
ACCENT     = "#8b9cff"
ACCENT_HI  = "#a5b3ff"
GREEN      = "#7ee8a0"
GREEN_HI   = "#9ff0b9"
RED        = "#ff8a9e"
RED_HI     = "#ffa3b3"
YELLOW     = "#f0d87e"
NEUTRAL    = "#2a2a40"
NEUTRAL_HI = "#37374f"
DISABLED   = "#232336"
DISABLED_FG = "#4c4c66"
INPUT_BG   = "#0d0d16"
DARK_TEXT  = "#12121c"

FONT_H1   = ("Segoe UI Semibold", 18)
FONT_H2   = ("Segoe UI Semibold", 11)
FONT      = ("Segoe UI", 10)
FONT_BOLD = ("Segoe UI Semibold", 10)
FONT_SM   = ("Segoe UI", 9)
FONT_CAP  = ("Segoe UI", 8)
FONT_MONO = ("Consolas", 9)                   # replaced by Cascadia Mono when installed

SCALE = 1.0                                   # screen DPI / 96, set once the window exists


def px(n: float) -> int:
    """Scale a pixel size designed for 96 DPI to the actual screen."""
    return max(1, int(round(n * SCALE)))


def resource_path(rel: str) -> str:
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, rel)


# ─────────────────────────────────────────────────────────────────────────────
#  Formatting helpers
# ─────────────────────────────────────────────────────────────────────────────
def fmt_bytes(n: float) -> str:
    n = float(max(n, 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.2f} {unit}" if unit in ("GB", "TB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def fmt_speed(n: float) -> str:
    return fmt_bytes(n) + "/s"


def fmt_eta(seconds) -> str:
    if seconds is None:
        return "--"
    s = int(max(seconds, 0))
    if s >= 86400 * 99:
        return "--"
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m, sec = divmod(rem, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {sec:02d}s"
    return f"{sec}s"


def fmt_pct(p: float) -> str:
    """One decimal, rounded DOWN so 99.96 % never reads as a finished 100.0 %."""
    return f"{math.floor(max(p, 0) * 10) / 10:.1f}%"


def fit_text(font: tkfont.Font, text: str, max_px: int) -> str:
    """Shorten `text` with an ellipsis so it is at most max_px wide."""
    if max_px <= 12 or font.measure(text) <= max_px:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.measure(text[:mid] + "…") <= max_px:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…"


def _rounded_points(x1, y1, x2, y2, r):
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    return [
        x1 + r, y1,  x2 - r, y1,  x2, y1,  x2, y1 + r,
        x2, y2 - r,  x2, y2,  x2 - r, y2,  x1 + r, y2,
        x1, y2,  x1, y2 - r,  x1, y1 + r,  x1, y1,
    ]


# ─────────────────────────────────────────────────────────────────────────────
#  Look & feel: ttk dark theme, buttons, cards
# ─────────────────────────────────────────────────────────────────────────────
def setup_ttk(root: tk.Misc):
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=BG, foreground=FG, fieldbackground=INPUT_BG, bordercolor=BORDER,
                 lightcolor=BORDER, darkcolor=BORDER, troughcolor=BG_PANEL, focuscolor=BG, font=FONT)

    for name, bg in (("Dark", BG), ("Panel", BG_PANEL)):
        st.configure(f"{name}.TCheckbutton", background=bg, foreground=FG, focuscolor=bg,
                     indicatorbackground=INPUT_BG, indicatorforeground=DARK_TEXT,
                     bordercolor=BORDER, lightcolor=INPUT_BG,
                     darkcolor=INPUT_BG, indicatormargin=(0, 0, px(8), 0), padding=px(2))
        st.map(f"{name}.TCheckbutton",
               background=[("active", bg)],
               # the tick is dark, so a ticked box needs a bright fill or it cannot be seen
               indicatorbackground=[("selected", ACCENT), ("pressed", ACCENT_HI), ("active", NEUTRAL_HI)],
               foreground=[("disabled", DISABLED_FG)])

    # slim, arrow-less scrollbars
    st.layout("Dark.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    st.configure("Dark.Vertical.TScrollbar", background=NEUTRAL_HI, troughcolor=BG_PANEL,
                 bordercolor=BG_PANEL, lightcolor=NEUTRAL_HI, darkcolor=NEUTRAL_HI,
                 gripcount=0, width=px(11))
    st.map("Dark.Vertical.TScrollbar",
           background=[("disabled", BG_PANEL), ("active", ACCENT), ("pressed", ACCENT_HI)],
           lightcolor=[("disabled", BG_PANEL), ("active", ACCENT)],
           darkcolor=[("disabled", BG_PANEL), ("active", ACCENT)],
           bordercolor=[("disabled", BG_PANEL)])

    st.configure("Dark.TSpinbox", fieldbackground=INPUT_BG, foreground=FG, background=NEUTRAL,
                 arrowcolor=FG, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                 insertcolor=FG, padding=(px(6), px(4)), arrowsize=px(13))
    st.map("Dark.TSpinbox", bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)],
           darkcolor=[("focus", ACCENT)], background=[("active", NEUTRAL_HI)])
    st.configure("Dark.TCombobox", fieldbackground=INPUT_BG, foreground=FG, background=NEUTRAL,
                 arrowcolor=FG, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                 selectbackground=INPUT_BG, selectforeground=FG, padding=(px(6), px(4)), arrowsize=px(14))
    st.map("Dark.TCombobox", fieldbackground=[("readonly", INPUT_BG)], foreground=[("readonly", FG)],
           selectbackground=[("readonly", INPUT_BG)], selectforeground=[("readonly", FG)],
           bordercolor=[("focus", ACCENT)], background=[("active", NEUTRAL_HI)])
    root.option_add("*TCombobox*Listbox.background", BG_PANEL)
    root.option_add("*TCombobox*Listbox.foreground", FG)
    root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
    root.option_add("*TCombobox*Listbox.selectForeground", DARK_TEXT)
    root.option_add("*TCombobox*Listbox.font", FONT)

    st.configure("Dark.Treeview", background=BG_PANEL, fieldbackground=BG_PANEL, foreground=FG,
                 bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, rowheight=px(26), font=FONT)
    st.configure("Dark.Treeview.Heading", background=NEUTRAL, foreground=FG_DIM, relief="flat",
                 bordercolor=BORDER, font=FONT_CAP, padding=(px(6), px(5)))
    st.map("Dark.Treeview", background=[("selected", NEUTRAL_HI)], foreground=[("selected", FG)])
    st.map("Dark.Treeview.Heading", background=[("active", NEUTRAL_HI)])


class RoundButton(tk.Canvas):
    """Pill-shaped button with hover, focus ring and disabled state."""

    def __init__(self, master, text, command=None, bg_color=NEUTRAL, hover=NEUTRAL_HI, fg=FG,
                 width=110, height=34, radius=10, font=FONT_BOLD, state="normal", canvas_bg=BG):
        self.w, self.h = px(width), px(height)
        super().__init__(master, width=self.w, height=self.h, bg=canvas_bg,
                         highlightthickness=0, takefocus=1)
        self.command = command
        self.bg_color, self.hover_col, self.fg_color = bg_color, hover, fg
        self.text, self.font, self.radius = text, font, px(radius)
        self.state = state
        self._hover = False
        self._focus = False
        self._render()
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<Button-1>", self._click)
        self.bind("<FocusIn>", lambda e: self._set_focus(True))
        self.bind("<FocusOut>", lambda e: self._set_focus(False))
        self.bind("<space>", self._click)
        self.bind("<Return>", self._click)

    def _set_hover(self, v):
        self._hover = v
        self._render()

    def _set_focus(self, v):
        self._focus = v
        self._render()

    def _render(self):
        self.delete("all")
        disabled = self.state == "disabled"
        fill = DISABLED if disabled else (self.hover_col if self._hover else self.bg_color)
        textcol = DISABLED_FG if disabled else self.fg_color
        outline = ACCENT_HI if (self._focus and not disabled) else ""
        self.create_polygon(_rounded_points(1, 1, self.w - 1, self.h - 1, self.radius),
                            smooth=True, fill=fill, outline=outline, width=px(1) if outline else 0)
        self.create_text(self.w // 2, self.h // 2, text=self.text, fill=textcol, font=self.font)
        self.configure(cursor="arrow" if disabled else "hand2")

    def _click(self, _e=None):
        if self.state != "disabled" and self.command:
            self.command()

    def set_state(self, state):
        if state != self.state:
            self.state = state
            self._render()

    def set_text(self, text):
        if text != self.text:
            self.text = text
            self._render()


def make_card(parent, accent_strip=False, bg=BG_PANEL):
    outer = tk.Frame(parent, bg=BORDER)
    inner = tk.Frame(outer, bg=bg)
    if accent_strip:
        tk.Frame(inner, bg=ACCENT, height=px(3)).pack(fill="x", side="top")
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    return outer, inner


def flat_entry(parent, var=None, **kw):
    return tk.Entry(parent, textvariable=var, font=FONT, bg=INPUT_BG, fg=FG, insertbackground=FG,
                    relief="flat", highlightthickness=1, highlightbackground=BORDER,
                    highlightcolor=ACCENT, disabledbackground=INPUT_BG, disabledforeground=FG_DIM,
                    readonlybackground=INPUT_BG, **kw)


def autohide(scrollbar: ttk.Scrollbar):
    """yscrollcommand that greys the scrollbar out while everything already fits."""
    def set_(lo, hi):
        scrollbar.set(lo, hi)
        scrollbar.state(["disabled"] if (float(lo) <= 0.0 and float(hi) >= 1.0) else ["!disabled"])
    return set_


def add_placeholder(entry: tk.Entry, var: tk.StringVar, text: str):
    """Dim hint text shown inside an empty, unfocused entry (the variable itself stays empty)."""
    hint = tk.Label(entry, text=text, font=FONT, bg=INPUT_BG, fg="#5c5c78", anchor="w", cursor="xterm")

    def refresh(*_):
        try:
            focused = entry.focus_get() is entry
        except (KeyError, tk.TclError):
            focused = False
        if var.get() or focused:
            hint.place_forget()
        else:
            hint.place(x=px(5), rely=0.5, anchor="w")

    var.trace_add("write", refresh)
    entry.bind("<FocusIn>", lambda e: hint.place_forget(), add="+")
    entry.bind("<FocusOut>", lambda e: entry.after(10, refresh), add="+")
    hint.bind("<Button-1>", lambda e: entry.focus_set())
    refresh()


def dark_menu(master) -> tk.Menu:
    return tk.Menu(master, tearoff=0, bg=BG_PANEL, fg=FG, activebackground=ACCENT,
                   activeforeground=DARK_TEXT, disabledforeground=DISABLED_FG, bd=0,
                   relief="flat", font=FONT, selectcolor=ACCENT, activeborderwidth=0)


# ─────────────────────────────────────────────────────────────────────────────
#  Dialogs
# ─────────────────────────────────────────────────────────────────────────────
class Dialog(tk.Toplevel):
    """Dark, centred pop-up window.  Build into self.body, then call present()."""

    def __init__(self, app, title, resizable=False):
        super().__init__(app)
        self.app = app
        self.withdraw()
        self.title(title)
        self.configure(bg=BG)
        self.resizable(resizable, resizable)
        self.transient(app)
        self.result = None
        self.bind("<Escape>", lambda e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.body = tk.Frame(self, bg=BG)
        self.body.pack(fill="both", expand=True, padx=px(22), pady=px(18))

    def present(self, modal=True, width=None, height=None):
        self.update_idletasks()
        w = width or self.winfo_reqwidth()
        h = height or self.winfo_reqheight()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(w, sw - px(40)), min(h, sh - px(80))
        if self.app.state() == "normal" and self.app.winfo_viewable():
            x = self.app.winfo_rootx() + (self.app.winfo_width() - w) // 2
            y = self.app.winfo_rooty() + (self.app.winfo_height() - h) // 3
        else:
            x, y = (sw - w) // 2, (sh - h) // 3
        x, y = max(0, min(x, sw - w)), max(0, min(y, sh - h - px(40)))
        self.geometry(f"{w}x{h}+{x}+{y}")
        win.apply_dark_titlebar(win.toplevel_hwnd(self), BG, FG)
        self.deiconify()
        self.lift()
        self.focus_set()
        if modal:
            self._grab()

    def _grab(self, tries=0):
        """Make the dialog modal as soon as Windows has actually shown it (never block waiting for that)."""
        try:
            self.grab_set()
        except tk.TclError:
            if tries < 40 and self.winfo_exists():
                self.after(25, lambda: self._grab(tries + 1))

    def close(self, result=None):
        self.result = result
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()


def ask_choice(app, title, message, buttons, detail="", checkbox=None):
    """Modal question.  buttons = [(key, label, kind)], kind: primary | neutral | danger.
    Returns (key, checkbox_ticked); closing the window gives ("cancel", ...)."""
    d = Dialog(app, title)
    tk.Label(d.body, text=message, font=FONT_H2, bg=BG, fg=FG, justify="left", anchor="w",
             wraplength=px(440)).pack(fill="x")
    if detail:
        tk.Label(d.body, text=detail, font=FONT, bg=BG, fg=FG_DIM, justify="left", anchor="w",
                 wraplength=px(440)).pack(fill="x", pady=(px(8), 0))
    ticked = tk.BooleanVar(value=False)
    if checkbox:
        ttk.Checkbutton(d.body, text=checkbox, variable=ticked, style="Dark.TCheckbutton")\
            .pack(anchor="w", pady=(px(14), 0))
    row = tk.Frame(d.body, bg=BG)
    row.pack(fill="x", pady=(px(20), 0))
    look = {"primary": (ACCENT, ACCENT_HI, DARK_TEXT), "neutral": (NEUTRAL, NEUTRAL_HI, FG),
            "danger": (RED, RED_HI, DARK_TEXT)}
    for key, label, kind in reversed(buttons):
        bgc, hov, fgc = look[kind]
        RoundButton(row, label, command=lambda k=key: d.close(k), bg_color=bgc, hover=hov, fg=fgc,
                    width=max(90, 9 * len(label) + 30), height=34).pack(side="right", padx=(px(8), 0))
    d.present()
    d.wait_window(d)
    return (d.result or "cancel"), bool(ticked.get())


class SettingsDialog(Dialog):
    def __init__(self, app):
        super().__init__(app, "Settings")
        s = app.settings
        self.v = {
            "max_down_kbps": tk.StringVar(value=str(s["max_down_kbps"])),
            "max_up_kbps": tk.StringVar(value=str(s["max_up_kbps"])),
            "max_connections": tk.StringVar(value=str(s["max_connections"])),
            "max_connections_per_torrent": tk.StringVar(value=str(s["max_connections_per_torrent"])),
            "listen_port": tk.StringVar(value=str(s["listen_port"])),
            "min_free_gb": tk.StringVar(value=f"{s['min_free_gb']:g}"),
            "download_dir": tk.StringVar(value=s["download_dir"]),
            "stop_seeding_when_done": tk.BooleanVar(value=s["stop_seeding_when_done"]),
            "notify_on_complete": tk.BooleanVar(value=s["notify_on_complete"]),
            "watch_clipboard": tk.BooleanVar(value=s["watch_clipboard"]),
        }
        self.close_labels = {"ask": "Ask me", "tray": "Keep running in the tray", "quit": "Quit the app"}
        self.close_var = tk.StringVar(value=self.close_labels[s["close_action"]])

        # Bottom bar first, so Save / Cancel can never be pushed off a small screen.
        row = tk.Frame(self.body, bg=BG)
        row.pack(side="bottom", fill="x", pady=(px(8), 0))
        RoundButton(row, "Save", command=self._save, bg_color=ACCENT, hover=ACCENT_HI, fg=DARK_TEXT,
                    width=100, height=34).pack(side="right")
        RoundButton(row, "Cancel", command=self.close, width=100, height=34).pack(side="right", padx=px(8))
        self.error = tk.Label(row, text="", font=FONT_SM, bg=BG, fg=RED, anchor="w", width=1)
        self.error.pack(side="left", fill="x", expand=True)

        cols = tk.Frame(self.body, bg=BG)
        cols.pack(fill="x")
        cols.columnconfigure((0, 1), weight=1, uniform="col")
        left, right = tk.Frame(cols, bg=BG), tk.Frame(cols, bg=BG)
        left.grid(row=0, column=0, sticky="new", padx=(0, px(8)))
        right.grid(row=0, column=1, sticky="new", padx=(px(8), 0))

        self._section(left, "SPEED LIMITS", [
            ("Download limit", self._spin("max_down_kbps", 0, 100_000_000, 256), "KB/s  (0 = no limit)"),
            ("Upload limit", self._spin("max_up_kbps", 0, 100_000_000, 64), "KB/s  (0 = no limit)"),
        ])
        self._section(left, "CONNECTIONS", [
            ("Total connections", self._spin("max_connections", 10, 20_000, 10), ""),
            ("Per torrent", self._spin("max_connections_per_torrent", 2, 5_000, 10), ""),
            ("Incoming port", self._spin("listen_port", 0, 65_535, 1), "(0 = random)"),
        ])
        self._section(right, "DOWNLOADS", [
            ("Default folder", self._folder_row(), ""),
            ("Pause below", self._spin("min_free_gb", 0, 1_000_000, 1), "GB free  (0 = never)"),
            (None, self._check("stop_seeding_when_done", "Stop sharing when a download finishes"), ""),
        ])
        self._section(right, "APP", [
            ("When I close the window", self._close_combo(), ""),
            (None, self._check("notify_on_complete", "Notify me when a download finishes"), ""),
            (None, self._check("watch_clipboard", "Pick up magnet links from the clipboard"), ""),
        ])
        self._magnet_section()
        self._storage_section()
        self.present()

    # ── building blocks ──────────────────────────────────────────────────
    def _section(self, parent, title, rows):
        tk.Label(parent, text=title, font=FONT_CAP, bg=BG, fg=FG_DIM).pack(anchor="w", pady=(px(10), px(4)))
        outer, card = make_card(parent)
        outer.pack(fill="x")
        card.columnconfigure(1, weight=1)
        for r, (label, builder, unit) in enumerate(rows):
            if label is None:                                   # full-width row (check boxes)
                cell = tk.Frame(card, bg=BG_PANEL)
                cell.grid(row=r, column=0, columnspan=2, sticky="ew", padx=px(14), pady=px(4))
            else:
                tk.Label(card, text=label, font=FONT, bg=BG_PANEL, fg=FG, anchor="w")\
                    .grid(row=r, column=0, sticky="w", padx=(px(14), px(10)), pady=px(4))
                cell = tk.Frame(card, bg=BG_PANEL)
                cell.grid(row=r, column=1, sticky="ew", padx=(0, px(14)), pady=px(4))
            builder(cell)
            if unit:
                tk.Label(cell, text=unit, font=FONT_SM, bg=BG_PANEL, fg=FG_DIM).pack(side="left", padx=(px(8), 0))

    def _spin(self, key, lo, hi, step):
        def build(cell):
            ttk.Spinbox(cell, from_=lo, to=hi, increment=step, textvariable=self.v[key], width=11,
                        style="Dark.TSpinbox").pack(side="left")
        return build

    def _check(self, key, text):
        def build(cell):
            ttk.Checkbutton(cell, text=text, variable=self.v[key], style="Panel.TCheckbutton").pack(anchor="w")
        return build

    def _folder_row(self):
        def build(cell):
            flat_entry(cell, self.v["download_dir"]).pack(side="left", fill="x", expand=True, ipady=px(4))
            RoundButton(cell, "Browse…", command=self._browse, width=84, height=28, radius=8,
                        font=FONT_CAP, canvas_bg=BG_PANEL).pack(side="left", padx=(px(8), 0))
        return build

    def _close_combo(self):
        def build(cell):
            ttk.Combobox(cell, values=list(self.close_labels.values()), textvariable=self.close_var,
                         state="readonly", width=24, style="Dark.TCombobox").pack(side="left")
        return build

    def _browse(self):
        p = filedialog.askdirectory(parent=self, title="Default download folder",
                                    initialdir=self.v["download_dir"].get() or None)
        if p:
            self.v["download_dir"].set(os.path.normpath(p))

    def _magnet_section(self):
        tk.Label(self.body, text="MAGNET LINKS ON WEB PAGES", font=FONT_CAP, bg=BG, fg=FG_DIM)\
            .pack(anchor="w", pady=(px(10), px(4)))
        outer, card = make_card(self.body)
        outer.pack(fill="x")
        btns = tk.Frame(card, bg=BG_PANEL)
        btns.pack(side="right", padx=px(14), pady=px(10))
        self.mag_btn = RoundButton(btns, "", command=self._toggle_magnet, width=210, height=30, radius=8,
                                   font=FONT_SM, canvas_bg=BG_PANEL, bg_color=ACCENT, hover=ACCENT_HI,
                                   fg=DARK_TEXT)
        self.mag_btn.pack(pady=(0, px(6)))
        RoundButton(btns, "Windows default apps…", command=win.open_default_apps_settings, width=210,
                    height=30, radius=8, font=FONT_SM, canvas_bg=BG_PANEL).pack()
        self.mag_msg = tk.Label(card, text="", font=FONT_SM, bg=BG_PANEL, fg=FG, justify="left",
                                anchor="w", wraplength=px(480))
        self.mag_msg.pack(side="left", fill="both", expand=True, padx=px(14), pady=px(10))
        self._refresh_magnet()

    @staticmethod
    def _magnet_state():
        """-> (registered_command or None, registered_for_this_copy)"""
        cmd = win.magnet_handler_command()
        return cmd, cmd is not None and cmd.strip().lower() == win.open_command().strip().lower()

    def _refresh_magnet(self):
        cmd, mine = self._magnet_state()
        default = win.windows_default_magnet_app()
        remove_hint = "  Remove it here before you delete or move the app."
        if cmd is None:
            msg = ("Let links that start with “magnet:” on web pages open in this app. This adds one entry to "
                   "your Windows user settings (nothing else); you can remove it here again. "
                   "Nothing is changed until you click.")
            label = "Use for magnet links"
        elif not mine:
            parts = cmd.split('"')
            other = parts[1] if len(parts) >= 3 else cmd              # '"C:\path\app.exe" "%1"' -> the path
            msg = ("Windows is set up to open magnet links with a different copy of this app:\n"
                   + other + "\nClick the button to use this copy instead.")
            label = "Use this copy for magnet links"
        elif default == win.PROGID:
            msg = ("✓ Magnet Downloader is Windows' default app for magnet links: clicking one in your browser "
                   "opens it here." + remove_hint)
            label = "Stop using for magnet links"
        else:
            msg = ("Magnet Downloader is registered. To make it the default, open Windows' Default apps, "
                   "search for “magnet” and choose Magnet Downloader." +
                   (f"  (Currently: {default})" if default else "") + remove_hint)
            label = "Stop using for magnet links"
        self.mag_msg.configure(text=msg)
        self.mag_btn.set_text(label)

    def _toggle_magnet(self):
        try:
            cmd, mine = self._magnet_state()
            if cmd is not None and mine:
                win.unregister_magnet_handler()
            else:                                           # not registered yet, or pointing at another copy
                exe = win.launch_command()[0]
                win.register_magnet_handler(win.open_command(), icon=exe)
        except Exception as e:
            self.error.configure(text=f"Could not change the registration: {e}")
        self._refresh_magnet()

    def _storage_section(self):
        home = Path(self.app.home)
        if eng.is_portable(home):
            msg = ("Portable: everything this app saves (download list, progress, settings, log) is kept in "
                   "the folder below, next to the app. Move or copy the app together with that folder; delete "
                   "both and nothing is left on this PC.")
        elif getattr(sys, "frozen", False) and os.environ.get("MAGNET_DOWNLOADER_HOME") is None:
            msg = ("The folder next to this app is read-only, so your download list and settings are kept "
                   "in your Windows user profile instead:")
        else:
            msg = "Your download list, progress and settings are kept in:"
        tk.Label(self.body, text="WHERE YOUR DATA IS KEPT", font=FONT_CAP, bg=BG, fg=FG_DIM)\
            .pack(anchor="w", pady=(px(10), px(4)))
        outer, card = make_card(self.body)
        outer.pack(fill="x")
        RoundButton(card, "Open folder", command=lambda: self._open_home(home), width=110, height=30, radius=8,
                    font=FONT_SM, canvas_bg=BG_PANEL).pack(side="right", padx=px(14), pady=px(10))
        text = tk.Frame(card, bg=BG_PANEL)
        text.pack(side="left", fill="both", expand=True, padx=px(14), pady=px(10))
        tk.Label(text, text=msg, font=FONT_SM, bg=BG_PANEL, fg=FG, justify="left", anchor="w",
                 wraplength=px(640)).pack(fill="x")
        self.home_lbl = tk.Label(text, text=str(home), font=FONT_SM, bg=BG_PANEL, fg=FG_DIM,
                                 justify="left", anchor="w", wraplength=px(640))
        self.home_lbl.pack(fill="x", pady=(px(4), 0))

    def _open_home(self, home):
        try:
            os.startfile(str(home))
        except OSError as e:
            self.error.configure(text=f"Could not open the folder: {e}")

    # ── save ─────────────────────────────────────────────────────────────
    def _save(self):
        new = {}
        try:
            for key in ("max_down_kbps", "max_up_kbps", "max_connections", "max_connections_per_torrent",
                        "listen_port"):
                new[key] = int(float(self.v[key].get().strip() or "0"))
            new["min_free_gb"] = float(self.v["min_free_gb"].get().strip() or "0")
        except ValueError:
            self.error.configure(text="Please enter plain numbers in the number fields.")
            return
        if new["max_connections"] < 10 or new["max_connections_per_torrent"] < 2:
            self.error.configure(text="Connections: use at least 10 in total and 2 per torrent.")
            return
        folder = self.v["download_dir"].get().strip()
        if not folder:
            self.error.configure(text="Please choose a default download folder.")
            return
        new["download_dir"] = os.path.normpath(folder)
        for key in ("stop_seeding_when_done", "notify_on_complete", "watch_clipboard"):
            new[key] = bool(self.v[key].get())
        reverse = {v: k for k, v in self.close_labels.items()}
        new["close_action"] = reverse.get(self.close_var.get(), "ask")
        self.app.apply_settings(new)
        self.close(True)


class FilesDialog(Dialog):
    """Pick which files of a torrent to download (and watch their progress)."""

    def __init__(self, app, tid, title):
        super().__init__(app, "Choose files", resizable=True)
        self.tid = tid
        self.selected: dict[int, bool] = {}
        self.original: dict[int, bool] = {}
        self.rows: dict[int, dict] = {}
        self._strip = 0
        self._after = None
        # Bottom rows are packed first so they stay visible however small the window gets.
        row = tk.Frame(self.body, bg=BG)
        row.pack(side="bottom", fill="x", pady=(px(10), 0))
        for text, fn in (("Select all", lambda: self._set_all(True)), ("Select none", lambda: self._set_all(False)),
                         ("Videos only", self._videos_only)):
            RoundButton(row, text, command=fn, width=100, height=30, radius=8, font=FONT_SM).pack(side="left", padx=(0, px(8)))
        RoundButton(row, "Close", command=self.close, width=90, height=30, radius=8, font=FONT_SM)\
            .pack(side="right")
        self.apply_btn = RoundButton(row, "Apply", command=self._apply, bg_color=ACCENT, hover=ACCENT_HI,
                                     fg=DARK_TEXT, width=90, height=30, radius=8, font=FONT_SM)
        self.apply_btn.pack(side="right", padx=px(8))
        self.summary = tk.Label(self.body, text="", font=FONT_SM, bg=BG, fg=FG_DIM, anchor="w")
        self.summary.pack(side="bottom", fill="x", pady=(px(8), 0))

        tk.Label(self.body, text=title, font=FONT_H2, bg=BG, fg=FG, anchor="w").pack(fill="x")
        self.hint = tk.Label(self.body, text="Waiting for the file list…", font=FONT_SM, bg=BG, fg=FG_DIM, anchor="w")
        self.hint.pack(fill="x", pady=(px(2), px(8)))

        frame = tk.Frame(self.body, bg=BORDER)
        frame.pack(fill="both", expand=True)
        inner = tk.Frame(frame, bg=BG_PANEL)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        cols = ("sel", "name", "size", "done")
        self.tree = ttk.Treeview(inner, columns=cols, show="headings", style="Dark.Treeview",
                                 selectmode="extended", height=6)
        for c, text, w, anchor, stretch in (("sel", "", 44, "center", False), ("name", "File", 380, "w", True),
                                            ("size", "Size", 90, "e", False), ("done", "Done", 64, "e", False)):
            self.tree.heading(c, text=text, anchor="w" if c == "name" else anchor)
            self.tree.column(c, width=px(w), minwidth=px(w if not stretch else 120), anchor=anchor, stretch=stretch)
        self.tree.tag_configure("off", foreground=DISABLED_FG)
        sb = ttk.Scrollbar(inner, orient="vertical", command=self.tree.yview, style="Dark.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=autohide(sb))
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<Double-1>", self._on_double)
        self.tree.bind("<space>", self._on_space)
        self.present(modal=False, width=px(700), height=px(520))
        self.minsize(px(520), px(360))
        self._poll()

    def _poll(self):
        if not self.winfo_exists():
            return
        self.app.manager.get_files(self.tid)
        self._after = self.after(2000, self._poll)

    def close(self, result=None):
        if self._after:
            try:
                self.after_cancel(self._after)
            except Exception:
                pass
        self.app._files_dialogs.pop(self.tid, None)
        super().close(result)

    # ── data from the engine ─────────────────────────────────────────────
    def update_files(self, files):
        if files is None:
            self.hint.configure(text="Waiting for the file list… (the torrent has not delivered it yet)")
            return
        if not self.rows:                                     # first load
            paths = [f["path"].replace("\\", "/") for f in files]
            firsts = {p.split("/", 1)[0] for p in paths}
            self._strip = 1 if (len(firsts) == 1 and all("/" in p for p in paths)) else 0
            for f in files:
                self.selected[f["index"]] = self.original[f["index"]] = f["priority"] > 0
                self.tree.insert("", "end", iid=str(f["index"]), values=("", "", "", ""))
            self.hint.configure(text="Tick the files you want. Un-ticked files are skipped; you can change this at any time.")
        for f in files:
            self.rows[f["index"]] = f
            self._paint(f["index"])
        self._summary()

    def _paint(self, idx):
        f = self.rows[idx]
        name = f["path"].replace("\\", "/")
        if self._strip:
            name = name.split("/", 1)[1]
        pct = f"{min(100, f['done'] * 100 // f['size'])}%" if f["size"] else "–"
        on = self.selected[idx]
        self.tree.item(str(idx), values=("✔" if on else "☐", name, fmt_bytes(f["size"]), pct),
                       tags=() if on else ("off",))

    def _summary(self):
        chosen = [i for i, on in self.selected.items() if on]
        total = sum(self.rows[i]["size"] for i in chosen if i in self.rows)
        self.summary.configure(text=f"{len(chosen)} of {len(self.selected)} files selected  ·  {fmt_bytes(total)}")

    # ── interaction ──────────────────────────────────────────────────────
    def _toggle(self, idx):
        self.selected[idx] = not self.selected[idx]
        self._paint(idx)
        self._summary()

    def _on_click(self, e):
        if self.tree.identify_region(e.x, e.y) == "cell" and self.tree.identify_column(e.x) == "#1":
            iid = self.tree.identify_row(e.y)
            if iid:
                self._toggle(int(iid))
                return "break"

    def _on_double(self, e):
        iid = self.tree.identify_row(e.y)
        if iid and self.tree.identify_column(e.x) != "#1":
            self._toggle(int(iid))

    def _on_space(self, _e):
        for iid in self.tree.selection():
            self._toggle(int(iid))
        return "break"

    def _set_all(self, on):
        for i in self.selected:
            self.selected[i] = on
            if i in self.rows:
                self._paint(i)
        self._summary()

    def _videos_only(self):
        for i in self.selected:
            self.selected[i] = bool(i in self.rows and self.rows[i]["path"].lower().endswith(eng.VIDEO_EXTS))
            if i in self.rows:
                self._paint(i)
        self._summary()

    def _apply(self):
        if not self.selected:
            return
        if not any(self.selected.values()):
            self.hint.configure(text="Select at least one file (or remove the torrent instead).", fg=RED)
            return
        changes = {i: (4 if on else 0) for i, on in self.selected.items() if on != self.original.get(i)}
        self.hint.configure(fg=FG_DIM)
        if changes:
            self.app.manager.set_priorities(self.tid, changes)
            self.original = dict(self.selected)
            self.hint.configure(text="Saved. The change takes effect immediately.")
        else:
            self.hint.configure(text="Nothing changed.")


class StreamPicker(Dialog):
    """A torrent with several videos (a season, say): which one should be streamed?"""

    def __init__(self, app, tid, title, videos):
        super().__init__(app, "Which video?", resizable=True)
        self.tid = tid
        row = tk.Frame(self.body, bg=BG)
        row.pack(side="bottom", fill="x", pady=(px(12), 0))
        RoundButton(row, "Cancel", command=self.close, width=90, height=32).pack(side="right")
        RoundButton(row, "▶  Stream", command=self._pick, bg_color=GREEN, hover=GREEN_HI, fg=DARK_TEXT,
                    width=110, height=32).pack(side="right", padx=(0, px(8)))
        tk.Label(self.body, text=title, font=FONT_H2, bg=BG, fg=FG, anchor="w", width=1).pack(fill="x")
        tk.Label(self.body, text="This torrent has several videos. Pick the one you want to watch.",
                 font=FONT_SM, bg=BG, fg=FG_DIM, anchor="w", width=1).pack(fill="x", pady=(px(2), px(8)))

        frame = tk.Frame(self.body, bg=BORDER)
        frame.pack(fill="both", expand=True)
        inner = tk.Frame(frame, bg=BG_PANEL)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        self.tree = ttk.Treeview(inner, columns=("name", "size"), show="headings", style="Dark.Treeview",
                                 selectmode="browse", height=6)
        for c, text, w, anchor, stretch in (("name", "Video", 440, "w", True), ("size", "Size", 90, "e", False)):
            self.tree.heading(c, text=text, anchor=anchor)
            self.tree.column(c, width=px(w), minwidth=px(80), anchor=anchor, stretch=stretch)
        paths = [path.replace("\\", "/") for _, path, _ in videos]
        shared_folder = len({p.split("/", 1)[0] for p in paths}) == 1 and all("/" in p for p in paths)
        for (index, _, size), path in zip(videos, paths):
            name = path.split("/", 1)[1] if shared_folder else path
            self.tree.insert("", "end", iid=str(index), values=(name, fmt_bytes(size)))
        self.tree.selection_set(str(videos[0][0]))
        self.tree.focus(str(videos[0][0]))
        sb = ttk.Scrollbar(inner, orient="vertical", command=self.tree.yview, style="Dark.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=autohide(sb))
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.tree.identify_row(e.y) and self._pick())
        self.tree.bind("<Return>", lambda e: self._pick())
        self.present(modal=False, width=px(640), height=px(420))
        self.minsize(px(480), px(320))
        self.tree.focus_set()

    def _pick(self):
        chosen = self.tree.selection()
        if chosen:
            self.app.manager.stream_pick(self.tid, int(chosen[0]))
            self.close("picked")

    def close(self, result=None):
        self.app._pickers.pop(self.tid, None)
        if result is None:                              # closed without choosing: forget the stream
            self.app.manager.stop_stream(self.tid)
        super().close(result)


class LogDialog(Dialog):
    COLORS = {"debug": DISABLED_FG, "info": FG_DIM, "warn": YELLOW, "error": RED}

    def __init__(self, app):
        super().__init__(app, "Activity log", resizable=True)
        self.show_debug = tk.BooleanVar(value=False)
        row = tk.Frame(self.body, bg=BG)                       # packed first: always visible
        row.pack(side="bottom", fill="x", pady=(px(10), 0))
        ttk.Checkbutton(row, text="Show technical details", variable=self.show_debug, style="Dark.TCheckbutton",
                        command=self._reload).pack(side="left")
        RoundButton(row, "Close", command=self.close, width=90, height=30, radius=8, font=FONT_SM).pack(side="right")
        RoundButton(row, "Open log file", command=self._open_file, width=120, height=30, radius=8,
                    font=FONT_SM).pack(side="right", padx=px(8))

        outer = tk.Frame(self.body, bg=BORDER)
        outer.pack(fill="both", expand=True)
        inner = tk.Frame(outer, bg=INPUT_BG)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        self.text = tk.Text(inner, bg=INPUT_BG, fg=FG_DIM, font=app.mono_font, wrap="word", relief="flat",
                            padx=px(10), pady=px(8), highlightthickness=0, state="disabled", cursor="arrow",
                            height=8)
        sb = ttk.Scrollbar(inner, orient="vertical", command=self.text.yview, style="Dark.Vertical.TScrollbar")
        self.text.configure(yscrollcommand=autohide(sb))
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        for lvl, col in self.COLORS.items():
            self.text.tag_configure(lvl, foreground=col)
        self.present(modal=False, width=px(760), height=px(460))
        self.minsize(px(480), px(260))
        self._reload()

    def _reload(self):
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")
        for entry in self.app.log_entries:
            self.append(*entry)

    def append(self, stamp, level, text):
        if level == "debug" and not self.show_debug.get():
            return
        at_end = self.text.yview()[1] >= 0.999
        self.text.configure(state="normal")
        self.text.insert("end", f"{stamp}  {text}\n", level)
        self.text.configure(state="disabled")
        if at_end:
            self.text.see("end")

    def _open_file(self):
        p = self.app.home / "logs" / "app.log"
        if p.exists():
            os.startfile(str(p))

    def close(self, result=None):
        self.app._log_dialog = None
        super().close(result)


# ─────────────────────────────────────────────────────────────────────────────
#  Tray icon (optional - needs pystray + Pillow)
# ─────────────────────────────────────────────────────────────────────────────
class TrayIcon:
    """pystray runs its own thread, so every callback only drops a message on the queue."""

    def __init__(self, events: queue.Queue, image_path: str):
        self.events = events
        self.image_path = image_path
        self.icon = None

    def start(self) -> bool:
        if pystray is None:
            return False
        try:
            image = PILImage.open(self.image_path).convert("RGBA").resize((64, 64), PILImage.LANCZOS)
            put = lambda action: (lambda icon, item: self.events.put(("tray", action)))
            menu = pystray.Menu(
                pystray.MenuItem("Open Magnet Downloader", put("show"), default=True),
                pystray.MenuItem("Pause all", put("pause_all")),
                pystray.MenuItem("Resume all", put("resume_all")),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit", put("quit")))
            self.icon = pystray.Icon(APP_ID, image, APP_NAME, menu)
            self.icon.run_detached()
            return True
        except Exception:
            log.exception("tray icon unavailable")
            self.icon = None
            return False

    def notify(self, title, message):
        if self.icon is not None:
            try:
                self.icon.notify(message[:240], title[:60])
            except Exception:
                log.debug("tray notification failed", exc_info=True)

    def set_tooltip(self, text):
        if self.icon is not None:
            try:
                self.icon.title = text[:120]
            except Exception:
                pass

    def stop(self):
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
            self.icon = None


# ─────────────────────────────────────────────────────────────────────────────
#  One torrent = one card
# ─────────────────────────────────────────────────────────────────────────────
PHASE_LABEL = {
    "downloading": ("Downloading", ACCENT),
    "metadata":    ("Fetching file list", YELLOW),
    "checking":    ("Checking files", YELLOW),
    "seeding":     ("Completed · sharing", GREEN),
    "completed":   ("Completed", GREEN),
    "paused":      ("Paused", YELLOW),
    "disk":        ("Paused · low disk space", YELLOW),
    "error":       ("Problem", RED),
}
BAR_COLOR = {"downloading": ACCENT, "metadata": "#6a77c9", "checking": "#6a77c9", "seeding": GREEN,
             "completed": GREEN, "paused": "#6b6b85", "disk": "#6b6b85", "error": RED}


class TorrentRow(tk.Frame):
    def __init__(self, master, app, tid, info):
        super().__init__(master, bg=BG_PANEL, highlightthickness=1, highlightbackground=BORDER)
        self.app, self.tid = app, tid
        self.status: dict = {"phase": "checking", "paused": info.get("paused", False),
                             "finished": info.get("finished", False), "dest": info["dest"],
                             "name": info.get("name", ""), "temporary": info.get("temporary", False)}
        self.category = "completed" if info.get("finished") else "active"
        self._name_text = info.get("name") or "Fetching file list…"
        self._state_text = ""
        self._stats_text = ""
        self._state_color = FG_DIM
        self._bar_key = None
        self._build()
        self._bind_menu(self)
        self.update_idletasks()
        self._fit()

    @property
    def display_name(self):
        return self.status.get("name") or "this torrent"

    def _build(self):
        pad = px(14)
        top = tk.Frame(self, bg=BG_PANEL)
        top.pack(fill="x", padx=pad, pady=(px(12), px(2)))

        btns = tk.Frame(top, bg=BG_PANEL)                      # packed first so long names never push it off
        btns.pack(side="right")
        mk = lambda text, cmd, w, **kw: RoundButton(btns, text, command=cmd, width=w, height=28, radius=8,
                                                    font=FONT_CAP, canvas_bg=BG_PANEL, **kw)
        self.pause_btn = mk("Pause", lambda: self.app.toggle_pause(self.tid), 74)
        self.play_btn = mk("▶  Play", lambda: self.app.play(self.tid), 76, bg_color=ACCENT, hover=ACCENT_HI,
                           fg=DARK_TEXT)
        self.open_btn = mk("Folder", lambda: self.app.open_folder(self.tid), 64)
        self.remove_btn = mk("Remove", lambda: self.app.confirm_remove(self.tid), 74, bg_color=RED,
                             hover=RED_HI, fg=DARK_TEXT)
        self.more_btn = mk("•••", lambda: self.app.show_menu(self.tid, self.more_btn), 40)
        for b in (self.pause_btn, self.play_btn, self.open_btn, self.remove_btn, self.more_btn):
            b.pack(side="left", padx=(0, px(6)))
        self.more_btn.pack_configure(padx=0)

        self.name_lbl = tk.Label(top, text="", font=FONT_BOLD, bg=BG_PANEL, fg=FG, anchor="w", width=1)
        self.name_lbl.pack(side="left", fill="x", expand=True)

        self.state_lbl = tk.Label(self, text="", font=FONT_CAP, bg=BG_PANEL, fg=FG_DIM, anchor="w", width=1)
        self.state_lbl.pack(fill="x", padx=pad, pady=(0, px(6)))

        self.bar = tk.Canvas(self, height=px(16), bg=BG_PANEL, highlightthickness=0)
        self.bar.pack(fill="x", padx=pad, pady=(0, px(6)))
        self.bar.bind("<Configure>", lambda e: self._draw_bar(force=True))

        self.stats_lbl = tk.Label(self, text="", font=FONT_CAP, bg=BG_PANEL, fg=FG_DIM, anchor="w", width=1)
        self.stats_lbl.pack(fill="x", padx=pad, pady=(0, px(12)))

        self.name_lbl.bind("<Configure>", lambda e: self._fit())
        self.state_lbl.bind("<Configure>", lambda e: self._fit())
        self.stats_lbl.bind("<Configure>", lambda e: self._fit())

    def _bind_menu(self, w):
        if not isinstance(w, RoundButton):
            w.bind("<Button-3>", lambda e: self.app.show_menu(self.tid, None, e.x_root, e.y_root))
            for c in w.winfo_children():
                self._bind_menu(c)

    def _fit(self):
        for lbl, font, text in ((self.name_lbl, self.app.f_bold, self._name_text),
                                (self.state_lbl, self.app.f_cap, self._state_text),
                                (self.stats_lbl, self.app.f_cap, self._stats_text)):
            shown = fit_text(font, text, lbl.winfo_width() - px(4))
            if lbl.cget("text") != shown:
                lbl.configure(text=shown)
        self.state_lbl.configure(fg=self._state_color)

    # ── progress bar ─────────────────────────────────────────────────────
    def _draw_bar(self, force=False):
        pct = self.status.get("progress", 0.0)
        color = BAR_COLOR.get(self.status.get("phase"), ACCENT)
        w = self.bar.winfo_width()
        key = (fmt_pct(pct), color, w)
        if w < 10 or (key == self._bar_key and not force):
            return
        self._bar_key = key
        c, h = self.bar, px(16)
        c.delete("all")
        c.create_polygon(_rounded_points(0, 0, w, h, h / 2), smooth=True, fill=INPUT_BG, outline="")
        fill_w = max(h, int(w * pct / 100)) if pct > 0 else 0
        if fill_w:
            c.create_polygon(_rounded_points(0, 0, min(fill_w, w), h, h / 2), smooth=True, fill=color, outline="")
        c.create_text(w // 2, h // 2, text=fmt_pct(pct), font=("Segoe UI Semibold", 7),
                      fill=DARK_TEXT if (fill_w > w * 0.55 and color != "#6b6b85") else FG)

    # ── status updates ───────────────────────────────────────────────────
    def update_status(self, s: dict) -> bool:
        """Returns True if the card moved between the Downloading / Completed lists."""
        self.status = s
        phase = s["phase"]
        label, self._state_color = PHASE_LABEL.get(phase, (phase, FG_DIM))

        stream, temporary = s.get("stream"), bool(s.get("temporary"))
        if stream and phase not in ("error", "disk", "paused"):
            label, self._state_color = {
                "metadata":  ("Stream · fetching file list", YELLOW),
                "choosing":  ("Stream · pick a video", YELLOW),
                "buffering": (f"Buffering {int(stream['pct'] * 100)}%", YELLOW),
                "ready":     ("Streaming", GREEN),
            }[stream["state"]]

        name = s.get("name") or "Fetching file list…"
        parts = [label + (f" — {s['detail']}" if s.get("detail") else "")]
        if s.get("num_files", 0) > 1:
            parts.append(f"{s['num_files']} files")
        if s.get("total_bytes", 0) > 0:
            parts.append(fmt_bytes(s["total_bytes"]))
        parts.append("temporary, deleted after watching" if temporary else s["dest"])
        if s.get("sequential") and not temporary:
            parts.insert(1, "in order")
        self._name_text = name
        self._state_text = "  ·  ".join(parts)

        total = s.get("total_bytes", 0)
        done = fmt_bytes(s.get("done_bytes", 0))
        if phase == "downloading":
            bits = [f"↓ {fmt_speed(s['down_rate'])}", f"↑ {fmt_speed(s['up_rate'])}",
                    f"{done} / {fmt_bytes(total)}", f"ETA {fmt_eta(s['eta'])}",
                    f"Peers {s['peers']}  Seeds {s['seeds']}"]
        elif phase == "seeding":
            bits = [f"↑ {fmt_speed(s['up_rate'])}", fmt_bytes(total), f"Ratio {s['ratio']:.2f}", f"Peers {s['peers']}"]
        elif phase in ("metadata", "checking"):
            bits = [f"Peers {s['peers']}", f"↓ {fmt_speed(s['down_rate'])}"] if phase == "metadata" else \
                   ["Verifying the data already on disk…"]
        elif phase == "completed":
            bits = [fmt_bytes(total), f"Ratio {s['ratio']:.2f}"]
        else:
            bits = [f"{done} / {fmt_bytes(total)}"] if total else []
        if s.get("hash_fails"):
            bits.append(f"⚠ {s['hash_fails']} bad piece(s) re-downloaded")
        if s.get("free_gb") is not None and not s.get("finished"):
            bits.append(f"Free: {s['free_gb']:.1f} GB")
        self._stats_text = "   ·   ".join(bits)
        self._fit()
        self._draw_bar()

        if phase in ("paused", "completed", "disk"):
            self.pause_btn.set_text("Resume")
        elif phase == "error":
            self.pause_btn.set_text("Retry")
        else:
            self.pause_btn.set_text("Pause")
        if stream:
            playable = stream["state"] == "ready"
        else:
            playable = not temporary and bool(s.get("play_path")) and s.get("has_metadata") \
                and s.get("done_bytes", 0) > 0 and phase not in ("error", "metadata")
        self.play_btn.set_state("normal" if playable else "disabled")
        self.open_btn.set_state("disabled" if temporary else "normal")
        self.remove_btn.set_text("Stop" if temporary else "Remove")

        cat = "completed" if s.get("finished") and not temporary else "active"
        changed = cat != self.category
        self.category = cat
        return changed

    def flash(self):
        self.configure(highlightbackground=ACCENT)
        self.after(1400, lambda: self.winfo_exists() and self.configure(highlightbackground=BORDER))


# ─────────────────────────────────────────────────────────────────────────────
#  Main window
# ─────────────────────────────────────────────────────────────────────────────
class DownloaderApp(tk.Tk):
    FILTERS = (("all", "All"), ("active", "Downloading"), ("completed", "Completed"))

    def __init__(self, home, single=None, startup_items=(), overrides=None):
        super().__init__()
        global SCALE, FONT_MONO
        SCALE = max(1.0, self.winfo_fpixels("1i") / 96.0)
        self.withdraw()                                    # stay hidden until fully built (no flicker)
        self.home = Path(home)
        self.single = single
        self.startup_items = list(startup_items)
        self.settings = eng.Settings(self.home / "settings.json")
        if overrides:
            self.settings.update(overrides, save=False)

        self.title(APP_NAME)
        self.configure(bg=BG)
        families = set(tkfont.families(self))
        if "Cascadia Mono" in families:
            FONT_MONO = ("Cascadia Mono", 9)
        self.mono_font = FONT_MONO
        self.f_bold = tkfont.Font(self, font=FONT_BOLD)
        self.f_cap = tkfont.Font(self, font=FONT_CAP)
        setup_ttk(self)
        self._set_icons()

        self.events: queue.Queue = queue.Queue()
        self.manager = eng.TorrentManager(self.events, self.settings.as_dict(), self.home)
        self.tray = TrayIcon(self.events, resource_path(os.path.join("assets", "app.ico")))
        self.tray_ok = False

        self._rows: dict[str, TorrentRow] = {}
        self._order: list[str] = []
        self._filter = "all"
        self._layout_dirty = False
        self._scroll_to: str | None = None
        self._totals: dict = {}
        self._files_dialogs: dict[str, FilesDialog] = {}
        self._pickers: dict[str, StreamPicker] = {}
        self._streams: dict[str, tuple] = {}             # tid -> (video name, address) once ready
        self._players: dict[str, tuple] = {}             # tid -> (VLC process, when it was started)
        self._log_dialog: LogDialog | None = None
        self.log_entries: deque = deque(maxlen=3000)
        self._last_clip = ""
        self._hint_job = None
        self._quitting = False
        self._poll_job = None
        self._tray_hint_shown = False
        self._last_title = ""

        self.minsize(px(780), px(560))
        self._build_ui()
        self._relayout()                                   # shows the "no torrents yet" message
        self._restore_geometry()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<FocusIn>", self._on_focus_in)
        self.bind_all("<MouseWheel>", self._on_wheel)
        self.bind("<Control-o>", lambda e: self._pick_torrent_files())
        self.bind("<Control-comma>", lambda e: self.open_settings())
        self.bind("<Control-l>", lambda e: self.open_log())

        self.update_idletasks()
        win.apply_dark_titlebar(win.toplevel_hwnd(self), BG, FG)
        self.deiconify()
        self.after(50, self._start)

    # ── start-up / tear-down ─────────────────────────────────────────────
    def _set_icons(self):
        ico = resource_path(os.path.join("assets", "app.ico"))
        try:
            if os.path.exists(ico):
                self.iconbitmap(default=ico)
        except tk.TclError:
            pass
        self.logo = None
        png = resource_path(os.path.join("assets", "app.png"))
        if PILImageTk is not None and os.path.exists(png):
            try:
                size = px(46)
                self.logo = PILImageTk.PhotoImage(PILImage.open(png).convert("RGBA").resize((size, size), PILImage.LANCZOS))
            except Exception:
                self.logo = None

    def _start(self):
        self.manager.start()
        if self.single is not None:
            try:
                self.single.start_server(lambda msg: self.events.put(("external", msg)))
            except Exception:
                log.exception("could not start the single-instance server")
        self.tray_ok = self.tray.start()
        for item in self.startup_items:
            self._handle_external(item)
        self.after(200, self._poll)

    def report_callback_exception(self, exc, val, tb):
        log.error("UI error:\n%s", "".join(traceback.format_exception(exc, val, tb)))
        self.set_status("Something went wrong - details are in the log (Log → Open log file).", "error")

    # ── layout ───────────────────────────────────────────────────────────
    def _build_ui(self):
        PAD = px(20)

        # footer first so it always stays visible
        foot = tk.Frame(self, bg=BG)
        foot.pack(side="bottom", fill="x")
        tk.Frame(foot, bg=BORDER, height=1).pack(fill="x")
        fin = tk.Frame(foot, bg=BG)
        fin.pack(fill="x", padx=PAD, pady=(px(7), px(8)))
        self.totals_lbl = tk.Label(fin, text="", font=FONT_SM, bg=BG, fg=FG)
        self.totals_lbl.pack(side="right")
        self.status_lbl = tk.Label(fin, text="Starting…", font=FONT_SM, bg=BG, fg=FG_DIM, anchor="w", width=1)
        self.status_lbl.pack(side="left", fill="x", expand=True)

        # header
        header = tk.Frame(self, bg=BG)
        header.pack(fill="x", padx=PAD, pady=(PAD, px(2)))
        if self.logo is not None:
            tk.Label(header, image=self.logo, bg=BG).pack(side="left", padx=(0, px(12)))
        titles = tk.Frame(header, bg=BG)
        titles.pack(side="left")
        tk.Label(titles, text="Magnet Downloader", font=FONT_H1, bg=BG, fg=FG).pack(anchor="w")
        tk.Label(titles, text="Paste a magnet link, pick a folder. Downloads pick up where they left off.",
                 font=FONT, bg=BG, fg=FG_DIM).pack(anchor="w", pady=(1, 0))
        right = tk.Frame(header, bg=BG)
        right.pack(side="right")
        RoundButton(right, "Log", command=self.open_log, width=64, height=32, font=FONT_SM).pack(side="left", padx=(0, px(8)))
        RoundButton(right, "Settings", command=self.open_settings, width=90, height=32, font=FONT_SM).pack(side="left")
        tk.Frame(self, bg=BORDER, height=1).pack(fill="x", padx=PAD, pady=(px(12), 0))

        # input card
        outer, card = make_card(self, accent_strip=True)
        outer.pack(fill="x", padx=PAD, pady=(px(14), px(10)))
        tk.Label(card, text="MAGNET LINK", font=FONT_CAP, bg=BG_PANEL, fg=FG_DIM)\
            .pack(anchor="w", padx=px(18), pady=(px(12), px(4)))
        mrow = tk.Frame(card, bg=BG_PANEL)
        mrow.pack(fill="x", padx=px(18))
        RoundButton(mrow, "Add", command=self._add_from_entry, bg_color=ACCENT, hover=ACCENT_HI, fg=DARK_TEXT,
                    width=96, height=38, canvas_bg=BG_PANEL).pack(side="right", padx=(px(10), 0))
        RoundButton(mrow, "▶  Stream", command=self._stream_from_entry, bg_color=GREEN, hover=GREEN_HI,
                    fg=DARK_TEXT, width=110, height=38, canvas_bg=BG_PANEL).pack(side="right", padx=(px(10), 0))
        self.magnet_var = tk.StringVar()
        self.magnet_entry = flat_entry(mrow, self.magnet_var)
        self.magnet_entry.pack(side="left", fill="x", expand=True, ipady=px(8))
        self.magnet_entry.bind("<Return>", lambda e: self._add_from_entry())
        self.magnet_entry.bind("<Button-3>", self._entry_menu)
        add_placeholder(self.magnet_entry, self.magnet_var, "Paste a magnet link here  (magnet:?xt=urn:btih:…)")
        self.hint_lbl = tk.Label(card, text="", font=FONT_SM, bg=BG_PANEL, fg=FG_DIM, anchor="w", width=1)
        self.hint_lbl.pack(fill="x", padx=px(18), pady=(px(4), 0))

        tk.Label(card, text="SAVE TO", font=FONT_CAP, bg=BG_PANEL, fg=FG_DIM)\
            .pack(anchor="w", padx=px(18), pady=(px(6), px(4)))
        drow = tk.Frame(card, bg=BG_PANEL)
        drow.pack(fill="x", padx=px(18), pady=(0, px(16)))
        RoundButton(drow, "Open .torrent file…", command=self._pick_torrent_files, width=150, height=34,
                    canvas_bg=BG_PANEL).pack(side="right", padx=(px(8), 0))
        RoundButton(drow, "Browse…", command=self._browse_folder, width=92, height=34,
                    canvas_bg=BG_PANEL).pack(side="right", padx=(px(10), 0))
        self.dest_var = tk.StringVar(value=self.settings["download_dir"])
        self.dest_entry = flat_entry(drow, self.dest_var)
        self.dest_entry.pack(side="left", fill="x", expand=True, ipady=px(7))
        self.dest_var.trace_add("write", lambda *_: self.after_idle(lambda: self.dest_entry.xview_moveto(1.0)))
        self.after_idle(lambda: self.dest_entry.xview_moveto(1.0))      # long paths: show the end, not the start

        # filter bar
        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", padx=PAD + px(2), pady=(px(4), px(4)))
        self._tabs: dict[str, tuple] = {}
        for key, label in self.FILTERS:
            cell = tk.Frame(bar, bg=BG, cursor="hand2")
            lbl = tk.Label(cell, text=label, font=FONT_BOLD, bg=BG, fg=FG_DIM, cursor="hand2")
            lbl.pack(padx=px(10), pady=(px(3), px(3)))
            underline = tk.Frame(cell, bg=BG, height=px(2))
            underline.pack(fill="x")
            for w in (cell, lbl):
                w.bind("<Button-1>", lambda e, k=key: self._set_filter(k))
                w.bind("<Enter>", lambda e, k=key: self._tab_paint(k, hover=True))
                w.bind("<Leave>", lambda e, k=key: self._tab_paint(k))
            cell.pack(side="left", padx=(0, px(6)))
            self._tabs[key] = (lbl, underline, label)
        RoundButton(bar, "Resume all", command=lambda: self.manager.resume_all(), width=94, height=28, radius=8,
                    font=FONT_CAP).pack(side="right")
        RoundButton(bar, "Pause all", command=lambda: self.manager.pause_all(), width=84, height=28, radius=8,
                    font=FONT_CAP).pack(side="right", padx=(0, px(8)))
        self._tab_paint_all()

        # list
        list_outer = tk.Frame(self, bg=BORDER)
        list_outer.pack(fill="both", expand=True, padx=PAD, pady=(px(4), px(12)))
        list_inner = tk.Frame(list_outer, bg=BG_PANEL)
        list_inner.pack(fill="both", expand=True, padx=1, pady=1)
        self._list_canvas = tk.Canvas(list_inner, bg=BG_PANEL, highlightthickness=0, yscrollincrement=px(24))
        self._scrollbar = ttk.Scrollbar(list_inner, orient="vertical", command=self._list_canvas.yview,
                                        style="Dark.Vertical.TScrollbar")
        self._list_frame = tk.Frame(self._list_canvas, bg=BG_PANEL)
        self._list_frame.bind("<Configure>", lambda e: self._list_canvas.configure(
            scrollregion=self._list_canvas.bbox("all")))
        self._list_window = self._list_canvas.create_window((0, 0), window=self._list_frame, anchor="nw")
        self._list_canvas.bind("<Configure>", lambda e: self._list_canvas.itemconfig(self._list_window, width=e.width))
        self._list_canvas.configure(yscrollcommand=autohide(self._scrollbar))
        self._scrollbar.pack(side="right", fill="y")
        self._list_canvas.pack(side="left", fill="both", expand=True)
        self._empty_lbl = tk.Label(self._list_frame, text="", font=FONT, bg=BG_PANEL, fg=FG_DIM, justify="center")
        self._spacer = tk.Frame(self._list_frame, bg=BG_PANEL, height=px(8))

    # ── filter tabs ──────────────────────────────────────────────────────
    def _tab_paint(self, key, hover=False):
        lbl, underline, _ = self._tabs[key]
        selected = key == self._filter
        lbl.configure(fg=FG if (selected or hover) else FG_DIM)
        underline.configure(bg=ACCENT if selected else BG)

    def _tab_paint_all(self):
        for k in self._tabs:
            self._tab_paint(k)

    def _set_filter(self, key):
        self._filter = key
        self._tab_paint_all()
        self._relayout()

    def _update_counts(self):
        counts = {"all": len(self._rows),
                  "active": sum(1 for r in self._rows.values() if r.category == "active"),
                  "completed": sum(1 for r in self._rows.values() if r.category == "completed")}
        for key, (lbl, _, label) in self._tabs.items():
            lbl.configure(text=f"{label}  {counts[key]}" if counts[key] else label)

    def _relayout(self):
        self._layout_dirty = False
        for row in self._rows.values():
            row.pack_forget()
        self._empty_lbl.pack_forget()
        self._spacer.pack_forget()
        shown = 0
        for tid in self._order:
            row = self._rows.get(tid)
            if row is not None and (self._filter == "all" or row.category == self._filter):
                row.pack(fill="x", padx=px(8), pady=(px(8), 0))
                shown += 1
        if not shown:
            self._empty_lbl.configure(text=(
                "No torrents yet.\n\nPaste a magnet link above, then press Add to download it\n"
                "or Stream to watch it. You can also open a .torrent file."
                if not self._rows else "Nothing in this list."))
            self._empty_lbl.pack(pady=px(44))
        else:
            self._spacer.pack()                                                 # bottom breathing room
        self.update_idletasks()
        if self._scroll_to and self._scroll_to in self._rows:
            self._reveal(self._scroll_to)
        self._scroll_to = None

    def _reveal(self, tid):
        row = self._rows.get(tid)
        if row is None or not row.winfo_ismapped():
            return
        total = max(1, self._list_frame.winfo_height())
        self._list_canvas.yview_moveto(max(0.0, (row.winfo_y() - px(8)) / total))

    def _on_wheel(self, event):
        try:
            w = self.winfo_containing(event.x_root, event.y_root)
        except (KeyError, tk.TclError):
            return
        while w is not None and w is not self._list_canvas:
            w = getattr(w, "master", None)
        if w is None or self._list_frame.winfo_height() <= self._list_canvas.winfo_height():
            return
        self._list_canvas.yview_scroll(int(-event.delta / 120) * 2, "units")

    # ── geometry ─────────────────────────────────────────────────────────
    def _restore_geometry(self):
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h, x, y = min(px(960), sw - px(30)), min(px(800), sh - px(90)), None, None
        m = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", self.settings["window_geometry"] or "")
        if m:
            gw, gh, gx, gy = map(int, m.groups())
            if gw >= px(780) and gh >= px(560) and gx > -gw + 120 and gy >= 0 and gx < sw - 120 and gy < sh - 120:
                w, h, x, y = min(gw, sw), min(gh, sh), gx, gy
        if x is None:
            x, y = (sw - w) // 2, max(0, (sh - h) // 3)
        self.geometry(f"{w}x{h}+{x}+{y}")

    # ── status helpers ───────────────────────────────────────────────────
    def set_status(self, text, level="info"):
        color = {"warn": YELLOW, "error": RED}.get(level, FG_DIM)
        self.status_lbl.configure(text=text, fg=color)

    def _hint(self, text, kind="info", seconds=7):
        color = {"error": RED, "ok": GREEN}.get(kind, FG_DIM)
        self.hint_lbl.configure(text=text, fg=color)
        if self._hint_job:
            self.after_cancel(self._hint_job)
        self._hint_job = self.after(int(seconds * 1000), lambda: self.hint_lbl.configure(text=""))

    def _add_log(self, level, text):
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_entries.append((stamp, level, text))
        if self._log_dialog is not None:
            self._log_dialog.append(stamp, level, text)
        if level != "debug":
            self.set_status(text, level)

    # ── actions ──────────────────────────────────────────────────────────
    def _browse_folder(self):
        path = filedialog.askdirectory(parent=self, title="Select download folder", mustexist=True,
                                       initialdir=self.dest_var.get() or None)
        if path:
            self.dest_var.set(os.path.normpath(path))
            self.settings.update({"download_dir": self.dest_var.get()})

    def _dest(self):
        dest = self.dest_var.get().strip()
        if not dest:
            self._hint("Choose a folder to save the download in.", "error")
            return None
        self.settings.update({"download_dir": dest})
        return dest

    def _add_from_entry(self):
        text = self.magnet_var.get().strip()
        links = [t for t in re.split(r"\s+", text) if t.lower().startswith("magnet:")]
        if not links:
            self._hint("Paste a magnet link first (it starts with “magnet:”).", "error")
            return
        for uri in links:
            try:
                eng.parse_magnet(uri)
            except ValueError as e:
                self._hint(str(e), "error")
                return
        dest = self._dest()
        if dest is None:
            return
        for uri in links:
            self.manager.add_magnet(uri, dest)
            self._last_clip = uri
        self.magnet_var.set("")
        self._hint(f"Added {len(links)} magnet link(s)…" if len(links) > 1 else "Added - fetching the file list…", "ok")

    # ── streaming ────────────────────────────────────────────────────────
    def _stream_from_entry(self):
        links = [t for t in re.split(r"\s+", self.magnet_var.get().strip()) if t.lower().startswith("magnet:")]
        if not links:
            self._hint("Paste a magnet link first (it starts with “magnet:”).", "error")
            return
        if len(links) > 1:
            self._hint("Stream one magnet link at a time.", "error")
            return
        try:
            eng.parse_magnet(links[0])
        except ValueError as e:
            self._hint(str(e), "error")
            return
        if win.find_vlc() is None:
            self._need_vlc()
            return
        self.manager.stream_magnet(links[0])
        self._last_clip = links[0]
        self.magnet_var.set("")
        self._hint("Getting the video ready… VLC opens by itself once enough has buffered.", "ok", seconds=12)

    def _need_vlc(self):
        messagebox.showinfo(APP_NAME, "Streaming plays in VLC media player, which was not found on this PC.\n\n"
                                      "Install it from https://www.videolan.org and try again.", parent=self)

    def _open_player(self, tid):
        name, url = self._streams[tid]
        running = self._players.get(tid)
        if running is not None and running[0].poll() is None:
            self.set_status("That video is already open in VLC.")
            return
        vlc = win.find_vlc()
        if vlc is None:
            self._need_vlc()
            return
        try:
            self._players[tid] = (win.open_in_vlc(vlc, url, name), time.monotonic())
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Could not start VLC:\n{e}", parent=self)

    def _check_players(self):
        """Closing VLC ends the stream (and deletes its temporary files)."""
        for tid, (process, started) in list(self._players.items()):
            code = process.poll()
            if code is None:
                continue
            del self._players[tid]
            if code != 0 and time.monotonic() - started < 5:
                self.set_status("VLC closed straight away. Press Play on the stream to try again.", "error")
            else:
                self.manager.stop_stream(tid)

    def _close_players(self):
        for process, _ in self._players.values():
            if process.poll() is None:
                process.terminate()
        self._players.clear()

    def _ev_stream_choose(self, tid, name, videos):
        picker = self._pickers.get(tid)
        if picker is not None and picker.winfo_exists():
            picker.lift()
        else:
            self._pickers[tid] = StreamPicker(self, tid, name, videos)

    def _ev_stream_ready(self, tid, name, url):
        self._streams[tid] = (name, url)
        self._open_player(tid)

    def _ev_stream_failed(self, message):
        self._hint(message, "error", seconds=20)
        self._add_log("warn", message)

    def _ev_stream_ended(self, tid):
        self._streams.pop(tid, None)
        running = self._players.pop(tid, None)
        if running is not None and running[0].poll() is None:
            running[0].terminate()                       # we opened it, and its video is gone
        picker = self._pickers.get(tid)
        if picker is not None and picker.winfo_exists():
            picker.close("ended")

    def _pick_torrent_files(self):
        paths = filedialog.askopenfilenames(parent=self, title="Open .torrent file(s)",
                                            filetypes=[("Torrent files", "*.torrent"), ("All files", "*.*")])
        if not paths:
            return
        dest = self._dest()
        if dest is None:
            return
        for p in paths:
            self.manager.add_file(p, dest)

    def _entry_menu(self, event):
        m = dark_menu(self)
        e = self.magnet_entry
        m.add_command(label="Paste", command=lambda: e.event_generate("<<Paste>>"))
        m.add_command(label="Copy", command=lambda: e.event_generate("<<Copy>>"))
        m.add_command(label="Cut", command=lambda: e.event_generate("<<Cut>>"))
        m.add_separator()
        m.add_command(label="Select all", command=lambda: (e.focus_set(), e.select_range(0, "end")))
        m.add_command(label="Clear", command=lambda: self.magnet_var.set(""))
        e.focus_set()
        m.tk_popup(event.x_root, event.y_root)
        m.grab_release()

    def _on_focus_in(self, event):
        """When the window is activated, look (off the UI thread) for a magnet link on the clipboard."""
        if event.widget is self and self.settings["watch_clipboard"] and not self.magnet_var.get().strip():
            threading.Thread(target=lambda: self.events.put(("clipboard", win.clipboard_text())),
                             name="ClipboardPeek", daemon=True).start()

    def _ev_clipboard(self, text):
        self._offer_clipboard(text)

    def _offer_clipboard(self, text):
        text = (text or "").strip()
        if not self.settings["watch_clipboard"] or self.magnet_var.get().strip():
            return
        if text.lower().startswith("magnet:?") and text != self._last_clip and len(text) < 8000:
            self._last_clip = text
            self.magnet_var.set(text)
            self._hint("Found a magnet link on your clipboard. Press Add to download it, or Stream to watch it.",
                       "ok")

    def open_settings(self):
        SettingsDialog(self)

    def open_log(self):
        if self._log_dialog is not None:
            self._log_dialog.lift()
            return
        self._log_dialog = LogDialog(self)

    def apply_settings(self, new: dict):
        self.settings.update(new)
        self.manager.apply_settings(self.settings.as_dict())
        self.dest_var.set(self.settings["download_dir"])
        self.set_status("Settings saved.")

    # ── per-torrent actions (called by the cards) ────────────────────────
    def toggle_pause(self, tid):
        row = self._rows.get(tid)
        if row is None:
            return
        if row.status.get("phase") in ("paused", "completed", "disk", "error"):
            self.manager.resume_torrent(tid)
        else:
            self.manager.pause_torrent(tid)

    def play(self, tid):
        if tid in self._streams:
            self._open_player(tid)
            return
        row = self._rows.get(tid)
        path = row.status.get("play_path") if row else None
        if not path or not os.path.exists(path):
            self.set_status("The video file is not on disk yet.", "warn")
            return
        try:
            os.startfile(path)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Could not open the file:\n{e}", parent=self)

    def open_folder(self, tid):
        row = self._rows.get(tid)
        if row is None:
            return
        dest, name = row.status.get("dest", ""), row.status.get("name", "")
        target = os.path.join(dest, name) if name and os.path.exists(os.path.join(dest, name)) else dest
        try:
            win.reveal_in_explorer(target)
        except OSError:
            self.set_status(f"The folder {dest} does not exist (yet).", "warn")

    def confirm_remove(self, tid):
        row = self._rows.get(tid)
        if row is None:
            return
        if row.status.get("temporary"):                  # nothing to keep, so nothing to ask
            self.manager.stop_stream(tid)
            return
        key, delete = ask_choice(
            self, "Remove torrent", f"Remove “{row.display_name}”?",
            [("remove", "Remove", "danger"), ("cancel", "Cancel", "neutral")],
            detail="It is taken off the list and stops downloading. The files you already have stay in "
                   "your folder unless you tick the box below.",
            checkbox="Also delete the downloaded files from disk")
        if key == "remove":
            self.manager.remove_torrent(tid, delete)

    def open_files(self, tid):
        row = self._rows.get(tid)
        if row is None:
            return
        dlg = self._files_dialogs.get(tid)
        if dlg is not None and dlg.winfo_exists():
            dlg.lift()
            return
        self._files_dialogs[tid] = FilesDialog(self, tid, row.display_name)

    def show_menu(self, tid, anchor=None, x=None, y=None):
        row = self._rows.get(tid)
        if row is None:
            return
        s = row.status
        phase = s.get("phase")
        m = dark_menu(self)
        resume = phase in ("paused", "completed", "disk", "error")
        if s.get("temporary"):
            m.add_command(label="Play", command=lambda: self.play(tid),
                          state="normal" if tid in self._streams else "disabled")
            m.add_command(label="Copy magnet link", command=lambda: self.manager.get_magnet(tid))
            m.add_command(label="Find more peers now", command=lambda: self.manager.reannounce(tid))
            m.add_separator()
            m.add_command(label="Stop streaming", command=lambda: self.manager.stop_stream(tid))
            if anchor is not None:
                x, y = anchor.winfo_rootx(), anchor.winfo_rooty() + anchor.winfo_height()
            m.tk_popup(int(x), int(y))
            m.grab_release()
            return
        m.add_command(label="Resume" if resume else "Pause", command=lambda: self.toggle_pause(tid))
        m.add_command(label="Play", command=lambda: self.play(tid),
                      state="normal" if row.play_btn.state == "normal" else "disabled")
        m.add_command(label="Show in folder", command=lambda: self.open_folder(tid))
        m.add_separator()
        m.add_command(label="Choose files…", command=lambda: self.open_files(tid),
                      state="normal" if s.get("has_metadata") else "disabled")
        seq = tk.BooleanVar(value=bool(s.get("sequential")))
        m.add_checkbutton(label="Download in order (watch while it downloads)", variable=seq,
                          command=lambda: self.manager.set_sequential(tid, seq.get()))
        m.add_separator()
        m.add_command(label="Copy magnet link", command=lambda: self.manager.get_magnet(tid))
        m.add_command(label="Find more peers now", command=lambda: self.manager.reannounce(tid))
        m.add_command(label="Re-check files on disk", command=lambda: self.manager.recheck(tid))
        m.add_separator()
        m.add_command(label="Remove…", command=lambda: self.confirm_remove(tid))
        if anchor is not None:
            x, y = anchor.winfo_rootx(), anchor.winfo_rooty() + anchor.winfo_height()
        m.tk_popup(int(x), int(y))
        m.grab_release()

    def focus_row(self, tid):
        row = self._rows.get(tid)
        if row is None:
            return
        if self._filter != "all" and row.category != self._filter:
            self._set_filter("all")
        self._reveal(tid)
        row.flash()

    # ── events from the engine / tray / other instances ──────────────────
    def _poll(self):
        try:
            latest_status = None
            for _ in range(800):
                try:
                    ev = self.events.get_nowait()
                except queue.Empty:
                    break
                if ev[0] == "status":
                    latest_status = ev                      # only the newest snapshot matters
                    continue
                try:
                    self._dispatch(ev)
                except Exception:
                    log.exception("error handling event %s", ev[0])
            if latest_status is not None:
                try:
                    self._dispatch(latest_status)
                except Exception:
                    log.exception("error handling status update")
            if self._layout_dirty:
                self._relayout()
            self._check_players()
        finally:
            if not self._quitting or self.manager.is_alive():
                self._poll_job = self.after(200, self._poll)

    def _dispatch(self, ev):
        kind, *p = ev
        getattr(self, "_ev_" + kind, lambda *a: None)(*p)

    def _ev_log(self, level, text, tid):
        self._add_log(level, text)

    def _ev_added(self, tid, info):
        if tid in self._rows:
            return
        row = TorrentRow(self._list_frame, self, tid, info)
        self._rows[tid] = row
        self._order.append(tid)
        self._layout_dirty = True
        self._scroll_to = tid
        self._update_counts()

    def _ev_removed(self, tid):
        row = self._rows.pop(tid, None)
        if tid in self._order:
            self._order.remove(tid)
        if row is not None:
            row.destroy()
        dlg = self._files_dialogs.pop(tid, None)
        if dlg is not None and dlg.winfo_exists():
            dlg.destroy()
        self._layout_dirty = True
        self._update_counts()

    def _ev_status(self, statuses, totals):
        moved = False
        for tid, s in statuses.items():
            row = self._rows.get(tid)
            if row is not None and row.update_status(s):
                moved = True
        self._totals = totals
        if moved:
            self._layout_dirty = True
        self._update_counts()
        self._update_footer()

    def _ev_add_failed(self, message):
        self._hint(message, "error", seconds=10)
        self._add_log("warn", message)

    def _ev_duplicate(self, tid, name):
        row = self._rows.get(tid)
        if row is not None and row.status.get("temporary"):
            self._hint(f"“{name}” is streaming right now. Stop the stream first if you want to download it.",
                       "info", seconds=12)
        else:
            self._hint(f"“{name}” is already in your list.", "info")
        self.focus_row(tid)

    def _ev_finished(self, tid, name):
        if self.settings["notify_on_complete"]:
            self.notify("Download complete", name)

    def _ev_files(self, tid, files):
        dlg = self._files_dialogs.get(tid)
        if dlg is not None and dlg.winfo_exists():
            dlg.update_files(files)

    def _ev_magnet(self, tid, uri):
        if uri:
            self.clipboard_clear()
            self.clipboard_append(uri)
            self._last_clip = uri
            self.set_status("Magnet link copied to the clipboard.")
        else:
            self.set_status("No magnet link available for this torrent.", "warn")

    def _ev_fatal(self, message):
        messagebox.showerror(APP_NAME, message, parent=self)
        self._quit()

    def _ev_stopped(self):
        pass

    def _ev_tray(self, action):
        if action == "show":
            self.show_window()
        elif action == "pause_all":
            self.manager.pause_all()
        elif action == "resume_all":
            self.manager.resume_all()
        elif action == "quit":
            self._quit()

    def _ev_external(self, msg):
        self._handle_external(msg)

    def _handle_external(self, msg):
        cmd = msg.get("cmd")
        dest = self.settings["download_dir"]
        if cmd == "add" and str(msg.get("uri", "")).lower().startswith("magnet:"):
            self.manager.add_magnet(msg["uri"].strip(), dest)
            self._hint("Added a magnet link from outside the app.", "ok")
        elif cmd == "add_file" and msg.get("path"):
            self.manager.add_file(msg["path"], dest)
        if cmd in ("show", "add", "add_file"):
            self.show_window()

    # ── footer / title / tray tooltip ────────────────────────────────────
    def _update_footer(self):
        t = self._totals
        n = t.get("count", 0)
        if n:
            self.totals_lbl.configure(
                text=f"↓ {fmt_speed(t.get('down', 0))}     ↑ {fmt_speed(t.get('up', 0))}     "
                     f"{n} torrent{'s' if n != 1 else ''}")
        else:
            self.totals_lbl.configure(text="")
        title = APP_NAME if not t.get("down") else f"↓ {fmt_speed(t['down'])}  -  {APP_NAME}"
        if title != self._last_title:
            self._last_title = title
            self.title(title)
            self.tray.set_tooltip(f"{APP_NAME}\n↓ {fmt_speed(t.get('down', 0))}   ↑ {fmt_speed(t.get('up', 0))}"
                                  if n else APP_NAME)

    # ── window / tray / quit ─────────────────────────────────────────────
    def show_window(self):
        self.deiconify()
        if self.state() == "iconic":
            self.state("normal")
        self.lift()
        self.attributes("-topmost", True)
        self.after(300, lambda: self.attributes("-topmost", False))
        self.focus_force()

    def notify(self, title, message):
        if self.tray_ok:
            self.tray.notify(title, message)
        if not (self.state() == "normal" and self.focus_displayof() is not None):
            win.flash_window(win.toplevel_hwnd(self))

    def _active_count(self):
        return sum(1 for r in self._rows.values() if r.category == "active"
                   and r.status.get("phase") not in ("paused", "error") and not r.status.get("temporary"))

    def _on_close(self):
        action = self.settings["close_action"]
        if action == "tray" and self.tray_ok:
            self._hide_to_tray()
            return
        n = self._active_count()
        streaming = any(r.status.get("temporary") for r in self._rows.values())
        if action == "quit" or (n == 0 and not streaming):
            self._quit()
            return
        buttons = ([("tray", "Keep running in tray", "primary")] if self.tray_ok else []) + \
                  [("quit", "Quit", "danger"), ("cancel", "Cancel", "neutral")]
        message = [f"{n} download{'s are' if n != 1 else ' is'} still in progress."] if n else []
        detail = ["Keep running in the background, or quit."]
        if streaming:
            message.append("A video is streaming.")
            detail.append("Quitting stops the stream and deletes its temporary files.")
        if n:
            detail.append("Downloads are safe: progress is saved and they continue next time you open the app.")
        key, remember = ask_choice(
            self, "Close Magnet Downloader",
            " ".join(message),
            buttons,
            detail=" ".join(detail),
            checkbox="Remember my choice (change it in Settings)")
        if key == "cancel":
            return
        if remember:
            self.settings.update({"close_action": key})
            self.manager.apply_settings(self.settings.as_dict())
        if key == "tray":
            self._hide_to_tray()
        else:
            self._quit()

    def _hide_to_tray(self):
        self.withdraw()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            self.tray.notify(APP_NAME, "Still running in the system tray. Click the icon to open it, "
                                       "right-click it to quit.")

    def _quit(self):
        if self._quitting:
            return
        self._quitting = True
        try:
            if self.state() == "normal":
                self.settings.update({"window_geometry": self.geometry()}, save=False)
            self.settings.save()
        except Exception:
            pass
        self.set_status("Saving your downloads…")
        self.update_idletasks()
        self._close_players()
        self.manager.shutdown()
        self._quit_deadline = time.monotonic() + 25
        self._wait_for_engine()

    def _wait_for_engine(self):
        if self.manager.is_alive() and time.monotonic() < self._quit_deadline:
            self.after(100, self._wait_for_engine)
            return
        if self.manager.is_alive():
            log.warning("engine did not stop in time - closing anyway")
        self.tray.stop()
        if self.single is not None:
            self.single.stop_server()
        if self._poll_job:
            try:
                self.after_cancel(self._poll_job)
            except Exception:
                pass
        self.destroy()


# ─────────────────────────────────────────────────────────────────────────────
#  Entry point
# ─────────────────────────────────────────────────────────────────────────────
def collect_startup_items(argv) -> list:
    """Command line -> messages for the (new or already running) app."""
    items = []
    for a in argv:
        a = a.strip().strip('"')
        if a.lower().startswith("magnet:"):
            items.append({"cmd": "add", "uri": a})
        elif a.lower().endswith(".torrent") and os.path.isfile(a):
            items.append({"cmd": "add_file", "path": os.path.abspath(a)})
    return items


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if eng is None:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(APP_NAME, "The torrent engine (libtorrent) could not be loaded:\n\n"
                                       f"{_ENGINE_ERROR}\n\nInstall it with:  pip install -r requirements.txt")
        return 1

    home, data_mode = eng.resolve_data_dir()
    eng.init_logging(home)
    log.info("---- %s %s starting (frozen=%s, data=%s [%s]) ----", APP_NAME, APP_VERSION,
             bool(getattr(sys, "frozen", False)), home, data_mode)
    if data_mode == "appdata-fallback":
        log.warning("The folder next to the program is read-only; using %s for settings and the torrent list.", home)

    items = collect_startup_items(argv)
    single = win.SingleInstance(home)
    if not single.acquire():
        # Another copy is running: hand over what we were asked to do and leave.
        delivered = all(single.send(it) for it in (items or [{"cmd": "show"}]))
        if not delivered:
            root = tk.Tk()
            root.withdraw()
            messagebox.showwarning(APP_NAME, "Magnet Downloader is already running, but it did not answer.\n"
                                             "Look for its window or its icon in the system tray.")
        return 0

    try:
        app = DownloaderApp(home, single, items)
        app.mainloop()
    except Exception:
        log.exception("fatal error")
        try:
            messagebox.showerror(APP_NAME, "Magnet Downloader ran into a problem and has to close.\n\n"
                                           f"Details were written to:\n{home / 'logs' / 'app.log'}")
        except Exception:
            pass
        return 1
    log.info("---- %s closed ----", APP_NAME)
    logging.shutdown()
    return 0


if __name__ == "__main__":
    code = main()
    # pystray's thread is not a daemon; make sure nothing can keep the process alive after quit.
    os._exit(code)
