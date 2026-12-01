# FT8 decoding/encoding in Rust — review of W4HO's work and candidate libraries

This review accompanies issue #4 ("Add FT8 decoder and encoder with a Rust
library. Review the work from W4HO"). It records what was reviewed, what was
chosen for `ft8/`, and the licensing trade-offs.

## What W4HO (Whiskey Four Hotel Oscar, w4ho.com) ships

W4HO is an amateur-radio operator who writes FT8 tooling in Rust. As of his
**21 July 2026** releases (the issue links the Vox Tenuis anchor
`w4ho.com/#rel-vox-tenuis-2026-7-21`):

### Vox Tenuis — `vox-tenuis` 2026.7.21 (MIT, clean-room, pure Rust)

- **Not derived from any other implementation**: built only from the published
  protocol spec — Franke, Somerville & Taylor, *The FT4 and FT8 Communication
  Protocols*, QEX July/Aug 2020 — plus its public-domain companion archive
  (`ft4_ft8_protocols.tgz`, LDPC generator/parity matrices + field-encoding
  definitions). No WSJT-X, ft8_lib, or other implementation source consulted.
- **Encoder + decoder**. Message packing (77-bit payloads: standard/type-1/2,
  CQ, directed, grids, reports, RRR/RR73/73, `/P` `/R`, `CQ nnn`/`CQ ABCD`,
  Swaziland/Guinea work-arounds, nonstandard + compound calls with 22-bit
  hashing `<...>`, free text, telemetry; type 0.1/0.5 etc. identified), CRC-14,
  LDPC(174,91) sum-product belief propagation + OSD fallback, GFSK modulation
  (BT=2, h=1, T=160 ms, 20 ms ramps), multi-pass decode with signal
  subtraction, SNR in 2500 Hz (WSJT-X convention). FT4 in `ibelinp`, and
  W4HO's own notes say FT4 is verified end-to-end on synthesized waveforms;
  Vox Tenuis itself targets **FT8**.
- **Interoperable with WSJT-X**: every message Vox Tenuis transmits, WSJT-X
  decodes exactly; transmit 200–2950 Hz.
- **Session model**: `Session` keeps hashed-call history and an a-priori (AP)
  QSO-thread ledger; `advance`, `note_tx`, `note_dial`, `observe`; a cold
  session equals the certified parity pipeline. `Decoder::with_budget(1300ms)`
  anytime mode returns inside a wall-clock deadline (fits inside an FT8 slot);
  `decode_window`, streaming `Monitor`-style use; decode-side passband
  100–4000 Hz. **Zero `unsafe`, thread-safe.**
- **Claims, as stated by W4HO (not re-verified here)**: head-to-head vs a
  WSJT-X-derived reference on real off-air 20 m, 98.0% recall (99.8% at
  ≥ −10 dB SNR) plus ~1,649 extra CRC-valid decodes; **zero false decodes**
  over ~169k adversarial trials; CRC-14 gate; ~1.4 s/slot → ~3–8 ms/slot with
  the 2026-07-18 optimizations. Each decoder catches a few the other doesn't;
  W4HO suggests running both and keeping the union. SNR estimate not
  independently calibrated against a reference receiver (±few dB; ordering is
  right). Hashed callsigns render `<...>` until seen in full unless a
  `CallsignHash` source is supplied.
- **Packaging**: source-only — `vox-tenuis = { git = "https://w4ho.com/vox-tenuis.git" }`
  with `[net] git-fetch-with-cli = true` (git-over-HTTP "dumb" server) or a
  tarball; **not on crates.io**; MIT; CLI `vox-tenuis`; deps `rustfft`,
  `libm`, `hound`; edition 2024. We cloned and built it successfully here.
- Field Day message decoding + multi-signal subtraction for three-way pileups
  (2026-07-21 release notes).

### Tegmen 2026.7.21 (GPL-3.0, C + Rust, wraps WSJT-X 3.0.1 GA)

- A **C and Rust library wrapper around WSJT-X's own FT8 encoder and
  decoder** — delegate encode/decode to stock WSJT-X. Can encode a message
  and decode the generated `.wav`.
- **Not clean-room**, and **GPL-3.0** because WSJT-X is GPL-3.0; same license
  family as `ft8-engine`.
- Opt-in additions (2026-07-21): selectable decode depth, a-priori hints,
  cross-cycle memory, targeted QSO-partner search, streaming
  early/mid/final stages, cursor re-decode, scan-band limits, selectable
  transmit tone; existing APIs unchanged. Tarball; not on crates.io.
- Since this project already **runs WSJT-X and consumes its UDP output**, a
  Tegmen-style in-process WSJT-X call is redundant for us; it matters for
  embedders who want WSJT-X fidelity without a separate process.

### Statio (not a library)

W4HO's FT8 terminal UI built on Vox Tenuis; noted for completeness.

### ibelinp/ft8 — `ft8` 0.1.0 (MIT, pure Rust, not W4HO's own work)

The issue lists `https://github.com/ibelinp/ft8`. It is a **port of ft8_lib
(Kārlis Goba, MIT) to Rust** by *ibelinp*, which W4HO reviews alongside his
own work; `LICENSE-ft8_lib` must travel with copies.

- **FT8 + FT4**; one dependency (`rustfft`); builds on `wasm32`; **MIT**.
- Decode: `ft8::decode(&audio, sample_rate) -> Vec<Decode>` (15 s / slot,
  12 kHz mono), or streaming `Monitor::process(chunk)` + `decode_all(...)`;
  SNR dB/2500 Hz; `CallsignHash` trait to plug a hash source; hashed calls
  `<...>`; contest/nonstandard types are identified but rendered `<contest>`.
- Encode: `Message::encode_std("CQ","K1ABC","FN42")`, `modulate(&msg.payload,
  Protocol::Ft8, f0, sample_rate)` (also `Protocol::Ft4`; GFSK-shaped, **not**
  hard-switched FSK; ramped edges; ~12.64 s; ~80 dB less out-of-band energy
  than naive FSK).
- Known-not-yet: contest/nonstandard packing (types 0.1–0.4, 0.6, 3, 4, 5)
  render as `<contest>`; SNR "good to a few dB"; no hashed-call table kept
  by default.
- **Not on crates.io**; `publish = true`, so a `git` dependency is required.
  We cloned and built it successfully here.

## The named library in the issue: `ft8-engine` 0.5.0 (GPL-3.0-only)

Issue #4 explicitly links `https://lib.rs/crates/ft8-engine` and
`https://docs.rs/ft8-engine/latest/ft8_engine/`. On crates.io it is
**`ft8-engine` 0.5.0**, by Brian Bodiya (KC1WIH), repo
`github.com/bodiya/wsjtr`, **license GPL-3.0-only**, keywords
`ffi ham-radio ft8 ft4 wsjt-x`, 16 KB, published 2026-03-28.

- Description: *"C FFI bindings for the FT8 decoder engine."*
- **Pure-Rust build** (no C/Fortran toolchain needed; we built it from source
  successfully). Deps: `ft8core` 0.5.0 + `jt9r` 0.5.0 (same author, same
  repo, **both GPL-3.0-only**).
- `ft8core`: FT8/FT4 message packing (`pack77`, `unpack77`, callsign
  `call_hash`, contest types), CRC-14 (`crc14`), LDPC(174,91)
  (`ldpc_encode`, belief-propagation `bp_decode`, **OSD**
  `decode_bp_then_osd`, `osd_decode`), symbol mapping + Costas insertion,
  `Mode::Ft8/Ft4`, `Ft8Error`. The LDPC matrices originate in WSJT-X
  (`ldpc_174_91_c_reordered_parity.f90`, `bpdecode174.f90`) as published
  protocol parameters. **Not clean-room** (repo name `wsjtr` = WSJT-X Rust).
- **Message packing currently never returns `Err`, but *can panic*:
  `pack77` tries type-4, CQ/DE/QRZ, Field Day, standard, RTTY-RU, EU-VHF,
  then **falls back to `pack_free_text`** (13-char truncated free text);
  `Ft8Error` is defined but not yet constructed. **`pack_free_text`
  truncates on a *byte* boundary (`String::truncate(13)`) after
  `to_ascii_uppercase()`, which does NOT strip non-ASCII — valid UTF-8 like
  `"😀😀😀😀"` (16 B) or `"AAAAAAAAAAAA\u{00E9}"` (14 B) panics
  `is_char_boundary`.** (Verified.) The C FFI `ft8_encode` would return
  `-1` only for null/invalid-UTF-8 (its own `catch` does not stop the
  `pack77` panic). `pack_free_text` allowed chars are the FT8 set
  (` 0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ+-./?`, 42); unknown chars →
  space; message uppercased + trimmed; over-long truncated to 13.
  **Callers needing round-trip fidelity must validate.** Verified ASCII
  case: `"THIS IS DEFINITELY WAY TOO LONG…"` → `THIS IS DEFIN`.
  **Our `ft8-queue-engine` wrapper fixes this**: it strips non-ASCII before
  calling, validates `sample_rate>0`/finite `freq_hz`, wraps the call in
  `std::panic::catch_unwind`, and converts any upstream panic to
  `EncodeError`; `#![forbid(unsafe_code)]`. `Ok` still ≠ faithful
  round-trip. `Session::decode_window` returns empty on `sample_rate==0`
  (upstream would divide-by-zero).
- `jt9r`: FT8/FT4 decoder (`Decoder`, `DecoderParams`, `decode_multipass`,
  `decode_candidate*`, `SyncDetector`, `CandidateFinder`, `SubtractionOrder`
  (DecodeOrder/SnrDesc/SnrAsc/FreqAsc/Random), `Ft8Subtractor`,
  `Ft4Subtractor`, **A7 cross-sequence** `SequenceHistory`, **AP** mycall
  bits, `SubtractionOrder`, resampling `resample_to_12k`, `StreamingResampler`,
  WAV reading `read_wav_mono_f32`, waveform generation `generate_ft8_audio`,
  `generate_ft4_audio`, `gen_ft8wave`, `gen_ft4wave`, SNR `compute_spectrum_
  baseline_db`); also ships a CLI. `jt9r` name nods to WSJT-X's `jt9`.
- `Ft8Session` (from `ft8-engine`): **session-based** API managing
  callsign hashes (`Arc<Mutex<CallHash>>`, so hashed calls resolve once
  heard), `SequenceHistory`, `DecoderParams`, multi-pass + subtraction,
  `Mode`, `dt_offset` (0.5 slot start; 1.0 with pre-window audio).
  `Ft8Session::new(my_call, depth)`, `with_mode`, `with_config`,
  `with_config_and_dt_offset`, `with_full_config`, `decode_window(audio,
  sample_rate, utc_seconds) -> Vec<Decode>`, `encode_message(message, freq,
  sample_rate)`. `decode_window` **resamples to 12 kHz internally**; FT8 slot
  15 s, FT4 7.5 s; `Sequence::from_utc_with_mode` for even/odd slots.
- **C FFI** (`#[no_mangle] extern "C"`, `#[repr(C)] FfiDecode`):

  ```
  ft8_session_create(my_call, depth) -> *mut Ft8Session         // my_call nullable
  ft8_session_create_with_mode(my_call, depth, mode) -> *mut Ft8Session // mode 0=FT8 1=FT4
  ft8_session_destroy(session)
  ft8_decode(session, audio, audio_len, sample_rate, utc_seconds, out_decodes, max_decodes) -> usize
  ft8_encode(message, freq_hz, sample_rate, out_audio, max_samples) -> i32            // -1 on error
  ft8_encode_with_mode(message, freq_hz, sample_rate, mode, out_audio, max_samples) -> i32
  ```

  `FfiDecode { snr: i32, dt: f32, freq: f32, message: [u8;64], message_len: u32, ap_type: u8 }`
  (message NUL-terminated, truncated to 63; `ap_type` 0 regular / 1 CQ AP /
  2 mycall AP). Encoded audio is `f32`, **0.5 s leading silence + signal**:
  FT8 `6000 + 151680 = 157680` samples @12 kHz; FT4 `6000 + 61632 = 67632`.
  GFSK + raised-cosine envelope. The FFI layer targets JNI, **Python
  ctypes**, or any FFI. **Note:** the docs.rs *crate index* lists names +
  one-line descriptions only; read the per-function page or the published
  source for exact signatures (`ft8_session_create(my_call, depth)`).
- `Mode` re-exported from `ft8core`; `SubtractionOrder` re-exported.
- Correctness in its own test suite (we ran `cargo test`): FFI lifecycle,
  FFI encode lengths @12 kHz/@48 kHz, invalid-message safety, null safety,
  **FFI roundtrip** (`CQ K1ABC FN42` encode→decode), FT8/FT4 session
  roundtrips, multipass roundtrip. **We have not independently re-run its
  accuracy against a WSJT-X reference corpus.**

### Comparison

| | `ft8-engine` 0.5.0 | W4HO Vox Tenuis 2026.7.21 | `ibelinp/ft8` 0.1.0 | W4HO Tegmen 2026.7.21 |
|---|---|---|---|---|
| Author | Brian Bodiya (KC1WIH) | **W4HO** | ibelinp | **W4HO** |
| Core | Rust port, **WSJT-X-derived** (`wsjtr`) | **clean-room** from QEX spec | Rust port of **ft8_lib** (MIT) | **wraps stock WSJT-X 3.0.1** |
| License | **GPL-3.0-only** | **MIT** | **MIT** (+ `LICENSE-ft8_lib`) | **GPL-3.0** |
| Modes | FT8 + FT4 | FT8 | FT8 + FT4 | FT8 (+FT4 paths) |
| Encode | yes (GFSK, FT8+FT4) | yes (GFSK, FT8) | yes (GFSK, FT8+FT4) | yes (WSJT-X encoder) |
| Decode | full pipeline, OSD, AP, A7, subtraction, SNR | full pipeline, OSD, AP, subtraction, **time-budget**, **zero unsafe**, thread-safe | full pipeline, BP + six-flipped-bit recovery, streaming `Monitor`, SNR | stock WSJT-X quality + W4HO extras |
| Packaging | **crates.io `ft8-engine`** | git/tarball (dumb HTTP) or vendored | git (`publish`, not on crates.io) | tarball |
| Session | `Ft8Session`, hashes, cross-slot | `Session`, hashes, AP ledger | `Monitor`, `CallsignHash` | WSJT-X cross-cycle memory |
| C FFI | **yes** | no (pure Rust) | no | **yes (C)** + Rust |
| Build here | OK | OK | OK | not attempted (GPL WSJT-X tree) |

## What was chosen for `ft8/`, and why

**Backend: `ft8-engine` 0.5.0**, because issue #4 names it explicitly, it is
published on crates.io (no dumb-HTTP or vendoring dance), it is pure-Rust to
build, it offers **both** encoder and decoder, FT8 + FT4, session state,
a-priori decoding, multi-pass subtraction, and a C FFI, and its own test
suite passes here. We wrap it in a thin safe crate `ft8-queue-engine`
(`ft8/`) — `Session`, `Decode`, `Mode`, `SubtractionOrder`, `EncodeError` —
so the backend can be swapped without touching callers.

**Honest trade-off / my view (given once, per project norms):** `ft8-engine`
is **GPL-3.0-only** and **not clean-room** (WSJT-X-derived; WSJT-X itself is
GPL-3.0). W4HO's **Vox Tenuis is MIT + clean-room** with competitive-or-better
measured results, and **`ibelinp/ft8` is MIT**; both would keep this
project's licensing options open. If GPL-3.0 for a combined work is a problem,
prefer Vox Tenuis (`Session`/`Decoder::with_budget` + `modulate` map cleanly
onto our `Session::decode_window`/`encode_message`) or `ibelinp/ft8`
(`decode`/`Monitor` + `modulate`), and swap the `ft8-engine` dependency
behind this crate's API. We proceed with `ft8-engine` because it is the
library named in the issue.

**Licensing note for this repo:** the new `ft8/` crate is **GPL-3.0-only** to
match `ft8-engine`. The Python `queue.py`/`udp_fanout.py` are separate
processes and are **not** relicensed; but a *combined distributed work* that
links this Rust library would carry GPL-3.0 obligations, and **this
repository currently has no top-level LICENSE**. Deciding the repo license is
the maintainer's call; the MIT-licensed backends above are the alternative.

**Safe wrapper / no panic:** `ft8-queue-engine` has
`#![forbid(unsafe_code)]`, contains no `unsafe`, sanitizes non-ASCII,
validates args, guards `sample_rate==0`, and `catch_unwind`s upstream
packing; `decode_window` returns empty on `sample_rate==0`; `depth`
clamped `1..=3` (CLI rejects out-of-range; `with_config` passthrough).
**FT4 `decode_stream`:** slot UTC start is computed in seconds and
**rounded to nearest integer** (not truncated); verified vs
`jt9r::Sequence::from_utc_with_mode` `((utc*2)/15)%2` for FT4 (`7.5 s`
slots → correct even/odd for A7). **Output format:** `SNR_dB dt_s
freq_Hz message [AP]`; SNR dB/2500 Hz; `[AP:CQ]`/`[AP:mycall]`.

**CLIs added:** `ft8-decode` (WAV → messages; FT8/FT4, `--my-call` AP,
`--depth`, `--utc-seconds`, `--freq-min/max`; splits into slots, pads tail;
strict mono WAV validation) and `ft8-encode` (message → 16-bit PCM WAV;
`--mode`, `--freq`, `--rate`). We wrote a small strict WAV reader/writer
(PCM 8/16/24/32 + float32/64, **mono-only**, word-aligned pad/unknown
chunks skipped, `WAVE_FORMAT_EXTENSIBLE`, **truncated chunk / oversized
chunk size / trailing partial sample rejected**; float samples not
NaN-sanitized; 16-bit PCM out) rather than pull in `hound`, though
`jt9r::read_wav_mono_f32` exists. Output `SNR_dB dt_s freq_Hz message
[AP]`; SNR dB/2500 Hz; `[AP:CQ]`/`[AP:mycall]`.

**Verification performed here (synthetic, not off-air):** all tests above;
plus **cross-implementation interop** with the independently-developed
clean-room W4HO Vox Tenuis decoder/encoder — `ft8-encode` output decodes in
`vox-tenuis decode` (`CQ W4HO DN70`, 1500 Hz, +0.01 s) and `vox-tenuis
encode` output decodes in `ft8-decode` (`K1ABC W9XYZ EN61`, 1500 Hz, −0.0 s,
83 dB). `queue.py --self-test` still passes. We did **not** run `ft8-engine`
against a real off-air WSJT-X corpus here (none available offline).

**Not claimed:** no independent off-air corpus scoring; no FFI binding wired
into `queue.py`; no change to queue behavior. `queue.py` still consumes
WSJT-X UDP. A natural follow-up is feeding `ft8-decode` output into the same
`CQ`/`DIRECTED` matching in `queue.py`, or using `ft8-encode` output for
testing, or exposing `ft8-engine`'s C FFI to Python `ctypes`.

## Sources reviewed

- Issue #4; `https://lib.rs/crates/ft8-engine`; `https://docs.rs/ft8-engine/latest/ft8_engine/`
- crates.io API for `ft8-engine`, `ft8core`, `jt9r`, `ft8`, `vox-tenuis`
- `github.com/bodiya/wsjtr` (cloned; `crates/ft8core`, `crates/jt9r`, `crates/ft8-engine` sources + tests)
- `github.com/ibelinp/ft8` (cloned; README, Cargo.toml, `src/`)
- W4HO site `https://w4ho.com` (+ `#rel-vox-tenuis-2026-7-21`, `#rel-tegmen-2026-7-21`)
- `https://w4ho.com/vox-tenuis.git` (cloned; README, Cargo.toml, `src/`, `proto`, `modulate`, `decode`, `pack`, tests)
- W4HO `@W4HO_` links; `tegmen.tar.gz` / `vox-tenuis.tar.gz` listed
- `git clone https://w4ho.com/vox-tenuis.git` with `[net] git-fetch-with-cli = true`
- `github.com/kgoba/ft8_lib` (MIT; upstream of `ibelinp/ft8`); LDPC tables note re WSJT-X protocol parameters
- `github.com/sq9fve/wsjt-z`, WSJT-X 3.0 docs (repo already targets WSJT-X schema-3 UDP)
