"""The wear model: latent flash health -> failure probability and telemetry.

The physical heart of the simulator. The brief's central hypothesis is that the
**bad-block-management LUT fullness** is the cliff-edge signal -- "when the LUT is near
full, the next failure is permanent." This model takes that literally and makes LUT
fullness the *causal* variable for bricking:

  * A write becomes FATAL (permanent brick) when a freshly-generated bad block cannot be
    remapped -- i.e. when the BBM-LUT reserve is essentially exhausted. So brick
    probability is a function of **LUT fullness**, not of wear directly.
  * A latent firmware **defect** generates extra bad blocks per write. On a device with
    LUT headroom these are remapped (recoverable rollback); on a near-full device they
    cannot be -> brick. Hence the defect's brick onset is at a *lower* fullness than the
    normal-write onset.

Telemetry vs causation -- why BBM is the minimal sufficient signal:
  * ``bbm_lut_used`` is a hardware counter: the device reports its *actual* LUT fullness,
    so it observes the causal variable directly (no proxy error).
  * ``ecc_correction_rate`` and ``pe_fail_count`` are NOISY PROXIES of wear. Because each
    device has independent variation in bad-block growth vs ECC/PE behaviour (real and
    large in flash -- Schroeder FAST'16, Meza SIGMETRICS'15), these proxies predict the
    causal LUT fullness only weakly. The ablation study exploits exactly this: gating on
    BBM recovers most of the protection; gating on the proxies does not.

All magic numbers live in ``data/literature/wear_params.json`` with provenance tags.
Curve *shapes* (logistic) and the LUT-exhaustion mechanism are literature-supported;
several widths/onsets are assumptions, surfaced by the assumptions report and targeted
by calibration.py.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .gate import HealthTelemetry
from .params import ParamStore


def _logistic(x: float, knee: float, scale: float) -> float:
    """Logistic rising from ~0 to ~1, centered at ``knee`` with width ``scale``."""
    scale = max(float(scale), 1e-9)
    return 1.0 / (1.0 + np.exp(-(x - knee) / scale))


@dataclass(frozen=True)
class HealthState:
    """Latent device health.

    ``normalized_wear`` (w) is the driving age variable. ``bbm_fullness`` is the device's
    TRUE bad-block-LUT fullness (may exceed 1.0 past EOL); it is the causal variable for
    bricking and is reported almost exactly by the ``bbm_lut_used`` telemetry. The ECC and
    P/E-fail fields are noisy proxies of wear.
    """

    pe_cycles: float
    normalized_wear: float
    bbm_fullness: float          # TRUE fraction of LUT reserve consumed (causal)
    ecc_correction_rate: float   # noisy proxy of wear
    bbm_lut_used: int            # reported LUT entries used (= round(fullness * capacity))
    bbm_lut_capacity: int
    pe_fail_count: int           # noisy proxy of wear


class WearModel:
    """Maps latent health -> failure probability and telemetry, from a ParamStore.

    Instantiated with a ParamStore so calibration.py can hand in chip-anchored or
    sensitivity-perturbed parameters without changing any call sites.
    """

    def __init__(self, params: ParamStore):
        self.params = params
        p = params.value
        self.pe_cycle_rating = p("pe_cycle_rating")
        # ECC proxy curve (vs wear)
        self.ecc_floor = p("ecc_rate_floor")
        self.ecc_eol = p("ecc_rate_eol")
        self.ecc_knee = p("ecc_knee_frac")
        self.ecc_scale = p("ecc_scale_frac")
        # Bad-block growth curve (vs wear) -> mean fullness
        self.bbm_capacity = int(round(p("bbm_capacity")))
        self.bbm_eol = p("bbm_eol")
        self.bbm_knee = p("bbm_knee_frac")
        self.bbm_scale = p("bbm_scale_frac")
        # P/E-fail proxy curve (vs wear)
        self.pe_fail_count_eol = p("pe_fail_count_eol")
        # Fatal-failure model (vs LUT fullness)
        self.pfail_base = p("pfail_base")
        self.pfail_eol = p("pfail_eol")
        self.pfail_fullness_knee = p("pfail_fullness_knee")
        self.pfail_fullness_scale = p("pfail_fullness_scale")
        self.defect_severity = p("defect_induced_severity")
        self.defect_fullness_knee = p("defect_fullness_knee")
        self.defect_fullness_scale = p("defect_fullness_scale")
        self.defect_manifest_knee = p("defect_manifest_knee")
        self.defect_manifest_scale = p("defect_manifest_scale")
        # Per-device proxy/growth noise (lognormal sigmas)
        self.bbm_noise_sigma = p("bbm_noise_sigma")
        self.ecc_noise_sigma = p("ecc_noise_sigma")
        self.pe_noise_sigma = p("pe_noise_sigma")

    # ---- mean curves vs wear ------------------------------------------------
    def _mean_fullness(self, w: float) -> float:
        return float((self.bbm_eol / self.bbm_capacity) * _logistic(w, self.bbm_knee, self.bbm_scale))

    def _mean_ecc(self, w: float) -> float:
        return float(self.ecc_floor + (self.ecc_eol - self.ecc_floor) * _logistic(w, self.ecc_knee, self.ecc_scale))

    def _mean_pe_fail(self, w: float) -> float:
        # P/E-fail events accumulate as bad blocks grow -> tie to the bad-block wear knee.
        return float(self.pe_fail_count_eol * _logistic(w, self.bbm_knee, 0.15))

    # ---- core failure curve (causal: vs LUT fullness) -----------------------
    def p_write_failure_from_fullness(self, fullness: float, defect_present: bool = False) -> float:
        """P(single write fails fatally | LUT fullness, defect?).

        Normal channel onsets near full LUT (``pfail_fullness_knee`` ~0.97). Defect channel
        onsets earlier (``defect_fullness_knee`` ~0.6). Combined as independent events.
        """
        f = float(fullness)
        normal_rise = _logistic(f, self.pfail_fullness_knee, self.pfail_fullness_scale)
        p_normal = self.pfail_base + (self.pfail_eol - self.pfail_base) * normal_rise
        if defect_present:
            # Rescaled so the channel is EXACTLY zero at an empty LUT: a defective write
            # pattern cannot brick a device whose bad-block reserve can absorb it -- the
            # extra bad blocks are simply remapped. Without this floor-rescale, the
            # logistic's left tail gives a pristine chip a spurious ~0.5% brick
            # probability, which (multiplied over hundreds of healthy devices exposed
            # early by an ordered rollout) would dominate the brick counts unphysically.
            L = _logistic(f, self.defect_fullness_knee, self.defect_fullness_scale)
            L0 = _logistic(0.0, self.defect_fullness_knee, self.defect_fullness_scale)
            p_defect = self.defect_severity * max(L - L0, 0.0) / (1.0 - L0)
        else:
            p_defect = 0.0
        p = 1.0 - (1.0 - p_normal) * (1.0 - p_defect)
        return float(min(max(p, 0.0), 1.0))

    def p_write_failure(self, state: HealthState, defect_present: bool = False) -> float:
        """Convenience: brick probability for a device's latent state."""
        return self.p_write_failure_from_fullness(state.bbm_fullness, defect_present)

    def p_defect_manifest(self, fullness: float) -> float:
        """P(a defective image's damage is OBSERVABLE at boot validation | LUT fullness).

        On a device with LUT headroom the defect's extra bad blocks are silently remapped
        -- the write succeeds and validation passes, so fleet monitoring sees nothing. The
        damage manifests (recoverable rollback) only once fullness passes the manifest
        knee, which sits BELOW the brick knee: the rollback zone is the early-warning band.
        This is what makes detection depend on WHERE in the fullness distribution a rollout
        currently is -- and hence what rollout ordering controls.
        """
        return float(_logistic(float(fullness), self.defect_manifest_knee,
                               self.defect_manifest_scale))

    # ---- latent-state sampling (with per-device noise) ----------------------
    def sample_health_state(self, pe_cycles: float, rng: np.random.Generator) -> HealthState:
        """Draw a device's latent state at a wear level, with independent per-device noise.

        The independent noise on each channel is what decorrelates the ECC/PE proxies from
        the causal LUT fullness, giving the ablation its teeth.
        """
        w = pe_cycles / self.pe_cycle_rating

        # True bad-block fullness (causal). Lognormal multiplicative device variation.
        full_mean = self._mean_fullness(w)
        fullness = full_mean * float(rng.lognormal(mean=0.0, sigma=self.bbm_noise_sigma))
        fullness = max(fullness, 0.0)
        bbm_used = int(min(round(fullness * self.bbm_capacity), self.bbm_capacity))

        # ECC proxy (noisy in wear-space).
        ecc = self._mean_ecc(w) * float(rng.lognormal(mean=0.0, sigma=self.ecc_noise_sigma))

        # P/E-fail proxy (noisier).
        pe = max(int(round(self._mean_pe_fail(w) * float(rng.lognormal(mean=0.0, sigma=self.pe_noise_sigma)))), 0)

        return HealthState(
            pe_cycles=float(pe_cycles),
            normalized_wear=float(w),
            bbm_fullness=float(fullness),
            ecc_correction_rate=float(max(ecc, 0.0)),
            bbm_lut_used=bbm_used,
            bbm_lut_capacity=self.bbm_capacity,
            pe_fail_count=pe,
        )

    def telemetry(self, state: HealthState) -> HealthTelemetry:
        """Project a latent HealthState onto the gate's telemetry struct."""
        return HealthTelemetry(
            ecc_correction_rate=state.ecc_correction_rate,
            bbm_lut_used=state.bbm_lut_used,
            bbm_lut_capacity=state.bbm_lut_capacity,
            pe_fail_count=state.pe_fail_count,
        )


def assumptions_report(params: ParamStore) -> str:
    from .params import format_assumptions_report
    return format_assumptions_report(params)
