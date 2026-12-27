#!/usr/bin/env bash
# Copy this fully set-up Pi onto a blank SD card in a USB card reader, ready to
# go into another Pi. The card can be smaller than this Pi's card, as long as the
# space in use fits. The copy is cleaned up so it's a fresh unit:
#   - no recordings, Trash, or saved settings
#   - no saved GitHub login (~/.git-credentials) or shell history
#   - optionally no saved Wi-Fi networks
#   - gets its own name (recorder-XXXX), SSH keys and network ID on first boot
# This Pi (the "master") is not changed.
#
# Usage:   ./clone-to-card.sh            (asks which drive)
#          ./clone-to-card.sh sdb        (card reader is /dev/sdb)
set -euo pipefail

MASTER_USER="${SUDO_USER:-$USER}"
MNT=/mnt/acb-clone

# ---- 1. tools (all normally already on Raspberry Pi OS)
sudo apt-get install -y rsync dosfstools e2fsprogs fdisk >/dev/null

# ---- 2. first-boot service (lives on the master too, but only runs where /etc/acb-firstboot exists)
sudo tee /usr/local/sbin/acb-firstboot.sh >/dev/null <<'EOF'
#!/bin/sh
# Runs once on a freshly cloned Audio Capture Box.
serial=$(awk '/^Serial/ {print $3}' /proc/cpuinfo | tail -c 5 | tr -d '\n')
[ -n "$serial" ] || serial=$(tr -dc 'a-f0-9' < /dev/urandom | head -c 4)
name="recorder-$serial"
echo "$name" > /etc/hostname
hostname "$name"
sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t$name/" /etc/hosts
ssh-keygen -A
rm -f /etc/acb-firstboot
EOF
sudo chmod +x /usr/local/sbin/acb-firstboot.sh
sudo tee /etc/systemd/system/acb-firstboot.service >/dev/null <<'EOF'
[Unit]
Description=Audio Capture Box first boot (unique name and SSH keys)
ConditionPathExists=/etc/acb-firstboot
DefaultDependencies=no
After=local-fs.target
Before=ssh.service avahi-daemon.service NetworkManager.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/acb-firstboot.sh

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable acb-firstboot.service >/dev/null 2>&1

# ---- 3. pick the card
DEV="${1:-}"
if [ -z "$DEV" ]; then
  echo
  lsblk -d -o NAME,SIZE,TRAN,MODEL | grep -v -E '^(mmcblk|loop|zram|ram)' || true
  echo
  read -r -p "Which drive is the blank card in the USB reader (usually sdb)? " DEV
fi
DEV="${DEV#/dev/}"
if [ ! -b "/dev/$DEV" ] || [[ "$DEV" == mmcblk* ]]; then
  echo "/dev/$DEV isn't a USB drive. Stopping."
  exit 1
fi
read -r -p "Everything on /dev/$DEV will be erased. Continue? [y/N] " ok
[[ "$ok" =~ ^[Yy]$ ]] || exit 1
read -r -p "Remove saved Wi-Fi networks from the copy? (say y if it's for someone else) [y/N] " wipe_wifi

# ---- 4. partition and format the card
part() { if [[ "$DEV" =~ [0-9]$ ]]; then echo "/dev/${DEV}p$1"; else echo "/dev/${DEV}$1"; fi; }
P1=$(part 1); P2=$(part 2)
ROOT_SRC=$(findmnt -no SOURCE /)
BOOT_SRC=$(findmnt -no SOURCE /boot/firmware)
BOOT_MB=$(( $(lsblk -bno SIZE "$BOOT_SRC") / 1048576 ))
USED=$(df --output=used -B1 / | tail -1)
CARD=$(lsblk -bdno SIZE "/dev/$DEV")
if [ $((USED + BOOT_MB * 1048576 + 500 * 1048576)) -gt "$CARD" ]; then
  echo "This Pi uses $((USED / 1000000000)) GB, which won't fit on a $((CARD / 1000000000)) GB card."
  echo "Delete or move recordings on this Pi first, or use a bigger card."
  exit 1
fi
OLD_ID=$(sudo blkid -s PARTUUID -o value "$ROOT_SRC" | sed 's/-[0-9]*$//')
NEW_ID=$(od -An -N4 -tx4 /dev/urandom | tr -d ' \n')

cleanup() {
  sudo umount "$MNT/boot/firmware" 2>/dev/null || true
  sudo umount "$MNT" 2>/dev/null || true
  sudo systemctl start audio-capture-box 2>/dev/null || true
}
trap cleanup EXIT
# The recorder auto-mounts USB drives, which would grab the new card mid-copy.
echo "==> Pausing the recorder during the copy"
sudo systemctl stop audio-capture-box 2>/dev/null || true
for m in $(lsblk -nro MOUNTPOINT "/dev/$DEV" | grep -v '^$' || true); do sudo umount "$m" 2>/dev/null || true; done

echo "==> Preparing /dev/$DEV"
for p in /dev/"$DEV"?*; do sudo umount "$p" 2>/dev/null || true; done
sudo wipefs -aq "/dev/$DEV"
printf 'label: dos\nlabel-id: 0x%s\n,%sM,c\n,,83\n' "$NEW_ID" "$BOOT_MB" | sudo sfdisk -q "/dev/$DEV"
sudo partprobe "/dev/$DEV" 2>/dev/null || true
sudo udevadm settle 2>/dev/null || true
sleep 2
sudo mkfs.vfat -F 32 -n bootfs "$P1" >/dev/null
sudo mkfs.ext4 -F -q -L rootfs "$P2"

sudo mkdir -p "$MNT"
sudo mount "$P2" "$MNT"
sudo mkdir -p "$MNT/boot/firmware"
sudo mount "$P1" "$MNT/boot/firmware"

# ---- 5. copy
echo "==> Copying the system (a few minutes)"
# -x stays on the main partition, so /proc, /sys, /dev, /run and the boot partition
# are skipped (their empty folders are still created).
sudo rsync -aHAXx --numeric-ids --info=progress2 \
  --exclude '/tmp/*' --exclude '/var/tmp/*' --exclude '/var/swap' --exclude '/swapfile' \
  --exclude '/home/*/recordings/*' --exclude '/home/*/recordings-trash' \
  --exclude '/home/*/.git-credentials' --exclude '/home/*/.bash_history' --exclude '/root/.bash_history' \
  / "$MNT/"
echo "==> Copying the boot files"
sudo rsync -rt --modify-window=1 /boot/firmware/ "$MNT/boot/firmware/"

echo "==> Pointing the copy at its own card"
sudo sed -i "s/PARTUUID=$OLD_ID-/PARTUUID=$NEW_ID-/g" "$MNT/boot/firmware/cmdline.txt" "$MNT/etc/fstab"

# ---- 6. clean up the copy
echo "==> Preparing the copy as a fresh unit"
H="$MNT/home/$MASTER_USER"
sudo rm -rf "$H/.config/audio-capture-box"
if [[ "$wipe_wifi" =~ ^[Yy]$ ]]; then
  sudo find "$MNT/etc/NetworkManager/system-connections" -type f -exec grep -l '^type=wifi' {} + 2>/dev/null | xargs -r sudo rm -f
fi
sudo rm -f "$MNT"/etc/ssh/ssh_host_*
sudo truncate -s 0 "$MNT/etc/machine-id"
sudo touch "$MNT/etc/acb-firstboot"

# ---- 7. check the result before saying it worked
ok=1
for f in boot/firmware/config.txt boot/firmware/cmdline.txt etc/fstab; do
  [ -s "$MNT/$f" ] || { echo "!! Missing on the copy: /$f"; ok=0; }
done
ls "$MNT"/boot/firmware/kernel*.img >/dev/null 2>&1 || { echo "!! No kernel on the copy's boot partition"; ok=0; }
grep -q "PARTUUID=$NEW_ID-02" "$MNT/boot/firmware/cmdline.txt" || { echo "!! cmdline.txt doesn't point at the new card"; ok=0; }
grep -q "PARTUUID=$NEW_ID-01" "$MNT/etc/fstab" || { echo "!! fstab doesn't point at the new card"; ok=0; }
sync
cleanup
trap - EXIT
if [ "$ok" != 1 ]; then
  echo
  echo "The copy is NOT ready. Send the messages above to get help."
  exit 1
fi
echo
echo "Done. Take the card out, put it in another Pi and power it on."
echo "On its first boot it names itself recorder-XXXX (shown on its Send to computer screen)."
