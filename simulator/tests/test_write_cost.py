"""Write-cost model: formula checks, and proof that it cannot disturb existing results."""

from __future__ import annotations

import pytest

from src.params import ParamStore
from src.scheduler import health_ordered_policy, random_policy
from src.simulate import SimConfig, monte_carlo
from src.wear_model import WearModel
from src.write_cost import (
    U_CAP,
    WriteCostConfig,
    cost_factor,
    scale_failure_probability,
    write_amplification,
)


@pytest.mark.parametrize("u,wa", [(0.0, 1.0), (0.3, 1.0), (0.5, 1.0), (0.75, 2.0), (0.9, 5.0), (0.95, 10.0)])
def test_write_amplification_table(u, wa):
    assert write_amplification(u) == pytest.approx(wa)


def test_write_amplification_capped_not_infinite():
    assert write_amplification(1.0) == pytest.approx(1.0 / (2.0 * (1.0 - U_CAP)))


def test_cost_factor_scales_with_image_size():
    cfg = WriteCostConfig(image_blocks=24.0, ref_image_blocks=12.0)
    assert cost_factor(0.75, cfg) == pytest.approx(4.0)


def test_scale_identity_is_exact():
    p = 0.123456789
    assert scale_failure_probability(p, 1.0) is p


@pytest.mark.parametrize("p,k", [(0.01, 2.0), (0.2, 5.0), (0.5, 0.5)])
def test_scale_matches_independent_attempts(p, k):
    assert scale_failure_probability(p, k) == pytest.approx(1.0 - (1.0 - p) ** k)


def test_scale_is_monotone_and_bounded():
    vals = [scale_failure_probability(0.1, k) for k in (1.0, 2.0, 5.0, 50.0)]
    assert vals == sorted(vals)
    assert 0.0 <= vals[-1] <= 1.0


def test_unit_cost_reproduces_original_model_exactly():
    """Enabled but with every factor == 1 must equal disabled, draw for draw."""
    model = WearModel(ParamStore.load())
    policies = {"random": random_policy, "health_ordered": health_ordered_policy}
    base = SimConfig(n_devices=150, distribution="aging", p_defect=1.0, trials=4)
    unit = SimConfig(n_devices=150, distribution="aging", p_defect=1.0, trials=4,
                     write_cost=WriteCostConfig(util_max=0.5))   # WA clamps to 1 everywhere
    a = monte_carlo(model, policies, base, seed=7, verbose=False)
    b = monte_carlo(model, policies, unit, seed=7, verbose=False)
    for name in policies:
        assert a[name].raw == b[name].raw
