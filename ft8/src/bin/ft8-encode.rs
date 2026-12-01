//! ft8-encode — synthesize an FT8/FT4 transmission WAV for a message.
//!
//! Usage:
//!   ft8-encode <message> <output.wav> [options]
//!
//! Options:
//!   --mode FT8|FT4     operating mode (default FT8)
//!   --freq HZ          audio frequency of tone 0 (default 1500; WSJT-X
//!                      convention; typical 200-2950 for transmit)
//!   --rate HZ          output sample rate (default 12000)
//!
//! Flags accept `--flag value` or `--flag=value`.
//!
//! Output is 16-bit PCM mono WAV. The waveform is GFSK-shaped with ramped
//! envelope edges and starts with 0.5 s of silence (nominal slot start);
//! keying the radio on the UTC slot boundary is left to the caller.
//! Start on a slot boundary and stay attended — see README rules of use.

use std::process::ExitCode;

use ft8_queue_engine::{wav, Mode, Session};

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("ft8-encode: {e}");
            ExitCode::FAILURE
        }
    }
}

fn parse_mode(v: &str) -> Result<Mode, String> {
    match v.to_ascii_uppercase().as_str() {
        "FT8" => Ok(Mode::Ft8),
        "FT4" => Ok(Mode::Ft4),
        other => Err(format!("unknown mode '{other}' (FT8|FT4)")),
    }
}

fn run() -> Result<(), String> {
    let mut args = std::env::args().skip(1);
    let mut positional: Vec<String> = Vec::new();
    let mut mode = Mode::Ft8;
    let mut freq_hz: f32 = 1500.0;
    let mut rate: u32 = 12_000;

    while let Some(raw) = args.next() {
        // support both `--flag value` and `--flag=value`
        let (name, inline) = match raw.split_once('=') {
            Some((k, v)) if k.starts_with("--") => (k.to_string(), Some(v.to_string())),
            _ => (raw.clone(), None),
        };
        let mut take = |name: &str| -> Result<String, String> {
            match &inline {
                Some(v) => Ok(v.clone()),
                None => args
                    .next()
                    .ok_or_else(|| format!("{name} requires a value")),
            }
        };
        match name.as_str() {
            "--mode" => mode = parse_mode(&take("--mode")?)?,
            "--freq" => {
                freq_hz = take("--freq")?
                    .parse()
                    .map_err(|_| "freq must be a number".to_string())?
            }
            "--rate" => {
                rate = take("--rate")?
                    .parse()
                    .map_err(|_| "rate must be an integer".to_string())?
            }
            "-h" | "--help" => {
                println!("{}", include_str!("ft8-encode-usage.txt"));
                return Ok(());
            }
            other if !other.starts_with("--") => positional.push(other.to_string()),
            other => return Err(format!("unknown argument '{other}'")),
        }
    }

    if positional.len() != 2 {
        return Err("usage: ft8-encode <message> <output.wav> [options] (see --help)".into());
    }
    let (message, output) = (&positional[0], &positional[1]);

    if rate == 0 {
        return Err("rate must be > 0".into());
    }
    if !freq_hz.is_finite() || freq_hz <= 0.0 {
        return Err("freq must be a positive number".into());
    }

    let session = Session::with_mode(None, 1, mode);
    let audio = session
        .encode_message(message, freq_hz, rate)
        .map_err(|e| e.to_string())?;

    wav::write_pcm16_file(std::path::Path::new(output), rate, &audio).map_err(|e| e.to_string())?;
    eprintln!(
        "wrote {} samples ({:.3} s) at {} Hz to {}",
        audio.len(),
        audio.len() as f64 / rate as f64,
        rate,
        output
    );
    Ok(())
}
