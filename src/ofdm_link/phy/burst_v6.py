"""Wire-v6 burst: header, block code, payload and opening strung together.

::

    blocks -> LDPC -> segment order -> scramble -> mapper order -> 128-point OFDM
        -> after the opening
    samples -> opening -> CFO -> 128-point OFDM -> NR order -> descramble -> segment order
        -> LDPC -> blocks

No algorithm lives here.  A block whose CRC fails is a normal result: it comes
back as None and the others are delivered.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import lru_cache

import numpy as np
from numpy.typing import NDArray

from .block_codec import BlockCodec
from .burst import BurstConfig, BurstDecodeError, BurstValidationError, _require_config
from .burst_plan import MAX_BURST_SAMPLES, BurstPlan, plan_for_header
from .codec import MCS
from .header_v5 import V5HeaderDecodeError
from .header_v6 import BURST_ID_MODULUS, V6Header, V6Sig2
from .label_order import mapper_to_nr, nr_to_mapper
from .mcs_table import V6_WIRE_VERSION, McsTableEntry, McsTableError, mcs_entry, v6_entries
from .opening import SHORT_OPENING, OpeningReception, opening_for
from .opening_long import LONG_OPENING, receive_long_sig
from .opening_sig2 import receive_sig2
from .payload_layout import KnownCells, PayloadLayout
from .payload_ofdm import PayloadReception, demodulate, modulate
from .scrambler import descramble_llrs, scramble_bits
from .segment_order import to_air_order, to_codec_order
from .sync_long import LongCandidate
from .sync_v5 import V5Acquisition, correct_v5_cfo

# What a burst keeps for the constellation.  It goes from a decode worker to the receive
# loop, and the window draws 512 of a burst's symbols anyway.
_SHOWN_SYMBOLS = 512
# A burst is received again when the frequency offset its preamble got wrong makes more
# than this share of its error.  With noise alone it makes 0.5 %, at any SNR.
_CFO_SHARE = 0.05


@dataclass(frozen=True, slots=True)
class EncodedBurstV6:
    """One v6 burst waveform without guards, and what it signals."""

    samples: NDArray[np.complex64]
    header: V6Header
    plan: BurstPlan

    @property
    def sample_count(self) -> int:
        return int(self.samples.size)


@dataclass(frozen=True, slots=True)
class V6Diagnostics:
    """How one v6 burst was received.  Plain data; crosses the decode workers' boundary.

    ``sinr_data_db`` compares directly with the reported preamble SNR: signal over
    everything that is not the expected signal on the header, pilots and midambles.
    """

    acquisition: V5Acquisition | LongCandidate
    header_noise_variance: float
    ltf_noise_variance: float
    sinr_data_db: float
    assumed_speed_kmh: float | None
    iterations_per_block: tuple[int, ...]
    decoder_latency_seconds: float
    outer_crc_ok: bool
    # Largest |I| or |Q| over the burst (full scale 1.0).
    peak: float
    wire_version: int = V6_WIRE_VERSION


@dataclass(frozen=True, slots=True)
class DecodedBlocksBurst:
    """One v6 burst's blocks and its half-open range in the input.

    ``blocks[i]`` is None when block ``i`` failed a CRC.
    """

    blocks: tuple[bytes | None, ...]
    header: V6Header
    burst_start: int
    burst_end: int
    diagnostics: V6Diagnostics
    # Some of the equalized data symbols, for the constellation only.
    payload_symbols: NDArray[np.complex64]
    # What a retransmission repeats; None in a first transmission.
    sig2: V6Sig2 | None = None

    @property
    def mcs_index(self) -> int:
        return self.header.mcs_index

    @property
    def modulation(self) -> MCS:
        return mcs_entry(self.header.mcs_index).modulation

    @property
    def scrambler_seed(self) -> int:
        return self.header.scrambler_seed

    @property
    def blocks_ok(self) -> int:
        return sum(block is not None for block in self.blocks)

    @property
    def fcs_ok(self) -> bool:
        """Whether every block of the burst passed."""

        return self.blocks_ok == len(self.blocks)


@lru_cache(maxsize=4)
def _codec(max_iterations: int) -> BlockCodec:
    return BlockCodec(max_iterations=max_iterations)


@lru_cache(maxsize=2)
def _mcs_with(opening: str) -> frozenset[int]:
    return frozenset(e.index for e in v6_entries() if e.opening == opening)


def encode_burst_v6(
    blocks: Sequence[bytes],
    entry: McsTableEntry,
    config: BurstConfig | None = None,
    *,
    scrambler_seed: int,
    burst_id: int,
    sig2: V6Sig2 | None = None,
) -> EncodedBurstV6:
    """Encode equally long ``blocks`` as one v6 burst; with ``sig2`` a retransmission."""

    settings = _require_config(config)
    header = V6Header(
        mcs_index=entry.index,
        block_count=len(blocks),
        block_bytes=len(blocks[0]) if blocks else 0,
        scrambler_seed=scrambler_seed,
        burst_id=burst_id % BURST_ID_MODULUS,
        midamble_interval=(
            settings.v6.midamble_symbols_long if entry.opening == "long"
            else settings.v6.midamble_symbols
        ),
        has_sig2=sig2 is not None,
    )
    plan = plan_for_header(header, sig2)
    if plan.sample_count > MAX_BURST_SAMPLES:
        raise BurstValidationError(
            f"the burst would be {plan.sample_count} samples, over {MAX_BURST_SAMPLES}"
        )
    coded = _codec(settings.v6.fec_max_iterations).encode(blocks, plan.codes)
    coded = to_air_order(coded, plan.codes)
    bits = nr_to_mapper(scramble_bits(coded, scrambler_seed), entry.bits_per_symbol)
    bodies = (header.to_body(),) if sig2 is None else (header.to_body(), sig2.to_body())
    opening = opening_for(plan.opening).transmit(bodies, settings)
    samples = np.concatenate((opening, modulate(bits, plan.layout)))
    samples.setflags(write=False)
    return EncodedBurstV6(samples, header, plan)


def read_v6_header(body: int, opening: str = "short") -> V6Header:
    """The header of an opening, checked as a receiver must.

    An MCS that is not sent with the ``opening`` it came in means a false detection.
    """

    try:
        header = V6Header.from_body(body)
        if header.mcs_index not in _mcs_with(opening):
            raise V5HeaderDecodeError(
                f"SIG mcs_index {header.mcs_index} is not a v6 entry with the {opening} opening"
            )
    except V5HeaderDecodeError as error:
        raise BurstDecodeError(f"fixed signaling header decode failed: {error}") from error
    return header


def plan_received(header: V6Header, sig2: V6Sig2 | None = None) -> BurstPlan:
    """The burst that a received header announces."""

    try:
        plan = plan_for_header(header, sig2)
    except (McsTableError, ValueError) as error:
        raise BurstDecodeError(f"fixed signaling header decode failed: {error}") from error
    if plan.sample_count > MAX_BURST_SAMPLES:
        raise BurstDecodeError(f"signaled burst exceeds {MAX_BURST_SAMPLES} samples")
    return plan


def _read_headers(
    values: NDArray[np.complex64],
    acquisition: V5Acquisition | LongCandidate,
    settings: BurstConfig,
    opening: OpeningReception,
) -> tuple[V6Header, V6Sig2 | None, BurstPlan, OpeningReception]:
    """Both headers of a received opening, and the opening up to the payload."""

    header, sig2 = read_v6_header(opening.body, opening.kind), None
    if header.has_sig2:
        sig2, opening = receive_sig2(values, header, opening, acquisition, settings)
    return header, sig2, plan_received(header, sig2), opening


def probe_long_burst(
    values: NDArray[np.complex64], candidate: LongCandidate, settings: BurstConfig
) -> int:
    """Where the burst of a detected long preamble ends in ``values``, from its header.

    :class:`BurstDecodeError` if there is no header, as for a short opening.
    """

    sig = receive_long_sig(values, candidate, settings)
    header = read_v6_header(sig.body, "long")
    if not header.has_sig2:
        return candidate.start + plan_received(header).sample_count
    opening = LONG_OPENING.receive(values, candidate, settings, sig)
    plan = _read_headers(values, opening.acquisition or candidate, settings, opening)[2]
    return candidate.start + plan.sample_count


def decode_long_burst(
    values: NDArray[np.complex64], candidate: LongCandidate, config: BurstConfig | None = None
) -> DecodedBlocksBurst:
    """Decode the burst (MCS 20-23) of a detected long preamble."""

    settings = _require_config(config)
    opening = LONG_OPENING.receive(values, candidate, settings)
    return decode_v6_payload(values, candidate, settings, opening)


def decode_v6_payload(
    values: NDArray[np.complex64],
    acquisition: V5Acquisition | LongCandidate,
    settings: BurstConfig,
    opening: OpeningReception,
) -> DecodedBlocksBurst:
    """Decode the burst whose opening is already received."""

    acquisition = opening.acquisition or acquisition
    header, sig2, plan, opening = _read_headers(values, acquisition, settings, opening)
    start = opening.payload_start
    end = start + plan.layout.sample_count
    if end > values.size:
        raise BurstDecodeError(
            f"truncated payload: need {end} samples, received {values.size}",
            required_sample_count=end,
        )
    received = values[acquisition.stf_start : end]
    try:
        payload = _receive_payload(values, acquisition, settings, opening, plan.layout)
        # The long preamble measures the offset over its whole length: no jump gets it that wrong.
        if payload.cfo_share > _CFO_SHARE and opening.kind == SHORT_OPENING.kind:
            acquisition, opening, payload = _receive_again(
                values, acquisition, settings, header, opening, payload, plan.layout
            )
        llrs = descramble_llrs(
            mapper_to_nr(payload.llrs, plan.layout.bits_per_symbol), header.scrambler_seed
        )
        llrs = to_codec_order(llrs, plan.codes)
        started = time.perf_counter()
        results = _codec(settings.v6.fec_max_iterations).decode(llrs, plan.codes)
        latency = time.perf_counter() - started
    except (ValueError, RuntimeError, ImportError) as error:  # ImportError: no LDPC module
        raise BurstDecodeError(f"payload frame decode failed: {error}") from error
    return DecodedBlocksBurst(
        blocks=tuple(result.data if result.ok else None for result in results),
        header=header,
        burst_start=acquisition.stf_start,
        burst_end=end,
        diagnostics=V6Diagnostics(
            acquisition=acquisition,
            header_noise_variance=opening.header_noise_variance,
            ltf_noise_variance=opening.preamble_noise_variance,
            sinr_data_db=_joined(opening.header_cells, payload.known).sinr_db,
            assumed_speed_kmh=payload.assumed_speed_kmh,
            iterations_per_block=tuple(result.iterations for result in results),
            decoder_latency_seconds=latency,
            outer_crc_ok=all(result.ok for result in results),
            peak=float(max(np.max(np.abs(part)) for part in (received.real, received.imag))),
        ),
        payload_symbols=_shown(payload.symbols),
        sig2=sig2,
    )


def _receive_payload(
    values: NDArray[np.complex64],
    acquisition: V5Acquisition,
    settings: BurstConfig,
    opening: OpeningReception,
    layout: PayloadLayout,
) -> PayloadReception:
    # Windows as early as the opening's, in the opening's phase reference.
    start = opening.payload_start - settings.v5.fft_backoff_samples
    samples = correct_v5_cfo(
        values[start : start + layout.sample_count], start=start, acquisition=acquisition
    )
    return demodulate(samples, opening.channel, layout, with_symbols=True)


def _receive_again(
    values: NDArray[np.complex64],
    acquisition: V5Acquisition,
    settings: BurstConfig,
    header: V6Header,
    opening: OpeningReception,
    payload: PayloadReception,
    layout: PayloadLayout,
) -> tuple[V5Acquisition, OpeningReception, PayloadReception]:
    """Opening and payload once more, with the frequency offset the payload's pilots found.

    The preamble measures the offset between its two long training symbols.  When this
    node's own signal comes on or goes off between them (``payload_ofdm``, hit symbols),
    that is up to 0.07 subcarriers wrong.  The pilots follow the phase from symbol to
    symbol, but nothing takes out the leakage between carriers, which leaves an SINR of
    11-15 dB: too little for the higher 64QAM rates, whatever the SNR.  Of the two
    receptions the one with the better SINR is kept.
    """

    corrected = replace(
        acquisition, normalized_cfo=acquisition.normalized_cfo + 64.0 * payload.residual_cfo
    )
    try:
        again = SHORT_OPENING.receive(values, corrected, settings)
        if again.body != opening.body:
            return acquisition, opening, payload
        if header.has_sig2:
            _, again = receive_sig2(values, header, again, corrected, settings)
    except BurstDecodeError:
        return acquisition, opening, payload
    second = _receive_payload(values, corrected, settings, again, layout)
    if (
        _joined(again.header_cells, second.known).sinr_db
        <= _joined(opening.header_cells, payload.known).sinr_db
    ):
        return acquisition, opening, payload
    return corrected, again, second


def _joined(first: KnownCells, second: KnownCells) -> KnownCells:
    """Both parts of a burst as one: energies add, decibels do not."""

    return KnownCells(
        first.signal + second.signal, first.error + second.error, first.count + second.count
    )


def _shown(symbols: NDArray[np.complex64]) -> NDArray[np.complex64]:
    """At most ``_SHOWN_SYMBOLS`` of them, from all over the burst: enough for a constellation."""

    return symbols[:: max(1, -(-symbols.size // _SHOWN_SYMBOLS))].copy()
