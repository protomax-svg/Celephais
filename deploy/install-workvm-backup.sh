#!/usr/bin/env bash
# Nightly copy of the work VMs' SSH keys and browser profiles to MEGA. Run as
# root on the Proxmox host, after install-offsite.sh (it uses that repository
# and its key). Idempotent.
#
#   bash install-workvm-backup.sh
#
# Which VMs, and how each is read, is VMS= at the top of
# bin/celephais-backup-workvm. Each needs the QEMU guest agent running.
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "run this as root" >&2; exit 1; }
SRC=$(cd "$(dirname "$0")/.." && pwd)

[ -s /etc/celephais/restic-offsite.pass ] && [ -s /etc/celephais/rclone.conf ] \
  || { echo "run install-offsite.sh first: no MEGA repository key or rclone config" >&2; exit 1; }

install -m 755 "$SRC/bin/celephais-backup-workvm" /usr/local/bin/celephais-backup-workvm
install -m 755 "$SRC/bin/celephais-backup-report" /usr/local/bin/celephais-backup-report

cat > /etc/systemd/system/celephais-backup-workvm.service <<'UNIT'
[Unit]
Description=Back up the work VMs' SSH keys and browser profiles to MEGA (encrypted)
After=network-online.target
Wants=network-online.target
OnFailure=celephais-failed@%n.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/celephais-backup-workvm
Environment=XDG_CACHE_HOME=/var/cache/celephais
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=2h
UNIT

cat > /etc/systemd/system/celephais-backup-workvm.timer <<'UNIT'
[Unit]
Description=Nightly backup of the work VMs' SSH keys and browser profiles

[Timer]
# After vzdump (02:30, it freezes the guests too) and before the cloud share's
# offsite run at 04:00, which prunes the shared repository.
OnCalendar=*-*-* 03:00:00
Persistent=true

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now celephais-backup-workvm.timer
echo "workvm: SSH keys + browser profiles nightly at 03:00 -> MEGA (rclone:mega:celephais-restic, tag workvm)"
