#!/usr/bin/env python3
"""Reference vectors of the LDPC block codec: tests/phy/ldpc_vectors.csv.

    vectors.py ocudu --source <full OCUDU checkout>     fill the column ocudu
    vectors.py sionna --jobs 4                          fill the column sionna (env with Sionna)

Each row is one transmission: block size, base graph, bits per symbol, E, rv.  The block is shake_256 of the row's
name; a column holds the start of the SHA-256 of the coded bits (one byte per bit) from that implementation alone.
Both commands also compare with the module of this worktree bit by bit and fail on any difference.

Sionna's 5G encoder only does rv 0, rates of at least 1/3 (graph 1) or 1/5 (graph 2), and no repetition.  Rows inside
that are Sionna from CRC to interleaver (sionna_scope = chain).  For the others Sionna supplies the CRCs and the whole
codewords, and nr_reference.py picks and interleaves the bits (sionna_scope = codeword).  Cutting a block into two
halves is done here in both.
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
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from nr_reference import RATES, transmitted_positions  # noqa: E402

from ofdm_link.phy.block_codec import (  # noqa: E402
    MAX_GRAPH_2_BLOCK_BYTES,
    BlockCodec,
    BlockCodePlan,
    select_base_graph,
)

TABLE = ROOT / "tests" / "phy" / "ldpc_vectors.csv"
FIELDS = ("block_bytes", "base_graph", "bits_per_symbol", "output_bits", "rv", "ocudu", "sionna", "sionna_scope")
# 36|37: 292 bits, graph 2 at every rate.  22|23, 68|69, 78|79: columns of graph 2.  478|479: CRC16|CRC24A, one|two
# segments of graph 2.  951|952: the last with two segments.  Halves of an even size do not end on a byte.
BLOCK_BYTES = (1, 22, 23, 36, 37, 68, 69, 78, 79, 285, 478, 479, 480, 900, 943, 951, 952, 1053)
# The base graph the rate does not give, as a retransmission at another rate needs it.
FORCED_RATES = (120, 308, 772)


def cases() -> list[tuple[BlockCodePlan, float, bool]]:
    """(plan, rate, whether the base graph is the one the rate gives)."""

    found = []
    for size in BLOCK_BYTES:
        for qm, rate in RATES:
            by_rate = select_base_graph(size, rate / 1024)
            for graph in (by_rate, 3 - by_rate):
                if graph != by_rate and rate not in FORCED_RATES:
                    continue
                if graph == 2 and size > MAX_GRAPH_2_BLOCK_BYTES:
                    continue
                probe = BlockCodePlan(size, graph, qm, (qm,))
                # Two segments: also an odd number of symbols, which they cannot share equally.
                symbols = math.ceil(probe.total_info_bits * 1024 / (rate * qm)) | (probe.segments - 1)
                plan = BlockCodePlan(size, graph, qm, (symbols * qm,))
                found.append((plan, rate / 1024, graph == by_rate))
    return found


def block_of(plan: BlockCodePlan, rv: int) -> bytes:
    name = f"{plan.block_bytes} {plan.base_graph} {plan.bits_per_symbol} {plan.output_bits[0]} {rv}"
    return hashlib.shake_256(name.encode()).digest(plan.block_bytes)


def digest(bits: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(bits, np.uint8).tobytes()).hexdigest()[:16]


def build_ocudu(source: Path) -> Path:
    coding = source / "lib/phy/upper/channel_coding"
    ldpc = coding / "ldpc"
    library = Path(tempfile.mkdtemp(prefix="ocudu_reference_")) / "libocudu_reference.so"
    subprocess.run(
        ["nice", "-n", "19", "g++", "-O2", "-std=c++17", "-fPIC", "-shared", "-DFMT_HEADER_ONLY",
         "-DASSERTS_ENABLED", f"-I{source}/include", f"-I{source}/external/fmt/include", f"-I{ldpc}",
         str(Path(__file__).with_name("ocudu_reference.cpp")),
         *(str(ldpc / f"ldpc_{name}.cpp") for name in
           ("graph_impl", "luts_impl", "encoder_impl", "encoder_generic", "rate_matcher_impl",
            "segmenter_tx_impl")),
         str(coding / "crc_calculator_lut_impl.cpp"), str(source / "lib/ocuduvec/bit.cpp"),
         "-o", str(library)],
        check=True,
    )
    return library


class Ocudu:
    def __init__(self, library: Path) -> None:
        self._encode = ctypes.CDLL(str(library)).reference_encode
        self._encode.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_float, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_void_p]

    def encode(self, plan: BlockCodePlan, rate: float, by_rate: bool, rv: int) -> tuple[np.ndarray, str]:
        bits = np.empty(plan.output_bits[0], np.uint8)
        # The one place where this format leaves NR: three segments of graph 2 there, one of graph 1 here.
        choose = by_rate and not (plan.block_bytes > MAX_GRAPH_2_BLOCK_BYTES and rate <= 0.25)
        used = self._encode(block_of(plan, rv), plan.block_bytes, 0 if choose else plan.base_graph, rate,
                            plan.bits_per_symbol, bits.size, rv, bits.ctypes.data)
        if used != 10 * plan.segments + plan.base_graph:
            sys.exit(f"OCUDU takes {used // 10} segments of base graph {used % 10} for {plan} at rate {rate:.3f}")
        return bits, ""


class Sionna:
    def __init__(self) -> None:
        import torch
        from sionna.phy.fec.crc import CRCEncoder
        from sionna.phy.fec.ldpc import LDPC5GEncoder

        torch.set_num_threads(1)
        self._torch, self._crc, self._ldpc = torch, CRCEncoder, LDPC5GEncoder
        self._codewords: dict[tuple[int, int], object] = {}

    def encode(self, plan: BlockCodePlan, rate: float, by_rate: bool, rv: int) -> tuple[np.ndarray, str]:
        torch, graph, e, k = self._torch, f"bg{plan.base_graph}", plan.output_bits[0], plan.info_bits
        qm = plan.bits_per_symbol
        block = np.unpackbits(np.frombuffer(block_of(plan, rv), np.uint8)).astype(np.float32)
        message = self._crc("CRC24A" if plan.crc_bits == 24 else "CRC16", device="cpu")(torch.tensor(block[None]))
        if plan.segments > 1:
            message = self._crc("CRC24B", device="cpu")(message.reshape(plan.segments, -1))
        shares = [qm * ((e // qm + segment) // plan.segments) for segment in range(plan.segments)]
        if rv == 0 and all(k / 0.95 <= share <= (3 if plan.base_graph == 1 else 5) * k for share in shares):
            parts = []
            for segment, share in zip(message, shares, strict=True):
                encoder = self._ldpc(k, share, num_bits_per_symbol=qm, bg=graph, device="cpu")
                if encoder.z != plan.lifting_size:
                    sys.exit(f"Sionna takes lifting size {encoder.z} for {plan}")
                parts.append(encoder(segment[None]).numpy()[0].astype(np.uint8))
            return np.concatenate(parts), "chain"
        key = (k, plan.base_graph)
        if key not in self._codewords:
            self._codewords[key] = self._ldpc(k, 2 * k, bg=graph, device="cpu")
        encoder = self._codewords[key]
        padded = torch.nn.functional.pad(message, (0, encoder.k_ldpc - k)).to(encoder.dtype)
        codewords = encoder._encode_fast(padded).numpy().reshape(plan.segments, -1).astype(np.uint8)
        return codewords[:, 2 * encoder.z :].reshape(-1)[transmitted_positions(plan, e, rv)], "codeword"


def compare(work: tuple[str, Path | None, int]) -> list[tuple[tuple, str, str, int, int]]:
    """All rows of one block size: (key, digest, scope, different bits, bits)."""

    name, source, size = work
    reference = Ocudu(source) if name == "ocudu" else Sionna()
    codec, rows = BlockCodec(), []
    for plan, rate, by_rate in cases():
        if plan.block_bytes != size:
            continue
        for rv in range(4):
            bits, scope = reference.encode(plan, rate, by_rate, rv)
            different = int(np.count_nonzero(bits != codec.encode([block_of(plan, rv)], plan, rv)))
            key = (size, plan.base_graph, plan.bits_per_symbol, plan.output_bits[0], rv)
            rows.append((key, digest(bits), scope, different, bits.size))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("reference", choices=("ocudu", "sionna"))
    parser.add_argument("--source", type=Path, help="full OCUDU checkout, for the reference ocudu")
    parser.add_argument("--jobs", type=int, default=1, help="processes, one block size each")
    args = parser.parse_args()
    if args.reference == "ocudu" and args.source is None:
        parser.error("ocudu needs --source")
    if args.reference == "ocudu":
        args.source = build_ocudu(args.source)

    old = {}
    if TABLE.exists():
        with TABLE.open(newline="") as file:
            old = {tuple(row[name] for name in FIELDS[:5]): row for row in csv.DictReader(file)}
    work = [(args.reference, args.source, size) for size in reversed(BLOCK_BYTES)]
    with ProcessPoolExecutor(args.jobs, mp_context=get_context("spawn")) as pool:
        compared = [row for rows in pool.map(compare, work) for row in rows]
    rows, wrong, scopes = [], 0, {}
    for key, value, scope, different, size in sorted(compared):
        row = dict.fromkeys(FIELDS, "") | old.get(tuple(map(str, key)), {}) | dict(zip(FIELDS, key))
        row[args.reference] = value
        if args.reference == "sionna":
            row["sionna_scope"] = scope
        if different:
            wrong += 1
            print(f"{key}: {different} of {size} bits differ")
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
