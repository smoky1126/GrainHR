#!/bin/bash
# Replace the open-source code and restart GrainHR. Company files stay on the server.
set -euo pipefail
ROOT="${GRAINHR_ROOT:-$HOME/GrainHR}"
archive="$(mktemp)"
unpack="$(mktemp -d)"
trap 'rm -rf "$archive" "$unpack"' EXIT
# GRAINHR_REF is a version tag, for example v1.6.0. The script does not install main.
ref="${GRAINHR_REF:?Set GRAINHR_REF to a version tag, for example v1.6.0}"
case "$ref" in
  v*) ;;
  *) echo "GRAINHR_REF must be a version tag such as v1.6.0" >&2; exit 1 ;;
esac
curl -fsSL -o "$archive" "https://github.com/smoky1126/GrainHR/archive/refs/tags/${ref}.tar.gz"
tar -xzf "$archive" -C "$unpack"
src="$(find "$unpack" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
echo "Stopping GrainHR..."
sudo timeout 25 systemctl stop grainhr || true
# A running update holds files open on the mount, and the mount cannot be released under it.
# The timer would start the update again while the code is being replaced.
sudo systemctl stop grainhr-ingest.timer 2>/dev/null || true
sudo timeout 60 systemctl stop grainhr-ingest.service || true
# Replace open-source code folders cleanly so moved or deleted files do not linger.
# Company files, .venv, .streamlit, data, months, and logs are untouched.
for dir in app payroll deploy daka_robot google tests tools; do
  if [ -d "$src/$dir" ]; then
    rm -rf "$ROOT/$dir"
  fi
done
find "$src" -mindepth 1 -maxdepth 1 ! -name .venv ! -name .streamlit -exec cp -a {} "$ROOT"/ \;
# A folder named pages makes Streamlit replace the Chinese menu with file names.
rm -rf "$ROOT/app/pages"
"$ROOT/.venv/bin/pip" install -r "$ROOT/requirements.txt"
if [ -f "$ROOT/deploy/install_ingest.sh" ]; then
  bash "$ROOT/deploy/install_ingest.sh" || echo "Ingest timer was not installed."
fi
if systemctl cat grainhr-drive.service >/dev/null 2>&1; then
  mount="${GRAINHR_DRIVE_MOUNT:-/srv/grainhr/hr}"
  drive_changed=0
  drive_file="$(systemctl show -P FragmentPath grainhr-drive.service || true)"
  if [ -n "$drive_file" ] && [ -f "$drive_file" ] && grep -q 'dir-cache-time 1000h' "$drive_file"; then
    sudo sed -i \
      -e 's/--dir-cache-time 1000h/--dir-cache-time 1m --rc --rc-addr 127.0.0.1:5572 --rc-no-auth/' \
      -e 's/--poll-interval 30s/--poll-interval 15s/' \
      -e 's/--vfs-cache-max-age 720h/--vfs-cache-max-age 1m/' \
      "$drive_file"
    drive_changed=1
  fi
  # rclone refuses to start on a mount left behind by a process that died.
  stale_conf=/etc/systemd/system/grainhr-drive.service.d/stale.conf
  if [ ! -f "$stale_conf" ]; then
    sudo mkdir -p "$(dirname "$stale_conf")"
    printf '[Service]\nExecStartPre=-/bin/fusermount -uz %s\n' "$mount" | sudo tee "$stale_conf" >/dev/null
    drive_changed=1
  fi
  sudo systemctl daemon-reload
  if ! timeout 10 ls "$mount" >/dev/null 2>&1; then
    echo "Drive mount is not answering. Remounting..."
    sudo fusermount -uz "$mount" 2>/dev/null || sudo umount -l "$mount" 2>/dev/null || true
    drive_changed=1
  fi
  if [ "$drive_changed" = 1 ] || ! systemctl is-active --quiet grainhr-drive; then
    echo "Restarting the Drive mount..."
    sudo timeout 30 systemctl restart grainhr-drive || echo "Drive mount was left as it is."
  fi
  if ! timeout 20 ls "$mount" >/dev/null 2>&1; then
    echo "WARNING: the Drive mount at $mount is not readable. Check: sudo journalctl -u grainhr-drive -n 30" >&2
  fi
fi
echo "Starting GrainHR..."
sudo systemctl start grainhr
# The ingest job prints nothing and can take several minutes. Do not wait for it.
sudo systemctl start --no-block grainhr-ingest.service || true
sudo systemctl start grainhr-ingest.timer 2>/dev/null || true
echo "GrainHR restarted."
