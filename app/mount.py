"""Built-in mount: rclone inside the container, no host script needed."""
import base64
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from config import C, dlog, log, MOUNT_HANG


# --------------------------------------------------------------------------- #
# Built-in mount: rclone inside the container, no host script needed.
# Needs /dev/fuse, SYS_ADMIN and MOUNT_DIR mapped with shared propagation.
# --------------------------------------------------------------------------- #
class Mount:
    def __init__(self):
        self.proc = None
        self.state = "off"       # off | starting | mounted | error | external
        self.error = ""
        self.stopping = False
        self.since = 0.0
        self.rc = None           # (port, password) of rclone's remote control, see refresh()
        self.rc_lock = threading.Lock()
        self.stale, self.refreshing, self.rc_failed = set(), False, False

    @property
    def point(self):
        return C.mount_dir + "/vod"

    def available(self):
        return (C.builtin_mount and os.path.isdir(C.mount_dir) and os.path.exists("/dev/fuse")
                and bool(shutil.which("rclone")))

    def _has_flag(self, flag):
        if not hasattr(self, "_help"):
            try:
                self._help = subprocess.run(["rclone", "mount", "--help"], capture_output=True,
                                            text=True, timeout=20).stdout
            except (OSError, subprocess.SubprocessError):
                self._help = ""
        return flag in self._help

    def _mounted(self):
        try:
            with open("/proc/self/mountinfo") as f:
                return any(line.split()[4] == self.point for line in f)
        except OSError:
            return False

    def _alive(self, timeout=None):
        """True if something is mounted there and answers (a dead FUSE mount raises ENOTCONN).
        A hung mount never answers and would block the caller for good, so the check runs in its
        own thread and counts as failed after the timeout; a check still hanging is not repeated."""
        def check():
            try:
                os.listdir(self.point)
                self._probe["ok"] = True
            except OSError:
                self._probe["ok"] = False
            self._probe["done"].set()

        if not getattr(self, "_probe", None) or self._probe["done"].is_set():
            self._probe = {"ok": False, "done": threading.Event(), "since": time.time()}
            threading.Thread(target=check, daemon=True).start()
        probe = self._probe
        left = probe["since"] + (timeout or MOUNT_HANG) - time.time()
        return probe["done"].wait(max(0, left)) and probe["ok"]

    def _unmount(self):
        for cmd in (["fusermount3", "-uz"], ["fusermount", "-uz"], ["umount", "-l"]):
            if shutil.which(cmd[0]):
                try:
                    subprocess.run(cmd + [self.point], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                if not self._mounted():
                    return

    def _pipe(self, proc):
        for raw in proc.stderr:
            line = raw.decode(errors="replace").strip()
            if line and "Serving remote control on" not in line:
                log("rclone:", line)

    def _start(self):
        if self._mounted():
            if self._alive() and self.proc is None:
                # mounted by a host script: leave it alone
                if self.state != "external":
                    log(f"Mount: {self.point} is already mounted from outside, built-in mount stays off")
                self.state = "external"
                return
            log("Mount: removing a stale mount at", self.point)
            self._unmount()
        os.makedirs(self.point, exist_ok=True)
        url = f"http://127.0.0.1:{C.port}/" + (f"{urllib.parse.quote(C.auth_token)}/" if C.auth_token else "")
        with socket.socket() as s:  # a free local port for rclone's remote control (refresh())
            s.bind(("127.0.0.1", 0))
            self.rc, self.rc_failed = (s.getsockname()[1], os.urandom(16).hex()), False
        env = dict(os.environ, RCLONE_HTTP_URL=url, RCLONE_CONFIG="/dev/null",
                   RCLONE_RC_USER="mountarr", RCLONE_RC_PASS=self.rc[1])
        cmd = ["rclone", "mount", ":http:", self.point,
               "--read-only", "--allow-other", "--uid", C.puid, "--gid", C.pgid, "--umask", "002",
               "--dir-cache-time", "10m", "--attr-timeout", "10m", "--poll-interval", "0",
               "--vfs-cache-mode", "off", "--buffer-size", "2M",
               "--vfs-read-chunk-size", "32M", "--vfs-read-chunk-size-limit", "512M",
               "--checkers", "4", "--transfers", "2",
               "--timeout", "1m", "--contimeout", "15s", "--low-level-retries", "1",
               "--rc", "--rc-addr", f"127.0.0.1:{self.rc[0]}", "--log-level", "NOTICE"]
        if self._has_flag("--direct-io"):
            cmd.append("--direct-io")  # streamed data skips the page cache: no memory pressure on the host
        self.state, self.error = "starting", ""
        self.proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        threading.Thread(target=self._pipe, args=(self.proc,), daemon=True).start()
        for _ in range(40):
            if self.proc.poll() is not None:
                break
            if self._mounted():
                self.state, self.since = "mounted", time.time()
                log(f"Mount: file tree mounted at {self.point}")
                return
            time.sleep(0.5)
        self.state = "error"
        self.error = "rclone did not mount (see log)" if self.proc.poll() is None else \
            f"rclone exited with code {self.proc.returncode} (see log)"
        log("Mount:", self.error)
        if self.proc.poll() is None:
            self.proc.terminate()
        self.proc = None

    def refresh(self, dirs=("",)):
        """Have rclone read these folders of the tree again ("" is the top), so a change shows up
        at once instead of after --dir-cache-time. Through rclone's remote control (vfs/refresh):
        a SIGHUP made rclone forget every listing, but a folder the kernel still held from before
        (--attr-timeout) kept its old listing, so new titles often stayed hidden for 10 minutes.
        Only the built-in mount: a host script's rclone is out of reach, there new titles appear
        after at most 10 minutes."""
        p = self.proc
        with self.rc_lock:
            if self.state != "mounted" or not self.rc or not p or p.poll() is not None:
                return
            self.stale.update(dirs)
            if self.refreshing:
                return  # the running pass picks these up as well
            self.refreshing = True
        threading.Thread(target=self._refresh, daemon=True).start()

    def _refresh(self):
        while True:
            with self.rc_lock:
                dirs, self.stale = sorted(self.stale, key=lambda d: (d.count("/"), d)), set()
                if not dirs or self.state != "mounted" or not self.rc:
                    self.refreshing = False
                    return
            calls = [{}] if "" in dirs else []  # the top folder is the call without a name
            named = [d for d in dirs if d]
            for i in range(0, len(named), 100):
                calls.append({"dir" + (str(n + 1) if n else ""): d for n, d in enumerate(named[i:i + 100])})
            for params in calls:
                try:
                    res = self._rc_call(params)
                except (OSError, ValueError) as e:
                    if not self.rc_failed:
                        log(f"Mount: rclone did not read the changed folders again ({e}), "
                            "changes show up within 10 minutes")
                    self.rc_failed = True
                    continue
                bad = {k: v for k, v in res.items() if v != "OK"}
                if bad:
                    dlog(f"Mount: folders not read again: {bad}")

    def _rc_call(self, params):
        port, password = self.rc
        auth = base64.b64encode(f"mountarr:{password}".encode()).decode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/vfs/refresh", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Basic " + auth})
        with LOCAL.open(req, timeout=300) as r:
            return json.load(r).get("result") or {}

    def loop(self):
        delay = 10
        time.sleep(2)  # let the web server come up first
        while not self.stopping:
            try:
                if self.state == "mounted" and (self.proc is None or self.proc.poll() is not None):
                    code = self.proc.returncode if self.proc else "?"
                    log(f"Mount: rclone stopped (code {code}), mounting again")
                    self.proc, self.state = None, "error"
                    self.error = f"rclone stopped (code {code})"
                    self._unmount()
                if self.state in ("off", "error", "external"):
                    self._start()
                    delay = 10 if self.state in ("mounted", "external") else min(delay * 2, 300)
                elif self.state == "mounted" and not self._alive():
                    log("Mount: the mount stopped answering, mounting again")
                    if self.proc and self.proc.poll() is None:
                        # kill, not terminate: a hung rclone may ignore SIGTERM, and only its exit
                        # releases every process waiting on the mount (they get an error instead)
                        self.proc.kill()
                        try:
                            self.proc.wait(10)
                        except subprocess.TimeoutExpired:
                            pass
                    self.proc, self.state = None, "error"
                    self._unmount()
                    delay = 10
            except Exception as e:
                self.state, self.error = "error", f"{type(e).__name__}: {e}"
                log("Mount failed:", self.error)
            time.sleep(delay if self.state != "mounted" else 15)

    def stop(self):
        self.stopping = True
        if self.proc and self.proc.poll() is None:
            self._unmount()
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            log("Mount: unmounted", self.point)

    def info(self):
        if not self.available() and self.state == "off":
            return {"mode": "script", "path": None, "ok": None, "error": ""}
        return {"mode": "external" if self.state == "external" else "built-in", "path": self.point,
                "ok": True if self.state in ("mounted", "external") else None if self.state in ("off", "starting")
                else False, "error": self.error}


M = Mount()


LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 127.0.0.1, never through a proxy
