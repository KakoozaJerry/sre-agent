#!/usr/bin/env bash
# Schedule a shutdown AUTO_STOP_HOURS after boot, so a forgotten lab
# stops costing compute. On EC2 a shutdown stops the instance (the
# disk stays, about $0.05 a day); `sudo shutdown -c` cancels it, and
# 0 turns the guard off. Runs at every boot.
set -euo pipefail
hours="${AUTO_STOP_HOURS:-0}"
if [[ "$hours" =~ ^[0-9]+$ ]] && (( hours > 0 )); then
  /sbin/shutdown -h "+$(( hours * 60 ))" "sre-agent lab auto-stop after ${hours} hour(s)"
fi
