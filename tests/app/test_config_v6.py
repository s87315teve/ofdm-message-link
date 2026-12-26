"""The configuration keys of the new air format, from the file to the parts that use them."""

from __future__ import annotations

import pytest

from ofdm_link.config import ConfigError
from ofdm_link.runtime.factory import build_burst_config
from ofdm_message_link import node_app, node_options
from ofdm_message_link.la.control_mode import ControlModeSettings
from ofdm_message_link.link import load_link_config

NEW_FORMAT = "configs/profiles/new_format_tx.yaml"


@pytest.fixture
def load(tmp_path):
    def loaded(text: str, *before: str):
        path = tmp_path / "more.yaml"
        path.write_text(text)
        return load_link_config("configs/default.yaml", [*before, str(path)])

    return loaded


def test_the_defaults_listen_for_everything_and_send_nothing_new(load) -> None:
    config = load("{}")
    assert config.phy.v6.long_rx and not config.phy.v6.enabled_tx
    v6 = build_burst_config(config).v6
    assert (v6.long_rx, v6.midamble_symbols, v6.midamble_symbols_long) == (True, 64, 32)
    assert (config.la.robust_mcs, config.la.robust_mcs_long) == (8, 20)
    # The selector's own defaults are the configuration's.
    assert ControlModeSettings(**vars(config.la.control)) == ControlModeSettings()


def test_every_key_arrives(load) -> None:
    config = load(
        "phy: {v6: {long_rx: false, midamble_symbols_long: 128}}\n"
        "la: {robust_mcs_long: 22, control: {mode: long, enter_snr_db: 1, exit_snr_db: 4.5,"
        " silent_s: 0.8, exit_hold_s: 2}}\n",
        NEW_FORMAT,
    )
    v6 = build_burst_config(config).v6
    assert (v6.long_rx, v6.midamble_symbols, v6.midamble_symbols_long) == (False, 64, 128)
    assert config.la.robust_mcs_long == 22
    assert ControlModeSettings(**vars(config.la.control)) == ControlModeSettings(
        "long", 1.0, 4.5, 0.8, 2.0)


@pytest.mark.parametrize(("text", "message"), [
    ("phy: {v6: {midamble_symbols_long: 48}}", "midamble_symbols_long must be one of"),
    ("la: {robust_mcs_long: 24}", "MCS 20-23"),
    ("la: {control: {mode: far}}", "la.control.mode"),
    ("la: {control: {enter_snr_db: 7}}", "exit_snr_db must not be below"),
    ("la: {control: {silent_s: 0}}", "silent_s must be positive"),
    ("la: {control: {quiet_s: 1}}", "quiet_s"),
])
def test_wrong_values_are_named(load, text, message) -> None:
    with pytest.raises(ConfigError, match=message):
        load(text)


def _spec(*argv: str, overlays=(NEW_FORMAT,)):
    words = [w for o in (node_options.DEFAULT_NODE_OVERLAY, *overlays) for w in ("--overlay", o)]
    args = node_options.parse_args(["--node-id", "1", "--headless", *words, *argv])
    setup = node_options.resolve_node(args)
    return node_app.build_spec(args, setup), setup.warnings


def test_a_node_that_sends_the_new_format_takes_its_control_rates_from_la() -> None:
    spec, warnings = _spec("--control-mcs-index", "8")
    assert (spec.control_mcs_index, spec.robust_mcs_long, spec.control_mode.mode) == (
        24, 20, "auto")
    assert any("--control-mcs-index 8 is not used" in line for line in warnings)
    assert not any("control-mcs-index" in line for line in _spec()[1])
    old, _ = _spec("--control-mcs-index", "9", overlays=())
    assert old.control_mcs_index == 9 and not old.v6_tx


def test_the_control_settings_reach_the_node(tmp_path) -> None:
    path = tmp_path / "far.yaml"
    path.write_text("la: {robust_mcs_long: 22, control: {mode: long, enter_snr_db: 1,"
                    " exit_snr_db: 4.5, silent_s: 0.8, exit_hold_s: 2}}\n")
    spec, _ = _spec(overlays=(NEW_FORMAT, str(path)))
    assert spec.robust_mcs_long == 22
    assert spec.control_mode == ControlModeSettings("long", 1.0, 4.5, 0.8, 2.0)


def test_a_sender_that_does_not_listen_for_the_long_opening_is_warned(tmp_path) -> None:
    path = tmp_path / "deaf.yaml"
    path.write_text("phy: {v6: {long_rx: false}}\n")
    for overlays, warned in (((NEW_FORMAT, str(path)), True), ((NEW_FORMAT,), False),
                             ((str(path),), False)):
        warnings = _spec(overlays=overlays)[1]
        assert any("la.control.mode: normal" in line for line in warnings) is warned
