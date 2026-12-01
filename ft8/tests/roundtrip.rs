//! End-to-end: encode a message to a WAV buffer, decode it back.

use ft8_queue_engine::{wav, Mode, Session, NATIVE_SAMPLE_RATE};

fn encode_decode(msg: &str, mode: Mode, freq_hz: f32) -> Vec<String> {
    let session = Session::with_mode(None, 1, mode);
    let audio = session
        .encode_message(msg, freq_hz, NATIVE_SAMPLE_RATE)
        .expect("encode");

    // Write to a 16-bit PCM WAV and read it back through the WAV reader —
    // exercises exactly what the CLI does.
    let bytes = wav::write_pcm16(NATIVE_SAMPLE_RATE, &audio);
    let parsed = wav::parse(&bytes).expect("wav roundtrip");

    let period = mode.period_seconds();
    let slot_len = (period * NATIVE_SAMPLE_RATE as f32).round() as usize;
    let mut window = vec![0.0f32; slot_len];
    let n = parsed.samples.len().min(slot_len);
    window[..n].copy_from_slice(&parsed.samples[..n]);

    let mut decoder = Session::with_mode(None, 3, mode);
    decoder
        .decode_window(&window, parsed.sample_rate, 0)
        .into_iter()
        .map(|d| d.message)
        .collect()
}

#[test]
fn ft8_wav_roundtrip() {
    let got = encode_decode("CQ K1ABC FN42", Mode::Ft8, 1000.0);
    assert!(got.iter().any(|m| m == "CQ K1ABC FN42"), "got {got:?}");
}

#[test]
fn ft8_directed_roundtrip() {
    let got = encode_decode("K1ABC W9XYZ EN61", Mode::Ft8, 1500.0);
    assert!(got.iter().any(|m| m == "K1ABC W9XYZ EN61"), "got {got:?}");
}

#[test]
fn ft4_wav_roundtrip() {
    let got = encode_decode("CQ K1ABC FN42", Mode::Ft4, 1000.0);
    assert!(got.iter().any(|m| m == "CQ K1ABC FN42"), "got {got:?}");
}
