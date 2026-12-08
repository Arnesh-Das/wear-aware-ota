"""Rollout-policy comparison (RQ3): health-ordered vs random, percentage-staged, and the
critical stronger baseline -- AGE-ordered.

age_ordered ranks devices by (perfect) P/E-cycle age, which a fleet controller can track
host-side at zero telemetry cost. health_ordered ranks by REPORTED TELEMETRY (BBM-LUT
fullness primary). The RQ3 question this answers: does collecting wear telemetry buy
anything over simply knowing device age? Age predicts only the *mean* of the causal
variable (LUT fullness); telemetry observes it directly, including the large per-device
variation -- so health-ordering should place the genuinely vulnerable devices last where
age-ordering cannot.

Sweeps fleet health distribution x p_defect x telemetry subset, over MULTIPLE SEEDS, and
reports brick rate (per 1000 fleet devices) per policy with 95% CIs over seed means, plus
the health-ordered brick-rate reduction vs each baseline.

Run:  python -m experiments.rollout_compare
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from experiments._common import SEEDS, preamble, seed_ci
from experiments._plotstyle import (
    INK_PRIMARY,
    INK_SECONDARY,
    POLICY_COLORS,
    SURFACE,
    clean_legend,
    new_axes,
    style_titles,
)
from src.reporting import print_table, save_figure, write_csv
from src.scheduler import default_policies
from src.simulate import MetricSummary, SimConfig, monte_carlo, operational_gate_config

DISTRIBUTIONS = ("young", "aging", "mixed")
P_DEFECTS = (0.1, 0.3, 0.5)
TELEMETRY = {
    "full": ("ecc", "bbm", "pe"),
    "bbm_only": ("bbm",),
    "no_bbm": ("ecc", "pe"),
    "no_gate": (),
}
POLICIES = ("random", "percentage_staged", "age_ordered", "health_ordered")

# Multi-seed budget: the 36-cell sweep uses 3 seeds x 100 trials; the headline table
# uses all 5 seeds x 150 trials.
SWEEP_SEEDS = SEEDS[:3]
SWEEP_TRIALS = 100
HEADLINE_TRIALS = 150

N_DEVICES = 1000


@dataclass
class Cell:
    distribution: str
    p_defect: float
    telemetry: str
    brick: dict[str, MetricSummary]  # policy -> CI over per-seed mean brick rates


def run_sweep(model) -> list[Cell]:
    policies = default_policies()
    cells: list[Cell] = []
    total = len(DISTRIBUTIONS) * len(P_DEFECTS) * len(TELEMETRY)
    i = 0
    for dist in DISTRIBUTIONS:
        for pdef in P_DEFECTS:
            for tname, signals in TELEMETRY.items():
                i += 1
                sim = SimConfig(
                    n_devices=N_DEVICES, distribution=dist, p_defect=pdef,
                    trials=SWEEP_TRIALS, active_signals=signals,
                    gate_cfg=operational_gate_config(),
                )
                per_seed: dict[str, list[float]] = {p: [] for p in POLICIES}
                for seed in SWEEP_SEEDS:
                    out = monte_carlo(model, policies, sim, seed=seed, verbose=False)
                    for p in POLICIES:
                        per_seed[p].append(out[p].brick_rate_per_1000_fleet.mean)
                brick = {p: seed_ci(v) for p, v in per_seed.items()}
                cells.append(Cell(dist, pdef, tname, brick))
                print(f"  [sweep {i}/{total}] dist={dist:6s} p_defect={pdef} "
                      f"telem={tname:9s} "
                      + " ".join(f"{p.split('_')[0]}={brick[p].mean:.3f}" for p in POLICIES))
    return cells


# Baselines below this brick rate (per 1000) are effectively zero: a percentage
# reduction on such a baseline is Monte Carlo noise -> report "n/s".
NEGLIGIBLE_BRICK_RATE = 0.05


def _reduction(base: float, ours: float) -> str:
    if base < NEGLIGIBLE_BRICK_RATE:
        return "n/s"
    return f"{100.0 * (base - ours) / base:.0f}%"


def _sig(base: MetricSummary, ours: MetricSummary) -> str:
    """'yes' iff CIs do not overlap (ours entirely below the baseline)."""
    return "yes" if ours.ci_high < base.ci_low else "no"


def reduction_table(cells: list[Cell]) -> tuple[list[str], list[list]]:
    headers = [
        "distribution", "p_defect", "telemetry",
        "random", "staged", "age", "health",
        "vs_random", "sig_r", "vs_age", "sig_a", "vs_staged",
    ]
    rows: list[list] = []
    for c in cells:
        r, s = c.brick["random"], c.brick["percentage_staged"]
        a, h = c.brick["age_ordered"], c.brick["health_ordered"]
        rows.append([
            c.distribution, c.p_defect, c.telemetry,
            f"{r.mean:.3f}", f"{s.mean:.3f}", f"{a.mean:.3f}", f"{h.mean:.3f}",
            _reduction(r.mean, h.mean), _sig(r, h),
            _reduction(a.mean, h.mean), _sig(a, h),
            _reduction(s.mean, h.mean),
        ])
    return headers, rows


def full_table(cells: list[Cell]) -> tuple[list[str], list[list]]:
    headers = ["distribution", "p_defect", "telemetry", "policy", "brick/1000", "95% CI"]
    rows: list[list] = []
    for c in cells:
        for name in POLICIES:
            m = c.brick[name]
            rows.append([c.distribution, c.p_defect, c.telemetry, name,
                         f"{m.mean:.3f}", f"[{m.ci_low:.3f}, {m.ci_high:.3f}]"])
    return headers, rows


def headline_metrics_table(model, dist: str = "aging",
                           pdef: float = 0.3) -> tuple[list[str], list[list]]:
    """All three fixed metrics per policy (brick rate, detection latency, telemetry
    cost), CIs over per-seed means across all 5 seeds."""
    policies = default_policies()
    sim = SimConfig(n_devices=N_DEVICES, distribution=dist, p_defect=pdef,
                    trials=HEADLINE_TRIALS, active_signals=("ecc", "bbm", "pe"),
                    gate_cfg=operational_gate_config())
    per_seed_brick: dict[str, list[float]] = {p: [] for p in POLICIES}
    per_seed_lat: dict[str, list[float]] = {p: [] for p in POLICIES}
    cost = 3
    for seed in SEEDS:
        out = monte_carlo(model, policies, sim, seed=seed, verbose=False)
        for p in POLICIES:
            per_seed_brick[p].append(out[p].brick_rate_per_1000_fleet.mean)
            per_seed_lat[p].append(out[p].detection_latency.mean)
    headers = ["policy", "brick/1000", "brick 95% CI",
               "detect_latency", "latency 95% CI", "telemetry_cost"]
    rows: list[list] = []
    for p in POLICIES:
        b, d = seed_ci(per_seed_brick[p]), seed_ci(per_seed_lat[p])
        rows.append([p, f"{b.mean:.3f}", f"[{b.ci_low:.3f}, {b.ci_high:.3f}]",
                     f"{d.mean:.2f}", f"[{d.ci_low:.2f}, {d.ci_high:.2f}]", cost])
    return headers, rows


# ---- figures (validated palette; direct labels satisfy the relief rule) --------
def _bar_group(ax, sub: list[Cell], labels: list[str]) -> None:
    x = np.arange(len(labels))
    width = 0.19
    for k, name in enumerate(POLICIES):
        means = [c.brick[name].mean for c in sub]
        errs = [[max(c.brick[name].mean - c.brick[name].ci_low, 0.0) for c in sub],
                [max(c.brick[name].ci_high - c.brick[name].mean, 0.0) for c in sub]]
        pos = x + (k - 1.5) * width
        bars = ax.bar(pos, means, width * 0.92, yerr=errs, capsize=2,
                      color=POLICY_COLORS[name], label=name,
                      edgecolor=SURFACE, linewidth=1.0, zorder=3,
                      error_kw={"ecolor": INK_SECONDARY, "elinewidth": 0.9})
        # Direct value labels (relief rule for the sub-3:1 slots).
        for b, m in zip(bars, means):
            ax.annotate(f"{m:.2f}", (b.get_x() + b.get_width() / 2, b.get_height()),
                        textcoords="offset points", xytext=(0, 3), ha="center",
                        fontsize=7, color=INK_PRIMARY)
    ax.set_xticks(x)
    ax.set_xticklabels(labels)


def figure_by_telemetry(cells: list[Cell], dist: str, pdef: float) -> None:
    sub = [c for c in cells if c.distribution == dist and c.p_defect == pdef]
    sub.sort(key=lambda c: list(TELEMETRY).index(c.telemetry))
    fig, ax = new_axes(figsize=(9.0, 4.6))
    _bar_group(ax, sub, [c.telemetry for c in sub])
    style_titles(ax,
                 f"Brick rate by rollout policy as the gate degrades  "
                 f"(fleet={dist}, p_defect={pdef})",
                 "telemetry available to the gate (degrading →)",
                 "permanent bricks per 1000 fleet devices")
    clean_legend(ax, ncols=4, loc="upper left")
    save_figure(fig, "fig_rollout_by_telemetry.png")
    import matplotlib.pyplot as plt
    plt.close(fig)


def figure_by_distribution(cells: list[Cell], telemetry: str, pdef: float) -> None:
    sub = [c for c in cells if c.telemetry == telemetry and c.p_defect == pdef]
    sub.sort(key=lambda c: DISTRIBUTIONS.index(c.distribution))
    fig, ax = new_axes(figsize=(9.0, 4.6))
    _bar_group(ax, sub, [c.distribution for c in sub])
    style_titles(ax,
                 f"Brick rate by rollout policy across fleets  "
                 f"(telemetry={telemetry}, p_defect={pdef})",
                 "fleet health distribution",
                 "permanent bricks per 1000 fleet devices")
    clean_legend(ax, ncols=4, loc="upper left")
    save_figure(fig, "fig_rollout_by_distribution.png")
    import matplotlib.pyplot as plt
    plt.close(fig)


def main() -> None:
    _, model = preamble("rollout_compare")
    print(f"[rollout_compare] sweep: {len(SWEEP_SEEDS)} seeds x {SWEEP_TRIALS} trials/cell; "
          f"headline: {len(SEEDS)} seeds x {HEADLINE_TRIALS} trials; n_devices={N_DEVICES}")
    print("[rollout_compare] running sweep (distribution x p_defect x telemetry)...")
    cells = run_sweep(model)

    h_met, r_met = headline_metrics_table(model)
    print_table("Headline metrics (fleet=aging, p_defect=0.3, full telemetry): "
                "all three fixed metrics per policy", h_met, r_met)
    write_csv("rollout_headline_metrics.csv", h_met, r_met)

    h_red, r_red = reduction_table(cells)
    print_table("Brick-rate-reduction table (health_ordered vs baselines; "
                "age_ordered = the critical stronger baseline)", h_red, r_red)
    write_csv("rollout_reduction.csv", h_red, r_red)

    h_full, r_full = full_table(cells)
    write_csv("rollout_full.csv", h_full, r_full)

    figure_by_telemetry(cells, dist="aging", pdef=0.3)
    figure_by_distribution(cells, telemetry="no_bbm", pdef=0.3)

    print("\n[rollout_compare] wrote results/rollout_headline_metrics.csv, "
          "rollout_reduction.csv, rollout_full.csv,")
    print("[rollout_compare] figures fig_rollout_by_telemetry.png, "
          "fig_rollout_by_distribution.png")
    print("[rollout_compare] Read (RQ3): health_ordered <= age_ordered <= random in "
          "vulnerable fleets; the health-vs-age gap is the value of telemetry ordering.")


if __name__ == "__main__":
    main()
