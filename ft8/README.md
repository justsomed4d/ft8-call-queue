# ft8-queue-engine

Rust FT8/FT4 **decoder + encoder** for ft8-call-queue.

A thin, safe wrapper around [`ft8-engine`](https://docs.rs/ft8-engine) 0.5
(session-based encoder/decoder with C FFI; FT8 + FT4; **GPL-3.0-only**).
See [`docs/FT8-RUST-REVIEW.md`](../docs/FT8-RUST-REVIEW.md) for the review
of W4HO's Vox Tenuis / Tegmen and `ibelinp/ft8`, and the licensing notes.

This crate is standalone; the Python `queue.py` is unchanged.

## Library

```rust
use ft8_queue_engine::{Mode, Session, NATIVE_SAMPLE_RATE};

let mut session = Session::new(Some("K1ABC"), 2); // my call + depth 1-3 (AP)
let window: Vec<f32> = vec![0.0; 15 * NATIVE_SAMPLE_RATE as usize]; // mono f32
for d in session.decode_window(&window, NATIVE_SAMPLE_RATE, /*utc_seconds*/ 0) {
    println!("{} dB {:+} s {:.1} Hz {}", d.snr_db, d.dt_seconds, d.freq_hz, d.message);
}

let audio = session.encode_message("CQ K1ABC FN42", 1500.0, NATIVE_SAMPLE_RATE)?;
// audio: mono f32, 0.5 s leading silence + GFSK FT8; pad into a 15 s slot
# Ok::<(), ft8_queue_engine::EncodeError>(())
```

- `Session::with_mode(None, 1, Mode::Ft4)` for FT4 (7.5 s slots).
- `Session::with_config(...)` for `SubtractionOrder`, pass depths, AP, …
- `Session::decode_stream(...)` splits a recording into slots.
- `ft8_queue_engine::encode_message(msg, freq, rate, mode)` free function.
- `ft8_queue_engine::wav::{read, parse, write_pcm16, write_pcm16_file}` —
  strict **mono** WAV (PCM 8/16/24/32 + float in; 16-bit PCM out).

## TCI (Transceiver Control Interface) — optional `tci` feature

The crate can optionally connect to a TCI server (e.g. AetherSDR on
`ws://127.0.0.1:50001`) over WebSocket, bridging CAT control and audio with
the FT8/FT4 session. Enable with:

```bash
cargo build --features tci
cargo run --release --features tci --bin ft8-tci -- --help
```

The `tci` feature adds `tokio`, `tokio-tungstenite`, and `futures` as
optional dependencies. The core crate remains dependency-light without it.

### `ft8-tci` CLI

```
ft8-tci [options]
  --host HOST        TCI server host (default: 127.0.0.1)
  --port PORT        TCI server port (default: 50001)
  --mode FT8|FT4     operating mode (default: FT8)
  --my-call CALL     your callsign; enables a-priori (AP) decoding
  --depth N          decode depth 1-3 (default: 2)
  --freq HZ          TX audio frequency / VFO dial freq (default: 1500)
  --vfo FREQ         set VFO dial frequency on connect (default: 14074000)
  --arm              enable TX arming (attended TX safety)
  --msg MESSAGE      encode a message for TX (requires --arm)
  -h, --help         show this help
```

Decodes print to stdout as `SNR_dB dt_s freq_Hz message [AP]`.
Stdin commands: `vfo <freq>`, `modulation <mode>`, `trx true|false`,
`arm`, `disarm`, `quit`.

### Implemented TCI commands (subset)

| Command | Wire format | Purpose |
|---------|-------------|---------|
| VFO freq | `vfo:0,0,<hz>;` | Set dial frequency |
| VFO query | `vfo:0,0;` | Query dial frequency |
| Modulation | `modulation:0,DIGU;` | Set mode (DIGU for FT8/FT4) |
| PTT/trx | `trx:0,true\|false;` | Key / unkey transmitter |
| Split | `split_enable:0,true\|false;` | Split operation |
| Drive | `drive:<level>;` | TX drive level (0.0–1.0) |
| Audio start | `audio_start:0;` | Start RX audio stream |
| Audio stop | `audio_stop:0;` | Stop RX audio stream |
| Sample rate | `audio_samplerate:<rate>;` | Set audio sample rate |

### Safety

TX is gated behind an explicit `arm` flag — no auto-keying without arming.
`--arm` must be passed (or `arm` typed at the stdin prompt) before any
transmit command is accepted. This is an **attended** operating aid; stay at
the radio.

## CLI

```bash
# encode a message to a WAV
cargo run --release --bin ft8-encode -- "CQ W4HO DN70" cq.wav --freq 1500

# decode a mono WAV (15 s FT8 slots; 12 kHz conventional but any rate works)
cargo run --release --bin ft8-decode -- cq.wav --my-call K1ABC --depth 3
```

Output lines: `SNR_dB dt_s freq_Hz message [AP]`; SNR in dB over 2500 Hz;
`[AP:CQ]`/`[AP:mycall]` mark a-priori decodes (WSJT-X-style metrics, simplified
layout). `ft8-encode` writes 16-bit PCM mono; it is GFSK-shaped, ramped, with
0.5 s leading silence. **Stay attended and start on a UTC slot boundary; see
the repo README rules of use.** This tool synthesizes audio; it does not key a
radio.

## Build & test

```bash
cargo test            # unit + WAV + end-to-end encode→WAV→decode roundtrips
cargo build --release
```

Needs a stable Rust toolchain (edition 2021). No C toolchain; `ft8-engine` is
pure Rust.

## License

GPL-3.0-only (matches `ft8-engine`). The Python code in the repo root is not
relicensed; combining it in one distributed work has GPL-3.0 implications.
Consider W4HO's MIT `vox-tenuis` or `ibelinp/ft8` backends if that matters.
