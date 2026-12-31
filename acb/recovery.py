"""Recover takes that were cut off by a power cut or crash.

While recording, take.json says "status": "recording" plus an id for the
running program ("session"). A normal stop changes it to "complete". If the
recorder starts and finds a take still marked "recording" by a different
session, that take was cut off: its WAV headers may say the files are shorter
than they are (they're updated every 2 seconds), so each file's header is
rewritten to match the audio actually on the drive, and the take is marked
"recovered".
"""

import json
import os
import struct

from . import daw
from .engine import SESSION, group_tracks


def _chunks(f, size, start):
    """Yield (id, offset_of_size_field, size) for top-level chunks."""
    pos = start
    while pos + 8 <= size:
        f.seek(pos)
        head = f.read(8)
        if len(head) < 8:
            return
        cid, n = head[:4], struct.unpack("<I", head[4:])[0]
        yield cid, pos + 4, n
        if cid == b"data":
            return
        pos += 8 + n + (n & 1)


def repair_wav(path):
    """Make a WAV/RF64 header match the audio in the file. Returns seconds, or None if unreadable."""
    try:
        size = os.path.getsize(path)
        with open(path, "r+b") as f:
            kind = f.read(12)
            if len(kind) < 12 or kind[8:12] != b"WAVE" or kind[:4] not in (b"RIFF", b"RF64"):
                return None
            rf64 = kind[:4] == b"RF64"
            ds64 = fmt = data = None
            for cid, at, n in _chunks(f, size, 12):
                if cid == b"ds64":
                    ds64 = at + 4
                elif cid == b"fmt ":
                    f.seek(at + 4)
                    fmt = f.read(16)
                elif cid == b"data":
                    data = at
            if not fmt or data is None:
                return None
            channels, rate = struct.unpack("<HI", fmt[2:8])
            align = struct.unpack("<H", fmt[12:14])[0] or 1
            data_bytes = (size - (data + 4)) // align * align
            end = data + 4 + data_bytes
            if end < size:
                f.truncate(end)           # drop a half-written sample frame
            frames = data_bytes // align
            if rf64 and ds64:
                f.seek(4)
                f.write(struct.pack("<I", 0xFFFFFFFF))
                f.seek(ds64)
                f.write(struct.pack("<QQQ", end - 8, data_bytes, frames))
                f.seek(data)
                f.write(struct.pack("<I", 0xFFFFFFFF))
            else:
                f.seek(4)
                f.write(struct.pack("<I", min(end - 8, 0xFFFFFFFF)))
                f.seek(data)
                f.write(struct.pack("<I", min(data_bytes, 0xFFFFFFFF)))
            f.flush()
            os.fsync(f.fileno())
        return frames / float(rate) if rate else 0.0
    except OSError:
        return None


def recover_take(take_dir, meta):
    names = [n for n in os.listdir(take_dir) if n.lower().endswith(".wav")]
    longest = 0.0
    for _, files in group_tracks(names):
        total = 0.0
        for fn in files:
            total += repair_wav(os.path.join(take_dir, fn)) or 0.0
        longest = max(longest, total)
    meta = dict(meta)
    meta["status"] = "recovered"
    meta["duration"] = round(longest, 2)
    meta.pop("session", None)
    path = os.path.join(take_dir, "take.json")
    with open(path + ".tmp", "w") as f:
        json.dump(meta, f, indent=2)
    os.replace(path + ".tmp", path)
    daw.write_sessions(take_dir, meta)
    return meta


def recover_all(rec_dir):
    """Recover every cut-off take in a recordings folder. Returns the recovered takes' meta."""
    out = []
    try:
        names = os.listdir(rec_dir)
    except OSError:
        return out
    for n in sorted(names):
        d = os.path.join(rec_dir, n)
        p = os.path.join(d, "take.json")
        try:
            with open(p) as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        if meta.get("status") != "recording" or meta.get("session") == SESSION:
            continue
        try:
            out.append(recover_take(d, meta))
        except Exception:
            pass
    return out


def pending(rec_dir):
    """True if some take in the folder was cut off and needs recover_all (read-only check)."""
    try:
        names = os.listdir(rec_dir)
    except OSError:
        return False
    for n in names:
        try:
            with open(os.path.join(rec_dir, n, "take.json")) as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        if meta.get("status") == "recording" and meta.get("session") != SESSION:
            return True
    return False
