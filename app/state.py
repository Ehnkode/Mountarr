"""Catalog in memory, file tree, sizes and watchlist."""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

from config import APP_NAME, C, dlog, KEEP_UNUSED, log, retry_after, USER_AGENT
from names import base_name, edition_tag, id_sort, name_match, title_year, tmdb_tag, version_label, without_match
import upstream
import mount
import store
import strm

# what cam copies are called, in names and as the mark of a category
CAM_WORD = re.compile(r"(?<![a-z])(?:(?:HD|HQ)?[ ._-]?(?:CAM|TS|TC)(?:[ ._-]?RIP)?|TELE(?:SYNC|CINE))(?![a-z])", re.I)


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
# State
# --------------------------------------------------------------------------- #
class Watchlist:
    """Titles from the Plex watchlist and a Trakt list. In mode "selected" they are included
    like picked titles, matched by TMDB id or by title and year."""
    EVERY = 30 * 60
    PLEX = os.environ.get("WATCHLIST_PLEX_API", "https://discover.provider.plex.tv")  # changed in tests only
    TRAKT = os.environ.get("TRAKT_API", "https://api.trakt.tv")

    def __init__(self):
        self.tmdb = {"movie": set(), "series": set()}
        self.keys = set()  # title keys as State.title_key builds them
        self.items = {}    # (kind, tmdb id) -> (title, year)
        self.failed = False  # the last refresh could not read every list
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
                          f"&X-Plex-Container-Start={start}&X-Plex-Container-Size=20", hdr)  # plex.tv refuses 50
            mc = d.get("MediaContainer") or {}
            items = mc.get("Metadata") or mc.get("Video") or []
            for it in items:
                kind = "series" if it.get("type") == "show" else "movie"
                guids = [g.get("id", "") for g in it.get("Guid") or []]
                rk = str(it.get("ratingKey") or "")
                if not guids and rk:
                    if rk not in self._guids:  # the list has no ids: one lookup per title, kept
                        try:
                            md = self._get(f"{self.PLEX}/library/metadata/{rk}", hdr)
                            box = md.get("MediaContainer") or {}
                            meta = (box.get("Metadata") or box.get("Video") or [{}])[0]
                            ids = [g.get("id", "") for g in meta.get("Guid") or []]
                            self._guids[rk] = next((g[7:] for g in ids if g.startswith("tmdb://")), "")
                        except Exception as e:  # asked again next time
                            dlog("Watchlist: ids of a title not read:", getattr(e, "code", None) or type(e).__name__)
                    guids = [f"tmdb://{self._guids[rk]}"] if self._guids.get(rk) else []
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
        keys, items = set(), {}
        for kind, t, title, year in out:
            if t and t.isdigit() and t != "0":
                tmdb[kind].add(t)
                items[(kind, t)] = (title or "", year)
            if title:
                tt, yy = title_year(title, year, None)
                keys.add(f"{kind[0]}:{base_name(tt, yy).lower()}")
        if failed and not out:
            changed = False  # keep what we had: a network error must not empty the library
        else:
            changed = tmdb != self.tmdb or keys != self.keys
            self.tmdb, self.keys, self.items = tmdb, keys, items
        self.failed = failed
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
                self.tmdb, self.keys, self.items, self.count = {"movie": set(), "series": set()}, set(), {}, {}
                _mark_changed()
            self.wake.wait(self.EVERY)
            self.wake.clear()


WL = Watchlist()


class State:
    def __init__(self):
        self.lock = threading.RLock()
        self.strip_re = None
        self.exclude_re = None
        self._marks = {}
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
        self.seerr = {}         # "movie:603" -> title missing at the source, see seerr.py
        self.account = {}       # source account: status, expiry, connections
        self.unused = {}        # size / failure key the catalog no longer uses -> since when

    # ----- persistence -----
    def load(self):
        try:
            d = store.ST.load()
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
            self.seerr = d.get("seerr") or {}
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
                 "gone": dict(self.gone), "seerr": dict(self.seerr),
                 "fail_reason": {k: v for k, v in self.fail_reason.items() if k in self.failures},
                 "unused": dict(self.unused)}
            self.dirty_state = False
        store.ST.save(d)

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

    def matched(self, kind, item):
        """A cam copy or the like: the name pattern matches it or its category is marked."""
        return kind == "movie" and str(item.get("cat")) in self._marks or bool(name_match(self.exclude_re, item.get("name")))

    def is_cam(self, item):
        """A movie counts as a cam copy: the name pattern finds a word for it, or its category is marked with one.
        Everything else ("3D", "UltraHD") is a full copy."""
        hits = [m.group(0) for m in self.exclude_re.finditer(str(item.get("name") or ""))] if self.exclude_re else []
        return any(CAM_WORD.search(s) for s in (self._marks.get(str(item.get("cat")), ""), *hits))

    def left_out(self, item):
        """The name pattern keeps this entry out of the library, in both modes."""
        return not C.exclude_title_mark and bool(name_match(self.exclude_re, item.get("name")))

    def entry_name(self, kind, item):
        """(title, year, edition tag) for the folder of one entry; the tag only when the pattern or its category marks it."""
        name = item["name"]
        hit = name_match(self.exclude_re, name) if C.exclude_title_mark else ""
        if hit:
            name = without_match(self.exclude_re, name) or name
        elif self.matched(kind, item):
            hit = self._marks[str(item.get("cat"))]
        return (*title_year(name, item.get("year"), self.strip_re), edition_tag(hit) if hit else "")

    def name_rule(self, pattern, limit=200):
        """What a name pattern matches in the library as the other rules leave it: for the web UI."""
        rx, n, rows = re.compile(pattern, re.I), 0, []
        with self.lock:
            self._prepare_selection()
            for kind, on, items in (("movie", C.enable_movies, self.movies), ("series", C.enable_series, self.series)):
                for it in items if on else ():
                    hit = name_match(rx, it.get("name"))
                    if not hit or not self.by_rules(kind, it):
                        continue
                    n += 1
                    if len(rows) < limit:
                        title, year = title_year(without_match(rx, it["name"]) or it["name"], it.get("year"), self.strip_re)
                        rows.append({"name": it["name"], "marked": base_name(title, year) + edition_tag(hit)})
        return {"count": n, "items": rows}

    def selected(self, kind, item):
        """Is this entry in the library: the rules from the web UI and the name pattern."""
        return self.by_rules(kind, item) and not self.left_out(item)

    def by_rules(self, kind, item):
        """Library selection from the web UI (mode 'all' or 'selected'). Titles excluded by hand stay out in both."""
        key = self.title_key(kind, item)
        if key in self._exc_titles:
            return False
        cat = str(item.get("cat"))
        if C.mode == "selected":
            return (key in self._inc_titles or cat in self._inc_cats.get(kind, set())
                    or WL.has(kind, item, key))
        return cat not in self._dis_cats.get(kind, set())

    def _prepare_selection(self):
        self._inc_titles = set(C.included_titles)
        self._exc_titles = set(C.excluded_titles)
        self._inc_cats = {k: {str(x) for x in v} for k, v in C.included_categories.items()}
        self._dis_cats = {k: {str(x) for x in v} for k, v in C.disabled_categories.items()}
        self._marks = {str(k): str(v) for k, v in C.marked_categories.items()}

    @staticmethod
    def _pattern(text, what):
        try:
            return re.compile(text, re.I) if text else None
        except re.error as e:  # from the environment, the web UI refuses it
            log(f"{what} ignored, not a valid regex: {e}")
            return None

    def rebuild(self, initial=False):
        files, used = {}, set()
        self._prepare_selection()
        self.strip_re = self._pattern(C.name_strip_regex, "NAME_STRIP_REGEX")
        self.exclude_re = self._pattern(C.exclude_title_regex, "EXCLUDE_TITLE_REGEX")

        def add(dirparts, fname, key, url, mtime, prio, item):
            d = "/".join(dirparts)
            stem, ext = fname.rsplit(".", 1)
            path = f"{d}/{fname}"
            if path in used:  # duplicate title -> second version in the same folder
                path = f"{d}/{stem} - {key}.{ext}"
            used.add(path)
            files[path] = {"key": key, "url": url, "mtime": mtime, "prio": prio, "path": path, "item": item}

        cp = upstream.creds_path()
        with self.lock:
            movies, series, sinfo = list(self.movies), list(self.series), dict(self.series_info)
        matched = set()  # file keys of the entries the name pattern matches or whose category is marked
        if self.exclude_re or self._marks:
            matched = {f"m{m['id']}" for m in movies if self.matched("movie", m)}
            for s in series:
                if self.matched("series", s):
                    matched.update(f"e{e['id']}" for e in (sinfo.get(str(s["id"])) or {}).get("eps", []))

        if C.enable_movies:
            # sorted by id: with duplicate titles the oldest id keeps the plain name -> stable paths
            groups = {}  # tmdb id -> (folder parts, base name) of its first entry
            for m in sorted(movies, key=id_sort):
                if not self.selected("movie", m):
                    continue
                title, year, mark = self.entry_name("movie", m)
                b = base_name(title, year) + mark
                t = str(m.get("tmdb") or "").strip()
                t = t if t.isdigit() and t != "0" and not mark else ""  # a marked one stays on its own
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
                title, year, mark = self.entry_name("series", s)
                b = base_name(title, year)
                prio = self.title_key("series", s) in self._inc_titles or WL.has("series", s)
                for ep in info.get("eps", []):
                    sn, en = ep["s"], ep["e"]
                    add([C.series_dir, b + tmdb_tag(s) + mark, f"Season {sn:02d}"],
                        f"{b} - s{sn:02d}e{en:02d}.{ep['ext']}", f"e{ep['id']}",
                        f"{C.xtream_url}/series/{cp}/{ep['id']}.{ep['ext']}", ep.get("added"), prio, s)

        now = time.time()
        with self.lock:
            # sizes are also kept per path -> survive upstream id changes. A copy that gets the plain
            # name because the pattern took the other one out of its folder has a size of its own
            foreign = {self.sizes[k] for k in matched if k in self.sizes}
            for path, f in files.items():
                k, alias = f["key"], "p:" + path
                if k in self.sizes:
                    if self.sizes.get(alias) != self.sizes[k]:
                        self.sizes[alias] = self.sizes[k]
                        self.dirty_state = True
                elif alias in self.sizes and (k in matched or self.sizes[alias] not in foreign):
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
                if fail and now - fail[0] < retry_after(fail[1]):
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
                for p in self.visible:  # and what was taken out or renamed as a cam copy, or is none anymore
                    f = self.files.get(p)
                    if f and (f["key"] in matched or " {edition-" in p) and (p not in visible or files[p]["key"] != f["key"]):
                        parts = p.split("/")
                        folder = "/".join(parts[:2])
                        self.plex_new.setdefault(folder if folder in tree else parts[0], now)
            self.files, self.tree, self.visible, self.pending = files, tree, visible, pending
            self.order = order
            self.order_idx = {p: i for i, p in enumerate(order)}
            self.dirty_tree = self.structure_changed = False
        _counts[1] = None  # the status counts the new tree right away
        if stale:
            mount.M.refresh(stale)
        if C.strm_enabled:
            strm.strm_schedule(files)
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
                if (info is None or now - info.get("t", 0) > C.series_info_ttl_h * 3600
                        or s.get("mod") and s.get("mod") != info.get("mod")) and not self.left_out(s):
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
                if self.last_error.startswith(("Upstream unreachable", "10 size lookups", upstream.BUSY_MSG)):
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


def _mark_changed(catalog=False):
    with S.lock:
        S.dirty_tree = S.structure_changed = True
        if catalog:
            S.last_catalog = 0.0


_week = [0.0, None]


_counts = [0.0, None]
