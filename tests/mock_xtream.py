"""Tiny fake Xtream / Dispatcharr server used by the integration tests.

Behaviour switches (class attributes on MockHandler):
  head_supported   - answer HEAD with Content-Length (else 405, forcing the Range fallback)
  broken_ids       - stream ids that always return 503
  busy_ids         - stream ids that return 429 (source at its connection limit)
  stall_on_abort   - after a client aborts a transfer, block all requests for N seconds
                     (mimics Dispatcharr keeping a session hanging)
  id_offset        - added to every stream id (simulates upstream re-creating its VOD entries)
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
    stalled_until = 0.0
    requests = []
    posts = []  # (path, X-Emby-Token, json body) - fake Jellyfin/Emby API

    def log_message(self, *a):
        pass

    def _json(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _api(self, q):
        a, o = q.get("action"), MockHandler.id_offset
        if q.get("username") != "user" or q.get("password") != "p@ss":
            return self._json({"user_info": {"auth": 0}})
        if a == "get_vod_streams":
            return self._json([
                {"stream_id": 1 + o, "name": "DE - The Movie (2020)", "container_extension": "mkv",
                 "tmdb": "123", "added": "1700000000", "category_id": "5"},
                {"stream_id": 2 + o, "name": "Other: Film?", "year": "2019", "rating": "7.4",
                 "stream_icon": f"http://127.0.0.1:{self.server.server_port}/img/2.png",
                 "container_extension": "mp4", "category_id": "6"},
                {"stream_id": 3 + o, "name": "The Movie (2020)", "container_extension": "mkv",
                 "tmdb": "123", "category_id": "6"},
                {"stream_id": 4 + o, "name": "Broken (2021)", "container_extension": "mp4",
                 "category_id": "6"},
            ])
        if a == "get_vod_categories":
            return self._json([{"category_id": "5", "category_name": "German"},
                               {"category_id": "6", "category_name": "English"}])
        if a == "get_series_categories":
            return self._json([{"category_id": "7", "category_name": "Shows"}])
        if a == "get_series":
            return self._json([{"series_id": 10, "name": "My Show (2018)", "tmdb": "999", "category_id": "7"}])
        if a == "get_series_info":
            return self._json({"episodes": {
                "1": [{"id": str(100 + o), "episode_num": 1, "season": 1, "container_extension": "mkv"},
                      {"id": str(101 + o), "episode_num": 2, "season": 1, "container_extension": "mkv"}],
                "2": [{"id": str(102 + o), "episode_num": 1, "season": 2, "container_extension": "mp4"}]}})
        return self._json([])

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        MockHandler.posts.append((self.path, self.headers.get("X-Emby-Token"), json.loads(raw) if raw else None))
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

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
        if u.path == "/library/sections/watchlist/all":  # fake Plex watchlist
            if self.headers.get("X-Plex-Token") != "plextok":
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self._json({"MediaContainer": {"totalSize": 2, "Metadata": [
                {"type": "movie", "title": "Something Else", "year": 2019, "ratingKey": "a1"},
                {"type": "show", "title": "My Show", "year": 2018, "ratingKey": "b2",
                 "Guid": [{"id": "imdb://tt1"}, {"id": "tmdb://999"}]}]}})
        if u.path == "/library/metadata/a1":
            return self._json({"MediaContainer": {"Metadata": [{"Guid": [{"id": "tmdb://555"}]}]}})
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
        if head:
            if MockHandler.head_supported:
                self.send_response(200)
                self.send_header("Content-Length", str(SIZE))
            else:
                self.send_response(405)
                self.send_header("Content-Length", "0")
            self.end_headers()
            return
        rng = self.headers.get("Range")
        s, e = 0, SIZE - 1
        if rng:
            mm = re.match(r"bytes=(\d+)-(\d*)", rng)
            s = int(mm.group(1))
            e = min(int(mm.group(2)), SIZE - 1) if mm.group(2) else SIZE - 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {s}-{e}/{SIZE}")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(e - s + 1))
        self.end_headers()
        pos = s
        try:
            while pos <= e:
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
