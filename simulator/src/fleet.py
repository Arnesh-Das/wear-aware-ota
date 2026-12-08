"""A fleet: N devices sampled from a configurable health distribution.

The fleet's *health distribution* is the lever the rollout experiments sweep. We model
each device's latent wear as a P/E-cycle count drawn from a distribution whose mean is a
fraction of the rated endurance:

  * 'young'  -- mostly fresh devices (low mean wear),
  * 'aging'  -- mostly worn devices (high mean wear, a real fleet near refresh),
  * 'mixed'  -- broad spread across the wear range.

P/E cycles are drawn from a Beta distribution scaled to [0, max_wear_frac * rating],
which gives a bounded, shapeable spread (Beta is the natural choice for a bounded
fraction-of-life variable).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .device import Device, make_device
from .wear_model import WearModel


@dataclass(frozen=True)
class HealthDistribution:
    """Beta(a, b) over wear fraction, scaled to [0, max_wear_frac] of rated endurance."""

    name: str
    a: float
    b: float
    max_wear_frac: float  # upper bound as a fraction of pe_cycle_rating (can exceed 1.0)


# Named distributions used by the experiments. These are modelling choices, not
# measured constants, so they live in code (not the literature params) -- but they are
# swept in rollout_compare.py rather than relied on as a single truth.
DISTRIBUTIONS: dict[str, HealthDistribution] = {
    # mean wear ~ a/(a+b) * max_wear_frac
    "young": HealthDistribution("young", a=2.0, b=6.0, max_wear_frac=1.0),   # mean ~0.25 of rating
    "aging": HealthDistribution("aging", a=6.0, b=2.0, max_wear_frac=1.1),   # mean ~0.83 -> some past EOL
    "mixed": HealthDistribution("mixed", a=1.2, b=1.2, max_wear_frac=1.1),   # broad, slightly U/flat
}


def sample_fleet(
    n: int,
    distribution: str,
    model: WearModel,
    rng: np.random.Generator,
) -> list[Device]:
    """Sample ``n`` devices' P/E-cycle wear from the named distribution."""
    if distribution not in DISTRIBUTIONS:
        raise ValueError(
            f"unknown distribution '{distribution}' (have {list(DISTRIBUTIONS)})"
        )
    dist = DISTRIBUTIONS[distribution]
    fracs = rng.beta(dist.a, dist.b, size=n) * dist.max_wear_frac
    rating = model.pe_cycle_rating
    return [
        make_device(device_id=i, pe_cycles=float(frac * rating), model=model, rng=rng)
        for i, frac in enumerate(fracs)
    ]


def fleet_health_summary(devices: list[Device]) -> dict[str, float]:
    """Quick descriptive stats on a fleet's wear -- handy for logging/diagnostics."""
    w = np.array([d.health.normalized_wear for d in devices])
    return {
        "n": float(len(devices)),
        "mean_wear": float(w.mean()),
        "median_wear": float(np.median(w)),
        "p90_wear": float(np.percentile(w, 90)),
        "frac_past_eol": float((w >= 1.0).mean()),
    }
