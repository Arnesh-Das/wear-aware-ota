"""The health gate -- Python mirror of firmware/main/health_gate.c.

THE GATE is the formal decision step that sits between signature-verification and
partition-write in the OTA state machine. Given a snapshot of flash-wear telemetry,
it returns ADMIT / DEFER / ESCALATE.

CRITICAL PARITY REQUIREMENT
---------------------------
This logic must be *bit-for-bit identical* to ``firmware/main/health_gate.c``.
Both implementations are validated against the shared ``gate_test_vectors.json``
at the repository root. If you change a rule here, you must change it there too,
and both parity checks (``tests/test_gate_parity.py`` here, the compiled self-test
in C) must still pass.

The rules (all thresholds live in GateConfig, never hardcode):

  ESCALATE  if  bbm_lut_used / bbm_lut_capacity >= cfg.lut_escalate_frac
                (near end of life -- do not write, flag for replacement)
            OR  defers_so_far >= cfg.max_defers and a DEFER condition holds
                (bounded deferral: a worn device cannot skip security patches forever)

  DEFER     if  ecc_correction_rate >= cfg.ecc_defer_threshold
            OR  pe_fail_count       >= cfg.pe_defer_threshold
                (elevated wear -- retry later)

  ADMIT     otherwise.

ESCALATE strictly dominates DEFER which strictly dominates ADMIT.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from enum import Enum


class GateDecision(str, Enum):
    """Matches gate_decision_t in the firmware. String values match the test vectors."""

    ADMIT = "GATE_ADMIT"
    DEFER = "GATE_DEFER"
    ESCALATE = "GATE_ESCALATE"


@dataclass(frozen=True)
class HealthTelemetry:
    """Mirror of ``health_telemetry_t`` (firmware/main/health_gate.h).

    This struct *shape* is one of the only two things shared across the firmware/
    simulator seam (the other is the gate test vectors).
    """

    ecc_correction_rate: float  # corrections per N reads, rolling
    bbm_lut_used: int           # entries used in the bad-block LUT
    bbm_lut_capacity: int       # total LUT entries (20 on the W25N01GV)
    pe_fail_count: int          # cumulative P-FAIL + E-FAIL events (from NVS on device)


@dataclass(frozen=True)
class GateConfig:
    """Mirror of ``gate_config_t``. All thresholds configurable; nothing hardcoded.

    Defaults here MUST equal ``default_config`` in gate_test_vectors.json and the
    defaults in firmware/main/health_gate.c.
    """

    lut_escalate_frac: float = 0.8   # escalate when LUT this full (fraction of capacity)
    ecc_defer_threshold: float = 0.02  # defer when rolling ECC correction rate >= this
    pe_defer_threshold: int = 50       # defer when cumulative P/E-FAIL count >= this
    max_defers: int = 3                # promote DEFER -> ESCALATE once this many defers reached


# Default singleton used when callers don't pass a config.
DEFAULT_CONFIG = GateConfig()


def _defer_condition(t: HealthTelemetry, cfg: GateConfig) -> bool:
    """True iff an elevated-wear DEFER trigger is met (before bounded-defer promotion)."""
    return (
        t.ecc_correction_rate >= cfg.ecc_defer_threshold
        or t.pe_fail_count >= cfg.pe_defer_threshold
    )


def _escalate_condition(t: HealthTelemetry, cfg: GateConfig) -> bool:
    """True iff the cliff-edge (bad-block-LUT) ESCALATE trigger is met.

    A zero (or negative) capacity is treated as 'LUT full' -> escalate. This guard
    matches the C side, which must never divide by zero on a malformed read.
    """
    if t.bbm_lut_capacity <= 0:
        return True
    return (t.bbm_lut_used / t.bbm_lut_capacity) >= cfg.lut_escalate_frac


def health_gate_evaluate(
    t: HealthTelemetry,
    cfg: GateConfig = DEFAULT_CONFIG,
    defers_so_far: int = 0,
) -> GateDecision:
    """Evaluate the gate. Pure function -- no side effects, deterministic.

    Args:
        t:             telemetry snapshot that produced this decision.
        cfg:           thresholds.
        defers_so_far: how many times this device has already been deferred. Used to
                       bound deferral: once it reaches ``cfg.max_defers``, an otherwise
                       DEFER decision is promoted to ESCALATE so a worn device cannot
                       silently skip security patches forever.

    Returns:
        GateDecision. ESCALATE dominates DEFER dominates ADMIT.
    """
    # 1. Cliff-edge: bad-block LUT near full -> hard stop.
    if _escalate_condition(t, cfg):
        return GateDecision.ESCALATE

    # 2. Elevated wear -> defer, unless we've already deferred too many times.
    if _defer_condition(t, cfg):
        if defers_so_far >= cfg.max_defers:
            return GateDecision.ESCALATE  # bounded-defer promotion
        return GateDecision.DEFER

    # 3. Healthy.
    return GateDecision.ADMIT


def config_from_dict(d: dict, base: GateConfig = DEFAULT_CONFIG) -> GateConfig:
    """Build a GateConfig from a partial dict, falling back to ``base`` for omitted keys.

    Used by the parity test to apply per-case config overrides from the vectors file.
    """
    merged = asdict(base)
    merged.update(d or {})
    return GateConfig(**merged)


def telemetry_from_dict(d: dict) -> HealthTelemetry:
    """Build a HealthTelemetry from a dict (test vectors / chip-log rows)."""
    return HealthTelemetry(
        ecc_correction_rate=float(d["ecc_correction_rate"]),
        bbm_lut_used=int(d["bbm_lut_used"]),
        bbm_lut_capacity=int(d["bbm_lut_capacity"]),
        pe_fail_count=int(d["pe_fail_count"]),
    )
