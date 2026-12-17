"""Access to the Xtream source and the connection budget."""
import json
import re
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request

from config import C, dlog, MIN_VALID_SIZE, USER_AGENT
import hcache


# --------------------------------------------------------------------------- #
# Upstream access
# --------------------------------------------------------------------------- #
class UpstreamDown(Exception):
    """Upstream refuses connections / cannot be resolved."""


class UpstreamBusy(UpstreamDown):
    """Upstream answers "too many requests": it is at its connection limit, not the title's fault."""

    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.code = code


BUSY_CODES = (429,)  # 503 etc. can also mean a dead link, so those still count against the title


BUSY_MSG = "Source busy"


def unreachable(e):
    r = getattr(e, "reason", e)
    return isinstance(r, (ConnectionRefusedError, socket.gaierror)) or isinstance(e, ConnectionRefusedError)


def upstream_request(url, method="GET", headers=None, timeout=None):
    h = {"User-Agent": USER_AGENT}
    h.update(headers or {})
    return urllib.request.urlopen(urllib.request.Request(url, method=method, headers=h),
                                  timeout=timeout or C.upstream_timeout)


def xc_api(action, **params):
    q = {"username": C.user, "password": C.password, "action": action}
    q.update(params)
    url = f"{C.xtream_url}/player_api.php?{urllib.parse.urlencode(q)}"
    with upstream_request(url, timeout=180) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def stall_timeout(r):
    """From the first answer on, a source that sends nothing for STALL_TIMEOUT_SECONDS counts as
    stalled (the connect itself keeps UPSTREAM_TIMEOUT_SECONDS: Dispatcharr may need a while)."""
    try:
        r.fp.raw._sock.settimeout(C.stall_timeout)
    except Exception:
        pass


def creds_path():
    return f"{urllib.parse.quote(C.user, safe='')}/{urllib.parse.quote(C.password, safe='')}"


_why = threading.local()  # why the last size lookup of this thread found nothing


def _note(e):
    if isinstance(e, urllib.error.HTTPError):
        _why.reason = f"HTTP {e.code}"
    elif isinstance(e, TimeoutError) or "timed out" in str(getattr(e, "reason", e)):
        _why.reason = "timeout"
    else:
        _why.reason = type(getattr(e, "reason", e)).__name__


def _what(e):
    return f"HTTPError {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__


def title_answer(reason):
    """True when a failed lookup got a clear answer about the title itself (not found, refused,
    empty file): the source works, so the failure says nothing about an overload."""
    m = re.fullmatch(r"HTTP (\d+)", reason or "")
    return int(m.group(1)) in (401, 403, 404, 410) if m else reason in ("small", "nosize")


def reason_text(r):
    """A failure reason as people (and a provider's support) read it."""
    m = re.fullmatch(r"HTTP (\d+)", r or "")
    if m:
        c = int(m.group(1))
        return (f"not found ({c})" if c in (404, 410) else f"refused ({c})" if c in (401, 403)
                else f"server error ({c})" if c >= 500 else f"error {c}")
    return {"timeout": "no answer", "small": "empty file", "nosize": "no file size"}.get(r or "", r or "")


def probe_size(url, keep_head=None, used=None):
    """Real size via HEAD, fallback GET Range 0-0. None = not determinable for this file.
    With keep_head(size) -> cache part name, the start of the file is fetched right away and
    kept in the header cache: the media server's first read then costs nothing.
    Raises UpstreamDown only when the upstream itself is unreachable."""
    _why.reason = "nosize"
    if keep_head:
        try:
            with upstream_request(url, "GET", {"Range": f"bytes=0-{hcache.HC.head - 1}"}) as r:
                m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
                if r.status == 206 and m and int(m.group(1)) >= MIN_VALID_SIZE:
                    size = int(m.group(1))
                    data = r.read(hcache.HC.head + 1)
                    if len(data) == min(hcache.HC.head, size):
                        hcache.HC.put(keep_head(size), data, used)
                    return size
        except Exception as e:
            dlog("Range GET failed:", _what(e))
            _note(e)
            if isinstance(e, urllib.error.HTTPError) and e.code in BUSY_CODES:
                raise UpstreamBusy(e.code)
            if unreachable(e):
                raise UpstreamDown(str(e))
    try:
        with upstream_request(url, "HEAD") as r:
            cl = r.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) >= MIN_VALID_SIZE:
                return int(cl)
    except Exception as e:
        dlog("HEAD failed:", _what(e))
        if unreachable(e):
            raise UpstreamDown(str(e))
    try:
        with upstream_request(url, "GET", {"Range": "bytes=0-0"}) as r:
            m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
            if m and int(m.group(1)) >= MIN_VALID_SIZE:
                return int(m.group(1))
            cl = r.headers.get("Content-Length")
            if r.status == 200 and cl and cl.isdigit() and int(cl) >= MIN_VALID_SIZE:
                return int(cl)
            if m or cl:
                _why.reason = "small"
    except Exception as e:
        # HTTP errors / timeouts usually affect only this title -> count as failure,
        # never block the whole queue on one broken file.
        dlog("Range GET failed:", _what(e))
        _note(e)
        if isinstance(e, urllib.error.HTTPError) and e.code in BUSY_CODES:
            raise UpstreamBusy(e.code)
        if unreachable(e):
            raise UpstreamDown(str(e))
    return None
