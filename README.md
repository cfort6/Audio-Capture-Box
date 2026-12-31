# Audio Capture Box

A touchscreen multitrack recorder for Raspberry Pi 4. Plug in a USB mixer or audio
interface and record every input to its own WAV file, with no laptop at the gig.

Built for a Pi 4 with the Waveshare 4.3" DSI touchscreen (800×480), but any
800×480 display works.

## Features

- Finds class-compliant USB interfaces automatically, including several at once
- Level meter, clip indicator (holds for 10 s, tap to clear) and scrolling waveform per channel
- Arm or disarm each channel; tap the box above a pair to join it as one stereo track
- 44.1 / 48 / 96 kHz, 16 / 24-bit or 32-bit float
- Records to the SD card or a USB thumb drive, with time remaining calculated from free space
- **Thumb drives are always safe to unplug** (except while recording to one): the drive is
  kept read-only and only made writable while the recorder writes to it, so you can pull it
  out, record on a mixer, and plug it back in without anything getting corrupted
- Plays what other devices recorded on the thumb drive too (a mixer's multitrack folder of
  WAVs, or stereo WAV/MP3/FLAC files), listed under the takes
- Plays back takes through the headphone jack or an interface's outputs
- Tap a take to see an overview of every track across the whole recording, check that every
  track recorded the full length, and scrub anywhere (drag, or ±10 s / ±1 min)
- Delete takes on the device itself (they go to a Trash that's cleared automatically when
  space is needed), with no Wi-Fi needed
- Stops safely before the drive fills up, and keeps everything recorded so far if the drive
  fills, is unplugged or can't keep up. On FAT32 drives, long tracks continue in
  `_part2.wav`, `_part3.wav`… files before the 4 GB limit (exFAT avoids this)
- **Survives power cuts:** file headers are updated and synced to the drive every 2 seconds.
  If power is cut, the take is repaired automatically on the next start, losing at most
  the last couple of seconds
- **Opens in your DAW:** each take includes a Reaper project (`Take-3.rpp`) with every track
  named and lined up. In other DAWs, drag all the WAVs in at the start; every file
  starts at the same moment
- Joins Wi-Fi from the screen (on-screen keyboard)
- **Send to computer:** download recordings in a web browser, or copy them with `scp`

## Install on the Pi

Full step-by-step instructions, including cloning cards for more units and
troubleshooting: **[docs/SETUP.md](docs/SETUP.md)**.

On the Pi (over SSH):

```bash
sudo apt install -y git
git clone https://github.com/cfort6/Audio-Capture-Box.git
cd Audio-Capture-Box
./install.sh
```

The installer adds the needed packages, gives the recorder permission to mount USB
drives and change Wi-Fi, and sets it to start full-screen every time the Pi boots.
Reboot once afterwards so the group changes take effect: `sudo reboot`.

## Update

```bash
cd ~/Audio-Capture-Box
git pull
sudo systemctl restart audio-capture-box
```

## Where recordings go

Each take is a folder with one WAV per track plus a `take.json` with its settings:

```
~/recordings/2026-11-21_201530_Take-3/
    UMC_01.wav  UMC_02.wav  UMC_03-04.wav  Take-3.rpp  take.json
```

`take.json` says `"status": "complete"` after a normal stop, or `"recovered"` if the
take was cut off by a power cut and repaired on the next start.

On a USB drive the same folders go in `recordings/` at the top of the drive.

### Unplugging a USB drive

The recorder keeps a USB drive read-only, so it can be unplugged at any time, except
while a recording is going to it. When you stop a recording on the USB drive, the screen
says "Finishing up on the USB drive, don't unplug it yet…" for a second or two, then "You
can unplug the USB drive now." Deleting a take on the drive does the same, briefly.

So one thumb drive can go back and forth: record on the box, pull it out, record on a
mixer that records to USB, plug it back in. The box lists what the mixer recorded under
**Takes → Recorded by other devices on the USB drive** and plays it (a folder of WAVs
whose files all run the same length counts as one multitrack recording). It never
changes or deletes those files. FAT32 and exFAT drives work, which is what mixers use.
Files that could pass 4 GB (very long, high-resolution sets) are written as RF64,
which most DAWs open like normal WAVs.

## Getting files onto a computer

On the recorder, tap **Takes → Send to computer**, then either:

- open `http://recorder.local:8080` in a web browser on the same Wi-Fi network, or
- run `scp -r yourname@recorder.local:~/recordings .` in a terminal.

(Use your Pi's hostname and username. The screen shows the exact address and command.)

## Using the 3.5" screen (480×320)

The cheaper 3.5" GPIO screens ("3.5inch RPi Display" / Waveshare "3.5inch RPi LCD (A)" type,
ILI9486 + XPT2046 resistive touch) work too. They plug onto the first 26 GPIO pins.

```bash
cd ~/Audio-Capture-Box
git pull
./install-lcd35.sh
sudo reboot
```

On the first start the recorder asks you to touch 5 targets to line up the touchscreen
(redo it any time: Settings → Calibrate touch). If the picture is upside down, run
`./install-lcd35.sh --flip` and reboot. `./install-lcd35.sh --remove` undoes it.

The same card works with both screens: the recorder uses whichever one is plugged in and
switches between the 800×480 layout and the 480×320 one (the same screens, shrunk, with
larger text). The 3.5" screen is slower (about 6–7 full-screen updates a second over SPI; only the parts that change are re-sent, so the meters move faster than that).
To try the small layout on a computer: `python3 -m acb --simulate --windowed --compact`.

## Boot image instead of scrolling text

```bash
cd ~/Audio-Capture-Box
./install-splash.sh
sudo reboot
```

The Pi then shows `extras/splash.png` while it starts. To use your own picture, replace
that file with an 800×480 PNG and run the script again.

## Making more units (cloning the SD card)

Set up one Pi completely (the "master"), then copy it onto blank SD cards with a USB
card reader plugged into the master:

```bash
cd ~/Audio-Capture-Box
./clone-to-card.sh
```

It asks which drive is the card reader, copies the whole system, then cleans up the
copy so it's a fresh unit: no recordings, settings, saved GitHub login or shell history,
and optionally no saved Wi-Fi. On its first boot each copy gives itself its own name
(`recorder-XXXX`, from the Pi's serial number), SSH keys and network ID, so several
units can share a network. The master isn't changed.

For units you hand to other people, make the master with the username `user` and
password `1234` in Raspberry Pi Imager; the Send to computer screen then shows that
password. Anyone on the same Wi-Fi who knows it can log in to the Pi, so tell people
to change it with `passwd` if they care.

## Useful commands

```bash
systemctl status audio-capture-box       # is it running?
journalctl -u audio-capture-box -e       # see errors
sudo systemctl stop audio-capture-box    # stop it (e.g. to use the console)
sudo systemctl start audio-capture-box
```

## Try it on a computer

You can run the interface on any computer with Python, pygame, numpy and soundfile,
using simulated interfaces and Wi-Fi:

```bash
python3 -m acb --simulate --windowed
python3 -m acb --simulate --windowed --compact     # the 3.5" screen's layout
```

## Known limits (version 0.1)

- **Multiple interfaces aren't clock-synced yet.** Each records on its own clock, so on
  long sets their tracks can drift slightly against each other. The Clock source setting
  is saved and written to each take, and syncing is planned for the next version.
  A single interface is unaffected.
- Playing a take through an interface needs the interface to support the take's sample rate.
- Other devices' recordings: a mixer that splits one long many-channel recording into
  several files (Behringer X-Live does this every few minutes) shows each file separately.

## License

MIT License. Copyright (c) 2026 Chris Fortunato. See [LICENSE](LICENSE).
