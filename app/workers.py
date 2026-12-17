"""Background threads."""
import threading
import time

from config import C, dlog, log
import upstream
import state
import hcache
import activity
import warmup
import catalog
import mediaserver
import api


# --------------------------------------------------------------------------- #
# Background threads
# --------------------------------------------------------------------------- #
def maintenance_loop():
    last_save = time.time()
    last_rebuild = 0.0
    last_report, last_probed, last_line = time.time(), 0, None
    catalog_fails = 0
    last_prune = time.time()  # first clean-up some hours after start, when the tree is complete
    while True:
        try:
            if time.time() - last_report >= 600:
                st = api.status()
                rate = (state.S.probed_total - last_probed) / ((time.time() - last_report) / 60)
                left = st["files_total"] - st["files_with_size"] - st["files_failed"]
                counts = (st["files_visible"], st["files_total"], left, st["files_failed"])
                if counts != last_line or state.S.probed_total != last_probed:  # only when something changed
                    log(f"Progress: {st['files_visible']} of {st['files_total']} files ready, {left} waiting, "
                        f"{st['files_failed']} unreachable, {rate:.0f} lookups/min, {st['active_streams']} streaming")
                last_report, last_probed, last_line = time.time(), state.S.probed_total, counts
                if hcache.HC.loaded and hcache.HC.limit:
                    hcache.HC.trim()  # other files may have filled the disk meanwhile
            if C.xtream_url and time.time() - state.S.account.get("t", 0) > 900:
                try:
                    catalog.account_info(force=True)
                except Exception as e:
                    dlog("Account info not read:", type(e).__name__)
                    state.S.account["t"] = time.time()  # try again in 15 minutes
            if time.time() - state.S.last_catalog > C.catalog_refresh_h * 3600:
                try:
                    catalog.refresh_catalog()
                except Exception as e:
                    state.S.last_error = f"Catalog: {type(e).__name__}: {e}"
                    log("Catalog refresh failed, keeping previous catalog:", state.S.last_error)
                    catalog_fails += 1  # source often still starting after a reboot: retry soon, then every 10 min
                    state.S.last_catalog = time.time() - C.catalog_refresh_h * 3600 + (60 if catalog_fails <= 5 else 600)
                else:
                    catalog_fails = 0
            since = time.time() - last_rebuild
            if state.S.dirty_tree and (since > 30 or not state.S.pending or (state.S.structure_changed and since > 10)):
                state.S.rebuild()
                last_rebuild = time.time()
            if time.time() - last_prune > 6 * 3600 and not catalog_fails and not state.S.dirty_tree and not state.S.hold:
                last_prune = time.time()
                state.S.prune_unused()
                keep = {hcache.HC.key(f) for f in list(state.S.files.values())}
                if keep and hcache.HC.loaded:  # never on an empty tree (catalog not loaded)
                    hcache.HC.prune(keep)
            if C.scan_enabled and (C.plex_auto_scan or state.S.plex_force):
                mediaserver.scan_tick()
            if C.plex_enabled and C.plex_empty_trash:
                try:
                    mediaserver.plex_trash_tick()
                except Exception as e:
                    log("Plex: emptying the trash failed:", type(e).__name__, e)
            if state.S.dirty_state and time.time() - last_save > C.save_interval:
                state.S.save()
                last_save = time.time()
        except Exception as e:
            import traceback
            log("Maintenance error:", type(e).__name__, e, "|", traceback.format_exc(limit=3).replace("\n", " "))
        time.sleep(5)


def series_loop():
    while True:
        state.S.wait_if_down()
        s = state.S.next_series() if C.enable_series else None
        if not s:
            time.sleep(30)
            continue
        try:
            catalog.fetch_series_info(s)
        except Exception as e:
            if upstream.unreachable(e):
                state.S.mark_down(e)
                continue
            dlog("get_series_info failed:", type(e).__name__)
            with state.S.lock:  # retry in 1 h instead of looping on it
                state.S.series_info[str(s["id"])] = {"t": time.time() - C.series_info_ttl_h * 3600 + 3600,
                                              "mod": s.get("mod"), "eps": []}
        time.sleep(C.series_delay)


_workers = []


def ensure_workers():
    while len(_workers) < C.probe_workers:
        t = threading.Thread(target=probe_loop, args=(len(_workers),), daemon=True)
        _workers.append(t)
        t.start()


_spared = set()  # titles already given a second chance after an overload pause


def note_lookup(streak, f, prev, size, reason):
    """Track the run of failed lookups. A size or a clear answer about the title (not found,
    refused) ends the run: the source is working. After 10 other failures in a row the source is
    struggling, not these titles: their failures are undone, they are queued again and True says
    to back off. No pause when all of them already had that second chance."""
    if size or upstream.title_answer(reason):
        streak.clear()
        return False
    streak.append((f, prev))
    if len(streak) < 10:
        return False
    fresh = False
    with state.S.lock:
        for g, was in streak:
            if g["key"] in _spared:  # failed again after a pause: really broken
                continue
            fresh = True
            _spared.add(g["key"])
            if was:
                state.S.failures[g["key"]] = was
            else:
                state.S.failures.pop(g["key"], None)
            if g["key"] not in state.S.sizes:
                state.S.pending.append(g)
        state.S.dirty_state = True
    streak.clear()
    return fresh


def probe_loop(idx):
    streak = []  # (file, failure entry before) of the current run of failed lookups
    while True:
        if idx >= C.probe_workers:  # reduced in the UI
            time.sleep(5)
            continue
        state.S.wait_if_down()
        f = state.S.next_probe()
        if not f:
            time.sleep(5)
            continue
        if not state.S.slots.try_acquire_probe():
            with state.S.lock:
                state.S.in_flight.discard(f["key"])
                state.S.pending.appendleft(f)
            time.sleep(1)
            continue
        # fetch the start right away while the warm-up may put it into the cache (new title)
        keep, used = None, warmup.Warmup.stamp(1, f)
        if C.prefetch and hcache.HC.limit and hcache.HC.loaded and warmup.WARM.room_for(hcache.HC.head, used):
            keep = lambda n, g=f: hcache.HC.name(g, n, "h")  # noqa: E731
        aid = activity.ACT.start("probe", f)
        try:
            size = upstream.probe_size(f["url"], keep, used)
        except upstream.UpstreamDown as e:
            busy = isinstance(e, upstream.UpstreamBusy)
            with state.S.lock:
                state.S.in_flight.discard(f["key"])
                if busy:  # source at its limit: try this title again later, don't blame it
                    state.S.pending.append(f)
                else:
                    state.S.pending.appendleft(f)
            if busy:
                state.S.mark_down(e, message=f"{upstream.BUSY_MSG} (HTTP {e.code}), pausing size lookups for 60s")
            else:
                state.S.mark_down(e)
            continue
        finally:
            state.S.slots.release_probe()
            activity.ACT.end(aid)
        with state.S.lock:
            prev = state.S.failures.get(f["key"])
            prev = list(prev) if prev else None
        reason = getattr(upstream._why, "reason", "")
        state.S.record_size(f["key"], size, reason)
        if note_lookup(streak, f, prev, size, reason):
            state.S.mark_down(None, message="10 size lookups in a row failed, source overloaded? Pausing lookups for 60s, "
                                      "the titles will be retried")
        time.sleep(C.probe_delay)
