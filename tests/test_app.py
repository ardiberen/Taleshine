"""Drives the real window. Settings go to a temporary folder, never the user's own."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.dirname(os.path.abspath(__file__))]
import chapters as finder  # noqa: E402
import core  # noqa: E402
import settings as store  # noqa: E402
import test_core  # noqa: E402
import updater  # noqa: E402


class SettingsFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="abtest_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patch = mock.patch.dict(os.environ, APPDATA=self.dir, LOCALAPPDATA=self.dir)
        patch.start()
        self.addCleanup(patch.stop)
        self.file = os.path.join(store.app_dir(), "settings.json")

    def test_round_trip_and_repair_not_kept(self):
        s = store.load()
        s["options"].update(target_lufs=-18.0, repair_only=True)
        s["presets"]["Mine é"] = dict(store.BUILTIN_PRESETS["Clean only"])
        store.save(s)
        t = store.load()
        self.assertEqual(t["options"]["target_lufs"], -18.0)
        self.assertFalse(t["options"]["repair_only"])
        self.assertIn("Mine é", t["presets"])

    def test_bad_values_fall_back(self):
        with open(self.file, "w", encoding="utf-8") as f:
            json.dump({"options": {"jobs": "lots", "volume_mode": "loud", "junk": 1}, "presets": 5}, f)
        s = store.load()
        self.assertEqual(s["options"]["jobs"], store.DEFAULTS["options"]["jobs"])
        self.assertEqual(s["options"]["volume_mode"], "auto")
        self.assertEqual(s["presets"], {})
        store.options_from(s)

    def test_unreadable_file_is_kept(self):
        with open(self.file, "w") as f:
            f.write("{broken")
        self.assertEqual(store.load()["options"], store.DEFAULTS["options"])
        self.assertTrue(os.path.exists(self.file + ".bad"))


def app_messagebox():
    import app
    return app.messagebox


def app_ui():
    import app
    return app.ui


def app_ctk():
    import app
    return app.ctk


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_core.setUpModule()
        cls.addClassCleanup(test_core.tearDownModule)

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="abtest_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patch = mock.patch.dict(os.environ, APPDATA=self.dir, LOCALAPPDATA=self.dir)
        patch.start()
        self.addCleanup(patch.stop)
        self.books = os.path.join(self.dir, "Bob's [books] é")
        os.mkdir(self.books)
        self.book = os.path.join(self.books, "One.m4b")
        shutil.copyfile(test_core.BOOK, self.book)
        import app
        # No test may reach the internet by itself.
        net = mock.patch.object(app.updater, "_open", side_effect=OSError("offline"))
        net.start()
        self.addCleanup(net.stop)
        self.app = app.App()
        self.addCleanup(self.close)
        self.wait(lambda: self.app.tools)

    def add(self, *paths):
        self.app.add_paths(paths)
        self.wait(lambda: all(b.checked for b in self.app.books))

    def close(self):
        folder = self.app.preview_dir
        self.app._on_close()
        end = time.monotonic() + 20
        while os.path.exists(folder) and time.monotonic() < end:
            self.app.update()
            time.sleep(0.01)
        self.assertFalse(os.path.exists(folder))

    def wait(self, ready, seconds=60):
        end = time.monotonic() + seconds
        while not ready():
            self.assertLess(time.monotonic(), end, "timed out")
            self.app.update()
            time.sleep(0.01)

    def test_run_results_and_rerun(self):
        a = self.app
        with open(os.path.join(self.books, "CLEANED_Old.m4b"), "wb") as f:
            f.write(b"x")
        self.add(self.books, self.book)
        self.assertEqual([b.path for b in a.books], [self.book])
        a.start()
        self.assertTrue(a.busy())
        self.wait(lambda: not a.busy())
        self.assertEqual(a.books[0].status, "PASS", a.log_box.get("1.0", "end"))
        self.assertTrue(os.path.exists(os.path.join(self.books, "CLEANED_One.m4b")))
        self.assertEqual(store.load_history()[0]["status"], "PASS")
        logs = os.listdir(os.path.join(store.app_dir(), "logs"))
        self.assertEqual(len(logs), 1)
        self.assertIn("quiet", a.books[0].detail.cget("text"))
        # A second run skips the finished book, and redoes it with the box unticked.
        a.start()
        self.wait(lambda: not a.busy())
        self.assertEqual(a.books[0].status, "SKIPPED")
        a.v_skip.set(False)
        a.start()
        self.wait(lambda: not a.busy())
        self.assertEqual(a.books[0].status, "PASS")
        for page in a.pages:
            a.show_page(page)
            a.update()

    def test_cancel(self):
        a = self.app
        self.add(self.book)
        slow = core.clean_filters(core.Options()) + ",arealtime=speed=4"
        with mock.patch.object(core, "clean_filters", return_value=slow):
            a.apply_preset("Clean only")
            a.start()
            self.wait(lambda: "Encoding" in a.status_lbl.cget("text"))
            a.cancel()
            self.wait(lambda: not a.busy())
        self.assertEqual(a.books[0].status, "CANCELLED")
        self.assertEqual(os.listdir(self.books), ["One.m4b"])
        self.assertEqual(a.history, [])

    def test_preview(self):
        a = self.app
        a.add_paths([self.book])
        a.show_page("preview")
        self.wait(lambda: a.preview_length)
        a.make_preview()
        self.wait(lambda: not a.busy())
        self.assertEqual(a.btn_after.cget("state"), "normal", a.preview_lbl.cget("text"))
        self.assertEqual(sorted(os.listdir(a.preview_dir)), ["after.wav", "before.wav", "matched.wav"])
        with mock.patch("winsound.PlaySound") as play:
            a.play("before")
            a.sound_began -= 12         # as if 12 seconds had played
            a.v_match.set(True)
            a.play("after")
            self.assertAlmostEqual(a.sound_from, 12, delta=0.5)
            length = core.probe(play.call_args[0][0], a.tools, core.Runner()).duration
            self.assertAlmostEqual(length, 18, delta=0.5)

    def pick_chapters_book(self):
        a = self.app
        self.add(self.book)
        a.show_page("chapters")
        self.wait(lambda: a.ch_length)
        return a

    def test_chapters_page(self):
        a = self.pick_chapters_book()
        self.assertEqual(len(a.ch_rows), test_core.CHAPTERS)     # the book's own
        self.assertFalse(a.take_list("nothing useful"))
        self.assertTrue(a.take_list("0:00 Start é\n1:10 Middle\n9:00:00 Too late"))
        self.assertEqual([r["on"].get() for r in a.ch_rows], [True, True, False])
        a._add_chapter_row()
        a.ch_rows[-1]["at"].set("oops")
        a.use_chapters()
        self.assertIn("oops", a.ch_lbl.cget("text"))
        a.ch_rows[-1]["at"].set("2:00")
        a.ch_rows[-1]["title"].set("End")
        a.use_chapters()
        want = [(0.0, "Start é"), (70.0, "Middle"), (120.0, "End")]
        self.assertEqual(list(store.load_chapters().values()), [want])
        self.assertIn("3 chapters chosen", a.books[0].detail.cget("text"))
        out = os.path.join(self.books, "CLEANED_One.m4b")

        def run():
            a.start()
            self.wait(lambda: not a.busy())
            self.assertEqual(a.books[0].status, "PASS", a.log_box.get("1.0", "end"))
            return titles(out)

        def titles(path):
            return [c.title for c in core.probe(path, a.tools, core.Runner()).chapters]
        self.assertEqual(run(), ["Start é", "Middle", "End"])
        # New titles on a finished book go straight into it, even with the skip box unticked.
        a.v_skip.set(False)
        sound = test_core.audio_md5(out)
        a.ch_rows[1]["title"].set("Centre")
        a.use_chapters()
        self.wait(lambda: not a.busy())
        self.assertIn("Done.", a.ch_lbl.cget("text"))
        self.assertEqual(titles(out), ["Start é", "Centre", "End"])
        self.assertEqual(test_core.audio_md5(out), sound)
        self.assertEqual(a.books[0].status, "PASS")
        # Picking the CLEANED_ file itself shows the same list and works too.
        a._pick_chapter_book(out)
        self.wait(lambda: a.ch_length)
        self.assertEqual([r["title"].get() for r in a.ch_rows], ["Start é", "Centre", "End"])
        a.ch_rows[1]["title"].set("Heart")
        a.use_chapters()
        self.wait(lambda: not a.busy())
        self.assertEqual(titles(out), ["Start é", "Heart", "End"])
        self.assertEqual(test_core.audio_md5(out), sound)
        self.assertEqual(len(store.load_chapters()), 1)
        self.assertEqual(a._chosen(self.book)[1][1], "Heart")
        self.assertEqual([b.path for b in a.books], [self.book])
        a._pick_chapter_book(self.book)
        self.wait(lambda: a.ch_length)
        a._own_chapters()
        self.wait(lambda: len(a.ch_rows) == test_core.CHAPTERS)
        self.assertEqual(store.load_chapters(), {})

    def test_find_chapters_and_play(self):
        a = self.pick_chapters_book()
        found = [finder.Found(0, "Chapter 1"), finder.Found(60.25, "Chapter 2"), finder.Found(90, "Maybe", False)]
        with mock.patch.object(updater, "model_path", return_value="model"), \
                mock.patch.object(finder, "has_speech", return_value=True), \
                mock.patch.object(finder, "find", return_value=found):
            a.find_chapters()
            self.wait(lambda: not a.busy())
        self.assertEqual([r["on"].get() for r in a.ch_rows], [True, True, False])
        self.assertEqual(a._row_time(a.ch_rows[1]), 60.25)
        self.assertIn("1 possible", a.ch_lbl.cget("text"))
        with mock.patch("winsound.PlaySound") as play:
            a._play_chapter(a.ch_rows[1])
            self.wait(lambda: play.call_args and play.call_args[0][0])
            self.assertAlmostEqual(core.probe(play.call_args[0][0], a.tools, core.Runner()).duration, 8, delta=0.1)
        with mock.patch.object(app_messagebox(), "askyesnocancel", return_value=None):
            a.find_chapters()                # no speech model yet, and the download was turned down
        self.assertFalse(a.busy())

    def test_start_asks_about_missing_chapters(self):
        import app
        a = self.app
        bare = [os.path.join(self.books, n) for n in ("Bare 1.m4b", "Bare 2.m4b")]
        for path in bare:
            core._run_ffmpeg([a.tools.ffmpeg, "-v", "error", "-i", self.book, "-map", "0:a", "-map_chapters", "-1",
                              "-c", "copy", path], core.Runner(), "test")
        found = [finder.Found(0, "Chapter 1"), finder.Found(60, "Chapter 2")]
        with mock.patch.object(app, "ASK_CHAPTERS_FROM", 60), \
                mock.patch.object(updater, "model_path", return_value="model"), \
                mock.patch.object(finder, "has_speech", return_value=True), \
                mock.patch.object(finder, "find", return_value=found) as find, \
                mock.patch.object(app.messagebox, "askyesnocancel", return_value=None) as ask:
            a.add_paths([self.book, *bare])
            a.start()                      # still looking the books up: it waits, then asks
            self.wait(lambda: ask.called)
            self.assertIn("Bare 2.m4b", ask.call_args[0][1])
            self.assertNotIn("One.m4b", ask.call_args[0][1])
            self.assertFalse(a.busy())     # "Cancel" does nothing
            ask.return_value = True
            a.start()
            for n, button in enumerate(("Use these, next book", "Use these and start")):
                self.wait(lambda: find.call_count == n + 1 and not a.busy() and a.ch_rows)
                self.assertEqual(a.current_page, "chapters")
                self.assertEqual(a.ch_book, bare[n])
                self.assertEqual(a.btn_use.cget("text"), button)
                a.use_chapters()
            self.assertTrue(a.busy())
            self.assertEqual(a.current_page, "run")
            self.wait(lambda: not a.busy())
            self.assertEqual([b.status for b in a.books], ["PASS"] * 3, a.log_box.get("1.0", "end"))
            self.assertEqual(ask.call_count, 2)
            for path in bare:
                out = core.probe(core.output_path(path, a.options()), a.tools, core.Runner())
                self.assertEqual([c.title for c in out.chapters], ["Chapter 1", "Chapter 2"])
            # "No" cleans it without chapters, and is not asked again.
            a.clear_books()
            a.chosen.clear()
            self.add(bare[0])
            a.v_skip.set(False)
            ask.return_value = False
            for _ in range(2):
                a.start()
                self.assertTrue(a.busy())
                self.wait(lambda: not a.busy())
            self.assertEqual(ask.call_count, 3)

    def test_every_preset_has_a_tile_and_an_explanation(self):
        a = self.app
        self.assertEqual(set(store.PRESET_TIPS), set(store.BUILTIN_PRESETS))
        a.v["hum_hz"].set("50 Hz")
        for name, want in store.BUILTIN_PRESETS.items():
            a.apply_preset(name)
            self.assertEqual(a.v_preset.get(), name)
            self.assertTrue(store.same_sound(store.preset_from(a.options()), dict(want, hum_hz=50)), name)
            self.assertIn(name, a.summary_lbl.cget("text"))
            lit = [n for n, t in a.preset_tiles.items() if t.cget("border_color") == app_ui().ACCENT]
            self.assertEqual(lit, [name])
        self.assertEqual(a.v["hum_hz"].get(), "50 Hz")       # a country's setting, so presets leave it
        # The slider of a switch that is off changes nothing.
        a.apply_preset("Recommended")
        a.v["buzz_strength"].set(3)
        self.assertEqual(a.v_preset.get(), "Recommended")
        a.v["denoise_nr"].set(9)
        self.assertEqual(a.v_preset.get(), "Custom")
        with mock.patch.object(app_ctk(), "CTkInputDialog") as box:
            box.return_value.get_input.return_value = "Mine é"
            a.save_preset()
        self.assertEqual((a.v_preset.get(), list(a.preset_tiles)[-1]), ("Mine é", "Mine é"))
        with mock.patch.object(app_messagebox(), "askyesno", return_value=True):
            a.delete_preset()
        self.assertNotIn("Mine é", a.preset_tiles)
        self.assertEqual(a.v_preset.get(), "Custom")

    def test_info_marks_show_and_hide(self):
        mark = app_ui().info(self.app, "Some words")
        mark.tip.show()
        self.assertTrue(mark.tip.window.winfo_exists())
        mark.tip.hide()
        self.assertIsNone(mark.tip.window)
        mark.tip.show()
        mark.destroy()
        self.assertIsNone(mark.tip.window)

    def test_details_page(self):
        a = self.app
        self.add(self.book)
        a.show_page("details")
        self.wait(lambda: a.dt_base is not None)
        self.assertEqual(a.v_dt["artist"].get(), "Ann O'Author")
        a.v_dt["title"].set("New “Title” é")
        a.v_dt["series"].set("Saga")
        a.v_dt["part"].set("3")
        picture = os.path.join(self.dir, "new cover.png")
        test_core.ff("-f", "lavfi", "-i", "color=blue:s=900x1600", "-frames:v", "1", "-update", "1", picture)
        a.take_cover(picture)
        os.remove(picture)                   # the app keeps its own copy
        a.save_details()
        self.assertFalse(a.busy())
        self.assertEqual(set(list(store.load_details().values())[0]), {"title", "series", "part", "cover"})
        a.start()
        self.wait(lambda: not a.busy())
        self.assertEqual(a.books[0].status, "PASS", a.log_box.get("1.0", "end"))
        out = os.path.join(self.books, "CLEANED_One.m4b")

        def now():
            return core.read_details(core.probe(out, a.tools, core.Runner()))
        got = now()
        self.assertEqual([got[k] for k in ("title", "artist", "narrator", "series", "part")],
                         ["New “Title” é", "Ann O'Author", "Nar Rator", "Saga", "3"])
        # On a finished book they go straight in, from the original or the CLEANED_ file.
        sound = test_core.audio_md5(out)
        a.v_dt["part"].set("2.5")
        a.save_details()
        self.wait(lambda: not a.busy())
        self.assertIn("Done.", a.dt_lbl.cget("text"))
        self.assertEqual(now()["part"], "2.5")
        a._pick_detail_book(out)
        self.wait(lambda: a.dt_base is not None)
        self.assertEqual(a.v_dt["title"].get(), "New “Title” é")
        a.v_dt["artist"].set("Someone Else")
        a.save_details()
        self.wait(lambda: not a.busy())
        self.assertEqual((now()["artist"], now()["part"]), ("Someone Else", "2.5"))
        self.assertEqual(test_core.audio_md5(out), sound)
        self.assertEqual(a._detail_changes(self.book)["artist"], "Someone Else")
        a.v_dt["title"].set(" ")
        a.save_details()
        self.assertIn("needs a title", a.dt_lbl.cget("text"))

    def test_asks_one_book_or_several(self):
        import app
        a = self.app
        folder = os.path.join(self.dir, "Mixed")
        os.mkdir(folder)
        files = [os.path.join(folder, n) for n in ("Dune.mp3", "Emma.mp3")]
        for f in files:
            test_core.ff("-f", "lavfi", "-i", "sine=d=3", f)
        with mock.patch.object(app.messagebox, "askyesnocancel", return_value=None) as ask:
            a.add_paths([folder])
            self.assertEqual(a.books, [])
            ask.return_value = False
            a.add_paths([files[1]])
            self.assertEqual([b.path for b in a.books], [files[1]])
            a.clear_books()
            a.add_paths([folder])
            self.assertEqual([b.path for b in a.books], files)
            a.clear_books()
            ask.return_value = True
            a.add_paths([files[0]])
            self.assertEqual([b.path for b in a.books], [folder])
            self.assertEqual(ask.call_count, 4)
            a.clear_books()
            for f, n in zip(files, ("01 Start.mp3", "02 End.mp3")):
                os.rename(f, os.path.join(folder, n))
            a.add_paths([folder])            # clearly one book: no question
            self.assertEqual(ask.call_count, 4)

    def test_presets_and_options(self):
        a = self.app
        self.assertEqual(a.v_preset.get(), "Recommended")
        a.apply_preset("Volume only")
        self.assertEqual(core.clean_filters(a.options()), "")
        self.assertEqual(a.v_preset.get(), "Volume only")
        a.apply_preset("Buzzy recording")
        self.assertEqual((a.options().buzz_on, a.options().buzz_strength), (True, 6))
        a.v["buzz_strength"].set(8)
        self.assertEqual(a.options().buzz_strength, 8)
        a.update()
        self.assertEqual(a.v_preset.get(), "Custom")
        a.v["target_lufs"].set(-19)
        self.assertEqual(a.v_preset.get(), "Custom")
        a.v["repair_only"].set(True)
        self.assertIn("Repair only", a.summary_lbl.cget("text"))
        a.v["repair_only"].set(False)
        self.assertNotIn("Repair only", a.summary_lbl.cget("text"))

    def test_update_is_offered_not_installed(self):
        a = self.app
        a._updates_found("", "99.0", "9.1", "")
        self.assertIn("99.0", a.banner_lbl.cget("text"))
        self.assertEqual(a.banner_btn.cget("text"), "Update")
        self.assertEqual(updater.installed_dir(), "")
        a.get_ffmpeg()                      # offline: must fail cleanly and keep working
        self.wait(lambda: not a.busy() and a.tools)
        self.assertEqual(a.banner_btn.cget("text"), "Try again")

    def test_missing_tools_block_start(self):
        a = self.app
        a.add_paths([self.book])
        a._set_tools_dir(self.dir)
        self.wait(lambda: "missing" in a.side_tools.cget("text"))
        self.assertEqual(a.btn_start.cget("state"), "disabled")


if __name__ == "__main__":
    unittest.main()
