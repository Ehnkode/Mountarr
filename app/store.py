"""Saved state in SQLite (state.db). Each save writes only the entries that changed since the
last one, in one transaction: a crash or power cut leaves the last complete save."""
import contextlib
import hashlib
import json
import os
import sqlite3
import threading

from config import C, dlog, log, read_json

# dicts saved entry by entry (sizes alone can be 100,000+ entries); everything else as one value
SPLIT = ("sizes", "series_info", "failures", "fail_reason", "gone", "unused", "seerr")


_NONE = object()


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _digest(text):
    return hashlib.blake2b(text.encode(), digest_size=8).digest()


class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.saved = {}  # (section, key) -> what state.db holds: the value itself or its digest
        self.written = 0  # entries written or deleted by the last save

    @property
    def path(self):
        return os.path.join(C.data_dir, "state.db")

    def _connect(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE IF NOT EXISTS entries (section TEXT NOT NULL, key TEXT NOT NULL, "
                    "value TEXT NOT NULL, PRIMARY KEY (section, key)) WITHOUT ROWID")
        con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        return con

    def load(self):
        """The saved state as one dict (same shape as state.json). state.json is taken over when
        there is no state.db yet, or when an older Mountarr wrote it after that (a downgrade and a
        new upgrade). It is left in place, so a downgrade still finds it. FileNotFoundError when
        there is neither."""
        with self.lock:
            self.saved = {}
            d, taken = None, None
            if os.path.isfile(self.path):
                try:
                    d, taken = self._read()
                except sqlite3.DatabaseError as e:
                    broken = self.path + ".broken"
                    log(f"State: {os.path.basename(self.path)} unreadable ({e}), moved to {os.path.basename(broken)}")
                    self.saved, taken = {}, None
                    for ext in ("", "-wal", "-shm"):
                        with contextlib.suppress(OSError):
                            os.replace(self.path + ext, broken + ext)
            old = C.state_file
            if os.path.isfile(old):
                with open(old, "rb") as f:
                    mark = hashlib.blake2b(f.read(), digest_size=16).hexdigest()
                if d is None or mark != taken:
                    d = read_json(old)
                    self._write(d, mark)
                    log(f"State: {os.path.basename(old)} taken over into {os.path.basename(self.path)}")
            if d is None:
                raise FileNotFoundError(self.path)
            return d

    def _read(self):
        d = {s: {} for s in SPLIT}
        with contextlib.closing(self._connect()) as con:
            for section, key, value in con.execute("SELECT section, key, value FROM entries"):
                v = json.loads(value)
                self.saved[(section, key)] = v if isinstance(v, (int, float, str)) else _digest(value)
                if section in SPLIT:
                    d[section][key] = v
                elif section == "":
                    d[key] = v
            taken = con.execute("SELECT value FROM meta WHERE key = 'state.json'").fetchone()
        return d, taken and taken[0]

    def save(self, d):
        with self.lock:
            self._write(d)

    def _write(self, d, mark=None):
        marks, put = {}, []
        for k, v in d.items():
            items = v.items() if k in SPLIT else ((k, v),)
            section = k if k in SPLIT else ""
            for key, value in items:
                # numbers and text (most entries: sizes) are compared as they are, the rest by digest;
                # in-place changes of a nested dict are seen that way too
                text = None if isinstance(value, (int, float, str)) else _dump(value)
                m = marks[(section, key)] = value if text is None else _digest(text)
                was = self.saved.get((section, key), _NONE)
                if type(was) is not type(m) or was != m:  # type: 1 and 1.0 and True are equal
                    put.append((section, key, _dump(value) if text is None else text))
        gone = [k for k in self.saved if k not in marks]
        os.makedirs(C.data_dir, exist_ok=True)
        with contextlib.closing(self._connect()) as con:
            with con:  # one transaction: all of it or nothing
                con.executemany("INSERT OR REPLACE INTO entries (section, key, value) VALUES (?, ?, ?)", put)
                con.executemany("DELETE FROM entries WHERE section = ? AND key = ?", gone)
                if mark:  # the state.json taken over: only a changed one is taken over again
                    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('state.json', ?)", (mark,))
        self.saved = marks
        self.written = len(put) + len(gone)
        dlog(f"State saved: {self.written} entries changed")


ST = Store()
