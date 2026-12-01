#!/usr/bin/env python3
"""Local WSJT-X UDP fan-out for CachyOS / Linux without working mcast loopback.

WSJT-X → unicast 127.0.0.1:2237 (this process)
       → copy to each consumer (GridTracker, ft8-call-queue, …)
Consumers Reply/HaltTx back to us; we relay to the real WSJT-X source.

Why: WSJT-X Outgoing interfaces has no reliable `lo` row in the UI. Saving
any Settings dialog often writes UDPInterface=@Invalid() or a NIC name whose
multicast never loops to local listeners. Unicast to 127.0.0.1 needs no
interface and survives Settings saves.
"""

from __future__ import annotations

import argparse
import select
import socket
import sys
import time


def parse_targets(items: list[str]) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for item in items:
        host, port_s = item.rsplit(":", 1)
        out.append((host, int(port_s)))
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--listen", default="127.0.0.1:2237", help="WSJT-X unicast target (default 127.0.0.1:2237)")
    p.add_argument(
        "--to",
        action="append",
        default=[],
        help="consumer host:port (repeatable). Default: 127.0.0.1:2238 and 127.0.0.1:2239",
    )
    args = p.parse_args()
    targets = parse_targets(args.to) if args.to else [("127.0.0.1", 2238), ("127.0.0.1", 2239)]
    lhost, lport_s = args.listen.rsplit(":", 1)
    lport = int(lport_s)

    listen = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listen.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listen.bind((lhost, lport))

    # One socket per consumer so their Reply/HaltTx come back here.
    relays: list[tuple[tuple[str, int], socket.socket]] = []
    for host, port in targets:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((lhost, 0))
        relays.append(((host, port), s))

    wsjtx: tuple[str, int] | None = None
    last_log = 0.0
    n_fwd = 0
    n_reply = 0
    print(
        f"fanout listening {lhost}:{lport} → " + ", ".join(f"{h}:{p}" for (h, p), _ in relays),
        flush=True,
    )

    socks = [listen] + [s for _, s in relays]
    while True:
        readable, _, _ = select.select(socks, [], [], 1.0)
        now = time.time()
        for s in readable:
            data, addr = s.recvfrom(65535)
            if s is listen:
                # From WSJT-X (or anything sending to the reporting port).
                wsjtx = addr
                for dest, rsock in relays:
                    try:
                        rsock.sendto(data, dest)
                    except OSError as e:
                        print(f"forward {dest} failed: {e}", flush=True)
                n_fwd += 1
            else:
                # Reply / HaltTx / Highlight from a consumer → WSJT-X
                if not wsjtx:
                    continue
                try:
                    listen.sendto(data, wsjtx)
                    n_reply += 1
                except OSError as e:
                    print(f"relay to WSJT-X {wsjtx} failed: {e}", flush=True)

        if now - last_log >= 30:
            last_log = now
            peer = f"{wsjtx[0]}:{wsjtx[1]}" if wsjtx else "none"
            print(f"stats fwd={n_fwd} replies={n_reply} wsjtx={peer}", flush=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print(file=sys.stderr)
        raise SystemExit(0)
