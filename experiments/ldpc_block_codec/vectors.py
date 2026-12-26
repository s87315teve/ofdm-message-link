#!/usr/bin/env python3
"""Reference vectors of the LDPC block codec: tests/phy/ldpc_vectors.csv.

    vectors.py ocudu --source <full OCUDU checkout>     fill the column ocudu
    vectors.py sionna                                   fill the column sionna (env with Sionna)

Each row is one transmission: block size, base graph, bits per symbol, E, rv.  The block is shake_256 of the row's
name; a column holds the start of the SHA-256 of the coded bits (one byte per bit) from that implementation alone.
Both commands also compare with the module of this worktree bit by bit and fail on any difference.

Sionna's 5G encoder only does rv 0, rates of at least 1/3 (graph 1) or 1/5 (graph 2), and no repetition.  Rows inside
that are Sionna from CRC to interleaver (sionna_scope = chain).  For the others Sionna supplies the CRC and the whole
codeword, and nr_reference.py picks and interleaves the bits (sionna_scope = codeword).
"""

from __future__ import annotations

import argparse
import csv
import ctypes
import hashlib
import math
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from nr_reference import RATES, transmitted_positions  # noqa: E402

from ofdm_link.phy.block_codec import BlockCodec, BlockCodePlan  # noqa: E402

TABLE = ROOT / "tests" / "phy" / "ldpc_vectors.csv"
FIELDS = ("block_bytes", "base_graph", "bits_per_symbol", "output_bits", "rv", "ocudu", "sionna", "sionna_scope")
# 36|37: 292 bits, graph 2 at every rate.  22|23, 68|69, 78|79: columns of graph 2.  478|479: CRC16|CRC24A and graph.
BLOCK_BYTES = (1, 22, 23, 36, 37, 68, 69, 78, 79, 285, 478, 479, 900, 1053)


def cases() -> list[tuple[BlockCodePlan, float, bool]]:
    """(plan, rate, whether the base graph is the one the rate gives)."""

    found = []
    for size in BLOCK_BYTES:
        for qm, rate in RATES:
            for forced in (None, 1, 2):
                # The other graph, as a retransmission at another rate may need it: two rates are enough.
                if forced is not None and rate not in (308, 772):
                    continue
                if forced == 2 and size > 478:
                    continue
                probe = BlockCodePlan.for_rate(size, rate / 1024, qm, (qm,), forced)
                if forced is not None and forced == BlockCodePlan.for_rate(size, rate / 1024, qm, (qm,)).base_graph:
                    continue
                symbols = math.ceil(probe.info_bits * 1024 / (rate * qm))
                plan = BlockCodePlan(size, probe.base_graph, qm, (symbols * qm,))
                found.append((plan, rate / 1024, forced is None))
    return found


def block_of(plan: BlockCodePlan, rv: int) -> bytes:
    name = f"{plan.block_bytes} {plan.base_graph} {plan.bits_per_symbol} {plan.output_bits[0]} {rv}"
    return hashlib.shake_256(name.encode()).digest(plan.block_bytes)


def digest(bits: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(bits, np.uint8).tobytes()).hexdigest()[:16]


class Ocudu:
    def __init__(self, source: Path) -> None:
        coding = source / "lib/phy/upper/channel_coding"
        ldpc = coding / "ldpc"
        self._folder = tempfile.TemporaryDirectory()
        library = Path(self._folder.name) / "libocudu_reference.so"
        subprocess.run(
            ["nice", "-n", "19", "g++", "-O2", "-std=c++17", "-fPIC", "-shared", "-DFMT_HEADER_ONLY",
             "-DASSERTS_ENABLED", f"-I{source}/include", f"-I{source}/external/fmt/include", f"-I{ldpc}",
             str(Path(__file__).with_name("ocudu_reference.cpp")),
             *(str(ldpc / f"ldpc_{name}.cpp") for name in
               ("graph_impl", "luts_impl", "encoder_impl", "encoder_generic", "rate_matcher_impl")),
             str(coding / "crc_calculator_lut_impl.cpp"), str(source / "lib/ocuduvec/bit.cpp"),
             "-o", str(library)],
            check=True,
        )
        self._encode = ctypes.CDLL(str(library)).reference_encode
        self._encode.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_float, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_void_p]

    def encode(self, plan: BlockCodePlan, rate: float, by_rate: bool, rv: int) -> tuple[np.ndarray, str]:
        bits = np.empty(plan.output_bits[0], np.uint8)
        # Long blocks at rates up to 1/4 are two code blocks of graph 2 in NR; here they stay one block of graph 1.
        choose = by_rate and not (8 * plan.block_bytes > 3824 and rate <= 0.25)
        used = self._encode(block_of(plan, rv), plan.block_bytes, 0 if choose else plan.base_graph, rate,
                            plan.bits_per_symbol, bits.size, rv, bits.ctypes.data)
        if used != plan.base_graph:
            sys.exit(f"OCUDU takes base graph {used} for {plan} at rate {rate:.3f}")
        return bits, ""


class Sionna:
    def __init__(self) -> None:
        import torch
        from sionna.phy.fec.crc import CRCEncoder
        from sionna.phy.fec.ldpc import LDPC5GEncoder

        torch.set_num_threads(2)
        self._torch, self._crc, self._ldpc = torch, CRCEncoder, LDPC5GEncoder
        self._codewords: dict[tuple[int, int], object] = {}

    def encode(self, plan: BlockCodePlan, rate: float, by_rate: bool, rv: int) -> tuple[np.ndarray, str]:
        torch, graph, e, k = self._torch, f"bg{plan.base_graph}", plan.output_bits[0], plan.info_bits
        block = np.unpackbits(np.frombuffer(block_of(plan, rv), np.uint8)).astype(np.float32)
        message = self._crc("CRC24A" if plan.crc_bits == 24 else "CRC16", device="cpu")(torch.tensor(block[None]))
        if rv == 0 and k / 0.95 <= e <= (3 if plan.base_graph == 1 else 5) * k:
            encoder = self._ldpc(k, e, num_bits_per_symbol=plan.bits_per_symbol, bg=graph, device="cpu")
            if encoder.z != plan.lifting_size:
                sys.exit(f"Sionna takes lifting size {encoder.z} for {plan}")
            return encoder(message).numpy()[0].astype(np.uint8), "chain"
        key = (k, plan.base_graph)
        if key not in self._codewords:
            self._codewords[key] = self._ldpc(k, 2 * k, bg=graph, device="cpu")
        encoder = self._codewords[key]
        padded = torch.nn.functional.pad(message, (0, encoder.k_ldpc - k)).to(encoder.dtype)
        codeword = encoder._encode_fast(padded).numpy().reshape(-1).astype(np.uint8)
        return codeword[2 * encoder.z :][transmitted_positions(plan, e, rv)], "codeword"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("reference", choices=("ocudu", "sionna"))
    parser.add_argument("--source", type=Path, help="full OCUDU checkout, for the reference ocudu")
    args = parser.parse_args()
    if args.reference == "ocudu" and args.source is None:
        parser.error("ocudu needs --source")
    reference = Ocudu(args.source) if args.reference == "ocudu" else Sionna()

    old = {}
    if TABLE.exists():
        with TABLE.open(newline="") as file:
            old = {tuple(row[name] for name in FIELDS[:5]): row for row in csv.DictReader(file)}
    codec, rows, wrong, scopes = BlockCodec(), [], 0, {}
    for plan, rate, by_rate in cases():
        for rv in range(4):
            key = (plan.block_bytes, plan.base_graph, plan.bits_per_symbol, plan.output_bits[0], rv)
            row = dict.fromkeys(FIELDS, "") | old.get(tuple(map(str, key)), {}) | dict(zip(FIELDS, key))
            bits, scope = reference.encode(plan, rate, by_rate, rv)
            different = int(np.count_nonzero(bits != codec.encode([block_of(plan, rv)], plan, rv)))
            if different:
                wrong += 1
                print(f"{key}: {different} of {bits.size} bits differ")
            row[args.reference] = digest(bits)
            if args.reference == "sionna":
                row["sionna_scope"] = scope
            scopes[scope] = scopes.get(scope, 0) + 1
            rows.append(row)
    print(f"{args.reference}: {len(rows)} transmissions {scopes if scope else ''}, {wrong} with different bits")
    if wrong:
        sys.exit(1)
    with TABLE.open("w", newline="") as file:
        writer = csv.DictWriter(file, FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
