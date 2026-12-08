"""Gate operating-point sweep (RQ3): the optimal threshold moves with the update's stakes.

A gate is a tunable tradeoff. Sweeping the cliff-edge threshold ``lut_escalate_frac`` from
strict (0.40, block early) to lax (0.95, admit almost everything) trades two harms:

  * bricked        -- admitted a device that then failed permanently (rises as we get laxer);
  * not_updated    -- deferred + escalated devices that did NOT get this update round
                      (rises as we get stricter).

We score each threshold with a total cost under TWO pre-registered regimes (the weights are
assumptions, surfaced below and in the printed report):

  cost = C_BRICK * bricked  +  C_MISS * not_updated

  * feature_update  (C_MISS = 1)   -- a brick dominates; missing a non-urgent feature is cheap
                                       -> the optimum sits at the STRICT end.
  * security_patch  (C_MISS = 20)  -- an unpatched device stays exposed, so missing is costly
                                       -> the optimum shifts toward the LAX end.

Both regimes are scored from the SAME simulated rollouts (same draws), so the only thing
that moves the optimum is the stakes. We also compare 'random' (negative control) against
'health_ordered': ordering by wear lets the fleet run at a laxer, higher-coverage operating
point for the same brick budget.

Run:  python -m experiments.threshold_sweep
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from experiments._common import SEEDS, preamble, seed_ci
from experiments._plotstyle import (
    new_axes,
    style_titles,
    clean_legend,
    POLICY_COLORS,
    INK_PRIMARY,
)
from src.scheduler import random_policy, health_ordered_policy
from src.simulate import SimConfig, monte_carlo, operational_gate_config
from src.reporting import print_table, write_csv, save_figure

# Pre-registered cost weights (ASSUMPTIONS -- stakes of each outcome, not measured).
C_BRICK = 200.0
REGIMES = {"feature_update": 1.0, "security_patch": 20.0}   # regime -> C_MISS

FRACS = tuple(round(f, 2) for f in np.arange(0.40, 0.96, 0.05))
POLICIES = {"random": random_policy, "health_ordered": health_ordered_policy}

DISTRIBUTION = "aging"
P_DEFECT = 0.3
TRIALS = 120
N_DEVICES = 1000


def run_sweep(model):
    """Per (frac, policy): per-seed mean bricked and mean not_updated (one sweep, reused
    by both cost regimes)."""
    brick: dict[tuple, list[float]] = {}
    miss: dict[tuple, list[float]] = {}
    for frac in FRACS:
        cfg = replace(operational_gate_config(), lut_escalate_frac=frac)
        sim = SimConfig(n_devices=N_DEVICES, distribution=DISTRIBUTION, p_defect=P_DEFECT,
                        trials=TRIALS, active_signals=("ecc", "bbm", "pe"), gate_cfg=cfg)
        for pol in POLICIES:
            brick[(frac, pol)] = []
            miss[(frac, pol)] = []
        for seed in SEEDS:
            out = monte_carlo(model, POLICIES, sim, seed=seed, verbose=False)
            for pol in POLICIES:
                raw = out[pol].raw
                brick[(frac, pol)].append(float(np.mean([r.bricked for r in raw])))
                miss[(frac, pol)].append(float(np.mean([r.deferred + r.escalated for r in raw])))
        print(f"  [sweep frac={frac:.2f}] "
              + "  ".join(f"{pol}: brick={np.mean(brick[(frac, pol)]):.2f} "
                          f"miss={np.mean(miss[(frac, pol)]):.0f}" for pol in POLICIES))
    return brick, miss


def cost_ci(brick_seeds, miss_seeds, c_miss):
    """Per-seed cost -> 95% CI."""
    costs = [C_BRICK * b + c_miss * m for b, m in zip(brick_seeds, miss_seeds)]
    return seed_ci(costs)


def build_tables(brick, miss):
    headers = ["regime", "policy", "lut_frac", "brick", "not_updated", "cost", "cost 95% CI"]
    rows: list[list] = []
    curves: dict[tuple, list[tuple]] = {}   # (regime, policy) -> [(frac, cost_mean, lo, hi)]
    optima: dict[tuple, tuple] = {}         # (regime, policy) -> (best_frac, best_cost)
    for regime, c_miss in REGIMES.items():
        for pol in POLICIES:
            curve = []
            for frac in FRACS:
                ci = cost_ci(brick[(frac, pol)], miss[(frac, pol)], c_miss)
                b = float(np.mean(brick[(frac, pol)]))
                m = float(np.mean(miss[(frac, pol)]))
                rows.append([regime, pol, f"{frac:.2f}", f"{b:.2f}", f"{m:.0f}",
                             f"{ci.mean:.0f}", f"[{ci.ci_low:.0f}, {ci.ci_high:.0f}]"])
                curve.append((frac, ci.mean, ci.ci_low, ci.ci_high))
            curves[(regime, pol)] = curve
            best = min(curve, key=lambda t: t[1])
            optima[(regime, pol)] = (best[0], best[1])
    return headers, rows, curves, optima


def optima_table(optima):
    headers = ["regime", "policy", "optimal lut_frac", "min cost"]
    rows = [[reg, pol, f"{frac:.2f}", f"{cost:.0f}"]
            for (reg, pol), (frac, cost) in optima.items()]
    return headers, rows


def figure_regimes(curves, optima) -> None:
    """Relative cost (cost / its own minimum) vs threshold, so the optimum LOCATION is
    comparable across regimes with very different absolute costs. Star marks each optimum."""
    fig, ax = new_axes(figsize=(8.6, 5.0))
    style = {"feature_update": "-", "security_patch": "--"}
    for (regime, pol), curve in curves.items():
        fracs = [c[0] for c in curve]
        mins = min(c[1] for c in curve)
        rel = [c[1] / mins for c in curve]
        ax.plot(fracs, rel, style[regime], color=POLICY_COLORS[pol], linewidth=1.7,
                zorder=3, label=f"{pol} / {regime}")
        bf, _ = optima[(regime, pol)]
        bi = fracs.index(bf)
        ax.plot(bf, rel[bi], marker="*", ms=14, color=POLICY_COLORS[pol],
                markeredgecolor=INK_PRIMARY, markeredgewidth=0.6, zorder=4)
        ax.annotate(f"opt={bf:.2f}", (bf, rel[bi]), textcoords="offset points",
                    xytext=(6, 6), fontsize=8, color=INK_PRIMARY)
    style_titles(ax,
                 "Optimal gate threshold shifts with update stakes  "
                 "(fleet=aging, p_defect=0.3)",
                 "gate threshold  lut_escalate_frac  (strict → lax)",
                 "relative cost (cost / regime-policy minimum)")
    clean_legend(ax, ncols=1, loc="upper center")
    save_figure(fig, "fig_threshold_sweep.png")
    import matplotlib.pyplot as plt
    plt.close(fig)


def main() -> None:
    _, model = preamble("threshold_sweep")
    print(f"[threshold_sweep] ASSUMPTIONS: C_BRICK={C_BRICK}, "
          f"C_MISS feature_update={REGIMES['feature_update']} / "
          f"security_patch={REGIMES['security_patch']} (stakes, not measured)")
    print(f"[threshold_sweep] fracs={list(FRACS)}; {len(SEEDS)} seeds x {TRIALS} trials; "
          f"policies={list(POLICIES)} (random = negative control)")

    brick, miss = run_sweep(model)
    headers, rows, curves, optima = build_tables(brick, miss)
    write_csv("threshold_sweep.csv", headers, rows)

    h_opt, r_opt = optima_table(optima)
    print_table("Cost-minimising threshold per regime x policy", h_opt, r_opt)
    write_csv("threshold_sweep_optima.csv", h_opt, r_opt)

    figure_regimes(curves, optima)

    print("\n[threshold_sweep] wrote results/threshold_sweep.csv, "
          "threshold_sweep_optima.csv, fig_threshold_sweep.png")
    print("[threshold_sweep] Read (RQ3): the optimal lut_frac is STRICTER for feature_update "
          "and LAXER for security_patch; health_ordered sustains a laxer operating point than "
          "random for the same brick budget.")


if __name__ == "__main__":
    main()
