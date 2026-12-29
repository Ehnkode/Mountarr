"""Who is playing or scanning what."""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

from config import APP_NAME, C, dlog, USER_AGENT
import state
import hcache
import warmup
import mediaserver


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
                            names[hcache.media_stem(part.get("file"))] = "Plex"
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
                name = mediaserver.jellyfin_name()
                for ses in sessions:
                    item = (ses or {}).get("NowPlayingItem") or {}
                    names[hcache.media_stem(item.get("Path"))] = name  # a .strm file or a URL with .strm export
                    for src in item.get("MediaSources") or []:
                        names[hcache.media_stem((src or {}).get("Path"))] = name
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
        return names.get(hcache.media_stem(path)) or False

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
        return None if names is None else names.get(hcache.media_stem(path)) or False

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
            key = kind[0] + ":" + re.sub(r"\s*\{(?:tmdb|edition)-[^}]*\}", "", folder).strip().lower()
            with state.S.lock:
                items = state.S.movies if kind == "movie" else state.S.series
                size = state.S.sizes.get((state.S.files.get(path) or {}).get("key"))
            near = [it for it in items if tag and str(it.get("tmdb") or "") == tag.group(1)]
            hit = [it for it in near or items if state.S.title_key(kind, it) == key]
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
            warmup.WARM.saw_play(a["path"])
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
        return re.sub(r"\s*\{(?:tmdb|edition)-[^}]*\}", "", stem)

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
