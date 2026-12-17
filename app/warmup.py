"""Cache warm-up."""
import contextlib
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from config import _env, C, CACHE_HEAD, CACHE_TAIL, dlog, log
import upstream
import state
import hcache
import activity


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
        self.warmed, self.limit = set(), hcache.HC.limit
        try:
            with open(self.path()) as fh:
                head = fh.readline().strip()
                if head.startswith("limit=") and int(head[6:]) >= hcache.HC.limit:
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
        if not hcache.EPISODE_RE.search(path.rsplit("/", 1)[-1]):
            return
        with self.lock:
            played = self.played if self.played is not None else hcache.load_json(self.path("played.json"), {})
            now = time.time()
            played[path] = now
            self.played = dict(sorted(((p, t) for p, t in played.items() if now - t < 28 * 86400),
                                      key=lambda x: x[1])[-300:])
            hcache.save_json(self.path("played.json"), self.played)

    @staticmethod
    def stamp(tier, f):
        """Last-use time for a warmed part nobody has read yet: before WARM_BASE, lower for a
        lower rank and an older title, so a full cache pushes those out first."""
        age = max(0.0, time.time() - ((f or {}).get("mtime") or 0))
        return hcache.WARM_BASE - tier * 1e8 - min(age, 9e9) / 100

    def ranked(self, files):
        """files [(file, size)] in warm-up order, each with its stamp."""
        now = time.time()
        with self.lock:
            if self.played is None:
                self.played = hcache.load_json(self.path("played.json"), {})
            played = list(self.played)
        with state.S.lock:
            order, idx = state.S.order, state.S.order_idx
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
            m = hcache.EPISODE_RE.search(f["path"].rsplit("/", 1)[-1])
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
        with state.S.lock:
            if state.S.streams or state.S.pending or state.S.in_flight:
                return False
        return activity.ACT.quiet() >= Warmup.QUIET and time.time() >= state.S.down_until

    @staticmethod
    def missing(f, size):
        """(part, first, stop) still missing for a file. A start of any size counts: readers
        grow it as far as they need. The end is looked up in the cached start."""
        with hcache.HC.lock:
            have_h = hcache.HC.name(f, size, "h") in hcache.HC.index
            have_t = hcache.HC.name(f, size, "t") in hcache.HC.index
        if not have_h:
            return [("h", 0, min(hcache.HC.head, size))]
        if have_t or size <= CACHE_HEAD:
            return []
        at = hcache.index_start(hcache.HC.peek(hcache.HC.name(f, size, "h")) or b"", size)
        if at is None:  # unknown layout: the usual end part
            _, first, stop = hcache.HC.region(size, max(size - CACHE_TAIL, CACHE_HEAD))
        elif at >= size:
            return []  # nothing needed at the end
        else:
            first, stop = max(CACHE_HEAD, at - at % 65536), size
        return [("t", first, stop)]

    @staticmethod
    def cached(f, size):
        """Start and end of a file are in the cache (without looking into the start)."""
        with hcache.HC.lock:
            return hcache.HC.name(f, size, "h") in hcache.HC.index and (
                size <= CACHE_HEAD or hcache.HC.name(f, size, "t") in hcache.HC.index)

    def room_for(self, n, used):
        """May `n` more bytes go into the cache, as a part with last use `used`? Within the
        share yes; beyond it only by pushing out warmed parts nobody read that rank lower."""
        budget = hcache.HC.room() * self.SHARE
        ok = hcache.HC.total + n <= budget or hcache.HC.make_room(n, used, budget)
        if not ok and not self.full:
            log(f"Cache warm-up: the header cache is full, stopping at {self.done:,} of {self.total:,} files "
                f"(all would need about {self.total * (hcache.HC.head + CACHE_TAIL) / 1e9:.0f} GB)")
        self.full = not ok
        return ok

    @contextlib.contextmanager
    def turn(self, f):
        # never take the last free connection
        with state.S.slots.cv:
            spare = state.S.slots.limit - state.S.slots.streams - state.S.slots.probes > 1
        got = spare and state.S.slots.try_acquire_probe()
        try:
            yield got
        finally:
            if got:
                state.S.slots.release_probe()

    def load(self, f, size, part, first, stop, used):
        """Load one part once the source is idle. False: stop this round (off, cache full)."""
        while True:
            if not (C.prefetch and hcache.HC.limit and hcache.HC.loaded):
                return False
            if not self.idle():
                self.state = "waiting"
                time.sleep(5)
                continue
            if not self.room_for(stop - first, used):
                self.state = "full"
                return False
            self.state = "running"
            aid = activity.ACT.start("prefetch", f)
            try:
                if hcache.load_part(f, hcache.HC.name(f, size, part), first, stop, self.turn, used=used):
                    activity.ACT.update(aid, add=stop - first)
                self.errors = 0
            except hcache.NoSlot:
                time.sleep(5)
                continue
            except Exception as e:
                dlog("Cache warm-up failed:", type(e).__name__)
                if isinstance(e, urllib.error.HTTPError) and e.code in upstream.BUSY_CODES:
                    state.S.mark_down(e, message=f"{upstream.BUSY_MSG} (HTTP {e.code}), pausing for 60s")
                else:
                    self.errors = getattr(self, "errors", 0) + 1
                    if self.errors >= 10:
                        log("Cache warm-up: 10 failures in a row, pausing for 10 minutes")
                        self.errors = 0
                        time.sleep(600)
            finally:
                activity.ACT.end(aid)
            time.sleep(max(0.5, C.probe_delay))  # go easy on the source
            return True

    def loop(self):
        while True:
            if not (C.prefetch and hcache.HC.limit and hcache.HC.loaded):
                self.state = "off"
                time.sleep(10)
                continue
            if not self.idle():  # also: size lookups still running
                self.state = "waiting"
                time.sleep(5)
                continue
            if self.warmed is None or hcache.HC.limit > self.limit:
                self.remember()
            with state.S.lock:
                order = state.S.order
                files = [(f, state.S.sizes.get(f["key"])) for p, f in state.S.files.items() if p in state.S.visible]
            files = self.ranked([(f, n) for f, n in files if n])
            self.total, self.done, stopped = len(files), 0, False
            for f, size, used in files:
                key = hcache.HC.key(f)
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
                if state.S.order is not order:  # catalog changed: new titles first
                    break

    def info(self):
        return {"state": self.state, "done": self.done, "total": self.total}


WARM = Warmup()
