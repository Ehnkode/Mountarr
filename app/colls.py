"""Collections in Plex and Jellyfin / Emby."""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from config import C, log, save_settings, write_json
from names import base_name, title_year
import state
import mediaserver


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
        with state.S.lock:
            items = list(state.S.movies if kind == "movie" else state.S.series)
            names = dict(state.S.categories.get(kind, {}))
        state.S._prepare_selection()
        groups, catmap = {}, {}
        for cat in cats:
            raw = names.get(cat, cat)
            name = (state.S.strip_re.sub("", raw).strip() if state.S.strip_re else raw.strip()) or raw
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
        with state.S.lock:  # a show is new when an episode is: the source's date of its newest episode
            newest = {sid: max((e.get("added") or 0 for e in v.get("eps") or []), default=0)
                      for sid, v in state.S.series_info.items()} if kind == "series" else {}
        for it in items:
            if not state.S.selected(kind, it):
                continue
            cid = catmap.get(str(it.get("cat")))
            if cid:
                groups[cid]["items"].append(it)
            if mine:
                for cid in mine.get(state.S.title_key(kind, it), ()):
                    groups[cid]["items"].append(it)
            if f"wl:{kind}" in groups and state.WL.has(kind, it):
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
                k = state.S.title_key(kind, it)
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
            mc = mediaserver.plex_json("GET", f"/library/sections/{sid}/all", type=1 if kind == "movie" else 2,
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
                if cid.startswith("wl:") and not g["on"] and not state.WL.enabled():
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
                             "titles": len({state.S.title_key(kind, it) for it in g["items"]}),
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
            k = state.S.title_key(kind, it)
            if k in seen:
                continue
            seen.add(k)
            title, year = title_year(it["name"], it.get("year"), state.S.strip_re)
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
            if any(state.S.title_key(kind, it) == key for it in g["items"]) or \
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
            raw = state.S.categories.get(kind, {}).get(cat, cat)
            name = (state.S.strip_re.sub("", raw).strip() if state.S.strip_re else raw.strip()) or raw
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
        if not state.S.plex_sections:
            state.S.plex_sections = mediaserver.plex_sections()
        machine = mediaserver.plex_json("GET", "/").get("machineIdentifier")
        if not machine:
            raise RuntimeError("Plex did not report its machine id")
        want_all = {}
        for kind, top in (("movie", C.movies_dir), ("series", C.series_dir)):
            sid = state.S.plex_sections.get(top)
            if not sid:
                continue
            by_tmdb, by_title = self._plex_items(sid, kind)

            def find(it, kind=kind):
                t = str(it.get("tmdb") or "").strip()
                return (by_tmdb.get(t) if t and t != "0" else None) or by_title.get(state.S.title_key(kind, it))
            for cid, (title, keys) in self.wanted(kind, find, self.counts, self.mine).items():
                want_all[cid] = (title, keys, sid, kind)
        made = 0
        for cid, (title, keys, sid, kind) in want_all.items():
            mine = self.mine.get(cid)
            have = None
            if mine:
                try:
                    have = {str(i["ratingKey"]) for i in
                            mediaserver.plex_json("GET", f"/library/collections/{mine['key']}/children").get("Metadata") or []}
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        raise
                    mine = None  # deleted in Plex: make it again
            if not mine:
                keys_l = sorted(keys)
                mc = mediaserver.plex_json("POST", "/library/collections", type=1 if kind == "movie" else 2, title=title,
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
                mediaserver.plex_json("PUT", f"/library/collections/{mine['key']}/items", uri=self._uri(machine, add[i:i + self.BATCH]))
            for k in sorted(have - keys):
                mediaserver.plex_json("DELETE", f"/library/collections/{mine['key']}/items/{k}")
            if mine.get("title") != title:  # category renamed at the source, or a new title in the settings
                mediaserver.plex_json("PUT", f"/library/sections/{sid}/all", type=18, id=mine["key"],
                          **{"title.value": title, "title.locked": 1})
                mine["title"] = title
                self.save()
        for cid in [c for c in self.mine if c not in want_all]:  # switched off, or nothing left in it
            try:
                mediaserver.plex_json("DELETE", f"/library/metadata/{self.mine[cid]['key']}")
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
        users = mediaserver.jellyfin_json("GET", "/Users") or []
        admin = [u for u in users if (u.get("Policy") or {}).get("IsAdministrator")]
        if not (admin or users):
            raise RuntimeError("no user on the server")
        return str((admin or users)[0]["Id"])

    @staticmethod
    def _jf_pages(uid, **params):
        """All items of one query, 500 at a time."""
        start = 0
        while True:
            r = mediaserver.jellyfin_json("GET", "/Items", userId=uid, StartIndex=start, Limit=500, **params) or {}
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
        mediaserver.jellyfin_name()
        uid = self._jf_user()
        want_all = {}
        for kind, on in (("movie", C.enable_movies), ("series", C.enable_series)):
            if not on:
                continue
            by_folder, by_tmdb, by_title = self._jf_items(uid, kind)

            def find(it, kind=kind):
                key, t = state.S.title_key(kind, it), str(it.get("tmdb") or "").strip()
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
                    item = mediaserver.jellyfin_json("GET", f"/Users/{uid}/Items/{mine['key']}")
                    item["Name"] = title
                    mediaserver.jellyfin_json("POST", f"/Items/{mine['key']}", item)
                    mine["title"] = title
                    self.save()
            else:
                keys_l = sorted(keys)
                key = str((mediaserver.jellyfin_json("POST", "/Collections", Name=title, Ids=",".join(keys_l[:self.BATCH])) or {}).get("Id") or "")
                if not key:
                    continue
                mine = self.mine_jf[cid] = {"key": key, "title": title}
                have = set(keys_l[:self.BATCH])
                made += 1
                self.save()
            add, drop = sorted(keys - have), sorted(have - keys)
            for i in range(0, len(add), self.BATCH):
                mediaserver.jellyfin_json("POST", f"/Collections/{mine['key']}/Items", Ids=",".join(add[i:i + self.BATCH]))
            for i in range(0, len(drop), self.BATCH):
                mediaserver.jellyfin_json("DELETE", f"/Collections/{mine['key']}/Items", Ids=",".join(drop[i:i + self.BATCH]))
        for cid in [c for c in self.mine_jf if c not in want_all]:  # switched off, or nothing left in it
            if self.mine_jf[cid]["key"] in exists:
                mediaserver.jellyfin_json("DELETE", f"/Items/{self.mine_jf[cid]['key']}")
            del self.mine_jf[cid]
            self.save()
        self.status_jf = f"{len(want_all)} collections"
        if made:
            log(f"{mediaserver.jellyfin_name()}: {made} collections created, {len(want_all)} kept up to date")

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
                        log(f"{'Plex' if server == 'plex' else mediaserver.jellyfin_name()} collections:", status)
            self.wake.wait(self.EVERY)
            self.wake.clear()


COL = Collections()
