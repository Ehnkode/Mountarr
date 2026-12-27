"""Single episodes from Sonarr: finds the show there (or adds it), monitors the episode and searches for it."""
import json
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from config import C, log, USER_AGENT
from names import base_name, title_year

NOTHING = "no release found"
OFF = NOTHING + ", the show isn't monitored in Sonarr"


def plain(title):
    """A title without case, accents, spaces and punctuation, to compare it."""
    return "".join(c for c in unicodedata.normalize("NFKD", str(title or "")).casefold() if c.isalnum())


class Stop(Exception):
    """The service as a whole doesn't work right now: end this round, with the reason for the UI."""


class Failed(Exception):
    """This show can't be requested, with the reason for the UI."""


def arr_call(name, url, key, method, path, body=None):
    """(HTTP status, answer) of Seerr or Sonarr. Raises Stop when it can't be reached or refuses the key."""
    req = urllib.request.Request(url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-Api-Key": key, "User-Agent": USER_AGENT,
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
        return code, json.loads(raw) if raw.strip() else {}
    except ValueError as e:
        if code >= 400:
            return code, {}
        raise Stop(f"no {name} at this address") from e


class Sonarr:
    ADD_WAIT = 20  # seconds a show that was just added gets to load its episodes

    @staticmethod
    def enabled():
        return bool(C.sonarr_url and C.sonarr_api_key)

    @staticmethod
    def call(method, path, body=None):
        return arr_call("Sonarr", C.sonarr_url, C.sonarr_api_key, method, "/api/v3" + path, body)

    def rows(self, path):
        code, d = self.call("GET", path)
        if code != 200 or not isinstance(d, list):
            raise Failed(f"Sonarr answered HTTP {code}")
        return d

    def check(self):
        code, d = self.call("GET", "/system/status")
        if code != 200 or not isinstance(d, dict) or d.get("appName", "Sonarr") != "Sonarr":
            raise Stop("no Sonarr at this address")

    def options(self):
        """Quality profiles and folders for the settings page."""
        return {"profiles": [{"id": str(p["id"]), "name": p["name"]} for p in self.rows("/qualityprofile")],
                "folders": [f["path"] for f in self.rows("/rootfolder")]}

    @staticmethod
    def match(rows, e):
        """The show among `rows`: by TVDB or TMDB id, else the only one with its name and about its year."""
        ids = [s for s in rows if any(e.get(k) and str(s.get(k + "Id")) == str(e[k]) for k in ("tvdb", "tmdb"))]
        if ids:
            return ids[0]
        name, year = plain(e["title"]), int(e["year"] or 0)
        named = [s for s in rows if name and name in {plain(title_year(t)[0]) for t in (
            s.get("title"), *(a.get("title") for a in s.get("alternateTitles") or []))}]
        for off in (0, 1) if year else (3000,):  # databases sometimes disagree by a year
            hits = [s for s in named if abs((s.get("year") or 0) - year) <= off]
            if hits:
                return hits[0] if len(hits) == 1 else None
        return None

    def show(self, e):
        """Sonarr's id of a show, added there without monitoring anything when it is new."""
        s, tried = self.match(self.rows("/series"), e), []
        for term in (f"tvdb:{e['tvdb']}" if e.get("tvdb") else "", f"tmdb:{e['tmdb']}" if e.get("tmdb") else "", e["title"]):
            if s or not term:
                continue
            try:
                rows = self.rows("/series/lookup?term=" + urllib.parse.quote(term))
            except Failed as err:  # Sonarr's own search is down, or doesn't know this kind of id
                tried.append(f"{term}: {err}")
                continue
            s = self.match(rows, e)
            tried.append(f"{term}: " + (", ".join(base_name(r.get("title"), r.get("year")) for r in rows[:3]) or "nothing"))
        if not s:
            log(f"Sonarr: {base_name(e['title'], e['year'])} not found, searched for " + "; ".join(tried))
            raise Failed(f"Sonarr doesn't find {base_name(e['title'], e['year'])}")
        if s.get("id"):
            return s["id"], False
        opts = self.options()
        profiles, folders = [p["id"] for p in opts["profiles"]], opts["folders"]
        if not profiles or not folders:
            raise Failed("Sonarr has no folder or quality profile yet")
        profile = C.sonarr_profile if C.sonarr_profile in profiles else profiles[0]
        code, d = self.call("POST", "/series", {
            **s, "qualityProfileId": int(profile), "rootFolderPath": C.sonarr_folder if C.sonarr_folder in folders else folders[0],
            # "skip" keeps the seasons as given here. "none" would switch the show off, and the episode
            # again too when Sonarr has scanned the new folder
            "monitored": True, "monitorNewItems": "none", "seasonFolder": True,
            "seasons": [{**x, "monitored": False} for x in s.get("seasons") or []],
            "addOptions": {"monitor": "skip", "searchForMissingEpisodes": False, "searchForCutoffUnmetEpisodes": False}})
        if code != 201 or not d.get("id"):
            raise Failed(f"Sonarr could not add the show (HTTP {code})")
        return d["id"], True

    def episodes(self, e):
        sid, new = self.show(e)
        end = time.time() + (self.ADD_WAIT if new else 0)
        while True:
            eps = self.rows(f"/episode?seriesId={sid}")
            if eps or time.time() >= end:
                return eps
            time.sleep(2)

    def request(self, e, wanted, last, now, force=False, own=()):
        """Ask for episodes of one show: `wanted` are (season, episode) pairs, `last` the highest
        episode number the source has per season. `force` searches even when Sonarr has a file,
        `own` are the Sonarr ids of episodes requested before.
        Returns pair -> what to remember about it."""
        try:
            eps = self.episodes(e)
        except Failed as err:
            return {w: {"state": "failed", "note": str(err)} for w in wanted}
        if not eps:
            return {w: {"state": "failed", "note": "Sonarr is still loading the show", "next": now + 3600} for w in wanted}
        by, top, out, ids = {}, {}, {}, []
        for x in eps:
            by[(x["seasonNumber"], x["episodeNumber"])] = x
            top[x["seasonNumber"]] = max(top.get(x["seasonNumber"], 0), x["episodeNumber"])
        today = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        for w in wanted:
            x = by.get(w)
            if not x or last.get(w[0], 0) > top[w[0]]:  # another episode could be meant
                out[w] = {"state": "failed", "note": "numbered differently in Sonarr"}
            elif x.get("hasFile") and not force:
                path = (self.call("GET", f"/episode/{x['id']}")[1].get("episodeFile") or {}).get("path")
                out[w] = {"state": "done", "note": path or ""}
            elif not x.get("airDateUtc") or x["airDateUtc"] > today:
                out[w] = {"state": "unreleased"}
            else:
                ids.append(x["id"])
                out[w] = {"state": "requested", "at": now, "eid": x["id"], "had": x.get("episodeFileId") or 0}
        if ids:
            off = not self.monitor_show(eps, {*ids, *own})
            for method, path, body in (("PUT", "/episode/monitor", {"episodeIds": ids, "monitored": True}),
                                       ("POST", "/command", {"name": "EpisodeSearch", "episodeIds": ids})):
                code, d = self.call(method, path, body)
                if code >= 300:
                    return {w: {"state": "failed", "note": f"Sonarr answered HTTP {code}"} if "eid" in r else r
                            for w, r in out.items()}
            out = {w: {**r, **self.search_info(d, now), "off": off} if "eid" in r else r for w, r in out.items()}
        return out

    def monitor_show(self, eps, ours):
        """Sonarr only looks for an episode later on when its show is monitored too. False when it isn't
        and stays that way, because Sonarr would then fetch other episodes nobody asked for here."""
        path = f"/series/{eps[0]['seriesId']}"
        code, s = self.call("GET", path)
        if code != 200 or s.get("monitored"):
            return True
        if any(x.get("monitored") and x["id"] not in ours for x in eps):
            return False
        return self.call("PUT", path, {**s, "monitored": True, "monitorNewItems": "none"})[0] < 300

    @staticmethod
    def search_info(d, now):
        return {"cmd": d.get("id"), "queued": str(d.get("queued") or "")[:19], "searched": now}

    def again(self, r, now):
        """Search once more for an episode Sonarr found nothing for. Returns what to change about it."""
        code, d = self.call("POST", "/command", {"name": "EpisodeSearch", "episodeIds": [r["eid"]]})
        return {**self.search_info(d, now), "note": r["note"]} if code < 300 else {}

    def result(self, r, wait=0):
        """What the search for a requested episode found, waiting up to `wait` seconds for it to end."""
        end = time.time() + wait
        while r.get("cmd"):
            code, d = self.call("GET", f"/command/{r['cmd']}")
            if code != 200 or d.get("status") not in ("queued", "started"):  # Sonarr forgets old searches
                if d.get("status") in ("failed", "aborted", "cancelled", "orphaned"):
                    return "the search failed in Sonarr"
                break
            if time.time() >= end:
                return "searching"
            time.sleep(1)
        if self.rows(f"/queue/details?episodeIds={r['eid']}"):
            return "in Sonarr's queue"
        code, d = self.call("GET", f"/history?episodeId={r['eid']}&pageSize=10&sortKey=date&sortDirection=descending")
        since = r.get("queued") or time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(r["at"]))
        grabbed = any(h.get("eventType") == "grabbed" and str(h.get("date"))[:19] >= since for h in d.get("records") or [])
        return "sent to the download client" if grabbed else NOTHING

    def follow(self, r, wait=0):
        """What to change about a requested episode: "done" when Sonarr has it, "ignored" when it was
        deleted or unmonitored there, else how the search went."""
        code, d = self.call("GET", f"/episode/{r['eid']}")
        if code == 200 and d.get("hasFile") and d.get("episodeFileId") != r.get("had"):
            return {"state": "done", "end": time.time()}
        if code == 404 or code == 200 and d.get("monitored") is False:
            return {"state": "ignored", "end": time.time()}
        try:
            note = self.result(r, wait)
        except Failed:
            return {}
        if r.get("had") and note == NOTHING:
            return {"state": "done", "note": "nothing better found"}
        note = OFF if r.get("off") and note == NOTHING else note
        return {"note": note} if note != r.get("note") else {}
