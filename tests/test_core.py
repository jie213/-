"""Offline unit tests for the Youzan course downloader core.

Run with:  python -m unittest discover -s tests -v
No network, WeChat or ffmpeg is needed for these tests.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

import youzan_course_dl as dl  # noqa: E402


COLUMN_URL = (
    "https://shop123456.youzan.com/wscvis/knowledge/index"
    "?kdt_id=123456&p=columnshow&alias=democourse0001"
)
DETAIL_URL = (
    "https://shop123456.youzan.com/wscvis/course/detail/demolesson0001"
    "?kdt_id=123456&fromColumn=democourse0001"
)


class ParseCourseUrlTests(unittest.TestCase):
    def test_column_link(self):
        parsed = dl.parse_course_url(COLUMN_URL)
        self.assertEqual(parsed["host"], "shop123456.youzan.com")
        self.assertEqual(parsed["kdtId"], "123456")
        self.assertEqual(parsed["alias"], "democourse0001")
        self.assertEqual(parsed["columnHint"], "democourse0001")

    def test_detail_link_uses_from_column_as_hint(self):
        parsed = dl.parse_course_url(DETAIL_URL)
        self.assertEqual(parsed["alias"], "demolesson0001")
        self.assertEqual(parsed["columnHint"], "democourse0001")

    def test_rejects_foreign_host(self):
        with self.assertRaises(dl.DownloadError):
            dl.parse_course_url("https://example.com/course")

    def test_requires_kdt_id(self):
        with self.assertRaises(dl.DownloadError):
            dl.parse_course_url("https://shop1.youzan.com/wscvis/knowledge/index?alias=abc")


class OrderingAndFilenameTests(unittest.TestCase):
    def test_natural_course_order(self):
        titles = ["《讲义》", "6、相对论", "1、普遍规律Maxwell下", "0、数学基础", "1、普遍规律Maxwell上"]
        self.assertEqual(
            sorted(titles, key=dl.natural_key),
            ["0、数学基础", "1、普遍规律Maxwell上", "1、普遍规律Maxwell下", "6、相对论", "《讲义》"],
        )

    def test_parse_only_spec(self):
        self.assertEqual(dl.parse_number_set("1,3-5,8"), {1, 3, 4, 5, 8})

    def test_sanitize_windows_filename(self):
        self.assertEqual(dl.sanitize_filename('a:b/c?d*e"f<g>h|i'), "a_b_c_d_e_f_g_h_i")

    def test_duration_and_size_format(self):
        self.assertEqual(dl.fmt_duration(2471.5), "41:11.5")
        self.assertEqual(dl.fmt_duration(3661.0), "1:01:01.0")
        self.assertEqual(dl.human_size(2 * 1024 * 1024), "2.0 MB")


class PlaylistTests(unittest.TestCase):
    BASE = "https://mps-trans.yzcdn.cn/trans/course_HD.m3u8?sign=x&t=y"

    def test_parse_media_playlist(self):
        text = (
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n"
            "#EXTINF:9.5,\nseg_0.ts?sign=x\n#EXTINF:10.000000,\n"
            "https://cdn.example/seg_1.ts?sign=x\n#EXT-X-ENDLIST\n"
        )
        entries = dl._parse_media_playlist(text, self.BASE)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0][0],
                         "https://mps-trans.yzcdn.cn/trans/seg_0.ts?sign=x")
        self.assertAlmostEqual(entries[0][1], 9.5)
        self.assertEqual(entries[1][0], "https://cdn.example/seg_1.ts?sign=x")
        self.assertEqual(entries[1][1], 10.0)

    def test_master_playlist_picks_highest_bandwidth(self):
        text = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=500000\nlow.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2000000\nhigh.m3u8\n"
        )
        self.assertEqual(
            dl._select_variant(text, "https://cdn.example/a/master.m3u8"),
            "https://cdn.example/a/high.m3u8",
        )

    def test_encrypted_playlist_is_refused(self):
        text = (
            "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"key.bin\"\n"
            "#EXTINF:10,\nseg.ts\n#EXT-X-ENDLIST\n"
        )
        with self.assertRaises(dl.DownloadError):
            dl._parse_media_playlist(text, self.BASE)


class OwnershipTests(unittest.TestCase):
    def test_ownership_fields(self):
        self.assertTrue(dl._owned({"isOwnAsset": True}))
        self.assertTrue(dl._owned({"column": {"isOwnAsset": True}}))
        self.assertFalse(dl._owned({"isOwnAsset": False, "column": {"isOwnAsset": False}}))


if __name__ == "__main__":
    unittest.main()
