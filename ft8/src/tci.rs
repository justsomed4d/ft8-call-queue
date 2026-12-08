//! TCI (Transceiver Control Interface) client for ft8-queue-engine.
//!
//! Connects to a TCI server (e.g. AetherSDR on `ws://127.0.0.1:50001`)
//! over WebSocket and bridges CAT control + audio with the FT8/FT4 session.
//!
//! The TCI wire format is text commands `cmd:arg1,arg2,...;` over WebSocket
//! text frames, with audio in binary frames. Binary audio frames carry a
//! 64-byte `Stream` header (see [`StreamHeader`]) followed by the payload.
//!
//! This module implements a CAT + audio subset: VFO frequency, mode (DIGU/USB),
//! PTT/trx (TCI audio source), split, drive, and RX/TX audio streaming.
//!
//! TX is gated behind an explicit `arm` — no auto-keying without arming. On
//! disconnect / error / quit the transmitter is always unkeyed first.
//!
//! Gated behind the `tci` feature (tokio + tokio-tungstenite + futures).

use std::time::{SystemTime, UNIX_EPOCH};

use crate::{Decode, EncodeError, Mode, Session, NATIVE_SAMPLE_RATE};

/// Default AetherSDR TCI server port.
const DEFAULT_PORT: u16 = 50001;
/// Default host when running on the same machine as AetherSDR.
const DEFAULT_HOST: &str = "127.0.0.1";
/// TCI receiver channel (RX1 = 0).
const TCI_RX: u32 = 0;
/// TCI VFO channel (VFO A = 0).
const TCI_CHAN: u32 = 0;

/// TCI 2.1 binary audio `Stream` header size in bytes.
const STREAM_HEADER_SIZE: usize = 64;
/// Stream type: receive audio.
const STREAM_TYPE_RX_AUDIO: u32 = 1;
/// Stream type: transmit audio.
const STREAM_TYPE_TX_AUDIO: u32 = 2;
/// Audio format: signed 16-bit PCM.
const AUDIO_FORMAT_INT16: u32 = 0;
/// Audio format: 32-bit float.
const AUDIO_FORMAT_FLOAT32: u32 = 3;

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

/// TX audio source for `trx` commands.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TrxSource {
    /// Microphone audio (not used for digital-mode TCI).
    Mic,
    /// TCI stream audio (required for FT8/FT4 over TCI).
    Tci,
}

impl TrxSource {
    fn as_str(self) -> &'static str {
        match self {
            TrxSource::Mic => "mic",
            TrxSource::Tci => "tci",
        }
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
    /// MODE examples: `DIGU`, `USB`, `LSB`, `CW`, `FM`. Sanitized (no `;`,`,`,':').
    Modulation { mode: String },
    /// PTT / TX keying. Wire: `trx:rx,true,<source>;` or `trx:rx,false;`
    Trx { state: bool, source: TrxSource },
    /// Split operation enable/disable. Wire: `split_enable:rx,true|false;`
    SplitEnable { state: bool },
    /// TX drive level 0–100. Wire: `drive:rx,<level>;`
    Drive { level: u8 },
    /// Start RX audio stream. Wire: `audio_start:rx;`
    AudioStart,
    /// Stop RX audio stream. Wire: `audio_stop:rx;`
    AudioStop,
    /// Set audio sample rate. Wire: `audio_samplerate:rate;`
    AudioSampleRate { rate: u32 },
    /// Request RX audio stream sample type. Wire: `audio_stream_sample_type:<int16|int24|int32|float32>;`
    /// (a string on the text channel; the numeric enum is only for binary stream headers).
    AudioStreamSampleType { type_: &'static str },
    /// Request RX audio stream channel count. Wire: `audio_stream_channels:<n>;`
    AudioStreamChannels { channels: u32 },
    /// Halt: unkey the transmitter (RX audio keeps streaming).
    Halt,
    /// Set local TX arming state (client-side, not sent to server).
    SetArmed { armed: bool },
    /// Encode + transmit a message on the next TX slot (arm-gated, half-duplex).
    TxMessage { message: String, freq_hz: f32 },
}

impl TciCommand {
    /// Serialize the command to its wire-text form.
    ///
    /// Returns `None` if the command is unsafe to send (e.g. unsanitized
    /// modulation containing reserved characters `;`, `,`, `:`).
    pub fn to_wire(&self) -> Option<String> {
        match self {
            TciCommand::VfoFreq { freq } => Some(format!("vfo:{TCI_RX},{TCI_CHAN},{freq};")),
            TciCommand::VfoQuery => Some(format!("vfo:{TCI_RX},{TCI_CHAN};")),
            TciCommand::Modulation { mode } => {
                // Reserved characters `;`, `,`, `:` cannot appear in command
                // args. Reject anything containing them.
                if mode.contains([';', ',', ':']) || mode.is_empty() {
                    return None;
                }
                Some(format!("modulation:{TCI_RX},{mode};"))
            }
            TciCommand::Trx { state, source } => {
                if *state {
                    Some(format!("trx:{TCI_RX},true,{};", source.as_str()))
                } else {
                    Some(format!("trx:{TCI_RX},false;"))
                }
            }
            TciCommand::SplitEnable { state } => Some(format!(
                "split_enable:{TCI_RX},{};",
                if *state { "true" } else { "false" }
            )),
            TciCommand::Drive { level } => {
                if *level > 100 {
                    return None;
                }
                Some(format!("drive:{TCI_RX},{level};"))
            }
            TciCommand::AudioStart => Some(format!("audio_start:{TCI_RX};")),
            TciCommand::AudioStop => Some(format!("audio_stop:{TCI_RX};")),
            TciCommand::AudioSampleRate { rate } => Some(format!("audio_samplerate:{rate};")),
            TciCommand::AudioStreamSampleType { type_ } => {
                Some(format!("audio_stream_sample_type:{type_};"))
            }
            TciCommand::AudioStreamChannels { channels } => {
                Some(format!("audio_stream_channels:{channels};"))
            }
            TciCommand::Halt => Some(format!("trx:{TCI_RX},false;")),
            TciCommand::SetArmed { .. } => None, // client-local, not sent to server
            TciCommand::TxMessage { .. } => None, // handled internally, not a wire command
        }
    }
}

/// Events received from the TCI server.
#[derive(Debug, Clone, PartialEq)]
pub enum TciEvent {
    Connected,
    Disconnected,
    /// Server announced readiness (protocol version, capabilities).
    Ready {
        protocol: String,
    },
    /// RX audio frame received (decodes delivered via decode channel).
    AudioRx,
    /// RX audio stream stopped.
    AudioStop,
    VfoFreq {
        freq: u64,
    },
    Modulation {
        mode: String,
    },
    Trx {
        state: bool,
    },
    TxEnable {
        enabled: bool,
    },
    ReceiveOnly {
        receive_only: bool,
    },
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

/// Parsed TCI 2.1 binary audio `Stream` header (64 bytes).
///
/// Layout (little-endian):
///   offset 0..4   payload_length (u32 LE) — bytes of audio payload after header
///   offset 4..8   stream_type (u32 LE)    — 1=RX_AUDIO_STREAM, 2=TX_AUDIO_STREAM
///   offset 8..12  sample_rate (u32 LE)    — e.g. 12000
///   offset 12..16 format (u32 LE)         — 0=int16, 3=float32 (TCI 2.1)
///   offset 16..20 channels (u32 LE)       — 1=mono, 2=stereo
///   offset 20..64 reserved / padding
///
/// NOTE: This layout matches the TCI 2.1 binary frame convention as
/// implemented by AetherSDR. Verify against the live server if decoding
/// produces garbage.
#[derive(Debug, Clone, Copy)]
pub struct StreamHeader {
    pub payload_length: u32,
    pub stream_type: u32,
    pub sample_rate: u32,
    pub format: u32,
    pub channels: u32,
}

impl StreamHeader {
    /// Parse a 64-byte header from the start of a binary frame.
    pub fn parse(bytes: &[u8]) -> Option<Self> {
        if bytes.len() < STREAM_HEADER_SIZE {
            return None;
        }
        let payload_length = u32::from_le_bytes(bytes[0..4].try_into().ok()?);
        let stream_type = u32::from_le_bytes(bytes[4..8].try_into().ok()?);
        let sample_rate = u32::from_le_bytes(bytes[8..12].try_into().ok()?);
        let format = u32::from_le_bytes(bytes[12..16].try_into().ok()?);
        let channels = u32::from_le_bytes(bytes[16..20].try_into().ok()?);
        Some(Self {
            payload_length,
            stream_type,
            sample_rate,
            format,
            channels,
        })
    }
}

/// Convert raw binary audio payload to f32 mono samples based on header.
pub fn stream_payload_to_f32_mono(header: &StreamHeader, payload: &[u8]) -> Option<Vec<f32>> {
    if payload.len() < header.payload_length as usize {
        return None;
    }
    let payload = &payload[..header.payload_length as usize];

    match (header.format, header.channels) {
        (AUDIO_FORMAT_INT16, 1) => {
            let mut out = Vec::with_capacity(payload.len() / 2);
            for chunk in payload.chunks(2) {
                if chunk.len() < 2 {
                    break;
                }
                let v = i16::from_le_bytes([chunk[0], chunk[1]]);
                out.push(v as f32 / 32768.0);
            }
            Some(out)
        }
        (AUDIO_FORMAT_INT16, 2) => {
            let mut out = Vec::with_capacity(payload.len() / 4);
            for chunk in payload.chunks(4) {
                if chunk.len() < 4 {
                    break;
                }
                let l = i16::from_le_bytes([chunk[0], chunk[1]]) as f32 / 32768.0;
                let r = i16::from_le_bytes([chunk[2], chunk[3]]) as f32 / 32768.0;
                out.push((l + r) / 2.0);
            }
            Some(out)
        }
        (AUDIO_FORMAT_FLOAT32, 1) => {
            let mut out = Vec::with_capacity(payload.len() / 4);
            for chunk in payload.chunks(4) {
                if chunk.len() < 4 {
                    break;
                }
                out.push(f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]));
            }
            Some(out)
        }
        (AUDIO_FORMAT_FLOAT32, 2) => {
            let mut out = Vec::with_capacity(payload.len() / 8);
            for chunk in payload.chunks(8) {
                if chunk.len() < 8 {
                    break;
                }
                let l = f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
                let r = f32::from_le_bytes([chunk[4], chunk[5], chunk[6], chunk[7]]);
                out.push((l + r) / 2.0);
            }
            Some(out)
        }
        _ => None,
    }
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

/// Build a TCI 2.1 TX audio binary frame: 64-byte header + int16 mono payload.
pub fn build_tx_audio_frame(sample_rate: u32, samples: &[f32]) -> Vec<u8> {
    let pcm = f32_to_i16_le(samples);
    let mut frame = Vec::with_capacity(STREAM_HEADER_SIZE + pcm.len());
    // header
    frame.extend_from_slice(&(pcm.len() as u32).to_le_bytes()); // payload_length
    frame.extend_from_slice(&STREAM_TYPE_TX_AUDIO.to_le_bytes()); // stream_type
    frame.extend_from_slice(&sample_rate.to_le_bytes()); // sample_rate
    frame.extend_from_slice(&AUDIO_FORMAT_INT16.to_le_bytes()); // format
    frame.extend_from_slice(&1u32.to_le_bytes()); // channels (mono)
    frame.resize(STREAM_HEADER_SIZE, 0); // reserved padding
                                         // payload
    frame.extend_from_slice(&pcm);
    frame
}

/// Synchronous TCI client state machine.
///
/// Holds the FT8/FT4 session, RX audio slot buffer, arming state, and
/// negotiated audio format. No I/O is performed here — callers drive it
/// via methods and feed it audio samples from the WebSocket binary frames.
pub struct TciClient {
    config: TciConfig,
    session: Session,
    armed: bool,
    /// Server reports TX enabled (from `tx_enable` notification).
    tx_enabled: bool,
    /// Server reports receive-only mode (from `receive_only` notification).
    receive_only: bool,
    /// Currently keyed (locally tracked).
    transmitting: bool,
    samples_per_slot: usize,
    rx_buffer: Vec<f32>,
    /// UTC seconds (f32, grid-aligned) at the start of `rx_buffer[0]`.
    buffer_start_utc: Option<f32>,
    slot_index: u32,
    /// Negotiated RX audio sample rate (from server header / init).
    audio_sample_rate: u32,
    /// Negotiated RX audio format.
    audio_format: u32,
    /// Negotiated RX audio channels.
    audio_channels: u32,
}

impl TciClient {
    pub fn new(config: TciConfig) -> Self {
        let session = Session::with_mode(config.my_call.as_deref(), config.depth, config.mode);
        let period = session.period_seconds();
        let samples_per_slot = (period * config.sample_rate as f32).round() as usize;
        let sample_rate = config.sample_rate;
        Self {
            config,
            session,
            armed: false,
            tx_enabled: false,
            receive_only: false,
            transmitting: false,
            samples_per_slot,
            rx_buffer: Vec::new(),
            buffer_start_utc: None,
            slot_index: 0,
            audio_sample_rate: sample_rate,
            audio_format: AUDIO_FORMAT_INT16,
            audio_channels: 1,
        }
    }

    /// Enable or disable TX arming. TX is only allowed when armed.
    pub fn set_armed(&mut self, armed: bool) {
        self.armed = armed;
        if !armed {
            self.transmitting = false;
        }
    }

    pub fn is_armed(&self) -> bool {
        self.armed
    }

    pub fn is_transmitting(&self) -> bool {
        self.transmitting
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

    /// Check whether TX is permitted right now (armed + server allows + not already transmitting).
    pub fn tx_allowed(&self) -> bool {
        self.tx_permitted() && !self.transmitting
    }

    /// Armed, server TX-enabled and not receive-only (ignores in-progress TX).
    fn tx_permitted(&self) -> bool {
        self.armed && self.tx_enabled && !self.receive_only
    }

    /// Encode a message for TX. Returns f32 audio at `config.sample_rate`.
    /// Arm-gated: returns `EncodeError::Message` if not armed.
    pub fn encode_tx(&self, message: &str, freq_hz: f32) -> Result<Vec<f32>, EncodeError> {
        if !self.tx_permitted() {
            return Err(EncodeError::Message(
                "TX not permitted (not armed / TX disabled / receive-only)".into(),
            ));
        }
        self.session
            .encode_message(message, freq_hz, self.config.sample_rate)
    }

    /// Feed RX audio samples (f32, mono, at `audio_sample_rate`).
    /// Returns decodes from any completed slots.
    pub fn feed_rx_audio(&mut self, samples: &[f32]) -> Vec<Decode> {
        let mut decodes = Vec::new();
        let mut remaining = samples;

        while !remaining.is_empty() {
            // Initialize buffer start time on first audio, snapped to the UTC slot grid.
            if self.buffer_start_utc.is_none() {
                let now = Self::utc_seconds_now_f32();
                let period = self.session.period_seconds();
                let grid_start = (now / period).floor() * period;
                self.buffer_start_utc = Some(grid_start.max(0.0));
            }

            let space = self.samples_per_slot - self.rx_buffer.len();
            let take = remaining.len().min(space);
            self.rx_buffer.extend_from_slice(&remaining[..take]);
            remaining = &remaining[take..];

            if self.rx_buffer.len() == self.samples_per_slot {
                let slot = std::mem::take(&mut self.rx_buffer);
                let utc = self.current_slot_utc();
                let decodes_result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    self.session
                        .decode_window(&slot, self.audio_sample_rate, utc)
                }));
                match decodes_result {
                    Ok(d) => decodes.extend(d),
                    Err(_) => {
                        // decode_window panicked — reset slot state to avoid wedging.
                        self.rx_buffer = slot;
                        break;
                    }
                }
                self.advance_slot();
            }
        }

        decodes
    }

    /// UTC seconds (f32, grid-aligned) for the current slot boundary.
    fn current_slot_utc(&self) -> u32 {
        let start = self.buffer_start_utc.unwrap_or(0.0);
        let period = self.session.period_seconds();
        let utc = (start + self.slot_index as f32 * period).round().max(0.0);
        (utc as u32) % 86400
    }

    fn advance_slot(&mut self) {
        self.slot_index += 1;
        // Reset counters periodically to keep UTC math stable over long runs.
        if self.slot_index > 100_000 {
            self.slot_index = 0;
            let now = Self::utc_seconds_now_f32();
            let period = self.session.period_seconds();
            let grid_start = (now / period).floor() * period;
            self.buffer_start_utc = Some(grid_start.max(0.0));
        }
    }

    /// UTC seconds since midnight right now (f32).
    fn utc_seconds_now_f32() -> f32 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| {
                let secs = d.as_secs() as f64;
                let subsec = d.subsec_nanos() as f64 / 1_000_000_000.0;
                ((secs + subsec) % 86400.0) as f32
            })
            .unwrap_or(0.0)
    }

    /// UTC seconds when the next TX slot starts (for scheduling TX audio).
    /// For FT4 (7.5 s) returns a value with .5 fractional — callers should
    /// use f32 arithmetic.
    pub fn next_tx_slot_f32(&self) -> f32 {
        let now = Self::utc_seconds_now_f32();
        let period = self.session.period_seconds();
        let next = ((now / period).floor() + 1.0) * period;
        next % 86400.0
    }

    /// Duration of one slot in seconds.
    pub fn period_seconds(&self) -> f32 {
        self.session.period_seconds()
    }

    /// Update negotiated audio parameters from a received stream header.
    pub fn apply_stream_header(&mut self, header: &StreamHeader) {
        self.audio_sample_rate = header.sample_rate;
        self.audio_format = header.format;
        self.audio_channels = header.channels;
    }

    /// Record that the server unkeyed us.
    pub fn set_transmitting(&mut self, state: bool) {
        self.transmitting = state;
    }
}

/// Encode a TCI text command to a wire string.
pub fn encode_command(cmd: &TciCommand) -> Option<String> {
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
        "tx_enable" => {
            let parts: Vec<&str> = args.split(',').collect();
            if parts.len() >= 2 {
                let enabled = parts[1].eq_ignore_ascii_case("true");
                return Some(TciEvent::TxEnable { enabled });
            }
            None
        }
        "receive_only" => {
            let parts: Vec<&str> = args.split(',').collect();
            if parts.len() >= 2 {
                let receive_only = parts[1].eq_ignore_ascii_case("true");
                return Some(TciEvent::ReceiveOnly { receive_only });
            }
            None
        }
        "ready" => {
            let parts: Vec<&str> = args.split(',').collect();
            let protocol = parts.first().map(|s| s.to_string()).unwrap_or_default();
            Some(TciEvent::Ready { protocol })
        }
        "audio_start" => Some(TciEvent::AudioRx),
        "audio_stop" => Some(TciEvent::AudioStop),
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

    /// Capacity of the bounded command / audio / event / decode channels.
    const CHANNEL_CAP: usize = 256;
    /// Timeout applied to every WebSocket send.
    const SEND_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(5);
    /// Timeout for establishing a WebSocket connection.
    const CONNECT_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(10);
    /// Reconnect backoff bounds.
    const BACKOFF_MIN: std::time::Duration = std::time::Duration::from_secs(1);
    const BACKOFF_MAX: std::time::Duration = std::time::Duration::from_secs(30);

    type Sink = futures::stream::SplitSink<WsStream, Message>;
    type Stream = futures::stream::SplitStream<WsStream>;

    /// `sink.send_t(msg)`: send with a timeout so a stalled peer cannot hang the task.
    trait TimedSend {
        async fn send_t(&mut self, msg: Message) -> Result<(), String>;
    }

    impl TimedSend for Sink {
        async fn send_t(&mut self, msg: Message) -> Result<(), String> {
            match tokio::time::timeout(SEND_TIMEOUT, self.send(msg)).await {
                Ok(r) => r.map_err(|e| e.to_string()),
                Err(_) => Err("send timed out".to_string()),
            }
        }
    }

    /// Handle returned by [`connect`]: send commands, receive events and decodes.
    ///
    /// All channels are bounded. Use `try_send` on the senders; a full queue
    /// means the connection is stalled and the message is rejected rather than
    /// buffered without limit. Events/decodes are dropped if the consumer lags.
    pub struct TciHandle {
        /// Send text commands to the TCI server.
        pub command_tx: mpsc::Sender<TciCommand>,
        /// Send binary audio frames to the TCI server (TX audio).
        pub audio_tx: mpsc::Sender<Vec<u8>>,
        /// Receive events from the TCI server.
        pub event_rx: mpsc::Receiver<TciEvent>,
        /// Receive decodes from the FT8/FT4 session.
        pub decode_rx: mpsc::Receiver<Vec<Decode>>,
    }

    /// Open a WebSocket and send the init sequence.
    async fn open_session(config: &TciConfig) -> Result<(Sink, Stream), TciError> {
        let url = format!("ws://{}:{}", config.host, config.port);
        let (ws_stream, _) = tokio::time::timeout(CONNECT_TIMEOUT, connect_async(url))
            .await
            .map_err(|_| TciError::Connection("connect timed out".into()))?
            .map_err(|e| TciError::Connection(e.to_string()))?;
        let (mut sink, stream) = ws_stream.split();

        // Request int16 mono audio, sample rate, modulation, then start audio.
        let init_cmds = [
            TciCommand::AudioStreamSampleType { type_: "int16" },
            TciCommand::AudioStreamChannels { channels: 1 },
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
            let wire = cmd
                .to_wire()
                .ok_or_else(|| TciError::Protocol("invalid init command".into()))?;
            sink.send_t(Message::Text(wire))
                .await
                .map_err(TciError::Send)?;
        }
        Ok((sink, stream))
    }

    /// Connect to the TCI server and run the WebSocket loop in the background.
    ///
    /// The first connection failure is returned. After that the background task
    /// reconnects automatically with exponential backoff (1s..30s) until the
    /// handle's `command_tx` is dropped. Each reconnect starts **disarmed** and
    /// unkeyed. `Disconnected` / `Connected` events mark each cycle.
    pub async fn connect(
        config: TciConfig,
    ) -> Result<(TciHandle, tokio::task::JoinHandle<Result<(), TciError>>), TciError> {
        let (sink, stream) = open_session(&config).await?;

        let (command_tx, mut command_rx) = mpsc::channel::<TciCommand>(CHANNEL_CAP);
        let (audio_tx, mut audio_rx) = mpsc::channel::<Vec<u8>>(CHANNEL_CAP);
        let (event_tx, event_rx) = mpsc::channel::<TciEvent>(CHANNEL_CAP);
        let (decode_tx, decode_rx) = mpsc::channel::<Vec<Decode>>(CHANNEL_CAP);

        let task = tokio::spawn(async move {
            let mut conn = Some((sink, stream));
            let mut backoff = BACKOFF_MIN;
            loop {
                let (mut sink, mut stream) = match conn.take() {
                    Some(c) => c,
                    None => match open_session(&config).await {
                        Ok(c) => {
                            backoff = BACKOFF_MIN;
                            c
                        }
                        Err(e) => {
                            let _ = event_tx.try_send(TciEvent::Error(format!(
                                "reconnect failed: {e}; retrying in {}s",
                                backoff.as_secs()
                            )));
                            // Stop retrying once the caller has gone away.
                            tokio::select! {
                                _ = tokio::time::sleep(backoff) => {}
                                _ = command_tx_closed(&mut command_rx) => {
                                    return Ok(());
                                }
                            }
                            backoff = (backoff * 2).min(BACKOFF_MAX);
                            continue;
                        }
                    },
                };
                // Fresh client per connection: disarmed, unkeyed.
                let mut client = TciClient::new(config.clone());
                let result = run_loop(
                    &mut sink,
                    &mut stream,
                    &mut command_rx,
                    &mut audio_rx,
                    &event_tx,
                    &decode_tx,
                    &mut client,
                )
                .await;
                // Always unkey + stop audio on exit.
                let _ = sink
                    .send_t(Message::Text(format!("trx:{TCI_RX},false;")))
                    .await;
                let _ = sink
                    .send_t(Message::Text(format!("audio_stop:{TCI_RX};")))
                    .await;
                let _ = event_tx.try_send(TciEvent::Disconnected);
                match result {
                    Ok(true) => return Ok(()), // caller dropped the handle
                    Ok(false) => {}
                    Err(e) => {
                        let _ = event_tx
                            .try_send(TciEvent::Error(format!("connection error: {e}")));
                    }
                }
                tokio::time::sleep(backoff).await;
                backoff = (backoff * 2).min(BACKOFF_MAX);
            }
        });

        let handle = TciHandle {
            command_tx,
            audio_tx,
            event_rx,
            decode_rx,
        };

        Ok((handle, task))
    }

    /// Resolves when the command sender side has been dropped (queued
    /// commands are discarded: nothing should be replayed after a reconnect).
    async fn command_tx_closed(rx: &mut mpsc::Receiver<TciCommand>) {
        while rx.recv().await.is_some() {}
    }

    /// Sleep `secs`, but react to `SetArmed{false}` / `Halt` immediately by
    /// unkeying. Returns Ok(true) if the TX was cancelled. Other commands that
    /// arrive meanwhile are dropped except harmless non-TX ones, which are sent.
    async fn interruptible_sleep(
        secs: f32,
        command_rx: &mut mpsc::Receiver<TciCommand>,
        client: &mut TciClient,
        sink: &mut Sink,
        event_tx: &mpsc::Sender<TciEvent>,
    ) -> Result<bool, TciError> {
        let sleep = tokio::time::sleep(std::time::Duration::from_secs_f32(secs.max(0.0)));
        tokio::pin!(sleep);
        loop {
            tokio::select! {
                _ = &mut sleep => return Ok(false),
                cmd = command_rx.recv() => {
                    match cmd {
                        None => return Ok(true),
                        Some(TciCommand::SetArmed { armed: true }) => client.set_armed(true),
                        Some(c @ (TciCommand::SetArmed { armed: false } | TciCommand::Halt)) => {
                            if let TciCommand::SetArmed { armed } = c {
                                client.set_armed(armed);
                            }
                            sink.send_t(Message::Text(format!("trx:{TCI_RX},false;")))
                                .await
                                .map_err(TciError::Send)?;
                            client.set_transmitting(false);
                            let _ = event_tx.try_send(TciEvent::Trx { state: false });
                            return Ok(true);
                        }
                        Some(_) => {
                            let _ = event_tx.try_send(TciEvent::Error(
                                "command ignored: TX in progress".into(),
                            ));
                        }
                    }
                }
            }
        }
    }

    async fn run_loop(
        sink: &mut Sink,
        stream: &mut Stream,
        command_rx: &mut mpsc::Receiver<TciCommand>,
        audio_rx: &mut mpsc::Receiver<Vec<u8>>,
        event_tx: &mpsc::Sender<TciEvent>,
        decode_tx: &mpsc::Sender<Vec<Decode>>,
        client: &mut TciClient,
    ) -> Result<bool, TciError> {
        let _ = event_tx.try_send(TciEvent::Connected);

        loop {
            tokio::select! {
                // Incoming WebSocket messages (RX audio or text notifications).
                msg = stream.next() => {
                    match msg {
                        Some(Ok(msg)) => match msg {
                            Message::Text(text) => {
                                for event in parse_notifications(&text) {
                                    // Update client state from server notifications.
                                    match &event {
                                        TciEvent::TxEnable { enabled } => {
                                            client.tx_enabled = *enabled;
                                        }
                                        TciEvent::ReceiveOnly { receive_only } => {
                                            client.receive_only = *receive_only;
                                        }
                                        TciEvent::Trx { state } => {
                                            client.set_transmitting(*state);
                                        }
                                        _ => {}
                                    }
                                    let _ = event_tx.try_send(event.clone());
                                }
                            }
                            Message::Binary(bytes) => {
                                if let Some(header) = StreamHeader::parse(&bytes) {
                                    // Update negotiated audio params.
                                    client.apply_stream_header(&header);
                                    // Only process RX audio stream type.
                                    if header.stream_type == STREAM_TYPE_RX_AUDIO {
                                        if let Some(samples) =
                                            stream_payload_to_f32_mono(&header, &bytes)
                                        {
                                            // Half-duplex: don't decode while transmitting.
                                            if !client.transmitting {
                                                let decodes =
                                                    client.feed_rx_audio(&samples);
                                                if !decodes.is_empty() {
                                                    let _ = decode_tx.try_send(decodes);
                                                }
                                            }
                                            let _ = event_tx.try_send(TciEvent::AudioRx);
                                        }
                                    }
                                }
                            }
                            Message::Close(_) => {
                                return Ok(false);
                            }
                            Message::Ping(_) => {
                                // tungstenite auto-responds; ignore.
                            }
                            Message::Pong(_) => {}
                            _ => {}
                        },
                        Some(Err(e)) => {
                            return Err(TciError::Recv(e.to_string()));
                        }
                        None => {
                            return Ok(false);
                        }
                    }
                }
                // Outgoing text commands from the caller.
                cmd = command_rx.recv() => {
                    // Handle dropped: shut down (caller unkeys on exit).
                    let Some(cmd) = cmd else { return Ok(true) };
                    // Arm-gate TX commands.
                    let is_tx_cmd = matches!(
                        &cmd,
                        TciCommand::Trx { state: true, .. }
                            | TciCommand::Drive { .. }
                            | TciCommand::TxMessage { .. }
                    );
                    if is_tx_cmd && !client.tx_allowed() {
                        let _ = event_tx.try_send(TciEvent::Error(
                            "TX not permitted (not armed / receive-only / transmitting)".into()
                        ));
                        continue;
                    }
                    match cmd {
                        TciCommand::SetArmed { armed } => {
                            client.set_armed(armed);
                            if !armed {
                                // Disarming must also unkey and stop any TX audio.
                                sink.send_t(Message::Text(format!("trx:{TCI_RX},false;")))
                                    .await
                                    .map_err(TciError::Send)?;
                            }
                            let _ = event_tx.try_send(TciEvent::Trx {
                                state: client.is_transmitting(),
                            });
                        }
                        TciCommand::TxMessage { message, freq_hz } => {
                            // Encode first (arm-gated); never key before we have audio.
                            let audio = match client.encode_tx(&message, freq_hz) {
                                Ok(a) => a,
                                Err(e) => {
                                    let _ = event_tx.try_send(TciEvent::Error(format!(
                                        "encode failed: {e}"
                                    )));
                                    continue;
                                }
                            };

                            // Wait for the next TX slot boundary while UNKEYED,
                            // staying responsive to disarm/halt.
                            let next_slot = client.next_tx_slot_f32();
                            let now = TciClient::utc_seconds_now_f32();
                            let wait_secs = (next_slot - now).rem_euclid(86400.0);
                            if interruptible_sleep(wait_secs, command_rx, client, sink, event_tx).await? {
                                continue;
                            }
                            if !client.tx_permitted() {
                                let _ = event_tx.try_send(TciEvent::Error(
                                    "TX no longer permitted at slot start".into(),
                                ));
                                continue;
                            }

                            // Key up with TCI audio source, then send audio.
                            let wire = TciCommand::Trx {
                                state: true,
                                source: TrxSource::Tci,
                            }
                            .to_wire()
                            .ok_or_else(|| {
                                TciError::Protocol("invalid trx command".into())
                            })?;
                            sink.send_t(Message::Text(wire))
                                .await
                                .map_err(TciError::Send)?;
                            client.set_transmitting(true);
                            let _ = event_tx.try_send(TciEvent::Trx { state: true });

                            let frame =
                                build_tx_audio_frame(client.audio_sample_rate, &audio);
                            sink.send_t(Message::Binary(frame))
                                .await
                                .map_err(TciError::Send)?;

                            // Wait for the audio duration (interruptible), then unkey.
                            let duration_secs =
                                audio.len() as f32 / client.audio_sample_rate as f32;
                            if interruptible_sleep(duration_secs, command_rx, client, sink, event_tx).await? {
                                continue;
                            }

                            let _ = sink
                                .send_t(Message::Text(format!(
                                    "trx:{TCI_RX},false;"
                                )))
                                .await;
                            client.set_transmitting(false);
                            let _ = event_tx.try_send(TciEvent::Trx { state: false });
                        }
                        TciCommand::Halt => {
                            sink.send_t(Message::Text(format!("trx:{TCI_RX},false;")))
                                .await
                                .map_err(TciError::Send)?;
                            client.set_transmitting(false);
                            let _ = event_tx.try_send(TciEvent::Trx { state: false });
                        }
                        cmd => {
                            let wire = cmd
                                .to_wire()
                                .ok_or_else(|| TciError::Protocol("invalid command".into()))?;
                            sink.send_t(Message::Text(wire))
                                .await
                                .map_err(TciError::Send)?;
                        }
                    }
                }
                // Outgoing binary audio frames from the caller (TX audio queue).
                Some(frame) = audio_rx.recv() => {
                    // Raw TX frames only while keyed and still permitted.
                    if !(client.is_transmitting() && client.tx_permitted()) {
                        let _ = event_tx.try_send(TciEvent::Error(
                            "dropped raw TX audio: not keyed/armed".into(),
                        ));
                        continue;
                    }
                    sink.send_t(Message::Binary(frame))
                        .await
                        .map_err(TciError::Send)?;
                }
            }
        }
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
            Some("vfo:0,0,14074000;".to_string())
        );
        assert_eq!(TciCommand::VfoQuery.to_wire(), Some("vfo:0,0;".to_string()));
        assert_eq!(
            TciCommand::Modulation {
                mode: "DIGU".to_string()
            }
            .to_wire(),
            Some("modulation:0,DIGU;".to_string())
        );
        // trx with TCI source now includes `,tci`
        assert_eq!(
            TciCommand::Trx {
                state: true,
                source: TrxSource::Tci,
            }
            .to_wire(),
            Some("trx:0,true,tci;".to_string())
        );
        assert_eq!(
            TciCommand::Trx {
                state: false,
                source: TrxSource::Tci,
            }
            .to_wire(),
            Some("trx:0,false;".to_string())
        );
        assert_eq!(
            TciCommand::SplitEnable { state: true }.to_wire(),
            Some("split_enable:0,true;".to_string())
        );
        // drive is now 0-100 integer, prefixed with rx
        assert_eq!(
            TciCommand::Drive { level: 75 }.to_wire(),
            Some("drive:0,75;".to_string())
        );
        assert_eq!(
            TciCommand::AudioStart.to_wire(),
            Some("audio_start:0;".to_string())
        );
        assert_eq!(
            TciCommand::AudioStop.to_wire(),
            Some("audio_stop:0;".to_string())
        );
        assert_eq!(
            TciCommand::AudioSampleRate { rate: 12000 }.to_wire(),
            Some("audio_samplerate:12000;".to_string())
        );
        // Halt only unkeys; RX audio stays running.
        assert_eq!(
            TciCommand::Halt.to_wire(),
            Some("trx:0,false;".to_string())
        );
        assert_eq!(
            TciCommand::AudioStreamSampleType { type_: "int16" }.to_wire(),
            Some("audio_stream_sample_type:int16;".to_string())
        );
    }

    #[test]
    fn modulation_rejects_reserved_chars() {
        assert!(TciCommand::Modulation {
            mode: "DIGU;".to_string()
        }
        .to_wire()
        .is_none());
        assert!(TciCommand::Modulation {
            mode: "DIGU,".to_string()
        }
        .to_wire()
        .is_none());
        assert!(TciCommand::Modulation {
            mode: "DIGU:".to_string()
        }
        .to_wire()
        .is_none());
        assert!(TciCommand::Modulation {
            mode: "".to_string()
        }
        .to_wire()
        .is_none());
        assert!(TciCommand::Modulation {
            mode: "DIGU".to_string()
        }
        .to_wire()
        .is_some());
    }

    #[test]
    fn drive_clamps_0_100() {
        assert!(TciCommand::Drive { level: 101 }.to_wire().is_none());
        assert!(TciCommand::Drive { level: 0 }.to_wire().is_some());
        assert!(TciCommand::Drive { level: 100 }.to_wire().is_some());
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
    fn parse_notification_tx_enable_and_receive_only() {
        let events = parse_notifications("tx_enable:0,true;");
        assert_eq!(events, vec![TciEvent::TxEnable { enabled: true }]);

        let events = parse_notifications("receive_only:0,true;");
        assert_eq!(events, vec![TciEvent::ReceiveOnly { receive_only: true }]);
    }

    #[test]
    fn parse_notification_ready() {
        let events = parse_notifications("ready:2.1;");
        assert_eq!(
            events,
            vec![TciEvent::Ready {
                protocol: "2.1".to_string()
            }]
        );
    }

    #[test]
    fn parse_notification_audio_stop() {
        let events = parse_notifications("audio_stop:0;");
        assert_eq!(events, vec![TciEvent::AudioStop]);
    }

    #[test]
    fn parse_multiple_notifications() {
        let events = parse_notifications("vfo:0,0,14074000;modulation:0,DIGU;trx:0,true;");
        assert_eq!(events.len(), 3);
    }

    #[test]
    fn stream_header_parse() {
        // Build a synthetic 64-byte header: length=1000, type=1(RX), rate=12000,
        // format=0(int16), channels=1(mono), rest zero.
        let mut bytes = vec![0u8; STREAM_HEADER_SIZE];
        bytes[0..4].copy_from_slice(&1000u32.to_le_bytes());
        bytes[4..8].copy_from_slice(&1u32.to_le_bytes());
        bytes[8..12].copy_from_slice(&12000u32.to_le_bytes());
        bytes[12..16].copy_from_slice(&AUDIO_FORMAT_INT16.to_le_bytes());
        bytes[16..20].copy_from_slice(&1u32.to_le_bytes());

        let header = StreamHeader::parse(&bytes).expect("header parse");
        assert_eq!(header.payload_length, 1000);
        assert_eq!(header.stream_type, STREAM_TYPE_RX_AUDIO);
        assert_eq!(header.sample_rate, 12000);
        assert_eq!(header.format, AUDIO_FORMAT_INT16);
        assert_eq!(header.channels, 1);
    }

    #[test]
    fn stream_header_too_short() {
        let bytes = vec![0u8; 10];
        assert!(StreamHeader::parse(&bytes).is_none());
    }

    #[test]
    fn int16_mono_to_f32() {
        let header = StreamHeader {
            payload_length: 4,
            stream_type: STREAM_TYPE_RX_AUDIO,
            sample_rate: 12000,
            format: AUDIO_FORMAT_INT16,
            channels: 1,
        };
        // int16 values 32767, -32768 → f32 1.0, -1.0
        let payload = vec![0xff, 0x7f, 0x00, 0x80];
        let samples = stream_payload_to_f32_mono(&header, &payload).expect("convert");
        assert_eq!(samples.len(), 2);
        assert!((samples[0] - 1.0).abs() < 0.001);
        assert!((samples[1] - (-1.0)).abs() < 0.001);
    }

    #[test]
    fn float32_stereo_downmix() {
        let header = StreamHeader {
            payload_length: 16,
            stream_type: STREAM_TYPE_RX_AUDIO,
            sample_rate: 12000,
            format: AUDIO_FORMAT_FLOAT32,
            channels: 2,
        };
        // L=1.0,R=0.0,L=-1.0,R=0.0 → downmix 0.5, -0.5
        let mut payload = Vec::new();
        payload.extend_from_slice(&1.0f32.to_le_bytes());
        payload.extend_from_slice(&0.0f32.to_le_bytes());
        payload.extend_from_slice(&(-1.0f32).to_le_bytes());
        payload.extend_from_slice(&0.0f32.to_le_bytes());
        let samples = stream_payload_to_f32_mono(&header, &payload).expect("convert");
        assert_eq!(samples.len(), 2);
        assert!((samples[0] - 0.5).abs() < 0.001);
        assert!((samples[1] - (-0.5)).abs() < 0.001);
    }

    #[test]
    fn f32_to_i16_le_roundtrip() {
        let f32_samples: Vec<f32> = vec![0.0, 0.5, -0.5, 1.0, -1.0, 0.12345];
        let bytes = f32_to_i16_le(&f32_samples);
        assert_eq!(bytes.len(), f32_samples.len() * 2);
    }

    #[test]
    fn build_tx_audio_frame_has_header() {
        let samples: Vec<f32> = vec![0.0; 2400]; // 0.2 s at 12 kHz
        let frame = build_tx_audio_frame(12000, &samples);
        assert!(frame.len() >= STREAM_HEADER_SIZE);
        let header = StreamHeader::parse(&frame).expect("frame header");
        assert_eq!(header.stream_type, STREAM_TYPE_TX_AUDIO);
        assert_eq!(header.format, AUDIO_FORMAT_INT16);
        assert_eq!(header.channels, 1);
        assert_eq!(header.sample_rate, 12000);
        assert_eq!(header.payload_length, (samples.len() * 2) as u32);
        assert_eq!(frame.len(), STREAM_HEADER_SIZE + samples.len() * 2);
    }

    #[test]
    fn arming_gates_tx() {
        let config = TciConfig::default();
        let mut client = TciClient::new(config);
        assert!(!client.is_armed());
        assert!(!client.tx_allowed());
        client.set_armed(true);
        assert!(client.is_armed());
        // tx_allowed requires tx_enabled too (server hasn't said yet)
        assert!(!client.tx_allowed());
        client.tx_enabled = true;
        assert!(client.tx_allowed());
        client.set_armed(false);
        assert!(!client.is_armed());
        assert!(!client.tx_allowed());
    }

    #[test]
    fn feed_rx_audio_decodes_full_slots() {
        let config = TciConfig::default();
        let mut client = TciClient::new(config);
        let samples_per_slot = client.samples_per_slot();

        let silence = vec![0.0f32; samples_per_slot];
        let decodes = client.feed_rx_audio(&silence);
        assert!(decodes.is_empty());
        assert_eq!(client.rx_buffer.len(), 0);
    }

    #[test]
    fn feed_rx_audio_buffers_partial() {
        let config = TciConfig::default();
        let mut client = TciClient::new(config);
        let samples_per_slot = client.samples_per_slot();

        let half = vec![0.0f32; samples_per_slot / 2];
        let decodes = client.feed_rx_audio(&half);
        assert!(decodes.is_empty());
        assert_eq!(client.rx_buffer.len(), samples_per_slot / 2);
    }

    #[test]
    fn tx_not_allowed_when_not_armed() {
        let config = TciConfig::default();
        let client = TciClient::new(config);
        assert!(!client.tx_allowed());
    }

    #[test]
    fn tx_not_allowed_when_transmitting() {
        let config = TciConfig::default();
        let mut client = TciClient::new(config);
        client.armed = true;
        client.tx_enabled = true;
        assert!(client.tx_allowed());
        client.transmitting = true;
        assert!(!client.tx_allowed());
    }

    #[test]
    fn ft4_next_tx_slot_f32_has_half_second() {
        let config = TciConfig {
            mode: Mode::Ft4,
            ..Default::default()
        };
        let client = TciClient::new(config);
        let next = client.next_tx_slot_f32();
        // FT4 slots are 7.5 s; fractional part should be 0 or 0.5.
        let frac = (next * 2.0) - (next * 2.0).floor();
        assert!((frac - 0.0).abs() < 0.001 || (frac - 1.0).abs() < 0.001);
    }

    #[test]
    fn encode_tx_blocked_in_receive_only_and_format_values() {
        assert_eq!(AUDIO_FORMAT_INT16, 0);
        assert_eq!(AUDIO_FORMAT_FLOAT32, 3);
        let mut client = TciClient::new(TciConfig::default());
        client.set_armed(true);
        client.tx_enabled = true;
        client.receive_only = true;
        assert!(client.encode_tx("CQ K1ABC FN42", 1500.0).is_err());
    }
}
