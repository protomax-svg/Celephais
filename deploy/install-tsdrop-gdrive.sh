#!/usr/bin/env bash
# Second off-site copy of TSDROP's password manager (named containers + the
# authenticator vault) to Google Drive, hourly. Run as root on the Proxmox
# host, after install-tsdrop-backup.sh. Idempotent.
#
#   bash install-tsdrop-gdrive.sh
#
# Needs a Google sign-in first. Proxmox has no browser, so on the laptop:
#
#   bash deploy/gdrive-authorize.sh [~/Downloads/client_secret_....json]
#
# which leaves the token (and your own Google client, if one is given) in
# /root for this script to turn into the `gdrive` remote. Run both again the
# same way to sign in afresh or switch clients; repository and key stay.
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "run this as root" >&2; exit 1; }
SRC=$(cd "$(dirname "$0")/.." && pwd)
export RCLONE_CONFIG=/etc/celephais/rclone.conf
PASS=/etc/celephais/tsdrop-gdrive.pass
TOKEN=/root/gdrive-token.json
CLIENT=/root/gdrive-client.json

# A fresh token (re)writes the remote, with your own Google client if given.
if [ -s "$TOKEN" ]; then
  python3 - "$RCLONE_CONFIG" "$TOKEN" "$CLIENT" <<'PY'
import json, os, re, sys
conf, token, client = sys.argv[1:]
tok = json.dumps(json.load(open(token)), separators=(",", ":"))
lines = ["[gdrive]", "type = drive", "scope = drive.file"]
if os.path.exists(client):
    c = json.load(open(client))
    lines += [f"client_id = {c['client_id']}", f"client_secret = {c['client_secret']}"]
lines.append(f"token = {tok}")
text = open(conf).read() if os.path.exists(conf) else ""
text = re.sub(r"(?ms)^\[gdrive\]\n.*?(?=^\[|\Z)", "", text).rstrip("\n")
with open(conf, "w") as f:
    f.write(text + "\n\n" + "\n".join(lines) + "\n")
PY
  chmod 600 "$RCLONE_CONFIG"
  shred -u "$TOKEN"; rm -f "$CLIENT"
fi
rclone listremotes | grep -qx 'gdrive:' \
  || { echo "no gdrive: remote; run deploy/gdrive-authorize.sh on the laptop first" >&2; exit 1; }
rclone lsd gdrive: >/dev/null

if [ ! -s "$PASS" ]; then
  (umask 077; openssl rand -base64 24 | tr -d '/+=' | cut -c1-28 > "$PASS")
fi
export RESTIC_REPOSITORY=rclone:gdrive:celephais-tsdrop RESTIC_PASSWORD_FILE=$PASS
export XDG_CACHE_HOME=/var/cache/celephais
restic cat config >/dev/null 2>&1 || restic init

install -m 755 "$SRC/bin/celephais-tsdrop-gdrive" /usr/local/bin/celephais-tsdrop-gdrive
install -m 755 "$SRC/bin/celephais-backup-report" /usr/local/bin/celephais-backup-report

cat > /etc/systemd/system/celephais-tsdrop-gdrive.service <<'UNIT'
[Unit]
Description=TSDROP password manager to Google Drive (encrypted)
RequiresMountsFor=/mnt/hdd
After=network-online.target
Wants=network-online.target
OnFailure=celephais-failed@%n.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/celephais-tsdrop-gdrive
# Container names, comma-separated, as shown in the app
Environment=TSDROP_GDRIVE_CONTAINERS=container
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=1h
UNIT

cat > /etc/systemd/system/celephais-tsdrop-gdrive.timer <<'UNIT'
[Unit]
Description=TSDROP password manager to Google Drive, hourly

[Timer]
# Off the MEGA job's minute (:02), so the two never share the uplink.
OnCalendar=*:20
Persistent=true

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now celephais-tsdrop-gdrive.timer
echo "tsdrop-gdrive: hourly -> rclone:gdrive:celephais-tsdrop; key in $PASS (put it on paper)"
