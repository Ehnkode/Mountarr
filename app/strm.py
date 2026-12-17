""".strm export (Jellyfin / Emby / Kodi)."""
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

from config import C, log, save_settings
from names import html_escape, title_year
import state


# --------------------------------------------------------------------------- #
# .strm export (Jellyfin / Emby / Kodi)
# --------------------------------------------------------------------------- #
_strm_lock = threading.Lock()


_strm_state = {"written": None, "next": None, "running": False, "waiting": False}


def strm_schedule(files):
    """Run strm_sync in the background; coalesce while one is running."""
    with _strm_lock:
        _strm_state["next"] = files
        if _strm_state["running"]:
            return
        _strm_state["running"] = True
    threading.Thread(target=_strm_runner, daemon=True).start()


def _strm_runner():
    while True:
        with _strm_lock:
            files = _strm_state["next"]
            _strm_state["next"] = None
            if files is None:
                _strm_state["running"] = False
                return
        try:
            strm_sync(files)
        except Exception as e:
            log("STRM export failed:", type(e).__name__, e)


def strm_base():
    """Mountarr's address for the links, "direct" for links to the source, "" while unknown."""
    if C.strm_base_url.lower() == "direct":
        return "direct"
    return C.strm_base_url or C.strm_detected_url


def remember_address(headers):
    """The address the web UI was opened with: the media server most likely reaches Mountarr
    there too. Only used while STRM_BASE_URL is empty; never localhost (a tunnel, not the LAN)."""
    if not C.strm_enabled or C.strm_base_url or C.strm_detected_url:
        return
    host = (headers.get("X-Forwarded-Host") or headers.get("Host") or "").split(",")[0].strip()
    name = host[1:].split("]")[0] if host.startswith("[") else host.rsplit(":", 1)[0]
    if not re.fullmatch(r"[\w.\-:\[\]]+", host) or name in ("localhost", "::1") or name.startswith("127."):
        return
    proto = (headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip().lower()
    C.strm_detected_url = f"{'https' if proto == 'https' else 'http'}://{host}"
    _strm_state["waiting"] = False
    save_settings()
    log(f"STRM export: links point at {C.strm_detected_url} (the web UI's address, change it in Settings)")
    state._mark_changed()


def strm_url(path, f):
    base = strm_base()
    if base == "direct":
        return f["url"]
    if not base:
        return None
    tok = f"{urllib.parse.quote(C.auth_token)}/" if C.auth_token else ""
    return f"{base}/{tok}{urllib.parse.quote(path)}"


NFO_MARK = "<!-- written by mountarr -->"


def nfo_text(tag, item, kind):
    """A small .nfo: enough for Jellyfin, Emby and Kodi to match the right title. Plot, cast and
    the rest come from their own metadata sources."""
    title, year = title_year(item["name"], item.get("year"), state.S.strip_re)
    t = str(item.get("tmdb") or "").strip()
    rows = [f"  <title>{html_escape(title)}</title>"]
    if year:
        rows.append(f"  <year>{year}</year>")
    if t.isdigit() and t != "0":
        rows.append(f'  <uniqueid type="tmdb" default="true">{t}</uniqueid>')
        rows.append(f"  <tmdbid>{t}</tmdbid>")
    img = str(item.get("img") or "")
    if img.startswith(("http://", "https://")):
        rows.append(f'  <thumb aspect="poster">{html_escape(img)}</thumb>')
    return "\n".join(['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', NFO_MARK,
                      f"<{tag}>", *rows, f"</{tag}>"])


def _ours(full):
    """True when the .nfo at `full` was written by Mountarr (or is missing). A media server that
    saves its own .nfo files keeps them."""
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as fh:
            return NFO_MARK in fh.read(4096)
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _inside(root, rel):
    full = os.path.realpath(os.path.join(root, rel))
    return full if full.startswith(os.path.realpath(root) + os.sep) else None


def strm_wanted(files):
    """relative path -> content of every file the export should hold; None while the address
    for the links is unknown."""
    root = C.strm_dir
    want = {}
    for path, f in files.items():
        rel = path.rsplit(".", 1)[0] + ".strm"
        if not _inside(root, rel):
            continue
        url = strm_url(path, f)
        if url is None:
            return None
        want[rel] = url
        item = f.get("item")
        if C.strm_nfo and item:
            if f["key"].startswith("m"):
                want[rel[:-5] + ".nfo"] = nfo_text("movie", item, "movie")
            else:
                show = "/".join(path.split("/")[:2])
                if show.count("/") == 1 and _inside(root, show + "/tvshow.nfo"):
                    want.setdefault(show + "/tvshow.nfo", nfo_text("tvshow", item, "series"))
    return want


def strm_sync(files):
    root = C.strm_dir
    if not root or os.path.realpath(root) in ("/", os.path.realpath(C.data_dir), "/app"):
        log(f"STRM export: refusing unsafe folder {root!r}")
        return
    want = strm_wanted(files)
    if want is None:
        if not _strm_state.get("waiting"):
            log("STRM export waits for Mountarr's address: open the web UI once or set it in "
                "Settings > .strm export")
        _strm_state["waiting"] = True
        return
    _strm_state["waiting"] = False
    written = _strm_state["written"]
    if written is None:  # first run: read what is already on disk
        written = {}
        for dp, _, fns in os.walk(root):
            for fn in fns:
                if fn.endswith((".strm", ".nfo")):
                    full = os.path.join(dp, fn)
                    try:
                        with open(full, "r", encoding="utf-8", errors="replace") as fh:
                            text = fh.read().strip()
                    except OSError:
                        continue
                    if fn.endswith(".strm") or NFO_MARK in text:
                        written[os.path.relpath(full, root)] = text
    if want == written:
        return
    added = removed = 0
    failed = []
    for rel, text in want.items():
        if written.get(rel) != text:
            full = os.path.join(root, rel)
            if rel.endswith(".nfo") and not _ours(full):
                continue  # the media server's own .nfo
            try:  # one name the file system refuses must not stop the rest
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as fh:
                    fh.write(text + "\n")
            except OSError as e:
                failed.append(f"{rel} ({e.strerror or type(e).__name__})")
                continue
            written[rel] = text
            added += rel.endswith(".strm")
    if failed:
        log(f"STRM export: {len(failed)} files not written, first: {failed[0]}")
    for rel in [r for r in written if r not in want]:
        full = _inside(root, rel)
        try:
            if not full or not full.endswith((".strm", ".nfo")):
                raise OSError("outside export folder")
            if full.endswith(".nfo") and not _ours(full):
                raise OSError("taken over by the media server")
            os.remove(full)
            d = os.path.dirname(full)
            while d.startswith(root) and d != root and not os.listdir(d):
                os.rmdir(d)
                d = os.path.dirname(d)
        except OSError:
            pass
        removed += rel.endswith(".strm")
        del written[rel]
    _strm_state["written"] = written
    log(f"STRM export: {added} written/updated, {removed} removed, "
        f"{sum(1 for r in want if r.endswith('.strm'))} total")
