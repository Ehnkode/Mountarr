"""Requests for what the source doesn't deliver: titles and seasons to Seerr (Overseerr / Jellyseerr),
single episodes to Sonarr."""
import threading
import time
import urllib.parse

from config import C, log
from names import base_name, title_year, without_match
from sonarr import arr_call, NOTHING, plain, Sonarr, Stop
import api
import mediaserver
import state

DAY = 86400
# media status in Seerr: requested, downloading, partly or fully there. Overseerr and Seerr number
# the ones above differently (deleted, blocklisted), so those are left for Seerr to decide
KNOWN = (2, 3, 4, 5)
OVER = ("done", "ignored")  # Seerr or the source has it now, or it isn't wanted: not listed any more


def out_since(date, days, now):
    """True when a TMDB date ("1964-12-25", may be empty) is at least `days` before `now`."""
    return bool(date) and str(date)[:10] <= time.strftime("%Y-%m-%d", time.gmtime(now - days * DAY))


def home_release(d, now):
    """True when a movie is out digitally, on disc or on TV for C.seerr_days: before that there is hardly
    more than a cam copy. TMDB often has no such date for older movies, half a year in cinemas counts then."""
    dates = [str(x.get("release_date") or "") for c in (d.get("releases") or {}).get("results") or []
             for x in c.get("release_dates") or [] if x.get("type") in (4, 5, 6)]
    first = min(filter(None, dates), default="")
    return out_since(first, C.seerr_days, now) if first else out_since(d.get("releaseDate"), 180, now)


class Seerr:
    """Looks once an hour for titles on the watchlist, and for titles the source dropped, that have
    been missing for C.seerr_days, and asks Seerr for them. state.S.seerr remembers since when a
    title is missing and what was requested, single episodes ("ep:<title key>:<season>:<episode>")
    included: both share the wait, the daily limit and the list. Its entries are replaced, never changed in place:
    another thread may be saving them."""
    EVERY = 3600
    SEARCH_WAIT = 25  # seconds the request button waits for the result of the search

    def __init__(self):
        self.status, self.last = "", 0.0
        self.sonarr, self.sonarr_status = Sonarr(), ""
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
        code, d = arr_call("Seerr", C.seerr_url, C.seerr_api_key, method, "/api/v1" + path, body)
        return code, d if isinstance(d, dict) else {}

    # ----- what is missing -----
    @staticmethod
    def catalog(kind):
        """What the source has: TMDB id -> items and title key -> items."""
        by_tmdb, by_key = {}, {}
        for it in list(state.S.movies if kind == "movie" else state.S.series):
            # only a copy nobody wants: the title is missing
            if state.S.left_out(it) or C.seerr_cam and kind == "movie" and state.S.matched(kind, it):
                continue
            t = str(it.get("tmdb") or "").strip()
            if t and t != "0":
                by_tmdb.setdefault(t, []).append(it)
            by_key.setdefault(state.S.title_key(kind, it), []).append(it)
        return by_tmdb, by_key

    @staticmethod
    def picks():
        """Title keys picked by hand: in the library rules or for an own collection."""
        return set(C.included_titles).union(*(c.get("keys") or [] for c in C.collection_custom.values()))

    @staticmethod
    def cams():
        """id -> entry of the movies in the library rules that are cam copies. Without a TMDB id from
        the source, find() looks it up once the wait is over."""
        out, S = {}, state.S
        if not (C.seerr_cam and C.enable_movies):
            return out
        for it in S.movies:
            t = str(it.get("tmdb") or "").strip()
            if S.matched("movie", it) and S.by_rules("movie", it):
                name = without_match(S.exclude_re, it["name"]) if S.exclude_re else ""
                title, year = title_year(name or it["name"], it.get("year"), S.strip_re)
                known = {"tmdb": t} if t.isdigit() and t != "0" else {}
                if known or year:
                    out.setdefault(f"movie:{t if known else base_name(title, year).lower()}",
                                   {"kind": "movie", **known, "title": title, "year": year, "why": "cam"})
        return out

    def wanted(self, now):
        """id ("movie:603") -> entry of every title to look after, without what the source has."""
        old, out = {k: e for k, e in state.S.seerr.items() if e["kind"] != "episode"}, {}
        for (kind, tmdb), (title, year) in list(state.WL.items.items()):
            out[f"{kind}:{tmdb}"] = {"kind": kind, "tmdb": tmdb, "title": title, "year": year, "why": "watchlist"}
        if state.WL.enabled() and (not state.WL.last or state.WL.failed):  # list not read: keep what we know
            out.update({k: e for k, e in old.items() if e["why"] == "watchlist" and k not in out})
        out = {**self.cams(), **out}  # track() leaves out those with a normal copy
        picks = self.picks()
        for key, g in list(state.S.gone.items()):
            if g.get("lib") and g.get("tmdb"):
                out.setdefault(f"{g['kind']}:{g['tmdb']}", {
                    "kind": g["kind"], "tmdb": g["tmdb"], "title": g["title"], "year": g["year"], "why": "dropped",
                    "key": key, "since": g["at"], "seasons": g.get("seasons") or []})
        for k, e in old.items():  # state.S.gone forgets after a week, this doesn't
            if e["why"] == "dropped" and now - (e.get("end") or e.get("searched") or e.get("at") or now) < 30 * DAY:
                out.setdefault(k, e)
        return {k: {**e, **{x: v for x, v in old.get(k, {}).items() if x not in e or x == "since"}}
                for k, e in out.items() if e["why"] in ("watchlist", "cam") or C.seerr_dropped_all or e["key"] in picks}

    def track(self, now, again=False):
        """Bring state.S.seerr up to date: returns the ids to ask Seerr about now, longest missing
        first, and for shows the source has their highest season, number of episodes, the time that
        is known from and the last episode of that season."""
        with state.S.lock:
            state.S._prepare_selection()
            cats = {"movie": self.catalog("movie") if C.enable_movies else None,
                    "series": self.catalog("series") if C.enable_series else None}
            entries, have, due = {k: e for k, e in state.S.seerr.items() if e["kind"] == "episode"}, {}, []
            for k, e in self.wanted(now).items():
                if not cats[e["kind"]]:
                    continue
                by_tmdb, by_key = cats[e["kind"]]
                title, year = title_year(e["title"], e["year"], None)
                items = by_tmdb.get(e.get("tmdb")) or by_key.get(e.get("key") or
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
                               min(now if it.get("mod") else i["t"] for it, i in infos), max(n for s, n in eps if s == top))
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
        top, count, seen = have[:3] if have else (0, 0, now)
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

    def late(self, e, d, have):
        """Episodes of the source's newest season that are out long enough but not there yet."""
        top, count, seen, last = have
        if not (C.sonarr_auto and self.sonarr.enabled()) or count > sum(
                s.get("episodeCount") or 0 for s in d.get("seasons") or [] if 0 < (s.get("seasonNumber") or 0) <= top):
            return []
        _, season = self.call("GET", f"/tv/{e['tmdb']}/season/{top}")
        return [[top, x["episodeNumber"]] for x in season.get("episodes") or []
                if x.get("episodeNumber", 0) > last and out_since(x.get("airDate"), C.seerr_days, seen)]

    def find(self, e):
        """(TMDB id, "") of a movie the source has none for, by its exact title and year, or ("", why not).
        The source's title may be in another language than Seerr's: then the ones of that year are
        compared in a few more."""
        for lang in ("", "en", "de", "fr", "es", "it"):
            code, d = self.call("GET", f"/search?query={urllib.parse.quote(e['title'], safe='')}&page=1" + (lang and f"&language={lang}"))
            if code != 200:
                return "", f"search failed (HTTP {code})"
            hits = [r for r in d.get("results") or [] if r.get("mediaType") == "movie"
                    and str(r.get("releaseDate") or "")[:4] == str(e["year"])]
            same = {str(r["id"]) for r in hits if plain(e["title"]) in (plain(r.get("title")), plain(r.get("originalTitle")))}
            if same or not hits:
                return (same.pop(), "") if len(same) == 1 else ("", "not found in Seerr")  # two alike: neither
        return "", "not found in Seerr"

    @staticmethod
    def only_cam(info):
        """True when every copy Plex has of a movie Seerr calls available is a cam copy of ours. Any
        other file, also in another library, means that the movie is there."""
        if not (C.seerr_cam and C.plex_enabled and info.get("status") == 5 and info.get("ratingKey")):
            return False
        try:
            it = mediaserver.plex_json("GET", f"/library/metadata/{info['ratingKey']}")["Metadata"][0]
            items = [it, *(mediaserver.plex_json("GET", "/library/all", type=1, guid=it["guid"]).get("Metadata") or [])]
        except (OSError, ValueError, LookupError):  # Plex is away, or has the movie under a new key: tomorrow again
            return False
        paths = [str(p.get("file") or "") for i in items if not i.get("deletedAt") for m in i.get("Media") or []
                 if not m.get("deletedAt") for p in m.get("Part") or []]
        root, cam = C.plex_library_path + "/", False
        with state.S.lock:
            for path in paths:
                if not path.startswith(root):
                    return False
                f = state.S.files.get(path[len(root):])
                if f and not state.S.matched("movie", f["item"]):
                    return False
                cam = cam or bool(f)  # without f: a file that is gone, Plex just hasn't noticed
        return cam

    def ask(self, e, have, now):
        """Look one title up in Seerr and request it. Returns what to remember about it."""
        movie = e["kind"] == "movie"
        if not e.get("tmdb"):
            t, note = self.find(e)
            if not t:
                return {"state": "failed", "note": note}
            with state.S.lock:
                if t in self.catalog("movie")[0]:  # a normal copy under another title
                    return {"tmdb": t, "state": "known"}
            return {"tmdb": t, **self.ask({**e, "tmdb": t}, have, now)}
        code, d = self.call("GET", f"/{'movie' if movie else 'tv'}/{e['tmdb']}")
        if code != 200:
            return {"state": "failed", "note": "not found on TMDB" if code == 404 else f"HTTP {code}"}
        body = {"mediaType": "movie" if movie else "tv", "mediaId": int(e["tmdb"])}
        info, cam = d.get("mediaInfo") or {}, False
        if movie:
            if info.get("status") in KNOWN:
                cam = self.only_cam(info)
                if not cam:
                    return {"state": "known"}
            if not out_since(d.get("releaseDate"), C.seerr_days, now):
                return {"state": "unreleased"}
            if e["why"] == "cam" and not home_release(d, now):
                return {"state": "unreleased", "note": "only in cinemas so far"}
        else:
            late = {"late": self.late(e, d, have)} if have else {}
            body["seasons"] = self.seasons(e, d, have, now)
            if not body["seasons"]:
                aired = any(s.get("seasonNumber") and out_since(s.get("airDate"), 0, now) for s in d.get("seasons") or [])
                return {**late, "state": e.get("state", "known") if e.get("asked") else "known" if aired else "unreleased"}
        # Seerr closes a request for an available movie at once. Its next look at Plex makes it available
        # again, Radarr has the movie by then
        if cam and self.call("POST", f"/media/{info.get('id')}/unknown", {})[0] != 200:
            return {"state": "failed", "note": "Seerr counts the cam copy as available"}
        code, d = self.call("POST", "/request", body)
        if code in (202, 409):  # nothing left to request, or requested by someone else meanwhile
            return {"state": "known"}
        if code != 201:
            return {"state": "failed", "note": str(d.get("message") or f"HTTP {code}")[:120]}
        log(f"Seerr: requested {base_name(e['title'], e['year'])}"
            + ("" if movie else f", season {', '.join(map(str, body['seasons']))}")
            + (" (gone from the source)" if e["why"] == "dropped" else " (only a cam copy at the source)" if e["why"] == "cam" else ""))
        reqs = [*(e.get("reqs") or []), [d["id"], body.get("seasons", [])]] if d.get("id") else e.get("reqs") or []
        return {**(late if not movie else {}), "state": "requested", "at": now, "reqs": reqs, "asked": sorted({*(e.get("asked") or []), *body.get("seasons", [])})}

    def follow(self, e, now, renew=True):
        """What became of a request: {} while it is open. One deleted or declined in Seerr is not
        made again as long as the title stays on the watchlist. With `renew` one that brought
        nothing for C.seerr_retry_days is searched again."""
        code, d = self.call("GET", f"/{'movie' if e['kind'] == 'movie' else 'tv'}/{e['tmdb']}")
        info = d.get("mediaInfo") or {}
        if code != 200:
            return {}
        if info.get("status") == 5:
            return {} if e["kind"] == "movie" and self.only_cam(info) else {"state": "done"}
        if not any(r.get("status") != 3 for r in info.get("requests") or []):  # 3 = declined
            log(f"Seerr: the request for {base_name(e['title'], e['year'])} was deleted or declined there, not requested again")
            return {"state": "ignored", "end": now}
        if renew and C.seerr_retry_days and max(e["at"], e.get("searched") or 0) + C.seerr_retry_days * DAY <= now \
                and not info.get("downloadStatus"):
            return self.renew(e, info, now)
        return {}

    def renew(self, e, info, now):
        """Have Radarr or Sonarr search again. Seerr only makes them search for a new request, so
        Mountarr's own requests are deleted there and made again, unless something of them has arrived."""
        there = {s.get("seasonNumber") for s in info.get("seasons") or [] if s.get("status") in (4, 5)}
        open_ = {r.get("id") for r in info.get("requests") or [] if r.get("status") in (2, 4)}  # approved, failed
        keep, lost, new, note = [], set(), 0, ""
        for rid, seasons in e.get("reqs") or []:
            if rid not in open_ or there & set(seasons) or self.call("DELETE", f"/request/{rid}")[0] not in (200, 204):
                keep.append([rid, seasons])
                continue
            movie = e["kind"] == "movie"
            try:
                code, d = self.call("POST", "/request", {"mediaType": "movie" if movie else "tv", "mediaId": int(e["tmdb"]),
                                                         **({} if movie else {"seasons": seasons})})
            except Stop as err:
                code, d = 0, {"message": str(err)}
            if code == 201 and d.get("id"):
                keep.append([d["id"], seasons])
                new += 1
            else:  # missing again: requested anew the usual way
                lost.update(seasons)
                note = str(d.get("message") or f"HTTP {code}")[:120]
        if new:
            log(f"Seerr: requested {base_name(e['title'], e['year'])} again, nothing was found so far")
        out = {"searched": now, "reqs": keep, "asked": [s for s in e.get("asked") or [] if s not in lost]}
        return out if keep or not note else {**out, "state": "failed", "note": note, "at": 0, "next": now + DAY}

    def remove(self, k):
        """Take a title off the list: it isn't requested (again). Seerr keeps what it has."""
        with state.S.lock:
            state.S.seerr[k] = {**state.S.seerr[k], "state": "ignored", "end": time.time()}
            state.S.dirty_state = True

    def restore(self, only=None):
        """A title taken off the list, or deleted in Seerr, counts as missing again. Without `only` all of them."""
        with state.S.lock:
            state.S.seerr = {k: {x: v for x, v in e.items() if x not in ("state", "at", "end", "next", "asked", "note", "reqs", "searched")}
                             if e.get("state") == "ignored" and only in (None, k) else e for k, e in state.S.seerr.items()}
            state.S.dirty_state = True
        self.check()

    # ----- single episodes -----
    def shows(self):
        """title key -> what the source has of a show: {"e": entry fields, "auto": look after it by
        itself, "eps": (season, episode) -> ok / waiting / unreachable, "gaps": missing numbers}."""
        out, picks = {}, self.picks()
        used = {e["key"] for e in state.S.seerr.values() if e["kind"] == "episode"}
        for it in state.S.series if C.enable_series else []:
            if state.S.left_out(it):
                continue
            key = state.S.title_key("series", it)
            auto = C.sonarr_auto and state.S.selected("series", it) and (key in picks or state.WL.has("series", it, key))
            if not auto and key not in used:
                continue
            info = state.S.series_info.get(str(it["id"]))
            title, year = title_year(it["name"], it.get("year"), state.S.strip_re)
            t = str(it.get("tmdb") or "").strip()
            s = out.setdefault(key, {"e": {"title": title, "year": year, "tmdb": ""}, "auto": False, "eps": {}, "loaded": True})
            s["auto"], s["loaded"] = s["auto"] or auto, s["loaded"] and bool(info)
            if t.isdigit() and t != "0":
                s["e"]["tmdb"] = t
            for x in (info or {}).get("eps", []):
                k = f"e{x['id']}"  # three failed lookups: not just a hiccup
                now = "ok" if k in state.S.sizes else "unreachable" if state.S.failures.get(k, [0, 0])[1] >= 3 else "waiting"
                was = s["eps"].get((x["s"], x["e"]))
                s["eps"][(x["s"], x["e"])] = now if was is None else min(was, now, key=("ok", "waiting", "unreachable").index)
        for s in out.values():
            s["gaps"] = {(n, m) for n, ms in api.gaps([{"s": a, "e": b} for a, b in s["eps"]]).items() for m in ms}
        return out

    def track_episodes(self, now, again=False):
        """Bring the episodes in state.S.seerr up to date: returns the ids to ask Sonarr about and the shows."""
        with state.S.lock:
            shows = self.shows()
            late = {(e["tmdb"], *x) for e in state.S.seerr.values() for x in e.get("late") or []}
            entries, due = {}, []
            for k, e in state.S.seerr.items():
                s = shows.get(e["key"]) if e["kind"] == "episode" else None
                if e["kind"] != "episode" or s and not s["loaded"]:
                    entries[k] = e
                elif s and s["eps"].get((e["s"], e["e"])) != "ok" and (s["auto"] or e.get("state") in ("requested", "done")):
                    entries[k] = {**e, **s["e"]}  # else: there now, or not looked after any more
            for key, s in shows.items():
                if not s["auto"] or not s["loaded"]:
                    continue
                bad = {**{x: now for x, st in s["eps"].items() if st == "unreachable" and x[0]}, **{x: now for x in s["gaps"]},
                       **{x[1:]: 0 for x in late if x[0] == s["e"]["tmdb"] and x[1:] not in s["eps"]}}  # these waited already
                for (n, m), since in bad.items():
                    entries.setdefault(f"ep:{key}:{n}:{m}", {"kind": "episode", "key": key, "s": n, "e": m, "why": "episode",
                                                             "since": since, **s["e"]})
            if entries != state.S.seerr:
                state.S.seerr, state.S.dirty_state = entries, True
            for k, e in entries.items():
                if e["kind"] == "episode" and shows.get(e["key"], {}).get("auto") and not e.get("at") and e.get("state") not in OVER \
                        and (again or e.get("next", 0) <= now) and e["since"] + C.seerr_days * DAY <= now:
                    due.append(k)
        return sorted(due, key=lambda k: (entries[k]["since"], entries[k]["key"], entries[k]["s"], entries[k]["e"])), shows

    def tvdb(self, e):
        """The TVDB id of a show, which is what Sonarr goes by. "" when Seerr doesn't know or isn't set up."""
        if not self.enabled():
            return ""
        try:
            t = e["tmdb"]
            if not t:
                name = urllib.parse.quote(e["title"], safe="")
                hits = [r for r in self.call("GET", f"/search?query={name}")[1].get("results") or [] if r.get("mediaType") == "tv"
                        and plain(e["title"]) in (plain(r.get("name")), plain(r.get("originalName")))
                        and (not e["year"] or str(r.get("firstAirDate"))[:4] == str(e["year"]))]
                t = hits[0]["id"] if len(hits) == 1 else ""
            return (self.call("GET", f"/tv/{t}")[1].get("externalIds") or {}).get("tvdbId") or "" if t else ""
        except Stop:
            return ""

    def ask_episodes(self, ids, shows, now, force=False):
        """Request episodes of one show in Sonarr."""
        es = {(state.S.seerr[k]["s"], state.S.seerr[k]["e"]): k for k in ids}
        e, last = state.S.seerr[ids[0]], {}
        for (s, n), st in shows[e["key"]]["eps"].items():
            last[s] = max(last.get(s, 0), n)
        own = {x["eid"] for x in list(state.S.seerr.values()) if x.get("key") == e["key"] and x.get("eid")}
        res = self.sonarr.request({**e, "tvdb": self.tvdb(e)}, list(es), last, now, force, own)
        for w, new in res.items():
            self._put(es[w], {"next": now + DAY, **new})
        got = [f"s{s:02d}e{n:02d}" for (s, n), r in sorted(res.items()) if r["state"] == "requested"]
        if got:
            log(f"Sonarr: requested {base_name(e['title'], e['year'])} {', '.join(got)}")
        return res

    def request_episode(self, key, s, n):
        """The button in the series window: request an episode now, outside the daily limit, and wait
        a moment for what the search finds. Pressed again it searches again, also when Sonarr has a file."""
        now, k = time.time(), f"ep:{key}:{int(s)}:{int(n)}"
        with state.S.lock:
            old = state.S.seerr.get(k)
            state.S.seerr[k] = {"kind": "episode", "key": key, "s": int(s), "e": int(n), "why": "episode", "since": now,
                                "manual": True, "title": "", "year": None, "tmdb": ""}
            show = self.shows().get(key)
            if not show:
                del state.S.seerr[k]
                raise KeyError(key)
            state.S.seerr[k].update(show["e"])
        try:
            r = next(iter(self.ask_episodes([k], {key: show}, now,
                                            bool(old) and old.get("state") in ("requested", "done")).values()))
        except Stop as e:
            r = {"state": "failed", "note": f"Sonarr {e}"}
        if r["state"] == "failed":
            with state.S.lock:  # the answer is on the screen, nothing to keep
                state.S.seerr.pop(k, None)
                if old:
                    state.S.seerr[k] = old
        if r["state"] == "requested":
            try:
                new = self.sonarr.follow(r, self.SEARCH_WAIT)
            except Stop:  # it is requested all the same, the next check looks again
                return r
            self._put(k, new)
            r = {**r, **new}
            log(f"Sonarr: {base_name(show['e']['title'], show['e']['year'])} s{int(s):02d}e{int(n):02d}: {r.get('note') or r['state']}")
        return r

    def tick_episodes(self, now=None, again=False):
        now = now or time.time()
        self.sonarr.check()
        if state.S.hold or not state.S.series:
            return
        for k, e in list(state.S.seerr.items()):
            if e["kind"] == "episode" and e.get("state") == "requested":
                self._put(k, self.sonarr.follow(e))
        old = [(e.get("searched") or e["at"], k) for k, e in list(state.S.seerr.items()) if e["kind"] == "episode"
               and e.get("state") == "requested" and str(e.get("note")).startswith(NOTHING)]
        for t, k in sorted(old)[:5] if C.seerr_retry_days else []:  # a few an hour
            if t + C.seerr_retry_days * DAY <= now:
                self._put(k, self.sonarr.again(state.S.seerr[k], now))
        due, shows = self.track_episodes(now, again)
        while due and self.left(now) > 0:
            key = state.S.seerr[due[0]]["key"]
            now_ids = [k for k in due if state.S.seerr[k]["key"] == key][:self.left(now)]
            due = [k for k in due if k not in now_ids]
            self.ask_episodes(now_ids, shows, now)

    @staticmethod
    def left(now):
        """Requests that may still be made today."""
        return C.seerr_per_day - sum(1 for e in list(state.S.seerr.values()) if e.get("at", 0) > now - DAY and not e.get("manual"))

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
        renewed = 0
        for k, e in list(state.S.seerr.items()):
            if e["kind"] != "episode" and e.get("state") == "requested":
                new = self.follow(e, now, renewed < 5)  # a few an hour
                renewed += "searched" in new
                self._put(k, new)
        for k in due:
            if self.left(now) <= 0:
                break
            e = state.S.seerr[k]
            if e.get("state") == "ignored":
                continue
            self._put(k, {**self.ask(e, have.get(k), now), "next": now + DAY})
        self.status = "connected"

    def loop(self):
        self.wake.wait(90)  # let the catalog and the watchlist load first
        while True:
            self.wake.clear()
            again, self.again = self.again, False
            for name, attr, on, run in (("Seerr", "status", self.enabled(), self.tick),
                                        ("Sonarr", "sonarr_status", self.sonarr.enabled(), self.tick_episodes)):
                before = getattr(self, attr)
                try:
                    if on:
                        run(again=again)
                    st = "" if not on else "connected" if name == "Sonarr" else self.status
                except Stop as e:
                    st = str(e)
                except Exception as e:
                    st = f"failed ({type(e).__name__})"
                setattr(self, attr, st)
                if st and st != before:
                    log(f"{name}: {st}")
            self.last = time.time()
            self.wake.wait(self.EVERY)

    def info(self, limit=10, removed=0):
        """For the settings page, `limit` titles of the list: requested titles first, newest on top, then
        the missing ones. And `removed` of those taken off it, newest first."""
        rows, off, on = [], [], self.enabled()
        for k, e in list(state.S.seerr.items()):
            ep = e["kind"] == "episode"
            if e.get("state") == "done" or not e.get("at") and "since" not in e or not (self.sonarr.enabled() if ep else on):
                continue  # the second: a show the source has
            what = f"Season {e['s']}, episode {e['e']}" if ep else f"Season {', '.join(map(str, e['asked']))}" if e.get("asked") else ""
            if e.get("state") == "ignored":
                off.append({"id": k, "title": base_name(e["title"], e["year"]), "what": what, "at": e.get("end", 0)})
                continue
            rows.append({"id": k, "title": base_name(e["title"], e["year"]), "what": what, "note": e.get("note", ""),
                         "state": "requested" if e.get("at") else e.get("state") or "missing", "at": e.get("at"),
                         "due": e["since"] + C.seerr_days * DAY if "since" in e else None})
        rows.sort(key=lambda r: (not r["at"], -(r["at"] or 0), r["due"] or 0, r["title"].lower()))
        off.sort(key=lambda r: (-r["at"], r["title"].lower()))
        return {"on": on, "status": self.status, "sonarr_on": self.sonarr.enabled(), "sonarr_status": self.sonarr_status,
                "last": self.last, "total": len(rows), "ignored": len(off), "removed": off[:removed],
                "requested": sum(1 for r in rows if r["at"]), "items": rows[:limit]}


SEERR = Seerr()
