<p align="center"><img src="docs/logo.png" width="128" alt="Mountarr logo"></p>

<h1 align="center">Mountarr</h1>

<p align="center"><b>Your IPTV VOD library as real files for Plex, Jellyfin and Emby.</b></p>

<p align="center">Mount the movies and series of an Xtream Codes source, such as <a href="https://github.com/Dispatcharr/Dispatcharr">Dispatcharr</a>, as a real folder tree with real file sizes. Plex, Jellyfin and Emby scan it like files on disk, and nothing is downloaded.</p>

<p align="center"><img src="docs/screenshot-dashboard.jpg" width="49%" alt="Dashboard"> <img src="docs/screenshot-movies.jpg" width="49%" alt="Movie browser"></p>

<p align="center"><img src="docs/screenshot-series.jpg" width="49%" alt="Series window with episodes"> <img src="docs/screenshot-collections.jpg" width="49%" alt="Collections"></p>

<p align="center"><sub>Posters: Blender open movies (CC BY, © Blender Foundation) and public domain films, via Wikimedia Commons. <a href="docs/screenshot-credits.md">Credits</a></sub></p>

---

## Why

Media servers want files, an Xtream VOD catalog is a list of stream URLs. `.strm` files don't play in Plex, download tools fill your disk, and plain HTTP mounts fail because Xtream servers neither list folders nor report sizes. Mountarr sits in between: it builds a folder tree with Plex-friendly names, finds the real size of every file and mounts the tree with its built-in rclone.

## Features

- **Real file tree** with Plex-friendly names (`Movies/Title (Year) {tmdb-123}/Title (Year).mkv`) and real sizes. Titles only appear once their size is known, so the media server never sees a broken file.
- **Built-in mount:** rclone runs inside the container, unmounts cleanly and repairs itself.
- **Kind to your source:** one connection limit for playback and lookups, one connection always free for playback, no hung sessions after seeks.
- **Fast library scans:** the start and end of every file are kept in a header cache, so a scan needs about one request per file and a rescan none.
- **Collections for Plex, Jellyfin and Emby** on their own page: from VOD categories (same names become one collection, each can be renamed), your own collections picked from the posters or with *Select titles*, plus *On my watchlist*, *New arrivals*, *Top rated* and *New episodes* from the source's own data. [Rotatarr](https://github.com/Ehnkode/rotatarr) can rotate them on the home screen.
- **Watchlist mode:** titles on your Plex watchlist or a public Trakt list show up by themselves.
- **Versions:** the same movie in several languages or in 4K becomes one movie with versions (optional).
- **Web UI:** dashboard with live activity (what plays on which media server), poster browser with a detail window (series by season, every episode playable) and a pop-out player (plays what your browser can play, no transcoding), category rules grouped the way your source names them, settings with one page per topic, logs and update notice.
- **Automatic scans** for Plex, Jellyfin and Emby, and a **.strm export** for Jellyfin, Emby and Kodi.
- **Catalog checks:** a filter for series with missing episodes, gaps and unreachable episodes marked per season, and the reason when a file is unreachable.

## Docker Compose (any Linux)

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

The same image is also on Docker Hub as `ehnkode/mountarr`, for amd64, arm64 and armv7.

Open `http://<host>:8899/ui`. The first catalog load takes a minute, and then sizes start coming in. Large catalogs take a while to probe completely (100k+ files can take a day or more), but titles appear in the tree as soon as their own size is known.

Media server in a container: map `/mnt/mountarr` with **rslave** propagation (`/mnt/mountarr:/mountarr:ro,rslave`) and add `/mountarr/vod/Movies` and `/mountarr/vod/TV Shows` as libraries. Installed directly on the host: use `/mnt/mountarr/vod/Movies` and `/mnt/mountarr/vod/TV Shows`. The media server can be started before or after Mountarr.

<details><summary>If the container doesn't start or the folder stays empty</summary>

- **`... is not a shared mount`:** the host folder needs shared propagation. Most distributions with systemd (Debian, Ubuntu) have it, check with `findmnt -o PROPAGATION /`. Otherwise (Synology, hosts without systemd, some LXC containers) run this before starting Mountarr, and again after every reboot (e.g. from a boot script):
  `sudo mount --bind /mnt/mountarr /mnt/mountarr && sudo mount --make-shared /mnt/mountarr`
- **SELinux** (Fedora, RHEL): add `label=disable` to `security_opt`.
- **Proxmox:** run Docker in a VM, or in an LXC container with `nesting=1,fuse=1`.

</details>

## Unraid

1. Install **Mountarr** from Community Applications (Apps → search "Mountarr") and fill in the Xtream URL, user, password, a web UI password and the connection limit of your source. The template already sets up the mount: the file tree appears in `/mnt/addons/mountarr/vod`.
2. In your Plex (or Jellyfin/Emby) container, add a path: container `/mountarr`, host `/mnt/addons/mountarr`, access mode **Read Only – Slave**.
3. Create libraries for `/mountarr/vod/Movies` and `/mountarr/vod/TV Shows`, or add these folders to existing libraries.

## Plex

- Turn off *Scan my library automatically* and *Run a partial scan when changes are detected* for the Mountarr libraries, because FUSE mounts send no change events. Use Mountarr's partial scans instead: set `PLEX_URL`, `PLEX_TOKEN` and `PLEX_LIBRARY_PATH` (the mount path as Plex sees it, e.g. `/mountarr/vod`). Library IDs are detected automatically.
- Turn off *Empty trash automatically after every scan* (Settings → Library). If the mount is ever unavailable during a scan, Plex would otherwise drop those titles from the library instead of just greying them out. Mountarr empties the trash of its libraries itself, 30 minutes after a scan it sent, but only if the built-in mount was up the whole time and at most 5 % of the items (or 20) are in the trash (`PLEX_EMPTY_TRASH=false` turns this off).
- Turn off *Generate video preview thumbnails*, *intro/credits detection*, *chapter thumbnails*, *loudness analysis* and *voice activity detection* for these libraries, and *Perform extensive media analysis during maintenance* (Settings → Scheduled Tasks). Each of those reads whole files over your source. The activity view shows such reads as *Analysis*.

## Jellyfin / Emby / Kodi

You can use the mount exactly as with Plex. For automatic scans of new titles set `JELLYFIN_URL` and `JELLYFIN_API_KEY` (Dashboard → API Keys), plus `JELLYFIN_LIBRARY_PATH` (the mount path as Jellyfin/Emby sees it) so only the new folders are reported. Emby uses the same settings. With these set, the collections from the Collections page show up in Jellyfin and Emby too, and the dashboard shows what they play.

- Map the parent folder, not `vod` itself: host `/mnt/addons/mountarr` → container `/mountarr`, access mode **Read Only – Slave**. If you map `vod` directly, Jellyfin sees an empty folder after the mount is rebuilt (restart, update, watchdog).
- Slow start when transcoding: Jellyfin probes files with `-analyzeduration 200M -probesize 1G` and sometimes reads the full gigabyte first. Set `JELLYFIN_FFmpeg__probesize=50M` and `JELLYFIN_FFmpeg__analyzeduration=10M` on the Jellyfin container. Applies to the mount and .strm; direct play is not affected.

Or turn on the **.strm export** (`STRM_ENABLED=true`, folder mapped to `/strm`). It writes one small `.strm` file per selected movie or episode and removes stale ones.

- Each file points at Mountarr, never at the source: no login in any file, and playback goes through Mountarr's connection limit and chunking. The address is the one you open the web UI with; set it under Settings › .strm export (or `STRM_BASE_URL=http://<host>:8899`) if your media server reaches Mountarr elsewhere. Until an address is known nothing is written.
- `STRM_BASE_URL=direct` writes the source URL instead (with your login in every file; some clients then connect to the source themselves).
- A small `.nfo` next to each movie and a `tvshow.nfo` per series carry title, year, TMDB ID and poster link, so titles are matched right away (`STRM_NFO=false` turns them off). An `.nfo` your media server saved itself is never touched.

.strm files are found instantly and don't need sizes, but the server can't read media info until playback starts. The mount gives full media info at scan time. Many people use the mount for Plex and .strm for Jellyfin.

## Configuration

Most settings can also be changed in the web UI. Saved UI settings (`/data/settings.json`) take precedence over environment variables.

<details><summary>Environment variables</summary>

| Variable | Default | Description |
|---|---|---|
| `XTREAM_URL` | `http://127.0.0.1:9191` | Xtream / Dispatcharr base URL |
| `XTREAM_USER`, `XTREAM_PASS` | | Xtream credentials |
| `UI_PASSWORD` | | Password of the web UI. Without it the web UI asks for one on the first visit (stored hashed in `/data/auth.json`; delete that file and restart to set a new one). Scripts can use basic auth with any user name. |
| `AUTH_TOKEN` | | If set, the file tree is served only under `/<token>/` |
| `PORT` | `8899` | HTTP port |
| `MOVIES_DIR_NAME` / `SERIES_DIR_NAME` | `Movies` / `TV Shows` | Top-level folder names |
| `ENABLE_MOVIES` / `ENABLE_SERIES` | `true` | Include movies / series |
| `NAME_STRIP_REGEX` | | Regex removed from titles, e.g. `^(?:DE\|EN)\s*-\s*` |
| `ADD_TMDB_TAG` | `true` | Append `{tmdb-ID}` to folder names when known |
| `MERGE_VERSIONS` | `false` | Movies with the same TMDB ID go into one folder as versions (`Title (Year) - DE 4K.mkv`) |
| `COLLECTION_WATCHLIST`, `COLLECTION_WATCHLIST_TITLE` | `false`, `On my watchlist` | Collection of the titles on your watchlists |
| `WATCHLIST_PLEX` | `false` | Include titles from your Plex watchlist in *Only what I pick* mode (uses `PLEX_TOKEN`) |
| `TRAKT_LIST`, `TRAKT_CLIENT_ID` | | A public Trakt list (user name, `user/list` or a trakt.tv link) used the same way; the client ID comes from trakt.tv/oauth/applications |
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

## How it works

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

## Good to know

- **Connection limit:** set `CONNECTION_LIMIT` to the streams your source really has free for Mountarr. The cache warm-up uses one connection, and only while nothing else is read.
- **Request volume:** each file's size is looked up once, paced over hours. If your source limits requests, keep the defaults.
- **Tested with Dispatcharr.** Other Xtream Codes servers should work too, if not please open an issue with the log.
- **Patchy source data:** a broken entry in the source's lists is skipped instead of stopping the catalog, and missing episode numbers, odd ratings or dates are read as well as they can be.
- **Web UI password:** set on the first visit or with `UI_PASSWORD`. Open the port to the internet only behind a reverse proxy with HTTPS; set `AUTH_TOKEN` too, the file tree has no password.

## Development

```bash
python -m unittest discover -s tests -v   # spins up a fake Xtream server, no network needed
python app/main.py                        # with XTREAM_* env vars and DATA_DIR=./data
```

## Support

Bugs, questions and feature requests: [GitHub issues](https://github.com/Ehnkode/Mountarr/issues)

## Disclaimer

Mountarr doesn't provide any content. Use it only with sources and content you are legally allowed to access. Plex, Jellyfin, Emby and Kodi are trademarks of their respective owners, and this project isn't affiliated with any of them.

## License

[MIT](LICENSE)
