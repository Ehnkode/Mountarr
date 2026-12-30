<p align="center"><img src="docs/logo.png" width="128" alt="Mountarr logo"></p>

<h1 align="center">Mountarr</h1>

<p align="center"><b>Your IPTV VOD library as real files for Plex, Jellyfin and Emby.</b></p>

<p align="center">Mountarr turns the movies and series of an Xtream Codes source, such as <a href="https://github.com/Dispatcharr/Dispatcharr">Dispatcharr</a>, into a folder of real files. Your media server scans it like files on disk. Nothing is downloaded.</p>

<p align="center"><img src="docs/screenshot-dashboard.jpg" width="900" alt="Mountarr dashboard"></p>

- **Real files, real sizes:** Plex, Jellyfin and Emby read full media info, posters and episodes like any other library.
- **No downloads, no full disk:** playback is streamed from your source on demand, within its connection limit.
- **One container:** built-in mount, web UI with player, collections, watchlist mode and .strm export.

## Install

**Unraid:** search for *Mountarr* in the *Apps* tab. The file tree appears in `/mnt/addons/mountarr/vod`.

**Docker Compose (any Linux):**

```yaml
services:
  mountarr:
    image: ghcr.io/ehnkode/mountarr:latest
    container_name: mountarr
    init: true
    restart: unless-stopped
    ports:
      - "8899:8899"
    cap_add: [SYS_ADMIN]                # for the built-in mount
    devices: [/dev/fuse]
    security_opt: [apparmor:unconfined]
    environment:
      XTREAM_URL: http://192.168.1.10:9191
      XTREAM_USER: changeme
      XTREAM_PASS: changeme
      # UI_PASSWORD: ""  # web UI login; empty = set on the first visit
      CONNECTION_LIMIT: "2"
      # PUID: "1000"                    # owner of the mounted files (default 99:100)
      # PGID: "1000"
    volumes:
      - ./data:/data
      - /mnt/mountarr:/mountarr:rshared  # the file tree appears in /mnt/mountarr/vod on the host
```

Also on Docker Hub as `ehnkode/mountarr` (amd64, arm64, armv7).

Open `http://<host>:8899/ui`. The first catalog load takes a minute, then titles appear as their sizes come in. Large catalogs take a while to probe completely (100k+ files can take a day or more).

## Connect your media server

1. Give the media server container the path `/mnt/mountarr` (Unraid: `/mnt/addons/mountarr`) as `/mountarr`, access mode **Read Only – Slave** (`/mnt/mountarr:/mountarr:ro,rslave`).
2. Add `/mountarr/vod/Movies` and `/mountarr/vod/TV Shows` as libraries.
3. **Plex:** in Mountarr, *Settings › Media servers › Sign in with Plex*. Mountarr finds your server and the mount path by itself. **Jellyfin / Emby:** enter the server URL and an API key there.

<details><summary>Plex settings for these libraries</summary>

- Turn off *Scan my library automatically* and *Run a partial scan when changes are detected* for the Mountarr libraries, because FUSE mounts send no change events. Use Mountarr's partial scans instead: set `PLEX_URL`, `PLEX_TOKEN` and `PLEX_LIBRARY_PATH` (the mount path as Plex sees it, e.g. `/mountarr/vod`). Library IDs are detected automatically.
- Turn off *Empty trash automatically after every scan* (Settings → Library). If the mount is ever unavailable during a scan, Plex would otherwise drop those titles from the library instead of just greying them out. Mountarr empties the trash of its libraries itself, 30 minutes after a scan it sent, but only if the built-in mount was up the whole time and at most 5 % of the items (or 20) are in the trash (`PLEX_EMPTY_TRASH=false` turns this off).
- Turn off *Generate video preview thumbnails*, *intro/credits detection*, *chapter thumbnails*, *loudness analysis* and *voice activity detection* for these libraries, and *Perform extensive media analysis during maintenance* (Settings → Scheduled Tasks). Each of those reads whole files over your source. The activity view shows such reads as *Analysis*.

</details>

<details><summary>Jellyfin, Emby, Kodi and .strm export</summary>

You can use the mount exactly as with Plex. For automatic scans of new titles set `JELLYFIN_URL` and `JELLYFIN_API_KEY` (Dashboard → API Keys), plus `JELLYFIN_LIBRARY_PATH` (the mount path as Jellyfin/Emby sees it) so only the new folders are reported. Emby uses the same settings. With these set, the collections from the Collections page show up in Jellyfin and Emby too, and the dashboard shows what they play.

- Map the parent folder, not `vod` itself: host `/mnt/addons/mountarr` → container `/mountarr`, access mode **Read Only – Slave**. If you map `vod` directly, Jellyfin sees an empty folder after the mount is rebuilt (restart, update, watchdog).
- Slow start when transcoding: Jellyfin probes files with `-analyzeduration 200M -probesize 1G` and sometimes reads the full gigabyte first. Set `JELLYFIN_FFmpeg__probesize=50M` and `JELLYFIN_FFmpeg__analyzeduration=10M` on the Jellyfin container. Applies to the mount and .strm; direct play is not affected.

Or turn on the **.strm export** (`STRM_ENABLED=true`, folder mapped to `/strm`). It writes one small `.strm` file per selected movie or episode and removes stale ones.

- Each file points at Mountarr, never at the source: no login in any file, and playback goes through Mountarr's connection limit and chunking. The address is the one you open the web UI with; set it under Settings › .strm export (or `STRM_BASE_URL=http://<host>:8899`) if your media server reaches Mountarr elsewhere. Until an address is known nothing is written.
- `STRM_BASE_URL=direct` writes the source URL instead (with your login in every file; some clients then connect to the source themselves).
- A small `.nfo` next to each movie and a `tvshow.nfo` per series carry title, year, TMDB ID and poster link, so titles are matched right away (`STRM_NFO=false` turns them off). An `.nfo` your media server saved itself is never touched.

.strm files are found instantly and don't need sizes, but the server can't read media info until playback starts. The mount gives full media info at scan time. Many people use the mount for Plex and .strm for Jellyfin.

</details>

<details><summary>If the container doesn't start or the folder stays empty</summary>

- **`... is not a shared mount`:** the host folder needs shared propagation. Most distributions with systemd (Debian, Ubuntu) have it, check with `findmnt -o PROPAGATION /`. Otherwise (Synology, hosts without systemd, some LXC containers) run this before starting Mountarr, and again after every reboot (e.g. from a boot script):
  `sudo mount --bind /mnt/mountarr /mnt/mountarr && sudo mount --make-shared /mnt/mountarr`
- **SELinux** (Fedora, RHEL): add `label=disable` to `security_opt`.
- **Proxmox:** run Docker in a VM, or in an LXC container with `nesting=1,fuse=1`.

</details>

## Features

<p align="center"><img src="docs/screenshot-movies.jpg" width="32%" alt="Movie browser"> <img src="docs/screenshot-series.jpg" width="32%" alt="Series window with episodes"> <img src="docs/screenshot-collections.jpg" width="32%" alt="Collections"></p>

<p align="center"><sub>Posters: Blender open movies (CC BY, © Blender Foundation) and public domain films, via Wikimedia Commons. <a href="docs/screenshot-credits.md">Credits</a></sub></p>

- **Real file tree** with Plex-friendly names and real sizes. Titles appear only once their size is known.
- **Kind to your source:** one connection limit for everything, one connection always free for playback.
- **Fast scans:** a header cache keeps the start and end of every file, so a rescan needs no requests.
- **Collections** for Plex, Jellyfin and Emby: from VOD categories, your own picks, watchlist, new arrivals, top rated. [Rotatarr](https://github.com/Ehnkode/rotatarr) can rotate them on the home screen.
- **Watchlist mode:** titles on your Plex watchlist or a Trakt list show up by themselves.
- **Requests:** titles from your watchlist that your source doesn't have, or no longer has, are requested in Seerr, Overseerr or Jellyseerr after some days, single missing or unreachable episodes in Sonarr, also with a button in the series window (off by default).
- **Versions:** the same movie in several languages or 4K becomes one movie with versions.
- **Web UI:** live activity, poster browser, pop-out player, category rules, logs.
- **Catalog checks:** missing episodes, unreachable files and the reason why.

## Configuration

Most settings live in the web UI. Saved UI settings take precedence over environment variables.

<details><summary>Environment variables</summary>

| Variable | Default | Description |
|---|---|---|
| `XTREAM_URL` | `http://127.0.0.1:9191` | Xtream / Dispatcharr base URL |
| `XTREAM_USER`, `XTREAM_PASS` | | Xtream credentials |
| `UI_PASSWORD` | | Password of the web UI. Without it the web UI asks for one on the first visit (stored hashed in `/data/auth.json`). Change it in Settings › General; forgotten: delete that file and restart. Scripts can use basic auth with any user name. |
| `AUTH_TOKEN` | | If set, the file tree is served only under `/<token>/` |
| `PORT` | `8899` | HTTP port |
| `MOVIES_DIR_NAME` / `SERIES_DIR_NAME` | `Movies` / `TV Shows` | Top-level folder names |
| `ENABLE_MOVIES` / `ENABLE_SERIES` | `true` | Include movies / series |
| `NAME_STRIP_REGEX` | | Regex removed from titles, e.g. `^(?:DE\|EN)\s*-\s*` |
| `EXCLUDE_TITLE_REGEX` | | Leave out titles whose name at the source matches, e.g. `\[(?:HDTS\|HDCAM\|CAM)\]\|\(HD CAM\)` (Library rules › Leave out by name) |
| `EXCLUDE_TITLE_MARK` | `false` | Keep those titles, marked as an edition of their own (`{edition-HDTS}`; Plex needs Plex Pass for editions) |
| `ADD_TMDB_TAG` | `true` | Append `{tmdb-ID}` to folder names when known |
| `MERGE_VERSIONS` | `false` | Movies with the same TMDB ID go into one folder as versions (`Title (Year) - DE 4K.mkv`) |
| `COLLECTION_WATCHLIST`, `COLLECTION_WATCHLIST_TITLE` | `false`, `On my watchlist` | Collection of the titles on your watchlists |
| `WATCHLIST_PLEX` | `false` | Include titles from your Plex watchlist in *Only what I pick* mode (uses `PLEX_TOKEN`) |
| `TRAKT_LIST`, `TRAKT_CLIENT_ID` | | A public Trakt list (user name, `user/list` or a trakt.tv link) used the same way; the client ID comes from trakt.tv/oauth/applications |
| `SEERR_ENABLED`, `SEERR_URL`, `SEERR_API_KEY` | `false` | Request missing titles in Seerr, Overseerr or Jellyseerr (API key: Settings › General there) |
| `SEERR_DAYS`, `SEERR_PER_DAY` | `10`, `5` | Days a title must be missing before it is requested (`0` = at once), and the most requests in 24 hours |
| `SEERR_RETRY_DAYS` | `7` | Days until a request nothing was found for is searched again (`0` = never) |
| `SEERR_DROPPED_ALL` | `false` | Also request every title that leaves the library, not only watchlist titles, your picks and your own collections |
| `SEERR_CAM` | `false` | Also request movies in your library rules that the source only has as a cam copy (what `EXCLUDE_TITLE_REGEX` finds in the name, or the mark of its category in the Library rules, has one of the `SEERR_CAM_WORDS`), once they are out digitally or on disc. Movies without a TMDB ID are looked up in Seerr by title and year. A cam copy Seerr already sees in Plex doesn't count (needs `PLEX_LIBRARY_PATH`), a copy of your own does |
| `SEERR_CAM_WORDS` | `CAM, TS, TC, Telesync, Telecine` | Whole words that make a name or a category's mark count as cam, also with `HD` in front or `Rip` behind |
| `SONARR_URL`, `SONARR_API_KEY` | | Request single episodes in Sonarr (API key: Settings › General there) |
| `SONARR_AUTO` | `false` | Request missing and unreachable episodes of watchlist shows, your picks and your own collections by itself, with the wait and daily limit above |
| `SONARR_PROFILE`, `SONARR_FOLDER` | Sonarr's first | Quality profile ID and root folder for shows that are new in Sonarr |
| `CONNECTION_LIMIT` | `2` | Max parallel upstream connections (playback + probing) |
| `PROBE_WORKERS` | `1` | Parallel size lookups (at most `CONNECTION_LIMIT - 1`) |
| `PROBE_DELAY_SECONDS` | `0.5` | Pause between lookups per worker |
| `CHUNK_MB` | `8` | Upstream range size; `0` passes client ranges through unchanged |
| `HEADER_CACHE_GB` | `20` | Disk space for the header cache in `/data/cache` (a few MB per file); `0` turns it off |
| `PREFETCH` | `true` | Warm up the header cache: while nothing is read, load the start and end of files, newest first, up to 80 % of the cache |
| `WARMUP_QUIET_SECONDS` | `30` | Seconds without reads before the warm-up starts |
| `CATALOG_REFRESH_HOURS` | `6` | How often the catalog is reloaded |
| `PLEX_URL`, `PLEX_TOKEN`, `PLEX_LIBRARY_PATH` | | Enable automatic partial scans |
| `PLEX_SECTION_MOVIES`, `PLEX_SECTION_SERIES` | auto | Library IDs, if auto-detection picks the wrong ones |
| `JELLYFIN_URL`, `JELLYFIN_API_KEY`, `JELLYFIN_LIBRARY_PATH` | | Automatic scans and collections for Jellyfin or Emby |
| `PLEX_EMPTY_TRASH` | `true` | Empty the trash of the Plex libraries after a scan, only while the built-in mount works and few titles are in it |
| `AUTO_SCAN` | `true` | `false` = only scan when you press the button in the UI (Plex and Jellyfin/Emby) |
| `PLEX_SCAN_INTERVAL_MINUTES` / `PLEX_SCAN_DELAY_MINUTES` | `30` / `15` | Scan pacing |
| `STRM_ENABLED`, `STRM_DIR`, `STRM_BASE_URL` | `false`, `/strm`, | .strm export; empty address = the web UI's address, `direct` = source URLs |
| `STRM_NFO` | `true` | `.nfo` files with TMDB ID and poster link next to the `.strm` files |
| `CATALOG_SHRINK_PERCENT` | `20` | A catalog refresh that loses more than this share of movies or series (or all of them) is held back until you confirm it on the dashboard; `0` turns it off |
| `STALL_TIMEOUT_SECONDS` | `10` | A running stream that gets nothing from the source this long is reopened at the same spot, on the same connection (up to 3 times) |
| `UPSTREAM_TIMEOUT_SECONDS` | `30` | Time the source may take to answer a request |
| `BUILTIN_MOUNT` | `true` | Mount the tree inside the container when `/mountarr` is mapped and `/dev/fuse` is available |
| `PUID`, `PGID` | `99`, `100` | Owner of the files in the built-in mount (Unraid: nobody:users) |
| `MOUNT_DIR` | `/mountarr` | Container folder for the built-in mount (the tree goes to `<MOUNT_DIR>/vod`) |
| `MOUNT_HANG_SECONDS` | `60` | If the mount doesn't answer this long, rclone is stopped and the tree is mounted again |
| `UPDATE_CHECK` | `true` | Ask GitHub twice a day for the latest version number and show a notice in the UI |
| `DEBUG` | `false` | Detailed log: every read with its position, for troubleshooting |

</details>

<details><summary>How it works</summary>

```
Plex / Jellyfin ──read──▶ rclone mount (in Mountarr) ──HTTP──▶ Mountarr ──ranges──▶ Xtream source
                                                    │
                                 catalog, sizes, header cache (/data)
```

1. **Catalog:** `player_api.php` provides movies, series and categories. Series episode lists load in the background.
2. **Sizes:** each file is probed once, titles you picked first. New titles keep their first megabytes in the header cache right away. Results survive a source that re-numbers its streams.
3. **Listing:** the built-in rclone reads plain HTML directory listings. Only files with a known size are listed.
4. **Header cache:** media analysis reads the start of a file (1 to 8 MB, learned from what scanners read) and its index at the end. Both are kept in `/data/cache`, so a scan needs about one request per file and a rescan none. When the cache is full, warmed parts nobody read go first, then the least recently used.
5. **Warm-up:** after 30 s without reads, one connection fills the cache: new titles, the next episodes of what you watched lately (with `PLEX_URL`/`PLEX_TOKEN` or Jellyfin/Emby set, only what they really played, not their analysis), watchlist and picked titles, movies and first episodes, then the rest. The end is only fetched from where media analysis starts reading there (MKV cues, tags and attachments, MP4 index). It uses at most 80 % of the cache, never pushes out what was really read and warms each file once.
6. **Playback:** a client range is fetched as a series of closed upstream ranges (`CHUNK_MB`), each read to the end. A seek cancels the older request. One connection always stays free for playback, and readers above `CONNECTION_LIMIT` wait for a slot.
7. **.strm (optional):** one small file per title, pointing at Mountarr.
8. **Safety nets:** a refresh that suddenly loses many titles keeps the previous catalog until you confirm it, new and removed source categories show on the dashboard, and so do your account's expiry and connection limit.

</details>

<details><summary>Good to know</summary>

- **Connection limit:** set `CONNECTION_LIMIT` to the streams your source really has free for Mountarr. The cache warm-up uses one connection, and only while nothing else is read.
- **Request volume:** each file's size is looked up once, paced over hours. If your source limits requests, keep the defaults.
- **Seerr:** Mountarr requests movies and whole seasons that have been out and missing at your source for the set number of days. Seerr takes no single episodes and no season it already has a part of. Titles need a TMDB ID. What Seerr already knows or has is not requested, and requests made with the API key count as the admin's, so they are approved right away.
- **Search again:** Seerr only lets Radarr and Sonarr search when a request is made, so Mountarr deletes its own request there and makes it again, unless something of it has arrived or is downloading. Seerr notifies you as for a new request. Overseerr doesn't search again for movies this way. Single episodes are searched in Sonarr directly.
- **Sonarr:** the button waits for Sonarr's search and shows what it found. When Sonarr already has a file for the episode, its path is shown and nothing is searched until you press again. An episode nothing was found for stays monitored in Sonarr and is searched again after `SEERR_RETRY_DAYS`. A show that isn't monitored there is switched on for it, unless other episodes of it are monitored. A show is found by its TVDB id (from Seerr when connected), TMDB id or name. One that is new there is added without monitoring anything but the requested episode. Nothing is requested when Sonarr has fewer episodes in that season than your source, the two then number the show differently. New episodes of a running season are only noticed with Seerr connected too, it knows the air dates.
- **Tested with Dispatcharr.** Other Xtream Codes servers should work too, if not please open an issue with the log.
- **Patchy source data:** a broken entry in the source's lists is skipped instead of stopping the catalog, and missing episode numbers, odd ratings or dates are read as well as they can be.
- **Web UI password:** set on the first visit or with `UI_PASSWORD`, changed in Settings › General. Open the port to the internet only behind a reverse proxy with HTTPS; set `AUTH_TOKEN` too, the file tree has no password.

</details>

## Development

```bash
python -m unittest discover -s tests -v   # spins up a fake Xtream server, no network needed
python app/main.py                        # with XTREAM_* env vars and DATA_DIR=./data
```

| File | Contents |
| --- | --- |
| `main.py` | Start: settings, background threads, server |
| `config.py` | Environment variables, settings.json, JSON files, log |
| `names.py` | Titles, years, TMDB tags, version labels |
| `upstream.py` | Requests to the Xtream source, size probes |
| `state.py` | Catalog in memory, file tree, sizes, connection budget, watchlist |
| `store.py` | Saved state in SQLite (`state.db`), takes over an old `state.json` |
| `catalog.py` | Loading the catalog from the source |
| `mount.py` | Built-in rclone mount |
| `hcache.py` | Header cache on disk |
| `activity.py` | Who is playing or scanning what |
| `warmup.py` | Cache warm-up |
| `strm.py` | .strm / .nfo export |
| `mediaserver.py` | Plex and Jellyfin / Emby: sign-in, scans, trash, update check |
| `colls.py` | Collections in Plex and Jellyfin / Emby |
| `seerr.py` | Requests for what the source doesn't deliver: titles to Seerr, episodes to Sonarr |
| `sonarr.py` | Sonarr: find or add a show, request episodes |
| `workers.py` | Background loops |
| `api.py` | JSON API of the web UI |
| `web.py` | HTTP server: file tree, streaming, sign-in |

## Support

Bugs, questions and feature requests: [GitHub issues](https://github.com/Ehnkode/Mountarr/issues). If Mountarr is useful to you, a ⭐ helps others find it.

## Disclaimer

Mountarr doesn't provide any content. Use it only with sources and content you are legally allowed to access. Plex, Jellyfin, Emby and Kodi are trademarks of their respective owners, and this project isn't affiliated with any of them.

## License

[MIT](LICENSE)
