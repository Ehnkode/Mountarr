#!/bin/bash
# Unraid: User Scripts -> "At Stopping of Array". Removes the mount and every leftover rclone process.
BASE=${BASE:-/mnt/addons/mountarr}
fusermount -uz "$BASE/vod" 2>/dev/null
pkill -f "rclone mount :http: $BASE/vod" 2>/dev/null
sleep 2
pkill -9 -f "rclone mount :http: $BASE/vod" 2>/dev/null
umount -l "$BASE" 2>/dev/null
echo "Mountarr mount removed"
exit 0
