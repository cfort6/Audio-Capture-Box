# CLAUDE.md

Context for AI assistants (and people) working on this repo.

## What this is

Audio Capture Box: a Raspberry Pi that plugs into any USB class-compliant mixer or
audio interface and records every input to its own WAV file, with no laptop at the gig.
It has a touchscreen UI, records to the SD card or a USB drive, plays takes back,
joins Wi-Fi from the screen, and serves recordings to a computer over Wi-Fi.
Created by Chris Fortunato (Philadelphia), 2026. MIT licensed. Repo: github.com/cfort6/Audio-Capture-Box.

The goal is a small-batch product people can buy, so reliability (never lose a
recording) comes before features, and on-screen text should be plain English for
musicians, not engineers.

## Hardware (current dev setup)

- Raspberry Pi 4, Raspberry Pi OS Lite 64-bit (Debian 13 "Trixie").
- Waveshare 4.3" DSI capacitive touchscreen, 800×480, with case.
- Also: 3.5" 480×320 GPIO screen ("3.5inch RPi Display", Waveshare LCD (A) clone): ILI9486 +
  XPT2046 resistive touch, set up by install-lcd35.sh (DRM ili9486 driver via
  extras/lcd35/acb-lcd35.dts, GPL-2.0). fbdisplay.pick() chooses the screen that's attached
  (a DSI touch controller only appears when the 4.3" is really there). On the small screen the
  UI is laid out at 720×480 with text ×1.2 (ui.use_compact_layout) and shrunk ⅔; resistive
  touch is calibrated in-app (5 targets, ~/.config/audio-capture-box/touch.json).
- Possible cost-down boards: Pi Zero 2 W / CM0, Luckfox (RK3506).
- Test interfaces: Behringer UMC404HD (4 in), XR18 in simulation; Behringer X32 via X-USB is a target.
- The dev Pi's user is `chris`, hostname `recorder`. Units for other people use user `user`,
  password `1234`; clones get hostname `recorder-XXXX`.

## Layout

```
acb/__main__.py   entry: python3 -m acb [--simulate] [--windowed] [--screenshots DIR]
acb/ui.py         pygame UI, 800×480 (screens: main, settings, takes, take, share, wifi, wifipass)
acb/engine.py     audio in (one stream per interface), writer threads, playback, overviews
acb/recovery.py   repairs takes cut off by a power cut (runs at startup)
acb/daw.py        DAW session files written next to each take (Reaper .rpp)
acb/devices.py    finds ALSA interfaces, short names (abbrev), stereo hints
acb/storage.py    SD/USB drive paths, takes, trash, free space, other devices' recordings
acb/usbdrive.py   keeps the USB drive read-only except while writing (safe to unplug)
acb/share.py      download web page on port 8080 (+ zip, delete, trash)
acb/wifi.py       nmcli wrappers
acb/fbdisplay.py  picks the screen, draws to its framebuffer, reads touch (evdev) + calibration
acb/settings.py   JSON settings in ~/.config/audio-capture-box/
acb/simulate.py   fake interfaces/Wi-Fi so everything runs on any computer
install.sh        apt packages, polkit rules, systemd service `audio-capture-box`
install-splash.sh Plymouth boot splash (see warnings below)
install-lcd35.sh  turns the 3.5" GPIO screen on/off (config.txt between marker lines)
clone-to-card.sh  copies a working card to a new one for small batches
docs/SETUP.md     setup and cloning guide (docs/setup-guide.html is the same as a page)
```

## Running and testing

- Simulation (any computer): `python3 -m acb --simulate --windowed` (add `--compact` for the 3.5" layout)
- Screenshots of every screen: `SDL_VIDEODRIVER=dummy python3 -m acb --simulate --screenshots /tmp/shots`
- On the Pi: `sudo systemctl restart audio-capture-box`, logs with `journalctl -u audio-capture-box -f`.
- There's no test suite yet; changes have been checked with throwaway scripts against the
  simulator (recording, crash/kill -9 recovery, full drive, slow drive, FAT32 parts, downloads).
- **Code tested only in simulation is not done.** Say so clearly, and list what to check on
  real hardware.

## Design rules

- The audio callback never touches the disk: it queues only the ON channels; a writer
  thread per interface writes. A memory budget (25% of free RAM, 32–512 MB) limits the backlog.
- Never lose a take: catch write errors and stop cleanly; stop before the drive fills; update
  WAV headers and fsync every 2 s; take.json has `status` recording/complete/recovered.
- RF64 is used when a file could pass 4 GB; on FAT32 tracks split into `_partN.wav` files.
- Track files: `<IFACE>_<NN>.wav` (mono) or `<IFACE>_<NN>-<MM>.wav` (stereo pair).
- Writes that matter (take.json, settings) go to a temp file then `os.replace`.
- The USB drive is mounted read-only. Anything that writes to it (recording, trash, recovery,
  the web page's deletes) goes through `UsbDrive.writable()`; it goes back to read-only after.
  Never write to the drive otherwise (overview caches for USB takes go on the SD card).
  Test with `ACB_SIM_USB=/some/folder --simulate` as a non-root user: read-only removes write permission.
- The UI must never block: slow work goes through `App.bg()`, results return via `ui_q`.
- Keep CPU low on the Pi (no needless redraws or per-frame disk work).

## Hard-won lessons (don't repeat these)

- pygame `kmsdrm` fails on this setup ("EGL not initialized"): use the framebuffer + evdev path.
- Boot splash: a broken initramfs hangs the Pi at the splash with no SSH. `update-initramfs`
  with `MODULES=dep` fails here ("failed to determine device for /"); use `MODULES=list`, and
  never change boot settings unless the rebuild succeeded. Always back up `cmdline.txt` first.
  The official rpi-splash-screen-support and a custom framebuffer splash were both worse; Plymouth stays.
- rpi-clone produced cards missing `kernel8.img`/`config.txt` (the recorder's USB auto-mount
  interfered). clone-to-card.sh stops the recorder first and verifies the copy.
- After a re-flash, SSH warns "REMOTE HOST IDENTIFICATION HAS CHANGED": `ssh-keygen -R recorder.local`.
- If SSH to the Pi times out on the same Wi-Fi, toggling the Mac's Wi-Fi off/on fixed it.

## Working with Chris

- Freelance electronics designer; comfortable with hardware, less with Linux. Give exact
  commands to paste, one step at a time, and say what output to expect.
- Never ask for passwords or tokens in chat. GitHub credentials on the Pi live in
  `~/.git-credentials` (clone-to-card.sh strips them from copies).
- Commits: clear message saying what changed and why; push to `main`.

## Roadmap / ideas (not built yet)

- Clock sync / resampling across multiple interfaces (known limit today).
- More DAW formats: Ableton Live set (needs a template saved from Live), DAWproject
  (Bitwig, Studio One, Cubase).
- Phone/web remote control and metering (for both the screen and screen-less versions).
- Dropbox / Google Drive upload when on home Wi-Fi.
- Hardware power-loss warning (supercap or battery + power-good signal to a GPIO).
- Disk image builds (pi-gen) with one-tap updates instead of cloning cards.
- Running Claude Code on the Pi for hardware testing.
