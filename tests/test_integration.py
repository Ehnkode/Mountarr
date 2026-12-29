"""End-to-end tests: real app process against the fake Xtream server. Run: python -m unittest -v"""
import contextlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
import mock_xtream  # noqa: E402

APP = os.path.join(os.path.dirname(__file__), "..", "app", "main.py")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


AUTH = {"Authorization": "Basic " + __import__("base64").b64encode(b"admin:test-pw").decode()}
NOAUTH = {"Authorization": ""}


def get(url, headers=None, timeout=20):
    req = urllib.request.Request(url, headers={**AUTH, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, dict(r.headers), r.read()


class AppCase(unittest.TestCase):
    env = {}

    def setUp(self):
        H = mock_xtream.MockHandler
        H.head_supported, H.broken_ids, H.stall_on_abort, H.id_offset = False, set(), 0, 0
        H.busy_ids, H.sizes = set(), {}
        H.stalled_until, H.requests, H.posts = 0.0, [], []
        H.colls, H.plex_calls, H.jf_colls, H.jf_calls = {}, [], {}, []
        H.patchy, H.movie_limit, H.stall_at, H.stalls = False, None, None, 0
        H.account = dict(mock_xtream.MockHandler.account, status="Active", active_cons="0")
        self.mock = mock_xtream.start()
        self.data = tempfile.mkdtemp()
        self.start_app()

    def start_app(self, **extra):
        self.port = free_port()
        env = dict(os.environ, XTREAM_URL=f"http://127.0.0.1:{self.mock.server_port}",
                   XTREAM_USER="user", XTREAM_PASS="p@ss", PORT=str(self.port),
                   DATA_DIR=self.data, PROBE_DELAY_SECONDS="0", SERIES_INFO_DELAY_SECONDS="0",
                   CONNECTION_LIMIT="3", PROBE_WORKERS="2", CHUNK_MB="1",
                   NAME_STRIP_REGEX=r"^(?:DE|EN)\s*-\s*", UPDATE_CHECK="false", BUILTIN_MOUNT="false",
                   UI_PASSWORD="test-pw")
        env.update(self.env)
        env.update(extra)
        self.proc = subprocess.Popen([sys.executable, "-s", "-E", APP], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.base = f"http://127.0.0.1:{self.port}"
        for _ in range(100):
            try:
                get(self.base + "/healthz", timeout=1)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("app did not start")

    def stop_app(self):
        self.proc.terminate()
        self.proc.wait(10)

    def tearDown(self):
        self.stop_app()
        self.mock.shutdown()
        shutil.rmtree(self.data, ignore_errors=True)

    def url(self, path=""):
        return self.base + "/" + path

    def status(self):
        return json.loads(get(self.url("_status"))[2])

    def wait_sizes(self, n, timeout=45):
        end = time.time() + timeout
        while time.time() < end:
            st = self.status()
            if st["files_with_size"] >= n and st["files_visible"] >= n:
                return st
            time.sleep(0.3)
        self.fail(f"timeout waiting for {n} sizes: {self.status()}")


class TestCatalog(AppCase):
    def test_tree_naming_and_sizes(self):
        st = self.wait_sizes(6)  # 3 good movies + 3 episodes, 1 broken movie
        self.assertEqual(st["movies"], 4)
        root = get(self.url())[2].decode()
        self.assertIn('href="Movies/"', root)
        self.assertIn('href="TV%20Shows/"', root)
        movies = get(self.url("Movies/"))[2].decode()
        self.assertIn("The%20Movie%20%282020%29%20%7Btmdb-123%7D/", movies)  # prefix stripped, tmdb tag
        self.assertIn("Other%20Film%20%282019%29/", movies)                 # bad chars removed
        folder = get(self.url("Movies/The%20Movie%20(2020)%20%7Btmdb-123%7D/"))[2].decode()
        self.assertIn("The%20Movie%20%282020%29.mkv", folder)               # oldest id: plain name
        self.assertIn("The%20Movie%20%282020%29%20-%20m3.mkv", folder)      # duplicate: suffixed
        season = get(self.url("TV%20Shows/My%20Show%20(2018)%20%7Btmdb-999%7D/Season%2001/"))[2].decode()
        self.assertIn("My%20Show%20%282018%29%20-%20s01e02.mkv", season)

    def test_head_reports_real_size(self):
        self.wait_sizes(6)
        req = urllib.request.Request(self.url("Movies/Other%20Film%20(2019)/Other%20Film%20(2019).mp4"), method="HEAD")
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.headers["Content-Length"], str(mock_xtream.SIZE))
            self.assertEqual(r.headers["Accept-Ranges"], "bytes")

    def test_broken_title_is_skipped_not_blocking(self):
        mock_xtream.MockHandler.broken_ids = {4}
        st = self.wait_sizes(6)
        self.assertGreaterEqual(st["files_failed"], 1)
        self.assertEqual(st["last_error"], "")
        self.assertNotIn("Broken", get(self.url("Movies/"))[2].decode())


class TestStreaming(AppCase):
    F = "Movies/Other%20Film%20(2019)/Other%20Film%20(2019).mp4"

    def test_ranges(self):
        self.wait_sizes(6)
        D = mock_xtream.DATA
        code, h, body = get(self.url(self.F), {"Range": "bytes=1000-2999999"})
        self.assertEqual(code, 206)
        self.assertEqual(body, D[1000:3000000])  # spans several 1 MB upstream pieces
        self.assertEqual(h["Content-Range"], f"bytes 1000-2999999/{mock_xtream.SIZE}")
        code, h, body = get(self.url(self.F), {"Range": "bytes=-500"})
        self.assertEqual(body, D[mock_xtream.SIZE - 500:mock_xtream.SIZE])
        with self.assertRaises(urllib.error.HTTPError) as cm:
            get(self.url(self.F), {"Range": f"bytes={mock_xtream.SIZE}-"})
        self.assertEqual(cm.exception.code, 416)
        # every upstream request was a closed range
        for method, path, rng in mock_xtream.MockHandler.requests:
            if method == "GET" and "/movie/" in path:
                self.assertRegex(rng or "", r"^bytes=\d+-\d+$")

    def test_aborted_read_does_not_stall_next(self):
        """Upstream hangs 20 s after an aborted transfer; chunked reads must avoid triggering it."""
        self.wait_sizes(6)
        mock_xtream.MockHandler.stall_on_abort = 20
        s = socket.create_connection(("127.0.0.1", self.port))
        s.sendall(f"GET /{self.F} HTTP/1.1\r\nHost: x\r\nRange: bytes=0-\r\n\r\n".encode())
        s.recv(65536)
        s.close()  # client aborts mid-transfer
        time.sleep(0.5)
        t = time.time()
        code, _, body = get(self.url(self.F), {"Range": "bytes=15000000-15999999"}, timeout=15)
        self.assertEqual(code, 206)
        self.assertEqual(len(body), 1_000_000)
        self.assertLess(time.time() - t, 5)

    def test_stalled_source_is_reopened_on_the_same_slot(self):
        self.stop_app()
        self.start_app(STALL_TIMEOUT_SECONDS="3", HEADER_CACHE_GB="0", CONNECTION_LIMIT="1")
        self.wait_sizes(4)
        H = mock_xtream.MockHandler
        H.stall_at, H.requests = 300_000, []
        t = time.time()
        st, _, body = get(self.url(urllib.parse.quote("Movies/Other Film (2019)/Other Film (2019).mp4")),
                          {"Range": "bytes=0-2999999"}, timeout=60)
        self.assertEqual((st, len(body)), (206, 3_000_000))
        self.assertEqual(body, mock_xtream.DATA[:3_000_000])
        self.assertEqual(H.stalls, 1)
        self.assertLess(time.time() - t, 15)  # 3 s noticed + 1 s pause, not 30 s
        self.assertLessEqual(self.status()["active_streams"], 1)

    def test_two_readers_of_one_file(self):
        """Playback plus a second reader of the same file (Jellyfin subtitle extraction) both run
        through while a connection is free, instead of cutting each other off."""
        self.stop_app()
        self.start_app(HEADER_CACHE_GB="0")  # both reads go to the source
        self.wait_sizes(6)
        D, out = mock_xtream.DATA, {}

        def read(name, start):
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            s.settimeout(15)
            s.connect(("127.0.0.1", self.port))
            s.sendall(f"GET /{self.F} HTTP/1.1\r\nHost: x\r\nRange: bytes={start}-{start + 5_999_999}\r\n\r\n".encode())
            buf = b""
            try:
                while True:
                    d = s.recv(65536)
                    if not d:
                        break
                    buf += d
                    time.sleep(0.03)  # a player reads slower than the source delivers
            except OSError:
                pass
            s.close()
            out[name] = buf.split(b"\r\n\r\n", 1)[-1]

        a = threading.Thread(target=read, args=("a", 0))
        b = threading.Thread(target=read, args=("b", 10_000_000))
        a.start()
        time.sleep(0.3)
        b.start()
        a.join(30)
        b.join(30)
        self.assertEqual(out.get("a"), D[0:6_000_000])
        self.assertEqual(out.get("b"), D[10_000_000:16_000_000])

    def test_header_read_fetches_little(self):
        """A scanner reading only the file header must not pull a full piece from upstream."""
        self.stop_app()
        self.start_app(CHUNK_MB="8", HEADER_CACHE_GB="0")
        self.wait_sizes(6)
        mock_xtream.MockHandler.requests = []
        s = socket.create_connection(("127.0.0.1", self.port))
        s.sendall(f"GET /{self.F} HTTP/1.1\r\nHost: x\r\nRange: bytes=0-\r\n\r\n".encode())
        s.recv(65536)
        s.close()
        time.sleep(1)
        ranges = [rng for m, p, rng in mock_xtream.MockHandler.requests if m == "GET" and "/movie/" in p]
        self.assertEqual(ranges[0], "bytes=0-524287")
        fetched = sum(int(r.split("-")[1]) - int(r.split("=")[1].split("-")[0]) + 1 for r in ranges)
        self.assertLessEqual(fetched, 3 * 524288)
        # a long read still works and grows the pieces
        code, _, body = get(self.url(self.F), {"Range": "bytes=0-9999999"})
        self.assertEqual(body, mock_xtream.DATA[:10_000_000])

    def test_header_cache(self):
        """Media analysis reads start and end from the source once, a rescan not at all."""
        self.wait_sizes(6)
        H, D, N = mock_xtream.MockHandler, mock_xtream.DATA, mock_xtream.SIZE

        def movie_gets():  # requests for this file only (prefetch loads the next ones)
            return [r for m, p, r in H.requests if m == "GET" and p.endswith("/2.mp4")]

        H.requests = []
        for _ in range(2):
            self.assertEqual(get(self.url(self.F), {"Range": "bytes=0-99999"})[2], D[:100000])
            self.assertEqual(get(self.url(self.F), {"Range": f"bytes={N - 50000}-"})[2], D[N - 50000:N])
        # the start came with the size lookup, only the end is fetched
        self.assertEqual(movie_gets(), [f"bytes={N - 2097152}-{N - 1}"])
        # a scanner reading further from the end grows the end part once
        H.requests = []
        for _ in range(2):
            self.assertEqual(get(self.url(self.F), {"Range": f"bytes={N - 6000000}-"})[2], D[N - 6000000:N])
        first = (N - 6000000) // 1048576 * 1048576
        self.assertEqual(movie_gets(), [f"bytes={first}-{N - 1}"])
        # a read past the cached start continues from the source
        self.assertEqual(get(self.url(self.F), {"Range": "bytes=4000000-6999999"})[2], D[4000000:7000000])
        # the cache survives a restart
        self.stop_app()
        self.start_app()
        self.wait_sizes(6)
        time.sleep(0.5)
        H.requests = []
        self.assertEqual(get(self.url(self.F), {"Range": "bytes=0-99999"})[2], D[:100000])
        self.assertEqual(movie_gets(), [])
        hc = self.status()["header_cache"]
        self.assertTrue(hc["enabled"])
        self.assertGreaterEqual(hc["files"], 2)

    def test_auth_token(self):
        self.stop_app()
        self.start_app(AUTH_TOKEN="s3cret")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            get(self.url("_status"))
        self.assertEqual(cm.exception.code, 401)
        self.assertEqual(get(self.url("s3cret/_status"))[0], 200)
        self.assertEqual(get(self.url("healthz"))[0], 200)


class TestSizeChange(AppCase):
    F = "Movies/Other%20Film%20(2019)/Other%20Film%20(2019).mp4"

    def head_size(self):
        req = urllib.request.Request(self.url(self.F), method="HEAD")
        with urllib.request.urlopen(req, timeout=10) as r:
            return int(r.headers["Content-Length"])

    def test_replaced_file_gets_new_size(self):
        self.wait_sizes(6)
        self.assertEqual(self.head_size(), mock_xtream.SIZE)
        mock_xtream.MockHandler.sizes = {2: mock_xtream.SIZE - 3_000_000}  # the source swapped the file
        get(self.url(self.F), {"Range": "bytes=5000000-5999999"})  # past the cached start
        self.assertEqual(self.head_size(), mock_xtream.SIZE - 3_000_000)

    def test_healthz_without_mount(self):
        self.assertEqual(get(self.url("healthz"))[0], 200)


class TestResilience(AppCase):
    def test_upstream_down_marks_nothing_failed(self):
        self.mock.shutdown()
        self.mock.server_close()
        time.sleep(3)
        st = self.status()
        self.assertEqual(st["files_failed"], 0)

    def test_busy_source_is_not_a_failed_title(self):
        mock_xtream.MockHandler.busy_ids = {4}
        logs = lambda: " ".join(l["t"] for l in json.loads(get(self.url("api/logs"))[2])["lines"])
        end = time.time() + 30
        while time.time() < end and "Source busy (HTTP 429)" not in logs():
            time.sleep(0.3)
        self.assertIn("Source busy (HTTP 429)", logs())
        st = self.status()
        self.assertEqual(st["files_failed"], 0)
        self.assertGreaterEqual(st["files_waiting"], 1)  # still queued, tried again later

    def test_failures_survive_restart(self):
        mock_xtream.MockHandler.broken_ids = {4}
        self.wait_sizes(6)
        end = time.time() + 30
        while time.time() < end and self.status()["files_failed"] < 1:
            time.sleep(0.3)
        self.stop_app()
        mock_xtream.MockHandler.requests = []
        self.start_app()
        self.wait_sizes(6)
        time.sleep(2)
        st = self.status()
        self.assertEqual((st["files_failed"], st["files_waiting"]), (1, 0))
        # the dead link is not asked for again right after the restart
        self.assertFalse([p for m, p, r in mock_xtream.MockHandler.requests if p.endswith("/4.mp4")])

    def test_sizes_survive_id_change(self):
        self.wait_sizes(6)
        self.stop_app()  # saves state
        mock_xtream.MockHandler.id_offset = 1000  # upstream re-created all entries
        mock_xtream.MockHandler.broken_ids = {1, 2, 3, 4}  # new ids cannot be probed
        self.start_app()
        time.sleep(3)
        st = self.status()
        self.assertGreaterEqual(st["files_visible"], 5)  # known via path alias, no re-probe needed


def post(url, body, headers=None):
    h = {"Content-Type": "application/json", **AUTH}
    h.update(headers or {})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


class TestWebUI(AppCase):
    def api(self, name, body=None):
        if body is None:
            return json.loads(get(self.url("api/" + name))[2])
        return post(self.url("api/" + name), body)

    def wait_for(self, cond, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return
            time.sleep(0.5)
        self.fail("condition not met: " + json.dumps(self.status()))

    def movies_listing(self):
        return get(self.url("Movies/"))[2].decode()

    def test_ui_served(self):
        code, h, body = get(self.url("ui"))
        self.assertEqual(code, 200)
        self.assertIn(b"Mountarr", body)
        for tag, inner in re.findall(r"<label([^>]*)>(.*?)</label>", body.decode(), re.S):
            if "<button" in inner:  # without for= a click on the label goes to the button, not to the switch
                self.assertIn("for=", tag)
        self.assertIn("svg", get(self.url("ui/logo.svg"))[1]["Content-Type"])

    def test_posters_and_sorting(self):
        self.wait_sizes(6)
        d = self.api("titles?kind=movie&sort=rating")
        top = d["items"][0]
        self.assertEqual((top["title"], top["year"], top["rating"]), ("Other Film", "2019", 7.4))
        self.assertTrue(top["poster"].startswith("api/poster/movie/"))
        code, h, body = get(self.url(top["poster"]))
        self.assertEqual((code, h["Content-Type"]), (200, "image/png"))
        self.assertEqual(body, mock_xtream.PNG)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            get(self.url("api/poster/movie/999"))
        self.assertEqual(cm.exception.code, 404)

    def test_failed_filter_and_retry(self):
        mock_xtream.MockHandler.broken_ids = {4}
        self.wait_sizes(6)
        self.wait_for(lambda: self.status()["files_failed"] >= 1)
        st = self.status()
        self.assertEqual(st["files_waiting"], 0)
        self.assertIsNotNone(st["next_retry_in"])
        failed = self.api("titles?kind=movie&filter=failed")["items"]
        self.assertEqual([t["title"] for t in failed], ["Broken"])
        self.assertEqual(failed[0]["failed"], 1)
        mock_xtream.MockHandler.broken_ids = set()
        r = self.api("titles", {"key": failed[0]["key"], "action": "retry"})
        self.assertEqual(r["retrying"], 1)
        self.wait_for(lambda: "Broken" in self.movies_listing())
        self.assertEqual(self.status()["files_failed"], 0)

    def test_logs_hide_credentials(self):
        self.wait_sizes(6)
        lines = [l["t"] for l in self.api("logs")["lines"]]
        self.assertTrue(any("listening" in l for l in lines))
        self.assertFalse(any("p@ss" in l for l in lines))
        last = self.api("logs")["lines"][-1]["n"]
        self.assertEqual(self.api(f"logs?after={last}")["lines"], [])

    def test_debug_log_keeps_reads_and_errors(self):
        """With the detailed log, a media server's pass over the folders (listings, HEAD checks) and the web
        UI's own polling are counted, not logged one by one. File reads and errors keep their own line."""
        self.wait_sizes(6)
        self.api("settings", {"debug": True})
        path = re.search(r'href="([^"]+/)"', self.movies_listing()).group(1)
        name = re.search(r'href="([^"/]+)"', get(self.url("Movies/" + path))[2].decode()).group(1)
        urllib.request.urlopen(urllib.request.Request(self.url(f"Movies/{path}{name}"), method="HEAD"), timeout=10)
        get(self.url(f"Movies/{path}{name}"), {"Range": "bytes=0-9"})
        with self.assertRaises(urllib.error.HTTPError):
            get(self.url("Movies/nope/"))
        self.api("status")
        http = [l["t"] for l in self.api("logs")["lines"] if "[http]" in l["t"]]
        self.assertEqual(len(http), 2, http)
        self.assertIn('"GET /Movies/' + path + name, http[0])
        self.assertIn('"GET /Movies/nope/ HTTP/1.1" 404', http[1])

    def test_bulk_categories(self):
        self.wait_sizes(6)
        self.api("categories", {"kind": "movie", "ids": ["5", "6"], "on": False})
        self.assertTrue(all(not c["on"] for c in self.api("categories")["movie"]))
        self.wait_for(lambda: self.status()["files_visible"] == 3)  # only the 3 episodes remain

    def test_categories_have_names_and_toggle(self):
        self.wait_sizes(6)
        cats = self.api("categories")
        names = {c["name"]: c for c in cats["movie"]}
        self.assertEqual(set(names), {"German", "English"})
        self.assertTrue(all(c["on"] for c in cats["movie"]))
        self.api("categories", {"kind": "movie", "id": "6", "on": False})  # switch "English" off
        self.wait_for(lambda: "Other%20Film" not in self.movies_listing())
        self.assertIn("The%20Movie", self.movies_listing())  # German copy stays

    def test_selected_mode_and_title_picks(self):
        self.wait_sizes(6)
        self.api("settings", {"mode": "selected"})
        self.wait_for(lambda: self.status()["files_visible"] == 0)
        titles = self.api("titles?kind=movie&q=other")
        self.assertEqual(titles["total"], 1)
        key = titles["items"][0]["key"]
        self.assertFalse(titles["items"][0]["visible"])
        self.api("titles", {"key": key, "action": "include"})
        self.wait_for(lambda: "Other%20Film" in self.movies_listing())
        self.assertNotIn("The%20Movie", self.movies_listing())
        picked = self.api("titles?kind=movie&filter=picked")
        self.assertEqual([t["picked"] for t in picked["items"]], ["include"])
        # exclusion in "all" mode
        self.api("settings", {"mode": "all"})
        self.api("titles", {"key": key, "action": "exclude"})
        self.wait_for(lambda: "Other%20Film" not in self.movies_listing() and "The%20Movie" in self.movies_listing())

    def test_leave_out_by_name(self):
        self.wait_sizes(6)
        self.assertEqual(self.api("name_rule?regex=other")["count"], 1)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.api("name_rule?regex=%5B")
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError):
            self.api("settings", {"exclude_title_regex": "["})
        self.api("settings", {"exclude_title_regex": "other"})
        self.wait_for(lambda: "Other%20Film" not in self.movies_listing())
        self.assertIn("The%20Movie", self.movies_listing())
        self.assertEqual(self.api("categories")["name_rule"], {"regex": "other", "mark": False})
        self.api("settings", {"exclude_title_mark": True})
        self.wait_for(lambda: "edition-Other" in self.movies_listing())

    def test_marked_category(self):
        self.wait_sizes(6)
        cat = self.api("categories")["movie"][0]
        self.assertEqual(cat["mark"], "")
        for mark in ("CAM", "Kino"):
            self.api("categories", {"kind": "movie", "id": cat["id"], "mark": mark})
            self.wait_for(lambda: f"edition-{mark}" in self.movies_listing())
            self.assertEqual(next(c["mark"] for c in self.api("categories")["movie"] if c["id"] == cat["id"]), mark)
        self.api("categories", {"kind": "movie", "id": cat["id"], "mark": ""})
        self.wait_for(lambda: "edition-" not in self.movies_listing())

    def test_exclude_in_selected_mode(self):
        self.wait_sizes(6)
        self.api("settings", {"mode": "selected"})
        self.api("categories", {"kind": "movie", "ids": [c["id"] for c in self.api("categories")["movie"]], "on": True})
        self.wait_for(lambda: "Other%20Film" in self.movies_listing())
        self.assertFalse(self.api("titles", {"key": "m:other film (2019)", "action": "exclude"})["visible"])
        self.wait_for(lambda: "Other%20Film" not in self.movies_listing())
        self.assertIn("The%20Movie", self.movies_listing())
        self.assertTrue(self.api("titles", {"key": "m:other film (2019)", "action": "reset"})["visible"])

    def test_merge_versions(self):
        self.wait_sizes(6)
        r = self.api("settings", {"merge_versions": True})
        self.assertTrue(r["warnings"])
        folder = "Movies/The%20Movie%20(2020)%20%7Btmdb-123%7D/"
        self.wait_for(lambda: "Version%203" in get(self.url(folder))[2].decode())
        listing = get(self.url(folder))[2].decode()
        self.assertIn("The%20Movie%20%282020%29.mkv", listing)
        self.assertIn("The%20Movie%20%282020%29%20-%20Version%203.mkv", listing)

    def test_watchlist(self):
        self.wait_sizes(6)
        self.stop_app()
        mock = f"http://127.0.0.1:{self.mock.server_port}"
        self.start_app(WATCHLIST_PLEX_API=mock, TRAKT_API=mock, PLEX_TOKEN="plextok", WATCHLIST_PLEX="true",
                       TRAKT_CLIENT_ID="cid", TRAKT_LIST="https://trakt.tv/users/bob/watchlist")
        self.api("settings", {"mode": "selected"})
        self.wait_for(lambda: "The%20Movie" not in self.movies_listing())
        self.wait_for(lambda: "Other%20Film" in self.movies_listing())
        self.assertNotIn("Broken", self.movies_listing())
        self.assertIn("My%20Show", get(self.url("TV%20Shows/"))[2].decode())  # matched by TMDB id
        wl = self.api("settings")["_readonly"]["watchlist"]
        self.assertEqual(wl["count"], {"plex": 2, "trakt": 1})
        self.assertEqual(self.api("settings")["trakt_client_id"], "********")
        # a token Plex refuses keeps what was there and says why
        self.api("settings", {"plex_token": "wrong"})
        self.wait_for(lambda: self.api("settings")["_readonly"]["watchlist"]["count"].get("plex") == "token not accepted")
        self.assertIn("Other%20Film", self.movies_listing())

    def test_seerr(self):
        """A watchlist title the source doesn't have is requested once, also across restarts."""
        H = mock_xtream.MockHandler
        H.seerr, H.seerr_requests = {"/movie/555": {"releaseDate": "2019-05-01"}}, []
        self.wait_sizes(6)
        mock = f"http://127.0.0.1:{self.mock.server_port}"
        self.stop_app()
        env = dict(WATCHLIST_PLEX_API=mock, PLEX_TOKEN="plextok", WATCHLIST_PLEX="true")
        self.start_app(**env)

        def info():
            return self.api("settings")["_readonly"]["seerr"]
        self.assertFalse(info()["on"])  # off unless switched on
        self.wait_for(lambda: self.api("settings")["_readonly"]["watchlist"]["count"])
        self.api("settings", {"seerr_enabled": True, "seerr_url": mock + "/", "seerr_api_key": "wrong"})
        self.wait_for(lambda: info()["status"] == "API key not accepted")
        self.api("settings", {"seerr_api_key": "seerrkey"})
        self.wait_for(lambda: info()["status"] == "connected" and info()["items"])
        self.assertEqual([(r["title"], r["state"]) for r in info()["items"]], [("Something Else (2019)", "missing")])
        self.assertEqual(self.api("settings")["seerr_api_key"], "********")
        with self.assertRaises(urllib.error.HTTPError):  # the key doesn't go to another address
            self.api("settings", {"seerr_url": "http://evil.example"})
        for _ in range(2):  # eleven days later, and once more
            self.stop_app()
            with contextlib.closing(sqlite3.connect(os.path.join(self.data, "state.db"))) as con, con:
                e = json.loads(con.execute("SELECT value FROM entries WHERE key = 'movie:555'").fetchone()[0])
                e["since"] -= 11 * 86400
                con.execute("UPDATE entries SET value = ? WHERE key = 'movie:555'", (json.dumps(e),))
            self.start_app(**env)
            self.wait_for(lambda: self.api("settings")["_readonly"]["watchlist"]["count"])
            self.api("action", {"action": "seerr"})
            self.wait_for(lambda: info()["status"] == "connected")
            self.assertEqual(info()["requested"], 1)
            H.seerr["/movie/555"]["mediaInfo"] = {"status": 3, "requests": [{"status": 2}]}
        self.assertEqual(self.api("seerr?limit=60")["items"][0]["id"], "movie:555")
        H.seerr["/movie/555"].pop("mediaInfo")  # deleted in Seerr: off the list, not requested again
        self.api("action", {"action": "seerr"})
        self.wait_for(lambda: info()["ignored"] == 1 and not info()["requested"])
        self.assertEqual(H.seerr_requests, [{"mediaType": "movie", "mediaId": 555}])
        self.api("action", {"action": "seerr_restore"})
        self.wait_for(lambda: len(H.seerr_requests) == 2)
        self.api("action", {"action": "seerr_remove", "id": "movie:555"})
        self.assertEqual(info()["ignored"], 1)

    def test_request_an_episode_in_sonarr(self):
        """The button next to an unreachable episode in the series window."""
        H, key = mock_xtream.MockHandler, "s:my show (2018)"
        self.stop_app()
        shutil.rmtree(self.data)
        os.mkdir(self.data)
        H.broken_ids, H.sonarr = {101}, []
        self.start_app()

        def title():
            return self.api("title?kind=series&key=" + urllib.parse.quote(key))
        self.wait_for(lambda: any(s["series_info_loaded"] and s["files_failed"] for s in [self.status()]))
        self.wait_for(lambda: "unreachable" in [x["state"] for x in title()["eps"]])
        self.assertFalse(title()["sonarr"])
        url = f"http://127.0.0.1:{self.mock.server_port}/sonarr"
        self.api("settings", {"sonarr_url": url, "sonarr_api_key": "wrong"})
        self.assertIn("key", self.api("action", {"action": "request_episode", "key": key, "s": 1, "e": 2})["note"])
        self.api("settings", {"sonarr_api_key": "sonarrkey", "sonarr_profile": "4"})
        self.assertEqual(self.api("sonarr")["folders"], ["/tv"])
        self.assertEqual(self.api("settings")["sonarr_api_key"], "********")
        self.assertEqual(self.api("action", {"action": "request_episode", "key": key, "s": 1, "e": 2})["note"], "sent to the download client")
        self.assertEqual([(m, p) for m, p, _ in H.sonarr], [("POST", "/series"), ("PUT", "/episode/monitor"), ("POST", "/command")])
        self.assertEqual((H.sonarr[0][2]["qualityProfileId"], H.sonarr[2][2]["episodeIds"]), (4, [2]))
        self.assertEqual((title()["sonarr"], title()["requests"]), (True, {"1:2": {"state": "requested", "note": "sent to the download client"}}))
        self.wait_for(lambda: self.api("seerr")["sonarr_status"] == "connected")
        self.assertEqual(self.api("seerr")["items"][0]["what"], "Season 1, episode 2")

    def test_plex_signin(self):
        """Sign in with Plex: PIN, own servers only, a working address, the mount path from the libraries."""
        H = mock_xtream.MockHandler
        self.addCleanup(setattr, H, "pin_ok", False)
        self.stop_app()
        self.start_app(PLEX_TV_API=f"http://127.0.0.1:{self.mock.server_port}")
        pin = self.api("plex_signin", {})
        self.assertIn("app.plex.tv/auth#?", pin["url"])
        self.assertIn("code=abcd", pin["url"])
        self.assertEqual(self.api("plex_signin_check", {"id": pin["id"]}), {"done": False})
        H.pin_ok = True
        r = self.api("plex_signin_check", {"id": pin["id"]})
        self.assertTrue(r["done"])
        self.assertEqual([s["name"] for s in r["servers"]], ["Home"])  # not a friend's server, not a player
        home = r["servers"][0]
        local = f"http://127.0.0.1:{self.mock.server_port}"
        self.assertEqual(home["uris"][0], {"uri": local, "local": True, "ok": True})
        self.assertFalse(any(u["ok"] for u in home["uris"][1:]))
        self.assertNotIn("relay", json.dumps(r))
        self.assertNotIn("plextok", json.dumps(r))  # the token stays on the server
        self.assertEqual((home["path"], home["libraries"]), ("/mountarr/vod", ["VOD Filme", "VOD Serien"]))
        # the token only goes to an address plex.tv listed
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.api("plex_signin_use", {"id": pin["id"], "server": 0, "uri": "http://evil.example", "path": "/x"})
        self.assertEqual(e.exception.code, 400)
        self.api("plex_signin_use", {"id": pin["id"], "server": 0, "uri": local, "path": home["path"]})
        d = self.api("settings")
        self.assertEqual((d["plex_url"], d["plex_token"], d["plex_library_path"]), (local, "********", "/mountarr/vod"))
        with open(os.path.join(self.data, "settings.json")) as f:
            self.assertEqual(json.load(f)["plex_token"], "plextok")
        with self.assertRaises(urllib.error.HTTPError):  # used up
            self.api("plex_signin_check", {"id": pin["id"]})

    def test_plex_collections(self):
        self.wait_sizes(6)
        self.stop_app()
        mock = f"http://127.0.0.1:{self.mock.server_port}"
        self.start_app(PLEX_URL=mock, PLEX_TOKEN="plextok", PLEX_LIBRARY_PATH="/x",
                       PLEX_SECTION_MOVIES="1", PLEX_SECTION_SERIES="2")
        H = mock_xtream.MockHandler
        cats = self.api("categories")
        self.assertTrue(cats["plex"])
        self.api("categories", {"kind": "movie", "id": "6", "collection": True})   # English: 2, 3, 4
        self.api("categories", {"kind": "series", "id": "7", "collection": True})  # Shows
        self.wait_for(lambda: len(H.colls) == 2)
        by_title = {c["title"]: c for c in H.colls.values()}
        self.assertEqual(by_title["English"]["items"], {"501", "502"})  # by TMDB id and by title
        self.assertEqual(by_title["English"]["section"], "1")
        self.assertEqual(by_title["Shows"]["items"], {"601"})
        self.assertEqual([c["id"] for c in self.api("categories")["movie"] if c["coll"]], ["6"])
        # a title taken out of the library leaves the collection
        key = self.api("titles?kind=movie&q=other")["items"][0]["key"]
        self.api("titles", {"key": key, "action": "exclude"})
        self.api("action", {"action": "collections"})
        self.wait_for(lambda: by_title["English"]["items"] == {"501"})
        # switched off: only our collection is deleted
        H.colls["1"] = {"title": "Someone else's", "items": {"501"}, "section": "1"}
        self.api("categories", {"kind": "movie", "id": "6", "collection": False})
        self.wait_for(lambda: "English" not in [c["title"] for c in H.colls.values()])
        self.assertIn("1", H.colls)
        self.assertEqual(self.api("settings")["_readonly"]["collections"]["collections"], ["Shows"])

    def test_collection_rename_merge_auto(self):
        self.wait_sizes(6)
        self.stop_app()
        H = mock_xtream.MockHandler
        # a collection made by 1.5 for category 6, kept per category id
        H.colls["950"] = {"title": "English", "items": {"502"}, "section": "1"}
        with open(os.path.join(self.data, "collections.json"), "w") as f:
            json.dump({"movie:6": {"key": "950", "title": "English", "sid": "1"}}, f)
        mock = f"http://127.0.0.1:{self.mock.server_port}"
        self.start_app(PLEX_URL=mock, PLEX_TOKEN="plextok", PLEX_LIBRARY_PATH="/x",
                       PLEX_SECTION_MOVIES="1", PLEX_SECTION_SERIES="2")
        self.api("categories", {"kind": "movie", "ids": ["5", "6"], "collection": True})
        self.api("action", {"action": "collections"})
        self.wait_for(lambda: len(H.colls) == 2)
        self.assertEqual(H.colls["950"]["items"], {"501", "502"})  # carried over, not made again
        rows = {r["id"]: r for r in self.api("settings")["_readonly"]["collections"]["list"]}
        self.assertEqual(rows["movie:c:english"]["source"], "English")
        self.assertFalse(rows["auto:top_movies"]["on"])
        self.assertEqual(rows["auto:top_movies"]["titles"], 1)  # only "Other: Film?" has a rating
        # the same title for both: one collection
        self.api("collections", {"id": "movie:c:german", "title": "Films"})
        self.api("collections", {"id": "movie:c:english", "title": "Films"})
        self.api("action", {"action": "collections"})
        self.wait_for(lambda: [c["title"] for c in H.colls.values()] == ["Films"])
        self.assertEqual(next(iter(H.colls.values()))["items"], {"501", "502"})
        # collections from the source's data
        self.api("collections", {"id": "auto:top_movies", "on": True})
        self.wait_for(lambda: "Top rated" in [c["title"] for c in H.colls.values()])
        top = next(c for c in H.colls.values() if c["title"] == "Top rated")
        self.assertEqual(top["items"], {"502"})
        # switched off on the settings page: both categories leave
        self.api("collections", {"id": "movie:c:english", "on": False})
        self.assertEqual(self.api("settings")["collection_categories"]["movie"], [])
        self.wait_for(lambda: [c["title"] for c in H.colls.values()] == ["Top rated"])

    def test_own_collections(self):
        self.wait_sizes(6)
        self.stop_app()
        H = mock_xtream.MockHandler
        mock = f"http://127.0.0.1:{self.mock.server_port}"
        self.start_app(PLEX_URL=mock, PLEX_TOKEN="plextok", PLEX_LIBRARY_PATH="/x",
                       PLEX_SECTION_MOVIES="1", PLEX_SECTION_SERIES="2")
        cid = self.api("collections", {"create": {"title": "Sunday", "kind": "movie"}})["id"]
        self.assertEqual(cid, "my:1")
        key = self.api("titles?kind=movie&q=other")["items"][0]["key"]
        self.api("collections", {"id": cid, "add": key})
        self.assertEqual(self.api("custom_collections")[cid]["keys"], [key])
        self.wait_for(lambda: [(c["title"], c["items"]) for c in H.colls.values()] == [("Sunday", {"502"})])
        self.api("collections", {"id": cid, "title": "Sunday night"})
        self.api("action", {"action": "collections"})
        self.wait_for(lambda: [c["title"] for c in H.colls.values()] == ["Sunday night"])
        rows = {r["id"]: r for r in self.api("settings")["_readonly"]["collections"]["list"]}
        self.assertTrue(rows[cid]["own"])
        self.assertEqual(rows[cid]["titles"], 1)
        keys = [t["key"] for t in self.api("titles?kind=movie")["items"]]
        self.api("collections", {"id": cid, "keys": keys + keys[:1]})  # a whole selection at once
        self.assertEqual(self.api("custom_collections")[cid]["keys"], keys)
        self.wait_for(lambda: [c["items"] for c in H.colls.values()] == [{"501", "502"}])
        self.api("collections", {"id": cid, "delete": True})
        self.assertEqual(self.api("custom_collections"), {})
        self.wait_for(lambda: not H.colls)

    def test_patchy_source_data(self):
        """A raw provider: broken entries, no names, long names, odd extensions, episodes without numbers."""
        self.stop_app()
        H = mock_xtream.MockHandler
        H.patchy = True
        strm = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, strm, True)
        self.start_app(STRM_ENABLED="true", STRM_DIR=strm, STRM_BASE_URL="direct", STRM_NFO="false",
                       DATA_DIR=tempfile.mkdtemp(dir=self.data))
        self.wait_for(lambda: self.status()["movies"] == 6 and self.status()["series_info_loaded"] == 2)
        self.wait_sizes(11)
        movies = {i["key"]: i for i in self.api("titles?kind=movie&q=zzz&limit=200")["items"]} or \
            {i["key"]: i for i in self.api("titles?kind=movie&limit=200")["items"]}  # search with nameless titles
        self.assertIn("m:unknown", movies)
        self.assertEqual(movies["m:unknown"]["rating"], 8.5)
        self.assertGreater(movies["m:unknown"]["added"], time.time() - 86400)
        long = next(k for k in movies if k.startswith("m:a very long title"))
        path = self.api("title?kind=movie&key=" + urllib.parse.quote(long))["files"][0]["path"]
        self.assertTrue(path.endswith(".mkv"))
        self.assertTrue(all(len(p.encode()) < 255 for p in path.split("/")))
        cats = {r["id"]: r["name"] for r in self.api("categories")["movie"]}
        self.assertEqual((cats["99"], cats[""]), ("Category 99", "No category"))
        d = self.api("title?kind=series&key=" + urllib.parse.quote("s:raw show"))
        self.assertEqual(sorted((e["s"], e["e"]) for e in d["eps"]), [(2, 1), (2, 2), (2, 5)])
        self.assertEqual(d["missing"], {"2": [3, 4]})  # gaps in the numbering of a season
        gaps = self.api("titles?kind=series&filter=gaps")["items"]
        self.assertEqual([(g["key"], g["missing"]) for g in gaps], [("s:raw show", 2)])
        self.wait_for(lambda: sum(len(f) for _, _, f in os.walk(strm)) == 12)  # the unreachable movie too
        # the collection windows of the automatic collections open
        self.api("collections", {"id": "auto:new_movies", "on": True})
        self.api("collections", {"id": "auto:top_movies", "on": True})
        self.api("collections", {"id": "auto:new_episodes", "on": True})
        self.assertIn("m:unknown", [i["key"] for i in self.api("collection?id=auto:new_movies")["items"]])
        self.assertIn("m:unknown", [i["key"] for i in self.api("collection?id=auto:top_movies")["items"]])
        self.assertIn("s:raw show", [i["key"] for i in self.api("collection?id=auto:new_episodes")["items"]])

    def test_title_details_collection_page_and_play(self):
        self.wait_sizes(6)
        key = self.api("titles?kind=movie&q=other")["items"][0]["key"]
        d = self.api(f"title?kind=movie&key={urllib.parse.quote(key)}")
        self.assertEqual(d["title"], "Other Film")
        self.assertTrue(d["visible"])
        self.assertEqual(d["categories"], ["English"])
        f = d["files"][0]
        self.assertEqual((f["size"], f["state"]), (mock_xtream.SIZE, "ready"))
        rel = urllib.parse.quote(f["path"])
        st, h, body = get(self.url("api/play/" + rel), {"Range": "bytes=10-19"})
        self.assertEqual(st, 206)
        self.assertEqual(body, mock_xtream.DATA[10:20])
        with self.assertRaises(urllib.error.HTTPError) as cm:
            get(self.url("api/play/Movies/nope.mkv"))
        self.assertEqual(cm.exception.code, 404)
        # a collection straight from a source category, then its page
        cid = self.api("collections", {"create": {"category": "6", "kind": "movie"}})["id"]
        self.assertEqual(cid, "movie:c:english")
        page = self.api("collections_page")
        row = next(r for r in page["list"] if r["id"] == cid)
        self.assertTrue(row["on"])
        c = self.api("collection?id=" + urllib.parse.quote(cid))
        self.assertIn(key, [i["key"] for i in c["items"]])
        self.assertEqual(c["total"], len(c["items"]))
        self.assertIn(cid, [x["id"] for x in self.api(f"title?kind=movie&key={urllib.parse.quote(key)}")["collections"]])
        # a series: its episodes by season, with the source's names, running times and air dates, each playable
        sk = self.api("titles?kind=series")["items"][0]["key"]
        d = self.api(f"title?kind=series&key={urllib.parse.quote(sk)}")
        self.assertEqual([(e["s"], e["e"], e["title"], e["secs"], e["date"], e["state"]) for e in d["eps"]],
                         [(1, 1, "Pilot", 2841, "2018-03-01", "ready"), (1, 2, "", 2699, "", "ready"),
                          (2, 1, "", 0, "", "ready")])
        self.assertEqual(d["eps"][0]["plot"], "It starts.")
        self.assertNotIn("episodes", d["info"])
        self.assertTrue(d["eps"][2]["path"].endswith("Season 02/My Show (2018) - s02e01.mp4"))
        st, h, body = get(self.url("api/play/" + urllib.parse.quote(d["eps"][2]["path"])), {"Range": "bytes=0-9"})
        self.assertEqual((st, body), (206, mock_xtream.DATA[:10]))

    def test_settings_roundtrip_and_secrets(self):
        s = self.api("settings")
        self.assertEqual(s["password"], "********")
        r = self.api("settings", {"password": "********", "probe_workers": 1, "connection_limit": 4})
        self.assertEqual(r["changed"], ["connection_limit", "probe_workers"])
        self.stop_app()
        self.start_app()
        s = self.api("settings")
        self.assertEqual((s["connection_limit"], s["probe_workers"]), (4, 1))
        with open(os.path.join(self.data, "settings.json")) as f:
            self.assertEqual(json.load(f)["password"], "p@ss")  # placeholder never overwrote it

    def test_post_requires_json(self):
        req = urllib.request.Request(self.url("api/action"), data=b"action=retry_failed", method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded", **AUTH})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertIn(cm.exception.code, (400, 415))


class TestCatalogGuard(AppCase):
    api, wait_for, movies_listing = TestWebUI.api, TestWebUI.wait_for, TestWebUI.movies_listing

    def test_shrunken_catalog_waits_for_confirmation(self):
        H = mock_xtream.MockHandler
        self.wait_sizes(6)
        H.movie_limit = 0  # the source suddenly sends no movies
        self.api("action", {"action": "refresh_catalog"})
        self.wait_for(lambda: self.status()["catalog_hold"])
        st = self.status()
        self.assertEqual(st["catalog_hold"], {"movie": {"before": 4, "now": 0}})
        self.assertEqual(st["movies"], 4)
        self.assertIn(">Other Film (2019)/<", self.movies_listing())
        # the source is back: the next refresh clears the hold by itself
        H.movie_limit = None
        self.api("action", {"action": "refresh_catalog"})
        self.wait_for(lambda: not self.status()["catalog_hold"])
        # smaller again, now confirmed by hand
        H.movie_limit = 0
        self.api("action", {"action": "refresh_catalog"})
        self.wait_for(lambda: self.status()["catalog_hold"])
        self.assertTrue(self.api("action", {"action": "accept_catalog"})["ok"])
        self.wait_for(lambda: self.status()["movies"] == 0 and not self.status()["catalog_hold"])
        self.assertFalse(self.api("action", {"action": "accept_catalog"})["ok"])

    def test_category_changes_and_account(self):
        H = mock_xtream.MockHandler
        self.wait_sizes(6)
        self.assertIsNone(self.status()["category_changes"])  # the first catalog is no change
        self.assertEqual(self.status()["account"]["max"], 2)
        orig = H._api

        def api(handler, q):
            if q.get("action") == "get_vod_categories":
                return handler._json([{"category_id": "5", "category_name": "German"},
                                      {"category_id": "8", "category_name": "Kids"}])
            return orig(handler, q)
        H._api = api
        self.addCleanup(setattr, H, "_api", orig)
        self.api("action", {"action": "refresh_catalog"})
        self.wait_for(lambda: self.status()["category_changes"])
        self.assertEqual(self.status()["category_changes"], {"movie": {"new": ["Kids"], "gone": ["English"]}})
        self.stop_app()  # kept over a restart until seen
        self.start_app()
        self.assertEqual(self.status()["category_changes"], {"movie": {"new": ["Kids"], "gone": ["English"]}})
        self.api("action", {"action": "ack_categories"})
        self.assertIsNone(self.status()["category_changes"])
        # account: expiry and status as the source reports them
        H.account = dict(H.account, status="Expired", active_cons="1")
        acc = self.api("settings")["_readonly"]["account"]
        self.assertEqual((acc["status"], acc["exp"], acc["max"], acc["trial"]), ("Active", 1893456000, 2, False))
        time.sleep(61)
        self.assertEqual(self.api("settings")["_readonly"]["account"]["status"], "Expired")

    def test_unreachable_list_with_reason(self):
        H = mock_xtream.MockHandler
        self.stop_app()
        H.broken_ids = {4, 101}
        self.data = tempfile.mkdtemp()
        self.start_app()
        self.wait_for(lambda: self.status()["files_failed"] == 2)
        d = self.api("title?kind=movie&key=" + urllib.parse.quote("m:broken (2021)"))
        self.assertEqual((d["files"][0]["state"], d["files"][0]["why"]), ("unreachable", "server error (503)"))
        rows = self.api("unreachable")["items"]
        self.assertEqual([(r["kind"], r["title"], r["category"], r.get("season"), r.get("episode"), r["reason"], r["checks"])
                          for r in rows], [("movie", "Broken", "English", None, None, "server error (503)", 1),
                                           ("series", "My Show", "Shows", 1, 2, "server error (503)", 1)])
        ep = next(e for e in self.api("title?kind=series&key=" + urllib.parse.quote("s:my show (2018)"))["eps"]
                  if e["state"] == "unreachable")
        self.assertEqual((ep["s"], ep["e"], ep["why"]), (1, 2, "server error (503)"))


class TestUIPassword(AppCase):
    env = {"UI_PASSWORD": "pw"}

    def test_basic_auth(self):
        self.assertIn(b'data-mode="login"', get(self.url("ui"))[2])
        with self.assertRaises(urllib.error.HTTPError) as cm:
            get(self.url("api/status"))
        self.assertEqual(cm.exception.code, 401)
        import base64
        auth = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
        self.assertEqual(get(self.url("api/status"), auth)[0], 200)
        self.assertEqual(get(self.url("healthz"))[0], 200)
        self.assertEqual(get(self.url("Movies/"))[0], 200)  # file tree is not behind the UI password
        with self.assertRaises(urllib.error.HTTPError) as cm:  # UI_PASSWORD can't be changed in the UI
            post(self.url("api/change_password"), {"current": "pw", "password": "new-pw-123"}, auth)
        self.assertIn(b"UI_PASSWORD", cm.exception.read())
        self.assertEqual(json.loads(get(self.url("api/settings"), auth)[2])["_readonly"]["ui_password_env"], True)


class TestFirstPassword(AppCase):
    env = {"UI_PASSWORD": ""}

    def login(self, pw):
        req = urllib.request.Request(self.url("api/login"), data=json.dumps({"password": pw}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            c = r.headers["Set-Cookie"]
        self.assertIn("HttpOnly", c)
        self.assertIn("SameSite=Strict", c)
        return {"Authorization": "", "Cookie": c.split(";")[0]}

    def test_set_on_first_visit(self):
        code, h, body = get(self.url("ui"), NOAUTH)
        self.assertIn(b"Set a password", body)  # only the setup page, no UI
        for path in ("api/status", "api/settings"):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                get(self.url(path), NOAUTH)
            self.assertEqual(cm.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            post(self.url("api/settings"), {"debug": True}, NOAUTH)
        self.assertEqual(cm.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            post(self.url("api/setup_password"), {"password": "short"})
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual(post(self.url("api/setup_password"), {"password": "test-pw-2"}), {"ok": True})
        with self.assertRaises(urllib.error.HTTPError) as cm:  # only once
            post(self.url("api/setup_password"), {"password": "another-pw"})
        self.assertEqual(cm.exception.code, 401)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            get(self.url("api/status"), NOAUTH)
        self.assertEqual(cm.exception.code, 401)
        auth = {"Authorization": "Basic " + __import__("base64").b64encode(b"x:test-pw-2").decode()}
        self.assertEqual(get(self.url("api/status"), auth)[0], 200)
        with open(os.path.join(self.data, "auth.json")) as f:
            self.assertNotIn("test-pw-2", f.read())
        self.assertIn(b'data-mode="login"', get(self.url("ui"), NOAUTH)[2])  # login page, no browser popup
        with self.assertRaises(urllib.error.HTTPError) as cm:
            get(self.url("api/status"), NOAUTH)
        self.assertNotIn("WWW-Authenticate", cm.exception.headers)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            post(self.url("api/login"), {"password": "wrong"}, NOAUTH)
        self.assertEqual(cm.exception.code, 400)
        cookie = self.login("test-pw-2")
        self.assertIn(b"<aside", get(self.url("ui"), cookie)[2])  # the web UI itself
        self.assertEqual(get(self.url("api/status"), cookie)[0], 200)
        self.assertEqual(post(self.url("api/settings"), {"debug": False}, cookie)["changed"], [])
        browser = dict(auth, **{"Sec-Fetch-Mode": "cors"})
        with self.assertRaises(urllib.error.HTTPError):  # a browser needs the login cookie, basic auth won't do
            get(self.url("api/status"), browser)
        req = urllib.request.Request(self.url("api/logout"), data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json", **cookie})
        with urllib.request.urlopen(req, timeout=20) as r:
            self.assertIn("Max-Age=0", r.headers["Set-Cookie"])
        with self.assertRaises(urllib.error.HTTPError):  # a forged cookie
            get(self.url("api/status"), {"Authorization": "", "Cookie": "mountarr_session=9999999999.abc"})
        self.stop_app()  # survives a restart, logins too
        self.start_app()
        self.assertEqual(get(self.url("api/status"), auth)[0], 200)
        self.assertEqual(get(self.url("api/status"), cookie)[0], 200)
        self.assertEqual(get(self.url("Movies/"), NOAUTH)[0], 200)  # file tree stays open for rclone

    def test_change(self):
        post(self.url("api/setup_password"), {"password": "first-pw-1"}, NOAUTH)
        cookie, other = self.login("first-pw-1"), self.login("first-pw-1")
        with self.assertRaises(urllib.error.HTTPError) as cm:  # needs a login
            post(self.url("api/change_password"), {"current": "first-pw-1", "password": "second-pw"}, NOAUTH)
        self.assertEqual(cm.exception.code, 401)
        for cur, new in (("wrong-pw-1", "second-pw"), ("first-pw-1", "short")):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                post(self.url("api/change_password"), {"current": cur, "password": new}, cookie)
            self.assertEqual(cm.exception.code, 400)
        req = urllib.request.Request(self.url("api/change_password"), method="POST",
                                     data=json.dumps({"current": "first-pw-1", "password": "second-pw"}).encode(),
                                     headers={"Content-Type": "application/json", **cookie})
        with urllib.request.urlopen(req, timeout=20) as r:
            fresh = {"Authorization": "", "Cookie": r.headers["Set-Cookie"].split(";")[0]}
        self.assertEqual(get(self.url("api/status"), fresh)[0], 200)  # this browser stays logged in
        for h in (other, {"Authorization": "Basic " + __import__("base64").b64encode(b"x:first-pw-1").decode()}):
            with self.assertRaises(urllib.error.HTTPError):  # other logins and the old password end
                get(self.url("api/status"), h)
        self.assertEqual(json.loads(get(self.url("api/settings"), fresh)[2])["_readonly"]["ui_password_env"], False)


class TestStrm(AppCase):
    def setUp(self):
        self.strm = tempfile.mkdtemp()
        self.env = {"STRM_ENABLED": "true", "STRM_DIR": self.strm}
        super().setUp()

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.strm, ignore_errors=True)

    def strm_files(self):
        out = {}
        for root, _, files in os.walk(self.strm):
            for f in files:
                with open(os.path.join(root, f)) as fh:
                    out[os.path.relpath(os.path.join(root, f), self.strm)] = fh.read().strip()
        return out

    def wait_files(self, cond, timeout=60):
        end = time.time() + timeout
        while time.time() < end and not cond(self.strm_files()):
            time.sleep(0.5)
        return self.strm_files()

    def test_links_point_at_mountarr(self):
        self.wait_sizes(6)
        time.sleep(2)
        self.assertEqual(self.strm_files(), {})  # no address yet: nothing written, no login in any file
        self.assertTrue(self.status()["strm_waiting"])
        get(self.url("api/status"), {"Host": "localhost:8899"})  # a tunnel is no address for the media server
        time.sleep(1)
        self.assertTrue(self.status()["strm_waiting"])
        # a foreign .nfo (the media server's own) is left alone
        os.makedirs(os.path.join(self.strm, "Movies/Other Film (2019)"))
        with open(os.path.join(self.strm, "Movies/Other Film (2019)/Other Film (2019).nfo"), "w") as fh:
            fh.write("<movie><title>mine</title></movie>")
        get(self.url("api/status"), {"Host": f"192.168.1.10:{self.port}"})  # the web UI opened in the LAN
        files = self.wait_files(lambda f: sum(k.endswith(".strm") for k in f) >= 6)
        base = f"http://192.168.1.10:{self.port}"
        self.assertEqual(files["Movies/Other Film (2019)/Other Film (2019).strm"],
                         base + "/Movies/Other%20Film%20%282019%29/Other%20Film%20%282019%29.mp4")
        self.assertFalse(any("p%40ss" in v or "p@ss" in v for v in files.values()))
        self.assertEqual(files["Movies/Other Film (2019)/Other Film (2019).nfo"], "<movie><title>mine</title></movie>")
        nfo = files["Movies/The Movie (2020) {tmdb-123}/The Movie (2020).nfo"]
        self.assertIn('<uniqueid type="tmdb" default="true">123</uniqueid>', nfo)
        self.assertIn("<title>The Movie</title>", nfo)
        show = files["TV Shows/My Show (2018) {tmdb-999}/tvshow.nfo"]
        self.assertTrue(show.startswith("<?xml") and "<tvshow>" in show and ">999</uniqueid>" in show)
        self.assertEqual(sum(k.endswith("tvshow.nfo") for k in files), 1)
        # the link plays through Mountarr
        path = files["Movies/Other Film (2019)/Other Film (2019).strm"][len(base):]
        st, _, body = get(self.url(path.lstrip("/")), {"Range": "bytes=0-99"})
        self.assertEqual((st, body), (206, mock_xtream.DATA[:100]))
        # switching a category off removes its .strm and .nfo files and empty folders, not foreign ones
        post(self.url("api/categories"), {"kind": "movie", "id": "6", "on": False})
        self.wait_files(lambda f: "Movies/Other Film (2019)/Other Film (2019).strm" not in f)
        files = self.strm_files()
        self.assertIn("Movies/Other Film (2019)/Other Film (2019).nfo", files)
        self.assertTrue(any(k.startswith("Movies/The Movie") for k in files))
        # .nfo off: Mountarr's .nfo files go, the .strm files stay
        post(self.url("api/settings"), {"strm_nfo": False})
        files = self.wait_files(lambda f: "TV Shows/My Show (2018) {tmdb-999}/tvshow.nfo" not in f)
        self.assertEqual(sorted(k for k in files if k.endswith(".nfo")), ["Movies/Other Film (2019)/Other Film (2019).nfo"])
        self.assertTrue(any(k.endswith(".strm") for k in files))

    def test_direct_links_on_request(self):
        self.stop_app()
        self.start_app(STRM_BASE_URL="direct", STRM_NFO="false")
        files = self.wait_files(lambda f: len(f) >= 6)
        base = f"http://127.0.0.1:{self.mock.server_port}"
        self.assertEqual(files["Movies/Other Film (2019)/Other Film (2019).strm"], base + "/movie/user/p%40ss/2.mp4")
        # existing files follow a new address
        post(self.url("api/settings"), {"strm_base_url": "http://nas:8899/"})
        files = self.wait_files(lambda f: f["Movies/Other Film (2019)/Other Film (2019).strm"].startswith("http://nas:8899/"))
        self.assertEqual(files["Movies/Other Film (2019)/Other Film (2019).strm"],
                         "http://nas:8899/Movies/Other%20Film%20%282019%29/Other%20Film%20%282019%29.mp4")


class TestJellyfin(AppCase):
    env = {"JELLYFIN_API_KEY": "jfkey", "JELLYFIN_LIBRARY_PATH": "/vod",
           "PLEX_SCAN_DELAY_MINUTES": "0", "PLEX_SCAN_INTERVAL_MINUTES": "0"}

    def setUp(self):
        self.env = dict(self.env)
        super().setUp()

    def start_app(self, **extra):
        super().start_app(JELLYFIN_URL=f"http://127.0.0.1:{self.mock.server_port}", **extra)

    def test_new_folders_reported(self):
        self.wait_sizes(6)
        end = time.time() + 30
        while time.time() < end and not mock_xtream.MockHandler.posts:
            time.sleep(0.3)
        posts = mock_xtream.MockHandler.posts
        self.assertTrue(posts, "no Jellyfin request")
        path, token, body = posts[0]
        self.assertEqual((path, token), ("/Library/Media/Updated", "jfkey"))
        paths = [u["Path"] for p in posts for u in p[2]["Updates"]]
        self.assertTrue(all(p.startswith("/vod/") for p in paths))
        self.assertIn("/vod/Movies/Other Film (2019)", paths)
        self.assertEqual(self.status()["scan_targets"], ["Jellyfin"])  # named by the server itself

    api, wait_for = TestWebUI.api, TestWebUI.wait_for

    def test_collections(self):
        """The same collections as in Plex, for Jellyfin and Emby."""
        self.wait_sizes(6)
        H = mock_xtream.MockHandler
        self.api("categories", {"kind": "movie", "id": "6", "collection": True})   # English: 2, 3, 4
        self.api("categories", {"kind": "series", "id": "7", "collection": True})  # Shows
        self.wait_for(lambda: len(H.jf_colls) == 2)
        by_name = {c["Name"]: c for c in H.jf_colls.values()}
        self.assertEqual(by_name["English"]["items"], {"jm1", "jm2"})  # by TMDB id and by folder
        self.assertEqual(by_name["Shows"]["items"], {"js1"})  # by title and year
        page = self.api("collections_page")
        self.assertEqual((page["plex"], page["jellyfin"], page["jf_name"]), (False, True, "Jellyfin"))
        self.assertEqual(next(r for r in page["list"] if r["id"] == "movie:c:english")["in_jf"], 2)
        # a title taken out of the library leaves the collection, a new name is taken over
        key = self.api("titles?kind=movie&q=other")["items"][0]["key"]
        self.api("titles", {"key": key, "action": "exclude"})
        self.api("collections", {"id": "movie:c:english", "title": "Films"})
        self.api("action", {"action": "collections"})
        eng = by_name["English"]
        self.wait_for(lambda: (eng["Name"], eng["items"]) == ("Films", {"jm1"}))
        # deleted on the server: made again
        del H.jf_colls[next(k for k, c in H.jf_colls.items() if c is eng)]
        self.api("action", {"action": "collections"})
        self.wait_for(lambda: sorted(c["Name"] for c in H.jf_colls.values()) == ["Films", "Shows"])
        # switched off: only our collection is deleted
        H.jf_colls["x1"] = {"Name": "Someone else's", "items": {"jm1"}}
        self.api("categories", {"kind": "movie", "id": "6", "collection": False})
        self.wait_for(lambda: "Films" not in [c["Name"] for c in H.jf_colls.values()])
        self.assertIn("x1", H.jf_colls)
        self.assertEqual(self.api("settings")["_readonly"]["collections"]["collections"], ["Shows"])
        self.assertFalse(any(m == "GET" and p == "/Items" and "ParentId" in q and "userId" not in q
                             for m, p, q in H.jf_calls))


def _mounted(path):
    with open("/proc/self/mountinfo") as f:
        return any(line.split()[4] == path for line in f)


@unittest.skipUnless(os.path.exists("/dev/fuse") and shutil.which("rclone") and os.geteuid() == 0,
                     "needs root, /dev/fuse and rclone")
class TestBuiltinMount(AppCase):
    def setUp(self):
        self.mnt = tempfile.mkdtemp()
        self.vod = os.path.join(self.mnt, "vod")
        self.env = {"BUILTIN_MOUNT": "true", "MOUNT_DIR": self.mnt}
        super().setUp()

    def tearDown(self):
        super().tearDown()
        subprocess.run(["fusermount3", "-uz", self.vod], stderr=subprocess.DEVNULL)
        shutil.rmtree(self.mnt, ignore_errors=True)

    def wait(self, cond, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if cond():
                    return True
            except OSError:
                pass
            time.sleep(0.3)
        self.fail("timed out")

    def test_mounts_serves_files_and_unmounts(self):
        self.wait(lambda: _mounted(self.vod))
        self.wait_sizes(2)
        self.stop_app()  # rclone caches listings for 10 min: start fresh now that sizes are known
        self.assertFalse(_mounted(self.vod))
        self.start_app()
        self.wait(lambda: _mounted(self.vod))
        f = os.path.join(self.vod, "Movies", "Other Film (2019)", "Other Film (2019).mp4")
        self.wait(lambda: os.path.getsize(f) == mock_xtream.SIZE, 60)
        with open(f, "rb") as fh:
            fh.seek(1000)
            self.assertEqual(fh.read(5000), mock_xtream.DATA[1000:6000])
        self.wait(lambda: json.loads(get(self.url("api/status"))[2])["mount"]["ok"])
        self.assertEqual(json.loads(get(self.url("api/status"))[2])["mount"]["mode"], "built-in")

    def test_changes_show_up_at_once_every_time(self):
        """rclone reads a changed folder again right away, also from the second change on (a flushed
        cache used to keep the old listing for 10 minutes while the kernel still knew the folder)"""
        self.wait(lambda: _mounted(self.vod))
        self.wait_sizes(2)
        movies, name = os.path.join(self.vod, "Movies"), "Other Film (2019)"
        self.wait(lambda: name in os.listdir(movies), 10)
        for action in ("exclude", "include", "exclude", "include"):
            post(self.url("api/titles"), {"key": "m:other film (2019)", "action": action})
            self.wait(lambda: (name in os.listdir(movies)) == (action == "include"), 10)

    def test_remounts_when_rclone_dies(self):
        self.wait(lambda: _mounted(self.vod))
        subprocess.run(["pkill", "-f", "rclone mount :http: " + self.vod])
        time.sleep(1)
        self.wait(lambda: _mounted(self.vod) and os.listdir(self.vod), 60)

    def test_recovers_from_a_hung_mount(self):
        self.stop_app()
        self.start_app(MOUNT_HANG_SECONDS="3")
        self.wait(lambda: _mounted(self.vod) and os.listdir(self.vod))
        rclone = subprocess.run(["pgrep", "-f", "rclone mount :http: " + self.vod],
                                capture_output=True, text=True).stdout.split()[0]
        os.kill(int(rclone), signal.SIGSTOP)  # rclone stops answering, readers hang in the kernel
        started = time.time()
        reader = subprocess.Popen(["ls", "-R", self.vod], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        reader.wait(60)  # released by the watchdog instead of hanging for good
        self.assertLess(time.time() - started, 60)
        self.wait(lambda: os.listdir(self.vod), 60)

    def test_leaves_an_outside_mount_alone(self):
        self.stop_app()
        os.makedirs(self.vod, exist_ok=True)
        ext = subprocess.Popen(["rclone", "mount", ":memory:", self.vod], stderr=subprocess.DEVNULL)
        try:
            self.wait(lambda: _mounted(self.vod))
            self.start_app()
            self.wait(lambda: json.loads(get(self.url("api/status"))[2])["mount"]["mode"] == "external")
            self.stop_app()
            self.assertTrue(_mounted(self.vod))  # not ours, so not unmounted
            self.start_app()
        finally:
            ext.terminate()
            ext.wait(5)


if __name__ == "__main__":
    unittest.main()


class TestWarmup(AppCase):
    env = {"WARMUP_QUIET_SECONDS": "1"}

    def ends(self):
        N = mock_xtream.SIZE
        return {p.rsplit("/", 1)[-1] for m, p, r in mock_xtream.MockHandler.requests
                if m == "GET" and r and r.endswith(f"-{N - 1}")}

    def warm(self, state, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            w = json.loads(get(self.url("api/activity"))[2])["warmup"]
            if w["state"] == state and (state != "done" or w["total"] == 7):
                return w
            time.sleep(0.5)
        self.fail(f"warm-up never got to {state}: {w}")

    def test_fills_the_cache_when_idle(self):
        """Once nothing is read, start and end of every file go into the cache, and a scan
        afterwards needs no request to the source."""
        self.wait_sizes(6)
        w = self.warm("done")
        self.assertEqual((w["done"], w["total"]), (7, 7))
        self.assertEqual(self.ends(), {"1.mkv", "2.mp4", "3.mkv", "4.mp4", "100.mkv", "101.mkv", "102.mp4"})
        H, N, D = mock_xtream.MockHandler, mock_xtream.SIZE, mock_xtream.DATA
        H.requests = []
        f = "Movies/Other%20Film%20(2019)/Other%20Film%20(2019).mp4"
        self.assertEqual(get(self.url(f), {"Range": "bytes=0-99999"})[2], D[:100000])
        self.assertEqual(get(self.url(f), {"Range": f"bytes={N - 50000}-"})[2], D[N - 50000:N])
        self.assertEqual([r for m, p, r in H.requests if "/movie/" in p or "/series/" in p], [])

    def test_stops_at_the_cache_size(self):
        """A small cache gets filled up to its share and then left alone, nothing pushed out."""
        self.stop_app()
        self.start_app(HEADER_CACHE_GB="0.012")  # 80 % = 9.6 MB: seven 1 MB starts, one 2 MB end
        self.wait_sizes(6)
        self.warm("full")
        hc = self.status()["header_cache"]
        self.assertLessEqual(hc["bytes"], 0.012e9 * 0.8)
        self.assertGreaterEqual(len(self.ends()), 1)
        # then it stays put: no more loading, nothing pushed out
        def ranged():
            return [r for m, p, r in mock_xtream.MockHandler.requests if r]
        files, n = hc["files"], len(ranged())
        time.sleep(4)
        self.assertEqual(self.status()["header_cache"]["files"], files)
        self.assertEqual(len(ranged()), n)

    def test_never_warms_a_file_twice(self):
        """Parts pushed out of the cache are not loaded again, also not after a restart: no
        circle of loading and cleaning up."""
        self.wait_sizes(6)
        self.warm("done")
        self.stop_app()
        cache = os.path.join(self.data, "cache")
        for n in os.listdir(cache):  # as if a cleanup had pushed everything out
            os.remove(os.path.join(cache, n))
        mock_xtream.MockHandler.requests = []
        self.start_app()
        self.wait_sizes(6)
        self.warm("done")
        time.sleep(3)
        self.assertEqual(self.ends(), set())

    EP = "TV%20Shows/My%20Show%20(2018)%20%7Btmdb-999%7D/Season%2001/My%20Show%20(2018)%20-%20s01e01.mkv"

    def read_line(self):
        """The finished read of the episode in the activity list (not the warm-up's)."""
        end = time.time() + 10
        while True:
            lines = [r for r in json.loads(get(self.url("api/activity"))[2])["recent"]
                     if r["title"].endswith("s01e01") and r["kind"] not in ("prefetch", "probe")]
            if lines or time.time() > end:
                return lines[0]
            time.sleep(0.2)

    def start_with_plex(self):
        self.stop_app()
        self.start_app(WARMUP_QUIET_SECONDS="6", PLEX_URL=f"http://127.0.0.1:{self.mock.server_port}",
                       PLEX_TOKEN="plextok")
        self.wait_sizes(7)

    def test_next_episodes_first(self):
        """After an episode was watched, its next episodes are warmed before everything else."""
        mock_xtream.MockHandler.plex_playing = ["/x/TV Shows/My Show (2018) {tmdb-999}/Season 01/My Show (2018) - s01e01.mkv"]
        self.addCleanup(setattr, mock_xtream.MockHandler, "plex_playing", [])
        self.start_with_plex()
        D = mock_xtream.DATA
        self.assertEqual(get(self.url(self.EP), {"Range": "bytes=0-17999999"}, timeout=60)[2], D[:18000000])
        H, N = mock_xtream.MockHandler, mock_xtream.SIZE
        H.requests = []
        self.warm("done")
        order = [p.rsplit("/", 1)[-1] for m, p, r in H.requests if m == "GET" and r and r.endswith(f"-{N - 1}")]
        self.assertEqual(set(order[:2]), {"101.mkv", "102.mp4"}, order)  # s01e02, s02e01
        self.assertTrue(os.path.exists(os.path.join(self.data, "played.json")))
        self.assertEqual(self.read_line()["label"], "Playing")

    def test_analysis_is_no_playback(self):
        """A long read Plex doesn't play (thumbnails, intro markers, loudness) is its analysis:
        shown as such, and no next episodes are moved up for it."""
        self.start_with_plex()
        D = mock_xtream.DATA
        self.assertEqual(get(self.url(self.EP), {"Range": "bytes=0-17999999"}, timeout=60)[2], D[:18000000])
        line = self.read_line()
        self.assertEqual((line["kind"], line["label"]), ("analysis", "Analysis"))
        self.assertFalse(os.path.exists(os.path.join(self.data, "played.json")))

    def test_jellyfin_playback(self):
        """Jellyfin and Emby name what they play in /Sessions: such a read is playback."""
        H = mock_xtream.MockHandler
        H.jf_playing = ["/vod/TV Shows/My Show (2018) {tmdb-999}/Season 01/My Show (2018) - s01e01.mkv"]
        self.addCleanup(setattr, H, "jf_playing", [])
        self.stop_app()
        self.start_app(WARMUP_QUIET_SECONDS="6", JELLYFIN_URL=f"http://127.0.0.1:{self.mock.server_port}",
                       JELLYFIN_API_KEY="jfkey")
        self.wait_sizes(7)
        D = mock_xtream.DATA
        self.assertEqual(get(self.url(self.EP), {"Range": "bytes=0-17999999"}, timeout=60)[2], D[:18000000])
        self.assertEqual(self.read_line()["label"], "Playing")
        # the dashboard's tile: which server, what title, how much was read
        p = json.loads(get(self.url("api/activity"))[2])["playing"]
        self.assertEqual([(x["server"], x["title"], x["kind"], x["key"], x["bytes"]) for x in p],
                         [("Jellyfin", "My Show (2018) - s01e01", "series", "s:my show (2018)", 18000000)])

    def test_off_without_cache(self):
        self.stop_app()
        self.start_app(HEADER_CACHE_GB="0")
        self.wait_sizes(6)
        self.warm("off")
        time.sleep(2)
        self.assertEqual(self.ends(), set())
