"""Audiobook processing. No GUI imports in this file.

Main entry point: process_book(original, options, tools, runner, log, progress)
"""

import collections
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PREFIX = "CLEANED_"
STAGED_PREFIX = "~abclean_"

MP4_TYPES = (".m4b", ".m4a")
JOIN_TYPES = (".mp3", ".m4a")
DISC_FOLDER = re.compile(r"(cd|disc|disk|part)[ _-]*\d+", re.I)
PAD_PER_PART = 0.05            # joined files: AAC pads each part to whole frames

# "Even out" compressor strengths: (ratio for sound above the threshold, volume put back as a factor).
LEVELER = {"light": (2, 1.8), "medium": (3, 2.2), "strong": (5, 2.8)}

MIN_BITRATE = 64000            # floor for HE-AAC or very low bitrate sources
LOSSLESS_BITRATE = 128000      # used when the source is not lossy
MIN_CHUNK_SECONDS = 60.0       # multi-core: do not make chunks shorter than this
MIN_PIECE_SECONDS = 600.0      # long MP3s are cut up for more cores, but not finer than this
PREROLL_SECONDS = 2.0          # multi-core: lets filters settle before the chunk starts
MEASURE_SPOTS = 12
MEASURE_SPOT_SECONDS = 45.0
MAX_AUTO_GAIN_DB = 20.0

RUNTIME_TOLERANCE_SINGLE = 0.5
RUNTIME_TOLERANCE_MULTI = 1.0
CHAPTER_TOLERANCE = 0.1
LAST_CHAPTER_END_TOLERANCE = 1.0


class CleanerError(Exception):
    """A problem with a message fit to show the user."""


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- tools

@dataclass
class Tools:
    ffmpeg: str
    ffprobe: str


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def find_tools(tools_dir=None):
    """Use only the tools folder. PATH is skipped on purpose: it can hold an old ffmpeg."""
    folder = tools_dir or os.path.join(app_dir(), "tools")
    paths = {n: os.path.join(folder, n + ".exe") for n in ("ffmpeg", "ffprobe")}
    missing = [n + ".exe" for n, p in paths.items() if not os.path.isfile(p)]
    if missing:
        raise CleanerError("Missing from %s: %s" % (folder, ", ".join(missing)))
    return Tools(**paths)


def check_tools(tools, runner=None):
    """Run each tool once and return {name: version line}."""
    runner = runner or Runner()
    versions = {}
    for name in ("ffmpeg", "ffprobe"):
        code, out, err = runner.run([getattr(tools, name), "-version"])
        if code != 0 or not out.strip():
            raise CleanerError("%s does not run: %s" % (name, err.strip() or "exit code %s" % code))
        versions[name] = out.strip().splitlines()[0]
    return versions


class Runner:
    """Starts child processes and can stop exactly the ones it started. Use one per book."""

    def __init__(self):
        self._lock = threading.Lock()
        self._procs = set()
        self._cancelled = False

    @property
    def cancelled(self):
        return self._cancelled

    def check(self):
        if self._cancelled:
            raise Cancelled()

    def cancel(self):
        with self._lock:
            self._cancelled = True
        self.kill_children()

    def kill_children(self):
        with self._lock:
            for proc in self._procs:
                try:
                    proc.kill()
                except OSError:
                    pass

    def run(self, args, on_line=None, cwd=None):
        """Run to completion. Returns (exit code, stdout, stderr). Raises Cancelled.

        With on_line, stdout lines go to that function and are not collected.
        """
        with self._lock:
            if self._cancelled:
                raise Cancelled()
            try:
                proc = subprocess.Popen(
                    args, cwd=cwd, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    encoding="utf-8", errors="replace",
                    creationflags=NO_WINDOW)
            except OSError as e:
                raise CleanerError("Could not start %s: %s" % (args[0], e))
            self._procs.add(proc)

        # First lines and last lines are enough; a damaged file can print millions.
        err_head, err_tail = [], collections.deque(maxlen=500)

        def read_stderr():
            for line in proc.stderr:
                (err_head if len(err_head) < 500 else err_tail).append(line)

        reader = threading.Thread(target=read_stderr, daemon=True)
        reader.start()
        out = []
        try:
            for line in proc.stdout:
                if on_line:
                    on_line(line.strip())
                else:
                    out.append(line)
        except BaseException:
            proc.kill()
            raise
        finally:
            proc.wait()
            reader.join()
            proc.stdout.close()
            proc.stderr.close()
            with self._lock:
                self._procs.discard(proc)
        self.check()
        return proc.returncode, "".join(out), "".join(err_head) + "".join(err_tail)


# ---------------------------------------------------------------- options and results

@dataclass
class Options:
    highpass_on: bool = True
    highpass_hz: float = 95.0
    lowmid_on: bool = True
    lowmid_db: float = -2.5
    denoise_on: bool = True
    denoise_nr: float = 12.0       # dB of reduction; 12 is FFmpeg's default
    hum_on: bool = False
    buzz_on: bool = False
    buzz_strength: int = 6         # 1 (gentle) to 10 (strong, can sound robotic)
    hum_hz: int = 60               # mains frequency: 60 (Americas) or 50 (most other places)
    leveler_on: bool = False
    leveler: str = "medium"        # light, medium, strong
    volume_mode: str = "auto"      # off, fixed, auto
    volume_db: float = 0.0         # used by fixed
    target_lufs: float = -16.5     # used by auto
    bitrate_kbps: int = 0          # 0 = match source
    allow_above_source: bool = False
    multicore: bool = False
    jobs: int = 8
    repair_only: bool = False
    output_dir: str = ""           # empty = beside the original
    temp_dir: str = ""             # empty = Windows temp folder


@dataclass
class Result:
    source: str
    output: str = ""
    status: str = "FAIL"           # PASS, FAIL, CANCELLED
    issues: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    gain_db: float = 0.0
    bitrate: int = 0
    chunks: int = 1
    loudness_before: float = None
    loudness_after: float = None
    size_before: int = 0
    size_after: int = 0
    runtime_before: float = 0.0
    runtime_after: float = 0.0
    elapsed: float = 0.0

    @property
    def ok(self):
        return self.status == "PASS"


@dataclass
class Chapter:
    title: str
    start: float
    end: float


@dataclass
class BookInfo:
    path: str
    duration: float = 0.0          # audio stream, not container
    codec: str = ""
    profile: str = ""
    bitrate: int = 0
    sample_rate: int = 44100
    channels: int = 2
    cover_index: int = -1          # stream index, -1 = no cover
    cover_codec: str = ""
    tags: dict = field(default_factory=dict)
    chapters: list = field(default_factory=list)
    parts: list = field(default_factory=list)   # (path, seconds) of each sound file, in order
    joined: bool = False           # made from MP3s (or several files) instead of one MP4 file
    cover_file: str = ""           # joined books: picture in the folder
    own_chapters: bool = False     # chapters chosen in the app, not read from the book

    @property
    def has_cover(self):
        return self.cover_index >= 0 or bool(self.cover_file)

    @property
    def size(self):
        return sum(os.path.getsize(p) for p, _ in self.parts)


# ---------------------------------------------------------------- reading files

def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def probe(path, tools, runner):
    code, out, err = runner.run([
        tools.ffprobe, "-v", "error", "-show_format", "-show_streams", "-show_chapters",
        "-of", "json", path])
    try:
        data = json.loads(out) if code == 0 else None
    except ValueError:
        data = None
    if not data:
        raise CleanerError("Cannot read %s: %s" % (os.path.basename(path), err.strip()[-400:]))

    fmt = data.get("format", {})
    info = BookInfo(path=path)
    info.tags = {k.lower(): v for k, v in fmt.get("tags", {}).items()}
    audio = None
    for s in data.get("streams", []):
        if s.get("codec_type") == "audio" and audio is None:
            audio = s
        elif (s.get("codec_type") == "video" and info.cover_index < 0
              and s.get("disposition", {}).get("attached_pic")):
            info.cover_index = s["index"]
            info.cover_codec = s.get("codec_name", "")
    if audio is None:
        raise CleanerError("No audio found in %s" % os.path.basename(path))

    info.duration = _num(audio.get("duration")) or _num(fmt.get("duration"))
    if info.duration <= 0:
        raise CleanerError("Cannot read the runtime of %s" % os.path.basename(path))
    info.codec = audio.get("codec_name", "")
    info.profile = str(audio.get("profile", ""))
    info.sample_rate = int(_num(audio.get("sample_rate"), 44100)) or 44100
    info.channels = int(_num(audio.get("channels"), 2)) or 2
    info.bitrate = int(_num(audio.get("bit_rate")) or _num(fmt.get("bit_rate"))
                       or os.path.getsize(path) * 8 / info.duration)
    for c in data.get("chapters", []):
        info.chapters.append(Chapter(c.get("tags", {}).get("title", ""),
                                     _num(c.get("start_time")), _num(c.get("end_time"))))
    info.parts = [(path, info.duration)]
    return info


def _natural(name):
    """Sort key that puts 'Part 2' before 'Part 10'."""
    return [(0, int(x), "") if x.isdigit() else (1, 0, x.casefold())
            for x in re.findall(r"\d+|\D+", name)]


def folder_parts(folder):
    """The sound files that make up a folder's book, in order. Empty if it is not such a folder."""
    def sounds(where):
        names = sorted((n for n in os.listdir(where) if not is_ours(n)), key=_natural)
        for kind in JOIN_TYPES:       # one kind only, so a folder with both is not read twice
            found = [os.path.join(where, n) for n in names if n.lower().endswith(kind)]
            if len(found) > 1 or (found and kind == ".mp3"):
                return found
        return []
    try:
        if any(n.lower().endswith(".m4b") and not is_ours(n) for n in os.listdir(folder)):
            return []
        direct = sounds(folder)
        if direct:
            return direct
        discs = sorted((d for d in os.listdir(folder) if DISC_FOLDER.fullmatch(d)
                        and os.path.isdir(os.path.join(folder, d))), key=_natural)
        return [f for d in discs for f in sounds(os.path.join(folder, d))]
    except OSError:
        return []


def open_book(path, tools, runner):
    """Like probe(), but also takes an MP3 or a folder of files."""
    if os.path.isdir(path):
        files = folder_parts(path)
        if not files:
            raise CleanerError("No MP3 files found in %s" % path)
    elif path.lower().endswith(MP4_TYPES):
        return probe(path, tools, runner)
    else:
        files = [path]
    with ThreadPoolExecutor(max_workers=8) as pool:
        infos = list(pool.map(lambda f: probe(f, tools, runner), files))
    first = infos[0]
    book = BookInfo(path=path, joined=True, codec=first.codec)
    book.duration = sum(i.duration for i in infos)
    book.parts = [(i.path, i.duration) for i in infos]
    book.bitrate = int(sum(i.bitrate * i.duration for i in infos) / book.duration)
    book.sample_rate = max(i.sample_rate for i in infos)
    book.channels = min(2, max(i.channels for i in infos))

    tags = {k: v.strip() for k, v in first.tags.items()}
    book.tags = {k: tags[k] for k in ("artist", "album_artist", "composer", "date", "genre", "comment",
                                      "description", "copyright", "publisher") if tags.get(k)}
    if len(files) == 1 and tags.get("title"):
        name = tags["title"]
    else:
        name = tags.get("album") or os.path.splitext(os.path.basename(path))[0]
    book.tags.update(title=name, album=tags.get("album") or name)

    if len(files) == 1 and first.chapters:
        book.chapters = first.chapters
    else:
        titles = [i.tags.get("title", "").strip() for i in infos]
        if not all(titles) or len(set(titles)) < len(titles):
            titles = [os.path.splitext(os.path.basename(f))[0] for f in files]
        at = 0.0
        for i, title in zip(infos, titles):
            book.chapters.append(Chapter(title, at, at + i.duration))
            at += i.duration

    if first.has_cover:
        book.cover_index, book.cover_codec = first.cover_index, first.cover_codec
    else:
        where = path if os.path.isdir(path) else os.path.dirname(path)
        pictures = sorted((n for n in os.listdir(where)
                           if n.lower().endswith((".jpg", ".jpeg", ".png"))), key=_natural)
        # A loose MP3 only gets a picture that is clearly a cover; its folder may hold anything.
        good = [n for n in pictures if os.path.splitext(n)[0].lower() in ("cover", "folder", "front")]
        if os.path.isdir(path):
            good += pictures
        if good:
            book.cover_file = os.path.join(where, good[0])
    return book


def set_chapters(book, starts):
    """Use a chosen chapter list, [(start second, title)], instead of the book's own."""
    limit = book.duration - 0.5
    rows = sorted((max(0.0, float(at)), str(title)) for at, title in starts if float(at) < limit)
    rows = [r for i, r in enumerate(rows) if not i or r[0] - rows[i - 1][0] >= 0.1]
    if not rows:
        raise CleanerError("None of the chosen chapters fall inside this book.")
    if rows[0][0] < 5:
        rows[0] = (0.0, rows[0][1])
    else:
        rows.insert(0, (0.0, "Opening"))
    rows = [(round(at, 3), title) for at, title in rows]
    ends = [at for at, _ in rows[1:]] + [round(book.duration, 3)]
    book.chapters = [Chapter(title, at, end) for (at, title), end in zip(rows, ends)]
    book.own_chapters = True


def _error_lines(stderr):
    return [l.strip() for l in stderr.splitlines() if "[error]" in l or "[fatal]" in l]


def _progress_reader(callback):
    """Turns ffmpeg -progress output into callback(seconds)."""
    def on_line(line):
        if line.startswith("out_time_us="):
            value = _num(line[12:], -1)
            if value >= 0:
                callback(value / 1e6)
    return on_line


FFMPEG_QUIET = ["-hide_banner", "-nostats", "-progress", "pipe:1"]


def decode_check(path, tools, runner, on_seconds=None):
    """Decode every sample. Returns (real runtime in seconds, list of errors)."""
    code, _, err = runner.run(
        [tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+info", "-i", path, "-map", "0:a:0",
         "-af", "astats=measure_perchannel=none:measure_overall=Number_of_samples",
         "-f", "null", "-"],
        on_line=_progress_reader(on_seconds or (lambda s: None)))
    errors = _error_lines(err)
    if code != 0 and not errors:
        errors.append("ffmpeg exit code %s" % code)
    samples = re.findall(r"Number of samples:\s*(\d+)", err)
    rate = re.findall(r"Audio:.*?(\d+) Hz", err)
    if not samples or not rate:
        errors.append("could not count the decoded audio")
        return 0.0, errors
    return int(samples[-1]) / int(rate[0]), errors


def find_spot(parts, at):
    """Which file holds second `at` of the book: (path, second in that file, its length)."""
    for path, length in parts:
        if at < length or path == parts[-1][0]:
            return path, min(at, length), length
        at -= length


def measure_loudness(sound, duration, tools, runner, filters=""):
    """Integrated LUFS from spots spread over the book, after the given filters.

    sound is a file, or a list of (path, seconds) for a book made of several files.
    """
    parts = [(sound, duration)] if isinstance(sound, str) else sound
    if len(parts) == 1 and duration <= MEASURE_SPOTS * MEASURE_SPOT_SECONDS:
        inputs, count = ["-i", parts[0][0]], 1
    else:
        inputs, count = [], MEASURE_SPOTS
        for i in range(count):
            path, at, length = find_spot(parts, duration * (i + 0.5) / count)
            start = max(0.0, min(at - MEASURE_SPOT_SECONDS / 2, length - MEASURE_SPOT_SECONDS))
            inputs += ["-ss", "%.3f" % start, "-t", "%.3f" % MEASURE_SPOT_SECONDS, "-i", path]
    chain = "".join("[%d:a:0]" % i for i in range(count)) + "concat=n=%d:v=0:a=1," % count
    if filters:
        chain += filters + ","
    chain += "ebur128=framelog=quiet[out]"
    code, _, err = runner.run([tools.ffmpeg, "-hide_banner", "-nostats", *inputs,
                               "-filter_complex", chain, "-map", "[out]", "-f", "null", "-"])
    found = re.findall(r"\bI:\s+(-?\d+(?:\.\d+)?) LUFS", err)
    if code != 0 or not found:
        raise CleanerError("Loudness check failed: %s" % err.strip()[-400:])
    lufs = float(found[-1])
    if lufs <= -69:
        raise CleanerError("Loudness check found only silence.")
    return lufs


# ---------------------------------------------------------------- audio settings

def _fmt(x):
    return "%g" % round(x, 3)


# Where mains buzz showed up in a real book, as multiples of twice the mains frequency.
BUZZ_LINES = (18, 26, 30, 31, 32, 33, 34, 35, 36, 43, 44, 45, 48, 49, 73)
BUZZ_LINES_STRONG = BUZZ_LINES + (13, 17, 20, 22, 23, 24, 25, 27, 28, 37, 39, 40, 41, 42, 47, 72)


def buzz_filter(mains_hz, sample_rate, loudness, strength=6):
    """Removes treble buzz where the voice does not cover it.

    Narrow cuts alone make a voice sound robotic. So what the cuts take out is kept in a second
    path, and a gate adds it back whenever it is louder than buzz, which means it is voice.
    More strength raises that gate, so buzz also goes from under quieter parts of the voice.
    """
    step = mains_hz * 2
    lines = sorted({round(k * 120 / step) * step for k in (
        BUZZ_LINES_STRONG if strength >= 6 else BUZZ_LINES)})
    cuts = ",".join("bandreject=f=%d:t=q:w=200" % f for f in lines * 2 if f < sample_rate * 0.45)
    # With more lines cut, more voice lands in the second path, so the gate moves up with it.
    steps = max(1, min(10, strength)) - 3 + (1.2 if strength >= 6 else 0)
    threshold = 10 ** ((loudness - 36 + 2.5 * steps) / 20)
    return ("asplit=2[bz_in][bz_dry];[bz_in]%s,asplit=2[bz_cut][bz_x];[bz_x]volume=-1[bz_neg];"
            "[bz_dry][bz_neg]amix=inputs=2:normalize=0,agate=threshold=%.6f:range=0.0316:ratio=4:"
            "attack=2:release=60:knee=2:detection=rms[bz_back];"
            "[bz_cut][bz_back]amix=inputs=2:normalize=0" % (cuts, max(threshold, 0.0001)))


def clean_filters(o, sample_rate=44100, loudness=-20.0):
    """loudness is the original's, so the buzz filter fits quiet and loud books."""
    parts = []
    if o.buzz_on:
        parts.append(buzz_filter(o.hum_hz, sample_rate, loudness, o.buzz_strength))
    if o.highpass_on:
        parts.append("highpass=f=%s:p=2" % _fmt(o.highpass_hz))
    if o.lowmid_on:
        parts.append("equalizer=f=170:t=q:w=0.8:g=%s" % _fmt(o.lowmid_db))
    if o.hum_on:
        # Narrow cuts at the mains frequency and its overtones, too thin to change a voice.
        parts += ["bandreject=f=%d:t=q:w=30" % (o.hum_hz * n) for n in range(1, 9)]
    if o.denoise_on:
        nr = "" if o.denoise_nr == 12 else "nr=%s:" % _fmt(o.denoise_nr)
        parts.append("afftdn=%snf=-25:tn=1" % nr)
    if o.leveler_on:
        # Slow release, so it follows sentences instead of pumping between words.
        parts.append("acompressor=threshold=-30dB:ratio=%g:makeup=%g:attack=15:release=500:knee=6"
                     % LEVELER.get(o.leveler, LEVELER["medium"]))
    return ",".join(parts)


def volume_filter(gain_db):
    return "volume=%sdB,alimiter=level=disabled:limit=0.84:attack=5:release=50" % _fmt(gain_db)


def choose_bitrate(info, o):
    """Returns (bits per second, note or '')."""
    if info.codec in ("alac", "flac") or info.codec.startswith("pcm"):
        source = LOSSLESS_BITRATE
    else:
        source = info.bitrate
    ceiling = source
    if "HE-AAC" in info.profile.upper() or source < MIN_BITRATE:
        ceiling = max(source, MIN_BITRATE)
    if not o.bitrate_kbps:
        return ceiling, ""
    wanted = o.bitrate_kbps * 1000
    if wanted > ceiling and not o.allow_above_source:
        return ceiling, "Asked for %dk but the source is only %dk, so using %dk." % (
            o.bitrate_kbps, round(source / 1000), round(ceiling / 1000))
    return wanted, ""


def plan_chunks(chapters, duration, jobs, sample_rate=44100):
    """Up to `jobs` (start, end) pieces cut at chapter starts. One piece = do not split."""
    frame = 1024.0 / sample_rate   # whole AAC frames, so no padding at the splice
    cuts = [0.0]
    for n in range(1, max(1, jobs)):
        target = duration * n / jobs
        options = [c.start for c in chapters
                   if c.start >= cuts[-1] + MIN_CHUNK_SECONDS
                   and c.start <= duration - MIN_CHUNK_SECONDS]
        if not options:
            break
        best = min(options, key=lambda t: abs(t - target))
        cuts.append(round(best / frame) * frame)
    return list(zip(cuts, cuts[1:] + [duration]))


# ---------------------------------------------------------------- encoding

def metadata_args(index):
    """Take tags and chapters from input number `index` (-1 = none)."""
    return ["-map_metadata", str(index), "-map_chapters", str(index)]


def _encode_args(tools, source, filters, bitrate, dest, before=(), metadata=-1):
    return [tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+warning", "-y", *before,
            "-i", source, "-map", "0:a:0", "-vn", "-sn", "-dn",
            *metadata_args(metadata),
            "-af", filters, "-c:a", "aac", "-b:a", str(bitrate), dest]


def _run_ffmpeg(args, runner, what, on_seconds=None, cwd=None):
    code, _, err = runner.run(args, on_line=_progress_reader(on_seconds or (lambda s: None)),
                              cwd=cwd)
    if code != 0:
        raise CleanerError("%s failed (ffmpeg exit code %s): %s" % (what, code, err.strip()[-600:]))
    return _error_lines(err)


def encode_single(info, filters, bitrate, dest, tools, runner, on_fraction):
    return _run_ffmpeg(_encode_args(tools, info.path, filters, bitrate, dest, metadata=0),
                       runner, "Encode",
                       lambda s: on_fraction(s / info.duration))


def _run_parts(work, count, workers, runner):
    """Run work(0..count-1) in parallel. Returns all their errors in order, or raises the first failure."""
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(work, i) for i in range(count)]
    runner.check()
    problems = [f.exception() for f in futures if f.exception()]
    if problems:
        # Parts killed because another part failed have an empty message; show the real one.
        raise max(problems, key=lambda e: len(str(e)))
    return [e for f in futures for e in f.result()]


def _encode_piece(tools, source, filters, bitrate, dest, start, end, runner, what, on_seconds, extra=()):
    """Encode start-end of a file (end None = to its end). Returns (errors, seconds made).

    It starts a little early and trims that off again, so the filters have settled by the cut.
    """
    preroll = min(PREROLL_SECONDS, start)
    before = ["-ss", "%.6f" % (start - preroll)]
    trim = "atrim=start=%.6f" % preroll
    if end is not None:
        before += ["-t", "%.6f" % (preroll + end - start + 1.0)]
        trim += ":end=%.6f" % (preroll + end - start)
    args = _encode_args(tools, source, "%s,%s,asetpts=PTS-STARTPTS" % (filters, trim), bitrate, dest, before)
    args[-1:-1] = extra
    errors = _run_ffmpeg(args, runner, what, on_seconds)
    return errors, probe(dest, tools, runner).duration


def encode_multi(info, filters, bitrate, dest, chunks, work_dir, tools, runner, on_fraction):
    done = [0.0] * len(chunks)
    failed = threading.Event()

    def encode_chunk(i):
        if failed.is_set():
            return []
        start, end = chunks[i]
        length = end - start
        last = i == len(chunks) - 1
        dest_chunk = os.path.join(work_dir, "chunk_%03d.m4a" % i)

        def on_seconds(s):
            done[i] = min(s, length)
            on_fraction(sum(done) / info.duration)

        try:
            errors, got = _encode_piece(tools, info.path, filters, bitrate, dest_chunk, start, None if last else end,
                                        runner, "Encode of part %d" % (i + 1), on_seconds)
            if abs(got - length) > 0.2:
                raise CleanerError("Part %d is %.2fs long, expected %.2fs." % (i + 1, got, length))
            return errors
        except BaseException:
            if not failed.is_set():
                failed.set()
                runner.kill_children()
            raise

    errors = _run_parts(encode_chunk, len(chunks), len(chunks), runner)
    # Relative names keep apostrophes in the folder path out of the list file.
    with open(os.path.join(work_dir, "concat.txt"), "w", encoding="utf-8") as f:
        for i in range(len(chunks)):
            f.write("file 'chunk_%03d.m4a'\n" % i)
    # "Non-monotonic DTS" at each splice is expected here. The decode check is what counts.
    _run_ffmpeg([tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+error", "-y",
                 "-f", "concat", "-safe", "0", "-i", "concat.txt",
                 "-i", info.path, "-map", "0:a:0", *metadata_args(1), "-c:a", "copy", dest], runner, "Joining the parts", cwd=work_dir)
    return errors


def _meta_text(text):
    return re.sub(r"([=;#\\\n])", r"\\\1", text)


def _write_meta(path, tags, chapters):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(";FFMETADATA1\n")
        for key, value in tags.items():
            f.write("%s=%s\n" % (key, _meta_text(value)))
        for c in chapters:
            f.write("[CHAPTER]\nTIMEBASE=1/1000\nSTART=%d\nEND=%d\ntitle=%s\n"
                    % (round(c.start * 1000), round(c.end * 1000), _meta_text(c.title)))


def rewrite_chapters(source, chapters, dest, work_dir, tools, runner, on_seconds=None):
    """Copy a finished .m4b with other chapters. Sound, tags and cover are not touched."""
    meta = os.path.join(work_dir, "chapters.txt")
    _write_meta(meta, {}, chapters)
    _run_ffmpeg([tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+error", "-y", "-i", source, "-i", meta,
                 "-map", "0:a:0", "-map_metadata", "0", "-map_chapters", "1", "-c:a", "copy", dest],
                runner, "Adding chapters", on_seconds)
    block = read_tag_block(source)       # every tag, and the cover
    if block:
        write_tag_block(dest, block)


def plan_pieces(parts, jobs):
    """How many pieces to cut each file of a joined book into, so every core has work."""
    total = sum(length for _, length in parts)
    if len(parts) >= jobs or total <= 0:
        return [1] * len(parts)
    return [max(1, min(round(jobs * length / total), int(length // MIN_PIECE_SECONDS))) for _, length in parts]


def _quiet_spot(path, target, level, tools, runner):
    """The middle of the longest pause near a time, so a cut there cannot be heard."""
    begin, best, began = max(0.0, target - 45), (0.0, target), [None]

    def on_line(line):
        nonlocal best
        key, _, value = line.partition("=")
        if key == "lavfi.silence_start":
            began[0] = max(0.0, _num(value))
        elif key == "lavfi.silence_end" and began[0] is not None:
            a, b = began[0], _num(value)
            best = max(best, (b - a, begin + (a + b) / 2))
            began[0] = None
    runner.run([tools.ffmpeg, "-hide_banner", "-nostats", "-loglevel", "error", "-ss", "%.3f" % begin, "-t", "90",
                "-i", path, "-map", "0:a:0", "-af",
                "silencedetect=n=%.1fdB:d=0.2,ametadata=mode=print:file=-" % level, "-f", "null", "-"],
               on_line=on_line)
    return best[1]


def _cut_file(path, count, level, rate, copy, tools, runner):
    """Returns (file to read, [(start, end or None), ...]). MP3s are first copied to `copy`,

    a format with an index: jumping around in an MP3 itself is slow and not exact.
    """
    if path.lower().endswith(".mp3"):
        _run_ffmpeg([tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+error", "-y", "-i", path, "-map", "0:a:0",
                     "-map_metadata", "-1", "-c", "copy", copy], runner, "Preparing %s" % os.path.basename(path))
        path = copy
    length, frame = probe(path, tools, runner).duration, 1024.0 / rate
    with ThreadPoolExecutor(max_workers=8) as pool:
        cuts = list(pool.map(lambda n: _quiet_spot(path, length * n / count, level, tools, runner),
                             range(1, count)))
    runner.check()
    cuts = [0.0] + sorted(round(c / frame) * frame for c in cuts)
    return path, list(zip(cuts, cuts[1:] + [None]))


def encode_joined(info, filters, bitrate, dest, workers, work_dir, tools, runner, on_fraction, pieces=None,
                  level=-45.0):
    """Clean every file of a joined book and put them together. Returns (what to expect, errors).

    pieces: from plan_pieces(), to cut long files up. level: dB that counts as silence.

    MP3 headers often give the wrong length, so each file's real length is counted, and the
    chapters are placed where the finished parts really start.
    """
    count = len(info.parts)
    real = [0.0] * count
    failed = threading.Event()
    shape = ["-ar", str(info.sample_rate), "-ac", str(info.channels)]
    # Each job is (file number, None) to count its real length, or (file number, file to read, start, end).
    jobs, pieces = [], pieces or [1] * count
    for i, (path, length) in enumerate(info.parts):
        jobs.append((i, None))
        source, cuts = path, [(0.0, None)]
        if pieces[i] > 1:
            source, cuts = _cut_file(path, pieces[i], level, info.sample_rate,
                                     os.path.join(work_dir, "whole_%04d.mka" % i), tools, runner)
        jobs += [(i, source, a, b) for a, b in cuts]
    done, made = [0.0] * len(jobs), [0.0] * len(jobs)

    def encode_part(n):
        if failed.is_set():
            return []
        i, source, *span = jobs[n]
        name, length = os.path.basename(info.parts[i][0]), info.parts[i][1]

        def on_seconds(s):
            done[n] = s
            on_fraction(sum(done) / info.duration)
        try:
            if source is None:
                real[i], errors = decode_check(info.parts[i][0], tools, runner)
                if real[i] <= 0:
                    raise CleanerError("%s cannot be played: %s" % (name, errors[0]))
                return ["%s: %s" % (name, e) for e in errors[:1]]
            part = os.path.join(work_dir, "part_%04d.m4a" % n)
            start, end = span
            if start == 0 and end is None:
                args = _encode_args(tools, source, filters, bitrate, part)
                args[-1:-1] = shape
                _run_ffmpeg(args, runner, "Encode of %s" % name, on_seconds)
                made[n] = probe(part, tools, runner).duration
            else:
                _, made[n] = _encode_piece(tools, source, filters, bitrate, part, start, end, runner,
                                           "Encode of %s" % name, on_seconds, shape)
                if end is not None and abs(made[n] - (end - start)) > 0.2:
                    raise CleanerError("A piece of %s came out %.2fs long, expected %.2fs."
                                       % (name, made[n], end - start))
            return []
        except BaseException:
            if not failed.is_set():
                failed.set()
                runner.kill_children()
            raise

    errors = _run_parts(encode_part, len(jobs), workers, runner)
    lengths = [sum(m for m, job in zip(made, jobs) if job[0] == i) for i in range(count)]
    for (path, _), got, want, n in zip(info.parts, lengths, real, pieces):
        if abs(got - want) > 0.2 + PAD_PER_PART * (n - 1):
            raise CleanerError("%s came out %.2fs long, expected %.2fs." % (os.path.basename(path), got, want))
    expected = replace(info, duration=sum(real))
    if info.own_chapters:
        set_chapters(expected, [(c.start, c.title) for c in info.chapters])
    elif count > 1:
        starts = [sum(lengths[:i]) for i in range(count + 1)]
        expected.chapters = [Chapter(c.title, a, b)
                             for c, a, b in zip(info.chapters, starts, starts[1:])]

    with open(os.path.join(work_dir, "concat.txt"), "w", encoding="utf-8") as f:
        for n, job in enumerate(jobs):
            if job[1] is not None:
                f.write("file 'part_%04d.m4a'\n" % n)
    _write_meta(os.path.join(work_dir, "meta.txt"), info.tags, expected.chapters)
    args = [tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+error", "-y", "-f", "concat", "-safe", "0",
            "-i", "concat.txt", "-i", "meta.txt"]
    maps = ["-map", "0:a:0", *metadata_args(1), "-c:a", "copy"]
    if info.has_cover:
        cover = info.cover_file or info.parts[0][0]
        codec = info.cover_codec or ("png" if cover.lower().endswith(".png") else "mjpeg")
        copy = codec in ("png", "mjpeg")
        if not info.cover_file:
            # Straight from an MP3, a cover brings a clock so fine that late chapter times overflow.
            picture = os.path.join(work_dir, "cover.png" if codec == "png" else "cover.jpg")
            _run_ffmpeg([tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+error", "-y", "-i", cover,
                         "-map", "0:%d" % info.cover_index, "-c:v", "copy" if copy else "mjpeg",
                         "-f", "image2", "-update", "1", picture], runner, "Reading the cover")
            cover, copy = picture, True
        args += ["-i", cover]
        maps += ["-map", "2:0", "-c:v", "copy" if copy else "mjpeg",
                 "-disposition:v", "attached_pic"]
    _run_ffmpeg([*args, *maps, dest], runner, "Joining the files", cwd=work_dir)
    return expected, errors


# ---------------------------------------------------------------- tags, chapters, cover

# ffmpeg writes the chapters, but only the tags it knows. So the app then copies the original's
# whole tag block (the MP4 "ilst" atom: every tag and the cover) byte for byte.

def _atoms(data, start, end):
    """Yields (name, start, size) of each atom between start and end."""
    while start + 8 <= end:
        size = int.from_bytes(data[start:start + 4], "big")
        if size < 8 or start + size > end:     # 0, 64-bit or damaged: none are valid in here
            return
        yield data[start + 4:start + 8], start, size
        start += size


def _read_moov(path):
    """Returns (offset, bytes, is last atom) of the file's index."""
    total, at, found = os.path.getsize(path), 0, None
    with open(path, "rb") as f:
        while at + 8 <= total:
            f.seek(at)
            head = f.read(16)
            size = int.from_bytes(head[:4], "big")
            if size == 1:
                size = int.from_bytes(head[8:16], "big")
            elif size == 0:
                size = total - at
            if size < 8:
                break
            if head[4:8] == b"moov":
                f.seek(at)
                found = (at, f.read(size))
            at += size
            if found:
                return (*found, at >= total)
    raise CleanerError("%s has no MP4 index" % os.path.basename(path))


def _find_tag_block(moov):
    """Returns [(start, size)] for udta, meta and ilst, or None."""
    for name, a, size in _atoms(moov, 8, len(moov)):
        if name != b"udta":
            continue
        for name2, a2, size2 in _atoms(moov, a + 8, a + size):
            if name2 != b"meta":
                continue
            # QuickTime files leave out the 4 version bytes after "meta".
            inner = a2 + (8 if moov[a2 + 12:a2 + 16] == b"hdlr" else 12)
            for name3, a3, size3 in _atoms(moov, inner, a2 + size2):
                if name3 == b"ilst":
                    return [(a, size), (a2, size2), (a3, size3)]
    return None


def read_tag_block(path):
    """The raw tags and cover of an MP4 file, or None."""
    _, moov, _ = _read_moov(path)
    where = _find_tag_block(moov)
    return moov[where[2][0]:sum(where[2])] if where else None


def write_tag_block(path, block):
    """Replace the tags of a file ffmpeg just wrote (its index is the last thing in the file)."""
    at, moov, last = _read_moov(path)
    where = _find_tag_block(moov)
    if not where or not last:
        raise CleanerError("Could not write the tags: unexpected file layout")
    start, size = where[2]
    new = bytearray(moov[:start] + block + moov[start + size:])
    for pos, old in ((0, len(moov)), where[0], where[1]):
        new[pos:pos + 4] = (old + len(block) - size).to_bytes(4, "big")
    with open(path, "r+b") as f:
        f.seek(at)
        f.write(new)
        f.truncate()


def copy_metadata(info, staged):
    """Put the original's tags and cover on the staged file. Chapters are already in it."""
    block = read_tag_block(info.path)
    if block:       # without one, the tags ffmpeg copied are all there is
        write_tag_block(staged, block)


# Title, author and so on, as the user can edit them. Players differ in where they look: Voice
# for Android shows the album as the book's name, the composer as narrator, and reads the series
# from the "movement" tags; Audiobookshelf also knows SERIES and SERIES-PART.
DETAILS = ("title", "artist", "narrator", "series", "part", "year")
_TEXT_TAGS = {"title": (b"\xa9alb", b"\xa9nam"), "artist": (b"\xa9ART",), "narrator": (b"\xa9wrt",),
              "series": (b"\xa9mvn",), "year": (b"\xa9day",)}


def _atom(name, data):
    return (len(data) + 8).to_bytes(4, "big") + name + data


def _tag_items(block):
    """[(name, raw atom)] of a tag block. Free-form tags are named like b"----:SERIES"."""
    items = []
    for name, a, size in _atoms(block, 8, len(block)):
        raw = block[a:a + size]
        if name == b"----":
            for kind, b, size2 in _atoms(raw, 8, size):
                if kind == b"name":
                    name = b"----:" + raw[b + 12:b + size2].upper()
        items.append((name, raw))
    return items


def _tag_data(raw):
    return next((raw[a + 16:a + size] for kind, a, size in _atoms(raw, 8, len(raw)) if kind == b"data"), b"")


def read_details(info):
    """The editable details of an opened book, as {name: text}."""
    tags = info.tags
    got = {"title": tags.get("album") or tags.get("title", ""), "artist": tags.get("artist", ""),
           "narrator": tags.get("composer") or tags.get("narrator", ""),
           "series": tags.get("series") or tags.get("mvnm", ""),
           "part": tags.get("series-part") or tags.get("mvin", "").split("/")[0], "year": tags.get("date", "")}
    if not info.joined:
        items = dict(_tag_items(read_tag_block(info.path) or b""))
        text = {k: _tag_data(v).decode("utf-8", "replace") for k, v in items.items()
                if k in (b"\xa9mvn", b"----:SERIES", b"----:SERIES-PART")}
        number = int.from_bytes(_tag_data(items.get(b"\xa9mvi", b"")), "big")
        got["series"] = text.get(b"----:SERIES") or text.get(b"\xa9mvn") or got["series"]
        got["part"] = text.get(b"----:SERIES-PART") or (str(number) if number else "") or got["part"]
    return {k: v.strip() for k, v in got.items()}


def read_cover(info, tools, runner, work_dir):
    """Path of a picture file with the book's cover, or ""."""
    if info.cover_file or info.cover_index < 0:
        return info.cover_file
    dest = os.path.join(work_dir, "cover_%s.png" % uuid.uuid4().hex[:8])
    _run_ffmpeg([tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+error", "-y", "-i", info.parts[0][0], "-map",
                 "0:%d" % info.cover_index, "-frames:v", "1", "-update", "1", dest], runner, "Reading the cover")
    return dest


def prepare_cover(picture, dest, tools, runner):
    """Turn any picture into a JPEG of a sensible size."""
    _run_ffmpeg([tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+error", "-y", "-i", picture, "-map", "0:v:0", "-vf",
                 "scale=w='min(1400,iw)':h='min(1400,ih)':force_original_aspect_ratio=decrease,format=yuvj420p",
                 "-frames:v", "1", "-q:v", "2", "-c:v", "mjpeg", "-f", "image2", "-update", "1", dest],
                runner, "Reading the picture")


def write_details(path, details):
    """Change tags of a finished file. details: any of DETAILS, and "cover" (a JPEG file)."""
    block = read_tag_block(path)
    if block is None:
        raise CleanerError("Could not write the details: the file has no tags at all")
    items = _tag_items(block)

    def put(name, raw):
        """Replace a tag where it stands, add it, or remove it (raw None)."""
        at = next((i for i, (n, _) in enumerate(items) if n == name), len(items))
        items[:] = [x for x in items if x[0] != name]
        if raw:
            items.insert(at, (name, raw))

    def data(kind, value):
        return _atom(b"data", kind.to_bytes(4, "big") + bytes(4) + value)

    def free(name, text):
        put(b"----:" + name, text and _atom(b"----", _atom(b"mean", bytes(4) + b"com.apple.iTunes")
                                            + _atom(b"name", bytes(4) + name) + data(1, text.encode("utf-8"))))
    for key, text in details.items():
        for name in _TEXT_TAGS.get(key, ()):
            put(name, text and _atom(name, data(1, text.encode("utf-8"))))
        if key == "artist" and any(n == b"aART" for n, _ in items):
            put(b"aART", text and _atom(b"aART", data(1, text.encode("utf-8"))))
        elif key == "series":
            free(b"SERIES", text)
        elif key == "part":
            free(b"SERIES-PART", text)
            whole = re.fullmatch(r"\d{1,4}", text) and int(text)      # "2.5" only fits the other tag
            put(b"\xa9mvi", whole and _atom(b"\xa9mvi", data(21, whole.to_bytes(2, "big"))))
        elif key == "cover" and text:
            with open(text, "rb") as f:
                put(b"covr", _atom(b"covr", data(13, f.read())))
    write_tag_block(path, _atom(b"ilst", b"".join(raw for _, raw in items)))


def with_details(info, details):
    """What verify() should expect once the details are written."""
    tags = dict(info.tags)
    if "title" in details:
        tags.update(title=details["title"], album=details["title"])
    if "artist" in details:
        tags["artist"] = details["artist"]
    return replace(info, tags=tags, cover_file=details.get("cover") or info.cover_file)


# ---------------------------------------------------------------- verification

def verify(original, staged, tolerance, tools, runner, on_fraction=None):
    """Returns (issues, real runtime). An empty issues list means PASS."""
    issues = []
    out = probe(staged, tools, runner)
    runtime, errors = decode_check(
        staged, tools, runner, lambda s: on_fraction and on_fraction(s / original.duration))
    if errors:
        issues.append("Output has %d decode error(s): %s" % (len(errors), errors[0]))
    if abs(runtime - original.duration) > tolerance:
        issues.append("Runtime differs: original %.2fs, output %.2fs (limit %.1fs)"
                      % (original.duration, runtime, tolerance))

    a, b = original.chapters, out.chapters
    if len(a) != len(b):
        issues.append("Chapter count differs: original %d, output %d" % (len(a), len(b)))
    else:
        bad = []
        for i, (x, y) in enumerate(zip(a, b)):
            end_limit = LAST_CHAPTER_END_TOLERANCE if i == len(a) - 1 else CHAPTER_TOLERANCE
            if (x.title != y.title or abs(x.start - y.start) > CHAPTER_TOLERANCE
                    or abs(x.end - y.end) > end_limit):
                bad.append("#%d '%s' %.3f-%.3f became '%s' %.3f-%.3f"
                           % (i + 1, x.title, x.start, x.end, y.title, y.start, y.end))
        if bad:
            issues.append("%d chapter(s) differ, first: %s" % (len(bad), bad[0]))

    if original.has_cover and not out.has_cover:
        issues.append("Cover is missing")
    for tag in ("title", "artist", "album"):
        if original.tags.get(tag, "") != out.tags.get(tag, ""):
            issues.append("%s differs: original '%s', output '%s'" % (
                tag.capitalize(), original.tags.get(tag, ""), out.tags.get(tag, "")))
    return issues, runtime


# ---------------------------------------------------------------- whole book

def output_path(original, o):
    folder = os.path.abspath(o.output_dir) if o.output_dir else os.path.dirname(original)
    name = os.path.basename(original)
    if os.path.isdir(original):
        folder = folder if o.output_dir else original     # a folder's book is saved inside it
    else:
        name = os.path.splitext(name)[0]
    return os.path.join(folder, PREFIX + name + ".m4b")


def is_ours(path):
    name = os.path.basename(path).lower()
    return name.startswith((PREFIX.lower(), STAGED_PREFIX))


def maybe_several(folder):
    """Could the files in this folder be separate books? False if they are clearly parts of one."""
    parts = folder_parts(folder)
    if len(parts) < 2 or os.path.dirname(parts[0]) != folder:      # "CD 1", "CD 2" are one book
        return False
    names = [os.path.splitext(os.path.basename(p))[0] for p in parts]
    numbered = all(re.match(r"\d", n) for n in names) or len({re.sub(r"\d+", "", n).casefold() for n in names}) == 1
    return not numbered or sum(map(os.path.getsize, parts)) / len(parts) > 80e6


def collect_books(paths, separate=()):
    """Expand files and folders to a list of books. Folder scans skip CLEANED_ files.

    A folder of MP3s (also spread over "CD 1", "CD 2"...) is one book, listed as the folder,
    unless the folder is in `separate`: then every file in it is a book.
    """
    books = []
    separate = {os.path.normcase(os.path.abspath(f)) for f in separate}
    for p in paths:
        p = os.path.abspath(p)
        if os.path.isdir(p):
            for folder, dirs, names in os.walk(p):
                dirs.sort(key=_natural)
                files = [n for n in sorted(names, key=_natural) if not is_ours(n)]
                parts = folder_parts(folder)
                if parts:
                    # A lone MP3 is a book by itself, named after the file and not the folder.
                    books += parts if len(parts) == 1 or os.path.normcase(folder) in separate else [folder]
                    dirs[:] = [d for d in dirs if not DISC_FOLDER.fullmatch(d)]
                else:
                    books += [os.path.join(folder, n) for n in files if n.lower().endswith(MP4_TYPES)]
        elif (p.lower().endswith(".mp3") and os.path.normcase(os.path.dirname(p)) not in separate
              and len(folder_parts(os.path.dirname(p))) > 1):
            books.append(os.path.dirname(p))      # one of several: they belong together
        else:
            books.append(p)
    return list(dict.fromkeys(books))


def output_clashes(books, o):
    """Books that would overwrite the output of an earlier book in the same list."""
    seen, clashes = set(), []
    for book in books:
        key = os.path.normcase(output_path(book, o))
        if key in seen:
            clashes.append(book)
        seen.add(key)
    return clashes


def already_done(original, o, tools, runner, chapters=None):
    """True if a cleaned file exists and fits the original (same runtime and chapters).

    "chapters" if only the chosen chapters are missing from it.
    """
    final = output_path(original, o)
    if not os.path.isfile(final):
        return False
    try:
        a, b = open_book(original, tools, runner), probe(final, tools, runner)
        if chapters:
            set_chapters(a, chapters)
    except CleanerError:
        return False
    limit = RUNTIME_TOLERANCE_MULTI
    if a.joined:           # lengths from MP3 headers are only estimates
        limit += PAD_PER_PART * len(a.parts) + a.duration * 0.01
    if abs(a.duration - b.duration) > limit:
        return False
    if chapters:
        same = [c.title for c in a.chapters] == [c.title for c in b.chapters] and all(
            abs(x.start - y.start) <= CHAPTER_TOLERANCE for x, y in zip(a.chapters, b.chapters))
        return True if same else "chapters"
    return len(a.chapters) == len(b.chapters)


def time_left(elapsed, fraction, length=0.0, waiting=()):
    """Seconds left, or None while it is too early to say.

    elapsed and fraction describe the current book, length is its runtime, and waiting holds the
    runtimes of the books still to come. Returns (this book, whole queue).
    """
    if fraction < 0.08 or elapsed < 3:
        return None
    total = elapsed / fraction
    rest = sum(waiting) * total / length if length > 0 else 0.0
    return total - elapsed, total - elapsed + rest


def check_disk_space(needs):
    """needs: list of (folder, bytes). Adds up folders on the same drive."""
    totals = {}
    for folder, size in needs:
        drive = os.stat(folder).st_dev
        old = totals.get(drive, (folder, 0))
        totals[drive] = (old[0], old[1] + size)
    for folder, size in totals.values():
        free = shutil.disk_usage(folder).free
        if free < size:
            raise CleanerError("Not enough disk space for %s: need about %.1f GB, %.1f GB free."
                               % (folder, size / 1e9, free / 1e9))


def _remove(path):
    """Windows can hold a file briefly after its process is killed, so retry."""
    for _ in range(20):
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.exists(path):
                os.remove(path)
            return True
        except OSError:
            time.sleep(0.25)
    return False


def _swap_in(staged, final):
    for attempt in range(5):
        try:
            os.replace(staged, final)
            return
        except PermissionError:
            if attempt == 4:
                raise CleanerError("Cannot replace %s. Close any player using it and try again."
                                   % os.path.basename(final))
            time.sleep(0.3)


def original_of(path):
    """The original that a CLEANED_ file was made from, if it is in the same folder, or ""."""
    folder, name = os.path.split(path)
    name = os.path.splitext(name[len(PREFIX):])[0]
    if os.path.basename(folder).lower() == name.lower() and folder_parts(folder):
        return folder
    stem = os.path.join(folder, name)
    return next((stem + e for e in (".m4b", ".m4a", ".mp3") if os.path.isfile(stem + e)), "")


def check_input(path):
    """Raises CleanerError if this file must not be processed."""
    name = os.path.basename(path)
    folder = os.path.dirname(path)
    if name.lower().startswith(PREFIX.lower()):
        original = original_of(path)
        if original:
            raise CleanerError("%s is already cleaned. Use the original instead: %s"
                               % (name, original))
        raise CleanerError("%s is already cleaned and its original is not in the folder. "
                           "Cleaning it again would lose quality, so nothing was done. "
                           "Put the original back and use that." % name)
    if os.path.isdir(path):
        if not folder_parts(path):
            raise CleanerError("No audiobook files found in %s" % path)
        return
    if not name.lower().endswith((*MP4_TYPES, ".mp3")):
        raise CleanerError("Not an audiobook file (.m4b, .m4a or .mp3): %s" % name)
    if not os.path.isfile(path):
        if os.path.isfile(os.path.join(folder, PREFIX + name)):
            raise CleanerError("The original %s is missing; only the %s copy exists. "
                               "Put the original back first." % (name, PREFIX))
        raise CleanerError("File not found: %s" % path)


def process_book(original, options, tools, runner=None, log=None, progress=None, chapters=None,
                 details=None):
    """Process one book. Always returns a Result; never raises for a bad book.

    chapters: [(start second, title)] to use instead of the book's own.
    details: {name: text} to change, see write_details().

    log(text) and progress(fraction 0-1, text) may be called from worker threads.
    """
    return _guarded(original, runner, log, progress, lambda original, *rest: _process(
        original, options, tools, *rest, chapters, details))


def add_chapters(finished, chapters, tools, runner=None, log=None, progress=None):
    """Put a chapter list on a finished CLEANED_ file. The sound is copied, never encoded again.

    Needs no original. The new file is checked before it replaces the old one. Returns a Result.
    """
    return _guarded(finished, runner, log, progress, lambda finished, *rest: _add_chapters(
        finished, chapters, tools, *rest))


def _add_chapters(finished, chapters, tools, runner, log, progress, result, leftovers):
    if not is_ours(finished):
        raise CleanerError("Only a %s file can be changed, never an original." % PREFIX)
    info = probe(finished, tools, runner)
    set_chapters(info, chapters)
    folder = os.path.dirname(finished)
    result.size_before, result.runtime_before = os.path.getsize(finished), info.duration
    check_disk_space([(folder, result.size_before * 1.05 + 50e6)])
    work_dir = tempfile.mkdtemp(prefix="abclean_")
    leftovers.append(work_dir)
    staged = os.path.join(folder, STAGED_PREFIX + uuid.uuid4().hex[:8] + ".tmp.m4b")
    leftovers.append(staged)
    log("Adding %d chapters to %s (the sound is not touched)" % (len(info.chapters), os.path.basename(finished)))
    rewrite_chapters(finished, info.chapters, staged, work_dir, tools, runner,
                     lambda s: progress(min(s / info.duration, 1) * 0.1, "Adding chapters"))
    issues, result.runtime_after = verify(info, staged, RUNTIME_TOLERANCE_SINGLE, tools, runner,
                                          lambda f: progress(0.1 + min(f, 1.0) * 0.89, "Checking the file"))
    if issues:
        result.issues += issues
        return
    result.size_after = os.path.getsize(staged)
    runner.check()
    _swap_in(staged, finished)
    result.output, result.status = finished, "PASS"
    progress(1.0, "Done")


def set_details(finished, details, tools, runner=None, log=None):
    """Change title, author, cover... of a finished CLEANED_ file. Sound and chapters stay. Returns a Result."""
    return _guarded(finished, runner, log, None, lambda finished, *rest: _set_details(
        finished, details, tools, *rest))


def _set_details(finished, details, tools, runner, log, progress, result, leftovers):
    if not is_ours(finished):
        raise CleanerError("Only a %s file can be changed, never an original." % PREFIX)
    before = probe(finished, tools, runner)
    folder, size = os.path.dirname(finished), os.path.getsize(finished)
    result.size_before = result.size_after = size
    result.runtime_before, want = before.duration, with_details(before, details)
    check_disk_space([(folder, size + 50e6)])
    staged = os.path.join(folder, STAGED_PREFIX + uuid.uuid4().hex[:8] + ".tmp.m4b")
    leftovers.append(staged)
    log("Changing the details of %s (the sound is not touched)" % os.path.basename(finished))
    shutil.copyfile(finished, staged)
    write_details(staged, details)
    # The sound lies before the index and was copied as it is, so only the index needs checking.
    after = probe(staged, tools, runner)
    result.runtime_after = after.duration
    if (_read_moov(staged)[0] != _read_moov(finished)[0] or after.chapters != before.chapters
            or after.duration != before.duration):
        result.issues.append("The sound or chapters changed")
    for tag in ("title", "artist", "album"):
        if want.tags.get(tag, "") != after.tags.get(tag, ""):
            result.issues.append("%s was not saved" % tag.capitalize())
    if want.has_cover and not after.has_cover:
        result.issues.append("Cover is missing")
    if result.issues:
        return
    result.size_after = os.path.getsize(staged)
    runner.check()
    _swap_in(staged, finished)
    result.output, result.status = finished, "PASS"


def _guarded(path, runner, log, progress, work):
    """Runs one job on a book: turns errors into a Result and removes temporary files."""
    runner = runner or Runner()
    log = log or (lambda text: None)
    progress = progress or (lambda fraction, text: None)
    original = os.path.abspath(path)
    result = Result(source=original)
    began = time.monotonic()
    leftovers = []
    try:
        work(original, runner, log, progress, result, leftovers)
    except Cancelled:
        result.status = "CANCELLED"
    except Exception as e:
        result.status = "CANCELLED" if runner.cancelled else "FAIL"
        if not runner.cancelled:
            known = isinstance(e, CleanerError)
            result.issues.append(str(e) if known else "%s: %s" % (type(e).__name__, e))
    finally:
        for path in leftovers:
            if not _remove(path):
                result.warnings.append("Could not delete temporary file: %s" % path)
        result.elapsed = time.monotonic() - began
    for w in result.warnings:
        log("Warning: " + w)
    for i in result.issues:
        log("Problem: " + i)
    log("%s: %s" % (result.status, os.path.basename(original)))
    return result


def make_preview(original, o, start, seconds, dest_dir, tools, runner, gain_cache=None):
    """Write before.wav, after.wav and matched.wav for one spot. Returns the numbers as a dict.

    matched.wav is "after" turned to the loudness of "before", to judge the cleaning alone.

    The sample gets the same filters, gain and AAC bitrate as a full run. gain_cache (a dict)
    skips measuring the whole book again when only the spot changed.
    """
    info = open_book(original, tools, runner)
    source, start, length = find_spot(info.parts, max(0.0, min(start, info.duration - seconds)))
    seconds = min(seconds, length)
    start = max(0.0, min(start, length - seconds))
    gain_cache = {} if gain_cache is None else gain_cache

    def measured(filters):
        key = (original, os.path.getmtime(original), filters)
        if key not in gain_cache:
            gain_cache[key] = measure_loudness(info.parts, info.duration, tools, runner, filters)
        return gain_cache[key]
    filters = clean_filters(o, info.sample_rate, measured("") if o.buzz_on else -20.0)
    gain = o.volume_db if o.volume_mode == "fixed" else 0.0
    if o.volume_mode == "auto":
        gain = max(-MAX_AUTO_GAIN_DB, min(MAX_AUTO_GAIN_DB, o.target_lufs - measured(filters)))
    if gain:
        filters = ",".join(x for x in (filters, volume_filter(gain)) if x)

    before = os.path.join(dest_dir, "before.wav")
    after = os.path.join(dest_dir, "after.wav")
    encoded = os.path.join(dest_dir, "after.m4a")
    preroll = min(PREROLL_SECONDS, start)
    trim = "atrim=start=%.3f:end=%.3f,asetpts=PTS-STARTPTS" % (preroll, preroll + seconds)
    seek = ["-ss", "%.3f" % (start - preroll), "-t", "%.3f" % (preroll + seconds + 1)]
    wav = [tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+error", "-y"]
    _run_ffmpeg([*wav, *seek, "-i", source, "-map", "0:a:0", "-af", trim, "-c:a", "pcm_s16le",
                 before], runner, "Preview")
    _run_ffmpeg(_encode_args(tools, source, ",".join(x for x in (filters, trim) if x),
                             choose_bitrate(info, o)[0], encoded, seek), runner, "Preview")
    _run_ffmpeg([*wav, "-i", encoded, "-c:a", "pcm_s16le", after], runner, "Preview")
    os.remove(encoded)
    numbers = {"gain": gain, "before": None, "after": None}
    match = 0.0
    try:
        numbers["before"] = measure_loudness(before, seconds, tools, runner)
        numbers["after"] = measure_loudness(after, seconds, tools, runner)
        match = numbers["before"] - numbers["after"]
    except CleanerError:
        pass        # a silent spot: nothing to match
    _run_ffmpeg([*wav, "-i", after, "-af", "volume=%.2fdB" % match, "-c:a", "pcm_s16le",
                 os.path.join(dest_dir, "matched.wav")], runner, "Preview")
    return numbers


def _process(original, o, tools, runner, log, progress, result, leftovers, chapters=None,
             details=None):
    check_input(original)
    final = output_path(original, o)
    out_dir = os.path.dirname(final)
    if not os.path.isdir(out_dir):
        raise CleanerError("Output folder not found: %s" % out_dir)
    if o.volume_mode not in ("off", "fixed", "auto"):
        raise CleanerError("Unknown volume mode: %s" % o.volume_mode)
    if o.repair_only and not os.path.isfile(final):
        raise CleanerError("Repair needs an existing cleaned file, not found: %s" % final)
    if o.repair_only and not chapters and not original.lower().endswith(MP4_TYPES):
        raise CleanerError("Repair only works when the original is an .m4b or .m4a file.")

    progress(0.0, "Reading book")
    info = open_book(original, tools, runner)
    if chapters:
        if o.repair_only and info.joined:      # MP3 headers are often wrong, so count
            info.duration = sum(decode_check(p, tools, runner)[0] for p, _ in info.parts) or info.duration
        set_chapters(info, chapters)

    def fingerprint():
        return [(s.st_size, s.st_mtime_ns) for s in (os.stat(p) for p, _ in info.parts)]
    before = fingerprint()
    result.size_before = info.size
    result.runtime_before = info.duration

    filters, bitrate = "", 0
    chunks = [(0.0, info.duration)]
    pieces = [1] * len(info.parts)      # joined books: how many pieces each file is cut into
    if o.repair_only:
        need_out, need_temp = os.path.getsize(final), 0
    else:
        filters = clean_filters(o, info.sample_rate)
        if not filters and (o.volume_mode == "off" or (o.volume_mode == "fixed" and not o.volume_db)):
            raise CleanerError("Every audio option is off, so there is nothing to do.")
        bitrate, note = choose_bitrate(info, o)
        if note:
            result.warnings.append(note)
        result.bitrate = bitrate
        if info.joined:
            log("%d file(s) will become one book" % len(info.parts))
            if o.multicore:
                pieces = plan_pieces(info.parts, o.jobs)
        elif o.multicore:
            chunks = plan_chunks(info.chapters, info.duration, o.jobs, info.sample_rate)
            if len(chunks) < 2:
                log("Too short or too few chapters to split; using one core.")
        result.chunks = len(chunks)
        need_out = bitrate / 8 * info.duration
        need_temp = need_out if len(chunks) > 1 or info.joined or info.own_chapters else 0
        need_temp += sum(os.path.getsize(p) for (p, _), n in zip(info.parts, pieces) if n > 1)

    temp_root = o.temp_dir or tempfile.gettempdir()
    margin = 50e6
    check_disk_space([(out_dir, need_out * 1.1 + margin), (temp_root, need_temp * 1.1 + margin)])

    work_dir = tempfile.mkdtemp(prefix="abclean_", dir=temp_root)
    leftovers.append(work_dir)
    staged = os.path.join(out_dir, STAGED_PREFIX + uuid.uuid4().hex[:8] + ".tmp.m4b")
    leftovers.append(staged)

    # Where checking starts on the progress bar, from timed runs, so the time left stays steady.
    workers = min(o.jobs, sum(pieces)) if info.joined and o.multicore else 1
    checked_from = 0.1 if o.repair_only else 0.64 if len(chunks) > 1 or workers > 1 else 0.88
    if o.repair_only and info.own_chapters:
        log("Adding %d chapters to %s (no re-encode)" % (len(info.chapters), os.path.basename(final)))
        rewrite_chapters(final, info.chapters, staged, work_dir, tools, runner,
                         lambda s: progress(min(s / info.duration, 1) * 0.1, "Adding chapters"))
    elif o.repair_only:
        log("Copying audio from %s (no re-encode)" % os.path.basename(final))
        _run_ffmpeg([tools.ffmpeg, *FFMPEG_QUIET, "-loglevel", "level+error", "-y", "-i", final,
                     "-i", original, "-map", "0:a:0", *metadata_args(1),
                     "-c:a", "copy", staged], runner, "Audio copy",
                    lambda s: progress(min(s / info.duration, 1) * 0.1, "Copying audio"))
    else:
        progress(0.01, "Measuring loudness")
        try:
            result.loudness_before = measure_loudness(info.parts, info.duration, tools, runner)
        except CleanerError as e:
            result.warnings.append(str(e))
        if o.buzz_on and result.loudness_before is not None:
            filters = clean_filters(o, info.sample_rate, result.loudness_before)
        gain = 0.0
        if o.volume_mode == "fixed":
            gain = o.volume_db
        elif o.volume_mode == "auto":
            cleaned = measure_loudness(info.parts, info.duration, tools, runner, filters)
            gain = o.target_lufs - cleaned
            limited = max(-MAX_AUTO_GAIN_DB, min(MAX_AUTO_GAIN_DB, gain))
            if limited != gain:
                result.warnings.append("Needs %+.1f dB to reach the target; limited to %+.1f dB."
                                       % (gain, limited))
            gain = limited
            log("Loudness after cleaning: %.1f LUFS, gain %+.1f dB" % (cleaned, gain))
        result.gain_db = gain
        if o.volume_mode == "auto" or gain:
            filters = ",".join(x for x in (filters, volume_filter(gain)) if x)

        log("Encoding at %dk, %s" % (round(bitrate / 1000), "%d parts at once" % max(len(chunks), workers)
                                     if len(chunks) > 1 or workers > 1 else "single stream"))

        def on_encode(fraction):
            progress(0.02 + min(fraction, 1.0) * (checked_from - 0.03), "Encoding")

        if info.joined:
            info, errors = encode_joined(info, filters, bitrate, staged, workers, work_dir,
                                         tools, runner, on_encode, pieces,
                                         -45.0 if result.loudness_before is None else result.loudness_before - 22)
            result.runtime_before, result.chunks = info.duration, sum(pieces)
        elif len(chunks) > 1:
            errors = encode_multi(info, filters, bitrate, staged, chunks, work_dir,
                                  tools, runner, on_encode)
        else:
            errors = encode_single(info, filters, bitrate, staged, tools, runner, on_encode)
        if errors:
            result.warnings.append("The original has %d damaged spot(s), first: %s"
                                   % (len(errors), errors[0]))

    progress(checked_from, "Copying chapters, cover and tags")
    log("Copying chapters, cover and tags")
    if not info.joined:
        if info.own_chapters and not o.repair_only:
            plain = os.path.join(work_dir, "plain.m4b")
            shutil.move(staged, plain)
            rewrite_chapters(plain, info.chapters, staged, work_dir, tools, runner)
            _remove(plain)
        copy_metadata(info, staged)
    if details:
        write_details(staged, details)
        info = with_details(info, details)

    log("Verifying")
    # A file being repaired may have been made multi-core, so it gets the wider limit.
    wide = o.repair_only or len(chunks) > 1
    limit = RUNTIME_TOLERANCE_MULTI if wide else RUNTIME_TOLERANCE_SINGLE
    if info.joined:
        limit += PAD_PER_PART * sum(pieces)
    issues, runtime = verify(info, staged, limit,
                             tools, runner,
                             lambda f: progress(
                                 checked_from + min(f, 1.0) * (0.98 - checked_from), "Verifying"))
    result.runtime_after = runtime
    if fingerprint() != before:
        issues.append("The original file changed while it was being processed")
    if issues:
        result.issues += issues
        return

    try:
        result.loudness_after = measure_loudness(staged, runtime, tools, runner)
    except CleanerError as e:
        result.warnings.append(str(e))
    result.size_after = os.path.getsize(staged)
    runner.check()
    _swap_in(staged, final)
    result.output = final
    result.status = "PASS"
    progress(1.0, "Done")
