# FT8 Call Queue — Orientation / Handoff Notes

Living document for future coding sessions. Purpose: get any agent (possibly a
different model provider or session) productive quickly in this repo.

## Project purpose

Attended FT8 call-queue companion for **WSJT-X / JTDX / WS – Digital Mode Suite**
that aids FT8 ops by auto-**Reply**ing (WSJT-X UDP type 4) to stations that are
queued and heard calling CQ / QRZ.

- Repo: `/home/trave/Documents/ft8-call-queue`
- Owner: trave

## Current capabilities (as of 2026-11-30 session)

- **Per-band / per-mode queues (state v5):** one ordered wanted list per `(BAND, MODE)` key (`20M/FT8`, `40M/FT8`, `20M/FT4`, …) instead of a single global queue; `ANY` wildcard component + `ANY/ANY` wildcard queue applies on every band/mode; legacy v4 single-queue state migrates into `ANY/ANY`; canon band (`20m`→`20M`, out-of-band→ANY) + canon mode (`~`→FT8, `+`→FT4, `:`→FST4/Q65; unknown passthrough; non-string coerced). Queued calls only auto-Reply when the CQ is heard on the matching currently-tuned band/mode. add / del / up / down / reorder / clear take optional `band`/`mode`, notes, attempt counts; keyed ops require both-or-neither, partial keys rejected; `clear`/`remove` partial rejected; removal drops call from every queue; active only cleared when its own key is removed.
- Recent CQs: dedupe per callsign, age, SNR, Δt/Δf, mode marker, message, DXCC label from Big CTY `cty.dat`, TTL (`--cq-ttl`, default 600 s, 0 = never), logged-today suppression.
- Auto-Reply (type 4) when a queued station is decoded calling CQ/QRZ; levers for CQ directives (DX, POTA, …) with weights that outrank the callsign queue.
- Callback mode: station calls us → pick up and stay until QSO Logged (TX-turn timeout exempt).
- TX-turn watchdog (1/3/5) → Halt Tx; Skip current; Halt Tx + disarm.
- **Hunt rotation hardening (issue #2):** silence watchdog auto-advances when the active station stops calling or drifts away mid-CQ. Tracks `active_last_heard` (wall clock; refreshed by CQ re-call from active or a message directed at us; applied only while `not heard_reply`); if nothing is heard for `silence_timeout` s (`--silence-timeout`, stdin `silence-timeout`, `/api/silence-timeout`, UI "Silence"; default 90, `0` = off), `check_active_silence()` drops active + Halt Tx + `_try_next_queued_cq()`, exactly like TX-timeout. Runs from `on_status`, `on_decode`, and UDP idle ticks. No advance while `transmitting` (half-duplex; TX time spans the silence clock, TX-turn watchdog dominates when transmitting); `heard_reply` / callback exempt (stay until QSO Logged); complements the TX-turn watchdog, which only counts our TX→RX edges and would otherwise stick when WSJT-X drops Enable Tx / active stops calling.
- Worked-before set keyed `(call, band, mode)`; persisted to queue state file (version 4: `worked` + `worked_days`) — cross-restart persistence added 2026-11-30; **ADIF load added 2026-12-01** with once-per-UTC-day-per-band dedupe via `worked_days` key `(call, band, YYYY-MM-DD)`; `--call-b4` allows re-calling today.
- **Band / mode watch (added 2026-11-30):** `--bands` (e.g. `20m,40m`) and `--modes` (e.g. `FT8,FT4`) gate auto-Reply and callbacks; default = all.
- **Terminal UI (TUI, added 2026-12-01):** `python3 queue.py --tui` runs a stdlib-`curses` full-screen UI (`tui.py`) on the same `CallQueue`, instead of stdin loop + web UI; no HTTP server. `--tui` silences `q.event` stdout (sets `q.echo=False`); events still go to `q.log`. Shared `apply_command(q, line) -> (message|None, quit)` powers both the stdin loop and TUI `:` command line. Pure `tui.render_lines(snap, width, height, TUIState)` is unit-tested in `queue.py --self-test`.
- **ADIF worked-before (added 2026-12-01):** `--adif PATH` or auto-detect `*.adif`; `mark_worked()` enforces once-per-UTC-day-per-band; `parse_adif_records()` splits on `<EOR>`, fields `<TAG:LEN>VALUE`.

## Architecture

- `queue.py` (~2900 lines, stdlib only) — protocol + state machine + HTTP UI + stdin loop + `apply_command`.
- `tui.py` (stdlib `curses`, no third-party) — terminal UI for `--tui`; pure `render_lines()` + curses loop `run_tui()`.
- `udp_fanout.py` — unicast fan-out for Linux/CachyOS multicast-loopback-broken setups; WSJT-X → 127.0.0.1:2237 → consumers :2238 (GridTracker) + :2239 (queue); Replies relayed back to WSJT-X source.
- `run.sh` / `run-fg.sh` / `fix-wsjtx-udp-lo.sh` / `cr-alert.example.sh` — launch helpers and GridTracker alert hook example.
- `README.md` — user docs; also rendered into the Web UI help panel via `readme_to_help_html()`.
- `ft8/` — **standalone Rust FT8/FT4 decoder + encoder** (`ft8-queue-engine`, GPL-3.0-only), wrapping `ft8-engine` 0.5; CLIs `ft8-decode` / `ft8-encode`; strict mono WAV; session `Mode::Ft8/Ft4`; **not wired into `queue.py`**. Review: `docs/FT8-RUST-REVIEW.md`. Build/test: `cd ft8 && cargo test`. Rust toolchain not needed for the Python tool.

### WSJT-X UDP protocol (schema 3, Qt_5_4 QDataStream, big-endian)

- MAGIC = `0xADBCCBDA`, SCHEMA = 3.
- Types: HEARTBEAT 0, STATUS 1, DECODE 2, CLEAR 3, REPLY 4, QSO_LOGGED 5, CLOSE 6, REPLAY 7, HALT_TX 8, FREE_TEXT 9, HIGHLIGHT_CALLSIGN 13. Do not renumber.
- Reply (4) field order: time (u32 ms since midnight), snr (i32), dt (f64), df (u32), mode (utf8), message (utf8), low_confidence (bool), modifiers (u8).
- Mode must be a Band Activity marker: `~`=FT8, `+`=FT4, `#`=JT65, `@`=JT9, `:`=FST4/Q65, `&`=MSK144. Sending `"FT8"` is silently ignored by WSJT-X.
- Reply modifiers: MOD_NONE 0, MOD_SHIFT 2, MOD_CTRL 4, MOD_ALT 8.
- Status fields used: dial_freq (u64), mode, dx_call, report, tx_mode, tx_enabled, transmitting, decoding, rx_df, tx_df, de_call, de_grid, dx_grid, tx_watchdog, sub_mode, fast_mode, special_op (u8), optional freq_tol / tr_period / config_name / tx_message (4-byte length-prefixed utf8 each, if remaining).
- Special ops: 0 NONE, 1 NA VHF, 2 EU VHF, 3 FIELD DAY, 4 RTTY RU, 5 WW DIGI, 6 FOX, 7 HOUND, 8 ARRL DIGI — Fox/Hound excluded from auto-Reply.
- QSO Logged (5): QDateTime skip (u64 jd, u32 ms, u8 spec, i32 offset if 2 / tz if 3), dx_call, dx_grid, tx_freq (u64), mode, report_sent, report_rcvd.
- Control messages go to source addr/port of last datagram from WSJT-X instance (`q.peer`).

### Key design decisions / gotchas

- All queue mutations happen under `q.lock`; UDP loop thread + HTTP thread share the queue.
- `_busy_locked()`: transmitting, or tx_enabled && dx_call set (QSO in progress) → skip auto-Reply.
- `_skip_ignore_dx` / `_skip_ignore_until`: after Skip/timeout, ignore leftover DX busy for ~45 s.
- Priority: lever score = 1,000,000 + weight; queue score = 100,000 − list index **within the matching per-band/mode queue**; fresh window `PRIORITY_FRESH_S = 45` s for "higher priority CQ within window". Queue key = `(canon band, canon mode)`, `ANY` wildcard component; `_current_key_locked()` = currently tuned band + mode; `key_matches(stored, current)`.
- Callback detection: `DIRECTED_RE` on message `TOCALL FROMCALL ...`; callback if tocall == WSJT-X de_call and fromcall != de (i.e., they're calling us).
- Web UI: ThreadingHTTPServer on `--http` (default 127.0.0.1:8765); endpoints under `/api/...`; README rendered to HTML for help panel.
- Stdin commands: add/del/rm/remove/up/down/clear/lever/unlever/arm/disarm/halt/skip/tx-turns/cq-ttl/status/quit. Queue ops take `--band B --mode M`.
- Worked-before day-dedupe: `mark_worked(call, band, mode, day)` keys on `(CALL, BAND, YYYY-MM-DD)` stored in `worked_days`; runtime (type-5) marks use current UTC day, ADIF marks use the record's QSO date. B4 check uses `_was_worked_today()`.
- **Gotcha:** `q.lock` is a plain `threading.Lock` (NOT reentrant) — never call another `q.*` method that acquires the lock while holding it (e.g. don't call `_try_next_queued_cq()` inside `with q.lock:` in tests). This caused a self-test deadlock on 2026-12-01.

### Operational gotchas (CachyOS / Linux)

- WSJT-X Settings → Reporting: Accept UDP requests on; UDP Server multicast 224.0.0.73:2237 or unicast 127.0.0.1:2237; Outgoing interfaces often needs a real NIC (no `lo` row); saving Settings can write `UDPInterface=@Invalid()`.
- Multicast via NIC may not loop back to local listeners on Linux — unicast fan-out is the reliable path.
- GridTracker2 must receive on the same port; fanout relays Replies back to real WSJT-X source.

### Testing

- `python3 queue.py --self-test` — pack/unpack checks, queue logic, levers, callbacks, skip, state persistence, watch, worked set, ADIF parsing/loading. Must pass before any protocol change is accepted.
- `python3 -m py_compile queue.py udp_fanout.py`.
- `cd ft8 && cargo test` — Rust `ft8-queue-engine`: unit + WAV + encode→WAV→decode roundtrips (FT8 + FT4, noise). And `cargo build --release`.

## Roadmap / known gaps (expansion ideas)

1. ~~Per-band queues / band-scoped hunting (e.g. one queue per band).~~ — **DONE**: one queue per `(band, mode)` key (state v5), `ANY/ANY` wildcard, legacy v4 migration; UI per-band sections; `band`/`mode` on add/remove/move/reorder/clear (stdin `--band/--mode`, HTTP `band`/`mode`, `DELETE /api/queue/<call>?band&mode`).
2. ~~ADIF worked-before import from WSJT-X log dir (`--adif PATH`).~~ — **DONE (2026-12-01)**.
3. FreeText (type 9) and REPLAY (type 7) handling.
4. Wanted-list management UI beyond GridTracker alerts.
5. SNR / confidence thresholds for auto-Reply; ~~hunt rotation hardening — **DONE (issue #2)**: silence watchdog auto-advances when active stops calling / drifts away mid-CQ~~; remaining: SNR/confidence-weighted rotation.
6. ~~Band / mode watch — **DONE (2026-11-30)**: `--bands`, `--modes`; persisted worked set (state v4).~~
7. ~~Standalone Rust FT8/FT4 decoder + encoder (`ft8/`, `ft8-queue-engine`, issue #4)~~ — **DONE**; possible follow-ups: feed `ft8-decode` into `queue.py` `CQ`/`DIRECTED` matching; expose `ft8-engine` C FFI to Python `ctypes`; A/B against W4HO Vox Tenuis (MIT).
8. **TCI implementation (issue #10):** optional `tci` feature in `ft8-queue-engine` (`ft8/src/tci.rs`) adding a WebSocket TCI client for AetherSDR (`ws://127.0.0.1:50001`, protocol 2.1). Implements a CAT + audio subset: VFO freq, modulation (DIGU/USB), PTT/trx, split, drive, audio start/stop, sample rate. RX audio fed to `Session::decode_window` on FT8/FT4 UTC slot boundaries; TX audio from `Session::encode_message` gated behind explicit `--arm`. CLI: `ft8-tci`. UDP (WSJT-X via `queue.py`) and TCI paths coexist. Build with `cargo build --features tci`.
