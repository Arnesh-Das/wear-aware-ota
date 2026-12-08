"""Rollout scheduling policies.

Each policy implements the same interface::

    select_order(fleet, rng) -> list[device_id]

returning the order in which devices receive the update. The simulator rolls the
update out in this order and can stop early once a latent defect is detected, so the
*ordering* directly determines how many devices get a bad image before the rollout is
halted -- which is the whole point of the health-ordered policy.

Policies:
  * random_policy            -- baseline; current industry default (shuffle).
  * percentage_staged_policy -- baseline; what platforms do now (staged waves; within a
                                wave the order is random). Modeled as: random order, but
                                grouped into waves so detection can halt at a wave boundary.
  * age_ordered_policy       -- STRONGER baseline (RQ3); rank by estimated P/E-cycle AGE,
                                which a fleet controller can track host-side (counting
                                pushed writes) without any chip telemetry. Given its best
                                case here: exact age. Health-ordering must beat this to
                                justify collecting telemetry at all.
  * health_ordered_policy    -- OURS; rank by REPORTED TELEMETRY health (BBM-LUT fullness
                                primary -- the causal cliff-edge signal -- tie-broken by
                                ECC rate, then P/E-fail count). Healthiest first, so a
                                defective image is detected among devices that fail
                                recoverably, halting the rollout before the vulnerable
                                (near-full-LUT) devices are reached.
"""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable

import numpy as np

from .device import Device

# A policy maps (fleet, rng) -> ordered list of device ids.
Policy = Callable[[list[Device], np.random.Generator], list[int]]


def random_policy(fleet: list[Device], rng: np.random.Generator) -> list[int]:
    """Baseline: fully random rollout order."""
    ids = [d.device_id for d in fleet]
    rng.shuffle(ids)
    return ids


def health_score(d: Device) -> tuple[float, float, int]:
    """Telemetry-derived health score (larger = worse).

    Uses ONLY quantities the device actually reports (the gate's telemetry struct), not
    the latent state: primary = BBM-LUT fullness (the causal cliff-edge signal),
    tie-broken by ECC correction rate, then P/E-fail count. The distinction from
    age_ordered_policy is exactly telemetry-vs-age: this score observes the causal
    variable (with quantization), age only predicts its mean.
    """
    h = d.health
    bbm_frac = h.bbm_lut_used / max(h.bbm_lut_capacity, 1)
    return (bbm_frac, h.ecc_correction_rate, h.pe_fail_count)


def health_ordered_policy(fleet: list[Device], rng: np.random.Generator) -> list[int]:
    """OURS: healthiest first, by reported telemetry (see health_score).

    Ties are broken deterministically by device_id so the order is reproducible.
    """
    order = sorted(fleet, key=lambda d: (*health_score(d), d.device_id))
    return [d.device_id for d in order]


def age_ordered_policy(fleet: list[Device], rng: np.random.Generator) -> list[int]:
    """Stronger baseline (RQ3): youngest first, by estimated P/E-cycle age.

    A fleet controller can estimate device age host-side by counting the writes it has
    pushed -- zero telemetry cost. We give this baseline its best case (exact age): if
    telemetry-based health-ordering still beats *perfect* age knowledge, the case for
    collecting wear telemetry is made a fortiori.
    """
    order = sorted(fleet, key=lambda d: (d.health.pe_cycles, d.device_id))
    return [d.device_id for d in order]


@dataclass(frozen=True)
class StagedConfig:
    """Wave structure for the percentage-staged baseline."""

    wave_fractions: tuple[float, ...] = (0.01, 0.05, 0.20, 0.74)  # canary -> full


def make_percentage_staged_policy(cfg: StagedConfig = StagedConfig()) -> Policy:
    """Baseline: percentage-staged rollout. Random *within* the fleet, but the simulator
    treats the returned order as a sequence of waves (see wave_boundaries)."""

    def policy(fleet: list[Device], rng: np.random.Generator) -> list[int]:
        ids = [d.device_id for d in fleet]
        rng.shuffle(ids)
        return ids

    return policy


def wave_boundaries(n: int, cfg: StagedConfig = StagedConfig()) -> list[int]:
    """Cumulative device-count boundaries for the staged baseline's waves.

    Returns the index *after* each wave, e.g. for n=100 and default fractions ->
    [1, 6, 26, 100]. The simulator can only halt a defective rollout at these
    boundaries (you cannot un-ship a wave mid-flight), which is what makes staged
    rollout strictly weaker than health-ordering for protecting worn devices.
    """
    bounds: list[int] = []
    acc = 0.0
    cum = 0
    for frac in cfg.wave_fractions:
        acc += frac
        cum = int(round(acc * n))
        bounds.append(min(cum, n))
    if not bounds or bounds[-1] != n:
        bounds.append(n)
    # de-duplicate while preserving order
    seen: set[int] = set()
    out: list[int] = []
    for b in bounds:
        if b not in seen:
            seen.add(b)
            out.append(b)
    return out


# Registry used by the experiments. The staged policy is paired with its wave structure.
def default_policies() -> dict[str, Policy]:
    return {
        "random": random_policy,
        "percentage_staged": make_percentage_staged_policy(),
        "age_ordered": age_ordered_policy,
        "health_ordered": health_ordered_policy,
    }
