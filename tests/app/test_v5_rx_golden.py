"""Goldens of the v5 receiver as a node runs it: config file -> decode workers.

A fixed-seed stream of v5 bursts (several MCS, short and aggregated) goes
through a channel with a sample-clock offset, multipath and phase noise, then
through exactly what ``MessageReceiver`` does with more than one decode
worker: ``StreamingBurstDecoder(build_burst_config(config)).feed_segments``
on this process, then the payloads in ``SegmentDecodePool`` worker processes
or, for small bursts (``inline_decode_max_samples``), on the owner itself;
both paths are checked against the same numbers.

* ``phy.rx`` switched back (``pilot_tracking: symbol``,
  ``sig_channel_training: false``, ``delay_window: fixed``,
  ``turbo_extrinsic_scale: 1.0``) must decode exactly as the v2.x receiver of
  ``ofdm-message-link-v3`` (commit 1b06706) did, whose numbers are below;
* the default configuration has its own golden, so a change of the default
  receiver shows up here instead of in the field.

Bodies, FCS outcomes, Turbo iterations and stop reasons are compared exactly.
Payload symbols are compared through a fixed projection per burst (four
complex numbers) to 1e-5: float rounding differs between machines (the GB10
is ARM), any change of the equalizer moves them by far more.

Regenerate (only for an intended receiver change, and say so in the commit):
    PYTHONPATH=<v3>/src python tests/app/test_v5_rx_golden.py   # OLD
    PYTHONPATH=src python tests/app/test_v5_rx_golden.py        # DEFAULT
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

OFF_OVERLAY = """\
phy:
  rx:
    pilot_tracking: symbol
    sig_channel_training: false
    delay_window: fixed
    turbo_extrinsic_scale: 1.0
"""


def _simulation():
    # This tree's simulator by path, so the old tree's run sees the same stream.
    path = _ROOT / "src" / "ofdm_link" / "radio" / "simulation.py"
    spec = importlib.util.spec_from_file_location("golden_simulation", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _stream(profile) -> np.ndarray:
    from stream_fixtures import v5_stream

    pieces = []
    for mcs, size in (((8, 12, 16, 17), 300), ((12, 17), 2400)):
        stream, _ = v5_stream(profile, seed=11 + size, bursts=4, mcs_indices=mcs,
                              payload_bytes=size, snr_db=60.0, cfo_subcarriers=0.0)
        pieces.append(stream)
    simulation = _simulation()
    channel = simulation.SimulationChannelConfig(
        taps=(1.0, 0.0, 0.35j, 0.0, 0.12),
        sample_rate_offset_ppm=20.0,
        cfo_subcarriers=0.04,
        phase_noise_rms_radians=0.02,
        phase_noise_corner_cycles_per_sample=0.01,
        snr_db=21.0,
        seed=5,
    )
    received, _ = simulation.apply_simulation_channel(np.concatenate(pieces), channel)
    return received.astype(np.complex64)


def fingerprint(
    overlay: str | None, tmp: Path, *, inline: bool = False
) -> tuple[str, list[list[complex]]]:
    from ofdm_link.phy.streaming import StreamingBurstDecoder
    from ofdm_link.runtime.factory import build_burst_config, select_frame_decoder
    from ofdm_link.runtime.segment_decode_pool import SegmentDecodePool
    from stream_fixtures import CONFIG, PROFILE
    from ofdm_message_link.link import build_phy_profile, load_link_config

    overlays = [str(_ROOT / PROFILE)]
    if overlay is not None:
        path = tmp / "rx_overlay.yaml"
        path.write_text(overlay)
        overlays.append(str(path))
    profile = build_phy_profile(load_link_config(str(_ROOT / CONFIG), overlays))
    stream = _stream(profile)
    selection = select_frame_decoder(profile.config)
    decoder = StreamingBurstDecoder(
        build_burst_config(profile.config),
        frame_decoder=selection.frame_decoder,
        symbol_demapper=selection.symbol_demapper,
    )
    segments = []
    for start in range(0, stream.size, 8192):
        segments.extend(decoder.feed_segments(stream[start : start + 8192]))
    if inline:
        # Every segment decoded on the owner (MessageReceiver's
        # inline_decode_max_samples): one per call, with nothing in flight.
        pool = SegmentDecodePool(profile.config, workers=2, inline_max_samples=1 << 30)
        try:
            results = []
            for segment in segments:
                results.extend(pool.submit(segment))
                results.extend(pool.drain(120.0))
            assert pool.snapshot().inline_decoded == len(segments)
        finally:
            pool.close()
    else:
        pool = SegmentDecodePool(profile.config, workers=2)
        try:
            results = list(pool.submit_many(segments)) + list(pool.drain(120.0))
        finally:
            pool.close()
    digest = hashlib.sha256()
    projections = []
    weights = np.exp(2j * np.pi * np.random.default_rng(0).random((4, 1 << 17)))
    for result in results:
        burst = result.burst
        digest.update(repr(result.failure).encode())
        if burst is None:
            continue
        symbols = np.asarray(burst.payload_symbols, dtype=np.complex128)
        projections.append([complex(v) for v in weights[:, : symbols.size] @ symbols / symbols.size])
        diagnostics = burst.diagnostics
        digest.update(repr((burst.mcs_index, bool(burst.fcs_ok),
                            tuple(diagnostics.actual_iterations_per_block),
                            tuple(diagnostics.early_stop_reasons))).encode())
        digest.update(bytes(burst.body) if burst.fcs_ok else b"-")
    return f"{len(segments)}:{digest.hexdigest()}", projections


# ofdm-message-link-v3 at 1b06706 (the v2.x receiver), default configuration.
OLD = (
    '16:77244083cde652a1c85b3ac469d38a6792149623ad4567cc10810236c475ab45',
    [[(-0.021207-0.0104763j), (0.0045175+0.010283j), (-0.0108657+0.0147183j), (-0.0045116+0.0097188j)],
     [(-0.0112169+0.0022431j), (0.0169735-0.0164591j), (0.0102519-0.0036545j), (0.0045256-0.0063041j)],
     [(0.0116761+0.0510221j), (0.0043454+0.0037866j), (-0.0247441+0.011472j), (-0.0044131+0.0053066j)],
     [(0.0002174-0.0206763j), (-0.0216609-0.0018133j), (0.0125436+0.027037j), (-0.0483375-0.0064382j)],
     [(0.020796+0.0038124j), (-0.0039797+0.0055972j), (-0.006901+0.0011376j), (-0.0005891-0.0134754j)],
     [(-0.0069476+0.0111441j), (-0.0097088+0.006525j), (-0.0132487+0.0001449j), (0.0079828+0.0162922j)],
     [(0.021204+0.0086617j), (-0.0102129+0.0177224j), (0.0539788+0.0084226j), (-0.0082774-0.0173529j)],
     [(0.0047371-0.0070265j), (0.002834-0.0362695j), (-0.007246+0.0405049j), (-0.0354054-0.0024557j)],
     [(-0.0112326+0.0136088j), (-0.0128571+0.0140741j), (0.0087325-0.0151306j), (-0.0080086-0.0075961j)],
     [(-0.0025142+0.007871j), (0.0071195+0.0391696j), (0.007077-0.0080945j), (0.0294544-0.016118j)],
     [(0.0088652+0.0110693j), (0.0257276-0.0050334j), (-0.0162756+0.0145268j), (0.0029558+0.0067808j)],
     [(0.0087709+0.025237j), (0.0163621+0.0007526j), (-0.008753-0.005901j), (-0.0014911-0.0115953j)],
     [(0.0025535-0.0091265j), (0.0055264+0.0252797j), (0.0270855-0.0097793j), (0.0082633+0.0133672j)],
     [(0.0088101-0.0426097j), (-0.0318767+0.0101683j), (0.0098704+0.0050647j), (0.0031508+0.000934j)],
     [(-0.0039006-0.011851j), (-0.0024602-0.0155132j), (-0.0004139-0.0100578j), (0.028682-0.0319502j)],
     [(-0.0518648-0.0106879j), (-0.0426768-0.002432j), (-0.0405063-0.0120591j), (0.00397+0.0113311j)]],
)
# This tree's default receiver (pilot tracking per burst, SIG training,
# delay window, Turbo x0.75).
DEFAULT = (
    '16:78ee77d1cf6697c3ddd16f368638d1e734aecbad0da57c16d145132f1a024172',
    [[(-0.0211337-0.0099933j), (0.0044591+0.0106276j), (-0.0105049+0.014528j), (-0.0044794+0.0106725j)],
     [(-0.0078174+0.0003345j), (0.0146865-0.0177801j), (0.0126621-0.0024027j), (0.0044232-0.0050947j)],
     [(0.010312+0.0551269j), (0.0057024+0.0065796j), (-0.0252921+0.0098301j), (-0.0064259+0.006128j)],
     [(0.0029652-0.0204242j), (-0.0232898-0.0003353j), (0.0108299+0.0230697j), (-0.046004-0.0061883j)],
     [(0.0184712+0.0034024j), (-0.0041045+0.0066261j), (-0.0078209+0.0017929j), (-0.0012371-0.0132559j)],
     [(-0.0063695+0.010877j), (-0.0096065+0.0054006j), (-0.0123125+0.0023905j), (0.0070487+0.0159618j)],
     [(0.0192518+0.0065995j), (-0.0102574+0.0185191j), (0.0529324+0.0069156j), (-0.008215-0.018757j)],
     [(0.0066663-0.0079544j), (0.0050741-0.037705j), (-0.0055551+0.0418623j), (-0.0366754-0.0044268j)],
     [(-0.0112165+0.0101892j), (-0.0102478+0.0139717j), (0.0112151-0.0150099j), (-0.0065779-0.006311j)],
     [(-0.0008987+0.0063725j), (0.0071352+0.0405512j), (0.0092918-0.0109669j), (0.0298205-0.0146714j)],
     [(0.0103299+0.0096836j), (0.0266465-0.0057414j), (-0.0161812+0.0150185j), (0.0017339+0.0063038j)],
     [(0.0081408+0.0237519j), (0.0140675+0.0024725j), (-0.0083416-0.0048419j), (-0.0036676-0.0125504j)],
     [(0.0026888-0.0068622j), (0.0030326+0.0245484j), (0.0270028-0.0096288j), (0.0093036+0.0138886j)],
     [(0.007623-0.0416673j), (-0.0311181+0.0071092j), (0.0109046+0.0043206j), (0.0041077+0.0009129j)],
     [(-0.0026062-0.0116292j), (-0.0029129-0.0141037j), (-0.0001198-0.0070426j), (0.0292731-0.0318364j)],
     [(-0.0500674-0.0036759j), (-0.0381901-0.0012012j), (-0.0379068-0.012864j), (0.0050676+0.008372j)]],
)


def _check(found, golden) -> None:
    digest, projections = found
    assert digest == golden[0]
    np.testing.assert_allclose(np.asarray(projections), np.asarray(golden[1]), rtol=0, atol=1e-5)


@pytest.mark.parametrize("inline", [False, True], ids=["workers", "inline"])
def test_switches_off_in_the_config_decode_as_the_v2_receiver(tmp_path, inline):
    _check(fingerprint(OFF_OVERLAY, tmp_path, inline=inline), OLD)


@pytest.mark.parametrize("inline", [False, True], ids=["workers", "inline"])
def test_the_default_receiver_has_not_drifted(tmp_path, inline):
    _check(fingerprint(None, tmp_path, inline=inline), DEFAULT)


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        digest, projections = fingerprint(None, Path(tmp))
    print(repr(digest))
    print("[" + ",\n ".join(repr([complex(round(v.real, 7), round(v.imag, 7)) for v in p])
                            for p in projections) + "]")
