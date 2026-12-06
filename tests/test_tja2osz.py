"""Timing and ZIP-to-OSZ regression tests."""

from contextlib import redirect_stdout
from fractions import Fraction
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from tja2osz.backgrounds import commons_gallery
from tja2osz.osu_taiko import render_osu
from tja2osz.romaji import dictionary, romanize
from tja2osz.cli import main
from tja2osz.tja_chart import ChartError, compile_chart, read_sections


HEADER = "TITLE:試し\nWAVE:曲.ogg\nBPM:120\n"
VORBIS_HEADER = b"OggS" + bytes(22) + b"\x01\x07\x01vorbis"


def objects(map_text: str) -> list[list[str]]:
    return [
        row.split(",")
        for row in map_text.split("[HitObjects]\n")[1].splitlines()
        if row and not row.startswith("//")
    ]


class ChartTests(unittest.TestCase):
    def test_mid_measure_tempo_delay_and_roll_end(self):
        [section] = read_sections(HEADER + """
OFFSET:0.125
COURSE:3
BALLOON:9
#START
,
#MEASURE 3/4
15
#BPMCHANGE 240
00
#DELAY .100
82,
#MEASURE 5/8
4708,
#END
""")
        chart = compile_chart(section)
        self.assertEqual(
            [(n.code, n.time, n.end) for n in chart.notes],
            [("1", 1875, None), ("5", 2125, 2725), ("2", 2850, None),
             ("4", 2975, None), ("7", Fraction("3131.25"), Fraction("3443.75"))],
        )
        map_text = render_osu(chart, "audio.ogg", section.headers).data.decode().replace("\r", "")
        hit_rows = objects(map_text)
        self.assertEqual([int(hit[2]) for hit in hit_rows], [1875, 2125, 2850, 2975, 3131])
        self.assertEqual(int(hit_rows[1][3]), 2)
        self.assertEqual(int(float(hit_rows[1][7]) * 500 / 100), 600)
        self.assertEqual(hit_rows[4][5], "3444")
        self.assertIn("target 9, osu! target 3", map_text)

    def test_routes_and_balloon_orders(self):
        [section] = read_sections(HEADER + """
COURSE:Oni
BALLOON:4,7,8,9,5
#START
78,
#BRANCHSTART p,50,75
#N
7180,
#E
7280,
#M
7380,
#BRANCHEND
78,
#END
""")
        for route, tap, target in (("N", "1", 7), ("E", "2", 8), ("M", "3", 9)):
            with self.subTest(route=route):
                notes = compile_chart(section, route=route).notes
                self.assertEqual([n.target for n in notes if n.code == "7"], [4, target, 5])
                self.assertEqual([n.code for n in notes if n.code != "7"], [tap])
                self.assertEqual(notes[-1].time, 4000)

    def test_kusudama_with_and_without_explicit_end(self):
        [section] = read_sections(HEADER + """
BALLOON:16,8
#START
9098,9090,
#END
""")
        notes = compile_chart(section).notes
        self.assertEqual([(n.time, n.end, n.target) for n in notes], [(0, 1500, 16), (2000, 3000, 8)])

    def test_offset_and_scroll_preserved_only_when_requested(self):
        [section] = read_sections(HEADER + """
OFFSET:-.25
#START
#SCROLL 2.4
6080,
#END
""")
        shifted = compile_chart(section, offset_ms=Fraction("-100.25"))
        self.assertEqual(shifted.notes[0].time, Fraction("149.75"))
        self.assertEqual(shifted.points[0].scroll, 1)
        kept = compile_chart(section, keep_scroll=True)
        self.assertEqual(kept.points[0].scroll, Fraction("2.4"))
        map_text = render_osu(kept, "audio.ogg", section.headers).data.decode().replace("\r", "")
        [roll] = objects(map_text)
        self.assertEqual(roll[2:5], ["250", "2", "4"])
        self.assertAlmostEqual(float(roll[7]), 480, places=3)
        self.assertIn("SliderMultiplier:1", map_text)

    def test_unclosed_roll_reports_original_line(self):
        [section] = read_sections(HEADER + "#START\n5000,\n#END\n")
        with self.assertRaisesRegex(ChartError, "第 5 行"):
            compile_chart(section)

    def test_romanized_fields_prefer_explicit_spelling(self):
        [section] = read_sections(HEADER + """TITLEEN:Trial
ARTIST:東京タワー
ARTISTEN:Toukyou Tawaa
#START
1,
#END
""")
        chart = compile_chart(section)
        text = render_osu(chart, "audio.ogg", section.headers).data.decode()
        self.assertIn("Title:Trial\r\nTitleUnicode:試し", text)
        self.assertIn("Artist:Toukyou Tawaa\r\nArtistUnicode:東京タワー", text)


    def test_signed_tempo_and_measure_divisions(self):
        [section] = read_sections(HEADER + """#START
#MEASURE -1/4
#BPMCHANGE -120
12,
#MEASURE 1/4
#BPMCHANGE 120
3
#MEASURE 2/4
4,
#END
""")
        chart = compile_chart(section)
        self.assertEqual([note.time for note in chart.notes], [0, 250, 500, 750])
        self.assertTrue(all(point.beat_length == 500 for point in chart.points))

    def test_recover_long_notes_preserves_grid_and_zero_balloon(self):
        [section] = read_sections(HEADER + """BALLOON:0
#START
5508,
11,
8,
7,
1,
#END
""")
        with self.assertRaises(ChartError):
            compile_chart(section)
        chart = compile_chart(section, repair_rolls=True)
        self.assertEqual([(n.code, n.time, n.end, n.target) for n in chart.notes],
                         [("5", 0, 1500, None), ("1", 2000, None, None), ("1", 3000, None, None),
                          ("7", 6000, 8000, 0), ("1", 8000, None, None)])

    def test_japanese_dictionary(self):
        if dictionary() is None:
            self.skipTest("pykakasi dictionary is unavailable")
        self.assertEqual(romanize("テストソング"), ("Tesutosongu", None))
        self.assertEqual(romanize("リズム"), ("Rizumu", None))
        self.assertEqual(romanize("東京タワー"), ("Toukyou Tawaa", None))
        for original in ("仨人", "大江户"):
            converted, warning = romanize(original)
            self.assertEqual(converted, original)
            self.assertIsNotNone(warning)


class Cp932Member(ZipInfo):
    def _encodeFilenameFlags(self):
        return self.filename.encode("cp932"), self.flag_bits


class ArchiveTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows console encoding")
    def test_cli_outputs_unicode_when_redirected(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "music-\U0001f3b5.zip"
            with ZipFile(source, "w") as archive:
                archive.writestr("test.tja", HEADER + "#START\n1234,\n#END\n")
                archive.writestr("曲.ogg", VORBIS_HEADER)
            environment = dict(os.environ, PYTHONUTF8="0")
            environment.pop("PYTHONIOENCODING", None)
            result = subprocess.run(
                [sys.executable, "-B", "-m", "tja2osz", str(source)],
                env=environment, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(source.name, result.stdout)
            self.assertTrue((source.parent / "osz_output" / source.with_suffix(".osz").name).is_file())

    def test_batch_merges_courses_and_keeps_existing_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sheets = (
                ("難度A.tja", "COURSE:0\n#START\n1,\n#END\n"),
                ("難度B.tja", "COURSE:Edit\n#START P2\n2,\n#END\n#START\n4,\n#END\n"),
            )
            with ZipFile(base / "試し.zip", "w") as archive:
                for name, chart in sheets:
                    archive.writestr(Cp932Member("譜面/" + name), (HEADER + chart).encode("cp932"))
                archive.writestr(Cp932Member("譜面/曲.ogg"), VORBIS_HEADER)
            with ZipFile(base / "unrelated.zip", "w") as archive:
                archive.writestr("readme.txt", b"other data")
            with redirect_stdout(io.StringIO()) as stdout:
                result = main([str(base)])
            self.assertEqual(result, 0)
            self.assertIn("跳过 1 项", stdout.getvalue())
            output = base / "osz_output" / "試し.osz"
            before = output.read_bytes()
            with ZipFile(output) as package:
                self.assertEqual(package.namelist(), ["audio.ogg", "01 - Kantan.osu", "05 - Inner Oni.osu"])
                self.assertEqual(package.read("audio.ogg"), VORBIS_HEADER)
                inner = package.read("05 - Inner Oni.osu").decode().replace("\r", "")
                self.assertIn("OverallDifficulty:8", inner)
                self.assertEqual(objects(inner)[0][4], "12")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(base), "--offset-ms", "50"]), 0)
            self.assertEqual(output.read_bytes(), before)

    def test_bad_audio_leaves_no_partial_osz_and_batch_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for filename, audio in (("bad", b"not Vorbis"), ("good", VORBIS_HEADER)):
                with ZipFile(base / f"{filename}.zip", "w") as archive:
                    archive.writestr("test.tja", HEADER + "#START\n1234,\n#END\n")
                    archive.writestr("曲.ogg", audio)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(base)]), 1)
            self.assertEqual(sorted(p.name for p in (base / "osz_output").iterdir()), ["good.osz"])

    def test_gallery_order_is_kept_when_an_existing_osz_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pictures = base / "gallery"
            pictures.mkdir()
            (pictures / "10.jpg").write_bytes(b"\xff\xd8\xffsecond")
            (pictures / "2.png").write_bytes(b"\x89PNG\r\n\x1a\nfirst")
            (pictures / "10.txt").write_text("Credit\n", encoding="utf-8")
            for song in ("a", "b"):
                with ZipFile(base / f"{song}.zip", "w") as archive:
                    archive.writestr("test.tja", HEADER + "#START\n1234,\n#END\n")
                    archive.writestr("曲.ogg", VORBIS_HEADER)
            output = base / "osz_output"
            output.mkdir()
            (output / "a.osz").write_bytes(b"existing output")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(base), "--background-dir", str(pictures)]), 0)
            self.assertEqual((output / "a.osz").read_bytes(), b"existing output")
            with ZipFile(output / "b.osz") as archive:
                self.assertEqual(archive.read("background.jpg"), b"\xff\xd8\xffsecond")
                self.assertEqual(archive.read("background-credit.txt"), b"Credit\n")
                self.assertIn(b'[Events]\r\n0,0,"background.jpg",0,0', archive.read("04 - Oni.osu"))

    def test_embedded_background_applies_to_all_difficulties(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with ZipFile(base / "test.zip", "w") as archive:
                archive.writestr("song/test.tja", HEADER + """BGIMAGE:images/cover.png
COURSE:Oni
#START
1,
#END
COURSE:Hard
#START
2,
#END
""")
                archive.writestr("song/曲.ogg", VORBIS_HEADER)
                archive.writestr("song/images/cover.png", b"\x89PNG\r\n\x1a\ncover")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(base)]), 0)
            with ZipFile(base / "osz_output" / "test.osz") as archive:
                self.assertEqual(archive.read("background.png"), b"\x89PNG\r\n\x1a\ncover")
                for name in ("03 - Muzukashii.osu", "04 - Oni.osu"):
                    self.assertIn(b'[Events]\r\n0,0,"background.png",0,0', archive.read(name))


    def test_category_zip_cycles_pictures_and_keeps_other_songs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pictures = base / "gallery"
            pictures.mkdir()
            (pictures / "10.jpg").write_bytes(b"\xff\xd8\xffsecond")
            (pictures / "2.jpg").write_bytes(b"\xff\xd8\xfffirst")
            with ZipFile(base / "category.zip", "w") as archive:
                archive.writestr("broken/a.tja", "TITLE:Broken\nWAVE:missing.ogg\n#START\n1,\n#END")
                for title in ("a", "b", "c"):
                    metadata = f"TITLE:{title}\nWAVE:audio.ogg\nBPM:120\n"
                    chart = "#START\n1234,\n#END"
                    if title == "b":
                        chart += "\nCOURSE:Oni\n#START\n2,\n#END"
                    archive.writestr(f"{title}/a.tja", metadata + chart)
                    archive.writestr(f"{title}/audio.ogg", VORBIS_HEADER)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(base), "--background-dir", str(pictures), "--cycle-backgrounds"]), 1)
            output = base / "osz_output"
            self.assertEqual(len(list(output.glob("*.osz"))), 3)
            for title, suffix in (("a", b"first"), ("b", b"second"), ("c", b"first")):
                with ZipFile(output / f"category - {title}.osz") as archive:
                    self.assertEqual(archive.read("background.jpg"), b"\xff\xd8\xff" + suffix)
                    if title == "b":
                        self.assertIn(b"Version:Oni (2)", archive.read("04 - Oni (2).osu"))

    def test_commons_gallery_preserves_category_order_and_filters_license(self):
        listing = {"query": {"categorymembers": [
            {"pageid": i, "title": f"File:{i}.png"} for i in range(1, 4)
        ]}}

        def file_details(pageid, license_id):
            return {"pageid": pageid, "imageinfo": [{
                "thumburl": f"https://upload.wikimedia.org/example/{pageid}.png",
                "descriptionurl": f"https://commons.wikimedia.org/wiki/File:{pageid}.png",
                "extmetadata": {"License": {"value": license_id}, "Artist": {"value": "<b>Artist</b>"}},
            }]}

        details = {"query": {"pages": [
            file_details(3, "cc-by-sa-4.0"), file_details(2, "fairuse"), file_details(1, "cc-by-4.0"),
        ]}}
        with patch("tja2osz.backgrounds.commons_query", side_effect=[listing, details]) as query:
            images = list(commons_gallery("https://commons.wikimedia.org/wiki/Category%3AAnime_illustrations"))
        self.assertEqual(query.call_args_list[0].kwargs["cmtitle"], "Category:Anime illustrations")
        self.assertEqual([img.label for img in images], ["1.png", "3.png"])
        self.assertIn("Artist", images[0].credit)


if __name__ == "__main__":
    unittest.main()
