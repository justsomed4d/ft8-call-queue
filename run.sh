#!/usr/bin/env bash
# Unicast path (CachyOS-safe): WSJT-X → fanout:2237 → GT2:2238 + queue:2239
# Survives WSJT-X Settings saves (no UDPInterface=lo required).
set -euo pipefail
cd "$(dirname "$0")"
CTY="${CTY:-$HOME/.local/share/WSJT-X/cty.dat}"
LOG_DIR="${LOG_DIR:-$HOME/.cache/ft8-call-queue}"
mkdir -p "$LOG_DIR"

pkill -f '/home/trave/Documents/ft8-call-queue/udp_fanout.py' 2>/dev/null || true
pkill -f '/home/trave/Documents/ft8-call-queue/queue.py' 2>/dev/null || true
sleep 0.3

: >"$LOG_DIR/fanout.log"
: >"$LOG_DIR/queue.log"

# Fanout must own 127.0.0.1:2237 before consumers start.
python3 -u udp_fanout.py --listen 127.0.0.1:2237 \
  --to 127.0.0.1:2238 --to 127.0.0.1:2239 \
  >>"$LOG_DIR/fanout.log" 2>&1 &
echo $! >"$LOG_DIR/fanout.pid"
sleep 0.3

# Keep stdin open: queue.py exits on EOF.
tail -f /dev/null | python3 -u queue.py --multicast '' --port 2239 --cty "$CTY" "$@" \
  >>"$LOG_DIR/queue.log" 2>&1 &
echo $! >"$LOG_DIR/queue.pid"
echo "fanout pid $(cat "$LOG_DIR/fanout.pid")  queue pid $(cat "$LOG_DIR/queue.pid")"
echo "UI http://127.0.0.1:8765/"
wait
