#!/bin/bash
# Mount Mountarr's file tree with rclone so Plex/Jellyfin/Emby see normal files.
# Unraid: User Scripts -> "At Startup of Array" (run in background).
# Other hosts: run once at boot (systemd unit, cron @reboot, ...).

MOUNTARR_URL=${MOUNTARR_URL:-http://127.0.0.1:8899}   # append /<AUTH_TOKEN> if you set one
BASE=${BASE:-/mnt/addons/mountarr}                    # map THIS folder into your media server (Slave/rslave)
MOUNT=$BASE/vod
LOG=${LOG:-/var/log/rclone-mountarr.log}              # keep it off the Unraid array (blocks array stop)
MEDIA_CONTAINER=${MEDIA_CONTAINER:-}                  # e.g. "plex": restarted once if it can't see the mount
CONTAINER_PATH=${CONTAINER_PATH:-/mountarr/vod}       # where the mount appears inside that container

cd /   # never keep a working directory on the array

command -v rclone >/dev/null || { echo "rclone not found (Unraid: install the rclone plugin)"; exit 1; }
if mountpoint -q "$MOUNT"; then echo "Already mounted: $MOUNT"; exit 0; fi

# Small tmpfs base with shared propagation, so re-mounts reach containers
# that map $BASE with "Slave"/rslave propagation without restarting them.
mkdir -p "$BASE"
mountpoint -q "$BASE" || mount -t tmpfs -o size=1m,mode=0755 tmpfs "$BASE"
mount --make-rshared "$BASE"
mkdir -p "$MOUNT"
fusermount -uz "$MOUNT" 2>/dev/null

echo "Waiting for Mountarr at $MOUNTARR_URL ..."
for _ in $(seq 1 120); do
  curl -fs "${MOUNTARR_URL%/}/_status" >/dev/null && break
  sleep 5
done
curl -fs "${MOUNTARR_URL%/}/_status" >/dev/null || { echo "Mountarr not reachable, giving up"; exit 1; }

RCLONE_HTTP_URL="${MOUNTARR_URL%/}/" rclone mount :http: "$MOUNT" \
  --read-only --allow-other \
  --uid 99 --gid 100 --umask 002 \
  --dir-cache-time 10m --attr-timeout 10m --poll-interval 0 \
  --vfs-cache-mode off \
  --buffer-size 16M \
  --vfs-read-chunk-size 32M --vfs-read-chunk-size-limit 512M \
  --checkers 4 --transfers 2 \
  --timeout 1m --contimeout 15s --low-level-retries 3 \
  --log-file "$LOG" --log-level NOTICE \
  --daemon

sleep 3
if mountpoint -q "$MOUNT"; then echo "OK: mounted at $MOUNT"; else echo "Mount failed, see $LOG"; exit 1; fi

# If the media server started before the mount existed it may not see it: restart it once.
if [ -n "$MEDIA_CONTAINER" ] && docker ps --format '{{.Names}}' | grep -qx "$MEDIA_CONTAINER"; then
  if ! docker exec "$MEDIA_CONTAINER" sh -c "ls '$CONTAINER_PATH/' 2>/dev/null | grep -q ."; then
    echo "$MEDIA_CONTAINER cannot see the mount, restarting it ..."
    docker restart "$MEDIA_CONTAINER" >/dev/null
  fi
fi
