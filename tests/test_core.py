"""Run from the project folder: python -m unittest discover -s tests -v

Uses the real ffmpeg and ffprobe on short generated books.
"""

import array
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import core  # noqa: E402

CHAPTERS = 8
CHAPTER_SECONDS = 20
AWKWARD = "Bob's [Unabridged] 100% Bücher 日本"
DESCRIPTION = "A “quoted” story, with [brackets] and é. " * 40


def sha(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def ff(*args):
    done = subprocess.run([TOOLS.ffmpeg, "-hide_banner", "-v", "error", "-y", *args],
                          capture_output=True)
    if done.returncode:
        raise RuntimeError(done.stderr.decode("utf-8", "replace"))
    return done.stdout


def make_book(path, chapters=CHAPTERS, seconds=CHAPTER_SECONDS, cover=True, volume=0.1,
              bitrate="64k", work=None):
    """Each chapter has its own pitch and starts with half a second of near silence."""
    meta = [";FFMETADATA1", "title=Bob's Bük “One” 日本", "artist=Ann O'Author",
            "album=Series [1]", "composer=Nar Rator", "comment=My “note”", "description=" + DESCRIPTION]
    total = chapters * seconds
    for i in range(chapters):
        meta += ["[CHAPTER]", "TIMEBASE=1/1000", "START=%d" % (i * seconds * 1000),
                 "END=%d" % ((i + 1) * seconds * 1000), "title=Ch %d: O'Né [x] 日" % (i + 1)]
    meta_file = os.path.join(work, "meta.txt")
    with open(meta_file, "w", encoding="utf-8") as f:
        f.write("\n".join(meta) + "\n")
    tone = "%g*sin(2*PI*t*(300+100*mod(floor(t/%d),8)))*gt(mod(t,%d),0.5)" % (
        volume, seconds, seconds)
    args = ["-f", "lavfi", "-i", "aevalsrc='%s+0.001*(random(0)-0.5)':s=44100:d=%d" % (tone, total),
            "-i", meta_file]
    maps = ["-map", "0:a", "-map_metadata", "1", "-map_chapters", "1"]
    if cover:
        jpg = os.path.join(work, "in.jpg")
        ff("-f", "lavfi", "-i", "color=red:s=300x300", "-frames:v", "1", "-update", "1", jpg)
        args += ["-i", jpg]
        maps += ["-map", "2:v", "-c:v", "copy", "-disposition:v", "attached_pic"]
    ff(*args, *maps, "-c:a", "aac", "-b:a", bitrate, path)


def pitch(path, at):
    """Rough frequency of one second of audio, from zero crossings."""
    raw = ff("-ss", str(at), "-t", "1", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar", "44100",
             "-f", "s16le", "-")
    samples = array.array("h", raw)
    return sum(1 for a, b in zip(samples, samples[1:]) if a < 0 <= b)


def audio_md5(path):
    return ff("-i", path, "-map", "0:a:0", "-c", "copy", "-f", "md5", "-")


def setUpModule():
    global TOOLS, SHARED, BOOK
    TOOLS = core.find_tools()
    SHARED = tempfile.mkdtemp(prefix="abtest_")
    BOOK = os.path.join(SHARED, "book.m4b")
    make_book(BOOK, work=SHARED)


def tearDownModule():
    shutil.rmtree(SHARED, ignore_errors=True)


class SettingsTests(unittest.TestCase):
    def test_v3_default_filter(self):
        self.assertEqual(core.clean_filters(core.Options()),
                         "highpass=f=95:p=2,equalizer=f=170:t=q:w=0.8:g=-2.5,afftdn=nf=-25:tn=1")

    def test_filters_are_independent(self):
        self.assertEqual(core.clean_filters(core.Options(highpass_on=False, denoise_on=False)),
                         "equalizer=f=170:t=q:w=0.8:g=-2.5")
        self.assertEqual(core.clean_filters(core.Options(lowmid_on=False, highpass_hz=80,
                                                         denoise_nr=20)),
                         "highpass=f=80:p=2,afftdn=nr=20:nf=-25:tn=1")

    def test_hum(self):
        chain = core.clean_filters(core.Options(hum_on=True, hum_hz=50, denoise_on=False))
        self.assertIn("bandreject=f=50:", chain)
        self.assertIn("bandreject=f=400:", chain)

    def test_buzz_lines_fit_the_mains_and_sample_rate(self):
        self.assertIn("f=3600:", core.buzz_filter(60, 44100, -20))
        self.assertIn("f=3700:", core.buzz_filter(50, 44100, -20))
        self.assertNotIn("f=8760:", core.buzz_filter(60, 16000, -20))

    def test_buzz_strength_rises_every_step(self):
        gates = [float(core.buzz_filter(60, 44100, -20, n).split("threshold=")[1].split(":")[0])
                 for n in range(1, 11)]
        self.assertEqual(gates, sorted(set(gates)))
        self.assertGreater(core.buzz_filter(60, 44100, -20, 6).count("bandreject"),
                           core.buzz_filter(60, 44100, -20, 5).count("bandreject"))

    def test_time_left(self):
        self.assertIsNone(core.time_left(10, 0.01))
        self.assertEqual(core.time_left(25, 0.25, 3600, [3600, 7200]), (75, 375))

    def test_volume_filter(self):
        self.assertEqual(core.volume_filter(4.25),
                         "volume=4.25dB,alimiter=level=disabled:limit=0.84:attack=5:release=50")

    def test_bitrate(self):
        def pick(source, kbps=0, profile="LC", above=False, codec="aac"):
            info = core.BookInfo("x", bitrate=source, profile=profile, codec=codec)
            return core.choose_bitrate(
                info, core.Options(bitrate_kbps=kbps, allow_above_source=above))[0]
        self.assertEqual(pick(125588), 125588)
        self.assertEqual(pick(64000, 128), 64000)
        self.assertEqual(pick(64000, 128, above=True), 128000)
        self.assertEqual(pick(128000, 96), 96000)
        self.assertEqual(pick(32000), 64000)
        self.assertEqual(pick(48000, profile="HE-AAC"), 64000)
        self.assertEqual(pick(700000, codec="alac"), 128000)

    def test_chunk_plan(self):
        chapters = [core.Chapter("", i * 600.0, (i + 1) * 600.0) for i in range(40)]
        chunks = core.plan_chunks(chapters, 24000.0, 8)
        self.assertEqual(len(chunks), 8)
        self.assertEqual((chunks[0][0], chunks[-1][1]), (0.0, 24000.0))
        for (_, end), (start, _) in zip(chunks, chunks[1:]):
            self.assertEqual(end, start)
            self.assertLess(abs(start - round(start / 600) * 600), 0.013)
        self.assertEqual(len(core.plan_chunks([], 24000.0, 8)), 1)

    def test_tools_come_from_tools_folder_only(self):
        self.assertEqual(os.path.dirname(TOOLS.ffmpeg), os.path.join(ROOT, "tools"))
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaisesRegex(core.CleanerError, "ffprobe.exe"):
                core.find_tools(empty)


class BookCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="abtest_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.dir = os.path.join(self.root, AWKWARD)
        self.temp = os.path.join(self.root, "work")
        os.mkdir(self.dir)
        os.mkdir(self.temp)
        self.book = os.path.join(self.dir, "Bob's Bük [1].m4b")
        self.out = os.path.join(self.dir, "CLEANED_Bob's Bük [1].m4b")
        shutil.copyfile(BOOK, self.book)
        self.before = sha(self.book)

    def tearDown(self):
        """Every test: original untouched, nothing temporary left behind."""
        if os.path.exists(self.book):
            self.assertEqual(sha(self.book), self.before, "original was modified")
        self.assertEqual(os.listdir(self.temp), [])
        self.assertEqual([n for n in os.listdir(self.dir) if n.startswith("~")], [])

    def run_book(self, path=None, runner=None, progress=None, **options):
        return core.process_book(path or self.book, core.Options(temp_dir=self.temp, **options),
                                 TOOLS, runner, progress=progress)

    def assertPass(self, r):
        self.assertEqual((r.status, r.issues), ("PASS", []))

    def existing_output(self):
        with open(self.out, "wb") as f:
            f.write(b"earlier good output")

    def assertExistingUntouched(self):
        with open(self.out, "rb") as f:
            self.assertEqual(f.read(), b"earlier good output")


class ProcessTests(BookCase):
    def check_output(self, r, tolerance):
        self.assertPass(r)
        a = core.probe(self.book, TOOLS, core.Runner())
        b = core.probe(self.out, TOOLS, core.Runner())
        self.assertEqual([c.title for c in a.chapters], [c.title for c in b.chapters])
        self.assertEqual(len(b.chapters), CHAPTERS)
        self.assertTrue(b.has_cover)
        for tag in ("title", "artist", "album", "composer", "comment", "description"):
            self.assertEqual(a.tags[tag], b.tags[tag], tag)
        self.assertLessEqual(abs(r.runtime_after - r.runtime_before), tolerance)
        # The right audio is under each chapter, not just the right labels.
        for i in range(CHAPTERS):
            at = i * CHAPTER_SECONDS + 10
            self.assertAlmostEqual(pitch(self.out, at), 300 + 100 * i, delta=3)

    def test_single_stream(self):
        r = self.run_book()
        self.check_output(r, core.RUNTIME_TOLERANCE_SINGLE)
        self.assertEqual(r.chunks, 1)
        self.assertAlmostEqual(r.loudness_after, -16.5, delta=1.0)

    def test_multicore(self):
        with mock.patch.object(core, "MIN_CHUNK_SECONDS", 15):
            r = self.run_book(multicore=True)
        self.assertEqual(r.chunks, 8)
        self.check_output(r, core.RUNTIME_TOLERANCE_MULTI)
        self.assertAlmostEqual(r.loudness_after, -16.5, delta=1.0)
        print("\n    multi-core: 8 parts, runtime difference %.3fs" %
              (r.runtime_after - r.runtime_before))

    def test_running_twice_does_not_stack_gain(self):
        first = self.run_book(volume_mode="fixed", volume_db=4)
        second = self.run_book(volume_mode="fixed", volume_db=4)
        self.assertPass(first)
        self.assertPass(second)
        self.assertAlmostEqual(first.loudness_after, second.loudness_after, delta=0.11)

    def test_hum_is_removed_and_voice_kept(self):
        os.remove(self.book)
        ff("-f", "lavfi", "-i", "aevalsrc='0.05*sin(2*PI*180*t)+0.1*sin(2*PI*1000*t)':s=44100:d=12",
           "-b:a", "96k", self.book)
        self.before = sha(self.book)
        self.assertPass(self.run_book(hum_on=True, highpass_on=False, lowmid_on=False,
                                      denoise_on=False, volume_mode="off"))

        def level(path, f):
            err = subprocess.run([TOOLS.ffmpeg, "-ss", "4", "-i", path, "-t", "5", "-af",
                                  "bandpass=f=%d:t=q:w=20,volumedetect" % f, "-f", "null", "-"],
                                 capture_output=True, text=True).stderr
            return float(err.split("mean_volume:")[1].split()[0])
        self.assertLess(level(self.out, 180), level(self.book, 180) - 15)
        self.assertAlmostEqual(level(self.out, 1000), level(self.book, 1000), delta=0.5)

    def test_buzz_goes_in_the_gaps_and_voice_stays(self):
        """Voice for 5 s, then 5 s of gap. Buzz at 3600 Hz throughout; the voice also uses 3600 Hz."""
        def level(path, at):
            err = subprocess.run([TOOLS.ffmpeg, "-ss", str(at), "-t", "3", "-i", path, "-af",
                                  "bandpass=f=3600:t=q:w=20,volumedetect", "-f", "null", "-"],
                                 capture_output=True, text=True).stderr
            return float(err.split("mean_volume:")[1].split()[0])
        for rate, scale in ((44100, 1.0), (22050, 0.3)):      # also a much quieter book
            os.remove(self.book)
            ff("-f", "lavfi", "-i", "aevalsrc='%g*(0.0006*sin(2*PI*3600*t)+gt(mod(t,10),5)*"
               "(0.15*sin(2*PI*500*t)+0.03*sin(2*PI*3600*t)))':s=%d:d=40" % (scale, rate),
               "-b:a", "96k", self.book)
            self.before = sha(self.book)
            self.assertPass(self.run_book(buzz_on=True, highpass_on=False, lowmid_on=False,
                                          denoise_on=False, volume_mode="off"))
            self.assertLess(level(self.out, 21), level(self.book, 21) - 12)
            self.assertAlmostEqual(level(self.out, 26), level(self.book, 26), delta=0.5)

    def test_even_out_narrows_the_gap(self):
        os.remove(self.book)
        ff("-f", "lavfi", "-i", "aevalsrc='(0.03+0.27*gt(mod(t,20),10))*sin(2*PI*500*t)':s=44100:d=40",
           "-b:a", "96k", self.book)
        self.before = sha(self.book)

        def gap(path):
            loud, quiet = (core.measure_loudness([(p, 6)], 6, TOOLS, core.Runner()) for p in (
                self.piece(path, 33), self.piece(path, 23)))
            return loud - quiet
        first = gap(self.book)
        self.assertPass(self.run_book(leveler_on=True))
        self.assertAlmostEqual(first, 20, delta=1)
        self.assertLess(gap(self.out), first / 2)

    def piece(self, path, at):
        out = os.path.join(self.root, "piece%d.wav" % at)
        ff("-ss", str(at), "-t", "6", "-i", path, "-map", "0:a:0", out)
        return out

    def test_volume_only_and_off(self):
        clean_off = dict(highpass_on=False, lowmid_on=False, denoise_on=False)
        r = self.run_book(volume_mode="fixed", volume_db=5, **clean_off)
        self.assertPass(r)
        self.assertAlmostEqual(r.loudness_after - r.loudness_before, 5, delta=0.3)
        r = self.run_book(volume_mode="off", **clean_off)
        self.assertEqual(r.status, "FAIL")
        self.assertIn("nothing to do", r.issues[0])

    def test_bitrate_not_above_source(self):
        r = self.run_book(bitrate_kbps=128)
        self.assertPass(r)
        self.assertTrue(any("source is only" in w for w in r.warnings))
        self.assertLess(r.size_after, r.size_before * 1.25)

    def test_many_chapters_no_cover(self):
        os.remove(self.book)
        make_book(self.book, chapters=300, seconds=2, cover=False, work=self.root)
        self.before = sha(self.book)
        r = self.run_book()
        self.assertPass(r)
        out = core.probe(self.out, TOOLS, core.Runner())
        self.assertEqual(len(out.chapters), 300)
        self.assertFalse(out.has_cover)

    def test_no_chapters(self):
        os.remove(self.book)
        ff("-i", BOOK, "-map", "0:a", "-c", "copy", "-map_chapters", "-1", self.book)
        self.before = sha(self.book)
        self.assertPass(self.run_book(multicore=True))

    def test_output_folder(self):
        other = os.path.join(self.root, "other")
        os.mkdir(other)
        r = self.run_book(output_dir=other)
        self.assertPass(r)
        self.assertEqual(os.listdir(other), [os.path.basename(self.out)])
        self.assertFalse(os.path.exists(self.out))

    def test_every_tag_survives_byte_for_byte(self):
        """Includes a custom tag that ffmpeg itself does not copy."""
        def atom(name, body):
            return (len(body) + 8).to_bytes(4, "big") + name + body
        custom = atom(b"----", atom(b"mean", b"\0" * 4 + b"com.apple.iTunes")
                      + atom(b"name", b"\0" * 4 + b"ASIN")
                      + atom(b"data", b"\0\0\0\1\0\0\0\0" + "B00é".encode()))
        block = core.read_tag_block(self.book)
        block = atom(b"ilst", block[8:] + custom)
        core.write_tag_block(self.book, block)
        self.before = sha(self.book)
        for multicore in (False, True):
            with mock.patch.object(core, "MIN_CHUNK_SECONDS", 15):
                self.assertPass(self.run_book(multicore=multicore))
            self.assertEqual(core.read_tag_block(self.out), block)

    def test_missing_tags_are_not_invented(self):
        os.remove(self.book)
        ff("-i", BOOK, "-map", "0:a", "-c", "copy", "-metadata", "title=", "-metadata", "comment=",
           self.book)
        self.before = sha(self.book)
        self.assertPass(self.run_book())
        self.assertNotIn("title", core.probe(self.out, TOOLS, core.Runner()).tags)

    def test_already_done(self):
        def done():
            return core.already_done(self.book, core.Options(), TOOLS, core.Runner())
        self.assertFalse(done())
        self.existing_output()          # exists, but is not a book
        self.assertFalse(done())
        ff("-i", BOOK, "-map", "0:a", "-c", "copy", "-t", "100", self.out)
        self.assertFalse(done())
        self.assertPass(self.run_book())
        self.assertTrue(done())


class JoinTests(BookCase):
    def make_folder(self, count=12, where=None, **tags):
        """MP3s with their own pitch, odd lengths, and mixed sample rates and channels."""
        where = where or os.path.join(self.dir, "My Book [1]")
        os.makedirs(where, exist_ok=True)
        for i in range(count):
            ff("-f", "lavfi", "-i", "sine=f=%d:r=%d:d=%.2f" % (300 + 50 * i, 22050 if i % 3 else 44100,
                                                            7.31 + i * 0.37),
               "-ac", str(1 + i % 2), "-b:a", "64k", "-metadata", "album=Älbum; #1 = “x”",
               "-metadata", "artist=Ann O'Author", "-metadata", "title=" + tags.get("title", "Té %d" % i),
               os.path.join(where, "Part %d.mp3" % (i + 1)))
        return where

    def check(self, folder, count=12):
        out = core.output_path(folder, core.Options())
        info = core.probe(out, TOOLS, core.Runner())
        self.assertEqual(len(info.chapters), count)
        for i, c in enumerate(info.chapters):      # each chapter holds its own file's sound
            self.assertAlmostEqual(pitch(out, c.start + 0.1), 300 + 50 * i, delta=4)
            self.assertAlmostEqual(pitch(out, c.end - 1.2), 300 + 50 * i, delta=4)
        return info

    def test_mp3_folder_becomes_one_book(self):
        folder = self.make_folder()
        jpg = os.path.join(folder, "cover.jpg")
        ff("-f", "lavfi", "-i", "color=red:s=300x300", "-frames:v", "1", "-update", "1", jpg)
        before = {n: sha(os.path.join(folder, n)) for n in os.listdir(folder)}
        self.assertEqual(core.collect_books([folder]), [folder])
        self.assertEqual(core.collect_books([os.path.join(folder, "Part 1.mp3")]), [folder])
        r = self.run_book(folder, multicore=True)
        self.assertPass(r)
        self.assertEqual(os.path.dirname(r.output), folder)
        info = self.check(folder)
        self.assertEqual([c.title for c in info.chapters], ["Té %d" % i for i in range(12)])
        self.assertEqual((info.tags["title"], info.tags["artist"]), ("Älbum; #1 = “x”", "Ann O'Author"))
        self.assertTrue(info.has_cover)
        self.assertAlmostEqual(r.loudness_after, -16.5, delta=1.5)
        self.assertEqual({n: sha(os.path.join(folder, n)) for n in before}, before)
        self.assertEqual(len(os.listdir(folder)), len(before) + 1)
        self.assertTrue(core.already_done(folder, core.Options(), TOOLS, core.Runner()))
        self.assertEqual(core.collect_books([folder]), [folder])      # the result is not picked up

    def test_long_mp3_is_cut_up_for_more_cores(self):
        folder = os.path.join(self.dir, "Long")
        os.mkdir(folder)
        mp3 = os.path.join(folder, "Whole Book.mp3")
        # A rising tone with short pauses: any sound lost, doubled or moved at a join shows up.
        ff("-f", "lavfi", "-i", "aevalsrc='0.2*sin(2*PI*(300*t+2*t*t))*gt(mod(t,7),0.6)':s=44100:d=200", "-b:a", "64k",
           "-metadata", "title=Long One", mp3)
        before = sha(mp3)
        chapters = [(0, "A"), (63, "B"), (130.5, "C")]
        with mock.patch.object(core, "MIN_PIECE_SECONDS", 20):
            self.assertEqual(core.plan_pieces([(mp3, 200)], 4), [4])
            self.assertEqual(core.plan_pieces([(mp3, 150), (mp3, 50)], 4), [3, 1])
            self.assertEqual(core.plan_pieces([(mp3, 10)] * 9, 4), [1] * 9)
            r = core.process_book(mp3, core.Options(multicore=True, jobs=4, denoise_on=False), TOOLS, chapters=chapters,
                                  details={"artist": "Ann", "year": "1999"})
        self.assertPass(r)
        self.assertEqual(r.chunks, 4)
        for at in (5, 46.5, 52, 95.5, 101.5, 145, 150.5, 195):     # both sides of each join, not in a pause
            self.assertAlmostEqual(pitch(r.output, at - 0.5), 300 + 4 * at, delta=8)
        info = core.probe(r.output, TOOLS, core.Runner())
        self.assertEqual([(round(c.start, 1), c.title) for c in info.chapters], chapters)
        self.assertEqual((info.tags["title"], info.tags["artist"], info.tags["date"]), ("Long One", "Ann", "1999"))
        self.assertEqual(sha(mp3), before)
        self.assertEqual(sorted(os.listdir(folder)), ["CLEANED_Whole Book.m4b", "Whole Book.mp3"])
        self.assertEqual(core.set_details(mp3, {"title": "x"}, TOOLS).status, "FAIL")      # never an original

    def test_disc_folders_and_repeated_titles(self):
        folder = os.path.join(self.dir, "Discs")
        self.make_folder(2, os.path.join(folder, "CD 1"), title="Same")
        self.make_folder(1, os.path.join(folder, "CD 10"), title="Same")
        self.make_folder(1, os.path.join(folder, "CD 2"), title="Same")
        self.assertEqual(core.collect_books([self.dir]), [self.book, folder])
        names = [os.path.basename(os.path.dirname(f)) for f in core.folder_parts(folder)]
        self.assertEqual(names, ["CD 1", "CD 1", "CD 2", "CD 10"])
        r = self.run_book(folder)
        self.assertPass(r)
        info = core.probe(r.output, TOOLS, core.Runner())
        self.assertEqual(info.chapters[1].title, "Part 2")

    def test_single_mp3_with_cover_inside(self):
        folder = self.make_folder(1)
        jpg = os.path.join(self.root, "c.jpg")
        mp3 = os.path.join(folder, "Whole Book.mp3")
        ff("-f", "lavfi", "-i", "color=red:s=300x300", "-frames:v", "1", "-update", "1", jpg)
        ff("-i", os.path.join(folder, "Part 1.mp3"), "-i", jpg, "-map", "0:a", "-map", "1:v",
           "-c", "copy", "-disposition:v", "attached_pic", mp3)
        os.remove(os.path.join(folder, "Part 1.mp3"))
        r = self.run_book(mp3)
        self.assertPass(r)
        self.assertEqual(os.path.basename(r.output), "CLEANED_Whole Book.m4b")
        self.assertTrue(core.probe(r.output, TOOLS, core.Runner()).has_cover)

    def test_broken_mp3_fails_whole_book(self):
        folder = self.make_folder(3)
        with open(os.path.join(folder, "Part 2.mp3"), "wb") as f:
            f.write(b"junk" * 5000)
        r = self.run_book(folder)
        self.assertEqual(r.status, "FAIL")
        self.assertEqual(len(os.listdir(folder)), 3)

    def test_m4a(self):
        m4a = os.path.join(self.dir, "Other.m4a")
        shutil.copyfile(BOOK, m4a)
        r = self.run_book(m4a)
        self.assertPass(r)
        self.assertEqual(os.path.basename(r.output), "CLEANED_Other.m4b")
        self.assertEqual(core.read_tag_block(r.output), core.read_tag_block(m4a))

    def test_preview_of_a_later_file(self):
        folder = self.make_folder(4)
        core.make_preview(folder, core.Options(temp_dir=self.temp), 17, 5, self.root, TOOLS, core.Runner())
        self.assertAlmostEqual(pitch(os.path.join(self.root, "after.wav"), 2), 400, delta=4)


class RefuseTests(BookCase):
    def test_cleaned_input_refused(self):
        os.rename(self.book, self.out)
        before = sha(self.out)
        r = self.run_book(self.out)
        self.assertEqual(r.status, "FAIL")
        self.assertIn("already cleaned", r.issues[0])
        r = self.run_book(self.book)
        self.assertEqual(r.status, "FAIL")
        self.assertIn("original", r.issues[0])
        self.assertEqual(sha(self.out), before)

    def test_folder_scan_skips_our_files(self):
        self.existing_output()
        open(os.path.join(self.dir, "notes.txt"), "w").close()
        self.assertEqual(core.collect_books([self.dir, self.book]), [self.book])
        alone = os.path.join(self.dir, "Alone")
        os.mkdir(alone)
        single = os.path.join(alone, "Real name.mp3")
        open(single, "wb").close()
        self.assertEqual(core.collect_books([alone]), [single])     # not named after the folder
        cleaned = os.path.join(alone, "CLEANED_Real name.m4b")
        self.assertEqual(core.original_of(cleaned), single)
        self.assertEqual(core.add_chapters(single, [(0, "x")], TOOLS).status, "FAIL")   # never an original

    def test_disk_full(self):
        self.existing_output()
        with mock.patch.object(core.shutil, "disk_usage", return_value=mock.Mock(free=1000)):
            r = self.run_book()
        self.assertEqual(r.status, "FAIL")
        self.assertIn("disk space", r.issues[0])
        self.assertExistingUntouched()

    def test_not_an_audiobook(self):
        os.remove(self.book)
        with open(self.book, "wb") as f:
            f.write(b"garbage" * 1000)
        self.before = sha(self.book)
        self.assertEqual(self.run_book().status, "FAIL")
        self.assertFalse(os.path.exists(self.out))


class FailureTests(BookCase):
    def test_tag_failure_keeps_existing_output(self):
        self.existing_output()
        with mock.patch.object(core, "copy_metadata", side_effect=core.CleanerError("boom")):
            r = self.run_book()
        self.assertEqual((r.status, r.issues), ("FAIL", ["boom"]))
        self.assertExistingUntouched()

    def test_missing_tags_fail_verification(self):
        self.existing_output()
        with mock.patch.object(core, "copy_metadata"), \
                mock.patch.object(core, "metadata_args", return_value=[
                    "-map_metadata", "-1", "-map_chapters", "-1"]):
            r = self.run_book()
        self.assertEqual(r.status, "FAIL")
        text = " ".join(r.issues)
        for word in ("Chapter count", "Cover", "Title", "Artist", "Album"):
            self.assertIn(word, text)
        self.assertExistingUntouched()

    def test_short_audio_fails_even_with_right_chapters(self):
        """The old draft's blind spot: good labels on wrong-length audio."""
        self.existing_output()
        real = core.encode_single

        def short(info, filters, *rest):
            return real(info, filters + ",atrim=end=157", *rest)
        with mock.patch.object(core, "encode_single", short):
            r = self.run_book()
        self.assertEqual(r.status, "FAIL")
        self.assertTrue(any("Runtime differs" in i for i in r.issues), r.issues)
        self.assertFalse(any("Chapter count" in i for i in r.issues), r.issues)
        self.assertExistingUntouched()

    def test_damaged_audio_fails(self):
        self.assertPass(self.run_book())
        with open(self.out, "rb") as f:
            data = bytearray(f.read())
        # Overwrite a stretch in the middle of the audio data.
        at = data.find(b"mdat") + 400000
        data[at:at + 3000] = os.urandom(3000)
        with open(self.out, "wb") as f:
            f.write(data)
        info = core.probe(self.book, TOOLS, core.Runner())
        issues, _ = core.verify(info, self.out, 0.5, TOOLS, core.Runner())
        self.assertTrue(any("decode error" in i for i in issues), issues)

    def test_failed_part_stops_the_rest(self):
        self.existing_output()
        with mock.patch.object(core, "MIN_CHUNK_SECONDS", 15), \
                mock.patch.object(core, "clean_filters", return_value="nosuchfilter"):
            r = self.run_book(multicore=True, volume_mode="fixed", volume_db=1)
        self.assertEqual(r.status, "FAIL")
        self.assertIn("nosuchfilter", r.issues[0])
        self.assertExistingUntouched()

    def test_output_open_in_another_program(self):
        self.existing_output()
        with open(self.out, "rb"):
            r = self.run_book()
        self.assertEqual(r.status, "FAIL")
        self.assertIn("Close any player", r.issues[0])
        self.assertExistingUntouched()


class CancelTests(BookCase):
    def cancel_during(self, **options):
        self.existing_output()
        # A process we did not start through the runner must survive the cancel.
        bystander = subprocess.Popen(
            [TOOLS.ffmpeg, "-v", "quiet", "-re", "-f", "lavfi", "-i", "anullsrc", "-f", "null", "-"],
            stdin=subprocess.DEVNULL)
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        runner = core.Runner()
        started, seen = [], threading.Event()
        real = subprocess.Popen

        def spy(*a, **k):
            started.append(real(*a, **k))
            return started[-1]

        def progress(fraction, text):
            if text == "Encoding" and not seen.is_set():
                seen.set()
                threading.Thread(target=runner.cancel).start()
        slow = "%s,arealtime=speed=4" % core.clean_filters(core.Options())
        with mock.patch.object(core, "MIN_CHUNK_SECONDS", 15), \
                mock.patch.object(core, "clean_filters", return_value=slow), \
                mock.patch.object(core.subprocess, "Popen", spy):
            t = time.monotonic()
            r = self.run_book(runner=runner, progress=progress, volume_mode="fixed", volume_db=1,
                              **options)
        self.assertTrue(seen.is_set())
        self.assertEqual(r.status, "CANCELLED")
        self.assertLess(time.monotonic() - t, 30)
        self.assertTrue(all(p.poll() is not None for p in started))
        self.assertIsNone(bystander.poll())
        self.assertExistingUntouched()

    def test_cancel_single(self):
        self.cancel_during()

    def test_cancel_multicore(self):
        self.cancel_during(multicore=True)



class RepairTests(BookCase):
    def test_repair_restores_metadata_without_reencoding(self):
        ff("-i", BOOK, "-map", "0:a", "-c", "copy", "-map_metadata", "-1", "-map_chapters", "-1",
           self.out)
        before = audio_md5(self.out)
        r = self.run_book(repair_only=True)
        self.assertPass(r)
        self.assertEqual(audio_md5(self.out), before)
        out = core.probe(self.out, TOOLS, core.Runner())
        self.assertEqual(len(out.chapters), CHAPTERS)
        self.assertTrue(out.has_cover)

    def test_repair_refuses_wrong_audio(self):
        ff("-i", BOOK, "-map", "0:a", "-c", "copy", "-t", "100", self.out)
        before = sha(self.out)
        r = self.run_book(repair_only=True)
        self.assertEqual(r.status, "FAIL")
        self.assertTrue(any("Runtime differs" in i for i in r.issues))
        self.assertEqual(sha(self.out), before)

    def test_repair_needs_cleaned_file(self):
        r = self.run_book(repair_only=True)
        self.assertEqual(r.status, "FAIL")
        self.assertIn("existing cleaned file", r.issues[0])


class PreviewTests(BookCase):
    def test_preview_matches_spot_and_gain(self):
        cache = {}
        o = core.Options(temp_dir=self.temp)
        dest = os.path.join(self.root, "preview")
        os.mkdir(dest)
        n = core.make_preview(self.book, o, 65, 10, dest, TOOLS, core.Runner(), cache)
        self.assertEqual(len(cache), 1)
        self.assertGreater(n["gain"], 3)
        self.assertGreater(n["after"], n["before"] + 3)
        paths = [os.path.join(dest, x) for x in ("before.wav", "after.wav", "matched.wav")]
        self.assertAlmostEqual(core.measure_loudness(paths[2], 10, TOOLS, core.Runner()),
                               n["before"], delta=0.3)
        for path in paths:
            self.assertAlmostEqual(core.probe(path, TOOLS, core.Runner()).duration, 10, delta=0.1)
            self.assertAlmostEqual(pitch(path, 5), 600, delta=3)   # chapter 4's pitch
        self.assertEqual(sorted(os.listdir(dest)), ["after.wav", "before.wav", "matched.wav"])
        real = core.measure_loudness

        def not_the_book(path, *rest):
            self.assertNotEqual(path, self.book, "measured the whole book again")
            return real(path, *rest)
        with mock.patch.object(core, "measure_loudness", not_the_book):
            core.make_preview(self.book, o, 999, 10, dest, TOOLS, core.Runner(), cache)


class ClashTests(unittest.TestCase):
    def test_same_name_from_two_folders(self):
        books = [r"C:\a\Book.m4b", r"C:\b\book.m4b", r"C:\b\Other.m4b"]
        self.assertEqual(core.output_clashes(books, core.Options()), [])
        self.assertEqual(core.output_clashes(books, core.Options(output_dir=r"C:\out")), [books[1]])


class CliTests(BookCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(ROOT, "cli.py"), *args],
                              capture_output=True, encoding="utf-8",
                              env=dict(os.environ, LOCALAPPDATA=self.root))   # not the user's FFmpeg

    def test_check_tools(self):
        done = self.cli("--check-tools")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(os.path.join(ROOT, "tools", "ffmpeg.exe"), done.stdout)

    def test_folder_run(self):
        done = self.cli(self.dir, "--temp-dir", self.temp)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("PASS: 1   FAIL: 0", done.stdout)
        self.assertTrue(os.path.exists(self.out))

    def test_failure_exit_code(self):
        done = self.cli(self.book, "--repair", "--temp-dir", self.temp)
        self.assertEqual(done.returncode, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
