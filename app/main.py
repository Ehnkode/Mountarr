#!/usr/bin/env python3
"""
APP_NAME - expose an Xtream Codes VOD catalog (movies + series) as an HTTP
directory tree that rclone's "http" backend can mount, so Plex/Jellyfin/Emby
scan it like regular files and stream them live.

    /Movies/Title (Year) {tmdb-123}/Title (Year).mkv
    /TV Shows/Show (Year) {tmdb-456}/Season 01/Show (Year) - s01e01.mkv
    /_status    JSON progress
    /healthz    plain "ok" (no auth, for container health checks)

Pure Python standard library. Designed and tested against Dispatcharr's Xtream
output, works with any Xtream-compatible source you are allowed to use.

Key ideas
  * Real file sizes: Xtream does not report sizes, but a mount needs them.
    Sizes are probed in the background (HEAD, fallback GET Range 0-0), stored
    persistently, and only files with a known size are listed. No fake sizes,
    so seeking always works.
  * Sizes are stored per stream id AND per path, so they survive providers /
    Dispatcharr re-creating their VOD entries with new ids.
  * Connection budget: playback, scanner reads and size probes share one
    CONNECTION_LIMIT. Playback always wins, probes only use idle slots.
  * Chunked upstream reads: client ranges are split into small, *completed*
    range requests. Some upstreams (e.g. Dispatcharr) keep a session hanging
    when a request is aborted mid-transfer, which stalls the next read.
  * At most two upstream connections per file, the second only while a slot
    is free: when a player/scanner seeks, the older connection is replaced
    instead of queued.
"""
import base64
import calendar
import contextlib
import errno
import hashlib
import hmac
import http.client
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "Mountarr"
VERSION = "1.8.1"
REPO = "Ehnkode/Mountarr"


# --------------------------------------------------------------------------- #
# Configuration (environment variables)
# --------------------------------------------------------------------------- #
def _env(names, default):
    for name in (names if isinstance(names, (list, tuple)) else [names]):
        v = os.environ.get(name)
        if v is not None and v.strip() != "":
            return v.strip()
    return default


def _env_bool(names, default):
    return _env(names, "true" if default else "false").lower() in ("1", "true", "yes", "on")


def _env_ids(names):
    return {x.strip() for x in _env(names, "").split(",") if x.strip()}


class Config:
    def __init__(self):
        # legacy names (DISPATCHARR_URL, XC_USER, XC_PASS) are still accepted
        self.xtream_url = _env(["XTREAM_URL", "DISPATCHARR_URL"], "http://127.0.0.1:9191").rstrip("/")
        self.user = _env(["XTREAM_USER", "XC_USER"], "")
        self.password = _env(["XTREAM_PASS", "XC_PASS"], "")
        self.bind = _env("BIND", "0.0.0.0")
        self.port = int(_env("PORT", "8899"))
        self.data_dir = _env("DATA_DIR", "/data")
        self.auth_token = _env("AUTH_TOKEN", "")
        # built-in rclone mount: used when MOUNT_DIR is mapped and /dev/fuse is available
        self.mount_dir = _env("MOUNT_DIR", "/mountarr").rstrip("/") or "/mountarr"
        self.builtin_mount = _env_bool("BUILTIN_MOUNT", True)
        # owner of the files in the mount; 99:100 is nobody:users on Unraid
        uid, gid = _env("PUID", "99"), _env("PGID", "100")
        self.puid, self.pgid = (uid if uid.isdigit() else "99"), (gid if gid.isdigit() else "100")

        self.movies_dir = _env("MOVIES_DIR_NAME", "Movies")
        self.series_dir = _env("SERIES_DIR_NAME", "TV Shows")
        self.enable_movies = _env_bool("ENABLE_MOVIES", True)
        self.enable_series = _env_bool("ENABLE_SERIES", True)
        self.movie_categories = _env_ids("MOVIE_CATEGORIES")
        self.series_categories = _env_ids("SERIES_CATEGORIES")
        self.name_strip_regex = _env("NAME_STRIP_REGEX", "")
        self.add_tmdb_tag = _env_bool("ADD_TMDB_TAG", True)
        self.merge_versions = _env_bool("MERGE_VERSIONS", False)  # same TMDB id -> one folder, several versions
        # watchlist mode: titles on these lists are included in mode "selected"
        self.watchlist_plex = _env_bool("WATCHLIST_PLEX", False)  # uses PLEX_TOKEN
        self.trakt_client_id = _env("TRAKT_CLIENT_ID", "")
        self.trakt_list = _env("TRAKT_LIST", "")  # user, user/watchlist, user/<list> or a trakt.tv link
        # Plex collections made by Mountarr
        self.collection_categories = {"movie": [], "series": []}  # category ids that become a collection
        self.collection_watchlist = _env_bool("COLLECTION_WATCHLIST", False)
        self.collection_watchlist_title = _env("COLLECTION_WATCHLIST_TITLE", "On my watchlist")
        self.collection_auto = []   # collections built from the source's data: new_movies, top_movies, new_episodes
        self.collection_names = {}  # collection id -> title shown in Plex instead of the default
        self.collection_custom = {}  # "my:<n>" -> {"title", "kind", "on", "keys": [title keys]}, made in the UI
        self.list_unknown_size = _env_bool("LIST_UNKNOWN_SIZE", False)

        self.catalog_refresh_h = float(_env("CATALOG_REFRESH_HOURS", "6"))
        self.series_info_ttl_h = float(_env("SERIES_INFO_TTL_HOURS", "168"))
        self.series_delay = float(_env("SERIES_INFO_DELAY_SECONDS", "1"))

        # total connections to the upstream (playback + scanner + probes)
        legacy = _env("MAX_UPSTREAM_CONNECTIONS", "")
        self.connection_limit = max(1, int(_env("CONNECTION_LIMIT", str(int(legacy) + 1) if legacy else "2")))
        self.probe_workers = max(1, int(_env("PROBE_WORKERS", "1")))
        if self.connection_limit > 1:  # always keep one slot free for playback
            self.probe_workers = min(self.probe_workers, self.connection_limit - 1)
        self.probe_delay = float(_env("PROBE_DELAY_SECONDS", "0.5"))
        self.chunk_size = int(float(_env("CHUNK_MB", "8")) * 1024 * 1024)  # 0 = plain passthrough
        self.header_cache_gb = float(_env("HEADER_CACHE_GB", "20"))  # start/end of each file on disk, 0 = off
        self.prefetch = _env_bool("PREFETCH", True)  # warm up the header cache while nothing is read
        self.upstream_timeout = float(_env("UPSTREAM_TIMEOUT_SECONDS", "30"))  # connect + first answer
        # a running stream that sends nothing this long is reopened at the same spot (same slot)
        self.stall_timeout = max(3.0, float(_env("STALL_TIMEOUT_SECONDS", "10")))
        # a catalog refresh that loses more than this share of titles waits for a confirmation (0 = off)
        self.shrink_percent = float(_env("CATALOG_SHRINK_PERCENT", "20"))
        self.save_interval = float(_env("SAVE_INTERVAL_SECONDS", "300"))

        # optional Plex integration
        self.plex_url = _env("PLEX_URL", "").rstrip("/")
        self.plex_token = _env("PLEX_TOKEN", "")
        self.plex_library_path = _env("PLEX_LIBRARY_PATH", "").rstrip("/")  # mount root as Plex sees it
        self.plex_section_movies = _env("PLEX_SECTION_MOVIES", "")
        self.plex_section_series = _env("PLEX_SECTION_SERIES", "")
        self.plex_auto_scan = _env_bool(["AUTO_SCAN", "PLEX_AUTO_SCAN"], True)  # Plex and Jellyfin/Emby
        self.plex_empty_trash = _env_bool("PLEX_EMPTY_TRASH", True)  # after scans, see plex_trash_tick()
        self.plex_scan_interval = float(_env("PLEX_SCAN_INTERVAL_MINUTES", "30")) * 60
        self.plex_scan_delay = float(_env("PLEX_SCAN_DELAY_MINUTES", "15")) * 60  # > rclone --dir-cache-time

        # optional Jellyfin / Emby scan trigger (same API for both)
        self.jellyfin_url = _env(["JELLYFIN_URL", "EMBY_URL"], "").rstrip("/")
        self.jellyfin_api_key = _env(["JELLYFIN_API_KEY", "EMBY_API_KEY"], "")
        self.jellyfin_library_path = _env(["JELLYFIN_LIBRARY_PATH", "EMBY_LIBRARY_PATH"], "").rstrip("/")

        self.ui_password = _env("UI_PASSWORD", "")
        self.update_check = _env_bool("UPDATE_CHECK", True)  # asks GitHub for the latest release twice a day

        # optional .strm export (Jellyfin / Emby / Kodi)
        self.strm_enabled = _env_bool("STRM_ENABLED", False)
        self.strm_dir = _env("STRM_DIR", "/strm")
        # address of Mountarr as the media server reaches it; empty = the address the web UI was
        # opened with; "direct" = links straight to the source (with the login in every file)
        self.strm_base_url = _env("STRM_BASE_URL", "").rstrip("/")
        self.strm_detected_url = ""  # remembered from the web UI's address
        self.strm_nfo = _env_bool("STRM_NFO", True)  # .nfo with title, year, TMDB id and poster link

        # library selection (managed in the web UI, stored in settings.json)
        self.mode = "all"                 # "all" | "selected"
        self.disabled_categories = {"movie": [], "series": []}   # used in mode "all"
        self.included_categories = {"movie": [], "series": []}   # used in mode "selected"
        self.excluded_titles = []         # title keys hidden in mode "all"
        self.included_titles = []         # title keys shown in mode "selected"

        self.debug = _env_bool("DEBUG", False)

    # settings editable in the web UI: key -> (attribute, type, scale)
    EDITABLE = {
        "xtream_url": ("xtream_url", str, None), "user": ("user", str, None),
        "password": ("password", str, None),
        "movies_dir": ("movies_dir", str, None), "series_dir": ("series_dir", str, None),
        "enable_movies": ("enable_movies", bool, None), "enable_series": ("enable_series", bool, None),
        "name_strip_regex": ("name_strip_regex", str, None), "add_tmdb_tag": ("add_tmdb_tag", bool, None),
        "merge_versions": ("merge_versions", bool, None), "debug": ("debug", bool, None),
        "watchlist_plex": ("watchlist_plex", bool, None), "trakt_client_id": ("trakt_client_id", str, None),
        "trakt_list": ("trakt_list", str, None),
        "collection_categories": ("collection_categories", dict, None),
        "collection_watchlist": ("collection_watchlist", bool, None),
        "collection_watchlist_title": ("collection_watchlist_title", str, None),
        "collection_auto": ("collection_auto", list, None),
        "collection_names": ("collection_names", dict, None),
        "collection_custom": ("collection_custom", dict, None),
        "catalog_refresh_hours": ("catalog_refresh_h", float, None),
        "connection_limit": ("connection_limit", int, None), "probe_workers": ("probe_workers", int, None),
        "probe_delay_seconds": ("probe_delay", float, None),
        "chunk_mb": ("chunk_size", float, 1024 * 1024),
        "header_cache_gb": ("header_cache_gb", float, None),
        "prefetch": ("prefetch", bool, None),
        "plex_url": ("plex_url", str, None), "plex_token": ("plex_token", str, None),
        "plex_library_path": ("plex_library_path", str, None),
        "plex_section_movies": ("plex_section_movies", str, None),
        "plex_section_series": ("plex_section_series", str, None),
        "plex_auto_scan": ("plex_auto_scan", bool, None),
        "plex_empty_trash": ("plex_empty_trash", bool, None),
        "jellyfin_url": ("jellyfin_url", str, None), "jellyfin_api_key": ("jellyfin_api_key", str, None),
        "jellyfin_library_path": ("jellyfin_library_path", str, None),
        "update_check": ("update_check", bool, None),
        "plex_scan_interval_minutes": ("plex_scan_interval", float, 60),
        "plex_scan_delay_minutes": ("plex_scan_delay", float, 60),
        "strm_enabled": ("strm_enabled", bool, None),
        "strm_base_url": ("strm_base_url", str, None),
        "strm_detected_url": ("strm_detected_url", str, None),
        "strm_nfo": ("strm_nfo", bool, None),
        "mode": ("mode", str, None),
        "disabled_categories": ("disabled_categories", dict, None),
        "included_categories": ("included_categories", dict, None),
        "excluded_titles": ("excluded_titles", list, None),
        "included_titles": ("included_titles", list, None),
    }
    SECRET = {"password", "plex_token", "jellyfin_api_key", "trakt_client_id"}

    def apply(self, d):
        """Apply a (partial) settings dict. Returns the set of keys that changed."""
        changed = set()
        for k, v in (d or {}).items():
            if k not in self.EDITABLE:
                continue
            attr, typ, scale = self.EDITABLE[k]
            if k in self.SECRET and v == "********":
                continue  # unchanged secret placeholder from the UI
            if typ is bool:
                v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
            elif typ in (int, float):
                v = typ(v) * (scale or 1)
                v = int(v) if attr == "chunk_size" else v
            elif typ is str:
                v = str(v).strip()
                if attr in ("xtream_url", "plex_url", "plex_library_path", "strm_base_url",
                            "jellyfin_url", "jellyfin_library_path"):
                    v = v.rstrip("/")
            elif not isinstance(v, typ):
                continue
            if attr == "mode" and v not in ("all", "selected"):
                continue
            if getattr(self, attr) != v:
                setattr(self, attr, v)
                changed.add(k)
        self.connection_limit = max(1, int(self.connection_limit))
        self.probe_workers = max(1, int(self.probe_workers))
        if self.connection_limit > 1:
            self.probe_workers = min(self.probe_workers, self.connection_limit - 1)
        return changed

    def editable(self, hide_secrets=True):
        out = {}
        for k, (attr, typ, scale) in self.EDITABLE.items():
            v = getattr(self, attr)
            if scale:
                v = round(v / scale, 3)
            if hide_secrets and k in self.SECRET and v:
                v = "********"
            out[k] = v
        return out

    @property
    def settings_file(self):
        return os.path.join(self.data_dir, "settings.json")

    @property
    def state_file(self):
        return os.path.join(self.data_dir, "state.json")

    @property
    def plex_enabled(self):
        return bool(self.plex_url and self.plex_token and self.plex_library_path)

    @property
    def jellyfin_enabled(self):
        return bool(self.jellyfin_url and self.jellyfin_api_key)

    @property
    def scan_enabled(self):
        return self.plex_enabled or self.jellyfin_enabled


C = Config()


def write_json(path, data, private=False, backup=False, **kw):
    """Replace `path` so that a power cut leaves either the old or the new file, never a broken
    one: written to .tmp, flushed to disk, then renamed. `backup` keeps the previous file as .bak."""
    tmp = path + ".tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, **kw)
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        with contextlib.suppress(OSError):
            os.remove(tmp)  # no half-written leftovers
        if e.errno != errno.ENOSPC or not os.path.isfile(path):
            raise
        # the disk takes no new files (Unraid: below the share's minimum free space), but the
        # existing file can still be rewritten; the .bak of the last save covers a power cut
        with open(path, "r+", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, **kw)
            f.truncate()
            f.flush()
            os.fsync(f.fileno())
        return
    if backup and os.path.isfile(path) and os.path.getsize(path) > 0:
        os.replace(path, path + ".bak")
    os.replace(tmp, path)
    try:
        dfd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        try:
            os.fsync(dfd)  # the rename itself is on disk
        finally:
            os.close(dfd)
    except OSError:
        pass


def read_json(path):
    """Contents of `path`, or of its .bak when the file is missing or broken. FileNotFoundError
    when neither exists."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        if not os.path.isfile(path + ".bak"):
            raise
        if not isinstance(e, FileNotFoundError):
            log(f"{os.path.basename(path)} unreadable ({type(e).__name__}), using the backup")
        with open(path + ".bak", encoding="utf-8") as f:
            return json.load(f)


def load_settings():
    try:
        C.apply(read_json(C.settings_file))
    except FileNotFoundError:
        pass
    except Exception as e:
        print("Could not read settings.json:", e, flush=True)


def save_settings():
    os.makedirs(C.data_dir, exist_ok=True)
    try:
        write_json(C.settings_file, C.editable(hide_secrets=False), private=True, backup=True, indent=2)
    except OSError as e:
        if e.errno != errno.ENOSPC:
            raise
        raise Refused(f"The disk with {C.data_dir} is full, settings not saved. Free some space on it.") from e


class UIPassword:
    """The web UI password: UI_PASSWORD, else the one set on the first visit (stored as a salted
    PBKDF2 hash in DATA_DIR/auth.json; delete that file and restart to set a new one)."""
    ROUNDS = 200_000

    COOKIE = "mountarr_session"
    SESSION_DAYS = 30

    def __init__(self):
        self.stored = None  # {"salt", "hash", "rounds"}
        self._key = None  # signs the login cookies, kept in auth.json
        self.ok = set()  # sha256 of Authorization headers that passed, saves PBKDF2 on every request
        self.lock = threading.Lock()

    @property
    def file(self):
        return os.path.join(C.data_dir, "auth.json")

    def load(self):
        try:
            d = read_json(self.file)
            if isinstance(d.get("key"), str) and len(d["key"]) >= 32:
                self._key = d["key"]
            if all(isinstance(d.get(k), str) and d[k] for k in ("salt", "hash")):
                self.stored = {"salt": d["salt"], "hash": d["hash"], "rounds": int(d.get("rounds") or self.ROUNDS)}
        except FileNotFoundError:
            pass
        except Exception as e:
            log("auth.json unreadable:", type(e).__name__)

    @property
    def needed(self):
        """True while no password exists at all: the UI only offers to set one."""
        return not C.ui_password and not self.stored

    def is_set(self):
        return not self.needed

    def check(self, pw):
        if C.ui_password:
            return hmac.compare_digest(pw.encode(), C.ui_password.encode())
        st = self.stored
        if not st:
            return False
        h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(st["salt"]), st["rounds"]).hex()
        return hmac.compare_digest(h, st["hash"])

    def check_header(self, header):
        tag = hashlib.sha256(header.encode()).hexdigest()
        if tag in self.ok and not C.ui_password:
            return True
        try:
            _, _, pw = base64.b64decode(header[6:]).decode("utf-8", "replace").partition(":")
        except Exception:
            return False
        if not self.check(pw):
            return False
        if not C.ui_password:
            with self.lock:
                if len(self.ok) > 50:
                    self.ok.clear()
                self.ok.add(tag)
        return True

    def set(self, pw):
        with self.lock:
            if not self.needed:
                raise Refused("A password is already set.")
            if len(pw) < 8:
                raise Refused("At least 8 characters.")
            salt = os.urandom(16)
            st = {"salt": salt.hex(), "rounds": self.ROUNDS,
                  "hash": hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, self.ROUNDS).hex()}
            self._save(st)
            self.stored = st
        log("Web UI password set")

    def _save(self, st):
        os.makedirs(C.data_dir, exist_ok=True)
        write_json(self.file, dict(st or {}, key=self.key), private=True)

    @property
    def key(self):
        if not self._key:
            self._key = os.urandom(32).hex()
            try:
                self._save(self.stored)
            except OSError as e:  # logins then last until the next restart
                log("auth.json not written:", e)
        return self._key

    def _sign(self, exp):
        # the password is part of it: a new password (or UI_PASSWORD) ends every login
        pw = C.ui_password or (self.stored or {}).get("hash", "")
        return hmac.new(bytes.fromhex(self.key), f"{exp}|{pw}".encode(), hashlib.sha256).hexdigest()

    def cookie(self, secure=False):
        """Set-Cookie value for a new login."""
        exp = int(time.time()) + self.SESSION_DAYS * 86400
        return (f"{self.COOKIE}={exp}.{self._sign(exp)}; Max-Age={self.SESSION_DAYS * 86400}; Path=/; "
                f"HttpOnly; SameSite=Strict{'; Secure' if secure else ''}")

    def cookie_ok(self, header):
        if self.needed:
            return False
        for part in (header or "").split(";"):
            name, _, val = part.strip().partition("=")
            if name != self.COOKIE:
                continue
            exp, _, sig = val.partition(".")
            if exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, self._sign(int(exp))):
                return True
        return False


class Refused(Exception):
    """A request the API turns down, with the reason shown to the user (HTTP 400)."""


UIP = UIPassword()
USER_AGENT = f"{APP_NAME.lower()}/{VERSION}"
_poster_index = {}  # kind -> (catalog list, {id: poster url})
_poster_cache = {}  # url -> (content type, bytes); small FIFO, browsers cache the rest
SECURITY_HEADERS = {
    "Cache-Control": "no-store", "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                               "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'",
}
FIRST_PIECE = 512 * 1024  # first upstream piece of every read, doubled until CHUNK_MB
MOUNT_HANG = float(os.environ.get("MOUNT_HANG_SECONDS", "60"))  # mount check unanswered this long = hung
STREAM_WAIT = 45  # seconds a read may wait for a free upstream connection (below rclone's --timeout 1m)
SHARE_WAIT = 2  # a second reader of a file waits this long for its own slot before replacing the first
FILE_READERS = 2  # parallel upstream connections per file
STALL_RETRIES = 3  # reconnects of one read when the source stops sending (after 1, 2, 3 s)
CACHE_HEAD = 8 * 1024 * 1024  # most of the start that is kept (media analysis plus rclone read-ahead)
CACHE_HEAD_FIRST = 1024 * 1024  # fetched at first; grows when scanners read further
CACHE_TAIL = 2 * 1024 * 1024  # MP4 index / MKV cues at the end of the file (at least this much)
CACHE_TAIL_MAX = 16 * 1024 * 1024
CACHE_MIN_FREE = 10 * 1000 ** 3  # never fill the disk: keep at least this much free (and 5 %)
MIN_VALID_SIZE = 1024 * 1024  # anything below 1 MB is treated as an error page / placeholder

MIME = {
    "mp4": "video/mp4", "m4v": "video/mp4", "mkv": "video/x-matroska",
    "avi": "video/x-msvideo", "ts": "video/mp2t", "mov": "video/quicktime",
    "webm": "video/webm", "wmv": "video/x-ms-wmv", "flv": "video/x-flv",
}


LOG_BUFFER = deque(maxlen=1000)  # (seq, line) for the log page in the web UI
_log_seq = [0]
_log_lock = threading.Lock()
_CRED_PATH = re.compile(r"/(movie|series|live)/[^/\s]+/[^/\s]+/")


def redact(line):
    line = _CRED_PATH.sub(r"/\1/***/***/", line)
    for secret in (C.password, C.plex_token, C.jellyfin_api_key, C.auth_token, C.ui_password, C.trakt_client_id):
        if secret and len(secret) >= 3:
            line = line.replace(secret, "***")
    return line


def log(*a):
    line = redact(time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a))
    with _log_lock:
        _log_seq[0] += 1
        LOG_BUFFER.append((_log_seq[0], line))
    print(line, flush=True)


def dlog(*a):
    if C.debug:
        log("[debug]", *a)


# --------------------------------------------------------------------------- #
# Naming helpers
# --------------------------------------------------------------------------- #
_year_end_re = re.compile(r"[\s\-_.(\[]*((?:19|20)\d{2})[)\]]?\s*$")
_bad_chars = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


MAX_TITLE_BYTES = 180


def clean(s):
    s = unicodedata.normalize("NFC", str(s or ""))
    s = _bad_chars.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip(" .")


def title_year(name, year_field=None, strip_re=None):
    name = str(name or "").strip()
    if strip_re:
        name = strip_re.sub("", name).strip()
    year = None
    m = _year_end_re.search(name)
    if m:
        year = m.group(1)
        name = name[: m.start()].strip()
    if year_field:
        y = re.search(r"(19|20)\d{2}", str(year_field))
        if y:
            year = y.group(0)
    name = clean(name)
    if len(name.encode()) > MAX_TITLE_BYTES:  # folder and file names must stay below 255 bytes
        name = name.encode()[:MAX_TITLE_BYTES].decode("utf-8", "ignore").rstrip(" .")
    return name or "Unknown", year


def base_name(title, year):
    return f"{title} ({year})" if year else title


_VER_TOKENS = re.compile(r"(?<![A-Za-z0-9])(2160p|4k|uhd|1080p|720p|480p|hdr10\+?|hdr|dolby vision|dv|"
                         r"hevc|x265|h\.?265|3d|multi|dual|omu|ov|german|deutsch|english)(?![A-Za-z0-9])", re.I)
_VER_PREFIX = re.compile(r"^\s*[\[(]?([A-Za-z]{2,3})[\])]?\s*[-|:]\s+")

_VER_NAMES = {"uhd": "4K", "2160p": "4K", "4k": "4K", "1080p": "1080p", "720p": "720p", "480p": "480p",
              "h265": "HEVC", "h.265": "HEVC", "x265": "HEVC", "dolby vision": "DV", "multi": "Multi",
              "dual": "Dual", "omu": "OmU", "ov": "OV", "german": "German", "deutsch": "German",
              "english": "English", "3d": "3D"}


def version_label(raw_name):
    """Short label for one version of a movie, from what the provider put in its name:
    'DE - Film (2020) 4K' -> 'DE 4K'. Empty when nothing tells the versions apart."""
    raw = str(raw_name or "")
    parts = []
    m = _VER_PREFIX.match(raw)
    if m:
        parts.append(m.group(1).upper())
    for t in _VER_TOKENS.findall(raw):
        t = _VER_NAMES.get(t.lower(), t.upper())
        if t not in parts:
            parts.append(t)
    return clean(" ".join(parts)) if parts else ""


def tmdb_tag(item):
    if not C.add_tmdb_tag:
        return ""
    t = str(item.get("tmdb") or "").strip()
    return f" {{tmdb-{t}}}" if t.isdigit() and t != "0" else ""


def to_ts(v):
    """Unix time from 1700000000, "1700000000" or "2023-05-01 10:00:00"; None when unknown or far ahead."""
    try:
        v = int(float(v))
    except (TypeError, ValueError):
        m = re.match(r"\s*(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?))?", str(v or ""))
        if not m:
            return None
        try:
            t = time.strptime(f"{m.group(1)} {(m.group(2) or '00:00')[:5]}", "%Y-%m-%d %H:%M")
            v = int(calendar.timegm(t))
        except ValueError:
            return None
    if v <= 0 or v > time.time() + 86400:  # a date years ahead would stay "new" forever
        return None
    return min(v, int(time.time()))


def img_of(*vals):
    for v in vals:
        v = str(v or "").strip()
        if v.startswith(("http://", "https://")):
            return v
    return ""


def rating_of(v, five=None):
    """Rating out of 10 from 7.4, "7,4", "74" (percent) or, without one, the 5-star rating."""
    for x, scale in ((v, 1), (five, 2)):
        try:
            r = float(str(x).replace(",", ".")) * scale
        except (TypeError, ValueError):
            continue
        if 10 < r <= 100 and scale == 1:
            r /= 10
        if 0 < r <= 10:
            return round(r, 1)
    return None


def ext_of(v):
    m = re.match(r"\s*\.?([A-Za-z0-9]{2,5})(?![A-Za-z0-9])", str(v or ""))  # "mkv?token=1" -> "mkv"
    return m.group(1).lower() if m else "mp4"


def num_of(v):
    """A whole number from 3, "3", "E03", "1.0" or "Staffel 2"; None without one."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v) if v >= 0 else None
    m = re.search(r"\d+", str(v or ""))
    return int(m.group(0)) if m else None


def id_sort(x):
    return int(x["id"]) if str(x["id"]).isdigit() else 0


def html_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# --------------------------------------------------------------------------- #
# Upstream access
# --------------------------------------------------------------------------- #
class UpstreamDown(Exception):
    """Upstream refuses connections / cannot be resolved."""


class UpstreamBusy(UpstreamDown):
    """Upstream answers "too many requests": it is at its connection limit, not the title's fault."""

    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.code = code


BUSY_CODES = (429,)  # 503 etc. can also mean a dead link, so those still count against the title
BUSY_MSG = "Source busy"


def unreachable(e):
    r = getattr(e, "reason", e)
    return isinstance(r, (ConnectionRefusedError, socket.gaierror)) or isinstance(e, ConnectionRefusedError)


def upstream_request(url, method="GET", headers=None, timeout=None):
    h = {"User-Agent": USER_AGENT}
    h.update(headers or {})
    return urllib.request.urlopen(urllib.request.Request(url, method=method, headers=h),
                                  timeout=timeout or C.upstream_timeout)


def xc_api(action, **params):
    q = {"username": C.user, "password": C.password, "action": action}
    q.update(params)
    url = f"{C.xtream_url}/player_api.php?{urllib.parse.urlencode(q)}"
    with upstream_request(url, timeout=180) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def stall_timeout(r):
    """From the first answer on, a source that sends nothing for STALL_TIMEOUT_SECONDS counts as
    stalled (the connect itself keeps UPSTREAM_TIMEOUT_SECONDS: Dispatcharr may need a while)."""
    try:
        r.fp.raw._sock.settimeout(C.stall_timeout)
    except Exception:
        pass


def creds_path():
    return f"{urllib.parse.quote(C.user, safe='')}/{urllib.parse.quote(C.password, safe='')}"


_why = threading.local()  # why the last size lookup of this thread found nothing


def _note(e):
    if isinstance(e, urllib.error.HTTPError):
        _why.reason = f"HTTP {e.code}"
    elif isinstance(e, TimeoutError) or "timed out" in str(getattr(e, "reason", e)):
        _why.reason = "timeout"
    else:
        _why.reason = type(getattr(e, "reason", e)).__name__


def reason_text(r):
    """A failure reason as people (and a provider's support) read it."""
    m = re.fullmatch(r"HTTP (\d+)", r or "")
    if m:
        c = int(m.group(1))
        return (f"not found ({c})" if c in (404, 410) else f"refused ({c})" if c in (401, 403)
                else f"server error ({c})" if c >= 500 else f"error {c}")
    return {"timeout": "no answer", "small": "empty file", "nosize": "no file size"}.get(r or "", r or "")


def probe_size(url, keep_head=None, used=None):
    """Real size via HEAD, fallback GET Range 0-0. None = not determinable for this file.
    With keep_head(size) -> cache part name, the start of the file is fetched right away and
    kept in the header cache: the media server's first read then costs nothing.
    Raises UpstreamDown only when the upstream itself is unreachable."""
    _why.reason = "nosize"
    if keep_head:
        try:
            with upstream_request(url, "GET", {"Range": f"bytes=0-{HC.head - 1}"}) as r:
                m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
                if r.status == 206 and m and int(m.group(1)) >= MIN_VALID_SIZE:
                    size = int(m.group(1))
                    data = r.read(HC.head + 1)
                    if len(data) == min(HC.head, size):
                        HC.put(keep_head(size), data, used)
                    return size
        except Exception as e:
            dlog("Range GET failed:", type(e).__name__)
            _note(e)
            if isinstance(e, urllib.error.HTTPError) and e.code in BUSY_CODES:
                raise UpstreamBusy(e.code)
            if unreachable(e):
                raise UpstreamDown(str(e))
    try:
        with upstream_request(url, "HEAD") as r:
            cl = r.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) >= MIN_VALID_SIZE:
                return int(cl)
    except Exception as e:
        dlog("HEAD failed:", type(e).__name__)
        if unreachable(e):
            raise UpstreamDown(str(e))
    try:
        with upstream_request(url, "GET", {"Range": "bytes=0-0"}) as r:
            m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
            if m and int(m.group(1)) >= MIN_VALID_SIZE:
                return int(m.group(1))
            cl = r.headers.get("Content-Length")
            if r.status == 200 and cl and cl.isdigit() and int(cl) >= MIN_VALID_SIZE:
                return int(cl)
            if m or cl:
                _why.reason = "small"
    except Exception as e:
        # HTTP errors / timeouts usually affect only this title -> count as failure,
        # never block the whole queue on one broken file.
        dlog("Range GET failed:", type(e).__name__)
        _note(e)
        if isinstance(e, urllib.error.HTTPError) and e.code in BUSY_CODES:
            raise UpstreamBusy(e.code)
        if unreachable(e):
            raise UpstreamDown(str(e))
    return None


# --------------------------------------------------------------------------- #
# Connection budget
# --------------------------------------------------------------------------- #
class Slots:
    """Shared upstream connection budget. Streams wait for a slot, probes only take idle ones."""

    def __init__(self, limit):
        self.limit = limit
        self.cv = threading.Condition()
        self.streams = 0
        self.probes = 0

    def acquire_stream(self, timeout):
        end = time.time() + timeout
        with self.cv:
            while self.streams + self.probes >= self.limit:
                left = end - time.time()
                if left <= 0:
                    return False
                self.cv.wait(left)
            self.streams += 1
            return True

    def release_stream(self):
        with self.cv:
            self.streams -= 1
            self.cv.notify_all()

    def try_acquire_probe(self):
        with self.cv:
            # with limit 1 probes run only while nothing streams
            if self.streams + self.probes >= self.limit:
                return False
            self.probes += 1
            return True

    def release_probe(self):
        with self.cv:
            self.probes -= 1
            self.cv.notify_all()


# --------------------------------------------------------------------------- #
# Header cache
# --------------------------------------------------------------------------- #
def drop_page_cache(fh):
    """Keep cache files out of the host's page cache, so they never push out memory others need."""
    try:
        os.posix_fadvise(fh.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    except (AttributeError, OSError):
        pass


class HeaderCache:
    """Keeps the start and the end of every file on disk. Media analysis (Plex, Jellyfin, Emby)
    only reads these parts, so a scan costs one upstream request per file and a rescan none.
    Least recently used parts are dropped when the size limit is reached."""

    def __init__(self):
        self.lock = threading.Lock()
        self.index = {}  # name -> [bytes, last use]
        self.total = 0
        self.hits = self.misses = 0
        self.loaded = False
        self.inflight = {}  # name -> Event, one upstream fetch per part
        self.head = CACHE_HEAD_FIRST  # learned: how much of the start scanners read

    @property
    def dir(self):
        return os.path.join(C.data_dir, "cache")

    @property
    def limit(self):
        return int(max(0.0, C.header_cache_gb) * 1e9)

    def load(self):
        try:
            os.makedirs(self.dir, exist_ok=True)
            idx = {}
            for e in os.scandir(self.dir):
                if e.name.endswith(".part") and e.is_file():
                    st = e.stat()
                    idx[e.name] = [st.st_size, st.st_mtime]
                elif e.name.endswith(".tmp"):
                    os.remove(e.path)
            try:  # the learned start size, so it doesn't start over at 1 MB after a restart
                with open(os.path.join(self.dir, "head.txt")) as fh:
                    self.head = max(CACHE_HEAD_FIRST, min(CACHE_HEAD, int(fh.read())))
            except (OSError, ValueError):
                pass
            with self.lock:
                self.index = idx
                self.total = sum(v[0] for v in idx.values())
                self.loaded = True
            if idx:
                log(f"Header cache: {len(idx)} parts, {self.total / 1e9:.1f} GB")
            self.trim()
        except OSError as e:
            log("Header cache unavailable:", e)

    def saw_head(self, upto):
        """Learn the first fetch size from where the last 20 scans stopped reading (`upto`):
        enough for three out of four of them, in steps of 512 KB, 1 MB at least. Readers that
        need more grow the cached start themselves."""
        self.head_log = (getattr(self, "head_log", []) + [upto])[-20:]
        if len(self.head_log) == 20:
            need = sorted(self.head_log)[14]
            need += -need % (512 * 1024)
            head, self.head = self.head, max(CACHE_HEAD_FIRST, min(CACHE_HEAD, need))
            self.head_log = []
            if self.head != head:
                try:
                    with open(os.path.join(self.dir, "head.txt"), "w") as fh:
                        fh.write(str(self.head))
                except OSError:
                    pass

    @staticmethod
    def region(size, start):
        """(part, first byte, end byte exclusive) of the cached part that would hold `start`,
        else None. The end part grows to wherever the scanner starts reading (up to CACHE_TAIL_MAX),
        so its first byte is only a minimum here."""
        head = min(CACHE_HEAD, size)
        if start < head:
            return "h", 0, head
        if size > head and start >= max(size - CACHE_TAIL_MAX, head):
            first = min(start - start % (1024 * 1024), size - CACHE_TAIL)
            return "t", max(first, head), size
        return None

    @staticmethod
    def name(f, size, part):
        return f"{HeaderCache.key(f)}-{size}-{part}.part"

    @staticmethod
    def key(f):
        return hashlib.sha1(f["url"].split("/", 3)[-1].encode()).hexdigest()[:20]

    def forget(self, key, size):
        """Delete the parts of the file `key` cached for any size other than `size` (the source
        replaced the file)."""
        with self.lock:
            drop = [n for n in self.index if n.startswith(key + "-") and n.split("-")[1] != str(size)]
            for n in drop:
                self.total -= self.index.pop(n)[0]
        for n in drop:
            try:
                os.remove(os.path.join(self.dir, n))
            except OSError:
                pass

    def prune(self, keep):
        """Delete the parts of files that are no longer in the library (`keep`: their keys)."""
        with self.lock:
            drop = [n for n in self.index if n.split("-", 1)[0] not in keep]
            for n in drop:
                self.total -= self.index.pop(n)[0]
        for n in drop:
            try:
                os.remove(os.path.join(self.dir, n))
            except OSError:
                pass
        if drop:
            log(f"Header cache: removed {len(drop)} parts of titles that are gone")
        return len(drop)

    def get(self, name):
        if not self.loaded or not self.limit:
            return None
        with self.lock:
            if name not in self.index:
                self.misses += 1
                return None
        try:
            with open(os.path.join(self.dir, name), "rb") as fh:
                data = fh.read()
                drop_page_cache(fh)
        except OSError:
            with self.lock:
                v = self.index.pop(name, None)
                self.total -= v[0] if v else 0
            return None
        now = time.time()
        with self.lock:
            self.hits += 1
            if name in self.index:
                self.index[name][1] = now
        try:
            os.utime(os.path.join(self.dir, name), (now, now))  # keeps the LRU order across restarts
        except OSError:
            pass
        return data

    def room(self):
        """Bytes the cache may use: the setting, but never so much that the disk runs full."""
        try:
            du = shutil.disk_usage(self.dir)
        except OSError:
            return self.limit
        keep = max(CACHE_MIN_FREE, du.total * 0.05)
        return max(0, min(self.limit, self.total + du.free - keep))

    def peek(self, name):
        """A part's bytes without counting it as used."""
        try:
            with open(os.path.join(self.dir, name), "rb") as fh:
                data = fh.read()
                drop_page_cache(fh)
                return data
        except OSError:
            return None

    def make_room(self, n, used, budget):
        """Push out warmed parts nobody has read that rank below `used` (oldest first) until `n`
        more bytes fit into `budget`. Nothing is removed when that isn't enough."""
        with self.lock:
            need = self.total + n - budget
            drop = []
            for name, (size, t) in sorted(self.index.items(), key=lambda kv: kv[1][1]):
                if need <= 0 or t >= min(used, WARM_BASE):
                    break
                drop.append(name)
                need -= size
            if need > 0:
                return False
            for name in drop:
                self.total -= self.index.pop(name)[0]
        for name in drop:
            try:
                os.remove(os.path.join(self.dir, name))
            except OSError:
                pass
        return True

    def put(self, name, data, used=None):
        if not self.loaded or not self.limit:
            return
        if self.room() < self.total + len(data):
            self.trim()
            if self.room() < self.total + len(data):
                if not getattr(self, "_full_logged", False):
                    log("Header cache: the disk is almost full, not caching more (keeps "
                        f"{CACHE_MIN_FREE // 1000 ** 3} GB free)")
                    self._full_logged = True
                return
        self._full_logged = False
        path = os.path.join(self.dir, name)
        try:
            with open(path + ".tmp", "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fdatasync(fh.fileno())
                drop_page_cache(fh)
            if used:
                os.utime(path + ".tmp", (used, used))  # the LRU order survives restarts
            os.replace(path + ".tmp", path)
        except OSError as e:
            with contextlib.suppress(OSError):
                os.remove(path + ".tmp")
            if e.errno != errno.ENOSPC:
                dlog("Header cache write failed:", e)
            elif time.time() - getattr(self, "_refused_t", 0) > 3600:  # once an hour
                log("Header cache: the disk refuses new files (full), nothing cached meanwhile")
                self._refused_t = time.time()
            return
        with self.lock:
            old = self.index.get(name)
            self.total += len(data) - (old[0] if old else 0)
            self.index[name] = [len(data), used or time.time()]
        if self.total > self.limit:
            self.trim()

    def trim(self):
        room = self.room()
        with self.lock:
            if self.total <= room:
                return
            goal = room * 0.9
            drop = []
            for name, (n, _) in sorted(self.index.items(), key=lambda kv: kv[1][1]):
                if self.total <= goal:
                    break
                drop.append(name)
                self.total -= n
                del self.index[name]
        for name in drop:
            try:
                os.remove(os.path.join(self.dir, name))
            except OSError:
                pass

    def info(self):
        with self.lock:
            n = self.hits + self.misses
            out = {"enabled": bool(self.limit), "loaded": self.loaded, "files": len(self.index), "bytes": self.total,
                   "limit": self.limit, "hit_rate": round(self.hits / n, 3) if n else None}
        # what the whole library would take: every start, and the end for about half the files
        out["full_size"] = len(S.visible) * (self.head + CACHE_TAIL)  # what the warm-up loads
        try:
            out["disk_free"] = shutil.disk_usage(self.dir).free
        except OSError:
            out["disk_free"] = None
        return out


HC = HeaderCache()


def media_stem(path):
    """File name without folder, extension and URL quoting: a media server playing
    "/x/Movies/A (2020)/A (2020).mkv", ".../A (2020).strm" or "http://…/A%20(2020).mkv" plays the same file."""
    name = urllib.parse.unquote(str(path or "").split("?")[0]).replace("\\", "/").rsplit("/", 1)[-1]
    return os.path.splitext(name)[0].lower()


class Activity:
    """What is being read right now, for the dashboard: playback, media scans, prefetch and
    size lookups, plus the last few finished ones."""
    LABEL = {"play": "Playing", "scan": "Media scan", "analysis": "Analysis", "prefetch": "Warm-up",
             "probe": "Size lookup"}
    BIG = 16 * 1024 * 1024  # a read this long is playback or a media server's analysis, not a scan
    LONG = 300  # seconds of reading one file that count as playback when no media server can be asked

    def __init__(self):
        self.lock = threading.Lock()
        self.now = {}
        self.last_busy = time.time()  # last read other than the warm-up
        self.recent = deque(maxlen=30)
        self.seq = 0
        self.runs = {}  # path -> [start, end, bytes] of reading it without a longer break
        self.plays = {}  # path -> {"since", "seen": when the media server last said so, "bytes", "server"}
        self.sessions = (0.0, None)  # (when asked, file names the media server plays, None: unknown)
        self.ask_lock = threading.Lock()

    def quiet(self):
        """Seconds since anything other than the warm-up read."""
        with self.lock:
            if any(a["kind"] != "prefetch" for a in self.now.values()):
                return 0.0
            return time.time() - self.last_busy

    def start(self, kind, f, cached=False):
        with self.lock:
            if kind != "prefetch":
                self.last_busy = time.time()
            self.seq += 1
            self.now[self.seq] = {"kind": kind, "path": f.get("path", ""), "start": time.time(),
                                  "bytes": 0, "src": 0, "cached": cached}
            return self.seq

    def update(self, aid, kind=None, add=0, cached=None, at=None, src=0):
        """add: bytes sent to the reader; src: of those, bytes that came from the source."""
        with self.lock:
            a = self.now.get(aid)
            if a:
                a["bytes"] += add
                a["src"] += src
                if at is not None:
                    a["at"], a["size"] = at
                    a["ats"] = [a["at"]]
                if kind:
                    a["kind"] = kind
                if cached is not None:
                    a["cached"] = cached

    @staticmethod
    def _played_files():
        """Files Plex or Jellyfin/Emby play right now: {media_stem: server name}, None when neither is
        set up or answers. Their own analysis (thumbnails, intro/credits markers, loudness) is no playback session."""
        names, asked = {}, False
        if C.plex_url and C.plex_token:
            try:
                url = f"{C.plex_url}/status/sessions?{urllib.parse.urlencode({'X-Plex-Token': C.plex_token})}"
                req = urllib.request.Request(url, headers={"Accept": "application/json", "X-Plex-Product": APP_NAME,
                                                           "X-Plex-Client-Identifier": APP_NAME.lower()})
                with urllib.request.urlopen(req, timeout=5) as r:
                    mc = json.loads(r.read() or b"{}").get("MediaContainer") or {}
                for m in mc.get("Metadata") or []:
                    for media in m.get("Media") or []:
                        for part in media.get("Part") or []:
                            names[media_stem(part.get("file"))] = "Plex"
                asked = True
            except Exception as e:
                dlog("Plex sessions not read:", type(e).__name__)
        if C.jellyfin_url and C.jellyfin_api_key:
            try:
                req = urllib.request.Request(f"{C.jellyfin_url}/Sessions", headers={
                    "X-Emby-Token": C.jellyfin_api_key, "User-Agent": USER_AGENT,
                    "Authorization": f'MediaBrowser Token="{C.jellyfin_api_key}"'})
                with urllib.request.urlopen(req, timeout=5) as r:
                    sessions = json.loads(r.read() or b"[]")
                name = jellyfin_name()
                for ses in sessions:
                    item = (ses or {}).get("NowPlayingItem") or {}
                    names[media_stem(item.get("Path"))] = name  # a .strm file or a URL with .strm export
                    for src in item.get("MediaSources") or []:
                        names[media_stem((src or {}).get("Path"))] = name
                asked = True
            except Exception as e:
                dlog("Jellyfin/Emby sessions not read:", type(e).__name__)
        names.pop("", None)
        return names if asked else None

    def played(self, path):
        """The name of the media server that plays `path` right now, False: none does, None: can't tell.
        Asked at most every 10 s, the answer serves all reads in between (one question at a time)."""
        with self.ask_lock:
            t, names = self.sessions
            if time.time() - t > 10:
                names = self._played_files()
                self.sessions = (time.time(), names)
        if names is None:
            return None
        return names.get(media_stem(path)) or False

    def peek(self, path):
        """played() from the last answer, without waiting: an older one is renewed in the background."""
        t, names = self.sessions
        if time.time() - t > 10 and self.ask_lock.acquire(blocking=False):
            def ask():
                try:
                    self.sessions = (time.time(), self._played_files())
                finally:
                    self.ask_lock.release()
            threading.Thread(target=ask, daemon=True).start()
        return None if names is None else names.get(media_stem(path)) or False

    def _playing(self, path, server, start, read, t):
        """The media server plays `path`: one playback while it keeps doing so (2 min of grace)."""
        pl = self.plays.get(path)
        if not pl or t - pl["seen"] > 120:
            pl = self.plays[path] = {"since": start, "seen": t, "bytes": read, "server": server or ""}
            self.plays = {k: v for k, v in self.plays.items() if t - v["seen"] < 600}
        pl["seen"], pl["server"] = max(pl["seen"], t), server or pl["server"]
        return pl

    _meta = {}  # path -> meta(path), looked up once per file

    @classmethod
    def meta(cls, path):
        """Kind, title key, poster and size of a file in the tree, for the dashboard."""
        cache = cls._meta
        m = cache.get(path)
        if m is None:
            parts = path.split("/")
            kind = "series" if parts[0] == C.series_dir else "movie"
            folder = parts[1] if len(parts) > 2 else os.path.splitext(parts[-1])[0]
            tag = re.search(r"\{tmdb-(\d+)\}", folder)
            key = kind[0] + ":" + re.sub(r"\s*\{tmdb-\d+\}", "", folder).strip().lower()
            with S.lock:
                items = S.movies if kind == "movie" else S.series
                size = S.sizes.get((S.files.get(path) or {}).get("key"))
            near = [it for it in items if tag and str(it.get("tmdb") or "") == tag.group(1)]
            hit = [it for it in near or items if S.title_key(kind, it) == key]
            art = next((it for it in hit if it.get("img")), None)
            m = {"kind": kind, "key": key if hit else "", "size": size,
                 "poster": f"api/poster/{kind}/{urllib.parse.quote(str(art['id']))}" if art else ""}
            if len(cache) > 200:
                cache.clear()
            cache[path] = m
        return m

    def end(self, aid):
        with self.lock:
            a = self.now.pop(aid, None)
            if not a:
                return
            if a["kind"] != "prefetch":
                self.last_busy = time.time()
            a["end"] = time.time()
            run = None
            if a["kind"] == "play":
                p = a["path"]
                r = self.runs.get(p)
                if r and a["start"] - r[1] < 30:
                    r[1], r[2] = max(r[1], a["end"]), r[2] + a["bytes"]
                else:
                    self.runs = {k: v for k, v in self.runs.items() if a["end"] - v[1] < 60}
                    r = self.runs[p] = [a["start"], a["end"], a["bytes"]]
                run = (r[1] - r[0], r[0], r[2])
        if a["kind"] in ("play", "scan") and "at" in a:
            at, size = a["at"], a.get("size") or 0
            dlog(f"Read {self.title(a['path'])}: from byte {at:,} of {size:,}, {a['bytes']:,} bytes sent, "
                 f"{a['src']:,} from the source, {a['end'] - a['start']:.1f}s")
        if a["kind"] in ("play", "scan") and a["bytes"] < self.BIG:
            with self.lock:  # a short read of a file that plays (the cached end, a seek, the stop): part of it
                pl = self.plays.get(a["path"])
                if pl and a["start"] - pl["seen"] < 60:
                    pl["bytes"] += a["bytes"]
                    a["kind"] = "play"
                else:
                    a["kind"] = "scan"  # a short read past the cached start: a scanner, not a viewer
        elif a["kind"] == "play":
            # asking the media server takes up to seconds: not in the reader's thread, whose
            # connection carries the next read
            threading.Thread(target=self._classify, args=(a, *run), daemon=True).start()
            return
        self._finish(a)

    def _classify(self, a, run, start, read):
        """Long reads come from players and from the media server's own analysis: only what it
        really plays (or, with no media server to ask, reads for minutes) is playback."""
        seen = self.played(a["path"])
        if seen if seen is not None else run >= self.LONG:
            with self.lock:
                pl = self.plays.get(a["path"])
                if pl and a["end"] - pl["seen"] <= 120:
                    pl["bytes"] += a["bytes"]
                self._playing(a["path"], seen if isinstance(seen, str) else "", start, read, a["end"])
            WARM.saw_play(a["path"])
        else:
            a["kind"] = "analysis"
        self._finish(a)

    def _finish(self, a):
        with self.lock:
            last = self.recent[0] if self.recent else None
            if last and last["path"] == a["path"] and last["kind"] == a["kind"] and a["end"] - last["end"] < 30:
                last.update(end=a["end"], bytes=last["bytes"] + a["bytes"], src=last["src"] + a["src"],
                            cached=last["cached"] and a["cached"], ats=last.get("ats", []) + a.get("ats", []))
                return  # one scanner reading start and end of the same file: one line
            self.recent.appendleft(a)

    def reading(self, path):
        """Someone other than the prefetch reads `path` right now."""
        with self.lock:
            return any(a["path"] == path and a["kind"] != "prefetch" for a in self.now.values())

    @staticmethod
    def title(path):
        stem = os.path.splitext(path.rsplit("/", 1)[-1])[0]
        return re.sub(r"\s*\{tmdb-\d+\}", "", stem)

    def info(self):
        t = time.time()
        with self.lock:
            now = sorted(self.now.values(), key=lambda a: a["start"])
            recent = [a for a in self.recent if t - a["end"] < 900]  # older lines only clutter the view
            for a in now:  # a long read in progress: does the media server play it?
                seen = self.peek(a["path"]) if a["kind"] == "play" and a["bytes"] >= self.BIG else None
                if seen:
                    r = self.runs.get(a["path"])
                    cont = r and a["start"] - r[1] < 30
                    self._playing(a["path"], seen, r[0] if cont else a["start"], r[2] if cont else 0, t)
            plays = {p: dict(v) for p, v in self.plays.items() if t - v["seen"] < 120}
            watching = set(plays)

        def row(a, done):
            label = self.LABEL.get(a["kind"], a["kind"])
            if a["kind"] == "play" and not done and a["path"] not in watching:
                label = "Reading"  # not yet known: playback, a scanner or the media server's analysis
            return {"kind": a["kind"], "label": label, "title": self.title(a["path"]),
                    "path": a["path"], "bytes": a["bytes"], "src": a.get("src", 0), "cached": a["cached"],
                    "ats": sorted(set(a.get("ats", [])))[:6], "size": a.get("size"),
                    "seconds": round((a["end"] if done else t) - a["start"], 1),
                    "ago": round(t - a["end"]) if done else None}
        # several playback pieces of one file are one line
        seen, rows = set(), []
        for a in reversed(now):
            k = (a["kind"], a["path"])
            if k not in seen:
                seen.add(k)
                rows.append(row(a, False))
        playing = []
        for p, pl in sorted(plays.items(), key=lambda x: x[1]["since"]):
            live = [a for a in now if a["path"] == p and a["kind"] == "play"]
            playing.append({"title": self.title(p), "path": p, "server": pl["server"], "seconds": round(t - pl["since"]),
                            "bytes": pl["bytes"] + sum(a["bytes"] for a in live), **self.meta(p)})
        return {"now": rows, "recent": [row(a, True) for a in recent[:20]], "playing": playing}


ACT = Activity()


class NoSlot(Exception):
    pass


LOADED = threading.local()  # .waited: the last load_part of this thread got another loader's part


def check_size(f, r):
    """Compare the total size in the source's answer with the known one. A source that replaced
    a file (new encode, other release) gets the new size listed and the old cache parts dropped,
    instead of a size that no longer fits and breaks playback near the end."""
    m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
    if not m:
        return
    total, old = int(m.group(1)), S.sizes.get(f["key"])
    if old and total != old and total >= MIN_VALID_SIZE:
        log(f"Size changed at the source: {ACT.title(f['path']) if f.get('path') else f['key']} "
            f"{old:,} -> {total:,} bytes, listing the new size")
        S.record_size(f["key"], total)
        HC.forget(HC.key(f), total)
        if C.scan_enabled and f.get("path"):
            with S.lock:  # the media server reads the new file's details at its next partial scan
                S.plex_new.setdefault("/".join(f["path"].split("/")[:2]), time.time())
        if f.get("path"):
            M.refresh([f["path"].rpartition("/")[0]])  # rclone would list the old size for --dir-cache-time


def load_part(f, name, first, stop, turn, used=None):
    """Bytes first..stop-1 of a file in one upstream request, stored in the header cache.
    `turn(f)` is a context manager that yields a truthy value once a connection slot is ours.
    Concurrent loaders of the same part wait for the first one. None = bad upstream answer."""
    LOADED.waited = False
    while True:
        with HC.lock:
            ev = HC.inflight.get(name)
            if ev is None:
                ev = HC.inflight[name] = threading.Event()
                break
        ev.wait(60)
        data = HC.get(name)
        if data is not None and len(data) >= stop - first:
            LOADED.waited = True  # another loader brought it
            return data
    try:
        with turn(f) as ok:
            if not ok:
                raise NoSlot()
            with upstream_request(f["url"], "GET", {"Range": f"bytes={first}-{stop - 1}"}) as r:
                if r.status != 206:
                    log("Upstream error: range request ignored (status", r.status, ")")
                    return None
                check_size(f, r)
                data = r.read(stop - first + 1)
            if len(data) != stop - first:
                return None
            HC.put(name, data, used)
            return data
    finally:
        with HC.lock:
            HC.inflight.pop(name, None)
        ev.set()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    try:
        write_json(path, data)
    except OSError as e:
        dlog("Could not save", os.path.basename(path), e)


EPISODE_RE = re.compile(r" - s(\d+)e(\d+)", re.I)
WARM_BASE = 1.5e9  # cache parts with a last use before this were warmed and never read


def _vint(b, i, marker=False):
    """EBML variable-length number at b[i]: (value, next index). marker=True keeps the length
    marker (element ids)."""
    first, n = b[i], 1
    while n <= 8 and not first & (0x100 >> n):
        n += 1
    if n > 8 or i + n > len(b):
        raise ValueError("bad EBML number")
    v = first if marker else first & ((0x100 >> n) - 1)
    for k in range(1, n):
        v = (v << 8) | b[i + k]
    return v, i + n


def index_start(head, size):
    """Where the part a media analysis reads at the end of a file starts, found in the cached
    start: MKV cues, tags, attachments and a second SeekHead (all listed in the first one), the
    MP4 index (moov) behind the media data.
    `size` when nothing at the end is needed (MP4 index in front), None when unknown."""
    try:
        if head[:4] == b"\x1aE\xdf\xa3":  # Matroska
            _, i = _vint(head, 0, True)
            n, i = _vint(head, i)
            eid, i = _vint(head, i + n, True)
            if eid != 0x18538067:  # Segment
                return None
            _, i = _vint(head, i)
            seg, found = i, []
            while i < min(len(head), seg + 65536):
                eid, j = _vint(head, i, True)
                n, j = _vint(head, j)
                if eid == 0x1F43B675:  # first cluster: no SeekHead before it
                    break
                if eid == 0x114D9B74:  # SeekHead
                    if j + n > len(head):
                        return None
                    k = j
                    while k < j + n:
                        sid, k2 = _vint(head, k, True)
                        sn, k2 = _vint(head, k2)
                        if sid == 0x4DBB:  # Seek: SeekID + SeekPosition
                            target = pos = None
                            m = k2
                            while m < k2 + sn:
                                cid, m2 = _vint(head, m, True)
                                cn, m2 = _vint(head, m2)
                                if cid == 0x53AB:
                                    target = int.from_bytes(head[m2:m2 + cn], "big")
                                elif cid == 0x53AC:
                                    pos = int.from_bytes(head[m2:m2 + cn], "big")
                                m = m2 + cn
                            if pos is not None and target != 0x1F43B675:  # all but clusters: cues,
                                found.append(seg + pos)                    # tags, attachments, ...
                        k = k2 + sn
                    break
                i = j + n
            at_end = [p for p in found if size - CACHE_TAIL_MAX < p < size]
            return min(at_end) if at_end else None
        if head[4:8] == b"ftyp":  # MP4 / MOV
            i = 0
            while i + 8 <= len(head):
                n, t = int.from_bytes(head[i:i + 4], "big"), head[i + 4:i + 8]
                if n == 1:
                    n = int.from_bytes(head[i + 8:i + 16], "big")
                if t == b"moov":
                    return size
                if t == b"mdat":
                    return i + n if 0 < size - (i + n) <= CACHE_TAIL_MAX else None
                if n < 8:
                    return None
                i += n
    except (ValueError, IndexError):
        pass
    return None


class Warmup:
    """When nothing is being read, load the start and end of files that aren't in the header
    cache yet, one request at a time over one connection. Makes way the moment a reader comes
    (scan, playback, size lookups) and pauses when the source is busy.
    Order: new titles, the next episodes of what was played lately, watchlist and picked
    titles, movies and the first episodes of every show (and of its newest season), then the
    rest; newest first within each. The end is only loaded from where the index starts.
    It fills at most 80 % of the cache. When that is used up, warmed parts nobody has read
    yet make way for more important ones, never parts that were really read. Each file is
    warmed once, also across restarts: nothing is loaded and pushed out in a circle."""
    QUIET = float(_env("WARMUP_QUIET_SECONDS", "30"))  # seconds without reads before it starts
    SHARE = 0.8  # of the cache size it fills at most; the rest stays for what readers load
    AGAIN = 600  # seconds between rounds once everything is checked

    def __init__(self):
        self.state = "waiting"  # off, waiting, running, full, done
        self.done = self.total = 0  # files handled / files with a size
        self.full = False
        self.warmed = None  # keys of files warmed once: never again, even when pushed out since
        self.limit = 0  # cache size the warmed list belongs to; a bigger one starts over
        self.played = None  # path -> time of playback through Mountarr in the last weeks
        self.lock = threading.Lock()

    def path(self, name="warmed.txt"):
        return os.path.join(C.data_dir, name)

    def remember(self):
        """Load the list of warmed files (kept across restarts). A bigger cache starts over."""
        self.warmed, self.limit = set(), HC.limit
        try:
            with open(self.path()) as fh:
                head = fh.readline().strip()
                if head.startswith("limit=") and int(head[6:]) >= HC.limit:
                    self.limit = int(head[6:])
                    self.warmed = {line.strip() for line in fh if line.strip()}
        except (OSError, ValueError):
            pass
        if not self.warmed:
            self.save([], new=True)

    def save(self, keys, new=False):
        try:
            with open(self.path(), "w" if new else "a") as fh:
                if new:
                    fh.write(f"limit={self.limit}\n")
                fh.writelines(k + "\n" for k in keys)
        except OSError as e:
            dlog("Cache warm-up list not saved:", e)

    def saw_play(self, path):
        """Someone watched `path`: its next episodes go to the front of the warm-up."""
        if not EPISODE_RE.search(path.rsplit("/", 1)[-1]):
            return
        with self.lock:
            played = self.played if self.played is not None else load_json(self.path("played.json"), {})
            now = time.time()
            played[path] = now
            self.played = dict(sorted(((p, t) for p, t in played.items() if now - t < 28 * 86400),
                                      key=lambda x: x[1])[-300:])
            save_json(self.path("played.json"), self.played)

    @staticmethod
    def stamp(tier, f):
        """Last-use time for a warmed part nobody has read yet: before WARM_BASE, lower for a
        lower rank and an older title, so a full cache pushes those out first."""
        age = max(0.0, time.time() - ((f or {}).get("mtime") or 0))
        return WARM_BASE - tier * 1e8 - min(age, 9e9) / 100

    def ranked(self, files):
        """files [(file, size)] in warm-up order, each with its stamp."""
        now = time.time()
        with self.lock:
            if self.played is None:
                self.played = load_json(self.path("played.json"), {})
            played = list(self.played)
        with S.lock:
            order, idx = S.order, S.order_idx
            nextup = set()
            for p in played:
                i = idx.get(p)
                show = p.split("/")[:2]
                for q in order[i + 1:i + 4] if i is not None else []:
                    if q.split("/")[:2] == show:
                        nextup.add(q)
        newest = {}  # show folder -> highest season
        eps = {}
        for f, _ in files:
            m = EPISODE_RE.search(f["path"].rsplit("/", 1)[-1])
            if m:
                show = "/".join(f["path"].split("/")[:2])
                eps[f["path"]] = (show, int(m.group(1)), int(m.group(2)))
                newest[show] = max(newest.get(show, 0), int(m.group(1)))

        def tier(f):
            if (f.get("mtime") or 0) > now - 7 * 86400:
                return 1  # new: the media server reads it next
            if f["path"] in nextup:
                return 2
            if f.get("prio"):
                return 3
            ep = eps.get(f["path"])
            if not ep or (ep[2] <= 3 and (ep[1] <= 1 or ep[1] == newest[ep[0]])):
                return 4  # movies, first episodes
            return 5
        out = [(f, n, self.stamp(tier(f), f)) for f, n in files]
        out.sort(key=lambda x: -x[2])
        return out

    @staticmethod
    def idle():
        with S.lock:
            if S.streams or S.pending or S.in_flight:
                return False
        return ACT.quiet() >= Warmup.QUIET and time.time() >= S.down_until

    @staticmethod
    def missing(f, size):
        """(part, first, stop) still missing for a file. A start of any size counts: readers
        grow it as far as they need. The end is looked up in the cached start."""
        with HC.lock:
            have_h = HC.name(f, size, "h") in HC.index
            have_t = HC.name(f, size, "t") in HC.index
        if not have_h:
            return [("h", 0, min(HC.head, size))]
        if have_t or size <= CACHE_HEAD:
            return []
        at = index_start(HC.peek(HC.name(f, size, "h")) or b"", size)
        if at is None:  # unknown layout: the usual end part
            _, first, stop = HC.region(size, max(size - CACHE_TAIL, CACHE_HEAD))
        elif at >= size:
            return []  # nothing needed at the end
        else:
            first, stop = max(CACHE_HEAD, at - at % 65536), size
        return [("t", first, stop)]

    @staticmethod
    def cached(f, size):
        """Start and end of a file are in the cache (without looking into the start)."""
        with HC.lock:
            return HC.name(f, size, "h") in HC.index and (
                size <= CACHE_HEAD or HC.name(f, size, "t") in HC.index)

    def room_for(self, n, used):
        """May `n` more bytes go into the cache, as a part with last use `used`? Within the
        share yes; beyond it only by pushing out warmed parts nobody read that rank lower."""
        budget = HC.room() * self.SHARE
        ok = HC.total + n <= budget or HC.make_room(n, used, budget)
        if not ok and not self.full:
            log(f"Cache warm-up: the header cache is full, stopping at {self.done:,} of {self.total:,} files "
                f"(all would need about {self.total * (HC.head + CACHE_TAIL) / 1e9:.0f} GB)")
        self.full = not ok
        return ok

    @contextlib.contextmanager
    def turn(self, f):
        # never take the last free connection
        with S.slots.cv:
            spare = S.slots.limit - S.slots.streams - S.slots.probes > 1
        got = spare and S.slots.try_acquire_probe()
        try:
            yield got
        finally:
            if got:
                S.slots.release_probe()

    def load(self, f, size, part, first, stop, used):
        """Load one part once the source is idle. False: stop this round (off, cache full)."""
        while True:
            if not (C.prefetch and HC.limit and HC.loaded):
                return False
            if not self.idle():
                self.state = "waiting"
                time.sleep(5)
                continue
            if not self.room_for(stop - first, used):
                self.state = "full"
                return False
            self.state = "running"
            aid = ACT.start("prefetch", f)
            try:
                if load_part(f, HC.name(f, size, part), first, stop, self.turn, used=used):
                    ACT.update(aid, add=stop - first)
                self.errors = 0
            except NoSlot:
                time.sleep(5)
                continue
            except Exception as e:
                dlog("Cache warm-up failed:", type(e).__name__)
                if isinstance(e, urllib.error.HTTPError) and e.code in BUSY_CODES:
                    S.mark_down(e, message=f"{BUSY_MSG} (HTTP {e.code}), pausing for 60s")
                else:
                    self.errors = getattr(self, "errors", 0) + 1
                    if self.errors >= 10:
                        log("Cache warm-up: 10 failures in a row, pausing for 10 minutes")
                        self.errors = 0
                        time.sleep(600)
            finally:
                ACT.end(aid)
            time.sleep(max(0.5, C.probe_delay))  # go easy on the source
            return True

    def loop(self):
        while True:
            if not (C.prefetch and HC.limit and HC.loaded):
                self.state = "off"
                time.sleep(10)
                continue
            if not self.idle():  # also: size lookups still running
                self.state = "waiting"
                time.sleep(5)
                continue
            if self.warmed is None or HC.limit > self.limit:
                self.remember()
            with S.lock:
                order = S.order
                files = [(f, S.sizes.get(f["key"])) for p, f in S.files.items() if p in S.visible]
            files = self.ranked([(f, n) for f, n in files if n])
            self.total, self.done, stopped = len(files), 0, False
            for f, size, used in files:
                key = HC.key(f)
                if stopped:  # cache full: only count what is warmed or cached already
                    self.done += key in self.warmed or self.cached(f, size)
                    continue
                tried = set()
                while key not in self.warmed and not stopped:
                    todo = self.missing(f, size)  # the start first, then the end found in it
                    if not todo or todo[0][0] in tried:  # done, or that part failed
                        break
                    part, first, stop = todo[0]
                    tried.add(part)
                    if not self.load(f, size, part, first, stop, used):
                        stopped = True
                if stopped:
                    self.done += self.cached(f, size)
                    continue
                if tried:  # tried once, loaded or not: never again
                    self.warmed.add(key)
                    self.save([key])
                self.done += 1
            if not stopped:
                self.state = "done"
            for _ in range(12 if stopped else self.AGAIN // 5):
                time.sleep(5)
                if S.order is not order:  # catalog changed: new titles first
                    break

    def info(self):
        return {"state": self.state, "done": self.done, "total": self.total}


WARM = Warmup()


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
class Watchlist:
    """Titles from the Plex watchlist and a Trakt list. In mode "selected" they are included
    like picked titles, matched by TMDB id or by title and year."""
    EVERY = 30 * 60
    PLEX = os.environ.get("WATCHLIST_PLEX_API", "https://metadata.provider.plex.tv")  # changed in tests only
    TRAKT = os.environ.get("TRAKT_API", "https://api.trakt.tv")

    def __init__(self):
        self.tmdb = {"movie": set(), "series": set()}
        self.keys = set()  # title keys as State.title_key builds them
        self.count = {}    # source -> titles found, or an error text
        self.last = 0.0
        self.wake = threading.Event()
        self._guids = {}   # Plex ratingKey -> tmdb id ("" when it has none)

    @staticmethod
    def enabled():
        return bool((C.watchlist_plex and C.plex_token) or (C.trakt_client_id and C.trakt_list))

    def has(self, kind, item, key=None):
        if not (self.tmdb["movie"] or self.tmdb["series"] or self.keys):
            return False
        t = str(item.get("tmdb") or "").strip()
        if t and t in self.tmdb[kind]:
            return True
        return (key or S.title_key(kind, item)) in self.keys

    @staticmethod
    def _get(url, headers):
        h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        h.update(headers)
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=30) as r:
            return json.load(r)

    def _plex(self, out):
        hdr = {"X-Plex-Token": C.plex_token, "X-Plex-Client-Identifier": APP_NAME.lower(),
               "X-Plex-Product": APP_NAME}
        start, n = 0, 0
        while True:
            d = self._get(f"{self.PLEX}/library/sections/watchlist/all?includeGuids=1"
                          f"&X-Plex-Container-Start={start}&X-Plex-Container-Size=100", hdr)
            mc = d.get("MediaContainer") or {}
            items = mc.get("Metadata") or []
            for it in items:
                kind = "series" if it.get("type") == "show" else "movie"
                guids = [g.get("id", "") for g in it.get("Guid") or []]
                rk = str(it.get("ratingKey") or "")
                if not guids and rk:
                    if rk not in self._guids:  # the list has no ids: one lookup per title, kept
                        try:
                            md = self._get(f"{self.PLEX}/library/metadata/{rk}", hdr)
                            meta = ((md.get("MediaContainer") or {}).get("Metadata") or [{}])[0]
                            ids = [g.get("id", "") for g in meta.get("Guid") or []]
                            self._guids[rk] = next((g[7:] for g in ids if g.startswith("tmdb://")), "")
                        except Exception:
                            self._guids[rk] = ""
                    guids = [f"tmdb://{self._guids[rk]}"] if self._guids[rk] else []
                out.append((kind, next((g[7:] for g in guids if g.startswith("tmdb://")), ""),
                            it.get("title"), it.get("year")))
                n += 1
            total = int(mc.get("totalSize") or 0)
            start += len(items)
            if not items or start >= total:
                return n

    @staticmethod
    def trakt_path(v):
        v = v.strip().strip("/")
        v = re.sub(r"^(https?://)?(www\.)?trakt\.tv/", "", v)
        v = re.sub(r"^users/", "", v)
        parts = [p for p in v.split("/") if p]
        if not parts:
            return ""
        user = urllib.parse.quote(parts[0])
        if len(parts) == 1 or parts[1] == "watchlist":
            return f"/users/{user}/watchlist"
        slug = parts[2] if parts[1] == "lists" and len(parts) > 2 else parts[1]
        return f"/users/{user}/lists/{urllib.parse.quote(slug)}/items"

    def _trakt(self, out):
        path = self.trakt_path(C.trakt_list)
        if not path:
            return 0
        d = self._get(f"{self.TRAKT}{path}",
                      {"trakt-api-version": "2", "trakt-api-key": C.trakt_client_id,
                       "Content-Type": "application/json"})
        n = 0
        for it in d if isinstance(d, list) else []:
            typ = it.get("type")
            if typ not in ("movie", "show"):
                continue
            o = it.get(typ) or {}
            out.append(("series" if typ == "show" else "movie", str((o.get("ids") or {}).get("tmdb") or ""),
                        o.get("title"), o.get("year")))
            n += 1
        return n

    def refresh(self):
        out, count = [], {}
        failed = False
        for name, on, fn in (("plex", C.watchlist_plex and C.plex_token, self._plex),
                             ("trakt", C.trakt_client_id and C.trakt_list, self._trakt)):
            if not on:
                continue
            try:
                count[name] = fn(out)
            except Exception as e:
                failed = True
                code = getattr(e, "code", None)
                count[name] = {401: "token not accepted", 403: "access denied", 404: "list not found"}.get(
                    code, f"failed ({code or type(e).__name__})")
                log(f"Watchlist: {name} {count[name]}")
        tmdb = {"movie": set(), "series": set()}
        keys = set()
        for kind, t, title, year in out:
            if t and t.isdigit() and t != "0":
                tmdb[kind].add(t)
            if title:
                tt, yy = title_year(title, year, None)
                keys.add(f"{kind[0]}:{base_name(tt, yy).lower()}")
        if failed and not out:
            changed = False  # keep what we had: a network error must not empty the library
        else:
            changed = tmdb != self.tmdb or keys != self.keys
            self.tmdb, self.keys = tmdb, keys
        self.count, self.last = count, time.time()
        return changed

    def info(self):
        return {"on": self.enabled(), "count": self.count, "last": self.last,
                "titles": len(self.tmdb["movie"]) + len(self.tmdb["series"]) or len(self.keys)}

    def loop(self):
        while True:
            if self.enabled():
                try:
                    if self.refresh():
                        log(f"Watchlist: {self.info()['titles']} titles")
                        _mark_changed()
                except Exception as e:
                    dlog("Watchlist refresh failed:", type(e).__name__)
            elif self.tmdb["movie"] or self.tmdb["series"] or self.keys:
                self.tmdb, self.keys, self.count = {"movie": set(), "series": set()}, set(), {}
                _mark_changed()
            self.wake.wait(self.EVERY)
            self.wake.clear()


WL = Watchlist()


class State:
    def __init__(self):
        self.lock = threading.RLock()
        self.strip_re = None
        self.categories = {"movie": {}, "series": {}}  # id -> name
        self._prepare_selection()
        self.movies = []        # [{id,name,ext,year,tmdb,added,cat}]
        self.series = []        # [{id,name,year,tmdb,cat,mod}]
        self.series_info = {}   # sid -> {"t": ts, "mod": str, "eps": [{id,s,e,ext,added}]}
        self.sizes = {}         # "m<id>" / "e<id>" / "p:<path>" -> bytes
        self.failures = {}      # key -> [last_ts, count]
        self.fail_reason = {}   # key -> why the last lookup failed ("HTTP 404", "timeout", ...)
        self.last_catalog = 0.0
        self.last_error = ""
        self.files = {}         # path -> {key,url,mtime}
        self.tree = {"": {}}    # dir -> {name: is_dir}
        self.visible = set()    # listed file paths
        self.order = []         # visible paths in listing order (for prefetching)
        self.order_idx = {}     # path -> index in order
        self.pending = deque()  # files waiting for a size probe
        self.in_flight = set()
        self.dirty_state = False
        self.dirty_tree = True
        self.structure_changed = True  # new catalog / episodes -> rebuild soon
        self.down_until = 0.0
        self.streams = []       # active client streams
        self.slots = Slots(C.connection_limit)
        self.plex_new = {}      # plex-relative folder -> first seen ts
        self.plex_sections = {}
        self.plex_last_scan = 0.0
        self.plex_force = False  # set by the "Scan Plex libraries" button
        self.probed_total = 0
        self.started = time.time()
        self.latest_version = ""  # from GitHub releases, if update checks are on
        self.hold = None        # a catalog refresh that lost too many titles, waiting for a confirmation
        self.trust_next = False  # source or login changed: the next catalog is taken as it is
        self.cat_changes = {}   # kind -> {"new": {id: name}, "gone": {id: name}} until seen
        self.gone = {}          # title key -> {kind,title,year,cat,img,at}: titles the source dropped this week
        self.account = {}       # source account: status, expiry, connections
        self.unused = {}        # size / failure key the catalog no longer uses -> since when

    # ----- persistence -----
    def load(self):
        try:
            d = read_json(C.state_file)
            self.movies = d.get("movies", [])
            self.series = d.get("series", [])
            self.series_info = d.get("series_info", {})
            self.sizes = d.get("sizes", {})
            self.last_catalog = d.get("last_catalog", 0.0)
            # keep the back-off of titles that failed before, so a restart doesn't hammer dead links
            self.failures = {k: v for k, v in d.get("failures", {}).items()
                             if isinstance(v, list) and len(v) == 2}
            self.categories = d.get("categories", self.categories)
            self.cat_changes = d.get("cat_changes") or {}
            self.gone = d.get("gone") or {}
            self.fail_reason = {k: v for k, v in (d.get("fail_reason") or {}).items() if k in self.failures}
            self.unused = d.get("unused") or {}
            log(f"State loaded: {len(self.movies)} movies, {len(self.series)} series, "
                f"{sum(1 for k in self.sizes if not k.startswith('p:'))} known sizes")
        except FileNotFoundError:
            log("No saved state, starting fresh")
        except Exception as e:
            log("Could not load state:", e)
        # series without episodes are fetched again
        empty = [k for k, v in self.series_info.items() if not v.get("eps")]
        for k in empty:
            del self.series_info[k]

    def save(self):
        with self.lock:
            # shallow copies: other threads keep changing these dicts while we serialize
            d = {"version": 2, "movies": list(self.movies), "series": list(self.series),
                 "series_info": dict(self.series_info), "sizes": dict(self.sizes),
                 "failures": dict(self.failures), "last_catalog": self.last_catalog,
                 "categories": {k: dict(v) for k, v in self.categories.items()},
                 "cat_changes": json.loads(json.dumps(self.cat_changes)),
                 "gone": dict(self.gone),
                 "fail_reason": {k: v for k, v in self.fail_reason.items() if k in self.failures},
                 "unused": dict(self.unused)}
            self.dirty_state = False
        os.makedirs(C.data_dir, exist_ok=True)
        write_json(C.state_file, d, backup=True, separators=(",", ":"))
        dlog("State saved")

    def prune_unused(self, now=None):
        """Sizes and failed lookups the catalog no longer uses (streams the source dropped or
        renumbered, old paths) go after KEEP_UNUSED. Until then a title that comes back keeps its size."""
        now = now or time.time()
        with self.lock:
            if not self.movies and not self.series:
                return 0
            live = {f"m{m['id']}" for m in self.movies}
            for info in self.series_info.values():
                live.update(f"e{e['id']}" for e in info.get("eps") or [])
            for path, f in self.files.items():
                live.update((f["key"], "p:" + path))
            unused = {k: self.unused.get(k, now) for k in (*self.sizes, *self.failures) if k not in live}
            drop = [k for k, t in unused.items() if now - t > KEEP_UNUSED]
            for k in drop:
                self.sizes.pop(k, None)
                self.failures.pop(k, None)
                self.fail_reason.pop(k, None)
                del unused[k]
            if unused.keys() != self.unused.keys():
                self.dirty_state = True
            self.unused = unused
        if drop:
            log(f"State: removed {len(drop)} sizes and lookups unused for {KEEP_UNUSED // 86400} days")
        return len(drop)

    # ----- tree -----
    def title_key(self, kind, item):
        title, year = title_year(item["name"], item.get("year"), self.strip_re)
        return f"{kind[0]}:{base_name(title, year).lower()}"

    def selected(self, kind, item):
        """Library selection from the web UI (mode 'all' or 'selected')."""
        key = self.title_key(kind, item)
        cat = str(item.get("cat"))
        if C.mode == "selected":
            return (key in self._inc_titles or cat in self._inc_cats.get(kind, set())
                    or WL.has(kind, item, key))
        return key not in self._exc_titles and cat not in self._dis_cats.get(kind, set())

    def _prepare_selection(self):
        self._inc_titles = set(C.included_titles)
        self._exc_titles = set(C.excluded_titles)
        self._inc_cats = {k: {str(x) for x in v} for k, v in C.included_categories.items()}
        self._dis_cats = {k: {str(x) for x in v} for k, v in C.disabled_categories.items()}

    def rebuild(self, initial=False):
        files, used = {}, set()
        self._prepare_selection()
        self.strip_re = re.compile(C.name_strip_regex, re.I) if C.name_strip_regex else None

        def add(dirparts, fname, key, url, mtime, prio, item):
            d = "/".join(dirparts)
            stem, ext = fname.rsplit(".", 1)
            path = f"{d}/{fname}"
            if path in used:  # duplicate title -> second version in the same folder
                path = f"{d}/{stem} - {key}.{ext}"
            used.add(path)
            files[path] = {"key": key, "url": url, "mtime": mtime, "prio": prio, "path": path, "item": item}

        cp = creds_path()
        with self.lock:
            movies, series, sinfo = list(self.movies), list(self.series), dict(self.series_info)

        if C.enable_movies:
            # sorted by id: with duplicate titles the oldest id keeps the plain name -> stable paths
            groups = {}  # tmdb id -> (folder parts, base name) of its first entry
            for m in sorted(movies, key=id_sort):
                if not self.selected("movie", m):
                    continue
                title, year = title_year(m["name"], m.get("year"), self.strip_re)
                b = base_name(title, year)
                t = str(m.get("tmdb") or "").strip()
                t = t if t.isdigit() and t != "0" else ""
                if C.merge_versions and t in groups:
                    # another entry of the same movie: a version in the first one's folder
                    d, b0 = groups[t]
                    fname = f"{b0} - {version_label(m['name']) or 'Version ' + str(m['id'])}.{m['ext']}"
                else:
                    d, fname = [C.movies_dir, b + tmdb_tag(m)], f"{b}.{m['ext']}"
                    if t:
                        groups[t] = (d, b)
                add(d, fname, f"m{m['id']}", f"{C.xtream_url}/movie/{cp}/{m['id']}.{m['ext']}", m.get("added"),
                    self.title_key("movie", m) in self._inc_titles or WL.has("movie", m), m)
        if C.enable_series:
            for s in sorted(series, key=id_sort):
                info = sinfo.get(str(s["id"]))
                if not info or not self.selected("series", s):
                    continue
                title, year = title_year(s["name"], s.get("year"), self.strip_re)
                b = base_name(title, year)
                prio = self.title_key("series", s) in self._inc_titles or WL.has("series", s)
                for ep in info.get("eps", []):
                    sn, en = ep["s"], ep["e"]
                    add([C.series_dir, b + tmdb_tag(s), f"Season {sn:02d}"],
                        f"{b} - s{sn:02d}e{en:02d}.{ep['ext']}", f"e{ep['id']}",
                        f"{C.xtream_url}/series/{cp}/{ep['id']}.{ep['ext']}", ep.get("added"), prio, s)

        now = time.time()
        with self.lock:
            # sizes are also kept per path -> survive upstream id changes
            for path, f in files.items():
                k, alias = f["key"], "p:" + path
                if k in self.sizes:
                    if self.sizes.get(alias) != self.sizes[k]:
                        self.sizes[alias] = self.sizes[k]
                        self.dirty_state = True
                elif alias in self.sizes:
                    self.sizes[k] = self.sizes[alias]
                    self.dirty_state = True
            sizes = self.sizes
            visible = {p for p, f in files.items() if C.list_unknown_size or f["key"] in sizes}
            first, rest = [], []
            for f in files.values():
                k = f["key"]
                if k in sizes or k in self.in_flight:
                    continue
                fail = self.failures.get(k)
                if fail and now - fail[0] < min(6 * 3600 * fail[1], 7 * 86400):
                    continue
                (first if f["prio"] else rest).append(f)  # explicitly picked titles first
            pending = deque(first + rest)

        tree = {"": {}}
        for path in visible:
            parts = path.split("/")
            for i in range(len(parts)):
                is_dir = i < len(parts) - 1
                tree.setdefault("/".join(parts[:i]), {})[parts[i]] = is_dir
                if is_dir:
                    tree.setdefault("/".join(parts[: i + 1]), {})
        for top, on in ((C.movies_dir, C.enable_movies), (C.series_dir, C.enable_series)):
            if on:
                tree[""].setdefault(top, True)
                tree.setdefault(top, {})
        order = sorted(visible, key=lambda p: [x.lower() for x in p.split("/")])

        with self.lock:
            # folders whose content changed: rclone's cached listing would hide that for --dir-cache-time
            stale = [] if initial else [d for d, kids in self.tree.items() if tree.get(d, kids) != kids]
            if C.scan_enabled and not initial:
                for p in visible - self.visible:
                    parts = p.split("/")
                    self.plex_new.setdefault("/".join(parts[:2]), now)  # movie / show folder
            self.files, self.tree, self.visible, self.pending = files, tree, visible, pending
            self.order = order
            self.order_idx = {p: i for i, p in enumerate(order)}
            self.dirty_tree = self.structure_changed = False
        _counts[1] = None  # the status counts the new tree right away
        if stale:
            M.refresh(stale)
        if C.strm_enabled:
            strm_schedule(files)
        dlog(f"Tree rebuilt: {len(files)} files, {len(visible)} visible, {len(pending)} pending")

    # ----- work selection -----
    def next_probe(self):
        with self.lock:
            while self.pending:
                f = self.pending.popleft()
                if f["key"] not in self.sizes and f["key"] not in self.in_flight:
                    self.in_flight.add(f["key"])
                    return f
        return None

    def next_series(self):
        now = time.time()
        with self.lock:
            for s in self.series:
                info = self.series_info.get(str(s["id"]))
                if info is None:
                    return s
                if now - info.get("t", 0) > C.series_info_ttl_h * 3600:
                    return s
                if s.get("mod") and s.get("mod") != info.get("mod"):
                    return s
        return None

    def record_size(self, key, size, reason=""):
        with self.lock:
            self.in_flight.discard(key)
            if size:
                self.fail_reason.pop(key, None)
                self.probed_total += 1
                if self.sizes.get(key) != size:
                    self.sizes[key] = size
                    self.failures.pop(key, None)
                    self.dirty_tree = self.dirty_state = True
                if self.last_error.startswith(("Upstream unreachable", "10 size lookups", BUSY_MSG)):
                    self.last_error = ""
            else:
                last = self.failures.get(key, [0, 0])
                self.failures[key] = [time.time(), last[1] + 1]
                if reason:
                    self.fail_reason[key] = reason
                self.dirty_state = True

    def mark_down(self, e, seconds=60, message=None):
        with self.lock:
            self.down_until = time.time() + seconds
            self.last_error = message or f"Upstream unreachable ({type(e).__name__}), retrying in {seconds}s"
        log(self.last_error)

    def wait_if_down(self):
        while time.time() < self.down_until:
            time.sleep(1)


S = State()


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #
def id_ok(v):
    """Ids end up in upstream URLs and file names: digits, letters, - and _ only."""
    return v is not None and re.fullmatch(r"[\w-]{1,64}", str(v), re.A) is not None


def cat_ids(it):
    ids = {str(it.get("category_id"))}
    if isinstance(it.get("category_ids"), list):
        ids |= {str(x) for x in it["category_ids"]}
    return ids


def name_of(it):
    v = it.get("name") or it.get("title")
    return "" if v is None else str(v)


def cat_of(it):
    v = it.get("category_id")
    return "" if v is None else str(v)


def refresh_catalog():
    log("Loading catalog ...")
    movies = series = None
    if C.enable_movies:
        raw = xc_api("get_vod_streams")
        if not isinstance(raw, list):
            raise RuntimeError("get_vod_streams did not return a list (credentials?)")
        movies = [{
            "id": str(it["stream_id"]), "name": name_of(it),
            "ext": ext_of(it.get("container_extension")),
            "year": it.get("year") or it.get("releaseDate") or it.get("release_date"),
            "tmdb": it.get("tmdb") or it.get("tmdb_id"),
            "added": to_ts(it.get("added")), "cat": cat_of(it),
            "img": img_of(it.get("stream_icon"), it.get("cover")),
            "rating": rating_of(it.get("rating"), it.get("rating_5based")),
        } for it in raw if isinstance(it, dict) and id_ok(it.get("stream_id"))
            and (not C.movie_categories or cat_ids(it) & C.movie_categories)]
    if C.enable_series:
        raw = xc_api("get_series")
        if not isinstance(raw, list):
            raise RuntimeError("get_series did not return a list (credentials?)")
        series = [{
            "id": str(it["series_id"]), "name": name_of(it),
            "year": it.get("year") or it.get("releaseDate") or it.get("release_date"),
            "tmdb": it.get("tmdb") or it.get("tmdb_id"),
            "cat": cat_of(it), "mod": str(it.get("last_modified") or ""),
            "added": to_ts(it.get("last_modified")),
            "img": img_of(it.get("cover"), it.get("stream_icon")),
            "rating": rating_of(it.get("rating"), it.get("rating_5based")),
            "plot": str(it.get("plot") or "")[:400],
        } for it in raw if isinstance(it, dict) and id_ok(it.get("series_id"))
            and (not C.series_categories or cat_ids(it) & C.series_categories)]
    cats = {"movie": {}, "series": {}}
    for kind, action, on in (("movie", "get_vod_categories", C.enable_movies),
                             ("series", "get_series_categories", C.enable_series)):
        if not on:
            continue
        try:
            raw = xc_api(action)
            if isinstance(raw, list):
                cats[kind] = {str(c.get("category_id")): str(c.get("category_name") or c.get("category_id"))
                              for c in raw if isinstance(c, dict) and c.get("category_id") is not None}
        except Exception as e:
            dlog(f"{action} failed:", type(e).__name__)
    try:
        account_info(force=True)
    except Exception as e:
        dlog("Account info not read:", type(e).__name__)
    with S.lock:
        trust, S.trust_next = S.trust_next, False
        lost = {kind: (len(old), len(new)) for kind, new, old in (("movie", movies, S.movies), ("series", series, S.series))
                if new is not None and shrank(len(old), len(new))}
        if lost and not trust:
            S.hold = {"movies": movies, "series": series, "cats": cats, "lost": lost, "at": time.time()}
            # look again in an hour: a source that was only half up then sends everything again
            S.last_catalog = time.time() - C.catalog_refresh_h * 3600 + min(3600, C.catalog_refresh_h * 3600)
    if lost and not trust:
        log("Catalog refresh held back, keeping the previous catalog: the source now sends "
            + ", ".join(f"{n} instead of {o} {'movies' if k == 'movie' else 'series'}" for k, (o, n) in lost.items())
            + ". Confirm on the dashboard to use it.")
        return
    apply_catalog(movies, series, cats, record=not trust)


def shrank(old, new):
    """True when a refresh loses so many titles that it looks like a source error."""
    if C.shrink_percent <= 0 or not old:
        return False
    return new == 0 or old >= 20 and new < old * (1 - C.shrink_percent / 100)


WEEK = 7 * 86400
KEEP_UNUSED = 30 * 86400  # sizes the catalog no longer uses are kept this long


def note_gone(kind, old, new):
    """Remember titles that left the source in the last week (by title, so new ids don't count)."""
    now, names = time.time(), S.categories.get(kind, {})
    keep = {S.title_key(kind, it) for it in new}
    for k in [k for k, g in S.gone.items() if g["kind"] == kind and k in keep]:
        del S.gone[k]  # back again
    for it in old:
        k = S.title_key(kind, it)
        if k not in keep and k not in S.gone:
            title, year = title_year(it["name"], it.get("year"), S.strip_re)
            S.gone[k] = {"kind": kind, "title": title, "year": year, "img": it.get("img") or "",
                         "cat": names.get(str(it.get("cat")), ""), "cid": str(it.get("cat")), "rating": it.get("rating"), "at": now}


def apply_catalog(movies, series, cats, record=True):
    with S.lock:
        S.gone = {k: g for k, g in S.gone.items() if g.get("at", 0) > time.time() - WEEK}
        for kind, new, old in (("movie", movies, S.movies), ("series", series, S.series)):
            if record and new is not None and old:
                note_gone(kind, old, new)
        for kind in cats:
            old, new = S.categories.get(kind) or {}, cats[kind]
            if old and new:  # new and vanished categories, kept until seen on the dashboard
                ch = S.cat_changes.setdefault(kind, {"new": {}, "gone": {}})
                for cid in set(new) - set(old):
                    if ch["gone"].pop(cid, None) is None:
                        ch["new"][cid] = new[cid]
                for cid in set(old) - set(new):
                    if ch["new"].pop(cid, None) is None:
                        ch["gone"][cid] = old[cid]
                if not ch["new"] and not ch["gone"]:
                    del S.cat_changes[kind]
            if new:
                S.categories[kind] = new
        if movies is not None:
            S.movies = movies
        if series is not None:
            S.series = series
            keep = {s["id"] for s in series}
            S.series_info = {k: v for k, v in S.series_info.items() if k in keep}
        S.hold = None
        _week[1] = None
        S.last_catalog = time.time()
        S.last_error = ""
        S.dirty_tree = S.dirty_state = S.structure_changed = True
    log(f"Catalog: {len(S.movies) if movies is not None else 0} movies, "
        f"{len(S.series) if series is not None else 0} series")
    for kind, ch in list(S.cat_changes.items()):
        for what in ("new", "gone"):
            if ch.get(what):
                log(f"Source categories {'added' if what == 'new' else 'removed'} ({kind}): "
                    + ", ".join(sorted(ch[what].values())[:10]))
    if C.enable_movies and not movies and C.movie_categories:
        S.last_error = f"No movies found in categories {sorted(C.movie_categories)}"
        log("WARNING:", S.last_error)


def account_info(force=False):
    """Status, expiry and connections of the source account (player_api.php without action)."""
    a = S.account
    if not force and a.get("t") and time.time() - a["t"] < 60:
        return a
    q = urllib.parse.urlencode({"username": C.user, "password": C.password})
    with upstream_request(f"{C.xtream_url}/player_api.php?{q}", timeout=15) as r:
        d = json.loads(r.read().decode("utf-8", "replace") or "{}")
    u = d.get("user_info") if isinstance(d, dict) else None
    u = u if isinstance(u, dict) else {}

    def num(v):
        v = str(v if v is not None else "").strip()
        return int(v) if v.isdigit() else None

    exp = num(u.get("exp_date"))
    S.account = {"t": time.time(), "status": str(u.get("status") or "").strip(),
                 "exp": exp if exp and exp > 86400 else None, "max": num(u.get("max_connections")),
                 "active": num(u.get("active_cons")), "trial": str(u.get("is_trial")) == "1"}
    return S.account


def fetch_series_info(s):
    d = xc_api("get_series_info", series_id=s["id"])
    eps_raw = (d if isinstance(d, dict) else {}).get("episodes") or {}
    groups = eps_raw.items() if isinstance(eps_raw, dict) else [(None, eps_raw)]
    eps, loose = [], []  # loose: episodes without a usable number, numbered after the others
    for season_key, lst in groups:
        for ep in lst if isinstance(lst, list) else []:
            if not isinstance(ep, dict) or not id_ok(ep.get("id")):
                continue  # one broken entry costs that episode, not the whole series
            sxe = re.search(r"\bS(\d{1,3})\s*E(\d{1,4})\b", str(ep.get("title") or ""), re.I)
            sn, k = num_of(ep.get("season")), num_of(season_key)
            if sn is None or sn == 0 and k:
                sn = k
            if sn is None:
                sn = int(sxe.group(1)) if sxe else 1
            en = num_of(ep.get("episode_num")) or (int(sxe.group(2)) if sxe else 0)
            e = {"id": str(ep["id"]), "s": sn, "e": en,
                 "ext": ext_of(ep.get("container_extension")), "added": to_ts(ep.get("added"))}
            (eps if en else loose).append(e)
    taken = {(e["s"], e["e"]) for e in eps}
    for e in loose:  # s01e00 for all of them would be one special in Plex: next free number instead
        n = 1
        while (e["s"], n) in taken:
            n += 1
        e["e"] = n
        taken.add((e["s"], n))
        eps.append(e)
    with S.lock:
        S.series_info[str(s["id"])] = {"t": time.time(), "mod": s.get("mod"), "eps": eps}
        S.dirty_tree = S.dirty_state = S.structure_changed = True
    dlog(f"Series {s['id']}: {len(eps)} episodes")


# --------------------------------------------------------------------------- #
# Built-in mount: rclone inside the container, no host script needed.
# Needs /dev/fuse, SYS_ADMIN and MOUNT_DIR mapped with shared propagation.
# --------------------------------------------------------------------------- #
class Mount:
    def __init__(self):
        self.proc = None
        self.state = "off"       # off | starting | mounted | error | external
        self.error = ""
        self.stopping = False
        self.since = 0.0
        self.rc = None           # (port, password) of rclone's remote control, see refresh()
        self.rc_lock = threading.Lock()
        self.stale, self.refreshing, self.rc_failed = set(), False, False

    @property
    def point(self):
        return C.mount_dir + "/vod"

    def available(self):
        return (C.builtin_mount and os.path.isdir(C.mount_dir) and os.path.exists("/dev/fuse")
                and bool(shutil.which("rclone")))

    def _has_flag(self, flag):
        if not hasattr(self, "_help"):
            try:
                self._help = subprocess.run(["rclone", "mount", "--help"], capture_output=True,
                                            text=True, timeout=20).stdout
            except (OSError, subprocess.SubprocessError):
                self._help = ""
        return flag in self._help

    def _mounted(self):
        try:
            with open("/proc/self/mountinfo") as f:
                return any(line.split()[4] == self.point for line in f)
        except OSError:
            return False

    def _alive(self, timeout=None):
        """True if something is mounted there and answers (a dead FUSE mount raises ENOTCONN).
        A hung mount never answers and would block the caller for good, so the check runs in its
        own thread and counts as failed after the timeout; a check still hanging is not repeated."""
        def check():
            try:
                os.listdir(self.point)
                self._probe["ok"] = True
            except OSError:
                self._probe["ok"] = False
            self._probe["done"].set()

        if not getattr(self, "_probe", None) or self._probe["done"].is_set():
            self._probe = {"ok": False, "done": threading.Event(), "since": time.time()}
            threading.Thread(target=check, daemon=True).start()
        probe = self._probe
        left = probe["since"] + (timeout or MOUNT_HANG) - time.time()
        return probe["done"].wait(max(0, left)) and probe["ok"]

    def _unmount(self):
        for cmd in (["fusermount3", "-uz"], ["fusermount", "-uz"], ["umount", "-l"]):
            if shutil.which(cmd[0]):
                try:
                    subprocess.run(cmd + [self.point], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                if not self._mounted():
                    return

    def _pipe(self, proc):
        for raw in proc.stderr:
            line = raw.decode(errors="replace").strip()
            if line and "Serving remote control on" not in line:
                log("rclone:", line)

    def _start(self):
        if self._mounted():
            if self._alive() and self.proc is None:
                # mounted by a host script: leave it alone
                if self.state != "external":
                    log(f"Mount: {self.point} is already mounted from outside, built-in mount stays off")
                self.state = "external"
                return
            log("Mount: removing a stale mount at", self.point)
            self._unmount()
        os.makedirs(self.point, exist_ok=True)
        url = f"http://127.0.0.1:{C.port}/" + (f"{urllib.parse.quote(C.auth_token)}/" if C.auth_token else "")
        with socket.socket() as s:  # a free local port for rclone's remote control (refresh())
            s.bind(("127.0.0.1", 0))
            self.rc, self.rc_failed = (s.getsockname()[1], os.urandom(16).hex()), False
        env = dict(os.environ, RCLONE_HTTP_URL=url, RCLONE_CONFIG="/dev/null",
                   RCLONE_RC_USER="mountarr", RCLONE_RC_PASS=self.rc[1])
        cmd = ["rclone", "mount", ":http:", self.point,
               "--read-only", "--allow-other", "--uid", C.puid, "--gid", C.pgid, "--umask", "002",
               "--dir-cache-time", "10m", "--attr-timeout", "10m", "--poll-interval", "0",
               "--vfs-cache-mode", "off", "--buffer-size", "2M",
               "--vfs-read-chunk-size", "32M", "--vfs-read-chunk-size-limit", "512M",
               "--checkers", "4", "--transfers", "2",
               "--timeout", "1m", "--contimeout", "15s", "--low-level-retries", "1",
               "--rc", "--rc-addr", f"127.0.0.1:{self.rc[0]}", "--log-level", "NOTICE"]
        if self._has_flag("--direct-io"):
            cmd.append("--direct-io")  # streamed data skips the page cache: no memory pressure on the host
        self.state, self.error = "starting", ""
        self.proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        threading.Thread(target=self._pipe, args=(self.proc,), daemon=True).start()
        for _ in range(40):
            if self.proc.poll() is not None:
                break
            if self._mounted():
                self.state, self.since = "mounted", time.time()
                log(f"Mount: file tree mounted at {self.point}")
                return
            time.sleep(0.5)
        self.state = "error"
        self.error = "rclone did not mount (see log)" if self.proc.poll() is None else \
            f"rclone exited with code {self.proc.returncode} (see log)"
        log("Mount:", self.error)
        if self.proc.poll() is None:
            self.proc.terminate()
        self.proc = None

    def refresh(self, dirs=("",)):
        """Have rclone read these folders of the tree again ("" is the top), so a change shows up
        at once instead of after --dir-cache-time. Through rclone's remote control (vfs/refresh):
        a SIGHUP made rclone forget every listing, but a folder the kernel still held from before
        (--attr-timeout) kept its old listing, so new titles often stayed hidden for 10 minutes.
        Only the built-in mount: a host script's rclone is out of reach, there new titles appear
        after at most 10 minutes."""
        p = self.proc
        with self.rc_lock:
            if self.state != "mounted" or not self.rc or not p or p.poll() is not None:
                return
            self.stale.update(dirs)
            if self.refreshing:
                return  # the running pass picks these up as well
            self.refreshing = True
        threading.Thread(target=self._refresh, daemon=True).start()

    def _refresh(self):
        while True:
            with self.rc_lock:
                dirs, self.stale = sorted(self.stale, key=lambda d: (d.count("/"), d)), set()
                if not dirs or self.state != "mounted" or not self.rc:
                    self.refreshing = False
                    return
            calls = [{}] if "" in dirs else []  # the top folder is the call without a name
            named = [d for d in dirs if d]
            for i in range(0, len(named), 100):
                calls.append({"dir" + (str(n + 1) if n else ""): d for n, d in enumerate(named[i:i + 100])})
            for params in calls:
                try:
                    res = self._rc_call(params)
                except (OSError, ValueError) as e:
                    if not self.rc_failed:
                        log(f"Mount: rclone did not read the changed folders again ({e}), "
                            "changes show up within 10 minutes")
                    self.rc_failed = True
                    continue
                bad = {k: v for k, v in res.items() if v != "OK"}
                if bad:
                    dlog(f"Mount: folders not read again: {bad}")

    def _rc_call(self, params):
        port, password = self.rc
        auth = base64.b64encode(f"mountarr:{password}".encode()).decode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/vfs/refresh", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Basic " + auth})
        with LOCAL.open(req, timeout=300) as r:
            return json.load(r).get("result") or {}

    def loop(self):
        delay = 10
        time.sleep(2)  # let the web server come up first
        while not self.stopping:
            try:
                if self.state == "mounted" and (self.proc is None or self.proc.poll() is not None):
                    code = self.proc.returncode if self.proc else "?"
                    log(f"Mount: rclone stopped (code {code}), mounting again")
                    self.proc, self.state = None, "error"
                    self.error = f"rclone stopped (code {code})"
                    self._unmount()
                if self.state in ("off", "error", "external"):
                    self._start()
                    delay = 10 if self.state in ("mounted", "external") else min(delay * 2, 300)
                elif self.state == "mounted" and not self._alive():
                    log("Mount: the mount stopped answering, mounting again")
                    if self.proc and self.proc.poll() is None:
                        # kill, not terminate: a hung rclone may ignore SIGTERM, and only its exit
                        # releases every process waiting on the mount (they get an error instead)
                        self.proc.kill()
                        try:
                            self.proc.wait(10)
                        except subprocess.TimeoutExpired:
                            pass
                    self.proc, self.state = None, "error"
                    self._unmount()
                    delay = 10
            except Exception as e:
                self.state, self.error = "error", f"{type(e).__name__}: {e}"
                log("Mount failed:", self.error)
            time.sleep(delay if self.state != "mounted" else 15)

    def stop(self):
        self.stopping = True
        if self.proc and self.proc.poll() is None:
            self._unmount()
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            log("Mount: unmounted", self.point)

    def info(self):
        if not self.available() and self.state == "off":
            return {"mode": "script", "path": None, "ok": None, "error": ""}
        return {"mode": "external" if self.state == "external" else "built-in", "path": self.point,
                "ok": True if self.state in ("mounted", "external") else None if self.state in ("off", "starting")
                else False, "error": self.error}


M = Mount()
LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 127.0.0.1, never through a proxy


# --------------------------------------------------------------------------- #
# .strm export (Jellyfin / Emby / Kodi)
# --------------------------------------------------------------------------- #
_strm_lock = threading.Lock()
_strm_state = {"written": None, "next": None, "running": False, "waiting": False}


def strm_schedule(files):
    """Run strm_sync in the background; coalesce while one is running."""
    with _strm_lock:
        _strm_state["next"] = files
        if _strm_state["running"]:
            return
        _strm_state["running"] = True
    threading.Thread(target=_strm_runner, daemon=True).start()


def _strm_runner():
    while True:
        with _strm_lock:
            files = _strm_state["next"]
            _strm_state["next"] = None
            if files is None:
                _strm_state["running"] = False
                return
        try:
            strm_sync(files)
        except Exception as e:
            log("STRM export failed:", type(e).__name__, e)


def strm_base():
    """Mountarr's address for the links, "direct" for links to the source, "" while unknown."""
    if C.strm_base_url.lower() == "direct":
        return "direct"
    return C.strm_base_url or C.strm_detected_url


def remember_address(headers):
    """The address the web UI was opened with: the media server most likely reaches Mountarr
    there too. Only used while STRM_BASE_URL is empty; never localhost (a tunnel, not the LAN)."""
    if not C.strm_enabled or C.strm_base_url or C.strm_detected_url:
        return
    host = (headers.get("X-Forwarded-Host") or headers.get("Host") or "").split(",")[0].strip()
    name = host[1:].split("]")[0] if host.startswith("[") else host.rsplit(":", 1)[0]
    if not re.fullmatch(r"[\w.\-:\[\]]+", host) or name in ("localhost", "::1") or name.startswith("127."):
        return
    proto = (headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip().lower()
    C.strm_detected_url = f"{'https' if proto == 'https' else 'http'}://{host}"
    _strm_state["waiting"] = False
    save_settings()
    log(f"STRM export: links point at {C.strm_detected_url} (the web UI's address, change it in Settings)")
    _mark_changed()


def strm_url(path, f):
    base = strm_base()
    if base == "direct":
        return f["url"]
    if not base:
        return None
    tok = f"{urllib.parse.quote(C.auth_token)}/" if C.auth_token else ""
    return f"{base}/{tok}{urllib.parse.quote(path)}"


NFO_MARK = "<!-- written by mountarr -->"


def nfo_text(tag, item, kind):
    """A small .nfo: enough for Jellyfin, Emby and Kodi to match the right title. Plot, cast and
    the rest come from their own metadata sources."""
    title, year = title_year(item["name"], item.get("year"), S.strip_re)
    t = str(item.get("tmdb") or "").strip()
    rows = [f"  <title>{html_escape(title)}</title>"]
    if year:
        rows.append(f"  <year>{year}</year>")
    if t.isdigit() and t != "0":
        rows.append(f'  <uniqueid type="tmdb" default="true">{t}</uniqueid>')
        rows.append(f"  <tmdbid>{t}</tmdbid>")
    img = str(item.get("img") or "")
    if img.startswith(("http://", "https://")):
        rows.append(f'  <thumb aspect="poster">{html_escape(img)}</thumb>')
    return "\n".join(['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', NFO_MARK,
                      f"<{tag}>", *rows, f"</{tag}>"])


def _ours(full):
    """True when the .nfo at `full` was written by Mountarr (or is missing). A media server that
    saves its own .nfo files keeps them."""
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as fh:
            return NFO_MARK in fh.read(4096)
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _inside(root, rel):
    full = os.path.realpath(os.path.join(root, rel))
    return full if full.startswith(os.path.realpath(root) + os.sep) else None


def strm_wanted(files):
    """relative path -> content of every file the export should hold; None while the address
    for the links is unknown."""
    root = C.strm_dir
    want = {}
    for path, f in files.items():
        rel = path.rsplit(".", 1)[0] + ".strm"
        if not _inside(root, rel):
            continue
        url = strm_url(path, f)
        if url is None:
            return None
        want[rel] = url
        item = f.get("item")
        if C.strm_nfo and item:
            if f["key"].startswith("m"):
                want[rel[:-5] + ".nfo"] = nfo_text("movie", item, "movie")
            else:
                show = "/".join(path.split("/")[:2])
                if show.count("/") == 1 and _inside(root, show + "/tvshow.nfo"):
                    want.setdefault(show + "/tvshow.nfo", nfo_text("tvshow", item, "series"))
    return want


def strm_sync(files):
    root = C.strm_dir
    if not root or os.path.realpath(root) in ("/", os.path.realpath(C.data_dir), "/app"):
        log(f"STRM export: refusing unsafe folder {root!r}")
        return
    want = strm_wanted(files)
    if want is None:
        if not _strm_state.get("waiting"):
            log("STRM export waits for Mountarr's address: open the web UI once or set it in "
                "Settings > .strm export")
        _strm_state["waiting"] = True
        return
    _strm_state["waiting"] = False
    written = _strm_state["written"]
    if written is None:  # first run: read what is already on disk
        written = {}
        for dp, _, fns in os.walk(root):
            for fn in fns:
                if fn.endswith((".strm", ".nfo")):
                    full = os.path.join(dp, fn)
                    try:
                        with open(full, "r", encoding="utf-8", errors="replace") as fh:
                            text = fh.read().strip()
                    except OSError:
                        continue
                    if fn.endswith(".strm") or NFO_MARK in text:
                        written[os.path.relpath(full, root)] = text
    if want == written:
        return
    added = removed = 0
    failed = []
    for rel, text in want.items():
        if written.get(rel) != text:
            full = os.path.join(root, rel)
            if rel.endswith(".nfo") and not _ours(full):
                continue  # the media server's own .nfo
            try:  # one name the file system refuses must not stop the rest
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as fh:
                    fh.write(text + "\n")
            except OSError as e:
                failed.append(f"{rel} ({e.strerror or type(e).__name__})")
                continue
            written[rel] = text
            added += rel.endswith(".strm")
    if failed:
        log(f"STRM export: {len(failed)} files not written, first: {failed[0]}")
    for rel in [r for r in written if r not in want]:
        full = _inside(root, rel)
        try:
            if not full or not full.endswith((".strm", ".nfo")):
                raise OSError("outside export folder")
            if full.endswith(".nfo") and not _ours(full):
                raise OSError("taken over by the media server")
            os.remove(full)
            d = os.path.dirname(full)
            while d.startswith(root) and d != root and not os.listdir(d):
                os.rmdir(d)
                d = os.path.dirname(d)
        except OSError:
            pass
        removed += rel.endswith(".strm")
        del written[rel]
    _strm_state["written"] = written
    log(f"STRM export: {added} written/updated, {removed} removed, "
        f"{sum(1 for r in want if r.endswith('.strm'))} total")


# --------------------------------------------------------------------------- #
# Plex integration (optional)
# --------------------------------------------------------------------------- #
def plex_get(endpoint, **params):
    params["X-Plex-Token"] = C.plex_token
    url = f"{C.plex_url}{endpoint}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/xml"}), timeout=30) as r:
        return r.read()


def plex_sections():
    """{top-level dir name: section id}, from env or auto-detected via library locations."""
    found = {}
    if C.plex_section_movies:
        found[C.movies_dir] = C.plex_section_movies
    if C.plex_section_series:
        found[C.series_dir] = C.plex_section_series
    if len(found) < 2:
        try:
            root = ET.fromstring(plex_get("/library/sections"))
            for d in root.iter("Directory"):
                for loc in d.iter("Location"):
                    p = (loc.get("path") or "").rstrip("/")
                    for top in (C.movies_dir, C.series_dir):
                        if p == f"{C.plex_library_path}/{top}":
                            found.setdefault(top, d.get("key"))
        except Exception as e:
            log("Plex: could not read library sections:", type(e).__name__, e)
    return found


def plex_json(method, path, **params):
    params["X-Plex-Token"] = C.plex_token
    url = f"{C.plex_url}{path}?{urllib.parse.urlencode(params, safe=',:/')}"
    req = urllib.request.Request(url, method=method, headers={
        "Accept": "application/json", "X-Plex-Product": APP_NAME, "X-Plex-Client-Identifier": APP_NAME.lower()})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        e.where = f"{method} {path}"  # which call Plex refused, for the log
        raise
    return (json.loads(raw).get("MediaContainer") or {}) if raw.strip() else {}


# --------------------------------------------------------------------------- #
# Sign in with Plex: a PIN on plex.tv that the user confirms in a Plex window. Mountarr then
# lists the user's own servers, tries their addresses and suggests the mount path from the
# library folders. Tokens never leave the server: the web UI only sees names and addresses.
# --------------------------------------------------------------------------- #
PLEX_TV = os.environ.get("PLEX_TV_API", "https://plex.tv")  # changed in tests only
PLEX_PIN_TTL = 1800  # plex.tv lets a PIN wait about this long
_plex_pins = {}  # pin id -> {"t": created, "token": account token, "servers": [...]}
_plex_pins_lock = threading.Lock()


def plex_client_id():
    """This installation's own client ID for plex.tv (it lists sign-ins per client), kept in DATA_DIR."""
    path = os.path.join(C.data_dir, "plex-client-id")
    try:
        with open(path, encoding="utf-8") as f:
            cid = f.read().strip()
        if cid:
            return cid
    except OSError:
        pass
    cid = f"{APP_NAME.lower()}-{os.urandom(12).hex()}"
    os.makedirs(C.data_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(cid)
    return cid


def plex_tv(method, path, token=None, **params):
    hdr = {"Accept": "application/json", "User-Agent": USER_AGENT, "X-Plex-Product": APP_NAME,
           "X-Plex-Version": VERSION, "X-Plex-Client-Identifier": plex_client_id()}
    if token:
        hdr["X-Plex-Token"] = token
    url = f"{PLEX_TV}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    req = urllib.request.Request(url, data=b"" if method == "POST" else None, method=method, headers=hdr)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read() or b"null")


def plex_library_folders(uri, token, timeout=5):
    """[(library title, folder)] of a Plex server; raises when it doesn't answer or refuses the token."""
    req = urllib.request.Request(f"{uri}/library/sections?{urllib.parse.urlencode({'X-Plex-Token': token})}",
                                 headers={"Accept": "application/json", "X-Plex-Product": APP_NAME,
                                          "X-Plex-Client-Identifier": plex_client_id()})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        mc = json.loads(r.read() or b"{}").get("MediaContainer") or {}
    return [(d.get("title") or "", loc.get("path") or "")
            for d in mc.get("Directory") or [] for loc in d.get("Location") or []]


def plex_suggest_path(folders):
    """The mount path as Plex sees it: the parent of library folders named like Mountarr's movies
    and series folders. Most matches win, then a parent called vod (Mountarr's own name)."""
    found = {}
    for title, path in folders:
        m = re.match(r"(.+)[/\\]([^/\\]+)[/\\]?$", path.strip())
        if m and m.group(2) in (C.movies_dir, C.series_dir):
            found.setdefault(m.group(1), {})[m.group(2)] = title
    if not found:
        return None, []
    best = max(found, key=lambda p: (len(found[p]), re.search(r"[/\\]vod$", p) is not None, "mountarr" in p.lower()))
    return best, sorted(set(found[best].values()))


def plex_pin_start():
    pin = plex_tv("POST", "/api/v2/pins", strong="true")
    now = time.time()
    with _plex_pins_lock:
        for k in [k for k, v in _plex_pins.items() if now - v["t"] > PLEX_PIN_TTL]:
            del _plex_pins[k]
        if len(_plex_pins) >= 20:
            raise Refused("Too many sign-ins at once, try again in a few minutes.")
        _plex_pins[str(pin["id"])] = {"t": now, "token": None, "servers": None}
    q = urllib.parse.urlencode({"clientID": plex_client_id(), "code": pin["code"],
                                "context[device][product]": APP_NAME})
    return {"id": pin["id"], "url": f"https://app.plex.tv/auth#?{q}"}


def _plex_pin(pin_id):
    with _plex_pins_lock:
        p = _plex_pins.get(str(pin_id))
    if not p or time.time() - p["t"] > PLEX_PIN_TTL:
        raise Refused("The Plex sign-in ran out. Start it again.")
    return p


def plex_pin_check(pin_id):
    """{"done": False} until the user confirmed the PIN, then the servers with their addresses."""
    p = _plex_pin(pin_id)
    if p["servers"] is None:
        token = (plex_tv("GET", f"/api/v2/pins/{int(pin_id)}") or {}).get("authToken")
        if not token:
            return {"done": False}
        servers = []
        for res in plex_tv("GET", "/api/v2/resources", token=token, includeHttps=1, includeRelay=0) or []:
            if "server" not in (res.get("provides") or "") or not res.get("owned"):
                continue  # only own servers: Mountarr's scans and collections need the owner
            uris = []
            for c in sorted(res.get("connections") or [], key=lambda c: not c.get("local")):
                if c.get("relay") or not c.get("uri"):
                    continue
                if c.get("local") and c.get("address") and c.get("port"):
                    # plain address first: plex.direct names fail where the router blocks them (DNS rebinding)
                    uris.append({"uri": f"http://{c['address']}:{c['port']}", "local": True})
                uris.append({"uri": c["uri"].rstrip("/"), "local": bool(c.get("local"))})
            seen = set()
            uris = [u for u in uris if not (u["uri"] in seen or seen.add(u["uri"]))]
            servers.append({"name": res.get("name") or "Plex", "uris": uris})

        def probe(u):
            try:
                u["folders"], u["ok"] = plex_library_folders(u["uri"], token), True
            except Exception as e:
                u["ok"] = False
                dlog("Plex sign-in:", u["uri"], "does not answer:", type(e).__name__)
        threads = [threading.Thread(target=probe, args=(u,), daemon=True) for s in servers for u in s["uris"]]
        for t in threads:  # all addresses at once: one that doesn't answer costs its timeout only once
            t.start()
        for t in threads:
            t.join(10)
        for srv in servers:
            ok = [u for u in srv["uris"] if u.get("ok")]
            srv["path"] = plex_suggest_path(ok[0].pop("folders")) if ok else None
            for u in srv["uris"]:
                u.pop("folders", None)
        with _plex_pins_lock:
            # the account token: Mountarr needs the owner for scans, collections and the watchlist
            p["token"], p["servers"] = token, servers
    out = []
    for s in p["servers"]:
        path, libs = s.get("path") or (None, [])
        out.append({"name": s["name"], "uris": [{"uri": u["uri"], "local": u["local"], "ok": u.get("ok", False)}
                                                for u in s["uris"]],
                    "path": path, "libraries": libs})
    return {"done": True, "servers": out}


def plex_pin_use(pin_id, server, uri, path):
    p = _plex_pin(pin_id)
    if not p["servers"] or not isinstance(server, int) or not 0 <= server < len(p["servers"]):
        raise Refused("Unknown server.")
    # the token only goes to an address plex.tv listed for this server
    if uri not in {u["uri"] for u in p["servers"][server]["uris"]}:
        raise Refused("Unknown address.")
    try:
        plex_library_folders(uri, p["token"], timeout=10)
    except Exception as e:
        raise Refused(f"Plex does not answer at {uri} ({type(e).__name__}).") from e
    result = api_post("settings", {"plex_url": uri, "plex_token": p["token"], "plex_library_path": str(path or ""),
                                   "plex_section_movies": "", "plex_section_series": ""})
    with _plex_pins_lock:
        _plex_pins.pop(str(pin_id), None)
    log(f"Plex: signed in, server {p['servers'][server]['name']} at {uri}")
    return result


class Collections:
    """Collections in Plex and in Jellyfin/Emby: from VOD categories, the watchlist, the source's data
    and your own picks. Mountarr only touches collections it created itself (remembered in
    /data/collections.json and collections_jellyfin.json), so tools such as Rotatarr or Kometa can show
    and rotate them like any other collection."""
    EVERY = 3600
    BATCH = 100  # item ids per request, keeps the URL short

    def __init__(self):
        self.mine = {}  # our id ("movie:c:action", "wl:series", "auto:top_movies") -> {"key", "title", "sid"}
        self.counts = {}  # our id -> titles found in Plex at the last run
        self.mine_jf, self.counts_jf = {}, {}  # the same for Jellyfin/Emby: our id -> {"key", "title"}
        self.wake = threading.Event()
        self.status = self.status_jf = ""
        self.last = 0.0

    @property
    def file(self):
        return os.path.join(C.data_dir, "collections.json")

    @property
    def file_jf(self):
        return os.path.join(C.data_dir, "collections_jellyfin.json")

    def load(self):
        for attr, path in (("mine", self.file), ("mine_jf", self.file_jf)):
            try:
                with open(path, encoding="utf-8") as f:
                    setattr(self, attr, json.load(f))
            except (OSError, ValueError):
                setattr(self, attr, {})

    def save(self):
        write_json(self.file, self.mine)
        if self.mine_jf or os.path.exists(self.file_jf):
            write_json(self.file_jf, self.mine_jf)

    @staticmethod
    def servers():
        """The media servers collections go to."""
        return [n for n, on in (("plex", C.plex_url and C.plex_token), ("jellyfin", C.jellyfin_url and C.jellyfin_api_key)) if on]

    # collections from the source's own data: id -> (kind, default title)
    AUTO = {"new_movies": ("movie", "New arrivals"), "top_movies": ("movie", "Top rated"),
            "new_episodes": ("series", "New episodes")}
    NEW_DAYS, EPISODE_DAYS, TOP = 30, 14, 100

    @classmethod
    def enabled(cls):
        return bool(cls.servers() and (
            any(C.collection_categories.get(k) for k in ("movie", "series")) or C.collection_watchlist
            or C.collection_auto or any(c.get("on", True) for c in C.collection_custom.values())))

    @staticmethod
    def group_key(name):
        """Category names that only differ in case, punctuation or a part NAME_STRIP_REGEX removes
        ("DE - Action", "EN - Action") make one collection."""
        return re.sub(r"[\W_]+", " ", name).strip().casefold() or name

    def plan(self, kind, everything=False):
        """Our collection id -> {"title", "default", "kind", "source", "cats", "on", "items"} from the
        catalog, without asking Plex. `everything` also lists collections that are switched off."""
        cats = [str(c) for c in C.collection_categories.get(kind, [])]
        auto = set(C.collection_auto)
        with S.lock:
            items = list(S.movies if kind == "movie" else S.series)
            names = dict(S.categories.get(kind, {}))
        S._prepare_selection()
        groups, catmap = {}, {}
        for cat in cats:
            raw = names.get(cat, cat)
            name = (S.strip_re.sub("", raw).strip() if S.strip_re else raw.strip()) or raw
            cid = f"{kind}:c:{self.group_key(name)}"
            g = groups.setdefault(cid, {"default": name, "source": [], "cats": [], "on": True})
            g["source"].append(raw)
            g["cats"].append(cat)
            catmap[cat] = cid
        if C.collection_watchlist or everything:
            groups[f"wl:{kind}"] = {"default": C.collection_watchlist_title, "source": ["Watchlist"],
                                    "cats": [], "on": C.collection_watchlist}
        for aid, (k, title) in self.AUTO.items():
            if k == kind and (aid in auto or everything):
                groups[f"auto:{aid}"] = {"default": title, "source": [], "cats": [], "on": aid in auto}
        mine = {}  # title key -> our own collections it is in
        for cid, c in C.collection_custom.items():
            if c.get("kind") == kind and (c.get("on", True) or everything):
                groups[cid] = {"default": c.get("title") or cid, "source": ["Your pick"], "cats": [],
                               "on": c.get("on", True)}
                for k in c.get("keys") or []:
                    mine.setdefault(k, []).append(cid)
        for g in groups.values():
            g["items"], g["kind"] = [], kind
        now, tops = time.time(), []
        with S.lock:  # a show is new when an episode is: the source's date of its newest episode
            newest = {sid: max((e.get("added") or 0 for e in v.get("eps") or []), default=0)
                      for sid, v in S.series_info.items()} if kind == "series" else {}
        for it in items:
            if not S.selected(kind, it):
                continue
            cid = catmap.get(str(it.get("cat")))
            if cid:
                groups[cid]["items"].append(it)
            if mine:
                for cid in mine.get(S.title_key(kind, it), ()):
                    groups[cid]["items"].append(it)
            if f"wl:{kind}" in groups and WL.has(kind, it):
                groups[f"wl:{kind}"]["items"].append(it)
            added = max(it.get("added") or 0, newest.get(str(it["id"]), 0))
            if "auto:new_movies" in groups and added > now - self.NEW_DAYS * 86400:
                groups["auto:new_movies"]["items"].append(it)
            if "auto:new_episodes" in groups and added > now - self.EPISODE_DAYS * 86400:
                groups["auto:new_episodes"]["items"].append(it)
            if "auto:top_movies" in groups and it.get("rating"):
                tops.append(it)
        if "auto:top_movies" in groups:
            seen = set()
            for it in sorted(tops, key=lambda x: -x["rating"]):
                k = S.title_key(kind, it)
                if k not in seen:
                    seen.add(k)
                    groups["auto:top_movies"]["items"].append(it)
                    if len(seen) >= self.TOP:
                        break
        # a title of its own from the settings; two collections given the same title become one
        out, by_title = {}, {}
        for cid in sorted(groups):
            g = groups[cid]
            g["title"] = str(C.collection_names.get(cid) or "").strip() or g["default"]
            first = by_title.get(g["title"].casefold())
            if first and g["on"] and out[first]["on"]:
                f = out[first]
                f["items"] += g["items"]
                f["source"] += g["source"]
                f["cats"] += g["cats"]
                continue
            if g["on"]:
                by_title.setdefault(g["title"].casefold(), cid)
            out[cid] = g
        for g in out.values():
            g["source"] = ", ".join(dict.fromkeys(g["source"]))
        return out

    @staticmethod
    def _plex_items(sid, kind):
        """{tmdb id: ratingKey} and {title key: ratingKey} of one Plex library."""
        by_tmdb, by_title, start = {}, {}, 0
        while True:
            mc = plex_json("GET", f"/library/sections/{sid}/all", type=1 if kind == "movie" else 2,
                           includeGuids=1, **{"X-Plex-Container-Start": start, "X-Plex-Container-Size": 500})
            items = mc.get("Metadata") or []
            for it in items:
                k = str(it.get("ratingKey"))
                for g in it.get("Guid") or []:
                    gid = str(g.get("id", ""))
                    if gid.startswith("tmdb://"):
                        by_tmdb[gid[7:]] = k
                for t in {it.get("title"), it.get("originalTitle")} - {None, ""}:
                    tt, yy = title_year(t, it.get("year"), None)
                    by_title.setdefault(f"{kind[0]}:{base_name(tt, yy).lower()}", k)
            start += len(items)
            if not items or start >= int(mc.get("totalSize") or mc.get("size") or 0):
                return by_tmdb, by_title

    def wanted(self, kind, find, counts, mine=None):
        """Our collection id -> (title, set of the media server's item keys). `find` gives the key of a
        catalog entry, None while the server doesn't have it yet (added on a later run)."""
        out = {}
        for cid, g in self.plan(kind).items():
            keys = {k for k in map(find, g["items"]) if k}
            counts[cid] = len(keys)
            # collections made by 1.5 were kept per category id: carry them over instead of a new one
            for old in [f"{kind}:{c}" for c in g["cats"]] if mine is not None else []:
                if cid not in mine and old in mine:
                    mine[cid] = mine.pop(old)
                    self.save()
            if keys:
                out[cid] = (g["title"], keys)
        return out

    def overview(self):
        """Every collection Mountarr makes or can make, for the settings page."""
        rows = []
        for kind, top, on in (("movie", C.movies_dir, C.enable_movies), ("series", C.series_dir, C.enable_series)):
            if not on:
                continue
            for cid, g in self.plan(kind, everything=True).items():
                if cid.startswith("wl:") and not g["on"] and not WL.enabled():
                    continue  # no watchlist set up
                covers = []
                for it in sorted(g["items"], key=lambda x: -(x.get("added") or 0)):
                    if it.get("img") and len(covers) < 6:
                        ref = f"api/poster/{kind}/{urllib.parse.quote(str(it['id']))}"
                        if ref not in covers:
                            covers.append(ref)
                rows.append({"id": cid, "kind": kind, "title": g["title"], "default": g["default"], "covers": covers,
                             "source": g["source"], "on": g["on"], "auto": cid.startswith("auto:"),
                             "own": cid.startswith("my:"),
                             "titles": len({S.title_key(kind, it) for it in g["items"]}),
                             "in_plex": self.counts.get(cid) if cid in self.mine else None,
                             "in_jf": self.counts_jf.get(cid) if cid in self.mine_jf else None})
        rank = {"my": 1, "wl": 2, "auto": 3}  # categories, own collections, watchlist, automatic ones
        rows.sort(key=lambda r: (rank.get(r["id"].split(":")[0], 0), r["kind"] != "movie", r["title"].casefold()))
        return rows

    def titles(self, cid):
        """The titles of one collection for its edit panel: one entry per title, newest first."""
        kind = cid.split(":")[1] if cid.startswith("wl:") else \
            self.AUTO[cid[5:]][0] if cid.startswith("auto:") and cid[5:] in self.AUTO else \
            C.collection_custom.get(cid, {}).get("kind") or cid.split(":")[0]
        if kind not in ("movie", "series"):
            raise KeyError(cid)
        g = self.plan(kind, everything=True).get(cid)
        if g is None:
            raise KeyError(cid)
        seen, out = set(), []
        for it in sorted(g["items"], key=lambda x: -(x.get("added") or 0)):
            k = S.title_key(kind, it)
            if k in seen:
                continue
            seen.add(k)
            title, year = title_year(it["name"], it.get("year"), S.strip_re)
            out.append({"key": k, "title": title, "year": year,
                        "poster": f"api/poster/{kind}/{urllib.parse.quote(str(it['id']))}" if it.get("img") else ""})
        missing = []  # own picks that are not in the library (excluded, or gone from the source)
        if cid.startswith("my:"):
            missing = [k for k in C.collection_custom.get(cid, {}).get("keys") or [] if k not in seen]
        return {"id": cid, "kind": kind, "title": g["title"], "default": g["default"], "on": g["on"],
                "own": cid.startswith("my:"), "auto": cid.startswith("auto:"), "source": ", ".join(dict.fromkeys(g["source"]))
                if isinstance(g["source"], list) else g["source"], "cats": g["cats"],
                "in_plex": self.counts.get(cid) if cid in self.mine else None,
                "in_jf": self.counts_jf.get(cid) if cid in self.mine_jf else None,
                "total": len(out), "items": out[:400], "missing": len(missing)}

    def of_title(self, kind, key):
        """The collections a title is in."""
        out = []
        for cid, g in self.plan(kind).items():
            if any(S.title_key(kind, it) == key for it in g["items"]) or \
                    (cid.startswith("my:") and key in (C.collection_custom.get(cid, {}).get("keys") or [])):
                out.append({"id": cid, "title": g["title"], "own": cid.startswith("my:")})
        return out

    def change(self, cid, body):
        """Rename a collection or switch it on/off from the settings page; make, fill and delete our
        own collections. Returns the collection id."""
        if "create" in body and isinstance(body["create"], dict) and body["create"].get("category"):
            c = body["create"]  # {"create": {"category", "kind"}}: a collection of a source category
            kind = "series" if c.get("kind") == "series" else "movie"
            cat = str(c["category"])
            lst = {str(x) for x in C.collection_categories.get(kind, [])} | {cat}
            C.collection_categories = dict(C.collection_categories, **{kind: sorted(lst)})
            save_settings()
            self.wake.set()
            raw = S.categories.get(kind, {}).get(cat, cat)
            name = (S.strip_re.sub("", raw).strip() if S.strip_re else raw.strip()) or raw
            return f"{kind}:c:{self.group_key(name)}"
        if "create" in body:  # {"create": {"title", "kind"}}
            c = body["create"] if isinstance(body["create"], dict) else {}
            title = str(c.get("title") or "").strip()[:120]
            kind = "series" if c.get("kind") == "series" else "movie"
            if not title:
                raise ValueError("a collection needs a name")
            n = 1 + max([int(k[3:]) for k in C.collection_custom if k[3:].isdigit()] or [0])
            cid = f"my:{n}"
            C.collection_custom = dict(C.collection_custom, **{cid: {"title": title, "kind": kind, "on": True,
                                                                     "keys": []}})
        if cid.startswith("my:"):
            custom = {k: dict(v) for k, v in C.collection_custom.items()}
            c = custom.get(cid)
            if c is None:
                raise KeyError(cid)
            keys = list(c.get("keys") or [])
            if body.get("add") and body["add"] not in keys:
                keys.append(str(body["add"]))
            if body.get("remove") in keys:
                keys.remove(body["remove"])
            if isinstance(body.get("keys"), list):  # the whole selection from the poster browser
                keys = list(dict.fromkeys(str(k) for k in body["keys"]))
            c["keys"] = keys
            if str(body.get("title") or "").strip():
                c["title"] = str(body["title"]).strip()[:120]
                body = {k: v for k, v in body.items() if k != "title"}
            if "on" in body:
                c["on"] = bool(body["on"])
                body = {k: v for k, v in body.items() if k != "on"}
            if body.get("delete"):
                del custom[cid]
                names = dict(C.collection_names)
                names.pop(cid, None)
                C.collection_names = names
            C.collection_custom = custom
        kind = cid.split(":")[1] if cid.startswith("wl:") else cid.split(":")[0]
        if "title" in body and not cid.startswith("my:"):
            names = dict(C.collection_names)
            t = str(body.get("title") or "").strip()[:120]
            if t:
                names[cid] = t
            else:
                names.pop(cid, None)
            C.collection_names = names
        if "on" in body:
            on = bool(body["on"])
            if cid.startswith("auto:"):
                aid = cid[5:]
                if aid not in self.AUTO:
                    raise KeyError(cid)
                C.collection_auto = sorted(set(C.collection_auto) | {aid} if on else set(C.collection_auto) - {aid})
            elif cid.startswith("wl:"):
                C.collection_watchlist = on
            elif not on and kind in ("movie", "series"):
                g = self.plan(kind).get(cid)
                if g:
                    lst = {str(x) for x in C.collection_categories.get(kind, [])} - set(g["cats"])
                    C.collection_categories = dict(C.collection_categories, **{kind: sorted(lst)})
        save_settings()
        self.wake.set()
        return cid

    def _uri(self, machine, keys):
        return f"server://{machine}/com.plexapp.plugins.library/library/metadata/{','.join(keys)}"

    def sync(self):
        if not S.plex_sections:
            S.plex_sections = plex_sections()
        machine = plex_json("GET", "/").get("machineIdentifier")
        if not machine:
            raise RuntimeError("Plex did not report its machine id")
        want_all = {}
        for kind, top in (("movie", C.movies_dir), ("series", C.series_dir)):
            sid = S.plex_sections.get(top)
            if not sid:
                continue
            by_tmdb, by_title = self._plex_items(sid, kind)

            def find(it, kind=kind):
                t = str(it.get("tmdb") or "").strip()
                return (by_tmdb.get(t) if t and t != "0" else None) or by_title.get(S.title_key(kind, it))
            for cid, (title, keys) in self.wanted(kind, find, self.counts, self.mine).items():
                want_all[cid] = (title, keys, sid, kind)
        made = 0
        for cid, (title, keys, sid, kind) in want_all.items():
            mine = self.mine.get(cid)
            have = None
            if mine:
                try:
                    have = {str(i["ratingKey"]) for i in
                            plex_json("GET", f"/library/collections/{mine['key']}/children").get("Metadata") or []}
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        raise
                    mine = None  # deleted in Plex: make it again
            if not mine:
                keys_l = sorted(keys)
                mc = plex_json("POST", "/library/collections", type=1 if kind == "movie" else 2, title=title,
                               smart=0, sectionId=sid, uri=self._uri(machine, keys_l[:self.BATCH]))
                key = str(((mc.get("Metadata") or [{}])[0]).get("ratingKey") or "")
                if not key:
                    continue
                mine = self.mine[cid] = {"key": key, "title": title, "sid": sid}
                have = set(keys_l[:self.BATCH])
                made += 1
                self.save()
            add = sorted(keys - have)
            for i in range(0, len(add), self.BATCH):
                plex_json("PUT", f"/library/collections/{mine['key']}/items", uri=self._uri(machine, add[i:i + self.BATCH]))
            for k in sorted(have - keys):
                plex_json("DELETE", f"/library/collections/{mine['key']}/items/{k}")
            if mine.get("title") != title:  # category renamed at the source, or a new title in the settings
                plex_json("PUT", f"/library/sections/{sid}/all", type=18, id=mine["key"],
                          **{"title.value": title, "title.locked": 1})
                mine["title"] = title
                self.save()
        for cid in [c for c in self.mine if c not in want_all]:  # switched off, or nothing left in it
            try:
                plex_json("DELETE", f"/library/metadata/{self.mine[cid]['key']}")
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
            del self.mine[cid]
            self.save()
        self.status = f"{len(want_all)} collections"
        if made:
            log(f"Plex: {made} collections created, {len(want_all)} kept up to date")

    @staticmethod
    def _jf_user():
        """An administrator: Jellyfin and Emby list a collection's titles only for a user."""
        users = jellyfin_json("GET", "/Users") or []
        admin = [u for u in users if (u.get("Policy") or {}).get("IsAdministrator")]
        if not (admin or users):
            raise RuntimeError("no user on the server")
        return str((admin or users)[0]["Id"])

    @staticmethod
    def _jf_pages(uid, **params):
        """All items of one query, 500 at a time."""
        start = 0
        while True:
            r = jellyfin_json("GET", "/Items", userId=uid, StartIndex=start, Limit=500, **params) or {}
            items = r.get("Items") or []
            yield from items
            start += len(items)
            if not items or start >= int(r.get("TotalRecordCount") or 0):
                return

    def _jf_items(self, uid, kind):
        """{our title key: item id} from the folder names (Mountarr's own, the surest match),
        {tmdb id: item id} and {title key: item id} from the server's metadata."""
        by_folder, by_tmdb, by_title = {}, {}, {}
        for it in self._jf_pages(uid, Recursive="true", IncludeItemTypes="Movie" if kind == "movie" else "Series",
                                 Fields="ProviderIds,Path,ProductionYear"):
            iid = str(it.get("Id") or "")
            parts = str(it.get("Path") or "").replace("\\", "/").rstrip("/").split("/")
            # a movie's path is its file, a series' path its folder; folder names have dots ("Mr. Robot")
            folder = parts[-2] if kind == "movie" and len(parts) > 1 else parts[-1]
            folder = re.sub(r"\s*\{tmdb-\d+\}", "", urllib.parse.unquote(folder)).strip().lower()
            if folder:
                by_folder.setdefault(f"{kind[0]}:{folder}", iid)
            for k, v in (it.get("ProviderIds") or {}).items():
                if k.lower() == "tmdb" and str(v).strip():
                    by_tmdb.setdefault(str(v).strip(), iid)
            if it.get("Name"):
                tt, yy = title_year(re.sub(r"\s*\{tmdb-\d+\}", "", it["Name"]), it.get("ProductionYear"), None)
                by_title.setdefault(f"{kind[0]}:{base_name(tt, yy).lower()}", iid)
        return by_folder, by_tmdb, by_title

    def sync_jf(self):
        jellyfin_name()
        uid = self._jf_user()
        want_all = {}
        for kind, on in (("movie", C.enable_movies), ("series", C.enable_series)):
            if not on:
                continue
            by_folder, by_tmdb, by_title = self._jf_items(uid, kind)

            def find(it, kind=kind):
                key, t = S.title_key(kind, it), str(it.get("tmdb") or "").strip()
                return by_folder.get(key) or (by_tmdb.get(t) if t and t != "0" else None) or by_title.get(key)
            want_all.update(self.wanted(kind, find, self.counts_jf))
        exists = {str(b.get("Id")) for b in self._jf_pages(uid, Recursive="true", IncludeItemTypes="BoxSet")}
        made = 0
        for cid, (title, keys) in want_all.items():
            mine = self.mine_jf.get(cid)
            if mine and mine["key"] not in exists:
                mine = None  # deleted on the server: make it again
            if mine:
                have = {str(i.get("Id")) for i in self._jf_pages(uid, ParentId=mine["key"])}
                if mine.get("title") != title:
                    # renamed: the server takes its whole item back with the new name. Before the titles
                    # change: Emby then reads the collection again, from the folder of its new name
                    item = jellyfin_json("GET", f"/Users/{uid}/Items/{mine['key']}")
                    item["Name"] = title
                    jellyfin_json("POST", f"/Items/{mine['key']}", item)
                    mine["title"] = title
                    self.save()
            else:
                keys_l = sorted(keys)
                key = str((jellyfin_json("POST", "/Collections", Name=title, Ids=",".join(keys_l[:self.BATCH])) or {}).get("Id") or "")
                if not key:
                    continue
                mine = self.mine_jf[cid] = {"key": key, "title": title}
                have = set(keys_l[:self.BATCH])
                made += 1
                self.save()
            add, drop = sorted(keys - have), sorted(have - keys)
            for i in range(0, len(add), self.BATCH):
                jellyfin_json("POST", f"/Collections/{mine['key']}/Items", Ids=",".join(add[i:i + self.BATCH]))
            for i in range(0, len(drop), self.BATCH):
                jellyfin_json("DELETE", f"/Collections/{mine['key']}/Items", Ids=",".join(drop[i:i + self.BATCH]))
        for cid in [c for c in self.mine_jf if c not in want_all]:  # switched off, or nothing left in it
            if self.mine_jf[cid]["key"] in exists:
                jellyfin_json("DELETE", f"/Items/{self.mine_jf[cid]['key']}")
            del self.mine_jf[cid]
            self.save()
        self.status_jf = f"{len(want_all)} collections"
        if made:
            log(f"{jellyfin_name()}: {made} collections created, {len(want_all)} kept up to date")

    def info(self):
        return {"on": self.enabled(), "status": self.status, "status_jf": self.status_jf, "last": self.last,
                "collections": sorted({v["title"] for v in [*self.mine.values(), *self.mine_jf.values()]}),
                "list": self.overview()}

    def loop(self):
        self.load()
        self.wake.wait(60)  # let the catalog load first
        self.wake.clear()
        while True:
            for server in self.servers():
                if self.enabled() or (self.mine if server == "plex" else self.mine_jf):  # or ours to clean up
                    try:
                        self.sync() if server == "plex" else self.sync_jf()
                        self.last = time.time()
                    except Exception as e:
                        where = getattr(e, "where", "")
                        status = f"failed ({getattr(e, 'code', None) or type(e).__name__}{', ' + where if where else ''})"
                        if server == "plex":
                            self.status = status
                        else:
                            self.status_jf = status
                        log(f"{'Plex' if server == 'plex' else jellyfin_name()} collections:", status)
            self.wake.wait(self.EVERY)
            self.wake.clear()


COL = Collections()


def plex_scan(paths):
    if not S.plex_sections:
        S.plex_sections = plex_sections()
        if not S.plex_sections:
            log("Plex: no matching library found (check PLEX_LIBRARY_PATH / PLEX_SECTION_*)")
            return False
    by_top = {}
    for p in paths:
        by_top.setdefault(p.split("/")[0], []).append(p)
    for top, group in by_top.items():
        sid = S.plex_sections.get(top)
        if not sid:
            continue
        if len(group) <= 50:  # partial scans of just the new folders
            for p in group:
                plex_get(f"/library/sections/{sid}/refresh", path=f"{C.plex_library_path}/{p}")
        else:
            plex_get(f"/library/sections/{sid}/refresh")
        log(f"Plex: scan triggered for {len(group)} new folder(s) in '{top}'")
    return True


TRASH_WAIT = 1800  # after the last scan request: time for Plex to finish scanning
_trash = {"scan": 0.0}  # when Mountarr last sent new folders to Plex


def plex_trash_count(sid, kind):
    """(items in the trash, all items) of a library: movies, or episodes and shows."""
    page = {"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 0}
    trashed = total = 0
    for typ in ((1,) if kind == "movie" else (4, 2)):
        t = plex_json("GET", f"/library/sections/{sid}/all", type=typ, trash=1, **page).get("totalSize")
        n = plex_json("GET", f"/library/sections/{sid}/all", type=typ, **page).get("totalSize")
        if t is None or n is None:
            return None, None
        trashed, total = max(trashed, int(t)), max(total, int(n))
    return trashed, total


def plex_trash_tick():
    """Empties the trash of Mountarr's Plex libraries once a scan Mountarr sent has had time to
    finish, like Plex's "Empty trash automatically after every scan", but only when the built-in
    mount worked the whole time and only a few titles are in the trash. A mount problem during a
    scan puts titles in the trash, and emptying it then would lose them with their watch state."""
    sent = _trash["scan"]
    if not sent or time.time() - sent < TRASH_WAIT or S.plex_new or S.hold:
        return
    _trash["scan"] = 0.0
    if M.state != "mounted" or not M.since or M.since > sent:
        log("Plex: trash not emptied, the mount was not up during the whole scan")
        return
    busy = [d for d in plex_json("GET", "/library/sections").get("Directory") or []
            if str(d.get("key")) in {str(v) for v in S.plex_sections.values()} and d.get("refreshing")]
    if busy:
        _trash["scan"] = time.time() - TRASH_WAIT + 600  # still scanning: look again in 10 minutes
        return
    for top, sid in S.plex_sections.items():
        kind = "movie" if top == C.movies_dir else "series"
        trashed, total = plex_trash_count(sid, kind)
        if not trashed:
            continue
        if trashed > max(20, total * 0.05):
            log(f"Plex: trash of '{top}' not emptied, {trashed} of {total} items are in it. "
                "Check the mount, then empty it in Plex")
            continue
        plex_json("PUT", f"/library/sections/{sid}/emptyTrash")
        log(f"Plex: emptied the trash of '{top}' ({trashed} items)")


def jellyfin_json(method, path, body=None, timeout=60, **params):
    """Jellyfin and Emby share this API. Both headers: Emby reads X-Emby-Token, newer Jellyfin only
    the Authorization one."""
    url = f"{C.jellyfin_url}{path}" + (f"?{urllib.parse.urlencode(params, safe=',')}" if params else "")
    data = json.dumps(body).encode() if body is not None else b"" if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json", "Accept": "application/json", "X-Emby-Token": C.jellyfin_api_key,
        "Authorization": f'MediaBrowser Token="{C.jellyfin_api_key}"', "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        e.where = f"{method} {path}"  # which call the server refused, for the log
        raise
    return json.loads(raw) if raw.strip() else {}


def jellyfin_post(path, body=None):
    jellyfin_json("POST", path, body)


_JF_NAMES = {}


def jellyfin_name(ask=True):
    """"Jellyfin" or "Emby": they share the API, only Jellyfin names itself in /System/Info/Public.
    ask=False: only what an earlier question found out, never waits for the server."""
    url = C.jellyfin_url
    if url not in _JF_NAMES and ask:
        try:
            product = str(jellyfin_json("GET", "/System/Info/Public", timeout=5).get("ProductName") or "")
            _JF_NAMES[url] = "Jellyfin" if "jellyfin" in product.lower() else "Emby"
        except Exception:
            pass
    return _JF_NAMES.get(url, "Jellyfin/Emby")


def jellyfin_scan(paths):
    """Jellyfin and Emby share this API: report new folders, or refresh all libraries."""
    if C.jellyfin_library_path and len(paths) <= 500:
        jellyfin_post("/Library/Media/Updated", {"Updates": [
            {"Path": f"{C.jellyfin_library_path}/{p}", "UpdateType": "Created"} for p in paths]})
        log(f"{jellyfin_name()}: reported {len(paths)} new folder(s)")
    else:
        jellyfin_post("/Library/Refresh")
        log(f"{jellyfin_name()}: library refresh triggered ({len(paths)} new folder(s))")
    return True


def scan_tick():
    now = time.time()
    forced, S.plex_force = S.plex_force, False
    if not forced and now - S.plex_last_scan < C.plex_scan_interval:
        return
    with S.lock:
        ready = [p for p, t in S.plex_new.items() if forced or now - t >= C.plex_scan_delay]
    if not ready:
        return
    S.plex_last_scan = now
    done = True
    for name, enabled, fn in (("Plex", C.plex_enabled, plex_scan), ("Jellyfin/Emby", C.jellyfin_enabled, jellyfin_scan)):
        if not enabled:
            continue
        try:
            ok = fn(ready)
            done = ok and done
            if ok and fn is plex_scan:
                _trash["scan"] = time.time()
        except Exception as e:
            done = False
            log(f"{name}: scan request failed:", type(e).__name__, e)
    if done:
        with S.lock:
            for p in ready:
                S.plex_new.pop(p, None)


def update_loop():
    """Twice a day: ask GitHub for the latest release (only the version number is used)."""
    while True:
        if C.update_check:
            try:
                req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                             headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    tag = str(json.load(r).get("tag_name", ""))
                if re.fullmatch(r"v?\d+(\.\d+)*", tag):
                    S.latest_version = tag.lstrip("v")
                    if version_tuple(S.latest_version) > version_tuple(VERSION):
                        log(f"Update available: {APP_NAME} {S.latest_version} (running {VERSION})")
            except Exception as e:
                dlog("Update check failed:", type(e).__name__)
        time.sleep(12 * 3600)


def version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


# --------------------------------------------------------------------------- #
# Background threads
# --------------------------------------------------------------------------- #
def maintenance_loop():
    last_save = time.time()
    last_rebuild = 0.0
    last_report, last_probed, last_line = time.time(), 0, None
    catalog_fails = 0
    last_prune = time.time()  # first clean-up some hours after start, when the tree is complete
    while True:
        try:
            if time.time() - last_report >= 600:
                st = status()
                rate = (S.probed_total - last_probed) / ((time.time() - last_report) / 60)
                left = st["files_total"] - st["files_with_size"] - st["files_failed"]
                counts = (st["files_visible"], st["files_total"], left, st["files_failed"])
                if counts != last_line or S.probed_total != last_probed:  # only when something changed
                    log(f"Progress: {st['files_visible']} of {st['files_total']} files ready, {left} waiting, "
                        f"{st['files_failed']} unreachable, {rate:.0f} lookups/min, {st['active_streams']} streaming")
                last_report, last_probed, last_line = time.time(), S.probed_total, counts
                if HC.loaded and HC.limit:
                    HC.trim()  # other files may have filled the disk meanwhile
            if C.xtream_url and time.time() - S.account.get("t", 0) > 900:
                try:
                    account_info(force=True)
                except Exception as e:
                    dlog("Account info not read:", type(e).__name__)
                    S.account["t"] = time.time()  # try again in 15 minutes
            if time.time() - S.last_catalog > C.catalog_refresh_h * 3600:
                try:
                    refresh_catalog()
                except Exception as e:
                    S.last_error = f"Catalog: {type(e).__name__}: {e}"
                    log("Catalog refresh failed, keeping previous catalog:", S.last_error)
                    catalog_fails += 1  # source often still starting after a reboot: retry soon, then every 10 min
                    S.last_catalog = time.time() - C.catalog_refresh_h * 3600 + (60 if catalog_fails <= 5 else 600)
                else:
                    catalog_fails = 0
            since = time.time() - last_rebuild
            if S.dirty_tree and (since > 30 or not S.pending or (S.structure_changed and since > 10)):
                S.rebuild()
                last_rebuild = time.time()
            if time.time() - last_prune > 6 * 3600 and not catalog_fails and not S.dirty_tree and not S.hold:
                last_prune = time.time()
                S.prune_unused()
                keep = {HC.key(f) for f in list(S.files.values())}
                if keep and HC.loaded:  # never on an empty tree (catalog not loaded)
                    HC.prune(keep)
            if C.scan_enabled and (C.plex_auto_scan or S.plex_force):
                scan_tick()
            if C.plex_enabled and C.plex_empty_trash:
                try:
                    plex_trash_tick()
                except Exception as e:
                    log("Plex: emptying the trash failed:", type(e).__name__, e)
            if S.dirty_state and time.time() - last_save > C.save_interval:
                S.save()
                last_save = time.time()
        except Exception as e:
            import traceback
            log("Maintenance error:", type(e).__name__, e, "|", traceback.format_exc(limit=3).replace("\n", " "))
        time.sleep(5)


def series_loop():
    while True:
        S.wait_if_down()
        s = S.next_series() if C.enable_series else None
        if not s:
            time.sleep(30)
            continue
        try:
            fetch_series_info(s)
        except Exception as e:
            if unreachable(e):
                S.mark_down(e)
                continue
            dlog("get_series_info failed:", type(e).__name__)
            with S.lock:  # retry in 1 h instead of looping on it
                S.series_info[str(s["id"])] = {"t": time.time() - C.series_info_ttl_h * 3600 + 3600,
                                              "mod": s.get("mod"), "eps": []}
        time.sleep(C.series_delay)


_workers = []


def ensure_workers():
    while len(_workers) < C.probe_workers:
        t = threading.Thread(target=probe_loop, args=(len(_workers),), daemon=True)
        _workers.append(t)
        t.start()


_spared = set()  # titles already given a second chance after an overload pause


def probe_loop(idx):
    streak = []  # (file, failure entry before) of the current run of failed lookups
    while True:
        if idx >= C.probe_workers:  # reduced in the UI
            time.sleep(5)
            continue
        S.wait_if_down()
        f = S.next_probe()
        if not f:
            time.sleep(5)
            continue
        if not S.slots.try_acquire_probe():
            with S.lock:
                S.in_flight.discard(f["key"])
                S.pending.appendleft(f)
            time.sleep(1)
            continue
        # fetch the start right away while the warm-up may put it into the cache (new title)
        keep, used = None, Warmup.stamp(1, f)
        if C.prefetch and HC.limit and HC.loaded and WARM.room_for(HC.head, used):
            keep = lambda n, g=f: HC.name(g, n, "h")  # noqa: E731
        aid = ACT.start("probe", f)
        try:
            size = probe_size(f["url"], keep, used)
        except UpstreamDown as e:
            busy = isinstance(e, UpstreamBusy)
            with S.lock:
                S.in_flight.discard(f["key"])
                if busy:  # source at its limit: try this title again later, don't blame it
                    S.pending.append(f)
                else:
                    S.pending.appendleft(f)
            if busy:
                S.mark_down(e, message=f"{BUSY_MSG} (HTTP {e.code}), pausing size lookups for 60s")
            else:
                S.mark_down(e)
            continue
        finally:
            S.slots.release_probe()
            ACT.end(aid)
        if size:
            streak.clear()
        else:
            with S.lock:
                prev = S.failures.get(f["key"])
            streak.append((f, list(prev) if prev else None))
        S.record_size(f["key"], size, getattr(_why, "reason", ""))
        if len(streak) >= 10:
            # many failures in a row: the source is struggling, not these titles. Undo the
            # failures, queue the titles again and back off.
            with S.lock:
                for g, prev in streak:
                    if g["key"] in _spared:  # failed again after a pause: really broken
                        continue
                    _spared.add(g["key"])
                    if prev:
                        S.failures[g["key"]] = prev
                    else:
                        S.failures.pop(g["key"], None)
                    if g["key"] not in S.sizes:
                        S.pending.append(g)
                S.dirty_state = True
            streak.clear()
            S.mark_down(None, message="10 size lookups in a row failed, source overloaded? Pausing lookups for 60s, "
                                      "the titles will be retried")
        time.sleep(C.probe_delay)


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #
class _QuietRequests:
    """Folder listings and size checks, counted between two log lines (see Handler.log_request)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.since, self.n = 0.0, {"folders": 0, "checks": 0}

    def count(self, kind):
        """True when the request is not logged on its own line. Writes the summary once a minute."""
        if kind is None:
            return False
        now, line = time.time(), None
        with self.lock:
            if kind in self.n:
                self.since = self.since or now
                self.n[kind] += 1
            if self.since and now - self.since >= 60:
                line = (f"since {time.strftime('%H:%M:%S', time.localtime(self.since))}: "
                        f"{self.n['folders']} folder listings, {self.n['checks']} file checks (HEAD)")
                self.since, self.n = 0.0, dict.fromkeys(self.n, 0)
        if line:
            log("[http]", line)
        return True


HTTP_QUIET = _QuietRequests()


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if isinstance(e, (ConnectionError, TimeoutError)):  # client went away, nothing to report
            return
        log("Request failed:", type(e).__name__, e)


class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if C.debug:
            log("[http]", self.address_string(), fmt % args)

    def log_request(self, code="-", size="-"):
        """Debug only. A media server going through the folders makes rclone ask for every folder and
        check every file (HEAD): those are counted and written as one line a minute. The web UI's own
        requests are left out. Reads of file data and every error stay one line each."""
        if not C.debug:
            return
        try:
            ok = int(code) < 400
        except (TypeError, ValueError):
            ok = True
        path = urllib.parse.urlsplit(self.path).path
        kind = None
        if ok and (path in ("/ui", "/favicon.ico") or path.startswith(("/ui/", "/api/")) and not path.startswith("/api/play/")):
            kind = "ui"
        elif ok and self.command == "HEAD":
            kind = "checks"
        elif ok and self.command == "GET" and path.endswith("/"):
            kind = "folders"
        if not HTTP_QUIET.count(kind):
            super().log_request(code, size)

    def do_HEAD(self):
        self.route(head=True)

    def do_GET(self):
        self.route(head=False)

    def send_simple(self, code, ctype=None, body=b"", head=False, extra=None):
        self.send_response(code)
        if ctype:
            self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and not head:
            self.wfile.write(body)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path.strip("/")
        if not path.startswith("api/"):
            return self.send_simple(405)
        setup = UIP.needed
        if setup and path != "api/setup_password":
            return self.send_simple(403, "text/plain", b"set a password first\n")
        if not setup and path != "api/login" and not self.ui_auth_ok():
            return self.ask_auth()
        if self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            return self.send_simple(403, "text/plain", b"cross-site request\n")
        # exactly application/json: a page elsewhere can only send that after a CORS preflight,
        # which is never answered ("text/plain; x=application/json" needs none)
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return self.send_simple(415, "text/plain", b"json required\n")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0:
            return self.send_simple(400, "text/plain", b"bad length\n")
        if n > 1_000_000:
            return self.send_simple(413)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self.send_simple(400, "text/plain", b"bad json\n")
        try:
            if path == "api/logout":
                return self.send_simple(200, "application/json", b'{"ok": true}', extra=dict(
                    SECURITY_HEADERS, **{"Set-Cookie": f"{UIP.COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"}))
            if path in ("api/setup_password", "api/login"):
                pw = body.get("password") if isinstance(body, dict) else None
                if not isinstance(pw, str) or not pw:
                    raise Refused("Password missing.")
                if path == "api/setup_password":
                    UIP.set(pw)
                elif not UIP.check(pw):
                    time.sleep(1)  # slows down guessing
                    raise Refused("Wrong password.")
                secure = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() == "https"
                return self.send_simple(200, "application/json", b'{"ok": true}', extra=dict(
                    SECURITY_HEADERS, **{"Set-Cookie": UIP.cookie(secure)}))
            else:
                result = api_post(path[4:], body)
        except KeyError:
            return self.send_simple(404, "text/plain", b"unknown endpoint\n")
        except Refused as e:
            return self.send_simple(400, "text/plain", f"{e}\n".encode())
        except Exception as e:
            log("API error:", type(e).__name__, e)
            return self.send_json({"error": str(e)}, 500)
        self.send_json(result)

    def send_json(self, obj, code=200, head=False):
        self.send_simple(code, "application/json", json.dumps(obj, ensure_ascii=False).encode(), head,
                         SECURITY_HEADERS)

    def ui_auth_ok(self):
        """Login cookie from the login page, or basic auth for scripts. Browsers (they send
        Sec-Fetch-*) only count with the cookie: a basic login they still remember from before
        would otherwise outlast "Log out"."""
        if UIP.cookie_ok(self.headers.get("Cookie")):
            return True
        h = self.headers.get("Authorization") or ""
        return h.startswith("Basic ") and "Sec-Fetch-Mode" not in self.headers and UIP.check_header(h)

    def send_poster(self, ref, head):
        """Proxy a poster image from the catalog (only URLs that came from the source itself)."""
        kind, _, pid = ref.partition("/")
        with S.lock:
            if kind == "gone":
                g = S.gone.get(urllib.parse.unquote(pid))
                url = g.get("img", "") if g else ""
            items = S.movies if kind == "movie" else S.series if kind == "series" else []
            idx = _poster_index.get(kind)
            if idx is None or idx[0] is not items:  # rebuild after every catalog refresh
                idx = _poster_index[kind] = (items, {it["id"]: it.get("img") for it in items})
            url = (idx[1].get(pid) or "") if kind != "gone" else url
        if not url:
            return self.send_simple(404)
        cached = _poster_cache.get(url)
        if cached is None:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=10) as r:
                    ctype = r.headers.get("Content-Type", "").split(";")[0].strip()
                    data = r.read(3_000_001)
                if not ctype.startswith("image/") or ctype == "image/svg+xml" or len(data) > 3_000_000:
                    raise ValueError("not a usable image")
                cached = (ctype, data)
            except Exception:
                cached = ("", b"")
            _poster_cache[url] = cached
            while len(_poster_cache) > 300:
                _poster_cache.pop(next(iter(_poster_cache)))
        if not cached[0]:
            return self.send_simple(404)
        self.send_simple(200, cached[0], cached[1], head,
                         {"Cache-Control": "private, max-age=604800", "X-Content-Type-Options": "nosniff"})

    def ask_auth(self, head=False):
        # no WWW-Authenticate: the browser's own login box would pop up instead of the login page
        self.send_simple(401, "text/plain", b"login required\n", head)

    def route(self, head):
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path).strip("/")
        if path == "healthz":
            if M.state == "error":  # Docker/Unraid show the container as unhealthy
                return self.send_simple(503, "text/plain", f"mount: {M.error or 'not mounted'}\n".encode(), head)
            return self.send_simple(200, "text/plain", b"ok\n", head)
        if path in ("ui", "favicon.ico") or path.startswith("ui/") or path.startswith("api/"):
            if UIP.needed:  # first visit without UI_PASSWORD: only the page that sets one
                if path in ("favicon.ico", "ui/logo.svg"):
                    return self.send_simple(200, "image/svg+xml", LOGO_SVG, head)
                if path.startswith("api/"):
                    return self.send_simple(403, "text/plain", b"set a password first\n", head)
                return self.send_simple(200, "text/html; charset=utf-8", LOGIN_HTML["setup"], head, SECURITY_HEADERS)
            if not self.ui_auth_ok():
                if path in ("favicon.ico", "ui/logo.svg"):
                    return self.send_simple(200, "image/svg+xml", LOGO_SVG, head)
                if path in ("ui", "ui/index.html"):
                    return self.send_simple(200, "text/html; charset=utf-8", LOGIN_HTML["login"], head, SECURITY_HEADERS)
                return self.ask_auth(head)
            remember_address(self.headers)
            if path.startswith("api/poster/"):
                return self.send_poster(path[len("api/poster/"):], head)
            if path.startswith("api/play/"):  # the player in the detail window, behind the UI login
                rel = path[len("api/play/"):]
                with S.lock:
                    f = S.files.get(rel) if rel in S.visible else None
                if f is None:
                    return self.send_simple(404, "text/plain", b"not found\n", head)
                return self.send_file_head(f) if head else self.stream_file(f, rel)
            if path.startswith("api/"):
                try:
                    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
                    return self.send_json(api_get(path[4:], q), head=head)
                except KeyError:
                    return self.send_simple(404, "text/plain", b"unknown endpoint\n", head)
            if path == "favicon.ico":
                return self.send_simple(200, "image/svg+xml", LOGO_SVG, head)
            if path == "ui/logo.svg":
                return self.send_simple(200, "image/svg+xml", LOGO_SVG, head)
            return self.send_simple(200, "text/html; charset=utf-8", UI_HTML, head,
                                    SECURITY_HEADERS)
        if C.auth_token:  # token as first path segment: http://host:8899/<token>/
            first, _, rest = path.partition("/")
            if not hmac.compare_digest(first.encode(), C.auth_token.encode()):
                return self.send_simple(401, "text/plain", b"unauthorized\n", head)
            path = rest
        if path == "_status":
            return self.send_simple(200, "application/json", json.dumps(status(), indent=2).encode(), head)
        with S.lock:
            children = S.tree.get(path)
            f = S.files.get(path)
        if children is not None:
            return self.send_listing(path, children, head)
        if f is None:
            return self.send_simple(404, "text/plain", b"not found\n", head)
        if head:
            return self.send_file_head(f)
        return self.stream_file(f, path)

    def send_listing(self, path, children, head):
        rows = []
        for name in sorted(children, key=str.lower):
            is_dir = children[name]
            href = urllib.parse.quote(name) + ("/" if is_dir else "")
            rows.append(f'<a href="{href}">{html_escape(name)}{"/" if is_dir else ""}</a>')
        body = ('<!DOCTYPE html><html><head><meta charset="utf-8"><title>/' + html_escape(path)
                + "</title></head><body>\n" + "<br>\n".join(rows) + "\n</body></html>\n").encode()
        self.send_simple(200, "text/html; charset=utf-8", body, head)

    def file_headers(self, f):
        ext = f["url"].rsplit(".", 1)[-1].lower()
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Accept-Ranges", "bytes")
        if f.get("mtime"):
            self.send_header("Last-Modified", formatdate(f["mtime"], usegmt=True))

    def send_file_head(self, f):
        size = S.sizes.get(f["key"])
        if size is None and S.slots.acquire_stream(10):
            try:
                size = probe_size(f["url"])
                S.record_size(f["key"], size)
            except UpstreamDown:
                size = None
            finally:
                S.slots.release_stream()
        if not size:
            return self.send_simple(503)
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.file_headers(f)
        self.end_headers()

    # ----- streaming -----
    @contextlib.contextmanager
    def upstream_turn(self, f):
        """A slot from the shared budget for one upstream connection. Two readers of the same file
        (playback plus Jellyfin subtitle extraction, two viewers, a probe at playback start) share
        it while a slot is free; otherwise, or from the third reader on, the oldest connection to
        the file is replaced (a seek leaves the old one behind). Yields the stream record, or None
        when no slot became free."""
        rec = {"cancel": False, "key": f["key"], "resp": None, "sock": self.connection}
        with S.lock:
            same = [x for x in S.streams if x["key"] == f["key"] and not x["cancel"]]
            S.streams.append(rec)
        got_slot = False
        try:
            # a 503 here is a read error for the media server: Plex's scanner then skips the whole
            # show, so wait as long as rclone does, but give up once the reader has gone
            deadline = time.time() + STREAM_WAIT
            if len(same) < FILE_READERS:
                got_slot = self.wait_slot(SHARE_WAIT if same else STREAM_WAIT)
                drop = same  # no slot for a parallel reader: replace the others
            else:
                drop = same[:len(same) - FILE_READERS + 1]  # keep the newest, replace the oldest
            if not got_slot and drop:
                with S.lock:
                    for x in drop:
                        x["cancel"] = True
                        abort_stream(x)
                got_slot = self.wait_slot(max(1, deadline - time.time()))
            yield rec if got_slot and not rec["cancel"] else None
        finally:
            if got_slot:
                S.slots.release_stream()
            with S.lock:
                if rec in S.streams:
                    S.streams.remove(rec)

    def wait_slot(self, timeout):
        """A free upstream connection within `timeout` seconds; False early when the reader left."""
        end = time.time() + timeout
        while True:
            left = end - time.time()
            if S.slots.acquire_stream(min(1.0, max(0.0, left))):
                return True
            if left <= 0 or self.client_gone(0):
                return False

    def stream_file(self, f, path=None):
        self.aid = ACT.start("play", f)
        try:
            size = S.sizes.get(f["key"])
            m = re.match(r"bytes=(\d+)-", self.headers.get("Range") or "")
            if size:  # where in the file the read starts, for the activity view
                ACT.update(self.aid, at=(int(m.group(1)) if m else 0, size))
            if C.chunk_size > 0 and size and HC.limit and HC.loaded:
                start, end, partial = self.parse_range(size)
                if start >= size or start > end:
                    return self.send_simple(416, extra={"Content-Range": f"bytes */{size}"})
                reg = HC.region(size, start)
                if reg:
                    return self.stream_cached(f, size, start, end, partial, reg, path)
            with self.upstream_turn(f) as rec:
                if rec is None:
                    return self.send_simple(503)
                if C.chunk_size > 0 and size:
                    rec["chunked"] = time.time()  # when the stream from the source began
                    return self.stream_chunked(f, size, rec)
                return self.stream_passthrough(f, rec)
        except Exception as e:
            dlog("Stream aborted:", type(e).__name__)
            self.close_connection = True
        finally:
            ACT.end(self.aid)

    def upstream_error(self, e):
        if isinstance(e, urllib.error.HTTPError):
            if e.code in BUSY_CODES and time.time() > S.down_until:  # free connections for playback
                S.mark_down(e, message=f"{BUSY_MSG} during playback (HTTP {e.code}), pausing size lookups for 60s")
            return self.send_simple(e.code)
        log("Upstream error:", type(e).__name__, e)
        return self.send_simple(502)

    def fetch_part(self, f, name, first, stop):
        """Load a cache part for this reader (one upstream request), sends an error on failure."""
        try:
            data = load_part(f, name, first, stop, self.upstream_turn)
        except NoSlot:
            self.send_simple(503)
            return None
        except Exception as e:
            self.upstream_error(e)
            return None
        if data is None:
            self.send_simple(502)
        return data

    def client_gone(self, wait):
        """True when the client closed the connection within `wait` seconds. A scanner closes
        right after reading the header, so its read-ahead never reaches the source."""
        try:
            ready, _, _ = select.select([self.connection], [], [], wait)
            return bool(ready) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def grow_head(self, f, name, data, stop):
        """The reader wants more of the start than is cached: fetch the next piece (doubling,
        up to `stop`) in one request and keep the longer start. None on failure."""
        want = min(stop, max(len(data) * 2, len(data) + 1))
        with self.upstream_turn(f) as rec:
            if rec is None:
                return None
            try:
                with upstream_request(f["url"], "GET", {"Range": f"bytes={len(data)}-{want - 1}"}) as r:
                    if r.status != 206:
                        return None
                    check_size(f, r)
                    more = r.read(want - len(data) + 1)
            except Exception as e:
                dlog("Header cache: growing the start failed:", type(e).__name__)
                return None
        if len(more) != want - len(data):
            return None
        data += more
        HC.put(name, data)
        return data

    def stream_cached(self, f, size, start, end, partial, reg, path):
        part, first, stop = reg
        name = HC.name(f, size, part)
        data = HC.get(name)
        hit = data is not None
        ACT.update(self.aid, kind="scan", cached=hit)
        if part == "h":
            # start small (what scanners usually need) and grow only when the reader wants more
            if data is None:
                data = self.fetch_part(f, name, 0, min(HC.head, stop))
                if data is None:
                    return
                if LOADED.waited:
                    ACT.update(self.aid, cached=True)
                else:
                    ACT.update(self.aid, src=len(data))
            pre = len(data)
            while start >= len(data) and len(data) < stop:
                data = self.grow_head(f, name, data, stop)
                if data is None:
                    return self.send_simple(502)
            first = 0
        else:
            for _ in range(3):
                if data is not None and size - len(data) <= start:
                    break
                data = self.fetch_part(f, name, first, stop)  # missing, or end part too short: (re)load
                if data is None:
                    return
                if LOADED.waited:
                    ACT.update(self.aid, cached=True)
                else:
                    ACT.update(self.aid, src=len(data))
            else:
                return self.send_simple(503)
            first = stop - len(data)
        self.send_response(206 if partial else 200)
        self.send_header("Content-Length", str(end - start + 1))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.file_headers(f)
        self.end_headers()
        pos, grown = start, part == "h" and len(data) > pre
        if grown:
            ACT.update(self.aid, src=len(data) - pre)
        while True:
            last = min(end, first + len(data) - 1)
            try:
                self.wfile.write(data[pos - first:last - first + 1])
                ACT.update(self.aid, add=last - pos + 1)
                pos = last + 1
                done = pos > end or self.client_gone(0.5)
            except OSError:
                self.close_connection = done = True
            if done or part != "h" or len(data) >= stop:
                break
            more = self.grow_head(f, name, data, stop)
            if more is None:
                break
            ACT.update(self.aid, src=len(more) - len(data))
            data = more
        if part == "h":
            # a scanner stops after the header, a player keeps reading: prefetch only for scanners
            if done:
                HC.saw_head(pos)
        if done:
            return
        # the reader wants more than the cached part (playback): continue from the source
        ACT.update(self.aid, kind="play", cached=False)
        with self.upstream_turn(f) as rec:
            if rec is None:
                self.close_connection = True
                return
            rec["chunked"] = time.time()  # when the stream from the source began
            self.stream_chunked(f, size, rec, pos, end)

    def parse_range(self, size):
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        if not rng:
            return start, end, False
        m = re.match(r"\s*bytes=(\d*)-(\d*)\s*$", rng)
        if not m or (m.group(1) == "" and m.group(2) == ""):
            return start, end, False
        if m.group(1) == "":
            start = max(0, size - int(m.group(2)))
        else:
            start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
        return start, end, True

    def stream_chunked(self, f, size, rec, cont_start=None, cont_end=None):
        """Split the client range into small upstream range requests that are always read to
        the end, so the upstream never sees an aborted transfer. With cont_start the response
        headers are already out (continuation after cached bytes)."""
        if cont_start is not None:
            start, end, partial = cont_start, cont_end, True
        else:
            start, end, partial = self.parse_range(size)
            if start >= size or start > end:
                return self.send_simple(416, extra={"Content-Range": f"bytes */{size}"})

        # pieces grow from 512 KB up to CHUNK_MB: a scanner that only reads the file header
        # (Plex/Jellyfin media analysis) then costs well under a megabyte instead of a full piece
        piece = [min(C.chunk_size, FIRST_PIECE)]

        def fetch(pos, last=None):
            if last is None:  # else the rest of a piece that stalled
                last = min(pos + piece[0] - 1, end)
                piece[0] = min(piece[0] * 2, C.chunk_size)
            r = upstream_request(f["url"], "GET", {"Range": f"bytes={pos}-{last}"})
            if r.status != 206:
                r.close()
                raise IOError(f"upstream ignored range request (status {r.status})")
            if pos == start:
                check_size(f, r)  # once per read is enough
            stall_timeout(r)
            return r, last

        try:
            r, last = fetch(start)
        except Exception as e:
            if cont_start is not None:
                dlog("Continuation failed:", type(e).__name__)
                self.close_connection = True
                return
            return self.upstream_error(e)

        if cont_start is None:
            self.send_response(206 if partial else 200)
            self.send_header("Content-Length", str(end - start + 1))
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.file_headers(f)
            self.end_headers()

        pos, client_ok, resumes = start, True, 0
        while True:
            with r:
                try:
                    while True:
                        chunk = r.read(262144)
                        if not chunk:
                            break
                        pos += len(chunk)
                        ACT.update(self.aid, add=len(chunk), src=len(chunk))
                        if client_ok:
                            try:
                                self.wfile.write(chunk)
                            except OSError:
                                client_ok = False  # keep draining this piece
                except (OSError, http.client.HTTPException) as e:  # stalled or dropped mid-piece
                    dlog("Piece interrupted:", type(e).__name__)
            if pos <= last and client_ok and not rec["cancel"] and resumes < STALL_RETRIES:
                # the source stopped sending: reopen the rest of the piece on the same slot,
                # the old connection is closed first so the connection count never grows
                resumes += 1
                log(f"Source stopped sending, reconnecting ({resumes}/{STALL_RETRIES}): {Activity.title(f['path'])}")
                time.sleep(resumes)
                try:
                    r, last = fetch(pos, last)
                except Exception as e:
                    dlog("Reconnect failed:", type(e).__name__)
                    self.close_connection = True
                    return
                continue
            if pos != last + 1 or not client_ok or rec["cancel"]:
                self.close_connection = True
                return
            if pos > end:
                return
            try:
                r, last = fetch(pos)
            except Exception as e:
                dlog("Next piece failed:", type(e).__name__)
                self.close_connection = True
                return

    def stream_passthrough(self, f, rec):
        hdr = {"Range": self.headers["Range"]} if "Range" in self.headers else {}
        try:
            r = upstream_request(f["url"], "GET", hdr)
        except urllib.error.HTTPError as e:
            return self.send_simple(e.code)
        except Exception as e:
            log("Upstream error:", type(e).__name__)
            return self.send_simple(502)
        rec["resp"] = r
        stall_timeout(r)
        with r:
            m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
            if m and f["key"] not in S.sizes and int(m.group(1)) >= MIN_VALID_SIZE:
                S.record_size(f["key"], int(m.group(1)))
            self.send_response(r.status)
            for k in ("Content-Length", "Content-Range"):
                if r.headers.get(k):
                    self.send_header(k, r.headers[k])
            self.file_headers(f)
            if not r.headers.get("Content-Length"):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            while not rec["cancel"]:
                chunk = r.read(262144)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except OSError:
                    self.close_connection = True
                    break
            if rec["cancel"]:
                self.close_connection = True


# --------------------------------------------------------------------------- #
# Web UI API
# --------------------------------------------------------------------------- #
def _load_asset(name, fallback):
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), "rb") as f:
            return f.read()
    except OSError:
        return fallback


UI_HTML = _load_asset("ui.html", b"<h1>UI missing</h1>")
LOGO_SVG = _load_asset("logo.svg", b"")
_LOGIN = _load_asset("login.html", b"<h1>login page missing</h1>")
LOGIN_HTML = {m: _LOGIN.replace(b'<body data-mode="setup">', f'<body data-mode="{m}">'.encode()) for m in ("setup", "login")}


def _mark_changed(catalog=False):
    with S.lock:
        S.dirty_tree = S.structure_changed = True
        if catalog:
            S.last_catalog = 0.0


_info_cache = {}  # (kind, id) -> (when, info) from get_vod_info / get_series_info


def _secs(v):
    """Seconds from 2841, "2841" or "00:47:21"; 0 when unknown."""
    v = str(v or "").strip()
    if v.isdigit():
        return int(v)
    hms = v.split(":")
    if 2 <= len(hms) <= 3 and all(x.isdigit() for x in hms):
        n = 0
        for x in hms:
            n = n * 60 + int(x)
        return n
    return 0


def episode_info(raw):
    """id -> {title, secs, date, plot} from get_series_info's "episodes" (a dict of seasons or one list)."""
    groups = raw.values() if isinstance(raw, dict) else [raw] if isinstance(raw, list) else []
    out = {}
    for lst in groups:
        for ep in lst if isinstance(lst, list) else []:
            if not isinstance(ep, dict) or not id_ok(ep.get("id")):
                continue
            i = ep.get("info") if isinstance(ep.get("info"), dict) else {}
            date = str(i.get("releasedate") or i.get("air_date") or i.get("releaseDate") or "").strip()[:10]
            out[str(ep["id"])] = {"title": str(ep.get("title") or i.get("name") or "").strip(),
                                  "secs": _secs(i.get("duration_secs")) or _secs(i.get("duration")),
                                  "date": date if re.match(r"\d{4}-\d{2}-\d{2}$", date) else "",
                                  "plot": str(i.get("plot") or "").strip()[:400]}
    return out


_SXE = re.compile(r"\bS\d{1,3}\s*E\d{1,4}\b", re.I)


def episode_name(raw, show):
    """The episode's own name: "Show - S01E02 - The Visit" -> "The Visit"; "" when the source has none."""
    t = (raw or "").strip()
    m = _SXE.search(t)
    if m:
        t = t[m.end():]
    elif show and t.lower().startswith(show.lower()):
        t = t[len(show):]
    t = t.strip(" -–—:|.,_")
    return "" if not t or t.lower() == (show or "").lower() else t


def source_info(kind, sid):
    """Plot, genre, runtime, director and cast from the source, asked once per title and kept a day."""
    k = (kind, str(sid))
    hit = _info_cache.get(k)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    action, param = ("get_vod_info", "vod_id") if kind == "movie" else ("get_series_info", "series_id")
    q = {"username": C.user, "password": C.password, "action": action, param: sid}
    with upstream_request(f"{C.xtream_url}/player_api.php?{urllib.parse.urlencode(q)}", timeout=15) as r:
        d = json.loads(r.read().decode("utf-8", "replace") or "{}")
    i = (d.get("info") if isinstance(d, dict) else None) or {}
    if not isinstance(i, dict):
        i = {}

    def first(*names):
        for n in names:
            v = i.get(n)
            if isinstance(v, list):
                v = ", ".join(str(x) for x in v if x)
            if v not in (None, "", "0", 0):
                return str(v).strip()
        return ""

    runtime = ""
    secs = first("duration_secs")
    if secs.isdigit() and int(secs) > 0:
        runtime = f"{int(secs) // 3600} h {int(secs) % 3600 // 60} min" if int(secs) >= 3600 else f"{int(secs) // 60} min"
    elif first("duration"):
        hms = first("duration").split(":")
        if len(hms) == 3 and all(x.isdigit() for x in hms):
            h, m = int(hms[0]), int(hms[1])
            runtime = f"{h} h {m} min" if h else f"{m} min"
    elif first("episode_run_time").isdigit():
        runtime = f"{first('episode_run_time')} min per episode"
    info = {"plot": first("plot", "description"), "genre": first("genre"), "runtime": runtime,
            "director": first("director"), "cast": first("cast", "actors"), "country": first("country"),
            "released": first("releasedate", "releaseDate", "release_date")}
    if kind == "series":
        info["episodes"] = episode_info(d.get("episodes") if isinstance(d, dict) else None)
    _info_cache[k] = (time.time(), info)
    while len(_info_cache) > 500:
        _info_cache.pop(next(iter(_info_cache)))
    return info


def title_details(kind, key):
    with S.lock:
        S._prepare_selection()
        items = [it for it in (S.movies if kind == "movie" else S.series) if S.title_key(kind, it) == key]
        if not items:
            raise KeyError(key)
        names = S.categories.get(kind, {})
        it0 = sorted(items, key=lambda x: (not x.get("img"), id_sort(x)))[0]
        title, year = title_year(it0["name"], it0.get("year"), S.strip_re)
        if kind == "movie":
            keys = {f"m{it['id']}" for it in items}
            eps = {}
        else:
            eps = {f"e{e['id']}": e for it in items for e in (S.series_info.get(str(it["id"])) or {}).get("eps", [])}
            keys = set(eps)
            missing = gaps(list(eps.values()))
        cached = {n.split("-", 1)[0] for n in list(HC.index)}  # file keys with parts in the header cache
        files = []
        for path, f in S.files.items():
            if f["key"] in keys:
                size = S.sizes.get(f["key"])
                x = {"path": path, "size": size, "visible": path in S.visible,
                     "state": "ready" if size else "unreachable" if f["key"] in S.failures else "waiting",
                     "cached": bool(size) and HC.key(f) in cached}
                if x["state"] == "unreachable":
                    x["why"] = reason_text(S.fail_reason.get(f["key"]))
                    x["checks"] = S.failures[f["key"]][1]
                if f["key"] in eps:
                    x.update(id=eps[f["key"]]["id"], s=eps[f["key"]]["s"], e=eps[f["key"]]["e"])
                files.append(x)
        d = {"key": key, "kind": kind, "title": title, "year": year, "rating": next((it.get("rating") for it in items
             if it.get("rating")), None), "poster": f"api/poster/{kind}/{urllib.parse.quote(str(it0['id']))}"
             if it0.get("img") else "", "categories": sorted({names.get(str(it.get("cat")), "") for it in items} - {""}),
             "added": max(it.get("added") or 0 for it in items), "visible": any(S.selected(kind, it) for it in items),
             "picked": "include" if key in S._inc_titles else "exclude" if key in S._exc_titles else "",
             "plot": it0.get("plot") or "", "mode": C.mode}
        if kind == "series":
            d["missing"] = {str(k): v for k, v in missing.items()}
    files.sort(key=lambda x: x["path"])
    if kind == "movie":
        d["files"] = files
    else:
        d["episodes"] = {"total": len(files), "ready": sum(1 for x in files if x["state"] == "ready"),
                         "seasons": len({x["path"].split("/")[2] for x in files if x["path"].count("/") >= 3})}
    d["failed"] = sum(1 for x in files if x["state"] == "unreachable")
    d["collections"] = COL.of_title(kind, key)
    try:
        d["info"] = dict(source_info(kind, it0["id"]))
    except Exception as e:
        dlog("Title info not read:", type(e).__name__)
        d["info"] = {}
    if not d["info"].get("plot") and d["plot"]:
        d["info"]["plot"] = d["plot"]
    if kind == "series":
        names = d["info"].pop("episodes", None) or {}
        d["eps"] = []
        for x in sorted(files, key=lambda x: (x.get("s", 0), x.get("e", 0), x["path"])):
            m = names.get(x.pop("id", None)) or {}
            d["eps"].append(dict(x, title=episode_name(m.get("title"), title), secs=m.get("secs") or 0,
                                 date=m.get("date") or "", plot=m.get("plot") or ""))
    return d


def unreachable_list():
    """Titles in the library the source failed to deliver, with the reason and how often the
    lookup failed (spread over days: 6 h, 12 h, 18 h ... apart). For scripts, not shown in the UI."""
    with S.lock:
        bad = {k: v for k, v in S.failures.items() if k not in S.sizes}
        inlib = {f["key"] for f in S.files.values()}
        names, out = S.categories, []
        for kind, items in (("movie", S.movies), ("series", S.series)):
            for it in items:
                if kind == "movie":
                    eps = [(f"m{it['id']}", None)]
                else:
                    eps = [(f"e{e['id']}", e) for e in (S.series_info.get(str(it["id"])) or {}).get("eps", [])]
                for k, e in eps:
                    if k not in bad or k not in inlib:
                        continue
                    title, year = title_year(it["name"], it.get("year"), S.strip_re)
                    row = {"kind": kind, "title": title, "year": year, "key": S.title_key(kind, it),
                           "category": names.get(kind, {}).get(str(it.get("cat")), ""), "id": k[1:],
                           "reason": reason_text(S.fail_reason.get(k)) or "unreachable",
                           "checks": bad[k][1], "last_check": int(bad[k][0])}
                    if e:
                        row.update(season=e["s"], episode=e["e"])
                    out.append(row)
    return sorted(out, key=lambda r: (r["kind"], r["title"].lower(), r.get("season", 0), r.get("episode", 0)))


def gaps(eps):
    """season -> episode numbers missing between 1 and the highest one the source has (no specials)."""
    seen = {}
    for e in eps:
        if e.get("s"):
            seen.setdefault(e["s"], set()).add(e["e"])
    # numbers far above the episode count (e.g. dates as 20240101) are no gaps
    return {s: [n for n in range(1, max(nums) + 1) if n not in nums]
            for s, nums in sorted(seen.items()) if len(nums) < max(nums) <= len(nums) + 2000}


def cat_name(names, cid):
    """A category's name; the source sent none for it, or none at all for the title."""
    return names.get(cid) or ("No category" if cid in ("", "None") else f"Category {cid}")


def api_get(name, q):
    if name == "status":
        return status()
    if name == "activity":
        out = ACT.info()
        out["cache"] = HC.info()
        out["warmup"] = WARM.info()
        return out
    if name == "settings":
        d = C.editable()
        try:
            account_info()
        except Exception as e:
            dlog("Account info not read:", type(e).__name__)
        d["_readonly"] = {"account": {k: v for k, v in S.account.items() if k != "t"},
                          "strm_url": strm_base(), "auth_token_set": bool(C.auth_token), "ui_password_set": UIP.is_set(),
                          "data_dir": C.data_dir, "version": VERSION, "mount": M.info(),
                          "header_cache": HC.info(), "watchlist": WL.info(), "collections": COL.info()}
        return d
    if name == "categories":
        out = {}
        with S.lock:
            for kind, items in (("movie", S.movies), ("series", S.series)):
                counts = {}
                for it in items:
                    counts[str(it.get("cat"))] = counts.get(str(it.get("cat")), 0) + 1
                names = S.categories.get(kind, {})
                ids = set(names) | set(counts)
                if C.mode == "selected":
                    on = {str(x) for x in C.included_categories.get(kind, [])}
                    rows = [{"id": i, "name": cat_name(names, i), "count": counts.get(i, 0), "on": i in on} for i in ids]
                else:
                    off = {str(x) for x in C.disabled_categories.get(kind, [])}
                    rows = [{"id": i, "name": cat_name(names, i), "count": counts.get(i, 0), "on": i not in off} for i in ids]
                coll = {str(x) for x in C.collection_categories.get(kind, [])}
                for r in rows:
                    r["coll"] = r["id"] in coll
                out[kind] = sorted((r for r in rows if r["count"]), key=lambda r: r["name"].lower())
        out["mode"] = C.mode
        out["plex"] = bool(C.plex_url and C.plex_token)
        return out
    if name == "title":  # the detail window of a poster
        return title_details("series" if q.get("kind") == "series" else "movie", q.get("key", ""))
    if name == "collections_page":
        servers = COL.servers()
        return {"list": COL.overview(), "status": COL.status, "status_jf": COL.status_jf, "plex": "plex" in servers,
                "jellyfin": "jellyfin" in servers,
                "jf_name": jellyfin_name(ask=False) if "jellyfin" in servers else ""}
    if name == "collection":
        return COL.titles(q.get("id", ""))
    if name == "custom_collections":  # our own collections, for the poster browser
        return {cid: {"title": c.get("title"), "kind": c.get("kind"), "keys": c.get("keys") or []}
                for cid, c in C.collection_custom.items()}
    if name == "logs":
        after = int(q.get("after", 0) or 0)
        with _log_lock:
            lines = [{"n": n, "t": t} for n, t in LOG_BUFFER if n > after]
        return {"lines": lines}
    if name == "unreachable":
        return {"items": unreachable_list()}
    if name == "titles":
        kind = "series" if q.get("kind") == "series" else "movie"
        needle = q.get("q", "").strip().lower()
        cat = q.get("cat", "")
        only = q.get("filter", "")  # "", "visible", "hidden", "picked", "failed", "gaps", "new", "gone"
        offset, limit = int(q.get("offset", 0)), min(200, int(q.get("limit", 60)))
        if only == "gone":
            with S.lock:
                rows = [{"key": k, "title": g["title"], "year": g["year"], "label": base_name(g["title"], g["year"]),
                         "category": g.get("cat", ""), "rating": g.get("rating"), "gone": g["at"], "added": g["at"],
                         "poster": f"api/poster/gone/{urllib.parse.quote(k)}" if g.get("img") else ""}
                        for k, g in S.gone.items() if g["kind"] == kind and g["at"] > time.time() - WEEK
                        and (not cat or g.get("cid") == cat)
                        and (not needle or needle in base_name(g["title"], g["year"]).lower())]
            rows.sort(key=lambda g: (-g["gone"], g["label"].lower()) if q.get("sort") != "title" else g["label"].lower())
            return {"total": len(rows), "items": rows[offset:offset + limit], "mode": C.mode}
        week_ago = time.time() - WEEK
        with S.lock:
            S._prepare_selection()
            items = S.movies if kind == "movie" else S.series
            names = S.categories.get(kind, {})
            groups = {}
            for it in items:
                if cat and str(it.get("cat")) != cat:
                    continue
                key = S.title_key(kind, it)
                title, year = title_year(it["name"], it.get("year"), S.strip_re)
                disp = base_name(title, year)
                if needle and needle not in disp.lower() and needle not in str(it.get("name") or "").lower():
                    continue
                g = groups.setdefault(key, {"key": key, "title": title, "year": year, "label": disp,
                                            "category": names.get(str(it.get("cat")), ""),
                                            "visible": False, "files": 0, "sized": 0, "poster": "",
                                            "added": 0, "rating": None, "failed": 0,
                                            "missing": 0})
                if it.get("img") and not g["poster"]:
                    g["poster"] = f"api/poster/{kind}/{urllib.parse.quote(it['id'])}"
                g["added"] = max(g["added"], it.get("added") or 0)
                g["rating"] = g["rating"] or it.get("rating")
                g["visible"] = g["visible"] or S.selected(kind, it)
                if kind == "movie":
                    g["files"] += 1
                    k = f"m{it['id']}"
                    g["sized"] += 1 if k in S.sizes else 0
                    g["failed"] += 1 if k in S.failures and k not in S.sizes else 0
                else:
                    eps = (S.series_info.get(str(it["id"])) or {}).get("eps", [])
                    g["added"] = max([g["added"]] + [e.get("added") or 0 for e in eps])
                    g["files"] += len(eps)
                    g["missing"] += sum(len(v) for v in gaps(eps).values())
                    for e in eps:
                        k = f"e{e['id']}"
                        if k in S.sizes:
                            g["sized"] += 1
                        elif k in S.failures:
                            g["failed"] += 1
            inc, exc = S._inc_titles, S._exc_titles
            rows = []
            for g in groups.values():
                g["picked"] = "include" if g["key"] in inc else "exclude" if g["key"] in exc else ""
                if only == "visible" and not g["visible"] or only == "hidden" and g["visible"] \
                        or only == "picked" and not g["picked"] or only == "failed" and not g["failed"] \
                        or only == "gaps" and not g["missing"] or only == "new" and g["added"] <= week_ago:
                    continue
                rows.append(g)
        if q.get("sort") == "added":
            rows.sort(key=lambda g: -g["added"])
        elif q.get("sort") == "rating":
            rows.sort(key=lambda g: -(g["rating"] or 0))
        else:
            rows.sort(key=lambda g: g["label"].lower())
        return {"total": len(rows), "items": rows[offset:offset + limit], "mode": C.mode}
    raise KeyError(name)


# a saved secret only goes to the address it was entered for: whoever changes the address
# enters the secret again, so the UI cannot be used to send it somewhere else
SECRET_FOR_URL = {"xtream_url": ("password", "the source password"),
                  "plex_url": ("plex_token", "the Plex token"),
                  "jellyfin_url": ("jellyfin_api_key", "the Jellyfin/Emby API key")}


def check_secrets(body):
    for url_key, (secret, label) in SECRET_FOR_URL.items():
        if url_key not in body:
            continue
        new = str(body[url_key]).strip().rstrip("/")
        attr = C.EDITABLE[url_key][0]
        if new == getattr(C, attr) or not getattr(C, C.EDITABLE[secret][0]):
            continue
        if str(body.get(secret, "********")) == "********":
            raise Refused(f"New address: enter {label} again.")


def api_post(name, body):
    if name == "plex_signin":
        return plex_pin_start()
    if name == "plex_signin_check":
        return plex_pin_check(body.get("id"))
    if name == "plex_signin_use":
        return plex_pin_use(body.get("id"), body.get("server"), body.get("uri"), body.get("path"))
    if name == "settings":
        check_secrets(body)
        changed = C.apply(body)
        save_settings()
        S.slots.limit = C.connection_limit
        with S.slots.cv:
            S.slots.cv.notify_all()
        ensure_workers()
        warn = []
        if changed & {"movies_dir", "series_dir", "name_strip_regex", "add_tmdb_tag", "merge_versions"}:
            warn.append("File paths changed: your media server will see moved files and needs a rescan.")
        if changed & {"plex_url", "plex_token", "plex_library_path", "plex_section_movies", "plex_section_series"}:
            S.plex_sections = {}
        source = changed & {"xtream_url", "user", "password"}
        if source:  # another source or login: its catalog may well be smaller, no confirmation
            with S.lock:
                S.trust_next, S.hold, S.account = True, None, {}
        _mark_changed(catalog=bool(source or changed & {"enable_movies", "enable_series"}))
        if "strm_enabled" in changed or "strm_dir" in changed:
            _strm_state["written"] = None
        if changed & {"watchlist_plex", "trakt_client_id", "trakt_list", "plex_token"}:
            WL.wake.set()
        if any(k.startswith("collection_") for k in changed) or changed & {"plex_url", "plex_token"}:
            COL.wake.set()
        if "header_cache_gb" in changed:
            threading.Thread(target=HC.trim, daemon=True).start()
        return {"changed": sorted(changed), "warnings": warn}
    if name == "categories":
        kind = "series" if body.get("kind") == "series" else "movie"
        ids = {str(x) for x in body["ids"]} if isinstance(body.get("ids"), list) else {str(body.get("id"))}
        if "collection" in body:  # make a Plex collection of these categories, or stop
            lst = {str(x) for x in C.collection_categories.get(kind, [])}
            lst = lst | ids if body["collection"] else lst - ids
            C.collection_categories = dict(C.collection_categories, **{kind: sorted(lst)})
            save_settings()
            COL.wake.set()
            return {"ok": True}
        on = bool(body.get("on"))
        if C.mode == "selected":
            lst = {str(x) for x in C.included_categories.get(kind, [])}
            lst = lst | ids if on else lst - ids
            C.included_categories = dict(C.included_categories, **{kind: sorted(lst)})
        else:
            lst = {str(x) for x in C.disabled_categories.get(kind, [])}
            lst = lst - ids if on else lst | ids
            C.disabled_categories = dict(C.disabled_categories, **{kind: sorted(lst)})
        save_settings()
        _mark_changed()
        return {"ok": True}
    if name == "collections":
        return {"ok": True, "id": COL.change(str(body.get("id")), body)}
    if name == "titles":
        key, action = str(body.get("key")), body.get("action")
        if action == "retry":
            return {"ok": True, "retrying": retry_title(key)}
        inc, exc = set(C.included_titles), set(C.excluded_titles)
        inc.discard(key)
        exc.discard(key)
        if action == "include":
            inc.add(key)
        elif action == "exclude":
            exc.add(key)
        C.included_titles, C.excluded_titles = sorted(inc), sorted(exc)
        save_settings()
        _mark_changed()
        return {"ok": True}
    if name == "action":
        a = body.get("action")
        if a == "refresh_catalog":
            _mark_changed(catalog=True)
        elif a == "accept_catalog":  # the smaller catalog the source sends is right
            with S.lock:
                hold = S.hold
            if not hold:
                return {"ok": False, "error": "Nothing waiting"}
            apply_catalog(hold["movies"], hold["series"], hold["cats"])
        elif a == "ack_categories":
            with S.lock:
                S.cat_changes = {}
                S.dirty_state = True
        elif a == "watchlist":
            WL.wake.set()
        elif a == "collections":
            COL.wake.set()
        elif a == "retry_failed":
            with S.lock:
                S.failures = {}
            _mark_changed()
        elif a in ("plex_scan", "scan"):
            if not C.scan_enabled:
                return {"ok": False, "error": "No media server connected (set up Plex or Jellyfin/Emby in Settings)"}
            with S.lock:
                for p in S.visible:
                    S.plex_new.setdefault("/".join(p.split("/")[:2]), 0)
                S.plex_force = True
        else:
            raise KeyError(a)
        return {"ok": True}
    raise KeyError(name)


def retry_title(key):
    """Forget the failures of one title and look it up next."""
    kind = "series" if key.startswith("s:") else "movie"
    with S.lock:
        keys = set()
        for it in (S.series if kind == "series" else S.movies):
            if S.title_key(kind, it) != key:
                continue
            if kind == "movie":
                keys.add(f"m{it['id']}")
            else:
                keys |= {f"e{e['id']}" for e in (S.series_info.get(str(it["id"])) or {}).get("eps", [])}
        keys = {k for k in keys if k in S.failures}
        for k in keys:
            S.failures.pop(k, None)
        for f in S.files.values():
            if f["key"] in keys and f["key"] not in S.in_flight:
                S.pending.appendleft(f)
        S.dirty_state = True
    return len(keys)


def abort_stream(rec):
    """Unblock a replaced stream: passthrough drops its upstream socket, chunked streams drop
    the client socket so a blocked write fails and the current piece is drained to the end."""
    if rec.get("chunked"):
        try:
            rec["sock"].shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        return
    r = rec.get("resp")
    if r is None:
        return
    try:
        r.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass


_week = [0.0, None]


def week_counts():
    """Titles new at the source in the last 7 days, and titles it dropped (cached for a minute)."""
    if _week[1] is not None and time.time() - _week[0] < 60:
        return _week[1]
    now, out = time.time(), {}
    newest = {sid: max((e.get("added") or 0 for e in v.get("eps") or []), default=0) for sid, v in S.series_info.items()}
    for kind, items in (("movie", S.movies), ("series", S.series)):
        new = {S.title_key(kind, it) for it in items
               if max(it.get("added") or 0, newest.get(str(it["id"]), 0) if kind == "series" else 0) > now - WEEK}
        out[kind] = {"new": len(new), "gone": sum(1 for g in S.gone.values() if g["kind"] == kind and g["at"] > now - WEEK)}
    _week[:] = [now, out]
    return out


_counts = [0.0, None]


def file_counts():
    """One pass over all files, at most every 10 seconds, without the state lock: the tree and the
    listed paths are only ever replaced as a whole, and a size or failure that changes meanwhile
    shows in the next pass."""
    if _counts[1] is not None and time.time() - _counts[0] < 10:
        return _counts[1]
    files, visible, sizes, failures = S.files, S.visible, S.sizes, S.failures
    known = failed = total_bytes = 0
    next_retry = None
    for path, f in files.items():
        k = f["key"]
        size = sizes.get(k)
        if size is not None:
            known += 1
            if path in visible:
                total_bytes += size
        else:
            fail = failures.get(k)
            if fail:
                failed += 1
                due = fail[0] + min(6 * 3600 * fail[1], 7 * 86400)
                next_retry = due if next_retry is None else min(next_retry, due)
    out = {"total": len(files), "visible": len(visible), "known": known, "failed": failed,
           "bytes": total_bytes, "next_retry": next_retry}
    _counts[:] = [time.time(), out]
    return out


def status():
    n = file_counts()
    known, failed, next_retry = n["known"], n["failed"], n["next_retry"]
    with S.lock:
        latest = S.latest_version if C.update_check else ""
        week = week_counts()
        return {
            "app": APP_NAME, "version": VERSION,
            "movies": len(S.movies), "series": len(S.series),
            "series_info_loaded": len(S.series_info),
            "files_total": n["total"], "files_with_size": known,
            "files_failed": failed, "files_visible": n["visible"],
            "files_waiting": max(0, n["total"] - known - failed),
            "bytes_visible": n["bytes"],
            "week": week,
            "next_retry_in": max(0, int(next_retry - time.time())) if next_retry else None,
            "active_streams": S.slots.streams, "active_probes": S.slots.probes,
            "connection_limit": C.connection_limit, "probe_workers": C.probe_workers,
            "probes_per_minute": round(S.probed_total / max(1.0, (time.time() - S.started) / 60), 1),
            "plex_pending_folders": len(S.plex_new) if C.scan_enabled else None,
            "scan_targets": [n for n, on in (("Plex", C.plex_enabled), (jellyfin_name(ask=False), C.jellyfin_enabled)) if on],
            "latest_version": latest or None,
            "update_available": bool(latest) and version_tuple(latest) > version_tuple(VERSION),
            "last_catalog_refresh": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(S.last_catalog))
            if S.last_catalog else None,
            "last_error": "" if S.last_error.startswith(("Upstream unreachable", "10 size lookups", BUSY_MSG))
            and time.time() > S.down_until + 5 else S.last_error,
            "mode": C.mode, "ui_password_set": UIP.is_set(), "probed_total": S.probed_total,
            "strm_enabled": C.strm_enabled,
            "strm_waiting": C.strm_enabled and _strm_state.get("waiting", False),
            "catalog_hold": {k: {"before": o, "now": n} for k, (o, n) in S.hold["lost"].items()} if S.hold else None,
            "category_changes": {k: {w: sorted(v[w].values(), key=str.lower) for w in ("new", "gone")}
                                 for k, v in S.cat_changes.items()} or None,
            "account": {k: v for k, v in S.account.items() if k != "t"} or None,
            "mount": M.info(),
            "header_cache": HC.info(),
        }


def main():
    load_settings()
    if not C.user or not C.password:
        log("WARNING: no Xtream credentials set (env or web UI)")
    UIP.load()
    if UIP.needed:
        log("No web UI password yet: open the web UI to set one (or set UI_PASSWORD)")
    S.slots.limit = C.connection_limit
    S.load()
    S.last_catalog = 0.0  # always reload on start (e.g. after changed category filters)
    S.rebuild(initial=True)

    def stop(*_):
        log("Shutting down, saving state ...")
        try:
            M.stop()
        except Exception as e:
            log("Mount: unmount failed:", e)
        try:
            S.save()
        finally:
            os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    threading.Thread(target=HC.load, daemon=True).start()
    threading.Thread(target=WARM.loop, daemon=True).start()
    threading.Thread(target=WL.loop, daemon=True).start()
    threading.Thread(target=COL.loop, daemon=True).start()
    threading.Thread(target=maintenance_loop, daemon=True).start()
    threading.Thread(target=series_loop, daemon=True).start()
    threading.Thread(target=update_loop, daemon=True).start()
    ensure_workers()
    srv = Server((C.bind, C.port), Handler)
    srv.daemon_threads = True
    if M.available():
        threading.Thread(target=M.loop, daemon=True).start()
    elif C.builtin_mount and os.path.isdir(C.mount_dir):
        log(f"Mount: {C.mount_dir} is mapped but /dev/fuse is missing, "
            "add --device /dev/fuse --cap-add SYS_ADMIN for the built-in mount")
    log(f"{APP_NAME} {VERSION} listening on {C.bind}:{C.port} -> {C.xtream_url} "
        f"(connections: {C.connection_limit}, probe workers: {C.probe_workers}"
        f"{', Plex integration on' if C.plex_enabled else ''}"
        f"{', Jellyfin/Emby integration on' if C.jellyfin_enabled else ''})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
