"""Unit tests for pure helpers of the app. Run: python -m unittest -v"""
import errno
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import activity  # noqa: E402
import api  # noqa: E402
import catalog  # noqa: E402
import config  # noqa: E402
import hcache  # noqa: E402
import mediaserver  # noqa: E402
import mount  # noqa: E402
import names  # noqa: E402
import seerr  # noqa: E402
import state  # noqa: E402
import store  # noqa: E402
import strm  # noqa: E402
import upstream  # noqa: E402
import warmup  # noqa: E402
import web  # noqa: E402
import workers  # noqa: E402


def el(eid, payload):
    n = len(payload)
    size = bytes([0x80 | n]) if n < 127 else bytes([0x40 | n >> 8, n & 0xFF])
    return eid + size + payload


def mkv(seeks, size):
    """Start of a Matroska file whose SeekHead points to (element id, position) pairs."""
    seekhead = b"".join(el(b"\x4d\xbb", el(b"\x53\xab", i) + el(b"\x53\xac", p.to_bytes(4, "big")))
                        for i, p in seeks)
    head = el(b"\x1a\x45\xdf\xa3", b"\x42\x86\x81\x01") + b"\x18\x53\x80\x67" + b"\x01" + b"\xff" * 7
    seg = len(head)
    head += el(b"\x11\x4d\x9b\x74", seekhead) + el(b"\x1f\x43\xb6\x75", b"\x00" * 50)
    return head + b"\x00" * 1000, seg


def atom(kind, n):
    return n.to_bytes(4, "big") + kind


class TestIndexStart(unittest.TestCase):
    SIZE = 900_000_000

    def test_mkv_cues_at_the_end(self):
        pos = self.SIZE - 300_000 - 100
        head, seg = mkv([(b"\x15\x49\xa9\x66", 200), (b"\x1c\x53\xbb\x6b", pos)], self.SIZE)
        self.assertEqual(hcache.index_start(head, self.SIZE), seg + pos)

    def test_mkv_tags_behind_cues_count_from_the_first(self):
        cues, tags = self.SIZE - 500_000, self.SIZE - 20_000
        head, seg = mkv([(b"\x12\x54\xc3\x67", tags), (b"\x1c\x53\xbb\x6b", cues)], self.SIZE)
        self.assertEqual(hcache.index_start(head, self.SIZE), seg + cues)

    def test_mkv_attachments_at_the_end_count_too(self):
        cues, cover = self.SIZE - 400_000, self.SIZE - 1_600_000  # e.g. a cover picture behind the cues
        head, seg = mkv([(b"\x1c\x53\xbb\x6b", cues), (b"\x19\x41\xa4\x69", cover)], self.SIZE)
        self.assertEqual(hcache.index_start(head, self.SIZE), seg + cover)

    def test_mkv_cues_in_front_or_missing_is_unknown(self):
        head, _ = mkv([(b"\x1c\x53\xbb\x6b", 4000)], self.SIZE)
        self.assertIsNone(hcache.index_start(head, self.SIZE))
        head, _ = mkv([(b"\x15\x49\xa9\x66", 200)], self.SIZE)
        self.assertIsNone(hcache.index_start(head, self.SIZE))

    def test_mp4(self):
        front = atom(b"ftyp", 24) + b"\x00" * 16 + atom(b"moov", 5000) + b"\x00" * 4992
        self.assertEqual(hcache.index_start(front, self.SIZE), self.SIZE)  # nothing needed at the end
        mdat = self.SIZE - 24 - 1_000_000
        back = atom(b"ftyp", 24) + b"\x00" * 16 + atom(b"mdat", mdat) + b"\x00" * 100
        self.assertEqual(hcache.index_start(back, self.SIZE), 24 + mdat)

    def test_unknown_and_broken(self):
        self.assertIsNone(hcache.index_start(b"RIFF" + b"\x00" * 100, self.SIZE))
        self.assertIsNone(hcache.index_start(b"\x1a\x45\xdf\xa3\x00", self.SIZE))
        head, _ = mkv([(b"\x1c\x53\xbb\x6b", self.SIZE - 1000)], self.SIZE)
        self.assertIsNone(hcache.index_start(head[:40], self.SIZE))  # cut off inside the SeekHead


class TestMakeRoom(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        config.C.data_dir, config.C.header_cache_gb = self.dir, 1
        hcache.HC.__init__()
        hcache.HC.load()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_only_lower_ranked_unread_parts_make_way(self):
        f = {"mtime": time.time() - 86400}
        hcache.HC.put("read.part", b"x" * 1000)                                  # really read
        hcache.HC.put("low.part", b"x" * 1000, warmup.Warmup.stamp(5, f))             # warmed, low rank
        hcache.HC.put("mid.part", b"x" * 1000, warmup.Warmup.stamp(3, f))             # warmed, higher rank
        budget = hcache.HC.total
        # a rank-4 part may push out the rank-5 one, not the rank-3 one or what was read
        self.assertTrue(hcache.HC.make_room(1000, warmup.Warmup.stamp(4, f), budget))
        self.assertEqual(set(hcache.HC.index), {"read.part", "mid.part"})
        self.assertFalse(hcache.HC.make_room(1000, warmup.Warmup.stamp(4, f), budget - 1000))
        self.assertEqual(set(hcache.HC.index), {"read.part", "mid.part"})
        # a part of a really read file never pushes out what was read
        self.assertTrue(hcache.HC.make_room(1000, time.time(), budget - 1000))
        self.assertEqual(set(hcache.HC.index), {"read.part"})

    def test_stamps_rank_and_age(self):
        new, old = {"mtime": time.time()}, {"mtime": time.time() - 400 * 86400}
        self.assertGreater(warmup.Warmup.stamp(1, old), warmup.Warmup.stamp(2, new))
        self.assertGreater(warmup.Warmup.stamp(5, new), warmup.Warmup.stamp(5, old))
        self.assertLess(warmup.Warmup.stamp(1, new), hcache.WARM_BASE)


class TestFullDisk(unittest.TestCase):
    """A disk that takes no new files (Unraid below a share's minimum free space) must not
    leave settings unsaveable or .tmp leftovers behind."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "settings.json")
        self.open = os.open

    def tearDown(self):
        os.open = self.open
        shutil.rmtree(self.dir, ignore_errors=True)

    def refuse_new(self, path, flags, *a):
        if flags & os.O_CREAT:
            raise OSError(errno.ENOSPC, "No space left on device")
        return self.open(path, flags, *a)

    def test_rewrites_the_existing_file_in_place(self):
        config.write_json(self.path, {"a": "long old value"}, backup=True)
        os.open = self.refuse_new
        config.write_json(self.path, {"a": 1}, backup=True)
        self.assertEqual(config.read_json(self.path), {"a": 1})
        self.assertEqual(os.listdir(self.dir), ["settings.json"])

    def test_clear_message_when_there_is_no_file_yet(self):
        os.open = self.refuse_new
        with self.assertRaises(OSError):
            config.write_json(self.path, {"a": 1})
        self.assertEqual(os.listdir(self.dir), [])
        data_dir = config.C.data_dir
        try:
            config.C.data_dir = self.dir
            with self.assertRaises(config.Refused):
                config.save_settings()
        finally:
            config.C.data_dir = data_dir


class TestMountRefresh(unittest.TestCase):
    """A changed tree must reach the mount at once: rclone's cached folder listing would
    otherwise hide re-included or new titles for --dir-cache-time (10 min). rclone reads
    exactly the folders whose content changed again (remote control, vfs/refresh)."""

    class Proc:
        def poll(self):
            return None

    def setUp(self):
        self.saved = (config.C.mode, config.C.excluded_titles, config.C.enable_series, config.C.strm_enabled,
                      config.C.list_unknown_size, mount.M.proc, mount.M.state, mount.M.rc)
        config.C.mode, config.C.excluded_titles, config.C.enable_series, config.C.strm_enabled = "all", [], False, False
        config.C.list_unknown_size = False
        mount.M.proc, mount.M.state, mount.M.rc = self.Proc(), "mounted", (1, "pw")
        self.calls = []
        mount.M._rc_call = lambda params: self.calls.append(params) or {v: "OK" for v in params.values()}
        self.s = state.State()
        self.s.movies = [{"id": 1, "name": "Alpha", "year": "2020", "ext": "mkv"},
                         {"id": 2, "name": "Beta", "year": "2021", "ext": "mkv"}]
        self.s.sizes = {"m1": 10, "m2": 20}
        self.s.rebuild(initial=True)

    def tearDown(self):
        vars(mount.M).pop("_rc_call", None)
        (config.C.mode, config.C.excluded_titles, config.C.enable_series, config.C.strm_enabled,
         config.C.list_unknown_size, mount.M.proc, mount.M.state, mount.M.rc) = self.saved

    def refreshed(self):
        for _ in range(200):
            if not mount.M.refreshing:
                break
            time.sleep(0.01)
        calls, self.calls[:] = list(self.calls), []
        return calls

    def test_exclude_and_include_again_read_the_folder_again(self):
        self.assertEqual(self.refreshed(), [])  # nothing to read again at start
        config.C.excluded_titles = ["m:beta (2021)"]
        self.s.rebuild()
        self.assertNotIn("Beta (2021)", self.s.tree[config.C.movies_dir])
        self.assertEqual(self.refreshed(), [{"dir": config.C.movies_dir}])
        config.C.excluded_titles = []
        self.s.rebuild()
        self.assertIn("Beta (2021)", self.s.tree[config.C.movies_dir])
        self.assertEqual(self.refreshed(), [{"dir": config.C.movies_dir}])

    def test_new_title_reads_its_parent_unchanged_tree_nothing(self):
        self.s.rebuild()
        self.assertEqual(self.refreshed(), [])
        self.s.movies.append({"id": 3, "name": "Gamma", "year": "2022", "ext": "mkv"})
        self.s.rebuild()
        self.assertEqual(self.refreshed(), [])  # size unknown yet: not listed, nothing changed
        self.s.sizes["m3"] = 30
        self.s.rebuild()
        self.assertEqual(self.refreshed(), [{"dir": config.C.movies_dir}])  # the new folder itself is not cached

    def test_new_top_folder_reads_the_top_parents_first(self):
        config.C.enable_series = True
        self.s.rebuild()
        self.assertEqual(self.refreshed(), [{}])  # the top folder is the call without a name
        mount.M.refresh(["b/c", "", "a"])
        self.assertEqual(self.refreshed(), [{}, {"dir": "a", "dir2": "b/c"}])

    def test_only_a_running_builtin_mount(self):
        mount.M.state = "external"
        config.C.excluded_titles = ["m:beta (2021)"]
        self.s.rebuild()
        self.assertEqual(self.refreshed(), [])

class TestNamePattern(unittest.TestCase):
    """EXCLUDE_TITLE_REGEX on the name the source uses: left out, or kept as an edition of its own."""
    RX = r"\[(?:HDTS|HDCAM)\]|\(HD CAM\)"
    SET = ("mode", "excluded_titles", "included_titles", "included_categories", "enable_movies", "enable_series",
           "strm_enabled", "list_unknown_size", "add_tmdb_tag", "merge_versions", "name_strip_regex",
           "exclude_title_regex", "exclude_title_mark", "marked_categories", "plex_url", "plex_token", "plex_library_path")

    def setUp(self):
        self.saved = {k: getattr(config.C, k) for k in self.SET}
        self.addCleanup(lambda: [setattr(config.C, k, v) for k, v in self.saved.items()])
        self.conf(mode="all", excluded_titles=[], included_titles=[], included_categories={"movie": ["1"], "series": ["1"]},
                  enable_movies=True, enable_series=True, strm_enabled=False, list_unknown_size=False, add_tmdb_tag=True,
                  merge_versions=False, name_strip_regex="", exclude_title_regex="", exclude_title_mark=False, marked_categories={},
                  plex_url="http://p", plex_token="t", plex_library_path="/m")
        self.s = state.State()
        self.s.movies = [{"id": i, "name": n, "cat": "1", "ext": "mkv", "tmdb": t} for i, n, t in (
            ("1", "Alpha (2024) [HDTS]", "7"), ("2", "Alpha (2024)", "7"), ("3", "Beta (2024) (HD CAM)", ""), ("4", "Gamma (2024)", ""))]
        self.s.series = [{"id": "9", "name": "Show (2020) [HDTS]", "cat": "1"}]
        self.s.series_info = {"9": {"t": time.time(), "eps": [{"id": "90", "s": 1, "e": 1, "ext": "mkv"}]}}
        self.s.sizes = {"m1": 10, "m2": 20, "m3": 30, "m4": 40, "e90": 90}

    def conf(self, **kw):
        for k, v in kw.items():
            setattr(config.C, k, v)

    def tree(self, **kw):
        self.conf(**kw)
        self.s.plex_new.clear()
        self.s.rebuild()
        return {f["key"]: p for p, f in self.s.files.items()}

    def test_left_out_in_both_modes_the_normal_copy_stays(self):
        for mode in ("all", "selected"):
            self.assertEqual(set(self.tree(mode=mode, exclude_title_regex="")), {"m1", "m2", "m3", "m4", "e90"})
            self.assertEqual(set(self.tree(exclude_title_regex=self.RX)), {"m2", "m4"})
            self.assertEqual(self.s.name_rule(self.RX)["count"], 3)
        self.s.sizes.clear()
        self.s.rebuild()
        self.assertEqual({f["key"] for f in self.s.pending}, {"m2", "m4"})  # no lookups for the others
        self.s.series_info.clear()
        self.assertIsNone(self.s.next_series())
        self.assertEqual(set(self.tree(included_titles=["m:beta (2024) (hd cam)"])), {"m2", "m4"})  # stronger than a pick

    def test_copy_that_takes_over_the_plain_name(self):
        strip = r"\s*(?:\[HDTS\]|\(HD CAM\))"
        plain = self.tree(name_strip_regex=strip)["m1"]
        del self.s.sizes["m2"]
        self.assertEqual(self.tree(exclude_title_regex=self.RX)["m2"], plain)
        self.assertNotIn("m2", self.s.sizes)  # not the size of the cam copy
        self.assertEqual([f["key"] for f in self.s.pending], ["m2"])
        self.s.rebuild()
        self.assertNotIn("m2", self.s.sizes)

    def test_media_server_scans_what_was_taken_out(self):
        self.tree()
        self.tree(exclude_title_regex=self.RX)
        self.assertEqual(set(self.s.plex_new), {config.C.movies_dir, config.C.series_dir})  # their folders are gone
        self.tree()
        self.assertEqual(self.s.plex_new, {})  # once

    def test_marked_copies_are_editions(self):
        t = self.tree(exclude_title_regex=self.RX, exclude_title_mark=True, merge_versions=True)
        m, s = config.C.movies_dir, config.C.series_dir
        self.assertEqual(t["m1"], f"{m}/Alpha (2024) {{edition-HDTS}} {{tmdb-7}}/Alpha (2024) {{edition-HDTS}}.mkv")
        self.assertEqual(t["m2"], f"{m}/Alpha (2024) {{tmdb-7}}/Alpha (2024).mkv")
        self.assertEqual(t["m3"], f"{m}/Beta (2024) {{edition-HD CAM}}/Beta (2024) {{edition-HD CAM}}.mkv")
        self.assertEqual(t["e90"], f"{s}/Show (2020) {{edition-HDTS}}/Season 01/Show (2020) - s01e01.mkv")
        self.assertEqual(activity.Activity.title(t["m1"]), "Alpha (2024)")

    def test_marked_category(self):
        self.s.movies += [{"id": "5", "name": "Alpha (2024)", "cat": "6", "ext": "mkv", "tmdb": "7"},
                          {"id": "6", "name": "Delta (2024) [HDTS]", "cat": "6", "ext": "mkv", "tmdb": ""}]
        self.s.series[0]["cat"] = "6"  # the same id at the series is another category
        self.s.sizes.update(m5=50, m6=60)
        plain = self.tree()
        t = self.tree(marked_categories={"6": "CAM"}, merge_versions=True)
        m = config.C.movies_dir
        self.assertEqual(t["m5"], f"{m}/Alpha (2024) {{edition-CAM}} {{tmdb-7}}/Alpha (2024) {{edition-CAM}}.mkv")
        self.assertEqual((t["m2"], t["e90"]), (f"{m}/Alpha (2024) [HDTS] {{tmdb-7}}/Alpha (2024) [HDTS] - Version 2.mkv", plain["e90"]))
        self.assertIn("{edition-Kino 1}", self.tree(marked_categories={"6": "Kino {1}"})["m5"])
        self.assertIn(m, self.s.plex_new)  # the folder with the old name is gone
        t = self.tree(exclude_title_regex=self.RX, merge_versions=False)  # left out by name is stronger
        self.assertEqual(set(t), {"m2", "m4", "m5"})
        t = self.tree(exclude_title_mark=True)  # the name knows more than the category
        self.assertEqual(t["m6"], f"{m}/Delta (2024) {{edition-HDTS}}/Delta (2024) {{edition-HDTS}}.mkv")
        self.assertEqual(self.tree(exclude_title_regex="", marked_categories={}), plain)
        self.assertIn(m, self.s.plex_new)  # the edition's folder is gone

    def test_patterns_that_match_nothing_or_are_broken(self):
        self.assertEqual(len(self.tree(exclude_title_regex="x*")), 5)  # an empty match is none
        self.assertEqual(len(self.tree(exclude_title_regex="[")), 5)  # from the environment: ignored
        with self.assertRaises(config.Refused):
            api.check_regex("[")
        self.assertEqual(names.edition_tag("[" + "x" * 50 + "]"), " {edition-" + "x" * 32 + "}")

    def test_seerr_misses_a_title_only_there_as_cam(self):
        saved, state.S = state.S, self.s
        self.addCleanup(setattr, state, "S", saved)
        self.tree(exclude_title_regex=self.RX)
        by_tmdb, by_key = seerr.SEERR.catalog("movie")
        self.assertEqual([it["id"] for it in by_tmdb["7"]], ["2"])
        self.assertNotIn("m:beta (2024) (hd cam)", by_key)

    def test_excluded_title_stays_out_in_selected_mode(self):
        self.assertNotIn("m4", self.tree(mode="selected", excluded_titles=["m:gamma (2024)"]))


class TestSlotWait(unittest.TestCase):
    """A read waits for a busy connection instead of failing after a few seconds (a failed read
    made Plex's scanner skip the whole show), but stops waiting once the reader has gone."""

    def setUp(self):
        self.saved, state.S.slots = state.S.slots, state.Slots(1)
        self.assertTrue(state.S.slots.acquire_stream(0))  # the only connection is busy

    def tearDown(self):
        state.S.slots = self.saved

    def reader(self, gone):
        h = web.Handler.__new__(web.Handler)
        h.client_gone = lambda wait: gone
        return h

    def test_waits_for_a_free_connection(self):
        import threading
        threading.Timer(1.5, state.S.slots.release_stream).start()
        self.assertTrue(self.reader(False).wait_slot(5))

    def test_gives_up_when_the_reader_left(self):
        t = time.time()
        self.assertFalse(self.reader(True).wait_slot(30))
        self.assertLess(time.time() - t, 3)


class TestSeerr(unittest.TestCase):
    """What is requested in Seerr, and when."""
    NOW, DAY = 1_800_000_000, 86400  # 2027-01-15

    def setUp(self):
        self.S = state.S
        for obj, names_ in ((state.S, ("movies", "series", "series_info", "gone", "seerr", "hold", "sizes", "failures")),
                            (state.WL, ("items", "last", "failed")),
                            (config.C, ("seerr_cam", "seerr_cam_words", "exclude_title_mark", "marked_categories", "mode", "disabled_categories", "seerr_enabled", "seerr_url", "seerr_api_key", "seerr_days", "seerr_per_day", "seerr_retry_days",
                                        "seerr_dropped_all", "sonarr_url", "sonarr_api_key", "sonarr_auto", "sonarr_profile", "sonarr_folder", "included_titles",
                                        "collection_custom", "trakt_client_id", "trakt_list"))):
            for n in names_:
                self.addCleanup(setattr, obj, n, getattr(obj, n))
        self.S.movies = [{"id": "1", "name": "Here (2020)", "tmdb": "1", "cat": "1"}]
        self.S.series, self.S.series_info, self.S.gone, self.S.seerr, self.S.hold = [], {}, {}, {}, None
        state.WL.items, state.WL.last, state.WL.failed = {}, self.NOW, False
        config.C.seerr_days, config.C.seerr_per_day, config.C.seerr_dropped_all = 10, 5, False
        config.C.seerr_cam = config.C.exclude_title_mark = False
        config.C.marked_categories = {}
        self.addCleanup(setattr, self.S, "exclude_re", self.S.exclude_re)
        config.C.trakt_client_id = config.C.trakt_list = "x"
        config.C.seerr_enabled, config.C.seerr_url, config.C.seerr_api_key = True, "http://seerr", "k"
        self.posts, self.deleted, self.pages, self.answer = [], [], {}, (201, {})
        self.X = seerr.Seerr()
        self.X.call = self.call

    def call(self, method, path, body=None):
        if method == "DELETE":
            self.deleted.append(int(path.split("/")[-1]))
            return 204, {}
        if method == "POST":
            self.posts.append(body)
            return self.answer[0], {"id": 100 + len(self.posts), **self.answer[1]}
        return (200, {}) if path == "/auth/me" else (200, self.pages[path]) if path in self.pages else (404, {})

    def tick(self, days, **kw):
        self.X.tick(self.NOW + days * self.DAY, **kw)

    def show(self, *seasons, **more):
        return dict({"seasons": [{"seasonNumber": n, "episodeCount": c, "airDate": d} for n, c, d in seasons]}, **more)

    def test_movies_only_there_as_cam(self):
        """Requested once they are out for home viewing, not with a normal copy or outside the rules."""
        self.S.exclude_re = re.compile(r"\[HDTS\]", re.I)
        config.C.mode, config.C.disabled_categories = "all", {"movie": ["9"], "series": []}
        self.S.movies = [{"id": str(i), "name": n, "tmdb": t, "cat": c} for i, (n, t, c) in enumerate((
            ("Only Cam (2026) [HDTS]", "2", "1"), ("Both (2026) [HDTS]", "3", "1"), ("Both (2026)", "3", "9"),
            ("Twin (2026) [HDTS]", "4", "1"), ("Twin (2026)", "", "1"), ("Off (2026) [HDTS]", "5", "9"),
            ("No Id (2026) [HDTS]", "", "1"), ("Cinema (2026) [HDTS]", "6", "1"), ("Old (1990) [HDTS]", "7", "1")))]
        rel = lambda typ, date: {"releases": {"results": [{"release_dates": [{"type": typ, "release_date": date}]}]}}
        self.pages["/movie/2"] = {"releaseDate": "2026-11-01", **rel(4, "2026-12-20T00:00:00.000Z")}
        self.pages["/movie/6"] = {"releaseDate": "2026-12-01", **rel(3, "2026-12-01T00:00:00.000Z")}
        self.pages["/movie/7"] = {"releaseDate": "1990-01-01"}
        self.tick(0)
        self.tick(10)
        self.assertEqual((self.posts, self.S.seerr), ([], {}))  # off by default
        for mark in (False, True):
            config.C.seerr_cam, config.C.exclude_title_mark = True, mark
            self.S.seerr = {}
            self.posts.clear()
            self.tick(0)
            self.assertEqual(set(self.S.seerr), {"movie:2", "movie:6", "movie:7", "movie:no id (2026)"})
            self.tick(9)
            self.assertEqual(self.posts, [])
            self.tick(10)
            self.assertEqual(sorted(p["mediaId"] for p in self.posts), [2, 7])
        self.assertEqual(self.S.seerr["movie:6"]["note"], "only in cinemas so far")
        self.assertEqual(self.S.seerr["movie:2"]["title"], "Only Cam")
        self.S.movies.append({"id": "20", "name": "Cinema (2026)", "tmdb": "6", "cat": "1"})
        self.tick(11)
        self.assertNotIn("movie:6", self.S.seerr)  # a normal copy arrived
        self.S.movies = [{"id": "30", "name": "By Category (2026)", "tmdb": "8", "cat": "3"}]
        self.S.exclude_re, config.C.marked_categories = None, {"3": "CAM"}
        self.pages["/movie/8"] = {"releaseDate": "2026-12-01", **rel(3, "2026-12-01T00:00:00.000Z")}
        self.tick(12)
        self.assertEqual(self.S.seerr["movie:8"]["title"], "By Category")

    def test_only_a_mark_for_cam_counts(self):
        config.C.mode, config.C.disabled_categories, config.C.seerr_cam = "all", {"movie": [], "series": []}, True
        self.S.movies = [{"id": "1", "name": "Both (2020)", "tmdb": "31", "cat": "3"}, {"id": "2", "name": "Both (2020)", "tmdb": "31", "cat": "4"},
                         {"id": "3", "name": "Sharp (2020)", "tmdb": "32", "cat": "4"}]
        config.C.marked_categories = {"3": "CAM", "4": "UltraHD"}
        self.tick(0)
        self.assertEqual(self.S.seerr, {})  # the UltraHD copy is a normal one
        self.addCleanup(setattr, self.S, "exclude_re", self.S.exclude_re)
        self.S.exclude_re = re.compile(r"\[(?:3D|CAM)\]", re.I)  # a pattern can hold more than cams
        for name, cam in (("Film [3D]", False), ("Film [CAM]", True), ("Film [3D] [CAM]", True), ("Film", False)):
            self.assertEqual(self.S.is_cam({"name": name, "cat": "4"}), cam, name)
        for word, cam in (("cam", 1), ("HD-CAM", 1), ("HDTS", 1), ("Cam Rip", 1), ("Telesync", 1), ("Kino CAM", 1),
                          ("UltraHD", 0), ("4K", 0), ("Camera", 0), ("DTS", 0), ("Shorts", 0), ("DTS-HD", 0)):
            self.assertEqual(bool(names.cam_words(config.CAM_WORDS).search(word)), bool(cam), word)
        config.C.marked_categories = {"3": "Augenkrebs"}
        self.S._prepare_selection()
        self.assertFalse(self.S.is_cam({"name": "Film", "cat": "3"}))
        config.C.seerr_cam_words = "CAM, augenkrebs"  # a mark of your own
        self.assertTrue(self.S.is_cam({"name": "Film", "cat": "3"}))

    def test_cam_movies_without_a_tmdb_id(self):
        """Found by title and year in Seerr, in the source's language too, and never a similar one."""
        config.C.mode, config.C.disabled_categories = "all", {"movie": [], "series": []}
        config.C.seerr_cam, config.C.marked_categories = True, {"3": "CAM"}
        self.S.movies = [{"id": str(i), "name": n, "tmdb": t, "cat": c} for i, (n, t, c) in enumerate((
            ("Runner: Eins (2026)", None, "3"), ("Wie verhext (2026)", "", "3"), ("Similar (2026)", "", "3"), ("Twice (2026)", "0", "3"),
            ("No Year", "", "3"), ("Anders (2026)", "", "3"), ("Other Name (2026)", "15", "1"), ("Cinema (2026)", "", "3")))]
        hit = lambda i, title, year=2026, orig="", typ="movie": {"id": i, "mediaType": typ, "title": title, "originalTitle": orig, "releaseDate": f"{year}-02-01"}
        search = {"Runner%20Eins": [hit(10, "Runner Eins", 2025), hit(11, "Runner - eins"), hit(9, "Runner Eins", typ="tv")],
                  "Wie%20verhext": [hit(12, "Bewitched")], "Similar": [hit(13, "Similar Things")], "Twice": [hit(14, "Twice"), hit(16, "Twice")],
                  "Anders": [hit(15, "Anders")], "Cinema": [hit(17, "x", orig="Cinema")]}
        for q, r in search.items():
            for lang in ("", *(f"&language={x}" for x in ("en", "de", "fr", "es", "it"))):
                self.pages[f"/search?query={q}&page=1{lang}"] = {"results": r}
        self.pages["/search?query=Wie%20verhext&page=1&language=de"] = {"results": [hit(12, "Wie verhext")]}
        for i in (11, 12, 13, 14, 15, 16):
            self.pages[f"/movie/{i}"] = {"releaseDate": "2026-02-01"}
        self.pages["/movie/17"] = {"releaseDate": "2026-12-30"}
        self.tick(0)
        self.assertEqual((len(self.S.seerr), self.posts), (6, []))
        self.tick(10)
        self.assertEqual(sorted(p["mediaId"] for p in self.posts), [11, 12])
        st = {e["title"]: (e["state"], e.get("note")) for e in self.S.seerr.values()}
        self.assertEqual((st["Similar"], st["Twice"]), ((("failed", "not found in Seerr"),) * 2))
        self.assertEqual(st["Cinema"][0], "unreleased")
        self.assertEqual(self.X.info()["requested"], 2)
        self.pages["/movie/11"]["mediaInfo"] = self.pages["/movie/12"]["mediaInfo"] = {"status": 3, "requests": [{"status": 2}]}
        self.tick(12, again=True)
        self.assertEqual(len(self.posts), 2)  # the id is remembered, nothing twice
        self.assertNotIn("movie:anders (2026)", self.S.seerr)  # the source has it under another title
        self.assertEqual(self.S.seerr["movie:runner eins (2026)"]["tmdb"], "11")

    def test_cam_copy_seerr_sees_in_plex(self):
        """Seerr calls a movie available once Plex has the cam copy: only that one, and it is requested."""
        for n in ("plex_url", "plex_token", "plex_library_path"):
            self.addCleanup(setattr, config.C, n, getattr(config.C, n))
        self.addCleanup(setattr, self.S, "files", self.S.files)
        self.addCleanup(setattr, seerr.mediaserver, "plex_json", seerr.mediaserver.plex_json)
        config.C.plex_url, config.C.plex_token, config.C.plex_library_path = "http://p", "t", "/m"
        config.C.mode, config.C.disabled_categories = "all", {"movie": [], "series": []}
        config.C.seerr_cam, config.C.marked_categories = True, {"3": "CAM"}
        self.S.movies = [{"id": str(i), "name": f"Movie {i} (2020)", "tmdb": str(i), "cat": "3"} for i in range(20, 27)]
        normal = {"id": "9", "name": "Movie 23 (2020)", "cat": "1"}
        self.S.files = {f"Movies/{m['id']}.mkv": {"key": f"m{m['id']}", "item": m} for m in (*self.S.movies, normal)}
        own = {20: ["/m/Movies/20.mkv"], 21: ["/m/Movies/21.mkv", "/own/21.mkv"], 22: ["/m/Movies/22.mkv", "/m/Movies/old name.mkv"],
               23: ["/m/Movies/23.mkv", "/m/Movies/9.mkv"], 24: ["/m/Movies/old name.mkv"], 25: ["/mnt/Movies/25.mkv"]}

        def plex(method, path, **params):
            i = int(params["guid"][8:] if "guid" in params else path.split("/")[-1])
            if i not in own:
                raise OSError("404")
            items = [{"guid": f"plex://m{i}", "Media": [{"Part": [{"file": f}]}]} for f in own[i]]
            return {"Metadata": items if "guid" in params else items[:1]}
        seerr.mediaserver.plex_json = plex
        for i in range(20, 27):
            self.pages[f"/movie/{i}"] = {"releaseDate": "2020-01-01", "mediaInfo": {"id": 500 + i, "status": 5, "ratingKey": str(i), "requests": []}}
        calls = []
        self.X.call = lambda m, p, b=None: (200, {}) if p.startswith("/media/") and not calls.append(p) else self.call(m, p, b)
        self.tick(0)
        self.tick(10)
        self.assertEqual((calls, [p["mediaId"] for p in self.posts]), (["/media/520/unknown", "/media/522/unknown"], [20, 22]))
        self.assertEqual(self.S.seerr["movie:21"]["state"], "known")
        self.tick(11)  # Seerr has looked at Plex again: still only the cam copy
        self.assertEqual(self.S.seerr["movie:20"]["state"], "requested")
        own[20].append("/own/20.mkv")
        self.tick(12)
        self.assertEqual((self.S.seerr["movie:20"]["state"], self.S.seerr["movie:22"]["state"], len(self.posts)), ("done", "requested", 2))

    def test_watchlist_movie_after_the_wait_and_only_once(self):
        state.WL.items = {("movie", "1"): ("Here", 2020), ("movie", "2"): ("Old", 1964)}
        self.pages["/movie/2"] = {"releaseDate": "1964-12-25"}  # before 1970
        self.tick(0)
        self.tick(9)
        self.assertEqual(self.posts, [])
        self.tick(10)
        self.pages["/movie/2"]["mediaInfo"] = {"status": 3, "requests": [{"status": 2}]}
        self.tick(12, again=True)
        self.assertEqual(self.posts, [{"mediaType": "movie", "mediaId": 2}])
        self.assertEqual(list(self.S.seerr), ["movie:2"])
        self.assertEqual(self.X.info()["requested"], 1)
        state.WL.items = {}  # off the list: forgotten
        self.tick(13)
        self.assertEqual(self.S.seerr, {})

    def test_unreleased_known_and_refused(self):
        state.WL.items = {("movie", t): (t, 2027) for t in "2345"}
        self.pages = {"/movie/2": {"releaseDate": "2027-02-01"}, "/movie/3": {"releaseDate": "2020-01-01",
                      "mediaInfo": {"status": 5}}, "/movie/4": {"releaseDate": ""}}
        self.tick(0)
        self.tick(11)
        self.assertEqual({k[-1]: e["state"] for k, e in self.S.seerr.items()},
                         {"2": "unreleased", "3": "known", "4": "unreleased", "5": "failed"})
        self.assertEqual(self.posts, [])
        self.answer = (403, {"message": "Movie Quota exceeded."})
        self.tick(28)  # 2027-02-12
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.S.seerr["movie:2"]["note"], "Movie Quota exceeded.")
        self.tick(28.5)
        self.assertEqual(len(self.posts), 1)  # not again on the same day
        self.answer = (201, {})
        self.tick(29)
        self.assertEqual(self.S.seerr["movie:2"]["state"], "requested")
        self.assertNotIn("note", self.S.seerr["movie:2"])

    def test_searched_again_when_nothing_was_found(self):
        state.WL.items = {("movie", "2"): ("Old", 1964), ("series", "9"): ("Show", 2018)}
        config.C.seerr_days = 0
        self.pages = {"/movie/2": {"releaseDate": "1964-12-25"}, "/tv/9": self.show((1, 8, "2018-01-01"), (2, 8, "2020-01-01"))}
        self.tick(0)
        self.assertEqual(len(self.posts), 2)
        own = {k: e["reqs"][0][0] for k, e in self.S.seerr.items()}

        def pages(movie, show, **more):
            self.pages["/movie/2"]["mediaInfo"] = {"status": 3, "requests": [{"id": 1, "status": 2}, {"id": movie, "status": 2}], **more}
            self.pages["/tv/9"]["mediaInfo"] = {"status": 4, "requests": [{"id": show, "status": 2}], "seasons": [{"seasonNumber": 1, "status": 4}]}
        pages(own["movie:2"], own["series:9"])
        self.tick(6)
        self.assertEqual(self.deleted, [])
        pages(own["movie:2"], own["series:9"], downloadStatus=[{}])
        self.tick(7)
        self.assertEqual(self.deleted, [])  # downloading, and of the show something is there
        pages(own["movie:2"], own["series:9"])
        self.tick(8)
        self.assertEqual((self.deleted, self.posts[2:]), ([own["movie:2"]], [{"mediaType": "movie", "mediaId": 2}]))  # not request 1
        pages(103, own["series:9"])
        self.pages["/tv/9"]["mediaInfo"]["seasons"] = []
        self.answer = (403, {"message": "Quota"})
        self.tick(14)  # the movie isn't due yet, the show can't be requested again now
        self.assertEqual((self.deleted[1:], self.S.seerr["series:9"]["state"]), ([own["series:9"]], "failed"))
        self.pages["/tv/9"].pop("mediaInfo")
        self.answer = (201, {})
        self.tick(14.9)
        self.tick(15.1)
        self.assertEqual((self.S.seerr["series:9"]["state"], self.posts[-1]["seasons"]), ("requested", [1, 2]))
        config.C.seerr_retry_days, n = 0, len(self.deleted)
        self.tick(40)
        self.assertEqual(len(self.deleted), n)

    def test_daily_limit(self):
        config.C.seerr_per_day = 2
        state.WL.items = {("movie", str(t)): (str(t), 2000) for t in range(2, 7)}
        self.pages = {f"/movie/{t}": {"releaseDate": "2000-01-01"} for t in range(2, 7)}
        self.tick(0)
        for day, n in ((10, 2), (10.5, 2), (11.1, 4), (12.2, 5)):
            self.tick(day)
            self.assertEqual(len(self.posts), n)

    def test_request_deleted_in_seerr_or_taken_off_the_list(self):
        state.WL.items = {("movie", t): (t, 2000) for t in "2345"}
        page = {"releaseDate": "2000-01-01"}
        self.pages = {f"/movie/{t}": page for t in "2345"}
        config.C.seerr_days = 0
        self.X.tick(self.NOW)
        self.assertEqual(self.X.info()["requested"], 4)
        self.pages = {"/movie/2": dict(page, mediaInfo={"status": 3, "requests": [{"status": 2}]}),  # still open
                      "/movie/3": dict(page, mediaInfo={"status": 1, "requests": []}),  # deleted there
                      "/movie/4": dict(page, mediaInfo={"status": 5, "requests": [{"status": 5}]})}  # downloaded; 5: no answer
        self.tick(1)
        self.tick(2, again=True)
        self.assertEqual([r["id"] for r in self.X.info()["items"]], ["movie:2", "movie:5"])
        self.X.remove("movie:5")
        self.tick(3, again=True)
        self.assertEqual((len(self.posts), self.X.info()["total"], self.X.info()["ignored"]), (4, 1, 2))
        self.assertEqual(sorted(r["id"] for r in self.X.info(removed=9)["removed"]), ["movie:3", "movie:5"])
        self.pages["/movie/3"] = page
        self.X.restore("movie:3")
        self.assertEqual([r["id"] for r in self.X.info(removed=9)["removed"]], ["movie:5"])
        self.tick(4)
        self.assertEqual([p["mediaId"] for p in self.posts[4:]], [3])
        state.WL.items = {}
        self.tick(5)
        self.assertEqual(self.S.seerr, {})

    # ----- episodes, with a fake Sonarr -----
    def sonarr(self, existing=True, auto=True):
        """A show of which the source has s01e01 (fine), e02 (unreachable), e04 (fine) and not e03."""
        config.C.sonarr_url, config.C.sonarr_api_key, config.C.sonarr_auto = "http://sonarr", "k", auto
        config.C.seerr_enabled = False
        state.WL.items, state.WL.tmdb = {("series", "9"): ("Show", 2018)}, {"movie": set(), "series": {"9"}}
        self.addCleanup(setattr, state.WL, "tmdb", {"movie": set(), "series": set()})
        self.S.series = [{"id": "7", "name": "Show (2018)", "tmdb": "9", "cat": "1", "mod": "1"}]
        self.S.series_info = {"7": {"t": self.NOW, "eps": [{"id": str(n), "s": 1, "e": n} for n in (1, 2, 4)]}}
        self.S.sizes, self.S.failures = {"e1": 1, "e4": 1}, {"e2": [self.NOW, 5]}
        self.eps = [{"id": 100 + n, "seriesId": 5, "seasonNumber": 1, "episodeNumber": n, "airDateUtc": "2018-01-01T00:00:00Z", "hasFile": False,
                     "monitored": False} for n in range(1, 6)]
        show = {"title": "Show", "year": 2018, "tvdbId": 1, "tmdbId": 9, "seasons": [{"seasonNumber": 1, "monitored": True}]}
        self.there, self.found = [{**show, "id": 5}] if existing else [], {"tmdb:9": [show]}
        self.calls, self.terms, self.grabs, self.on = [], [], [], True
        self.X.sonarr.call = self.sonarr_call

    def sonarr_call(self, method, path, body=None):
        if method != "GET":
            self.calls.append((method, path, body))
            for x in self.eps if path == "/episode/monitor" else []:
                x["monitored"] = x["monitored"] or x["id"] in body["episodeIds"]
            return (201, {"id": 5}) if path == "/series" else (202 if path == "/episode/monitor" else 201, {"id": 8, "queued": "2027-01-01T00:00:00Z"})
        if path.startswith("/command/"):
            return 200, {"status": "completed"}
        if path.startswith(("/queue", "/history")):
            return 200, [] if path[1] == "q" else {"records": self.grabs}
        if path.startswith("/series/lookup"):
            self.terms.append(urllib.parse.unquote(path.split("term=")[1]))
            return 200, self.found.get(self.terms[-1], [])
        if path.startswith("/episode/"):
            x = [x for x in self.eps if x["id"] == int(path[9:])]
            return (200, x[0]) if x else (404, {})
        return 200, {"/system/status": {"appName": "Sonarr"}, "/qualityprofile": [{"id": 1, "name": "Any"}, {"id": 4, "name": "HD"}],
                     "/rootfolder": [{"path": "/tv"}], "/series": self.there, "/series/5": {"id": 5, "title": "Show", "monitored": self.on},
                     "/episode?seriesId=5": self.eps}[path]

    def etick(self, days, **kw):
        self.X.tick_episodes(self.NOW + days * self.DAY, **kw)

    def test_episodes_after_the_wait(self):
        self.sonarr()
        self.etick(0)
        self.etick(9)
        self.assertEqual(self.calls, [])
        self.assertEqual([r["what"] for r in self.X.info()["items"]], ["Season 1, episode 2", "Season 1, episode 3"])
        self.etick(10)
        self.assertEqual(self.calls, [("PUT", "/episode/monitor", {"episodeIds": [102, 103], "monitored": True}),
                                      ("POST", "/command", {"name": "EpisodeSearch", "episodeIds": [102, 103]})])
        for x in self.eps:
            x["monitored"] = True
        self.eps[1]["hasFile"] = True  # downloaded
        self.eps[2]["monitored"] = False  # not wanted any more
        self.etick(11, again=True)
        self.assertEqual((self.X.info()["total"], len(self.calls)), (0, 2))
        self.assertEqual(sorted(e["state"] for e in self.S.seerr.values()), ["done", "ignored"])
        self.S.sizes["e2"] = 1  # the source delivers it again
        self.etick(12)
        self.assertEqual(list(self.S.seerr), ["ep:s:show (2018):1:3"])

    def test_episodes_share_the_daily_limit(self):
        self.sonarr()
        config.C.seerr_per_day = 1
        self.etick(0)
        self.etick(10)
        self.assertEqual(self.X.info()["requested"], 1)
        for x in self.eps:
            x["monitored"] = True
        self.etick(11.1)
        self.assertEqual(self.X.info()["requested"], 2)

    def test_episode_button(self):
        self.sonarr(existing=False, auto=False)
        config.C.sonarr_profile = "4"
        self.etick(0)
        self.assertEqual(self.S.seerr, {})  # nothing by itself
        r = self.X.request_episode("s:show (2018)", 1, 3)
        self.assertEqual(r["state"], "requested")
        add = self.calls[0][2]  # a new show: nothing of it is monitored or searched but the episode
        self.assertEqual((add["qualityProfileId"], add["rootFolderPath"], add["seasons"][0]["monitored"],
                          add["addOptions"]["monitor"]), (4, "/tv", False, "skip"))
        self.assertEqual(self.X.left(time.time()), 5)  # outside the daily limit
        self.assertEqual(self.calls[-1][2]["episodeIds"], [103])
        self.eps = self.eps[:3]  # Sonarr has fewer episodes than the source: numbered differently
        self.assertIn("numbered", self.X.request_episode("s:show (2018)", 1, 2)["note"])
        self.assertEqual(list(self.S.seerr), ["ep:s:show (2018):1:3"])

    def test_episode_button_shows_what_the_search_found(self):
        self.sonarr(auto=False)
        for x in self.eps:
            x["monitored"] = True
        press = lambda: self.X.request_episode("s:show (2018)", 1, 2)
        self.assertEqual(press()["note"], "no release found")
        self.grabs = [{"eventType": "grabbed", "date": "2026-12-31T23:59:59Z"}]  # by an older search
        self.assertEqual(press()["note"], "no release found")
        self.grabs[0]["date"] = "2027-01-01T00:00:03Z"
        self.assertEqual(press()["note"], "sent to the download client")
        self.assertEqual(len(self.calls), 6)  # every press searches

    def test_episode_button_when_sonarr_has_a_file(self):
        self.sonarr(auto=False)
        self.eps[1].update(hasFile=True, episodeFileId=3, episodeFile={"path": "/tv/Show/2.mkv"}, monitored=True)
        press = lambda: self.X.request_episode("s:show (2018)", 1, 2)
        r = press()
        self.assertEqual((r["state"], r["note"], self.calls), ("done", "/tv/Show/2.mkv", []))
        r = press()  # again: search anyway
        self.assertEqual((r["state"], r["note"], len(self.calls)), ("done", "nothing better found", 2))
        self.grabs = [{"eventType": "grabbed", "date": "2027-01-01T00:00:03Z"}]
        self.assertEqual(press()["state"], "requested")
        self.eps[1]["episodeFileId"] = 4  # the new file is there
        self.X.tick_episodes()
        self.assertEqual(self.S.seerr["ep:s:show (2018):1:2"]["state"], "done")

    def test_show_is_monitored_for_the_episode(self):
        self.sonarr(auto=False)
        self.on = False
        press = lambda n: self.X.request_episode("s:show (2018)", 1, n)
        self.assertEqual(press(2)["note"], "no release found")
        self.assertEqual(self.calls[0], ("PUT", "/series/5", {"id": 5, "title": "Show", "monitored": True, "monitorNewItems": "none"}))
        press(3)  # e02 is monitored now, but by us
        self.assertEqual(len([c for c in self.calls if c[1] == "/series/5"]), 2)
        self.eps[4]["monitored"] = True  # Sonarr would fetch this one as well: hands off
        self.assertIn("isn't monitored", press(3)["note"])
        self.assertEqual(len([c for c in self.calls if c[1] == "/series/5"]), 2)

    def test_episode_nothing_was_found_for_is_searched_again(self):
        self.sonarr(auto=False)
        self.X.request_episode("s:show (2018)", 1, 2)
        n, now = len(self.calls), time.time()
        for days, searches in ((6, 0), (8, 1), (9, 1), (16, 2)):
            self.X.tick_episodes(now + days * self.DAY)
            self.assertEqual(len(self.calls) - n, searches)
        config.C.seerr_retry_days = 0  # never
        self.X.tick_episodes(now + 28 * self.DAY)
        self.assertEqual(len(self.calls) - n, 2)
        config.C.seerr_retry_days = 7
        self.grabs = [{"eventType": "grabbed", "date": "2027-01-01T00:00:03Z"}]
        self.X.tick_episodes(now + 30 * self.DAY)
        self.assertEqual(len(self.calls) - n, 2)
        self.assertEqual(self.X.info()["items"][0]["note"], "sent to the download client")

    def test_show_is_found_in_sonarr(self):
        self.sonarr(existing=False, auto=False)
        show, press = self.found["tmdb:9"][0], lambda: self.X.request_episode("s:show (2018)", 1, 3)
        self.found = {"Show": [{**show, "tmdbId": 0, "title": "Other", "alternateTitles": [{"title": "Shów!"}], "year": 2019},
                               {**show, "tmdbId": 0, "title": "Show", "year": 1990}]}
        self.assertEqual((press()["state"], self.terms), ("requested", ["tmdb:9", "Show"]))
        self.assertEqual(self.calls[0][2]["title"], "Other")
        self.found = {}
        self.assertEqual(press()["note"], "Sonarr doesn't find Show (2018)")
        config.C.seerr_enabled, self.S.series[0]["tmdb"], self.terms = True, "", []
        self.pages = {"/search?query=Show": {"results": [{"mediaType": "tv", "id": 9, "name": "Show", "firstAirDate": "2018-02-01"}]},
                      "/tv/9": {"externalIds": {"tvdbId": 77}}}
        self.found = {"tvdb:77": [{**show, "tvdbId": 77, "title": "Something else"}]}
        self.assertEqual((press()["state"], self.terms), ("requested", ["tvdb:77"]))

    def test_new_episode_of_a_running_season(self):
        self.sonarr()
        config.C.seerr_enabled = True
        self.S.series_info["7"]["eps"] = [{"id": "1", "s": 1, "e": 1}]
        self.pages = {"/tv/9": self.show((1, 5, "2027-01-01")), "/tv/9/season/1": {"episodes": [
            {"episodeNumber": n, "airDate": d} for n, d in ((1, "2027-01-01"), (2, "2027-01-04"), (3, "2027-01-12"))]}}
        self.tick(0)
        self.etick(0)
        self.assertEqual([c[2]["episodeIds"] for c in self.calls], [[102], [102]])

    def test_long_list_comes_in_parts(self):
        state.WL.items = {("movie", str(t)): (str(t), 2000) for t in range(2, 700)}
        self.tick(0)
        self.assertEqual([(i["total"], len(i["items"])) for i in (self.X.info(), self.X.info(60), self.X.info(9999))],
                         [(698, 10), (698, 60), (698, 698)])

    def test_requested_season_leaves_the_list_when_it_is_there(self):
        state.WL.items = {("series", "9"): ("Show", 2018)}
        self.S.series = [{"id": "7", "name": "Show (2018)", "tmdb": "9", "cat": "1", "mod": "1"}]
        self.S.series_info = {"7": {"t": self.NOW, "eps": [{"id": "1", "s": 1, "e": 1}]}}
        self.pages["/tv/9"] = self.show((1, 8, "2018-01-01"), (2, 8, "2020-01-01"))
        self.tick(0)
        self.pages["/tv/9"]["mediaInfo"] = {"status": 4, "requests": [{"status": 2}]}
        self.tick(1.1)
        self.assertEqual([r["what"] for r in self.X.info()["items"]], ["Season 2"])
        self.S.series_info["7"]["eps"].append({"id": "2", "s": 2, "e": 1})
        self.tick(2.2)
        self.assertEqual((self.X.info()["items"], len(self.posts)), ([], 1))

    def test_no_wait(self):
        self.assertEqual(config.C.apply({"seerr_days": 0}), {"seerr_days"})
        state.WL.items = {("movie", "2"): ("Old", 2000), ("movie", "3"): ("Soon", 2027)}
        self.pages = {"/movie/2": {"releaseDate": "2000-01-01"}, "/movie/3": {"releaseDate": "2027-02-01"}}
        self.tick(0)
        self.assertEqual([p["mediaId"] for p in self.posts], [2])

    def test_unread_watchlist_keeps_the_wait(self):
        state.WL.items = {("movie", "2"): ("Old", 2000)}
        self.tick(0)
        state.WL.items, state.WL.failed = {}, True
        self.tick(5)
        self.assertEqual(self.S.seerr["movie:2"]["since"], self.NOW)

    def test_new_season_of_a_show_the_source_has(self):
        state.WL.items = {("series", "9"): ("Show", 2018)}
        self.S.series = [{"id": "7", "name": "Show (2018)", "tmdb": "9", "cat": "1", "mod": "1"}]
        eps = [{"id": str(i), "s": 2, "e": i} for i in range(1, 9)]
        self.pages["/tv/9"] = self.show((0, 3, "2018-01-01"), (1, 8, "2018-01-01"), (2, 8, "2020-01-01"),
                                        (3, 8, "2027-01-10"), (4, 0, None))
        self.tick(4)  # episodes not loaded yet
        self.S.series_info = {"7": {"t": self.NOW, "eps": eps}}
        self.tick(4)
        self.assertEqual(self.posts, [])
        self.tick(6)  # season 3 is out for ten days; season 1 was never there and stays that way
        self.assertEqual(self.posts, [{"mediaType": "tv", "mediaId": 9, "seasons": [3]}])
        self.tick(8)
        self.assertEqual(len(self.posts), 1)

    def test_no_request_when_the_source_numbers_a_show_differently(self):
        state.WL.items = {("series", "9"): ("Anime", 2018)}
        self.S.series = [{"id": "7", "name": "Anime", "tmdb": "9", "cat": "1", "mod": "1"}]
        self.S.series_info = {"7": {"t": self.NOW, "eps": [{"id": str(i), "s": 1, "e": i} for i in range(1, 25)]}}
        self.pages["/tv/9"] = self.show((1, 12, "2018-01-01"), (2, 12, "2019-01-01"))
        self.tick(0)
        self.assertEqual(self.posts, [])

    def test_whole_show_without_seasons_seerr_has(self):
        state.WL.items = {("series", "9"): ("Show", 2018)}
        self.pages["/tv/9"] = self.show((1, 8, "2018-01-01"), (2, 8, "2020-01-01"), (3, 8, "2027-01-24"),
                                        mediaInfo={"status": 4, "seasons": [{"seasonNumber": 1, "status": 5}]})
        self.tick(0)
        self.tick(10)
        self.assertEqual(self.posts[0]["seasons"], [2])

    def test_dropped_titles(self):
        config.C.included_titles = ["m:picked (2001)"]
        old = [{"id": "2", "name": "Picked (2001)", "tmdb": 2, "cat": "1"}, {"id": "3", "name": "Other (2002)", "tmdb": 3, "cat": "1"},
               {"id": "4", "name": "No id (2003)", "cat": "1"}]
        show = {"id": "7", "name": "Show (2018)", "tmdb": "9", "cat": "1"}
        self.S.series_info = {"7": {"t": 1, "eps": [{"id": "1", "s": 2, "e": 1}]}}
        catalog.note_gone("movie", old, self.S.movies)
        catalog.note_gone("series", [show], [])
        for g in self.S.gone.values():
            g["at"] = self.NOW
        self.pages = {"/movie/2": {"releaseDate": "2001-01-01"}, "/movie/3": {"releaseDate": "2002-01-01"},
                      "/tv/9": self.show((1, 8, "2018-01-01"), (2, 8, "2020-01-01"))}
        self.tick(1)
        self.assertEqual(list(self.S.seerr), ["movie:2"])
        config.C.seerr_dropped_all = True
        self.tick(2)
        self.S.gone = {}  # forgotten there after a week
        self.tick(10)
        self.assertEqual(sorted(p["mediaId"] for p in self.posts), [2, 3, 9])
        self.assertEqual(next(p for p in self.posts if p["mediaId"] == 9)["seasons"], [2])  # only what was lost
        self.S.movies = self.S.movies + [dict(old[0], name="Picked again")]  # back under another name
        self.tick(11)
        self.assertNotIn("movie:2", self.S.seerr)

    def test_held_back_catalog_changes_nothing(self):
        state.WL.items, self.S.hold = {("movie", "2"): ("Old", 2000)}, {"lost": {}}
        self.tick(0)
        self.assertEqual(self.S.seerr, {})


if __name__ == "__main__":
    unittest.main()


class TestPlaybackOrAnalysis(unittest.TestCase):
    """A long read is playback only when the media server plays the file, or, with none to
    ask, when the file is read for minutes."""

    def setUp(self):
        self.act = activity.Activity()
        self.saw = []
        self.orig = warmup.WARM.saw_play
        warmup.WARM.saw_play = self.saw.append
        self.addCleanup(setattr, warmup.WARM, "saw_play", self.orig)

    def read(self, seconds, played, n=32 * 1024 * 1024):
        self.act.played = lambda path: played
        aid = self.act.start("play", {"path": "Show/Season 01/Show - s01e01.mkv"})
        self.act.now[aid]["start"] -= seconds
        self.act.update(aid, add=n)
        self.act.end(aid)
        time.sleep(0.05)
        return self.act.recent[0]["kind"]

    def test_short_read_is_a_scan(self):
        self.assertEqual(self.read(5, True, n=4 * 1024 * 1024), "scan")

    def test_media_server_decides(self):
        self.assertEqual(self.read(20, False), "analysis")
        self.assertEqual(self.saw, [])
        self.act.recent.clear()
        self.assertEqual(self.read(20, True), "play")
        self.assertEqual(len(self.saw), 1)

    def test_short_read_within_a_playback_stays_playback(self):
        self.assertEqual(self.read(20, True), "play")
        self.assertEqual(self.read(2, True, n=4 * 1024 * 1024), "play")  # a seek, the stop or the last part
        aid = self.act.start("play", {"path": "Show/Season 01/Show - s01e01.mkv"})
        self.act.update(aid, kind="scan", cached=True, add=1024 * 1024)  # its end, from the header cache
        self.act.end(aid)
        self.assertEqual(self.act.recent[0]["kind"], "play")
        self.assertEqual(len(self.act.recent), 1)  # one line for the playback
        self.assertEqual(self.act.plays["Show/Season 01/Show - s01e01.mkv"]["bytes"], 37 * 1024 * 1024)
        self.act.plays.clear()
        self.assertEqual(self.read(2, True, n=4 * 1024 * 1024), "scan")  # nothing plays it: a scanner

    def test_without_media_server_minutes_of_reading(self):
        self.assertEqual(self.read(40, None), "analysis")
        self.act.recent.clear()
        self.act.runs.clear()
        self.assertEqual(self.read(400, None), "play")


class TestMediaStem(unittest.TestCase):
    """What a media server says it plays matches the file Mountarr serves, also through .strm files."""

    def test_same_file(self):
        mine = hcache.media_stem("Movies/A Film (2020) {tmdb-1}/A Film (2020) {tmdb-1}.mkv")
        for theirs in ("/x/Movies/A Film (2020) {tmdb-1}/A Film (2020) {tmdb-1}.mkv",
                       "/strm/Movies/A Film (2020) {tmdb-1}/A Film (2020) {tmdb-1}.strm",
                       "http://10.0.0.2:8899/tok/Movies/A%20Film%20(2020)%20%7Btmdb-1%7D/A%20Film%20(2020)%20%7Btmdb-1%7D.mkv?x=1",
                       "D:\\Media\\A Film (2020) {tmdb-1}\\A Film (2020) {tmdb-1}.mkv"):
            self.assertEqual(hcache.media_stem(theirs), mine, theirs)
        self.assertNotEqual(hcache.media_stem("/x/Movies/B (2021)/B (2021).mkv"), mine)
        self.assertEqual(hcache.media_stem(None), "")


class TestStore(unittest.TestCase):
    STATE = {"version": 2, "movies": [{"stream_id": 1, "name": "A"}], "series": [], "last_catalog": 5.0,
             "sizes": {"1": 1000, "p:Movies/A/A.mkv": 1000}, "series_info": {}, "failures": {"9": [1, 2]},
             "fail_reason": {}, "gone": {}, "unused": {}, "seerr": {}, "categories": {}, "cat_changes": {}}

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved_dir, config.C.data_dir = config.C.data_dir, self.dir
        self.st = store.Store()

    def tearDown(self):
        config.C.data_dir = self.saved_dir
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_round_trip_writes_only_changes(self):
        self.st.save(self.STATE)
        d = dict(self.STATE, sizes={"1": 1000, "2": 2000}, failures={})
        self.st.save(d)
        self.assertEqual(self.st.written, 3)  # size 2 new, size p:... and failure 9 gone
        self.st.save(d)
        self.assertEqual(self.st.written, 0)
        self.assertEqual(store.Store().load(), d)

    def test_state_json_is_taken_over_and_kept(self):
        config.write_json(config.C.state_file, self.STATE)
        self.assertEqual(self.st.load(), self.STATE)
        self.assertTrue(os.path.isfile(config.C.state_file))
        self.assertEqual(store.Store().load(), self.STATE)

    def test_copied_state_json_is_not_taken_over_again(self):
        config.write_json(config.C.state_file, self.STATE)
        self.st.load()
        self.st.save(dict(self.STATE, last_catalog=7.0))
        t = time.time() + 10
        os.utime(config.C.state_file, (t, t))  # e.g. appdata copied without keeping the times
        self.assertEqual(store.Store().load()["last_catalog"], 7.0)

    def test_state_json_of_a_downgrade_wins(self):
        config.write_json(config.C.state_file, self.STATE)
        self.st.load()
        self.st.save(dict(self.STATE, sizes={"1": 1, "old": 2}))
        newer = dict(self.STATE, last_catalog=9.0)
        config.write_json(config.C.state_file, newer)
        self.assertEqual(self.st.load(), newer)
        self.assertEqual(store.Store().load(), newer)  # the old size entry is gone, not merged

    def test_broken_db_falls_back_to_state_json(self):
        config.write_json(config.C.state_file, self.STATE)
        with open(self.st.path, "wb") as f:
            f.write(b"not a database" * 100)
        self.assertEqual(self.st.load(), self.STATE)
        self.assertTrue(os.path.isfile(self.st.path + ".broken"))

    def test_nothing_saved(self):
        with self.assertRaises(FileNotFoundError):
            self.st.load()


class TestWriteJson(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "state.json")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_backup_used_when_file_is_broken(self):
        config.write_json(self.path, {"n": 1}, backup=True)
        config.write_json(self.path, {"n": 2}, backup=True)
        self.assertEqual(config.read_json(self.path), {"n": 2})
        with open(self.path, "w") as f:
            f.write("")  # what a power cut during an unsynced write leaves behind
        self.assertEqual(config.read_json(self.path), {"n": 1})
        os.remove(self.path)
        self.assertEqual(config.read_json(self.path), {"n": 1})

    def test_missing_without_backup(self):
        with self.assertRaises(FileNotFoundError):
            config.read_json(self.path)

    def test_private_file(self):
        config.write_json(self.path, {}, private=True)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)


class TestQuietRequests(unittest.TestCase):
    """A media server's pass over the folders becomes one log line a minute, not one per request."""

    def test_summary_once_a_minute(self):
        q = web._QuietRequests()
        self.assertFalse(q.count(None))  # file reads and errors keep their own line
        for _ in range(3):
            self.assertTrue(q.count("folders"))
        for _ in range(7):
            self.assertTrue(q.count("checks"))
        self.assertTrue(q.count("ui"))
        n = len(config.LOG_BUFFER)
        q.since -= 61
        q.count("ui")
        lines = [t for _, t in list(config.LOG_BUFFER)[n:]]
        self.assertEqual(len(lines), 1)
        self.assertIn("3 folder listings, 7 file checks (HEAD)", lines[0])
        q.count("ui")
        self.assertEqual(len(config.LOG_BUFFER), n + 1)


class TestEpisodeNames(unittest.TestCase):
    def test_name_without_show_and_number(self):
        n = api.episode_name
        self.assertEqual(n("#CoupleChallenge – Das stärkste Team gewinnt - S01E01 - Folge 1",
                           "#CoupleChallenge – Das stärkste Team gewinnt"), "Folge 1")
        self.assertEqual(n("DE - My Show - S02E10 - The Visit", "My Show"), "The Visit")
        self.assertEqual(n("My Show - S01E02", "My Show"), "")
        self.assertEqual(n("My Show s01 e03: Home", "My Show"), "Home")
        self.assertEqual(n("My Show - Home", "My Show"), "Home")
        self.assertEqual(n("Episode 4", "My Show"), "Episode 4")
        self.assertEqual(n("My Show", "My Show"), "")
        self.assertEqual(n(None, "My Show"), "")

    def test_info_from_the_source(self):
        info = api.episode_info({"1": [{"id": 7, "title": "A", "info": {"duration_secs": "2841", "air_date": "2020-12-08"}},
                                     {"id": "8", "info": {"duration": "01:02:03", "releasedate": "soon"}},
                                     {"title": "no id"}],
                               "2": [{"id": "9", "info": []}]})
        self.assertEqual(info["7"], {"title": "A", "secs": 2841, "date": "2020-12-08", "plot": ""})
        self.assertEqual((info["8"]["secs"], info["8"]["date"]), (3723, ""))
        self.assertEqual(info["9"]["secs"], 0)
        self.assertEqual(len(info), 3)
        self.assertEqual(api.episode_info([{"id": 1, "title": "x"}])["1"]["title"], "x")
        self.assertEqual(api.episode_info(None), {})


class TestPatchySourceData(unittest.TestCase):
    """What a provider without Dispatcharr in front often sends."""

    def test_extension(self):
        self.assertEqual(names.ext_of("mkv?token=abc"), "mkv")
        self.assertEqual(names.ext_of(".MKV"), "mkv")
        self.assertEqual(names.ext_of(None), "mp4")
        self.assertEqual(names.ext_of(""), "mp4")

    def test_rating(self):
        self.assertEqual(names.rating_of("8,5"), 8.5)
        self.assertEqual(names.rating_of("85"), 8.5)
        self.assertEqual(names.rating_of("", 4.6), 9.2)
        self.assertEqual(names.rating_of("7.4", 2), 7.4)
        self.assertIsNone(names.rating_of("0"))
        self.assertIsNone(names.rating_of("N/A", None))

    def test_dates(self):
        self.assertEqual(names.to_ts("1700000000"), 1700000000)
        self.assertEqual(names.to_ts("2023-11-14 22:13:20"), 1700000000 - 20)
        self.assertEqual(names.to_ts("2023-11-14"), 1699920000)
        self.assertIsNone(names.to_ts(str(int(time.time()) + 10 * 365 * 86400)))  # years ahead: unknown
        self.assertIsNone(names.to_ts("gestern"))
        self.assertLessEqual(names.to_ts(int(time.time()) + 600), time.time())

    def test_numbers(self):
        self.assertEqual([names.num_of(v) for v in (3, "3", "E03", "1.0", "Staffel 2", "", None, -1)],
                         [3, 3, 3, 1, 2, None, None, None])

    def test_long_and_empty_names(self):
        title, _ = names.title_year("Ein sehr langer Titel " * 20 + "(2001)")
        self.assertLessEqual(len(title.encode()), names.MAX_TITLE_BYTES)
        title, _ = names.title_year("Ä" * 200)
        self.assertLessEqual(len(title.encode()), names.MAX_TITLE_BYTES)
        title.encode().decode()  # not cut inside a character
        self.assertEqual(names.title_year(None), ("Unknown", None))
        self.assertEqual(names.title_year("..."), ("Unknown", None))


class TestSafetyNets(unittest.TestCase):
    def test_shrink_guard(self):
        old = config.C.shrink_percent
        try:
            config.C.shrink_percent = 20
            self.assertFalse(catalog.shrank(0, 0))      # first catalog
            self.assertFalse(catalog.shrank(100, 81))
            self.assertTrue(catalog.shrank(100, 79))
            self.assertTrue(catalog.shrank(5, 0))       # everything gone, however small
            self.assertFalse(catalog.shrank(10, 3))     # small catalogs move a lot
            self.assertFalse(catalog.shrank(100, 150))
            config.C.shrink_percent = 0
            self.assertFalse(catalog.shrank(100, 0))
        finally:
            config.C.shrink_percent = old

    def test_gaps(self):
        eps = [{"s": 1, "e": n} for n in (1, 2, 4, 7)] + [{"s": 2, "e": 1}, {"s": 0, "e": 5}]
        self.assertEqual(api.gaps(eps), {1: [3, 5, 6]})

    def test_reason_text(self):
        self.assertEqual([upstream.reason_text(r) for r in ("HTTP 404", "HTTP 403", "HTTP 503", "timeout", "small", "", None)],
                         ["not found (404)", "refused (403)", "server error (503)", "no answer", "empty file", "", ""])

    def test_nfo(self):
        t = strm.nfo_text("movie", {"name": "Tom & Jerry <Uncut> (1999)", "tmdb": "42", "img": "http://x/p.jpg?a=1&b=2"}, "movie")
        self.assertIn("<title>Tom &amp; Jerry Uncut</title>", t)
        self.assertIn("<year>1999</year>", t)
        self.assertIn('<uniqueid type="tmdb" default="true">42</uniqueid>', t)
        self.assertIn('<thumb aspect="poster">http://x/p.jpg?a=1&amp;b=2</thumb>', t)
        self.assertIn(strm.NFO_MARK, t)
        t = strm.nfo_text("tvshow", {"name": "Show", "tmdb": "0", "img": "/rel.jpg"}, "series")
        self.assertNotIn("uniqueid", t)
        self.assertNotIn("thumb", t)

    def test_address_from_the_web_ui(self):
        saved = (config.C.strm_enabled, config.C.strm_base_url, config.C.strm_detected_url, config.C.data_dir)
        tmp = tempfile.mkdtemp()
        try:
            config.C.strm_enabled, config.C.strm_base_url, config.C.strm_detected_url, config.C.data_dir = True, "", "", tmp
            for host in ("localhost:8899", "127.0.0.1:8899", "[::1]:8899", "", "evil host/x"):
                strm.remember_address({"Host": host})
                self.assertEqual(config.C.strm_detected_url, "", host)
            strm.remember_address({"Host": "nas.lan", "X-Forwarded-Proto": "https"})
            self.assertEqual(config.C.strm_detected_url, "https://nas.lan")
            strm.remember_address({"Host": "other:1"})  # the first address stays
            self.assertEqual(strm.strm_base(), "https://nas.lan")
            config.C.strm_base_url = "DIRECT"
            self.assertEqual(strm.strm_url("Movies/A.mkv", {"url": "http://src/movie/u/p/1.mkv"}), "http://src/movie/u/p/1.mkv")
            config.C.strm_base_url = "http://10.0.0.2:8899"
            self.assertEqual(strm.strm_url("Movies/A B.mkv", {"url": ""}), "http://10.0.0.2:8899/Movies/A%20B.mkv")
        finally:
            config.C.strm_enabled, config.C.strm_base_url, config.C.strm_detected_url, config.C.data_dir = saved
            shutil.rmtree(tmp, ignore_errors=True)


class GoneThisWeek(unittest.TestCase):
    def setUp(self):
        self.S = state.State()

    def test_dropped_titles_are_noted_by_title_not_id(self):
        old = [{"id": "1", "name": "Blue Harbor (2015)", "cat": "5"}, {"id": "2", "name": "Night Train (2017)", "cat": "5"}]
        new = [{"id": "9", "name": "Blue Harbor (2015)", "cat": "5"}]  # new id, same title
        state.S, keep = self.S, state.S
        try:
            catalog.note_gone("movie", old, new)
            self.assertEqual(list(self.S.gone), ["m:night train (2017)"])
            catalog.note_gone("movie", new, old)  # back at the source
            self.assertEqual(self.S.gone, {})
        finally:
            state.S = keep


class PruneUnused(unittest.TestCase):
    def test_sizes_the_catalog_no_longer_uses_go_after_30_days(self):
        S = state.State()
        S.movies = [{"id": "1", "name": "A (2020)"}]
        S.series_info = {"7": {"eps": [{"id": "70", "s": 1, "e": 1}]}}
        S.files = {"Movies/A (2020)/A (2020).mkv": {"key": "m1"}}
        S.sizes = {"m1": 5, "p:Movies/A (2020)/A (2020).mkv": 5, "e70": 6,
                   "m2": 7, "p:Movies/Old (2001)/Old (2001).mkv": 7}
        S.failures, S.fail_reason = {"m3": [0, 1]}, {"m3": "HTTP 404"}
        now = time.time()
        self.assertEqual(S.prune_unused(now), 0)  # only marked as unused
        self.assertEqual(set(S.unused), {"m2", "p:Movies/Old (2001)/Old (2001).mkv", "m3"})
        S.movies.append({"id": "2", "name": "Old (2001)"})  # back at the source
        self.assertEqual(S.prune_unused(now + 31 * 86400), 2)
        self.assertEqual(set(S.sizes), {"m1", "p:Movies/A (2020)/A (2020).mkv", "e70", "m2"})
        self.assertEqual((S.failures, S.fail_reason, S.unused), ({}, {}, {}))

    def test_nothing_goes_without_a_catalog(self):
        S = state.State()
        S.sizes = {"m1": 5}
        self.assertEqual(S.prune_unused(time.time() + 99 * 86400), 0)
        self.assertEqual(S.sizes, {"m1": 5})


class OverloadBrake(unittest.TestCase):
    def setUp(self):
        self.keep, state.S = state.S, state.State()
        workers._spared.clear()

    def tearDown(self):
        state.S = self.keep
        workers._spared.clear()

    def run_titles(self, reason, n=10):
        streak, pause = [], False
        for i in range(n):
            f = {"key": f"m{i}"}
            state.S.record_size(f["key"], None, reason)
            pause = workers.note_lookup(streak, f, None, None, reason) or pause
        return pause

    def test_clear_answers_from_the_source_do_not_pause(self):
        for reason in ("HTTP 404", "HTTP 410", "HTTP 403", "small"):
            self.assertFalse(self.run_titles(reason, 25), reason)
        self.assertEqual(len(state.S.failures), 25)  # the failures stand

    def test_timeouts_pause_once_and_retry_the_titles(self):
        self.assertTrue(self.run_titles("timeout"))
        self.assertEqual(state.S.failures, {})
        self.assertEqual(len(state.S.pending), 10)
        self.assertFalse(self.run_titles("HTTP 502"))  # failed again: no second pause
        self.assertEqual(len(state.S.failures), 10)

    def test_a_clear_answer_ends_the_run(self):
        streak = [({"key": f"x{i}"}, None) for i in range(9)]
        self.assertFalse(workers.note_lookup(streak, {"key": "m1"}, None, None, "HTTP 404"))
        self.assertEqual(streak, [])

    def test_retry_now_gives_a_second_chance_again(self):
        workers._spared.update({"m1", "m2"})
        self.assertEqual(api.api_post("action", {"action": "retry_failed"}), {"ok": True})
        self.assertEqual(workers._spared, set())


class RetryAfter(unittest.TestCase):
    def test_six_hours_more_per_failure_at_most_a_day(self):
        h = 3600
        self.assertEqual([config.retry_after(n) // h for n in (1, 2, 3, 4, 5, 50)], [6, 12, 18, 24, 24, 24])


class PlexTrash(unittest.TestCase):
    def run_tick(self, trashed, total=1000, mounted_since=None, refreshing=False, sent_ago=2000):
        calls = []

        def plex_json(method, path, **q):
            calls.append((method, path))
            if path == "/library/sections":
                return {"Directory": [{"key": "1", "refreshing": refreshing}]}
            if path.endswith("/all"):
                return {"totalSize": trashed if q.get("trash") else total}
            return {}
        saved = (mediaserver.plex_json, mount.M.state, mount.M.since, state.S, dict(mediaserver._trash))
        now = time.time()
        mediaserver.plex_json, state.S = plex_json, state.State()
        state.S.plex_sections = {config.C.movies_dir: "1"}
        mount.M.state, mount.M.since = "mounted", mounted_since if mounted_since is not None else now - 9000
        mediaserver._trash["scan"] = now - sent_ago
        try:
            mediaserver.plex_trash_tick()
            return [c for c in calls if c[0] == "PUT"], mediaserver._trash["scan"]
        finally:
            mediaserver.plex_json, mount.M.state, mount.M.since, state.S = saved[:4]
            mediaserver._trash.update(saved[4])

    def test_a_few_items_are_emptied_after_the_scan(self):
        puts, due = self.run_tick(3)
        self.assertEqual(puts, [("PUT", "/library/sections/1/emptyTrash")])
        self.assertEqual(due, 0.0)  # once per scan

    def test_too_many_items_or_none_stay(self):
        self.assertEqual(self.run_tick(400)[0], [])  # mount trouble during the scan, most likely
        self.assertEqual(self.run_tick(0)[0], [])

    def test_waits_for_the_scan_and_a_steady_mount(self):
        puts, due = self.run_tick(3, sent_ago=60)  # Plex still scanning
        self.assertEqual(puts, [])
        self.assertGreater(due, 0)
        self.assertEqual(self.run_tick(3, mounted_since=time.time() - 100)[0], [])  # remounted meanwhile
        puts, due = self.run_tick(3, refreshing=True)
        self.assertEqual(puts, [])
        self.assertGreater(due, 0)  # looks again later


class TestPlexScan(unittest.TestCase):
    def test_partial_scan_sends_folder_path(self):
        calls = []
        orig, sections = mediaserver.plex_get, state.S.plex_sections
        mediaserver.plex_get = lambda endpoint, **params: calls.append((endpoint, params)) or b""
        state.S.plex_sections = {"Movies": "1"}
        old = config.C.plex_library_path
        config.C.plex_library_path = "/media"
        try:
            self.assertTrue(mediaserver.plex_scan(["Movies/A (2020)"]))
        finally:
            mediaserver.plex_get, state.S.plex_sections, config.C.plex_library_path = orig, sections, old
        self.assertEqual(calls, [("/library/sections/1/refresh", {"path": "/media/Movies/A (2020)"})])


class PlexSuggestPath(unittest.TestCase):
    def test_parent_of_both_folders_wins(self):
        f = [("Movies", "/media/Movies"), ("VOD", "/mountarr/vod/Movies"), ("VOD TV", "/mountarr/vod/TV Shows/")]
        self.assertEqual(mediaserver.plex_suggest_path(f), ("/mountarr/vod", ["VOD", "VOD TV"]))

    def test_vod_breaks_a_tie_and_windows_paths(self):
        f = [("A", "/data/Movies"), ("B", "\\\\nas\\mountarr\\vod\\Movies")]
        self.assertEqual(mediaserver.plex_suggest_path(f), ("\\\\nas\\mountarr\\vod", ["B"]))

    def test_nothing_found(self):
        self.assertEqual(mediaserver.plex_suggest_path([("Music", "/music")]), (None, []))
