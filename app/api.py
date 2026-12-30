"""Web UI API."""
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from config import _log_lock, APP_NAME, C, dlog, LOG_BUFFER, Refused, retry_after, save_settings, VERSION, WEEK
from names import base_name, id_sort, title_year
import upstream
import state
import mount
import hcache
import activity
import warmup
import catalog
import strm
import mediaserver
import colls
import seerr
import sonarr
import workers
import web


_info_cache = {}  # (kind, id) -> (when, info) from get_vod_info / get_series_info


def _secs(v):
    """Seconds from 2841, "2841" or "00:47:21"; 0 when unknown."""
    v = str(v or "").strip()
    if v.isdigit():
        return int(v)
    hms = v.split(":")
    if 2 <= len(hms) <= 3 and all(x.isdigit() for x in hms):
        n = 0
        for x in hms:
            n = n * 60 + int(x)
        return n
    return 0


def episode_info(raw):
    """id -> {title, secs, date, plot} from get_series_info's "episodes" (a dict of seasons or one list)."""
    groups = raw.values() if isinstance(raw, dict) else [raw] if isinstance(raw, list) else []
    out = {}
    for lst in groups:
        for ep in lst if isinstance(lst, list) else []:
            if not isinstance(ep, dict) or not catalog.id_ok(ep.get("id")):
                continue
            i = ep.get("info") if isinstance(ep.get("info"), dict) else {}
            date = str(i.get("releasedate") or i.get("air_date") or i.get("releaseDate") or "").strip()[:10]
            out[str(ep["id"])] = {"title": str(ep.get("title") or i.get("name") or "").strip(),
                                  "secs": _secs(i.get("duration_secs")) or _secs(i.get("duration")),
                                  "date": date if re.match(r"\d{4}-\d{2}-\d{2}$", date) else "",
                                  "plot": str(i.get("plot") or "").strip()[:400]}
    return out


_SXE = re.compile(r"\bS\d{1,3}\s*E\d{1,4}\b", re.I)


def episode_name(raw, show):
    """The episode's own name: "Show - S01E02 - The Visit" -> "The Visit"; "" when the source has none."""
    t = (raw or "").strip()
    m = _SXE.search(t)
    if m:
        t = t[m.end():]
    elif show and t.lower().startswith(show.lower()):
        t = t[len(show):]
    t = t.strip(" -–—:|.,_")
    return "" if not t or t.lower() == (show or "").lower() else t


def source_info(kind, sid):
    """Plot, genre, runtime, director and cast from the source, asked once per title and kept a day."""
    k = (kind, str(sid))
    hit = _info_cache.get(k)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    action, param = ("get_vod_info", "vod_id") if kind == "movie" else ("get_series_info", "series_id")
    q = {"username": C.user, "password": C.password, "action": action, param: sid}
    with upstream.upstream_request(f"{C.xtream_url}/player_api.php?{urllib.parse.urlencode(q)}", timeout=15) as r:
        d = json.loads(r.read().decode("utf-8", "replace") or "{}")
    i = (d.get("info") if isinstance(d, dict) else None) or {}
    if not isinstance(i, dict):
        i = {}

    def first(*names):
        for n in names:
            v = i.get(n)
            if isinstance(v, list):
                v = ", ".join(str(x) for x in v if x)
            if v not in (None, "", "0", 0):
                return str(v).strip()
        return ""

    runtime = ""
    secs = first("duration_secs")
    if secs.isdigit() and int(secs) > 0:
        runtime = f"{int(secs) // 3600} h {int(secs) % 3600 // 60} min" if int(secs) >= 3600 else f"{int(secs) // 60} min"
    elif first("duration"):
        hms = first("duration").split(":")
        if len(hms) == 3 and all(x.isdigit() for x in hms):
            h, m = int(hms[0]), int(hms[1])
            runtime = f"{h} h {m} min" if h else f"{m} min"
    elif first("episode_run_time").isdigit():
        runtime = f"{first('episode_run_time')} min per episode"
    info = {"plot": first("plot", "description"), "genre": first("genre"), "runtime": runtime,
            "director": first("director"), "cast": first("cast", "actors"), "country": first("country"),
            "released": first("releasedate", "releaseDate", "release_date")}
    if kind == "series":
        info["episodes"] = episode_info(d.get("episodes") if isinstance(d, dict) else None)
    _info_cache[k] = (time.time(), info)
    while len(_info_cache) > 500:
        _info_cache.pop(next(iter(_info_cache)))
    return info


def title_details(kind, key):
    with state.S.lock:
        state.S._prepare_selection()
        items = [it for it in (state.S.movies if kind == "movie" else state.S.series) if state.S.title_key(kind, it) == key]
        if not items:
            raise KeyError(key)
        names = state.S.categories.get(kind, {})
        it0 = sorted(items, key=lambda x: (not x.get("img"), id_sort(x)))[0]
        title, year = title_year(it0["name"], it0.get("year"), state.S.strip_re)
        if kind == "movie":
            keys = {f"m{it['id']}" for it in items}
            eps = {}
        else:
            eps = {f"e{e['id']}": e for it in items for e in (state.S.series_info.get(str(it["id"])) or {}).get("eps", [])}
            keys = set(eps)
            missing = gaps(list(eps.values()))
        cached = {n.split("-", 1)[0] for n in list(hcache.HC.index)}  # file keys with parts in the header cache
        files = []
        for path, f in state.S.files.items():
            if f["key"] in keys:
                size = state.S.sizes.get(f["key"])
                x = {"path": path, "size": size, "visible": path in state.S.visible,
                     "state": "ready" if size else "unreachable" if f["key"] in state.S.failures else "waiting",
                     "cached": bool(size) and hcache.HC.key(f) in cached}
                if x["state"] == "unreachable":
                    x["why"] = upstream.reason_text(state.S.fail_reason.get(f["key"]))
                    x["checks"] = state.S.failures[f["key"]][1]
                if f["key"] in eps:
                    x.update(id=eps[f["key"]]["id"], s=eps[f["key"]]["s"], e=eps[f["key"]]["e"])
                files.append(x)
        d = {"key": key, "kind": kind, "title": title, "year": year, "rating": next((it.get("rating") for it in items
             if it.get("rating")), None), "poster": f"api/poster/{kind}/{urllib.parse.quote(str(it0['id']))}"
             if it0.get("img") else "", "categories": sorted({names.get(str(it.get("cat")), "") for it in items} - {""}),
             "added": max(it.get("added") or 0 for it in items), "visible": any(state.S.selected(kind, it) for it in items),
             "picked": "include" if key in state.S._inc_titles else "exclude" if key in state.S._exc_titles else "",
             "plot": it0.get("plot") or "", "mode": C.mode}
        if kind == "series":
            d["missing"] = {str(k): v for k, v in missing.items()}
            d["sonarr"] = seerr.SEERR.sonarr.enabled()
            d["requests"] = {f"{e['s']}:{e['e']}": {"state": e["state"], "note": e.get("note", "")} for e in state.S.seerr.values()
                             if e["kind"] == "episode" and e["key"] == key and e.get("state") in ("requested", "done")}
    files.sort(key=lambda x: x["path"])
    if kind == "movie":
        d["files"] = files
    else:
        d["episodes"] = {"total": len(files), "ready": sum(1 for x in files if x["state"] == "ready"),
                         "seasons": len({x["path"].split("/")[2] for x in files if x["path"].count("/") >= 3})}
    d["failed"] = sum(1 for x in files if x["state"] == "unreachable")
    d["collections"] = colls.COL.of_title(kind, key)
    try:
        d["info"] = dict(source_info(kind, it0["id"]))
    except Exception as e:
        dlog("Title info not read:", type(e).__name__)
        d["info"] = {}
    if not d["info"].get("plot") and d["plot"]:
        d["info"]["plot"] = d["plot"]
    if kind == "series":
        names = d["info"].pop("episodes", None) or {}
        d["eps"] = []
        for x in sorted(files, key=lambda x: (x.get("s", 0), x.get("e", 0), x["path"])):
            m = names.get(x.pop("id", None)) or {}
            d["eps"].append(dict(x, title=episode_name(m.get("title"), title), secs=m.get("secs") or 0,
                                 date=m.get("date") or "", plot=m.get("plot") or ""))
    return d


def unreachable_list():
    """Titles in the library the source failed to deliver, with the reason and how often the
    lookup failed (6 h, 12 h, 18 h, then daily apart). For scripts, not shown in the UI."""
    with state.S.lock:
        bad = {k: v for k, v in state.S.failures.items() if k not in state.S.sizes}
        inlib = {f["key"] for f in state.S.files.values()}
        names, out = state.S.categories, []
        for kind, items in (("movie", state.S.movies), ("series", state.S.series)):
            for it in items:
                if kind == "movie":
                    eps = [(f"m{it['id']}", None)]
                else:
                    eps = [(f"e{e['id']}", e) for e in (state.S.series_info.get(str(it["id"])) or {}).get("eps", [])]
                for k, e in eps:
                    if k not in bad or k not in inlib:
                        continue
                    title, year = title_year(it["name"], it.get("year"), state.S.strip_re)
                    row = {"kind": kind, "title": title, "year": year, "key": state.S.title_key(kind, it),
                           "category": names.get(kind, {}).get(str(it.get("cat")), ""), "id": k[1:],
                           "reason": upstream.reason_text(state.S.fail_reason.get(k)) or "unreachable",
                           "checks": bad[k][1], "last_check": int(bad[k][0])}
                    if e:
                        row.update(season=e["s"], episode=e["e"])
                    out.append(row)
    return sorted(out, key=lambda r: (r["kind"], r["title"].lower(), r.get("season", 0), r.get("episode", 0)))


def gaps(eps):
    """season -> episode numbers missing between 1 and the highest one the source has (no specials)."""
    seen = {}
    for e in eps:
        if e.get("s"):
            seen.setdefault(e["s"], set()).add(e["e"])
    # numbers far above the episode count (e.g. dates as 20240101) are no gaps
    return {s: [n for n in range(1, max(nums) + 1) if n not in nums]
            for s, nums in sorted(seen.items()) if len(nums) < max(nums) <= len(nums) + 2000}


def cat_name(names, cid):
    """A category's name; the source sent none for it, or none at all for the title."""
    return names.get(cid) or ("No category" if cid in ("", "None") else f"Category {cid}")


def api_get(name, q):
    if name == "status":
        return status()
    if name == "activity":
        out = activity.ACT.info()
        out["cache"] = hcache.HC.info()
        out["warmup"] = warmup.WARM.info()
        return out
    if name == "settings":
        d = C.editable()
        try:
            catalog.account_info()
        except Exception as e:
            dlog("Account info not read:", type(e).__name__)
        d["_readonly"] = {"account": {k: v for k, v in state.S.account.items() if k != "t"},
                          "strm_url": strm.strm_base(), "auth_token_set": bool(C.auth_token), "ui_password_set": web.UIP.is_set(),
                          "ui_password_env": bool(C.ui_password), "data_dir": C.data_dir, "version": VERSION, "mount": mount.M.info(),
                          "header_cache": hcache.HC.info(), "watchlist": state.WL.info(), "collections": colls.COL.info(),
                          "seerr": seerr.SEERR.info()}
        return d
    if name == "categories":
        out = {}
        with state.S.lock:
            for kind, items in (("movie", state.S.movies), ("series", state.S.series)):
                counts = {}
                for it in items:
                    counts[str(it.get("cat"))] = counts.get(str(it.get("cat")), 0) + 1
                names = state.S.categories.get(kind, {})
                ids = set(names) | set(counts)
                if C.mode == "selected":
                    on = {str(x) for x in C.included_categories.get(kind, [])}
                    rows = [{"id": i, "name": cat_name(names, i), "count": counts.get(i, 0), "on": i in on} for i in ids]
                else:
                    off = {str(x) for x in C.disabled_categories.get(kind, [])}
                    rows = [{"id": i, "name": cat_name(names, i), "count": counts.get(i, 0), "on": i not in off} for i in ids]
                coll = {str(x) for x in C.collection_categories.get(kind, [])}
                marks = C.marked_categories if kind == "movie" else {}
                for r in rows:
                    r["coll"], r["mark"] = r["id"] in coll, marks.get(r["id"], "")
                out[kind] = sorted((r for r in rows if r["count"]), key=lambda r: r["name"].lower())
        out["mode"] = C.mode
        out["name_rule"] = {"regex": C.exclude_title_regex, "mark": C.exclude_title_mark}
        out["plex"] = bool(C.plex_url and C.plex_token)
        return out
    if name == "title":  # the detail window of a poster
        return title_details("series" if q.get("kind") == "series" else "movie", q.get("key", ""))
    if name == "collections_page":
        servers = colls.COL.servers()
        return {"list": colls.COL.overview(), "status": colls.COL.status, "status_jf": colls.COL.status_jf, "plex": "plex" in servers,
                "jellyfin": "jellyfin" in servers,
                "jf_name": mediaserver.jellyfin_name(ask=False) if "jellyfin" in servers else ""}
    if name == "collection":
        return colls.COL.titles(q.get("id", ""))
    if name == "custom_collections":  # our own collections, for the poster browser
        return {cid: {"title": c.get("title"), "kind": c.get("kind"), "keys": c.get("keys") or []}
                for cid, c in C.collection_custom.items()}
    if name == "logs":
        after = int(q.get("after", 0) or 0)
        with _log_lock:
            lines = [{"n": n, "t": t} for n, t in LOG_BUFFER if n > after]
        return {"lines": lines}
    if name == "seerr":
        return seerr.SEERR.info(max(1, int(q.get("limit", 10))), max(0, int(q.get("removed", 0))))
    if name == "sonarr":  # what the settings page offers for new shows
        try:
            return seerr.SEERR.sonarr.options()
        except (seerr.Stop, sonarr.Failed) as e:
            raise Refused(str(e)) from e
    if name == "name_rule":
        return state.S.name_rule(check_regex(q.get("regex", "").strip()))
    if name == "unreachable":
        return {"items": unreachable_list()}
    if name == "titles":
        kind = "series" if q.get("kind") == "series" else "movie"
        needle = q.get("q", "").strip().lower()
        cat = q.get("cat", "")
        only = q.get("filter", "")  # "", "visible", "hidden", "picked", "failed", "gaps", "new", "gone"
        offset, limit = int(q.get("offset", 0)), min(200, int(q.get("limit", 60)))
        if only == "gone":
            with state.S.lock:
                rows = [{"key": k, "title": g["title"], "year": g["year"], "label": base_name(g["title"], g["year"]),
                         "category": g.get("cat", ""), "rating": g.get("rating"), "gone": g["at"], "added": g["at"],
                         "poster": f"api/poster/gone/{urllib.parse.quote(k)}" if g.get("img") else ""}
                        for k, g in state.S.gone.items() if g["kind"] == kind and g["at"] > time.time() - WEEK
                        and (not cat or g.get("cid") == cat)
                        and (not needle or needle in base_name(g["title"], g["year"]).lower())]
            rows.sort(key=lambda g: (-g["gone"], g["label"].lower()) if q.get("sort") != "title" else g["label"].lower())
            return {"total": len(rows), "items": rows[offset:offset + limit], "mode": C.mode}
        week_ago = time.time() - WEEK
        with state.S.lock:
            state.S._prepare_selection()
            items = state.S.movies if kind == "movie" else state.S.series
            names = state.S.categories.get(kind, {})
            groups = {}
            for it in items:
                if cat and str(it.get("cat")) != cat:
                    continue
                key = state.S.title_key(kind, it)
                title, year = title_year(it["name"], it.get("year"), state.S.strip_re)
                disp = base_name(title, year)
                if needle and needle not in disp.lower() and needle not in str(it.get("name") or "").lower():
                    continue
                g = groups.setdefault(key, {"key": key, "title": title, "year": year, "label": disp,
                                            "category": names.get(str(it.get("cat")), ""),
                                            "visible": False, "files": 0, "sized": 0, "poster": "",
                                            "added": 0, "rating": None, "failed": 0,
                                            "missing": 0})
                if it.get("img") and not g["poster"]:
                    g["poster"] = f"api/poster/{kind}/{urllib.parse.quote(it['id'])}"
                g["added"] = max(g["added"], it.get("added") or 0)
                g["rating"] = g["rating"] or it.get("rating")
                g["visible"] = g["visible"] or state.S.selected(kind, it)
                if state.S.left_out(it):  # not in the folder and never looked up: no part of "ready"
                    continue
                if kind == "movie":
                    g["files"] += 1
                    k = f"m{it['id']}"
                    g["sized"] += 1 if k in state.S.sizes else 0
                    g["failed"] += 1 if k in state.S.failures and k not in state.S.sizes else 0
                else:
                    eps = (state.S.series_info.get(str(it["id"])) or {}).get("eps", [])
                    g["added"] = max([g["added"]] + [e.get("added") or 0 for e in eps])
                    g["files"] += len(eps)
                    g["missing"] += sum(len(v) for v in gaps(eps).values())
                    for e in eps:
                        k = f"e{e['id']}"
                        if k in state.S.sizes:
                            g["sized"] += 1
                        elif k in state.S.failures:
                            g["failed"] += 1
            inc, exc = state.S._inc_titles, state.S._exc_titles
            rows = []
            for g in groups.values():
                g["picked"] = "include" if g["key"] in inc else "exclude" if g["key"] in exc else ""
                if only == "visible" and not g["visible"] or only == "hidden" and g["visible"] \
                        or only == "picked" and not g["picked"] or only == "failed" and not g["failed"] \
                        or only == "gaps" and not g["missing"] or only == "new" and g["added"] <= week_ago:
                    continue
                rows.append(g)
        if q.get("sort") == "added":
            rows.sort(key=lambda g: -g["added"])
        elif q.get("sort") == "rating":
            rows.sort(key=lambda g: -(g["rating"] or 0))
        else:
            rows.sort(key=lambda g: g["label"].lower())
        return {"total": len(rows), "items": rows[offset:offset + limit], "mode": C.mode}
    raise KeyError(name)


# a saved secret only goes to the address it was entered for: whoever changes the address
# enters the secret again, so the UI cannot be used to send it somewhere else
SECRET_FOR_URL = {"xtream_url": ("password", "the source password"),
                  "plex_url": ("plex_token", "the Plex token"),
                  "jellyfin_url": ("jellyfin_api_key", "the Jellyfin/Emby API key"),
                  "seerr_url": ("seerr_api_key", "the Seerr API key"),
                  "sonarr_url": ("sonarr_api_key", "the Sonarr API key")}


def check_regex(text):
    try:
        re.compile(text)
    except re.error as e:
        raise Refused(f"Not a valid regex: {e}") from e
    return text


def check_secrets(body):
    for url_key, (secret, label) in SECRET_FOR_URL.items():
        if url_key not in body:
            continue
        new = str(body[url_key]).strip().rstrip("/")
        attr = C.EDITABLE[url_key][0]
        if new == getattr(C, attr) or not getattr(C, C.EDITABLE[secret][0]):
            continue
        if str(body.get(secret, "********")) == "********":
            raise Refused(f"New address: enter {label} again.")


def api_post(name, body):
    if name == "plex_signin":
        return mediaserver.plex_pin_start()
    if name == "plex_signin_check":
        return mediaserver.plex_pin_check(body.get("id"))
    if name == "plex_signin_use":
        return mediaserver.plex_pin_use(body.get("id"), body.get("server"), body.get("uri"), body.get("path"))
    if name == "settings":
        check_secrets(body)
        for k in ("name_strip_regex", "exclude_title_regex"):
            check_regex(str(body.get(k) or ""))
        changed = C.apply(body)
        save_settings()
        state.S.slots.limit = C.connection_limit
        with state.S.slots.cv:
            state.S.slots.cv.notify_all()
        workers.ensure_workers()
        warn = []
        if changed & {"movies_dir", "series_dir", "name_strip_regex", "add_tmdb_tag", "merge_versions"}:
            warn.append("File paths changed: your media server will see moved files and needs a rescan.")
        if changed & {"plex_url", "plex_token", "plex_library_path", "plex_section_movies", "plex_section_series"}:
            state.S.plex_sections = {}
        source = changed & {"xtream_url", "user", "password"}
        if source:  # another source or login: its catalog may well be smaller, no confirmation
            with state.S.lock:
                state.S.trust_next, state.S.hold, state.S.account = True, None, {}
        state._mark_changed(catalog=bool(source or changed & {"enable_movies", "enable_series"}))
        if "strm_enabled" in changed or "strm_dir" in changed:
            strm._strm_state["written"] = None
        if changed & {"watchlist_plex", "trakt_client_id", "trakt_list", "plex_token"}:
            state.WL.wake.set()
        if any(k.startswith(("seerr_", "sonarr_")) for k in changed):
            seerr.SEERR.check()
        if any(k.startswith("collection_") for k in changed) or changed & {"plex_url", "plex_token"}:
            colls.COL.wake.set()
        if "header_cache_gb" in changed:
            threading.Thread(target=hcache.HC.trim, daemon=True).start()
        return {"changed": sorted(changed), "warnings": warn}
    if name == "categories":
        kind = "series" if body.get("kind") == "series" else "movie"
        ids = {str(x) for x in body["ids"]} if isinstance(body.get("ids"), list) else {str(body.get("id"))}
        if "collection" in body:  # make a Plex collection of these categories, or stop
            lst = {str(x) for x in C.collection_categories.get(kind, [])}
            lst = lst | ids if body["collection"] else lst - ids
            C.collection_categories = dict(C.collection_categories, **{kind: sorted(lst)})
            save_settings()
            colls.COL.wake.set()
            return {"ok": True}
        if "mark" in body:  # the movies of these categories become an edition with this name, "" = no longer
            if kind == "movie":
                mark = str(body["mark"] or "").strip()[:32]
                C.marked_categories = {k: v for k, v in C.marked_categories.items() if k not in ids}
                if mark:
                    C.marked_categories.update(dict.fromkeys(ids, mark))
                save_settings()
                state._mark_changed()
            return {"ok": True}
        on = bool(body.get("on"))
        if C.mode == "selected":
            lst = {str(x) for x in C.included_categories.get(kind, [])}
            lst = lst | ids if on else lst - ids
            C.included_categories = dict(C.included_categories, **{kind: sorted(lst)})
        else:
            lst = {str(x) for x in C.disabled_categories.get(kind, [])}
            lst = lst - ids if on else lst | ids
            C.disabled_categories = dict(C.disabled_categories, **{kind: sorted(lst)})
        save_settings()
        state._mark_changed()
        return {"ok": True}
    if name == "collections":
        return {"ok": True, "id": colls.COL.change(str(body.get("id")), body)}
    if name == "titles":
        key, action = str(body.get("key")), body.get("action")
        if action == "retry":
            return {"ok": True, "retrying": retry_title(key)}
        inc, exc = set(C.included_titles), set(C.excluded_titles)
        inc.discard(key)
        exc.discard(key)
        if action == "include":
            inc.add(key)
        elif action == "exclude":
            exc.add(key)
        C.included_titles, C.excluded_titles = sorted(inc), sorted(exc)
        save_settings()
        state._mark_changed()
        kind = "series" if key.startswith("s:") else "movie"
        with state.S.lock:  # what the rules make of it now, for the poster
            state.S._prepare_selection()
            return {"ok": True, "visible": any(state.S.title_key(kind, it) == key and state.S.selected(kind, it)
                                               for it in (state.S.movies if kind == "movie" else state.S.series))}
    if name == "action":
        a = body.get("action")
        if a == "refresh_catalog":
            state._mark_changed(catalog=True)
        elif a == "accept_catalog":  # the smaller catalog the source sends is right
            with state.S.lock:
                hold = state.S.hold
            if not hold:
                return {"ok": False, "error": "Nothing waiting"}
            catalog.apply_catalog(hold["movies"], hold["series"], hold["cats"])
        elif a == "ack_categories":
            with state.S.lock:
                state.S.cat_changes = {}
                state.S.dirty_state = True
        elif a == "watchlist":
            state.WL.wake.set()
        elif a == "seerr":
            seerr.SEERR.check()
        elif a == "request_episode":
            return seerr.SEERR.request_episode(str(body.get("key")), body.get("s"), body.get("e"))
        elif a == "seerr_remove":
            seerr.SEERR.remove(str(body.get("id")))
        elif a == "seerr_restore":
            seerr.SEERR.restore(str(body["id"]) if body.get("id") else None)
        elif a == "collections":
            colls.COL.wake.set()
        elif a == "retry_failed":
            with state.S.lock:
                state.S.failures = {}
            workers._spared.clear()  # a fresh start: every title gets its second chance again
            state._mark_changed()
        elif a in ("plex_scan", "scan"):
            if not C.scan_enabled:
                return {"ok": False, "error": "No media server connected (set up Plex or Jellyfin/Emby in Settings)"}
            with state.S.lock:
                for p in state.S.visible:
                    state.S.plex_new.setdefault("/".join(p.split("/")[:2]), 0)
                state.S.plex_force = True
        else:
            raise KeyError(a)
        return {"ok": True}
    raise KeyError(name)


def retry_title(key):
    """Forget the failures of one title and look it up next."""
    kind = "series" if key.startswith("s:") else "movie"
    with state.S.lock:
        keys = set()
        for it in (state.S.series if kind == "series" else state.S.movies):
            if state.S.title_key(kind, it) != key:
                continue
            if kind == "movie":
                keys.add(f"m{it['id']}")
            else:
                keys |= {f"e{e['id']}" for e in (state.S.series_info.get(str(it["id"])) or {}).get("eps", [])}
        keys = {k for k in keys if k in state.S.failures}
        for k in keys:
            state.S.failures.pop(k, None)
        workers._spared.difference_update(keys)
        for f in state.S.files.values():
            if f["key"] in keys and f["key"] not in state.S.in_flight:
                state.S.pending.appendleft(f)
        state.S.dirty_state = True
    return len(keys)


def abort_stream(rec):
    """Unblock a replaced stream: passthrough drops its upstream socket, chunked streams drop
    the client socket so a blocked write fails and the current piece is drained to the end."""
    if rec.get("chunked"):
        try:
            rec["sock"].shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        return
    r = rec.get("resp")
    if r is None:
        return
    try:
        r.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass


def week_counts():
    """Titles new at the source in the last 7 days, and titles it dropped (cached for a minute)."""
    if state._week[1] is not None and time.time() - state._week[0] < 60:
        return state._week[1]
    now, out = time.time(), {}
    newest = {sid: max((e.get("added") or 0 for e in v.get("eps") or []), default=0) for sid, v in state.S.series_info.items()}
    for kind, items in (("movie", state.S.movies), ("series", state.S.series)):
        new = {state.S.title_key(kind, it) for it in items
               if max(it.get("added") or 0, newest.get(str(it["id"]), 0) if kind == "series" else 0) > now - WEEK}
        out[kind] = {"new": len(new), "gone": sum(1 for g in state.S.gone.values() if g["kind"] == kind and g["at"] > now - WEEK)}
    state._week[:] = [now, out]
    return out


def file_counts():
    """One pass over all files, at most every 10 seconds, without the state lock: the tree and the
    listed paths are only ever replaced as a whole, and a size or failure that changes meanwhile
    shows in the next pass."""
    if state._counts[1] is not None and time.time() - state._counts[0] < 10:
        return state._counts[1]
    files, visible, sizes, failures = state.S.files, state.S.visible, state.S.sizes, state.S.failures
    known = failed = total_bytes = 0
    next_retry = None
    for path, f in files.items():
        k = f["key"]
        size = sizes.get(k)
        if size is not None:
            known += 1
            if path in visible:
                total_bytes += size
        else:
            fail = failures.get(k)
            if fail:
                failed += 1
                due = fail[0] + retry_after(fail[1])
                next_retry = due if next_retry is None else min(next_retry, due)
    out = {"total": len(files), "visible": len(visible), "known": known, "failed": failed,
           "bytes": total_bytes, "next_retry": next_retry}
    state._counts[:] = [time.time(), out]
    return out


def status():
    n = file_counts()
    known, failed, next_retry = n["known"], n["failed"], n["next_retry"]
    with state.S.lock:
        latest = state.S.latest_version if C.update_check else ""
        week = week_counts()
        return {
            "app": APP_NAME, "version": VERSION,
            "movies": len(state.S.movies), "series": len(state.S.series),
            "series_info_loaded": len(state.S.series_info),
            "files_total": n["total"], "files_with_size": known,
            "files_failed": failed, "files_visible": n["visible"],
            "files_waiting": max(0, n["total"] - known - failed),
            "bytes_visible": n["bytes"],
            "week": week,
            "next_retry_in": max(0, int(next_retry - time.time())) if next_retry else None,
            "active_streams": state.S.slots.streams, "active_probes": state.S.slots.probes,
            "connection_limit": C.connection_limit, "probe_workers": C.probe_workers,
            "probes_per_minute": round(state.S.probed_total / max(1.0, (time.time() - state.S.started) / 60), 1),
            "plex_pending_folders": len(state.S.plex_new) if C.scan_enabled else None,
            "scan_targets": [n for n, on in (("Plex", C.plex_enabled), (mediaserver.jellyfin_name(ask=False), C.jellyfin_enabled)) if on],
            "latest_version": latest or None,
            "update_available": bool(latest) and mediaserver.version_tuple(latest) > mediaserver.version_tuple(VERSION),
            "last_catalog_refresh": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state.S.last_catalog))
            if state.S.last_catalog else None,
            "last_error": "" if state.S.last_error.startswith(("Upstream unreachable", "10 size lookups", upstream.BUSY_MSG))
            and time.time() > state.S.down_until + 5 else state.S.last_error,
            "mode": C.mode, "ui_password_set": web.UIP.is_set(), "probed_total": state.S.probed_total,
            "strm_enabled": C.strm_enabled,
            "strm_waiting": C.strm_enabled and strm._strm_state.get("waiting", False),
            "catalog_hold": {k: {"before": o, "now": n} for k, (o, n) in state.S.hold["lost"].items()} if state.S.hold else None,
            "category_changes": {k: {w: sorted(v[w].values(), key=str.lower) for w in ("new", "gone")}
                                 for k, v in state.S.cat_changes.items()} or None,
            "account": {k: v for k, v in state.S.account.items() if k != "t"} or None,
            "mount": mount.M.info(),
            "header_cache": hcache.HC.info(),
        }
