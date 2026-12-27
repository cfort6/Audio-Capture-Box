# Audio Capture Box: Setup and Cloning

How to set up an SD card from scratch, and how to clone a finished card for more units.
A printable/offline version with copy buttons is in [setup-guide.html](setup-guide.html)
(download it and open it in a browser).

- [A) Set up a card from scratch](#a-set-up-a-card-from-scratch)
- [Updating a unit later](#updating-a-unit-later)
- [B) Clone a card](#b-clone-a-card)
- [If something goes wrong](#if-something-goes-wrong)

## A) Set up a card from scratch

### 1. Flash the card with Raspberry Pi Imager

- **Device:** Raspberry Pi 4. **OS:** Raspberry Pi OS (other) → **Raspberry Pi OS Lite (64-bit)**.
- Choose **Edit Settings**:
  - **Hostname:** `recorder`
  - **Username and password:** your own, or `user` / `1234` for units you give away
    (the Send to computer screen then shows the 1234 hint).
  - **Wi-Fi:** your network name and password, and your Wi-Fi country.
  - **Services tab:** turn on SSH, with password authentication.
- Raspberry Pi Connect is optional.

### 2. First boot

Put the card in the Pi, connect the screen, and power on. Wait 2–3 minutes; it restarts
once on its own. Then, from your computer:

```bash
ssh yourname@recorder.local
```

> **Tip: if SSH times out,** turn your computer's Wi-Fi off and back on, then try again.
> Also, the "My IP address is 127.0.1.1" line on the Pi's screen is often printed before
> Wi-Fi finishes connecting; log in and run `hostname -I` to see the real address, and try
> `ssh user@` followed by that address.

### 3. Update the Pi

```bash
sudo apt update && sudo apt full-upgrade -y && sudo rpi-eeprom-update -a && sudo reboot
```

### 4. Get the code and install it

```bash
sudo apt install -y git
git clone https://github.com/cfort6/Audio-Capture-Box.git
cd Audio-Capture-Box
./install.sh
```

`install.sh` installs the packages and the startup service, lets the app mount USB drives
and change Wi-Fi, and turns off slow startup services.

> If you're cloning a **private** fork, git asks for a login. Run
> `git config --global credential.helper store` first so it remembers it, then use your
> GitHub username and a personal access token as the password.

### 5. Add the boot splash

```bash
./install-splash.sh
sudo reboot
```

Sets up the Plymouth boot image and loads the screen driver early. It stops before changing
boot settings if anything fails, so it can't leave the Pi stuck.

### 5b. Only if you use the 3.5" screen

Works any time, including on a unit set up earlier:

```bash
cd ~/Audio-Capture-Box
git pull
./install-lcd35.sh
sudo reboot
```

After the reboot, touch the 5 targets to line up the touchscreen (press firmly, a fingernail
works best). If the picture is upside down: `./install-lcd35.sh --flip` and reboot.
The card still works with the 4.3" screen too; the recorder uses whichever is plugged in.

### 6. Check it works

- The splash appears about 9 seconds after power-on, and the recorder about 13 seconds after.
- Plug in a USB interface; its channels appear within a couple of seconds.

## Updating a unit later

```bash
cd ~/Audio-Capture-Box && git pull && sudo systemctl restart audio-capture-box
```

If an update changes `install.sh` or `install-splash.sh`, re-run that script too.

## B) Clone a card

### 1. Finish one Pi completely (the "master")

Follow section A, then test that it records and that the splash works.

### 2. Plug a blank SD card into the master

Use a USB card reader. The new card can be **smaller** than the master's (for example, a
64 GB master onto a 32 GB card). The script copies files, not the whole card, so the new
card only needs room for the space actually in use. Check it on the master:

```bash
df -h /
```

The **Used** number has to fit on the new card. A fresh setup is typically 4–6 GB.
Recordings on the master count too, so move or delete them first if space is tight. If it
doesn't fit, the script stops with an error instead of making a broken card. Each clone
gets the full space of its own card for recording.

### 3. Run the clone script on the master

```bash
cd ~/Audio-Capture-Box
git pull
./clone-to-card.sh
```

It pauses the recorder during the copy, and checks the new card before saying it's done. It asks three things:

1. **Which drive is the card reader** (usually `sdb`; check the size matches the blank card).
2. **Confirm erasing it.**
3. **Whether to remove saved Wi-Fi.** Say **y** for units going to other people.

Each card takes a few minutes. The master isn't changed.

**What each copy gets:**

- **Everything set up:** recorder, splash, faster startup.
- **None of the master's personal data:** no recordings, Trash, settings, saved git login
  or command history.
- **Its own identity on first boot:** a name like `recorder-XXXX` (shown on its Send to
  computer screen), its own SSH keys and network ID, so several units can share a network.

### 4. Repeat with the next blank card

No need to run `git pull` again between cards.

### Notes for units you give away

- **Without saved Wi-Fi,** the new owner connects from the touchscreen:
  Settings → Wi-Fi → pick a network → type the password.
- **They log in with** `user` / `1234`. Suggest they change it with `passwd`.

## If something goes wrong

### The recorder doesn't appear

```bash
journalctl -u audio-capture-box -e        # the recorder's errors
systemctl status audio-capture-box        # is it running?
sudo systemctl restart audio-capture-box
```

### SSH times out

1. **Turn your computer's Wi-Fi off and back on,** then try again. This fixes it most often.
2. Check the Pi's real address: log in at the Pi with a keyboard and run `hostname -I`.
   (The "My IP address is 127.0.1.1" line on its screen is often printed before Wi-Fi
   connects.) Then try `ssh user@` followed by that address, e.g. `ssh user@192.168.1.182`.
3. If another recorder is also on, both may be called `recorder.local`; turn one off or use
   the IP address.
4. Turn off any VPN on your computer, and make sure the computer and the Pi are on the same
   Wi-Fi network (not a guest network).

### SSH says "REMOTE HOST IDENTIFICATION HAS CHANGED"

Normal after flashing a new card: it has the same name (`recorder.local`) but a new ID
key, so your computer blocks it. Nothing is wrong with the Pi. Forget the old key and
connect again:

```bash
ssh-keygen -R recorder.local
ssh user@recorder.local
```

Type `yes` when it asks to continue, then the password. If the warning names an IP
address, also run `ssh-keygen -R` with that address (for example `ssh-keygen -R 192.168.1.42`).

**Optional, to stop it happening every time you flash a card:** run this once on your
computer (Mac or Linux). It turns off the check for recorder boxes only (`recorder.local`
and clones like `recorder-XXXX.local`). The trade-off is that your computer can't warn you
if something else on your network pretends to be a recorder, which is fine on a home network.

```bash
cat >> ~/.ssh/config <<'EOF'

Host recorder*.local
    StrictHostKeyChecking no
    UserKnownHostsFile /dev/null
EOF
```

### It hangs on the splash and SSH doesn't connect

Put the card in a computer (the **bootfs** drive) and:

1. Rename `cmdline.txt` to `cmdline-broken.txt`.
2. Duplicate `cmdline.txt.before-splash` and name the copy exactly `cmdline.txt`.
3. In `config.txt`, change `auto_initramfs=1` to `auto_initramfs=0`.

The Pi then boots normally without the splash.

### Wi-Fi

```bash
hostname -I                                          # blank = not connected
nmcli dev status
sudo nmcli dev wifi connect "Network" password "password"
```
