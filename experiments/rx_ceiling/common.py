"""Shared helpers: receiver config, offline decode, re-encode, the CPU/RF etiquette."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import time
from pathlib import Path

import numpy as np

for _var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

RF_DIR = Path(f"/run/user/{os.getuid()}")


@contextlib.contextmanager
def rf_shared_lock():
    """Hold the shared lotus RF lock; :func:`yield_to_rf` gives it up while a transmit run waits."""

    handle = open(RF_DIR / "lotus_rf.lock", "a") if RF_DIR.exists() else None
    if handle is not None:
        fcntl.flock(handle, fcntl.LOCK_SH)
    try:
        yield handle
    finally:
        if handle is not None:
            handle.close()


def yield_to_rf(handle) -> None:
    """Between small batches: if a transmit run wants the lock, release it until it is done."""

    wanted = RF_DIR / "lotus_rf_wanted"
    if handle is None or not wanted.exists():
        return
    fcntl.flock(handle, fcntl.LOCK_UN)
    print("lotus_rf_wanted: paused", flush=True)
    while wanted.exists():
        time.sleep(2.0)
    fcntl.flock(handle, fcntl.LOCK_SH)


def resolve(overlays: list[str], mcs: int):
    """Resolved options (profile + burst config) as node_app/tx_app build them."""

    from ofdm_message_link import options
    from ofdm_message_link.link import build_burst_config

    parser = argparse.ArgumentParser()
    options.add_common_arguments(parser)
    options.add_aggregation_arguments(parser)
    argv = ["--transport", "uhd", "--mcs-index", str(mcs)]
    for overlay in overlays:
        argv += ["--overlay", overlay]
    resolved = options.resolve(parser.parse_args(argv))
    return resolved.profile.config, build_burst_config(resolved.profile.config)


def decode_all(x: np.ndarray, cfg, chunk: int = 8192):
    """Every burst the repo's own streaming receiver decodes from ``x`` (inline, no workers)."""

    from ofdm_message_link.link import build_burst_config, select_frame_decoder
    from ofdm_link.phy.streaming import StreamingBurstDecoder

    sel = select_frame_decoder(cfg)
    dec = StreamingBurstDecoder(
        build_burst_config(cfg), frame_decoder=sel.frame_decoder, symbol_demapper=sel.symbol_demapper
    )
    out = []
    for i in range(0, x.size, chunk):
        out.extend(dec.feed(x[i : i + chunk]))
    return out


def reencode(burst, burst_config) -> np.ndarray:
    """The exact transmitted waveform (no guards, encoder scale) of a decoded v5 burst."""

    from ofdm_link.phy.burst_v5 import encode_burst_v5
    from ofdm_link.phy.mcs_table import mcs_entry

    enc = encode_burst_v5(
        burst.body, mcs_entry(burst.mcs_index), burst_config, scrambler_seed=burst.scrambler_seed
    )
    return np.asarray(enc.samples, dtype=np.complex64)


def load_int16_iq(path: Path) -> np.ndarray:
    iq = np.load(path)
    return ((iq[:, 0].astype(np.float32) + 1j * iq[:, 1].astype(np.float32)) / 32767.0).astype(np.complex64)
