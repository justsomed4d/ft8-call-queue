#!/usr/bin/env bash
# Configure WSJT-X for the unicast fanout path (no UDPInterface needed).
# Quit WSJT-X first — it overwrites the ini on exit from in-memory settings.
set -euo pipefail
INI="${HOME}/.config/WSJT-X.ini"
if pgrep -f 'wsjtx-.*AppImage|wsjtx$' >/dev/null; then
  echo "WSJT-X is running — quit it first (it overwrites the ini on exit), then re-run." >&2
  exit 1
fi
python3 - "$INI" <<'PY'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
text = p.read_text()

def set_key(text, key, value):
    pat = re.compile(rf"^{re.escape(key)}=.*$", re.M)
    return pat.sub(f"{key}={value}", text) if pat.search(text) else text + f"\n{key}={value}\n"

for k, v in [
    ("UDPServer", "127.0.0.1"),
    ("UDPServerPort", "2237"),
    ("AcceptUDPRequests", "true"),
]:
    text = set_key(text, k, v)
# Outgoing interfaces unused for unicast; clear Invalid/NIC so UI does not fight us.
text = set_key(text, "UDPInterface", "")
p.write_text(text)
print(f"Updated {p}: UDPServer=127.0.0.1:2237 (unicast, no interface)")
print("GridTracker2 should Receive UDP on 127.0.0.1 port 2238, Multicast off, Forward off.")
PY
