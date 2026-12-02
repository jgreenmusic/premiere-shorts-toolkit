"""Premiere Pro 2020: picking the Premiere, copies of newer projects, and reading 2020's captions.

    .venv\\Scripts\\python.exe tests\\test_premiere2020.py

Premiere itself is not started here: what Premiere 2020 does with the files was checked live
(2026-12-02, Premiere 14.2) - see CHANGELOG 0.38.0.
"""
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import premiere2020  # noqa: E402
import premiere_auto  # noqa: E402
import prproj  # noqa: E402
from prproj import TICKS, AudioItem, Caption, Marker, Sequence  # noqa: E402


class Quick(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- the blank 2020 project the copies start from
    def test_template_is_a_clean_premiere_2020_project(self):
        t = premiere2020.template()
        self.assertEqual(premiere2020.project_format(t), premiere2020.FORMAT_2020)
        with gzip.open(t, "rb") as f:
            x = f.read().decode("utf-8")
        self.assertNotIn("Users\\", x, "the template must not carry anyone's folders")
        self.assertEqual(prproj.Project(t).sequences(), [])

    def test_blank_points_the_project_at_its_new_place(self):
        dest = os.path.join(self.tmp, "Show (Premiere 2020).prproj")
        premiere2020.blank(dest)
        with gzip.open(dest, "rb") as f:
            x = f.read().decode("utf-8")
        self.assertIn("<project.settings.lastknowngoodprojectpath>\\\\?\\%s<" % dest, x)
        self.assertTrue(premiere2020.opens_in_2020(dest))

    # -- names: a copy shares its original's toolkit folder
    def test_copies_share_the_originals_data(self):
        d = os.path.join("C:\\x", "Show")
        self.assertEqual(prproj.base_stem(d + ".prproj"), d)
        self.assertEqual(prproj.base_stem(d + " (Premiere 2020).prproj"), d)
        self.assertEqual(prproj.base_stem(d + "_captions-synced-v2.prproj"), d)
        self.assertEqual(prproj.base_stem(d + "_captions-synced (Premiere 2020).prproj"), d)
        self.assertEqual(premiere2020.copy_path(d + ".prproj"), d + " (Premiere 2020).prproj")
        self.assertTrue(premiere2020.is_copy(d + " (Premiere 2020).prproj"))
        self.assertFalse(premiere2020.is_copy(d + ".prproj"))

    # -- which Premiere
    def test_picks_by_version_and_setting(self):
        fake = [dict(exe="P2027", version=(27, 0, 0), year=2027), dict(exe="P2026", version=(26, 5, 3), year=2026),
                dict(exe="P2020", version=(14, 2, 0), year=2020)]
        old_i, old_c, old_v = premiere_auto.installs, premiere_auto.chosen_year, premiere_auto.file_version
        try:
            premiere_auto.installs = lambda: fake
            premiere_auto.file_version = lambda p: next(i["version"] for i in fake if i["exe"] == p)
            premiere_auto.chosen_year = lambda: None
            self.assertEqual(premiere_auto.exe(), "P2027")              # newest by version, not by file date
            premiere_auto.chosen_year = lambda: 2020
            self.assertEqual(premiere_auto.exe(), "P2020")
            self.assertFalse(premiere_auto.can_transcribe())
            self.assertTrue(premiere_auto.is_2020())
            self.assertEqual(premiere_auto.exe(2026), "P2026")
            self.assertIsNone(premiere_auto.exe(2019))
            premiere_auto.chosen_year = lambda: 2019                    # picked one no longer installed: the newest
            self.assertEqual(premiere_auto.exe(), "P2027")
            self.assertTrue(premiere_auto.can_transcribe())
        finally:
            premiere_auto.installs, premiere_auto.chosen_year, premiere_auto.file_version = old_i, old_c, old_v

    def test_year_names(self):
        self.assertEqual(premiere_auto.year_of((14, 2, 0)), 2020)
        self.assertEqual(premiere_auto.year_of((15, 4, 0)), 2021)
        self.assertEqual(premiere_auto.year_of((26, 5, 3)), 2026)

    def test_premiere_2020_refuses_to_transcribe_with_a_way_out(self):
        old = premiere_auto.exe, premiere_auto.can_transcribe
        try:
            premiere_auto.exe = lambda year=None: "P2020"
            premiere_auto.can_transcribe = lambda program=None: False
            premiere_auto.version = lambda program=None: (14, 2, 0)
            with self.assertRaises(premiere_auto.Problem) as e:
                premiere_auto.captions(os.path.join(self.tmp, "x.prproj"))
            self.assertIn("toolkit write them", str(e.exception))
        finally:
            premiere_auto.exe, premiere_auto.can_transcribe = old
            import importlib
            importlib.reload(premiere_auto)

    # -- Premiere 2020 captions: a clip showing part of an imported .srt
    def test_srt_caption_clips_are_read_at_their_timeline_place(self):
        srt = os.path.join(self.tmp, "caps.srt")
        with open(srt, "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,500\nhello there\n\n2\n00:00:05,000 --> 00:00:06,000\nsecond\nline\n\n"
                    "3\n00:00:09,000 --> 00:00:10,000\nnot shown\n")
        T = lambda s: round(s * TICKS)
        # the clip shows the file from 0.5 s to 8 s, placed at 10 s on the timeline
        clip = AudioItem(2, T(10), T(17.5), T(0.5), T(8), srt)
        got = prproj._srt_captions([clip])
        self.assertEqual([(round(s / TICKS, 3), round(e / TICKS, 3), t) for s, e, t in got],
                         [(10.5, 12.0, "hello there"), (14.5, 15.5, "second line")])

    def test_caption_clips_are_not_video(self):
        self.assertTrue("x.SRT".lower().endswith(prproj.CAPTION_FILES))
        self.assertFalse("x.mp4".endswith(prproj.CAPTION_FILES))

    def test_borrowed_captions_are_never_patched(self):
        c = Caption(0, 0, TICKS, "hi", dict.fromkeys(("Start", "End", "InPoint", "OutPoint", "clip_id")))
        p = prproj.Project.__new__(prproj.Project)
        p.xml = "<x/>"
        out = os.path.join(self.tmp, "o.prproj")
        self.assertEqual(p.write_patched([c], {0: (TICKS, 2 * TICKS)}, out), 0)


def test_clip(path, seconds=3):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=30", "-f", "lavfi",
                    "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-ac", "2", path], check=True)


class Export(unittest.TestCase):
    """The newer project -> FCP XML + .srt, from a project as prproj.py reads it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.media = os.path.join(self.tmp, "rec.mp4")
        test_clip(self.media)
        T = lambda s: round(s * TICKS)
        seq = Sequence("Main", audio=[AudioItem(1, T(0), T(2), T(0.5), T(2.5), self.media)],
                       captions=[Caption(0, T(0.2), T(1.0), "first one"), Caption(1, T(1.2), T(1.9), "second")],
                       caption_frame=TICKS // 30,
                       video=[AudioItem(1, T(0), T(1), T(0.5), T(1.5), self.media), AudioItem(1, T(1), T(2), T(2), T(3), self.media)],
                       markers=[Marker(0.5, 0.0, "Short: one"), Marker(1.0, 0.5, "range")])
        empty = Sequence("Nothing", [], [], TICKS // 30)

        class Fake:
            def __init__(self, path):
                pass

            def sequences(self):
                return [seq, empty]
        self.old = prproj.Project
        prproj.Project = Fake
        self.project = os.path.join(self.tmp, "Show.prproj")

    def tearDown(self):
        prproj.Project = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_xml_and_captions(self):
        listing, summary = premiere2020.export(self.project, log=lambda *_: None)
        self.assertEqual(os.path.dirname(listing), premiere2020.files_dir(self.project))
        with open(listing, encoding="utf-8") as f:
            rows = f.read().splitlines()
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[1].startswith("SRT\tMain\t"))
        with open(rows[1].split("\t")[2], encoding="utf-8") as f:
            srt = f.read()
        self.assertIn("00:00:00,200 --> 00:00:01,000\nfirst one", srt)
        root = ET.parse(rows[0]).getroot()
        seqs = root.findall(".//sequence")
        self.assertEqual([s.findtext("name") for s in seqs], ["Main"])          # empty timelines are left out
        s = seqs[0]
        vt = s.findall("./media/video/track")
        self.assertEqual(len(vt), 2)                                             # V1 + the empty track for captions
        clips = vt[0].findall("clipitem")
        self.assertEqual([(c.findtext("start"), c.findtext("end"), c.findtext("in")) for c in clips],
                         [("0", "30", "15"), ("30", "60", "60")])
        self.assertEqual(len(vt[1].findall("clipitem")), 0)
        at = s.findall("./media/audio/track")
        self.assertEqual(len(at), 2)                                             # one stereo track = 2 XML tracks
        self.assertEqual(s.find("./media/video/format/samplecharacteristics/width").text, "320")
        self.assertEqual([m.findtext("name") for m in s.findall("marker")], ["Short: one", "range"])
        self.assertTrue(any("1 caption" in x or "2 caption" in x for x in summary))


if __name__ == "__main__":
    unittest.main(verbosity=1)
