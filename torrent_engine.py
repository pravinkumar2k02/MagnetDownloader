# -*- coding: utf-8 -*-
"""
Magnet Downloader - torrent engine
==================================
Everything that talks to libtorrent lives in this file, so it can be run and
tested without any GUI.  The GUI only ever

  * calls the thread-safe command methods of TorrentManager, and
  * reads the tuples that TorrentManager puts on its `events` queue.

Events (engine -> GUI), always plain tuples:
  ("log", level, text, tid|None)        level: debug | info | warn | error
  ("added", tid, info)                  info: name, dest, kind, paused, finished, sequential
  ("add_failed", message)
  ("duplicate", tid, name)              the torrent is already in the list
  ("removed", tid)
  ("status", {tid: status}, totals)     sent about once a second
  ("finished", tid, name)               a download just completed
  ("files", tid, [file, ...] | None)    answer to get_files()
  ("magnet", tid, uri | None)           answer to get_magnet()
  ("stream_choose", tid, name, videos)  several videos: answer with stream_pick()
  ("stream_ready", tid, name, url)      enough is buffered; open `url` in a video player
  ("stream_failed", message)
  ("stream_ended", tid)                 the stream is over (the player can be closed)
  ("fatal", message)                    the engine could not start
  ("stopped",)                          shutdown finished, data is saved

Persistence (all under data_dir(): "MagnetDownloader-data" next to the packaged .exe - the app is
portable - or %LOCALAPPDATA%\\MagnetDownloader when run from source):
  settings.json            user settings
  state.json               the torrent list (what to restore on next start)
  resume/<hash>.fastresume libtorrent progress, so restarts do not re-hash
  torrents/<hash>.torrent  copies of .torrent files that were added from disk
  logs/app.log             rotating log file

Streamed videos are not part of the list and are never restored.  Their data goes to a folder of its
own under stream_cache_dir() and is deleted when the stream stops (or at the next start, after a crash).
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import queue
import re
import shutil
import sys
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from pathlib import Path

import libtorrent as lt

import torrent_stream

APP_NAME = "Magnet Downloader"
APP_ID = "MagnetDownloader"

log = logging.getLogger(APP_ID)

# ─────────────────────────────────────────────────────────────────────────────
#  CONFIG  (the defaults are the values that were hard-coded in the first
#  version of this app; all of them can now be changed in the Settings dialog)
# ─────────────────────────────────────────────────────────────────────────────
DEFAULT_SETTINGS = {
    "download_dir":                str(Path.home() / "Downloads"),
    "max_down_kbps":               51200,    # 0 = unlimited
    "max_up_kbps":                 5120,     # 0 = unlimited
    "max_connections":             400,
    "max_connections_per_torrent": 150,
    "listen_port":                 6881,     # 0 = pick a random free port
    "min_free_gb":                 3.0,      # pause downloads below this; 0 = off
    "stop_seeding_when_done":      False,
    "notify_on_complete":          True,
    "close_action":                "ask",    # ask | tray | quit
    "watch_clipboard":             True,
    "enable_dht":                  True,
    "enable_lsd":                  True,
    "enable_upnp":                 True,
    "enable_natpmp":               True,
    "window_geometry":             "",
}
LIMITS = {
    "max_down_kbps":               (0, 100_000_000),
    "max_up_kbps":                 (0, 100_000_000),
    "max_connections":             (10, 20_000),
    "max_connections_per_torrent": (2, 5_000),
    "listen_port":                 (0, 65_535),
    "min_free_gb":                 (0.0, 1_000_000.0),
}
CHOICES = {"close_action": ("ask", "tray", "quit")}

STALL_THRESHOLD_SEC   = 45     # no peers for this long -> force a re-announce
RECOVERY_COOLDOWN_SEC = 60     # ...but at most once per minute for the whole session
DISK_RESUME_MARGIN_GB = 0.5    # hysteresis so low-disk pause/resume does not flap
ERROR_RETRY_SEC       = 30     # retry a torrent that stopped with a disk error
OFFLINE_RETRY_SEC     = 10     # retry torrents whose folder / drive is missing
RESUME_SAVE_SEC       = 60     # how often progress is written to disk

DHT_NODES = [
    ("router.bittorrent.com",   6881),
    ("dht.transmissionbt.com",  6881),
    ("router.utorrent.com",     6881),
    ("dht.aelitis.com",         6881),
    ("router.silotis.us",       6881),
    ("dht.libtorrent.org",      25401),
]

VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".mov", ".wmv", ".m4v", ".mpg", ".mpeg",
              ".webm", ".flv", ".ts", ".m2ts", ".vob")

# libtorrent torrent_status.state values
ST_CHECK_QUEUE, ST_CHECKING, ST_METADATA, ST_DOWNLOADING, ST_FINISHED, ST_SEEDING, \
    ST_ALLOCATING, ST_CHECK_RESUME = range(8)
_CHECKING_STATES = (ST_CHECK_QUEUE, ST_CHECKING, ST_ALLOCATING, ST_CHECK_RESUME)

_PRIO_SKIP, _PRIO_NORMAL = 0, 4
CHOOSING_BYTES_PER_SEC = 200 * 1024      # while the user is still picking which video to stream
# Seconds of requests kept queued at each peer.  Shorter while streaming: after a seek the newly
# wanted pieces only arrive once what is already queued has come in.
QUEUE_SEC, QUEUE_SEC_STREAMING = 5, 2


# ─────────────────────────────────────────────────────────────────────────────
#  Paths, logging, small helpers
# ─────────────────────────────────────────────────────────────────────────────
PORTABLE_DIRNAME = "MagnetDownloader-data"


def app_dir() -> Path:
    """The folder the program itself lives in: the .exe when packaged, otherwise this source folder."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _writable_dir(p: Path) -> bool:
    """Can `p` be created and written to?  (A read-only folder or USB stick says no.)"""
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / f".write-test-{os.getpid()}"
        probe.write_bytes(b"x")
        probe.unlink()
        return True
    except OSError:
        return False


def resolve_data_dir() -> tuple[Path, str]:
    """
    Where settings, the torrent list and logs live -> (folder, mode).

    mode is one of
      "override"          MAGNET_DOWNLOADER_HOME is set (used by the tests)
      "portable"          the packaged .exe keeps everything in "MagnetDownloader-data" right next to
                          itself: copy / move / carry the app on a USB stick and it takes its list and
                          settings along; delete the .exe and that folder and nothing is left behind
      "appdata"           running from source: %LOCALAPPDATA%\\MagnetDownloader
      "appdata-fallback"  packaged, but the folder next to the .exe is read-only
    """
    override = os.environ.get("MAGNET_DOWNLOADER_HOME")
    if override:
        p, mode = Path(override), "override"
        p.mkdir(parents=True, exist_ok=True)
        return p, mode
    if getattr(sys, "frozen", False):
        p = app_dir() / PORTABLE_DIRNAME
        if _writable_dir(p):
            return p, "portable"
        mode = "appdata-fallback"
    else:
        mode = "appdata"
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    p = Path(base) / APP_ID
    p.mkdir(parents=True, exist_ok=True)
    return p, mode


def data_dir() -> Path:
    """The data folder (see resolve_data_dir)."""
    return resolve_data_dir()[0]


def stream_cache_dir(home) -> Path:
    """Where streamed videos are kept while they are being watched: next to the program."""
    if os.environ.get("MAGNET_DOWNLOADER_HOME") or getattr(sys, "frozen", False):
        return Path(home) / "stream-cache"          # for the portable .exe that is right next to it
    return app_dir() / "stream-cache"               # from source the data folder is on C:, so not there


_STREAM_FOLDER = re.compile(r"[0-9a-f]{40}-[0-9a-f]{6}")     # <info hash>-<random>: only ours


def is_portable(home) -> bool:
    """True if `home` is the packaged app's own data folder (next to the .exe)."""
    try:
        home = Path(home).resolve()
        return home.name == PORTABLE_DIRNAME and home.parent == app_dir()
    except OSError:
        return False


def init_logging(home: Path) -> logging.Logger:
    logger = logging.getLogger(APP_ID)
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)
    logs = Path(home) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        logs / "app.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    logger.addHandler(handler)
    return logger


def atomic_write(path: Path, data: bytes):
    """Write-then-rename so a crash can never leave a half-written file."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def ihash_key(info_hashes) -> str:
    """Stable string id for a torrent (v1 hash, or truncated v2 hash)."""
    try:
        if info_hashes.has_v1():
            return str(info_hashes.v1)
        return str(info_hashes.v2)[:40]
    except Exception:
        return str(info_hashes)


def parse_magnet(uri: str):
    """-> (key, display_name).  Raises ValueError if libtorrent cannot parse it."""
    uri = (uri or "").strip()
    if not uri.lower().startswith("magnet:"):
        raise ValueError("That is not a magnet link (it must start with 'magnet:').")
    try:
        p = lt.parse_magnet_uri(uri)
    except Exception as e:
        raise ValueError(f"Invalid magnet link: {e}") from None
    return ihash_key(p.info_hashes), (p.name or "")


def _layout(ti):
    return ti.layout() if hasattr(ti, "layout") else ti.files()


def _is_pad(fs, i) -> bool:
    try:
        return bool(fs.file_flags(i) & lt.file_storage.flag_pad_file)
    except Exception:
        return False


# ─────────────────────────────────────────────────────────────────────────────
#  Settings
# ─────────────────────────────────────────────────────────────────────────────
def _coerce(key, value, default):
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(default, (int, float)):
        try:
            v = float(value)
        except (TypeError, ValueError):
            return default
        if v != v:                      # NaN
            return default
        lo, hi = LIMITS.get(key, (None, None))
        if lo is not None:
            v = min(max(v, lo), hi)
        return int(v) if isinstance(default, int) else v
    if isinstance(default, str):
        v = value if isinstance(value, str) else str(value)
        if key in CHOICES and v not in CHOICES[key]:
            return default
        return v
    return default


class Settings:
    """JSON-backed settings.  Missing / invalid values silently fall back to defaults."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.values = dict(DEFAULT_SETTINGS)
        self.load()

    def load(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as e:
            log.warning("settings file unreadable (%s) - using defaults", e)
            return
        if isinstance(raw, dict):
            self.update(raw, save=False)

    def update(self, new: dict, save: bool = True):
        for key, default in DEFAULT_SETTINGS.items():
            if key in new:
                self.values[key] = _coerce(key, new[key], default)
        if save:
            self.save()

    def save(self):
        try:
            atomic_write(self.path, json.dumps(self.values, indent=2).encode("utf-8"))
        except Exception as e:
            log.warning("could not save settings: %s", e)

    def __getitem__(self, key):
        return self.values[key]

    def get(self, key, default=None):
        return self.values.get(key, default)

    def as_dict(self) -> dict:
        return dict(self.values)


# ─────────────────────────────────────────────────────────────────────────────
#  Per-torrent bookkeeping (manager thread only)
# ─────────────────────────────────────────────────────────────────────────────
class _Torrent:
    __slots__ = (
        "tid", "key", "kind", "source", "dest", "name", "added_at",
        "handle", "offline_reason", "last_offline_try",
        "user_paused", "disk_paused", "sequential", "finished",
        "hash_fails", "last_peers_time", "last_retry", "next_resume_save",
        "meta_done", "play_path", "num_files", "resume_path",
        "known_done", "known_total", "floor_active", "temporary", "stream",
    )

    def __init__(self, tid, key, kind, source, dest, name="", added_at=None):
        self.tid, self.key, self.kind, self.source = tid, key, kind, source
        self.dest, self.name = dest, name
        self.added_at = added_at or int(time.time())
        self.handle = None
        self.offline_reason = ""
        self.last_offline_try = 0.0
        self.user_paused = False
        self.disk_paused = False
        self.sequential = False
        self.finished = False
        self.hash_fails = 0
        self.last_peers_time = time.monotonic()
        self.last_retry = 0.0
        self.next_resume_save = 0.0
        self.meta_done = False
        self.play_path = None
        self.num_files = 0
        self.resume_path = None
        # Last settled progress (bytes).  Shown while libtorrent re-verifies after a restart, when it
        # briefly reports nothing on disk, so a restored card never flashes 0 %.
        self.known_done = 0
        self.known_total = 0
        self.floor_active = True
        self.temporary = False      # only there to be streamed: never saved, deleted afterwards
        self.stream = None          # _Stream while a player can watch it

    @property
    def label(self) -> str:
        return self.name or f"torrent {self.key[:8]}"

    def entry(self) -> dict:
        return {
            "id": self.tid, "key": self.key, "kind": self.kind, "source": self.source,
            "dest": self.dest, "name": self.name, "paused": self.user_paused,
            "sequential": self.sequential, "finished": self.finished,
            "added_at": self.added_at,
            "done_bytes": self.known_done, "total_bytes": self.known_total,
        }

    def info(self) -> dict:
        return {"name": self.name, "dest": self.dest, "kind": self.kind,
                "paused": self.user_paused, "finished": self.finished,
                "sequential": self.sequential, "added_at": self.added_at,
                "temporary": self.temporary}


class _Stream:
    """Progress of one stream: metadata -> (choosing) -> buffering -> ready."""
    __slots__ = ("state", "video", "url", "pct", "videos", "next_check")

    def __init__(self):
        self.state = "metadata"
        self.video = None           # torrent_stream.VideoStream
        self.url = ""
        self.pct = 0.0
        self.videos = []
        self.next_check = 0.0


def _video_files(ti) -> list:
    """[(file index, path, size)] of the videos in a torrent, without the little "sample" clips."""
    fs = _layout(ti)
    videos = [(i, fs.file_path(i), fs.file_size(i)) for i in range(fs.num_files())
              if not _is_pad(fs, i) and fs.file_path(i).lower().endswith(VIDEO_EXTS) and fs.file_size(i) > 0]
    biggest = max((v[2] for v in videos), default=0)
    videos = [v for v in videos if not ("sample" in v[1].lower() and v[2] < biggest / 4)]
    return sorted(videos, key=lambda v: v[1].lower())


def _nonneg_int(value) -> int:
    """A saved number as a non-negative int; anything unusable (missing, text, negative) counts as 0."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _alert_cls(name):
    """libtorrent alert class by name; a class nothing is an instance of if it is missing."""
    cls = getattr(lt, name, None)
    return cls if isinstance(cls, type) else ()


_A_SAVE_RESUME     = _alert_cls("save_resume_data_alert")
_A_SAVE_RESUME_BAD = _alert_cls("save_resume_data_failed_alert")
_A_HASH_FAILED     = _alert_cls("hash_failed_alert")
_A_METADATA        = _alert_cls("metadata_received_alert")
_A_READ_PIECE      = _alert_cls("read_piece_alert")
_A_DELETED         = _alert_cls("torrent_deleted_alert")
_A_DELETE_FAILED   = _alert_cls("torrent_delete_failed_alert")
_A_LISTEN_OK       = _alert_cls("listen_succeeded_alert")
_A_LISTEN_BAD      = _alert_cls("listen_failed_alert")
# Alerts worth showing to the user.  Every other alert (tracker timeouts, UDP resets,
# port-mapping chatter, ...) is routine on a real network and only goes to the log file.
_A_IMPORTANT       = tuple(c for c in (
    _alert_cls("torrent_error_alert"), _alert_cls("file_error_alert"),
    _alert_cls("metadata_failed_alert"), _alert_cls("storage_moved_failed_alert"),
    _alert_cls("file_rename_failed_alert")) if c != ())


# ─────────────────────────────────────────────────────────────────────────────
#  TorrentManager - one shared libtorrent session, any number of torrents
# ─────────────────────────────────────────────────────────────────────────────
class TorrentManager(threading.Thread):
    """Owns the lt.session on its own thread.  Public methods are thread-safe."""

    def __init__(self, events: queue.Queue, settings: dict, home: Path):
        super().__init__(name="TorrentManager", daemon=True)
        self.events = events
        self._cfg = dict(DEFAULT_SETTINGS)
        self._cfg.update(settings)
        self._home = Path(home)
        self._resume_dir = self._home / "resume"
        self._torrent_dir = self._home / "torrents"
        self._state_path = self._home / "state.json"
        for d in (self._resume_dir, self._torrent_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._cmds: queue.Queue = queue.Queue()
        self._wake = threading.Event()
        self._stop_evt = threading.Event()
        self._session = None
        self._torrents: "OrderedDict[str, _Torrent]" = OrderedDict()
        self._by_key: dict = {}
        self._dirty = False
        self._last_state_write = 0.0
        self._pending_resume = 0
        self._last_recovery = 0.0
        self._port = 0
        self._stream_root = stream_cache_dir(self._home)
        self._server = None                               # torrent_stream.StreamServer, made on first use
        self._doomed: list = []                           # stream folders waiting to be deleted
        self._streaming = False

        self._handlers = {
            "stream":        self._cmd_stream,
            "stream_pick":   self._cmd_stream_pick,
            "stream_stop":   self._cmd_stream_stop,
            "add_magnet":    self._cmd_add_magnet,
            "add_file":      self._cmd_add_file,
            "pause":         self._cmd_pause,
            "resume":        self._cmd_resume,
            "pause_all":     self._cmd_pause_all,
            "resume_all":    self._cmd_resume_all,
            "remove":        self._cmd_remove,
            "sequential":    self._cmd_sequential,
            "recheck":       self._cmd_recheck,
            "reannounce":    self._cmd_reannounce,
            "get_files":     self._cmd_get_files,
            "set_priorities": self._cmd_set_priorities,
            "get_magnet":    self._cmd_get_magnet,
            "apply_settings": self._cmd_apply_settings,
        }

    # ── public API (any thread) ──────────────────────────────────────────
    def _send(self, *cmd):
        self._cmds.put(cmd)
        self._wake.set()

    def add_magnet(self, uri, dest):            self._send("add_magnet", uri, dest)
    def add_file(self, path, dest):             self._send("add_file", path, dest)
    def stream_magnet(self, uri):               self._send("stream", uri)
    def stream_pick(self, tid, index):          self._send("stream_pick", tid, int(index))
    def stop_stream(self, tid):                 self._send("stream_stop", tid)
    def pause_torrent(self, tid):               self._send("pause", tid)
    def resume_torrent(self, tid):              self._send("resume", tid)
    def pause_all(self):                        self._send("pause_all")
    def resume_all(self):                       self._send("resume_all")
    def remove_torrent(self, tid, delete_files=False): self._send("remove", tid, bool(delete_files))
    def set_sequential(self, tid, on):          self._send("sequential", tid, bool(on))
    def recheck(self, tid):                     self._send("recheck", tid)
    def reannounce(self, tid):                  self._send("reannounce", tid)
    def get_files(self, tid):                   self._send("get_files", tid)
    def set_priorities(self, tid, changes):     self._send("set_priorities", tid, dict(changes))
    def get_magnet(self, tid):                  self._send("get_magnet", tid)
    def apply_settings(self, settings):         self._send("apply_settings", dict(settings))

    def shutdown(self):
        self._stop_evt.set()
        self._wake.set()

    # ── internals ────────────────────────────────────────────────────────
    def _emit(self, *event):
        self.events.put(event)

    def _log(self, text, level="info", tid=None):
        log.log({"debug": logging.DEBUG, "info": logging.INFO,
                 "warn": logging.WARNING, "error": logging.ERROR}.get(level, logging.INFO), text)
        self._emit("log", level, text, tid)

    # ── libtorrent session ───────────────────────────────────────────────
    def _session_settings(self) -> dict:
        c = self._cfg
        down = int(c["max_down_kbps"]) * 1024
        up = int(c["max_up_kbps"]) * 1024
        eff_down = down or 50 * 1024 * 1024        # sizing hint when "unlimited"
        eff_up = up or 5 * 1024 * 1024
        recv_buf = min(max(1 * 1024 * 1024, eff_down // 10), 16 * 1024 * 1024)
        send_buf = min(max(1 * 1024 * 1024, eff_up // 10), 16 * 1024 * 1024)
        cache_blocks = min(max(2048, (eff_down * 2) // 16384), 16384)
        cat = lt.alert.category_t
        alert_mask = (cat.error_notification | cat.storage_notification
                      | cat.status_notification | cat.port_mapping_notification)
        return {
            "upload_rate_limit":             up,
            "download_rate_limit":           down,
            "connections_limit":             int(c["max_connections"]),
            "torrent_connect_boost":         100,
            "connection_speed":              60,
            "max_out_request_queue":         2000,
            "request_queue_time":            QUEUE_SEC_STREAMING if self._streaming else QUEUE_SEC,
            "whole_pieces_threshold":        20,
            "aio_threads":                   min(8, (os.cpu_count() or 4)),
            "hashing_threads":               min(4, (os.cpu_count() or 4)),
            "cache_size":                    cache_blocks,
            "active_downloads":              5,
            "active_seeds":                  5,
            "active_limit":                  15,
            "active_dht_limit":              300,
            "active_tracker_limit":          2000,
            "active_lsd_limit":              60,
            "enable_dht":                    bool(c["enable_dht"]),
            "enable_lsd":                    bool(c["enable_lsd"]),
            "enable_upnp":                   bool(c["enable_upnp"]),
            "enable_natpmp":                 bool(c["enable_natpmp"]),
            "announce_to_all_trackers":      True,
            "announce_to_all_tiers":         True,
            "min_announce_interval":         30,
            "upnp_ignore_nonrouters":        True,
            "send_buffer_watermark":         5 * 1024 * 1024,
            "send_buffer_low_watermark":     512 * 1024,
            "send_buffer_watermark_factor":  50,
            "recv_socket_buffer_size":       recv_buf,
            "send_socket_buffer_size":       send_buf,
            "unchoke_slots_limit":           20,
            "num_optimistic_unchoke_slots":  5,
            "choking_algorithm":             0,
            "request_timeout":               30,
            "peer_timeout":                  120,
            "inactivity_timeout":            120,
            "rate_limit_ip_overhead":        False,
            "mixed_mode_algorithm":          lt.bandwidth_mixed_algo_t.peer_proportional,
            "stop_tracker_timeout":          3,        # quit quickly even on a bad network
            "listen_interfaces":             f"0.0.0.0:{int(c['listen_port'])}",
            "alert_mask":                    alert_mask,
        }

    def _create_session(self):
        extra = self._cfg.get("_session_overrides") or {}
        pack = self._session_settings()
        pack.update(extra)
        ses = lt.session(pack)
        if self._cfg["enable_dht"]:
            for node, port in DHT_NODES:
                ses.add_dht_router(node, port)
            ses.start_dht()
        return ses

    # ── persistence ──────────────────────────────────────────────────────
    def _flush_state(self, force=False):
        now = time.monotonic()
        if not (self._dirty or force):
            return
        if not force and now - self._last_state_write < 2.0:
            return
        data = {"version": 1, "torrents": [t.entry() for t in self._torrents.values() if not t.temporary]}
        try:
            atomic_write(self._state_path, json.dumps(data, indent=1).encode("utf-8"))
            self._dirty = False
            self._last_state_write = now
        except Exception as e:
            self._log(f"Could not save the torrent list: {e}", "warn")

    def _restore(self):
        try:
            raw = self._state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except Exception as e:
            self._log(f"Could not read the saved torrent list: {e}", "warn")
            return
        try:
            entries = json.loads(raw).get("torrents", [])
        except Exception as e:
            bad = self._state_path.with_suffix(".json.bad")
            try:
                os.replace(self._state_path, bad)
            except OSError:
                pass
            self._log(f"Saved torrent list was corrupt ({e}); a copy was kept as {bad.name}.", "warn")
            return
        restored = 0
        for e in entries:
            try:
                source = e["source"]
                if e.get("kind") == "file":
                    # The stored copy always lives in <data folder>/torrents/<hash>.torrent.  Look there
                    # first so the list still works after the data folder (the whole portable app) moved.
                    here = self._torrent_dir / f"{e['key']}.torrent"
                    if here.is_file() or not os.path.isfile(source):
                        source = str(here)
                ts = _Torrent(str(e.get("id") or uuid.uuid4().hex[:12]), str(e["key"]),
                              e.get("kind", "magnet"), source, e["dest"],
                              e.get("name", ""), e.get("added_at"))
                ts.user_paused = bool(e.get("paused"))
                ts.sequential = bool(e.get("sequential"))
                ts.finished = bool(e.get("finished"))
                ts.known_done = _nonneg_int(e.get("done_bytes"))
                ts.known_total = _nonneg_int(e.get("total_bytes"))
                if ts.known_done > ts.known_total:
                    ts.known_done = ts.known_total = 0
                if ts.key in self._by_key:
                    continue
                self._register(ts, new=False)
                restored += 1
            except Exception as ex:
                self._log(f"Could not restore an entry of the saved list: {ex}", "warn")
        if restored:
            self._log(f"Restored {restored} torrent(s) from the last session.")

    # ── adding / starting torrents ───────────────────────────────────────
    @staticmethod
    def _ensure_dest(dest):
        if os.path.isdir(dest):
            return
        drive, _ = os.path.splitdrive(dest)
        if drive and not os.path.exists(drive + "\\"):
            raise OSError(f"drive {drive} is not available")
        os.makedirs(dest, exist_ok=True)

    def _build_params(self, ts):
        params = None
        try:
            buf = ts.resume_path.read_bytes() if ts.resume_path and ts.resume_path.exists() else None
        except OSError:
            buf = None
        if buf:
            try:
                params = lt.read_resume_data(buf)
            except Exception as e:
                self._log(f"{ts.label}: saved progress is unreadable ({e}) - files will be re-checked.",
                          "warn", ts.tid)
        if params is None:
            if ts.kind == "file":
                params = lt.add_torrent_params()
                params.ti = lt.torrent_info(ts.source)
            else:
                params = lt.parse_magnet_uri(ts.source)
        elif params.ti is None and ts.kind == "file" and os.path.isfile(ts.source):
            params.ti = lt.torrent_info(ts.source)

        params.save_path = ts.dest
        # New torrents default to paused + auto_managed; this app manages them itself.
        params.flags &= ~lt.torrent_flags.auto_managed
        if ts.user_paused:
            params.flags |= lt.torrent_flags.paused
        else:
            params.flags &= ~lt.torrent_flags.paused
        if ts.sequential:
            params.flags |= lt.torrent_flags.sequential_download
        else:
            params.flags &= ~lt.torrent_flags.sequential_download
        return params

    def _activate(self, ts) -> bool:
        """Hand the torrent to libtorrent.  On failure it stays 'offline' and is retried."""
        ts.last_offline_try = time.monotonic()
        try:
            self._ensure_dest(ts.dest)
            handle = self._session.add_torrent(self._build_params(ts))
            handle.set_max_connections(int(self._cfg["max_connections_per_torrent"]))
        except Exception as e:
            ts.handle = None
            ts.offline_reason = f"Cannot start: {e}"
            return False
        ts.handle = handle
        ts.offline_reason = ""
        ts.last_peers_time = time.monotonic()
        return True

    def _register(self, ts, new: bool) -> bool:
        ts.resume_path = None if ts.temporary else self._resume_dir / f"{ts.key}.fastresume"
        ok = self._activate(ts)
        if not ok and new:
            self._emit("add_failed", f"{ts.label}: {ts.offline_reason}")
            self._log(f"{ts.label}: {ts.offline_reason}", "error")
            return False
        self._torrents[ts.tid] = ts
        self._by_key[ts.key] = ts
        self._dirty = True
        self._emit("added", ts.tid, ts.info())
        if not ok:
            self._log(f"{ts.label}: {ts.offline_reason} (will retry)", "warn", ts.tid)
        elif new:
            self._log(f"Added {ts.label}", "info", ts.tid)
        return True

    def _check_duplicate(self, key, name) -> bool:
        existing = self._by_key.get(key)
        if existing is None:
            return False
        state = "being streamed right now" if existing.temporary else "already in the list"
        self._log(f"{existing.label or name} is {state}.", "info", existing.tid)
        self._emit("duplicate", existing.tid, existing.label)
        return True

    def _cmd_add_magnet(self, uri, dest):
        try:
            key, hint = parse_magnet(uri)
        except ValueError as e:
            self._emit("add_failed", str(e))
            self._log(str(e), "warn")
            return
        if self._check_duplicate(key, hint):
            return
        ts = _Torrent(uuid.uuid4().hex[:12], key, "magnet", uri.strip(), os.path.normpath(dest), hint)
        self._register(ts, new=True)

    def _cmd_add_file(self, path, dest):
        try:
            ti = lt.torrent_info(str(path))
            key, name = ihash_key(ti.info_hashes()), ti.name()
        except Exception as e:
            msg = f"Not a valid .torrent file ({os.path.basename(str(path))}): {e}"
            self._emit("add_failed", msg)
            self._log(msg, "warn")
            return
        if self._check_duplicate(key, name):
            return
        stored = self._torrent_dir / f"{key}.torrent"
        try:
            shutil.copyfile(path, stored)
        except Exception as e:
            self._emit("add_failed", f"Could not read {path}: {e}")
            return
        ts = _Torrent(uuid.uuid4().hex[:12], key, "file", str(stored), os.path.normpath(dest), name)
        self._register(ts, new=True)

    # ── per-torrent commands ─────────────────────────────────────────────
    def _cmd_pause(self, tid):
        ts = self._torrents.get(tid)
        if ts is None or ts.user_paused:
            return
        ts.user_paused = True
        self._dirty = True
        if ts.handle is not None:
            ts.handle.pause()
            ts.next_resume_save = 0.0           # save progress soon
        self._log(f"Paused {ts.label}", "info", tid)

    def _cmd_resume(self, tid):
        ts = self._torrents.get(tid)
        if ts is None:
            return
        was_paused = ts.user_paused
        ts.user_paused = False
        self._dirty = True
        if ts.handle is None:
            if self._activate(ts):
                self._log(f"Started {ts.label}", "info", tid)
            else:
                self._log(f"{ts.label}: {ts.offline_reason}", "warn", tid)
            return
        if was_paused or ts.disk_paused:
            ts.disk_paused = False
            try:
                ts.handle.clear_error()
            except Exception:
                pass
            ts.handle.resume()
            self._log(f"Resumed {ts.label}", "info", tid)

    def _cmd_pause_all(self):
        for tid in list(self._torrents):
            self._cmd_pause(tid)

    def _cmd_resume_all(self):
        for tid in list(self._torrents):
            self._cmd_resume(tid)

    def _cmd_remove(self, tid, delete_files):
        ts = self._torrents.get(tid)
        if ts is None:
            return
        self._end_stream(ts)
        if ts.temporary:                                  # ending the stream already removed it
            return
        self._torrents.pop(tid, None)
        self._by_key.pop(ts.key, None)
        if ts.handle is not None:
            try:
                opts = (lt.session.delete_files | lt.session.delete_partfile) if delete_files else 0
                self._session.remove_torrent(ts.handle, opts)
            except Exception as e:
                self._log(f"{ts.label}: error while removing ({e})", "warn", tid)
        for p in (ts.resume_path, self._torrent_dir / f"{ts.key}.torrent"):
            try:
                if p is not None and Path(p).exists():
                    os.remove(p)
            except OSError:
                pass
        self._dirty = True
        self._log(f"Removed {ts.label}" + (" and deleted its files" if delete_files else ""), "info", tid)
        self._emit("removed", tid)

    def _cmd_sequential(self, tid, on):
        ts = self._torrents.get(tid)
        if ts is None:
            return
        ts.sequential = on
        self._dirty = True
        if ts.handle is not None:
            (ts.handle.set_flags if on else ts.handle.unset_flags)(lt.torrent_flags.sequential_download)
        self._log(f"{ts.label}: {'downloading in order (for watching while it downloads)' if on else 'normal download order'}",
                  "info", tid)

    def _cmd_recheck(self, tid):
        ts = self._torrents.get(tid)
        if ts is not None and ts.handle is not None:
            ts.handle.force_recheck()
            self._log(f"Re-checking files of {ts.label}", "info", tid)

    def _cmd_reannounce(self, tid):
        ts = self._torrents.get(tid)
        if ts is not None and ts.handle is not None:
            self._announce_now(ts)
            self._log(f"Asked trackers and DHT for peers for {ts.label}", "info", tid)

    def _cmd_get_magnet(self, tid):
        ts = self._torrents.get(tid)
        uri = None
        if ts is not None:
            try:
                if ts.handle is not None:
                    uri = lt.make_magnet_uri(ts.handle)
            except Exception:
                uri = None
            if not uri and ts.kind == "magnet":
                uri = ts.source
        self._emit("magnet", tid, uri)

    def _cmd_get_files(self, tid):
        ts = self._torrents.get(tid)
        ti = ts.handle.torrent_file() if (ts is not None and ts.handle is not None) else None
        if ti is None:
            self._emit("files", tid, None)
            return
        fs = _layout(ti)
        try:
            prios = list(ts.handle.get_file_priorities())
            prog = list(ts.handle.file_progress())
        except Exception:
            prios, prog = [], []
        rows = []
        for i in range(fs.num_files()):
            if _is_pad(fs, i):
                continue
            rows.append({"index": i, "path": fs.file_path(i), "size": fs.file_size(i),
                         "priority": prios[i] if i < len(prios) else _PRIO_NORMAL,
                         "done": prog[i] if i < len(prog) else 0})
        self._emit("files", tid, rows)

    def _cmd_set_priorities(self, tid, changes):
        ts = self._torrents.get(tid)
        if ts is None or ts.handle is None:
            return
        try:
            prios = list(ts.handle.get_file_priorities())
            if not prios:
                return
            for idx, pr in changes.items():
                idx = int(idx)
                if 0 <= idx < len(prios):
                    prios[idx] = int(pr)
            ts.handle.prioritize_files(prios)         # must be one entry per file
            ts.next_resume_save = 0.0
            ts.finished = False                        # selection changed -> may need more data
            skipped = sum(1 for p in prios if p == _PRIO_SKIP)
            self._log(f"{ts.label}: file selection updated ({skipped} file(s) skipped)", "info", tid)
        except Exception as e:
            self._log(f"{ts.label}: could not change file selection: {e}", "warn", tid)

    def _cmd_apply_settings(self, new):
        self._cfg.update(new)
        try:
            self._session.apply_settings(self._session_settings())
            for ts in self._torrents.values():
                if ts.handle is not None:
                    ts.handle.set_max_connections(int(self._cfg["max_connections_per_torrent"]))
            self._log("Settings applied.", "debug")
        except Exception as e:
            self._log(f"Could not apply settings: {e}", "warn")

    # ── streaming ────────────────────────────────────────────────────────
    def _cmd_stream(self, uri):
        try:
            key, hint = parse_magnet(uri)
        except ValueError as e:
            self._emit("stream_failed", str(e))
            return
        ts = self._by_key.get(key)
        if ts is not None:
            self._stream_existing(ts)
            return
        folder = self._stream_root / f"{key}-{uuid.uuid4().hex[:6]}"
        ts = _Torrent(uuid.uuid4().hex[:12], key, "magnet", uri.strip(), str(folder), hint)
        ts.temporary = True
        ts.sequential = True
        ts.stream = _Stream()
        if not self._register(ts, new=True):
            self._doomed.append([str(folder), 0.0, 0])

    def _stream_existing(self, ts):
        """The magnet link is already in the list: watch it from there (its files are kept)."""
        job = ts.stream
        if job is None:
            if ts.handle is None:
                self._emit("stream_failed", f"{ts.label}: {ts.offline_reason or 'not started yet'}")
                return
            if ts.user_paused and not ts.finished:
                self._cmd_resume(ts.tid)
            ts.stream = _Stream()
        elif job.state == "ready":
            self._emit("stream_ready", ts.tid, job.video.name, job.url)
        elif job.state == "choosing":
            self._emit("stream_choose", ts.tid, ts.label, job.videos)

    def _cmd_stream_pick(self, tid, index):
        ts = self._torrents.get(tid)
        if ts is not None and ts.stream is not None and ts.stream.state == "choosing" \
                and any(v[0] == index for v in ts.stream.videos):
            self._start_video(ts, index)

    def _cmd_stream_stop(self, tid):
        ts = self._torrents.get(tid)
        if ts is None or ts.stream is None:
            return
        self._log(f"Stopped streaming {ts.label}"
                  + (" and deleted the temporary files." if ts.temporary else "."), "info", tid)
        self._end_stream(ts)

    def _step_streams(self, now):
        """Move every stream on to its next state when it is ready for it."""
        streaming = any(t.stream is not None for t in self._torrents.values())
        if streaming != self._streaming:
            self._streaming = streaming
            self._session.apply_settings({"request_queue_time": QUEUE_SEC_STREAMING if streaming else QUEUE_SEC})
        for ts in list(self._torrents.values()):
            job = ts.stream
            if job is None or ts.handle is None:
                continue
            try:
                if job.state == "metadata" and ts.handle.torrent_file() is not None:
                    self._offer_videos(ts)
                elif job.state == "buffering" and now >= job.next_check:
                    job.next_check = now + 0.25
                    job.pct = job.video.buffered()
                    if job.pct >= 1.0:
                        if self._server is None:
                            self._server = torrent_stream.StreamServer()
                        job.url = self._server.add(job.video)
                        job.state = "ready"
                        self._log(f"{job.video.name} is ready to watch.", "info", ts.tid)
                        self._emit("stream_ready", ts.tid, job.video.name, job.url)
            except Exception as e:
                log.exception("stream of %s failed", ts.label)
                self._fail_stream(ts, f"could not stream it ({e})")

    def _offer_videos(self, ts):
        self._probe_metadata(ts)
        job = ts.stream
        job.videos = _video_files(ts.handle.torrent_file())
        if not job.videos:
            self._fail_stream(ts, "there is no video file in this torrent.")
        elif len(job.videos) == 1:
            self._start_video(ts, job.videos[0][0])
        else:
            job.state = "choosing"
            if ts.temporary:
                # A torrent that wants nothing counts as finished and the seeds hang up, so keep
                # wanting the first video, only slowly, until the user has picked one.
                priorities = [_PRIO_SKIP] * _layout(ts.handle.torrent_file()).num_files()
                priorities[job.videos[0][0]] = _PRIO_NORMAL
                ts.handle.set_download_limit(CHOOSING_BYTES_PER_SEC)
                ts.handle.prioritize_files(priorities)
            self._emit("stream_choose", ts.tid, ts.label, job.videos)

    def _start_video(self, ts, index):
        handle = ts.handle
        ti = handle.torrent_file()
        fs = _layout(ti)
        size, path = fs.file_size(index), fs.file_path(index)
        if ts.temporary:
            keep = max(float(self._cfg["min_free_gb"]), 0.5)
            free = shutil.disk_usage(ts.dest).free / (1024 ** 3)
            if free - size / (1024 ** 3) < keep:
                self._fail_stream(ts, f"not enough free space. The video needs {size / 1024 ** 3:.1f} GB and "
                                      f"{keep:g} GB must stay free, but the drive has {free:.1f} GB.")
                return
            priorities = [_PRIO_SKIP] * fs.num_files()
            priorities[index] = _PRIO_NORMAL
            handle.set_download_limit(0)                    # back to full speed
        else:
            priorities = list(handle.get_file_priorities()) or [_PRIO_NORMAL] * fs.num_files()
            priorities[index] = priorities[index] or _PRIO_NORMAL
        handle.prioritize_files(priorities)

        job = ts.stream
        job.video = torrent_stream.VideoStream(handle, os.path.basename(path), fs.file_offset(index),
                                               size, ti.piece_length())
        job.state = "buffering"
        job.video.request_start()
        ts.play_path = os.path.normpath(os.path.join(ts.dest, path))
        self._log(f"Buffering {job.video.name}…", "info", ts.tid)

    def _fail_stream(self, ts, why):
        message = f"{ts.label}: {why}"
        self._log(message, "warn", ts.tid)
        self._emit("stream_failed", message)
        self._end_stream(ts)

    def _end_stream(self, ts):
        """Close the stream; a torrent that only existed for it is removed together with its files."""
        job = ts.stream
        if job is None:
            return
        ts.stream = None
        if job.video is not None:
            if self._server is not None:
                self._server.remove(job.video)
            job.video.close()
        self._emit("stream_ended", ts.tid)
        if not ts.temporary:
            return
        self._torrents.pop(ts.tid, None)
        self._by_key.pop(ts.key, None)
        if ts.handle is not None:
            try:
                self._session.remove_torrent(ts.handle, lt.session.delete_files | lt.session.delete_partfile)
            except Exception as e:
                self._log(f"{ts.label}: error while removing ({e})", "warn", ts.tid)
        self._doomed.append([ts.dest, time.monotonic() + 0.3, 0])
        self._emit("removed", ts.tid)

    def _delete_stream_folders(self, now):
        """libtorrent deletes its files in the background; remove what is left of the folders."""
        for entry in list(self._doomed):
            path, not_before, tries = entry
            if now < not_before:
                continue
            shutil.rmtree(path, ignore_errors=True)
            if not os.path.exists(path) or tries >= 60:          # still locked: the next start deletes it
                self._doomed.remove(entry)
            else:
                entry[1], entry[2] = now + 1.0, tries + 1

    def _clear_stream_cache(self):
        """Delete what a crash or a power cut may have left behind."""
        try:
            for child in self._stream_root.iterdir():
                if child.is_dir() and _STREAM_FOLDER.fullmatch(child.name):
                    shutil.rmtree(child, ignore_errors=True)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("could not clear the stream cache: %s", e)

    # ── resume data ──────────────────────────────────────────────────────
    def _request_save(self, ts, final=False):
        if ts.handle is None or ts.temporary:
            return
        try:
            if not ts.handle.is_valid() or not ts.handle.has_metadata():
                return
            flags = lt.save_resume_flags_t.save_info_dict
            if final:
                flags = flags | lt.save_resume_flags_t.flush_disk_cache
            ts.handle.save_resume_data(flags)
            self._pending_resume += 1
        except Exception as e:
            log.debug("save_resume_data failed for %s: %s", ts.label, e)

    def _ts_for_handle(self, handle):
        try:
            return self._by_key.get(ihash_key(handle.info_hashes()))
        except Exception:
            return None

    def _on_resume_data(self, a):
        self._pending_resume = max(0, self._pending_resume - 1)
        ts = self._ts_for_handle(a.handle)
        if ts is None:
            try:
                ts = self._by_key.get(ihash_key(a.params.info_hashes))
            except Exception:
                ts = None
        if ts is None:
            return
        try:
            atomic_write(ts.resume_path, lt.write_resume_data_buf(a.params))
        except Exception as e:
            self._log(f"{ts.label}: could not save progress: {e}", "warn", ts.tid)

    # ── alerts ───────────────────────────────────────────────────────────
    def _drain_alerts(self):
        for a in self._session.pop_alerts():
            try:
                self._on_alert(a)
            except Exception:
                log.exception("error while handling alert %s", type(a).__name__)

    def _on_alert(self, a):
        if isinstance(a, _A_READ_PIECE):
            ts = self._ts_for_handle(a.handle)
            if ts is not None and ts.stream is not None and ts.stream.video is not None:
                data = bytes(a.buffer) if a.error.value() == 0 else None
                ts.stream.video.on_piece(int(a.piece), data)
        elif isinstance(a, _A_SAVE_RESUME):
            self._on_resume_data(a)
        elif isinstance(a, _A_SAVE_RESUME_BAD):
            self._pending_resume = max(0, self._pending_resume - 1)
        elif isinstance(a, _A_HASH_FAILED):
            ts = self._ts_for_handle(a.handle)
            if ts is not None:
                ts.hash_fails += 1
                if ts.hash_fails <= 3 or ts.hash_fails % 25 == 0:
                    self._log(f"{ts.label}: piece {a.piece_index} failed verification "
                              f"({ts.hash_fails} so far) - it will be downloaded again.", "warn", ts.tid)
        elif isinstance(a, _A_METADATA):
            ts = self._ts_for_handle(a.handle)
            if ts is not None:
                self._probe_metadata(ts)
                self._dirty = True
                self._request_save(ts)           # keep the metadata even if we crash
                self._log(f"Got the file list for {ts.label}", "info", ts.tid)
        elif isinstance(a, _A_DELETED):
            self._log("Deleted the downloaded files.", "info")
        elif isinstance(a, _A_DELETE_FAILED):
            self._log(f"Could not delete some files: {a.message()}", "warn")
        elif isinstance(a, _A_LISTEN_OK):
            self._log(f"Listening on {a.message()}", "debug")
        elif isinstance(a, _A_LISTEN_BAD):
            self._log(f"Could not listen for incoming connections: {a.message()}", "warn")
        elif isinstance(a, _A_IMPORTANT):
            self._log(a.message(), "warn")
        elif a.category() & lt.alert.category_t.error_notification:
            self._log(a.message(), "debug")

    # ── status sweep ─────────────────────────────────────────────────────
    @staticmethod
    def _free_gb(dest, cache):
        if dest not in cache:
            try:
                cache[dest] = shutil.disk_usage(dest).free / (1024 ** 3)
            except Exception:
                cache[dest] = None
        return cache[dest]

    def _announce_now(self, ts):
        for fn in (ts.handle.force_dht_announce, ts.handle.force_reannounce):
            try:
                fn()
            except Exception:
                pass

    def _probe_metadata(self, ts):
        """Work out name, file count and the file to 'Play' once metadata is known."""
        ti = ts.handle.torrent_file()
        if ti is None:
            return
        fs = _layout(ti)
        n, best_any, best_vid = 0, (-1, None), (-1, None)
        for i in range(fs.num_files()):
            if _is_pad(fs, i):
                continue
            n += 1
            size, path = fs.file_size(i), fs.file_path(i)
            if size > best_any[0]:
                best_any = (size, path)
            if path.lower().endswith(VIDEO_EXTS) and size > best_vid[0]:
                best_vid = (size, path)
        pick = best_vid[1] or best_any[1]
        ts.num_files = n
        ts.play_path = os.path.normpath(os.path.join(ts.dest, pick)) if pick else None
        if ti.name() and ts.name != ti.name():
            ts.name = ti.name()
            self._dirty = True
        ts.meta_done = True

    def _status_of(self, ts, now, free_cache):
        free_gb = self._free_gb(ts.dest, free_cache)
        base = {"name": ts.name, "dest": ts.dest, "free_gb": free_gb, "paused": ts.user_paused,
                "sequential": ts.sequential, "hash_fails": ts.hash_fails,
                "num_files": ts.num_files, "play_path": ts.play_path, "temporary": ts.temporary,
                "stream": None if ts.stream is None else {"state": ts.stream.state, "pct": ts.stream.pct}}

        if ts.handle is None:                               # offline: folder / drive missing
            if not ts.user_paused and now - ts.last_offline_try >= OFFLINE_RETRY_SEC:
                if self._activate(ts):
                    self._log(f"{ts.label} is available again - started.", "info", ts.tid)
            if ts.handle is None:
                known = (min(ts.known_done * 100.0 / ts.known_total, 100.0 if ts.finished else 99.99)
                         if ts.known_total > 0 else 0.0)
                base.update(phase="error", detail=ts.offline_reason or "Not started",
                            progress=known, down_rate=0, up_rate=0,
                            done_bytes=ts.known_done, total_bytes=ts.known_total,
                            eta=None, peers=0, seeds=0, ratio=0.0, finished=ts.finished,
                            has_metadata=ts.meta_done)
                return base

        h = ts.handle
        s = h.status(0)                                     # 0 = skip the expensive per-piece data
        if s.has_metadata and not ts.meta_done:
            self._probe_metadata(ts)
            base.update(name=ts.name, num_files=ts.num_files, play_path=ts.play_path)

        state = int(s.state)
        is_done = bool(s.is_finished)
        lib_paused = bool(s.flags & lt.torrent_flags.paused)

        # ── error handling ─────────────────────────────────────────────
        err = s.error or ""
        if not err:
            try:
                if s.errc.value():
                    err = s.errc.message()
            except Exception:
                pass
        if err and not (ts.user_paused or ts.disk_paused):
            if now - ts.last_retry >= ERROR_RETRY_SEC:
                if ts.last_retry:
                    self._log(f"{ts.label}: retrying after error: {err}", "warn", ts.tid)
                ts.last_retry = now
                try:
                    h.clear_error()
                except Exception:
                    pass
        elif not err:
            ts.last_retry = 0.0

        # ── low-disk watchdog (only while there is still something to download) ──
        min_free = float(self._cfg["min_free_gb"])
        if free_gb is not None and min_free > 0 and not is_done:
            if free_gb < min_free and not ts.disk_paused and not ts.user_paused:
                self._log(f"Only {free_gb:.2f} GB free on that drive - pausing {ts.label}.", "warn", ts.tid)
                h.pause()
                ts.disk_paused = True
            elif ts.disk_paused and free_gb >= min_free + DISK_RESUME_MARGIN_GB:
                self._log(f"{free_gb:.2f} GB free again - resuming {ts.label}.", "info", ts.tid)
                ts.disk_paused = False
                if not ts.user_paused:
                    h.resume()
        elif ts.disk_paused and (is_done or min_free <= 0):
            ts.disk_paused = False
            if not ts.user_paused:
                h.resume()

        # ── network watchdog: only for torrents that should be downloading ──
        active_download = (not ts.user_paused and not ts.disk_paused and not is_done and not err
                           and state in (ST_METADATA, ST_DOWNLOADING))
        if s.num_peers > 0 or not active_download:
            ts.last_peers_time = now
        else:
            stalled = now - ts.last_peers_time
            if stalled > STALL_THRESHOLD_SEC and now - self._last_recovery > RECOVERY_COOLDOWN_SEC:
                self._last_recovery = now
                self._log(f"{ts.label}: no peers for {int(stalled)}s - re-announcing and "
                          f"reopening network sockets.", "warn", ts.tid)
                try:
                    self._session.reopen_network_sockets()
                except Exception:
                    pass
                self._announce_now(ts)

        # ── completion ─────────────────────────────────────────────────
        if ts.temporary:
            if is_done and ts.stream is not None and ts.stream.state == "ready" \
                    and self._cfg["stop_seeding_when_done"] and not ts.user_paused:
                ts.user_paused = True                             # the player can still read it
                h.pause()
        elif is_done and not ts.finished:
            ts.finished = True
            self._dirty = True
            self._log(f"Download complete: {ts.label}", "info", ts.tid)
            self._emit("finished", ts.tid, ts.label)
            self._request_save(ts, final=True)
            if self._cfg["stop_seeding_when_done"] and not ts.user_paused:
                ts.user_paused = True
                h.pause()
                self._log(f"Stopped seeding {ts.label} (as set in Settings).", "info", ts.tid)
        elif not is_done and ts.finished and state == ST_DOWNLOADING:
            ts.finished = False                               # files were removed / selection changed
            self._dirty = True

        # ── periodic progress save ─────────────────────────────────────
        if s.need_save_resume_data and now >= ts.next_resume_save:
            ts.next_resume_save = now + RESUME_SAVE_SEC
            self._request_save(ts)
            self._dirty = True                                # the torrent list carries the last-known progress

        # ── phase + numbers for the GUI ────────────────────────────────
        paused = ts.user_paused or ts.disk_paused
        detail = ""
        if err:
            phase, detail = "error", err
        elif ts.disk_paused:
            phase = "disk"
            detail = f"{free_gb:.2f} GB free (minimum {min_free:g} GB)" if free_gb is not None else ""
        elif ts.user_paused or (lib_paused and not is_done):
            phase = "completed" if is_done else "paused"
        elif state == ST_METADATA:
            phase = "metadata"
        elif state in _CHECKING_STATES:
            phase = "checking"
        elif is_done:
            phase = "seeding"
        else:
            phase = "downloading"

        wanted, wanted_done = s.total_wanted, s.total_wanted_done
        verifying = state in _CHECKING_STATES
        if phase == "checking":
            # While verifying, libtorrent's own progress is the *check* progress (0 % right after a
            # restart).  Show whatever is already known to be on disk so the bar does not flash empty.
            progress = s.progress * 100.0
            if wanted > 0:
                progress = max(progress, min(99.99, wanted_done / wanted * 100.0))
        elif is_done:
            progress = 100.0
        elif wanted > 0:
            progress = min(99.99, wanted_done / wanted * 100.0)
        else:
            progress = 0.0

        shown_done, shown_total = wanted_done, wanted
        if ts.floor_active and verifying:
            # Just (re)started: libtorrent has not yet re-learned what is on disk and can report 0 for a
            # moment.  Keep showing what was known at shutdown until that first verification is over.
            if ts.known_total > 0 and ts.known_done > wanted_done:
                progress = max(progress, min(100.0 if ts.finished else 99.99,
                                             ts.known_done * 100.0 / ts.known_total))
                shown_done, shown_total = ts.known_done, (wanted or ts.known_total)
        elif not verifying:
            ts.floor_active = False
            if wanted > 0 and (wanted_done, wanted) != (ts.known_done, ts.known_total):
                ts.known_done, ts.known_total = wanted_done, wanted          # saved with the torrent list

        down_rate, up_rate, peers, seeds = s.download_rate, s.upload_rate, s.num_peers, s.num_seeds
        if paused or lib_paused:
            # libtorrent stops updating a paused torrent's counters, so they would
            # keep showing the speed it had at the moment it was paused.
            down_rate = up_rate = peers = seeds = 0

        eta = None
        if phase == "downloading" and down_rate > 2048 and wanted > wanted_done:
            eta = (wanted - wanted_done) / down_rate
        ratio = (s.all_time_upload / s.all_time_download) if s.all_time_download > 0 else \
                (s.all_time_upload / wanted if wanted else 0.0)

        base.update(phase=phase, detail=detail, progress=progress,
                    down_rate=down_rate, up_rate=up_rate,
                    done_bytes=shown_done, total_bytes=shown_total, eta=eta,
                    peers=peers, seeds=seeds, ratio=ratio,
                    finished=is_done, has_metadata=bool(s.has_metadata),
                    paused=ts.user_paused, name=ts.name)
        return base

    def _sweep(self, now):
        statuses, free_cache = {}, {}
        totals = {"down": 0, "up": 0, "count": 0, "downloading": 0, "seeding": 0,
                  "paused": 0, "port": self._port}
        for tid, ts in list(self._torrents.items()):
            try:
                st = self._status_of(ts, now, free_cache)
            except Exception as e:
                log.exception("status sweep failed for %s", ts.label)
                st = {"name": ts.name, "dest": ts.dest, "phase": "error", "detail": f"Internal error: {e}",
                      "progress": 0.0, "down_rate": 0, "up_rate": 0, "done_bytes": 0, "total_bytes": 0,
                      "eta": None, "peers": 0, "seeds": 0, "ratio": 0.0, "finished": ts.finished,
                      "paused": ts.user_paused, "sequential": ts.sequential, "free_gb": None,
                      "hash_fails": ts.hash_fails, "num_files": ts.num_files,
                      "play_path": ts.play_path, "has_metadata": ts.meta_done,
                      "temporary": ts.temporary, "stream": None}
            statuses[tid] = st
            totals["count"] += 1
            totals["down"] += st["down_rate"]
            totals["up"] += st["up_rate"]
            if st["phase"] in ("downloading", "metadata", "checking"):
                totals["downloading"] += 1
            elif st["phase"] == "seeding":
                totals["seeding"] += 1
            elif st["phase"] in ("paused", "disk"):
                totals["paused"] += 1
        self._emit("status", statuses, totals)

    # ── main loop ────────────────────────────────────────────────────────
    def _drain_commands(self) -> bool:
        did = False
        while True:
            try:
                cmd = self._cmds.get_nowait()
            except queue.Empty:
                return did
            did = True
            try:
                self._handlers[cmd[0]](*cmd[1:])
            except Exception as e:
                log.exception("command %s failed", cmd[0])
                self._log(f"Internal error in '{cmd[0]}': {e}", "error")

    def run(self):
        try:
            self._session = self._create_session()
        except Exception as e:
            log.exception("could not create the libtorrent session")
            self._emit("fatal", f"Could not start the torrent engine: {e}")
            return
        self._log("Engine started.", "debug")
        self._clear_stream_cache()
        try:
            self._restore()
        except Exception:
            log.exception("restore failed")
            self._log("Could not restore the previous session (see the log file).", "error")

        next_sweep = 0.0
        while not self._stop_evt.is_set():
            try:
                wait = max(0.0, next_sweep - time.monotonic())
                if self._streaming:
                    wait = min(wait, 0.02)                # pieces must reach the player without delay
                self._wake.wait(wait)
                self._wake.clear()
                if self._drain_commands():
                    next_sweep = 0.0                      # show the result of a click right away
                self._drain_alerts()
                now = time.monotonic()
                self._step_streams(now)
                self._delete_stream_folders(now)
                if now >= next_sweep:
                    try:
                        self._port = self._session.listen_port()
                    except Exception:
                        pass
                    self._sweep(now)
                    next_sweep = now + 1.0
                self._flush_state()
            except Exception:
                log.exception("engine loop error")
                time.sleep(0.5)

        self._shutdown()

    def _shutdown(self):
        """Write progress for every torrent (in one batch), then the torrent list."""
        try:
            self._drain_commands_quietly()
            for ts in list(self._torrents.values()):
                self._end_stream(ts)
            deadline = time.monotonic() + 6.0
            while self._doomed and time.monotonic() < deadline:
                self._drain_alerts()
                self._delete_stream_folders(time.monotonic())
                time.sleep(0.05)
            if self._server is not None:
                self._server.close()
            self._session.pause()
            self._pending_resume = 0
            for ts in self._torrents.values():
                self._request_save(ts, final=True)
            deadline = time.monotonic() + 12.0
            while self._pending_resume > 0 and time.monotonic() < deadline:
                self._drain_alerts()
                time.sleep(0.05)
            self._drain_alerts()
        except Exception:
            log.exception("error while saving progress on shutdown")
        self._flush_state(force=True)
        self._torrents.clear()
        self._by_key.clear()
        self._session = None                              # libtorrent shuts down when released
        self._log("Engine stopped.", "debug")
        self._emit("stopped")

    def _drain_commands_quietly(self):
        """Commands queued just before quitting (e.g. a pause) still count."""
        try:
            self._drain_commands()
        except Exception:
            pass
