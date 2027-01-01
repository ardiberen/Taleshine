"""Finding, pasting and applying chapter lists. Speech recognition itself is faked."""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.dirname(os.path.abspath(__file__))]
import chapters  # noqa: E402
import core  # noqa: E402
import test_core  # noqa: E402

LIST = [(0, "Opening é"), (33.5, "One: “The” Start; #1"), (71.25, "Two = 2"), (120, "Three")]


def setUpModule():
    test_core.setUpModule()


def tearDownModule():
    test_core.tearDownModule()


class TextTests(unittest.TestCase):
    def test_pasted_lists(self):
        for text in ("0:00 Intro\n12:30 Chapter 1\n1:02:03 Chapter 2 - The End",
                     "1. Intro - 0:00:00\n\nChapter 1 (12:30)\nChapter 2 - The End   1:02:03",
                     "Chapter 2 - The End | 01:02:03.000\nChapter 1 | 00:12:30\nIntro | 00:00:00"):
            found = chapters.parse_list(text)
            self.assertEqual([f.start for f in found], [0, 750, 3723], text)
            self.assertEqual([f.title for f in found][1:], ["Chapter 1", "Chapter 2 - The End"], text)
        self.assertEqual([f.title for f in chapters.parse_list("0:00\n5:00")], ["Chapter 1", "Chapter 2"])
        self.assertEqual(chapters.parse_list("0:00 - 5:10 First")[0].title, "First")
        self.assertEqual(chapters.parse_list("no times here"), [])
        self.assertEqual(chapters.parse_time("62:03"), 3723)
        self.assertIsNone(chapters.parse_time("soon"))

    def test_headings(self):
        for text, want in (("Chapter 6 of Feanor", ("chapter", 6)), ("chapter twenty-one. Of Turin", ("chapter", 21)),
                           ("\"20.\" \"This is", ("number", 20)), ("Thirty-eight. How can he", ("number", 38)),
                           ("Part One", ("part", 1)), ("Prologue", ("named", None)),
                           ("One hundred and five. He", ("number", 105)), ("5.", ("number", 5)), ("CHAPTER VII. of THE", ("chapter", 7)),
                           ("Chapter XLIV", ("chapter", 44)), ("Part II", ("part", 2))):
            self.assertEqual(chapters.read_heading(text)[:2], want, text)
        for text in ("2 weeks later, a figure", "20,000 of the creatures", "The End of Part 1", "One of them",
                     "Chapter and verse", "", "Participants came", "I. Said the man", "Chapter Vines"):
            self.assertEqual(chapters.read_heading(text)[0], "", text)

    def test_numbers_must_follow_in_order(self):
        said = [(0, 1, 1), (1, 40, 1), (2, 2, 1), (3, 3, 1), (4, 1, 1), (5, 5, 1), (6, 6, 1)]
        self.assertEqual([n for _, n, _ in chapters._in_order(said)], [1, 2, 3, 5, 6])


class MissingNumberTests(unittest.TestCase):
    """Speech recognition often skips a lone number and starts at the next sentence."""

    def book(self, said):
        """said: (words heard, words heard alone) for each number; every one is followed by its story."""
        pauses, alone, at = [], {}, 10.0
        for words, short in said:
            head = chapters.Pause(at, at + 3.8, 0.6, words)
            pauses += [head, chapters.Pause(at + 4.4, at + 7.1, 30.0, "He walked on.")]
            alone[head.end] = short
            at += 100
        listener = mock.Mock()
        listener.hear = lambda when, seconds: alone[when]
        after = {id(p): q for p, q in zip(pauses, pauses[1:])}
        return pauses, after, listener

    def test_listens_again_to_the_word_alone(self):
        good = [("%d. He" % n, "") for n in range(1, 9)]
        good[3] = ("He walked on.", "Four.")
        good[5] = ("He walked on.", "Sick.")         # misheard, but it has the usual pauses
        pauses, after, listener = self.book(good)
        chain = chapters._fill(chapters._chain(pauses), pauses, after, listener, 2)
        self.assertEqual([n for _, n, _ in chain], list(range(1, 9)))
        self.assertEqual([p.start for p, _, _ in chain], [10 + 100 * i for i in range(8)])

    def test_two_candidates_for_one_number_are_not_guessed(self):
        good = [("%d. He" % n, "") for n in (1, 2, 3, 4)] + [("He", "So.")] * 2 + [("6. He", "")]
        pauses, after, listener = self.book(good)
        chain = chapters._fill(chapters._chain(pauses), pauses, after, listener, 2)
        self.assertEqual([n for _, n, _ in chain], [1, 2, 3, 4, 6])

    def test_numbers_start_again_in_each_part(self):
        said = []
        for part in ("One", "Two", "Three"):
            said += [("Part %s. Name" % part, "")] + [("%d. He" % n, "") for n in (1, 2, 3)]
        pauses, _, _ = self.book(said)
        self.assertEqual([n for _, n, _ in chapters._chain(pauses)], [1, 2, 3] * 3)


class FindTests(test_core.BookCase):
    def test_finds_spoken_numbers(self):
        """Six 'chapters' with long pauses, scene breaks between them, and one number not understood."""
        speech, at, said = [], 0.0, {}
        for n in range(1, 7):
            for pause, words, length in ((3.4, "%d." % n if n != 4 else "For", 1.0), (0.8, "He walked", 9.0),
                                         (2.4, "Later that day", 9.0)):
                at += pause
                said[at] = words
                speech.append("between(t,%.2f,%.2f)" % (at, at + length))
                at += length
        path = os.path.join(self.dir, "talk.mp3")
        test_core.ff("-f", "lavfi", "-i", "aevalsrc='0.1*sin(2*PI*300*t)*(%s)':s=22050:d=%.2f"
                     % ("+".join(speech), at), "-b:a", "48k", path)

        def hear(_self, when, seconds=7):
            near = min(said, key=lambda t: abs(t - when))
            self.assertLess(abs(near - when), 0.4)
            return said[near]
        info = core.open_book(path, test_core.TOOLS, core.Runner())
        with mock.patch.object(chapters.Listener, "hear", hear):
            found = chapters.find(info, test_core.TOOLS, core.Runner(), os.path.join("x", "model"))
        sure = [f for f in found if f.sure]
        self.assertEqual([f.title for f in sure][:3], ["Chapter 1", "Chapter 2", "Chapter 3"])
        self.assertEqual([f.title for f in sure][-2:], ["Chapter 5", "Chapter 6"])
        starts = [t for t, w in said.items() if w[0].isdigit()]
        for f in sure:
            if f.title.startswith("Chapter"):
                self.assertTrue(any(abs(f.start + 0.5 - t) < 0.3 for t in starts), f)
        self.assertTrue(any(abs(f.start + 0.5 - min(t for t, w in said.items() if w == "For")) < 0.3 for f in found))
        self.assertGreater(len(chapters.find(info, test_core.TOOLS, core.Runner())), 5)     # without speech


class ApplyTests(test_core.BookCase):
    def run_with(self, path, **options):
        return core.process_book(path, core.Options(temp_dir=self.temp, **options), test_core.TOOLS, chapters=LIST)

    def check(self, out, tags=True):
        got = core.probe(out, test_core.TOOLS, core.Runner())
        self.assertEqual([c.title for c in got.chapters], [t for _, t in LIST])
        for c, (start, _) in zip(got.chapters, LIST):
            self.assertAlmostEqual(c.start, start, delta=0.01)
        self.assertEqual(got.has_cover, tags)
        if tags:
            self.assertEqual(core.read_tag_block(out), core.read_tag_block(self.book))

    def test_single_and_multi(self):
        for multi in (False, True):
            r = self.run_with(self.book, multicore=multi, jobs=3)
            self.assertPass(r)
            self.check(self.out)

    def test_added_to_a_finished_book_without_encoding(self):
        self.assertPass(self.run_book())
        sound = test_core.audio_md5(self.out)
        o = core.Options()
        done = lambda c: core.already_done(self.book, o, test_core.TOOLS, core.Runner(), c)  # noqa: E731
        self.assertEqual((done(None), done(LIST)), (True, "chapters"))
        self.assertPass(self.run_with(self.book, repair_only=True))
        self.check(self.out)
        self.assertEqual(test_core.audio_md5(self.out), sound)
        self.assertIs(done(LIST), True)

    def test_one_big_mp3(self):
        path = os.path.join(self.dir, "Big.mp3")
        test_core.ff("-i", self.book, "-map", "0:a", "-map_metadata", "-1", "-map_chapters", "-1",
                     "-ac", "1", "-b:a", "48k", path)
        out = os.path.join(self.dir, "CLEANED_Big.m4b")
        self.assertPass(self.run_with(path))
        self.check(out, tags=False)
        os.remove(out)
        self.assertPass(self.run_book(path))
        sound = test_core.audio_md5(out)
        self.assertPass(self.run_with(path, repair_only=True))
        self.check(out, tags=False)
        self.assertEqual(test_core.audio_md5(out), sound)

    def test_very_long_mp3_with_cover(self):
        """A cover copied straight from an MP3 made chapter times overflow after about 6.6 hours."""
        path = os.path.join(self.dir, "Long.mp3")
        jpg = os.path.join(self.root, "in.jpg")
        test_core.ff("-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", "-update", "1", jpg)
        test_core.ff("-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono:d=27000", "-i", jpg, "-map", "0:a", "-map", "1:v",
                     "-b:a", "8k", "-c:v", "copy", "-disposition:v", "attached_pic", path)
        info = core.open_book(path, test_core.TOOLS, core.Runner())
        self.assertTrue(info.has_cover)
        core.set_chapters(info, [(0, "A"), (16, "B"), (25000, "C"), (26000, "D")])
        out = os.path.join(self.root, "out.m4b")
        work = os.path.join(self.root, "parts")
        os.mkdir(work)
        core.encode_joined(info, "anull", 16000, out, 1, work, test_core.TOOLS, core.Runner(), lambda f: None)
        again = os.path.join(self.root, "again.m4b")
        core.rewrite_chapters(out, info.chapters, again, work, test_core.TOOLS, core.Runner())
        for made in (out, again):
            got = core.probe(made, test_core.TOOLS, core.Runner())
            self.assertEqual([round(c.start) for c in got.chapters], [0, 16, 25000, 26000])
            self.assertTrue(got.has_cover)

    def test_bad_lists(self):
        r = core.process_book(self.book, core.Options(temp_dir=self.temp), test_core.TOOLS,
                              chapters=[(5000, "Too late")])
        self.assertEqual(r.status, "FAIL")
        self.assertFalse(os.path.exists(self.out))
        info = core.probe(self.book, test_core.TOOLS, core.Runner())
        core.set_chapters(info, [(50, "B"), (50.01, "Same spot"), (9, "A"), (999, "Late")])
        self.assertEqual([(c.start, c.end, c.title) for c in info.chapters],
                         [(0.0, 9.0, "Opening"), (9.0, 50.0, "A"), (50.0, info.chapters[-1].end, "B")])


if __name__ == "__main__":
    unittest.main()
