//! ft8-tci — FT8/FT4 over TCI (Transceiver Control Interface).
//!
//! Connects to a TCI server (e.g. AetherSDR on `ws://127.0.0.1:50001`),
//! bridges CAT control + audio with the FT8/FT4 session, and prints decodes.
//!
//! Usage:
//!   ft8-tci [options]
//!
//! Options:
//!   --host HOST        TCI server host (default: 127.0.0.1)
//!   --port PORT        TCI server port (default: 50001)
//!   --mode FT8|FT4     operating mode (default: FT8)
//!   --my-call CALL     your callsign; enables a-priori (AP) decoding
//!   --depth N          decode depth 1-3 (default: 2)
//!   --freq HZ          TX audio frequency / VFO dial freq (default: 1500)
//!   --vfo FREQ         set VFO dial frequency on connect (default: 14074000)
//!   --arm              start in armed state (TX allowed)
//!   --msg MESSAGE      message to encode and report on next TX slot
//!                      (requires --arm)
//!   -h, --help         show this help
//!
//! Flags accept `--flag value` or `--flag=value`.
//!
//! Decodes are printed to stdout as `SNR_dB dt_s freq_Hz message [AP]`.
//! Commands can be sent to the TCI server via stdin:
//!   vfo <freq>        set VFO frequency (Hz)
//!   modulation <mode> set modulation mode (e.g. DIGU)
//!   trx true|false    PTT on/off (TCI audio source, requires arm)
//!   arm               enable TX arming
//!   disarm            disable TX arming
//!   halt              unkey + stop audio
//!   quit              exit

use std::process::ExitCode;

use ft8_queue_engine::tci::{self, TciCommand, TciConfig, TciEvent, TrxSource};
use ft8_queue_engine::{Mode, NATIVE_SAMPLE_RATE};

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("ft8-tci: {e}");
            ExitCode::FAILURE
        }
    }
}

struct Args {
    host: String,
    port: u16,
    mode: Mode,
    my_call: Option<String>,
    depth: u8,
    freq_hz: f32,
    vfo_freq: Option<u64>,
    arm: bool,
    msg: Option<String>,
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
    let mut config = Args {
        host: "127.0.0.1".to_string(),
        port: 50001,
        mode: Mode::Ft8,
        my_call: None,
        depth: 2,
        freq_hz: 1500.0,
        vfo_freq: Some(14_074_000),
        arm: false,
        msg: None,
    };

    while let Some(raw) = args.next() {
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
            "--host" => config.host = take("--host")?,
            "--port" => {
                config.port = take("--port")?
                    .parse::<u16>()
                    .map_err(|_| "port must be a number".to_string())?;
            }
            "--mode" => config.mode = parse_mode(&take("--mode")?)?,
            "--my-call" => config.my_call = Some(take("--my-call")?),
            "--depth" => {
                let d = take("--depth")?
                    .parse::<u8>()
                    .map_err(|_| "depth must be 1-3".to_string())?;
                if !(1..=3).contains(&d) {
                    return Err("depth must be 1-3".to_string());
                }
                config.depth = d;
            }
            "--freq" => {
                config.freq_hz = take("--freq")?
                    .parse()
                    .map_err(|_| "freq must be a number".to_string())?;
            }
            "--vfo" => {
                config.vfo_freq = Some(
                    take("--vfo")?
                        .parse::<u64>()
                        .map_err(|_| "vfo must be a number (Hz)".to_string())?,
                );
            }
            "--arm" => config.arm = true,
            "--msg" => config.msg = Some(take("--msg")?),
            "-h" | "--help" => {
                print_help();
                return Ok(());
            }
            other => return Err(format!("unknown argument '{other}'")),
        }
    }

    // Build TCI config (clone fields since `config` is used below).
    let tci_config = TciConfig {
        host: config.host.clone(),
        port: config.port,
        mode: config.mode,
        sample_rate: NATIVE_SAMPLE_RATE,
        my_call: config.my_call.clone(),
        depth: config.depth,
    };

    // Runtime tokio block.
    let rt = tokio::runtime::Runtime::new().map_err(|e| format!("tokio runtime: {e}"))?;
    rt.block_on(async_main(tci_config, config))
}

async fn async_main(tci_config: TciConfig, args: Args) -> Result<(), String> {
    let (mut handle, _task) = tci::connect(tci_config.clone())
        .await
        .map_err(|e| format!("connect: {e}"))?;

    // Optionally set VFO on connect.
    if let Some(freq) = args.vfo_freq {
        handle
            .command_tx
            .try_send(TciCommand::VfoFreq { freq })
            .map_err(|e| format!("send vfo: {e}"))?;
    }

    // If a message was provided, encode it.
    let tx_audio = if let Some(ref msg) = args.msg {
        if !args.arm {
            return Err("--msg requires --arm (attended TX safety)".to_string());
        }
        let session =
            ft8_queue_engine::Session::with_mode(args.my_call.as_deref(), args.depth, args.mode);
        Some(
            session
                .encode_message(msg, args.freq_hz, NATIVE_SAMPLE_RATE)
                .map_err(|e| format!("encode: {e}"))?,
        )
    } else {
        None
    };

    if let Some(audio) = &tx_audio {
        eprintln!(
            "ft8-tci: encoded {} samples of TX audio (armed, use 'trx true' to key)",
            audio.len()
        );
    }

    // Async line reader for stdin.
    let stdin = tokio::io::stdin();
    let mut lines = line_reader::Lines::new(stdin);

    // Main event loop.
    loop {
        tokio::select! {
            // TCI events.
            event = handle.event_rx.recv() => {
                match event {
                    Some(TciEvent::Connected) => {
                        eprintln!(
                            "ft8-tci: connected to ws://{}:{}",
                            tci_config.host, tci_config.port
                        );
                    }
                    Some(TciEvent::Disconnected) => {
                        eprintln!("ft8-tci: disconnected (reconnecting; TX disarmed)");
                    }
                    Some(TciEvent::AudioRx) => {
                        // Audio received; decodes come via decode_rx.
                    }
                    Some(TciEvent::VfoFreq { freq }) => {
                        eprintln!("ft8-tci: VFO = {freq} Hz");
                    }
                    Some(TciEvent::Modulation { mode }) => {
                        eprintln!("ft8-tci: modulation = {mode}");
                    }
                    Some(TciEvent::Trx { state }) => {
                        eprintln!("ft8-tci: PTT = {state}");
                    }
                    Some(TciEvent::TxEnable { enabled }) => {
                        eprintln!("ft8-tci: tx_enable = {enabled}");
                    }
                    Some(TciEvent::ReceiveOnly { receive_only }) => {
                        eprintln!("ft8-tci: receive_only = {receive_only}");
                    }
                    Some(TciEvent::Ready { protocol }) => {
                        eprintln!("ft8-tci: ready (protocol {protocol})");
                    }
                    Some(TciEvent::AudioStop) => {
                        eprintln!("ft8-tci: audio stopped");
                    }
                    Some(TciEvent::Error(s)) => {
                        eprintln!("ft8-tci: error: {s}");
                    }
                    None => break,
                }
            }
            // Decodes from the FT8/FT4 session.
            decodes = handle.decode_rx.recv() => {
                match decodes {
                    Some(d) => {
                        for decode in &d {
                            println!("{decode}");
                        }
                    }
                    None => break,
                }
            }
            // Stdin commands.
            line = lines.next_line() => {
                match line {
                    Ok(Some(line)) => {
                        if handle_stdin_command(&handle, &line)? {
                            break;
                        }
                    }
                    Ok(None) => break,
                    Err(e) => return Err(format!("stdin: {e}")),
                }
            }
            else => break,
        }
    }

    Ok(())
}

/// Handle a stdin command. Returns true if the program should exit.
fn handle_stdin_command(handle: &tci::TciHandle, line: &str) -> Result<bool, String> {
    let line = line.trim();
    if line.is_empty() {
        return Ok(false);
    }

    let parts: Vec<&str> = line.split_whitespace().collect();
    match parts[0] {
        "quit" | "exit" | "q" => Ok(true),
        "help" | "?" => {
            print_help();
            Ok(false)
        }
        "vfo" => {
            if parts.len() < 2 {
                return Err("usage: vfo <freq>".into());
            }
            let freq: u64 = parts[1]
                .parse()
                .map_err(|_| "freq must be a number (Hz)".to_string())?;
            handle
                .command_tx
                .try_send(TciCommand::VfoFreq { freq })
                .map_err(|e| format!("send vfo: {e}"))?;
            Ok(false)
        }
        "modulation" => {
            if parts.len() < 2 {
                return Err("usage: modulation <mode>".into());
            }
            handle
                .command_tx
                .try_send(TciCommand::Modulation {
                    mode: parts[1].to_string(),
                })
                .map_err(|e| format!("send modulation: {e}"))?;
            Ok(false)
        }
        "trx" => {
            if parts.len() < 2 {
                return Err("usage: trx true|false".into());
            }
            let state = parts[1].eq_ignore_ascii_case("true");
            handle
                .command_tx
                .try_send(TciCommand::Trx {
                    state,
                    source: TrxSource::Tci,
                })
                .map_err(|e| format!("send trx: {e}"))?;
            Ok(false)
        }
        "arm" => {
            handle
                .command_tx
                .try_send(TciCommand::SetArmed { armed: true })
                .map_err(|e| format!("send arm: {e}"))?;
            eprintln!("ft8-tci: armed (TX allowed)");
            Ok(false)
        }
        "disarm" => {
            handle
                .command_tx
                .try_send(TciCommand::SetArmed { armed: false })
                .map_err(|e| format!("send disarm: {e}"))?;
            eprintln!("ft8-tci: disarmed (TX blocked)");
            Ok(false)
        }
        "halt" => {
            handle
                .command_tx
                .try_send(TciCommand::Halt)
                .map_err(|e| format!("send halt: {e}"))?;
            eprintln!("ft8-tci: halt (unkey + stop audio)");
            Ok(false)
        }
        _ => {
            eprintln!("ft8-tci: unknown command '{line}' (try 'help')");
            Ok(false)
        }
    }
}

fn print_help() {
    println!("ft8-tci — FT8/FT4 over TCI (Transceiver Control Interface)");
    println!();
    println!("Usage: ft8-tci [options]");
    println!();
    println!("Options:");
    println!("  --host HOST        TCI server host (default: 127.0.0.1)");
    println!("  --port PORT        TCI server port (default: 50001)");
    println!("  --mode FT8|FT4     operating mode (default: FT8)");
    println!("  --my-call CALL     your callsign; enables a-priori (AP) decoding");
    println!("  --depth N          decode depth 1-3 (default: 2)");
    println!("  --freq HZ          TX audio frequency / VFO dial freq (default: 1500)");
    println!("  --vfo FREQ         set VFO dial frequency on connect (default: 14074000)");
    println!("  --arm              start in armed state (TX allowed)");
    println!("  --msg MESSAGE      message to encode (requires --arm)");
    println!("  -h, --help         show this help");
    println!();
    println!("Stdin commands: vfo <freq>, modulation <mode>, trx true|false (TCI audio),");
    println!("                arm, disarm, halt, quit");
}

// Minimal async line reader for stdin.
mod line_reader {
    use tokio::io::{AsyncBufReadExt, BufReader};

    pub struct Lines {
        reader: tokio::io::Lines<BufReader<tokio::io::Stdin>>,
    }

    impl Lines {
        pub fn new(stdin: tokio::io::Stdin) -> Self {
            let reader = BufReader::new(stdin);
            Self {
                reader: reader.lines(),
            }
        }

        pub async fn next_line(&mut self) -> Result<Option<String>, std::io::Error> {
            self.reader.next_line().await
        }
    }
}
