"""The long opening as the offline simulation had it, to compare the program with.

Copied from PRISM ``results/lotus_pond/2026-12-26_phy_upgrade/remote_sim.py`` (its misses
and false alarms are in ``remote_sim_summary.txt`` there), without its data section.  The
one change: the pilots' polarity is the program's, where the simulation drew its own.
Keep it independent of the modules it checks.
"""

from __future__ import annotations

import numpy as np

from ofdm_link.phy.fec import _convolutional_encode
from ofdm_link.phy.header_v5 import V5_HEADER_INTERLEAVER, crc16_ccitt_false

SEGS, REP, ROOT = 13, 6, 6
T1, T2 = 37.8, 0.04
COVER = np.array([1, -1, 1, -1, 1, 1, -1, -1, 1, 1, 1, 1, 1])
K64 = np.r_[-26:0, 1:27]
PILOT64 = np.array([-21, -7, 7, 21])
DATA64 = np.setdiff1d(K64, PILOT64)
PILOT64_BASE = np.array([1, 1, 1, -1.0])
POL = np.tile([1, 1, 1, -1, -1, 1, -1, 1, -1, -1, 1, 1, -1, 1, 1, -1], 3)


def body(carriers, values, size):
    grid = np.zeros(size, complex)
    grid[np.asarray(carriers) % size] = values
    return np.fft.ifft(grid) * np.sqrt(size)


def zadoff_chu():
    n = np.arange(53)
    return body(K64, np.delete(np.exp(-1j * np.pi * ROOT * n * (n + 1) / 53), 26), 64)


BASE = zadoff_chu()
LONG = np.kron(COVER, BASE)


def to_bits(value, width):
    return [value >> i & 1 for i in range(width - 1, -1, -1)]


def long_opening(header: int) -> np.ndarray:
    """Preamble and SIG x 6 for a 48-bit header."""

    crc = crc16_ccitt_false(header.to_bytes(6, "big"))
    info = np.array([*to_bits(header, 48), *to_bits(crc, 16), 0, 0], np.uint8)
    grid = np.empty(144, np.uint8)
    grid[V5_HEADER_INTERLEAVER] = _convolutional_encode(info)
    symbols = 1.0 - 2.0 * grid.reshape(3, 48)
    parts = [LONG]
    for i in range(3 * REP):
        values = np.r_[np.roll(symbols[i % 3], -8 * (i // 3)), PILOT64_BASE * POL[i]]
        one = body(np.r_[DATA64, PILOT64], values, 64)
        parts += [one[-16:], one]
    return np.concatenate(parts)


def long_metrics(x):
    """Offsets that pass stage 1 -> (offsets, stage-2 metric, turns per segment)."""

    size = 1 << int(np.ceil(np.log2(x.size + 64)))
    c = np.fft.ifft(np.fft.fft(x, size) * np.conj(np.fft.fft(BASE, size)))[: x.size - 63]
    c /= np.sqrt((abs(BASE) ** 2).sum())
    count = c.size - 64 * (SEGS - 1)
    energy = c.real ** 2 + c.imag ** 2
    first = np.zeros(count)
    for i in range(SEGS):
        first += energy[64 * i : 64 * i + count]
    total = np.r_[0.0, np.cumsum(x.real.astype(float) ** 2 + x.imag.astype(float) ** 2)]
    power = total[64 * SEGS : 64 * SEGS + count] - total[:count]
    at = np.flatnonzero(first > T1 * power / (64 * SEGS))
    if not at.size:
        return at, np.empty(0), np.empty(0)
    s = c[at[:, None] + 64 * np.arange(SEGS)] * COVER
    spectrum = np.fft.fft(s, 128, axis=1)
    spectrum[:, 26:-25] = 0
    best = abs(spectrum).argmax(1)
    value = abs(spectrum[np.arange(at.size), best]) ** 2 / SEGS / power[at]
    turn = np.where(best < 64, best, best - 128) / 128
    rest = s * np.exp(-2j * np.pi * turn[:, None] * np.arange(SEGS))
    turn = turn + np.angle((rest[:, 4:] * rest[:, :-4].conj()).sum(1)) / 4 / (2 * np.pi)
    return at, value, turn


def long_candidates(at, value, turn):
    """Past stage 2, the largest within +-832 samples: [(start, turns per segment), ...]."""

    found = []
    for i in np.argsort(-value):
        if value[i] < T2:
            break
        if all(abs(int(at[i]) - p[0]) >= LONG.size for p in found):
            found.append((int(at[i]), float(turn[i])))
    return sorted(found)
