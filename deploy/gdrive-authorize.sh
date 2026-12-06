#!/usr/bin/env bash
# Run on the laptop (it has the browser): signs pve's rclone in to Google Drive
# with the drive.file scope, then sets up the backup on pve
# (install-tsdrop-gdrive.sh). The token goes straight to pve; it is never
# printed here.
#
#   bash deploy/gdrive-authorize.sh                      # rclone's shared client
#   bash deploy/gdrive-authorize.sh ~/Downloads/client_secret_....json
#
# The second form uses your own Google client (Google Cloud Console, Google
# Auth Platform: a Desktop app client, the JSON from its download button).
# rclone's shared client is being retired; your own one is not.
#
# The tunnel is opened first and rclone started a few seconds later: something
# on this laptop sends a HEAD request to every newly opened local port, and
# rclone takes the first request it gets as Google's answer and gives up.
set -euo pipefail

PVE=${PVE:-root@pve}
KEY=${KEY:-$HOME/.ssh/celephais-pve}
SSH=(ssh -i "$KEY" -o ExitOnForwardFailure=yes)
CLIENT_FILE=${1:-}

# rclone authorize takes its settings as base64 (standard alphabet, unpadded) JSON
client=$(python3 - "$CLIENT_FILE" <<'PY'
import json, sys
if sys.argv[1]:
    d = json.load(open(sys.argv[1]))
    d = d.get("installed") or d.get("web") or d
    print(json.dumps({"client_id": d["client_id"], "client_secret": d["client_secret"]}))
PY
)
blob=$(python3 -c '
import base64, json, sys
d = {"scope": "drive.file", **(json.loads(sys.argv[1]) if sys.argv[1] else {})}
print(base64.b64encode(json.dumps(d, separators=(",", ":")).encode()).decode().rstrip("="))' "$client")

"${SSH[@]}" "$PVE" "umask 077; rm -f /root/gdrive-client.json; cat > /root/gdrive-client.json; grep -q client_id /root/gdrive-client.json || rm -f /root/gdrive-client.json" <<<"$client"

"${SSH[@]}" -N -L 53682:127.0.0.1:53682 "$PVE" 2>/dev/null &
tunnel=$!
trap 'kill $tunnel 2>/dev/null' EXIT
sleep 5

"${SSH[@]}" "$PVE" "umask 077; rm -f /root/gdrive-token.json
  rclone authorize drive $blob --auth-no-open-browser > /root/gdrive-auth.out 2>&1 &
  pid=\$!
  until grep -q 'following link' /root/gdrive-auth.out 2>/dev/null; do sleep 1; done
  echo
  echo \"Open this in the browser and sign in to Google:\"
  grep -o 'http://127.0.0.1:53682/auth?state=[A-Za-z0-9_-]*' /root/gdrive-auth.out
  echo
  wait \$pid || { echo 'sign-in failed:'; grep -E 'Code:|Description' /root/gdrive-auth.out; exit 1; }
  python3 - <<'PY' || { echo 'could not find the token in rclone output; kept in /root/gdrive-auth.out'; exit 1; }
import base64, json, re
s = open('/root/gdrive-auth.out').read()
blob = re.search(r'--->\s*(.*?)\s*<---End paste', s, re.S).group(1).strip()
# rclone prints either the token JSON or, in newer versions, base64 of a JSON
# config result whose 'token' field holds it
if not blob.startswith('{'):
    blob = base64.urlsafe_b64decode(blob + '=' * (-len(blob) % 4)).decode()
d = json.loads(blob)
while 'access_token' not in d:
    d = d['token'] if isinstance(d['token'], dict) else json.loads(d['token'])
assert d.get('refresh_token'), 'no refresh token'
json.dump(d, open('/root/gdrive-token.json', 'w'))
PY
  shred -u /root/gdrive-auth.out
  echo 'Signed in. Setting up the backup on pve...'
  bash /root/celephais-deploy/deploy/install-tsdrop-gdrive.sh 2>&1 | grep -v 'shared Google Drive client_id'
  systemctl start celephais-tsdrop-gdrive.service && echo 'Backup to Google Drive: OK'"
