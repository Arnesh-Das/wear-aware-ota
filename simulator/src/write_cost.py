"""Update write cost: storage utilization -> write amplification -> scaled brick risk.

Why this exists
---------------
The wear model gives the probability that ONE ordinary update write fails fatally, as a
function of bad-block-table fullness. It treats every update as costing the same wear. On a
real device with a Flash Translation Layer (Dhara on the ESP32 + W25N01GV, or the SD card's
controller) that is too simple: flash cannot be overwritten in place, so the FTL must
garbage-collect, copying still-valid pages before it can erase a block. The fuller the
storage, the more copying per host write. That multiplier is write amplification (WA).

Model (every constant here is an ASSUMPTION, printed by experiments/write_cost.py)
--------------------------------------------------------------------------------
  WA(u)       = max(1, 1 / (2 * (1 - u)))
                Greedy-GC approximation under uniform random writes (Desnoyers, ACM TOS
                2014; Hu et al., SYSTOR 2009). u = fraction of physical flash holding valid
                data. A shape, not a precise prediction for any specific FTL.
  cost_factor = (image_blocks / ref_image_blocks) * WA(u)
                The existing brick curves describe a reference-sized write at WA = 1.
  p_scaled    = 1 - (1 - p) ** cost_factor
                A write costing k reference writes = k independent chances to hit a fatal
                unremappable bad block. Returns p EXACTLY when cost_factor == 1.

Off by default (SimConfig.write_cost is None), so every existing result is unchanged.
The gate, gate.py and gate_test_vectors.json are untouched: this changes the world the gate
is tested in, not the gate.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

# Utilization is capped below 1: at u = 1 the approximation diverges, and a real FTL
# always keeps some over-provisioned space.
U_CAP = 0.98


@dataclass(frozen=True)
class WriteCostConfig:
    """Assumed update size and fleet storage-utilization distribution."""

    image_blocks: float = 12.0       # W25N01GV block = 128 KB, so 12 blocks ~ 1.5 MB image
    ref_image_blocks: float = 12.0   # write size the calibrated brick curves represent
    util_a: float = 5.0              # Beta(a, b) over utilization; mean a/(a+b) * util_max
    util_b: float = 2.0
    util_max: float = 0.97


def write_amplification(u: float) -> float:
    """WA for utilization u (clamped to [0, U_CAP]); never below 1."""
    u = min(max(float(u), 0.0), U_CAP)
    return max(1.0, 1.0 / (2.0 * (1.0 - u)))


def cost_factor(u: float, cfg: WriteCostConfig) -> float:
    """How many reference-sized writes this update costs on a device at utilization u."""
    return (cfg.image_blocks / cfg.ref_image_blocks) * write_amplification(u)


def scale_failure_probability(p: float, factor: float) -> float:
    """P(at least one fatal failure) over `factor` reference writes. Exact identity at 1."""
    if factor == 1.0:
        return p
    p = min(max(float(p), 0.0), 1.0)
    return float(1.0 - (1.0 - p) ** max(float(factor), 0.0))


def sample_utilizations(n: int, cfg: WriteCostConfig, rng: np.random.Generator) -> np.ndarray:
    """Per-device storage utilization from the configured Beta distribution."""
    return rng.beta(cfg.util_a, cfg.util_b, size=n) * cfg.util_max
