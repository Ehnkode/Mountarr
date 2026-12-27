"""Requests to Seerr (Overseerr / Jellyseerr) for titles the source doesn't deliver."""
import json
import threading
import time
import urllib.error
import urllib.request

from config import C, log, USER_AGENT
from names import base_name, title_year
import state

DAY = 86400
# media status in Seerr: requested, downloading, partly or fully there. Overseerr and Seerr number
# the ones above differently (deleted, blocklisted), so those are left for Seerr to decide
KNOWN = (2, 3, 4, 5)
OVER = ("done", "ignored")  # Seerr or the source has it now, or it isn't wanted: not listed any more


def out_since(date, days, now):
    """True when a TMDB date ("1964-12-25", may be empty) is at least `days` before `now`."""
    return bool(date) and str(date)[:10] <= time.strftime("%Y-%m-%d", time.gmtime(now - days * DAY))


class Stop(Exception):
    """Seerr as a whole doesn't work right now: end this round, with the reason for the UI."""


class Seerr:
    """Looks once an hour for titles on the watchlist, and for titles the source dropped, that have
    been missing for C.seerr_days, and asks Seerr for them. state.S.seerr remembers since when a
    title is missing and what was requested. Its entries are replaced, never changed in place:
    another thread may be saving them."""
    EVERY = 3600

    def __init__(self):
        self.status, self.last = "", 0.0
        self.wake = threading.Event()
        self.again = False  # look titles up now that were already looked up today

    def check(self):
        self.again = True
        self.wake.set()

    @staticmethod
    def enabled():
        return bool(C.seerr_enabled and C.seerr_url and C.seerr_api_key)

    # ----- Seerr's API -----
    @staticmethod
    def call(method, path, body=None):
        """(HTTP status, answer). Raises Stop when Seerr can't be reached or refuses the key."""
        req = urllib.request.Request(f"{C.seerr_url}/api/v1{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"X-Api-Key": C.seerr_api_key, "User-Agent": USER_AGENT,
                                              "Accept": "application/json", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                code, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            if e.code == 401 or e.code == 403 and method == "GET":
                raise Stop("API key not accepted") from e
            code, raw = e.code, e.read()
        except (OSError, ValueError) as e:  # ValueError: not a URL
            raise Stop(f"not reachable ({type(e).__name__})") from e
        try:
            d = json.loads(raw) if raw.strip() else {}
        except ValueError as e:
            if code >= 400:
                return code, {}
            raise Stop("no Seerr at this address") from e
        return code, d if isinstance(d, dict) else {}

    # ----- what is missing -----
    @staticmethod
    def catalog(kind):
        """What the source has: TMDB id -> items and title key -> items."""
        by_tmdb, by_key = {}, {}
        for it in list(state.S.movies if kind == "movie" else state.S.series):
            t = str(it.get("tmdb") or "").strip()
            if t and t != "0":
                by_tmdb.setdefault(t, []).append(it)
            by_key.setdefault(state.S.title_key(kind, it), []).append(it)
        return by_tmdb, by_key

    @staticmethod
    def picks():
        """Title keys picked by hand: in the library rules or for an own collection."""
        return set(C.included_titles).union(*(c.get("keys") or [] for c in C.collection_custom.values()))

    def wanted(self, now):
        """id ("movie:603") -> entry of every title to look after, without what the source has."""
        old, out = state.S.seerr, {}
        for (kind, tmdb), (title, year) in list(state.WL.items.items()):
            out[f"{kind}:{tmdb}"] = {"kind": kind, "tmdb": tmdb, "title": title, "year": year, "why": "watchlist"}
        if state.WL.enabled() and (not state.WL.last or state.WL.failed):  # list not read: keep what we know
            out.update({k: e for k, e in old.items() if e["why"] == "watchlist" and k not in out})
        picks = self.picks()
        for key, g in list(state.S.gone.items()):
            if g.get("lib") and g.get("tmdb"):
                out.setdefault(f"{g['kind']}:{g['tmdb']}", {
                    "kind": g["kind"], "tmdb": g["tmdb"], "title": g["title"], "year": g["year"], "why": "dropped",
                    "key": key, "since": g["at"], "seasons": g.get("seasons") or []})
        for k, e in old.items():  # state.S.gone forgets after a week, this doesn't
            if e["why"] == "dropped" and now - e.get("end", e.get("at", now)) < 30 * DAY:
                out.setdefault(k, e)
        return {k: {**e, **{x: v for x, v in old.get(k, {}).items() if x not in e or x == "since"}}
                for k, e in out.items() if e["why"] == "watchlist" or C.seerr_dropped_all or e["key"] in picks}

    def track(self, now, again=False):
        """Bring state.S.seerr up to date: returns the ids to ask Seerr about now, longest missing
        first, and for shows the source has their highest season, number of episodes and the time
        that is known from."""
        with state.S.lock:
            cats = {"movie": self.catalog("movie") if C.enable_movies else None,
                    "series": self.catalog("series") if C.enable_series else None}
            entries, have, due = {}, {}, []
            for k, e in self.wanted(now).items():
                if not cats[e["kind"]]:
                    continue
                by_tmdb, by_key = cats[e["kind"]]
                title, year = title_year(e["title"], e["year"], None)
                items = by_tmdb.get(e["tmdb"]) or by_key.get(e.get("key") or
                                                             f"{e['kind'][0]}:{base_name(title, year).lower()}")
                if items:
                    if e["kind"] == "movie" or e["why"] == "dropped":
                        continue  # there again
                    e.pop("since", None)
                    infos = [(it, state.S.series_info.get(str(it["id"]))) for it in items]
                    eps = {(x["s"], x["e"]) for _, i in infos for x in (i or {}).get("eps", []) if x["s"]}
                    if not eps or not all(i for _, i in infos):
                        continue  # episodes not loaded yet
                    top = max(s for s, _ in eps)
                    if e.get("state") == "requested" and max(e.get("asked") or [0]) <= top:
                        e["state"] = "done"  # the source has the requested seasons now
                    have[k] = (top, len(eps),
                               min(now if it.get("mod") else i["t"] for it, i in infos))
                else:
                    e.setdefault("since", now)
                entries[k] = e
                if e.get("next", 0) > now and not again or not items and e["since"] + C.seerr_days * DAY > now \
                        or e.get("state") == "ignored" or e["kind"] == "movie" and e.get("at"):
                    continue
                due.append(k)
            if entries != state.S.seerr:
                state.S.seerr, state.S.dirty_state = entries, True
        return sorted(due, key=lambda k: entries[k].get("since", now)), have

    # ----- asking -----
    @staticmethod
    def seasons(e, d, have, now):
        """Season numbers to request: aired long enough ago and not at the source. Of a show the
        source has only seasons after its newest one, and none when it numbers the show
        differently (more episodes than TMDB has up to there, common with anime)."""
        top, count, seen = have or (0, 0, now)
        done = {s.get("seasonNumber") for s in (d.get("mediaInfo") or {}).get("seasons") or [] if s.get("status") in KNOWN}
        done.update(e.get("asked") or [])
        out, before = [], 0
        for s in sorted(d.get("seasons") or [], key=lambda s: s.get("seasonNumber") or 0):
            n = s.get("seasonNumber") or 0
            if n < 1:
                continue
            if n > top and n not in done and count <= before and s.get("episodeCount") \
                    and out_since(s.get("airDate"), C.seerr_days, seen) \
                    and (e["why"] != "dropped" or not e.get("seasons") or n in e["seasons"]):
                out.append(n)
            before += s.get("episodeCount") or 0
        return out

    def ask(self, e, have, now):
        """Look one title up in Seerr and request it. Returns what to remember about it."""
        movie = e["kind"] == "movie"
        code, d = self.call("GET", f"/{'movie' if movie else 'tv'}/{e['tmdb']}")
        if code != 200:
            return {"state": "failed", "note": "not found on TMDB" if code == 404 else f"HTTP {code}"}
        body = {"mediaType": "movie" if movie else "tv", "mediaId": int(e["tmdb"])}
        if movie:
            if (d.get("mediaInfo") or {}).get("status") in KNOWN:
                return {"state": "known"}
            if not out_since(d.get("releaseDate"), C.seerr_days, now):
                return {"state": "unreleased"}
        else:
            body["seasons"] = self.seasons(e, d, have, now)
            if not body["seasons"]:
                aired = any(s.get("seasonNumber") and out_since(s.get("airDate"), 0, now) for s in d.get("seasons") or [])
                return {"state": e.get("state", "known") if e.get("asked") else "known" if aired else "unreleased"}
        code, d = self.call("POST", "/request", body)
        if code in (202, 409):  # nothing left to request, or requested by someone else meanwhile
            return {"state": "known"}
        if code != 201:
            return {"state": "failed", "note": str(d.get("message") or f"HTTP {code}")[:120]}
        log(f"Seerr: requested {base_name(e['title'], e['year'])}"
            + ("" if movie else f", season {', '.join(map(str, body['seasons']))}")
            + (" (gone from the source)" if e["why"] == "dropped" else ""))
        return {"state": "requested", "at": now, "asked": sorted({*(e.get("asked") or []), *body.get("seasons", [])})}

    def follow(self, e, now):
        """What became of a request: {} while it is open. One deleted or declined in Seerr is not
        made again as long as the title stays on the watchlist."""
        code, d = self.call("GET", f"/{'movie' if e['kind'] == 'movie' else 'tv'}/{e['tmdb']}")
        info = d.get("mediaInfo") or {}
        if code != 200:
            return {}
        if info.get("status") == 5:
            return {"state": "done"}
        if not any(r.get("status") != 3 for r in info.get("requests") or []):  # 3 = declined
            log(f"Seerr: the request for {base_name(e['title'], e['year'])} was deleted or declined there, not requested again")
            return {"state": "ignored", "end": now}
        return {}

    def remove(self, k):
        """Take a title off the list: it isn't requested (again). Seerr keeps what it has."""
        with state.S.lock:
            state.S.seerr[k] = {**state.S.seerr[k], "state": "ignored", "end": time.time()}
            state.S.dirty_state = True

    def restore(self):
        """Every title taken off the list, or deleted in Seerr, counts as missing again."""
        with state.S.lock:
            state.S.seerr = {k: {x: v for x, v in e.items() if x not in ("state", "at", "end", "next", "asked", "note")}
                             if e.get("state") == "ignored" else e for k, e in state.S.seerr.items()}
            state.S.dirty_state = True
        self.check()

    def _put(self, k, new):
        """Add `new` to an entry, unless it was taken off the list meanwhile."""
        with state.S.lock:
            e = state.S.seerr.get(k)
            if e and new and e.get("state") != "ignored":
                state.S.seerr[k] = {**{x: v for x, v in e.items() if x != "note"}, **new}
                state.S.dirty_state = True

    def tick(self, now=None, again=False):
        now = now or time.time()
        if state.S.hold or not (state.S.movies or state.S.series):
            self.status = "waiting for the catalog"
            return
        if self.call("GET", "/auth/me")[0] != 200:  # a wrong address or key shows right away, not in ten days
            raise Stop("no Seerr at this address")
        due, have = self.track(now, again)
        for k, e in list(state.S.seerr.items()):
            if e.get("state") == "requested":
                self._put(k, self.follow(e, now))
        left = C.seerr_per_day - sum(1 for e in state.S.seerr.values() if e.get("at", 0) > now - DAY)
        for k in due:
            if left <= 0:
                break
            e = state.S.seerr[k]
            if e.get("state") == "ignored":
                continue
            new = self.ask(e, have.get(k), now)
            left -= "at" in new
            self._put(k, {**new, "next": now + DAY})
        self.status = "connected"

    def loop(self):
        self.wake.wait(90)  # let the catalog and the watchlist load first
        while True:
            self.wake.clear()
            if self.enabled():
                before, again, self.again = self.status, self.again, False
                try:
                    self.tick(again=again)
                except Stop as e:
                    self.status = str(e)
                except Exception as e:
                    self.status = f"failed ({type(e).__name__})"
                self.last = time.time()
                if self.status != before:
                    log("Seerr:", self.status)
            else:
                self.status = ""
            self.wake.wait(self.EVERY)

    def info(self, limit=10):
        """For the settings page, `limit` titles of the list: requested titles first, newest on top, then the missing ones."""
        rows = []
        for k, e in list(state.S.seerr.items()):
            if e.get("state") in OVER or not e.get("at") and "since" not in e:
                continue  # the latter: a show the source has
            rows.append({"id": k, "title": base_name(e["title"], e["year"]), "seasons": e.get("asked") or [], "note": e.get("note", ""),
                         "state": "requested" if e.get("at") else e.get("state") or "missing", "at": e.get("at"),
                         "due": e["since"] + C.seerr_days * DAY if "since" in e else None})
        rows.sort(key=lambda r: (not r["at"], -(r["at"] or 0), r["due"] or 0, r["title"].lower()))
        return {"on": self.enabled(), "status": self.status, "last": self.last, "total": len(rows),
                "ignored": sum(1 for e in list(state.S.seerr.values()) if e.get("state") == "ignored"),
                "requested": sum(1 for r in rows if r["at"]), "items": rows[:limit]}


SEERR = Seerr()
