"""What the probe transmits: the fixed radio settings, the pieces of each item, and the plan table.

Times are integers: samples of the radio's clock since its time zero.  Nothing here touches a radio.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

import numpy as np

FS = 10_000_000
TX_HZ = 5_766_500_000.0
LO_OFFSET_HZ = 8_000_000.0  # the node's; its leakage is a carrier at TX_HZ + 8 MHz
TX_BANDWIDTH_HZ = 29_000_000.0  # the node's TX analog filter at 10 MS/s with that offset
TX_GAIN_DB = 70.0
RX_HZ = TX_HZ + 5_000_000.0  # the signal and the LO leakage in one 10 MS/s capture
RX_GAIN_DB = 55.0
TONE_HZ = 2_300_000.0  # of the transmitted signal, from TX_HZ
TONE_AMPLITUDE = 0.3
TONE_RX_HZ = TX_HZ + TONE_HZ - RX_HZ  # -2.7 MHz (its receive image, +2.7 MHz, is not on the LO)
LO_RX_HZ = TX_HZ + LO_OFFSET_HZ - RX_HZ  # +3.0 MHz

MS = FS // 1000
LEAD = 5 * MS
AHEAD = LEAD + 10 * MS  # a piece is handed over at most this long before it is on the air (DESIGN 4.1)
GUARD = FS * 250 // 1_000_000
HEAD_ZEROS, TAIL_ZEROS = 64, 16  # the burst's own zeros
BURST = 2 * MS
SILENT = 3 * MS  # zeros at the end of a run: amplifier on, no signal, the "surely on" reference
PERIOD = 30 * MS
LATE_CLOSE = 10 * MS  # after the end of a starved run
SPP = 2040  # samples per B2xx TX packet (send_frame_size 8176)

CLOSERS = ("eob", "starve", "starve_eob", "starve_sobeob")
GUARDS = (0, GUARD)
REPEATS = 25
SOAK_S = 60.0
KILLS = 5
# dwell: one run of each closer, then a long silence, for the other radio to integrate over
DWELL_REPEATS = 5
DWELL_ZEROS, DWELL_SIGNAL, DWELL_PERIOD = 200 * MS, 100 * MS, 1050 * MS
DWELL_LATE_CLOSE = 350 * MS
DWELL_TX_GAINS_DB = (70.0, 80.0)  # 80 only if the other radio cannot tell on from off at 70
KILL_IDLE_S, KILL_ZEROS_S, KILL_SIGNAL_S, KILL_SIGNAL_MAX_S = 1.0, 1.0, 1.0, 5.0

# The SIGKILL timer of each child process, opening the radio (up to about 20 s) included.
TIMER_S = {"bench": 60, "dwell": 60, "soak": 110, "kill": 45, "off": 40}


@dataclass(frozen=True)
class Piece:
    """Samples handed to the sink in one work(), not before ``at``."""

    at: int
    samples: np.ndarray
    play: int | None = None  # where it goes on the air; None: at once (a late close)
    timed: bool = False  # tx_time = play
    sob: bool = False
    eob: bool = False


@dataclass
class Block:
    """One run and what follows it."""

    start: int  # tx_time
    guard: int
    closer: str
    end: int = 0  # one past the last sample, the closing one left out
    bursts: list[int] = field(default_factory=list)  # first signal sample of each burst


def burst(samples: int = BURST) -> np.ndarray:
    """A constant-envelope burst between the zeros a real burst has."""

    out = np.zeros(samples, np.complex64)
    n = np.arange(samples - HEAD_ZEROS - TAIL_ZEROS)
    out[HEAD_ZEROS : samples - TAIL_ZEROS] = TONE_AMPLITUDE * np.exp(2j * np.pi * TONE_HZ / FS * n)
    return out


def _held_by_usb(total: int) -> bool:
    """Does a send of ``total`` samples end on a full USB packet (transport.usb_tail_pad)?"""

    return (16 + 4 * ((total - 1) % SPP + 1)) % 512 == 0


def bench_schedule(first: int, repeats: int = REPEATS) -> tuple[list[Piece], list[Block]]:
    """Runs every PERIOD: guard or none, three bursts back to back, zeros, then one of CLOSERS.

    The order is shuffled, so a run of either guard follows every closer.  The last run closes
    with an EOB.  The second burst has an odd length.
    """

    kinds = [(guard, closer) for guard in GUARDS for closer in CLOSERS] * repeats
    random.Random(4).shuffle(kinds)
    kinds.append((GUARD, "eob"))
    one, odd = burst(), burst(BURST + 1)
    pieces: list[Piece] = []
    blocks: list[Block] = []
    for k, (guard, closer) in enumerate(kinds):
        block = Block(first + k * PERIOD, guard, closer)
        lengths = [guard + len(one), len(odd), len(one)]
        silent = SILENT
        # gr-uhd may join the pieces into one send from any of them on: none may end held.
        while any(_held_by_usb(silent + sum(lengths[i:])) for i in range(4)):
            silent += 1
        at = block.start
        for samples in (np.concatenate((np.zeros(guard, np.complex64), one)), odd, one):
            opens = at == block.start
            block.bursts.append(at + (guard if opens else 0) + HEAD_ZEROS)
            pieces.append(Piece(at - AHEAD, samples, at, timed=opens, sob=opens))
            at += len(samples)
        pieces.append(Piece(at - AHEAD, np.zeros(silent, np.complex64), at))
        block.end = at + silent
        last = np.zeros(1, np.complex64)
        if closer == "eob":
            pieces.append(Piece(block.end - LEAD, last, block.end, eob=True))
        elif closer != "starve":
            pieces.append(
                Piece(block.end + LATE_CLOSE, last, sob=closer == "starve_sobeob", eob=True)
            )
        blocks.append(block)
    return pieces, blocks


def dwell_schedule(first: int, repeats: int = DWELL_REPEATS) -> tuple[list[Piece], list[Block]]:
    """Every closer ``repeats`` times: zeros, signal, 3 ms of zeros, the closer, 0.7 s of nothing."""

    pieces: list[Piece] = []
    blocks: list[Block] = []
    one, zeros = burst(), np.zeros(BURST, np.complex64)
    for k, closer in enumerate(CLOSERS * repeats):
        block = Block(first + k * DWELL_PERIOD, GUARD, closer)
        pieces.append(Piece(block.start - AHEAD, np.zeros(GUARD, np.complex64), block.start, timed=True, sob=True))
        at = block.start + GUARD
        for i in range((DWELL_ZEROS + DWELL_SIGNAL) // BURST):
            signal = i >= DWELL_ZEROS // BURST
            if signal:
                block.bursts.append(at + HEAD_ZEROS)
            pieces.append(Piece(at - AHEAD, one if signal else zeros, at))
            at += BURST
        silent = SILENT
        while any(_held_by_usb(silent + i * BURST) for i in range(AHEAD // BURST + 2)):
            silent += 1
        pieces.append(Piece(at - AHEAD, np.zeros(silent, np.complex64), at))
        block.end = at + silent
        last = np.zeros(1, np.complex64)
        if closer == "eob":
            pieces.append(Piece(block.end - LEAD, last, block.end, eob=True))
        elif closer != "starve":
            pieces.append(Piece(block.end + DWELL_LATE_CLOSE, last, sob=closer == "starve_sobeob", eob=True))
        blocks.append(block)
    return pieces, blocks


def chain_schedule(
    first: int, signal_s: float, zeros_s: float = 0.0
) -> tuple[list[Piece], Block]:
    """One run: zeros, then bursts back to back, then the closing sample."""

    block = Block(first, GUARD, "eob")
    one, zeros = burst(), np.zeros(BURST, np.complex64)
    pieces = [Piece(first - AHEAD, np.zeros(GUARD, np.complex64), first, timed=True, sob=True)]
    at = first + GUARD
    n_zeros = round(zeros_s * FS / BURST)
    for k in range(n_zeros + round(signal_s * FS / BURST)):
        if k >= n_zeros:
            block.bursts.append(at + HEAD_ZEROS)
        pieces.append(Piece(at - AHEAD, one if k >= n_zeros else zeros, at))
        at += BURST
    block.end = at
    pieces.append(Piece(at - LEAD, np.zeros(1, np.complex64), at, eob=True))
    return pieces, block


def plan() -> str:
    """The transmissions, as a table: how long the amplifier is keyed, and the timers."""

    runs = REPEATS * len(CLOSERS) * len(GUARDS) + 1
    keyed = runs * (3 * BURST + SILENT + GUARD / 2) / FS
    kill = KILL_ZEROS_S + KILL_SIGNAL_S
    dwells = DWELL_REPEATS * len(CLOSERS)
    dwell = dwells * (DWELL_ZEROS + DWELL_SIGNAL + SILENT) / FS
    rows = [
        ("bench (a)(c)", f"{runs} runs of about 9 ms, one per 30 ms", runs * PERIOD / FS, keyed, 1, "bench"),
        ("dwell (b)", f"{dwells} runs of 0.3 s, one per 1.05 s; gain {DWELL_TX_GAINS_DB[1]:g} dB only if 70 is too weak",
         dwells * DWELL_PERIOD / FS, dwell, 1, "dwell"),
        ("soak (d)", "one run, 2 ms bursts back to back", SOAK_S, SOAK_S, 1, "soak"),
        ("kill (b)", "zeros 1 s, signal 1 s, SIGKILL", kill, kill, KILLS, "kill"),
        ("off", "after every kill and any bad end: TX gain 0, one zero sample", 0.0, 0.0, KILLS, "off"),
    ]
    lines = [
        f"TX {TX_HZ / 1e6:g} MHz, LO +{LO_OFFSET_HZ / 1e6:g} MHz, TX gain {TX_GAIN_DB:g} dB (off: 0), "
        f"{FS / 1e6:g} MS/s, tone {TONE_AMPLITUDE:g} of full scale; "
        f"RX {RX_HZ / 1e6:g} MHz, gain {RX_GAIN_DB:g} dB; the PC only receives",
        "| item | what | span s | keyed s | times | SIGKILL timer s |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for name, what, span, on, times, timer in rows:
        lines.append(f"| {name} | {what} | {span:.1f} | {on:.1f} | {times} | {TIMER_S[timer]} |")
    total = sum(on * times for _n, _w, _s, on, times, _t in rows)
    worst = sum(TIMER_S[t] * times for _n, _w, _s, _o, times, t in rows if t != "off")
    lines.append(f"keyed in all: about {total:.0f} s; if every timer had to fire: at most {worst} s")
    return "\n".join(lines)
