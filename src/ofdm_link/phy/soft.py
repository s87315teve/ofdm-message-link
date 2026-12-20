"""CPU/headless max-log soft demapping for the QPSK, 16QAM and 64QAM constellations."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from numpy.typing import ArrayLike, NDArray

from ._arrays import all_finite
from .codec import _QAM64_LABELS_BY_AMPLITUDE, MCS, PhyCodecError
from .fec import SOFT_LLR_CLIP

LLR_CONVENTION = "positive-log-p0-over-p1"
DEFAULT_LLR_CLIP = SOFT_LLR_CLIP
_MAX_SYMBOLS = 300_000
_DISTANCE_CHUNK_SYMBOLS = 8_192


@dataclass(frozen=True, slots=True)
class SoftDemapResult:
    """Bounded LLR output and scalar diagnostics for one symbol vector."""

    llrs: NDArray[np.float32]
    saturation_count: int
    saturation_rate: float
    noise_variance_min: float
    noise_variance_mean: float
    noise_variance_max: float

    def __post_init__(self) -> None:
        llrs = np.asarray(self.llrs)
        if llrs.ndim != 1 or llrs.dtype != np.float32:
            raise PhyCodecError("llrs must be a one-dimensional float32 array")
        if not np.all(np.isfinite(llrs)):
            raise PhyCodecError("llrs must contain only finite values")
        if type(self.saturation_count) is not int or not 0 <= self.saturation_count <= llrs.size:
            raise PhyCodecError("saturation_count must fit the LLR vector")
        if not np.isfinite(self.saturation_rate) or not 0.0 <= self.saturation_rate <= 1.0:
            raise PhyCodecError("saturation_rate must be finite and in [0, 1]")
        variances = (
            self.noise_variance_min,
            self.noise_variance_mean,
            self.noise_variance_max,
        )
        if not np.all(np.isfinite(variances)) or any(value <= 0.0 for value in variances):
            raise PhyCodecError("noise variance diagnostics must be positive and finite")
        frozen = np.array(llrs, dtype=np.float32, copy=True)
        frozen.setflags(write=False)
        object.__setattr__(self, "llrs", frozen)


def soft_demap_symbols(
    symbols: ArrayLike,
    mcs: MCS,
    complex_noise_variance: ArrayLike,
    *,
    llr_clip: float = DEFAULT_LLR_CLIP,
) -> SoftDemapResult:
    """Return max-log ``log(P(bit=0)/P(bit=1))`` LLRs in wire-bit order.

    ``complex_noise_variance`` is :math:`E[|n|^2]` after equalization, either
    one scalar or one value per constellation symbol.  Distances are divided
    by that complex variance.  The implementation is vectorized and chunks
    the 16QAM and 64QAM distance matrices to bound temporary memory.
    """

    mode = _require_mcs(mcs)
    values = _validated_symbols(symbols)
    clip = _positive_finite_scalar(llr_clip, "llr_clip")
    variances, variance_summary = _validated_variances(
        complex_noise_variance,
        int(values.size),
    )
    if not values.size:
        return SoftDemapResult(
            np.empty(0, dtype=np.float32),
            0,
            0.0,
            variance_summary[0],
            variance_summary[1],
            variance_summary[2],
        )

    if mode is MCS.QPSK:
        scale = (2.0 * np.sqrt(2.0)) / variances
        # Write the interleaved I/Q LLRs straight into their final positions:
        # ``column_stack`` built two full-size temporaries and then copied
        # both of them into a third array.
        raw = np.empty(values.size * 2, dtype=np.float64)
        np.multiply(values.real, scale, out=raw[0::2])
        np.multiply(values.imag, scale, out=raw[1::2])
    elif mode is MCS.QAM16:
        raw = _qam16_max_log_llrs(values, variances)
    else:
        raw = _qam64_max_log_llrs(values, variances)

    saturation_count = int(np.count_nonzero(np.abs(raw) > clip))
    llrs = np.clip(raw, -clip, clip).astype(np.float32, copy=False)
    return SoftDemapResult(
        llrs,
        saturation_count,
        saturation_count / int(llrs.size),
        variance_summary[0],
        variance_summary[1],
        variance_summary[2],
    )


def decision_error_power(symbols: ArrayLike, mcs: MCS) -> NDArray[np.float64]:
    """Squared distance of each equalized symbol to the nearest constellation point.

    All three constellations are square grids of odd multiples of one
    half-spacing, so each axis is rounded to its nearest level on its own.
    """

    mode = _require_mcs(mcs)
    values = np.asarray(symbols)
    half_spacing, outer = {
        MCS.QPSK: (1.0 / np.sqrt(2.0), 1),
        MCS.QAM16: (1.0 / np.sqrt(10.0), 3),
        MCS.QAM64: (1.0 / np.sqrt(42.0), 7),
    }[mode]
    power = np.zeros(values.shape, dtype=np.float64)
    for axis in (values.real, values.imag):
        amplitude = np.abs(axis) / half_spacing  # levels at 1, 3, ... outer
        level = np.minimum(2.0 * np.floor(amplitude / 2.0) + 1.0, outer)
        power += (amplitude - level) ** 2
    return power * half_spacing**2


def llrs_to_hard_bits(llrs: ArrayLike) -> NDArray[np.uint8]:
    """Slice the project convention: negative selects bit 1, else bit 0."""

    values = np.asarray(llrs)
    if values.ndim != 1 or not np.issubdtype(values.dtype, np.number):
        raise PhyCodecError("llrs must be a numeric one-dimensional array")
    converted = values.astype(np.float64, copy=False)
    if not np.all(np.isfinite(converted)):
        raise PhyCodecError("llrs must contain only finite values")
    return (converted < 0.0).astype(np.uint8)


def _qam16_max_log_llrs(
    symbols: NDArray[np.complex128],
    variances: NDArray[np.float64],
) -> NDArray[np.float64]:
    """Max-log LLRs for Gray 16QAM, one axis at a time like :func:`_qam64_max_log_llrs`.

    I carries bits 0-1 and Q bits 2-3, and the squared distance is the sum of
    the two axes' parts, so each bit's minimum over half of the 16 points is
    the 4-level minimum on its own axis plus a term that cancels in the
    difference.  The LLRs are those of the 16-point search to within
    rounding; the 16-point distance matrix made 16QAM the slowest demapper.
    """

    axis_levels = np.array((-3.0, -1.0, 1.0, 3.0), dtype=np.float64) / np.sqrt(10.0)
    # Gray label of each axis level, by increasing amplitude.
    labels = np.array(((0, 0), (0, 1), (1, 1), (1, 0)), dtype=np.uint8)
    zero_masks = [labels[:, bit] == 0 for bit in range(2)]
    output = np.empty((symbols.size, 4), dtype=np.float64)
    for start in range(0, symbols.size, _DISTANCE_CHUNK_SYMBOLS):
        stop = min(start + _DISTANCE_CHUNK_SYMBOLS, symbols.size)
        chunk = symbols[start:stop]
        for axis_offset, axis_values in ((0, chunk.real), (2, chunk.imag)):
            distances = (axis_values[:, None] - axis_levels[None, :]) ** 2
            for bit, zero in enumerate(zero_masks):
                minimum_zero = np.min(distances[:, zero], axis=1)
                minimum_one = np.min(distances[:, ~zero], axis=1)
                output[start:stop, axis_offset + bit] = (
                    minimum_one - minimum_zero
                ) / variances[start:stop]
    return output.reshape(-1)


def _qam64_max_log_llrs(
    symbols: NDArray[np.complex128],
    variances: NDArray[np.float64],
) -> NDArray[np.float64]:
    """Max-log LLRs for Gray 64QAM, computed one axis at a time.

    The labels are separable (I carries bits 0-2, Q bits 3-5) and so is the
    squared distance, so the 64-point minimum over each bit's half of the
    constellation equals the 8-level minimum on that bit's own axis.  That is
    8 instead of 64 distances per symbol and axis, with the same result.
    """

    axis_levels = np.array((-7.0, -5.0, -3.0, -1.0, 1.0, 3.0, 5.0, 7.0)) / np.sqrt(42.0)
    labels = _QAM64_LABELS_BY_AMPLITUDE
    zero_masks = [labels[:, bit] == 0 for bit in range(3)]
    output = np.empty((symbols.size, 6), dtype=np.float64)
    for start in range(0, symbols.size, _DISTANCE_CHUNK_SYMBOLS):
        stop = min(start + _DISTANCE_CHUNK_SYMBOLS, symbols.size)
        chunk = symbols[start:stop]
        inverse_variance = 1.0 / variances[start:stop]
        for axis_offset, axis_values in ((0, chunk.real), (3, chunk.imag)):
            distances = (axis_values[:, None] - axis_levels[None, :]) ** 2
            for bit, zero in enumerate(zero_masks):
                minimum_zero = np.min(distances[:, zero], axis=1)
                minimum_one = np.min(distances[:, ~zero], axis=1)
                output[start:stop, axis_offset + bit] = (
                    minimum_one - minimum_zero
                ) * inverse_variance
    return output.reshape(-1)


def _validated_symbols(symbols: ArrayLike) -> NDArray[np.complex128]:
    values = np.asarray(symbols)
    if values.ndim != 1 or not np.issubdtype(values.dtype, np.number):
        raise PhyCodecError("symbols must be a numeric one-dimensional array")
    if values.size > _MAX_SYMBOLS:
        raise PhyCodecError(f"symbols exceeds the {_MAX_SYMBOLS}-symbol bound")
    converted = values.astype(np.complex128, copy=False)
    if not all_finite(converted):
        raise PhyCodecError("symbols must contain only finite values")
    return converted


def _validated_variances(
    complex_noise_variance: ArrayLike,
    symbol_count: int,
) -> tuple[NDArray[np.float64], tuple[float, float, float]]:
    values = np.asarray(complex_noise_variance, dtype=np.float64)
    if values.ndim == 0:
        scalar = _positive_finite_scalar(float(values), "complex_noise_variance")
        return np.full(symbol_count, scalar, dtype=np.float64), (scalar, scalar, scalar)
    if values.ndim != 1 or values.size != symbol_count:
        raise PhyCodecError(
            "complex_noise_variance must be a scalar or match the symbol count"
        )
    if not np.all(np.isfinite(values)) or np.any(values <= 0.0):
        raise PhyCodecError("complex_noise_variance must be positive and finite")
    if not symbol_count:
        raise PhyCodecError("empty symbols require a scalar complex_noise_variance")
    return values, (float(np.min(values)), float(np.mean(values)), float(np.max(values)))


def _positive_finite_scalar(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PhyCodecError(f"{name} must be a positive finite number")
    converted = float(value)
    if not np.isfinite(converted) or converted <= 0.0:
        raise PhyCodecError(f"{name} must be a positive finite number")
    return converted


def _require_mcs(mcs: MCS) -> MCS:
    if not isinstance(mcs, MCS):
        raise PhyCodecError("mcs must be an MCS")
    return mcs
