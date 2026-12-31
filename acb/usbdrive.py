"""Keeps a USB drive read-only unless the recorder is writing to it.

People pull the thumb drive out to record on a mixer, then plug it back in. A FAT or exFAT
drive mounted read-write is marked "dirty" and may still hold unwritten data, so pulling it
out can leave it needing repair (some mixers then offer to format it). Mounted read-only,
nothing on it changes, so it's safe to unplug at any moment.

So the drive is mounted read-only, and switched to read-write only while we write to it:
a recording, moving a take to the Trash, or repairing a take cut off by a power cut. As soon
as the last writer is done it's unmounted (which flushes everything and marks it clean) and
mounted read-only again.

    drive = UsbDrive()
    root = drive.poll()              # call every few seconds; mounts a new drive read-only
    with drive.writable():           # read-write for the duration
        ...
    drive.state                      # "none", "safe" (read-only) or "writing"
"""

import contextlib
import json
import os
import subprocess
import threading


def _run(cmd, timeout=15):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


class UsbDrive:
    def __init__(self, run=None):
        self._run = run or _run
        self.lock = threading.RLock()
        self.holds = 0           # writers using the drive right now
        self.dev = None          # e.g. "/dev/sda1"
        self.root = None         # where it's mounted
        self.mode = None         # "ro", "rw" or None

    @property
    def state(self):
        if not self.root:
            return "none"
        return "safe" if self.mode == "ro" else "writing"

    # ------------------------------------------------------------------ system calls
    def _find(self):
        """(device, mount point or None) of the first USB partition with a filesystem."""
        r = self._run(["lsblk", "-J", "-o", "NAME,TRAN,TYPE,FSTYPE,MOUNTPOINT"], timeout=8)
        if not r or r.returncode != 0:
            return None, None
        try:
            tree = json.loads(r.stdout)
        except ValueError:
            return None, None
        for disk in tree.get("blockdevices", []):
            if disk.get("tran") != "usb":
                continue
            for p in disk.get("children") or [disk]:
                if p.get("fstype"):
                    return "/dev/" + p["name"], p.get("mountpoint")
        return None, None

    def _mode_of(self, mp):
        r = self._run(["findmnt", "-no", "OPTIONS", "-M", mp], timeout=5)
        if not r or r.returncode != 0:
            return None
        opts = r.stdout.strip().split(",")
        return "ro" if "ro" in opts else "rw"

    def _mount(self, mode):
        r = self._run(["udisksctl", "mount", "--no-user-interaction", "-b", self.dev, "-o", mode])
        if r and r.returncode == 0 and " at " in r.stdout:
            return r.stdout.strip().split(" at ", 1)[1].rstrip(".")      # "Mounted /dev/sda1 at /media/user/X"
        return None

    def _unmount(self):
        r = self._run(["udisksctl", "unmount", "--no-user-interaction", "-b", self.dev])
        return bool(r and r.returncode == 0)

    def _switch(self, mode):
        """Unmount and mount again as mode. False if the drive is busy or gone."""
        if not self._unmount():
            return False
        mp = self._mount(mode)
        if not mp and mode == "rw":
            mp, mode = self._mount("ro"), "ro"      # at least leave it readable
            self.root, self.mode = mp, (mode if mp else None)
            return False
        self.root, self.mode = mp, (mode if mp else None)
        return bool(mp)

    # ------------------------------------------------------------------ public
    def poll(self):
        """Find the drive, mount it read-only if needed, and put it back to read-only if nobody
        is writing (say an earlier switch back failed because a file was still open)."""
        with self.lock:
            dev, mp = self._find()
            if not dev:
                self.dev = self.root = self.mode = None
                return None
            if dev != self.dev:
                self.holds = 0               # a different drive: nothing of ours is open on it
            self.dev = dev
            if not mp:
                self.root = self._mount("ro")
                self.mode = "ro" if self.root else None
                return self.root
            self.root, self.mode = mp, self._mode_of(mp)
            if self.mode == "rw" and self.holds == 0:
                self._switch("ro")
            return self.root

    def acquire(self):
        """Make the drive writable and count one more writer. Returns the mount point.
        Raises OSError if there's no drive or it can't be made writable."""
        with self.lock:
            if not self.dev:
                self.poll()
            if not self.dev or not self.root:
                raise OSError("No USB drive is connected.")
            if self.mode != "rw" and not self._switch("rw"):
                raise OSError("The USB drive is busy or can't be written to.")
            self.holds += 1
            return self.root

    def release(self):
        """One writer is done. When it's the last, flush and go back to read-only.
        Returns True if the drive is now safe to unplug."""
        with self.lock:
            self.holds = max(0, self.holds - 1)
            if self.holds == 0 and self.mode == "rw" and self.dev:
                if not self._switch("ro") and not self._find()[0]:
                    self.dev = self.root = self.mode = None      # it was pulled out
            return self.mode != "rw"

    @contextlib.contextmanager
    def writable(self):
        root = self.acquire()
        try:
            yield root
        finally:
            self.release()


class SimUsbDrive(UsbDrive):
    """--simulate: a folder stands in for the drive. "Read-only" removes write permission
    from everything in it, so a write we forgot to wrap fails just as it would on the Pi."""

    def __init__(self, folder):
        super().__init__()
        self.folder = folder

    def _chmod(self, writable):
        for base, dirs, files in os.walk(self.folder):
            for n in dirs + files + [""]:
                p = os.path.join(base, n) if n else base
                try:
                    m = os.stat(p).st_mode
                    os.chmod(p, (m | 0o200) if writable else (m & ~0o222))
                except OSError:
                    pass

    def _find(self):
        if not os.path.isdir(self.folder):
            return None, None
        return "sim", (self.folder if self.mode else None)

    def _mode_of(self, mp):
        return self.mode

    def _mount(self, mode):
        self._chmod(mode == "rw")
        self.mode = mode
        return self.folder

    def _unmount(self):
        if getattr(self, "busy", False):
            return False
        self.mode = None
        return True
