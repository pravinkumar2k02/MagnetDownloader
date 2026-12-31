# -*- coding: utf-8 -*-
"""
Magnet Downloader - streaming
=============================
Lets a video player watch a file while the torrent is still downloading it.  No
GUI in here; torrent_engine.py creates and closes the streams.

  VideoStream    one video file inside one torrent.  Reading from any position asks
                 libtorrent for the pieces there first ("deadlines"), waits for
                 them and returns the bytes.
  StreamServer   a web server on 127.0.0.1 that hands those bytes to the player.
                 It understands Range requests, which is what makes seeking work.

The address of a stream contains a random token and the server only listens on
this PC, so nothing else on the network can reach it.
"""
from __future__ import annotations

import logging
import secrets
import select
import socket
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

import libtorrent as lt

log = logging.getLogger("MagnetDownloader")

READAHEAD_BYTES = 24 * 1024 * 1024     # how far ahead of the player pieces are asked for
START_BYTES     = 6 * 1024 * 1024      # needed from the beginning before the player is opened
TAIL_BYTES      = 1 * 1024 * 1024      # ...and from the end (MP4 and MKV keep their index there)
LOST_REPLY_SEC  = 3.0                  # ask again if a finished piece was never handed over

CONTENT_TYPES = {
    ".mkv": "video/x-matroska", ".mp4": "video/mp4", ".m4v": "video/mp4", ".avi": "video/x-msvideo",
    ".mov": "video/quicktime", ".webm": "video/webm", ".wmv": "video/x-ms-wmv", ".flv": "video/x-flv",
    ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".vob": "video/mpeg", ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
}


class StreamClosed(Exception):
    """The stream was stopped, or the player hung up, while waiting for data."""


class VideoStream:
    """One video file of a torrent.  Thread-safe: the web server reads, the engine delivers pieces."""

    def __init__(self, handle, name: str, offset: int, size: int, piece_length: int):
        self.handle = handle
        self.name = name
        self.offset = offset              # where the file starts inside the torrent's data
        self.size = size
        self.piece_length = piece_length
        self.first_piece = offset // piece_length
        self.last_piece = (offset + max(size, 1) - 1) // piece_length
        self.readahead = min(max(READAHEAD_BYTES // piece_length, 3), 64)
        self.max_cached = max(self.readahead * 3, 8)
        self.token = secrets.token_urlsafe(16)
        self.closed = False
        self._cond = threading.Condition()
        self._cache: "OrderedDict[int, bytes]" = OrderedDict()     # piece -> its bytes
        self._readers: dict = {}          # reader id -> the piece it is at (higher id = newer)
        self._asked: dict = {}            # piece -> when libtorrent was asked for it
        self._next_reader = 0

    # ── before the player opens ──────────────────────────────────────────
    def start_pieces(self) -> list:
        """The pieces that should be on disk before the player is started: the start and the end."""
        head_end = (self.offset + min(self.size, START_BYTES) - 1) // self.piece_length
        tail_start = (self.offset + self.size - min(self.size, TAIL_BYTES)) // self.piece_length
        head = list(range(self.first_piece, head_end + 1))
        tail = [p for p in range(tail_start, self.last_piece + 1) if p > head_end]
        return head + tail

    def request_start(self):
        for i, piece in enumerate(self.start_pieces()):
            self.handle.set_piece_deadline(piece, i * 100)

    def buffered(self) -> float:
        """0..1: how much of what start_pieces() lists has arrived."""
        need = self.start_pieces()
        return sum(1 for p in need if self.handle.have_piece(p)) / len(need)

    # ── reading ──────────────────────────────────────────────────────────
    def open_reader(self) -> int:
        with self._cond:
            self._next_reader += 1
            return self._next_reader

    def close_reader(self, reader: int):
        with self._cond:
            if self._readers.pop(reader, None) is not None and not self.closed:
                self._schedule()

    def read(self, reader: int, position: int, cancelled=lambda: False) -> bytes:
        """Bytes of the video from `position` up to the end of the piece that holds it.  Blocks until
        that piece has been downloaded; raises StreamClosed if there is no point in waiting any more."""
        start = self.offset + position
        piece = start // self.piece_length
        with self._cond:
            if self.closed:
                raise StreamClosed()
            if self._readers.get(reader) != piece:
                self._readers[reader] = piece
                self._schedule()
            while piece not in self._cache:
                if self.closed or cancelled():
                    raise StreamClosed()
                asked = self._asked.get(piece)
                if asked is None:                                   # dropped from the cache again
                    self._ask(piece, 0)
                elif time.monotonic() - asked > LOST_REPLY_SEC and self.handle.have_piece(piece):
                    self._asked[piece] = time.monotonic()
                    self.handle.read_piece(piece)
                self._cond.wait(0.2)
            self._cache.move_to_end(piece)
            data = self._cache[piece]
        begin = start - piece * self.piece_length
        end = min(len(data), self.offset + self.size - piece * self.piece_length)
        return data[begin:end]

    def _ask(self, piece: int, deadline_ms: int):
        self._asked[piece] = time.monotonic()
        self.handle.set_piece_deadline(piece, deadline_ms, lt.torrent_handle.alert_when_available)

    def _schedule(self):
        """Ask for the pieces every reader needs next and forget the ones nobody needs any more (the
        player jumped somewhere else).  The newest reader is served first.  Call with the lock held."""
        wanted: dict = {}
        for rank, reader in enumerate(sorted(self._readers, reverse=True)):
            first = self._readers[reader]
            for i in range(self.readahead):
                piece = first + i
                if piece > self.last_piece:
                    break
                wanted.setdefault(piece, rank * 2000 + i * 150)
        for piece in [p for p in self._asked if p not in wanted]:
            del self._asked[piece]
            self.handle.reset_piece_deadline(piece)
        for piece, ms in wanted.items():
            if piece not in self._asked and piece not in self._cache:
                self._ask(piece, ms)

    # ── from the engine ──────────────────────────────────────────────────
    def on_piece(self, piece: int, data):
        """libtorrent handed over a piece (data is None if it could not)."""
        with self._cond:
            if self.closed:
                return
            self._asked.pop(piece, None)
            if data is not None:
                self._cache[piece] = data
                self._cache.move_to_end(piece)
                while len(self._cache) > self.max_cached:
                    self._cache.popitem(last=False)
            self._cond.notify_all()

    def close(self):
        with self._cond:
            if self.closed:
                return
            self.closed = True
            self._cache.clear()
            self._asked.clear()
            self._cond.notify_all()
        try:
            self.handle.clear_piece_deadlines()
        except Exception:
            pass                                                    # the torrent is already gone


def parse_range(header: str, size: int):
    """A "Range:" header -> (first, last) byte, inclusive.  None means "send the whole file" (no or
    unusable header); ValueError means the range lies outside the file."""
    if not header or not header.startswith("bytes=") or "," in header:
        return None
    first, dash, last = header[6:].strip().partition("-")
    if not dash:
        return None
    try:
        if not first:                                               # "-500": the last 500 bytes
            length = int(last)
            if length <= 0:
                raise ValueError("empty range")
            return max(0, size - length), size - 1
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError:
        return None
    if start >= size or end < start:
        raise ValueError("range outside the file")
    return start, min(end, size - 1)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.debug("stream server: " + fmt, *args)

    def do_HEAD(self):
        self._serve(body=False)

    def do_GET(self):
        self._serve(body=True)

    def _hung_up(self) -> bool:
        try:
            if not select.select([self.connection], [], [], 0)[0]:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def _serve(self, body: bool):
        token = self.path.lstrip("/").split("/", 1)[0]
        stream = self.server.streams.get(token)
        if stream is None or stream.closed:
            self.send_error(404)
            return
        try:
            span = parse_range(self.headers.get("Range", ""), stream.size)
        except ValueError:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{stream.size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        first, last = span or (0, stream.size - 1)
        ext = "." + stream.name.rsplit(".", 1)[-1].lower()
        self.send_response(206 if span else 200)
        self.send_header("Content-Type", CONTENT_TYPES.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(last - first + 1))
        self.send_header("Accept-Ranges", "bytes")
        if span:
            self.send_header("Content-Range", f"bytes {first}-{last}/{stream.size}")
        self.end_headers()
        if not body:
            return
        reader = stream.open_reader()
        try:
            position = first
            while position <= last:
                chunk = stream.read(reader, position, self._hung_up)[:last - position + 1]
                if not chunk:
                    raise StreamClosed()
                self.wfile.write(chunk)
                position += len(chunk)
        except (StreamClosed, OSError):
            self.close_connection = True                            # the promised length was not sent
        except Exception:
            log.exception("streaming %s failed", stream.name)
            self.close_connection = True
        finally:
            stream.close_reader(reader)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request, client_address):
        log.debug("stream server: connection error", exc_info=True)


class StreamServer:
    """Serves any number of VideoStreams on a random local port."""

    def __init__(self):
        self._httpd = _Server(("127.0.0.1", 0), _Handler)
        self._httpd.streams = {}
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="StreamServer", daemon=True)
        self._thread.start()

    def add(self, stream: VideoStream) -> str:
        """Publish a stream -> the address to give to the player."""
        self._httpd.streams[stream.token] = stream
        return f"http://127.0.0.1:{self._httpd.server_port}/{stream.token}/{quote(stream.name)}"

    def remove(self, stream: VideoStream):
        self._httpd.streams.pop(stream.token, None)

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()
