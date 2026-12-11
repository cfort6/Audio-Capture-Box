"""DAW session files, so a take opens with every track named and lined up.

Every track in a take starts at the same moment, so a session just puts each
file on its own track at time zero (files split into parts on FAT32 drives go
one after another on the same track).

Written next to the WAVs when recording stops:
  <Take-N>.rpp   Reaper project (plain text; file paths are relative, so the
                 take folder can be moved or downloaded anywhere)

Other DAWs: dragging all the WAVs in at the start of the timeline gives the
same result, since every file starts at zero.
"""

import os
import re

import soundfile

from .engine import group_tracks

TRACK_RE = re.compile(r"^(.+?)_(\d+)(?:-(\d+))?$")


def track_name(base):
    """'UMC_03' -> 'UMC 3', 'XR18_17-18' -> 'XR18 17-18'."""
    m = TRACK_RE.match(base)
    if not m:
        return base
    name = f"{m.group(1)} {int(m.group(2))}"
    if m.group(3):
        name += f"-{int(m.group(3))}"
    return name


def session_base(meta, take_dir):
    name = meta.get("name") or os.path.basename(os.path.normpath(take_dir))
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "Take"


def _tracks(take_dir):
    """[(base, [(file, seconds), ...]), ...] for the WAVs in a take folder."""
    try:
        names = [n for n in os.listdir(take_dir) if n.lower().endswith(".wav")]
    except OSError:
        return []
    out = []
    for base, files in group_tracks(names):
        parts = []
        for fn in files:
            try:
                info = soundfile.info(os.path.join(take_dir, fn))
                secs = info.frames / float(info.samplerate)
            except Exception:
                secs = 0.0
            parts.append((fn, secs))
        out.append((base, parts))
    return out


def _q(s):
    return '"' + s.replace('"', "'") + '"'


def reaper_text(take_dir, meta):
    rate = int(meta.get("rate") or 48000)
    lines = ['<REAPER_PROJECT 0.1 "6.0/Audio Capture Box" 0',
             f"  SAMPLERATE {rate} 0 0",
             "  TEMPO 120 4 4"]
    note = meta.get("name") or "Take"
    if meta.get("created"):
        note += f" · recorded {meta['created']}"
    lines += ["  <NOTES 0 2", f"    |{note}", "  >"]
    for base, parts in _tracks(take_dir):
        lines += ["  <TRACK", f"    NAME {_q(track_name(base))}"]
        pos = 0.0
        for fn, secs in parts:
            lines += ["    <ITEM",
                      f"      POSITION {pos:.6f}",
                      f"      LENGTH {secs:.6f}",
                      f"      NAME {_q(fn)}",
                      "      <SOURCE WAVE",
                      f"        FILE {_q(fn)}",
                      "      >",
                      "    >"]
            pos += secs
        lines.append("  >")
    lines.append(">")
    return "\n".join(lines) + "\n"


def session_files(take_dir, meta):
    """{filename: text} for every session format."""
    return {session_base(meta, take_dir) + ".rpp": reaper_text(take_dir, meta)}


def write_sessions(take_dir, meta):
    """Write the session files into the take folder. Never raises."""
    written = []
    try:
        for fn, text in session_files(take_dir, meta).items():
            path = os.path.join(take_dir, fn)
            with open(path + ".tmp", "w") as f:
                f.write(text)
            os.replace(path + ".tmp", path)
            written.append(fn)
    except Exception:
        pass
    return written
