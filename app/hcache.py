"""Header cache: start and end of every file on disk."""
import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from config import (
    C, CACHE_HEAD, CACHE_HEAD_FIRST, CACHE_MIN_FREE, CACHE_TAIL, CACHE_TAIL_MAX, dlog, log,
    MIN_VALID_SIZE, write_json)
import upstream
import state
import mount
import activity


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
        out["full_size"] = len(state.S.visible) * (self.head + CACHE_TAIL)  # what the warm-up loads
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
    total, old = int(m.group(1)), state.S.sizes.get(f["key"])
    if old and total != old and total >= MIN_VALID_SIZE:
        log(f"Size changed at the source: {activity.ACT.title(f['path']) if f.get('path') else f['key']} "
            f"{old:,} -> {total:,} bytes, listing the new size")
        state.S.record_size(f["key"], total)
        HC.forget(HC.key(f), total)
        if C.scan_enabled and f.get("path"):
            with state.S.lock:  # the media server reads the new file's details at its next partial scan
                state.S.plex_new.setdefault("/".join(f["path"].split("/")[:2]), time.time())
        if f.get("path"):
            mount.M.refresh([f["path"].rpartition("/")[0]])  # rclone would list the old size for --dir-cache-time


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
            with upstream.upstream_request(f["url"], "GET", {"Range": f"bytes={first}-{stop - 1}"}) as r:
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
