"""Update logic. The internet is faked; FFmpeg itself is real."""
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import core  # noqa: E402
import updater  # noqa: E402


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="abtest_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patch = mock.patch.dict(os.environ, LOCALAPPDATA=self.dir)
        patch.start()
        self.addCleanup(patch.stop)

    def release(self, ffmpeg=None, version="9.1", bad_checksum=False):
        """A fake GitHub download. ffmpeg: file to use as ffmpeg.exe."""
        real = core.find_tools()
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as z:
            z.write(ffmpeg or real.ffmpeg, "ffmpeg-x/bin/ffmpeg.exe")
            z.write(real.ffprobe, "ffmpeg-x/bin/ffprobe.exe")
            z.writestr("ffmpeg-x/bin/ffplay.exe", "not wanted")
            z.writestr("ffmpeg-x/LICENSE", "GPL")
        data = packed.getvalue()
        patch = mock.patch.object(updater, "_open", lambda url, timeout=0: io.BytesIO(data))
        patch.start()
        self.addCleanup(patch.stop)
        digest = "0" * 64 if bad_checksum else hashlib.sha256(data).hexdigest()
        return updater.Release(version, "https://github.com/x", len(data), digest)

    def test_install_then_bad_update_keeps_the_old_one(self):
        self.assertEqual(updater.installed_dir(), "")
        good = updater.install_ffmpeg(self.release(), core.Runner())
        self.assertEqual(updater.installed_dir(), good)
        self.assertEqual(sorted(os.listdir(good)), ["LICENSE", "ffmpeg.exe", "ffprobe.exe"])
        broken = os.path.join(self.dir, "broken.exe")
        with open(broken, "wb") as f:
            f.write(b"MZ not a program")
        with self.assertRaises(core.CleanerError):
            updater.install_ffmpeg(self.release(broken, "9.2"), core.Runner())
        with self.assertRaisesRegex(core.CleanerError, "checksum"):
            updater.install_ffmpeg(self.release(bad_checksum=True), core.Runner())
        self.assertEqual(updater.installed_dir(), good)
        self.assertEqual(sorted(os.listdir(updater.base_dir())), ["current.txt", os.path.basename(good)])

    def test_waits_for_a_locked_file(self):
        """Antivirus can hold ffmpeg.exe just after the test run (this broke the first GitHub build)."""
        def lock_for_a_second(tools, runner):
            held = open(tools.ffmpeg, "rb")
            with self.assertRaises(PermissionError):
                os.rename(os.path.dirname(tools.ffmpeg), os.path.join(self.dir, "moved"))
            threading.Timer(1, held.close).start()
        with mock.patch.object(updater, "self_test", lock_for_a_second):
            good = updater.install_ffmpeg(self.release(), core.Runner())
        self.assertEqual(updater.installed_dir(), good)

    def test_gives_up_on_a_lasting_lock(self):
        source = os.path.join(self.dir, "a")
        with open(source, "w"), self.assertRaisesRegex(core.CleanerError, "blocking"):
            updater._move(source, os.path.join(self.dir, "b"), core.Runner(), seconds=0.5)

    def test_cancel_download(self):
        runner, release = core.Runner(), self.release()
        with self.assertRaises(core.Cancelled):
            updater.install_ffmpeg(release, runner, lambda f, t: runner.cancel())
        self.assertEqual(os.listdir(updater.base_dir()), [])

    def test_self_test_catches_wrong_results(self):
        with mock.patch.object(core, "volume_filter", return_value="volume=0dB"):
            with self.assertRaisesRegex(core.CleanerError, "loudness"):
                updater.self_test(core.find_tools(), core.Runner())

    def test_model_download(self):
        good = updater.Release("m", "https://huggingface.co/x", 5, hashlib.sha256(b"model").hexdigest())
        with mock.patch.object(updater, "MODEL", good):
            with mock.patch.object(updater, "_open", lambda url, timeout=0: io.BytesIO(b"wrong")):
                with self.assertRaisesRegex(core.CleanerError, "checksum"):
                    updater.install_model(core.Runner())
            self.assertEqual((updater.model_path(), os.listdir(updater.base_dir())), ("", []))
            with mock.patch.object(updater, "_open", lambda url, timeout=0: io.BytesIO(b"model")):
                self.assertTrue(os.path.isfile(updater.install_model(core.Runner())))

    def test_versions(self):
        self.assertTrue(updater.is_newer("9.1.1", "9.1"))
        self.assertTrue(updater.is_newer("v10.0", "9.9"))
        self.assertFalse(updater.is_newer("9.1", "9.1.0"))
        self.assertFalse(updater.is_newer("nightly", "9.1"))
        self.assertEqual(updater.installed_version("ffmpeg version 9.1-full_build-www.gyan.dev Copy"), "9.1")

    def test_only_github(self):
        for url in ("http://github.com/x", "https://github.com.evil.com/x", "https://example.com"):
            self.assertFalse(updater._allowed(url), url)
        self.assertTrue(updater._allowed("https://release-assets.githubusercontent.com/x"))

    def test_release_needs_a_checksum(self):
        def answer(digest):
            data = {"tag_name": "9.2", "assets": [{
                "name": "ffmpeg-9.2-full_build-shared.zip", "digest": digest, "size": 5,
                "browser_download_url": "https://github.com/x"}]}
            return mock.patch.object(updater, "_open",
                                     lambda url, timeout=0: io.BytesIO(json.dumps(data).encode()))
        with answer("sha256:" + "a" * 64):
            self.assertEqual(updater.latest_ffmpeg().version, "9.2")
        with answer(None), self.assertRaises(core.CleanerError):
            updater.latest_ffmpeg()


if __name__ == "__main__":
    unittest.main()
