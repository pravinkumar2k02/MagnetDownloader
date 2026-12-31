# -*- coding: utf-8 -*-
"""
Magnet Downloader - Windows integration
=======================================
Small, self-contained helpers that make the app behave like a normal Windows
program.  No GUI toolkit and no libtorrent in here, so every piece can be
tested on its own.

  * sharp text on high-DPI screens           enable_dpi_awareness()
  * taskbar icon / grouping                  set_app_user_model_id()
  * dark title bar (Windows 10 1809+/11)     apply_dark_titlebar()
  * flash the taskbar button                 flash_window()
  * only one running copy + hand-off         SingleInstance
  * open `magnet:` links with this app       register_magnet_handler() ...
  * "show in Explorer"                       reveal_in_explorer()
  * play a stream in VLC                     find_vlc(), open_in_vlc()
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    import winreg

PROGID = "MagnetDownloader.Url"
APP_KEY = "MagnetDownloader"


# ─────────────────────────────────────────────────────────────────────────────
#  VLC, the player for streamed videos
# ─────────────────────────────────────────────────────────────────────────────
def find_vlc():
    """Path of vlc.exe, or None if VLC is not installed."""
    if IS_WINDOWS:
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(hive, r"SOFTWARE\VideoLAN\VLC", 0, winreg.KEY_READ | view) as key:
                        exe = os.path.join(winreg.QueryValueEx(key, "InstallDir")[0], "vlc.exe")
                    if os.path.isfile(exe):
                        return exe
                except OSError:
                    pass
        for var in ("ProgramFiles", "ProgramFiles(x86)"):
            exe = os.path.join(os.environ.get(var, ""), "VideoLAN", "VLC", "vlc.exe")
            if os.path.isfile(exe):
                return exe
    return shutil.which("vlc")


def open_in_vlc(vlc: str, url: str, title: str) -> subprocess.Popen:
    """Start VLC on `url`.  The returned process ends when the user closes that VLC window."""
    # The packaged app adds its own unpack folder to the DLL search path, which child processes would
    # inherit; VLC must not load our DLLs.
    bundle = getattr(sys, "_MEIPASS", None) if IS_WINDOWS else None
    if bundle:
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    try:
        # --no-one-instance: otherwise an already open VLC takes the link over and our process exits at once.
        return subprocess.Popen([vlc, "--no-one-instance", "--network-caching=3000",
                                 f"--meta-title={title}", url])
    finally:
        if bundle:
            ctypes.windll.kernel32.SetDllDirectoryW(bundle)


# ─────────────────────────────────────────────────────────────────────────────
#  Process / window helpers
# ─────────────────────────────────────────────────────────────────────────────
def enable_dpi_awareness():
    """Must run before the first window exists, otherwise Windows bitmap-stretches
    the whole UI (blurry text on 125 % / 150 % displays)."""
    if not IS_WINDOWS:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)          # system DPI aware
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def set_app_user_model_id(app_id: str):
    """Gives the app its own taskbar identity (own icon, not grouped with python.exe)."""
    if not IS_WINDOWS:
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def toplevel_hwnd(widget) -> int:
    """The real top-level window handle behind a Tk window."""
    try:
        user32 = ctypes.windll.user32
        user32.GetAncestor.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        return int(user32.GetAncestor(widget.winfo_id(), 2) or 0)   # GA_ROOT
    except Exception:
        return 0


def _bgr(rgb_hex: str) -> int:
    rgb_hex = rgb_hex.lstrip("#")
    r, g, b = int(rgb_hex[0:2], 16), int(rgb_hex[2:4], 16), int(rgb_hex[4:6], 16)
    return (b << 16) | (g << 8) | r


def apply_dark_titlebar(hwnd: int, caption: str | None = None, text: str | None = None):
    """Dark title bar; on Windows 11 also match the caption/text colours to the app."""
    if not (IS_WINDOWS and hwnd):
        return
    try:
        dwm = ctypes.windll.dwmapi

        def put(attr, value):
            v = ctypes.c_int(value)
            return dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), attr, ctypes.byref(v), ctypes.sizeof(v))

        if put(20, 1) != 0:            # DWMWA_USE_IMMERSIVE_DARK_MODE
            put(19, 1)                 # same flag on early Windows 10 builds
        if caption:
            put(35, _bgr(caption))     # DWMWA_CAPTION_COLOR (Windows 11)
            put(34, _bgr(caption))     # DWMWA_BORDER_COLOR
        if text:
            put(36, _bgr(text))        # DWMWA_TEXT_COLOR
    except Exception:
        pass


class _FLASHWINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD)]


def flash_window(hwnd: int, count: int = 5):
    """Flash the taskbar button until the window is brought to the front."""
    if not (IS_WINDOWS and hwnd):
        return
    try:
        info = _FLASHWINFO(ctypes.sizeof(_FLASHWINFO), hwnd, 0x3 | 0xC, count, 0)  # ALL | TIMERNOFG
        ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
    except Exception:
        pass


def allow_set_foreground():
    """Let the already-running copy come to the front when this (new) process asks it to."""
    if IS_WINDOWS:
        try:
            ctypes.windll.user32.AllowSetForegroundWindow(-1)    # ASFW_ANY
        except Exception:
            pass


def clipboard_text(max_len: int = 8192) -> str:
    """Text currently on the clipboard ('' if none).  Reads through the Win32 API so it can run on a
    worker thread: if another program is slow to hand over its clipboard data, only that thread waits."""
    if not IS_WINDOWS:
        return ""
    u32 = ctypes.WinDLL("user32", use_last_error=True)       # private instances: no shared argtypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    u32.OpenClipboard.argtypes, u32.OpenClipboard.restype = [wintypes.HWND], wintypes.BOOL
    u32.GetClipboardData.argtypes, u32.GetClipboardData.restype = [wintypes.UINT], wintypes.HANDLE
    u32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    u32.CloseClipboard.restype = wintypes.BOOL
    k32.GlobalLock.argtypes, k32.GlobalLock.restype = [wintypes.HGLOBAL], wintypes.LPVOID
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    cf_unicode = 13
    try:
        if not u32.IsClipboardFormatAvailable(cf_unicode):
            return ""
        for _ in range(6):                                   # the clipboard may be busy for a moment
            if u32.OpenClipboard(None):
                break
            time.sleep(0.03)
        else:
            return ""
        try:
            handle = u32.GetClipboardData(cf_unicode)
            if not handle:
                return ""
            ptr = k32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)[:max_len]
            finally:
                k32.GlobalUnlock(handle)
        finally:
            u32.CloseClipboard()
    except Exception:
        return ""


def reveal_in_explorer(path: str):
    """Open Explorer with `path` selected (a folder is simply opened)."""
    path = os.path.normpath(path)
    if os.path.isdir(path):
        os.startfile(path)
    elif os.path.exists(path):
        subprocess.Popen(f'explorer /select,"{path}"')
    else:
        parent = os.path.dirname(path)
        if os.path.isdir(parent):
            os.startfile(parent)
        else:
            raise FileNotFoundError(path)


# ─────────────────────────────────────────────────────────────────────────────
#  Single instance + hand-off of magnet links / .torrent files
# ─────────────────────────────────────────────────────────────────────────────
class SingleInstance:
    """
    A named mutex decides who is the first copy.  Later copies hand their command
    line (a magnet link, a .torrent path, or just "show yourself") to the first one
    over a loopback socket and exit.  The port and a random token live in
    <data dir>/ipc.json, which only the current Windows user can read, so no other
    program or user can inject commands.
    """
    ERROR_ALREADY_EXISTS = 183

    def __init__(self, home: Path):
        self.home = Path(home)
        tag = hashlib.sha1(str(self.home).lower().encode("utf-8")).hexdigest()[:12]
        self.mutex_name = f"Local\\{APP_KEY}.{tag}"
        self.info_path = self.home / "ipc.json"
        self._mutex = None
        self._server = None
        self._thread = None
        self._token = secrets.token_hex(16)
        self._handler = None
        self._stop = threading.Event()

    # -- who is first? ---------------------------------------------------
    def acquire(self) -> bool:
        """True if this process is the first (primary) instance."""
        if not IS_WINDOWS:
            return True
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        handle = k32.CreateMutexW(None, False, self.mutex_name)
        err = ctypes.get_last_error()
        if not handle:
            return True                           # cannot tell - better to run than to refuse
        self._mutex = handle
        return err != self.ERROR_ALREADY_EXISTS

    # -- client side -----------------------------------------------------
    def send(self, payload: dict, timeout: float = 8.0) -> bool:
        """Deliver `payload` to the primary instance.  Retries while it is still starting up."""
        allow_set_foreground()
        deadline = time.monotonic() + timeout
        while True:
            try:
                info = json.loads(self.info_path.read_text(encoding="utf-8"))
                with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=2) as s:
                    msg = dict(payload, token=info["token"])
                    s.sendall((json.dumps(msg) + "\n").encode("utf-8"))
                    s.settimeout(4)
                    if b'"ok"' in s.recv(1024):
                        return True
            except (OSError, ValueError, KeyError):
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    # -- server side -----------------------------------------------------
    def start_server(self, handler):
        """handler(message: dict) is called on the server thread for every valid message."""
        self._handler = handler
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        srv.settimeout(0.5)
        self._server = srv
        info = {"port": srv.getsockname()[1], "token": self._token, "pid": os.getpid()}
        tmp = self.info_path.with_name("ipc.json.tmp")
        tmp.write_text(json.dumps(info), encoding="utf-8")
        os.replace(tmp, self.info_path)
        self._thread = threading.Thread(target=self._serve, name="SingleInstance", daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(2)
                    buf = b""
                    while b"\n" not in buf and len(buf) < 65536:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                    msg = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                    if isinstance(msg, dict) and secrets.compare_digest(str(msg.pop("token", "")), self._token):
                        self._handler(msg)
                        conn.sendall(b'{"ok": true}\n')
                    else:
                        conn.sendall(b'{"ok": false}\n')
                except Exception:
                    pass

    def stop_server(self):
        self._stop.set()
        try:
            if self._server:
                self._server.close()
        except OSError:
            pass
        try:
            info = json.loads(self.info_path.read_text(encoding="utf-8"))
            if info.get("pid") == os.getpid():
                os.remove(self.info_path)
        except Exception:
            pass
        if self._mutex and IS_WINDOWS:
            try:
                ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(self._mutex))
            except Exception:
                pass
            self._mutex = None


# ─────────────────────────────────────────────────────────────────────────────
#  Opening magnet: links with this app  (per-user registry keys, no admin needed)
# ─────────────────────────────────────────────────────────────────────────────
def launch_command() -> list:
    """The command that starts this app (the .exe when frozen, else pythonw + script)."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    script = Path(sys.modules["__main__"].__file__ if "__main__" in sys.modules and
                  getattr(sys.modules["__main__"], "__file__", None) else sys.argv[0]).resolve()
    return [str(pyw if pyw.exists() else exe), str(script)]


def open_command(args: list | None = None) -> str:
    """Command line for the registry: "<app>" "%1"."""
    parts = (args if args is not None else launch_command()) + ["%1"]
    return " ".join(f'"{p}"' for p in parts)


def _key_exists(root, path) -> bool:
    try:
        with winreg.OpenKey(root, path):
            return True
    except OSError:
        return False


def _put(path: str, name: str, value: str, root=None):
    with winreg.CreateKeyEx(root or winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def _get(path: str, name: str, root=None):
    try:
        with winreg.OpenKey(root or winreg.HKEY_CURRENT_USER, path) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def _delete_tree(root, path: str):
    try:
        with winreg.OpenKey(root, path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
            while True:
                try:
                    sub = winreg.EnumKey(k, 0)
                except OSError:
                    break
                _delete_tree(root, path + "\\" + sub)
        winreg.DeleteKey(root, path)
    except OSError:
        pass


def register_magnet_handler(command: str, icon: str = "", base: str = "Software") -> dict:
    """
    Make the app selectable for `magnet:` links.

    Registers a ProgID + Capabilities so it shows up under Windows Settings ->
    Default apps (this never overrides another program's choice).  Only if *no*
    program handles magnet: links at all is the plain `magnet` key claimed too, so a
    fresh PC works immediately.  `base` exists so tests can use a throw-away subtree.
    Returns {"claimed": bool}.
    """
    cls = f"{base}\\Classes"
    prog = f"{cls}\\{PROGID}"
    _put(prog, "", "URL:Magnet Downloader")
    _put(prog, "URL Protocol", "")
    if icon:
        _put(prog + "\\DefaultIcon", "", icon)
    _put(prog + "\\shell\\open\\command", "", command)

    cap = f"{base}\\{APP_KEY}\\Capabilities"
    _put(cap, "ApplicationName", "Magnet Downloader")
    _put(cap, "ApplicationDescription", "Download torrents from magnet links and .torrent files")
    _put(cap + "\\URLAssociations", "magnet", PROGID)
    _put(f"{base}\\RegisteredApplications", APP_KEY, cap)

    claimed = False
    taken = _key_exists(winreg.HKEY_CURRENT_USER, f"{cls}\\magnet")
    if base == "Software":
        taken = taken or _key_exists(winreg.HKEY_LOCAL_MACHINE, r"Software\Classes\magnet")
    if not taken:
        _put(f"{cls}\\magnet", "", "URL:Magnet Link")
        _put(f"{cls}\\magnet", "URL Protocol", "")
        _put(f"{cls}\\magnet", "ManagedBy", APP_KEY)          # so unregister only removes what is ours
        if icon:
            _put(f"{cls}\\magnet\\DefaultIcon", "", icon)
        _put(f"{cls}\\magnet\\shell\\open\\command", "", command)
        claimed = True
    return {"claimed": claimed}


def unregister_magnet_handler(base: str = "Software"):
    cls = f"{base}\\Classes"
    _delete_tree(winreg.HKEY_CURRENT_USER, f"{cls}\\{PROGID}")
    _delete_tree(winreg.HKEY_CURRENT_USER, f"{base}\\{APP_KEY}")
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{base}\\RegisteredApplications", 0,
                            winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, APP_KEY)
    except OSError:
        pass
    if _get(f"{cls}\\magnet", "ManagedBy") == APP_KEY:
        _delete_tree(winreg.HKEY_CURRENT_USER, f"{cls}\\magnet")


def magnet_handler_command(base: str = "Software"):
    """The command line registered for magnet: links by this app, or None if it is not registered."""
    return _get(f"{base}\\Classes\\{PROGID}\\shell\\open\\command", "")


def is_magnet_handler_registered(base: str = "Software") -> bool:
    return magnet_handler_command(base) is not None


def windows_default_magnet_app() -> str | None:
    """ProgID Windows currently uses for magnet: links (None = nobody chose yet)."""
    return _get(r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\magnet\UserChoice", "ProgId")


def open_default_apps_settings():
    try:
        os.startfile("ms-settings:defaultapps")
    except OSError:
        pass
