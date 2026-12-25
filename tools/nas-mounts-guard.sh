#!/bin/bash
# Establish the NAS CIFS mounts on Prodesk BEFORE k3s creates any pod
# sandbox, so a hostPath bind resolves to the real share and not to the
# empty automount stub.
#
# INSTALL (on Prodesk, 192.168.0.101):
#   sudo install -m 0755 tools/nas-mounts-guard.sh /usr/local/bin/nas-mounts-guard.sh
#   sudo tee /etc/systemd/system/nas-mounts-guard.service >/dev/null <<'UNIT'
#   [Unit]
#   Description=Establish NAS CIFS mounts before k3s creates pod sandboxes
#   After=network-online.target
#   Wants=network-online.target
#   Before=k3s.service
#   [Service]
#   Type=oneshot
#   ExecStart=/usr/local/bin/nas-mounts-guard.sh
#   TimeoutStartSec=180
#   RemainAfterExit=yes
#   [Install]
#   WantedBy=multi-user.target
#   UNIT
#   sudo systemctl daemon-reload && sudo systemctl enable --now nas-mounts-guard.service
#
# WHY THIS IS NEEDD
#   The fstab entries use x-systemd.automount, so /mnt/nas/music is an
#   automount point: until something touches it, the path is an EMPTY
#   DIRECTORY on the root filesystem, and the real CIFS mount appears later.
#
#   The automount trigger is ASYNCHRONOUS. The first access returns the empty
#   underlying directory while the CIFS mount spins up in the background.
#
#   On 2026-11-17 Prodesk rebooted at 14:42. k3s came up and kubelet
#   recreated the navidrome sandbox at ~14:43, binding the still-empty
#   automount directory. The CIFS mount materialised at 14:48:44 on the node,
#   but the container's bind still pointed at the old, now-shadowed
#   directory - for 34 days. Navidrome saw an empty library, marked all
#   21,789 tracks missing, and stopped serving audio.
#
#   Deleting the pod fixes it (a new sandbox re-resolves the path) but the
#   next reboot re-breaks it. This guard removes the race.
#
# WHAT IT DOES
#   Starts each generated .mount unit and waits until the path is genuinely
#   a CIFS mount. It always exits 0, so a dead NAS can never block the
#   cluster from booting.
set -u

# The three NAS mount points that actually exist on the node.
# /mnt/nas/books was a DUPLICATE mount of the same Books share as
# /mnt/nas-books and was removed on 2026-12-25 (nothing consumed it).
PATHS="/mnt/nas/music /mnt/nas-books /mnt/nas-roms"
DEADLINE=$(( $(date +%s) + 120 ))

for p in $PATHS; do
    mkdir -p "$p" 2>/dev/null || true
done

# Start the generated mount units. systemd-escape --path reproduces the exact
# unit name, including the \x2d escaping for names containing a hyphen:
#   /mnt/nas-books  -> mnt-nas\x2dbooks.mount   (NOT mnt-nas-books.mount)
#   /mnt/nas-roms   -> mnt-nas\x2droms.mount
#   /mnt/nas/music  -> mnt-nas-music.mount
for p in $PATHS; do
    unit="$(systemd-escape --path --suffix=mount "$p" 2>/dev/null || echo "")"
    [ -n "$unit" ] && systemctl start "$unit" >/dev/null 2>&1 || true
done

# A path under an active automount reports TWO fstypes (autofs and cifs), so
# test whether ANY reported fstype is cifs rather than comparing the whole
# output to a single string.
is_cifs() {
    findmnt -rn -o FSTYPE -T "$1" 2>/dev/null | grep -qx 'cifs'
}

while [ "$(date +%s)" -lt "$DEADLINE" ]; do
    pending=0
    for p in $PATHS; do
        is_cifs "$p" || pending=1
    done
    [ "$pending" -eq 0 ] && break
    sleep 2
done

for p in $PATHS; do
    fstype="$(findmnt -rn -o FSTYPE -T "$p" 2>/dev/null | paste -sd, -)"
    logger -t nas-mounts-guard "$p fstype=$fstype"
    echo "$p fstype=$fstype"
done

# Never block k3s on a dead NAS.
exit 0
