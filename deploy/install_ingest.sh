#!/bin/bash
# Install the one-minute update timer using the same user and paths as grainhr.service.
set -u
if ! systemctl cat grainhr >/dev/null 2>&1; then
  echo "grainhr.service is not installed. Skip the ingest timer."
  exit 0
fi
unit="$(systemctl cat grainhr)"
user="$(printf '%s\n' "$unit" | sed -n 's/^User=//p' | tail -n 1)"
group="$(printf '%s\n' "$unit" | sed -n 's/^Group=//p' | tail -n 1)"
workdir="$(printf '%s\n' "$unit" | sed -n 's/^WorkingDirectory=//p' | tail -n 1)"
exec_line="$(printf '%s\n' "$unit" | sed -n 's/^ExecStart=//p' | tail -n 1)"
bin="${exec_line%% *}"
py="$(dirname "$bin")/python"
if [ -z "$user" ] || [ -z "$workdir" ] || [ ! -x "$py" ]; then
  echo "Could not read User, WorkingDirectory, or Python from grainhr.service."
  exit 0
fi
group="${group:-$user}"
env_lines="$(printf '%s\n' "$unit" | sed -n -e 's/^Environment=/Environment=/p' -e 's/^EnvironmentFile=/EnvironmentFile=/p')"
service="/etc/systemd/system/grainhr-ingest.service"
timer="/etc/systemd/system/grainhr-ingest.timer"
tmp="$(mktemp)"
{
  echo "[Unit]"
  echo "Description=GrainHR background data update"
  echo "After=network-online.target grainhr-drive.service"
  echo "Wants=grainhr-drive.service"
  echo
  echo "[Service]"
  echo "Type=oneshot"
  echo "User=$user"
  echo "Group=$group"
  echo "WorkingDirectory=$workdir"
  printf '%s\n' "$env_lines"
  echo "ExecStart=$py -m payroll.ingest.worker"
  echo "TimeoutStartSec=600"
  echo "Nice=10"
} > "$tmp"
timer_tmp="$(mktemp)"
cat > "$timer_tmp" <<'EOF'
[Unit]
Description=Update GrainHR data every minute

[Timer]
OnBootSec=45s
OnUnitActiveSec=1min
AccuracySec=10s
Persistent=true
Unit=grainhr-ingest.service

[Install]
WantedBy=timers.target
EOF
if ! sudo cp "$tmp" "$service" || ! sudo cp "$timer_tmp" "$timer"; then
  echo "Could not install the ingest timer. Copy the units in deploy/ by hand."
  rm -f "$tmp" "$timer_tmp"
  exit 0
fi
rm -f "$tmp" "$timer_tmp"
sudo systemctl daemon-reload
sudo systemctl enable --now grainhr-ingest.timer
echo "GrainHR ingest timer enabled."
