#!/usr/bin/env python3
"""FT8 call-queue companion for WSJT-X / JTDX (attended use only).

Listens to the WSJT-X UDP protocol (schema 3, Qt_5_4 QDataStream), lets you
queue callsigns, and when a queued station is decoded calling CQ or QRZ,
sends a type-4 Reply — the same action as double-clicking that decode.

This is an operator aid. Keep the control operator at the control point, with
the Armed switch off unless you are present and ready to Halt Tx. See README.md.
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import math
import re
import socket
import struct
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

README_PATH = Path(__file__).resolve().with_name("README.md")

MAGIC = 0xADBCCBDA
SCHEMA = 3  # Qt_5_4, as used by WSJT-X 2.1 through 3.x
UTF8_NULL = 0xFFFFFFFF

# NetworkMessage.hpp Type enum (do not renumber)
HEARTBEAT = 0
STATUS = 1
DECODE = 2
CLEAR = 3
REPLY = 4
QSO_LOGGED = 5
CLOSE = 6
REPLAY = 7
HALT_TX = 8
FREE_TEXT = 9
HIGHLIGHT_CALLSIGN = 13

# Reply keyboard modifiers (NetworkMessage.hpp, hex)
MOD_NONE = 0x00
MOD_SHIFT = 0x02
MOD_CTRL = 0x04
MOD_ALT = 0x08

# Decode "Mode" is the Band Activity marker, NOT "FT8"/"FT4".
# Sending "FT8" in a Reply is silently ignored. Confirmed against the
# official header and a 2025 WSJT-X Improved thread on type-4 format.
MODE_MARKERS = {
    "~": "FT8",
    "+": "FT4",
    "#": "JT65",
    "@": "JT9",
    ":": "FST4/Q65",
    "&": "MSK144",
}

# Special Operation Mode in Status (current official NetworkMessage.hpp)
SPECIAL_OP = {
    0: "NONE",
    1: "NA VHF",
    2: "EU VHF",
    3: "FIELD DAY",
    4: "RTTY RU",
    5: "WW DIGI",
    6: "FOX",
    7: "HOUND",
    8: "ARRL DIGI",
}


def normalize_mode(mode: Any) -> str:
    """Canonical mode name for a Band Activity marker ('~') or a name ('FT8').

    Non-string inputs are coerced (empty/None -> ''). Unknown non-empty
    modes pass through uppercased (only known markers are remapped).
    """
    key = str(mode or "").strip().upper()
    return MODE_MARKERS.get(key, key)


def normalize_band(band: Any) -> str:
    """Canonical band label for ADIF / status values, e.g. '20m' -> '20M'.

    Non-string inputs are coerced; empty/None -> ''.
    """
    b = str(band or "").strip().upper()
    if not b:
        return ""
    if b[-1].isdigit():
        # Bare number (e.g. '14') -> append band letter form for consistency.
        return b
    return b


# ---------------------------------------------------------------------------
# Per-band / per-mode queue keys
# ---------------------------------------------------------------------------

# Wildcard key component: queue applies on any band / mode. Also the bucket
# used for legacy (v4) migrated items and for calls added with no known
# current band / mode.
ANY_KEY = "ANY"

# Queue key = (band, mode), canonicalized uppercase. e.g. ("20M", "FT8").
QueueKey = tuple[str, str]


def canon_band_key(band: Any) -> str:
    """Canonical band component for a queue key; empty/None -> ANY_KEY."""
    b = normalize_band(band)
    return b if b else ANY_KEY


def canon_mode_key(mode: Any) -> str:
    """Canonical mode component for a queue key.

    Empty/None -> ANY_KEY. Unknown non-empty modes pass through uppercased
    (only known Band-Activity markers are remapped, e.g. '~'->FT8, '+'->FT4).
    """
    m = normalize_mode(mode)
    return m if m else ANY_KEY


def queue_key(band: Any, mode: Any) -> QueueKey:
    return (canon_band_key(band), canon_mode_key(mode))


def key_str(key: QueueKey) -> str:
    """Stable string form of a queue key, e.g. '20M/FT8'."""
    return f"{key[0]}/{key[1]}"


def key_matches(key: QueueKey, current: QueueKey) -> bool:
    """True if a stored queue key applies on the current band/mode."""
    return _component_match(key[0], current[0]) and _component_match(key[1], current[1])


def _component_match(key_part: str, current_part: str) -> bool:
    """A key component matches if equal, key is wildcard, or current unknown."""
    return current_part == ANY_KEY or key_part == ANY_KEY or key_part == current_part


ADIF_FIELD_RE = re.compile(
    r"<(?P<tag>[A-Za-z][A-Za-z0-9 _-]*?)(?::(?P<len>\d+))?>[^<]*",
    re.IGNORECASE,
)
ADIF_RECORD_SPLIT_RE = re.compile(r"<\s*EOR\s*>", re.IGNORECASE)


def _adif_tag_key(tag: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", tag.upper())


def parse_adif_records(text: str) -> list[dict[str, str]]:
    """Parse ADIF text into a list of field dicts (one per <EOR> record)."""
    out: list[dict[str, str]] = []
    for chunk in ADIF_RECORD_SPLIT_RE.split(text):
        fields: dict[str, str] = {}
        for m in ADIF_FIELD_RE.finditer(chunk):
            key = _adif_tag_key(m.group("tag"))
            value = m.group(0)[m.group(0).index(">") + 1 :]
            ln = m.group("len")
            if ln:
                try:
                    value = value[: int(ln)]
                except ValueError:
                    pass
            fields[key] = value.strip()
        if fields:
            out.append(fields)
    return out


def resolve_adif_paths(explicit: Optional[str] = None) -> list[Path]:
    """Locate WSJT-X ADIF log file(s): --adif PATH, or scan known WSJT-X dirs."""
    paths: list[Path] = []
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_dir():
            paths.extend(sorted(p.glob("*.adif"), key=lambda x: x.stat().st_mtime, reverse=True))
        elif p.is_file():
            paths.append(p)
    else:
        for d in (
            Path.home() / ".local" / "share" / "WSJT-X",
            Path("/usr/share/wsjtx"),
            Path("/usr/local/share/wsjtx"),
            Path.home() / ".WSJT-X",
        ):
            if d.is_dir():
                paths.extend(sorted(d.glob("*.adif"), key=lambda x: x.stat().st_mtime, reverse=True))
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        if str(p) in seen:
            continue
        seen.add(str(p))
        out.append(p)
    return out

CALL_RE = re.compile(
    r"^[A-Z0-9]{1,3}[0-9][A-Z0-9]{0,4}(?:/[A-Z0-9]+){0,2}$",
    re.IGNORECASE,
)
GRID_RE = re.compile(r"^[A-R]{2}[0-9]{2}(?:[A-X]{2})?$", re.IGNORECASE)

# Messages directed at us: "KF0QGN W1ABC -10", "KF0QGN W1ABC R-08", etc.
DIRECTED_RE = re.compile(
    r"^(?P<tocall>[A-Z0-9/]+)\s+(?P<fromcall>[A-Z0-9/]+)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# QDataStream (big-endian, Qt_5_4) helpers
# ---------------------------------------------------------------------------

class PacketError(ValueError):
    pass


class Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.o = 0

    def remaining(self) -> int:
        return len(self.data) - self.o

    def _need(self, n: int) -> None:
        if self.remaining() < n:
            raise PacketError(f"truncated packet (need {n}, have {self.remaining()})")

    def u8(self) -> int:
        self._need(1)
        v = self.data[self.o]
        self.o += 1
        return v

    def bool(self) -> bool:
        return bool(self.u8())

    def u16(self) -> int:
        self._need(2)
        v = struct.unpack_from(">H", self.data, self.o)[0]
        self.o += 2
        return v

    def u32(self) -> int:
        self._need(4)
        v = struct.unpack_from(">I", self.data, self.o)[0]
        self.o += 4
        return v

    def i32(self) -> int:
        self._need(4)
        v = struct.unpack_from(">i", self.data, self.o)[0]
        self.o += 4
        return v

    def u64(self) -> int:
        self._need(8)
        v = struct.unpack_from(">Q", self.data, self.o)[0]
        self.o += 8
        return v

    def f64(self) -> float:
        self._need(8)
        v = struct.unpack_from(">d", self.data, self.o)[0]
        self.o += 8
        return v

    def utf8(self) -> str:
        n = self.u32()
        if n == UTF8_NULL:
            return ""
        self._need(n)
        s = self.data[self.o : self.o + n].decode("utf-8", errors="replace")
        self.o += n
        return s

    def qdatetime(self) -> None:
        """Skip a QDateTime (Julian day + QTime + timespec [+ offset/tz])."""
        self.u64()  # QDate: qint64 Julian day
        self.u32()  # QTime: quint32 ms since midnight
        spec = self.u8()
        if spec == 2:
            self.i32()  # offset seconds
        elif spec == 3:
            # timezone: several fields; skip what's left of a typical Qt tz
            # We only need QSO-logged DX call, so callers should read that
            # after this. If a packet uses timespec=3, parsing may fail;
            # WSJT-X documents that it avoids time-zone QDateTimes.
            pass


class Writer:
    def __init__(self):
        self.buf = bytearray()

    def u8(self, v: int) -> None:
        self.buf.append(v & 0xFF)

    def bool(self, v: bool) -> None:
        self.u8(1 if v else 0)

    def u16(self, v: int) -> None:
        self.buf += struct.pack(">H", v & 0xFFFF)

    def u32(self, v: int) -> None:
        self.buf += struct.pack(">I", v & 0xFFFFFFFF)

    def i32(self, v: int) -> None:
        self.buf += struct.pack(">i", int(v))

    def f64(self, v: float) -> None:
        self.buf += struct.pack(">d", float(v))

    def utf8(self, s: str) -> None:
        if s is None:
            self.u32(UTF8_NULL)
            return
        b = s.encode("utf-8")
        self.u32(len(b))
        self.buf += b

    def header(self, typ: int, ident: str) -> None:
        self.u32(MAGIC)
        self.u32(SCHEMA)
        self.u32(typ)
        self.utf8(ident)

    def bytes(self) -> bytes:
        return bytes(self.buf)


def pack_reply(
    ident: str,
    time_ms: int,
    snr: int,
    dt: float,
    df: int,
    mode: str,
    message: str,
    low_confidence: bool,
    modifiers: int = MOD_NONE,
) -> bytes:
    """Type 4 Reply. Field order matches NetworkMessage.hpp exactly.

    time, snr, dt, df, mode, message, low_confidence must be copied from the
    Decode you are answering — WSJT-X only acts if they describe that decode
    and the text is a CQ or QRZ.
    """
    w = Writer()
    w.header(REPLY, ident)
    w.u32(time_ms)  # QTime = quint32 milliseconds since midnight
    w.i32(snr)
    w.f64(dt)
    w.u32(df)
    w.utf8(mode)
    w.utf8(message)
    w.bool(low_confidence)
    w.u8(modifiers)
    return w.bytes()


def pack_halt_tx(ident: str, auto_tx_only: bool = False) -> bytes:
    w = Writer()
    w.header(HALT_TX, ident)
    w.bool(auto_tx_only)
    return w.bytes()


def pack_highlight(
    ident: str,
    callsign: str,
    bg: Optional[tuple[int, int, int]] = (255, 200, 0),
    fg: Optional[tuple[int, int, int]] = (0, 0, 0),
    highlight_last: bool = False,
) -> bytes:
    """Type 13 HighlightCallsign. QColor is spec + 5 x quint16 (a, r, g, b, pad).

    spec 1 = RGB; spec 0 = invalid (clears highlighting). 8-bit components
    are written as v * 0x0101 (255 -> 0xFFFF), per Qt QDataStream.
    """
    w = Writer()
    w.header(HIGHLIGHT_CALLSIGN, ident)
    w.utf8(callsign)
    _write_qcolor(w, bg)
    _write_qcolor(w, fg)
    w.bool(highlight_last)
    return w.bytes()


def _write_qcolor(w: Writer, rgb: Optional[tuple[int, int, int]]) -> None:
    if rgb is None:
        w.u8(0)  # QColor::Invalid
        w.u16(0)
        w.u16(0)
        w.u16(0)
        w.u16(0)
        w.u16(0)
        return
    r, g, b = rgb
    w.u8(1)  # QColor::Rgb
    w.u16(0xFFFF)  # alpha
    w.u16((r & 0xFF) * 0x0101)
    w.u16((g & 0xFF) * 0x0101)
    w.u16((b & 0xFF) * 0x0101)
    w.u16(0)  # pad


def parse_header(data: bytes) -> tuple[int, int, str, Reader]:
    r = Reader(data)
    magic = r.u32()
    if magic != MAGIC:
        raise PacketError(f"bad magic 0x{magic:08x}")
    schema = r.u32()
    typ = r.u32()
    ident = r.utf8()
    return schema, typ, ident, r


def parse_decode(r: Reader) -> dict[str, Any]:
    return {
        "new": r.bool(),
        "time": r.u32(),
        "snr": r.i32(),
        "dt": r.f64(),
        "df": r.u32(),
        "mode": r.utf8(),
        "message": r.utf8(),
        "low_confidence": r.bool(),
        "off_air": r.bool() if r.remaining() else False,
    }


def parse_status(r: Reader) -> dict[str, Any]:
    # Current official field list; trailing fields may be absent on old clients.
    out: dict[str, Any] = {
        "dial_freq": r.u64(),
        "mode": r.utf8(),
        "dx_call": r.utf8(),
        "report": r.utf8(),
        "tx_mode": r.utf8(),
        "tx_enabled": r.bool(),
        "transmitting": r.bool(),
        "decoding": r.bool(),
        "rx_df": r.u32(),
        "tx_df": r.u32(),
        "de_call": r.utf8(),
        "de_grid": r.utf8(),
        "dx_grid": r.utf8(),
        "tx_watchdog": r.bool(),
        "sub_mode": r.utf8(),
        "fast_mode": r.bool(),
        "special_op": r.u8(),
    }
    if r.remaining() >= 4:
        out["freq_tol"] = r.u32()
    if r.remaining() >= 4:
        out["tr_period"] = r.u32()
    if r.remaining() >= 4:
        out["config_name"] = r.utf8()
    if r.remaining() >= 4:
        out["tx_message"] = r.utf8()
    return out


def parse_qso_logged(r: Reader) -> dict[str, Any]:
    r.qdatetime()  # datetime off
    dx_call = r.utf8()
    dx_grid = r.utf8()
    tx_freq = r.u64()
    mode = r.utf8()
    report_sent = r.utf8()
    report_rcvd = r.utf8()
    # remaining fields unused by the queue
    return {
        "dx_call": dx_call,
        "dx_grid": dx_grid,
        "tx_freq": tx_freq,
        "mode": mode,
        "report_sent": report_sent,
        "report_rcvd": report_rcvd,
    }


def parse_cq(message: str) -> Optional[dict[str, str]]:
    """Pull CQ/QRZ, optional directive, call, optional grid out of a decode.

    Tokenize from the right so a directive like DX/POTA is not mistaken for
    the callsign. Trailing decoder flags such as '?' or 'a1' are ignored.
    """
    text = message.strip()
    text = re.sub(r"\s+[a-z]?\d?\??$", "", text)
    parts = text.split()
    if len(parts) < 2 or parts[0].upper() not in ("CQ", "QRZ"):
        return None
    grid = ""
    if GRID_RE.fullmatch(parts[-1]):
        grid = parts[-1].upper()
        parts = parts[:-1]
    if len(parts) < 2 or not CALL_RE.fullmatch(parts[-1]):
        return None
    return {
        "call": parts[-1].upper(),
        "dir": " ".join(parts[1:-1]).upper(),
        "grid": grid,
    }


def hz_to_band(hz: int) -> str:
    mhz = hz / 1e6
    bands = (
        (1.8, 2.0, "160m"),
        (3.5, 4.0, "80m"),
        (5.3, 5.5, "60m"),
        (7.0, 7.3, "40m"),
        (10.1, 10.15, "30m"),
        (14.0, 14.35, "20m"),
        (18.068, 18.168, "17m"),
        (21.0, 21.45, "15m"),
        (24.89, 24.99, "12m"),
        (28.0, 29.7, "10m"),
        (50.0, 54.0, "6m"),
        (144.0, 148.0, "2m"),
    )
    for lo, hi, name in bands:
        if lo <= mhz <= hi:
            return name
    return f"{mhz:.3f} MHz"


# ---------------------------------------------------------------------------
# Big CTY (cty.dat) — same file WSJT-X uses for DXCC / CQ-zone annotations
# ---------------------------------------------------------------------------

CTY_HEADER_RE = re.compile(
    r"^(?P<name>.+?):\s*"
    r"(?P<cq>\d+):\s*"
    r"(?P<itu>\d+):\s*"
    r"(?P<cont>\S+):\s*"
    r"(?P<lat>[-\d.]+):\s*"
    r"(?P<lon>[-\d.]+):\s*"
    r"(?P<tz>[-\d.]+):\s*"
    r"(?P<pfx>\S+):\s*$"
)
CTY_TOKEN_RE = re.compile(
    r"^(?P<exact>=)?(?P<body>[A-Z0-9/]+?)(?:\((?P<cq>\d+)\))?(?:\[(?P<itu>\d+)\])?$",
    re.IGNORECASE,
)
ENTITY_SHORT = {
    "United States": "U.S.A.",
    "Asiatic Russia": "Asiatic Russia",
    "European Russia": "European Russia",
    "Fed. Rep. of Germany": "Germany",
    "Republic of Korea": "South Korea",
}

# How Recent CQs mark callsigns that are already in the queue.
QUEUED_CQ_STYLES = ("none", "highlight", "hide_btn", "both")

# When two+ queued stations are calling CQ, prefer the higher list entry.
# A higher entry only blocks lower ones if it CQ'd within this window.
PRIORITY_FRESH_S = 45

# Hunt rotation hardening: auto-advance when the active station stops calling
# (no CQ re-call, no answer to us) or drifts away mid-CQ — i.e. no usable
# signal from it for this long, and no QSO has started. Only advances while
# not transmitting (FT8 is half-duplex); TX periods still span the silence
# clock, and the TX-turn watchdog dominates when transmitting. 0 = off.
DEFAULT_SILENCE_TIMEOUT_S = 90.0

DEFAULT_STATE_PATH = Path.home() / ".cache" / "ft8-call-queue" / "queue.json"


@dataclass(frozen=True)
class CtyHit:
    entity: str
    cq_zone: str
    itu_zone: str
    continent: str
    pfx: str

    @property
    def label(self) -> str:
        name = ENTITY_SHORT.get(self.entity, self.entity)
        # Compact WSJT-X-like right-hand text: entity, with zone when useful.
        if name in ("U.S.A.", "Canada", "Alaska", "Hawaii"):
            return name
        return f"{name}"


class CtyDB:
    """Prefix / exact-call lookup against a Big CTY `cty.dat` file."""

    def __init__(self, path: Path):
        self.path = path
        self.exact: dict[str, CtyHit] = {}
        self.prefixes: list[tuple[str, CtyHit]] = []  # longest first
        self._load(path)

    def _load(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8", errors="replace")
        exact: dict[str, CtyHit] = {}
        prefixes: list[tuple[str, CtyHit]] = []
        entity: Optional[dict[str, str]] = None
        buf: list[str] = []

        def flush() -> None:
            nonlocal entity, buf
            if entity is None:
                buf = []
                return
            blob = "".join(buf)
            buf = []
            for raw in blob.split(","):
                tok = raw.strip().rstrip(";").strip()
                if not tok:
                    continue
                m = CTY_TOKEN_RE.fullmatch(tok)
                if not m:
                    continue
                body = m.group("body").upper()
                hit = CtyHit(
                    entity=entity["name"],
                    cq_zone=m.group("cq") or entity["cq"],
                    itu_zone=m.group("itu") or entity["itu"],
                    continent=entity["cont"],
                    pfx=entity["pfx"],
                )
                if m.group("exact"):
                    exact[body] = hit
                else:
                    prefixes.append((body, hit))
            entity = None

        for line in text.splitlines():
            if entity is None:
                hm = CTY_HEADER_RE.match(line.strip())
                if not hm:
                    continue
                entity = {
                    "name": hm.group("name").strip(),
                    "cq": str(int(hm.group("cq"))),
                    "itu": str(int(hm.group("itu"))),
                    "cont": hm.group("cont"),
                    "pfx": hm.group("pfx").rstrip(":"),
                }
                buf = []
                continue
            buf.append(line)
            if ";" in line:
                flush()
        flush()

        prefixes.sort(key=lambda x: len(x[0]), reverse=True)
        self.exact = exact
        self.prefixes = prefixes

    def lookup(self, call: str) -> Optional[CtyHit]:
        call = (call or "").strip().upper()
        if not call:
            return None
        # Exact match on full call, then on each slash segment (CALL/P, KH6/W1ABC).
        parts = [call, *call.split("/")]
        seen: set[str] = set()
        for part in parts:
            if not part or part in seen:
                continue
            seen.add(part)
            hit = self.exact.get(part)
            if hit:
                return hit
        # Longest prefix against the home call (segment before first /).
        base = call.split("/", 1)[0]
        for pfx, hit in self.prefixes:
            if base.startswith(pfx):
                return hit
        return None

    def annotate(self, call: str) -> dict[str, str]:
        hit = self.lookup(call)
        if not hit:
            return {}
        return {
            "entity": hit.entity,
            "cq_zone": hit.cq_zone,
            "itu_zone": hit.itu_zone,
            "continent": hit.continent,
            "pfx": hit.pfx,
            "label": hit.label,
        }


def resolve_cty_path(explicit: Optional[str] = None) -> Optional[Path]:
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_file() else None
    for p in (
        Path.home() / ".local/share/WSJT-X/cty.dat",
        Path("/usr/share/wsjtx/cty.dat"),
        Path("/usr/local/share/wsjtx/cty.dat"),
    ):
        if p.is_file():
            return p
    return None


def load_cty(explicit: Optional[str] = None) -> Optional[CtyDB]:
    path = resolve_cty_path(explicit)
    if not path:
        return None
    try:
        return CtyDB(path)
    except OSError as exc:
        print(f"cty.dat load failed ({path}): {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Queue state machine
# ---------------------------------------------------------------------------

@dataclass
class QueueItem:
    call: str
    added: float = field(default_factory=time.time)
    note: str = ""
    attempts: int = 0


@dataclass
class CqLever:
    """Priority lever matching the directive after CQ/QRZ (e.g. DX, POTA)."""

    tag: str
    weight: int = 10


@dataclass
class DecodeSnap:
    ident: str
    time: int
    snr: int
    dt: float
    df: int
    mode: str
    message: str
    low_confidence: bool


class CallQueue:
    def __init__(
        self,
        timeout_cycles: int = 3,
        skip_b4: bool = True,
        cq_ttl: int = 600,
        cty: Optional[CtyDB] = None,
        state_path: Optional[Path] = None,
        bands: Optional[set[str]] = None,
        modes: Optional[set[str]] = None,
        silence_timeout: float = DEFAULT_SILENCE_TIMEOUT_S,
    ):
        self.lock = threading.Lock()
        # Per-band / per-mode queues: key (BAND, MODE) -> ordered wanted list.
        # key (ANY_KEY, ANY_KEY) applies on every band/mode (legacy / unknown).
        self.queues: dict[QueueKey, list[QueueItem]] = {}
        self.armed = False
        # Unanswered TX periods before Halt (UI offers 1 / 3 / 5).
        self.timeout_cycles = max(1, int(timeout_cycles))
        # Seconds of hearing nothing from the active station (no CQ re-call, no
        # answer to us) before auto-advancing to the next queued CQ; 0 = off.
        try:
            st = float(silence_timeout)
        except (TypeError, ValueError):
            st = DEFAULT_SILENCE_TIMEOUT_S
        self.silence_timeout = max(0.0, st) if math.isfinite(st) else DEFAULT_SILENCE_TIMEOUT_S
        self.skip_b4 = skip_b4
        self.cq_ttl = max(0, int(cq_ttl))  # seconds; 0 = never expire
        self.queued_cq_style = "both"  # none | highlight | hide_btn | both
        self.cty = cty
        self.state_path = Path(state_path) if state_path else None
        self.worked: set[tuple[str, str, str]] = set()  # (call, band, mode)
        # (call, band, YYYY-MM-DD) marks already applied — a QSO counts once per day, per band.
        self.worked_days: set[tuple[str, str, str]] = set()
        # Band / mode watch for auto-Reply (None = answer on any band / mode).
        self.watch_bands: Optional[frozenset[str]] = None
        self.watch_modes: Optional[frozenset[str]] = None
        if bands is not None:
            bset = frozenset(
                b.strip().upper() for b in bands if b and b.strip()
            )
            self.watch_bands = bset or None
        if modes is not None:
            mset = frozenset(
                normalize_mode(m) for m in modes if m and m.strip()
            )
            self.watch_modes = mset or None
        self.logged_today: set[str] = set()  # callsigns logged this UTC day
        self.logged_day: str = time.strftime("%Y-%m-%d", time.gmtime())
        self.status: dict[str, Any] = {}
        self.ident = "WSJT-X"
        self.peer: Optional[tuple[str, int]] = None
        self.sock: Optional[socket.socket] = None
        self.active: Optional[str] = None
        # (band, mode) key of the queue the active station was taken from.
        self.active_key: Optional[QueueKey] = None
        self.active_started: float = 0.0
        # Wall-clock time active station last gave a usable signal (CQ re-call,
        # or a message directed at us) — see _note_active_heard_locked().
        self.active_last_heard: float = 0.0
        self.cycles_on_active = 0
        self.heard_reply = False
        # After Skip/timeout Halt, WSJT-X often still reports the old DX + Enable Tx
        # for a bit; treat that leftover as not "busy" so the next queued CQ can fire.
        self._skip_ignore_dx: Optional[str] = None
        self._skip_ignore_until: float = 0.0
        # CQ/QRZ directive levers (e.g. DX, POTA). Higher weight wins; any lever
        # outranks the normal callsign queue.
        self.cq_levers: list[CqLever] = []
        # When False, event() records to self.log but does not print to stdout
        # (used by the curses TUI, which owns the terminal).
        self.echo: bool = True
        self.log: list[str] = []
        self.recent_cqs: list[dict[str, Any]] = []  # one entry per callsign
        self._last_decode_period = 0.0

    def event(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')}  {msg}"
        self.log.append(line)
        if len(self.log) > 200:
            self.log = self.log[-200:]
        if self.echo:
            print(line, flush=True)

    def _save_locked(self) -> None:
        if not self.state_path:
            return
        data = {
            "version": 5,
            # Per-band / per-mode queues: keyed (BAND, MODE), 'ANY' = wildcard.
            "queues": [
                {
                    "band": key[0],
                    "mode": key[1],
                    "key": key_str(key),
                    "items": [
                        {
                            "call": i.call,
                            "note": i.note,
                            "attempts": i.attempts,
                            "added": i.added,
                        }
                        for i in items
                    ],
                }
                for key, items in sorted(self.queues.items())
                if items
            ],
            "cq_levers": [
                {"tag": lev.tag, "weight": lev.weight} for lev in self.cq_levers
            ],
            "worked": [list(k) for k in sorted(self.worked)],
            "worked_days": [list(k) for k in sorted(self.worked_days)],
        }
        path = self.state_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            self.event(f"queue save failed: {exc}")

    @staticmethod
    def _parse_levers(raw_levers: Any) -> list[CqLever]:
        if not isinstance(raw_levers, list):
            return []
        out: list[CqLever] = []
        seen: set[str] = set()
        for raw in raw_levers:
            if not isinstance(raw, dict):
                continue
            tag = str(raw.get("tag") or "").strip().upper()
            if not tag or tag in seen:
                continue
            seen.add(tag)
            try:
                weight = int(raw.get("weight", 10))
            except (TypeError, ValueError):
                weight = 10
            out.append(CqLever(tag=tag, weight=weight))
        out.sort(key=lambda lev: (-lev.weight, lev.tag))
        return out

    def load_state(self) -> int:
        """Load persisted queue + CQ levers. Returns number of restored callsigns."""
        if not self.state_path or not self.state_path.is_file():
            return 0
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self.event(f"queue load failed: {exc}")
            return 0
        if not isinstance(data, dict):
            return 0
        restored: dict[QueueKey, list[QueueItem]] = {}

        def _restore_item(raw: Any, key: QueueKey, seen_keys: set[tuple[str, str]]) -> None:
            if not isinstance(raw, dict):
                return
            call = str(raw.get("call") or "").strip().upper()
            if not call or (key, call) in seen_keys:
                return
            seen_keys.add((key, call))
            try:
                added = float(raw.get("added") or time.time())
            except (TypeError, ValueError):
                added = time.time()
            try:
                attempts = int(raw.get("attempts") or 0)
            except (TypeError, ValueError):
                attempts = 0
            restored.setdefault(key, []).append(
                QueueItem(
                    call=call,
                    note=str(raw.get("note") or ""),
                    attempts=max(0, attempts),
                    added=added,
                )
            )

        seen_keys: set[tuple[str, str]] = set()
        raw_version = data.get("version", 4)
        try:
            version = int(raw_version)
        except (TypeError, ValueError):
            try:
                version = int(float(raw_version))
            except (TypeError, ValueError):
                version = 4
        groups = data.get("queues")
        if isinstance(groups, list):
            # v5+: one group per (band, mode) key.
            for group in groups:
                if not isinstance(group, dict):
                    continue
                key = queue_key(group.get("band"), group.get("mode"))
                items = group.get("items")
                if not isinstance(items, list):
                    continue
                for raw in items:
                    _restore_item(raw, key, seen_keys)
        elif isinstance(groups, dict):
            # v5 variant: {key_str: items}
            for key_s, items in groups.items():
                band, _, mode = str(key_s).partition("/")
                key = queue_key(band, mode)
                if isinstance(items, list):
                    for raw in items:
                        _restore_item(raw, key, seen_keys)
        if not restored:
            # Legacy v4 (and earlier): single global list without band/mode
            # (also accepted if 'queues' is absent/empty). Migrate into the
            # wildcard (ANY, ANY) queue applying everywhere. `version` unused.
            _ = version
            legacy = data.get("queue")
            if isinstance(legacy, list):
                key = (ANY_KEY, ANY_KEY)
                for raw in legacy:
                    _restore_item(raw, key, seen_keys)
        levers = self._parse_levers(data.get("cq_levers"))
        loaded_worked: Optional[set[tuple[str, str, str]]] = None
        loaded_worked_days: Optional[set[tuple[str, str, str]]] = None
        if isinstance(data.get("worked"), list):
            loaded_worked = set()
            for row in data.get("worked"):
                if not isinstance(row, (list, tuple)) or len(row) < 3:
                    continue
                call = str(row[0] or "").strip().upper()
                if not call:
                    continue
                loaded_worked.add((call, str(row[1] or ""), str(row[2] or "")))
        if isinstance(data.get("worked_days"), list):
            loaded_worked_days = set()
            for row in data.get("worked_days"):
                if not isinstance(row, (list, tuple)) or len(row) < 3:
                    continue
                key = (str(row[0] or "").strip().upper(), str(row[1] or "").strip().upper(), str(row[2] or ""))
                if key[0]:
                    loaded_worked_days.add(key)
        with self.lock:
            self.queues = {k: v for k, v in restored.items() if v}
            self.cq_levers = levers
            if loaded_worked is not None:
                self.worked = loaded_worked
            if loaded_worked_days is not None:
                self.worked_days = loaded_worked_days
            n = sum(len(v) for v in self.queues.values())
            n_lev = len(self.cq_levers)
        if n:
            self.event(f"restored {n} queued call(s) from {self.state_path}")
        if n_lev:
            self.event(
                f"restored {n_lev} CQ lever(s): "
                + ", ".join(f"{lev.tag}={lev.weight}" for lev in levers)
            )
        return n

    def load_adif(self, path: Path) -> int:
        """Load worked-before QSOs from an ADIF file; mark new (call, band, day) entries."""
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self.event(f"adif load failed ({path}): {exc}")
            return 0
        added = 0
        for rec in parse_adif_records(text):
            call = (rec.get("CALL") or "").strip().upper()
            band = normalize_band(rec.get("BAND"))
            mode = normalize_mode(rec.get("MODE"))
            qdate = (rec.get("QSODATE") or "").strip()
            day = (
                f"{qdate[0:4]}-{qdate[4:6]}-{qdate[6:8]}"
                if len(qdate) >= 8
                else time.strftime("%Y-%m-%d", time.gmtime())
            )
            if self.mark_worked(call, band, mode, day):
                added += 1
        self.event(f"adif {path}: {added} new worked-before mark(s)")
        return added

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            self._prune_cqs_locked()
            now = time.time()
            st = dict(self.status)
            cur_key = self._current_key_locked()
            queued_calls = self._queued_calls_locked(cur_key)
            cqs = []
            for e in self.recent_cqs:
                row = dict(e)
                row["age_s"] = max(0, int(now - e["t"]))
                row["queued"] = e["call"] in queued_calls
                lw = self._lever_weight_locked(e.get("dir") or "")
                row["lever_weight"] = lw
                row["lever_tag"] = self._matching_lever_tag_locked(e.get("dir") or "")
                cqs.append(row)
            return {
                "armed": self.armed,
                "ident": self.ident,
                "peer": list(self.peer) if self.peer else None,
                "status": {
                    "dial_freq": st.get("dial_freq"),
                    "band": hz_to_band(st["dial_freq"]) if st.get("dial_freq") else "",
                    "mode": st.get("mode"),
                    "dx_call": st.get("dx_call"),
                    "de_call": st.get("de_call"),
                    "tx_enabled": st.get("tx_enabled"),
                    "transmitting": st.get("transmitting"),
                    "tx_message": st.get("tx_message"),
                    "special_op": SPECIAL_OP.get(st.get("special_op", 0), st.get("special_op")),
                },
                "active": self.active,
                "cycles_on_active": self.cycles_on_active,
                "timeout_cycles": self.timeout_cycles,
                "silence_timeout": self.silence_timeout,
                "active_last_heard": self.active_last_heard,
                "cq_ttl": self.cq_ttl,
                "queued_cq_style": self.queued_cq_style,
                "heard_reply": self.heard_reply,
                "state_path": str(self.state_path) if self.state_path else None,
                "cty": str(self.cty.path) if self.cty else None,
                "logged_day": self.logged_day,
                "logged_today": sorted(self.logged_today),
                "cq_levers": [
                    {"tag": lev.tag, "weight": lev.weight} for lev in self.cq_levers
                ],
                # Per-band / per-mode queues. key = 'BAND/MODE'; ANY = wildcard.
                "queues": [
                    {
                        "band": key[0],
                        "mode": key[1],
                        "key": key_str(key),
                        "items": [
                            {"call": i.call, "note": i.note, "attempts": i.attempts, "added": i.added}
                            for i in items
                        ],
                    }
                    for key, items in sorted(self.queues.items())
                    if items
                ],
                "current_key": key_str(cur_key),
                "current_band": cur_key[0],
                "current_mode": cur_key[1],
                "active_key": key_str(self.active_key) if self.active_key else None,
                "any_key": ANY_KEY,
                # newest last-heard first
                "recent_cqs": list(reversed(cqs[-80:])),
                "log": list(self.log[-40:]),
            }

    def set_cq_ttl(self, seconds: int) -> str:
        with self.lock:
            self.cq_ttl = max(0, int(seconds))
            self._prune_cqs_locked()
            if self.cq_ttl:
                self.event(f"CQ list TTL {self.cq_ttl}s")
            else:
                self.event("CQ list TTL off (never expire)")
        return f"cq_ttl={self.cq_ttl}"

    def set_timeout_cycles(self, n: int) -> str:
        with self.lock:
            self.timeout_cycles = max(1, int(n))
            self.event(f"TX turns set to {self.timeout_cycles}")
        return f"timeout_cycles={self.timeout_cycles}"

    def set_silence_timeout(self, seconds: float) -> str:
        """Seconds of hearing nothing from active before auto-advancing; 0 = off."""
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            return "silence timeout needs a number of seconds (0 = off)"
        if not math.isfinite(seconds):
            return "silence timeout needs a finite number of seconds (0 = off)"
        seconds = max(0.0, seconds)
        with self.lock:
            self.silence_timeout = seconds
            if seconds > 0:
                self.event(f"silence timeout {seconds:g}s (auto-advance when active stops calling / drifts away)")
            else:
                self.event("silence timeout off (no auto-advance on silence)")
        return f"silence_timeout={seconds:g}"

    def set_queued_cq_style(self, style: str) -> str:
        style = (style or "").strip().lower()
        if style not in QUEUED_CQ_STYLES:
            style = "both"
        with self.lock:
            self.queued_cq_style = style
            self.event(f"queued CQ style: {style}")
        return f"queued_cq_style={style}"

    def _roll_logged_day_locked(self) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if day != self.logged_day:
            self.logged_day = day
            self.logged_today.clear()

    def _mark_logged_locked(self, call: str) -> None:
        """Record a QSO for the current UTC day and drop them from Recent CQs."""
        if not call:
            return
        self._roll_logged_day_locked()
        self.logged_today.add(call)
        self.recent_cqs = [e for e in self.recent_cqs if e["call"] != call]

    def _note_cq_locked(self, entry: dict[str, Any]) -> None:
        """Upsert one CQ row per callsign (dedupe), keeping last-heard order."""
        call = entry["call"]
        self._roll_logged_day_locked()
        if call in self.logged_today:
            return
        if self.cty:
            entry.update(self.cty.annotate(call))
        self.recent_cqs = [e for e in self.recent_cqs if e["call"] != call]
        self.recent_cqs.append(entry)
        self._prune_cqs_locked()

    # --- Per-band / per-mode queue keys -----------------------------------

    def _current_key_locked(self) -> QueueKey:
        return (self._current_band_locked(), self._current_mode_locked())

    def _current_band_locked(self) -> str:
        dial = self.status.get("dial_freq")
        if dial:
            name = hz_to_band(dial)
            # hz_to_band returns '20m'…'2m' in-band, else '<mhz> MHz'.
            if not name.lower().endswith("mhz"):
                return canon_band_key(name)
        return ANY_KEY

    def _current_mode_locked(self) -> str:
        return canon_mode_key(self.status.get("mode") or "")

    def _resolve_key_locked(self, band: Optional[str], mode: Optional[str]) -> QueueKey:
        """Explicit key components win; missing/empty ones fall back to current radio."""
        cur = self._current_key_locked()
        band = _norm_opt(band)
        mode = _norm_opt(mode)
        b = cur[0] if band is None else canon_band_key(band)
        m = cur[1] if mode is None else canon_mode_key(mode)
        return (b, m)

    def _matching_keys_locked(self, cur: QueueKey) -> list[QueueKey]:
        """Queued keys that apply on the current band/mode, ordered."""
        keys = [k for k in self.queues if key_matches(k, cur) and self.queues[k]]
        # Exact band+mode first, then partial wildcards, then (ANY, ANY).
        keys.sort(key=lambda k: (
            0 if k == cur else (1 if k != (ANY_KEY, ANY_KEY) else 2),
            k,
        ))
        return keys

    def _queued_calls_locked(self, cur: QueueKey) -> set[str]:
        out: set[str] = set()
        for k in self._matching_keys_locked(cur):
            out.update(i.call for i in self.queues[k])
        return out

    def _queued_for_current_locked(self, call: str, cur: Optional[QueueKey] = None) -> bool:
        call_u = (call or "").strip().upper()
        return call_u in self._queued_calls_locked(cur or self._current_key_locked())

    def _cq_on_current_locked(self, e: dict[str, Any], cur: QueueKey) -> bool:
        """True if a recent-CQ entry was heard on the current band/mode."""
        kband = canon_band_key(e.get("band"))
        kmode = canon_mode_key(e.get("mode_key") or e.get("mode"))
        return _component_match(kband, cur[0]) and _component_match(kmode, cur[1])

    def _find_key_with_locked(self, call: str, key: Optional[QueueKey]) -> Optional[QueueKey]:
        """Key containing call; explicit key honored, else search all queues."""
        call_u = (call or "").strip().upper()
        if key is not None:
            return key if any(i.call == call_u for i in self.queues.get(key, [])) else None
        for k in self._matching_keys_locked(self._current_key_locked()):
            if any(i.call == call_u for i in self.queues[k]):
                return k
        for k in sorted(self.queues):
            if any(i.call == call_u for i in self.queues[k]):
                return k
        return None

    def _remove_call_locked(
        self, call: str, key: Optional[QueueKey] = None, keys: Optional[list[QueueKey]] = None
    ) -> bool:
        """Remove call from one key, an explicit key list, or everywhere."""
        call_u = (call or "").strip().upper()
        if keys is None:
            keys = [key] if key is not None else list(self.queues)
        removed = False
        for k in keys:
            items = self.queues.get(k)
            if not items:
                continue
            new = [i for i in items if i.call != call_u]
            if len(new) != len(items):
                removed = True
                if new:
                    self.queues[k] = new
                else:
                    self.queues.pop(k, None)
        return removed

    def _prune_cqs_locked(self) -> None:
        self._roll_logged_day_locked()
        if self.logged_today:
            self.recent_cqs = [e for e in self.recent_cqs if e["call"] not in self.logged_today]
        if self.cq_ttl > 0:
            cutoff = time.time() - self.cq_ttl
            self.recent_cqs = [e for e in self.recent_cqs if e["t"] >= cutoff]
        if len(self.recent_cqs) > 80:
            self.recent_cqs = self.recent_cqs[-80:]

    def add(self, call: str, note: str = "", band: Optional[str] = None, mode: Optional[str] = None) -> str:
        """Queue a callsign on a (band, mode) key.

        band/mode default to the currently tuned radio; when no radio status
        is known the call goes to the wildcard (ANY, ANY) queue applying
        everywhere. Pass explicit band=/mode= to pre-stage a call for another
        band/mode, or band='ANY'/mode='ANY' for the wildcard queue.
        """
        call = call.strip().upper()
        if not call:
            return "empty call"
        with self.lock:
            key = self._resolve_key_locked(band, mode)
            items = self.queues.setdefault(key, [])
            if any(i.call == call for i in items):
                return f"{call} already queued on {key_str(key)}"
            items.append(QueueItem(call=call, note=note))
            self._save_locked()
            self.event(f"queued {call} on {key_str(key)}" + (f" ({note})" if note else ""))
            ident = self.ident
        self._highlight(ident, call, queued=True)
        return f"queued {call} on {key_str(key)}"

    def remove(self, call: str, band: Optional[str] = None, mode: Optional[str] = None) -> str:
        """Remove call. Both band+mode -> only that queue; neither -> everywhere.

        Partial key (only one of band/mode) is rejected; nothing is removed.
        Active target is only cleared if it was removed from its own key
        (or removal is from every queue).
        """
        call = call.strip().upper()
        band = _norm_opt(band)
        mode = _norm_opt(mode)
        if (band is None) != (mode is None):
            return "remove needs both band and mode (or neither for all queues)"
        with self.lock:
            if band is not None and mode is not None:
                key: Optional[QueueKey] = queue_key(band, mode)
                self._remove_call_locked(call, key=key)
            else:
                key = None
                self._remove_call_locked(call)
            if self.active == call and (key is None or key == self.active_key):
                self.active = None
                self.active_started = 0.0
                self.active_last_heard = 0.0
                self.cycles_on_active = 0
                self.heard_reply = False
            self._save_locked()
            ident = self.ident
            self.event(f"removed {call}" + (f" from {key_str(key)}" if key else ""))
        self._highlight(ident, call, queued=False)
        return f"removed {call}"

    def clear(self, band: Optional[str] = None, mode: Optional[str] = None) -> str:
        """Clear one (band, mode) queue, or every queue when no key is given.

        Both band+mode -> clear just that key; neither -> clear all.
        Partial key (only one of band/mode) is rejected; nothing is cleared.
        Active target is only cleared if it was in a cleared queue.
        """
        band = _norm_opt(band)
        mode = _norm_opt(mode)
        if (band is None) != (mode is None):
            return "clear needs both band and mode (or neither for all queues)"
        with self.lock:
            n = len(self.queue)
            calls = [i.call for i in self.queue]
            self.queue = []
            self.active = None
            self.active_started = 0.0
            self.active_last_heard = 0.0
            self.cycles_on_active = 0
            self.heard_reply = False
            self._save_locked()
            ident = self.ident
            self.event(f"cleared {scope} ({n})")
        for call in calls:
            self._highlight(ident, call, queued=False)
        return f"cleared {n}"

    def move(self, call: str, direction: str, band: Optional[str] = None, mode: Optional[str] = None) -> str:
        """Reorder queue. direction is 'up' (toward top) or 'down'."""
        call = call.strip().upper()
        direction = (direction or "").strip().lower()
        if direction not in ("up", "down"):
            return "direction must be up or down"
        band = _norm_opt(band)
        mode = _norm_opt(mode)
        if (band is None) != (mode is None):
            return "move needs both band and mode (or neither to auto-find)"
        with self.lock:
            explicit = queue_key(band, mode) if (band is not None and mode is not None) else None
            key = self._find_key_with_locked(call, explicit)
            if key is None:
                return f"{call} not in queue"
            queue = self.queues[key]
            idx = next((i for i, q in enumerate(queue) if q.call == call), -1)
            if direction == "up":
                if idx == 0:
                    return f"{call} already at top"
                queue[idx - 1], queue[idx] = queue[idx], queue[idx - 1]
            else:
                if idx >= len(queue) - 1:
                    return f"{call} already at bottom"
                queue[idx + 1], queue[idx] = queue[idx], queue[idx + 1]
            self._save_locked()
            self.event(f"moved {call} {direction} on {key_str(key)}")
        return f"moved {call} {direction}"

    def reorder(self, call: str, index: int, band: Optional[str] = None, mode: Optional[str] = None) -> str:
        """Move ``call`` to absolute queue index (0 = top) within its (band, mode) queue."""
        call = call.strip().upper()
        try:
            index = int(index)
        except (TypeError, ValueError):
            return "index must be integer"
        band = _norm_opt(band)
        mode = _norm_opt(mode)
        if (band is None) != (mode is None):
            return "reorder needs both band and mode (or neither to auto-find)"
        with self.lock:
            explicit = queue_key(band, mode) if (band is not None and mode is not None) else None
            key = self._find_key_with_locked(call, explicit)
            if key is None:
                return f"{call} not in queue"
            queue = self.queues[key]
            idx = next((i for i, q in enumerate(queue) if q.call == call), -1)
            if not queue:
                return "queue empty"
            index = max(0, min(index, len(queue) - 1))
            if idx == index:
                return f"{call} unchanged"
            item = queue.pop(idx)
            queue.insert(index, item)
            self._save_locked()
            self.event(f"moved {call} to #{index + 1} on {key_str(key)}")
        return f"moved {call} to #{index + 1}"

    def add_lever(self, tag: str, weight: int = 10) -> str:
        tag = (tag or "").strip().upper()
        if not tag:
            return "empty lever tag"
        if any(ch.isspace() for ch in tag):
            return "lever tag must be a single token (e.g. DX, POTA)"
        try:
            weight = int(weight)
        except (TypeError, ValueError):
            return "weight must be integer"
        with self.lock:
            for lev in self.cq_levers:
                if lev.tag == tag:
                    lev.weight = weight
                    self.cq_levers.sort(key=lambda x: (-x.weight, x.tag))
                    self._save_locked()
                    self.event(f"CQ lever {tag} weight → {weight}")
                    return f"updated lever {tag}={weight}"
            self.cq_levers.append(CqLever(tag=tag, weight=weight))
            self.cq_levers.sort(key=lambda x: (-x.weight, x.tag))
            self._save_locked()
            self.event(f"CQ lever added {tag}={weight}")
        return f"added lever {tag}={weight}"

    def remove_lever(self, tag: str) -> str:
        tag = (tag or "").strip().upper()
        with self.lock:
            before = len(self.cq_levers)
            self.cq_levers = [lev for lev in self.cq_levers if lev.tag != tag]
            if len(self.cq_levers) == before:
                return f"{tag} not a lever"
            self._save_locked()
            self.event(f"CQ lever removed {tag}")
        return f"removed lever {tag}"

    def _lever_weight_locked(self, dir_str: str) -> Optional[int]:
        """Best matching lever weight for a CQ directive, or None."""
        if not dir_str or not self.cq_levers:
            return None
        full = dir_str.strip().upper()
        tokens = set(full.split())
        best: Optional[int] = None
        for lev in self.cq_levers:
            if lev.tag == full or lev.tag in tokens:
                if best is None or lev.weight > best:
                    best = lev.weight
        return best

    def _matching_lever_tag_locked(self, dir_str: str) -> Optional[str]:
        if not dir_str or not self.cq_levers:
            return None
        full = dir_str.strip().upper()
        tokens = set(full.split())
        best_tag: Optional[str] = None
        best_w: Optional[int] = None
        for lev in self.cq_levers:
            if lev.tag == full or lev.tag in tokens:
                if best_w is None or lev.weight > best_w:
                    best_w = lev.weight
                    best_tag = lev.tag
        return best_tag

    def _cq_priority_score_locked(self, call: str, dir_str: str) -> Optional[int]:
        """Priority for a CQ candidate. Lever matches always beat the callsign queue.

        Queue scoring only considers per-band/mode queues matching the current
        band/mode (or wildcard ANY keys); score = 100_000 - index *within
        each* matching queue, best score across keys wins. _matching_keys_locked
        orders exact -> partial-wildcard -> ANY/ANY for picking `active_key`
        and attempts; tie-breaks among equal scores fall back to recent-CQ
        order (stable).
        """
        w = self._lever_weight_locked(dir_str)
        if w is not None:
            return 1_000_000 + int(w)
        call_u = (call or "").strip().upper()
        cur = self._current_key_locked()
        best: Optional[int] = None
        for k in self._matching_keys_locked(cur):
            for idx, q in enumerate(self.queues[k]):
                if q.call != call_u:
                    continue
                sc = 100_000 - idx
                if best is None or sc > best:
                    best = sc
        return best

    def _higher_priority_fresh_locked(
        self, target: str, dir_str: str = ""
    ) -> Optional[str]:
        """If a higher-priority station CQ'd recently, return that callsign."""
        my = self._cq_priority_score_locked(target, dir_str)
        if my is None:
            return None
        now = time.time()
        cur = self._current_key_locked()
        best_call: Optional[str] = None
        best_score = my
        for e in self.recent_cqs:
            if now - float(e["t"]) > PRIORITY_FRESH_S:
                continue
            if e["call"] == target:
                continue
            if not self._cq_on_current_locked(e, cur):
                continue
            sc = self._cq_priority_score_locked(e["call"], e.get("dir") or "")
            if sc is not None and sc > best_score:
                best_score = sc
                best_call = e["call"]
        return best_call

    def arm(self, value: bool) -> str:
        with self.lock:
            self.armed = value
            if not value:
                self.active = None
                self.active_started = 0.0
                self.active_last_heard = 0.0
                self.cycles_on_active = 0
                self.heard_reply = False
            self.event("ARMED — will answer queued CQs" if value else "disarmed")
        return "armed" if value else "disarmed"

    def skip(self) -> str:
        """Abandon the current hunt/call and look for the next queued CQ.

        Target resolution (first match wins):
        1. ``active`` — station we already Replied to
        2. WSJT-X ``dx_call`` if that call is still queued
        3. Head of the queue — next station we are waiting to hear CQ

        Removes the call from every queue.
        """
        with self.lock:
            dx = (self.status.get("dx_call") or "").upper()
            cur = self._current_key_locked()
            call = self.active
            if not call and dx and self._queued_for_current_locked(dx, cur):
                call = dx
            if not call:
                matching = self._matching_keys_locked(cur)
                if matching:
                    call = self.queues[matching[0]][0].call
            if not call:
                return "nothing to skip"
            ident = self.ident
            was_active = self.active == call
            # Drop the call from every queue (consistent with base + drop-active).
            self._remove_call_locked(call)
            if self.active == call:
                self.active = None
                self.active_started = 0.0
                self.active_last_heard = 0.0
                self.cycles_on_active = 0
                self.heard_reply = False
            self._skip_ignore_dx = call
            self._skip_ignore_until = time.time() + 45.0
            self._save_locked()
            self.event(f"{call}: skipped — looking for next queued CQ")
            should_halt = was_active or dx == call
        if should_halt:
            self._send(pack_halt_tx(ident, auto_tx_only=False))
        self._highlight(ident, call, queued=False)
        # If another queued station CQ'd recently, Reply immediately.
        self._try_next_queued_cq()
        return f"skipped {call}"

    def halt(self) -> str:
        with self.lock:
            ident = self.ident
            self.armed = False
            self.active = None
            self.active_started = 0.0
            self.active_last_heard = 0.0
            self.cycles_on_active = 0
            self.heard_reply = False
            self.event("Halt Tx + disarmed")
        self._send(pack_halt_tx(ident, auto_tx_only=False))
        return "halted"

    def _note_active_heard_locked(self, msg: str, de: str = "") -> None:
        """Refresh ``active_last_heard`` when active gives a usable signal.

        Called for every decode. Whether the refreshed clock is *applied* is
        decided by ``_active_silence_exceeded_locked`` (advance only while
        ``not heard_reply`` and not transmitting, etc.). Signs of life:
        active re-calls CQ/QRZ, or active directs a message at us. Active
        transmitting to somebody *else* is NOT a sign of life — that is
        exactly 'stops calling' / drifting away mid-CQ.
        """
        if not self.active:
            return
        call = self.active.upper()
        text = (msg or "").strip()
        cq = parse_cq(text)
        if cq and (cq["call"] or "").upper() == call:
            self.active_last_heard = time.time()
            return
        if self._callback_from(text, (de or "").upper()) == call:
            self.active_last_heard = time.time()
            return

    def _active_silence_exceeded_locked(self, now: float) -> bool:
        """Active station stopped calling / drifted away mid-CQ (no QSO started)."""
        if not self.active:
            return False
        if self.heard_reply:
            return False  # established QSO / callback: stay until QSO Logged
        if self.silence_timeout <= 0:
            return False  # disabled
        if self.status.get("transmitting"):
            return False  # can't hear anyone while WE transmit (half-duplex)
        last = self.active_last_heard or self.active_started
        if last <= 0:
            return False
        return (now - last) >= self.silence_timeout

    def check_active_silence(self) -> None:
        """Auto-advance hunt rotation if active stops calling or drifts away mid-CQ."""
        with self.lock:
            now = time.time()
            if not self._active_silence_exceeded_locked(now):
                return
            ident = self.ident
            halt_call = self.active
            last = self.active_last_heard or self.active_started
            since = int(max(0, now - last))
            self._drop_active_locked(
                f"not heard for {since}s — stopped calling / drifted away, advancing"
            )
        self._send(pack_halt_tx(ident, auto_tx_only=False))
        if halt_call:
            self._highlight(ident, halt_call, queued=False)
        # If another queued station CQ'd recently, Reply immediately.
        self._try_next_queued_cq()

    def _drop_active_locked(self, reason: str) -> None:
        call = self.active
        if not call:
            return
        self.event(f"{call}: {reason}")
        # Consistent with QSO-logged / base: drop the call from every queue.
        self._remove_call_locked(call)
        self.active = None
        self.active_started = 0.0
        self.active_last_heard = 0.0
        self.cycles_on_active = 0
        self.heard_reply = False
        self._skip_ignore_dx = call
        self._skip_ignore_until = time.time() + 45.0
        self._save_locked()

    def _band_allowed(self, band: str) -> bool:
        """True if `band` (e.g. '20m') is inside the operator's watch list."""
        if not self.watch_bands:
            return True
        return (band or "").strip().upper() in self.watch_bands

    def _mode_allowed(self, mode: Optional[str]) -> bool:
        """True if `mode` (marker '~' or name 'FT8') is inside the watch list."""
        if not self.watch_modes:
            return True
        return normalize_mode(mode) in self.watch_modes

    def _watch_ok(self, band: str, mode: Optional[str]) -> bool:
        """Band + mode watch gate for auto-Reply and callbacks."""
        return self._band_allowed(band) and self._mode_allowed(mode)

    def _busy_locked(self) -> bool:
        st = self.status
        if st.get("transmitting"):
            return True
        if st.get("tx_enabled") and st.get("dx_call"):
            dx = (st.get("dx_call") or "").upper()
            if (
                self._skip_ignore_dx
                and dx == self._skip_ignore_dx
                and time.time() < self._skip_ignore_until
            ):
                return False
            # A QSO is already in progress (ours or the operator's).
            return True
        return False

    def mark_worked(self, call: str, band: str, mode: str, day: Optional[str] = None) -> bool:
        """Mark a QSO worked — once per UTC day, per band. Returns True if newly marked."""
        call_u = (call or "").strip().upper()
        band_u = (band or "").strip().upper()
        if not call_u or not band_u:
            return False
        day_u = (day or time.strftime("%Y-%m-%d", time.gmtime()))
        key = (call_u, band_u, day_u)
        if key in self.worked_days:
            return False
        self.worked_days.add(key)
        self.worked.add((call_u, band_u, (mode or "").strip().upper()))
        return True

    def _was_worked_today(self, call: str, band: str, mode: str = "") -> bool:
        """True if this callsign was worked once already today (per band)."""
        today = time.strftime("%Y-%m-%d", time.gmtime())
        return ((call or "").strip().upper(), (band or "").strip().upper(), today) in self.worked_days

    def _try_next_queued_cq(self) -> None:
        """Reply to the highest-priority fresh CQ (lever or queue), if any."""
        snap: Optional[DecodeSnap] = None
        highlight_call: Optional[str] = None
        with self.lock:
            if not self.armed or self.active:
                return
            if self.status.get("transmitting"):
                return
            special = self.status.get("special_op") or 0
            if special in (6, 7):
                return
            band = hz_to_band(self.status["dial_freq"]) if self.status.get("dial_freq") else ""
            mode_name = (self.status.get("mode") or "").upper()
            cur = self._current_key_locked()
            now = time.time()
            # Never re-pick a station we just dropped (Skip / TX-timeout /
            # silence advance): its last CQ is still fresh and lever matches
            # score regardless of queue membership. Honour the ignore window.
            skip_dx: Optional[str] = None
            if self._skip_ignore_dx and now < self._skip_ignore_until:
                skip_dx = self._skip_ignore_dx
            fresh: list[dict[str, Any]] = []
            for e in self.recent_cqs:
                if now - float(e["t"]) > PRIORITY_FRESH_S:
                    continue
                if skip_dx and e["call"] == skip_dx:
                    continue
                if not e.get("message") or not e.get("mode"):
                    continue
                if not self._band_allowed(band):
                    # Outside the operator's band watch — never answer CQ on it.
                    return
                if not self._mode_allowed(e.get("mode")):
                    continue
                if not self._cq_on_current_locked(e, cur):
                    # CQ heard on another band/mode — not for this queue.
                    continue
                fresh.append(e)
            if not fresh:
                return
            self._roll_logged_day_locked()
            ranked: list[tuple[int, dict[str, Any]]] = []
            for e in fresh:
                target = e["call"]
                if self.skip_b4 and (
                    target in self.logged_today or self._was_worked_today(target, band, mode_name)
                ):
                    continue
                sc = self._cq_priority_score_locked(target, e.get("dir") or "")
                if sc is None:
                    continue
                ranked.append((sc, e))
            if not ranked:
                return
            ranked.sort(key=lambda pair: pair[0], reverse=True)
            _sc, e = ranked[0]
            target = e["call"]
            dx = (self.status.get("dx_call") or "").upper()
            if self._busy_locked() and dx not in ("", target):
                return
            self.active = target
            self.active_key = cur
            self.active_started = now
            self.active_last_heard = now
            self.cycles_on_active = 0
            self.heard_reply = False
            for k in self._matching_keys_locked(cur):
                hit = False
                for item in self.queues[k]:
                    if item.call == target:
                        item.attempts += 1
                        hit = True
                        break
                if hit:
                    self.active_key = k
                    break
            self._save_locked()
            msg = str(e["message"])
            lever = self._matching_lever_tag_locked(e.get("dir") or "")
            why = f"lever {lever}" if lever else "next after skip"
            self.event(f"REPLY → {msg}  ({why}, snr {e['snr']}, df {e['df']})")
            snap = DecodeSnap(
                ident=self.ident,
                time=int(e.get("time") or 0),
                snr=int(e["snr"]),
                dt=float(e.get("dt") or 0.0),
                df=int(e["df"]),
                mode=str(e["mode"]),
                message=msg,
                low_confidence=bool(e.get("low_confidence")),
            )
            highlight_call = target
        if snap is None:
            return
        pkt = pack_reply(
            snap.ident,
            snap.time,
            snap.snr,
            snap.dt,
            snap.df,
            snap.mode,
            snap.message,
            snap.low_confidence,
            modifiers=MOD_NONE,
        )
        self._send(pkt)
        if highlight_call:
            self._highlight(snap.ident, highlight_call, queued=True)

    def on_status(self, ident: str, st: dict[str, Any], peer: tuple[str, int]) -> None:
        halt_ident = None
        halt_call = None
        with self.lock:
            self.ident = ident
            self.peer = peer
            prev = self.status
            self.status = st
            # Count a finished transmit period as one unanswered TX turn.
            if (
                self.active
                and not self.heard_reply
                and prev.get("transmitting")
                and not st.get("transmitting")
            ):
                self.cycles_on_active += 1
                self.event(
                    f"{self.active}: TX turn {self.cycles_on_active}/{self.timeout_cycles}"
                )
                if self.cycles_on_active >= self.timeout_cycles:
                    halt_call = self.active
                    halt_ident = ident
                    self._drop_active_locked(
                        f"timed out after {self.timeout_cycles} TX turns"
                    )
        if halt_ident:
            self._send(pack_halt_tx(halt_ident, auto_tx_only=False))
            if halt_call:
                self._highlight(halt_ident, halt_call, queued=False)
            self._try_next_queued_cq()
        else:
            self.check_active_silence()

    def on_clear(self) -> None:
        # Band Activity was erased: prior decodes can no longer be Replied to.
        # The next CQ decode will be used instead. Nothing else to do.
        return

    def on_qso_logged(self, qso: dict[str, Any]) -> None:
        call = (qso.get("dx_call") or "").upper()
        with self.lock:
            band = hz_to_band(self.status["dial_freq"]) if self.status.get("dial_freq") else ""
            mode = (self.status.get("mode") or qso.get("mode") or "").upper()
            self.mark_worked(call, band, mode)
            self._mark_logged_locked(call)
            self.event(f"logged {call}  {qso.get('report_sent','')}/{qso.get('report_rcvd','')}  {band}")
            if self.active and self.active == call:
                ident = self.ident
                # QSO worked on this band/mode: drop them from every queue.
                self._drop_active_locked("QSO logged — next in queue on their next CQ")
            else:
                # Even if we weren't the one who started it, drop them from every queue.
                ident = self.ident
                if self._remove_call_locked(call):
                    self._save_locked()
                    self.event(f"{call} removed from queue after log")
        if call:
            self._highlight(ident, call, queued=False)

    @staticmethod
    def _callback_from(msg: str, de: str) -> Optional[str]:
        """If msg is directed at us, return the other station's callsign."""
        if not de:
            return None
        m = DIRECTED_RE.match((msg or "").strip())
        if not m:
            return None
        tocall = m.group("tocall").upper()
        fromcall = m.group("fromcall").upper()
        if tocall != de or fromcall == de:
            return None
        if not CALL_RE.match(fromcall):
            return None
        return fromcall

    def _make_snap_locked(self, ident: str, dec: dict[str, Any], msg: str) -> DecodeSnap:
        return DecodeSnap(
            ident=ident,
            time=dec["time"],
            snr=dec["snr"],
            dt=dec["dt"],
            df=dec["df"],
            mode=dec["mode"],
            message=msg,
            low_confidence=dec["low_confidence"],
        )

    def on_decode(self, ident: str, dec: dict[str, Any], peer: tuple[str, int]) -> None:
        if dec.get("off_air") or not dec.get("new"):
            return
        msg = dec.get("message") or ""
        cq = parse_cq(msg)
        snap = None
        highlight_call: Optional[str] = None
        with self.lock:
            self.ident = ident
            self.peer = peer
            st = self.status
            de = (st.get("de_call") or "").upper()
            band = hz_to_band(st["dial_freq"]) if st.get("dial_freq") else ""
            mode_name = (st.get("mode") or MODE_MARKERS.get(dec.get("mode") or "", "")).upper()

            # Hunt rotation: CQ re-call or a message to us from active is a sign of life.
            self._note_active_heard_locked(msg, de)

            if cq:
                self._note_cq_locked(
                    {
                        "call": cq["call"],
                        "dir": cq["dir"],
                        "grid": cq["grid"],
                        "snr": dec["snr"],
                        "dt": dec["dt"],
                        "df": dec["df"],
                        "mode": dec["mode"],
                        "time": dec["time"],
                        "low_confidence": dec["low_confidence"],
                        "message": msg,
                        "t": time.time(),
                        "band": canon_band_key(band),
                        # canonical mode key (not just the decode marker)
                        "mode_key": canon_mode_key(mode_name),
                    }
                )

            callback_from = self._callback_from(msg, de)
            if callback_from and self.active == callback_from:
                # Stay with them until QSO Logged — ignore TX-turn timeout.
                self.heard_reply = True

            if not self.armed:
                return

            special = st.get("special_op") or 0

            # --- Callback: station calling us — pick up and finish the QSO ---
            if callback_from and special not in (6, 7) and self._watch_ok(band, dec.get("mode")):
                if self.active and self.active != callback_from:
                    pass  # already driving another QSO
                elif self._busy_locked() and (st.get("dx_call") or "").upper() not in (
                    "",
                    callback_from,
                ):
                    self.event(
                        f"{callback_from} called us, but a QSO with {st.get('dx_call')} is in progress"
                    )
                else:
                    tx_live = bool(st.get("tx_enabled") or st.get("transmitting"))
                    if self.active != callback_from:
                        self.active = callback_from
                        self.active_key = self._current_key_locked()
                        self.active_started = time.time()
                        self.active_last_heard = time.time()
                        self.cycles_on_active = 0
                        self.heard_reply = True
                        self.event(
                            f"CALLBACK ← {msg}  (snr {dec['snr']}, df {dec['df']})"
                        )
                        snap = self._make_snap_locked(ident, dec, msg)
                        highlight_call = callback_from
                    elif not tx_live:
                        self.heard_reply = True
                        self.event(
                            f"CALLBACK re-REPLY ← {msg}  (snr {dec['snr']}, df {dec['df']})"
                        )
                        snap = self._make_snap_locked(ident, dec, msg)
                        highlight_call = callback_from
                    # else Auto Seq already running — leave it alone

            # --- CQ auto-call: levers beat queue; skipped if callback already set Reply ---
            if snap is None and cq:
                target = cq["call"]
                dir_str = cq.get("dir") or ""
                # Same per-band/mode gate as _try_next_queued_cq: CQ must be
                # heard on the currently tuned band/mode (or a wildcard key).
                cur_key = self._current_key_locked()
                on_current = self._cq_on_current_locked(
                    {"band": canon_band_key(band), "mode_key": canon_mode_key(mode_name)},
                    cur_key,
                )
                score = self._cq_priority_score_locked(target, dir_str) if on_current else None
                if score is not None:
                    self._roll_logged_day_locked()
                    if self.skip_b4 and (
                        target in self.logged_today or (target, band, mode_name) in self.worked
                    ):
                        why = (
                            f"already logged today UTC ({self.logged_day})"
                            if target in self.logged_today
                            else f"already logged this session on {band} {mode_name}"
                        )
                        self.event(f"{target} skipped ({why})")
                        if self._remove_call_locked(target):
                            self._save_locked()
                    elif special in (6, 7):  # Fox / Hound
                        self.event(
                            f"not calling {target}: special op mode is {SPECIAL_OP.get(special)}"
                        )
                    elif self.active and self.active != target:
                        pass
                    elif self._busy_locked() and (st.get("dx_call") or "").upper() not in (
                        "",
                        target,
                    ):
                        self.event(
                            f"{target} CQ heard, but a QSO with {st.get('dx_call')} is already in progress"
                        )
                    elif self.active == target:
                        if not self.heard_reply and self.cycles_on_active < self.timeout_cycles:
                            # WSJT-X often drops Enable Tx after one unanswered call.
                            if not (st.get("tx_enabled") or st.get("transmitting")):
                                self.event(
                                    f"re-REPLY → {msg}  (after {self.cycles_on_active}/{self.timeout_cycles} TX)"
                                )
                                snap = self._make_snap_locked(ident, dec, msg)
                                highlight_call = target
                    elif self._watch_ok(band, dec.get("mode")):
                        blocker = self._higher_priority_fresh_locked(target, dir_str)
                        if not blocker:
                            self.active = target
                            self.active_started = time.time()
                            self.active_last_heard = time.time()
                            self.cycles_on_active = 0
                            self.heard_reply = False
                            cur = self._current_key_locked()
                            self.active_key = cur
                            for k in self._matching_keys_locked(cur):
                                hit = False
                                for i in self.queues[k]:
                                    if i.call == target:
                                        i.attempts += 1
                                        hit = True
                                        break
                                if hit:
                                    self.active_key = k
                                    break
                            self._save_locked()
                            lever = self._matching_lever_tag_locked(dir_str)
                            via = f", lever {lever}" if lever else ""
                            self.event(
                                f"REPLY → {msg}  (snr {dec['snr']}, df {dec['df']}, mode {dec['mode']!r}{via})"
                            )
                            snap = self._make_snap_locked(ident, dec, msg)
                            highlight_call = target

        if snap is not None:
            pkt = pack_reply(
                snap.ident,
                snap.time,
                snap.snr,
                snap.dt,
                snap.df,
                snap.mode,
                snap.message,
                snap.low_confidence,
                modifiers=MOD_NONE,
            )
            self._send(pkt)
            if highlight_call:
                self._highlight(ident, highlight_call, queued=True)
        # Hunt rotation hardening: auto-advance if active stopped calling / drifted away.
        self.check_active_silence()

    def _highlight(self, ident: str, call: str, queued: bool) -> None:
        if not call or not ident:
            return
        if queued:
            pkt = pack_highlight(ident, call, bg=(255, 200, 0), fg=(0, 0, 0))
        else:
            pkt = pack_highlight(ident, call, bg=None, fg=None)
        self._send(pkt)

    def _send(self, pkt: bytes) -> None:
        with self.lock:
            sock, peer = self.sock, self.peer
        if not sock or not peer:
            return
        try:
            sock.sendto(pkt, peer)
        except OSError as exc:
            self.event(f"send failed: {exc}")


# ---------------------------------------------------------------------------
# UDP listener
# ---------------------------------------------------------------------------

def open_socket(bind: str, port: int, multicast: Optional[str]) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    sock.bind((bind, port))
    if multicast:
        # Join on INADDR_ANY and on loopback. Local WSJT-X multicast on Linux
        # often arrives only via lo; GridTracker docs also say to include it.
        for iface in ("0.0.0.0", "127.0.0.1"):
            try:
                mreq = struct.pack("4s4s", socket.inet_aton(multicast), socket.inet_aton(iface))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            except OSError as exc:
                print(f"multicast join {multicast} on {iface} failed: {exc}", file=sys.stderr)
    sock.settimeout(0.5)
    return sock


def udp_loop(q: CallQueue, sock: socket.socket, stop: threading.Event) -> None:
    q.sock = sock
    while not stop.is_set():
        try:
            data, addr = sock.recvfrom(65535)
        except socket.timeout:
            # Idle tick: hunt-rotation silence watchdog still runs when nothing arrives.
            q.check_active_silence()
            continue
        except OSError:
            if stop.is_set():
                break
            raise
        try:
            _schema, typ, ident, r = parse_header(data)
        except PacketError:
            continue
        try:
            if typ == STATUS:
                q.on_status(ident, parse_status(r), addr)
            elif typ == DECODE:
                q.on_decode(ident, parse_decode(r), addr)
            elif typ == QSO_LOGGED:
                q.on_qso_logged(parse_qso_logged(r))
            elif typ == CLEAR:
                q.on_clear()
            elif typ == CLOSE:
                q.event(f"{ident} closed")
            elif typ == HEARTBEAT:
                q.peer = addr
                q.ident = ident
        except PacketError as exc:
            q.event(f"parse error type {typ}: {exc}")


# ---------------------------------------------------------------------------
# Minimal localhost web UI
# ---------------------------------------------------------------------------

HTML = """<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8"><title>FT8 call queue</title>
<style>
 body{font:15px/1.4 system-ui,sans-serif;max-width:960px;margin:24px auto;padding:0 16px 72px;
      background:#111;color:#eee}
 h1{font-size:1.3rem;margin:0 0 8px}
 .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:8px 0}
 button,input{font:inherit;padding:6px 10px;border-radius:6px;border:1px solid #555;background:#222;color:#eee}
 button.arm{background:#245c24} button.disarm,button.halt{background:#6b1d1d}
 table{border-collapse:collapse;width:100%;margin:12px 0}
 th,td{text-align:left;padding:4px 8px;border-bottom:1px solid #333}
 .ok{color:#8d8} .bad{color:#f88} .muted{color:#aaa}
 pre{background:#1a1a1a;padding:8px;overflow:auto;height:200px}
 tr.queued{background:#2a2810}
 tr.queued td{border-bottom-color:#4a4520}
 tr.active-call{background:#1a3320;outline:1px solid #3a7a4a}
 tr.active-call td{border-bottom-color:#3a7a4a}
 tr.active-call td.callsign{color:#b6f0c0;font-weight:700}
 .calling-badge{display:inline-block;margin-left:8px;padding:1px 7px;border-radius:4px;
   background:#2f6b3c;color:#d8ffe0;font-size:11px;font-weight:700;letter-spacing:.02em;
   vertical-align:middle}
 .drag-handle{width:1.6em;cursor:grab;color:#888;user-select:none;text-align:center;
   font-size:1.05rem;letter-spacing:-.05em}
 .drag-handle:active{cursor:grabbing}
 tr.dragging{opacity:.45}
 tr.drag-over{box-shadow:inset 0 2px 0 #6af}
 .queue tbody tr[data-call]{cursor:default}
 .queue-group{margin:10px 0 14px;border:1px solid #2a2a2a;border-radius:8px;padding:6px 10px 4px}
 tr.lever-hit{background:#1a2438}
 tr.lever-hit td{border-bottom-color:#3a5080}
 .lever-badge{display:inline-block;margin-left:6px;padding:1px 6px;border-radius:4px;
   background:#3a5080;color:#cfe0ff;font-size:11px;font-weight:700;vertical-align:middle}
 #lever_weight{width:5.5em}
 .tip{position:relative;cursor:help;border-bottom:1px dotted #666}
 .tip:hover::after{
   content:attr(data-tip);position:absolute;left:0;top:calc(100% + 6px);z-index:40;
   min-width:180px;max-width:280px;padding:8px 10px;border-radius:6px;border:1px solid #555;
   background:#1c1c1c;color:#eee;font-size:12px;font-weight:400;line-height:1.35;
   white-space:normal;box-shadow:0 8px 24px #000a;pointer-events:none}
 .help-fab{
   position:fixed;right:18px;bottom:18px;z-index:50;width:44px;height:44px;border-radius:50%;
   border:1px solid #666;background:#2a2a2a;color:#eee;font:700 1.25rem/1 system-ui,sans-serif;
   cursor:pointer;box-shadow:0 6px 20px #0008}
 .help-fab:hover{background:#333;border-color:#888}
 .help-backdrop{
   display:none;position:fixed;inset:0;z-index:60;background:#0008}
 .help-backdrop.open{display:block}
 .help-panel{
   display:none;position:fixed;right:18px;bottom:72px;z-index:70;width:min(520px,calc(100vw - 24px));
   max-height:min(70vh,640px);overflow:auto;background:#181818;color:#eee;
   border:1px solid #555;border-radius:10px;box-shadow:0 12px 40px #000a;padding:0}
 .help-panel.open{display:flex;flex-direction:column}
 .help-head{
   display:flex;align-items:center;gap:8px;padding:10px 12px;border-bottom:1px solid #333;
   position:sticky;top:0;background:#181818}
 .help-head h2{margin:0;font-size:1rem;flex:1}
 .help-body{padding:12px 16px 20px;font-size:13px;line-height:1.45}
 .help-body h1{font-size:1.15rem;margin:0 0 10px}
 .help-body h2{font-size:1.05rem;margin:18px 0 8px;border-bottom:1px solid #333;padding-bottom:4px}
 .help-body h3{font-size:0.95rem;margin:14px 0 6px}
 .help-body p{margin:0 0 10px}
 .help-body ul,.help-body ol{margin:0 0 10px;padding-left:1.3em}
 .help-body li{margin:0 0 4px}
 .help-body code{background:#222;padding:1px 4px;border-radius:3px;font-size:12px}
 .help-body pre{height:auto;max-height:180px;margin:0 0 10px;font-size:12px}
 .help-body a{color:#9cf}
 .help-body table{font-size:12px;margin:8px 0}
 .help-body th,.help-body td{padding:3px 6px}
</style></head>
<body>
<h1 title="Attended FT8 companion for WSJT-X / JTDX. Arm must be on before it will Reply.">FT8 call queue</h1>
<p class="muted">Attended operator aid. Stay at the radio. Armed must be on to transmit.
  <span class="tip" data-tip="Hover any control for a short tip. Click ? (bottom right) for the full README help.">Tips</span>
</p>
<div class="row">
  <strong id="state" class="tip" data-tip="Arm enables auto-Reply. Callback QSOs stay until logged; otherwise TX-turn budget applies.">…</strong>
  <span id="radio" class="muted tip" data-tip="Live status from the last WSJT-X Status UDP packet (band, mode, DX call, TX)."></span>
</div>
<div class="row">
  <button class="arm tip" data-tip="Enable auto-calling: reply to queued CQs and pick up stations that call you back." onclick="post('/api/arm')">Arm</button>
  <button class="disarm tip" data-tip="Stop starting new QSOs. Does not send Halt Tx by itself." onclick="post('/api/disarm')">Disarm</button>
  <button class="halt tip" data-tip="Send Halt Tx to WSJT-X and disarm immediately." onclick="post('/api/halt')">Halt Tx + disarm</button>
  <button class="tip" data-tip="Drop the current call (active, DX if queued, or top of queue), Halt Tx if needed, and Reply to the next fresh queued CQ if one is available." onclick="post('/api/skip')">Skip current</button>
  <label class="muted tip" data-tip="Unanswered TX periods before giving up on a queued CQ. Callbacks are exempt and run until logged.">TX turns
    <select id="tx_turns" onchange="post('/api/tx-turns',{turns:+this.value})">
      <option value="1">1</option>
      <option value="3">3</option>
      <option value="5">5</option>
    </select>
  </label>
  <label class="muted tip" data-tip="Auto-advance hunt rotation: drop the active station and call the next queued CQ if it stops calling (no CQ re-call, no answer) or drifts away for this long. Off disables; QSOs in progress are unaffected.">Silence
    <select id="silence_timeout" onchange="post('/api/silence-timeout',{seconds:+this.value})">
      <option value="0">off</option>
      <option value="45">45 s</option>
      <option value="90">90 s</option>
      <option value="120">2 min</option>
      <option value="180">3 min</option>
    </select>
  </label>
</div>
<div class="row">
  <input id="call" class="tip" data-tip="Type a callsign and press Enter or Add. Queue is saved to disk across restarts." placeholder="callsign" onkeydown="if(event.key==='Enter')add()">
  <input id="add_band" class="tip" data-tip="Band for this call (e.g. 20m, 40m). Blank = currently tuned band. 'ANY' = any band." placeholder="band" style="width:7em">
  <input id="add_mode" class="tip" data-tip="Mode for this call (e.g. FT8, FT4). Blank = current mode. 'ANY' = any mode." placeholder="mode" style="width:7em">
  <button class="tip" data-tip="Append this callsign to the queue for the given band/mode (worked top-down when several are calling). Blank band/mode = currently tuned radio." onclick="add()">Add to queue</button>
  <label class="muted tip" data-tip="Remove a station from Recent CQs after this long without a new CQ from them.">Clear CQ after
    <select id="cq_ttl" onchange="post('/api/cq-ttl',{seconds:+this.value})">
      <option value="0">never</option>
      <option value="120">2 min</option>
      <option value="300">5 min</option>
      <option value="600">10 min</option>
      <option value="1800">30 min</option>
    </select>
  </label>
</div>
<div class="row">
  <h2 class="tip" style="margin:0;flex:1" data-tip="CQ/QRZ directive tags (the token after CQ, e.g. DX or POTA). Matching CQs outrank the callsign queue. Higher weight wins among levers.">CQ priority levers</h2>
</div>
<div class="row">
  <input id="lever_tag" class="tip" data-tip="Directive after CQ/QRZ, e.g. DX, POTA, NA. Single token." placeholder="DX / POTA / …" onkeydown="if(event.key==='Enter')addLever()">
  <input id="lever_weight" class="tip" type="number" min="1" step="1" value="10" style="width:5.5em"
         data-tip="Priority weight. Higher number wins over lower levers and always over the callsign queue." title="weight">
  <button class="tip" data-tip="Add or update this CQ directive lever." onclick="addLever()">Add lever</button>
</div>
<table id="levers"><thead><tr><th>Tag</th><th>Weight</th><th></th></tr></thead><tbody></tbody></table>
<div class="row">
  <h2 class="tip" style="margin:0;flex:1" data-tip="Stations to answer on their next CQ/QRZ, split into one queue per band/mode. Only the queue for the currently tuned band/mode (plus ANY wildcard queues) is worked. Drag rows to reorder — higher rows win when two are calling. CQ levers still outrank this list. Persisted on disk.">Queues <span class="muted" style="font-size:12px">one per band/mode</span></h2>
  <button class="tip" data-tip="Empty the entire queue on every band/mode and clear the active target. Does not Halt Tx by itself." onclick="if(confirm('Clear ALL queues on every band/mode?'))post('/api/queue/clear')">Clear all queues</button>
</div>
<div id="queues"></div>
<div class="row">
  <h2 class="tip" style="margin:0;flex:1" data-tip="Deduped CQ/QRZ decodes. Age since last heard. Logged-today UTC calls are hidden. DXCC from cty.dat.">Recent CQs</h2>
  <label class="muted tip" data-tip="How already-queued callsigns appear in Recent CQs: none, highlight, hide queue button, or both.">Queued stations
    <select id="queued_cq_style" onchange="post('/api/queued-cq-style',{style:this.value})">
      <option value="none">none</option>
      <option value="highlight">highlight row</option>
      <option value="hide_btn">remove queue button</option>
      <option value="both">both</option>
    </select>
  </label>
</div>
<table id="cqs"><thead><tr><th>Call</th><th>Last CQ</th><th>SNR</th><th>Hz</th><th>Message</th><th class="tip" data-tip="Entity from Big CTY (cty.dat), same source WSJT-X uses locally.">DXCC</th><th></th></tr></thead><tbody></tbody></table>
<h2 class="tip" data-tip="Companion event log (queue changes, Reply, callback, timeouts, logs).">Log</h2>
<pre id="log"></pre>

<button type="button" class="help-fab" id="help_fab" title="Open help (README)" aria-label="Help">?</button>
<div class="help-backdrop" id="help_backdrop" hidden></div>
<div class="help-panel" id="help_panel" role="dialog" aria-label="Help" hidden>
  <div class="help-head">
    <h2>Help</h2>
    <span class="muted" style="font-size:12px">from README.md</span>
    <button type="button" id="help_close" title="Close help">Close</button>
  </div>
  <div class="help-body" id="help_body"><p class="muted">Loading…</p></div>
</div>

<script>
async function post(url, body){
  await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},
                  body: body ? JSON.stringify(body) : '{}'});
  await refresh();
}
async function add(){
  const c = document.getElementById('call').value.trim();
  if(!c) return;
  const band = document.getElementById('add_band').value.trim();
  const mode = document.getElementById('add_mode').value.trim();
  const body = {call:c};
  if(band) body.band = band;
  if(mode) body.mode = mode;
  await post('/api/queue',body);
  document.getElementById('call').value='';
}
function ageLabel(sec){
  sec = Math.max(0, Math.floor(+sec || 0));
  if(sec < 60) return sec + 's';
  const m = Math.floor(sec / 60), s = sec % 60;
  if(m < 60) return s ? (m + 'm ' + s + 's') : (m + 'm');
  const h = Math.floor(m / 60), rm = m % 60;
  return rm ? (h + 'h ' + rm + 'm') : (h + 'h');
}
let queueDragging = false;
let dragCall = null;

async function refresh(){
  if(queueDragging) return;
  const s = await (await fetch('/api/status')).json();
  const st = s.status || {};
  document.getElementById('state').innerHTML =
    s.armed ? '<span class="ok">ARMED</span>' : '<span class="bad">disarmed</span>'
    + (s.active
        ? (s.heard_reply
            ? ' — QSO with <strong>'+s.active+'</strong> (callback — until logged)'
            : ' — calling <strong>'+s.active+'</strong> ('+s.cycles_on_active+'/'+s.timeout_cycles+' TX)')
        : '');
  document.getElementById('radio').textContent =
    [st.band, st.mode, st.de_call, st.tx_enabled ? 'Tx enabled' : '', st.transmitting ? 'TRANSMITTING' : '',
     st.dx_call ? ('DX '+st.dx_call) : '', st.special_op && st.special_op!=='NONE' ? st.special_op : ''].filter(Boolean).join(' · ');
  const turns = document.getElementById('tx_turns');
  if(document.activeElement !== turns){
    const tv = String(s.timeout_cycles ?? 3);
    if([...turns.options].some(o => o.value === tv)) turns.value = tv;
  }
  const sil = document.getElementById('silence_timeout');
  if(sil && document.activeElement !== sil){
    const sv = String(Math.round(s.silence_timeout ?? 90));
    if([...sil.options].some(o => o.value === sv)) sil.value = sv;
  }
  const ttl = document.getElementById('cq_ttl');
  if(document.activeElement !== ttl){
    const v = String(s.cq_ttl ?? 600);
    if([...ttl.options].some(o => o.value === v)) ttl.value = v;
    else { ttl.value = v; if(ttl.value !== v){ const o=document.createElement('option'); o.value=v; o.textContent=(+v?((+v)/60)+' min': 'never'); ttl.appendChild(o); ttl.value=v; } }
  }
  const qstyle = document.getElementById('queued_cq_style');
  if(document.activeElement !== qstyle){
    const qs = s.queued_cq_style || 'both';
    if([...qstyle.options].some(o => o.value === qs)) qstyle.value = qs;
  }
  const style = s.queued_cq_style || 'both';
  const doHighlight = style === 'highlight' || style === 'both';
  const hideBtn = style === 'hide_btn' || style === 'both';
  document.querySelector('#levers tbody').innerHTML = (s.cq_levers||[]).map(lev =>
    `<tr><td><strong>${esc(lev.tag)}</strong></td>
     <td><input class="tip" type="number" min="1" step="1" value="${esc(String(lev.weight))}"
          data-tip="Higher weight wins among levers." data-tag="${attr(lev.tag)}"
          onchange="post('/api/levers',{tag:this.dataset.tag,weight:+this.value})" style="width:5.5em"></td>
     <td><button class="tip" data-tip="Remove this CQ lever." data-tag="${attr(lev.tag)}"
          onclick="post('/api/levers/delete',{tag:this.dataset.tag})">remove</button></td></tr>`
  ).join('') || '<tr><td colspan=3 class="muted">none — add DX, POTA, … to auto-call those CQs above the queue</td></tr>';
  renderQueues(s);
  document.querySelector('#cqs tbody').innerHTML = (s.recent_cqs||[]).map(i => {
    const queued = !!i.queued;
    const lever = i.lever_tag;
    const cls = lever ? ' class="lever-hit"' : ((queued && doHighlight) ? ' class="queued"' : '');
    const leverBadge = lever
      ? `<span class="lever-badge tip" data-tip="Matches CQ lever ${esc(lever)} (weight ${esc(String(i.lever_weight))}). Outranks the callsign queue.">${esc(lever)}:${esc(String(i.lever_weight))}</span>`
      : '';
    let action = '';
    if(queued && hideBtn){
      action = '<span class="muted tip" data-tip="Already in the queue.">queued</span>';
    } else {
      action = `<button class="tip" data-tip="Add this callsign to the queue." data-call="${attr(i.call)}" onclick="post('/api/queue',{call:this.dataset.call})">queue</button>`;
    }
    return `<tr${cls}><td>${esc(i.call)}${leverBadge}</td><td class="muted tip" data-tip="Time since this station's last CQ/QRZ decode.">${ageLabel(i.age_s)}</td><td>${i.snr}</td><td>${i.df}</td><td>${esc(i.message)}</td>
     <td class="muted tip" data-tip="DXCC entity from cty.dat (not sent over UDP).">${esc(dxccLabel(i))}</td>
     <td>${action}</td></tr>`;
  }).join('') || '<tr><td colspan=7 class="muted">none yet</td></tr>';
  document.getElementById('log').textContent = (s.log||[]).join('\\n');
}
async function addLever(){
  const tag = document.getElementById('lever_tag').value.trim();
  const weight = +document.getElementById('lever_weight').value || 10;
  if(!tag) return;
  await post('/api/levers',{tag, weight});
  document.getElementById('lever_tag').value='';
}
function dxccLabel(i){
  if(i.label) return i.label;
  if(i.entity) return i.entity;
  if(i.cq_zone) return 'CQ Zone '+i.cq_zone;
  return '';
}
function esc(s){ return String(s).replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function attr(s){ return esc(s); }

function renderQueues(s){
  const root = document.getElementById('queues');
  const groups = s.queues || [];
  const cur = s.current_key || '';
  if(!groups.length){
    root.innerHTML = '<p class="muted">No queued calls. Add a call above (blank band/mode = currently tuned radio) or click queue in Recent CQs.</p>';
    return;
  }
  root.innerHTML = groups.map(g => {
    const band = g.band, mode = g.mode, key = g.key;
    const isCurrent = key === cur;
    const any = band === 'ANY' || mode === 'ANY';
    const rows = (g.items||[]).map(i => {
      const isActive = !!s.active && s.active === i.call && (!s.active_key || s.active_key === key);
      const badge = isActive
        ? (s.heard_reply
            ? '<span class="calling-badge tip" data-tip="In a callback QSO with this station until logged.">QSO</span>'
            : '<span class="calling-badge tip" data-tip="Currently calling this station ('+esc(String(s.cycles_on_active||0))+'/'+esc(String(s.timeout_cycles||3))+' TX turns).">calling</span>')
        : '';
      const rowCls = isActive ? ' class="active-call"' : '';
      return `<tr${rowCls} data-call="${attr(i.call)}" data-band="${attr(band)}" data-mode="${attr(mode)}"><td class="drag-handle tip" draggable="true" data-tip="Drag to reorder (higher = higher priority)">⠿</td>
       <td class="callsign">${esc(i.call)}${badge}</td><td>${esc(i.note||'')}</td><td title="How many times auto-Reply has been started for this call">${i.attempts}</td>
       <td><button class="tip" data-tip="Remove this callsign from this queue." data-call="${attr(i.call)}" onclick="rm(this.dataset.call, this.closest('tr').dataset.band, this.closest('tr').dataset.mode)">remove</button></td></tr>`;
    }).join('');
    const badge = (isCurrent ? ' <span class="calling-badge" title="Currently tuned band/mode — this queue is active.">current</span>' : '')
      + (any ? ' <span class="lever-badge" title="Wildcard queue: applies on every band/mode not covered by a more specific queue.">wildcard</span>' : '');
    return `<div class="queue-group" data-key="${attr(key)}">
      <div class="row">
        <h3 class="tip" style="margin:0;flex:1" data-tip="Queue for band ${esc(band)} / mode ${esc(mode)}. Only worked when this band/mode (or wildcard ANY) matches the radio.">${esc(band)} / ${esc(mode)}${badge}</h3>
        <button class="tip" data-tip="Empty just this queue." data-band="${attr(band)}" data-mode="${attr(mode)}" onclick="if(confirm('Clear queue '+this.dataset.band+' / '+this.dataset.mode+'?'))post('/api/queue/clear',{band:this.dataset.band,mode:this.dataset.mode})">Clear</button>
      </div>
      <table class="queue" data-band="${attr(band)}" data-mode="${attr(mode)}"><thead><tr><th class="tip" data-tip="Drag the handle to reorder."></th><th>Call</th><th>Note</th><th>Attempts</th><th></th></tr></thead><tbody>${rows}</tbody></table>
    </div>`;
  }).join('');
}

async function rm(call, band, mode){
  const q = new URLSearchParams();
  if(band !== undefined && band !== null) q.set('band', band);
  if(mode !== undefined && mode !== null) q.set('mode', mode);
  const suffix = q.toString() ? ('?'+q.toString()) : '';
  await fetch('/api/queue/'+encodeURIComponent(call)+suffix,{method:'DELETE'});
  await refresh();
}

const queuesRoot = document.getElementById('queues');
function clearDragOver(){
  queuesRoot.querySelectorAll('tr.drag-over').forEach(r => r.classList.remove('drag-over'));
}
queuesRoot.addEventListener('dragstart', e => {
  const handle = e.target.closest('.drag-handle');
  const tr = handle && handle.closest('tr[data-call]');
  if(!tr){ e.preventDefault(); return; }
  dragCall = tr.dataset.call;
  queueDragging = true;
  tr.classList.add('dragging');
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('text/plain', dragCall);
});
queuesRoot.addEventListener('dragend', () => {
  queueDragging = false;
  dragCall = null;
  clearDragOver();
  queuesRoot.querySelectorAll('tr.dragging').forEach(r => r.classList.remove('dragging'));
  refresh();
});
queuesRoot.addEventListener('dragover', e => {
  if(!dragCall) return;
  const tr = e.target.closest('tr[data-call]');
  if(!tr) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = 'move';
  clearDragOver();
  if(tr.dataset.call !== dragCall) tr.classList.add('drag-over');
});
queuesRoot.addEventListener('dragleave', e => {
  const tr = e.target.closest('tr[data-call]');
  if(tr) tr.classList.remove('drag-over');
});
queuesRoot.addEventListener('drop', async e => {
  e.preventDefault();
  const tr = e.target.closest('tr[data-call]');
  const call = dragCall;
  clearDragOver();
  queueDragging = false;
  dragCall = null;
  queuesRoot.querySelectorAll('tr.dragging').forEach(r => r.classList.remove('dragging'));
  if(!tr || !call){ refresh(); return; }
  const tbody = tr.closest('tbody');
  const rows = tbody ? [...tbody.querySelectorAll('tr[data-call]')] : [];
  const toIndex = rows.indexOf(tr);
  if(toIndex < 0 || tr.dataset.call === call){ refresh(); return; }
  await post('/api/queue/reorder', {call, index: toIndex, band: tr.dataset.band, mode: tr.dataset.mode});
});

const helpFab = document.getElementById('help_fab');
const helpPanel = document.getElementById('help_panel');
const helpBackdrop = document.getElementById('help_backdrop');
const helpBody = document.getElementById('help_body');
const helpClose = document.getElementById('help_close');
let helpLoaded = false;

function setHelpOpen(open){
  helpPanel.classList.toggle('open', open);
  helpBackdrop.classList.toggle('open', open);
  helpPanel.hidden = !open;
  helpBackdrop.hidden = !open;
}
async function openHelp(){
  setHelpOpen(true);
  if(helpLoaded) return;
  try{
    const r = await fetch('/api/help');
    const j = await r.json();
    helpBody.innerHTML = j.html || '<p class="bad">Help unavailable.</p>';
    helpLoaded = true;
  }catch(e){
    helpBody.innerHTML = '<p class="bad">Failed to load README help.</p>';
  }
}
helpFab.addEventListener('click', openHelp);
helpClose.addEventListener('click', () => setHelpOpen(false));
helpBackdrop.addEventListener('click', () => setHelpOpen(false));
document.addEventListener('keydown', e => { if(e.key === 'Escape') setHelpOpen(false); });

setInterval(refresh, 1000);
refresh();
</script>
</body></html>
"""


def _opt_str(v: Any) -> Optional[str]:
    """Optional string field: missing/empty -> None; otherwise string."""
    return _norm_opt(v)


def _norm_opt(v: Any) -> Optional[str]:
    """Normalize an optional value: None/'' -> None; else stripped string."""
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _inline_md(text: str) -> str:
    text = html_lib.escape(text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2" target="_blank" rel="noopener">\1</a>', text)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    return text


def readme_to_help_html(md: str) -> str:
    """Minimal Markdown → HTML for the floating help panel."""
    lines = md.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    in_code = False
    in_ul = False
    in_ol = False
    in_table = False
    para: list[str] = []

    def flush_para() -> None:
        nonlocal para
        if para:
            out.append("<p>" + _inline_md(" ".join(para)) + "</p>")
            para = []

    def close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    def close_table() -> None:
        nonlocal in_table
        if in_table:
            out.append("</tbody></table>")
            in_table = False

    for raw in lines:
        line = raw.rstrip()
        if line.startswith("```"):
            flush_para()
            close_lists()
            close_table()
            if in_code:
                out.append("</pre>")
                in_code = False
            else:
                out.append("<pre>")
                in_code = True
            continue
        if in_code:
            out.append(html_lib.escape(raw))
            continue
        if not line.strip():
            flush_para()
            close_lists()
            close_table()
            continue
        if line.startswith("|") and line.endswith("|"):
            flush_para()
            close_lists()
            cells = [c.strip() for c in line.strip("|").split("|")]
            if all(re.fullmatch(r":?-{3,}:?", c or "") for c in cells):
                continue
            if not in_table:
                out.append("<table><thead><tr>")
                out.append("".join(f"<th>{_inline_md(c)}</th>" for c in cells))
                out.append("</tr></thead><tbody>")
                in_table = True
                continue
            out.append("<tr>" + "".join(f"<td>{_inline_md(c)}</td>" for c in cells) + "</tr>")
            continue
        close_table()
        if line.startswith("### "):
            flush_para()
            close_lists()
            out.append(f"<h3>{_inline_md(line[4:])}</h3>")
            continue
        if line.startswith("## "):
            flush_para()
            close_lists()
            out.append(f"<h2>{_inline_md(line[3:])}</h2>")
            continue
        if line.startswith("# "):
            flush_para()
            close_lists()
            out.append(f"<h1>{_inline_md(line[2:])}</h1>")
            continue
        m_ul = re.match(r"^[-*] (.+)$", line)
        if m_ul:
            flush_para()
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{_inline_md(m_ul.group(1))}</li>")
            continue
        m_ol = re.match(r"^(\d+)\. (.+)$", line)
        if m_ol:
            flush_para()
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{_inline_md(m_ol.group(2))}</li>")
            continue
        close_lists()
        para.append(line.strip())
    flush_para()
    close_lists()
    close_table()
    if in_code:
        out.append("</pre>")
    return "\n".join(out)


def load_help_html() -> str:
    try:
        md = README_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        return f"<p class='bad'>Could not read README.md: {html_lib.escape(str(exc))}</p>"
    return readme_to_help_html(md)


def make_handler(q: CallQueue):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _json(self, obj: Any, code: int = 200) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _text(self, body: bytes, ctype: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                self._text(HTML.encode(), "text/html; charset=utf-8")
            elif path == "/api/status":
                self._json(q.snapshot())
            elif path == "/api/help":
                self._json({"html": load_help_html()})
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                data = {}
            path = urlparse(self.path).path
            if path == "/api/queue":
                self._json({"ok": q.add(
                    str(data.get("call") or ""),
                    str(data.get("note") or ""),
                    band=_opt_str(data.get("band")),
                    mode=_opt_str(data.get("mode")),
                )})
            elif path == "/api/queue/move":
                self._json({"ok": q.move(
                    str(data.get("call") or ""),
                    str(data.get("dir") or ""),
                    band=_opt_str(data.get("band")),
                    mode=_opt_str(data.get("mode")),
                )})
            elif path == "/api/queue/reorder":
                self._json({"ok": q.reorder(
                    str(data.get("call") or ""),
                    data.get("index"),
                    band=_opt_str(data.get("band")),
                    mode=_opt_str(data.get("mode")),
                )})
            elif path == "/api/queue/clear":
                self._json({"ok": q.clear(
                    band=_opt_str(data.get("band")),
                    mode=_opt_str(data.get("mode")),
                )})
            elif path == "/api/levers":
                try:
                    weight = int(data.get("weight", 10))
                except (TypeError, ValueError):
                    weight = 10
                self._json({"ok": q.add_lever(str(data.get("tag") or ""), weight)})
            elif path == "/api/levers/delete":
                self._json({"ok": q.remove_lever(str(data.get("tag") or ""))})
            elif path == "/api/arm":
                self._json({"ok": q.arm(True)})
            elif path == "/api/disarm":
                self._json({"ok": q.arm(False)})
            elif path == "/api/halt":
                self._json({"ok": q.halt()})
            elif path == "/api/skip":
                self._json({"ok": q.skip()})
            elif path == "/api/cq-ttl":
                try:
                    seconds = int(data.get("seconds"))
                except (TypeError, ValueError):
                    seconds = 0
                self._json({"ok": q.set_cq_ttl(seconds)})
            elif path == "/api/tx-turns":
                try:
                    turns = int(data.get("turns"))
                except (TypeError, ValueError):
                    turns = 3
                if turns not in (1, 3, 5):
                    turns = 3
                self._json({"ok": q.set_timeout_cycles(turns)})
            elif path == "/api/silence-timeout":
                try:
                    seconds = float(data.get("seconds"))
                except (TypeError, ValueError):
                    seconds = 90.0
                if seconds < 0:
                    seconds = 0.0
                self._json({"ok": q.set_silence_timeout(seconds)})
            elif path == "/api/queued-cq-style":
                self._json({"ok": q.set_queued_cq_style(str(data.get("style") or ""))})
            elif path == "/api/from-alert":
                # GridTracker cr-alert.sh can POST wanted CQs here.
                # Default: add as a suggestion only if "enqueue" is true.
                call = str(data.get("call") or "")
                note = str(data.get("note") or "gt-alert")
                if data.get("enqueue"):
                    self._json({"ok": q.add(
                        call,
                        note,
                        band=_opt_str(data.get("band")),
                        mode=_opt_str(data.get("mode")),
                    )})
                else:
                    q.event(f"alert (not auto-queued): {call} {note}")
                    self._json({"ok": "noted", "call": call})
            else:
                self._json({"error": "not found"}, 404)

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            prefix = "/api/queue/"
            if path.startswith(prefix):
                call = unquote(path[len(prefix):])
                query = parse_qs(parsed.query)
                band = (query.get("band") or [None])[0] or None
                mode = (query.get("mode") or [None])[0] or None
                self._json({"ok": q.remove(call, band=band, mode=mode)})
            else:
                self._json({"error": "not found"}, 404)

    return Handler


# ---------------------------------------------------------------------------
# Self-test of the on-wire format
# ---------------------------------------------------------------------------

def self_test() -> None:
    # Known type-4 Reply, field order from official NetworkMessage.hpp.
    ident, t, snr, dt, df = "WSJT-X", 12_345, -12, -0.5, 1269
    mode, msg, low, mods = "~", "CQ NP4TX FK68", False, 0
    pkt = pack_reply(ident, t, snr, dt, df, mode, msg, low, mods)
    schema, typ, got_id, r = parse_header(pkt)
    assert schema == SCHEMA and typ == REPLY and got_id == ident
    assert r.u32() == t and r.i32() == snr
    assert abs(r.f64() - dt) < 1e-12
    assert r.u32() == df and r.utf8() == mode and r.utf8() == msg
    assert r.bool() is False and r.u8() == 0
    assert r.remaining() == 0

    # Round-trip a synthetic Decode (type 2).
    w = Writer()
    w.header(DECODE, ident)
    w.bool(True)
    w.u32(t)
    w.i32(snr)
    w.f64(dt)
    w.u32(df)
    w.utf8(mode)
    w.utf8(msg)
    w.bool(False)
    w.bool(False)
    _s, typ, _i, r = parse_header(w.bytes())
    dec = parse_decode(r)
    assert typ == DECODE and dec["message"] == msg and dec["mode"] == "~"

    assert parse_cq("CQ NP4TX FK68")["call"] == "NP4TX"
    assert parse_cq("CQ DX KF0QGN EM29")["dir"] == "DX"
    assert parse_cq("CQ POTA W1ABC FN42")["call"] == "W1ABC"
    assert parse_cq("QRZ W1ABC/P")["call"] == "W1ABC/P"
    assert parse_cq("CQ") is None
    assert parse_cq("W1ABC KF0QGN EM29") is None
    hl = pack_highlight("WSJT-X", "NP4TX")
    _s, typ, _i, r = parse_header(hl)
    assert typ == HIGHLIGHT_CALLSIGN and r.utf8() == "NP4TX" and r.u8() == 1

    q = CallQueue(cq_ttl=60)
    with q.lock:
        q._note_cq_locked({"call": "W1ABC", "snr": -10, "df": 1000, "message": "CQ W1ABC", "t": time.time() - 5})
        q._note_cq_locked({"call": "W1ABC", "snr": -5, "df": 1100, "message": "CQ W1ABC FN42", "t": time.time()})
        q._note_cq_locked({"call": "K2XYZ", "snr": -12, "df": 500, "message": "CQ K2XYZ", "t": time.time() - 120})
        assert len(q.recent_cqs) == 1 and q.recent_cqs[0]["call"] == "W1ABC"
        assert q.recent_cqs[0]["snr"] == -5
        q._mark_logged_locked("W1ABC")
        assert not q.recent_cqs
        q._note_cq_locked({"call": "W1ABC", "snr": -1, "df": 1, "message": "CQ W1ABC", "t": time.time()})
        assert not q.recent_cqs  # still suppressed for UTC day
    snap = q.snapshot()
    assert snap["cq_ttl"] == 60
    assert "W1ABC" in snap["logged_today"]

    q3 = CallQueue(cq_ttl=600)
    assert q3.add("AA1AAA") == "queued AA1AAA on ANY/ANY"
    assert q3.add("BB2BBB") == "queued BB2BBB on ANY/ANY"
    assert q3.add("CC3CCC") == "queued CC3CCC on ANY/ANY"
    k3 = (ANY_KEY, ANY_KEY)
    assert q3.move("BB2BBB", "up") == "moved BB2BBB up"
    assert [i.call for i in q3.queues[k3]] == ["BB2BBB", "AA1AAA", "CC3CCC"]
    assert q3.move("BB2BBB", "up") == "BB2BBB already at top"
    assert q3.move("AA1AAA", "down") == "moved AA1AAA down"
    assert [i.call for i in q3.queues[k3]] == ["BB2BBB", "CC3CCC", "AA1AAA"]
    assert q3.reorder("AA1AAA", 0) == "moved AA1AAA to #1"
    assert [i.call for i in q3.queues[k3]] == ["AA1AAA", "BB2BBB", "CC3CCC"]
    assert q3.reorder("AA1AAA", 2) == "moved AA1AAA to #3"
    assert [i.call for i in q3.queues[k3]] == ["BB2BBB", "CC3CCC", "AA1AAA"]
    assert q3.reorder("AA1AAA", 2) == "AA1AAA unchanged"
    now = time.time()
    with q3.lock:
        q3.recent_cqs = [
            {"call": "BB2BBB", "snr": -5, "df": 1, "message": "CQ BB2BBB", "t": now},
            {"call": "AA1AAA", "snr": -8, "df": 2, "message": "CQ AA1AAA", "t": now},
        ]
        assert q3._higher_priority_fresh_locked("AA1AAA") == "BB2BBB"
        assert q3._higher_priority_fresh_locked("BB2BBB") is None
        assert q3._higher_priority_fresh_locked("CC3CCC") == "BB2BBB"
        q3.recent_cqs[0]["t"] = now - (PRIORITY_FRESH_S + 5)
        assert q3._higher_priority_fresh_locked("AA1AAA") is None

    # CQ directive levers outrank the callsign queue; higher weight wins.
    ql = CallQueue(cq_ttl=600)
    assert ql.add("W1QUE") == "queued W1QUE on ANY/ANY"
    assert ql.add_lever("DX", 50) == "added lever DX=50"
    assert ql.add_lever("POTA", 20) == "added lever POTA=20"
    assert ql.add_lever("dx", 80) == "updated lever DX=80"
    assert [lev.tag for lev in ql.cq_levers] == ["DX", "POTA"]
    assert ql._lever_weight_locked("DX") == 80
    assert ql._lever_weight_locked("POTA") == 20
    assert ql._lever_weight_locked("") is None
    assert ql._cq_priority_score_locked("Z2DX", "DX") > ql._cq_priority_score_locked(
        "W1QUE", ""
    )
    now_l = time.time()
    with ql.lock:
        ql.recent_cqs = [
            {"call": "W1QUE", "dir": "", "t": now_l},
            {"call": "Z2DX", "dir": "DX", "t": now_l},
            {"call": "P1OTA", "dir": "POTA", "t": now_l},
        ]
        assert ql._higher_priority_fresh_locked("W1QUE", "") == "Z2DX"
        assert ql._higher_priority_fresh_locked("P1OTA", "POTA") == "Z2DX"
        assert ql._higher_priority_fresh_locked("Z2DX", "DX") is None
    assert ql.remove_lever("POTA") == "removed lever POTA"
    assert [lev.tag for lev in ql.cq_levers] == ["DX"]

    assert CallQueue._callback_from("KF0QGN W1ABC -12", "KF0QGN") == "W1ABC"
    assert CallQueue._callback_from("KF0QGN W1ABC RRR", "KF0QGN") == "W1ABC"
    assert CallQueue._callback_from("CQ W1ABC FN42", "KF0QGN") is None
    assert CallQueue._callback_from("W1ABC KF0QGN -10", "KF0QGN") is None

    # Skip with no active still drops queue head and can pick the next fresh CQ.
    qs = CallQueue(cq_ttl=600)
    qs.add("AA1AAA")
    qs.add("BB2BBB")
    qs.arm(True)
    now = time.time()
    with qs.lock:
        qs.ident = "WSJT-X"
        qs.recent_cqs = [
            {
                "call": "BB2BBB",
                "snr": -6,
                "dt": 0.1,
                "df": 900,
                "mode": "~",
                "time": 123,
                "low_confidence": False,
                "message": "CQ BB2BBB DM79",
                "t": now,
            },
        ]
    assert qs.skip() == "skipped AA1AAA"
    assert [i.call for i in qs.queues[(ANY_KEY, ANY_KEY)]] == ["BB2BBB"]
    assert qs.active == "BB2BBB"
    assert qs.heard_reply is False

    # Skip while active clears and ignores leftover DX busy.
    qs2 = CallQueue(cq_ttl=600)
    qs2.add("K1AAA")
    qs2.add("K2BBB")
    qs2.arm(True)
    with qs2.lock:
        qs2.active = "K1AAA"
        qs2.status = {"tx_enabled": True, "dx_call": "K1AAA", "transmitting": False}
    assert qs2.skip() == "skipped K1AAA"
    assert qs2.active is None or qs2.active == "K2BBB"
    assert "K1AAA" not in [i.call for items in qs2.queues.values() for i in items]
    with qs2.lock:
        qs2.status = {"tx_enabled": True, "dx_call": "K1AAA", "transmitting": False}
        assert qs2._busy_locked() is False

    with tempfile.TemporaryDirectory() as td:
        state = Path(td) / "queue.json"
        q4 = CallQueue(state_path=state)
        q4.add("N0CALL")
        q4.add("K1ABC", note="dx")
        q4.move("K1ABC", "up")
        q4.add_lever("DX", 40)
        assert state.is_file()
        q5 = CallQueue(state_path=state)
        assert q5.load_state() == 2
        assert [i.call for i in q5.queues[(ANY_KEY, ANY_KEY)]] == ["K1ABC", "N0CALL"]
        assert q5.queues[(ANY_KEY, ANY_KEY)][0].note == "dx"
        assert [(lev.tag, lev.weight) for lev in q5.cq_levers] == [("DX", 40)]
        assert q5.clear() == "cleared 2"
        assert q5.queues == {}
        # clear() keeps levers; reload should still see DX lever with empty queue
        q6 = CallQueue(state_path=state)
        assert q6.load_state() == 0
        assert [(lev.tag, lev.weight) for lev in q6.cq_levers] == [("DX", 40)]

    help_html = load_help_html()
    assert "<h1>" in help_html and "Callback" in help_html
    assert "<strong>" in readme_to_help_html("**Arm** must be on")
    assert "<code>queue.py</code>" in readme_to_help_html("run `queue.py`")

    cty_path = resolve_cty_path()
    if cty_path:
        cty = CtyDB(cty_path)
        ak = cty.lookup("NL5Y")
        assert ak and ak.entity == "Alaska" and ak.cq_zone == "1", ak
        ar = cty.lookup("LU1VDF")
        assert ar and ar.entity == "Argentina" and ar.cq_zone == "13", ar
        us = cty.lookup("KD2UUC")
        assert us and us.entity == "United States" and us.label == "U.S.A.", us
        q2 = CallQueue(cq_ttl=600, cty=cty)
        with q2.lock:
            q2._note_cq_locked(
                {"call": "NL5Y", "snr": -9, "df": 1000, "message": "CQ NL5Y BP51", "t": time.time()}
            )
        assert q2.snapshot()["recent_cqs"][0]["label"] == "Alaska"
    else:
        print("cty.dat not found — skipped CTY assertions")

    # Band / mode watch filters.
    qw = CallQueue(cq_ttl=600, bands={"20M"}, modes={"FT8"})
    assert qw._band_allowed("20m") is True
    assert qw._band_allowed("40m") is False
    assert qw._mode_allowed("~") is True
    assert qw._mode_allowed("FT8") is True
    assert qw._mode_allowed("+") is False
    assert qw._mode_allowed("FT4") is False
    qw_all = CallQueue(cq_ttl=600)
    assert qw_all._band_allowed("20m") is True
    assert qw_all._mode_allowed("~") is True
    assert qw_all._watch_ok("20m", "~") is True
    assert qw_all._watch_ok("20m", None) is True

    # Hunt honours the band/mode watch.
    qh = CallQueue(cq_ttl=600, bands={"20M"}, modes={"FT8"})
    qh.add("W1ABC")
    qh.arm(True)
    qh.status = {
        "dial_freq": 14_200_000,
        "mode": "FT8",
        "special_op": 0,
        "transmitting": False,
        "tx_enabled": False,
        "dx_call": "",
    }
    qh.recent_cqs = [
        {
            "call": "W1ABC",
            "dir": "",
            "snr": -9,
            "df": 1000,
            "mode": "~",
            "time": 123,
            "low_confidence": False,
            "message": "CQ W1ABC FN42",
            "t": time.time(),
        },
    ]
    qh._try_next_queued_cq()
    assert qh.active == "W1ABC"
    assert qh.heard_reply is False
    assert qh.cycles_on_active == 0
    qh_off = CallQueue(cq_ttl=600, bands={"40M"}, modes={"FT8"})
    qh_off.add("W1ABC")
    qh_off.arm(True)
    qh_off.status = {
        "dial_freq": 14_200_000,
        "mode": "FT8",
        "special_op": 0,
        "transmitting": False,
        "tx_enabled": False,
        "dx_call": "",
    }
    qh_off.recent_cqs = [
        {
            "call": "W1ABC",
            "dir": "",
            "snr": -9,
            "df": 1000,
            "mode": "~",
            "time": 123,
            "low_confidence": False,
            "message": "CQ W1ABC FN42",
            "t": time.time(),
        },
    ]
    qh_off._try_next_queued_cq()
    assert qh_off.active is None

    # Worked-before persists across restarts (state v4: worked + worked_days).
    with tempfile.TemporaryDirectory() as td2:
        st2 = Path(td2) / "queue.json"
        q7 = CallQueue(state_path=st2, skip_b4=False)
        assert q7.mark_worked("W1ABC", "20m", "FT8") is True
        assert q7.mark_worked("W1ABC", "20m", "FT8") is False  # once per day, per band
        assert q7.mark_worked("W1ABC", "40m", "FT8") is True
        q7._save_locked()
        q8 = CallQueue(state_path=st2, skip_b4=False)
        assert q8.load_state() == 0
        assert ("W1ABC", "20M", "FT8") in q8.worked
        assert ("W1ABC", "20M", time.strftime("%Y-%m-%d", time.gmtime())) in q8.worked_days
        assert ("W1ABC", "40M", "FT8") in q8.worked

    # ADIF parsing + load: records are <TAG:LEN>VALUE pairs ended by <EOR>.
    adif_text = "<call:6>WB5CXJ <band:3>20m <mode:3>FT8 <qso_date:8>20200902<EOR>"
    adif_recs = parse_adif_records(adif_text)
    assert len(adif_recs) == 1
    assert adif_recs[0]["CALL"] == "WB5CXJ"
    assert adif_recs[0]["BAND"] == "20m"
    assert adif_recs[0]["MODE"] == "FT8"
    assert adif_recs[0]["QSODATE"] == "20200902"
    qa = CallQueue(cq_ttl=600)
    assert qa.mark_worked("WB5CXJ", "20m", "FT8", "2020-09-02") is True
    assert qa.mark_worked("WB5CXJ", "20m", "FT8", "2020-09-02") is False
    with tempfile.TemporaryDirectory() as td3:
        adif_file = Path(td3) / "test.adif"
        adif_file.write_text(adif_text, encoding="utf-8")
        q9 = CallQueue(cq_ttl=600)
        assert q9.load_adif(adif_file) == 1
        assert ("WB5CXJ", "20M", "FT8") in q9.worked

    # apply_command (shared by stdin loop + TUI command line)
    qc = CallQueue(cq_ttl=600)
    assert apply_command(qc, "") == (None, False)
    msg, quit_now = apply_command(qc, "add W1ABC home base")
    assert msg == "queued W1ABC" and quit_now is False
    assert qc.queue[0].note == "home base"
    assert apply_command(qc, "up W1ABC") == ("W1ABC already at top", False)
    assert apply_command(qc, "down W1ABC") == ("W1ABC already at bottom", False)
    assert apply_command(qc, "lever DX 50") == ("added lever DX=50", False)
    assert apply_command(qc, "lever DX nope") == ("lever weight must be integer", False)
    assert apply_command(qc, "unlever DX") == ("removed lever DX", False)
    assert apply_command(qc, "arm") == ("armed", False) and qc.armed is True
    assert apply_command(qc, "disarm") == ("disarmed", False) and qc.armed is False
    assert apply_command(qc, "tx-turns 5") == ("timeout_cycles=5", False)
    assert apply_command(qc, "cq-ttl 0") == ("cq_ttl=0", False)
    assert apply_command(qc, "bogus") == ("unknown command", False)
    assert apply_command(qc, "quit") == (None, True)
    assert apply_command(qc, "status")[0].startswith("{")
    assert apply_command(qc, "del W1ABC") == ("removed W1ABC", False)
    assert qc.queue == []

    # event echo can be silenced (TUI owns the terminal); log still recorded.
    qecho = CallQueue(cq_ttl=600)
    qecho.echo = False
    qecho.event("silent event")
    assert qecho.log and qecho.log[-1].endswith("silent event")

    # TUI rendering is pure + terminal-free.
    import tui as tui_mod

    snap = {
        "armed": True,
        "ident": "WSJT-X",
        "peer": ("127.0.0.1", 2238),
        "status": {
            "dial_freq": 14200000,
            "band": "20m",
            "mode": "FT8",
            "dx_call": "",
            "de_call": "KF0QGN",
            "tx_enabled": True,
            "transmitting": False,
            "tx_message": "",
            "special_op": "NONE",
        },
        "active": "W1ABC",
        "cycles_on_active": 1,
        "timeout_cycles": 3,
        "cq_ttl": 600,
        "queued_cq_style": "both",
        "heard_reply": False,
        "state_path": None,
        "cty": None,
        "logged_day": "2026-12-01",
        "logged_today": [],
        "cq_levers": [{"tag": "DX", "weight": 50}],
        "queue": [{"call": "W1ABC", "note": "n", "attempts": 0, "added": 0.0}],
        "recent_cqs": [
            {
                "call": "K2XYZ", "dir": "", "grid": "", "snr": -5, "dt": 0.1, "df": 1000,
                "mode": "~", "time": 0, "low_confidence": False, "message": "CQ K2XYZ DM79",
                "t": time.time(), "age_s": 3, "queued": False, "lever_weight": None, "lever_tag": None,
            }
        ],
        "log": ["hello"],
    }
    st = tui_mod.TUIState()
    lines = tui_mod.render_lines(snap, 80, 24, st)
    assert len(lines) == 24
    assert all(len(l) <= 80 for l in lines)
    joined = "\n".join(lines)
    assert "ARMED" in joined and "W1ABC" in joined and "K2XYZ" in joined
    assert "QUEUE" in joined and "RECENT CQS" in joined and "DX=50" in joined and "hello" in joined
    # narrow + short terminals don't crash
    small = tui_mod.render_lines(snap, 20, 6, st)
    assert len(small) == 6 and all(len(l) <= 20 for l in small)
    help_lines = tui_mod.render_lines(snap, 80, 24, tui_mod.TUIState(help=True))
    assert any("Halt Tx" in l for l in help_lines)
    assert tui_mod.fmt_age(75) == "1m 15s" and tui_mod.fmt_age(5) == "5s"
    assert tui_mod.mode_label("~") == "FT8"

    # CQ TTL 0 = never (not "nevers"); None = never
    snap_ttl0 = dict(snap); snap_ttl0["cq_ttl"] = 0
    t0 = "\n".join(tui_mod.render_lines(snap_ttl0, 80, 24, st))
    assert "CQ TTL never" in t0 and "nevers" not in t0
    snap_ttlN = dict(snap); snap_ttlN["cq_ttl"] = None
    assert "CQ TTL never" in "\n".join(tui_mod.render_lines(snap_ttlN, 80, 24, st))
    assert "CQ TTL 600s" in joined

    # exactly-height contract, incl. H < 2 and help mode
    for H in (0, 1, 2, 3, 5):
        out = tui_mod.render_lines(snap, 80, H, st)
        assert len(out) == max(1, H), (H, len(out))
        assert all(len(l) <= 80 for l in out)
    assert len(tui_mod.render_lines(snap, 80, 24, tui_mod.TUIState(help=True))) == 24

    # scrolling/windowing: long lists cannot truncate later sections; selection rendered
    big_q = [{"call": f"W{i}AAA", "note": "", "attempts": 0, "added": 0.0} for i in range(50)]
    big_c = [
        {"call": f"K{i}XYZ", "dir": "", "grid": "", "snr": -5, "dt": 0.1, "df": 1000,
         "mode": "~", "time": 0, "low_confidence": False, "message": f"CQ K{i}XYZ",
         "t": time.time(), "age_s": i, "queued": False, "lever_weight": None, "lever_tag": None}
        for i in range(50)
    ]
    big = dict(snap); big["queue"] = big_q; big["recent_cqs"] = big_c
    sel_q = tui_mod.TUIState(pane=tui_mod.PANE_QUEUE, queue_sel=49)
    out = "\n".join(tui_mod.render_lines(big, 80, 24, sel_q))
    assert "W49AAA" in out                       # selected last item is rendered
    assert "RECENT CQS" in out and "CQ LEVERS" in out and "LOG" in out  # later sections not truncated
    assert len(tui_mod.render_lines(big, 80, 24, sel_q)) == 24
    sel_c = tui_mod.TUIState(pane=tui_mod.PANE_CQS, cq_sel=49)
    outc = "\n".join(tui_mod.render_lines(big, 80, 24, sel_c))
    assert "K49XYZ" in outc and "CQ LEVERS" in outc
    # narrow width still truncates per line, no overflow
    narrow = tui_mod.render_lines(big, 20, 24, sel_q)
    assert len(narrow) == 24 and all(len(l) <= 20 for l in narrow)

    # _handle_input: ':' command line reuses apply_command; ':status' readable; Esc resets
    qx = CallQueue(cq_ttl=600); qx.echo = False
    st_in = tui_mod.TUIState(input_mode="cmd", input_buffer="add W1ABC")
    tui_mod._handle_input(qx, st_in, 10, apply_command, threading.Event())
    assert any(i.call == "W1ABC" for i in qx.queue) and st_in.input_mode == ""
    st_status = tui_mod.TUIState(input_mode="cmd", input_buffer="status")
    tui_mod._handle_input(qx, st_status, 10, apply_command, threading.Event())
    assert st_status.status_msg and not st_status.status_msg.startswith("{")
    assert ("ARMED" in st_status.status_msg or "disarmed" in st_status.status_msg)
    st_form = tui_mod.TUIState(input_mode="form", form_call="W1", form_note="n", form_field=1)
    tui_mod._handle_input(qx, st_form, tui_mod.KEY_ESC, apply_command, threading.Event())
    assert st_form.input_mode == "" and st_form.form_field == 0 and st_form.form_call == ""

    # _draw on a fake screen (curses-independent); no crash, writes lines
    class _FakeScreen:
        def __init__(self, h, w): self.h = h; self.w = w; self.writes = []; self.erased = False
        def erase(self): self.erased = True
        def getmaxyx(self): return (self.h, self.w)
        def addnstr(self, y, x, s, n): self.writes.append((y, s[:n]))
        def refresh(self): pass
    fake = _FakeScreen(24, 80)
    tui_mod._draw(fake, snap, st)
    assert fake.erased and fake.writes

    print("self-test ok")


def apply_command(q: CallQueue, line: str) -> tuple[Optional[str], bool]:
    """Run one stdin/TUI command line.

    Returns ``(message_or_None, quit_flag)``. ``message`` is text to show the
    user (None for an empty line). ``quit_flag`` is True for ``quit``/``exit``.
    Shared by the stdin loop and the terminal UI command line.
    """
    parts = line.split()
    if not parts:
        return (None, False)
    cmd = parts[0].lower()
    if cmd in ("add", "queue") and len(parts) > 1:
        return (q.add(parts[1], " ".join(parts[2:])), False)
    if cmd in ("del", "rm", "remove") and len(parts) > 1:
        return (q.remove(parts[1]), False)
    if cmd == "up" and len(parts) > 1:
        return (q.move(parts[1], "up"), False)
    if cmd == "down" and len(parts) > 1:
        return (q.move(parts[1], "down"), False)
    if cmd == "clear":
        return (q.clear(), False)
    if cmd == "lever" and len(parts) > 1:
        weight = 10
        if len(parts) > 2:
            try:
                weight = int(parts[2])
            except ValueError:
                return ("lever weight must be integer", False)
        return (q.add_lever(parts[1], weight), False)
    if cmd in ("unlever", "rmlever", "dellever") and len(parts) > 1:
        return (q.remove_lever(parts[1]), False)
    if cmd == "arm":
        return (q.arm(True), False)
    if cmd == "disarm":
        return (q.arm(False), False)
    if cmd == "halt":
        return (q.halt(), False)
    if cmd == "skip":
        return (q.skip(), False)
    if cmd in ("cq-ttl", "cqttl") and len(parts) > 1:
        try:
            return (q.set_cq_ttl(int(parts[1])), False)
        except ValueError:
            return ("cq-ttl needs integer seconds (0 = never)", False)
    if cmd in ("tx-turns", "txturns", "turns") and len(parts) > 1:
        try:
            return (q.set_timeout_cycles(int(parts[1])), False)
        except ValueError:
            return ("tx-turns needs integer (1, 3, or 5)", False)
    if cmd == "status":
        return (json.dumps(q.snapshot(), indent=2, default=str), False)
    if cmd in ("quit", "exit"):
        return (None, True)
    return ("unknown command", False)


def stdin_loop(q: CallQueue, stop: threading.Event) -> None:
    print(
        "commands: add CALL | del CALL | up CALL | down CALL | clear | lever TAG [WEIGHT] | unlever TAG | arm | disarm | halt | skip | tx-turns N | silence-timeout SECONDS | cq-ttl SECONDS | status | quit",
        flush=True,
    )
    while not stop.is_set():
        line = sys.stdin.readline()
        if not line:
            break
        msg, quit_now = apply_command(q, line)
        if msg is not None:
            print(msg)
        if quit_now:
            stop.set()
            break


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bind", default="0.0.0.0", help="UDP bind address (default 0.0.0.0)")
    p.add_argument("--port", type=int, default=2237, help="WSJT-X UDP port (default 2237)")
    p.add_argument("--multicast", default="224.0.0.73",
                   help="multicast group, or empty for unicast (default 224.0.0.73)")
    p.add_argument("--http", default="127.0.0.1:8765", help="web UI bind (default 127.0.0.1:8765)")
    p.add_argument(
        "--timeout-cycles",
        type=int,
        default=3,
        help="unanswered TX turns before Halt (default 3; UI offers 1/3/5)",
    )
    p.add_argument(
        "--silence-timeout",
        type=float,
        default=DEFAULT_SILENCE_TIMEOUT_S,
        help=(
            "auto-advance hunt rotation: seconds hearing nothing from the active "
            "station (no CQ re-call, no answer) before dropping it and calling "
            f"the next queued station; 0=off (default {DEFAULT_SILENCE_TIMEOUT_S:g})"
        ),
    )
    p.add_argument(
        "--cq-ttl",
        type=int,
        default=600,
        help="drop a station from Recent CQs after N seconds without a CQ (0=never, default 600)",
    )
    p.add_argument("--call-b4", action="store_true", help="allow calling stations already logged this session")
    p.add_argument(
        "--bands",
        default="",
        help="comma-separated band watch list for auto-Reply, e.g. '20m,40m' (default: all bands)",
    )
    p.add_argument(
        "--modes",
        default="",
        help="comma-separated mode watch list for auto-Reply, e.g. 'FT8,FT4' (default: all modes)",
    )
    p.add_argument(
        "--cty",
        default="",
        help="path to Big CTY cty.dat (default: ~/.local/share/WSJT-X/cty.dat or /usr/share/wsjtx/cty.dat)",
    )
    p.add_argument(
        "--adif",
        default="",
        help="path to WSJT-X ADIF log file (default: auto-detect in known WSJT-X data dirs)",
    )
    p.add_argument(
        "--state",
        default=str(DEFAULT_STATE_PATH),
        help=f"queue save file (default {DEFAULT_STATE_PATH})",
    )
    p.add_argument(
        "--no-state",
        action="store_true",
        help="do not load or save the queue across restarts",
    )
    p.add_argument("--self-test", action="store_true", help="verify UDP packing and exit")
    p.add_argument(
        "--tui",
        action="store_true",
        help="run an interactive terminal UI (curses) instead of the stdin loop + web UI",
    )
    args = p.parse_args()
    if args.self_test:
        self_test()
        return 0

    cty = load_cty(args.cty or None)
    multicast = args.multicast.strip() or None
    state_path = None if args.no_state else Path(args.state).expanduser()
    q = CallQueue(
        timeout_cycles=args.timeout_cycles,
        skip_b4=not args.call_b4,
        cq_ttl=args.cq_ttl,
        cty=cty,
        state_path=state_path,
        bands=set(b for b in args.bands.split(",") if b and b.strip()) or None,
        modes=set(m for m in args.modes.split(",") if m and m.strip()) or None,
        silence_timeout=args.silence_timeout,
    )
    # In TUI mode the curses UI owns the terminal; don't print events to stdout.
    q.echo = not args.tui
    q.load_state()
    adif_paths = resolve_adif_paths(args.adif)
    adif_added = 0
    for adif_path in adif_paths:
        adif_added += q.load_adif(adif_path)
    q.event(f"adif: {adif_added} new worked-before mark(s) from {len(adif_paths)} file(s)")
    sock = open_socket(args.bind, args.port, multicast)
    stop = threading.Event()

    udp_thread = threading.Thread(target=udp_loop, args=(q, sock, stop), daemon=True)
    udp_thread.start()

    listening = (
        f"listening UDP {args.bind}:{args.port}"
        + (f" multicast {multicast}" if multicast else " unicast")
    )
    state_msg = f"queue state {state_path}" if state_path else "queue persistence off (--no-state)"
    if cty:
        cty_msg = f"cty.dat {cty.path} ({len(cty.prefixes)} prefixes, {len(cty.exact)} exact)"
    else:
        cty_msg = "cty.dat not found — DXCC column disabled"

    if args.tui:
        q.event(listening + "  TUI (terminal)  (disarmed)")
        q.event(state_msg)
        q.event(cty_msg)
        import tui as tui_mod

        tui_error: Optional[BaseException] = None
        try:
            tui_mod.run_tui(q, stop, apply_command)
        except KeyboardInterrupt:
            pass
        except Exception as exc:  # noqa: BLE001 — restore happens in curses.wrapper
            tui_error = exc
            print(f"TUI error: {exc}", file=sys.stderr)
        stop.set()
        sock.close()
        return 1 if tui_error else 0

    httpd = ThreadingHTTPServer(
        (args.http.rsplit(":", 1)[0], int(args.http.rsplit(":", 1)[1])),
        make_handler(q),
    )
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    q.event(listening + f"  UI http://{args.http}  (disarmed)")
    q.event(state_msg)
    q.event(cty_msg)
    try:
        stdin_loop(q, stop)
    except KeyboardInterrupt:
        print()
    stop.set()
    httpd.shutdown()
    sock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
