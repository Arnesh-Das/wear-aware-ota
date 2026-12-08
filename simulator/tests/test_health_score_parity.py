"""health_score.c and health_score.py must carry the same signal specs.

Also pins the decision that program latency is logged, not scored: host-side timing showed
no measurable wear at 200,000 cycles (docs/wear_experiment.md, run 3).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.health_score import DEFAULT_SPECS, HealthSignal

HEALTH_SCORE_C = Path(__file__).resolve().parents[2] / "firmware" / "main" / "health_score.c"

_SPEC_RE = re.compile(
    r"\[HS_([A-Z_]+)\]\s*=\s*\{\s*\.weight\s*=\s*([-\d.]+)f,\s*\.nominal\s*=\s*([-\d.]+)f,"
    r"\s*\.limit\s*=\s*([-\d.]+)f\s*\}"
)


def _c_specs() -> dict[str, tuple[float, float, float]]:
    text = HEALTH_SCORE_C.read_text(encoding="utf-8")
    return {m[1]: (float(m[2]), float(m[3]), float(m[4])) for m in _SPEC_RE.finditer(text)}


def test_every_signal_has_a_c_spec():
    assert set(_c_specs()) == {s.name for s in HealthSignal}


@pytest.mark.parametrize("sig", list(HealthSignal), ids=lambda s: s.name)
def test_specs_match(sig):
    w, nom, lim = _c_specs()[sig.name]
    py = DEFAULT_SPECS[sig]
    assert (py.weight, py.nominal, py.limit) == pytest.approx((w, nom, lim))


def test_prog_latency_is_log_only():
    assert DEFAULT_SPECS[HealthSignal.PROG_LATENCY].weight == 0.0
    assert _c_specs()["PROG_LATENCY"][0] == 0.0
