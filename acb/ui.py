"""Full-screen touchscreen interface (800x480) drawn with pygame."""

import collections
import getpass
import math
import os
import queue
import re
import socket
import threading
import time

import pygame

from . import __version__, daw, devices, fbdisplay, recovery, storage
from .engine import BYTES_PER_SAMPLE, Engine, Player, build_overview, group_tracks, load_overview, track_durations
from .settings import Settings
from .share import PORT, Share
from .usbdrive import SimUsbDrive, UsbDrive

# Screen layout size. The 4.3" screen shows it 1:1. On the 3.5" 480x320 screen the same
# screens are laid out at 720x480 (same 3:2 shape) with larger text, then shrunk by 2/3.
W, H = 800, 480
FPS = 25
BOOST = 1.0          # text size multiplier (larger on the small screen)


def use_compact_layout():
    global W, H, FPS, BOOST
    W, H, FPS, BOOST = 720, 480, 12, 1.2

C = {
    "bg": (14, 16, 19), "panel": (23, 26, 31), "chip": (28, 32, 38), "line": (35, 39, 46),
    "text": (232, 234, 237), "muted": (154, 160, 166), "soft": (201, 205, 210),
    "btn": (31, 35, 41), "btnb": (44, 49, 56), "key": (37, 42, 49), "keyb": (50, 56, 67),
    "blue": (90, 169, 255), "bluebg": (30, 51, 80), "bluetext": (191, 216, 255), "link": (140, 196, 255),
    "stereobg": (27, 36, 51), "dash": (74, 106, 148),
    "green": (61, 220, 132), "yellow": (255, 201, 60), "red": (255, 69, 69),
    "recbg": (42, 18, 21), "recb": (255, 77, 77), "rectext": (255, 138, 138), "recsolid": (198, 40, 40),
    "sheet": (20, 23, 28), "card": (26, 30, 36), "well": (11, 13, 16), "dark": (18, 21, 26),
    "wavoff": (58, 63, 71), "meteroff": (150, 156, 162), "clipbg": (42, 14, 16), "cliptext": (255, 107, 107),
}
IFACE_COLORS = [(90, 169, 255), (255, 159, 67), (180, 140, 255), (63, 208, 201)]

GREEN_TOP = 0.70   # -18 dBFS on a 60 dB meter
YELLOW_TOP = 0.90  # -6 dBFS
CLIP = 0.999
CLIP_HOLD = 10.0
HIST_LEN = 48
HIST_EVERY = 0.25
DISK_EVERY = 5.0
MONO_W = 84
PAIR_W = MONO_W * 2 + 8

FONT_DIR = "/usr/share/fonts/truetype/dejavu"


def clamp(v, a, b):
    return a if v < a else b if v > b else v


def to_meter(peak):
    if peak <= 1e-6:
        return 0.0
    return clamp((20 * math.log10(peak) + 60) / 60.0, 0.0, 1.0)


def tkey(t):
    """What identifies a take (or another device's recording) for playback."""
    return t.get("key") or t["dir"]


def overview_cache(t):
    """Overviews of recordings on a USB drive go on the SD card, so the drive isn't written to."""
    import hashlib
    return os.path.expanduser("~/.cache/audio-capture-box/overviews/" + hashlib.sha1(tkey(t).encode()).hexdigest()[:16])


def hms(sec):
    sec = max(0, int(sec))
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def left_fmt(sec):
    if sec is None or sec == float("inf"):
        return "—"
    h, m = int(sec // 3600), int(sec % 3600 // 60)
    return "99+ h" if h >= 100 else f"{h} h {m:02d} m"


def rate_label(r):
    return "44.1 kHz" if r == 44100 else f"{r // 1000} kHz"


def bit_label(b):
    return "32-bit float" if b == 32 else f"{b}-bit"


class Fonts:
    def __init__(self):
        self.cache = {}
        self.paths = {
            (False, False): os.path.join(FONT_DIR, "DejaVuSans.ttf"),
            (True, False): os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf"),
            (False, True): os.path.join(FONT_DIR, "DejaVuSansMono.ttf"),
            (True, True): os.path.join(FONT_DIR, "DejaVuSansMono-Bold.ttf"),
        }

    def get(self, size, bold=False, mono=False):
        size = int(round(size * BOOST))
        k = (size, bold, mono)
        f = self.cache.get(k)
        if f is None:
            p = self.paths[(bold, mono)]
            if os.path.exists(p):
                f = pygame.font.Font(p, size)
            else:
                f = pygame.font.Font(None, int(size * 1.35))
                f.set_bold(bold)
            self.cache[k] = f
        return f


class App:
    def __init__(self, sd, wifi, ifaces_provider, simulate=False, windowed=False, compact=False):
        self.sd = sd
        self.wifi = wifi
        self.simulate = simulate
        self.ifaces_provider = ifaces_provider
        self.fb = None
        self.touch = None
        self.window = None
        self.out_size = None         # physical size when the layout is shrunk to fit (3.5" screen)
        mode = os.environ.get("ACB_DISPLAY", "auto")
        compact = compact or os.environ.get("ACB_LAYOUT") == "compact"
        if not windowed and mode in ("auto", "fb") and fbdisplay.available():
            # Draw off-screen and copy each frame to the framebuffer; read touch via evdev.
            os.environ["SDL_VIDEODRIVER"] = "dummy"
            pygame.display.init()
            pygame.font.init()
            dev, kind = fbdisplay.pick()
            self.fb = fbdisplay.FrameBuffer(dev)
            print(f"Display: {dev} {self.fb.w}x{self.fb.h} {self.fb.bpp}-bit, touch: {kind}")
            if compact or self.fb.w <= 480:
                use_compact_layout()
                self.out_size = (self.fb.w, self.fb.h)
            pygame.display.set_mode((W, H))
            self.surf = pygame.Surface((W, H))
            self.touch = fbdisplay.TouchReader(W, H, kind)
            self.touch.start()
        else:
            if not windowed:
                os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")
            pygame.display.init()
            pygame.font.init()
            flags = 0 if windowed else pygame.FULLSCREEN
            if compact:
                use_compact_layout()
                self.out_size = (480, 320)
            self.window = pygame.display.set_mode(self.out_size or (W, H), flags)
            self.surf = pygame.Surface((W, H)) if self.out_size else self.window
            pygame.display.set_caption("Audio Capture Box")
            if not windowed:
                pygame.mouse.set_visible(False)
        self.fonts = Fonts()
        self.tcache = {}
        self.clock = pygame.time.Clock()
        self.S = Settings()
        self.engine = Engine(sd)
        self.player = Player(sd)
        self.share = Share()
        self.ui_q = queue.Queue()
        self.running = True

        self.screen = "main"
        self.hits = []
        self.scroll_regions = []
        self.scroll = {"strips": 0, "takes": 0, "nets": 0}
        self.press = None
        self.dragging = False
        self.toast_msg, self.toast_until = "", 0

        self.levels, self.peak_at, self.hist = {}, {}, {}
        self.last_hist = 0
        self.ifaces, self.headphones = [], -1
        self.cards_sig = None
        self.last_hotplug = 0

        self.usb_root = None
        # The USB drive stays read-only (safe to unplug) except while we write to it.
        # --simulate: set ACB_SIM_USB to a folder to stand in for a drive.
        sim_usb = os.environ.get("ACB_SIM_USB")
        self.drive = (SimUsbDrive(sim_usb) if sim_usb else None) if simulate else UsbDrive()
        self.usb_state = "none"          # "none", "safe" or "writing"
        self.preparing = False           # getting the USB drive ready to record
        self.other_items = []            # other devices' recordings on the USB drive
        self.other_scan = ""             # "" or a status line while looking
        self.free = {"sd": 0, "usb": 0}
        self.trash = {"sd": 0, "usb": 0}
        self.last_disk = 0
        self.disk_busy = False
        self.rec_bps = 0
        self.rec_dest = "sd"

        self.takes = []
        self.playing_dir = None
        self.trash_items = []
        self.confirm = None          # {"title", "text", "ok", "fn"} while an "Are you sure?" box is open
        self.drag_regions = []       # (rect, on_move(pos), on_end(pos)) for scrubbing
        self.cur_take = None         # take shown on the take screen
        self.ov = None               # its overview, durations and check result
        self.take_pos = 0.0          # where playback starts on the take screen
        self.scrub_x = None          # finger position while scrubbing
        self.low_warned = False
        self.recovery_checked = set()    # recording folders already checked for cut-off takes
        self.cal = None                  # touch calibration in progress
        self.cal_offered = False

        self.wifi_ssid, self.wifi_ip = None, ""
        self.last_wifi = 0
        self.nets, self.scanning = [], False
        self.pending, self.pending_secure = None, True
        self.pwd, self.kb_shift, self.kb_sym, self.show_pwd = "", False, False, False
        self.wifi_err, self.connecting = "", False

        self.user = getpass.getuser()
        self.host = socket.gethostname()

        self.reload_devices(first=True)
        self.refresh_disk(sync=True)
        self.refresh_wifi()

    # ------------------------------------------------------------------ helpers
    def bg(self, fn, done=None):
        def run():
            try:
                res = fn()
            except Exception as e:      # keep the UI alive whatever happens
                res = e
            if done:
                self.ui_q.put(lambda: done(res))
        threading.Thread(target=run, daemon=True).start()

    def toast(self, msg, secs=3.5):
        self.toast_msg, self.toast_until = msg, time.monotonic() + secs

    def font(self, size, bold=False, mono=False):
        return self.fonts.get(size, bold, mono)

    def render(self, s, size, color, bold=False, mono=False):
        k = (s, size, color, bold, mono)
        t = self.tcache.get(k)
        if t is None:
            if len(self.tcache) > 3000:
                self.tcache.clear()
            t = self.font(size, bold, mono).render(s, True, color)
            self.tcache[k] = t
        return t

    def text(self, s, pos, size=13, color=None, bold=False, mono=False, anchor="topleft", maxw=None):
        color = color or C["text"]
        if maxw is not None:
            s = self.fit(s, size, maxw, bold, mono)
        t = self.render(s, size, color, bold, mono)
        r = t.get_rect(**{anchor: pos})
        self.surf.blit(t, r)
        return r

    def tw(self, s, size, bold=False, mono=False):
        return self.font(size, bold, mono).size(s)[0]

    def fit_size(self, s, size, maxw, bold=False, mono=False, smallest=9):
        """Largest text size up to `size` at which `s` fits in maxw (for things that must not be cut, like addresses)."""
        while size > smallest and self.tw(s, size, bold, mono) > maxw:
            size -= 1
        return size

    def fit(self, s, size, maxw, bold=False, mono=False):
        if self.tw(s, size, bold, mono) <= maxw:
            return s
        while s and self.tw(s + "…", size, bold, mono) > maxw:
            s = s[:-1]
        return s + "…"

    def wrap(self, s, size, maxw, bold=False):
        words, lines, cur = s.split(" "), [], ""
        for w in words:
            t = (cur + " " + w).strip()
            if self.tw(t, size, bold) <= maxw or not cur:
                cur = t
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return lines

    def rrect(self, rect, fill=None, radius=8, border=None, bw=1):
        rect = pygame.Rect(rect)
        if fill is not None:
            pygame.draw.rect(self.surf, fill, rect, border_radius=radius)
        if border is not None:
            pygame.draw.rect(self.surf, border, rect, bw, border_radius=radius)

    def dashed_rect(self, rect, color, dash=6, gap=4, radius=8):
        r = pygame.Rect(rect)
        for x0, y0, x1, y1 in ((r.left + radius, r.top, r.right - radius, r.top),
                               (r.left + radius, r.bottom - 1, r.right - radius, r.bottom - 1)):
            x = x0
            while x < x1:
                pygame.draw.line(self.surf, color, (x, y0), (min(x + dash, x1), y1), 2)
                x += dash + gap
        for x in (r.left, r.right - 1):
            y = r.top + radius
            while y < r.bottom - radius:
                pygame.draw.line(self.surf, color, (x, y), (x, min(y + dash, r.bottom - radius)), 2)
                y += dash + gap
        for cx, cy, a0 in ((r.left + radius, r.top + radius, math.pi / 2), (r.right - radius, r.top + radius, 0),
                           (r.left + radius, r.bottom - radius, math.pi), (r.right - radius, r.bottom - radius, -math.pi / 2)):
            pygame.draw.arc(self.surf, color, (cx - radius, cy - radius, radius * 2, radius * 2), a0, a0 + math.pi / 2, 2)

    EDGE = 14    # a button this close to the screen's edge also takes taps right out to the edge

    def hit_rect(self, rect):
        """The area that answers a tap. Buttons near the screen's edge reach out to it, since
        the case's frame makes the last few pixels hard to press (the ✕ in a corner, say)."""
        r = pygame.Rect(rect)
        if r.left <= self.EDGE:
            r.width += r.left
            r.left = 0
        if r.top <= self.EDGE:
            r.height += r.top
            r.top = 0
        if W - r.right <= self.EDGE:
            r.width = W - r.left
        if H - r.bottom <= self.EDGE:
            r.height = H - r.top
        return r

    def hit(self, rect, fn, enabled=True):
        self.hits.append((pygame.Rect(rect), fn, enabled))

    def button(self, rect, label, fn, enabled=True, fill=None, border=None, color=None, size=14, bold=True, radius=10):
        rect = pygame.Rect(rect)
        self.rrect(rect, fill or C["btn"], radius, border or C["btnb"])
        self.text(label, rect.center, size, color or C["text"], bold, anchor="center", maxw=rect.w - 12)
        if not enabled:
            self.dim(rect, radius)
        self.hit(rect, fn, enabled)
        return rect

    def dim(self, rect, radius=8):
        s = pygame.Surface(pygame.Rect(rect).size, pygame.SRCALPHA)
        pygame.draw.rect(s, (14, 16, 19, 140), s.get_rect(), border_radius=radius)
        self.surf.blit(s, pygame.Rect(rect).topleft)

    def label(self, s, pos):
        self.text(s.upper(), pos, 11, C["muted"], True)

    # icons
    def icon_wifi(self, cx, cy, color, off=False, scale=1.0):
        for r in (10, 6.5, 3):
            rr = r * scale
            rect = pygame.Rect(0, 0, rr * 2, rr * 2)
            rect.center = (cx, cy + 5 * scale)
            pygame.draw.arc(self.surf, color, rect, math.pi / 4, 3 * math.pi / 4, max(2, int(2 * scale)))
        pygame.draw.circle(self.surf, color, (cx, int(cy + 5 * scale)), max(2, int(1.6 * scale)))
        if off:
            pygame.draw.line(self.surf, color, (cx - 9 * scale, cy - 7 * scale), (cx + 9 * scale, cy + 9 * scale), 2)

    def icon_play(self, cx, cy, s, color):
        pygame.draw.polygon(self.surf, color, [(cx - s * 0.4, cy - s * 0.55), (cx - s * 0.4, cy + s * 0.55), (cx + s * 0.55, cy)])

    def icon_stop(self, cx, cy, s, color):
        pygame.draw.rect(self.surf, color, (cx - s / 2, cy - s / 2, s, s), border_radius=2)

    def icon_close(self, cx, cy, color):
        pygame.draw.line(self.surf, color, (cx - 7, cy - 7), (cx + 7, cy + 7), 3)
        pygame.draw.line(self.surf, color, (cx + 7, cy - 7), (cx - 7, cy + 7), 3)

    def icon_chevron(self, cx, cy, direction, color, s=10):
        d = -1 if direction == "left" else 1
        pts = [(cx - d * s * 0.5, cy - s), (cx + d * s * 0.5, cy), (cx - d * s * 0.5, cy + s)]
        pygame.draw.lines(self.surf, color, False, pts, 4)

    def icon_sliders(self, cx, cy, color):
        for dy, kx in ((-6, 4), (0, -3), (6, 6)):
            pygame.draw.line(self.surf, color, (cx - 9, cy + dy), (cx + 9, cy + dy), 2)
            pygame.draw.circle(self.surf, C["chip"], (cx + kx, cy + dy), 3)
            pygame.draw.circle(self.surf, color, (cx + kx, cy + dy), 3, 2)

    def icon_lock(self, cx, cy, color):
        pygame.draw.rect(self.surf, color, (cx - 6, cy - 1, 12, 9), 2, border_radius=2)
        pygame.draw.arc(self.surf, color, (cx - 4, cy - 8, 8, 10), 0, math.pi, 2)

    def icon_link(self, cx, cy, color):
        pygame.draw.ellipse(self.surf, color, (cx - 9, cy - 4, 11, 8), 2)
        pygame.draw.ellipse(self.surf, color, (cx - 2, cy - 4, 11, 8), 2)

    def icon_drive(self, cx, cy, color):
        pygame.draw.rect(self.surf, color, (cx - 9, cy - 5, 18, 10), 2, border_radius=2)
        pygame.draw.circle(self.surf, color, (cx - 4, cy), 1)
        pygame.draw.circle(self.surf, color, (cx, cy), 1)

    # ------------------------------------------------------------------ devices / disk / wifi
    def reload_devices(self, first=False):
        if self.engine.recording:
            return
        self.player.stop()
        self.engine.close()
        self.ifaces, self.headphones = self.ifaces_provider()
        for i, f in enumerate(self.ifaces):
            f.color = IFACE_COLORS[i % len(IFACE_COLORS)]
        self.cards_sig = devices.cards_signature()
        self.levels, self.peak_at, self.hist = {}, {}, {}
        rate = self.S["rate"]
        bad = self.engine.check_rate(self.ifaces, rate)
        if bad and rate != 48000:
            self.toast(f"{', '.join(bad)} can't run at {rate_label(rate)}. Using 48 kHz.")
            rate = 48000
            self.S["rate"] = rate
        errors = self.engine.open(self.ifaces, rate)
        if errors:
            self.toast(errors[0][:90], 6)
        elif not first:
            names = ", ".join(f.name for f in self.ifaces) or "none"
            self.toast("Interfaces: " + names)

    def check_hotplug(self, now):
        if now - self.last_hotplug < 2.0:
            return
        self.last_hotplug = now
        if self.engine.recording:
            dead = self.engine.dead_streams()
            if dead:
                self.stop_recording(reason="An interface was disconnected. Recording saved.")
            return
        if self.simulate or self.player.playing:
            return
        sig = devices.cards_signature()
        if sig != self.cards_sig:
            try:
                self.sd._terminate()
                self.sd._initialize()
            except Exception:
                pass
            self.reload_devices()

    def dest(self):
        if self.engine.recording:
            return self.rec_dest
        return "usb" if self.S["dest"] == "usb" and self.usb_root else "sd"

    def dest_name(self, d=None):
        return "USB drive" if (d or self.dest()) == "usb" else "SD card"

    def rec_dir(self, d=None, create=False):
        """The recordings folder. On the USB drive it's only created when we write (create=True,
        with the drive made writable first)."""
        d = d or self.dest()
        if d == "usb" and self.usb_root:
            return storage.recordings_dir(self.usb_root, create=create)
        return storage.recordings_dir(storage.SD_ROOT)

    def on_usb(self, path):
        return bool(self.usb_root and path and os.path.abspath(path).startswith(os.path.abspath(self.usb_root) + os.sep))

    def usb_write(self, fn, done=None, busy_msg="The USB drive is busy. Try again in a moment."):
        """Run fn in the background with the USB drive writable, then make it read-only again."""
        drive = self.drive

        def work():
            with drive.writable():
                return fn()

        def finish(res):
            if isinstance(res, Exception):
                self.toast(busy_msg if isinstance(res, OSError) else f"Couldn't do that: {res}"[:90], 6)
            self.usb_state = drive.state if drive else "none"
            if done:
                done(res)
        self.usb_state = "writing"
        self.bg(work, finish)

    def refresh_disk(self, sync=False):
        recording, rec_dest, rec_bps = self.engine.recording, self.rec_dest, self.rec_bps
        reserve = self.S["reserve_gb"] * 1e9
        checked = self.recovery_checked

        drive = self.drive

        def work():
            usb = drive.poll() if drive else None
            dirs = {"sd": storage.recordings_dir(storage.SD_ROOT)}
            if usb:
                dirs["usb"] = storage.recordings_dir(usb, create=False)
            purged = 0
            # While recording, clear the oldest takes out of the Trash if the drive
            # gets within ~2 minutes of the safety buffer.
            if recording and rec_dest in dirs:
                d = dirs[rec_dest]
                while storage.free_bytes(d) - reserve < rec_bps * 120:
                    if not storage.purge_oldest(d):
                        break
                    purged += 1
            # Fix up takes cut off by a power cut (once per folder; never the take being recorded).
            recovered = []
            for k, v in dirs.items():
                if v in checked:
                    continue
                if k == "usb" and recovery.pending(v):
                    try:
                        with drive.writable():          # repairs write, so briefly read-write
                            recovered += recovery.recover_all(v)
                    except OSError:
                        continue                         # busy: try again next time
                elif k != "usb":
                    recovered += recovery.recover_all(v)
                checked.add(v)
            free = {k: storage.free_bytes(v) for k, v in dirs.items()}
            trash = {k: storage.trash_bytes(v) for k, v in dirs.items()}
            return usb, free, trash, purged, recovered, (drive.state if drive else "none")

        def done(res):
            self.disk_busy = False
            if isinstance(res, Exception):
                return
            usb, free, trash, purged, recovered, state = res
            if usb != self.usb_root:
                self.other_items = []
                if self.screen == "takes":
                    self.reload_takes()
            self.usb_root = usb
            self.usb_state = state
            self.free = {"sd": free.get("sd", 0), "usb": free.get("usb", 0)}
            self.trash = {"sd": trash.get("sd", 0), "usb": trash.get("usb", 0)}
            if recovered:
                r = recovered[-1]
                more = f" (and {len(recovered) - 1} more)" if len(recovered) > 1 else ""
                self.toast(f"Recovered {r.get('name', 'a take')}{more} after a power cut: "
                           f"{hms(r.get('duration', 0))} saved.", 8)
            if purged:
                self.toast(f"Made room by clearing {purged} take{'s' if purged != 1 else ''} out of the Trash.")

        if sync:
            done(work())
        elif not self.disk_busy:
            self.disk_busy = True
            self.bg(work, done)

    def refresh_wifi(self):
        def work():
            return self.wifi.status(), self.wifi.ip_address()

        def done(res):
            if not isinstance(res, Exception):
                self.wifi_ssid, self.wifi_ip = res
        self.bg(work, done)

    # ------------------------------------------------------------------ channel model
    def chan_id(self, f, n):
        return f"{f.short}-{n}"

    def armed(self, cid):
        return self.S["armed"].get(cid, True)

    def linked(self, f, n):
        v = self.S["links"].get(self.chan_id(f, n))
        return (n in f.stereo) if v is None else v

    def groups(self):
        out = []
        for f in self.ifaces:
            n = 1
            while n <= f.ins:
                a = self.chan_id(f, n)
                if n + 1 > f.ins:
                    out.append({"f": f, "n": n, "pair": False, "stereo": False, "w": MONO_W,
                                "strips": [{"f": f, "n": n, "ids": [a], "stereo": False, "w": MONO_W}]})
                else:
                    b = self.chan_id(f, n + 1)
                    st = self.linked(f, n)
                    strips = ([{"f": f, "n": n, "ids": [a, b], "stereo": True, "w": PAIR_W}] if st else
                              [{"f": f, "n": n, "ids": [a], "stereo": False, "w": MONO_W},
                               {"f": f, "n": n + 1, "ids": [b], "stereo": False, "w": MONO_W}])
                    out.append({"f": f, "n": n, "pair": True, "stereo": st, "w": PAIR_W, "strips": strips,
                                "device": st and n in f.stereo and self.chan_id(f, n) not in self.S["links"]})
                n += 2
        return out

    def armed_channels(self):
        return sum(1 for f in self.ifaces for n in range(1, f.ins + 1) if self.armed(self.chan_id(f, n)))

    def bytes_per_sec(self):
        return self.S["rate"] * BYTES_PER_SAMPLE[self.S["bits"]] * self.armed_channels()

    def time_left(self):
        d = self.dest()
        bps = self.rec_bps if self.engine.recording else self.bytes_per_sec()
        avail = self.available(d) - self.S["reserve_gb"] * 1e9
        if bps <= 0:
            return float("inf")
        return max(0.0, avail / bps)

    def available(self, d):
        """Free space plus whatever is in the Trash (it gets cleared when needed)."""
        return self.free[d] + self.trash[d]

    def toggle_arm(self, ids, val):
        a = dict(self.S["armed"])
        for i in ids:
            a[i] = val
        self.S["armed"] = a

    def toggle_link(self, g):
        f, n = g["f"], g["n"]
        a_id, b_id = self.chan_id(f, n), self.chan_id(f, n + 1)
        links = dict(self.S["links"])
        links[a_id] = not g["stereo"]
        self.S["links"] = links
        if not g["stereo"]:
            self.toggle_arm([b_id], self.armed(a_id))

    # ------------------------------------------------------------------ recording
    def start_recording(self):
        if self.engine.recording or not self.ifaces or self.preparing:
            return
        if self.armed_channels() == 0:
            self.toast("Arm at least one channel first.")
            return
        if self.time_left() <= 0:
            self.toast("Not enough free space on the " + self.dest_name() + ".")
            return
        d = self.dest()
        if d != "usb":
            return self.begin_recording(d)
        # The USB drive is read-only until now: make it writable first (takes a moment).
        if self.player.playing and self.on_usb(self.playing_dir):
            self.player.stop()               # an open file would keep the drive busy
            self.playing_dir = None
        self.preparing = True
        self.toast("Getting the USB drive ready…", 10)
        drive = self.drive

        def done(res):
            self.preparing = False
            self.usb_state = drive.state
            if isinstance(res, Exception):
                self.toast(f"Couldn't record to the USB drive: {res}"[:110], 6)
                return
            self.usb_root = res
            self.toast_until = 0
            if not self.begin_recording("usb"):
                drive.release()
                self.usb_state = drive.state
        self.bg(drive.acquire, done)

    def begin_recording(self, d):
        """Start writing a take to d ("sd", or "usb" once it's writable). True if it started."""
        try:
            rec_dir = self.rec_dir(d, create=True)
            num = storage.next_take_number(rec_dir)
            take_dir = storage.new_take_dir(rec_dir, num)
        except OSError as e:
            self.toast(f"Couldn't start recording: {e}"[:90], 6)
            return False
        tracks = []
        for g in self.groups():
            for s in g["strips"]:
                if not self.armed(s["ids"][0]):
                    continue
                f, n = s["f"], s["n"]
                if s["stereo"]:
                    tracks.append({"short": f.short, "chans": [n - 1, n], "file": f"{f.short}_{n:02d}-{n + 1:02d}.wav"})
                else:
                    tracks.append({"short": f.short, "chans": [n - 1], "file": f"{f.short}_{n:02d}.wav"})
        meta = {
            "name": f"Take {num}", "rate": self.S["rate"], "bits": self.S["bits"],
            "channels": self.armed_channels(), "tracks": len(tracks), "dest": self.dest_name(d),
            "interfaces": [f.name for f in self.ifaces], "clock": self.clock_master().name if self.ifaces else None,
            "track_list": [{"file": t["file"], "interface": next(f.name for f in self.ifaces if f.short == t["short"]),
                            "inputs": [c + 1 for c in t["chans"]]} for t in tracks],
        }
        try:
            fat32 = storage.fs_type(take_dir) in ("vfat", "msdos", "fat", "fat32")
            self.engine.start_recording(take_dir, tracks, self.S["bits"], meta, fat32=fat32)
        except Exception as e:
            self.toast(f"Couldn't start recording: {e}"[:90], 6)
            return False
        self.player.stop()
        self.playing_dir = None
        self.rec_bps = self.bytes_per_sec()
        self.rec_dest = d
        self.last_disk = time.monotonic()
        self.low_warned = False
        return True

    def ask_stop(self):
        """The Stop button asks first, in case it was pressed by accident. Recording carries on meanwhile."""
        if not self.engine.recording:
            return
        def stop():
            if self.engine.recording:
                self.stop_recording()
        self.ask("Stop recording?", "Are you sure you want to stop recording? "
                 f"It's been recording for {hms(self.engine.elapsed())}.", "Stop", stop)
        self.confirm["stop"] = True

    # ---------- touch calibration (resistive 3.5" screen)
    CAL_POINTS = ((0.1, 0.12), (0.9, 0.12), (0.9, 0.88), (0.1, 0.88), (0.5, 0.5))

    def resistive_touch(self):
        if self.touch:
            return fbdisplay.is_resistive(self.touch.name)
        return self.simulate and self.out_size is not None      # lets the small layout be tried on a computer

    def start_calibration(self):
        self.cal = {"i": 0, "raw": [], "back": self.screen if self.screen != "calibrate" else "main",
                    "msg": "", "can_cancel": bool(self.touch and self.touch.matrix) or self.touch is None}
        if self.touch:
            self.touch.raw_listener = lambda raw: self.ui_q.put(lambda: self.cal_tap(raw))
        self.screen = "calibrate"

    def cal_cancel_rect(self):
        return pygame.Rect(W // 2 - 80, H - 70, 160, 48)      # hidden while a target is at the bottom

    def cal_tap(self, raw):
        c = self.cal
        if not c or self.screen != "calibrate":
            return
        # With an earlier calibration, a tap on Cancel still works.
        if c["can_cancel"] and self.touch and self.touch.matrix and self.CAL_POINTS[c["i"]][1] != 0.88:
            a, b, cc, d, e, f = self.touch.matrix
            pos = ((a * raw[0] + b * raw[1] + cc) * W, (d * raw[0] + e * raw[1] + f) * H)
            if self.cal_cancel_rect().collidepoint(pos):
                return self.end_calibration(saved=False)
        c["raw"].append(raw)
        c["i"] += 1
        if c["i"] < len(self.CAL_POINTS):
            return
        m = fbdisplay.fit_calibration(c["raw"], self.CAL_POINTS)
        # How far off is each tap with the new calibration? (as a share of the screen)
        err = max(math.hypot(m[0] * rx + m[1] * ry + m[2] - tx, m[3] * rx + m[4] * ry + m[5] - ty)
                  for (rx, ry), (tx, ty) in zip(c["raw"], self.CAL_POINTS))
        if err > 0.05:
            c.update(i=0, raw=[], msg="Those taps didn't line up. Let's try again: press firmly on the center of each target.")
            return
        if self.touch:
            fbdisplay.save_calibration(self.touch.name, m)
            self.touch.reload_calibration()
        self.end_calibration(saved=True)

    def end_calibration(self, saved):
        back = self.cal["back"] if self.cal else "main"
        if self.touch:
            self.touch.raw_listener = None
        self.cal = None
        self.screen = back
        if saved:
            self.toast("Touch calibrated. To redo it: Settings → Calibrate touch.", 5)

    def draw_calibrate(self, now):
        c = self.cal
        self.surf.fill((0, 0, 0))
        tx, ty = self.CAL_POINTS[min(c["i"], len(self.CAL_POINTS) - 1)]
        x, y = int(tx * W), int(ty * H)
        pygame.draw.circle(self.surf, C["red"], (x, y), 22, 3)
        pygame.draw.line(self.surf, C["text"], (x - 34, y), (x + 34, y), 2)
        pygame.draw.line(self.surf, C["text"], (x, y - 34), (x, y + 34), 2)
        pygame.draw.circle(self.surf, C["text"], (x, y), 3)
        top = 300 if ty == 0.5 else 150          # keep the words away from the target
        self.text("Touch calibration", (W // 2, top), 18, bold=True, anchor="center")
        msg = c["msg"] or "Press firmly on the center of each target. A fingernail or stylus works best."
        yy = top + int(30 * BOOST)
        for ln in self.wrap(msg, 13, W - 240):
            self.text(ln, (W // 2, yy), 13, C["soft"], anchor="center")
            yy += int(18 * BOOST)
        self.text(f"{c['i'] + 1} of {len(self.CAL_POINTS)}", (W // 2, yy + 8), 13, C["muted"], anchor="center")
        if c["can_cancel"] and ty != 0.88:
            r = self.cal_cancel_rect()
            self.rrect(r, C["btn"], 10, C["btnb"])
            self.text("Cancel", r.center, 14, C["soft"], True, anchor="center")
            if not self.touch:
                self.hit(r, lambda: self.end_calibration(saved=False))

    def stop_recording(self, reason=None):
        if self.confirm and self.confirm.get("stop"):
            self.confirm = None          # stopped some other way while the box was open
        was_usb = self.rec_dest == "usb" and self.engine.recording
        meta = self.engine.stop_recording()
        if meta:
            try:
                daw.write_sessions(meta["dir"], meta)
            except OSError:
                pass                 # e.g. the USB drive was pulled out
        msg = reason or (f"Saved {meta.get('name', 'take')} ({hms(meta.get('duration', 0))}) "
                         f"to the {meta.get('dest', 'drive')}." if meta else "")
        if not was_usb:
            self.refresh_disk()
            if msg:
                self.toast(msg)
            return
        # Flush everything to the USB drive and make it read-only again before saying it's safe.
        self.toast((msg + " " if msg else "") + "Finishing up on the USB drive, don't unplug it yet…", 10)
        drive = self.drive

        def done(res):
            self.usb_state = drive.state
            if drive.state == "none":
                tail = ""                    # it's already been pulled out
            elif res is True:
                tail = "You can unplug the USB drive now."
            else:
                tail = "Still finishing on the USB drive. Wait a moment before unplugging it."
            self.toast(" ".join(x for x in (msg, tail) if x), 6)
            self.refresh_disk()
        self.bg(drive.release, done)

    def clock_master(self):
        if not self.ifaces:
            return None
        for f in self.ifaces:
            if f.short == self.S["clock"]:
                return f
        return max(self.ifaces, key=lambda f: f.ins)

    # ------------------------------------------------------------------ main loop
    def run(self, screenshot_dir=None):
        shots = ["main", "settings", "takes", "share", "wifi", "wifipass"]
        shot_i, shot_t = 0, time.monotonic() + 2.5
        if screenshot_dir:
            os.makedirs(screenshot_dir, exist_ok=True)
        try:
            while self.running:
                now = time.monotonic()
                while True:
                    try:
                        self.ui_q.get_nowait()()
                    except queue.Empty:
                        break
                for ev in pygame.event.get():
                    self.handle(self.from_window(ev))
                self.update(now)
                self.draw(now)
                shown = self.present()
                if screenshot_dir and now >= shot_t:
                    pygame.image.save(shown, os.path.join(screenshot_dir, f"{shot_i}_{self.screen}.png"))
                    shot_i += 1
                    if shot_i >= len(shots):
                        break
                    nxt = shots[shot_i]
                    if nxt == "wifipass":
                        self.open_password("GigPhone", True)
                        self.pwd = "secret1"
                    else:
                        self.go(nxt)
                    shot_t = now + 1.5
                self.clock.tick(FPS)
        finally:
            if self.engine.recording:
                self.engine.stop_recording()
            self.player.stop()
            self.share.stop()
            self.engine.close()
            if self.fb:
                self.fb.clear()
                self.fb.close()
            pygame.quit()

    def present(self):
        """Put the frame on the screen (shrunk to fit on the 3.5" screen). Returns what was shown."""
        out = self.surf
        if self.out_size:
            out = pygame.transform.smoothscale(self.surf, self.out_size)
        if self.fb:
            self.fb.show(out)
        else:
            if out is not self.window:
                self.window.blit(out, (0, 0))
            pygame.display.flip()
        return out

    def from_window(self, ev):
        """Mouse positions in a shrunk window (testing the small layout on a computer) -> layout positions."""
        if self.window is not None and self.out_size and hasattr(ev, "pos"):
            sx, sy = W / self.out_size[0], H / self.out_size[1]
            d = dict(ev.dict)
            d["pos"] = (int(ev.pos[0] * sx), int(ev.pos[1] * sy))
            if "rel" in d:
                d["rel"] = (int(d["rel"][0] * sx), int(d["rel"][1] * sy))
            return pygame.event.Event(ev.type, d)
        return ev

    def update(self, now):
        if (self.touch and self.touch.needs_calibration and not self.cal_offered
                and self.screen != "calibrate" and not self.engine.recording):
            self.cal_offered = True          # resistive screen with no calibration yet: do it first
            self.start_calibration()
        peaks = self.engine.read_peaks()
        dt = 1.0 / FPS
        push = now - self.last_hist >= HIST_EVERY
        if push:
            self.last_hist = now
        for f in self.ifaces:
            p = peaks.get(f.short)
            for n in range(1, f.ins + 1):
                cid = self.chan_id(f, n)
                raw = float(p[n - 1]) if p is not None and n - 1 < len(p) else 0.0
                if raw >= CLIP:
                    self.peak_at[cid] = now
                lvl = max(to_meter(raw), self.levels.get(cid, 0.0) - dt * 0.33)
                self.levels[cid] = lvl
                if push:
                    h = self.hist.get(cid)
                    if h is None:
                        h = self.hist[cid] = collections.deque([0.0] * HIST_LEN, maxlen=HIST_LEN)
                    h.append(lvl)
        if self.engine.recording:
            problem = self.engine.problem()
            if problem:
                self.stop_recording(reason=f"{problem} Recording stopped. Everything up to now is saved.")
        if now - self.last_disk >= DISK_EVERY:
            self.last_disk = now
            self.refresh_disk()
            if self.engine.recording:
                left = self.time_left()
                if left <= 0:
                    self.stop_recording(reason="The drive is almost full, so recording stopped safely. Everything is saved.")
                elif left < 600 and not self.low_warned:
                    self.low_warned = True
                    self.toast(f"Less than 10 minutes of space left on the {self.dest_name()}. "
                               "Recording will stop safely before it fills up.", 8)
        if now - self.last_wifi >= 10:
            self.last_wifi = now
            self.refresh_wifi()
        self.check_hotplug(now)
        if self.player.done and self.playing_dir:
            self.player.stop()
            self.playing_dir = None

    def go(self, screen):
        if self.screen == "share" and screen != "share":
            self.share.stop()
        self.screen = screen
        if screen == "takes":
            self.reload_takes()
            self.scroll["takes"] = 0
        elif screen == "wifi":
            self.scan_wifi()
        elif screen == "share" and self.wifi_ssid:
            ok, msg = self.share.start(self.rec_dir(), self.dest_name(),
                                       writable=self.drive.writable if self.dest() == "usb" and self.drive else None)
            if not ok:
                self.toast(msg, 6)

    # ------------------------------------------------------------------ input
    def handle(self, ev):
        if (self.screen == "calibrate" and not self.touch and ev.type == pygame.MOUSEBUTTONUP
                and not (self.cal["can_cancel"] and self.cal_cancel_rect().collidepoint(ev.pos))):
            return self.cal_tap((ev.pos[0] / W, ev.pos[1] / H))     # testing on a computer
        if ev.type == pygame.QUIT:
            self.running = False
        elif ev.type == pygame.KEYDOWN and ev.key == pygame.K_ESCAPE:
            self.running = False
        elif ev.type == pygame.MOUSEBUTTONDOWN and ev.button == 1 and not self.confirm and any(
                r.collidepoint(ev.pos) for r, _, _ in self.drag_regions):
            rect, move, end = next(d for d in reversed(self.drag_regions) if d[0].collidepoint(ev.pos))
            self.press = {"pos": ev.pos, "drag": (rect, move, end), "region": None, "start": 0}
            move(ev.pos)
        elif ev.type == pygame.MOUSEMOTION and self.press and self.press.get("drag"):
            self.press["drag"][1](ev.pos)
        elif ev.type == pygame.MOUSEBUTTONUP and ev.button == 1 and self.press and self.press.get("drag"):
            self.press["drag"][2](ev.pos)
            self.press = None
        elif ev.type == pygame.MOUSEBUTTONDOWN and ev.button == 1:
            region = None
            for name, rect, axis, mx in ([] if self.confirm else self.scroll_regions):
                if rect.collidepoint(ev.pos):
                    region = (name, axis, mx)
            self.press = {"pos": ev.pos, "region": region, "start": self.scroll.get(region[0], 0) if region else 0}
            self.dragging = False
        elif ev.type == pygame.MOUSEMOTION and self.press:
            dx = ev.pos[0] - self.press["pos"][0]
            dy = ev.pos[1] - self.press["pos"][1]
            reg = self.press["region"]
            if reg:
                name, axis, mx = reg
                d = dx if axis == "x" else dy
                if abs(d) > 12:
                    self.dragging = True
                if self.dragging:
                    self.scroll[name] = clamp(self.press["start"] - d, 0, mx)
        elif ev.type == pygame.MOUSEBUTTONUP and ev.button == 1:
            if self.press and not self.dragging:
                for rect, fn, enabled in reversed(self.hits):
                    if self.hit_rect(rect).collidepoint(ev.pos):
                        if enabled:
                            fn()
                        break
            self.press = None
            self.dragging = False

    # ------------------------------------------------------------------ drawing
    def draw(self, now):
        self.hits = []
        self.scroll_regions = []
        self.drag_regions = []
        self.surf.fill(C["bg"])
        getattr(self, "draw_" + self.screen)(now)
        if self.confirm:
            self.draw_confirm()
        if self.toast_msg and now < self.toast_until and self.screen != "calibrate":
            lines = self.wrap(self.toast_msg, 14, 560)
            lh = int(20 * BOOST)
            h = 16 + lh * len(lines)
            r = pygame.Rect(0, 0, 600, h)
            r.midbottom = (W // 2, H - 88 if self.screen in ("main", "take") else H - 12)
            self.rrect(r, (40, 45, 54), 10, (70, 78, 90))
            for i, ln in enumerate(lines):
                self.text(ln, (r.centerx, r.top + 8 + i * lh), 14, C["text"], anchor="midtop")

    def header(self, title, back=None, close=None):
        if back:
            r = self.button((12, 6, 44, 44), "", back)
            self.icon_chevron(r.centerx, r.centery, "left", C["text"], 8)
            self.text(title, (66, 28), 17, bold=True, anchor="midleft", maxw=520)
        else:
            self.text(title, (12, 28), 17, bold=True, anchor="midleft", maxw=520)
        if close:
            r = self.button((W - 56, 6, 44, 44), "", close)
            self.icon_close(r.centerx, r.centery, C["text"])

    # ---------- main screen
    def draw_main(self, now):
        rec = self.engine.recording
        # top bar
        pygame.draw.line(self.surf, C["line"], (0, 51), (W, 51))
        sr = self.button((W - 52, 4, 44, 44), "", lambda: self.go("settings"), enabled=not rec)
        self.icon_sliders(sr.centerx, sr.centery, C["text"])
        val = left_fmt(self.time_left())
        right = W - 60
        vw = self.tw(val, 18, True, True)
        lw = self.tw("Time remaining:", 13)
        low = rec and self.time_left() < 600
        self.text(val, (right, 7), 18, C["cliptext"] if low else C["text"], bold=True, mono=True, anchor="topright")
        self.text("Time remaining:", (right - vw - 6, 11), 13, C["soft"], anchor="topright")
        sub = f"on {self.dest_name()} · {rate_label(self.S['rate'])} / {bit_label(self.S['bits'])} · {self.armed_channels()} ch"
        sw = self.tw(sub, 12)
        self.text(sub, (right, 30), 12, C["muted"], anchor="topright")
        block_left = right - max(vw + 6 + lw, sw)
        wx = block_left - 22
        self.icon_wifi(wx, 22, C["text"] if self.wifi_ssid else C["muted"], off=not self.wifi_ssid)
        x, limit = 12, wx - 20
        for f in self.ifaces:
            io = f"{f.ins} in · {f.outs} out"
            full = 12 + 10 + 8 + self.tw(f.name, 13, True) + 8 + self.tw(io, 12) + 12
            short = 12 + 10 + 8 + self.tw(f.name, 13, True) + 12
            w = full if x + full <= limit else short
            if x + w > limit:
                break
            self.rrect((x, 8, w, 36), C["chip"], 8)
            pygame.draw.circle(self.surf, f.color, (x + 17, 26), 5)
            self.text(f.name, (x + 30, 26), 13, bold=True, anchor="midleft")
            if w == full:
                self.text(io, (x + 30 + self.tw(f.name, 13, True) + 8, 26), 12, C["muted"], anchor="midleft")
            x += w + 8

        # strips
        area = pygame.Rect(0, 52, W, 352)
        groups = self.groups()
        total = sum(g["w"] for g in groups) + 8 * max(0, len(groups) - 1) + 16
        arrows = total > W
        view = pygame.Rect(56, 52, W - 112, 352) if arrows else area
        maxs = max(0, total - view.w)
        self.scroll["strips"] = clamp(self.scroll["strips"], 0, maxs)
        if arrows:
            for side in ("left", "right"):
                r = pygame.Rect(0 if side == "left" else W - 56, 52, 56, 352)
                pygame.draw.rect(self.surf, C["dark"], r)
                pygame.draw.line(self.surf, C["line"], (r.right - 1 if side == "left" else r.left, 52), (r.right - 1 if side == "left" else r.left, 403))
                self.icon_chevron(r.centerx, r.centery, side, C["soft"], 14)
                step = -360 if side == "left" else 360
                self.hit(r, lambda st=step, m=maxs: self.scroll.__setitem__("strips", clamp(self.scroll["strips"] + st, 0, m)))
        self.scroll_regions.append(("strips", view, "x", maxs))
        if not self.ifaces:
            self.text("No USB audio interface found", area.center, 18, bold=True, anchor="center")
            self.text("Plug one in. It will appear here automatically.", (area.centerx, area.centery + 28), 14, C["muted"], anchor="center")
        self.surf.set_clip(view)
        x = view.left + 8 - self.scroll["strips"]
        for g in groups:
            if x + g["w"] >= view.left and x <= view.right:
                self.draw_group(g, x, 60, now, rec)
            x += g["w"] + 8
        self.surf.set_clip(None)

        # transport
        pygame.draw.rect(self.surf, C["dark"], (0, 404, W, 76))
        pygame.draw.line(self.surf, C["line"], (0, 404), (W, 404))
        can_rec = bool(self.ifaces) and self.armed_channels() > 0
        r = pygame.Rect(12, 414, 96, 56)
        if rec:
            self.rrect(r, C["recsolid"], 12)
            col = C["text"] if int(now * 2) % 2 == 0 else (255, 200, 200)
            pygame.draw.circle(self.surf, (255, 255, 255) if int(now * 2) % 2 == 0 else (230, 150, 150), (r.x + 30, r.centery), 8)
            self.text("REC", (r.x + 44, r.centery), 16, col, True, anchor="midleft")
        else:
            self.rrect(r, C["recbg"] if can_rec else C["btn"], 12, C["recb"] if can_rec else C["btnb"], 2)
            col = C["rectext"] if can_rec else C["muted"]
            pygame.draw.circle(self.surf, col, (r.x + 30, r.centery), 8)
            self.text("REC", (r.x + 44, r.centery), 16, col, True, anchor="midleft")
        self.hit(r, self.start_recording, enabled=can_rec and not rec)
        s = self.button((118, 414, 56, 56), "", self.ask_stop, enabled=rec, radius=12)
        self.icon_stop(s.centerx, s.centery, 16, C["text"])
        el = self.engine.elapsed()
        self.text(hms(el), (188, 416), 30, C["cliptext"] if rec else C["text"], True, True)
        xr = self.engine.xruns()
        status = (f"Recording {self.armed_channels()} ch to {self.dest_name()}" if rec
                  else f"{self.armed_channels()} of {sum(f.ins for f in self.ifaces)} channels armed")
        if xr:
            status += f" · {xr} dropouts"
        self.text(status, (188, 452), 12, C["muted"], maxw=260)
        # takes button
        tw_ = 36 + 18 + 10 + self.tw("Takes", 15, True) + 10 + 24
        tr = pygame.Rect(W - 12 - tw_, 414, tw_, 56)
        self.rrect(tr, C["btn"], 12, C["btnb"])
        self.icon_play(tr.x + 26, tr.centery, 16, C["text"])
        self.text("Takes", (tr.x + 46, tr.centery), 15, bold=True, anchor="midleft")
        cnt = str(len(storage.list_takes(self.rec_dir()))) if not rec and now - getattr(self, "_tc_t", 0) > 3 else getattr(self, "_tc", "0")
        if not rec and now - getattr(self, "_tc_t", 0) > 3:
            self._tc, self._tc_t = cnt, now
        b = pygame.Rect(tr.right - 18 - 24, tr.centery - 12, max(24, self.tw(cnt, 12) + 14), 24)
        self.rrect(b, C["btnb"], 12)
        self.text(cnt, b.center, 12, anchor="center")
        if rec:
            self.dim(tr, 12)
        self.hit(tr, lambda: self.go("takes"), enabled=not rec)
        # writing-to button
        dn = self.dest_name()
        ww = 28 + 20 + 10 + max(self.tw("Writing to:", 11), self.tw(dn, 14, True))
        wr = pygame.Rect(tr.left - 10 - ww, 414, ww, 56)
        self.rrect(wr, C["btn"], 12, C["btnb"])
        self.icon_drive(wr.x + 24, wr.centery, C["text"])
        self.text("Writing to:", (wr.x + 44, wr.centery - 2), 11, C["muted"], anchor="bottomleft")
        self.text(dn, (wr.x + 44, wr.centery), 14, bold=True, anchor="topleft")
        if rec:
            self.dim(wr, 12)
        self.hit(wr, lambda: self.go("settings"), enabled=not rec)

    def draw_group(self, g, x, y, now, rec):
        if g["pair"]:
            box = pygame.Rect(x, y, g["w"], 36)
            if g["stereo"]:
                self.rrect(box, C["stereobg"], 8, C["blue"], 2)
                label = "Stereo · device" if g.get("device") else "Stereo"
                lw = self.tw(label, 13, True)
                self.icon_link(box.centerx - lw // 2 - 8, box.centery, C["bluetext"])
                self.text(label, (box.centerx + 8, box.centery), 13, C["bluetext"], True, anchor="center")
            else:
                self.dashed_rect(box, C["dash"])
                self.text("Mono", (x + MONO_W // 2, box.centery), 12, C["soft"], True, anchor="center")
                self.text("Mono", (x + MONO_W + 8 + MONO_W // 2, box.centery), 12, C["soft"], True, anchor="center")
            if rec:
                self.dim(box)
            self.hit(box, lambda gg=g: self.toggle_link(gg), enabled=not rec)
        else:
            self.text("Mono", (x + g["w"] // 2, y + 18), 12, C["muted"], True, anchor="center")
        sx = x
        for s in g["strips"]:
            self.draw_strip(s, sx, y + 42, now, rec)
            sx += s["w"] + 8

    def draw_strip(self, s, x, y, now, rec):
        f, n, ids = s["f"], s["n"], s["ids"]
        w = s["w"]
        self.rrect((x, y, w, 294), C["panel"], 10)
        pygame.draw.rect(self.surf, f.color, (x + 8, y + 8, w - 16, 4), border_radius=2)
        label = f"{f.short} {n}–{n + 1}" if s["stereo"] else f"{f.short} {n}"
        self.text(label, (x + 8, y + 16), 14, bold=True, maxw=w - 16)
        # meters
        mh, mw = 160, 24
        my = y + 42
        total = len(ids) * mw + (len(ids) - 1) * 6
        mx = x + (w - total) // 2
        for k, cid in enumerate(ids):
            r = pygame.Rect(mx + k * (mw + 6), my, mw, mh)
            self.draw_meter(r, self.levels.get(cid, 0.0), self.armed(ids[0]))
            if now - self.peak_at.get(cid, -99) < CLIP_HOLD:
                b = pygame.Rect(r.x + 1, r.y + 3, 22, 22)
                pygame.draw.circle(self.surf, C["clipbg"], b.center, 11)
                pygame.draw.circle(self.surf, C["red"], b.center, 11, 2)
                self.text("!", b.center, 14, C["cliptext"], True, anchor="center")
                self.hit(b.inflate(10, 10), lambda c=cid: self.peak_at.pop(c, None))
        # waveform
        wr = pygame.Rect(x + 8, y + 208, w - 16, 28)
        self.rrect(wr, C["well"], 4)
        armed = self.armed(ids[0])
        color = C["wavoff"] if not armed else (C["cliptext"] if rec else f.color)
        hs = [self.hist.get(c) for c in ids]
        if any(hs):
            vals = [max((h[i] if h else 0.0) for h in hs) for i in range(HIST_LEN)]
            step = (wr.w - 1) / (HIST_LEN - 1)
            mid = wr.centery
            top = [(wr.x + i * step, mid - v * 13) for i, v in enumerate(vals)]
            bot = [(wr.x + i * step, mid + v * 13) for i, v in reversed(list(enumerate(vals)))]
            pygame.draw.polygon(self.surf, color, top + bot)
        # arm button
        ar = pygame.Rect(x + 8, y + 242, w - 16, 44)
        if armed and rec:
            self.rrect(ar, C["recsolid"], 8, C["recsolid"], 2)
            col, lab = C["text"], "REC"
        elif armed:
            self.rrect(ar, C["recbg"], 8, C["recb"], 2)
            col, lab = C["rectext"], "ON"
        else:
            self.rrect(ar, C["btn"], 8, C["btnb"], 2)
            col, lab = C["soft"], "OFF"
        lw = self.tw(lab, 13, True)
        pygame.draw.circle(self.surf, col, (ar.centerx - lw // 2 - 6, ar.centery), 5)
        self.text(lab, (ar.centerx + 5, ar.centery), 13, col, True, anchor="center")
        if rec and not armed:
            self.dim(ar)
        self.hit(ar, lambda i=list(ids), a=armed: self.toggle_arm(i, not a), enabled=not rec)

    def draw_meter(self, r, lvl, on=True):
        if on:
            zones = ((0, GREEN_TOP, C["green"]), (GREEN_TOP, YELLOW_TOP, C["yellow"]), (YELLOW_TOP, 1.0, C["red"]))
        else:   # channel is OFF: still shows the signal, in light gray
            zones = ((0, 1.0, C["meteroff"]),)
        pygame.draw.rect(self.surf, C["well"], r, border_radius=4)
        for a, b, col in zones:
            dimc = tuple(int(c * 0.16 + 11 * 0.84) for c in col)
            y0, y1 = r.bottom - int(r.h * b), r.bottom - int(r.h * a)
            pygame.draw.rect(self.surf, dimc, (r.x, y0, r.w, y1 - y0))
            if lvl > a:
                top = r.bottom - int(r.h * min(lvl, b))
                pygame.draw.rect(self.surf, col, (r.x, top, r.w, y1 - top))

    # ---------- settings
    def opt_style(self, on):
        return (C["bluebg"], C["blue"], (255, 255, 255)) if on else (C["btn"], C["btnb"], C["soft"])

    def opt_button(self, rect, label, on, fn, sub=None, enabled=True):
        fill, border, col = self.opt_style(on)
        rect = pygame.Rect(rect)
        self.rrect(rect, fill, 8, border)
        if sub is None:
            self.text(label, rect.center, 14, col, True, anchor="center", maxw=rect.w - 8)
        else:
            self.text(label, (rect.x + 12, rect.centery - 1), 14, col, True, anchor="bottomleft", maxw=rect.w - 20)
            self.text(sub, (rect.x + 12, rect.centery + 2), 11, C["muted"] if not on else C["bluetext"], anchor="topleft", maxw=rect.w - 20)
        if not enabled:
            self.dim(rect)
        self.hit(rect, fn, enabled)

    def set_rate(self, rate):
        if rate == self.S["rate"]:
            return
        bad = self.engine.check_rate(self.ifaces, rate)
        if bad:
            self.toast(f"{', '.join(bad)} can't record at {rate_label(rate)}.")
            return
        self.S["rate"] = rate
        self.player.stop()
        errs = self.engine.open(self.ifaces, rate)
        if errs:
            self.toast(errs[0][:90], 6)

    def draw_settings(self, now):
        pygame.draw.rect(self.surf, C["sheet"], (0, 0, W, H))
        self.header("Recording settings", close=lambda: self.go("main"))
        cw = (W - 36) // 2
        lx, rx = 12, 24 + cw
        # left column
        self.label("Sample rate", (lx, 58))
        bw = (cw - 12) / 3
        for i, r in enumerate((44100, 48000, 96000)):
            self.opt_button((lx + i * (bw + 6), 76, bw, 40), rate_label(r), self.S["rate"] == r, lambda rr=r: self.set_rate(rr))
        self.label("Bit depth", (lx, 128))
        for i, b in enumerate((16, 24, 32)):
            lab = "32 float" if b == 32 and BOOST > 1 else bit_label(b)       # short form fits the small screen
            self.opt_button((lx + i * (bw + 6), 146, bw, 40), lab, self.S["bits"] == b, lambda bb=b: self.S.__setitem__("bits", bb))
        self.label("Record to", (lx, 198))
        hw = (cw - 6) / 2
        d = self.dest()
        self.opt_button((lx, 216, hw, 46), "SD card", d == "sd", lambda: self.S.__setitem__("dest", "sd"),
                        sub=f"{self.available('sd') / 1e9:.1f} GB free")
        usb_ok = self.usb_root is not None
        self.opt_button((lx + hw + 6, 216, hw, 46), "USB drive", d == "usb", lambda: self.S.__setitem__("dest", "usb"),
                        sub=(f"{self.available('usb') / 1e9:.1f} GB free" + (" · writing" if self.usb_state == "writing" else ""))
                        if usb_ok else "Not connected", enabled=usb_ok)
        if self.resistive_touch():
            self.label("Touchscreen", (lx, 274))
            self.opt_button((lx, 292, hw, 44), "Calibrate touch", False, self.start_calibration)
        # right column
        self.label("Wi-Fi", (rx, 58))
        wr = pygame.Rect(rx, 76, cw, 46)
        self.rrect(wr, C["btn"], 8, C["btnb"])
        self.icon_wifi(wr.x + 22, wr.centery - 2, C["text"], off=not self.wifi_ssid, scale=0.9)
        self.text(self.wifi_ssid or "Not connected", (wr.x + 44, wr.centery - 1), 14, bold=True, anchor="bottomleft", maxw=cw - 130)
        self.text(f"Connected · {self.wifi_ip}" if self.wifi_ssid else "Tap to choose a network",
                  (wr.x + 44, wr.centery + 2), 11, C["muted"])
        self.text("Change", (wr.right - 12, wr.centery), 13, C["link"], True, anchor="midright")
        self.hit(wr, lambda: self.go("wifi"))
        y = 134
        if len(self.ifaces) > 1:
            self.label("Clock source", (rx, y))
            master = self.clock_master()
            for i, f in enumerate(self.ifaces[:2] if len(self.ifaces) <= 2 else self.ifaces[:4]):
                cols = 2
                bx = rx + (i % cols) * (hw + 6)
                by = y + 18 + (i // cols) * 52
                self.opt_button((bx, by, hw, 46), f.name, f is master, lambda ff=f: self.S.__setitem__("clock", ff.short),
                                sub="Clock master" if f is master else f"{f.ins} in")
            rows = (min(len(self.ifaces), 4) + 1) // 2
            y = y + 18 + rows * 52
            for ln in self.wrap("Used as the timing reference. Tracks from other interfaces can drift slightly on long recordings.", 12, cw):
                self.text(ln, (rx, y), 12, C["muted"])
                y += 16
            y += 10
        card = pygame.Rect(rx, y, cw, 120)
        self.rrect(card, C["card"], 10)
        self.text(f"Writing to: {self.dest_name()}", (card.x + 14, card.y + 10), 14, bold=True)
        self.text("Time remaining:", (card.x + 14, card.y + 38), 13, C["soft"], anchor="midleft")
        self.text(left_fmt(self.time_left()), (card.x + 14 + self.tw("Time remaining:", 13) + 8, card.y + 38), 18, bold=True, mono=True, anchor="midleft")
        tb = self.trash[self.dest()]
        free_line = f"{self.available(self.dest()) / 1e9:.1f} GB free"
        if tb > 0:
            free_line += f" (incl. {tb / 1e9:.1f} GB in Trash)"
        self.text(f"{free_line} · {self.S['reserve_gb']:.1f} GB buffer",
                  (card.x + 14, card.y + 56), 12, C["soft"], maxw=cw - 28)
        bps = self.bytes_per_sec()
        line = (f"Writing {bps / 1e6:.2f} MB/s for {self.armed_channels()} channels at {rate_label(self.S['rate'])} / {bit_label(self.S['bits'])}"
                if bps else "No channels armed")
        for i, ln in enumerate(self.wrap(line, 12, cw - 28)[:2]):
            self.text(ln, (card.x + 14, card.y + 76 + i * 16), 12, C["muted"])
        self.draw_credits()

    def draw_credits(self):
        pygame.draw.line(self.surf, C["line"], (12, 428), (W - 12, 428))
        self.text(f"Audio Capture Box v{__version__} · Created by Chris Fortunato, 2026", (12, 436), 12, C["soft"], True)
        self.text("Open source: the code is free to see, use and build on at github.com/cfort6/Audio-Capture-Box",
                  (12, 456), 12, C["muted"], maxw=W - 24)

    # ---------- takes
    def out_options(self):
        opts = []
        if self.headphones >= 0 or self.simulate:
            opts.append(("hp", "Headphone jack"))
        for f in self.ifaces:
            if f.outs >= 2:
                opts.append((f.short, f"{f.name} out 1–2"))
        return opts

    def play_take(self, t, start=0.0):
        if self.playing_dir == tkey(t):
            self.player.stop()
            self.playing_dir = None
            return
        opts = self.out_options()
        if not opts:
            self.toast("No playback output available.")
            return
        sel = self.S["out"] if any(o[0] == self.S["out"] for o in opts) else opts[0][0]
        if sel == "hp":
            idx, ch = self.headphones, 2
        else:
            f = next(f for f in self.ifaces if f.short == sel)
            idx, ch = f.out_index, f.outs
        err = self.player.play(t, idx, ch, start=start)
        if err:
            self.toast(err[:120], 6)
            self.playing_dir = None
        else:
            self.playing_dir = tkey(t)

    # ---------- takes: list, delete, trash
    def reload_takes(self):
        rd = self.rec_dir()
        self.takes = storage.list_takes(rd)
        self.trash_items = storage.list_trash(rd)
        root = self.usb_root
        if not root:
            self.other_items, self.other_scan = [], ""
            return
        self.other_scan = "Looking for other recordings on the USB drive…"

        def done(res):
            if root != self.usb_root:
                return
            self.other_items = [] if isinstance(res, Exception) else res
            self.other_scan = ""
        self.bg(lambda: storage.list_other_recordings(root), done)

    def ask(self, title, text, ok, fn):
        self.confirm = {"title": title, "text": text, "ok": ok, "fn": fn}

    def delete_take(self, t, then=None):
        def do():
            if self.playing_dir == tkey(t) or self.on_usb(self.playing_dir):
                self.player.stop()
                self.playing_dir = None
            name = t.get("name", "Take")

            def move():
                return storage.move_to_trash(os.path.dirname(t["dir"]), os.path.basename(t["dir"]))

            def after(ok):
                if ok is True:
                    self.toast(f"{name} moved to the Trash. It's cleared automatically when space is needed.", 5)
                elif not isinstance(ok, Exception):
                    self.toast(f"Couldn't delete {name}.")
                self.reload_takes()
                self.refresh_disk()
                if then:
                    then()
            if self.on_usb(t["dir"]):
                self.usb_write(move, after)
            else:
                after(move())
        n = len(group_tracks(t.get("files", [])))
        self.ask(f"Delete {t.get('name', 'this take')}?",
                 f"Its {n} track{'s' if n != 1 else ''} will be moved to the Trash.", "Delete", do)

    def empty_trash(self):
        def do():
            rd = self.rec_dir()

            def after(res=None):
                self.reload_takes()
                self.refresh_disk()
                if not isinstance(res, Exception):
                    self.toast("Trash emptied.")
            if self.on_usb(rd):
                self.usb_write(lambda: storage.empty_trash(rd), after)
            else:
                storage.empty_trash(rd)
                after()
        gb = sum(s for _, _, s in self.trash_items) / 1e9
        self.ask("Empty the Trash?",
                 f"{len(self.trash_items)} deleted take{'s' if len(self.trash_items) != 1 else ''} ({gb:.1f} GB) "
                 "will be deleted for good. This can't be undone.", "Empty Trash", do)

    def draw_confirm(self):
        self.hits = []                       # only the box's buttons respond
        shade = pygame.Surface((W, H), pygame.SRCALPHA)
        shade.fill((5, 6, 8, 190))
        self.surf.blit(shade, (0, 0))
        c = self.confirm
        lines = self.wrap(c["text"], 14, 420)
        box = pygame.Rect(0, 0, 480, 132 + 20 * len(lines))
        box.center = (W // 2, H // 2)
        self.rrect(box, C["sheet"], 14, C["btnb"])
        self.text(c["title"], (box.x + 24, box.y + 22), 18, bold=True, maxw=box.w - 48)
        for i, ln in enumerate(lines):
            self.text(ln, (box.x + 24, box.y + 56 + i * 20), 14, C["soft"])
        bw = 150
        def ok():
            fn = c["fn"]
            self.confirm = None
            fn()
        self.button((box.right - 24 - bw, box.bottom - 68, bw, 48), c["ok"], ok,
                    fill=C["recsolid"], border=C["recsolid"], color=(255, 255, 255), size=15)
        self.button((box.right - 24 - bw * 2 - 12, box.bottom - 68, bw, 48), "Cancel",
                    lambda: setattr(self, "confirm", None), size=15)

    def icon_trash(self, cx, cy, color):
        pygame.draw.line(self.surf, color, (cx - 8, cy - 6), (cx + 8, cy - 6), 2)
        pygame.draw.line(self.surf, color, (cx - 3, cy - 9), (cx + 3, cy - 9), 2)
        pygame.draw.lines(self.surf, color, False, [(cx - 6, cy - 5), (cx - 5, cy + 8), (cx + 5, cy + 8), (cx + 6, cy - 5)], 2)

    def close_takes(self):
        self.player.stop()
        self.playing_dir = None
        self.go("main")

    def draw_takes(self, now):
        pygame.draw.rect(self.surf, C["sheet"], (0, 0, W, H))
        self.header("Takes", close=self.close_takes)
        sw = 28 + 20 + 8 + self.tw("Send to computer", 14, True)
        sr = pygame.Rect(W - 56 - 8 - sw, 6, sw, 44)
        self.rrect(sr, C["btn"], 10, C["btnb"])
        self.icon_wifi(sr.x + 22, sr.centery - 2, C["text"], scale=0.8)
        self.text("Send to computer", (sr.x + 40, sr.centery), 14, bold=True, anchor="midleft")
        self.hit(sr, lambda: self.go("share"))
        self.label("Play through", (12, 60))
        opts = self.out_options()
        sel = self.S["out"] if any(o[0] == self.S["out"] for o in opts) else (opts[0][0] if opts else None)
        x = 12
        for key, lab in opts:
            w = self.tw(lab, 14, True) + 32
            self.opt_button((x, 78, w, 44), lab, key == sel, lambda k=key: self.S.__setitem__("out", k))
            x += w + 8
        self.label(f"Recordings on {self.dest_name()} · tap a take to see and scrub it", (12, 134))
        if self.trash_items:
            gb = sum(s for _, _, s in self.trash_items) / 1e9
            eb = self.button((W - 12 - 120, 126, 120, 30), "Empty Trash", self.empty_trash, size=12, radius=8)
            self.text(f"Trash: {len(self.trash_items)} · {gb:.1f} GB", (eb.x - 10, eb.centery), 12, C["muted"], anchor="midright")
        area = pygame.Rect(12, 162, W - 24, H - 174)
        rows = [("take", t) for t in self.takes]
        if self.other_items or self.other_scan:
            rows.append(("head", self.other_scan or "Recorded by other devices on the USB drive"))
            rows += [("ext", t) for t in self.other_items]
        if not rows:
            self.text("No takes yet. Press REC to make one.", (W // 2, 220), 14, C["muted"], anchor="center")
            return
        rowh, headh = 72, 30
        total = sum((headh if k == "head" else rowh + 8) for k, _ in rows)
        maxs = max(0, total - area.h)
        self.scroll["takes"] = clamp(self.scroll["takes"], 0, maxs)
        self.scroll_regions.append(("takes", area, "y", maxs))
        self.surf.set_clip(area)
        y = area.y - self.scroll["takes"]
        for kind, t in rows:
            if kind == "head":
                if y + headh >= area.y and y <= area.bottom:
                    self.label(t, (area.x, y + 10))
                y += headh
                continue
            if y + rowh >= area.y and y <= area.bottom:
                ext = kind == "ext"
                r = pygame.Rect(area.x, y, area.w, rowh)
                self.rrect(r, C["card"], 12)
                self.hit(r.clip(area), lambda tt=t: self.open_take(tt))
                playing = self.playing_dir == tkey(t)
                dur = float(t.get("duration", 0))
                name = t.get("name", "Take")
                self.text(name, (r.x + 14, r.y + 10), 15, bold=True, maxw=r.w - 300)
                pos = f"{hms(self.player.position())} / {hms(dur)}" if playing else hms(dur)
                self.text(pos, (r.x + 24 + min(self.tw(name, 15, True), r.w - 300), r.y + 12), 13, C["soft"], mono=True)
                ntr = len(group_tracks(t.get("files", [])))
                if ext:
                    meta = (f"{ntr} file{'s' if ntr != 1 else ''} · {t.get('channels', '?')} ch · "
                            f"{rate_label(int(t.get('rate', 48000)))} · {str(t.get('created', ''))[:16]}")
                else:
                    meta = (f"{t.get('channels', '?')} ch · {rate_label(int(t.get('rate', 48000)))} / {bit_label(int(t.get('bits', 24)))}"
                            f" · {ntr} tracks · {str(t.get('created', ''))[:16]}")
                self.text(meta, (r.x + 14, r.y + 34), 12, C["muted"], maxw=r.w - 170)
                bar = pygame.Rect(r.x + 14, r.y + 56, r.w - 170, 4)
                self.rrect(bar, C["btnb"], 2)
                if playing and dur > 0:
                    self.rrect((bar.x, bar.y, int(bar.w * min(1, self.player.position() / dur)), 4), C["blue"], 2)
                if not ext:
                    db = pygame.Rect(r.right - 120, r.centery - 24, 48, 48)
                    self.rrect(db, C["btn"], 24, C["btnb"])
                    self.icon_trash(db.centerx, db.centery, C["rectext"])
                    self.hit(db.clip(area), lambda tt=t: self.delete_take(tt))
                c = (r.right - 38, r.centery)
                pygame.draw.circle(self.surf, C["blue"], c, 24)
                if playing:
                    self.icon_stop(c[0], c[1], 14, C["bg"])
                else:
                    self.icon_play(c[0] + 2, c[1], 18, C["bg"])
                self.hit(pygame.Rect(c[0] - 26, c[1] - 26, 52, 52).clip(area), lambda tt=t: self.play_take(tt))
            y += rowh + 8
        self.surf.set_clip(None)

    # ---------- take screen: overview of every track, scrubbing, full-length check
    def open_take(self, t):
        if self.playing_dir and self.playing_dir != tkey(t):
            self.player.stop()
            self.playing_dir = None
        self.cur_take = t
        self.take_pos = self.player.position() if self.playing_dir == tkey(t) else 0.0
        groups = group_tracks(t.get("files", []))
        ov = {"dir": t["dir"], "groups": groups, "state": "Loading…", "lanes": None, "surface": None,
              "durations": None, "check": "", "check_ok": True, "progress": 0.0}
        self.ov = ov
        self.screen = "take"

        cache = overview_cache(t) if (t.get("external") or self.on_usb(t["dir"])) else None

        def work():
            durs = track_durations(t["dir"], groups)
            have = load_overview(t["dir"], [b for b, _ in groups], cache=cache)
            missing = [g for g in groups if g[0] not in have]
            if missing:
                ov["state"] = "Building overview…"
                build_overview(t["dir"], missing, progress=lambda f: ov.__setitem__("progress", f), cache=cache)
                have = load_overview(t["dir"], [b for b, _ in groups], cache=cache)
            return durs, have

        def done(res):
            if isinstance(res, Exception):
                ov["state"] = "Couldn't read this take."
                return
            durs, have = res
            ov["durations"] = durs
            ov["lanes"] = [(b, have.get(b)) for b, _ in groups]
            longest = max(durs.values()) if durs else 0.0
            short = [(b, longest - d) for b, d in durs.items() if longest - d > 1.0]
            if not durs:
                ov["check"], ov["check_ok"] = "No audio files found.", False
            elif short:
                b, gap = max(short, key=lambda x: x[1])
                more = f" (and {len(short) - 1} more)" if len(short) > 1 else ""
                ov["check"] = f"{self.lane_name(b)} is {hms(gap)} shorter than the longest track{more}."
                ov["check_ok"] = False
            else:
                ov["check"] = f"All {len(durs)} tracks recorded the full {hms(longest)}."
            if t.get("status") == "recovered":
                ov["check"] = "Recovered after a power cut. " + ov["check"]
            if t.get("external"):
                ov["check"] = f"Recorded by another device · {len(durs)} file{'s' if len(durs) != 1 else ''}, {hms(longest)}."
                ov["check_ok"] = True
            ov["state"] = ""
        self.bg(work, done)

    @staticmethod
    def lane_name(base):
        m = re.match(r"(.+?)_(\d+)(?:-(\d+))?$", base)
        if not m:
            return base
        return f"{m.group(1)} {int(m.group(2))}" + (f"–{int(m.group(3))}" if m.group(3) else "")

    def take_duration(self):
        ov = self.ov
        if ov and ov["durations"]:
            return max(ov["durations"].values())
        return float(self.cur_take.get("duration", 0)) if self.cur_take else 0.0

    def take_now(self):
        if self.cur_take and self.playing_dir == tkey(self.cur_take):
            return self.player.position()
        return self.take_pos

    def take_seek(self, secs):
        secs = clamp(secs, 0.0, self.take_duration())
        self.take_pos = secs
        if self.cur_take and self.playing_dir == tkey(self.cur_take):
            self.player.seek(secs)

    def take_toggle(self):
        t = self.cur_take
        if self.playing_dir == tkey(t):
            self.take_pos = self.player.position()
            self.player.stop()
            self.playing_dir = None
            return
        start = self.take_pos if self.take_pos < self.take_duration() - 0.5 else 0.0
        self.play_take(t, start=start)

    def render_overview(self, rect):
        """Draw every lane into a cached picture (redrawn only if the size changes)."""
        ov = self.ov
        n = len(ov["lanes"])
        lane_h = max(3, min(28, (rect.h - 2 * (n - 1)) // max(1, n)))
        gap = 2 if lane_h >= 6 else 1
        surf = pygame.Surface(rect.size)
        surf.fill(C["well"])
        dur = max(1.0, self.take_duration())
        cols = rect.w
        for i, (base, arr) in enumerate(ov["lanes"]):
            y0 = i * (lane_h + gap)
            if y0 + lane_h > rect.h:
                break
            pygame.draw.rect(surf, (20, 23, 28), (0, y0, cols, lane_h))
            if arr is None or not len(arr):
                continue
            secs = len(arr)
            mid = y0 + lane_h / 2
            for x in range(cols):
                a = int(x * dur / cols)
                b = max(a + 1, int((x + 1) * dur / cols))
                if a >= secs:
                    break
                v = int(arr[a:min(b, secs)].max()) / 255.0
                if v <= 0.02:
                    continue
                col = C["green"] if v < GREEN_TOP else (C["yellow"] if v < YELLOW_TOP else C["red"])
                h = max(1, v * (lane_h - 2) / 2)
                pygame.draw.line(surf, col, (x, mid - h), (x, mid + h))
        ov["surface"] = (rect.size, surf, lane_h, gap)

    def draw_take(self, now):
        t, ov = self.cur_take, self.ov
        pygame.draw.rect(self.surf, C["sheet"], (0, 0, W, H))
        self.header(t.get("name", "Take"), back=lambda: self.go("takes"))
        if not t.get("external"):         # other devices' recordings are left alone
            dw = 24 + 20 + 8 + self.tw("Delete", 14, True)
            dr = pygame.Rect(W - 12 - dw, 6, dw, 44)
            self.rrect(dr, C["recbg"], 10, C["recb"])
            self.icon_trash(dr.x + 22, dr.centery, C["rectext"])
            self.text("Delete", (dr.x + 38, dr.centery), 14, C["rectext"], True, anchor="midleft")
            self.hit(dr, lambda: self.delete_take(t, then=lambda: self.go("takes")))
        dur = self.take_duration()
        info = (f"{str(t.get('created', ''))[:16]} · {rate_label(int(t.get('rate', 48000)))} / "
                f"{bit_label(int(t.get('bits', 24)))} · {len(ov['groups'])} tracks · {hms(dur)}")
        self.text(info, (12, 58), 13, C["soft"], maxw=W - 24)
        if ov["check"]:
            col = C["green"] if ov["check_ok"] else C["yellow"]
            pygame.draw.circle(self.surf, col, (19, 87), 5)
            self.text(ov["check"], (30, 87), 13, col, True, anchor="midleft", maxw=W - 44)

        lanes_rect = pygame.Rect(88, 102, W - 100, 268)
        axis_y = lanes_rect.bottom + 6
        if ov["state"] or ov["lanes"] is None:
            self.rrect(lanes_rect, C["well"], 6)
            msg = ov["state"] or "Loading…"
            if ov["state"].startswith("Building"):
                msg += f" {int(ov['progress'] * 100)}%"
            self.text(msg, lanes_rect.center, 14, C["muted"], anchor="center")
        else:
            if not ov["surface"] or ov["surface"][0] != lanes_rect.size:
                self.render_overview(lanes_rect)
            _, surf, lane_h, gap = ov["surface"]
            self.surf.blit(surf, lanes_rect.topleft)
            if lane_h >= 9:
                for i, (base, _) in enumerate(ov["lanes"]):
                    cy = lanes_rect.y + i * (lane_h + gap) + lane_h // 2
                    if cy > lanes_rect.bottom:
                        break
                    self.text(self.lane_name(base), (lanes_rect.x - 8, cy), 10 if lane_h < 12 else (11 if lane_h < 16 else 12), C["soft"],
                              anchor="midright", maxw=74)
            else:
                self.text(f"{len(ov['lanes'])} tracks", (lanes_rect.x - 8, lanes_rect.y + 8), 11, C["muted"], anchor="midright")
            # time axis
            for k in range(5):
                x = lanes_rect.x + int(lanes_rect.w * k / 4)
                pygame.draw.line(self.surf, C["btnb"], (x, axis_y - 3), (x, axis_y + 2))
                anchor = "midtop" if 0 < k < 4 else ("topleft" if k == 0 else "topright")
                self.text(hms(dur * k / 4), (x, axis_y + 4), 11, C["muted"], mono=True, anchor=anchor)
            # playhead
            pos = self.take_now() if self.scrub_x is None else (self.scrub_x - lanes_rect.x) / lanes_rect.w * dur
            px = lanes_rect.x + int(clamp(pos / max(dur, 1e-6), 0, 1) * lanes_rect.w)
            pygame.draw.line(self.surf, C["blue"], (px, lanes_rect.y - 4), (px, lanes_rect.bottom + 2), 2)
            pygame.draw.polygon(self.surf, C["blue"], [(px - 6, lanes_rect.y - 8), (px + 6, lanes_rect.y - 8), (px, lanes_rect.y - 1)])
            # scrubbing: drag anywhere over the lanes or the time axis
            scrub = lanes_rect.inflate(0, 30).move(0, 8)

            def move(p, r=lanes_rect):
                self.scrub_x = clamp(p[0], r.x, r.right)

            def end(p, r=lanes_rect, d=dur):
                x = clamp(p[0], r.x, r.right)
                self.scrub_x = None
                self.take_seek((x - r.x) / r.w * d)
            self.drag_regions.append((scrub, move, end))

        # transport
        pygame.draw.rect(self.surf, C["dark"], (0, 404, W, 76))
        pygame.draw.line(self.surf, C["line"], (0, 404), (W, 404))
        playing = self.playing_dir == tkey(t)
        ready = not ov["state"]
        x = 12
        mn = "1m" if BOOST > 1 else "1 min"       # short form fits the small screen
        for lab, delta in ((f"−{mn}", -60), ("−10 s", -10)):
            self.button((x, 414, 76, 56), lab, lambda d=delta: self.take_seek(self.take_now() + d), enabled=ready, size=14)
            x += 84
        pr = pygame.Rect(x, 414, 72, 56)
        self.rrect(pr, C["blue"], 12)
        if playing:
            self.icon_stop(pr.centerx, pr.centery, 18, C["bg"])
        else:
            self.icon_play(pr.centerx + 2, pr.centery, 22, C["bg"])
        self.hit(pr, self.take_toggle, enabled=ready)
        x += 80
        for lab, delta in (("+10 s", 10), (f"+{mn}", 60)):
            self.button((x, 414, 76, 56), lab, lambda d=delta: self.take_seek(self.take_now() + d), enabled=ready, size=14)
            x += 84
        shown = self.take_now() if self.scrub_x is None else (self.scrub_x - lanes_rect.x) / lanes_rect.w * dur
        self.text(f"{hms(shown)} / {hms(dur)}", (W - 12, 424), 20, C["text"], True, True, anchor="topright")
        opts = dict(self.out_options())
        out = opts.get(self.S["out"]) or (next(iter(opts.values())) if opts else "no output")
        self.text(f"Plays through: {out}", (W - 12, 454), 12, C["muted"], anchor="topright", maxw=300)

    # ---------- share
    def draw_share(self, now):
        pygame.draw.rect(self.surf, C["sheet"], (0, 0, W, H))
        self.header("Send to computer", back=lambda: self.go("takes"))
        if not self.wifi_ssid:
            self.text("Not connected to Wi-Fi", (W // 2, 190), 18, bold=True, anchor="center")
            self.text("Connect the recorder to the same Wi-Fi network as your computer to send files.",
                      (W // 2, 222), 14, C["soft"], anchor="center")
            self.button((W // 2 - 130, 256, 260, 48), "Choose a Wi-Fi network", lambda: self.go("wifi"),
                        fill=C["bluebg"], border=C["blue"])
            return
        if not self.share.running:
            ok, msg = self.share.start(self.rec_dir(), self.dest_name(),
                                       writable=self.drive.writable if self.dest() == "usb" and self.drive else None)
            if not ok:
                self.toast(msg, 6)
        on = int(now * 2) % 2 == 0
        pygame.draw.circle(self.surf, C["green"] if on else (40, 120, 80), (18, 68), 5)
        self.text(f"Sharing {self.dest_name()} recordings on {self.wifi_ssid}", (30, 68), 14, C["soft"], anchor="midleft", maxw=740)
        cw = (W - 24 - 12) // 2
        a = pygame.Rect(12, 86, cw, 330)
        b = pygame.Rect(12 + cw + 12, 86, cw, 330)
        for r in (a, b):
            self.rrect(r, C["card"], 12)
        url = f"http://{self.host}.local:{PORT}"
        ip_url = f"http://{self.wifi_ip}:{PORT}" if self.wifi_ip else ""
        x, y = a.x + 16, a.y + 14
        self.label("Easiest: web browser", (x, y))
        y += 26
        for ln in self.wrap(f"1. Connect your computer to {self.wifi_ssid}.", 14, cw - 32):
            self.text(ln, (x, y), 14, C["soft"]); y += 20
        y += 6
        self.text("2. Open a web browser and go to:", (x, y), 14, C["soft"]); y += 26
        us = self.fit_size(url, 18, cw - 32, True, True)
        self.text(url, (x, y), us, C["link"], True, True); y += int(30 * BOOST)
        if ip_url:
            self.text("If that page won't load, use:", (x, y), 12, C["muted"], maxw=cw - 32); y += int(16 * BOOST)
            self.text(ip_url, (x, y), self.fit_size(ip_url, 15, cw - 32, True, True), C["soft"], True, True)
            y += int(24 * BOOST)
        for ln in self.wrap("3. Click a take to download its WAV files (one per track).", 14, cw - 32):
            self.text(ln, (x, y), 14, C["soft"]); y += 20
        x, y = b.x + 16, b.y + 14
        self.label("Command line (Mac, Linux, Windows)", (x, y))
        y += 26
        for ln in self.wrap("Open Terminal (or PowerShell on Windows) and run this to copy every take into the current folder:", 14, cw - 32):
            self.text(ln, (x, y), 14, C["soft"]); y += 20
        y += 8
        path = "~/recordings" if self.dest() == "sd" else self.rec_dir()
        cmd = f"scp -r {self.user}@{self.host}.local:{path} ."
        lines, cur = [], ""
        for ch in cmd:
            if self.tw(cur + ch, 13, mono=True) > cw - 56:
                lines.append(cur)
                cur = ""
            cur += ch
        lines.append(cur)
        box = pygame.Rect(x, y, cw - 32, 20 + 18 * len(lines))
        self.rrect(box, C["well"], 8)
        for i, ln in enumerate(lines):
            self.text(ln, (box.x + 12, box.y + 10 + i * 18), 13, C["text"], mono=True)
        y = box.bottom + 12
        if self.user == "user":
            hint = "When asked for a password, type 1234 (unless it's been changed)."
        else:
            hint = "When asked, type the Pi's login password."
        for ln in self.wrap(hint, 12, cw - 32):
            self.text(ln, (x, y), 12, C["muted"])
            y += 16
        self.text("Sharing stops when you leave this screen.", (12, 446), 12, C["muted"], anchor="midleft")
        self.button((W - 12 - 150, 424, 150, 44), "Stop sharing", lambda: self.go("takes"),
                    fill=C["recbg"], border=C["recb"], color=C["rectext"])

    # ---------- wifi list
    def scan_wifi(self):
        if self.scanning:
            return
        self.scanning = True

        def done(res):
            self.scanning = False
            if not isinstance(res, Exception):
                self.nets = res
        self.bg(self.wifi.scan, done)

    def open_password(self, ssid, secure):
        self.pending, self.pending_secure = ssid, secure
        self.pwd, self.kb_shift, self.kb_sym, self.show_pwd, self.wifi_err = "", False, False, False, ""
        self.screen = "wifipass"

    def do_connect(self, ssid, pwd):
        if self.connecting:
            return
        if self.pending_secure and len(pwd) < 8:
            self.wifi_err = "Wi-Fi passwords are at least 8 characters."
            return
        self.connecting = True
        self.wifi_err = ""

        def done(res):
            self.connecting = False
            ok, msg = res if not isinstance(res, Exception) else (False, str(res))
            if ok:
                self.pwd = ""
                self.toast(msg)
                self.refresh_wifi()
                self.screen = "settings"
            else:
                self.wifi_err = msg
        self.bg(lambda: self.wifi.connect(ssid, pwd or None), done)

    def disconnect_wifi(self):
        def done(res):
            self.refresh_wifi()
            self.scan_wifi()
        self.bg(self.wifi.disconnect, done)
        self.wifi_ssid = None

    def draw_wifi(self, now):
        pygame.draw.rect(self.surf, C["sheet"], (0, 0, W, H))
        self.header("Wi-Fi networks", back=lambda: self.go("settings"))
        lab = "Scanning…" if self.scanning else "Scan again"
        bw = self.tw(lab, 14, True) + 28
        self.button((W - 12 - bw, 6, bw, 44), lab, self.scan_wifi)
        area = pygame.Rect(12, 60, W - 24, H - 72)
        if not self.nets:
            self.text("Looking for networks…" if self.scanning else "No networks found.", (W // 2, 200), 14, C["muted"], anchor="center")
            return
        total = len(self.nets) * 64
        maxs = max(0, total - area.h)
        self.scroll["nets"] = clamp(self.scroll["nets"], 0, maxs)
        self.scroll_regions.append(("nets", area, "y", maxs))
        self.surf.set_clip(area)
        y = area.y - self.scroll["nets"]
        for nw in self.nets:
            on = nw["ssid"] == self.wifi_ssid
            rw = area.w - (128 if on else 0)
            r = pygame.Rect(area.x, y, rw, 56)
            fill, border, col = self.opt_style(on)
            self.rrect(r, fill, 10, border)
            self.icon_wifi(r.x + 24, r.centery - 2, col)
            self.text(nw["ssid"], (r.x + 48, r.centery - 1), 15, col, True, anchor="bottomleft", maxw=rw - 100)
            word = self.wifi.signal_word(nw["signal"])
            sub = f"Connected · {word}" if on else (("Secured · " if nw["secure"] else "Open · ") + word)
            self.text(sub, (r.x + 48, r.centery + 2), 12, C["muted"] if not on else C["bluetext"])
            if nw["secure"]:
                self.icon_lock(r.right - 22, r.centery, C["muted"])
            if not on:
                self.hit(r, lambda n=nw: (self.open_password(n["ssid"], True) if n["secure"]
                                         else (setattr(self, "pending_secure", False), self.do_connect(n["ssid"], ""))))
            else:
                self.button((r.right + 8, y, 120, 56), "Disconnect", self.disconnect_wifi)
            y += 64
        self.surf.set_clip(None)

    # ---------- password + keyboard
    def kb_type(self, ch):
        self.pwd = (self.pwd + ch)[:63]
        self.kb_shift = False
        self.wifi_err = ""

    def draw_wifipass(self, now):
        pygame.draw.rect(self.surf, C["sheet"], (0, 0, W, H))
        self.header(f"Password for {self.pending}", back=lambda: self.go("wifi"))
        field = pygame.Rect(12, 58, W - 24 - 80, 48)
        self.rrect(field, C["well"], 10, C["dash"])
        shown = self.pwd if self.show_pwd else "•" * len(self.pwd)
        if not self.pwd:
            self.text("Type the network password", (field.x + 14, field.centery), 15, C["muted"], anchor="midleft")
            cx = field.x + 14
        else:
            t = self.text(shown[-40:], (field.x + 14, field.centery), 18, mono=True, anchor="midleft")
            cx = t.right + 2
        if int(now * 2) % 2 == 0:
            pygame.draw.rect(self.surf, C["blue"], (cx, field.centery - 11, 2, 22))
        self.button((field.right + 8, 58, 72, 48), "Hide" if self.show_pwd else "Show",
                    lambda: setattr(self, "show_pwd", not self.show_pwd))
        if self.wifi_err:
            self.text(self.wifi_err, (12, 112), 12, C["rectext"], maxw=W - 24)
        up = (lambda c: c.upper()) if self.kb_shift else (lambda c: c)
        rows = [[(c, 1, lambda ch=c: self.kb_type(ch)) for c in "1234567890"]]
        bs = ("⌫", 1.5, lambda: setattr(self, "pwd", self.pwd[:-1]))
        if not self.kb_sym:
            rows.append([(up(c), 1, lambda ch=c: self.kb_type(up(ch))) for c in "qwertyuiop"])
            rows.append([(up(c), 1, lambda ch=c: self.kb_type(up(ch))) for c in "asdfghjkl"])
            rows.append([("⇧", 1.5, lambda: setattr(self, "kb_shift", not self.kb_shift))] +
                        [(up(c), 1, lambda ch=c: self.kb_type(up(ch))) for c in "zxcvbnm"] + [bs])
        else:
            rows.append([(c, 1, lambda ch=c: self.kb_type(ch)) for c in "!@#$%^&*()"])
            rows.append([(c, 1, lambda ch=c: self.kb_type(ch)) for c in "-_=+[]{};:"])
            rows.append([(c, 1, lambda ch=c: self.kb_type(ch)) for c in "~`'\"<>\\|/"] + [bs])
        rows.append([
            ("ABC" if self.kb_sym else "#+=", 1.5, lambda: (setattr(self, "kb_sym", not self.kb_sym), setattr(self, "kb_shift", False))),
            (",", 1, lambda: self.kb_type(",")),
            ("space", 4, lambda: self.kb_type(" ")),
            (".", 1, lambda: self.kb_type(".")),
            ("Connecting…" if self.connecting else "Connect", 2.5, lambda: self.do_connect(self.pending, self.pwd)),
        ])
        top, bottom, gap = 132, H - 10, 6
        rh = (bottom - top - gap * (len(rows) - 1)) / len(rows)
        for ri, row in enumerate(rows):
            units = sum(u for _, u, _ in row)
            avail = W - 24 - gap * (len(row) - 1)
            x = 12
            y = top + ri * (rh + gap)
            for lab, u, fn in row:
                w = avail * u / units
                r = pygame.Rect(round(x), round(y), round(w), round(rh))
                special = lab in ("⇧", "⌫", "#+=", "ABC", "space")
                if lab in ("Connect", "Connecting…"):
                    self.rrect(r, C["blue"], 8)
                    self.text(lab, r.center, 15, C["bg"], True, anchor="center")
                else:
                    on = lab == "⇧" and self.kb_shift
                    fill = C["bluebg"] if on else (C["dark"] if special else C["key"])
                    self.rrect(r, fill, 8, C["blue"] if on else (C["btnb"] if special else C["keyb"]))
                    self.text(lab, r.center, 14 if special and len(lab) > 1 else 18, C["soft"] if special else C["text"],
                              bold=special, anchor="center")
                self.hit(r, fn)
                x += w + gap
