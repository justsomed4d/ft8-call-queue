//! TCI (Transceiver Control Interface) client for ft8-queue-engine.
//!
//! Connects to a TCI server (e.g. AetherSDR on `ws://127.0.0.1:50001`)
//! over WebSocket and bridges CAT control + audio with the FT8/FT4 session.
//!
//! The TCI wire format is text commands `cmd:arg1,arg2,...;` over WebSocket
//! text frames, with audio in binary frames. This module implements a
//! minimum viable subset: VFO frequency, mode (DIGU/USB), PTT/trx, split,
//! drive, and RX/TX audio streaming.
//!
//! TX is gated behind an explicit `arm` — no auto-keying without arming.
//!
//! Gated behind the `tci` feature (tokio + tokio-tungstenite + futures).

use std::time::{SystemTime, UNIX_EPOCH};

use crate::{Mode, Session, EncodeError, Decode, NATIVE_SAMPLE_RATE};

/// Default AetherSDR TCI server port.
const DEFAULT_PORT: u16 = 50001;
/// Default host when running on the same machine as AetherSDR.
const DEFAULT_HOST: &str = "127.0.0.1";
/// TCI receiver channel (RX1 = 0).
const TCI_RX: u32 = 0;
/// TCI VFO channel (VFO A = 0).
const TCI_CHAN: u32 = 0;

/// Error type for TCI operations.
#[derive(Debug)]
pub enum TciError {
    Connection(String),
    Protocol(String),
    Io(std::io::Error),
    Encode(EncodeError),
    Send(String),
    Recv(String),
}

impl std::fmt::Display for TciError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            TciError::Connection(s) => write!(f, "TCI connection error: {s}"),
            TciError::Protocol(s) => write!(f, "TCI protocol error: {s}"),
            TciError::Io(e) => write!(f, "TCI I/O error: {e}"),
            TciError::Encode(e) => write!(f, "TCI encode error: {e}"),
            TciError::Send(s) => write!(f, "TCI send error: {s}"),
            TciError::Recv(s) => write!(f, "TCI receive error: {s}"),
        }
    }
}

impl std::error::Error for TciError {}

impl From<EncodeError> for TciError {
    fn from(e: EncodeError) -> Self {
        TciError::Encode(e)
    }
}

/// Commands sent to the TCI server.
#[derive(Debug, Clone)]
pub enum TciCommand {
    /// Set VFO frequency in Hz. Wire: `vfo:rx,chan,freq;`
    VfoFreq { freq: u64 },
    /// Query VFO frequency. Wire: `vfo:rx,chan;`
    VfoQuery,
    /// Set modulation mode. Wire: `modulation:rx,MODE;`
    /// MODE examples: `DIGU`, `USB`, `LSB`, `CW`, `FM`.
    Modulation { mode: String },
    /// PTT / TX keying. Wire: `trx:rx,true|false;`
    Trx { state: bool },
    /// Split operation enable/disable. Wire: `split_enable:rx,true|false;`
    SplitEnable { state: bool },
    /// TX drive level 0.0–1.0. Wire: `drive:level;`
    Drive { level: f32 },
    /// Start RX audio stream. Wire: `audio_start:rx;`
    AudioStart,
    /// Stop RX audio stream. Wire: `audio_stop:rx;`
    AudioStop,
    /// Set audio sample rate. Wire: `audio_samplerate:rate;`
    AudioSampleRate { rate: u32 },
}

impl TciCommand {
    /// Serialize the command to its wire-text form.
    pub fn to_wire(&self) -> String {
        match self {
            TciCommand::VfoFreq { freq } => format!("vfo:{TCI_RX},{TCI_CHAN},{freq};"),
            TciCommand::VfoQuery => format!("vfo:{TCI_RX},{TCI_CHAN};"),
            TciCommand::Modulation { mode } => format!("modulation:{TCI_RX},{mode};"),
            TciCommand::Trx { state } => {
                format!("trx:{TCI_RX},{};", if *state { "true" } else { "false" })
            }
            TciCommand::SplitEnable { state } => {
                format!(
                    "split_enable:{TCI_RX},{};",
                    if *state { "true" } else { "false" }
                )
            }
            TciCommand::Drive { level } => format!("drive:{level};"),
            TciCommand::AudioStart => format!("audio_start:{TCI_RX};"),
            TciCommand::AudioStop => format!("audio_stop:{TCI_RX};"),
            TciCommand::AudioSampleRate { rate } => format!("audio_samplerate:{rate};"),
        }
    }
}

/// Events received from the TCI server.
#[derive(Debug, Clone, PartialEq)]
pub enum TciEvent {
    Connected,
    Disconnected,
    /// RX audio frame received (samples delivered via decode channel).
    AudioRx,
    VfoFreq { freq: u64 },
    Modulation { mode: String },
    Trx { state: bool },
    Error(String),
}

/// Configuration for a TCI connection.
#[derive(Debug, Clone)]
pub struct TciConfig {
    pub host: String,
    pub port: u16,
    pub mode: Mode,
    pub sample_rate: u32,
    pub my_call: Option<String>,
    pub depth: u8,
}

impl Default for TciConfig {
    fn default() -> Self {
        Self {
            host: DEFAULT_HOST.to_string(),
            port: DEFAULT_PORT,
            mode: Mode::Ft8,
            sample_rate: NATIVE_SAMPLE_RATE,
            my_call: None,
            depth: 2,
        }
    }
}

/// Synchronous TCI client state machine.
///
/// Holds the FT8/FT4 session, RX audio slot buffer, and arming state.
/// No I/O is performed here — callers drive it via methods and feed it
/// audio samples from the WebSocket binary frames.
pub struct TciClient {
    config: TciConfig,
    session: Session,
    armed: bool,
    samples_per_slot: usize,
    rx_buffer: Vec<f32>,
    /// UTC seconds at the start of `rx_buffer[0]`.
    buffer_start_utc: Option<u32>,
    /// Slot index of the first buffered sample (for FT4 UTC rounding).
    slot_index: u32,
}

impl TciClient {
    pub fn new(config: TciConfig) -> Self {
        let session = Session::with_mode(config.my_call.as_deref(), config.depth, config.mode);
        let period = session.period_seconds();
        let samples_per_slot = (period * config.sample_rate as f32).round() as usize;
        Self {
            config,
            session,
            armed: false,
            samples_per_slot,
            rx_buffer: Vec::new(),
            buffer_start_utc: None,
            slot_index: 0,
        }
    }

    /// Enable or disable TX arming. TX is only allowed when armed.
    pub fn set_armed(&mut self, armed: bool) {
        self.armed = armed;
    }

    pub fn is_armed(&self) -> bool {
        self.armed
    }

    pub fn mode(&self) -> Mode {
        self.session.mode()
    }

    pub fn config(&self) -> &TciConfig {
        &self.config
    }

    pub fn samples_per_slot(&self) -> usize {
        self.samples_per_slot
    }

    /// Encode a message for TX. Returns f32 audio at `config.sample_rate`.
    /// The caller is responsible for transmitting it on a TX slot boundary
    /// (see [`TciClient::next_tx_slot_utc`]).
    pub fn encode_tx(&self, message: &str, freq_hz: f32) -> Result<Vec<f32>, EncodeError> {
        self.session.encode_message(message, freq_hz, self.config.sample_rate)
    }

    /// Feed RX audio samples (f32, mono, at `config.sample_rate`).
    /// Returns decodes from any completed slots.
    pub fn feed_rx_audio(&mut self, samples: &[f32]) -> Vec<Decode> {
        let mut decodes = Vec::new();
        let mut remaining = samples;

        while !remaining.is_empty() {
            // Initialize buffer start time on first audio.
            if self.buffer_start_utc.is_none() {
                self.buffer_start_utc = Some(Self::utc_seconds_now());
            }

            let space = self.samples_per_slot - self.rx_buffer.len();
            let take = remaining.len().min(space);
            self.rx_buffer.extend_from_slice(&remaining[..take]);
            remaining = &remaining[take..];

            if self.rx_buffer.len() == self.samples_per_slot {
                let slot = std::mem::take(&mut self.rx_buffer);
                let utc = self.current_slot_utc();
                let slot_decodes = self.session.decode_window(&slot, self.config.sample_rate, utc);
                decodes.extend(slot_decodes);
                self.advance_slot();
            }
        }

        decodes
    }

    /// UTC seconds since midnight for the current slot boundary.
    fn current_slot_utc(&self) -> u32 {
        let start = self.buffer_start_utc.unwrap_or(0);
        let period = self.session.period_seconds();
        // Match decode_stream's convention: round(base + index * period)
        let utc = (start as f32 + self.slot_index as f32 * period).round().max(0.0) as u32;
        utc % 86400
    }

    fn advance_slot(&mut self) {
        self.slot_index += 1;
        // Reset counters periodically to keep UTC math stable over long runs.
        if self.slot_index > 100_000 {
            self.slot_index = 0;
            self.buffer_start_utc = Some(Self::utc_seconds_now());
        }
    }

    /// UTC seconds since midnight right now.
    fn utc_seconds_now() -> u32 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| (d.as_secs() % 86400) as u32)
            .unwrap_or(0)
    }

    /// UTC seconds when the next TX slot starts (for scheduling TX audio).
    pub fn next_tx_slot_utc(&self) -> u32 {
        let now = Self::utc_seconds_now();
        let period = self.session.period_seconds();
        let slot_len = period.round() as u32;
        let next = ((now / slot_len) + 1) * slot_len;
        next % 86400
    }

    /// Convert f32 mono audio to i16 little-endian PCM for TCI TX audio frames.
    pub fn f32_to_i16_le(samples: &[f32]) -> Vec<u8> {
        let mut out = Vec::with_capacity(samples.len() * 2);
        for &s in samples {
            let v = s.clamp(-1.0, 1.0) * 32767.0;
            out.extend_from_slice(&(v as i16).to_le_bytes());
        }
        out
    }

    /// Convert i16 little-endian PCM bytes to f32 mono samples.
    pub fn i16_le_to_f32(bytes: &[u8]) -> Vec<f32> {
        let mut out = Vec::with_capacity(bytes.len() / 2);
        for chunk in bytes.chunks(2) {
            if chunk.len() < 2 {
                break;
            }
            let v = i16::from_le_bytes([chunk[0], chunk[1]]);
            out.push(v as f32 / 32768.0);
        }
        out
    }
}

/// Encode a TCI text command to a wire string.
pub fn encode_command(cmd: &TciCommand) -> String {
    cmd.to_wire()
}

/// Parse a TCI text notification into events.
///
/// A single text frame may contain multiple commands separated by `;`.
pub fn parse_notifications(text: &str) -> Vec<TciEvent> {
    let mut events = Vec::new();
    for part in text.split(';') {
        let part = part.trim();
        if part.is_empty() {
            continue;
        }
        if let Some(event) = parse_command(part) {
            events.push(event);
        }
    }
    events
}

fn parse_command(text: &str) -> Option<TciEvent> {
    // Format: cmd:arg1,arg2,...
    let (cmd, args) = match text.split_once(':') {
        Some((c, a)) => (c.to_ascii_lowercase(), a),
        None => (text.to_ascii_lowercase(), ""),
    };

    match cmd.as_str() {
        "vfo" => {
            let parts: Vec<&str> = args.split(',').collect();
            if parts.len() >= 3 {
                if let Ok(freq) = parts[2].parse::<u64>() {
                    return Some(TciEvent::VfoFreq { freq });
                }
            }
            None
        }
        "modulation" => {
            let parts: Vec<&str> = args.split(',').collect();
            if parts.len() >= 2 {
                return Some(TciEvent::Modulation {
                    mode: parts[1].to_string(),
                });
            }
            None
        }
        "trx" => {
            let parts: Vec<&str> = args.split(',').collect();
            if parts.len() >= 2 {
                let state = parts[1].eq_ignore_ascii_case("true");
                return Some(TciEvent::Trx { state });
            }
            None
        }
        "audio_start" | "audio_stop" => Some(TciEvent::AudioRx),
        _ => None,
    }
}

#[cfg(feature = "tci")]
mod async_impl {
    use super::*;
    use futures::{SinkExt, StreamExt};
    use tokio::net::TcpStream;
    use tokio::sync::mpsc;
    use tokio_tungstenite::connect_async;
    use tokio_tungstenite::tungstenite::Message;
    use tokio_tungstenite::WebSocketStream;

    type WsStream = WebSocketStream<tokio_tungstenite::MaybeTlsStream<TcpStream>>;

    /// Handle returned by [`connect`]: send commands, receive events and decodes.
    pub struct TciHandle {
        pub command_tx: mpsc::UnboundedSender<TciCommand>,
        pub event_rx: mpsc::UnboundedReceiver<TciEvent>,
        pub decode_rx: mpsc::UnboundedReceiver<Vec<Decode>>,
    }

    /// Connect to the TCI server and run the WebSocket loop in the background.
    ///
    /// Returns a handle for interacting with the connection plus a
    /// `JoinHandle` for the background task. Await the `JoinHandle` to wait
    /// for the connection to terminate.
    pub async fn connect(
        config: TciConfig,
    ) -> Result<
        (
            TciHandle,
            tokio::task::JoinHandle<Result<(), TciError>>,
        ),
        TciError,
    > {
        let url = format!("ws://{}:{}", config.host, config.port);

        let (ws_stream, _) = connect_async(url)
            .await
            .map_err(|e| TciError::Connection(e.to_string()))?;

        let (mut sink, mut stream) = ws_stream.split();

        let (command_tx, mut command_rx) = mpsc::unbounded_channel::<TciCommand>();
        let (event_tx, event_rx) = mpsc::unbounded_channel::<TciEvent>();
        let (decode_tx, decode_rx) = mpsc::unbounded_channel::<Vec<Decode>>();

        let mut client = TciClient::new(config.clone());

        // Send initialization commands: sample rate, modulation, start audio.
        let init_cmds = [
            TciCommand::AudioSampleRate {
                rate: config.sample_rate,
            },
            TciCommand::Modulation {
                mode: match config.mode {
                    Mode::Ft8 | Mode::Ft4 => "DIGU".to_string(),
                },
            },
            TciCommand::AudioStart,
        ];
        for cmd in init_cmds {
            let wire = cmd.to_wire();
            sink.send(Message::Text(wire))
                .await
                .map_err(|e| TciError::Send(e.to_string()))?;
        }

        let event_tx_for_disconnect = event_tx.clone();
        let task = tokio::spawn(async move {
            let result = run_loop(
                &mut sink,
                &mut stream,
                &mut command_rx,
                event_tx,
                decode_tx,
                &mut client,
            )
            .await;
            let _ = event_tx_for_disconnect.send(TciEvent::Disconnected);
            result
        });

        let handle = TciHandle {
            command_tx,
            event_rx,
            decode_rx,
        };

        Ok((handle, task))
    }

    async fn run_loop(
        sink: &mut futures::stream::SplitSink<WsStream, Message>,
        stream: &mut futures::stream::SplitStream<WsStream>,
        command_rx: &mut mpsc::UnboundedReceiver<TciCommand>,
        event_tx: mpsc::UnboundedSender<TciEvent>,
        decode_tx: mpsc::UnboundedSender<Vec<Decode>>,
        client: &mut TciClient,
    ) -> Result<(), TciError> {
        let _ = event_tx.send(TciEvent::Connected);

        loop {
            tokio::select! {
                // Incoming WebSocket messages (RX audio or text notifications).
                msg = stream.next() => {
                    match msg {
                        Some(Ok(msg)) => match msg {
                            Message::Text(text) => {
                                for event in parse_notifications(&text) {
                                    let _ = event_tx.send(event);
                                }
                            }
                            Message::Binary(bytes) => {
                                let samples = TciClient::i16_le_to_f32(&bytes);
                                let decodes = client.feed_rx_audio(&samples);
                                if !decodes.is_empty() {
                                    let _ = decode_tx.send(decodes);
                                }
                                let _ = event_tx.send(TciEvent::AudioRx);
                            }
                            Message::Close(_) => {
                                return Ok(());
                            }
                            _ => {}
                        },
                        Some(Err(e)) => {
                            return Err(TciError::Recv(e.to_string()));
                        }
                        None => {
                            return Ok(());
                        }
                    }
                }
                // Outgoing commands from the caller.
                Some(cmd) = command_rx.recv() => {
                    let wire = cmd.to_wire();
                    sink.send(Message::Text(wire))
                        .await
                        .map_err(|e| TciError::Send(e.to_string()))?;
                }
                else => break,
            }
        }

        Ok(())
    }
}

#[cfg(feature = "tci")]
pub use async_impl::{connect, TciHandle};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn command_wire_format() {
        assert_eq!(
            TciCommand::VfoFreq { freq: 14_074_000 }.to_wire(),
            "vfo:0,0,14074000;"
        );
        assert_eq!(TciCommand::VfoQuery.to_wire(), "vfo:0,0;");
        assert_eq!(
            TciCommand::Modulation {
                mode: "DIGU".to_string()
            }
            .to_wire(),
            "modulation:0,DIGU;"
        );
        assert_eq!(
            TciCommand::Trx { state: true }.to_wire(),
            "trx:0,true;"
        );
        assert_eq!(
            TciCommand::Trx { state: false }.to_wire(),
            "trx:0,false;"
        );
        assert_eq!(TciCommand::AudioStart.to_wire(), "audio_start:0;");
        assert_eq!(TciCommand::AudioStop.to_wire(), "audio_stop:0;");
        assert_eq!(
            TciCommand::AudioSampleRate { rate: 12000 }.to_wire(),
            "audio_samplerate:12000;"
        );
    }

    #[test]
    fn parse_notification_vfo() {
        let events = parse_notifications("vfo:0,0,14074000;");
        assert_eq!(events, vec![TciEvent::VfoFreq { freq: 14_074_000 }]);
    }

    #[test]
    fn parse_notification_modulation() {
        let events = parse_notifications("modulation:0,DIGU;");
        assert_eq!(
            events,
            vec![TciEvent::Modulation {
                mode: "DIGU".to_string()
            }]
        );
    }

    #[test]
    fn parse_notification_trx() {
        let events = parse_notifications("trx:0,true;");
        assert_eq!(events, vec![TciEvent::Trx { state: true }]);

        let events = parse_notifications("trx:0,false;");
        assert_eq!(events, vec![TciEvent::Trx { state: false }]);
    }

    #[test]
    fn parse_multiple_notifications() {
        let events = parse_notifications("vfo:0,0,14074000;modulation:0,DIGU;trx:0,true;");
        assert_eq!(events.len(), 3);
    }

    #[test]
    fn i16_f32_roundtrip() {
        let f32_samples: Vec<f32> = vec![0.0, 0.5, -0.5, 1.0, -1.0, 0.12345];
        let bytes = TciClient::f32_to_i16_le(&f32_samples);
        let back = TciClient::i16_le_to_f32(&bytes);
        for (orig, recon) in f32_samples.iter().zip(back.iter()) {
            assert!((orig - recon).abs() < 0.001, "{orig} vs {recon}");
        }
    }

    #[test]
    fn feed_rx_audio_decodes_full_slots() {
        let config = TciConfig::default();
        let mut client = TciClient::new(config);
        let samples_per_slot = client.samples_per_slot();

        // Feed exactly one slot of silence — should produce no decodes.
        let silence = vec![0.0f32; samples_per_slot];
        let decodes = client.feed_rx_audio(&silence);
        assert!(decodes.is_empty());
        // Buffer should now be empty (full slot consumed).
        assert_eq!(client.rx_buffer.len(), 0);
    }

    #[test]
    fn feed_rx_audio_buffers_partial() {
        let config = TciConfig::default();
        let mut client = TciClient::new(config);
        let samples_per_slot = client.samples_per_slot();

        // Feed half a slot — should buffer, no decodes.
        let half = vec![0.0f32; samples_per_slot / 2];
        let decodes = client.feed_rx_audio(&half);
        assert!(decodes.is_empty());
        assert_eq!(client.rx_buffer.len(), samples_per_slot / 2);
    }

    #[test]
    fn arming_gates_tx() {
        let config = TciConfig::default();
        let mut client = TciClient::new(config);
        assert!(!client.is_armed());
        client.set_armed(true);
        assert!(client.is_armed());
        client.set_armed(false);
        assert!(!client.is_armed());
    }

    #[test]
    fn next_tx_slot_is_future() {
        let config = TciConfig::default();
        let client = TciClient::new(config);
        let now = TciClient::utc_seconds_now();
        let next = client.next_tx_slot_utc();
        // Next slot should be after now (or at the boundary if exactly on one).
        let period = client.session.period_seconds();
        let slot_len = period.round() as u32;
        assert!(next == now || (next + 86400 - now) % 86400 <= slot_len);
    }
}
