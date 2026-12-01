//! ft8-queue-engine — a small, safe Rust wrapper around the
//! [`ft8-engine`](https://docs.rs/ft8-engine) FT8/FT4 encoder + decoder.
//!
//! This crate adds nothing radio-specific of its own; it presents a tidy
//! session API for the ft8-call-queue project:
//!
//! * [`Session::decode_window`] decodes one slot of audio (15 s FT8 / 7.5 s
//!   FT4) into a list of [`Decode`]s.
//! * [`Session::decode_stream`] splits a whole recording into slots.
//! * [`Session::encode_message`] / [`encode_message`] synthesize a
//!   GFSK-modulated FT8/FT4 waveform for a message.
//!
//! `ft8-engine` itself is **GPL-3.0-only**; this wrapper is GPL-3.0-only to
//! match. See `docs/FT8-RUST-REVIEW.md` in the repository root for a review
//! of the available Rust FT8 libraries and the licensing trade-offs.

use std::fmt;

pub mod wav;

pub use ft8_engine::{Mode, SubtractionOrder};

/// Nominal sample rate used internally by the engine; other rates are
/// resampled. 12 kHz mono is the conventional FT8 audio rate.
pub const NATIVE_SAMPLE_RATE: u32 = 12_000;

/// One decoded message.
#[derive(Debug, Clone, PartialEq)]
pub struct Decode {
    /// Estimated signal-to-noise ratio in dB (2500 Hz reference bandwidth).
    pub snr_db: i32,
    /// Time offset of the decode from the nominal slot start, in seconds.
    pub dt_seconds: f32,
    /// Audio frequency of tone 0 (signal base frequency), in Hz.
    pub freq_hz: f32,
    /// The FT8/FT4 message text (e.g. `CQ K1ABC FN42`).
    pub message: String,
    /// A-priori decode marker: `0` = ordinary parity decode, `1` = CQ AP,
    /// `2` = my-call AP. Keep `0` output separate when counting, as WSJT-X
    /// does; AP decodes are a distinct class.
    pub ap_type: u8,
}

impl fmt::Display for Decode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "{:4} dB  {:+5.1} s  {:7.1} Hz  {}{}",
            self.snr_db,
            self.dt_seconds,
            self.freq_hz,
            self.message,
            match self.ap_type {
                0 => String::new(),
                1 => "  [AP:CQ]".to_string(),
                2 => "  [AP:mycall]".to_string(),
                n => format!("  [AP:{n}]"),
            }
        )
    }
}

/// Error returned when a message cannot be encoded.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EncodeError {
    /// The message could not be packed into an FT8/FT4 payload
    /// (unknown callsign form, message too long, unsupported type, …).
    Message(String),
}

impl fmt::Display for EncodeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            EncodeError::Message(m) => write!(f, "cannot encode message: {m}"),
        }
    }
}

impl std::error::Error for EncodeError {}

/// A decoding session.
///
/// Cheap to hold for the life of an operating session: it keeps callsign
/// hashes (so hashed callsigns resolve once heard) and cross-slot history.
pub struct Session {
    inner: ft8_engine::Ft8Session,
    mode: Mode,
}

impl Session {
    /// New FT8 session. `my_call`, if given, enables a-priori (AP) decoding
    /// for your own callsign. `depth` is decode depth 1–3 (3 tries hardest).
    pub fn new(my_call: Option<&str>, depth: u8) -> Self {
        Self::with_mode(my_call, depth, Mode::Ft8)
    }

    /// New session for a specific mode (`Mode::Ft8` or `Mode::Ft4`).
    pub fn with_mode(my_call: Option<&str>, depth: u8, mode: Mode) -> Self {
        Self {
            inner: ft8_engine::Ft8Session::with_mode(my_call, depth, mode),
            mode,
        }
    }

    /// Full control, mirroring `ft8_engine::Ft8Session::with_config`.
    ///
    /// * `pass_depths` — depth per decode pass, e.g. `&[1, 3]`.
    /// * `max_candidates` — sync candidates per pass (e.g. 200).
    /// * `max_decodes` — decoded messages per pass (e.g. 50).
    /// * `enable_ap` — enable a-priori decoding using `my_call`.
    /// * `subtraction_order` — order of signal subtraction between passes.
    /// * `no_early_exit` — run all passes even if a pass finds nothing new.
    #[allow(clippy::too_many_arguments)]
    pub fn with_config(
        my_call: Option<&str>,
        pass_depths: &[u8],
        max_candidates: usize,
        max_decodes: usize,
        enable_ap: bool,
        subtraction_order: SubtractionOrder,
        no_early_exit: bool,
        mode: Mode,
    ) -> Self {
        Self {
            inner: ft8_engine::Ft8Session::with_config(
                my_call,
                pass_depths,
                max_candidates,
                max_decodes,
                enable_ap,
                subtraction_order,
                no_early_exit,
                mode,
            ),
            mode,
        }
    }

    /// The session's mode.
    pub fn mode(&self) -> Mode {
        self.mode
    }

    /// Slot period in seconds for this mode (15.0 FT8 / 7.5 FT4).
    pub fn period_seconds(&self) -> f32 {
        self.mode.period_seconds()
    }

    /// Decode one slot of mono `f32` audio.
    ///
    /// * `audio` — samples in `-1.0..=1.0`; any `sample_rate` (resampled to
    ///   12 kHz internally). Silence/short buffers yield no decodes.
    /// * `sample_rate` — samples per second of `audio`.
    /// * `utc_seconds` — seconds since midnight UTC at the start of the
    ///   slot; used for even/odd sequence tracking and cross-slot history.
    pub fn decode_window(
        &mut self,
        audio: &[f32],
        sample_rate: u32,
        utc_seconds: u32,
    ) -> Vec<Decode> {
        self.inner
            .decode_window(audio, sample_rate, utc_seconds)
            .into_iter()
            .map(|d| Decode {
                snr_db: d.snr,
                dt_seconds: d.dt,
                freq_hz: d.freq,
                message: d.message,
                ap_type: d.ap_type,
            })
            .collect()
    }

    /// Decode a whole recording, splitting it into consecutive slots.
    ///
    /// `utc_seconds` is the UTC time at `audio[0]`; each slot advances it by
    /// [`Session::period_seconds`]. A short final slot is zero-padded. The
    /// returned list concatenates every slot's decodes in time order.
    pub fn decode_stream(
        &mut self,
        audio: &[f32],
        sample_rate: u32,
        utc_seconds: u32,
    ) -> Vec<Decode> {
        if sample_rate == 0 || audio.is_empty() {
            return Vec::new();
        }
        let period = self.period_seconds();
        let slot_len = (period * sample_rate as f32).round() as usize;
        let mut out = Vec::new();
        let mut slot_index = 0u32;
        let mut start = 0usize;
        while start < audio.len() {
            let end = (start + slot_len).min(audio.len());
            let mut slot = audio[start..end].to_vec();
            slot.resize(slot_len, 0.0);
            let utc = utc_seconds.saturating_add((slot_index as f32 * period) as u32);
            out.extend(self.decode_window(&slot, sample_rate, utc));
            slot_index += 1;
            start += slot_len;
        }
        out
    }

    /// Encode `message` to mono `f32` audio for transmitting.
    ///
    /// The output is GFSK-shaped FT8/FT4 at audio offset `freq_hz` (tone-0
    /// frequency, WSJT-X convention) and `sample_rate`, with ramped envelope
    /// edges; it includes a leading 0.5 s of silence (nominal slot start)
    /// before the signal. Returns [`EncodeError`] if the message cannot be
    /// packed. **Note:** `ft8-engine`'s `pack77` currently *falls back to
    /// 13-char free text* for unrecognized/over-long messages rather than
    /// erroring (its `Ft8Error` is not yet constructed), so `Ok` does not
    /// guarantee round-trip fidelity — validate messages yourself if that
    /// matters.
    pub fn encode_message(
        &self,
        message: &str,
        freq_hz: f32,
        sample_rate: u32,
    ) -> Result<Vec<f32>, EncodeError> {
        self.inner
            .encode_message(message, freq_hz, sample_rate)
            .map_err(|e| EncodeError::Message(format!("{e:?}")))
    }
}

/// Encode a message without an existing session, choosing `mode`.
///
/// Equivalent to `Session::with_mode(None, 1, mode).encode_message(...)`.
pub fn encode_message(
    message: &str,
    freq_hz: f32,
    sample_rate: u32,
    mode: Mode,
) -> Result<Vec<f32>, EncodeError> {
    Session::with_mode(None, 1, mode).encode_message(message, freq_hz, sample_rate)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn synthesize_window(msg: &str, mode: Mode, freq_hz: f32, rate: u32) -> Vec<f32> {
        let s = Session::with_mode(None, 1, mode);
        let audio = s.encode_message(msg, freq_hz, rate).expect("encode");
        let period = mode.period_seconds();
        let slot_len = (period * rate as f32).round() as usize;
        let mut window = vec![0.0f32; slot_len];
        let n = audio.len().min(slot_len);
        window[..n].copy_from_slice(&audio[..n]);
        window
    }

    #[test]
    fn ft8_roundtrip() {
        let mut s = Session::new(None, 1);
        let window = synthesize_window("CQ K1ABC FN42", Mode::Ft8, 1000.0, NATIVE_SAMPLE_RATE);
        let decodes = s.decode_window(&window, NATIVE_SAMPLE_RATE, 0);
        assert!(
            decodes
                .iter()
                .any(|d| d.message == "CQ K1ABC FN42" && d.ap_type == 0),
            "expected roundtrip, got {decodes:?}"
        );
    }

    #[test]
    fn ft4_roundtrip() {
        let mut s = Session::with_mode(None, 1, Mode::Ft4);
        let window = synthesize_window("K1ABC W9XYZ RR73", Mode::Ft4, 1200.0, NATIVE_SAMPLE_RATE);
        let decodes = s.decode_window(&window, NATIVE_SAMPLE_RATE, 0);
        assert!(
            decodes.iter().any(|d| d.message == "K1ABC W9XYZ RR73"),
            "expected FT4 roundtrip, got {decodes:?}"
        );
    }

    #[test]
    fn decodes_under_heavy_noise() {
        // Deterministic pseudo-noise (LCG), no external crates.
        let mut seed = 0x9E3779B97F4A7C15u64;
        let mut noise = || {
            seed = seed
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            ((seed >> 33) as f32 / (u32::MAX as f32 / 2.0)) - 1.0
        };

        let mut s = Session::new(None, 3);
        let mut window = synthesize_window("CQ K1ABC FN42", Mode::Ft8, 1000.0, NATIVE_SAMPLE_RATE);
        for smp in window.iter_mut() {
            *smp = *smp * 0.5 + noise() * 0.5; // noise as loud as the signal
        }
        let decodes = s.decode_window(&window, NATIVE_SAMPLE_RATE, 0);
        assert!(
            decodes.iter().any(|d| d.message == "CQ K1ABC FN42"),
            "expected decode under noise, got {decodes:?}"
        );
    }

    #[test]
    fn silence_decodes_to_nothing() {
        let mut s = Session::new(None, 3);
        let silence = vec![0.0f32; 15 * NATIVE_SAMPLE_RATE as usize];
        assert!(s.decode_window(&silence, NATIVE_SAMPLE_RATE, 0).is_empty());
    }

    #[test]
    fn encode_message_free_fn() {
        let audio =
            encode_message("CQ W4HO DN70", 1500.0, NATIVE_SAMPLE_RATE, Mode::Ft8).expect("encode");
        assert!(!audio.is_empty());
    }

    #[test]
    fn never_panics_on_garbage_and_long_messages() {
        let s = Session::new(None, 1);
        // ft8-engine's pack77 falls back to truncated free text rather than
        // erroring; what matters here is no panic and no silent corruption
        // of the pipeline. Both `Ok` and `Err` are acceptable to this crate.
        let _ = s.encode_message(
            "THIS IS DEFINITELY WAY TOO LONG FOR ANY FT8 MESSAGE PACKING AT ALL",
            1000.0,
            NATIVE_SAMPLE_RATE,
        );
        let _ = s.encode_message("", 1000.0, NATIVE_SAMPLE_RATE);
        let _ = s.encode_message("\u{1F600}\u{1F600}\u{1F600}", 1000.0, NATIVE_SAMPLE_RATE);
    }
}
