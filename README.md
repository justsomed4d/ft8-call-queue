# FT8 call-queue companion

A small attended companion for [WSJT-X](https://wsjt.sourceforge.io/wsjtx-doc/wsjtx-main-3.0.0.html) / JTDX / WS – Digital Mode Suite, meant to sit beside [GridTracker2](https://docs.gridtracker.org/latest/Making-GridTracker-Work-For-You/Using-Call-Roster.html).

You pick stations (from the companion's recent-CQ list, by typing a call, or optionally from a GridTracker alert script). When a queued station is decoded calling CQ or QRZ, the tool sends a WSJT-X UDP **Reply** (type 4) — the same action as double-clicking that decode. After the QSO is logged, or after a TX-turn timeout, it waits for the next queued station to call CQ.

Also built in:

- **Callback** — if a station calls you back, pick up the exchange and stay until it is logged.
- **Per-band / per-mode queues** — one wanted list per band+mode (e.g. `20M/FT8`, `40M/FT8`, `20M/FT4`) instead of a single global queue. Only the queue for the currently tuned band+mode (plus wildcard `ANY/ANY` entries) is worked; pre-stage calls for other bands and QSY to pick them up. Big ops value on multi-band setups.
- **Saved queue** — the queues are written to disk and restored if the companion restarts.
- **Clear queue** — one-click / `clear` command to empty one band/mode queue or every queue.
- **Band / mode watch** — answer only on the bands / modes you actually monitor (`--bands 20m,40m`, `--modes FT8,FT4`; default: all). Applies to auto-Reply and callbacks, in addition to per-band/mode queue matching.

This is a skeleton you can run and extend. It is **not** a GridTracker plugin; GridTracker2 has no extension API. It also does **not** start a QSO unless you turn **Arm** on.

## Rules of use

Stay at the radio. Under [47 CFR § 97.105](https://www.ecfr.gov/current/title-47/chapter-I/subchapter-D/part-97/subpart-B/section-97.105) the control operator must ensure the immediate proper operation of the station. Unattended HF FT8 on the normal calling frequencies is [automatic control](https://www.law.cornell.edu/cfr/text/47/97.3), which [§ 97.221](https://www.ecfr.gov/current/title-47/chapter-I/subchapter-D/part-97/subpart-C/section-97.221) does not allow there. [Parks on the Air](https://docs.pota.app/docs/rules.html) also prohibits fully automated QSOs. The Armed switch defaults to off; Halt Tx + disarm stops an in-progress call.

WSJT-X itself will not make consecutive fully automated QSOs: Auto Seq turns Enable Tx off at the end of each contact. This companion is what starts the *next* one, so treat Arm as a live control, not a set-and-forget switch.

## Requirements

- Python 3.10+ (stdlib only)
- WSJT-X 2.2+ or later (tested against the schema 3 UDP protocol used through WSJT-X 3.x), or JTDX / WS – Digital Mode Suite
- GridTracker2, if you want the roster and the optional alert hook
- Rust toolchain, **only** for the optional standalone FT8 decoder/encoder in `ft8/` (not needed to run `queue.py`)

## FT8 decoder / encoder (Rust library)

Standalone FT8 + FT4 **decode** and **encode** as a Rust library, `ft8-queue-engine`, in [`ft8/`](ft8/), built on the [`ft8-engine`](https://docs.rs/ft8-engine) crate. It does not change `queue.py`, which keeps consuming WSJT-X UDP. See [docs/FT8-RUST-REVIEW.md](docs/FT8-RUST-REVIEW.md) for a review of W4HO's work (Vox Tenuis / Tegmen), `ibelinp/ft8`, and licensing (`ft8-engine` is **GPL-3.0-only**; the new crate is GPL-3.0-only; `queue.py` is not relicensed).

```bash
cd ft8
cargo test
cargo run --release --bin ft8-encode -- "CQ W4HO DN70" cq.wav --freq 1500   # message → WAV
cargo run --release --bin ft8-decode -- cq.wav --my-call K1ABC --depth 3    # WAV → messages
```

Decoding reads mono audio and prints `SNR_dB dt_s freq_Hz message [AP]` (SNR dB over 2500 Hz; WSJT-X-style metrics, simplified layout). Encoding writes 16-bit PCM WAV. **Stay attended; start on a UTC slot boundary; rules of use below apply.**

## WSJT-X settings

1. **File → Settings → Reporting**
   - Tick **Accept UDP requests** (required or Reply/HaltTx/Highlight are ignored).
   - Tick **Prompt me to log QSO** and **Clear DX call and grid after logging**.
   - Set **UDP Server** to multicast `224.0.0.73` port `2237` (GridTracker's documented example). Tick the loopback interface under **Outgoing interfaces** so local programs receive the group.
2. Main window: tick **Auto Seq**, tick **Hold Tx Freq**, and follow GridTracker's advice to untick **CQ only** if you also click non-CQ lines in the roster by hand.
3. **Disable Tx after sending 73** is recommended, as in the official guide.

## GridTracker2 settings

GridTracker2 and this companion must both hear WSJT-X. Unicast `127.0.0.1:2237` can only be bound by one program.

- Preferred: in GridTracker2, **Settings → General → Receive UDP Messages**, tick **Multicast?** and set IP `224.0.0.73`, port `2237`. Run this tool with the same group (the default).
- Alternative: leave WSJT-X on unicast to GridTracker2 and tick **Forward UDP Messages** to `127.0.0.1` and a second port, then run this tool as `--multicast '' --port <that port>`. Replies are sent back to the *source address of each datagram*. If forwarding rewrites the source so that it is GridTracker rather than WSJT-X, Reply will not work — use multicast if that happens.

This companion does **not** drive GridTracker's Call Roster. If the roster goes quiet after starting `queue.py`, both programs are probably fighting over unicast UDP — switch both (and WSJT-X) to multicast as above.

### Linux multicast notes

- **Outgoing interfaces** lists NICs such as `wlan0` / `enp7s0`. There is often **no `lo` / loopback** row; that is normal.
- If the field is left empty, WSJT-X may store `UDPInterface=@Invalid()` in `~/.config/WSJT-X.ini` and **send no UDP at all** (Band Activity still fills; GridTracker and this UI stay empty).
- On some Linux setups (observed on CachyOS), multicast published via a real NIC (**`enp7s0` / `wlan0`) never loops back to local listeners**. Probes sent with `IP_MULTICAST_IF=lo` arrive; the same probe via the NIC does not. Picking that NIC will not feed GridTracker or this tool even though the ini looks correct.
- **Settings save gotcha:** `lo` is usually missing from the UI list. Opening **File → Settings** and clicking **OK** (even for an unrelated change) often clears Outgoing interfaces and writes `UDPInterface=@Invalid()` or a NIC name. Multicast then dies for local apps until you fix the ini and restart WSJT-X. Prefer the unicast fan-out below on those machines.
- Manual `lo` workaround (fragile): quit WSJT-X, set `UDPInterface=lo` in `~/.config/WSJT-X.ini`, start WSJT-X again. Do not open Reporting and OK afterward without re-checking.
- GridTracker2 must enable multicast receive only when WSJT-X actually publishes multicast locally (`Settings → General → Receive UDP Messages` → **Multicast?** on, IP `224.0.0.73`, port `2237`).

### Recommended on CachyOS / broken mcast loop: unicast fan-out

Use unicast so **Outgoing interfaces is unused** and Settings saves cannot kill UDP. `udp_fanout.py` owns `127.0.0.1:2237`, copies every datagram to GridTracker and this companion, and relays Reply / HaltTx / Highlight back to the real WSJT-X source port (so Reply still works — unlike GridTracker’s own UDP forward, which rewrites the source).

```
WSJT-X  →  127.0.0.1:2237  (udp_fanout.py)
                ├─→  127.0.0.1:2238  GridTracker2
                └─→  127.0.0.1:2239  queue.py
         ←── Reply/HaltTx relayed from consumers
```

1. **WSJT-X → File → Settings → Reporting**
   - **UDP Server** `127.0.0.1`, port `2237`
   - **Accept UDP requests** on
   - **Outgoing interfaces** can be empty (unicast)
2. **GridTracker2 → Settings → General → Receive UDP Messages**
   - **Multicast?** off
   - Port `2238` (not 2237 — fan-out holds 2237)
   - **Forward UDP Messages** off
3. Start fan-out + queue:

```bash
./run.sh                 # background: fanout :2237 + queue :2239, UI :8765
# or
./fix-wsjtx-udp-lo.sh   # rewrite WSJT-X.ini for unicast (quit WSJT-X first)
./run-fg.sh              # foreground queue only (fanout must already be up)
```

Logs: `~/.cache/ft8-call-queue/fanout.log` and `queue.log`. UI: http://127.0.0.1:8765/

If GridTracker and the queue go quiet but Band Activity still fills, check that WSJT-X is still on `127.0.0.1:2237` (not multicast) and that `udp_fanout.py` is running (`ss -ulnp | grep 2237` should show python on `127.0.0.1:2237`).

### Older fallback (GridTracker forward only)

Works for decode display, but Reply often breaks because the companion sees GridTracker as the UDP peer:

1. WSJT-X: UDP Server `127.0.0.1`, port `2237`
2. GridTracker2 receive on `2237`, forward to `127.0.0.1:2238`
3. `python3 queue.py --multicast '' --port 2238`

GridTracker2 has no "add to queue" button and no plugin API. Clicking a callsign in the Call Roster still tells WSJT-X to call them immediately, as it always did. To feed *wanted* alerts into this tool, see `cr-alert.example.sh`.

## Run

```bash
python3 queue.py --self-test          # pack/unpack check, no radio
./run.sh                             # CachyOS path: fanout + queue (see above)
python3 queue.py                      # multicast 224.0.0.73:2237, UI on 127.0.0.1:8765
python3 queue.py --tui               # interactive terminal UI (curses), no web UI
```

Open http://127.0.0.1:8765/ — add calls, then click **Arm**. With `--tui`, add calls and press **a** to Arm in the terminal instead.

Stdin commands: `add CALL`, `del CALL`, `up CALL`, `down CALL`, `clear`, `arm`, `disarm`, `halt`, `skip`, `tx-turns N`, `silence-timeout SECONDS`, `cq-ttl SECONDS`, `status`, `quit`.

Useful flags:

| Flag | Default | Meaning |
|------|---------|---------|
| `--timeout-cycles` | `3` | Unanswered TX turns before Halt (UI offers 1 / 3 / 5) |
| `--silence-timeout` | `90` | **Hunt rotation hardening:** auto-advance to the next queued CQ if the active station stops calling (no CQ re-call, no answer to us) or drifts away mid-CQ for this many seconds; `0` = off. QSOs in progress (active answered us / callbacks) are not dropped. |
| `--cq-ttl` | `600` | Drop a station from Recent CQs after N seconds without a CQ (`0` = never) |
| `--call-b4` | off | Allow calling a station already logged this session / today UTC (worked-before is persisted in the saved state) |
| `--cty` | auto | Big CTY `cty.dat` for DXCC / CQ-zone labels (see below) |
| `--state` | `~/.cache/ft8-call-queue/queue.json` | Persist queue across restarts |
| `--no-state` | off | Do not load or save the queue |
| `--bands` | off | Comma list of bands to auto-Reply on, e.g. `20m,40m` (default: all) |
| `--modes` | off | Comma list of modes to auto-Reply on, e.g. `FT8,FT4` (default: all) |
| `--adif` | auto | WSJT-X ADIF log file(s) for worked-before (`--adif PATH` or auto-detect) |
| `--multicast` | `224.0.0.73` | Multicast group; use `''` for unicast |
| `--http` | `127.0.0.1:8765` | Web UI bind |
| `--tui` | off | Run an interactive **terminal UI** (curses, stdlib only) instead of the stdin loop + web UI; no HTTP server is started |

## Terminal UI (TUI)

`python3 queue.py --tui` runs an interactive full-screen **terminal UI** (Python `curses`, stdlib only; needs a real terminal — `TERM` set, not a dumb pipe). It mirrors the Web UI on the same `CallQueue` state machine; no HTTP server is started. All protocol behaviour, persistence, band/mode watch, worked-before, and CQ levers are identical. (Unicast path example: `python3 queue.py --multicast '' --port 2239 --tui`.)

Layout: header (ARMED / disarmed + active station + TX-turn count; live radio line: band, mode, dial freq, your call, Tx enabled, TRANSMITTING, DX, special op; TX turns + CQ TTL + packet source), **QUEUE**, **RECENT CQS**, **CQ LEVERS**, **LOG**, and a 2-line footer (status + key hints / input).

Keys (press `?` for in-app help):

| Key | Action |
|-----|--------|
| `q` / `Q` | quit |
| `a` | toggle **Arm** / disarm |
| `h` | **Halt Tx + disarm** |
| `s` | **Skip current** |
| `n` | **add call form** — `call` + `note`; `Tab` switches field; `Enter` adds; `Esc` cancels |
| `:` | **command line** — the same commands as stdin (`add CALL`, `del CALL`, `up CALL`, `down CALL`, `clear`, `lever TAG [WEIGHT]`, `unlever TAG`, `arm`, `disarm`, `halt`, `skip`, `tx-turns N`, `cq-ttl SECONDS`, `status`, `quit`); `Enter` runs, `Esc` cancels |
| `1` / `3` / `5` | set **TX turns** |
| `Tab` / `Shift-Tab` | cycle focus pane (QUEUE / RECENT CQS) |
| `?` | toggle help overlay (`Esc`/`?` closes) |

In the **QUEUE** pane (focus): `Up`/`k`, `Down`/`j` select; `[` move selected up; `]` move selected down; `x` / `Delete` remove; `C` clear queue (confirm `y`).
In the **RECENT CQS** pane (focus): `Up`/`k`, `Down`/`j` select; `Enter` add selected call to the queue.

CQ priority levers are managed with `:lever TAG WEIGHT` / `:unlever TAG`. The terminal is restored on exit; `Ctrl-C` also exits.

## Web UI

- **Queues** — one table per band/mode key (e.g. `20M / FT8`, `40M / FT8`, `ANY / ANY` wildcard). Callsigns you want answered on their next CQ/QRZ **on that band/mode**; only the queue matching the currently tuned radio (plus `ANY / ANY`) is worked. Use **drag** (or `POST /api/queue/move` / `/api/queue/reorder`) to reorder within a queue; when two queued stations are both calling, the higher entry wins (within ~45 s of their last CQ). Add a call with optional **band / mode** fields; blank = currently tuned radio, `ANY` = wildcard. The queue matching the current band/mode is tagged **current**.
- **Clear queue** — per-queue **Clear** button or **Clear all queues** (confirm prompt). Also available as stdin `clear [--band B --mode M]` or `POST /api/queue/clear` (`{band, mode}` both clears one key; `{}` clears all; partial key rejected). Clears active tracking; does not Halt Tx by itself.
- **Recent CQs** — one row per callsign (deduped), with age since last CQ (`12s`, `3m 5s`, …), a **DXCC** label from `cty.dat`, and a **queue** button. **Queued stations** controls how already-queued calls appear: none, highlight row, remove queue button, or both (default).
- **TX turns** — 1, 3, or 5 unanswered transmit periods before Halt. If WSJT-X drops Enable Tx after one call, the companion re-Replies on that station's next CQ until the budget is used.
- **Clear CQ after** — remove a station from Recent CQs when they have not called CQ within the chosen window (2 / 5 / 10 / 30 min, or never).
- **Hover tips** — controls, section headers, and table actions show a short summary on hover.
- **Help (?)** — fixed **?** button in the bottom-right opens a floating panel with this README (also `GET /api/help`). Escape or the backdrop closes it.

## Callback

When Armed and a decode is directed at your callsign (`YOURCALL DXCALL …`), the companion treats that as a callback: it sends a type-4 Reply (if TX is not already live), marks the exchange as answered, and stays with that station until a type-5 QSO Logged (TX-turn timeout does not abandon a callback). It will not interrupt an in-progress QSO with a different DX call. The UI shows `QSO with CALL (callback — until logged)` while that is active.

## Saved queue

The per-band/mode queues (order, notes, attempt counts) are saved after every add / remove / move / clear / timeout / log to `~/.cache/ft8-call-queue/queue.json` by default (`--state PATH` to override). On the next start the companion reloads that file and logs `restored N queued call(s)`. The saved state file (**version 5**) stores `queues` — one group per `(band, mode)` key (`{"band": "20M", "mode": "FT8", "items": [...]}`); band/mode `ANY` is a wildcard. **Legacy version-4 state** (a single global `queue` list without band/mode) is migrated automatically into the wildcard `ANY/ANY` queue applying on every band/mode. The state file also persists the **worked-before** marks (`worked` + `worked_days`), so B4 suppression survives restarts. **Arm** is not restored — you must Arm again after a restart. Use `--no-state` to disable load and save.

## DXCC / CQ-zone labels (`cty.dat`)

WSJT-X paints country / zone text beside Band Activity using Big CTY. Those annotations are **not** in the UDP Decode packet. This companion loads the same file and looks up each Recent CQ callsign itself.

Search order: `--cty PATH`, then `~/.local/share/WSJT-X/cty.dat`, then `/usr/share/wsjtx/cty.dat`. v1 shows entity (e.g. Alaska, U.S.A., Argentina). US state strings and worked-before marks are out of scope.

## Logged today (UTC)

When a type-5 QSO Logged arrives while the companion is running, that callsign is:

- removed from the queue and from Recent CQs
- kept off Recent CQs for the rest of the **UTC calendar day** (resets at 00:00 UTC)
- skipped for auto-Reply unless you pass `--call-b4`

Only QSOs seen via UDP while this process is up are tracked — it does not read today's ADIF for earlier contacts.

### Worked-before from ADIF (`--adif`)

On startup the companion also loads worked-before marks from WSJT-X's ADIF log (`--adif PATH`, default: auto-detect `*.adif` in `~/.local/share/WSJT-X`, `/usr/share/wsjtx`, `/usr/local/share/wsjtx`, `~/.WSJT-X`). ADIF records are `<TAG:LEN>VALUE` fields ended by `<EOR>`, e.g. `<call:6>WB5CXJ <band:3>20m <mode:3>FT8 <qso_date:8>20200902<EOR>`.

- A QSO is marked **worked once per UTC day, per band** — mark key is `(callsign, band, YYYY-MM-DD)`, deduped across ADIF files and runtime logs.
- ADIF marks use the record's QSO date; runtime marks (type-5) use the current UTC day.
- These marks feed the same `--call-b4` worked-before suppression as runtime logs, so B4 history survives restarts.

## How it decides

1. A Decode directed at your callsign (callback) takes priority: Reply if needed and stay until QSO Logged.
2. Otherwise, a Decode whose text is CQ or QRZ and whose call is in a queue matching the currently tuned band/mode (a `BAND/MODE` key, or wildcard `ANY`), heard on that same band/mode.
3. Armed is on, the radio is not already in a QSO with someone else, and the mode is not Fox/Hound.
4. If another queued station **above** this one (in the same band/mode queue) has also CQ'd within the last ~45 s, skip this decode and wait for the higher-priority station (reorder by dragging).
5. It echoes that decode back as a type-4 Reply, copying time, SNR, Δt, Δf, **mode marker**, message, and low-confidence exactly. The mode field is the Band Activity marker (`~` for FT8, `+` for FT4), not the string `FT8`.
6. Auto Seq runs the exchange. A type-5 QSO Logged, or N unanswered **TX turns** (callbacks exempt), clears that call and waits for the next queued CQ.
7. **Hunt rotation hardening:** if the active station stops calling or drifts away mid-CQ — nothing heard from it for `--silence-timeout` seconds (no CQ re-call, no answer to us; no advance while WSJT-X is transmitting, since FT8 is half-duplex — TX periods still span the silence clock, and the TX-turn watchdog dominates while transmitting) and no QSO has started — it is dropped, Tx is halted, and the next fresh queued CQ is called automatically. An active station that has answered us (or a callback) stays until QSO Logged.
8. Queued calls are highlighted in WSJT-X's Band Activity window (type 13). The queue list is written to `--state` after every change.

Control messages are sent to the source address/port of the last datagram from that WSJT-X instance, which is required by the protocol.

## TCI (Transceiver Control Interface) — optional radio path

In addition to the WSJT-X UDP path, the companion can drive a Flex radio
directly through AetherSDR's TCI server. The Rust `ft8-queue-engine` crate
(`ft8/`) includes an optional `tci` feature that adds a WebSocket TCI client:

```bash
cd ft8
cargo build --features tci
cargo run --release --features tci --bin ft8-tci -- --host 127.0.0.1 --port 50001 --mode FT8 --my-call K1ABC --arm
```

The TCI client connects to `ws://<host>:<port>` (AetherSDR defaults to port
50001), sends CAT commands (VFO frequency, DIGU modulation, PTT/trx, split,
drive), receives RX audio over binary WebSocket frames, and decodes FT8/FT4
on proper UTC slot boundaries using `Session::decode_window`. TX audio from
`Session::encode_message` can be sent on the next TX slot when armed.

**UDP and TCI can coexist:** `queue.py` keeps consuming WSJT-X UDP (Reply /
Halt / Highlight) while `ft8-tci` provides a separate TCI path for direct
Flex radio control via AetherSDR. Use whichever fits your setup, or both.

TX is gated behind an explicit `--arm` flag — no auto-keying without arming.
This is an attended operating aid; stay at the radio.

See [`ft8/README.md`](ft8/README.md) for the full `ft8-tci` CLI reference and
the implemented TCI command subset.

## What this is not

It will not change band or mode, will not press Enable Tx to call CQ, and will not call a station that is mid-QSO with someone else (WSJT-X only accepts Reply for CQ/QRZ, or, in JTDX, whatever **Accept UDP Reply Message** allows). It is not a replacement for [WSJT-Z](https://github.com/sq9fve/wsjt-z) Auto Call or for WSJT-X 3.0 **Wait and Call** (one DX Call, up to three tries). Those existing options are discussed in the research write-up that accompanies this skeleton.
