"""Draw to the Linux framebuffer and read the touchscreen with evdev.

This avoids SDL's GPU-based display drivers, which need EGL/GBM libraries that
Raspberry Pi OS Lite may not have working. pygame draws into an off-screen surface
(SDL "dummy" driver) and each frame is copied into the framebuffer.

Two screens are supported, and the same card works with either:
  - Waveshare 4.3" DSI (800x480, capacitive touch): the Pi's own framebuffer (vc4).
  - 3.5" SPI "RPi LCD (A)" type (480x320, ILI9486 + XPT2046/ADS7846 resistive touch):
    its own framebuffer from the ili9486 driver (see install-lcd35.sh).
pick() decides which one is attached: a DSI touch controller only shows up when the
DSI screen is really there, while the SPI screen's drivers load whether or not it is.
"""

import fcntl
import glob
import json
import mmap
import os
import struct
import threading
import time

import numpy as np
import pygame

FBIOGET_VSCREENINFO = 0x4600


RESISTIVE = ("ADS7846", "XPT2046")
CAL_PATH = os.path.expanduser("~/.config/audio-capture-box/touch.json")


def available(dev="/dev/fb0"):
    return os.path.exists(dev) and os.access(dev, os.R_OK | os.W_OK)


def _fb_name(dev):
    try:
        with open(f"/sys/class/graphics/{os.path.basename(dev)}/name") as f:
            return f.read().strip()
    except OSError:
        return ""


def touch_devices():
    """[(name, path)] of input devices that look like touchscreens."""
    try:
        import evdev
        from evdev import ecodes as e
    except ImportError:
        return []
    out = []
    for path in evdev.list_devices():
        try:
            d = evdev.InputDevice(path)
            caps = d.capabilities()
        except OSError:
            continue
        absd = dict(caps.get(e.EV_ABS, []))
        if (e.ABS_MT_POSITION_X in absd or e.ABS_X in absd) and e.BTN_TOUCH in caps.get(e.EV_KEY, []):
            out.append((d.name, path))
    return out


def is_resistive(name):
    return any(k in (name or "").upper() for k in RESISTIVE)


def pick():
    """(framebuffer device, which touch to use: "resistive" | "capacitive" | None).

    ACB_FB=/dev/fbN overrides the framebuffer."""
    fbs = sorted(f for f in glob.glob("/dev/fb[0-9]*") if available(f))
    want = os.environ.get("ACB_FB")
    touches = touch_devices()
    capacitive = any(not is_resistive(n) for n, _ in touches)
    spi = [f for f in fbs if not _fb_name(f).lower().startswith("vc4")]
    main = [f for f in fbs if _fb_name(f).lower().startswith("vc4")]
    if want:
        dev = want
    elif capacitive and main:
        dev = main[0]                       # the DSI screen is attached
    elif spi:
        dev = spi[0]                        # the 3.5" SPI screen
    else:
        dev = fbs[0] if fbs else "/dev/fb0"
    kind = None
    if touches:
        if dev in main and capacitive:
            kind = "capacitive"
        else:
            kind = "resistive" if any(is_resistive(n) for n, _ in touches) else "capacitive"
    return dev, kind


def load_calibration(name):
    try:
        with open(CAL_PATH) as f:
            c = json.load(f)
        if c.get("device") == name and len(c.get("matrix", [])) == 6:
            return c["matrix"]
    except (OSError, ValueError):
        pass
    return None


def save_calibration(name, matrix):
    os.makedirs(os.path.dirname(CAL_PATH), exist_ok=True)
    with open(CAL_PATH + ".tmp", "w") as f:
        json.dump({"device": name, "matrix": [float(v) for v in matrix]}, f)
    os.replace(CAL_PATH + ".tmp", CAL_PATH)


def fit_calibration(raw, target):
    """Least-squares affine map from raw touch readings to screen positions (0..1).
    raw, target: lists of (x, y). Returns [a, b, c, d, e, f]: x = a*rx + b*ry + c, y = d*rx + e*ry + f."""
    A = np.array([[rx, ry, 1.0] for rx, ry in raw])
    tx = np.array([t[0] for t in target])
    ty = np.array([t[1] for t in target])
    cx = np.linalg.lstsq(A, tx, rcond=None)[0]
    cy = np.linalg.lstsq(A, ty, rcond=None)[0]
    return list(cx) + list(cy)


class FrameBuffer:
    def __init__(self, dev="/dev/fb0", size=None, bpp=None, stride=None):
        self.dev = dev
        self.f = open(dev, "r+b", buffering=0)
        if size is None or bpp is None:
            info = fcntl.ioctl(self.f.fileno(), FBIOGET_VSCREENINFO, bytes(160))
            xres, yres, _xv, _yv, _xo, _yo, bits = struct.unpack_from("7I", info)
            size, bpp = (xres, yres), bits
        self.w, self.h = size
        self.bpp = bpp
        if stride is None:
            name = os.path.basename(dev)
            try:
                with open(f"/sys/class/graphics/{name}/stride") as s:
                    stride = int(s.read().strip())
            except (OSError, ValueError):
                stride = self.w * bpp // 8
        self.stride = stride
        self.mm = mmap.mmap(self.f.fileno(), self.stride * self.h)
        self.dst = np.ndarray((self.h, self.stride), dtype=np.uint8, buffer=self.mm)
        self.last = None

    def show(self, surf):
        sw, sh = surf.get_size()
        w, h = min(self.w, sw), min(self.h, sh)
        if self.bpp == 32:
            px = np.frombuffer(pygame.image.tobytes(surf, "BGRA"), np.uint8).reshape(sh, sw, 4)[:h, :w].reshape(h, w * 4)
        elif self.bpp == 16:
            rgb = np.frombuffer(pygame.image.tobytes(surf, "RGB"), np.uint8).reshape(sh, sw, 3)[:h, :w]
            r = rgb[..., 0].astype(np.uint16)
            g = rgb[..., 1].astype(np.uint16)
            b = rgb[..., 2].astype(np.uint16)
            px = (((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)).view(np.uint8).reshape(h, w * 2)
        elif self.bpp == 24:
            px = np.ascontiguousarray(np.frombuffer(pygame.image.tobytes(surf, "RGB"), np.uint8)
                                      .reshape(sh, sw, 3)[:h, :w, ::-1]).reshape(h, w * 3)
        else:
            return
        # Write only the rows that changed: an SPI screen re-sends whatever is written,
        # so unchanged parts of the picture cost nothing.
        last = self.last
        if last is None or last.shape != px.shape:
            self.dst[:h, :px.shape[1]] = px
        else:
            rows = np.flatnonzero(np.any(px != last, axis=1))
            if len(rows):
                self.dst[rows, :px.shape[1]] = px[rows]
        self.last = px.copy()

    def clear(self):
        self.dst[:] = 0
        self.last = None

    def close(self):
        try:
            self.mm.close()
            self.f.close()
        except Exception:
            pass


class TouchReader:
    """Turns touchscreen events into pygame mouse events (down / motion / up)."""

    def __init__(self, width, height, kind=None):
        self.w, self.h = width, height
        self.kind = kind                 # "resistive" / "capacitive": which device to prefer
        self.name = None
        self.matrix = None               # calibration (raw -> 0..1), resistive screens
        self.raw_listener = None         # while calibrating: called with the averaged raw (x, y) of each tap
        self.invert_x = os.environ.get("ACB_TOUCH_INVERT_X") == "1"
        self.invert_y = os.environ.get("ACB_TOUCH_INVERT_Y") == "1"
        self.swap_xy = os.environ.get("ACB_TOUCH_SWAP_XY") == "1"
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self.thread.start()

    def _find(self):
        import evdev
        from evdev import ecodes as e
        devs = touch_devices()
        if self.kind == "resistive":
            devs.sort(key=lambda d: not is_resistive(d[0]))
        elif self.kind == "capacitive":
            devs.sort(key=lambda d: is_resistive(d[0]))
        for name, path in devs:
            try:
                d = evdev.InputDevice(path)
                return d, dict(d.capabilities().get(e.EV_ABS, []))
            except OSError:
                continue
        return None, None

    def reload_calibration(self):
        self.matrix = load_calibration(self.name) if self.name else None

    @property
    def needs_calibration(self):
        return bool(self.name) and is_resistive(self.name) and self.matrix is None

    def _loop(self):
        try:
            import evdev  # noqa: F401
            from evdev import ecodes as e
        except ImportError:
            print("python3-evdev is not installed; touch input disabled")
            return
        while self.running:
            dev, absd = self._find()
            if dev is None:
                time.sleep(3)
                continue
            print(f"Touchscreen: {dev.name} ({dev.path})")
            self.name = dev.name
            self.reload_calibration()
            samples = []
            xi = absd.get(e.ABS_MT_POSITION_X) or absd.get(e.ABS_X)
            yi = absd.get(e.ABS_MT_POSITION_Y) or absd.get(e.ABS_Y)
            rx, ry = 0, 0
            touching, pending_down, pending_up, moved = False, False, False, False
            try:
                for ev in dev.read_loop():
                    if ev.type == e.EV_ABS:
                        if ev.code in (e.ABS_MT_POSITION_X, e.ABS_X):
                            rx, moved = ev.value, True
                        elif ev.code in (e.ABS_MT_POSITION_Y, e.ABS_Y):
                            ry, moved = ev.value, True
                    elif ev.type == e.EV_KEY and ev.code == e.BTN_TOUCH:
                        if ev.value:
                            pending_down = True
                        else:
                            pending_up = True
                    elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT:
                        if self.raw_listener:          # calibrating: average the raw readings of each tap
                            if pending_down or touching:
                                touching = True
                                samples.append((rx, ry))
                            if pending_up and touching:
                                touching = False
                                use = samples[2:-2] or samples      # skip the edges of the press
                                if use:
                                    self.raw_listener((sum(p[0] for p in use) / len(use),
                                                       sum(p[1] for p in use) / len(use)))
                                samples = []
                            pending_down = pending_up = moved = False
                            continue
                        pos = self._scale(rx, ry, xi, yi)
                        if pending_down and not touching:
                            touching = True
                            self._post(pygame.MOUSEMOTION, pos)
                            self._post(pygame.MOUSEBUTTONDOWN, pos)
                        elif touching and moved:
                            self._post(pygame.MOUSEMOTION, pos)
                        if pending_up and touching:
                            touching = False
                            self._post(pygame.MOUSEBUTTONUP, pos)
                        pending_down = pending_up = moved = False
            except OSError:
                time.sleep(1)       # device unplugged; look again

    def _scale(self, rx, ry, xi, yi):
        if self.matrix:
            a, b, c, d, e_, f = self.matrix
            nx, ny = a * rx + b * ry + c, d * rx + e_ * ry + f
            return (int(max(0, min(self.w - 1, nx * self.w))), int(max(0, min(self.h - 1, ny * self.h))))

        def norm(v, info):
            lo, hi = (info.min, info.max) if info else (0, 1)
            return (v - lo) / float(max(1, hi - lo))
        nx, ny = norm(rx, xi), norm(ry, yi)
        if self.swap_xy:
            nx, ny = ny, nx
        if self.invert_x:
            nx = 1 - nx
        if self.invert_y:
            ny = 1 - ny
        return (int(max(0, min(self.w - 1, nx * self.w))), int(max(0, min(self.h - 1, ny * self.h))))

    def _post(self, etype, pos):
        try:
            if etype == pygame.MOUSEMOTION:
                pygame.event.post(pygame.event.Event(etype, pos=pos, rel=(0, 0), buttons=(1, 0, 0)))
            else:
                pygame.event.post(pygame.event.Event(etype, pos=pos, button=1))
        except pygame.error:
            pass
