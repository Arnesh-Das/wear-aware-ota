"""Shared helpers for the experiments: multi-seed runs, CIs, labels, preamble.

Every experiment that reports a comparison runs it under MULTIPLE master seeds and
reports mean + 95% CI over the per-seed means (t-interval, via simulate.summarize).
Every experiment prints the assumptions report and the seeds it used, so results are
reproducible and every non-sourced number is visible at run time.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from src.gate import GateDecision, health_gate_evaluate
from src.params import ParamStore, format_assumptions_report
from src.simulate import MetricSummary, SimConfig, mask_telemetry, monte_carlo, summarize
from src.wear_model import WearModel

# Master seeds for multi-seed comparisons (5 independent replicates).
SEEDS: tuple[int, ...] = (20260625, 20260626, 20260627, 20260628, 20260629)

# Ground-truth vulnerability threshold shared by the classification-style experiments:
# a device is "vulnerable" if a defective image would brick it with probability >= this.
VULN_THRESHOLD = 0.5


def preamble(name: str, seeds: tuple[int, ...] = SEEDS) -> tuple[ParamStore, WearModel]:
    """Load params, print the assumptions report + seeds, return (params, model)."""
    params = ParamStore.load()
    print(format_assumptions_report(params))
    print(f"\n[{name}] seeds={list(seeds)}")
    return params, WearModel(params)


def vulnerable_labels(model: WearModel, devices, threshold: float = VULN_THRESHOLD) -> np.ndarray:
    """Boolean mask: would a defective image brick this device (if admitted)?"""
    return np.array([
        model.p_write_failure(d.health, defect_present=True) >= threshold
        for d in devices
    ])


def protective_mask(model: WearModel, devices, active_signals, cfg) -> np.ndarray:
    """Boolean mask: did the gate PROTECT (DEFER/ESCALATE, not ADMIT) each device, using
    only the given telemetry subset? The shared classification primitive for the ablation,
    per-signal, and information-value experiments."""
    active = set(active_signals)
    return np.array([
        health_gate_evaluate(mask_telemetry(d.emit_telemetry(model), active), cfg, 0)
        is not GateDecision.ADMIT
        for d in devices
    ])


def per_seed_metric(
    model: WearModel,
    policies: dict,
    sim: SimConfig,
    seeds: tuple[int, ...] = SEEDS,
    metric=lambda o: o.brick_rate_per_1000_fleet.mean,
) -> dict[str, list[float]]:
    """Run monte_carlo once per master seed; return per-seed metric values per policy."""
    out: dict[str, list[float]] = {name: [] for name in policies}
    for seed in seeds:
        res = monte_carlo(model, policies, sim, seed=seed, verbose=False)
        for name, o in res.items():
            out[name].append(metric(o))
    return out


def seed_ci(values: list[float]) -> MetricSummary:
    """Mean + 95% t-CI over per-seed values."""
    return summarize(values)


def sim_variant(sim: SimConfig, **overrides) -> SimConfig:
    """A SimConfig with some fields replaced (dataclasses.replace convenience)."""
    return replace(sim, **overrides)
