"""Reproducibility: the same seed must produce identical Monte Carlo results."""

from src.params import ParamStore
from src.wear_model import WearModel
from src.scheduler import default_policies
from src.simulate import SimConfig, monte_carlo


def _run(seed):
    model = WearModel(ParamStore.load())
    sim = SimConfig(n_devices=200, distribution="aging", p_defect=0.3, trials=40)
    out = monte_carlo(model, default_policies(), sim, seed=seed, verbose=False)
    return {name: o.brick_rate_per_1000_fleet.mean for name, o in out.items()}


def test_same_seed_same_result():
    a = _run(12345)
    b = _run(12345)
    assert a == b, f"non-reproducible: {a} != {b}"


def test_different_seed_changes_result():
    a = _run(1)
    b = _run(2)
    # Extremely unlikely to be identical across all policies if seeds truly differ.
    assert a != b
