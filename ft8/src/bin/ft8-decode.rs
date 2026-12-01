//! ft8-decode — decode FT8/FT4 messages from a mono WAV file.
//!
//! Usage:
//!   ft8-decode <input.wav> [options]
//!
//! Options:
//!   --mode FT8|FT4        operating mode (default FT8)
//!   --my-call CALL        your callsign; enables a-priori (AP) decoding
//!   --depth N             decode depth 1-3 (default 2; 3 tries hardest)
//!   --utc-seconds N       UTC seconds since midnight at audio start
//!                         (default 0; drives even/odd slot tracking;
//!                         FT4 slots are 7.5 s — slot starts are rounded
//!                         to the nearest integer second for the engine)
//!   --freq-min HZ         ignore decodes below this audio frequency
//!   --freq-max HZ         ignore decodes above this audio frequency
//!
//! Flags accept `--flag value` or `--flag=value`.
//!
//! The recording is split into consecutive slots (15 s FT8 / 7.5 s FT4,
//! zero-padding the tail) and each slot is decoded in time order.
//! Output lines: `SNR_dB dt_s freq_Hz message [AP]` (SNR in dB over
//! 2500 Hz; dt = seconds offset from nominal slot start; freq = Hz tone 0;
//! `[AP:CQ]`/`[AP:mycall]` mark a-priori decodes).

use std::process::ExitCode;

use ft8_queue_engine::{wav, Mode, Session};

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("ft8-decode: {e}");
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
    let mut input: Option<String> = None;
    let mut mode = Mode::Ft8;
    let mut my_call: Option<String> = None;
    let mut depth: u8 = 2;
    let mut utc_seconds: u32 = 0;
    let mut freq_min: f32 = f32::NEG_INFINITY;
    let mut freq_max: f32 = f32::INFINITY;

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
            "--my-call" => my_call = Some(take("--my-call")?),
            "--depth" => {
                let d = take("--depth")?
                    .parse::<u8>()
                    .map_err(|_| "depth must be 1-3".to_string())?;
                if !(1..=3).contains(&d) {
                    return Err("depth must be 1-3".to_string());
                }
                depth = d;
            }
            "--utc-seconds" => {
                utc_seconds = take("--utc-seconds")?
                    .parse()
                    .map_err(|_| "utc-seconds must be an integer".to_string())?
            }
            "--freq-min" => {
                freq_min = take("--freq-min")?
                    .parse()
                    .map_err(|_| "freq-min must be a number".to_string())?;
                if !freq_min.is_finite() {
                    return Err("freq-min must be finite".to_string());
                }
            }
            "--freq-max" => {
                freq_max = take("--freq-max")?
                    .parse()
                    .map_err(|_| "freq-max must be a number".to_string())?;
                if !freq_max.is_finite() {
                    return Err("freq-max must be finite".to_string());
                }
            }
            "-h" | "--help" => {
                println!("{}", include_str!("ft8-decode-usage.txt"));
                return Ok(());
            }
            other if input.is_none() && !other.starts_with("--") => input = Some(other.to_string()),
            other => return Err(format!("unknown argument '{other}'")),
        }
    }

    let input = input.ok_or("usage: ft8-decode <input.wav> [options] (see --help)")?;
    let wav = wav::read(std::path::Path::new(&input)).map_err(|e| e.to_string())?;

    let mut session = Session::with_mode(my_call.as_deref(), depth, mode);
    let decodes = session.decode_stream(&wav.samples, wav.sample_rate, utc_seconds);

    for d in &decodes {
        if d.freq_hz < freq_min || d.freq_hz > freq_max {
            continue;
        }
        println!("{d}");
    }
    Ok(())
}
