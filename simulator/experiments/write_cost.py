"""Write-cost robustness: does the fixed gate still protect when big updates hit full storage?

Background (study material/flash_storage_management.md, sections 4-5 and 9)
-----------------------------------------------------------------------------
Flash cannot be overwritten in place, so the Flash Translation Layer garbage-collects,
copying still-valid pages before erasing a block. The fuller the storage, the more copying
per host write (write amplification, WA). So the SAME update costs more physical wear on a
nearly full device, and a large image costs more than a small one.

The gate knows none of this: it escalates at a fixed bad-block-table fullness and never sees
update size or storage utilization. This experiment asks whether that blind spot matters.

  (A) Classification (policy-independent). Over a large population, a device is
      "vulnerable" if a defective image, at THIS update's write cost, would brick it with
      probability >= VULN_THRESHOLD. Report the gate's recall (vulnerable devices it
      protects) and false-defer rate, per image size.
  (B) End-to-end. Monte Carlo brick rate per 1,000 fleet devices, no gate vs gate, under
      random order (negative control) and health-ordered rollout, multi-seed with 95% CIs.

Conditions: the original model (every update costs the same) and images of 6 / 12 / 24 /
48 W25N01GV blocks (0.75 / 1.5 / 3 / 6 MB) with per-device utilization drawn from the
assumed distribution in src/write_cost.py. All write-cost constants are ASSUMPTIONS and are
printed below.

Run:  python -m experiments.write_cost
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from experiments._common import SEEDS, VULN_THRESHOLD, per_seed_metric, preamble, protective_mask, seed_ci
from src.fleet import sample_fleet
from src.reporting import print_table, write_csv
from src.scheduler import health_ordered_policy, random_policy
from src.simulate import ALL_SIGNALS, SimConfig, operational_gate_config
from src.write_cost import WriteCostConfig, cost_factor, sample_utilizations, scale_failure_probability, write_amplification

BASE_COST = WriteCostConfig()
IMAGE_BLOCKS: tuple[float | None, ...] = (None, 6.0, 12.0, 24.0, 48.0)   # None = original model

N_POP = 20000
DISTRIBUTION = "aging"
P_DEFECT = 0.3
TRIALS = 120
N_DEVICES = 1000


def label(img: float | None) -> str:
    return "original (no write cost)" if img is None else f"{int(img)} blocks ({img * 0.128:.2f} MB)"


def cost_cfg(img: float | None) -> WriteCostConfig | None:
    return None if img is None else replace(BASE_COST, image_blocks=img)


def classification(model, seed: int = SEEDS[0]):
    """(A) recall / false-defer of the unchanged gate when vulnerability includes write cost."""
    rng = np.random.default_rng(seed)
    pop = sample_fleet(N_POP, DISTRIBUTION, model, rng)
    utils = sample_utilizations(N_POP, BASE_COST, np.random.default_rng([seed, 1]))
    protected = protective_mask(model, pop, ALL_SIGNALS, operational_gate_config())

    rows = []
    for img in IMAGE_BLOCKS:
        cfg = cost_cfg(img)
        ks = np.ones(N_POP) if cfg is None else np.array([cost_factor(u, cfg) for u in utils])
        vuln = np.array([
            scale_failure_probability(model.p_write_failure(d.health, defect_present=True), k) >= VULN_THRESHOLD
            for d, k in zip(pop, ks)
        ])
        n_v, n_s = int(vuln.sum()), int((~vuln).sum())
        recall = int((protected & vuln).sum()) / n_v if n_v else float("nan")
        false_defer = int((protected & ~vuln).sum()) / n_s if n_s else float("nan")
        # Vulnerable devices the gate ADMITS: how full is their bad-block table?
        missed = vuln & ~protected
        missed_full = (np.median([pop[i].health.bbm_fullness for i in np.flatnonzero(missed)])
                       if missed.any() else float("nan"))
        rows.append([label(img), f"{ks.mean():.2f}", n_v, f"{recall:.3f}", f"{false_defer:.3f}",
                     int(missed.sum()), "-" if np.isnan(missed_full) else f"{missed_full:.2f}"])
    return rows


def end_to_end(model):
    """(B) brick rate per 1,000 fleet devices; reduction from the gate under random order."""
    policies = {"random": random_policy, "health_ordered": health_ordered_policy}
    rows = []
    for img in IMAGE_BLOCKS:
        common = dict(n_devices=N_DEVICES, distribution=DISTRIBUTION, p_defect=P_DEFECT,
                      trials=TRIALS, gate_cfg=operational_gate_config(), write_cost=cost_cfg(img))
        off = per_seed_metric(model, policies, SimConfig(active_signals=(), **common))
        on = per_seed_metric(model, policies, SimConfig(active_signals=ALL_SIGNALS, **common))
        red = [100.0 * (a - b) / a if a > 0 else float("nan") for a, b in zip(off["random"], on["random"])]
        c_off, c_on, c_ho, c_red = (seed_ci(off["random"]), seed_ci(on["random"]),
                                    seed_ci(on["health_ordered"]), seed_ci(red))
        rows.append([
            label(img),
            f"{c_off.mean:.3f} [{c_off.ci_low:.3f}, {c_off.ci_high:.3f}]",
            f"{c_on.mean:.3f} [{c_on.ci_low:.3f}, {c_on.ci_high:.3f}]",
            f"{c_red.mean:.0f}% [{c_red.ci_low:.0f}, {c_red.ci_high:.0f}]",
            f"{c_ho.mean:.3f} [{c_ho.ci_low:.3f}, {c_ho.ci_high:.3f}]",
        ])
        print(f"  [{label(img)}] done")
    return rows


def main() -> None:
    _, model = preamble("write_cost")
    u = sample_utilizations(100000, BASE_COST, np.random.default_rng(0))
    print(f"[write_cost] ASSUMPTIONS: WA(u) = max(1, 1/(2(1-u))) (greedy GC, uniform writes); "
          f"utilization ~ Beta({BASE_COST.util_a}, {BASE_COST.util_b}) x {BASE_COST.util_max}; "
          f"reference image = {BASE_COST.ref_image_blocks:.0f} blocks; "
          f"p_scaled = 1 - (1 - p)^cost")
    print(f"[write_cost] fleet utilization: mean {u.mean():.2f}, 90th pct {np.percentile(u, 90):.2f}; "
          f"WA mean {np.mean([write_amplification(x) for x in u]):.2f}, "
          f"90th pct {np.percentile([write_amplification(x) for x in u], 90):.2f}")
    print(f"[write_cost] dist={DISTRIBUTION} p_defect={P_DEFECT}; {len(SEEDS)} seeds x {TRIALS} trials; "
          f"gate = operational config, all signals, UNCHANGED")

    h_a = ["condition", "mean cost", "vulnerable", "gate recall", "false-defer", "vulnerable admitted",
           "median table fullness of those"]
    r_a = classification(model)
    print_table("A: does the unchanged gate still catch vulnerable devices?", h_a, r_a)
    write_csv("write_cost_classification.csv", h_a, r_a)

    h_b = ["condition", "no gate, random", "gate, random", "gate reduction [95% CI]", "gate, health-ordered"]
    r_b = end_to_end(model)
    print_table("B: bricks per 1,000 fleet devices", h_b, r_b)
    write_csv("write_cost_brickrate.csv", h_b, r_b)

    print("\n[write_cost] wrote results/write_cost_classification.csv, write_cost_brickrate.csv")


if __name__ == "__main__":
    main()
