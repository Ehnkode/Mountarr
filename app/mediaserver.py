"""Plex and Jellyfin / Emby: requests, sign-in, scans, trash."""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from config import APP_NAME, C, dlog, log, Refused, REPO, USER_AGENT, VERSION
import state
import mount
import api


# --------------------------------------------------------------------------- #
# Plex integration (optional)
# --------------------------------------------------------------------------- #
def plex_get(endpoint, **params):
    params["X-Plex-Token"] = C.plex_token
    url = f"{C.plex_url}{endpoint}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/xml"}), timeout=30) as r:
        return r.read()


def plex_sections():
    """{top-level dir name: section id}, from env or auto-detected via library locations."""
    found = {}
    if C.plex_section_movies:
        found[C.movies_dir] = C.plex_section_movies
    if C.plex_section_series:
        found[C.series_dir] = C.plex_section_series
    if len(found) < 2:
        try:
            root = ET.fromstring(plex_get("/library/sections"))
            for d in root.iter("Directory"):
                for loc in d.iter("Location"):
                    p = (loc.get("path") or "").rstrip("/")
                    for top in (C.movies_dir, C.series_dir):
                        if p == f"{C.plex_library_path}/{top}":
                            found.setdefault(top, d.get("key"))
        except Exception as e:
            log("Plex: could not read library sections:", type(e).__name__, e)
    return found


def plex_json(method, path, **params):
    params["X-Plex-Token"] = C.plex_token
    url = f"{C.plex_url}{path}?{urllib.parse.urlencode(params, safe=',:/')}"
    req = urllib.request.Request(url, method=method, headers={
        "Accept": "application/json", "X-Plex-Product": APP_NAME, "X-Plex-Client-Identifier": APP_NAME.lower()})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        e.where = f"{method} {path}"  # which call Plex refused, for the log
        raise
    return (json.loads(raw).get("MediaContainer") or {}) if raw.strip() else {}


# --------------------------------------------------------------------------- #
# Sign in with Plex: a PIN on plex.tv that the user confirms in a Plex window. Mountarr then
# lists the user's own servers, tries their addresses and suggests the mount path from the
# library folders. Tokens never leave the server: the web UI only sees names and addresses.
# --------------------------------------------------------------------------- #
PLEX_TV = os.environ.get("PLEX_TV_API", "https://plex.tv")  # changed in tests only


PLEX_PIN_TTL = 1800  # plex.tv lets a PIN wait about this long


_plex_pins = {}  # pin id -> {"t": created, "token": account token, "servers": [...]}


_plex_pins_lock = threading.Lock()


def plex_client_id():
    """This installation's own client ID for plex.tv (it lists sign-ins per client), kept in DATA_DIR."""
    path = os.path.join(C.data_dir, "plex-client-id")
    try:
        with open(path, encoding="utf-8") as f:
            cid = f.read().strip()
        if cid:
            return cid
    except OSError:
        pass
    cid = f"{APP_NAME.lower()}-{os.urandom(12).hex()}"
    os.makedirs(C.data_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(cid)
    return cid


def plex_tv(method, path, token=None, **params):
    hdr = {"Accept": "application/json", "User-Agent": USER_AGENT, "X-Plex-Product": APP_NAME,
           "X-Plex-Version": VERSION, "X-Plex-Client-Identifier": plex_client_id()}
    if token:
        hdr["X-Plex-Token"] = token
    url = f"{PLEX_TV}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    req = urllib.request.Request(url, data=b"" if method == "POST" else None, method=method, headers=hdr)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read() or b"null")


def plex_library_folders(uri, token, timeout=5):
    """[(library title, folder)] of a Plex server; raises when it doesn't answer or refuses the token."""
    req = urllib.request.Request(f"{uri}/library/sections?{urllib.parse.urlencode({'X-Plex-Token': token})}",
                                 headers={"Accept": "application/json", "X-Plex-Product": APP_NAME,
                                          "X-Plex-Client-Identifier": plex_client_id()})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        mc = json.loads(r.read() or b"{}").get("MediaContainer") or {}
    return [(d.get("title") or "", loc.get("path") or "")
            for d in mc.get("Directory") or [] for loc in d.get("Location") or []]


def plex_suggest_path(folders):
    """The mount path as Plex sees it: the parent of library folders named like Mountarr's movies
    and series folders. Most matches win, then a parent called vod (Mountarr's own name)."""
    found = {}
    for title, path in folders:
        m = re.match(r"(.+)[/\\]([^/\\]+)[/\\]?$", path.strip())
        if m and m.group(2) in (C.movies_dir, C.series_dir):
            found.setdefault(m.group(1), {})[m.group(2)] = title
    if not found:
        return None, []
    best = max(found, key=lambda p: (len(found[p]), re.search(r"[/\\]vod$", p) is not None, "mountarr" in p.lower()))
    return best, sorted(set(found[best].values()))


def plex_pin_start():
    pin = plex_tv("POST", "/api/v2/pins", strong="true")
    now = time.time()
    with _plex_pins_lock:
        for k in [k for k, v in _plex_pins.items() if now - v["t"] > PLEX_PIN_TTL]:
            del _plex_pins[k]
        if len(_plex_pins) >= 20:
            raise Refused("Too many sign-ins at once, try again in a few minutes.")
        _plex_pins[str(pin["id"])] = {"t": now, "token": None, "servers": None}
    q = urllib.parse.urlencode({"clientID": plex_client_id(), "code": pin["code"],
                                "context[device][product]": APP_NAME})
    return {"id": pin["id"], "url": f"https://app.plex.tv/auth#?{q}"}


def _plex_pin(pin_id):
    with _plex_pins_lock:
        p = _plex_pins.get(str(pin_id))
    if not p or time.time() - p["t"] > PLEX_PIN_TTL:
        raise Refused("The Plex sign-in ran out. Start it again.")
    return p


def plex_pin_check(pin_id):
    """{"done": False} until the user confirmed the PIN, then the servers with their addresses."""
    p = _plex_pin(pin_id)
    if p["servers"] is None:
        token = (plex_tv("GET", f"/api/v2/pins/{int(pin_id)}") or {}).get("authToken")
        if not token:
            return {"done": False}
        servers = []
        for res in plex_tv("GET", "/api/v2/resources", token=token, includeHttps=1, includeRelay=0) or []:
            if "server" not in (res.get("provides") or "") or not res.get("owned"):
                continue  # only own servers: Mountarr's scans and collections need the owner
            uris = []
            for c in sorted(res.get("connections") or [], key=lambda c: not c.get("local")):
                if c.get("relay") or not c.get("uri"):
                    continue
                if c.get("local") and c.get("address") and c.get("port"):
                    # plain address first: plex.direct names fail where the router blocks them (DNS rebinding)
                    uris.append({"uri": f"http://{c['address']}:{c['port']}", "local": True})
                uris.append({"uri": c["uri"].rstrip("/"), "local": bool(c.get("local"))})
            seen = set()
            uris = [u for u in uris if not (u["uri"] in seen or seen.add(u["uri"]))]
            servers.append({"name": res.get("name") or "Plex", "uris": uris})

        def probe(u):
            try:
                u["folders"], u["ok"] = plex_library_folders(u["uri"], token), True
            except Exception as e:
                u["ok"] = False
                dlog("Plex sign-in:", u["uri"], "does not answer:", type(e).__name__)
        threads = [threading.Thread(target=probe, args=(u,), daemon=True) for s in servers for u in s["uris"]]
        for t in threads:  # all addresses at once: one that doesn't answer costs its timeout only once
            t.start()
        for t in threads:
            t.join(10)
        for srv in servers:
            ok = [u for u in srv["uris"] if u.get("ok")]
            srv["path"] = plex_suggest_path(ok[0].pop("folders")) if ok else None
            for u in srv["uris"]:
                u.pop("folders", None)
        with _plex_pins_lock:
            # the account token: Mountarr needs the owner for scans, collections and the watchlist
            p["token"], p["servers"] = token, servers
    out = []
    for s in p["servers"]:
        path, libs = s.get("path") or (None, [])
        out.append({"name": s["name"], "uris": [{"uri": u["uri"], "local": u["local"], "ok": u.get("ok", False)}
                                                for u in s["uris"]],
                    "path": path, "libraries": libs})
    return {"done": True, "servers": out}


def plex_pin_use(pin_id, server, uri, path):
    p = _plex_pin(pin_id)
    if not p["servers"] or not isinstance(server, int) or not 0 <= server < len(p["servers"]):
        raise Refused("Unknown server.")
    # the token only goes to an address plex.tv listed for this server
    if uri not in {u["uri"] for u in p["servers"][server]["uris"]}:
        raise Refused("Unknown address.")
    try:
        plex_library_folders(uri, p["token"], timeout=10)
    except Exception as e:
        raise Refused(f"Plex does not answer at {uri} ({type(e).__name__}).") from e
    result = api.api_post("settings", {"plex_url": uri, "plex_token": p["token"], "plex_library_path": str(path or ""),
                                   "plex_section_movies": "", "plex_section_series": ""})
    with _plex_pins_lock:
        _plex_pins.pop(str(pin_id), None)
    log(f"Plex: signed in, server {p['servers'][server]['name']} at {uri}")
    return result


def plex_scan(paths):
    if not state.S.plex_sections:
        state.S.plex_sections = plex_sections()
        if not state.S.plex_sections:
            log("Plex: no matching library found (check PLEX_LIBRARY_PATH / PLEX_SECTION_*)")
            return False
    by_top = {}
    for p in paths:
        by_top.setdefault(p.split("/")[0], []).append(p)
    for top, group in by_top.items():
        sid = state.S.plex_sections.get(top)
        if not sid:
            continue
        if len(group) <= 50:  # partial scans of just the new folders
            for p in group:
                plex_get(f"/library/sections/{sid}/refresh", path=f"{C.plex_library_path}/{p}")
        else:
            plex_get(f"/library/sections/{sid}/refresh")
        log(f"Plex: scan triggered for {len(group)} new folder(s) in '{top}'")
    return True


TRASH_WAIT = 1800  # after the last scan request: time for Plex to finish scanning


_trash = {"scan": 0.0}  # when Mountarr last sent new folders to Plex


def plex_trash_count(sid, kind):
    """(items in the trash, all items) of a library: movies, or episodes and shows."""
    page = {"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 0}
    trashed = total = 0
    for typ in ((1,) if kind == "movie" else (4, 2)):
        t = plex_json("GET", f"/library/sections/{sid}/all", type=typ, trash=1, **page).get("totalSize")
        n = plex_json("GET", f"/library/sections/{sid}/all", type=typ, **page).get("totalSize")
        if t is None or n is None:
            return None, None
        trashed, total = max(trashed, int(t)), max(total, int(n))
    return trashed, total


def plex_trash_tick():
    """Empties the trash of Mountarr's Plex libraries once a scan Mountarr sent has had time to
    finish, like Plex's "Empty trash automatically after every scan", but only when the built-in
    mount worked the whole time and only a few titles are in the trash. A mount problem during a
    scan puts titles in the trash, and emptying it then would lose them with their watch state."""
    sent = _trash["scan"]
    if not sent or time.time() - sent < TRASH_WAIT or state.S.plex_new or state.S.hold:
        return
    _trash["scan"] = 0.0
    if mount.M.state != "mounted" or not mount.M.since or mount.M.since > sent:
        log("Plex: trash not emptied, the mount was not up during the whole scan")
        return
    busy = [d for d in plex_json("GET", "/library/sections").get("Directory") or []
            if str(d.get("key")) in {str(v) for v in state.S.plex_sections.values()} and d.get("refreshing")]
    if busy:
        _trash["scan"] = time.time() - TRASH_WAIT + 600  # still scanning: look again in 10 minutes
        return
    for top, sid in state.S.plex_sections.items():
        kind = "movie" if top == C.movies_dir else "series"
        trashed, total = plex_trash_count(sid, kind)
        if not trashed:
            continue
        if trashed > max(20, total * 0.05):
            log(f"Plex: trash of '{top}' not emptied, {trashed} of {total} items are in it. "
                "Check the mount, then empty it in Plex")
            continue
        plex_json("PUT", f"/library/sections/{sid}/emptyTrash")
        log(f"Plex: emptied the trash of '{top}' ({trashed} items)")


def jellyfin_json(method, path, body=None, timeout=60, **params):
    """Jellyfin and Emby share this API. Both headers: Emby reads X-Emby-Token, newer Jellyfin only
    the Authorization one."""
    url = f"{C.jellyfin_url}{path}" + (f"?{urllib.parse.urlencode(params, safe=',')}" if params else "")
    data = json.dumps(body).encode() if body is not None else b"" if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json", "Accept": "application/json", "X-Emby-Token": C.jellyfin_api_key,
        "Authorization": f'MediaBrowser Token="{C.jellyfin_api_key}"', "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        e.where = f"{method} {path}"  # which call the server refused, for the log
        raise
    return json.loads(raw) if raw.strip() else {}


def jellyfin_post(path, body=None):
    jellyfin_json("POST", path, body)


_JF_NAMES = {}


def jellyfin_name(ask=True):
    """"Jellyfin" or "Emby": they share the API, only Jellyfin names itself in /System/Info/Public.
    ask=False: only what an earlier question found out, never waits for the server."""
    url = C.jellyfin_url
    if url not in _JF_NAMES and ask:
        try:
            product = str(jellyfin_json("GET", "/System/Info/Public", timeout=5).get("ProductName") or "")
            _JF_NAMES[url] = "Jellyfin" if "jellyfin" in product.lower() else "Emby"
        except Exception:
            pass
    return _JF_NAMES.get(url, "Jellyfin/Emby")


def jellyfin_scan(paths):
    """Jellyfin and Emby share this API: report new folders, or refresh all libraries."""
    if C.jellyfin_library_path and len(paths) <= 500:
        jellyfin_post("/Library/Media/Updated", {"Updates": [
            {"Path": f"{C.jellyfin_library_path}/{p}", "UpdateType": "Created"} for p in paths]})
        log(f"{jellyfin_name()}: reported {len(paths)} new folder(s)")
    else:
        jellyfin_post("/Library/Refresh")
        log(f"{jellyfin_name()}: library refresh triggered ({len(paths)} new folder(s))")
    return True


def scan_tick():
    now = time.time()
    forced, state.S.plex_force = state.S.plex_force, False
    if not forced and now - state.S.plex_last_scan < C.plex_scan_interval:
        return
    with state.S.lock:
        ready = [p for p, t in state.S.plex_new.items() if forced or now - t >= C.plex_scan_delay]
    if not ready:
        return
    state.S.plex_last_scan = now
    done = True
    for name, enabled, fn in (("Plex", C.plex_enabled, plex_scan), ("Jellyfin/Emby", C.jellyfin_enabled, jellyfin_scan)):
        if not enabled:
            continue
        try:
            ok = fn(ready)
            done = ok and done
            if ok and fn is plex_scan:
                _trash["scan"] = time.time()
        except Exception as e:
            done = False
            log(f"{name}: scan request failed:", type(e).__name__, e)
    if done:
        with state.S.lock:
            for p in ready:
                state.S.plex_new.pop(p, None)


def update_loop():
    """Twice a day: ask GitHub for the latest release (only the version number is used)."""
    while True:
        if C.update_check:
            try:
                req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                             headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    tag = str(json.load(r).get("tag_name", ""))
                if re.fullmatch(r"v?\d+(\.\d+)*", tag):
                    state.S.latest_version = tag.lstrip("v")
                    if version_tuple(state.S.latest_version) > version_tuple(VERSION):
                        log(f"Update available: {APP_NAME} {state.S.latest_version} (running {VERSION})")
            except Exception as e:
                dlog("Update check failed:", type(e).__name__)
        time.sleep(12 * 3600)


def version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])
