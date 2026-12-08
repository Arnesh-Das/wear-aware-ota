"""Guards for experiments/causal_worlds.py (the circularity check)."""

import numpy as np

from experiments.causal_worlds import WorldModel
from src.params import ParamStore
from src.wear_model import WearModel


def _states(model, n=200, seed=7):
    rng = np.random.default_rng(seed)
    return [model.sample_health_state(float(x) * model.pe_cycle_rating, rng)
            for x in np.linspace(0.0, 1.3, n)]


def test_world_a_is_the_unchanged_main_model():
    params = ParamStore.load()
    assert _states(WorldModel(params, "A")) == _states(WearModel(params))


def test_world_b_cause_follows_ecc_not_reported_reserve():
    states = _states(WorldModel(ParamStore.load(), "B"))
    order = np.argsort([s.ecc_correction_rate for s in states])
    cause = np.array([s.bbm_fullness for s in states])[order]
    assert np.all(np.diff(cause) >= -1e-12)          # monotone in ECC
    reported = np.array([s.bbm_lut_used / s.bbm_lut_capacity for s in states])
    assert not np.allclose(reported, np.array([s.bbm_fullness for s in states]), atol=0.05)


def test_world_c_cause_is_not_any_reported_signal():
    states = _states(WorldModel(ParamStore.load(), "C"))
    cause = np.array([s.bbm_fullness for s in states])
    reported = np.array([s.bbm_lut_used / s.bbm_lut_capacity for s in states])
    assert not np.allclose(cause, reported, atol=0.05)
