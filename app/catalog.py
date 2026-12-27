"""Catalog from the source."""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from config import C, dlog, log, WEEK
from names import ext_of, img_of, num_of, rating_of, title_year, to_ts
import upstream
import state


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #
def id_ok(v):
    """Ids end up in upstream URLs and file names: digits, letters, - and _ only."""
    return v is not None and re.fullmatch(r"[\w-]{1,64}", str(v), re.A) is not None


def cat_ids(it):
    ids = {str(it.get("category_id"))}
    if isinstance(it.get("category_ids"), list):
        ids |= {str(x) for x in it["category_ids"]}
    return ids


def name_of(it):
    v = it.get("name") or it.get("title")
    return "" if v is None else str(v)


def cat_of(it):
    v = it.get("category_id")
    return "" if v is None else str(v)


def refresh_catalog():
    log("Loading catalog ...")
    movies = series = None
    if C.enable_movies:
        raw = upstream.xc_api("get_vod_streams")
        if not isinstance(raw, list):
            raise RuntimeError("get_vod_streams did not return a list (credentials?)")
        movies = [{
            "id": str(it["stream_id"]), "name": name_of(it),
            "ext": ext_of(it.get("container_extension")),
            "year": it.get("year") or it.get("releaseDate") or it.get("release_date"),
            "tmdb": it.get("tmdb") or it.get("tmdb_id"),
            "added": to_ts(it.get("added")), "cat": cat_of(it),
            "img": img_of(it.get("stream_icon"), it.get("cover")),
            "rating": rating_of(it.get("rating"), it.get("rating_5based")),
        } for it in raw if isinstance(it, dict) and id_ok(it.get("stream_id"))
            and (not C.movie_categories or cat_ids(it) & C.movie_categories)]
    if C.enable_series:
        raw = upstream.xc_api("get_series")
        if not isinstance(raw, list):
            raise RuntimeError("get_series did not return a list (credentials?)")
        series = [{
            "id": str(it["series_id"]), "name": name_of(it),
            "year": it.get("year") or it.get("releaseDate") or it.get("release_date"),
            "tmdb": it.get("tmdb") or it.get("tmdb_id"),
            "cat": cat_of(it), "mod": str(it.get("last_modified") or ""),
            "added": to_ts(it.get("last_modified")),
            "img": img_of(it.get("cover"), it.get("stream_icon")),
            "rating": rating_of(it.get("rating"), it.get("rating_5based")),
            "plot": str(it.get("plot") or "")[:400],
        } for it in raw if isinstance(it, dict) and id_ok(it.get("series_id"))
            and (not C.series_categories or cat_ids(it) & C.series_categories)]
    cats = {"movie": {}, "series": {}}
    for kind, action, on in (("movie", "get_vod_categories", C.enable_movies),
                             ("series", "get_series_categories", C.enable_series)):
        if not on:
            continue
        try:
            raw = upstream.xc_api(action)
            if isinstance(raw, list):
                cats[kind] = {str(c.get("category_id")): str(c.get("category_name") or c.get("category_id"))
                              for c in raw if isinstance(c, dict) and c.get("category_id") is not None}
        except Exception as e:
            dlog(f"{action} failed:", type(e).__name__)
    try:
        account_info(force=True)
    except Exception as e:
        dlog("Account info not read:", type(e).__name__)
    with state.S.lock:
        trust, state.S.trust_next = state.S.trust_next, False
        lost = {kind: (len(old), len(new)) for kind, new, old in (("movie", movies, state.S.movies), ("series", series, state.S.series))
                if new is not None and shrank(len(old), len(new))}
        if lost and not trust:
            state.S.hold = {"movies": movies, "series": series, "cats": cats, "lost": lost, "at": time.time()}
            # look again in an hour: a source that was only half up then sends everything again
            state.S.last_catalog = time.time() - C.catalog_refresh_h * 3600 + min(3600, C.catalog_refresh_h * 3600)
    if lost and not trust:
        log("Catalog refresh held back, keeping the previous catalog: the source now sends "
            + ", ".join(f"{n} instead of {o} {'movies' if k == 'movie' else 'series'}" for k, (o, n) in lost.items())
            + ". Confirm on the dashboard to use it.")
        return
    apply_catalog(movies, series, cats, record=not trust)


def shrank(old, new):
    """True when a refresh loses so many titles that it looks like a source error."""
    if C.shrink_percent <= 0 or not old:
        return False
    return new == 0 or old >= 20 and new < old * (1 - C.shrink_percent / 100)


def note_gone(kind, old, new):
    """Remember titles that left the source in the last week (by title, so new ids don't count)."""
    now, names = time.time(), state.S.categories.get(kind, {})
    keep = {state.S.title_key(kind, it) for it in new}
    for k in [k for k, g in state.S.gone.items() if g["kind"] == kind and k in keep]:
        del state.S.gone[k]  # back again
    for it in old:
        k = state.S.title_key(kind, it)
        if k not in keep and k not in state.S.gone:
            title, year = title_year(it["name"], it.get("year"), state.S.strip_re)
            state.S.gone[k] = {"kind": kind, "title": title, "year": year, "img": it.get("img") or "",
                         "cat": names.get(str(it.get("cat")), ""), "cid": str(it.get("cat")), "rating": it.get("rating"), "at": now}
            t = str(it.get("tmdb") or "").strip()
            if t.isdigit() and t != "0":  # for a request to Seerr
                state.S.gone[k].update(tmdb=t, lib=state.S.selected(kind, it))
                if kind == "series":
                    eps = (state.S.series_info.get(str(it["id"])) or {}).get("eps") or []
                    state.S.gone[k]["seasons"] = sorted({e["s"] for e in eps if e["s"]})


def apply_catalog(movies, series, cats, record=True):
    with state.S.lock:
        state.S.gone = {k: g for k, g in state.S.gone.items() if g.get("at", 0) > time.time() - WEEK}
        for kind, new, old in (("movie", movies, state.S.movies), ("series", series, state.S.series)):
            if record and new is not None and old:
                note_gone(kind, old, new)
        for kind in cats:
            old, new = state.S.categories.get(kind) or {}, cats[kind]
            if old and new:  # new and vanished categories, kept until seen on the dashboard
                ch = state.S.cat_changes.setdefault(kind, {"new": {}, "gone": {}})
                for cid in set(new) - set(old):
                    if ch["gone"].pop(cid, None) is None:
                        ch["new"][cid] = new[cid]
                for cid in set(old) - set(new):
                    if ch["new"].pop(cid, None) is None:
                        ch["gone"][cid] = old[cid]
                if not ch["new"] and not ch["gone"]:
                    del state.S.cat_changes[kind]
            if new:
                state.S.categories[kind] = new
        if movies is not None:
            state.S.movies = movies
        if series is not None:
            state.S.series = series
            keep = {s["id"] for s in series}
            state.S.series_info = {k: v for k, v in state.S.series_info.items() if k in keep}
        state.S.hold = None
        state._week[1] = None
        state.S.last_catalog = time.time()
        state.S.last_error = ""
        state.S.dirty_tree = state.S.dirty_state = state.S.structure_changed = True
    log(f"Catalog: {len(state.S.movies) if movies is not None else 0} movies, "
        f"{len(state.S.series) if series is not None else 0} series")
    for kind, ch in list(state.S.cat_changes.items()):
        for what in ("new", "gone"):
            if ch.get(what):
                log(f"Source categories {'added' if what == 'new' else 'removed'} ({kind}): "
                    + ", ".join(sorted(ch[what].values())[:10]))
    if C.enable_movies and not movies and C.movie_categories:
        state.S.last_error = f"No movies found in categories {sorted(C.movie_categories)}"
        log("WARNING:", state.S.last_error)


def account_info(force=False):
    """Status, expiry and connections of the source account (player_api.php without action)."""
    a = state.S.account
    if not force and a.get("t") and time.time() - a["t"] < 60:
        return a
    q = urllib.parse.urlencode({"username": C.user, "password": C.password})
    with upstream.upstream_request(f"{C.xtream_url}/player_api.php?{q}", timeout=15) as r:
        d = json.loads(r.read().decode("utf-8", "replace") or "{}")
    u = d.get("user_info") if isinstance(d, dict) else None
    u = u if isinstance(u, dict) else {}

    def num(v):
        v = str(v if v is not None else "").strip()
        return int(v) if v.isdigit() else None

    exp = num(u.get("exp_date"))
    state.S.account = {"t": time.time(), "status": str(u.get("status") or "").strip(),
                 "exp": exp if exp and exp > 86400 else None, "max": num(u.get("max_connections")),
                 "active": num(u.get("active_cons")), "trial": str(u.get("is_trial")) == "1"}
    return state.S.account


def fetch_series_info(s):
    d = upstream.xc_api("get_series_info", series_id=s["id"])
    eps_raw = (d if isinstance(d, dict) else {}).get("episodes") or {}
    groups = eps_raw.items() if isinstance(eps_raw, dict) else [(None, eps_raw)]
    eps, loose = [], []  # loose: episodes without a usable number, numbered after the others
    for season_key, lst in groups:
        for ep in lst if isinstance(lst, list) else []:
            if not isinstance(ep, dict) or not id_ok(ep.get("id")):
                continue  # one broken entry costs that episode, not the whole series
            sxe = re.search(r"\bS(\d{1,3})\s*E(\d{1,4})\b", str(ep.get("title") or ""), re.I)
            sn, k = num_of(ep.get("season")), num_of(season_key)
            if sn is None or sn == 0 and k:
                sn = k
            if sn is None:
                sn = int(sxe.group(1)) if sxe else 1
            en = num_of(ep.get("episode_num")) or (int(sxe.group(2)) if sxe else 0)
            e = {"id": str(ep["id"]), "s": sn, "e": en,
                 "ext": ext_of(ep.get("container_extension")), "added": to_ts(ep.get("added"))}
            (eps if en else loose).append(e)
    taken = {(e["s"], e["e"]) for e in eps}
    for e in loose:  # s01e00 for all of them would be one special in Plex: next free number instead
        n = 1
        while (e["s"], n) in taken:
            n += 1
        e["e"] = n
        taken.add((e["s"], n))
        eps.append(e)
    with state.S.lock:
        state.S.series_info[str(s["id"])] = {"t": time.time(), "mod": s.get("mod"), "eps": eps}
        state.S.dirty_tree = state.S.dirty_state = state.S.structure_changed = True
    dlog(f"Series {s['id']}: {len(eps)} episodes")
