"""Unit tests for pure helpers of the app. Run: python -m unittest -v"""
import importlib.util
import os
import shutil
import tempfile
import time
import unittest

APP = os.path.join(os.path.dirname(__file__), "..", "app", "main.py")
spec = importlib.util.spec_from_file_location("mountarr_main", APP)
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)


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
        self.assertEqual(M.index_start(head, self.SIZE), seg + pos)

    def test_mkv_tags_behind_cues_count_from_the_first(self):
        cues, tags = self.SIZE - 500_000, self.SIZE - 20_000
        head, seg = mkv([(b"\x12\x54\xc3\x67", tags), (b"\x1c\x53\xbb\x6b", cues)], self.SIZE)
        self.assertEqual(M.index_start(head, self.SIZE), seg + cues)

    def test_mkv_cues_in_front_or_missing_is_unknown(self):
        head, _ = mkv([(b"\x1c\x53\xbb\x6b", 4000)], self.SIZE)
        self.assertIsNone(M.index_start(head, self.SIZE))
        head, _ = mkv([(b"\x15\x49\xa9\x66", 200)], self.SIZE)
        self.assertIsNone(M.index_start(head, self.SIZE))

    def test_mp4(self):
        front = atom(b"ftyp", 24) + b"\x00" * 16 + atom(b"moov", 5000) + b"\x00" * 4992
        self.assertEqual(M.index_start(front, self.SIZE), self.SIZE)  # nothing needed at the end
        mdat = self.SIZE - 24 - 1_000_000
        back = atom(b"ftyp", 24) + b"\x00" * 16 + atom(b"mdat", mdat) + b"\x00" * 100
        self.assertEqual(M.index_start(back, self.SIZE), 24 + mdat)

    def test_unknown_and_broken(self):
        self.assertIsNone(M.index_start(b"RIFF" + b"\x00" * 100, self.SIZE))
        self.assertIsNone(M.index_start(b"\x1a\x45\xdf\xa3\x00", self.SIZE))
        head, _ = mkv([(b"\x1c\x53\xbb\x6b", self.SIZE - 1000)], self.SIZE)
        self.assertIsNone(M.index_start(head[:40], self.SIZE))  # cut off inside the SeekHead


class TestMakeRoom(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        M.C.data_dir, M.C.header_cache_gb = self.dir, 1
        M.HC.__init__()
        M.HC.load()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_only_lower_ranked_unread_parts_make_way(self):
        f = {"mtime": time.time() - 86400}
        M.HC.put("read.part", b"x" * 1000)                                  # really read
        M.HC.put("low.part", b"x" * 1000, M.Warmup.stamp(5, f))             # warmed, low rank
        M.HC.put("mid.part", b"x" * 1000, M.Warmup.stamp(3, f))             # warmed, higher rank
        budget = M.HC.total
        # a rank-4 part may push out the rank-5 one, not the rank-3 one or what was read
        self.assertTrue(M.HC.make_room(1000, M.Warmup.stamp(4, f), budget))
        self.assertEqual(set(M.HC.index), {"read.part", "mid.part"})
        self.assertFalse(M.HC.make_room(1000, M.Warmup.stamp(4, f), budget - 1000))
        self.assertEqual(set(M.HC.index), {"read.part", "mid.part"})
        # a part of a really read file never pushes out what was read
        self.assertTrue(M.HC.make_room(1000, time.time(), budget - 1000))
        self.assertEqual(set(M.HC.index), {"read.part"})

    def test_stamps_rank_and_age(self):
        new, old = {"mtime": time.time()}, {"mtime": time.time() - 400 * 86400}
        self.assertGreater(M.Warmup.stamp(1, old), M.Warmup.stamp(2, new))
        self.assertGreater(M.Warmup.stamp(5, new), M.Warmup.stamp(5, old))
        self.assertLess(M.Warmup.stamp(1, new), M.WARM_BASE)


if __name__ == "__main__":
    unittest.main()
