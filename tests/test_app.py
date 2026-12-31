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
        a.add_paths([self.books, self.book])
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
        a.add_paths([self.book])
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

    def test_presets_and_options(self):
        a = self.app
        self.assertEqual(a.v_preset.get(), "Car (recommended)")
        a.apply_preset("Volume only")
        self.assertEqual(core.clean_filters(a.options()), "")
        self.assertEqual(a.v_preset.get(), "Volume only")
        a.apply_preset("Buzzy recording")
        self.assertEqual((a.options().buzz_on, a.options().buzz_strength), (True, 5))
        a.v["buzz_strength"].set(8)
        self.assertEqual(a.options().buzz_strength, 8)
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
