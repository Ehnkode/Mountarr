#!/usr/bin/env python3
"""
APP_NAME - expose an Xtream Codes VOD catalog (movies + series) as an HTTP
directory tree that rclone's "http" backend can mount, so Plex/Jellyfin/Emby
scan it like regular files and stream them live.

    /Movies/Title (Year) {tmdb-123}/Title (Year).mkv
    /TV Shows/Show (Year) {tmdb-456}/Season 01/Show (Year) - s01e01.mkv
    /_status    JSON progress
    /healthz    plain "ok" (no auth, for container health checks)

Pure Python standard library. Designed and tested against Dispatcharr's Xtream
output, works with any Xtream-compatible source you are allowed to use.

Key ideas
  * Real file sizes: Xtream does not report sizes, but a mount needs them.
    Sizes are probed in the background (HEAD, fallback GET Range 0-0), stored
    persistently, and only files with a known size are listed. No fake sizes,
    so seeking always works.
  * Sizes are stored per stream id AND per path, so they survive providers /
    Dispatcharr re-creating their VOD entries with new ids.
  * Connection budget: playback, scanner reads and size probes share one
    CONNECTION_LIMIT. Playback always wins, probes only use idle slots.
  * Chunked upstream reads: client ranges are split into small, *completed*
    range requests. Some upstreams (e.g. Dispatcharr) keep a session hanging
    when a request is aborted mid-transfer, which stalls the next read.
  * At most two upstream connections per file, the second only while a slot
    is free: when a player/scanner seeks, the older connection is replaced
    instead of queued.
"""
import os
import signal
import threading

from config import APP_NAME, C, load_settings, log, VERSION
import state
import mount
import hcache
import warmup
import mediaserver
import colls
import seerr
import workers
import web


def main():
    load_settings()
    if not C.user or not C.password:
        log("WARNING: no Xtream credentials set (env or web UI)")
    web.UIP.load()
    if web.UIP.needed:
        log("No web UI password yet: open the web UI to set one (or set UI_PASSWORD)")
    state.S.slots.limit = C.connection_limit
    state.S.load()
    state.S.last_catalog = 0.0  # always reload on start (e.g. after changed category filters)
    state.S.rebuild(initial=True)

    def stop(*_):
        log("Shutting down, saving state ...")
        try:
            mount.M.stop()
        except Exception as e:
            log("Mount: unmount failed:", e)
        try:
            state.S.save()
        finally:
            os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    threading.Thread(target=hcache.HC.load, daemon=True).start()
    threading.Thread(target=warmup.WARM.loop, daemon=True).start()
    threading.Thread(target=state.WL.loop, daemon=True).start()
    threading.Thread(target=colls.COL.loop, daemon=True).start()
    threading.Thread(target=seerr.SEERR.loop, daemon=True).start()
    threading.Thread(target=workers.maintenance_loop, daemon=True).start()
    threading.Thread(target=workers.series_loop, daemon=True).start()
    threading.Thread(target=mediaserver.update_loop, daemon=True).start()
    workers.ensure_workers()
    srv = web.Server((C.bind, C.port), web.Handler)
    srv.daemon_threads = True
    if mount.M.available():
        threading.Thread(target=mount.M.loop, daemon=True).start()
    elif C.builtin_mount and os.path.isdir(C.mount_dir):
        log(f"Mount: {C.mount_dir} is mapped but /dev/fuse is missing, "
            "add --device /dev/fuse --cap-add SYS_ADMIN for the built-in mount")
    log(f"{APP_NAME} {VERSION} listening on {C.bind}:{C.port} -> {C.xtream_url} "
        f"(connections: {C.connection_limit}, probe workers: {C.probe_workers}"
        f"{', Plex integration on' if C.plex_enabled else ''}"
        f"{', Jellyfin/Emby integration on' if C.jellyfin_enabled else ''})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
