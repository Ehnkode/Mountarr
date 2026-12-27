"""Single episodes from Sonarr: finds the show there (or adds it), monitors the episode and searches for it."""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from config import C, USER_AGENT
from names import title_year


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

    def show(self, e):
        """Sonarr's id of a show, added there without monitoring anything when it is new."""
        term = f"tmdb:{e['tmdb']}" if e.get("tmdb") else e["title"]
        found = self.rows("/series/lookup?term=" + urllib.parse.quote(term))
        if not e.get("tmdb"):  # by name: only the very same title and year
            found = [s for s in found if title_year(s.get("title"), s.get("year"))[0].lower() == e["title"].lower()
                     and str(s.get("year")) == str(e["year"])]
        if len(found) != 1:
            raise Failed("show not found in Sonarr")
        s = found[0]
        if s.get("id"):
            return s["id"], False
        opts = self.options()
        profiles, folders = [p["id"] for p in opts["profiles"]], opts["folders"]
        if not profiles or not folders:
            raise Failed("Sonarr has no folder or quality profile yet")
        profile = C.sonarr_profile if C.sonarr_profile in profiles else profiles[0]
        code, d = self.call("POST", "/series", {
            **s, "qualityProfileId": int(profile), "rootFolderPath": C.sonarr_folder if C.sonarr_folder in folders else folders[0],
            "monitored": True, "monitorNewItems": "none", "seasonFolder": True,
            "seasons": [{**x, "monitored": False} for x in s.get("seasons") or []],
            "addOptions": {"monitor": "none", "searchForMissingEpisodes": False, "searchForCutoffUnmetEpisodes": False}})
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

    def request(self, e, wanted, last, now):
        """Ask for episodes of one show: `wanted` are (season, episode) pairs, `last` the highest
        episode number the source has per season. Returns pair -> what to remember about it."""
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
            elif x.get("hasFile"):
                out[w] = {"state": "done"}
            elif not x.get("airDateUtc") or x["airDateUtc"] > today:
                out[w] = {"state": "unreleased"}
            else:
                ids.append(x["id"])
                out[w] = {"state": "requested", "at": now, "eid": x["id"]}
        if ids:
            for method, path, body in (("PUT", "/episode/monitor", {"episodeIds": ids, "monitored": True}),
                                       ("POST", "/command", {"name": "EpisodeSearch", "episodeIds": ids})):
                code, _ = self.call(method, path, body)
                if code >= 300:
                    return {w: {"state": "failed", "note": f"Sonarr answered HTTP {code}"} if "eid" in r else r
                            for w, r in out.items()}
        return out

    def follow(self, eid):
        """"done" when Sonarr has the episode, "ignored" when it was deleted or unmonitored there, else ""."""
        code, d = self.call("GET", f"/episode/{eid}")
        if code == 200 and d.get("hasFile"):
            return "done"
        return "ignored" if code == 404 or code == 200 and d.get("monitored") is False else ""
