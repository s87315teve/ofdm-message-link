"""SIG and SIG2 of the new format: round trips, fixed bits, and what a receiver refuses."""

from __future__ import annotations

import numpy as np
import pytest

from ofdm_link.phy.fec import _convolutional_encode
from ofdm_link.phy.header_v5 import (
    V5_HEADER_INTERLEAVER,
    V5HeaderDecodeError,
    V5HeaderError,
    V5HeaderIntegrityError,
    decode_sig_body,
    encode_sig_body,
    sig_format_version,
)
from ofdm_link.phy.header_v6 import (
    MAX_BLOCK_BYTES,
    MIDAMBLE_INTERVALS,
    MIN_BLOCK_BYTES,
    V6Header,
    V6Sig2,
)

HEADER = V6Header(33, 4, 943, 5, 7)
SIG2 = V6Sig2(original_burst_id=1000, blocks=(0, 3, 31), rv=2, retransmission=1, base_graph=2)


def _llrs(coded) -> np.ndarray:
    return (1.0 - 2.0 * np.asarray(coded, dtype=np.float32)) * 8.0


def test_the_body_bits_are_where_the_format_says() -> None:
    # Written out by hand from the bit table, not computed with the code under test.
    sig = "0001" "100001" "00011" "01110101111" "0000101" "00" "10" "0" "0000000111"
    sig2 = "1111101000" "1001" + "0" * 27 + "1" + "10" "01" "1" "0"
    assert HEADER.to_body() == int(sig, 2)
    assert SIG2.to_body() == int(sig2, 2) ^ 0x5F8F1CB8ABD1  # what spreads the zeros of a SIG2
    assert len(sig) == len(sig2) == 48


@pytest.mark.parametrize("seed", range(3))
def test_random_headers_survive_the_coding(seed: int) -> None:
    rng = np.random.default_rng(seed)
    for _ in range(100):
        header = V6Header(
            mcs_index=int(rng.integers(20, 47)),
            block_count=int(rng.integers(1, 33)),
            block_bytes=int(rng.integers(MIN_BLOCK_BYTES, MAX_BLOCK_BYTES + 1)),
            scrambler_seed=int(rng.integers(1, 128)),
            burst_id=int(rng.integers(0, 1024)),
            midamble_interval=int(rng.choice(MIDAMBLE_INTERVALS)),
            has_sig2=bool(rng.integers(0, 2)),
        )
        body = decode_sig_body(_llrs(encode_sig_body(header.to_body())))
        assert V6Header.from_body(body) == header
        count = int(rng.integers(1, 33))
        blocks = tuple(sorted(rng.choice(32, count, replace=False).tolist()))
        sig2 = V6Sig2(int(rng.integers(0, 1024)), blocks, int(rng.integers(0, 4)),
                      int(rng.integers(1, 4)), int(rng.integers(1, 3)))
        body = decode_sig_body(_llrs(encode_sig_body(sig2.to_body())))
        assert V6Sig2.from_body(body, block_count=count) == sig2


def test_a_flipped_body_bit_or_a_bad_field_is_refused() -> None:
    body = HEADER.to_body()
    assert sig_format_version(body) == 1
    for wrong in (
        body & ~(0xF << 44),  # version 0: a v5 SIG
        body | 1 << 13,  # a payload format nobody has defined
        body & ~(0x7F << 15),  # scrambler seed 0
        body & ~(0x7FF << 22),  # no block bytes
    ):
        with pytest.raises(V5HeaderDecodeError):
            V6Header.from_body(wrong)
    with pytest.raises(V5HeaderDecodeError):
        V6Sig2.from_body(SIG2.to_body(), block_count=4)
    with pytest.raises(V5HeaderDecodeError):
        V6Sig2.from_body(SIG2.to_body() ^ 1, block_count=3)  # the reserved bit


def test_a_wrong_bit_of_a_sig2_is_corrected_or_noticed() -> None:
    coded = encode_sig_body(SIG2.to_body())
    for position in range(coded.size):  # on the air: the convolutional code corrects it
        wrong = coded.copy()
        wrong[position] ^= 1
        assert V6Sig2.from_body(decode_sig_body(_llrs(wrong)), block_count=3) == SIG2
    for position in range(48 + 16):  # left after decoding, in the fields or the CRC-16
        change = np.zeros(66, dtype=np.uint8)
        change[position] = 1
        wrong = coded.copy()
        wrong[V5_HEADER_INTERLEAVER] ^= _convolutional_encode(change)  # the code is linear
        with pytest.raises(V5HeaderIntegrityError, match="CRC-16"):
            decode_sig_body(_llrs(wrong))


@pytest.mark.parametrize(
    "change",
    [{"block_count": 0}, {"block_count": 33}, {"block_bytes": 1054}, {"scrambler_seed": 0},
     {"burst_id": 1024}, {"midamble_interval": 16}],
)
def test_fields_the_sig_cannot_carry_are_refused(change) -> None:
    fields = dict(mcs_index=33, block_count=4, block_bytes=943, scrambler_seed=5, burst_id=7)
    with pytest.raises(V5HeaderError):
        V6Header(**{**fields, **change})
