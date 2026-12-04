<p align="center"><img src="docs/logo.png" width="128" alt="Mountarr logo"></p>

<h1 align="center">Mountarr</h1>

<p align="center"><b>Your IPTV VOD library as real files for Plex, Jellyfin and Emby.</b></p>

<p align="center">Mount the movies and series of an Xtream Codes source, such as <a href="https://github.com/Dispatcharr/Dispatcharr">Dispatcharr</a>, as a real folder tree with real file sizes. Plex, Jellyfin and Emby scan it like files on disk, and nothing is downloaded.</p>

<p align="center"><img src="docs/screenshot-dashboard.jpg" width="49%" alt="Dashboard"> <img src="docs/screenshot-movies.jpg" width="49%" alt="Movie browser"></p>

---

## Why

Media servers want files. An Xtream VOD catalog is a list of stream URLs. The usual workarounds each give something up:

- **.strm files** work in Jellyfin, Emby and Kodi, but Plex can't play them.
- **Download / cache tools** fill your disk.
- **Plain HTTP mounts** fail because Xtream servers don't list folders, and many don't answer `HEAD` requests with a size. Without a size, Plex marks the file as unavailable.

Mountarr is a small container that sits between your source and your media server. It turns the catalog into a folder tree with Plex-friendly names, works out the real size of every file in the background, mounts the tree with its built-in rclone and passes playback through with careful connection handling. You only add the folder to your library like any other.

## Features

- **Real file tree:** `Movies/Title (Year) {tmdb-123}/Title (Year).mkv` and `TV Shows/Show (Year)/Season 01/Show (Year) - s01e02.mkv`. Duplicates are kept apart and provider prefixes such as `DE - ` can be stripped.
- **Built-in mount:** rclone runs inside the container. No host scripts, it unmounts cleanly on stop and repairs a dead mount by itself.
- **Real sizes:** each file is probed once (HEAD, falling back to a 1-byte range request) and cached. Titles only appear once their size is known, so the media server never sees a broken file. Sizes survive restarts and the nightly ID changes some sources do.
- **Kind to your source:** a single connection limit covers playback and probing. Size lookups only use idle connections and always leave one free for playback. Reads are split into small, fully completed upstream ranges, so a seek or an aborted read never leaves a hung session behind. Failing titles back off for hours instead of being retried in a loop.
- **Fast library scans:** the start and end of every file are kept in a header cache on disk. Media analysis in Plex, Jellyfin or Emby then costs about one request to your source per file, and a rescan none at all. While one file is analysed, the next ones are prefetched over idle connections.
- **Versions:** optional. The same movie offered several times (languages, 4K) becomes one movie with several versions in Plex, Jellyfin and Emby.
- **Plex collections:** turn VOD categories into Plex collections with one click, plus *On my watchlist*. Kept up to date every hour, and only collections Mountarr made are ever changed. [Rotatarr](https://github.com/Ehnkode/rotatarr) can rotate them on the home screen.
- **Watchlist mode:** in *Only what I pick* mode, titles on your Plex watchlist or a public Trakt list show up by themselves.
- **Web UI:** a dashboard with progress, ETA, recently added titles and a live view of what is read right now (playback, scans, prefetch), a poster browser for movies and series with include / exclude on hover, a filter for titles the source can't deliver with a retry button, *Everything* or *Only what I pick* mode, and category switches.
- **.strm export** for Jellyfin, Emby and Kodi, from the same selection.
- **Automatic scans:** optional. New folders are sent to Plex as targeted partial scans, and reported to Jellyfin or Emby, so you don't need full library scans.
- **Logs and update notice in the UI:** the latest log lines right in the browser (credentials hidden) and a notice when a new version is out.
- **Small:** one Python file using only the standard library, plus rclone for the mount.

## Quick start (Docker)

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
      UI_PASSWORD: changeme
      CONNECTION_LIMIT: "2"
    volumes:
      - ./data:/data
      - /mnt/mountarr:/mountarr:rshared  # the file tree appears in /mnt/mountarr/vod on the host
```

Open `http://<host>:8899/ui`. The first catalog load takes a minute, and then sizes start coming in. Large catalogs take a while to probe completely (100k+ files can take a day or more), but titles appear in the tree as soon as their own size is known.

Map `/mnt/mountarr` into your media server container with **rslave** propagation (`/mnt/mountarr:/mountarr:ro,rslave`) and add `/mountarr/vod/Movies` and `/mountarr/vod/TV Shows` as libraries. The media server can be started before or after Mountarr.

<details><summary>Mounting on the host instead (old way)</summary>

Leave out `cap_add`, `devices`, `security_opt` and the `/mountarr` volume, install rclone on the host and run [`scripts/mount.sh`](scripts/mount.sh) at boot:

```bash
MOUNTARR_URL=http://127.0.0.1:8899 BASE=/mnt/mountarr ./scripts/mount.sh
```
If Mountarr finds a working mount from the host it leaves it alone.
</details>

## Unraid

1. Install **Mountarr** from Community Applications (Apps → search "Mountarr") and fill in the Xtream URL, user, password, a web UI password and the connection limit of your source. The template already sets up the mount: the file tree appears in `/mnt/addons/mountarr/vod`.
2. In your Plex (or Jellyfin/Emby) container, add a path: container `/mountarr`, host `/mnt/addons/mountarr`, access mode **Read Only – Slave**.
3. Create libraries for `/mountarr/vod/Movies` and `/mountarr/vod/TV Shows`, or add these folders to existing libraries.

## Plex

- Turn off *Scan my library automatically* and *Run a partial scan when changes are detected* for the Mountarr libraries, because FUSE mounts send no change events. Use Mountarr's partial scans instead: set `PLEX_URL`, `PLEX_TOKEN` and `PLEX_LIBRARY_PATH` (the mount path as Plex sees it, e.g. `/mountarr/vod`). Library IDs are detected automatically.
- Turn off *Empty trash automatically after every scan* (Settings → Library). If the mount is ever unavailable during a scan, Plex would otherwise drop those titles from the library instead of just greying them out. Empty the trash by hand now and then, when Mountarr shows "All done".
- Turn off *Generate video preview thumbnails*, *intro/credits detection* and *chapter thumbnails* for these libraries. Each of those reads whole files over your source.
- `PLEX_SCAN_DELAY_MINUTES` (default 15) must be longer than rclone's `--dir-cache-time` (10 min).

## Jellyfin / Emby / Kodi

You can use the mount exactly as with Plex. For automatic scans of new titles set `JELLYFIN_URL` and `JELLYFIN_API_KEY` (Dashboard → API Keys), plus `JELLYFIN_LIBRARY_PATH` (the mount path as Jellyfin/Emby sees it) so only the new folders are reported. Emby uses the same settings.

Or turn on the **.strm export** (`STRM_ENABLED=true`, folder mapped to `/strm`). It writes one small `.strm` file per selected movie or episode and removes stale ones.

- By default each file points straight at the source URL, so Mountarr isn't involved in playback.
- Set `STRM_BASE_URL=http://<host>:8899` to send playback through Mountarr instead, so its connection limit and chunking apply.

.strm files are found instantly and don't need sizes, but the server can't read media info until playback starts. The mount gives full media info at scan time. Many people use the mount for Plex and .strm for Jellyfin.

## Configuration

Everything except the paths and passwords can also be changed in the web UI. Saved UI settings (`/data/settings.json`) take precedence over environment variables.

| Variable | Default | Description |
|---|---|---|
| `XTREAM_URL` | `http://127.0.0.1:9191` | Xtream / Dispatcharr base URL |
| `XTREAM_USER`, `XTREAM_PASS` | | Xtream credentials |
| `UI_PASSWORD` | | Basic auth for `/ui` and `/api` (any user name). **Set it.** |
| `AUTH_TOKEN` | | If set, the file tree is served only under `/<token>/` |
| `PORT` | `8899` | HTTP port |
| `MOVIES_DIR_NAME` / `SERIES_DIR_NAME` | `Movies` / `TV Shows` | Top-level folder names |
| `ENABLE_MOVIES` / `ENABLE_SERIES` | `true` | Include movies / series |
| `NAME_STRIP_REGEX` | | Regex removed from titles, e.g. `^(?:DE\|EN)\s*-\s*` |
| `ADD_TMDB_TAG` | `true` | Append `{tmdb-ID}` to folder names when known |
| `MERGE_VERSIONS` | `false` | Movies with the same TMDB ID go into one folder as versions (`Title (Year) - DE 4K.mkv`) |
| `COLLECTION_WATCHLIST`, `COLLECTION_WATCHLIST_TITLE` | `false`, `On my watchlist` | Plex collection of the titles on your watchlists |
| `WATCHLIST_PLEX` | `false` | Include titles from your Plex watchlist in *Only what I pick* mode (uses `PLEX_TOKEN`) |
| `TRAKT_LIST`, `TRAKT_CLIENT_ID` | | A public Trakt list (user name, `user/list` or a trakt.tv link) used the same way; the client ID comes from trakt.tv/oauth/applications |
| `CONNECTION_LIMIT` | `2` | Max parallel upstream connections (playback + probing) |
| `PROBE_WORKERS` | `1` | Parallel size lookups (at most `CONNECTION_LIMIT - 1`) |
| `PROBE_DELAY_SECONDS` | `0.5` | Pause between lookups per worker |
| `CHUNK_MB` | `8` | Upstream range size; `0` passes client ranges through unchanged |
| `HEADER_CACHE_GB` | `20` | Disk space for the header cache in `/data/cache` (about 2 to 5 MB per file); `0` turns it off |
| `PREFETCH` | `true` | Load the start and end of the next files while the media server analyses one |
| `CATALOG_REFRESH_HOURS` | `6` | How often the catalog is reloaded |
| `PLEX_URL`, `PLEX_TOKEN`, `PLEX_LIBRARY_PATH` | | Enable automatic partial scans |
| `PLEX_SECTION_MOVIES`, `PLEX_SECTION_SERIES` | auto | Library IDs, if auto-detection picks the wrong ones |
| `JELLYFIN_URL`, `JELLYFIN_API_KEY`, `JELLYFIN_LIBRARY_PATH` | | Automatic scans for Jellyfin or Emby (`EMBY_*` names work too) |
| `AUTO_SCAN` | `true` | `false` = only scan when you press the button in the UI (Plex and Jellyfin/Emby; `PLEX_AUTO_SCAN` still works) |
| `PLEX_SCAN_INTERVAL_MINUTES` / `PLEX_SCAN_DELAY_MINUTES` | `30` / `15` | Scan pacing |
| `STRM_ENABLED`, `STRM_DIR`, `STRM_BASE_URL` | `false`, `/strm`, | .strm export |
| `BUILTIN_MOUNT` | `true` | Mount the tree inside the container when `/mountarr` is mapped and `/dev/fuse` is available |
| `MOUNT_DIR` | `/mountarr` | Container folder for the built-in mount (the tree goes to `<MOUNT_DIR>/vod`) |
| `UPDATE_CHECK` | `true` | Ask GitHub twice a day for the latest version number and show a notice in the UI |

## How it works

```
Plex / Jellyfin ──read──▶ rclone mount (in Mountarr) ──HTTP──▶ Mountarr ──ranges──▶ Xtream source
                                                    │
                                     catalog, sizes, selection (/data)
```

1. **Catalog:** `player_api.php` provides movies, series and categories. Series episode lists load lazily in the background.
2. **Sizes:** a background queue probes each file once. Titles you picked go first. Results are stored by stream ID and by path, so a source that re-numbers its streams doesn't trigger a re-probe.
3. **Listing:** rclone's HTTP backend reads ordinary HTML directory listings. Only files with a known size are listed.
4. **Header cache:** the first 1 to 4 MB (as far as scanners read, learned from the last files) and the end of a file (2 to 16 MB, as far as scanners actually read) are fetched in one request each and kept in `/data/cache`. Scanners read only these parts, so they are answered from disk. When a scanner reads a file, the next files in listing order are prefetched over idle connections; if the scanner doesn't use them, prefetching pauses. The least recently used parts are dropped when the cache is full.
5. **Playback:** a client range is fetched as a series of closed upstream ranges (`CHUNK_MB`), each read to the end. When a new request for the same file arrives (a seek), the older one is cancelled. Connections above the limit wait for a free slot instead of failing.

## Good to know

- **Request volume:** finding out file sizes takes one small request per file. For a large catalog that's many requests spread over hours or days. Mountarr paces them (`PROBE_WORKERS`, `PROBE_DELAY_SECONDS`), but if your source limits requests, keep the defaults or slow them down.
- **Connection limit:** set `CONNECTION_LIMIT` to the number of streams your source really has free for Mountarr. If other apps or people use the same account, go lower, otherwise the source answers with errors when everything is busy.
- **Tested with Dispatcharr.** Other Xtream Codes servers should work the same way. If yours behaves differently, please open an issue with the log.
- **Set `UI_PASSWORD`** if the port is reachable by anyone but you.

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
