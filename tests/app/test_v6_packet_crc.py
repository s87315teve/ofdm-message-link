"""A block passes its own CRC and one packet's CRC-32 in it is wrong: only that packet is lost.

The packet is damaged before the block is coded, so every block CRC is right and
only the packet's own check can refuse it.
"""

from __future__ import annotations

import numpy as np
from stream_fixtures import MEASUREMENT, profile

from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_message_link import link
from ofdm_message_link.link import MessageReceiver, MessageTransmitter


def test_a_packet_with_a_bad_crc32_in_a_good_block_is_not_delivered(monkeypatch) -> None:
    v6 = profile(MEASUREMENT, "configs/profiles/new_format_tx.yaml")
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(33))
    rng = np.random.default_rng(3)
    pieces = [transmitter.fragment_message(rng.bytes(200))[0] for _ in range(4)]
    pack = link.pack_blocks

    def pack_with_the_second_wrong(mpdus, *rest):
        second = bytearray(mpdus[1])
        second[60] ^= 1  # payload; its CRC-32 stays that of the original
        return pack([mpdus[0], bytes(second), *mpdus[2:]], *rest)

    monkeypatch.setattr(link, "pack_blocks", pack_with_the_second_wrong)
    burst = transmitter.encode_datagrams(pieces)
    samples = np.concatenate((np.zeros(500), 0.15 * burst.samples, np.zeros(2000)))
    samples = samples + 0.0003 * (rng.normal(size=(samples.size, 2)) @ [1, 1j])
    receiver = MessageReceiver(v6)
    received = [*receiver.feed(samples.astype(np.complex64)), *receiver.flush(10.0)]
    stats = receiver.stats
    receiver.close()
    delivered = [message.message.payload for message in received]
    assert delivered == [pieces[i].payload for i in (0, 2, 3)]
    assert stats.psdus_fcs_failed == 0  # every block passed
    assert (stats.subframes_ok, stats.subframes_bad) == (3, 1)
