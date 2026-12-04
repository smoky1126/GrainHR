#!/bin/bash
# A 2 GB swap file. The small server has no swap, so a busy update can be killed.
set -euo pipefail
if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo." >&2
  exit 1
fi
if swapon --show | grep -q /swapfile; then
  echo "Swap is already on."
  swapon --show
  exit 0
fi
if [ ! -f /swapfile ]; then
  fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile
  mkswap /swapfile
fi
swapon /swapfile
grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
swapon --show
free -h
