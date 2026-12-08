"""SanDisk CMD56 health-block parser and its proxy mapping into the real gate.

The block below is SYNTHETIC -- built from sdmon's documented offsets, not captured from a
card. Replace/add a real dump once the Stage 1 hardware is wired.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from src.gate import DEFAULT_CONFIG, GateDecision, health_gate_evaluate, telemetry_from_dict
from src.health_score import HealthSignal, health_score

REPO = Path(__file__).resolve().parents[2]


def _load_parser():
    spec = importlib.util.spec_from_file_location(
        "sd_health_parse", REPO / "tools" / "sd_health_parse.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod   # dataclasses look their module up here
    spec.loader.exec_module(mod)
    return mod


P = _load_parser()


def _block(sig2=0x53, percent=7, product=b"SanDisk Industrial") -> bytes:
    b = bytearray(512)
    b[0], b[1] = 0x44, sig2
    b[2:8] = b"230415"
    b[8] = percent
    b[11] = 0x1F
    b[14] = 3
    b[24:27] = (70000).to_bytes(3, "big")
    b[49:49 + len(product)] = product
    return bytes(b)


def test_fields_at_sdmon_offsets():
    h = P.parse_sandisk(_block())
    assert h == P.SanDiskHealth("230415", 7, 0x1F, 3, 70000, "SanDisk Industrial")


def test_alternate_signature_accepted():
    assert P.parse_sandisk(_block(sig2=0x57)) is not None


@pytest.mark.parametrize("filler", [b"\x00" * 512, b"\xff" * 512])
def test_consumer_card_filler_rejected(filler):
    assert P.parse_sandisk(filler) is None


def test_short_block_raises():
    with pytest.raises(ValueError):
        P.parse_sandisk(b"\x44\x53")


@pytest.mark.parametrize("percent,expected", [
    (0, GateDecision.ADMIT),
    (79, GateDecision.ADMIT),
    (80, GateDecision.ESCALATE),     # lut_escalate_frac 0.8
    (150, GateDecision.ESCALATE),    # past rated life, clamped to 100/100
])
def test_proxy_drives_real_gate(percent, expected):
    t = P.to_telemetry(P.parse_sandisk(_block(percent=percent)))
    assert t["bbm_lut_used"] <= t["bbm_lut_capacity"] == 100
    assert health_gate_evaluate(telemetry_from_dict(t), DEFAULT_CONFIG, 0) == expected


def test_storage_life_signal_in_score():
    assert health_score({HealthSignal.STORAGE_LIFE_USED: 0.0}) == 1.0
    assert health_score({HealthSignal.STORAGE_LIFE_USED: 100.0}) == pytest.approx(0.30)
