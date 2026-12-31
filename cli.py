"""Command-line runner. Example: python cli.py "D:\\Books\\My Book.m4b" --fast"""

import argparse
import sys
import threading

import core
import updater


def build_parser():
    p = argparse.ArgumentParser(description="Clean audiobooks. Originals are never changed.")
    p.add_argument("paths", nargs="*", help=".m4b, .m4a or .mp3 files, or folders")
    p.add_argument("--check-tools", action="store_true", help="show tool versions and exit")
    p.add_argument("--fast", action="store_true", help="multi-core encode")
    p.add_argument("--jobs", type=int, default=8, help="parts to encode at once with --fast")
    p.add_argument("--repair", action="store_true",
                   help="no re-encode; put chapters, cover and tags back on the CLEANED_ file")
    p.add_argument("--volume", default="auto", metavar="off|auto|DB",
                   help="off, auto, or a number of dB such as 4 (default: auto)")
    p.add_argument("--target", type=float, default=-16.5, help="LUFS target for auto volume")
    p.add_argument("--bitrate", type=int, default=0, choices=(0, 64, 96, 128),
                   help="kbps; 0 matches the source (default)")
    p.add_argument("--allow-above-source", action="store_true",
                   help="let --bitrate go above the source")
    p.add_argument("--even-out", default="", choices=("", *core.LEVELER), help="narrow loud/quiet gaps")
    p.add_argument("--hum", type=int, default=0, choices=(0, 50, 60), help="remove mains hum")
    p.add_argument("--buzz", type=int, default=0, choices=range(0, 11), metavar="1-10",
                   help="remove mains buzz in the treble; 5 is a good start")
    p.add_argument("--no-highpass", action="store_true")
    p.add_argument("--no-lowmid", action="store_true")
    p.add_argument("--no-denoise", action="store_true")
    p.add_argument("--highpass-hz", type=float, default=95)
    p.add_argument("--lowmid-db", type=float, default=-2.5)
    p.add_argument("--denoise-nr", type=float, default=12, help="dB of noise reduction")
    p.add_argument("--output-dir", default="", help="default: beside the original")
    p.add_argument("--temp-dir", default="")
    return p


def options_from(args, parser):
    mode, db = args.volume.lower(), 0.0
    if mode not in ("off", "auto"):
        try:
            mode, db = "fixed", float(mode)
        except ValueError:
            parser.error("--volume must be off, auto or a number")
    return core.Options(
        highpass_on=not args.no_highpass, highpass_hz=args.highpass_hz,
        lowmid_on=not args.no_lowmid, lowmid_db=args.lowmid_db,
        denoise_on=not args.no_denoise, denoise_nr=args.denoise_nr,
        hum_on=bool(args.hum), buzz_on=bool(args.buzz), buzz_strength=args.buzz or 5, hum_hz=args.hum or 60, leveler_on=bool(args.even_out),
        leveler=args.even_out or "medium", volume_mode=mode, volume_db=db, target_lufs=args.target,
        bitrate_kbps=args.bitrate, allow_above_source=args.allow_above_source,
        multicore=args.fast, jobs=args.jobs, repair_only=args.repair,
        output_dir=args.output_dir, temp_dir=args.temp_dir)


def describe(r):
    def lufs(x):
        return "n/a" if x is None else "%.1f LUFS" % x
    lines = ["  Runtime:  %.2fs -> %.2fs" % (r.runtime_before, r.runtime_after),
             "  Size:     %.1f MB -> %.1f MB" % (r.size_before / 1e6, r.size_after / 1e6),
             "  Time:     %.1fs" % r.elapsed,
             "  Output:   %s" % r.output]
    if r.bitrate:
        lines.insert(0, "  Loudness: %s -> %s (gain %+.1f dB)"
                     % (lufs(r.loudness_before), lufs(r.loudness_after), r.gain_db))
    return "\n".join(lines)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    options = options_from(args, parser)
    try:
        tools = core.find_tools(updater.installed_dir() or None)
        if args.check_tools:
            for name, version in core.check_tools(tools).items():
                print("%-8s %s\n         %s" % (name, version, getattr(tools, name)))
            return 0
    except core.CleanerError as e:
        print(e, file=sys.stderr)
        return 2
    if not args.paths:
        parser.error("give at least one book or folder")
    books = core.collect_books(args.paths)
    if not books:
        print("No original audiobooks found.", file=sys.stderr)
        return 2

    clashes = core.output_clashes(books, options)
    if clashes:
        print("These would overwrite another book's output in the same folder:\n  "
              + "\n  ".join(clashes), file=sys.stderr)
        return 2

    live = sys.stdout.isatty()
    shown = [-1]
    lock = threading.Lock()

    def log(text):
        with lock:
            print(("\r" + " " * 60 + "\r" if live else "") + text, flush=True)

    def progress(fraction, text):
        percent = int(fraction * 100)
        with lock:
            if live and percent != shown[0]:
                shown[0] = percent
                print("\r%3d%%  %-45s" % (percent, text), end="", flush=True)

    counts = {"PASS": 0, "FAIL": 0, "CANCELLED": 0}
    for n, book in enumerate(books, 1):
        log("[%d/%d] %s" % (n, len(books), book))
        runner = core.Runner()
        box = []
        # A worker thread keeps Ctrl+C responsive on Windows.
        worker = threading.Thread(target=lambda: box.append(
            core.process_book(book, options, tools, runner, log, progress)))
        worker.start()
        while worker.is_alive():
            try:
                worker.join(0.2)
            except KeyboardInterrupt:
                log("Cancelling...")
                runner.cancel()
        if not box:
            return 1
        counts[box[0].status] += 1
        if box[0].ok:
            log(describe(box[0]))
        if box[0].status == "CANCELLED":
            return 130
    log("PASS: %d   FAIL: %d" % (counts["PASS"], counts["FAIL"]))
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
