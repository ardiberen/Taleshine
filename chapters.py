"""Finds and reads chapter lists. No GUI imports.

Narrators pause longer before a chapter, but also at scene breaks. So the words after each long
pause are read with speech recognition (FFmpeg's whisper filter) to tell the two apart. Some
narrators say "Chapter Six", others only "Six", so bare numbers count when they follow in order.
"""
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

import core

MIN_PAUSE = 2.0              # seconds; shorter pauses are only tried where a number is missing
SHORT_PAUSE = 1.2
MAX_CLIPS = 1500
CLIP_SECONDS = 7
HEADING_PAUSE = 1.0          # the pause that ends a heading; "Chapter One" and its title are closer than this
TITLE_SECONDS = 9            # a heading is spoken on its own and is shorter than this
MAX_GUESSES = 40             # unticked "might be a chapter" rows


@dataclass
class Found:
    start: float
    title: str
    sure: bool = True        # ticked in the list
    heard: str = ""


@dataclass
class Pause:
    start: float
    end: float
    room: float = 0.0        # seconds of speech until the next HEADING_PAUSE
    heard: str = ""

    @property
    def length(self):
        return self.end - self.start


# ---------------------------------------------------------------- pasted lists

_TIME = re.compile(r"(?<![\d:.])(?:(\d{1,3}):)?(\d{1,3}):(\d{2})(?:[.,](\d{1,3}))?(?![\d:])")


def parse_list(text):
    """Chapters from pasted lines such as '1:02:03 The Title' or 'The Title - 62:03'."""
    found = []
    for line in text.splitlines():
        m = _TIME.search(line)
        if not m:
            continue
        h, mins, secs, part = m.groups()
        at = int(h or 0) * 3600 + int(mins) * 60 + int(secs) + float("0." + (part or "0"))
        before, after = line[:m.start()], line[m.end():]
        after = _TIME.sub("", after)                 # an end time or length on the same line
        title = after if re.search(r"\w", after) else before
        title = re.sub(r"\s+", " ", title).strip(" \t-–—|•*[](),;:=>")
        found.append(Found(at, title))
    found.sort(key=lambda f: f.start)
    found = [f for i, f in enumerate(found) if not i or f.start > found[i - 1].start]
    for i, f in enumerate(found):
        f.title = f.title or "Chapter %d" % (i + 1)
    return found


def parse_time(text):
    """'1:02:03' or '62:03' as seconds, or None."""
    m = _TIME.fullmatch(text.strip())
    return parse_list(m.group())[0].start if m else None


def show_time(seconds):
    s = int(seconds)
    return "%d:%02d:%02d" % (s // 3600, s // 60 % 60, s % 60)


# ---------------------------------------------------------------- understanding what was said

_UNITS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
          "sixteen seventeen eighteen nineteen").split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_WORD = {w: i for i, w in enumerate(_UNITS)} | {w: 20 + 10 * i for i, w in enumerate(_TENS)}
_NAMED = ("prolog(?:ue)?|epilogues?|postscript|introduction|foreword|preface|appendix|interlude|afterword|prelude|"
          "author's note|acknowledgements|acknowledgments")


def read_number(text):
    """(number, rest) when the text starts with one, else (None, text)."""
    m = re.match(r"(\d{1,3})(?![\d,]\d|\d)", text)
    if m:
        return int(m.group(1)), text[m.end():]
    total, rest, last = None, text, 100
    while m := re.match(r"[\s-]*(?:and\s+)?([a-z]+)", rest, re.I):
        word = m.group(1).lower()
        if word == "hundred" and total and total < 10:
            total, last = total * 100, 100
        elif word in _WORD and (total is None or _WORD[word] < min(last, 10) or last == 100):
            total, last = (total or 0) + _WORD[word], _WORD[word]
        else:
            break
        rest = rest[m.end():]
    return (total, rest) if total else (None, text)


def _roman(text):
    """Like read_number, for 'VII' (only trusted straight after the word Chapter or Part)."""
    m = re.match(r"(?=[IVXLC])(C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})\b", text)
    if not m or not m.group():
        return None, text
    values = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
    n = [values[c] for c in m.group()]
    return sum(-a if a < b else a for a, b in zip(n, n[1:] + [0])), text[m.end():]


def read_heading(text):
    """(kind, number, rest). kind is 'chapter', 'part', 'named', 'number' or ''."""
    text = text.strip().lstrip("\"'“‘-–. ")
    m = re.match(r"(chapter|part|book)\b[\s,.:]*", text, re.I)
    if m:
        number, rest = read_number(text[m.end():])
        if number is None:
            number, rest = _roman(text[m.end():])
        if number is not None:
            return "chapter" if m.group(1).lower() == "chapter" else m.group(1).lower(), number, rest
    m = re.match(r"(%s)\b" % _NAMED, text, re.I)
    if m:
        return "named", None, text
    number, rest = read_number(text)
    if number and (not rest.strip() or rest[0] in ".,:;!?\"”"):
        return "number", number, rest
    return "", None, text


def _tidy(text):
    text = re.sub(r"\s+", " ", text).strip(" .,:;-–\"“”")
    text = re.sub(r"^prolog\b", "Prologue", text, flags=re.I)
    return text[:1].upper() + text[1:]


def _in_order(numbered):
    """The best run of rising numbers. numbered: (pause index, number, weight), in book order."""
    best = []
    for i, (_, n, w) in enumerate(numbered):
        score, before = w - min(n - 1, 10) * 0.2, None
        for j in range(i):
            step = n - numbered[j][1]
            if step > 0 and best[j][0] + w - min(step - 1, 10) * 0.4 > score:
                score, before = best[j][0] + w - min(step - 1, 10) * 0.4, j
        best.append((score, before))
    if not best:
        return []
    at, chain = max(range(len(best)), key=lambda i: best[i][0]), []
    while at is not None:
        chain.append(numbered[at])
        at = best[at][1]
    return chain[::-1]


# ---------------------------------------------------------------- listening

def find_pauses(info, tools, runner, level, on_fraction=lambda f: None, copy_to=""):
    """Every pause of HEADING_PAUSE or longer. level: dB that counts as silence.

    Jumping around in a long MP3 is slow, because it is read from the start each time. With
    copy_to (a folder), MP3s are also copied into a format with an index, and info.parts
    is changed to those copies.
    """
    small, offset, parts = [], 0.0, []
    for path, length in info.parts:
        copy, extra = path, []
        if copy_to and path.lower().endswith(".mp3"):
            copy = os.path.join(copy_to, "%d.mka" % len(parts))
            extra = ["-map", "0:a:0", "-c", "copy", copy]
        parts.append((copy, length))
        began = [None]

        def on_line(line, offset=offset, began=began):
            key, _, value = line.partition("=")
            if key == "lavfi.silence_start":
                began[0] = float(value)
                on_fraction(min(1.0, (offset + began[0]) / info.duration))
            elif key == "lavfi.silence_end" and began[0] is not None:
                small.append(Pause(offset + max(0.0, began[0]), offset + float(value)))
                began[0] = None
        code, _, err = runner.run(
            [tools.ffmpeg, "-hide_banner", "-nostats", "-loglevel", "error", "-i", path, "-map", "0:a:0",
             "-af", "aresample=8000,silencedetect=n=%.1fdB:d=0.6,ametadata=mode=print:file=-" % level,
             "-f", "null", "-", *extra], on_line=on_line)
        if code:
            raise core.CleanerError("Could not look for pauses: %s" % err.strip()[-300:])
        offset += length
    info.parts = parts
    ends = info.duration
    for p in reversed(small):
        p.room = ends - p.end
        if p.length >= HEADING_PAUSE:
            ends = p.start
    return [p for p in small if p.length >= HEADING_PAUSE]


class Listener:
    """Reads out what is said at a spot in the book."""

    def __init__(self, info, tools, runner, model):
        self.info, self.tools, self.runner = info, tools, runner
        self.folder, self.model = os.path.split(model)
        self.gpu = True

    def _run(self, at, seconds, gpu):
        path, start, _ = core.find_spot(self.info.parts, at)
        chain = ("aresample=16000,apad=pad_dur=1,whisper=model=%s:language=en:queue=%d:use_gpu=%s:"
                 "destination=pipe\\\\:1" % (self.model, seconds + 3, "true" if gpu else "false"))
        # run from the model's folder: a full Windows path is hard to quote inside a filter
        return self.runner.run([self.tools.ffmpeg, "-v", "error", "-ss", "%.3f" % max(0.0, start - 0.3),
                                "-t", "%.3f" % seconds, "-i", os.path.abspath(path), "-map", "0:a:0", "-af", chain,
                                "-f", "null", "-"], cwd=self.folder)

    def hear(self, at, seconds=CLIP_SECONDS):
        code, out, err = self._run(at, seconds, self.gpu)
        if code and self.gpu:            # some graphics drivers fail, so carry on without
            self.gpu = False
            code, out, err = self._run(at, seconds, False)
        if code:
            raise core.CleanerError("Speech recognition failed: %s" % err.strip()[-300:])
        return " ".join(re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", out).split())


def has_speech(tools, runner):
    """Can this FFmpeg recognise speech?"""
    code, out, _ = runner.run([tools.ffmpeg, "-hide_banner", "-filters"])
    return code == 0 and bool(re.search(r"^\s*\S+\s+whisper\s", out, re.M))


def make_clip(info, at, seconds, dest, tools, runner):
    """A few seconds of the original as a WAV, to check a spot by ear."""
    path, start, _ = core.find_spot(info.parts, at)
    code, _, err = runner.run([tools.ffmpeg, "-v", "error", "-y", "-ss", "%.3f" % start, "-t", "%.3f" % seconds,
                               "-i", path, "-map", "0:a:0", "-c:a", "pcm_s16le", dest])
    if code:
        raise core.CleanerError("Could not play that spot: %s" % err.strip()[-200:])


# ---------------------------------------------------------------- finding chapters

def find(info, tools, runner, model="", on_progress=lambda fraction, text: None, workers=4, temp_dir=""):
    """Suggested chapters for a book. Without a model only the longest pauses are offered."""
    work_dir = tempfile.mkdtemp(prefix="abclean_", dir=temp_dir or None)
    try:
        if model:
            mp3s = sum(os.path.getsize(p) for p, _ in info.parts if p.lower().endswith(".mp3"))
            core.check_disk_space([(work_dir, mp3s * 1.1)])
        return _find(replace(info), tools, runner, model, on_progress, workers, work_dir)
    finally:
        core._remove(work_dir)


def _find(info, tools, runner, model, on_progress, workers, work_dir):
    on_progress(0.0, "Looking for pauses")
    loudness = core.measure_loudness(info.parts, info.duration, tools, runner)
    share = 0.3 if model else 1.0
    pauses = find_pauses(info, tools, runner, max(-60.0, loudness - 22),
                         lambda f: on_progress(f * share, "Looking for pauses"),
                         work_dir if model else "")
    if not model:
        return _by_length(pauses)
    long = sorted((p for p in pauses if p.length >= MIN_PAUSE), key=lambda p: -p.length)[:MAX_CLIPS]
    if not pauses or pauses[0].start > 1:            # nothing to pause after at the very start
        begin = Pause(-MIN_PAUSE, 0.0, pauses[0].start if pauses else info.duration)
        pauses.insert(0, begin)
        long.append(begin)
    listener = Listener(info, tools, runner, model)
    done = [0]

    def hear(todo, low, high):
        done[0] = 0

        def one(p):
            p.heard = listener.hear(p.end)
            done[0] += 1
            on_progress(low + (high - low) * done[0] / len(todo), "Listening for chapters")
        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(one, todo))
    if long:
        hear(long, 0.3, 0.85)
    long.sort(key=lambda p: p.start)
    chain = _chain(long)
    # a number is missing: listen to the shorter pauses in that stretch too
    extra = [p for a, b in zip(chain, chain[1:]) if b[1] - a[1] > 1
             for p in pauses if a[0].end < p.start < b[0].start and not p.heard
             and p.length >= SHORT_PAUSE][:MAX_CLIPS // 3]
    if extra:
        hear(extra, 0.85, 0.95)
        long = sorted(long + extra, key=lambda p: p.start)
        chain = _chain(long)
    after = {id(p): q for p, q in zip(pauses, pauses[1:])}
    on_progress(0.95, "Looking for missing chapters")
    chain = _fill(chain, pauses, after, listener, workers)
    known = {id(p) for p in long}
    long = sorted(long + [p for p, _, _ in chain if id(p) not in known], key=lambda p: p.start)
    on_progress(0.97, "Reading the titles")
    return _suggest(long, chain, listener, workers, after)


def _fill(chain, pauses, after, listener, workers):
    """Look for missing numbers again.

    Speech recognition tends to skip a lone "Ten" and start at the next sentence, so words that
    stand alone between two pauses are heard once more without what follows.
    """
    if len(chain) < 4:
        return chain
    def middle(values):
        return sorted(values)[len(values) // 2]
    usual = middle([p.length for p, _, _ in chain])
    follow = middle([after[id(p)].length if id(p) in after else 0 for p, _, _ in chain])
    short = middle([p.room for p, _, _ in chain]) < 1.5      # numbers stand alone in this book
    gaps = [(a[0].end, b[0].start, range(a[1] + 1, b[1])) for a, b in zip(chain, chain[1:]) if b[1] - a[1] > 1]
    if 1 < chain[0][1] <= 4:
        gaps.insert(0, (-1.0, chain[0][0].start, range(1, chain[0][1])))
    gaps = [(start, end, wanted, [p for p in pauses if start < p.start < end and p.room <= 1.6
                                  and p.length >= min(MIN_PAUSE, usual - 0.6) and id(p) in after
                                  and after[id(p)].length >= SHORT_PAUSE
                                  and read_heading(p.heard)[0] in ("", "number")][:60]) for start, end, wanted in gaps]
    alone = {}
    with ThreadPoolExecutor(workers) as pool:
        todo = [p for gap in gaps for p in gap[3]]
        for p, said in zip(todo, pool.map(lambda p: listener.hear(p.end, p.room + 0.5), todo)):
            alone[id(p)] = read_heading(said)
    for _, _, wanted, near in gaps:
        heard = _in_order([(p, alone[id(p)][1], 1) for p in near if alone[id(p)][1] in wanted])
        left = [n for n in wanted if n not in [h[1] for h in heard]]
        # Not understood, but spoken with exactly the pauses this narrator gives every number.
        alike = [p for p in near if short and all(p is not h[0] for h in heard)
                 and abs(p.length - usual) < 0.45 and abs(after[id(p)].length - follow) < 0.45]
        if left and len(alike) == len(left):
            both = sorted(heard + [(p, n, 1) for p, n in zip(alike, left)], key=lambda c: c[0].start)
            if [c[1] for c in both] == sorted(c[1] for c in both):
                heard = both
        chain = chain + heard
    return sorted(chain, key=lambda c: c[0].start)


def _chain(pauses):
    """The numbered chapters: [(pause, number, weight)]. Numbers may start again in every part."""
    whole = _one_chain(pauses)
    parts = [p.start for p in pauses if read_heading(p.heard)[0] in ("part", "book")]
    if len(parts) < 2:
        return whole
    runs = [_one_chain([p for p in pauses if a < p.start < b], 2) for a, b in zip(parts, parts[1:] + [float("inf")])]
    runs = [r for r in runs if r and r[0][1] <= 2 and r[-1][1] - r[0][1] < len(r) + 2]
    restarted = [c for r in runs for c in r]
    return restarted if len(runs) >= 3 and len(restarted) > len(whole) else whole


def _one_chain(pauses, least=4):
    numbered = []
    for p in pauses:
        kind, number, _ = read_heading(p.heard)
        if number and kind in ("chapter", "number"):
            numbered.append((p, number, 2 if kind == "chapter" else 1))
    chain = _in_order(numbered)
    # with a number missing, "15 of the..." is enough even though it could start a sentence
    for (a, n, _), (b, m, _) in list(zip(chain, chain[1:])):
        for want in range(n + 1, m):
            near = [p for p in pauses if a.end < p.start < b.start and p.room <= TITLE_SECONDS
                    and read_number(p.heard.strip(" \"'“."))[0] == want]
            if near:
                chain.append((near[0], want, 1))
    chain.sort(key=lambda c: c[1])
    # a few stray numbers are not a chapter list
    return chain if len(chain) >= least or any(w == 2 for _, _, w in chain) else []


def _by_length(pauses):
    pauses = sorted(pauses, key=lambda p: -p.length)[:MAX_GUESSES * 2]
    pauses.sort(key=lambda p: p.start)
    return [Found(max(0.0, p.end - 0.5), "Chapter %d" % (i + 1)) for i, p in enumerate(pauses)]


def _suggest(pauses, chain, listener, workers, after):
    picked = {id(p): (p, "Chapter %d" % n) for p, n, _ in chain}
    for p in pauses:
        kind, number, rest = read_heading(p.heard)
        if id(p) in picked or p.length < 1.5:
            continue
        if kind == "chapter":            # numbering may start again in each part
            picked[id(p)] = (p, "Chapter %d" % number)
        elif kind in ("part", "book"):
            picked[id(p)] = (p, "%s %d" % (kind.capitalize(), number))
        elif kind == "named" and p.room <= TITLE_SECONDS:
            picked[id(p)] = (p, "")
    usual = sorted(p.length for p, _ in picked.values())
    usual = usual[len(usual) // 2] if len(usual) >= 3 else 3.0
    guesses = []
    # A narrator who only says "Six" also reads short quotes on their own, so those stay unticked.
    says_chapter = sum(w == 2 for _, _, w in chain) * 2 >= len(chain)
    for p in pauses:
        if id(p) not in picked and p.length >= usual - 0.25:
            if any(0 < p.start - q.start < 20 for q, _ in picked.values()):
                continue                 # the first words after a heading
            leads = any(0 < q.start - p.start < 15 for q, _ in picked.values())   # a heading comes next
            if says_chapter and p.room <= 5 and not re.match(r"(the )?end of", p.heard, re.I) and (leads or "," not in p.heard[:40]):   # a few words alone: probably a title
                picked[id(p)] = (p, "")
            else:
                guesses.append(p)

    def title(item):
        p, name = item
        said = p.heard
        alone = p.room <= TITLE_SECONDS
        if alone and p.room >= 1:        # hear only the heading, not the sentence after it
            said = listener.hear(p.end, p.room + 0.6) or said
        kind, number, rest = read_heading(said)
        if not name:
            rest = said
        elif number is None:
            rest = ""
        if not name and kind == "named" and len(said.split()) > 8:
            rest = said.split()[0]       # "Prologue" and then the story itself
            return Found(max(0.0, p.end - 0.5), _tidy(rest), True, p.heard)
        rest = _tidy(rest) if alone and p.room >= 1 and len(rest.split()) <= (9 if kind == "number" else 16) else ""
        q = after.get(id(p))
        if name and not rest and p.room < 2.5 and q and q.length < 3 and 0.6 <= q.room <= 6:
            rest = _tidy(listener.hear(q.end, q.room + 0.6))     # "Chapter One" ... "The Title"
            if len(rest.split()) > (9 if kind == "number" else 16):
                rest = ""
        if read_number(rest)[0] and not read_number(rest)[1].strip(" ."):
            rest = ""                    # the next number, not a title
        return Found(max(0.0, p.end - 0.5), ": ".join(x for x in (name, rest) if x) or _tidy(said)[:60],
                     True, p.heard)
    with ThreadPoolExecutor(workers) as pool:
        found = list(pool.map(title, picked.values()))
    # "Chapter 5 of My Book, by the Author" on every chapter is not a title
    names = [f.title.partition(": ")[2].lower()[:12] for f in found]
    for f, name in zip(found, names):
        if name and names.count(name) >= 3:
            f.title = f.title.partition(": ")[0]
    # Titles on only a few chapters are really the first words of those chapters.
    numbered = [f for f in found if f.title.startswith("Chapter ")]
    if sum(": " in f.title for f in numbered) * 2 < len(numbered):
        for f in numbered:
            f.title = f.title.partition(": ")[0]
    # still-missing numbers: offer the longest pause in that stretch, unticked
    used = {id(p) for p in guesses}
    for (a, n, _), (b, m, _) in zip(chain, chain[1:]):
        between = [p for p in pauses if a.end < p.start < b.start and id(p) not in picked]
        if m - n == 2 and between and not any(a.end < p.start < b.start and id(p) in picked for p in pauses):
            p = max(between, key=lambda p: p.length)
            used.add(id(p))
            found.append(Found(max(0.0, p.end - 0.5), "Chapter %d" % (n + 1), False, p.heard))
            guesses = [g for g in guesses if g is not p]
    guesses = sorted(guesses, key=lambda p: -p.length)[:MAX_GUESSES]
    found += [Found(max(0.0, p.end - 0.5), _tidy(p.heard)[:60], False, p.heard) for p in guesses]
    return sorted(found, key=lambda f: f.start)
