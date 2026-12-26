#!/usr/bin/env python3
"""What the payload receiver loses against one that knows the channel and the noise exactly.

    channel_loss.py list                                names of all cases, one per line
    channel_loss.py run CASE --out DIR [--bursts 200]   one case, one process -> DIR/CASE.json
    channel_loss.py report DIR                          table of all cases found there

    channel_loss.py list | xargs -P 8 -I{} python channel_loss.py run {} --out DIR

A case is CONDITION-mcsNN.  MCS only stands for a constellation, the Es/N0 the spec evaluates that
rate at (SPEC v6.1 2.5, spec_math.py section 12), the burst's length and the opening.

The loss is measured on the LLRs: the information per bit they carry, 1 - E[log2(1 + exp(-L))] with L
positive towards the sent bit, against that of LLRs computed with the true response of every symbol and
the true noise.  The loss is how many dB more noise brings the second down to the first, on the same
noise samples.  LLRs on a wrong scale lose too.  Everything that is not white noise (clipping, phase
noise, DC) counts as loss, because the reference is free of it.

The opening is 5 known 64-point symbols (31 for the long one); acquisition and header are not
simulated.  Every FFT window starts 3 samples early, as in the v5 receiver.  Fading is Clarke's
spectrum with K = 6 dB on the first tap and a 150 ns delay spread, at 5.8 GHz and 10 MS/s.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import numpy as np  # noqa: E402

from ofdm_link.phy.channel import _TRAINING_BPSK_V1  # noqa: E402
from ofdm_link.phy.payload_channel import OPENING_CARRIERS  # noqa: E402
from ofdm_link.phy.payload_layout import (  # noqa: E402
    DATA_COLUMNS,
    SYMBOL_SAMPLES,
    PayloadLayout,
    data_positions,
    midamble,
)
from ofdm_link.phy.payload_ofdm import (  # noqa: E402
    InitialChannel,
    demap,
    demodulate,
    modulate,
    spectra,
)
from ofdm_link.radio.simulation import (  # noqa: E402
    SimulationChannelConfig,
    apply_simulation_channel,
)

FS, CARRIER_HZ = 10e6, 5.8e9
BACKOFF, PAD = 3, 64
SEED = 20261226
# MCS -> bits per symbol, Es/N0 per carrier (dB), data symbols (4 ms, or the one 943 B block), M, header symbols
RATES = {
    20: (2, -5.3, 351, 32, 18),
    24: (2, 1.3, 263, 64, 3),
    33: (4, 8.6, 263, 64, 3),
    39: (6, 13.0, 263, 64, 3),
    44: (6, 17.7, 263, 64, 3),
    46: (6, 19.7, 263, 64, 3),
}
KMH = CARRIER_HZ / 3.6 / 299_792_458.0
# The b210 phase noise of experiments/rx_ab.
PHASE_NOISE = dict(phase_noise_rms_radians=math.radians(0.59) * math.sqrt(2),
                   phase_noise_corner_cycles_per_sample=100e3 / FS)
CONDITIONS = {
    "static": {},
    "kmh20": dict(speed=20.0),
    "kmh40": dict(speed=40.0),
    # 23 kHz is 4 ppm at 5.8 GHz and the clocks share the oscillator; the estimate is off by 400 Hz rms.
    "cfo23k": dict(cfo=23e3, cfo_error=400.0),
    # DC at the receiver, 40 and 30 dB below the signal, with that frequency offset; with the mean removed.
    "dc40": dict(cfo=23e3, dc=-40.0),
    "dc30": dict(cfo=23e3, dc=-30.0),
    "dc30fix": dict(cfo=23e3, dc=-30.0, remove_mean=True),
    # I and Q cut at 6 dB over their rms.
    "clip6": dict(clip=6.0),
    "phase": dict(phase_noise=True),
    # 14 dB more noise for 1 ms, starting anywhere in the payload.
    "noise14": dict(step=14.0),
}
MOVING_AND_STILL = ("static", "kmh20", "kmh40")
CASES = [f"{c}-mcs{m}" for c in MOVING_AND_STILL for m in RATES]
CASES += [f"{c}-mcs{m}" for c in CONDITIONS if c not in MOVING_AND_STILL for m in (20, 24, 33, 44)]
SHIFTS = np.array([-0.5, 0.0, 0.2, 0.4, 0.7, 1.0, 1.5, 2.0, 3.0, 4.5, 6.5, 9.0, 12.0])


def fading_taps() -> tuple[tuple[complex, ...], float]:
    """Rms gain of ten taps 100 ns apart, and the first tap's own K for K = 6 dB overall."""

    profile = np.exp(-np.arange(10) / FS / 150e-9)
    profile /= profile.sum()
    k = 10**0.6
    power = profile / (1 + k)
    power[0] += k / (1 + k)
    return tuple(complex(math.sqrt(p)) for p in power), 10 * math.log10(k / profile[0])


def still_taps(rng: np.random.Generator) -> tuple[complex, ...]:
    """One frozen draw of the same channel, scaled to unit power."""

    profile = np.exp(-np.arange(10) / FS / 150e-9)
    diffuse = np.sqrt(profile / profile.sum() / 2) * (rng.standard_normal(10) + 1j * rng.standard_normal(10))
    diffuse[0] += math.sqrt(10**0.6) * np.exp(2j * np.pi * rng.random())
    return tuple(complex(t) for t in diffuse / np.linalg.norm(diffuse))


def information(llrs: np.ndarray, towards: np.ndarray) -> float:
    return 1.0 - float(np.mean(np.logaddexp(0.0, -llrs * towards))) / math.log(2.0)


def opening_channel(received: np.ndarray, training: np.ndarray, symbols: int) -> InitialChannel:
    """Average of the opening's symbols, each turned to the first one's phase."""

    seen = np.fft.fft(received.reshape(symbols, 80)[:, 16:], axis=1, norm="ortho")
    seen = seen[:, OPENING_CARRIERS % 64] / training
    seen = seen * np.exp(-1j * np.angle(seen @ np.conj(seen[0])))[:, None]
    mean = np.mean(seen, axis=0)
    noise = float(np.sum(np.abs(seen - mean) ** 2)) / ((symbols - 1) * training.size)
    return InitialChannel(mean, noise, symbols, 48.0 - 40.0 * (symbols + 1))


def one_burst(condition: dict, rate: tuple, rng: np.random.Generator) -> dict:
    bits_per_symbol, snr_db, data_symbols, interval, header_symbols = rate
    layout = PayloadLayout(data_symbols, interval, header_symbols, bits_per_symbol)
    bits = rng.integers(0, 2, layout.coded_bits, dtype=np.uint8)
    towards = 1.0 - 2.0 * bits
    payload = modulate(bits, layout)

    symbols = 31 if header_symbols == 18 else 5
    training = np.asarray(_TRAINING_BPSK_V1, dtype=float)
    grid = np.zeros(64, dtype=complex)
    grid[OPENING_CARRIERS % 64] = training
    useful = np.fft.ifft(grid, norm="ortho")
    opening = np.tile(np.concatenate((useful[-16:], useful)), symbols)
    sent = np.concatenate((np.zeros(PAD), opening, payload, np.zeros(PAD)))

    # The signal without noise: the reference reads the true response of every symbol from it.
    options = dict(PHASE_NOISE) if condition.get("phase_noise") else {}
    taps = still_taps(rng)
    if "speed" in condition:
        taps, k_db = fading_taps()
        options |= dict(fading_doppler_cycles_per_sample=condition["speed"] * KMH / FS,
                        fading_rician_k_db=k_db)
    cfo = condition.get("cfo", 0.0)
    config = SimulationChannelConfig(
        taps=taps, sample_rate_offset_ppm=round(-cfo / CARRIER_HZ * 1e6, 3),
        cfo_subcarriers=cfo / (FS / 64), seed=int(rng.integers(1 << 31)), **options)
    clean, _ = apply_simulation_channel(sent, config)
    length = PAD + opening.size + payload.size + 16
    clean = clean[:length]

    noise = (rng.standard_normal(length) + 1j * rng.standard_normal(length)) * math.sqrt(10 ** (-snr_db / 10) / 2)
    first = PAD + opening.size  # payload's first sample
    if "step" in condition:
        begin = first + int(rng.integers(payload.size))
        noise[begin : begin + 10_000] *= 10 ** (condition["step"] / 20)

    rms = math.sqrt(52 / 64)
    received = clean + noise
    if "dc" in condition:
        received = received + rms * 10 ** (condition["dc"] / 20) * np.exp(2j * np.pi * rng.random())
    if "clip" in condition:
        level = float(np.sqrt(np.mean(np.abs(received[PAD:]) ** 2) / 2)) * 10 ** (condition["clip"] / 20)
        received = np.clip(received.real, -level, level) + 1j * np.clip(received.imag, -level, level)
    if condition.get("remove_mean"):
        received = received - np.mean(received[PAD:])
    estimated = cfo + condition.get("cfo_error", 0.0) * rng.standard_normal()
    back = np.exp(-2j * np.pi * estimated / FS * np.arange(length))

    def payload_part(values: np.ndarray) -> np.ndarray:
        return (values * back)[first - BACKOFF : first - BACKOFF + payload.size]

    channel = opening_channel((received * back)[PAD - BACKOFF : first - BACKOFF], training, symbols)
    result = demodulate(payload_part(received), channel, layout)

    rows = data_positions(layout)
    known = spectra(payload, layout)
    true_signal = spectra(payload_part(clean), layout)
    true_noise = spectra(payload_part(noise), layout)
    # Noise variance of every symbol, exactly: from the scale the samples were drawn with.
    variance = np.full(layout.symbol_count, 10 ** (-snr_db / 10))
    if "step" in condition:
        louder = np.zeros(length)
        louder[begin : begin + 10_000] = 1.0
        share = louder[first - BACKOFF : first - BACKOFF + payload.size].reshape(-1, SYMBOL_SAMPLES)[:, 16:]
        variance *= 1.0 + share.mean(axis=1) * (10 ** (condition["step"] / 10) - 1.0)
    pick = np.ix_(rows, DATA_COLUMNS)
    signal, response, disturbance = true_signal[pick], (true_signal / known)[pick], true_noise[pick]
    reference = []
    for shift in SHIFTS:
        shifted = (signal + disturbance * 10 ** (shift / 20)).astype(np.complex64)
        llrs = demap(shifted, response, variance[rows] * 10 ** (shift / 10), bits_per_symbol)
        reference.append(information(llrs, towards))
    got = information(result.llrs, towards)
    # The true noise over the receiver's window: 8 data symbols on either side, cut at the ends.
    window = np.ones(17)
    windowed = np.convolve(variance[rows], window)[8:-8] / np.convolve(np.ones(rows.size), window)[8:-8]
    power = float(np.mean(np.abs(response) ** 2))
    return {
        "information": got,
        "reference": reference,
        "loss_db": float(np.interp(-got, -np.array(reference), SHIFTS)),
        "speed": result.assumed_speed_kmh,
        "sinr_data_db": result.sinr_data_db,
        "true_snr_db": 10 * math.log10(power / float(np.mean(variance)) * 52 / 64),
        "noise_ratio": float(np.mean(result.noise_variance / windowed)),
    }


def run(case: str, out: Path, bursts: int) -> None:
    condition, mcs = case.split("-mcs")
    started = time.perf_counter()
    rows = [one_burst(CONDITIONS[condition], RATES[int(mcs)], np.random.default_rng([SEED, CASES.index(case), i]))
            for i in range(bursts)]
    reference = np.mean([row["reference"] for row in rows], axis=0)
    got = float(np.mean([row["information"] for row in rows]))
    losses = np.array([row["loss_db"] for row in rows])
    speeds = [row["speed"] for row in rows]
    result = {
        "case": case, "condition": CONDITIONS[condition], "mcs": int(mcs), "bursts": bursts, "seed": SEED,
        "midamble_first_value": [float(midamble()[0].real), float(midamble()[0].imag)],
        "es_n0_db": RATES[int(mcs)][1],
        "loss_db": round(float(np.interp(-got, -reference, SHIFTS)), 3),
        "loss_db_p50_p90_max": [round(float(v), 3) for v in (*np.percentile(losses, (50, 90)), losses.max())],
        "loss_limit_reached": int(np.sum((losses <= SHIFTS[0]) | (losses >= SHIFTS[-1]))),
        "speeds_chosen": {str(v): speeds.count(v) for v in sorted(set(speeds), key=str)},
        "sinr_minus_true_snr_db": round(float(np.median([r["sinr_data_db"] - r["true_snr_db"] for r in rows])), 3),
        "noise_ratio_mean": round(float(np.mean([r["noise_ratio"] for r in rows])), 3),
        "seconds": round(time.perf_counter() - started, 1),
        "per_burst_loss_db": [round(float(v), 3) for v in losses],
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{case}.json").write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k != "per_burst_loss_db"}))


def report(folder: Path) -> None:
    print("| case | loss dB | p50 / p90 / max | speeds chosen | sinr_data - true SNR | noise / true |")
    print("|---|---:|---|---|---:|---:|")
    for case in CASES:
        path = folder / f"{case}.json"
        if path.exists():
            r = json.loads(path.read_text())
            spread = " / ".join(f"{v:.2f}" for v in r["loss_db_p50_p90_max"])
            chosen = ", ".join(f"{k}: {v}" for k, v in r["speeds_chosen"].items())
            print(f"| {case} | {r['loss_db']:.2f} | {spread} | {chosen} "
                  f"| {r['sinr_minus_true_snr_db']:+.2f} | {r['noise_ratio_mean']:.2f} |")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    one = commands.add_parser("run")
    one.add_argument("case", choices=CASES, metavar="CASE")
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--bursts", type=int, default=200)
    table = commands.add_parser("report")
    table.add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.command == "list":
        print("\n".join(CASES))
    elif args.command == "run":
        run(args.case, args.out, args.bursts)
    else:
        report(args.folder)


if __name__ == "__main__":
    main()
