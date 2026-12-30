"""Configuration from environment variables and settings.json, JSON files, log."""
import contextlib
import errno
import json
import os
import re
import threading
import time
from collections import deque


APP_NAME = "Mountarr"


VERSION = "1.11.0"


REPO = "Ehnkode/Mountarr"


# --------------------------------------------------------------------------- #
# Configuration (environment variables)
# --------------------------------------------------------------------------- #
CAM_WORDS = "CAM, TS, TC, Telesync, Telecine"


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
        # titles whose name at the source matches: left out, or kept as an edition of their own
        self.exclude_title_regex = _env("EXCLUDE_TITLE_REGEX", "")
        self.exclude_title_mark = _env_bool("EXCLUDE_TITLE_MARK", False)
        self.add_tmdb_tag = _env_bool("ADD_TMDB_TAG", True)
        self.merge_versions = _env_bool("MERGE_VERSIONS", False)  # same TMDB id -> one folder, several versions
        # watchlist mode: titles on these lists are included in mode "selected"
        self.watchlist_plex = _env_bool("WATCHLIST_PLEX", False)  # uses PLEX_TOKEN
        self.trakt_client_id = _env("TRAKT_CLIENT_ID", "")
        self.trakt_list = _env("TRAKT_LIST", "")  # user, user/watchlist, user/<list> or a trakt.tv link
        # requests to Seerr (Overseerr / Jellyseerr) for titles the source doesn't deliver
        self.seerr_enabled = _env_bool("SEERR_ENABLED", False)
        self.seerr_url = _env("SEERR_URL", "").rstrip("/")
        self.seerr_api_key = _env("SEERR_API_KEY", "")
        self.seerr_days = max(0, int(_env("SEERR_DAYS", "10")))  # missing this long before it is requested, 0 = at once
        self.seerr_per_day = max(1, int(_env("SEERR_PER_DAY", "5")))  # most requests in 24 hours
        self.seerr_retry_days = max(0, int(_env("SEERR_RETRY_DAYS", "7")))  # nothing found: search again, 0 = never
        self.seerr_cam_words = _env("SEERR_CAM_WORDS", CAM_WORDS)  # names and marks with one of these are cam copies
        self.seerr_cam = _env_bool("SEERR_CAM", False)  # movies the source only has as what the name pattern matches
        self.seerr_dropped_all = _env_bool("SEERR_DROPPED_ALL", False)  # else only picked and watchlist titles
        # single episodes from Sonarr; wait and daily limit are the ones above
        self.sonarr_url = _env("SONARR_URL", "").rstrip("/")
        self.sonarr_api_key = _env("SONARR_API_KEY", "")
        self.sonarr_auto = _env_bool("SONARR_AUTO", False)  # else only with the button in the series window
        self.sonarr_profile = _env("SONARR_PROFILE", "")  # quality profile id for new shows, empty = Sonarr's first
        self.sonarr_folder = _env("SONARR_FOLDER", "")  # root folder for new shows, empty = Sonarr's first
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
        self.marked_categories = {}   # movie category id -> name of the edition its movies become, e.g. CAM
        self.excluded_titles = []         # title keys hidden in both modes
        self.included_titles = []         # title keys shown in mode "selected"

        self.debug = _env_bool("DEBUG", False)

    # settings editable in the web UI: key -> (attribute, type, scale)
    EDITABLE = {
        "xtream_url": ("xtream_url", str, None), "user": ("user", str, None),
        "password": ("password", str, None),
        "movies_dir": ("movies_dir", str, None), "series_dir": ("series_dir", str, None),
        "enable_movies": ("enable_movies", bool, None), "enable_series": ("enable_series", bool, None),
        "name_strip_regex": ("name_strip_regex", str, None), "add_tmdb_tag": ("add_tmdb_tag", bool, None),
        "exclude_title_regex": ("exclude_title_regex", str, None),
        "exclude_title_mark": ("exclude_title_mark", bool, None),
        "merge_versions": ("merge_versions", bool, None), "debug": ("debug", bool, None),
        "watchlist_plex": ("watchlist_plex", bool, None), "trakt_client_id": ("trakt_client_id", str, None),
        "trakt_list": ("trakt_list", str, None),
        "seerr_enabled": ("seerr_enabled", bool, None), "seerr_url": ("seerr_url", str, None),
        "seerr_api_key": ("seerr_api_key", str, None), "seerr_days": ("seerr_days", int, None),
        "seerr_per_day": ("seerr_per_day", int, None), "seerr_dropped_all": ("seerr_dropped_all", bool, None),
        "seerr_cam": ("seerr_cam", bool, None), "seerr_cam_words": ("seerr_cam_words", str, None),
        "sonarr_url": ("sonarr_url", str, None), "sonarr_api_key": ("sonarr_api_key", str, None),
        "sonarr_auto": ("sonarr_auto", bool, None), "seerr_retry_days": ("seerr_retry_days", int, None), "sonarr_profile": ("sonarr_profile", str, None),
        "sonarr_folder": ("sonarr_folder", str, None),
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
        "marked_categories": ("marked_categories", dict, None),
        "excluded_titles": ("excluded_titles", list, None),
        "included_titles": ("included_titles", list, None),
    }
    SECRET = {"password", "plex_token", "jellyfin_api_key", "trakt_client_id", "seerr_api_key", "sonarr_api_key"}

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
                            "jellyfin_url", "jellyfin_library_path", "seerr_url", "sonarr_url"):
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
        self.seerr_days, self.seerr_per_day = max(0, self.seerr_days), max(1, self.seerr_per_day)
        self.seerr_retry_days = max(0, self.seerr_retry_days)
        self.seerr_cam_words = self.seerr_cam_words or CAM_WORDS  # emptied: back to the default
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


class Refused(Exception):
    """A request the API turns down, with the reason shown to the user (HTTP 400)."""


USER_AGENT = f"{APP_NAME.lower()}/{VERSION}"


MOUNT_HANG = float(os.environ.get("MOUNT_HANG_SECONDS", "60"))  # mount check unanswered this long = hung


FILE_READERS = 2  # parallel upstream connections per file


CACHE_HEAD = 8 * 1024 * 1024  # most of the start that is kept (media analysis plus rclone read-ahead)


CACHE_HEAD_FIRST = 1024 * 1024  # fetched at first; grows when scanners read further


CACHE_TAIL = 2 * 1024 * 1024  # MP4 index / MKV cues at the end of the file (at least this much)


CACHE_TAIL_MAX = 16 * 1024 * 1024


CACHE_MIN_FREE = 10 * 1000 ** 3  # never fill the disk: keep at least this much free (and 5 %)


MIN_VALID_SIZE = 1024 * 1024  # anything below 1 MB is treated as an error page / placeholder


LOG_BUFFER = deque(maxlen=1000)  # (seq, line) for the log page in the web UI


_log_seq = [0]


_log_lock = threading.Lock()


_CRED_PATH = re.compile(r"/(movie|series|live)/[^/\s]+/[^/\s]+/")


def redact(line):
    line = _CRED_PATH.sub(r"/\1/***/***/", line)
    for secret in (C.password, C.plex_token, C.jellyfin_api_key, C.auth_token, C.ui_password, C.trakt_client_id,
                   C.seerr_api_key, C.sonarr_api_key):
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


WEEK = 7 * 86400


KEEP_UNUSED = 30 * 86400  # sizes the catalog no longer uses are kept this long


def retry_after(fails):
    """Seconds until a failed size lookup is tried again: 6 h more per failure, at most a day,
    so a title the source repaired comes back within about a day."""
    return min(6 * 3600 * fails, 86400)
