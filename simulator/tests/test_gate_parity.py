"""Gate parity: the Python gate must match the shared gate_test_vectors.json exactly.

This is the contract that keeps simulator/src/gate.py and firmware/main/health_gate.c
in lockstep. The firmware ships a compiled-in self-test over the *same* JSON; if either
side drifts, one of the two parity checks fails. The fleet results are only meaningful if
the simulated devices use the same gate the hardware does.
"""

import json
from pathlib import Path

import pytest

from src.gate import (
    GateDecision,
    config_from_dict,
    health_gate_evaluate,
    telemetry_from_dict,
    DEFAULT_CONFIG,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
VECTORS = REPO_ROOT / "gate_test_vectors.json"


def _load():
    with open(VECTORS, encoding="utf-8") as fh:
        return json.load(fh)


def test_vectors_file_exists():
    assert VECTORS.exists(), f"shared vectors file missing: {VECTORS}"


def test_default_config_matches_vectors():
    """The Python gate defaults must equal the vectors' default_config (and the C defaults)."""
    doc = _load()
    dc = doc["default_config"]
    assert DEFAULT_CONFIG.lut_escalate_frac == dc["lut_escalate_frac"]
    assert DEFAULT_CONFIG.ecc_defer_threshold == dc["ecc_defer_threshold"]
    assert DEFAULT_CONFIG.pe_defer_threshold == dc["pe_defer_threshold"]
    assert DEFAULT_CONFIG.max_defers == dc["max_defers"]


def _cases():
    doc = _load()
    base = config_from_dict(doc["default_config"])
    for case in doc["cases"]:
        yield case["name"], case, base


@pytest.mark.parametrize("name,case,base", list(_cases()), ids=lambda v: v if isinstance(v, str) else "")
def test_gate_matches_vector(name, case, base):
    cfg = config_from_dict(case.get("config", {}), base=base)
    telem = telemetry_from_dict(case["telemetry"])
    decision = health_gate_evaluate(telem, cfg, defers_so_far=case.get("defers_so_far", 0))
    expected = GateDecision(case["expected"])
    assert decision == expected, (
        f"case '{name}': expected {expected.value}, got {decision.value}"
    )
