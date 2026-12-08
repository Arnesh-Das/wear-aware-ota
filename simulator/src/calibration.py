"""Calibration -- the seam between the real chip and the simulator's wear model.

This is the module the whole paper rests on (brief section 6). It joins (a) telemetry
logs measured from the real W25N01GV during accelerated-wear runs to (b) population
statistics from literature, and is scrupulously honest about which is which.

What a SINGLE wear trajectory (cycle, ecc, bbm_used, pe_fail) CAN anchor:
  * the ECC-correction-rate growth curve  (floor, EOL value, knee, width),
  * the bad-block-LUT growth curve          (EOL fill, knee, width),
  * the LUT capacity,
  * the cumulative P/E-fail count at end of life.
These are rewritten with provenance 'chip'.

What a single chip CANNOT give, and is therefore left literature/assumption (the JOIN is
marked explicitly):
  * the fatal-failure / brick model (pfail_*, defect_*) -- a healthy chip log contains no
    permanent-failure events and no firmware defect, so the brick probabilities cannot be
    fit from it; they stay literature/assumption,
  * the per-device POPULATION noise (bbm/ecc/pe sigmas) -- one chip is one sample; spread
    across devices needs literature (Schroeder FAST'16, Meza SIGMETRICS'15).

Finally, sensitivity_analysis() re-runs the headline result across a +/- range on the most
uncertain (assumption) parameters, so the paper can claim robustness across a parameter
range rather than a single "true" model (accelerated wear != real-time aging).

Run:  python -m src.calibration
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.optimize import curve_fit

from .params import ParamStore, CHIP_LOGS_DIR, format_assumptions_report
from .wear_model import WearModel
from .scheduler import default_policies
from .simulate import SimConfig, monte_carlo, operational_gate_config


# Parameters that calibration will try to anchor from a chip trajectory.
CHIP_DERIVABLE = (
    "ecc_rate_floor", "ecc_rate_eol", "ecc_knee_frac", "ecc_scale_frac",
    "bbm_eol", "bbm_knee_frac", "bbm_scale_frac",
    "pe_fail_count_eol",
)

# The most uncertain assumptions that the conclusions could hinge on -> swept for robustness.
SENSITIVITY_PARAMS = (
    "defect_fullness_knee",
    "defect_induced_severity",
    "defect_manifest_knee",
    "pfail_eol",
    "bbm_noise_sigma",
)


@dataclass
class ChipLog:
    name: str
    synthetic: bool
    cycle: np.ndarray
    ecc: np.ndarray
    bbm_used: np.ndarray
    bbm_capacity: int
    pe_fail: np.ndarray
    # Optional tProg columns, present only in logs captured after the latency
    # instrumentation was added to wear_stress.c (columns 5-8). None for older logs,
    # so historical chip_logs keep loading unchanged.
    prog_latency_us: np.ndarray | None = None
    erase_latency_us: np.ndarray | None = None


def _logistic(x, knee, scale):
    return 1.0 / (1.0 + np.exp(-(x - knee) / np.maximum(scale, 1e-9)))


def load_chip_logs(directory: Path = CHIP_LOGS_DIR) -> list[ChipLog]:
    """Load every CSV in the chip_logs dir. Lines starting with '#' are comments; a
    '# SYNTHETIC' marker flags placeholder (non-hardware) data."""
    logs: list[ChipLog] = []
    for path in sorted(Path(directory).glob("*.csv")):
        synthetic = False
        rows = []
        with open(path, encoding="utf-8") as fh:
            reader = csv.reader(fh)
            header = None
            for raw in reader:
                if not raw:
                    continue
                if raw[0].lstrip().startswith("#"):
                    if "SYNTHETIC" in " ".join(raw).upper():
                        synthetic = True
                    continue
                if header is None:
                    header = raw
                    continue
                rows.append(raw)
        if not rows:
            continue
        try:
            arr = np.array(rows, dtype=float)
        except ValueError:
            print(f"[calibration] skipping {path.name}: rows are not all numeric")
            continue

        # Guard 1: the file must actually have the wear-log schema. Other CSVs do get
        # dropped in this directory (the A/B thermal-control runs have three columns),
        # and indexing blindly used to raise IndexError halfway through a load.
        if arr.ndim != 2 or arr.shape[1] < 5:
            print(f"[calibration] skipping {path.name}: expected >=5 columns, "
                  f"found {arr.shape[1] if arr.ndim == 2 else '?'} "
                  f"(not a wear log)")
            continue

        # Guard 2: a zero bad-block-LUT capacity means the part has no LUT at all -- NOR
        # flash, e.g. the ESP8266 endurance runs. Those logs are real and worth keeping as
        # evidence, but the bad-block and ECC models CANNOT be fitted to them: their ecc
        # column is a raw bit-error rate and their bbm columns are structurally zero.
        # Including them would silently drag the calibrated parameters toward nonsense.
        if int(round(arr[0, 3])) <= 0:
            print(f"[calibration] skipping {path.name}: bbm_lut_capacity=0 "
                  f"(NOR part, no bad-block LUT -- see docs/wear_experiment.md)")
            continue

        logs.append(ChipLog(
            name=path.name,
            synthetic=synthetic,
            cycle=arr[:, 0],
            ecc=arr[:, 1],
            bbm_used=arr[:, 2],
            bbm_capacity=int(round(arr[0, 3])),
            pe_fail=arr[:, 4],
            # Columns 5-8 (prog/erase latency) exist only in newer captures.
            prog_latency_us=arr[:, 5] if arr.shape[1] > 5 else None,
            erase_latency_us=arr[:, 6] if arr.shape[1] > 6 else None,
        ))
    return logs


def _fit_ecc(w: np.ndarray, ecc: np.ndarray) -> dict[str, float]:
    """Fit ecc(w) = floor + (eol-floor) * logistic(w, knee, scale)."""
    def model(w, floor, eol, knee, scale):
        return floor + (eol - floor) * _logistic(w, knee, scale)
    p0 = [max(ecc.min(), 1e-4), max(ecc.max(), 0.1), 0.7, 0.12]
    # Floor lower-bounded at 1e-6 to keep it physical (a fresh-chip ECC floor is small but
    # nonzero; an unbounded fit collapses it to ~0).
    bounds = ([1e-6, 0.0, 0.3, 0.02], [0.2, 2.0, 1.2, 0.5])
    popt, _ = curve_fit(model, w, ecc, p0=p0, bounds=bounds, maxfev=20000)
    floor, eol, knee, scale = popt
    return {"ecc_rate_floor": float(floor), "ecc_rate_eol": float(eol),
            "ecc_knee_frac": float(knee), "ecc_scale_frac": float(scale)}


def _fit_bbm(w: np.ndarray, frac: np.ndarray, capacity: int) -> dict[str, float]:
    """Fit fullness(w) = amp * logistic(w, knee, scale); bbm_eol = amp * capacity."""
    def model(w, amp, knee, scale):
        return amp * _logistic(w, knee, scale)
    p0 = [max(frac.max(), 0.5), 0.8, 0.1]
    bounds = ([0.1, 0.4, 0.02], [1.2, 1.2, 0.5])
    popt, _ = curve_fit(model, w, frac, p0=p0, bounds=bounds, maxfev=20000)
    amp, knee, scale = popt
    return {"bbm_eol": float(amp * capacity), "bbm_knee_frac": float(knee),
            "bbm_scale_frac": float(scale)}


@dataclass
class CalibrationResult:
    store: ParamStore
    changed: dict[str, str]       # param -> short note on what anchored it
    chiplog_name: str
    chiplog_synthetic: bool
    rating: float


def calibrate(store: ParamStore, chiplog: ChipLog) -> CalibrationResult:
    """Anchor chip-derivable params to one trajectory; leave the rest as-is, marked."""
    rating = store.value("pe_cycle_rating")  # datasheet anchor; chip trajectory laid out on it
    w = chiplog.cycle / rating
    changed: dict[str, str] = {}
    new = store

    # ECC growth curve.
    try:
        ecc_fit = _fit_ecc(w, chiplog.ecc)
        for k, v in ecc_fit.items():
            new = new.with_override(k, v, "chip", f"chip-fit to {chiplog.name} (ECC vs cycle)")
            changed[k] = "ECC logistic fit"
    except Exception as e:  # keep literature value if the fit fails
        changed["ecc_fit"] = f"FIT FAILED ({e}); kept literature values"

    # Bad-block growth curve.
    try:
        frac = chiplog.bbm_used / max(chiplog.bbm_capacity, 1)
        bbm_fit = _fit_bbm(w, frac, chiplog.bbm_capacity)
        for k, v in bbm_fit.items():
            new = new.with_override(k, v, "chip", f"chip-fit to {chiplog.name} (BBM-LUT vs cycle)")
            changed[k] = "BBM logistic fit"
    except Exception as e:
        changed["bbm_fit"] = f"FIT FAILED ({e}); kept literature values"

    # Cumulative P/E-fail count at end of life (max observed).
    pe_eol = float(np.max(chiplog.pe_fail))
    if pe_eol > 0:
        new = new.with_override("pe_fail_count_eol", pe_eol, "chip",
                                f"max pe_fail_count observed in {chiplog.name}")
        changed["pe_fail_count_eol"] = "max observed"

    return CalibrationResult(new, changed, chiplog.name, chiplog.synthetic, rating)


def print_calibration_report(before: ParamStore, result: CalibrationResult) -> None:
    after = result.store
    print("=" * 74)
    print("CALIBRATION REPORT -- chip vs literature vs assumption")
    print("=" * 74)
    print(f"chip log: {result.chiplog_name}"
          + ("   [SYNTHETIC PLACEHOLDER -- not real hardware data]" if result.chiplog_synthetic else ""))
    print(f"pe_cycle_rating anchor: {result.rating:g} (datasheet)")
    print("-" * 74)

    by_prov = after.by_provenance()
    print("Parameter provenance AFTER calibration:")
    for cls in ("chip", "datasheet", "literature", "assumption"):
        names = [p.name for p in by_prov[cls]]
        print(f"  {cls:11s} ({len(names):2d}): {', '.join(names) if names else '-'}")
    print("-" * 74)

    print("Chip-anchored parameters (value: literature -> chip):")
    for name in CHIP_DERIVABLE:
        b, a = before[name], after[name]
        moved = "CHIP" if a.provenance == "chip" else a.provenance.upper()
        print(f"  [{moved:10s}] {name:18s} {b.value:10.5g} -> {a.value:10.5g}"
              + (f"   ({result.changed.get(name, '')})" if name in result.changed else ""))
    print("-" * 74)

    print("The JOIN -- parameters a single chip CANNOT anchor (kept literature/assumption):")
    not_chip = [p for p in after.all() if p.name not in CHIP_DERIVABLE and p.name != "pe_cycle_rating"]
    for p in not_chip:
        print(f"  [{p.provenance:10s}] {p.name:24s} = {p.value:g}")
    print("    -> Fatal-failure/defect model: no brick events or defect in a healthy chip log.")
    print("    -> Population noise sigmas: one chip is one sample; spread needs literature.")
    print("=" * 74)


def sensitivity_analysis(result: CalibrationResult, seed: int = 20260625,
                         factors: tuple[float, ...] = (0.7, 1.0, 1.3),
                         trials: int = 120) -> None:
    """Re-run the headline result while perturbing each uncertain assumption +/- a range.

    Reports, for each (param, factor): the health-ordered and random brick rates and the
    reduction. The paper's claim is robust iff health_ordered stays clearly below random
    across the whole range. Conclusion is summarised at the end.
    """
    print("\n" + "=" * 74)
    print("SENSITIVITY ANALYSIS -- main conclusion across +/- range on uncertain params")
    print(f"(fleet=aging, p_defect=0.3, full telemetry, trials={trials}, seed={seed})")
    print("=" * 74)
    print(f"{'parameter':24s} {'factor':>6s} {'random':>9s} {'health':>9s} {'reduction':>10s} {'health<random?':>15s}")
    print("-" * 74)

    policies = default_policies()
    all_hold = True
    reductions = []
    for pname in SENSITIVITY_PARAMS:
        base_val = result.store.value(pname)
        for f in factors:
            store_f = result.store.with_scaled(pname, f)
            model = WearModel(store_f)
            sim = SimConfig(n_devices=1000, distribution="aging", p_defect=0.3,
                            trials=trials, active_signals=("ecc", "bbm", "pe"),
                            gate_cfg=operational_gate_config())
            out = monte_carlo(model, policies, sim, seed=seed, verbose=False)
            r = out["random"].brick_rate_per_1000_fleet.mean
            h = out["health_ordered"].brick_rate_per_1000_fleet.mean
            red = "n/s" if r < 0.05 else f"{100*(r-h)/r:.0f}%"
            hold = h <= r + 1e-9
            all_hold = all_hold and hold
            if r >= 0.05:
                reductions.append(100 * (r - h) / r)
            marker = "yes" if hold else "NO <-- !"
            tag = pname if f == factors[0] else ""
            print(f"{tag:24s} {f:6.2f} {r:9.3f} {h:9.3f} {red:>10s} {marker:>15s}")
        print(f"   (baseline {pname} = {base_val:g})")
    print("-" * 74)
    if reductions:
        print(f"Across the sweep: health-ordered brick-rate reduction vs random ranged "
              f"{min(reductions):.0f}%..{max(reductions):.0f}%.")
    print(f"Main conclusion (health_ordered <= random) held in ALL cells: {all_hold}")
    print("=" * 74)


def main() -> None:
    before = ParamStore.load()
    print(format_assumptions_report(before))

    logs = load_chip_logs()
    if not logs:
        print(f"\n[calibration] no chip logs found in {CHIP_LOGS_DIR} -- nothing to anchor.")
        print("[calibration] (run data/chip_logs/_generate_synthetic.py for a placeholder).")
        return
    print(f"\n[calibration] loaded {len(logs)} chip log(s): "
          + ", ".join(f"{l.name}{'(synthetic)' if l.synthetic else ''}" for l in logs))

    # Calibrate to the first log (a real run would aggregate several).
    result = calibrate(before, logs[0])
    print()
    print_calibration_report(before, result)

    # Show the calibrated model still produces the headline separation, then prove
    # robustness across the uncertain-parameter range.
    sensitivity_analysis(result)


if __name__ == "__main__":
    main()
