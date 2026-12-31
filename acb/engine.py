"""Audio engine: one input stream per interface, level meters, recording, playback.

Recording runs in a writer thread per interface so the audio callback never
touches the disk. Each track (mono, or a linked stereo pair) gets its own WAV.

Safety while recording:
  - a failed write (drive full, USB drive pulled, card error) is caught and
    reported, so the recorder can stop cleanly and keep what was written;
  - if the drive can't keep up, audio waits in memory, up to a budget sized from
    the Pi's free memory (not a fixed time, since 32 channels at 96 kHz fill memory
    far faster than 4 at 48 kHz); past that, recording stops instead of running the
    Pi out of memory. Only the channels that are ON are kept;
  - on FAT32 drives (4 GB file limit) each track continues in a new file
    (name_part2.wav, ...) before it reaches the limit, all tracks at the same moment;
  - every 2 s each file's header is updated and the file is synced to the drive,
    so a power cut loses at most a couple of seconds, and take.json says
    "recording" until a normal stop. On the next start, recovery.py fixes up any
    take that was cut off.

While recording it also saves an overview of every track (one loudness value per
second, in overview/<track>.peaks) so long takes can be scrubbed instantly.
"""

import errno
import json
import math
import os
import queue
import re
import threading
import time
import uuid

import numpy as np
import soundfile

SUBTYPES = {16: "PCM_16", 24: "PCM_24", 32: "FLOAT"}
BYTES_PER_SAMPLE = {16: 2, 24: 3, 32: 4}
WAV_LIMIT = 4_000_000_000          # plain WAV files can't go past ~4 GB
FAT32_SPLIT = 3_900_000_000        # start a new file before FAT32's 4 GB limit
PLAN_HOURS = 6                      # use RF64 if a file could pass 4 GB in this time
BLOCK = 1024
BACKLOG_SHARE = 0.25                # share of free memory audio may use while waiting for the drive
BACKLOG_MIN = 32 * 1024 * 1024
BACKLOG_MAX = 512 * 1024 * 1024
OVERVIEW_DIR = "overview"
PART_RE = re.compile(r"^(.*?)(?:_part(\d+))?\.(?:wav|mp3|flac|aiff?|ogg)$", re.I)   # other devices' files too
SESSION = uuid.uuid4().hex          # this run of the program (see recovery.py)
SFC_UPDATE_HEADER_NOW = 0x1060


def peak_byte(peak):
    """0..1 peak -> 0..255 on a 60 dB scale (same scale as the meters)."""
    if peak <= 1e-6:
        return 0
    return int(max(0.0, min(1.0, (20 * math.log10(peak) + 60) / 60.0)) * 255)


def free_memory():
    """Bytes of memory available right now (MemAvailable), or 1 GB if unknown."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return 1024 * 1024 * 1024


def describe_error(e):
    code = getattr(e, "errno", None)
    text = str(e)
    if code == errno.ENOSPC or "No space" in text:
        return "The drive is full."
    if code in (errno.EIO, errno.ENODEV, errno.ENOENT, errno.EROFS) or "Input/output" in text:
        return "Lost contact with the drive."
    return f"Couldn't write to the drive ({text[:60]})."


def _sync_dir(path):
    """Make sure new files in a folder survive a power cut (their names, not just their data)."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def group_tracks(names):
    """['A_01.wav', 'A_01_part2.wav', 'A_02.wav'] -> [('A_01', ['A_01.wav', 'A_01_part2.wav']), ('A_02', [...])]"""
    groups = {}
    for n in names:
        m = PART_RE.match(n)
        if not m:
            continue
        groups.setdefault(m.group(1), []).append((int(m.group(2) or 1), n))
    return [(base, [n for _, n in sorted(parts)]) for base, parts in sorted(groups.items())]


class _Track:
    def __init__(self, chans, base, take_dir, rate, subtype, fmt, nch):
        self.chans = chans
        self.base = base
        self.take_dir = take_dir
        self.rate, self.subtype, self.fmt, self.nch = rate, subtype, fmt, nch
        self.part = 1
        self.file = self._open()
        os.makedirs(os.path.join(take_dir, OVERVIEW_DIR), exist_ok=True)
        self.ov = open(os.path.join(take_dir, OVERVIEW_DIR, base + ".peaks"), "ab")
        self.ov_peak = 0.0

    def _open(self):
        name = self.base + (f"_part{self.part}" if self.part > 1 else "") + ".wav"
        return soundfile.SoundFile(os.path.join(self.take_dir, name), mode="w", samplerate=self.rate,
                                   channels=self.nch, subtype=self.subtype, format=self.fmt)

    def sync(self):
        """Make the header match what's written, then push everything to the drive."""
        try:
            soundfile._snd.sf_command(self.file._file, SFC_UPDATE_HEADER_NOW, soundfile._ffi.NULL, 0)
        except Exception:
            pass
        self.file.flush()           # libsndfile's sf_write_sync: also fsyncs the file
        self.ov.flush()
        os.fsync(self.ov.fileno())

    def next_part(self):
        self.file.close()
        self.part += 1
        self.file = self._open()
        _sync_dir(self.take_dir)

    def close(self):
        for f in (self.file, self.ov):
            try:
                f.close()
            except Exception:
                pass


class _StreamState:
    def __init__(self, iface):
        self.iface = iface
        self.stream = None
        self.peaks = np.zeros(iface.ins, dtype=np.float32)
        self.rec_q = None
        self.rec_chans = None      # input channels that are recorded (others aren't queued)
        self.q_in = 0              # bytes queued (only the audio callback adds to this)
        self.q_out = 0             # bytes written (only the writer adds to this)
        self.writer = None
        self.tracks = []
        self.frames = 0
        self.part_frames = 0
        self.ov_frames = 0
        self.xruns = 0
        self.error = ""


class Engine:
    def __init__(self, sd):
        self.sd = sd
        self.states = {}           # short -> _StreamState
        self.rate = 48000
        self.recording = False
        self.rec_started = 0.0
        self.take_dir = None
        self.take_meta = None
        self.split_frames = 0
        self.backlog_limit = BACKLOG_MIN

    # ---------- streams ----------
    def check_rate(self, ifaces, rate):
        """Return the names of interfaces that can't run at this sample rate."""
        bad = []
        for f in ifaces:
            try:
                self.sd.check_input_settings(device=f.in_index, channels=f.ins, samplerate=rate, dtype="float32")
            except Exception:
                bad.append(f.name)
        return bad

    def open(self, ifaces, rate):
        """(Re)open one input stream per interface. Returns a list of error strings."""
        self.close()
        self.rate = rate
        errors = []
        for f in ifaces:
            st = _StreamState(f)
            try:
                st.stream = self.sd.InputStream(
                    device=f.in_index, channels=f.ins, samplerate=rate, dtype="float32",
                    blocksize=BLOCK, latency="high", callback=self._make_callback(st))
                st.stream.start()
            except Exception as e:
                st.error = str(e)
                st.stream = None
                errors.append(f"{f.name}: {e}")
            self.states[f.short] = st
        return errors

    def close(self):
        if self.recording:
            self.stop_recording()
        for st in self.states.values():
            if st.stream is not None:
                try:
                    st.stream.stop()
                    st.stream.close()
                except Exception:
                    pass
        self.states = {}

    def _make_callback(self, st):
        def cb(indata, frames, t, status):
            if status and getattr(status, "input_overflow", False):
                st.xruns += 1
            np.maximum(st.peaks, np.abs(indata).max(axis=0), out=st.peaks)
            q = st.rec_q
            if q is not None and not st.error:
                if self.backlog() > self.backlog_limit:
                    st.error = "The drive couldn't keep up."
                else:
                    data = indata[:, st.rec_chans]          # fancy indexing makes a copy
                    st.q_in += data.nbytes
                    q.put(data)
        return cb

    def read_peaks(self):
        """Peak (0..1) per channel since the last call, keyed by interface short name."""
        out = {}
        for short, st in self.states.items():
            p = st.peaks.copy()
            st.peaks[:] = 0
            out[short] = p
        return out

    def dead_streams(self):
        """Interfaces whose stream stopped unexpectedly (e.g. unplugged)."""
        dead = []
        for short, st in self.states.items():
            if st.stream is not None:
                try:
                    if not st.stream.active:
                        dead.append(short)
                except Exception:
                    dead.append(short)
        return dead

    def xruns(self):
        return sum(st.xruns for st in self.states.values())

    def backlog(self):
        """Bytes of audio waiting in memory for the drive, all interfaces together."""
        return sum(st.q_in - st.q_out for st in self.states.values())

    def problem(self):
        """While recording: the first write or speed problem, or ''."""
        if not self.recording:
            return ""
        for st in self.states.values():
            if st.tracks and st.error:
                return st.error
        return ""

    # ---------- recording ----------
    def start_recording(self, take_dir, tracks, bits, meta, fat32=False):
        """tracks: list of dicts {short, chans: [0-based channel indexes], file}."""
        subtype = SUBTYPES[bits]
        bps = BYTES_PER_SAMPLE[bits]
        max_nch = max((len(t["chans"]) for t in tracks), default=1)
        # same split point for every track, so parts line up across tracks
        self.split_frames = int(FAT32_SPLIT // (bps * max_nch)) if fat32 else 0
        self.backlog_limit = int(min(BACKLOG_MAX, max(BACKLOG_MIN, free_memory() * BACKLOG_SHARE)))
        by_iface = {}
        for t in tracks:
            by_iface.setdefault(t["short"], []).append(t)
        try:
            for short, tlist in by_iface.items():
                st = self.states.get(short)
                if st is None or st.stream is None:
                    continue
                st.tracks, st.frames, st.part_frames, st.ov_frames, st.error = [], 0, 0, 0, ""
                st.q_in = st.q_out = 0
                st.rec_chans = sorted({c for t in tlist for c in t["chans"]})
                where = {c: i for i, c in enumerate(st.rec_chans)}   # input channel -> column in the queued audio
                for t in tlist:
                    nch = len(t["chans"])
                    projected = self.rate * bps * nch * 3600 * PLAN_HOURS
                    fmt = "RF64" if projected > WAV_LIMIT and not fat32 else "WAV"
                    base = t["file"][:-4]
                    st.tracks.append(_Track([where[c] for c in t["chans"]], base, take_dir, self.rate, subtype, fmt, nch))
                q = queue.Queue()
                st.writer = threading.Thread(target=self._writer, args=(st, q), daemon=True)
                st.writer.start()
                st.rec_q = q
        except Exception:
            self._close_files()
            raise
        self.recording = True
        self.rec_started = time.monotonic()
        self.take_dir = take_dir
        self.take_meta = dict(meta)
        self.take_meta["created"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.take_meta["status"] = "recording"
        self.take_meta["session"] = SESSION
        self._write_meta(duration=0)
        _sync_dir(take_dir)
        _sync_dir(os.path.join(take_dir, OVERVIEW_DIR))

    def _writer(self, st, q):
        last_flush = time.monotonic()
        sec = int(self.rate)
        while True:
            block = q.get()
            if block is None:
                break
            if st.error:
                st.q_out += block.nbytes
                continue          # stopped writing: drain until the recorder stops
            try:
                n, pos = len(block), 0
                while pos < n:
                    take = n - pos
                    if self.split_frames:
                        if st.part_frames >= self.split_frames:
                            for tr in st.tracks:
                                tr.next_part()
                            st.part_frames = 0
                        take = min(take, self.split_frames - st.part_frames)
                    chunk = block[pos:pos + take]
                    for tr in st.tracks:
                        tr.file.write(chunk[:, tr.chans])
                    st.part_frames += take
                    pos += take
                st.frames += n
                for tr in st.tracks:
                    tr.ov_peak = max(tr.ov_peak, float(np.abs(block[:, tr.chans]).max()))
                st.ov_frames += n
                if st.ov_frames >= sec:
                    st.ov_frames -= sec
                    for tr in st.tracks:
                        tr.ov.write(bytes([peak_byte(tr.ov_peak)]))
                        tr.ov_peak = 0.0
                st.q_out += block.nbytes
                now = time.monotonic()
                if now - last_flush > 2.0:      # limit what a power cut can lose
                    for tr in st.tracks:
                        tr.sync()
                    last_flush = now
            except Exception as e:
                st.error = describe_error(e)

    def stop_recording(self):
        if not self.recording:
            return None
        frames = 0
        for st in self.states.values():
            q = st.rec_q
            st.rec_q = None
            if q is not None:
                q.put(None)
        for st in self.states.values():
            if st.writer is not None:
                st.writer.join(timeout=15)
                st.writer = None
            frames = max(frames, st.frames)
        parts = max((tr.part for st in self.states.values() for tr in st.tracks), default=1)
        self._close_files()
        self.recording = False
        duration = frames / float(self.rate) if self.rate else 0
        if parts > 1:
            self.take_meta["parts"] = parts
        self.take_meta["status"] = "complete"
        self.take_meta.pop("session", None)
        self._write_meta(duration=duration)
        meta = dict(self.take_meta or {})
        meta["duration"] = duration
        meta["dir"] = self.take_dir
        return meta

    def _close_files(self):
        for st in self.states.values():
            for tr in st.tracks:
                tr.close()
            st.tracks = []

    def _write_meta(self, duration):
        """Write take.json safely: a failed write never leaves a broken file."""
        if not self.take_dir or self.take_meta is None:
            return
        m = dict(self.take_meta)
        m["duration"] = round(duration, 2)
        path = os.path.join(self.take_dir, "take.json")
        try:
            with open(path + ".tmp", "w") as f:
                json.dump(m, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path + ".tmp", path)
        except OSError:
            try:
                os.remove(path + ".tmp")
            except OSError:
                pass

    def elapsed(self):
        return time.monotonic() - self.rec_started if self.recording else 0.0


# ---------------------------------------------------------------- overview (for scrubbing)

def load_overview(take_dir, bases, cache=None):
    """{base: np.uint8 array, one value per second} for tracks whose overview exists,
    in the take's own overview folder or else in cache (a folder on the SD card)."""
    out = {}
    for b in bases:
        for d in (os.path.join(take_dir, OVERVIEW_DIR), cache):
            if not d:
                continue
            try:
                with open(os.path.join(d, b + ".peaks"), "rb") as f:
                    out[b] = np.frombuffer(f.read(), dtype=np.uint8)
                break
            except OSError:
                pass
    return out


def build_overview(take_dir, groups, progress=None, cache=None):
    """Make missing overviews by reading the audio files (for takes recorded before overviews
    existed, or other devices' recordings). With cache, they're written there instead of next
    to the audio, so a read-only USB drive is never written to."""
    out_dir = cache or os.path.join(take_dir, OVERVIEW_DIR)
    os.makedirs(out_dir, exist_ok=True)
    total = sum(soundfile.info(os.path.join(take_dir, p)).frames for _, parts in groups for p in parts) or 1
    done = 0
    for base, parts in groups:
        vals = bytearray()
        for p in parts:
            path = os.path.join(take_dir, p)
            rate = soundfile.info(path).samplerate
            for blk in soundfile.blocks(path, blocksize=rate, dtype="float32", always_2d=True):
                vals.append(peak_byte(float(np.abs(blk).max()) if len(blk) else 0.0))
                done += len(blk)
                if progress:
                    progress(done / total)
        with open(os.path.join(out_dir, base + ".peaks"), "wb") as f:
            f.write(bytes(vals))


def track_durations(take_dir, groups):
    """{base: seconds} from the WAV files themselves."""
    out = {}
    for base, parts in groups:
        secs = 0.0
        for p in parts:
            try:
                i = soundfile.info(os.path.join(take_dir, p))
                secs += i.frames / float(i.samplerate)
            except Exception:
                pass
        out[base] = secs
    return out


# ---------------------------------------------------------------- playback

class _PlayTrack:
    """One track, possibly split over several part files, read as one stream."""

    def __init__(self, paths):
        self.paths = paths
        self.lengths = [soundfile.info(p).frames for p in paths]
        self.idx = 0
        self.f = soundfile.SoundFile(paths[0])
        self.channels = self.f.channels
        self.rate = self.f.samplerate

    @property
    def frames(self):
        return sum(self.lengths)

    def seek(self, frame):
        for i, n in enumerate(self.lengths):
            if frame < n or i == len(self.lengths) - 1:
                if i != self.idx:
                    self.f.close()
                    self.idx = i
                    self.f = soundfile.SoundFile(self.paths[i])
                self.f.seek(max(0, min(frame, n)))
                return
            frame -= n

    def read(self, frames):
        d = self.f.read(frames, dtype="float32", always_2d=True)
        while len(d) < frames and self.idx < len(self.paths) - 1:
            self.f.close()
            self.idx += 1
            self.f = soundfile.SoundFile(self.paths[self.idx])
            more = self.f.read(frames - len(d), dtype="float32", always_2d=True)
            d = np.concatenate([d, more]) if len(d) else more
        return d

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass


class Player:
    """Plays every track of a take, mixed down to stereo. Can start anywhere and seek."""

    def __init__(self, sd):
        self.sd = sd
        self.stream = None
        self.tracks = []
        self.pos = 0
        self.rate = 48000
        self.duration = 0.0
        self.take_dir = None
        self.done = False
        self.seek_req = None

    @property
    def playing(self):
        return self.stream is not None and not self.done

    def play(self, take, device_index, device_channels, start=0.0):
        """Return '' on success or an error message."""
        self.stop()
        groups = group_tracks(take.get("files", []))
        if not groups:
            return "This take has no audio files."
        try:
            self.tracks = [_PlayTrack([os.path.join(take["dir"], p) for p in parts]) for _, parts in groups]
        except Exception as e:
            self.stop()
            return f"Couldn't open the take: {e}"
        self.rate = self.tracks[0].rate
        self.duration = max(t.frames for t in self.tracks) / float(self.rate)
        self.pos = int(max(0.0, min(start, self.duration)) * self.rate)
        for t in self.tracks:
            t.seek(self.pos)
        self.done = False
        self.seek_req = None
        self.take_dir = take["dir"]
        nout = max(2, int(device_channels or 2))
        gain = 1.0 / max(1.0, np.sqrt(len(self.tracks)))
        tracks = self.tracks
        stop_exc = getattr(self.sd, "CallbackStop", Exception)

        def cb(outdata, frames, t, status):
            req = self.seek_req
            if req is not None:
                self.seek_req = None
                for tr in tracks:
                    tr.seek(req)
                self.pos = req
            outdata.fill(0)
            alive = False
            for tr in tracks:
                d = tr.read(frames)
                n = len(d)
                if n == frames:
                    alive = True
                if n == 0:
                    continue
                if d.shape[1] > 2:
                    # a many-channel file from a mixer: sum every channel to the middle
                    m = d.sum(axis=1) * (gain * 0.8 / np.sqrt(d.shape[1]))
                    outdata[:n, 0] += m
                    outdata[:n, 1] += m
                elif d.shape[1] == 2:
                    outdata[:n, 0] += d[:, 0] * gain
                    outdata[:n, 1] += d[:, 1] * gain
                else:
                    outdata[:n, 0] += d[:, 0] * gain * 0.8
                    outdata[:n, 1] += d[:, 0] * gain * 0.8
            np.clip(outdata, -1.0, 1.0, out=outdata)
            self.pos += frames
            if not alive:
                self.done = True
                raise stop_exc()

        try:
            self.stream = self.sd.OutputStream(device=device_index, channels=nout, samplerate=self.rate,
                                               dtype="float32", blocksize=2048, latency="high", callback=cb)
            self.stream.start()
        except Exception as e:
            self.stop()
            return f"This output can't play the take ({e})."
        return ""

    def seek(self, seconds):
        self.seek_req = int(max(0.0, min(seconds, self.duration)) * self.rate)

    def position(self):
        return min(self.duration, self.pos / float(self.rate)) if self.rate else 0

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
        self.stream = None
        for t in self.tracks:
            t.close()
        self.tracks = []
        self.take_dir = None
        self.done = False
