"""Composite health score -- Python mirror of firmware/main/health_score.c.

DELIBERATELY SEPARATE FROM ``gate.py``. The gate is a bit-for-bit parity contract
validated by ``gate_test_vectors.json``; this score is *not* part of that contract and
must never be able to change a gate decision. It exists to rank devices for
health-ordered rollout and to threshold deferral.

Why noisy-OR and not a weighted sum
-----------------------------------
A weighted sum lets healthy signals mask a lethal one -- a device whose bad-block
reserve is nearly exhausted would still average out "fine" on good CPU/RAM/network
numbers. Brick avoidance therefore stays a hard veto in ``gate.py``; this score covers
only the *graded* signals (docs/parameters.md layers 2-3), and combines them so the
worst signal dominates::

    r_i = clip((x_i - nominal_i) / (limit_i - nominal_i), 0, 1)
    R   = 1 - PROD_i (1 - w_i * r_i)
    H   = 1 - R                                  # 1 = healthy, 0 = worst

``limit`` may be BELOW ``nominal`` for signals where lower is worse (application success
rate); the same expression handles both directions.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum


class HealthSignal(IntEnum):
    """Graded signals. Order is stable and mirrors ``health_signal_t`` in the firmware."""

    PROG_LATENCY = 0      # NAND tProg, microseconds
    OTA_DURATION = 1      # partition write duration, ms
    APP_SUCCESS_RATE = 2  # 0..1, lower is worse
    HEAP_FAILURES = 3     # failed allocations since boot
    BOOT_TIME = 4         # boot -> healthy checkpoint, ms
    TEMPERATURE = 5       # degrees C
    POWER_MA = 6          # average current draw, mA
    PACKET_LOSS = 7       # 0..1
    CPU_UTIL = 8          # 0..1
    RAM_UTIL = 9          # 0..1
    NET_LATENCY = 10      # ms
    STORAGE_LIFE_USED = 11  # storage self-reported life used, percent


@dataclass(frozen=True)
class SignalSpec:
    """Per-signal normalisation and weight. ``weight`` 0 disables the signal."""

    weight: float   # importance from docs/parameters.md
    nominal: float  # value at which risk is 0
    limit: float    # value at which risk saturates to 1 (may be < nominal)


# MUST equal HEALTH_SCORE_DEFAULT_SPECS in firmware/main/health_score.c.
# Very-High ~1.0, High ~0.7, Medium ~0.4, Low ~0.2.
DEFAULT_SPECS: dict[HealthSignal, SignalSpec] = {
    # Weight 0 = logged, not scored: host timing showed no wear at 200k cycles
    # (docs/wear_experiment.md run 3). Mirrors health_score.c.
    HealthSignal.PROG_LATENCY:     SignalSpec(0.00, 300.0, 1200.0),
    HealthSignal.OTA_DURATION:     SignalSpec(0.40, 8000.0, 30000.0),
    HealthSignal.APP_SUCCESS_RATE: SignalSpec(1.00, 1.0, 0.50),
    HealthSignal.HEAP_FAILURES:    SignalSpec(0.70, 0.0, 10.0),
    HealthSignal.BOOT_TIME:        SignalSpec(0.40, 1500.0, 8000.0),
    HealthSignal.TEMPERATURE:      SignalSpec(0.40, 45.0, 85.0),
    HealthSignal.POWER_MA:         SignalSpec(0.40, 120.0, 300.0),
    HealthSignal.PACKET_LOSS:      SignalSpec(0.40, 0.01, 0.30),
    HealthSignal.CPU_UTIL:         SignalSpec(0.25, 0.60, 0.95),
    HealthSignal.RAM_UTIL:         SignalSpec(0.25, 0.70, 0.95),
    HealthSignal.NET_LATENCY:      SignalSpec(0.20, 100.0, 1000.0),
    HealthSignal.STORAGE_LIFE_USED: SignalSpec(0.70, 0.0, 100.0),
}


def signal_risk(spec: SignalSpec, value: float) -> float:
    """Normalised risk for one signal: 0 = nominal or better, 1 = at/past the limit."""
    span = spec.limit - spec.nominal
    if span == 0.0:
        # Degenerate spec: anything at or beyond nominal counts as fully degraded.
        return 1.0 if value >= spec.nominal else 0.0
    r = (value - spec.nominal) / span  # works for both signal directions
    return min(1.0, max(0.0, r))


def health_score(
    observation: dict[HealthSignal, float],
    specs: dict[HealthSignal, SignalSpec] | None = None,
) -> float:
    """Composite health score ``H`` in [0, 1] (1 = healthy).

    Signals absent from ``observation`` are *skipped*, not treated as zero -- an
    unavailable sensor must never fake health. With no signals at all the result is 1.0:
    absence of evidence is not evidence of damage, and the hard vetoes in ``gate.py`` are
    what actually protect the device.
    """
    if specs is None:
        specs = DEFAULT_SPECS

    # Noisy-OR: accumulate the probability that NO signal indicates damage.
    survival = 1.0
    for sig, value in observation.items():
        spec = specs.get(sig)
        if spec is None or spec.weight <= 0.0:
            continue  # unknown or disabled -- contributes nothing
        survival *= 1.0 - spec.weight * signal_risk(spec, value)

    risk = 1.0 - survival
    h = 1.0 - risk
    return min(1.0, max(0.0, h))
