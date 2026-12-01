//! Minimal RIFF/WAVE reading and writing for mono audio.
//!
//! Reading: PCM integer (8/16/24/32-bit) or IEEE float (32/64-bit) WAV,
//! **mono only** — stereo or multi-channel files are rejected rather than
//! silently mixed down (silent misreads are worse than a clear error;
//! see W4HO's notes on WAV validation). Unknown extra chunks are skipped.
//! Output samples are `f32` normalized to `[-1.0, 1.0]`.
//!
//! Writing: 16-bit PCM mono.

use std::fmt;
use std::io::{Read, Write};

/// WAV data read from a file.
#[derive(Debug, Clone, PartialEq)]
pub struct Wav {
    pub samples: Vec<f32>,
    pub sample_rate: u32,
}

/// Error reading or writing a WAV file.
#[derive(Debug)]
pub enum WavError {
    Io(std::io::Error),
    /// Not a RIFF/WAVE file, truncated, or unsupported.
    Format(String),
}

impl fmt::Display for WavError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            WavError::Io(e) => write!(f, "io error: {e}"),
            WavError::Format(m) => write!(f, "bad WAV: {m}"),
        }
    }
}

impl std::error::Error for WavError {}

impl From<std::io::Error> for WavError {
    fn from(e: std::io::Error) -> Self {
        WavError::Io(e)
    }
}

fn u16le(b: &[u8]) -> u16 {
    u16::from_le_bytes([b[0], b[1]])
}
fn u32le(b: &[u8]) -> u32 {
    u32::from_le_bytes([b[0], b[1], b[2], b[3]])
}

const WAVE_FORMAT_PCM: u16 = 1;
const WAVE_FORMAT_IEEE_FLOAT: u16 = 3;
const WAVE_FORMAT_EXTENSIBLE: u16 = 0xFFFE;

/// Parse a WAV byte buffer. Rejects non-mono and unsupported encodings.
pub fn parse(data: &[u8]) -> Result<Wav, WavError> {
    if data.len() < 12 || &data[0..4] != b"RIFF" || &data[8..12] != b"WAVE" {
        return Err(WavError::Format("not a RIFF/WAVE file".into()));
    }

    let mut fmt_chunk: Option<&[u8]> = None;
    let mut data_chunk: Option<&[u8]> = None;

    // Walk chunks after the 12-byte RIFF header. Chunks are word-aligned.
    let mut pos = 12usize;
    while pos + 8 <= data.len() {
        let id = &data[pos..pos + 4];
        let size = u32le(&data[pos + 4..pos + 8]) as usize;
        let body_start = pos + 8;
        // Strict: a chunk claiming more bytes than the file holds is a
        // truncated/corrupt file, not something to silently clamp.
        let body_end = body_start
            .checked_add(size)
            .ok_or_else(|| WavError::Format("chunk size overflow".into()))?;
        if body_end > data.len() {
            return Err(WavError::Format(format!(
                "truncated chunk '{}': needs {size} bytes, {} remain",
                String::from_utf8_lossy(id),
                data.len().saturating_sub(body_start)
            )));
        }
        let body = &data[body_start..body_end];
        match id {
            b"fmt " => fmt_chunk = Some(body),
            b"data" => data_chunk = Some(body),
            _ => {} // skip unknown chunks (LIST, fact, cue, …)
        }
        // advance, honoring pad byte for odd sizes
        pos = body_end + (size & 1);
    }

    let fmt = fmt_chunk.ok_or_else(|| WavError::Format("missing fmt chunk".into()))?;
    let samples = data_chunk.ok_or_else(|| WavError::Format("missing data chunk".into()))?;
    if fmt.len() < 16 {
        return Err(WavError::Format("fmt chunk too short".into()));
    }

    let mut format_tag = u16le(&fmt[0..2]);
    let channels = u16le(&fmt[2..4]);
    let sample_rate = u32le(&fmt[4..8]);
    let bits_per_sample = u16le(&fmt[14..16]);

    // WAVE_FORMAT_EXTENSIBLE: real format tag lives in the SubFormat GUID.
    if format_tag == WAVE_FORMAT_EXTENSIBLE && fmt.len() >= 26 {
        format_tag = u16le(&fmt[24..26]);
    }

    if channels != 1 {
        return Err(WavError::Format(format!(
            "expected mono, got {channels} channels (mix down first, e.g. `sox in.wav -c 1 out.wav`)"
        )));
    }
    if sample_rate == 0 {
        return Err(WavError::Format("zero sample rate".into()));
    }

    let bytes_per_sample = (bits_per_sample as usize) / 8;
    if bytes_per_sample == 0 {
        return Err(WavError::Format(format!(
            "unsupported bits per sample: {bits_per_sample}"
        )));
    }
    // Strict: no trailing partial sample.
    if samples.len() % bytes_per_sample != 0 {
        return Err(WavError::Format(format!(
            "data chunk length {} is not a multiple of {bytes_per_sample}",
            samples.len()
        )));
    }

    let out = match (format_tag, bits_per_sample) {
        (WAVE_FORMAT_PCM, 8) => samples
            .iter()
            .map(|&b| (b as f32 - 128.0) / 128.0)
            .collect::<Vec<f32>>(),
        (WAVE_FORMAT_PCM, 16) => samples
            .as_chunks::<2>()
            .0
            .iter()
            .map(|c| i16::from_le_bytes(*c) as f32 / 32768.0)
            .collect(),
        (WAVE_FORMAT_PCM, 24) => samples
            .as_chunks::<3>()
            .0
            .iter()
            .map(|c| {
                let v = (c[0] as i32) | ((c[1] as i32) << 8) | ((c[2] as i32) << 16);
                let v = if v & 0x80_0000 != 0 {
                    v | !0xFF_FFFF
                } else {
                    v
                };
                v as f32 / 8_388_608.0
            })
            .collect(),
        (WAVE_FORMAT_PCM, 32) => samples
            .as_chunks::<4>()
            .0
            .iter()
            .map(|c| i32::from_le_bytes(*c) as f32 / 2_147_483_648.0)
            .collect(),
        (WAVE_FORMAT_IEEE_FLOAT, 32) => samples
            .as_chunks::<4>()
            .0
            .iter()
            .map(|c| f32::from_le_bytes(*c))
            .collect(),
        (WAVE_FORMAT_IEEE_FLOAT, 64) => samples
            .as_chunks::<8>()
            .0
            .iter()
            .map(|c| f64::from_le_bytes(*c) as f32)
            .collect(),
        (tag, bits) => {
            return Err(WavError::Format(format!(
                "unsupported format tag {tag} / {bits}-bit"
            )))
        }
    };

    Ok(Wav {
        samples: out,
        sample_rate,
    })
}

/// Read a WAV file from disk. Rejects stereo/multi-channel.
pub fn read(path: &std::path::Path) -> Result<Wav, WavError> {
    let mut data = Vec::new();
    std::fs::File::open(path)?.read_to_end(&mut data)?;
    parse(&data)
}

/// Serialize mono `f32` samples in `[-1.0, 1.0]` as a 16-bit PCM WAV.
pub fn write_pcm16(sample_rate: u32, samples: &[f32]) -> Vec<u8> {
    let data_len = (samples.len() * 2) as u32;
    let byte_rate = sample_rate * 2;
    let mut out = Vec::with_capacity(44 + data_len as usize);
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&(36 + data_len).to_le_bytes());
    out.extend_from_slice(b"WAVE");
    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&16u32.to_le_bytes()); // fmt chunk size
    out.extend_from_slice(&WAVE_FORMAT_PCM.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes()); // mono
    out.extend_from_slice(&sample_rate.to_le_bytes());
    out.extend_from_slice(&byte_rate.to_le_bytes());
    out.extend_from_slice(&2u16.to_le_bytes()); // block align
    out.extend_from_slice(&16u16.to_le_bytes()); // bits per sample
    out.extend_from_slice(b"data");
    out.extend_from_slice(&data_len.to_le_bytes());
    for &s in samples {
        let v = (s.clamp(-1.0, 1.0) * 32767.0).round() as i16;
        out.extend_from_slice(&v.to_le_bytes());
    }
    out
}

/// Write a 16-bit PCM mono WAV file.
pub fn write_pcm16_file(
    path: &std::path::Path,
    sample_rate: u32,
    samples: &[f32],
) -> Result<(), WavError> {
    let mut f = std::fs::File::create(path)?;
    f.write_all(&write_pcm16(sample_rate, samples))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pcm16_roundtrip() {
        let src = vec![0.0f32, 0.5, -0.5, 1.0, -1.0, 0.25];
        let bytes = write_pcm16(12_000, &src);
        let wav = parse(&bytes).expect("parse own output");
        assert_eq!(wav.sample_rate, 12_000);
        assert_eq!(wav.samples.len(), src.len());
        for (a, b) in src.iter().zip(&wav.samples) {
            assert!((a - b).abs() < 1e-3, "{a} vs {b}");
        }
    }

    #[test]
    fn rejects_stereo() {
        let mut bytes = write_pcm16(12_000, &[0.0, 0.0]);
        // patch channels field to 2
        bytes[22] = 2;
        assert!(parse(&bytes).is_err());
    }

    #[test]
    fn rejects_non_wav() {
        assert!(parse(b"not a wav file at all").is_err());
    }

    #[test]
    fn rejects_truncated_chunk() {
        let mut bytes = write_pcm16(12_000, &[0.0, 0.0, 0.0, 0.0]);
        // claim a data chunk larger than the file, or chop the tail
        let n = bytes.len();
        bytes.truncate(n - 2); // drop half of the last sample
        assert!(parse(&bytes).is_err(), "truncated data chunk must error");
        let mut huge = write_pcm16(12_000, &[0.0, 0.0]);
        let datalen = huge.len() - 44;
        huge[40..44].copy_from_slice(&((datalen as u32 + 8).to_le_bytes())); // data size lies
        assert!(parse(&huge).is_err(), "oversized chunk size must error");
    }
}
