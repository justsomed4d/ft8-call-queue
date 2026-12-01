#!/usr/bin/env bash
# Foreground queue (stdin commands). Expects fanout already running on :2237.
set -euo pipefail
cd "$(dirname "$0")"
CTY="${CTY:-$HOME/.local/share/WSJT-X/cty.dat}"
exec python3 -u queue.py --multicast '' --port 2239 --cty "$CTY" "$@"
