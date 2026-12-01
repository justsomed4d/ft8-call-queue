#!/usr/bin/env python3
"""Terminal UI (curses) for ft8-call-queue. Python stdlib only.

Runs the same CallQueue state machine as the Web UI but inside the terminal.
Snapshot rendering is factored out as render_lines() so it can be unit-tested
without a terminal; the curses loop in run_tui() only draws + reads keys.

Feature parity with the Web UI:
  - Arm / Disarm, Halt Tx + disarm, Skip current
  - Queue: add call + note (form), remove, reorder (move up/down), clear
  - Recent CQs: add to queue
  - CQ priority levers (via ':' commands)
  - TX turns (1 / 3 / 5), CQ TTL (via ':' commands)
  - Live radio status + event log
  - ':' command line reusing the stdin command set (apply_command)
"""

from __future__ import annotations

import curses
import locale
from dataclasses import dataclass
from typing import Any, Callable, Optional

# Focusable panes.
PANE_QUEUE = 0
PANE_CQS = 1
PANES = (PANE_QUEUE, PANE_CQS)

KEY_ESC = 27
KEY_TAB = 9
KEY_ENTER = (10, 13, curses.KEY_ENTER)
KEY_BACKSPACE = (8, 127, curses.KEY_BACKSPACE)

# Decode "Mode" Band Activity markers -> human names (mirrors queue.MODE_MARKERS).
_MODE_NAMES = {
    "~": "FT8",
    "+": "FT4",
    "#": "JT65",
    "@": "JT9",
    ":": "FST4/Q65",
    "&": "MSK144",
}

# apply_command(q, line) -> (message_or_None, quit_flag); injected by queue.py.
ApplyCommand = Callable[[Any, str], "tuple[Optional[str], bool]"]

KEY_HINTS = "q quit · a arm · h halt · s skip · n add · : cmd · Tab pane · ? help"
QUEUE_HINTS = "j/k move · [ ] reorder · x del · C clear"

HELP_LINES = [
    "FT8 call queue — terminal UI (curses). Stdlib only.",
    "",
    "GLOBAL",
    "  q / Q          quit",
    "  a              toggle Arm / disarm",
    "  h              Halt Tx + disarm",
    "  s              Skip current",
    "  n              add call (form: call + note; Tab switches field; Enter adds; Esc cancels)",
    "  :              command line — same commands as stdin (add/del/up/down/clear/lever/unlever/",
    "                 arm/disarm/halt/skip/tx-turns/cq-ttl/status/quit); Enter runs, Esc cancels",
    "  1 / 3 / 5      set TX turns (unanswered transmit periods before Halt)",
    "  Tab / S-Tab    cycle focus pane (QUEUE / RECENT CQS)",
    "  ?              toggle this help; Esc closes",
    "",
    "QUEUE pane (focus QUEUE)",
    "  Up/k Down/j    move selection",
    "  [              move selected call up    (higher priority)",
    "  ]              move selected call down",
    "  x / Delete     remove selected call",
    "  C              clear queue (confirm with y)",
    "",
    "RECENT CQS pane (focus RECENT CQS)",
    "  Up/k Down/j    move selection",
    "  Enter          add selected call to the queue",
    "",
    "CQ levers outrank the callsign queue. Manage with ':lever TAG WEIGHT' / ':unlever TAG'.",
    "CQ TTL: ':cq-ttl SECONDS' (0 = never).  TX turns: ':tx-turns N'.",
    "",
    "Reminder: attended use only. Arm must be on to transmit. Stay at the radio.",
]


@dataclass
class TUIState:
    pane: int = PANE_QUEUE
    queue_sel: int = 0
    cq_sel: int = 0
    help: bool = False
    confirm_clear: bool = False
    quit: bool = False
    status_msg: str = ""
    # input modes: "" normal | "cmd" ':' command line | "form" add-call form
    input_mode: str = ""
    input_buffer: str = ""
    form_call: str = ""
    form_note: str = ""
    form_field: int = 0  # 0 = call, 1 = note


# ---------------------------------------------------------------------------
# Pure rendering (no curses) — unit-testable
# ---------------------------------------------------------------------------

def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(v, hi))


def trunc(s: Any, width: int) -> str:
    s = str(s).replace("\n", " ").replace("\r", " ")
    if width <= 0:
        return ""
    if len(s) <= width:
        return s
    if width == 1:
        return s[:1]
    return s[: width - 1] + "~"


def fmt_age(sec: Any) -> str:
    try:
        sec = max(0, int(sec))
    except (TypeError, ValueError):
        sec = 0
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m {s}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h {m}m" if m else f"{h}h"


def fmt_freq(hz: Any) -> str:
    try:
        return f"{float(hz) / 1e6:.4f} MHz"
    except (TypeError, ValueError):
        return ""


def mode_label(mode: Any) -> str:
    m = (mode or "").strip().upper()
    return _MODE_NAMES.get(m, m)


def _window(items: list, sel: int, max_rows: int) -> tuple[list, int]:
    """Return (visible_slice, start_index), windowed around `sel`."""
    n = len(items)
    if max_rows <= 0 or n == 0:
        return ([], 0)
    sel = _clamp(sel, 0, n - 1)
    start = _clamp(sel - max_rows // 2, 0, max(0, n - max_rows))
    return (items[start:start + max_rows], start)


def render_lines(snap: dict, width: int, height: int, state: TUIState) -> list[str]:
    """Render a full snapshot to **exactly `height` lines** of <= `width` chars.

    QUEUE and RECENT CQS are bounded + windowed around the selection so a long
    list cannot silently truncate later sections or push the footer off-screen;
    selection always points at a rendered row. Works for any H>=1, W>=1.
    """
    W = max(1, int(width))
    H = max(1, int(height))

    if state.help:
        # help overlay replaces the body; no footer; exactly H lines
        body = [trunc(l, W) for l in HELP_LINES][:H]
        body += [""] * (H - len(body))
        return body[:H]

    st = snap.get("status") or {}
    armed = bool(snap.get("armed"))
    active = snap.get("active")
    cycles = int(snap.get("cycles_on_active") or 0)
    cap = int(snap.get("timeout_cycles") or 3)

    # ---- header ----
    state_txt = "ARMED" if armed else "disarmed"
    if active:
        if snap.get("heard_reply"):
            state_txt += f" · QSO with {active} (callback — until logged)"
        else:
            state_txt += f" · calling {active} ({cycles}/{cap} TX)"
    title = f"FT8 call queue · {state_txt}"

    radio_parts = [
        st.get("band"),
        st.get("mode"),
        st.get("de_call"),
        fmt_freq(st.get("dial_freq")),
        "Tx enabled" if st.get("tx_enabled") else None,
        "TRANSMITTING" if st.get("transmitting") else None,
        f"DX {st.get('dx_call')}" if st.get("dx_call") else None,
        st.get("special_op") if st.get("special_op") and st.get("special_op") != "NONE" else None,
    ]
    radio = " · ".join(str(p) for p in radio_parts if p)
    peer = snap.get("peer")
    ident = snap.get("ident")
    src = f"src {ident} {peer[0]}:{peer[1]}" if peer else f"src {ident or 'WSJT-X'} (no packets yet)"
    ttl = snap.get("cq_ttl")
    ttl_txt = f"{ttl}s" if ttl else "never"  # 0 = never; None = never
    meta = f"TX turns {cap} · CQ TTL {ttl_txt} · {src}"

    header = [title, radio, meta, "-" * W]

    footer_height = 2
    body_height = max(0, H - len(header) - footer_height)

    queue = snap.get("queue") or []
    n_q = len(queue)
    qsel = _clamp(state.queue_sel, 0, max(0, n_q - 1))
    cqs = snap.get("recent_cqs") or []
    n_c = len(cqs)
    csel = _clamp(state.cq_sel, 0, max(0, n_c - 1))
    queued_calls = {q.get("call") for q in queue}
    active_call = active

    q_focus = " [focus]" if state.pane == PANE_QUEUE else ""
    c_focus = " [focus]" if state.pane == PANE_CQS else ""

    # fixed non-list lines: QUEUE header, CQS header, LEVERS, LOG header
    reserve = 4
    lists_budget = max(0, body_height - reserve)
    q_budget = lists_budget // 2
    c_budget = lists_budget - q_budget
    q_rows = min(n_q, q_budget)
    c_rows = min(n_c, c_budget)
    # hand unused list slots to the other list
    if n_q < q_budget:
        c_rows = min(n_c, c_budget + (q_budget - q_rows))
    if n_c < c_budget:
        q_rows = min(n_q, q_budget + (c_budget - c_rows))
    q_rows = min(q_rows, max(0, body_height))   # safety
    c_rows = min(c_rows, max(0, body_height))

    body: list[str] = []

    # ---- QUEUE (windowed, bounded) ----
    q_visible, q_start = _window(queue, qsel, q_rows)
    q_hdr = f"QUEUE ({n_q}){q_focus}   [n] add · [x] del · [ ] reorder · [C] clear"
    if q_rows and n_q > q_rows:
        q_hdr += f"   showing {q_start + 1}-{q_start + len(q_visible)}"
    body.append(q_hdr)
    if not queue:
        body.append("    empty — press n to add a callsign")
    else:
        for off, item in enumerate(q_visible):
            i = q_start + off
            marker = ">" if (state.pane == PANE_QUEUE and i == qsel) else " "
            star = "*" if (active_call and item.get("call") == active_call) else " "
            call = item.get("call", "")
            note = item.get("note") or ""
            attempts = int(item.get("attempts") or 0)
            row = f" {marker}{star} {i + 1:>2} {call}"
            if note:
                row += f"  {note}"
            row += f"   ({attempts} attempt{'s' if attempts != 1 else ''})"
            body.append(row)

    # ---- RECENT CQS (windowed, bounded) ----
    c_visible, c_start = _window(cqs, csel, c_rows)
    c_hdr = f"RECENT CQS ({n_c}){c_focus}   [Enter] add to queue"
    if c_rows and n_c > c_rows:
        c_hdr += f"   showing {c_start + 1}-{c_start + len(c_visible)}"
    body.append(c_hdr)
    if not cqs:
        body.append("    none yet — waiting for CQ/QRZ decodes")
    else:
        for off, e in enumerate(c_visible):
            i = c_start + off
            marker = ">" if (state.pane == PANE_CQS and i == csel) else " "
            call = e.get("call", "")
            bits = [f" {marker} {call}", fmt_age(e.get("age_s")), f"snr {e.get('snr')}",
                    f"df {e.get('df')}", mode_label(e.get("mode"))]
            msg = e.get("message") or ""
            row = "  ".join(bits) + (f"  {msg}" if msg else "")
            dxcc = e.get("label") or e.get("entity") or ""
            if dxcc:
                row += f"  [{dxcc}]"
            if call in queued_calls:
                row += "  (queued)"
            lever = e.get("lever_tag")
            if lever:
                row += f"  lever {lever}:{e.get('lever_weight')}"
            body.append(row)

    # ---- CQ levers ----
    levers = snap.get("cq_levers") or []
    if levers:
        lev_txt = " ".join(f"{lv.get('tag')}={lv.get('weight')}" for lv in levers)
    else:
        lev_txt = "none (':lever TAG WEIGHT' to add; levers outrank the callsign queue)"
    body.append(f"CQ LEVERS: {lev_txt}")

    # ---- LOG (bounded, fills remaining space) ----
    body.append("LOG")
    log = snap.get("log") or []
    log_rows = max(0, body_height - len(body))
    tail = log[-log_rows:] if log_rows else []
    body.extend(f"  {l}" for l in tail)

    # ---- truncate/pad body to body_height, exactly-2-line footer; total == H ----
    body = [trunc(l, W) for l in body][:body_height]
    body += [""] * (body_height - len(body))
    footer = render_footer(state, snap, W)
    out = (header + body + footer)
    out = [trunc(l, W) for l in out][:H]
    out += [""] * (H - len(out))
    return out[:H]


def render_footer(state: TUIState, snap: dict, width: int) -> list[str]:
    W = max(1, int(width))
    hints = KEY_HINTS
    if state.pane == PANE_QUEUE:
        hints = QUEUE_HINTS + " · " + KEY_HINTS
    if state.input_mode == "cmd":
        return [trunc(":" + state.input_buffer + "_", W), trunc("Enter run · Esc cancel", W)]
    if state.input_mode == "form":
        cf = "*" if state.form_field == 0 else " "
        nf = "*" if state.form_field == 1 else " "
        call_cur = "_" if state.form_field == 0 else ""
        note_cur = "_" if state.form_field == 1 else ""
        l0 = f"Add call  {cf}call: {state.form_call}{call_cur}   {nf}note: {state.form_note}{note_cur}"
        return [trunc(l0, W), trunc("Tab switch field · Enter add · Esc cancel", W)]
    if state.confirm_clear:
        return [trunc("Clear entire queue?  y / n", W), ""]
    line0 = state.status_msg or ""
    return [trunc(line0, W), trunc(hints, W)]


# ---------------------------------------------------------------------------
# curses loop
# ---------------------------------------------------------------------------

def _draw(stdscr: Any, snap: dict, state: TUIState) -> None:
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    lines = render_lines(snap, w, h, state)
    for y, line in enumerate(lines):
        if y >= h:
            break
        try:
            stdscr.addnstr(y, 0, line, max(0, w - 1))
        except curses.error:
            pass
    stdscr.refresh()


def _read_key(stdscr: Any) -> int:
    try:
        return stdscr.getch()
    except curses.error:
        return -1


def run_tui(q: Any, stop: Any, apply_command: ApplyCommand) -> None:
    """Run the interactive curses TUI until quit. Restores the terminal on exit."""
    locale.setlocale(locale.LC_ALL, "")

    def _main(stdscr: Any) -> None:
        stdscr.keypad(True)
        stdscr.timeout(200)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if curses.has_colors():
            try:
                curses.start_color()
                curses.use_default_colors()
            except curses.error:
                pass
        state = TUIState()
        while not stop.is_set() and not state.quit:
            snap = q.snapshot()
            _draw(stdscr, snap, state)
            ch = _read_key(stdscr)
            if ch == -1 or ch == curses.KEY_RESIZE:
                continue
            handle_key(q, state, ch, apply_command, stop)

    curses.wrapper(_main)
    stop.set()


# ---------------------------------------------------------------------------
# key handling
# ---------------------------------------------------------------------------

def _printable(ch: int) -> Optional[str]:
    if 32 <= ch < 127:
        return chr(ch)
    return None


def handle_key(q: Any, state: TUIState, ch: int, apply_command: ApplyCommand, stop: Any) -> None:
    state.status_msg = ""

    # ---- input modes capture everything ----
    if state.input_mode:
        _handle_input(q, state, ch, apply_command, stop)
        return

    # ---- help overlay ----
    if state.help:
        if ch in (ord("?"), KEY_ESC):
            state.help = False
        elif ch in (ord("q"), ord("Q")):
            state.quit = True
            stop.set()
        return

    # ---- clear confirmation ----
    if state.confirm_clear:
        if ch in (ord("y"), ord("Y")):
            state.status_msg = q.clear()
        state.confirm_clear = False
        return

    # ---- global keys ----
    if ch in (ord("q"), ord("Q")):
        state.quit = True
        stop.set()
        return
    if ch == ord("?"):
        state.help = True
        return
    if ch == KEY_TAB:
        state.pane = (state.pane + 1) % len(PANES)
        return
    if ch == curses.KEY_BTAB:
        state.pane = (state.pane - 1) % len(PANES)
        return
    if ch == ord("a"):
        state.status_msg = q.arm(not q.armed)
        return
    if ch == ord("h"):
        state.status_msg = q.halt()
        return
    if ch == ord("s"):
        state.status_msg = q.skip()
        return
    if ch == ord("n"):
        state.input_mode = "form"
        state.form_call = ""
        state.form_note = ""
        state.form_field = 0
        return
    if ch == ord(":"):
        state.input_mode = "cmd"
        state.input_buffer = ""
        return
    if ch in (ord("1"), ord("3"), ord("5")):
        state.status_msg = q.set_timeout_cycles(int(chr(ch)))
        return

    # ---- pane navigation ----
    snap = q.snapshot()
    if state.pane == PANE_QUEUE:
        n = len(snap.get("queue") or [])
        if ch in (ord("j"), curses.KEY_DOWN):
            state.queue_sel = _clamp(state.queue_sel + 1, 0, max(0, n - 1))
            return
        if ch in (ord("k"), curses.KEY_UP):
            state.queue_sel = _clamp(state.queue_sel - 1, 0, max(0, n - 1))
            return
        if ch in (ord("x"), curses.KEY_DC):
            call = _selected_call(snap.get("queue") or [], state.queue_sel)
            if call:
                state.status_msg = q.remove(call)
                n_after = len(q.snapshot().get("queue") or [])  # post-removal
                state.queue_sel = _clamp(state.queue_sel, 0, max(0, n_after - 1))
            return
        if ch == ord("["):
            call = _selected_call(snap.get("queue") or [], state.queue_sel)
            if call:
                state.status_msg = q.move(call, "up")
                state.queue_sel = _clamp(state.queue_sel - 1, 0, max(0, n - 1))
            return
        if ch == ord("]"):
            call = _selected_call(snap.get("queue") or [], state.queue_sel)
            if call:
                state.status_msg = q.move(call, "down")
                state.queue_sel = _clamp(state.queue_sel + 1, 0, max(0, n - 1))
            return
        if ch == ord("C"):
            state.confirm_clear = True
            return
    elif state.pane == PANE_CQS:
        n = len(snap.get("recent_cqs") or [])
        if ch in (ord("j"), curses.KEY_DOWN):
            state.cq_sel = _clamp(state.cq_sel + 1, 0, max(0, n - 1))
            return
        if ch in (ord("k"), curses.KEY_UP):
            state.cq_sel = _clamp(state.cq_sel - 1, 0, max(0, n - 1))
            return
        if ch in KEY_ENTER:
            cqs = snap.get("recent_cqs") or []
            if n:
                call = cqs[_clamp(state.cq_sel, 0, n - 1)].get("call")
                if call:
                    state.status_msg = q.add(call)
            return


def _selected_call(queue: list, sel: int) -> Optional[str]:
    if not queue:
        return None
    return queue[_clamp(sel, 0, len(queue) - 1)].get("call")


def _short_status(snap: dict) -> str:
    st = snap.get("status") or {}
    parts = [
        "ARMED" if snap.get("armed") else "disarmed",
        (st.get("band") or "?") + (" " + str(st.get("mode")) if st.get("mode") else ""),
        ("active " + str(snap["active"])) if snap.get("active") else "no active",
        f"queue {len(snap.get('queue') or [])}",
        f"cqs {len(snap.get('recent_cqs') or [])}",
        f"turns {snap.get('timeout_cycles')}",
        f"ttl {snap.get('cq_ttl') if snap.get('cq_ttl') else 'never'}",
    ]
    return " · ".join(p for p in parts if p)


def _handle_input(q: Any, state: TUIState, ch: int, apply_command: ApplyCommand, stop: Any) -> None:
    if ch == KEY_ESC:
        state.input_mode = ""
        state.input_buffer = ""
        state.form_call = ""
        state.form_note = ""
        state.form_field = 0
        return

    if state.input_mode == "cmd":
        if ch in KEY_ENTER:
            text = state.input_buffer
            state.input_mode = ""
            state.input_buffer = ""
            # ':status' — JSON in a 2-line footer is unreadable; show a compact
            # summary. Full snapshot is already rendered in the panes + stdin.
            if text.strip().lower() == "status":
                state.status_msg = _short_status(q.snapshot())
                return
            msg, quit_now = apply_command(q, text)
            if msg is not None:
                state.status_msg = msg
            if quit_now:
                state.quit = True
                stop.set()
        elif ch in KEY_BACKSPACE:
            state.input_buffer = state.input_buffer[:-1]
        else:
            p = _printable(ch)
            if p is not None:
                state.input_buffer += p
        return

    if state.input_mode == "form":
        if ch in KEY_ENTER:
            call = state.form_call.strip()
            note = state.form_note.strip()
            if call:
                state.status_msg = q.add(call, note)
            state.input_mode = ""
            state.form_call = ""
            state.form_note = ""
            state.form_field = 0
            return
        if ch == KEY_TAB:
            state.form_field = 1 - state.form_field
            return
        if ch in KEY_BACKSPACE:
            if state.form_field == 0:
                state.form_call = state.form_call[:-1]
            else:
                state.form_note = state.form_note[:-1]
            return
        p = _printable(ch)
        if p is not None:
            if state.form_field == 0:
                state.form_call += p
            else:
                state.form_note += p
        return
