"""Field-facts check: does the simulator behave like real drives in the published field studies?

This is a consistency check against published field findings, not a validation on failure data.
For each causal world of causal_worlds.py (A reserve-caused, B ECC-caused, C hidden wear) it
measures, inside the simulator, the same kind of quantity the field studies report:

  F1  Google FAST'16 [p. 67, p. 75]: the raw bit error rate is "not predictive of uncorrectable
      errors". Here: how well does the ECC rate predict a brick (ROC AUC)? Compared with the
      reserve and P/E-failure signals.
  F2  Microsoft SYSTOR'16 [slide 18]: drives with reallocated sectors fail 3.95x as often per year,
      drives with program/erase failures 2.76x. Here: brick probability of devices with any
      reserve use (or any P/E failure) divided by that of devices with none.
  F3  Microsoft SYSTOR'16 [slide 19]: symptoms seen in only 62% of failed devices. Here: share of
      bricks that happen on devices showing any symptom (reserve used > 0 or P/E failures > 0).

Brick probability per device for one update: p = p_defect * p_fail(defective image)
+ (1 - p_defect) * p_fail(good image), with the same p_defect as the main experiments. All
quantities are expectations over that probability (no extra random draws), so the numbers are
deterministic for a seed. Field drives fail for many reasons over years; a simulated device
bricks from one update write. The comparison is of direction and rough size only.

Output: results/field_facts.csv
Run:  python -m experiments.field_facts
"""

from __future__ import annotations

import numpy as np
from sklearn.metrics import roc_auc_score

from experiments._common import SEEDS, preamble
from experiments.causal_worlds import WORLDS, WorldModel
from src.fleet import sample_fleet
from src.reporting import print_table, write_csv

P_DEFECT = 0.3
N = 100_000
FLEETS = ("aging", "mixed")


def device_arrays(model, devices):
    p = np.array([P_DEFECT * model.p_write_failure(d.health, defect_present=True)
                  + (1 - P_DEFECT) * model.p_write_failure(d.health, defect_present=False)
                  for d in devices])
    reserve = np.array([d.health.bbm_lut_used / max(d.health.bbm_lut_capacity, 1) for d in devices])
    ecc = np.array([d.health.ecc_correction_rate for d in devices])
    pe = np.array([d.health.pe_fail_count for d in devices], dtype=float)
    return p, reserve, ecc, pe


def expected_auc(score, p):
    """ROC AUC when each device is a brick with probability p (each device counted as a
    positive with weight p and as a negative with weight 1 - p)."""
    y = np.r_[np.ones_like(p), np.zeros_like(p)]
    s = np.r_[score, score]
    w = np.r_[p, 1 - p]
    return float(roc_auc_score(y, s, sample_weight=w))


def ratio(p, mask):
    if mask.sum() == 0 or (~mask).sum() == 0:
        return float("nan")
    lo = p[~mask].mean()
    return float(p[mask].mean() / lo) if lo > 0 else float("inf")


def main() -> None:
    params, _ = preamble("field_facts")
    head = ["fleet", "world", "AUC reserve", "AUC ECC", "AUC P/E",
            "x brick rate if reserve used", "x brick rate if P/E fail",
            "bricks on devices with any symptom", "devices with any reserve use"]
    rows = []
    for fleet in FLEETS:
        for k in WORLDS:
            model = WorldModel(params, k)
            devs = sample_fleet(N, fleet, model, np.random.default_rng(SEEDS[0]))
            p, reserve, ecc, pe = device_arrays(model, devs)
            used, pef = reserve > 0, pe > 0
            symptom = used | pef
            rows.append([fleet, k,
                         f"{expected_auc(reserve, p):.3f}", f"{expected_auc(ecc, p):.3f}",
                         f"{expected_auc(pe, p):.3f}",
                         f"{ratio(p, used):.1f}", f"{ratio(p, pef):.1f}",
                         f"{100 * p[symptom].sum() / p.sum():.1f}%",
                         f"{100 * used.mean():.1f}%"])
    print_table("Field-facts check (simulated; compare with FAST'16 and SYSTOR'16)", head, rows)
    write_csv("field_facts.csv", head, rows)
    print("Field reference: RBER not predictive of UEs (FAST'16 p.67); AFR x3.95 with reallocated "
          "sectors, x2.76 with P/E failures (SYSTOR'16 slide 18); symptoms in only 62% of failed "
          "devices (slide 19); 30-80% of drives develop bad blocks (FAST'16 p.76).")


if __name__ == "__main__":
    main()
