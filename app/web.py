"""HTTP server: file tree, streaming, sign-in."""
import base64
import contextlib
import hashlib
import hmac
import http.client
import json
import os
import re
import select
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from config import (
    APP_NAME, C, dlog, FILE_READERS, log, MIN_VALID_SIZE, read_json, Refused, USER_AGENT, VERSION,
    write_json)
from names import html_escape
import upstream
import state
import mount
import hcache
import activity
import strm
import api


class UIPassword:
    """The web UI password: UI_PASSWORD, else the one set on the first visit or changed in the
    settings (stored as a salted PBKDF2 hash in DATA_DIR/auth.json; delete that file and restart
    to set a new one without the old one)."""
    ROUNDS = 200_000

    COOKIE = "mountarr_session"
    SESSION_DAYS = 30

    def __init__(self):
        self.stored = None  # {"salt", "hash", "rounds"}
        self._key = None  # signs the login cookies, kept in auth.json
        self.ok = set()  # sha256 of Authorization headers that passed, saves PBKDF2 on every request
        self.lock = threading.Lock()

    @property
    def file(self):
        return os.path.join(C.data_dir, "auth.json")

    def load(self):
        try:
            d = read_json(self.file)
            if isinstance(d.get("key"), str) and len(d["key"]) >= 32:
                self._key = d["key"]
            if all(isinstance(d.get(k), str) and d[k] for k in ("salt", "hash")):
                self.stored = {"salt": d["salt"], "hash": d["hash"], "rounds": int(d.get("rounds") or self.ROUNDS)}
        except FileNotFoundError:
            pass
        except Exception as e:
            log("auth.json unreadable:", type(e).__name__)

    @property
    def needed(self):
        """True while no password exists at all: the UI only offers to set one."""
        return not C.ui_password and not self.stored

    def is_set(self):
        return not self.needed

    def check(self, pw):
        if C.ui_password:
            return hmac.compare_digest(pw.encode(), C.ui_password.encode())
        st = self.stored
        if not st:
            return False
        h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(st["salt"]), st["rounds"]).hex()
        return hmac.compare_digest(h, st["hash"])

    def check_header(self, header):
        tag = hashlib.sha256(header.encode()).hexdigest()
        if tag in self.ok and not C.ui_password:
            return True
        try:
            _, _, pw = base64.b64decode(header[6:]).decode("utf-8", "replace").partition(":")
        except Exception:
            return False
        if not self.check(pw):
            return False
        if not C.ui_password:
            with self.lock:
                if len(self.ok) > 50:
                    self.ok.clear()
                self.ok.add(tag)
        return True

    def set(self, pw):
        with self.lock:
            if not self.needed:
                raise Refused("A password is already set.")
            self._store(pw)
        log("Web UI password set")

    def change(self, old, new):
        """A new password in place of the stored one. Every other login ends with it."""
        if C.ui_password:
            raise Refused("Set by UI_PASSWORD: change it there.")
        if not self.check(old):
            time.sleep(1)  # slows down guessing
            raise Refused("Current password is wrong.")
        with self.lock:
            self._store(new)
            self.ok.clear()
        log("Web UI password changed")

    def _store(self, pw):
        if len(pw) < 8:
            raise Refused("At least 8 characters.")
        salt = os.urandom(16)
        st = {"salt": salt.hex(), "rounds": self.ROUNDS,
              "hash": hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, self.ROUNDS).hex()}
        self._save(st)
        self.stored = st

    def _save(self, st):
        os.makedirs(C.data_dir, exist_ok=True)
        write_json(self.file, dict(st or {}, key=self.key), private=True)

    @property
    def key(self):
        if not self._key:
            self._key = os.urandom(32).hex()
            try:
                self._save(self.stored)
            except OSError as e:  # logins then last until the next restart
                log("auth.json not written:", e)
        return self._key

    def _sign(self, exp):
        # the password is part of it: a new password (or UI_PASSWORD) ends every login
        pw = C.ui_password or (self.stored or {}).get("hash", "")
        return hmac.new(bytes.fromhex(self.key), f"{exp}|{pw}".encode(), hashlib.sha256).hexdigest()

    def cookie(self, secure=False):
        """Set-Cookie value for a new login."""
        exp = int(time.time()) + self.SESSION_DAYS * 86400
        return (f"{self.COOKIE}={exp}.{self._sign(exp)}; Max-Age={self.SESSION_DAYS * 86400}; Path=/; "
                f"HttpOnly; SameSite=Strict{'; Secure' if secure else ''}")

    def cookie_ok(self, header):
        if self.needed:
            return False
        for part in (header or "").split(";"):
            name, _, val = part.strip().partition("=")
            if name != self.COOKIE:
                continue
            exp, _, sig = val.partition(".")
            if exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, self._sign(int(exp))):
                return True
        return False


UIP = UIPassword()


_poster_index = {}  # kind -> (catalog list, {id: poster url})


_poster_cache = {}  # url -> (content type, bytes); small FIFO, browsers cache the rest


SECURITY_HEADERS = {
    "Cache-Control": "no-store", "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                               "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'",
}


FIRST_PIECE = 512 * 1024  # first upstream piece of every read, doubled until CHUNK_MB


STREAM_WAIT = 45  # seconds a read may wait for a free upstream connection (below rclone's --timeout 1m)


SHARE_WAIT = 2  # a second reader of a file waits this long for its own slot before replacing the first


STALL_RETRIES = 3  # reconnects of one read when the source stops sending (after 1, 2, 3 s)


MIME = {
    "mp4": "video/mp4", "m4v": "video/mp4", "mkv": "video/x-matroska",
    "avi": "video/x-msvideo", "ts": "video/mp2t", "mov": "video/quicktime",
    "webm": "video/webm", "wmv": "video/x-ms-wmv", "flv": "video/x-flv",
}


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #
class _QuietRequests:
    """Folder listings and size checks, counted between two log lines (see Handler.log_request)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.since, self.n = 0.0, {"folders": 0, "checks": 0}

    def count(self, kind):
        """True when the request is not logged on its own line. Writes the summary once a minute."""
        if kind is None:
            return False
        now, line = time.time(), None
        with self.lock:
            if kind in self.n:
                self.since = self.since or now
                self.n[kind] += 1
            if self.since and now - self.since >= 60:
                line = (f"since {time.strftime('%H:%M:%S', time.localtime(self.since))}: "
                        f"{self.n['folders']} folder listings, {self.n['checks']} file checks (HEAD)")
                self.since, self.n = 0.0, dict.fromkeys(self.n, 0)
        if line:
            log("[http]", line)
        return True


HTTP_QUIET = _QuietRequests()


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if isinstance(e, (ConnectionError, TimeoutError)):  # client went away, nothing to report
            return
        log("Request failed:", type(e).__name__, e)


class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if C.debug:
            log("[http]", self.address_string(), fmt % args)

    def log_request(self, code="-", size="-"):
        """Debug only. A media server going through the folders makes rclone ask for every folder and
        check every file (HEAD): those are counted and written as one line a minute. The web UI's own
        requests are left out. Reads of file data and every error stay one line each."""
        if not C.debug:
            return
        try:
            ok = int(code) < 400
        except (TypeError, ValueError):
            ok = True
        path = urllib.parse.urlsplit(self.path).path
        kind = None
        if ok and (path in ("/ui", "/favicon.ico") or path.startswith(("/ui/", "/api/")) and not path.startswith("/api/play/")):
            kind = "ui"
        elif ok and self.command == "HEAD":
            kind = "checks"
        elif ok and self.command == "GET" and path.endswith("/"):
            kind = "folders"
        if not HTTP_QUIET.count(kind):
            super().log_request(code, size)

    def do_HEAD(self):
        self.route(head=True)

    def do_GET(self):
        self.route(head=False)

    def send_simple(self, code, ctype=None, body=b"", head=False, extra=None):
        self.send_response(code)
        if ctype:
            self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and not head:
            self.wfile.write(body)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path.strip("/")
        if not path.startswith("api/"):
            return self.send_simple(405)
        setup = UIP.needed
        if setup and path != "api/setup_password":
            return self.send_simple(403, "text/plain", b"set a password first\n")
        if not setup and path != "api/login" and not self.ui_auth_ok():
            return self.ask_auth()
        if self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            return self.send_simple(403, "text/plain", b"cross-site request\n")
        # exactly application/json: a page elsewhere can only send that after a CORS preflight,
        # which is never answered ("text/plain; x=application/json" needs none)
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return self.send_simple(415, "text/plain", b"json required\n")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0:
            return self.send_simple(400, "text/plain", b"bad length\n")
        if n > 1_000_000:
            return self.send_simple(413)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self.send_simple(400, "text/plain", b"bad json\n")
        try:
            if path == "api/logout":
                return self.send_simple(200, "application/json", b'{"ok": true}', extra=dict(
                    SECURITY_HEADERS, **{"Set-Cookie": f"{UIP.COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"}))
            if path in ("api/setup_password", "api/login", "api/change_password"):
                pw = body.get("password") if isinstance(body, dict) else None
                if not isinstance(pw, str) or not pw:
                    raise Refused("Password missing.")
                if path == "api/setup_password":
                    UIP.set(pw)
                elif path == "api/change_password":
                    old = body.get("current")
                    UIP.change(old if isinstance(old, str) else "", pw)
                elif not UIP.check(pw):
                    time.sleep(1)  # slows down guessing
                    raise Refused("Wrong password.")
                secure = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() == "https"
                return self.send_simple(200, "application/json", b'{"ok": true}', extra=dict(
                    SECURITY_HEADERS, **{"Set-Cookie": UIP.cookie(secure)}))
            else:
                result = api.api_post(path[4:], body)
        except KeyError:
            return self.send_simple(404, "text/plain", b"unknown endpoint\n")
        except Refused as e:
            return self.send_simple(400, "text/plain", f"{e}\n".encode())
        except Exception as e:
            log("API error:", type(e).__name__, e)
            return self.send_json({"error": str(e)}, 500)
        self.send_json(result)

    def send_json(self, obj, code=200, head=False):
        self.send_simple(code, "application/json", json.dumps(obj, ensure_ascii=False).encode(), head,
                         SECURITY_HEADERS)

    def ui_auth_ok(self):
        """Login cookie from the login page, or basic auth for scripts. Browsers (they send
        Sec-Fetch-*) only count with the cookie: a basic login they still remember from before
        would otherwise outlast "Log out"."""
        if UIP.cookie_ok(self.headers.get("Cookie")):
            return True
        h = self.headers.get("Authorization") or ""
        return h.startswith("Basic ") and "Sec-Fetch-Mode" not in self.headers and UIP.check_header(h)

    def send_poster(self, ref, head):
        """Proxy a poster image from the catalog (only URLs that came from the source itself)."""
        kind, _, pid = ref.partition("/")
        with state.S.lock:
            if kind == "gone":
                g = state.S.gone.get(urllib.parse.unquote(pid))
                url = g.get("img", "") if g else ""
            items = state.S.movies if kind == "movie" else state.S.series if kind == "series" else []
            idx = _poster_index.get(kind)
            if idx is None or idx[0] is not items:  # rebuild after every catalog refresh
                idx = _poster_index[kind] = (items, {it["id"]: it.get("img") for it in items})
            url = (idx[1].get(pid) or "") if kind != "gone" else url
        if not url:
            return self.send_simple(404)
        cached = _poster_cache.get(url)
        if cached is None:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=10) as r:
                    ctype = r.headers.get("Content-Type", "").split(";")[0].strip()
                    data = r.read(3_000_001)
                if not ctype.startswith("image/") or ctype == "image/svg+xml" or len(data) > 3_000_000:
                    raise ValueError("not a usable image")
                cached = (ctype, data)
            except Exception:
                cached = ("", b"")
            _poster_cache[url] = cached
            while len(_poster_cache) > 300:
                _poster_cache.pop(next(iter(_poster_cache)))
        if not cached[0]:
            return self.send_simple(404)
        self.send_simple(200, cached[0], cached[1], head,
                         {"Cache-Control": "private, max-age=604800", "X-Content-Type-Options": "nosniff"})

    def ask_auth(self, head=False):
        # no WWW-Authenticate: the browser's own login box would pop up instead of the login page
        self.send_simple(401, "text/plain", b"login required\n", head)

    def route(self, head):
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path).strip("/")
        if path == "healthz":
            if mount.M.state == "error":  # Docker/Unraid show the container as unhealthy
                return self.send_simple(503, "text/plain", f"mount: {mount.M.error or 'not mounted'}\n".encode(), head)
            return self.send_simple(200, "text/plain", b"ok\n", head)
        if path in ("ui", "favicon.ico") or path.startswith("ui/") or path.startswith("api/"):
            if UIP.needed:  # first visit without UI_PASSWORD: only the page that sets one
                if path in ("favicon.ico", "ui/logo.svg"):
                    return self.send_simple(200, "image/svg+xml", LOGO_SVG, head)
                if path.startswith("api/"):
                    return self.send_simple(403, "text/plain", b"set a password first\n", head)
                return self.send_simple(200, "text/html; charset=utf-8", LOGIN_HTML["setup"], head, SECURITY_HEADERS)
            if not self.ui_auth_ok():
                if path in ("favicon.ico", "ui/logo.svg"):
                    return self.send_simple(200, "image/svg+xml", LOGO_SVG, head)
                if path in ("ui", "ui/index.html"):
                    return self.send_simple(200, "text/html; charset=utf-8", LOGIN_HTML["login"], head, SECURITY_HEADERS)
                return self.ask_auth(head)
            strm.remember_address(self.headers)
            if path.startswith("api/poster/"):
                return self.send_poster(path[len("api/poster/"):], head)
            if path.startswith("api/play/"):  # the player in the detail window, behind the UI login
                rel = path[len("api/play/"):]
                with state.S.lock:
                    f = state.S.files.get(rel) if rel in state.S.visible else None
                if f is None:
                    return self.send_simple(404, "text/plain", b"not found\n", head)
                return self.send_file_head(f) if head else self.stream_file(f, rel)
            if path.startswith("api/"):
                try:
                    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
                    return self.send_json(api.api_get(path[4:], q), head=head)
                except KeyError:
                    return self.send_simple(404, "text/plain", b"unknown endpoint\n", head)
                except Refused as e:
                    return self.send_simple(400, "text/plain", f"{e}\n".encode(), head)
            if path == "favicon.ico":
                return self.send_simple(200, "image/svg+xml", LOGO_SVG, head)
            if path == "ui/logo.svg":
                return self.send_simple(200, "image/svg+xml", LOGO_SVG, head)
            return self.send_simple(200, "text/html; charset=utf-8", UI_HTML, head,
                                    SECURITY_HEADERS)
        if C.auth_token:  # token as first path segment: http://host:8899/<token>/
            first, _, rest = path.partition("/")
            if not hmac.compare_digest(first.encode(), C.auth_token.encode()):
                return self.send_simple(401, "text/plain", b"unauthorized\n", head)
            path = rest
        if path == "_status":
            return self.send_simple(200, "application/json", json.dumps(api.status(), indent=2).encode(), head)
        with state.S.lock:
            children = state.S.tree.get(path)
            f = state.S.files.get(path)
        if children is not None:
            return self.send_listing(path, children, head)
        if f is None:
            return self.send_simple(404, "text/plain", b"not found\n", head)
        if head:
            return self.send_file_head(f)
        return self.stream_file(f, path)

    def send_listing(self, path, children, head):
        rows = []
        for name in sorted(children, key=str.lower):
            is_dir = children[name]
            href = urllib.parse.quote(name) + ("/" if is_dir else "")
            rows.append(f'<a href="{href}">{html_escape(name)}{"/" if is_dir else ""}</a>')
        body = ('<!DOCTYPE html><html><head><meta charset="utf-8"><title>/' + html_escape(path)
                + "</title></head><body>\n" + "<br>\n".join(rows) + "\n</body></html>\n").encode()
        self.send_simple(200, "text/html; charset=utf-8", body, head)

    def file_headers(self, f):
        ext = f["url"].rsplit(".", 1)[-1].lower()
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Accept-Ranges", "bytes")
        if f.get("mtime"):
            self.send_header("Last-Modified", formatdate(f["mtime"], usegmt=True))

    def send_file_head(self, f):
        size = state.S.sizes.get(f["key"])
        if size is None and state.S.slots.acquire_stream(10):
            try:
                size = upstream.probe_size(f["url"])
                state.S.record_size(f["key"], size)
            except upstream.UpstreamDown:
                size = None
            finally:
                state.S.slots.release_stream()
        if not size:
            return self.send_simple(503)
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.file_headers(f)
        self.end_headers()

    # ----- streaming -----
    @contextlib.contextmanager
    def upstream_turn(self, f):
        """A slot from the shared budget for one upstream connection. Two readers of the same file
        (playback plus Jellyfin subtitle extraction, two viewers, a probe at playback start) share
        it while a slot is free; otherwise, or from the third reader on, the oldest connection to
        the file is replaced (a seek leaves the old one behind). Yields the stream record, or None
        when no slot became free."""
        rec = {"cancel": False, "key": f["key"], "resp": None, "sock": self.connection}
        with state.S.lock:
            same = [x for x in state.S.streams if x["key"] == f["key"] and not x["cancel"]]
            state.S.streams.append(rec)
        got_slot = False
        try:
            # a 503 here is a read error for the media server: Plex's scanner then skips the whole
            # show, so wait as long as rclone does, but give up once the reader has gone
            deadline = time.time() + STREAM_WAIT
            if len(same) < FILE_READERS:
                got_slot = self.wait_slot(SHARE_WAIT if same else STREAM_WAIT)
                drop = same  # no slot for a parallel reader: replace the others
            else:
                drop = same[:len(same) - FILE_READERS + 1]  # keep the newest, replace the oldest
            if not got_slot and drop:
                with state.S.lock:
                    for x in drop:
                        x["cancel"] = True
                        api.abort_stream(x)
                got_slot = self.wait_slot(max(1, deadline - time.time()))
            yield rec if got_slot and not rec["cancel"] else None
        finally:
            if got_slot:
                state.S.slots.release_stream()
            with state.S.lock:
                if rec in state.S.streams:
                    state.S.streams.remove(rec)

    def wait_slot(self, timeout):
        """A free upstream connection within `timeout` seconds; False early when the reader left."""
        end = time.time() + timeout
        while True:
            left = end - time.time()
            if state.S.slots.acquire_stream(min(1.0, max(0.0, left))):
                return True
            if left <= 0 or self.client_gone(0):
                return False

    def stream_file(self, f, path=None):
        self.aid = activity.ACT.start("play", f)
        try:
            size = state.S.sizes.get(f["key"])
            m = re.match(r"bytes=(\d+)-", self.headers.get("Range") or "")
            if size:  # where in the file the read starts, for the activity view
                activity.ACT.update(self.aid, at=(int(m.group(1)) if m else 0, size))
            if C.chunk_size > 0 and size and hcache.HC.limit and hcache.HC.loaded:
                start, end, partial = self.parse_range(size)
                if start >= size or start > end:
                    return self.send_simple(416, extra={"Content-Range": f"bytes */{size}"})
                reg = hcache.HC.region(size, start)
                if reg:
                    return self.stream_cached(f, size, start, end, partial, reg, path)
            with self.upstream_turn(f) as rec:
                if rec is None:
                    return self.send_simple(503)
                if C.chunk_size > 0 and size:
                    rec["chunked"] = time.time()  # when the stream from the source began
                    return self.stream_chunked(f, size, rec)
                return self.stream_passthrough(f, rec)
        except Exception as e:
            dlog("Stream aborted:", type(e).__name__)
            self.close_connection = True
        finally:
            activity.ACT.end(self.aid)

    def upstream_error(self, e):
        if isinstance(e, urllib.error.HTTPError):
            if e.code in upstream.BUSY_CODES and time.time() > state.S.down_until:  # free connections for playback
                state.S.mark_down(e, message=f"{upstream.BUSY_MSG} during playback (HTTP {e.code}), pausing size lookups for 60s")
            return self.send_simple(e.code)
        log("Upstream error:", type(e).__name__, e)
        return self.send_simple(502)

    def fetch_part(self, f, name, first, stop):
        """Load a cache part for this reader (one upstream request), sends an error on failure."""
        try:
            data = hcache.load_part(f, name, first, stop, self.upstream_turn)
        except hcache.NoSlot:
            self.send_simple(503)
            return None
        except Exception as e:
            self.upstream_error(e)
            return None
        if data is None:
            self.send_simple(502)
        return data

    def client_gone(self, wait):
        """True when the client closed the connection within `wait` seconds. A scanner closes
        right after reading the header, so its read-ahead never reaches the source."""
        try:
            ready, _, _ = select.select([self.connection], [], [], wait)
            return bool(ready) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def grow_head(self, f, name, data, stop):
        """The reader wants more of the start than is cached: fetch the next piece (doubling,
        up to `stop`) in one request and keep the longer start. None on failure."""
        want = min(stop, max(len(data) * 2, len(data) + 1))
        with self.upstream_turn(f) as rec:
            if rec is None:
                return None
            try:
                with upstream.upstream_request(f["url"], "GET", {"Range": f"bytes={len(data)}-{want - 1}"}) as r:
                    if r.status != 206:
                        return None
                    hcache.check_size(f, r)
                    more = r.read(want - len(data) + 1)
            except Exception as e:
                dlog("Header cache: growing the start failed:", type(e).__name__)
                return None
        if len(more) != want - len(data):
            return None
        data += more
        hcache.HC.put(name, data)
        return data

    def stream_cached(self, f, size, start, end, partial, reg, path):
        part, first, stop = reg
        name = hcache.HC.name(f, size, part)
        data = hcache.HC.get(name)
        hit = data is not None
        activity.ACT.update(self.aid, kind="scan", cached=hit)
        if part == "h":
            # start small (what scanners usually need) and grow only when the reader wants more
            if data is None:
                data = self.fetch_part(f, name, 0, min(hcache.HC.head, stop))
                if data is None:
                    return
                if hcache.LOADED.waited:
                    activity.ACT.update(self.aid, cached=True)
                else:
                    activity.ACT.update(self.aid, src=len(data))
            pre = len(data)
            while start >= len(data) and len(data) < stop:
                data = self.grow_head(f, name, data, stop)
                if data is None:
                    return self.send_simple(502)
            first = 0
        else:
            for _ in range(3):
                if data is not None and size - len(data) <= start:
                    break
                data = self.fetch_part(f, name, first, stop)  # missing, or end part too short: (re)load
                if data is None:
                    return
                if hcache.LOADED.waited:
                    activity.ACT.update(self.aid, cached=True)
                else:
                    activity.ACT.update(self.aid, src=len(data))
            else:
                return self.send_simple(503)
            first = stop - len(data)
        self.send_response(206 if partial else 200)
        self.send_header("Content-Length", str(end - start + 1))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.file_headers(f)
        self.end_headers()
        pos, grown = start, part == "h" and len(data) > pre
        if grown:
            activity.ACT.update(self.aid, src=len(data) - pre)
        while True:
            last = min(end, first + len(data) - 1)
            try:
                self.wfile.write(data[pos - first:last - first + 1])
                activity.ACT.update(self.aid, add=last - pos + 1)
                pos = last + 1
                done = pos > end or self.client_gone(0.5)
            except OSError:
                self.close_connection = done = True
            if done or part != "h" or len(data) >= stop:
                break
            more = self.grow_head(f, name, data, stop)
            if more is None:
                break
            activity.ACT.update(self.aid, src=len(more) - len(data))
            data = more
        if part == "h":
            # a scanner stops after the header, a player keeps reading: prefetch only for scanners
            if done:
                hcache.HC.saw_head(pos)
        if done:
            return
        # the reader wants more than the cached part (playback): continue from the source
        activity.ACT.update(self.aid, kind="play", cached=False)
        with self.upstream_turn(f) as rec:
            if rec is None:
                self.close_connection = True
                return
            rec["chunked"] = time.time()  # when the stream from the source began
            self.stream_chunked(f, size, rec, pos, end)

    def parse_range(self, size):
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        if not rng:
            return start, end, False
        m = re.match(r"\s*bytes=(\d*)-(\d*)\s*$", rng)
        if not m or (m.group(1) == "" and m.group(2) == ""):
            return start, end, False
        if m.group(1) == "":
            start = max(0, size - int(m.group(2)))
        else:
            start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
        return start, end, True

    def stream_chunked(self, f, size, rec, cont_start=None, cont_end=None):
        """Split the client range into small upstream range requests that are always read to
        the end, so the upstream never sees an aborted transfer. With cont_start the response
        headers are already out (continuation after cached bytes)."""
        if cont_start is not None:
            start, end, partial = cont_start, cont_end, True
        else:
            start, end, partial = self.parse_range(size)
            if start >= size or start > end:
                return self.send_simple(416, extra={"Content-Range": f"bytes */{size}"})

        # pieces grow from 512 KB up to CHUNK_MB: a scanner that only reads the file header
        # (Plex/Jellyfin media analysis) then costs well under a megabyte instead of a full piece
        piece = [min(C.chunk_size, FIRST_PIECE)]

        def fetch(pos, last=None):
            if last is None:  # else the rest of a piece that stalled
                last = min(pos + piece[0] - 1, end)
                piece[0] = min(piece[0] * 2, C.chunk_size)
            r = upstream.upstream_request(f["url"], "GET", {"Range": f"bytes={pos}-{last}"})
            if r.status != 206:
                r.close()
                raise IOError(f"upstream ignored range request (status {r.status})")
            if pos == start:
                hcache.check_size(f, r)  # once per read is enough
            upstream.stall_timeout(r)
            return r, last

        try:
            r, last = fetch(start)
        except Exception as e:
            if cont_start is not None:
                dlog("Continuation failed:", type(e).__name__)
                self.close_connection = True
                return
            return self.upstream_error(e)

        if cont_start is None:
            self.send_response(206 if partial else 200)
            self.send_header("Content-Length", str(end - start + 1))
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.file_headers(f)
            self.end_headers()

        pos, client_ok, resumes = start, True, 0
        while True:
            with r:
                try:
                    while True:
                        chunk = r.read(262144)
                        if not chunk:
                            break
                        pos += len(chunk)
                        activity.ACT.update(self.aid, add=len(chunk), src=len(chunk))
                        if client_ok:
                            try:
                                self.wfile.write(chunk)
                            except OSError:
                                client_ok = False  # keep draining this piece
                except (OSError, http.client.HTTPException) as e:  # stalled or dropped mid-piece
                    dlog("Piece interrupted:", type(e).__name__)
            if pos <= last and client_ok and not rec["cancel"] and resumes < STALL_RETRIES:
                # the source stopped sending: reopen the rest of the piece on the same slot,
                # the old connection is closed first so the connection count never grows
                resumes += 1
                log(f"Source stopped sending, reconnecting ({resumes}/{STALL_RETRIES}): {activity.Activity.title(f['path'])}")
                time.sleep(resumes)
                try:
                    r, last = fetch(pos, last)
                except Exception as e:
                    dlog("Reconnect failed:", type(e).__name__)
                    self.close_connection = True
                    return
                continue
            if pos != last + 1 or not client_ok or rec["cancel"]:
                self.close_connection = True
                return
            if pos > end:
                return
            try:
                r, last = fetch(pos)
            except Exception as e:
                dlog("Next piece failed:", type(e).__name__)
                self.close_connection = True
                return

    def stream_passthrough(self, f, rec):
        hdr = {"Range": self.headers["Range"]} if "Range" in self.headers else {}
        try:
            r = upstream.upstream_request(f["url"], "GET", hdr)
        except urllib.error.HTTPError as e:
            return self.send_simple(e.code)
        except Exception as e:
            log("Upstream error:", type(e).__name__)
            return self.send_simple(502)
        rec["resp"] = r
        upstream.stall_timeout(r)
        with r:
            m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
            if m and f["key"] not in state.S.sizes and int(m.group(1)) >= MIN_VALID_SIZE:
                state.S.record_size(f["key"], int(m.group(1)))
            self.send_response(r.status)
            for k in ("Content-Length", "Content-Range"):
                if r.headers.get(k):
                    self.send_header(k, r.headers[k])
            self.file_headers(f)
            if not r.headers.get("Content-Length"):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            while not rec["cancel"]:
                chunk = r.read(262144)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except OSError:
                    self.close_connection = True
                    break
            if rec["cancel"]:
                self.close_connection = True


# --------------------------------------------------------------------------- #
# Web UI API
# --------------------------------------------------------------------------- #
def _load_asset(name, fallback):
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), "rb") as f:
            return f.read()
    except OSError:
        return fallback


UI_HTML = _load_asset("ui.html", b"<h1>UI missing</h1>")


LOGO_SVG = _load_asset("logo.svg", b"")


_LOGIN = _load_asset("login.html", b"<h1>login page missing</h1>")


LOGIN_HTML = {m: _LOGIN.replace(b'<body data-mode="setup">', f'<body data-mode="{m}">'.encode()) for m in ("setup", "login")}
