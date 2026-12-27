"""Tiny fake Xtream / Dispatcharr server used by the integration tests.

Behaviour switches (class attributes on MockHandler):
  head_supported   - answer HEAD with Content-Length (else 405, forcing the Range fallback)
  broken_ids       - stream ids that always return 503
  busy_ids         - stream ids that return 429 (source at its connection limit)
  stall_on_abort   - after a client aborts a transfer, block all requests for N seconds
                     (mimics Dispatcharr keeping a session hanging)
  id_offset        - added to every stream id (simulates upstream re-creating its VOD entries)
  sizes            - stream id -> size other than SIZE (the source replaced the file)
  patchy           - add the broken and missing data a raw provider sends
  movie_limit      - send only the first N movies (a source that lost part of its catalog)
  stall_at         - byte position where the next stream that passes it stops sending for
                     stall_seconds (once), like a provider that hangs mid-file
  account          - user_info sent by player_api.php without an action
"""
import json
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SIZE = 20_000_000
# 1x1 transparent PNG used as poster image
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
DATA = bytes(range(256)) * (SIZE // 256 + 1)


class MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    head_supported = False
    broken_ids = set()
    busy_ids = set()
    stall_on_abort = 0
    id_offset = 0
    sizes = {}
    stalled_until = 0.0
    requests = []
    grabs = [{"eventType": "grabbed", "date": "2027-01-01T00:00:05Z"}]  # what the fake Sonarr's search found
    sonarr = []  # fake Sonarr: (method, path, body) of what it was told
    seerr, seerr_requests = {}, []  # fake Seerr: path -> answer, bodies of the requests made
    posts = []  # (path, X-Emby-Token, json body) - fake Jellyfin/Emby API
    colls = {}  # fake Plex collections: ratingKey -> {"title", "items", "section"}
    plex_calls = []
    plex_playing = []  # files the fake Plex plays right now (/status/sessions)
    jf_colls = {}  # fake Jellyfin/Emby collections: id -> {"Name", "items"}
    jf_calls = []
    jf_playing = []  # files the fake Jellyfin plays right now (/Sessions)
    jf_product = "Jellyfin Server"
    patchy = False
    movie_limit = None
    stall_at = None
    stall_seconds = 30
    account = {"status": "Active", "exp_date": "1893456000", "max_connections": "2", "active_cons": "0",
               "is_trial": "0"}
    LONG = "A very long title " * 16

    def log_message(self, *a):
        pass

    def _sonarr(self, u, body):
        """Fake Sonarr that doesn't know any show yet."""
        if self.headers.get("X-Api-Key") != "sonarrkey":
            return self._json({}, 401)
        p, S = u.path[14:], MockHandler.sonarr
        if body is not None:
            S.append((self.command, p, body))
            return self._json({"id": 5, "queued": "2027-01-01T00:00:00Z"}, 201)
        eps = [{"id": n, "seriesId": 5, "seasonNumber": 1 + n // 100, "episodeNumber": n % 100, "airDateUtc": "2018-01-01T00:00:00Z", "hasFile": False,
                "monitored": True} for n in (*range(1, 11), *range(101, 111))]
        if p.startswith("/command/"):
            return self._json({"status": "completed"})
        if p.startswith("/episode/"):
            return self._json(eps[0])
        return self._json({"/system/status": {"appName": "Sonarr"}, "/qualityprofile": [{"id": 1, "name": "Any"}, {"id": 4, "name": "HD-1080p"}],
                           "/rootfolder": [{"path": "/tv"}], "/series/lookup": [{"title": "My Show", "year": 2018, "tvdbId": 1, "seasons": []}],
                           "/episode": eps, "/series": [], "/series/5": {"id": 5, "monitored": True}, "/queue/details": [],
                           "/history": {"records": MockHandler.grabs}}[p])

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _api(self, q):
        a, o = q.get("action"), MockHandler.id_offset
        if q.get("username") != "user" or q.get("password") != "p@ss":
            return self._json({"user_info": {"auth": 0}})
        if a is None:
            return self._json({"user_info": MockHandler.account, "server_info": {}})
        if a == "get_vod_streams":
            extra = [None, {"stream_id": 40 + o, "container_extension": "mp4", "rating": "8,5",
                            "added": time.strftime("%Y-%m-%d %H:%M:%S")},
                     {"stream_id": 41 + o, "name": MockHandler.LONG, "container_extension": "mkv?token=x",
                      "category_id": "99"}] if MockHandler.patchy else []
            return self._json(extra + [
                {"stream_id": 1 + o, "name": "DE - The Movie (2020)", "container_extension": "mkv",
                 "tmdb": "123", "added": "1700000000", "category_id": "5"},
                {"stream_id": 2 + o, "name": "Other: Film?", "year": "2019", "rating": "7.4",
                 "stream_icon": f"http://127.0.0.1:{self.server.server_port}/img/2.png",
                 "container_extension": "mp4", "category_id": "6"},
                {"stream_id": 3 + o, "name": "The Movie (2020)", "container_extension": "mkv",
                 "tmdb": "123", "category_id": "6"},
                {"stream_id": 4 + o, "name": "Broken (2021)", "container_extension": "mp4",
                 "category_id": "6"},
            ][:MockHandler.movie_limit])
        if a == "get_vod_categories":
            return self._json([{"category_id": "5", "category_name": "German"},
                               {"category_id": "6", "category_name": "English"}])
        if a == "get_series_categories":
            return self._json([{"category_id": "7", "category_name": "Shows"}])
        if a == "get_series":
            extra = [{"series_id": 11, "name": "Raw Show", "category_id": "7"}] if MockHandler.patchy else []
            return self._json([{"series_id": 10, "name": "My Show (2018)", "tmdb": "999", "category_id": "7"}] + extra)
        if a == "get_series_info" and q.get("series_id") == "11":
            now = str(int(time.time()))
            return self._json({"episodes": {"2": [
                {"id": str(110 + o), "season": "Staffel 2", "container_extension": "mkv", "added": now},
                "broken", {"id": str(111 + o), "title": "Raw Show S02E05", "container_extension": "mkv"},
                {"id": str(112 + o), "episode_num": "E01", "container_extension": "mkv"}]}})
        if a == "get_series_info":
            return self._json({"episodes": {
                "1": [{"id": str(100 + o), "episode_num": 1, "season": 1, "container_extension": "mkv",
                       "title": "My Show - S01E01 - Pilot",
                       "info": {"duration_secs": 2841, "releasedate": "2018-03-01", "plot": "It starts."}},
                      {"id": str(101 + o), "episode_num": 2, "season": 1, "container_extension": "mkv",
                       "title": "My Show - S01E02", "info": {"duration": "00:44:59"}}],
                "2": [{"id": str(102 + o), "episode_num": 1, "season": 2, "container_extension": "mp4",
                       "info": []}]}})
        return self._json([])

    PLEX_ITEMS = {"1": [{"ratingKey": "501", "title": "The Movie", "year": 2020, "Guid": [{"id": "tmdb://123"}]},
                        {"ratingKey": "502", "title": "Other Film", "year": 2019}],
                  "2": [{"ratingKey": "601", "title": "My Show", "year": 2018, "Guid": [{"id": "tmdb://999"}]}]}

    def _plex(self, method, u):
        """Fake Plex Media Server, just the collection endpoints. True when handled."""
        q = dict(urllib.parse.parse_qsl(u.query))
        if q.get("X-Plex-Token") != "plextok" or not (u.path in ("/", "/status/sessions")
                                                         or u.path.startswith("/library/")):
            return False
        H, p = MockHandler, u.path
        H.plex_calls.append((method, p, q))
        if method == "GET" and p == "/status/sessions":
            meta = [{"Media": [{"Part": [{"file": f}]}]} for f in H.plex_playing]
            return self._json({"MediaContainer": {"size": len(meta), "Metadata": meta}}) or True
        keys = lambda: q["uri"].rsplit("/", 1)[-1].split(",")
        m = re.match(r"/library/sections/(\d+)/all$", p)
        if method == "GET" and p == "/library/sections" and "json" in (self.headers.get("Accept") or ""):
            return self._json({"MediaContainer": {"Directory": [
                {"key": str(i + 1), "title": t, "Location": [{"path": f}]} for i, (t, f) in enumerate(H.plex_folders)]}}) or True
        if method == "GET" and p == "/":
            return self._json({"MediaContainer": {"machineIdentifier": "mach1"}}) or True
        if method == "GET" and m:
            items = H.PLEX_ITEMS.get(m.group(1), [])
            return self._json({"MediaContainer": {"totalSize": len(items), "Metadata": items}}) or True
        if method == "POST" and p == "/library/collections":
            k = str(900 + len(H.colls))
            H.colls[k] = {"title": q["title"], "items": set(keys()), "section": q["sectionId"]}
            return self._json({"MediaContainer": {"Metadata": [{"ratingKey": k}]}}) or True
        m = re.match(r"/library/collections/(\d+)/(children|items)(?:/(\d+))?$", p)
        if m and m.group(1) in H.colls:
            c = H.colls[m.group(1)]
            if method == "GET":
                return self._json({"MediaContainer": {"Metadata": [{"ratingKey": i} for i in sorted(c["items"])]}}) or True
            if method == "PUT":
                c["items"] |= set(keys())
            elif method == "DELETE":
                c["items"].discard(m.group(3))
        elif m:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        m = re.match(r"/library/metadata/(\d+)$", p)
        if m and method == "DELETE":
            H.colls.pop(m.group(1), None)
        elif method == "PUT" and p.endswith("/all") and q.get("id") in H.colls:
            H.colls[q["id"]]["title"] = q.get("title.value")
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()
        return True

    # each title can be found one way only: its TMDB id, Mountarr's folder, its title and year
    JF_ITEMS = [{"Id": "jm1", "Type": "Movie", "Name": "The Movie (Director's Cut)", "ProductionYear": 2021,
                 "Path": "/vod/Movies/Moved by hand/the.movie.mkv", "ProviderIds": {"Tmdb": "123"}},
                {"Id": "jm2", "Type": "Movie", "Name": "A Different Name", "ProductionYear": 2001,
                 "Path": "/vod/Movies/Other Film (2019)/Other Film (2019).mp4", "ProviderIds": {}},
                {"Id": "jm3", "Type": "Movie", "Name": "Unrelated", "ProductionYear": 2001,
                 "Path": "/vod/Movies/Unrelated (2001)/Unrelated (2001).mkv", "ProviderIds": {"Tmdb": "1"}},
                {"Id": "js1", "Type": "Series", "Name": "My Show", "ProductionYear": 2018,
                 "Path": "\\\\nas\\tv\\Show", "ProviderIds": {}}]

    def _status(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()
        return True

    def _jf(self, method, u, body=None):
        """Fake Jellyfin/Emby: users, items, collections and sessions. True when handled."""
        p = u.path
        if not re.match(r"/(Users|Items|Collections|Sessions|System/Info/Public)(/|$)", p):
            return False
        if self.headers.get("Authorization") != 'MediaBrowser Token="jfkey"':  # newer Jellyfin reads only this
            return self._status(401)
        H, q = MockHandler, dict(urllib.parse.parse_qsl(u.query))
        H.jf_calls.append((method, p, q))
        ids = set(filter(None, q.get("Ids", "").split(",")))
        if p == "/System/Info/Public":
            return self._json({"ProductName": H.jf_product}) or True
        if p == "/Users":
            return self._json([{"Id": "u0", "Policy": {"IsAdministrator": False}},
                               {"Id": "u1", "Policy": {"IsAdministrator": True}}]) or True
        if p == "/Sessions":
            return self._json([{"NowPlayingItem": {"Path": f, "MediaSources": [{"Path": f}]}} for f in H.jf_playing]) or True
        if method == "GET" and p == "/Items":
            if "ParentId" in q:  # a collection's titles: listed for a user only
                c = H.jf_colls.get(q["ParentId"])
                items = [{"Id": i} for i in sorted(c["items"])] if c and q.get("userId") == "u1" else []
            elif q.get("IncludeItemTypes") == "BoxSet":
                items = [{"Id": k, "Name": c["Name"], "Type": "BoxSet"} for k, c in H.jf_colls.items()]
            else:
                items = [i for i in H.JF_ITEMS if i["Type"] in q.get("IncludeItemTypes", "").split(",")]
            start, n = int(q.get("StartIndex", 0)), min(int(q.get("Limit", 1000)), 2)  # small pages
            return self._json({"Items": items[start:start + n], "TotalRecordCount": len(items)}) or True
        if method == "POST" and p == "/Collections":
            k = f"bs{len(H.jf_calls)}"
            H.jf_colls[k] = {"Name": q["Name"], "items": ids}
            return self._json({"Id": k}) or True
        m = re.match(r"/(?:Collections|Users/u1/Items|Items)/(\w+)", p)
        if not (m and m.group(1) in H.jf_colls):
            return self._status(404)
        c = H.jf_colls[m.group(1)]
        if p.endswith("/Items") and method in ("POST", "DELETE"):
            c["items"] = c["items"] | ids if method == "POST" else c["items"] - ids
        elif p.startswith("/Users/") and method == "GET":
            return self._json({"Id": m.group(1), "Name": c["Name"], "Type": "BoxSet", "LockedFields": []}) or True
        elif p.startswith("/Items/") and method == "POST":
            c["Name"] = body["Name"]
        elif p.startswith("/Items/") and method == "DELETE":
            del H.jf_colls[m.group(1)]
        return self._status(204)

    pin_ok = False  # fake plex.tv: the user confirmed the PIN
    plex_folders = [("Filme", "/media/Movies"), ("VOD Filme", "/mountarr/vod/Movies"),
                    ("VOD Serien", "/mountarr/vod/TV Shows")]

    def _plex_tv(self, method, u):
        """Fake plex.tv: PIN sign-in and the account's servers. True when handled."""
        H, p = MockHandler, u.path
        if not p.startswith("/api/v2/") or not self.headers.get("X-Plex-Client-Identifier", "").startswith("mountarr-"):
            return False
        if method == "POST" and p == "/api/v2/pins":
            return self._json({"id": 4711, "code": "abcd"}) or True
        if method == "GET" and p == "/api/v2/pins/4711":
            return self._json({"id": 4711, "authToken": "plextok" if H.pin_ok else None}) or True
        if method == "GET" and p == "/api/v2/resources" and self.headers.get("X-Plex-Token") == "plextok":
            port = self.server.server_port
            return self._json([
                {"name": "Friend's server", "provides": "server", "owned": False, "connections": [
                    {"uri": f"http://127.0.0.1:{port}", "local": True}]},
                {"name": "Player", "provides": "client,player", "owned": True, "connections": []},
                {"name": "Home", "provides": "server", "owned": True, "accessToken": "plextok", "connections": [
                    {"uri": "https://203-0-113-9.abc.plex.direct:1", "local": False, "address": "203.0.113.9", "port": 1},
                    {"uri": f"https://127-0-0-1.abc.plex.direct:{port}", "local": True,
                     "address": "127.0.0.1", "port": port},
                    {"uri": "https://relay.example:1", "relay": True}]}]) or True
        return False

    def do_PUT(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path.startswith("/sonarr/"):
            return self._sonarr(u, json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self._plex("PUT", u)

    def do_DELETE(self):
        u = urllib.parse.urlsplit(self.path)
        self._plex("DELETE", u) or self._jf("DELETE", u) or self._status(404)

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        body = json.loads(raw) if raw else None
        if u.path.startswith("/sonarr/"):
            return self._sonarr(u, body)
        if self._plex_tv("POST", u) or self._plex("POST", u) or self._jf("POST", u, body):
            return
        if u.path == "/api/v1/request" and self.headers.get("X-Api-Key") == "seerrkey":
            MockHandler.seerr_requests.append(body)
            return self._json({"id": 1}, 201)
        MockHandler.posts.append((self.path, self.headers.get("X-Emby-Token"), body))
        self._status(204)

    def do_HEAD(self):
        self._handle(True)

    def do_GET(self):
        self._handle(False)

    def _handle(self, head):
        u = urllib.parse.urlsplit(self.path)
        MockHandler.requests.append((self.command, u.path, self.headers.get("Range")))
        if u.path.startswith("/img/"):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(PNG)))
            self.end_headers()
            if not head:
                self.wfile.write(PNG)
            return
        if self.command == "GET" and self._plex_tv("GET", u):
            return
        if self.command == "GET" and u.path != "/library/sections/watchlist/all" and (self._plex("GET", u) or self._jf("GET", u)):
            return
        if u.path == "/library/sections/watchlist/all":  # fake Plex watchlist
            if self.headers.get("X-Plex-Token") != "plextok":
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if int(dict(urllib.parse.parse_qsl(u.query))["X-Plex-Container-Size"]) > 20:  # like plex.tv
                return self._json({}, 400)
            return self._json({"MediaContainer": {"totalSize": 2, "Metadata": [
                {"type": "movie", "title": "Something Else", "year": 2019, "ratingKey": "a1"},
                {"type": "show", "title": "My Show", "year": 2018, "ratingKey": "b2",
                 "Guid": [{"id": "imdb://tt1"}, {"id": "tmdb://999"}]}]}})
        if u.path == "/library/metadata/a1":
            return self._json({"MediaContainer": {"Metadata": [{"Guid": [{"id": "tmdb://555"}]}]}})
        if u.path.startswith("/sonarr/api/v3/"):
            return self._sonarr(u, None)
        if u.path.startswith("/api/v1/"):  # fake Seerr
            if self.headers.get("X-Api-Key") != "seerrkey":
                return self._json({"message": "forbidden"}, 403)
            return self._json(MockHandler.seerr.get(u.path[7:], {"id": 1}))
        if u.path == "/users/bob/watchlist":  # fake Trakt list
            if self.headers.get("trakt-api-key") != "cid":
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self._json([{"type": "movie", "movie": {"title": "Other: Film?", "year": 2019, "ids": {"tmdb": None}}}])
        if u.path == "/player_api.php":
            return self._api(dict(urllib.parse.parse_qsl(u.query)))
        while time.time() < MockHandler.stalled_until:
            time.sleep(0.05)
        m = re.match(r"/(movie|series)/user/p%40ss/(\d+)\.\w+$", u.path) or \
            re.match(r"/(movie|series)/user/p@ss/(\d+)\.\w+$", u.path)
        if not m:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        sid = int(m.group(2)) - MockHandler.id_offset
        if sid in MockHandler.broken_ids or sid in MockHandler.busy_ids:
            self.send_response(429 if sid in MockHandler.busy_ids else 503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        size = MockHandler.sizes.get(sid, SIZE)
        if head:
            if MockHandler.head_supported:
                self.send_response(200)
                self.send_header("Content-Length", str(size))
            else:
                self.send_response(405)
                self.send_header("Content-Length", "0")
            self.end_headers()
            return
        rng = self.headers.get("Range")
        s, e = 0, size - 1
        if rng:
            mm = re.match(r"bytes=(\d+)-(\d*)", rng)
            s = int(mm.group(1))
            e = min(int(mm.group(2)), size - 1) if mm.group(2) else size - 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {s}-{e}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(e - s + 1))
        self.end_headers()
        pos = s
        try:
            while pos <= e:
                st = MockHandler.stall_at
                if st is not None and pos <= st < pos + 65536:
                    MockHandler.stall_at = None
                    MockHandler.stalls = getattr(MockHandler, "stalls", 0) + 1
                    time.sleep(MockHandler.stall_seconds)
                    return
                n = min(65536, e - pos + 1)
                self.wfile.write(DATA[pos:pos + n])
                pos += n
                time.sleep(0.001)
        except OSError:
            if MockHandler.stall_on_abort:
                MockHandler.stalled_until = time.time() + MockHandler.stall_on_abort


def start(port=0):
    srv = ThreadingHTTPServer(("127.0.0.1", port), MockHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
