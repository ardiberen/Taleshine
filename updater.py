"""Downloads FFmpeg and the speech model, and looks for new versions. No GUI imports.

A new FFmpeg is only switched to after its checksum matches and it has processed a sample book
correctly, so a bad update can never replace a working one.
"""
import hashlib
import json
import os
import re
import shutil
import ssl
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass

import core

FFMPEG_REPO = "GyanD/codexffmpeg"      # the official Windows builds linked from ffmpeg.org
API = "https://api.github.com/repos/%s/releases/latest"
CHECK_EVERY = 24 * 3600
MAX_DOWNLOAD = 500_000_000
FFMPEG_MB = 105                        # for the texts in the app
MODEL_MB = 148


@dataclass
class Release:
    version: str
    url: str = ""
    size: int = 0
    sha256: str = ""


# Whisper "base.en" by OpenAI (MIT), converted by the whisper.cpp project. Pinned to one exact file.
MODEL = Release("base.en", "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
                "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-base.en.bin", 147964211,
                "a03779c86df3323075f5e796cb2ce5029f00ec8869eee3fdfb897afe36c6d002")
MODEL_FILE = "ggml-base.en.bin"


def parse_version(text):
    """'v1.2.3' or '9.1' as a tuple, or None."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+){1,3})", str(text or "").strip())
    if not m:
        return None
    parts = [int(x) for x in m.group(1).split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def is_newer(new, current):
    a, b = parse_version(new), parse_version(current)
    return bool(a and b and a > b)


def _allowed(url):
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    return p.scheme == "https" and (host in ("github.com", "api.github.com", "huggingface.co")
                                    or host.endswith((".githubusercontent.com", ".hf.co", ".huggingface.co")))


class _KnownSitesOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed(newurl):
            raise core.CleanerError("The download was sent to an unknown site, so it was stopped.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url, timeout=20):
    if not _allowed(url):
        raise core.CleanerError("Not a known download address: %s" % url)
    context = ssl.create_default_context()
    try:        # some PCs are missing root certificates, so also trust the list shipped with the app
        import certifi
        context.load_verify_locations(cafile=certifi.where())
    except (ImportError, OSError):
        pass
    opener = urllib.request.build_opener(_KnownSitesOnly, urllib.request.HTTPSHandler(context=context))
    return opener.open(urllib.request.Request(url, headers={"User-Agent": "Taleshine"}),
                       timeout=timeout)


def _latest(repo):
    try:
        with _open(API % repo) as r:
            data = json.loads(r.read(3_000_000).decode("utf-8"))
        if isinstance(data, dict) and parse_version(data.get("tag_name")):
            return data
    except (OSError, ValueError) as e:
        raise core.CleanerError("Could not reach GitHub: %s" % e)
    raise core.CleanerError("GitHub gave an unexpected answer.")


def latest_app(repo):
    """Newest published version of this app, such as '1.2.0'."""
    return _latest(repo)["tag_name"].lstrip("v")


def latest_ffmpeg():
    data = _latest(FFMPEG_REPO)
    for a in data.get("assets", []):
        digest = str(a.get("digest") or "")
        if (re.fullmatch(r"ffmpeg-[\d.]+-full_build-shared\.zip", str(a.get("name")))
                and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
            return Release(data["tag_name"].lstrip("v"), a["browser_download_url"], int(a["size"]),
                           digest[7:])
    raise core.CleanerError("No checked FFmpeg download was found for version %s." % data["tag_name"])


# ---------------------------------------------------------------- installed copy

def base_dir():
    root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(root, "Taleshine", "tools")


def installed_dir():
    """Folder of the FFmpeg this app downloaded, or ''."""
    try:
        with open(os.path.join(base_dir(), "current.txt"), encoding="utf-8") as f:
            folder = os.path.join(base_dir(), os.path.basename(f.read().strip()))
    except OSError:
        return ""
    ok = all(os.path.isfile(os.path.join(folder, n)) for n in ("ffmpeg.exe", "ffprobe.exe"))
    return folder if ok else ""


def installed_version(version_line):
    """'9.1' from 'ffmpeg version 9.1-full_build-www.gyan.dev', or ''."""
    m = re.match(r"ffmpeg version (\d+(?:\.\d+)+)", version_line or "")
    return m.group(1) if m else ""


def download(release, dest, runner, on_progress, what="FFmpeg"):
    digest, got = hashlib.sha256(), 0
    try:
        with _open(release.url, timeout=60) as r, open(dest, "wb") as f:
            while block := r.read(1 << 18):
                runner.check()
                got += len(block)
                if got > MAX_DOWNLOAD:
                    raise core.CleanerError("The download is far larger than expected, so it was stopped.")
                digest.update(block)
                f.write(block)
                on_progress(got / max(release.size, got), "Downloading " + what)
    except OSError as e:
        raise core.CleanerError("The download failed: %s" % e)
    if digest.hexdigest() != release.sha256:
        raise core.CleanerError("The download is damaged (its checksum is wrong). Nothing was changed.")


def _unpack(archive, folder):
    wanted = {"ffmpeg.exe", "ffprobe.exe", "license", "readme.txt"}
    try:
        with zipfile.ZipFile(archive) as z:
            for item in z.infolist():
                name = os.path.basename(item.filename)
                if (name.lower() in wanted or name.lower().endswith(".dll")) and not item.is_dir():
                    with z.open(item) as src, open(os.path.join(folder, name), "wb") as out:
                        shutil.copyfileobj(src, out)
    except (OSError, zipfile.BadZipFile) as e:
        raise core.CleanerError("Could not unpack FFmpeg: %s" % e)


def model_path():
    """The downloaded speech model, or ''."""
    path = os.path.join(base_dir(), MODEL_FILE)
    return path if os.path.isfile(path) and os.path.getsize(path) == MODEL.size else ""


def install_model(runner, on_progress=lambda fraction, text: None):
    os.makedirs(base_dir(), exist_ok=True)
    core.check_disk_space([(base_dir(), MODEL.size * 1.2)])
    part = os.path.join(base_dir(), MODEL_FILE + ".part")
    try:
        download(MODEL, part, runner, on_progress, "speech recognition")
        _move(part, os.path.join(base_dir(), MODEL_FILE), runner)
    finally:
        core._remove(part)
    return model_path()


def self_test(tools, runner):
    """Process a small made-up book the way a real one is. Raises CleanerError if anything is off."""
    core.check_tools(tools, runner)
    with tempfile.TemporaryDirectory(prefix="abclean_test_") as folder:
        meta = os.path.join(folder, "meta.txt")
        with open(meta, "w", encoding="utf-8") as f:
            f.write(";FFMETADATA1\ntitle=Tést “book”\nartist=A\nalbum=B\n")
            for i in range(2):
                f.write("[CHAPTER]\nTIMEBASE=1/1\nSTART=%d\nEND=%d\ntitle=Chapter %d\n"
                        % (i * 65, i * 65 + 65, i + 1))
        book = os.path.join(folder, "sample.m4b")
        code, _, err = runner.run([
            tools.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
            "aevalsrc='0.05*sin(2*PI*400*t)*gt(mod(t,5),1)+0.001*random(0)':s=44100:d=130", "-i", meta,
            "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1", "-b:a", "64k", book])
        if code:
            raise core.CleanerError("This FFmpeg could not make a test file: %s" % err.strip()[-200:])
        o = core.Options(multicore=True, jobs=2, hum_on=True, buzz_on=True, temp_dir=folder)
        r = core.process_book(book, o, tools, runner)
        runner.check()
        if not r.ok or r.chunks != 2:
            raise core.CleanerError("This FFmpeg failed the test: %s" % "; ".join(r.issues or ["not split"]))
        if abs(r.loudness_after - o.target_lufs) > 1.5:
            raise core.CleanerError("This FFmpeg failed the test: loudness came out at %.1f LUFS."
                                    % r.loudness_after)


def _move(source, target, runner, seconds=30):
    """Antivirus can lock a program for a moment after it is unpacked or run, so retry."""
    end = time.monotonic() + seconds
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError as e:
            if time.monotonic() > end:
                raise core.CleanerError("Windows is blocking the new FFmpeg files, possibly for a virus "
                                        "scan. Wait a minute and try again. (%s)" % e)
        runner.check()
        time.sleep(0.25)


def install_ffmpeg(release, runner, on_progress=lambda fraction, text: None):
    """Download, check, test, then switch. Returns the new folder. The old copy stays until the end."""
    base = base_dir()
    os.makedirs(base, exist_ok=True)
    core.check_disk_space([(base, release.size * 4)])
    work = tempfile.mkdtemp(prefix="new_", dir=base)
    try:
        archive = os.path.join(work, "ffmpeg.zip")
        download(release, archive, runner, lambda f, t: on_progress(f * 0.9, t))
        on_progress(0.91, "Unpacking FFmpeg")
        files = os.path.join(work, "files")
        os.mkdir(files)
        _unpack(archive, files)
        on_progress(0.95, "Testing FFmpeg")
        self_test(core.find_tools(files), runner)
        name = "ffmpeg-%s-%s" % (release.version, uuid.uuid4().hex[:6])
        _move(files, os.path.join(base, name), runner)
        pointer = os.path.join(base, "current.txt")
        with open(pointer + ".tmp", "w", encoding="utf-8") as f:
            f.write(name)
        _move(pointer + ".tmp", pointer, runner)
    finally:
        core._remove(work)
    for old in os.listdir(base):         # an older copy still in use stays until the next update
        if old.startswith("ffmpeg-") and old != name:
            shutil.rmtree(os.path.join(base, old), ignore_errors=True)
    on_progress(1.0, "FFmpeg is ready")
    return os.path.join(base, name)
