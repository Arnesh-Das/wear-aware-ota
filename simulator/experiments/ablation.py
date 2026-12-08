"""Ablation study: minimal-sufficient telemetry ("one signal is enough").

Two complementary analyses, both swept over telemetry subsets:

  (A) Protective classification (policy-independent).
      Over a large sampled population, label each device "vulnerable" if a defective
      image would brick it with probability >= ``vuln_threshold``. For each telemetry
      subset, the gate either protects (DEFER/ESCALATE) or admits each device. We report:
        * protective recall   = P(gate protects | vulnerable)         <- want high
        * over-block rate      = P(gate protects | NOT vulnerable)     <- cost, want low
      This isolates the *signal's* discriminative power from any rollout ordering.

  (B) End-to-end brick rate (operational consequence).
      Run the full Monte Carlo with each telemetry subset (policy held fixed at the
      industry-default 'random', to attribute the change to the gate, not ordering) and
      report bricks per 1000 fleet devices with 95% CIs.

The headline: dropping the BBM-LUT signal collapses protective recall and spikes the
brick rate, while BBM *alone* recovers most of the full-telemetry protection -- i.e. the
bad-block-LUT cliff-edge signal is the minimal sufficient telemetry.

Run:  python -m experiments.ablation
"""

from __future__ import annotations

import numpy as np

from src.params import ParamStore, format_assumptions_report
from src.wear_model import WearModel
from src.scheduler import random_policy
from src.simulate import SimConfig, monte_carlo, operational_gate_config
from src.fleet import sample_fleet
from src.reporting import print_table, write_csv
from experiments._common import VULN_THRESHOLD, protective_mask, vulnerable_labels

SEED = 20260625

# Telemetry subsets to evaluate. Order: full, leave-one-out, single-signal, none.
SUBSETS: dict[str, tuple[str, ...]] = {
    "full {ecc,bbm,pe}": ("ecc", "bbm", "pe"),
    "drop ecc": ("bbm", "pe"),
    "drop bbm": ("ecc", "pe"),
    "drop pe": ("ecc", "bbm"),
    "only bbm": ("bbm",),
    "only ecc": ("ecc",),
    "only pe": ("pe",),
    "none (no gate)": (),
}


def protective_classification(
    model: WearModel,
    n_pop: int = 20000,
    distribution: str = "aging",
    seed: int = SEED,
) -> list[list]:
    """Analysis (A): per-subset protective recall and over-block rate."""
    rng = np.random.default_rng(seed)
    cfg = operational_gate_config()
    pop = sample_fleet(n_pop, distribution, model, rng)

    # Ground truth: would a defective image brick this device (if admitted)?
    vulnerable = vulnerable_labels(model, pop)
    n_vuln = int(vulnerable.sum())
    n_safe = int((~vulnerable).sum())

    rows: list[list] = []
    for label, signals in SUBSETS.items():
        protected = protective_mask(model, pop, signals, cfg)
        recall = float(protected[vulnerable].mean()) if n_vuln else 0.0
        overblock = float(protected[~vulnerable].mean()) if n_safe else 0.0
        rows.append([
            label, len(signals),
            f"{recall:.3f}", f"{overblock:.3f}",
            f"{recall - overblock:.3f}",   # crude "informedness"-style margin
        ])
    return rows, n_vuln, n_safe


def end_to_end_brickrate(model: WearModel, seed: int = SEED) -> list[list]:
    """Analysis (B): per-subset end-to-end brick rate under the 'random' policy."""
    rows: list[list] = []
    policies = {"random": random_policy}
    for label, signals in SUBSETS.items():
        sim = SimConfig(
            n_devices=1000, distribution="aging", p_defect=0.3,
            trials=300, active_signals=signals,
            gate_cfg=operational_gate_config(),
        )
        out = monte_carlo(model, policies, sim, seed=seed, verbose=False)["random"]
        br = out.brick_rate_per_1000_fleet
        avg_block = np.mean([r.escalated + r.deferred for r in out.raw])
        rows.append([
            label, len(signals),
            f"{br.mean:.3f}", f"[{br.ci_low:.3f}, {br.ci_high:.3f}]",
            f"{avg_block:.0f}",
        ])
    return rows


def main() -> None:
    params = ParamStore.load()
    print(format_assumptions_report(params))
    model = WearModel(params)
    print(f"\n[ablation] seed={SEED}  vuln_threshold={VULN_THRESHOLD}")

    rows_a, n_vuln, n_safe = protective_classification(model)
    print(f"\n[A] Protective classification  (population: {n_vuln} vulnerable, {n_safe} safe)")
    headers_a = ["telemetry subset", "cost", "recall", "over-block", "margin"]
    print_table("Table A: protective recall vs telemetry subset", headers_a, rows_a)
    write_csv("ablation_protective_classification.csv", headers_a, rows_a)

    rows_b = end_to_end_brickrate(model)
    headers_b = ["telemetry subset", "cost", "brick/1000", "95% CI", "avg blocked"]
    print_table("Table B: end-to-end brick rate vs telemetry subset (policy=random)",
                headers_b, rows_b)
    write_csv("ablation_brickrate.csv", headers_b, rows_b)

    print("\n[ablation] wrote results/ablation_protective_classification.csv, "
          "results/ablation_brickrate.csv")
    print("[ablation] Read: 'only bbm' should retain most protection (recall high, "
          "brick rate low); 'drop bbm' should be the worst leave-one-out.")


if __name__ == "__main__":
    main()
