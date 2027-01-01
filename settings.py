"""Saved settings, presets and finished-book history (JSON files in %APPDATA%\\Taleshine)."""
import copy
import json
import os
import time
import uuid
from dataclasses import asdict, fields

import core

HISTORY_LIMIT = 200

# What a preset stores. Folders, job count and repair mode are not part of a preset.
PRESET_KEYS = ("highpass_on", "highpass_hz", "lowmid_on", "lowmid_db", "denoise_on", "denoise_nr",
               "hum_on", "buzz_on", "buzz_strength", "hum_hz", "leveler_on", "leveler",
               "volume_mode", "volume_db", "target_lufs", "bitrate_kbps", "allow_above_source")


def preset_from(options):
    return {k: getattr(options, k) for k in PRESET_KEYS}


# name: (when to pick it, what differs from the default options)
_BUILTIN = {
    "Recommended": ("Start here. Takes out rumble, boominess and hiss, and sets a good volume.", {}),
    "Light touch": ("Already sounds good. Small fixes that stay close to the original.",
                    dict(highpass_hz=75, lowmid_db=-1.5, denoise_nr=6)),
    "Boomy voice": ("A deep voice that sounds muddy or booms on speakers.", dict(highpass_hz=110, lowmid_db=-5.0)),
    "Humming recording": ("A low, steady hum that is there even when nobody talks.", dict(hum_on=True)),
    "Buzzy recording": ("A thin, springy buzz that comes and goes with the voice.", dict(buzz_on=True, denoise_nr=6)),
    "Whispers and shouts": ("You keep changing the volume because some parts are too quiet or too loud.",
                            dict(leveler_on=True, leveler="medium")),
    "Noisy places": ("For traffic, chores or the gym. Louder, and quiet parts stay easy to hear.",
                     dict(leveler_on=True, leveler="strong", target_lufs=-14.5)),
    "Night listening": ("Softer and even, so nothing suddenly gets loud.",
                        dict(leveler_on=True, leveler="medium", target_lufs=-22.0)),
    "Clean only": ("Takes out noise and does not turn the volume up or down.", dict(volume_mode="off")),
    "Volume only": ("Sounds clean but is too quiet or too loud. Only changes the volume.",
                    dict(highpass_on=False, lowmid_on=False, denoise_on=False)),
}
BUILTIN_PRESETS = {name: preset_from(core.Options(**changes)) for name, (_, changes) in _BUILTIN.items()}
PRESET_TIPS = {name: tip for name, (tip, _) in _BUILTIN.items()}


def same_sound(a, b):
    """Do two presets do the same? The setting of a switch that is off does not count."""
    def active(p):
        needs = {"highpass_hz": p["highpass_on"], "lowmid_db": p["lowmid_on"], "denoise_nr": p["denoise_on"],
                 "buzz_strength": p["buzz_on"], "hum_hz": p["hum_on"] or p["buzz_on"], "leveler": p["leveler_on"],
                 "volume_db": p["volume_mode"] == "fixed", "target_lufs": p["volume_mode"] == "auto"}
        return {k: v for k, v in p.items() if needs.get(k, True)}
    return active(a) == active(b)

DEFAULTS = {
    "appearance": "System",       # System, Light, Dark
    "options": dict(asdict(core.Options()), multicore=True,
                    jobs=max(1, min(8, os.cpu_count() or 4))),
    "presets": {},                # the user's own: name -> preset
    "tools_dir": "",              # empty = the tools folder beside the app
    "last_folder": "",
    "skip_done": True,            # skip books that already have a good cleaned copy
    "notify": True,               # small Windows message when a run ends
    "check_updates": True,        # once a day, ask GitHub for new versions; never installs by itself
    "last_check": 0,
    "match_volume": False,        # Preview: play both at the same loudness
}


def app_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "Taleshine")
    os.makedirs(folder, exist_ok=True)
    return folder


def _read(name, kind):
    path = os.path.join(app_dir(), name)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, kind):
            return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        pass
    try:      # keep an unreadable file instead of silently losing it
        os.replace(path, path + ".bad")
    except OSError:
        pass
    return None


def _write(name, data):
    path = os.path.join(app_dir(), name)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(path + ".tmp", path)


def _merge(defaults, loaded):
    """Known keys with the right type win; anything else falls back to the default."""
    result = copy.deepcopy(defaults)
    for key, default in defaults.items():
        value = (loaded or {}).get(key, default)
        number = isinstance(default, (int, float)) and not isinstance(default, bool)
        if number:
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        else:
            ok = isinstance(value, type(default))
        if ok:
            result[key] = value
    return result


def load():
    loaded = _read("settings.json", dict)
    data = _merge(DEFAULTS, loaded)
    data["options"] = _merge(DEFAULTS["options"], data["options"])
    data["options"]["repair_only"] = False   # never left on from last time
    if data["options"]["volume_mode"] not in ("off", "fixed", "auto"):
        data["options"]["volume_mode"] = "auto"
    base = BUILTIN_PRESETS["Recommended"]
    if data["options"]["leveler"] not in core.LEVELER:
        data["options"]["leveler"] = "medium"
    data["presets"] = {str(k): _merge(base, v) for k, v in data["presets"].items()
                       if isinstance(v, dict)}
    return data


def save(data):
    _write("settings.json", data)


def options_from(data):
    names = {f.name for f in fields(core.Options)}
    return core.Options(**{k: v for k, v in data["options"].items() if k in names})


def load_chapters():
    """Chosen chapter lists: book path -> [[start second, title], ...]."""
    data = _read("chapters.json", dict) or {}
    good = {}
    for path, rows in data.items():
        try:
            good[path] = [(float(at), str(title)) for at, title in rows]
        except (TypeError, ValueError):
            continue
    return good


def save_chapters(lists):
    _write("chapters.json", lists)


def load_details():
    """Changed book details: book path -> {"title": ..., "cover": picture file, ...}."""
    data = _read("details.json", dict) or {}
    return {path: {k: v for k, v in d.items() if k in (*core.DETAILS, "cover") and isinstance(v, str)}
            for path, d in data.items() if isinstance(d, dict)}


def save_details(details):
    _write("details.json", details)


def new_cover():
    """Path for a picked cover, kept here so the picture itself can be moved or deleted."""
    folder = os.path.join(app_dir(), "covers")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, uuid.uuid4().hex + ".jpg")


def new_log():
    """Path for this run's log. Keeps the newest 30."""
    folder = os.path.join(app_dir(), "logs")
    os.makedirs(folder, exist_ok=True)
    for old in sorted(n for n in os.listdir(folder) if n.startswith("run-"))[:-29]:
        try:
            os.remove(os.path.join(folder, old))
        except OSError:
            pass
    return os.path.join(folder, time.strftime("run-%Y%m%d-%H%M%S.txt"))


def load_history():
    return [r for r in (_read("history.json", list) or []) if isinstance(r, dict)]


def save_history(rows):
    _write("history.json", rows[:HISTORY_LIMIT])
