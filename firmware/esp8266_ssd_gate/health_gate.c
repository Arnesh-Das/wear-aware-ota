/*
 * health_gate.c -- C implementation of the health gate.
 *
 * MUST stay bit-for-bit identical to simulator/src/gate.py. The compiled-in vectors in
 * health_gate_selftest() mirror the shared gate_test_vectors.json; keep the two in sync.
 */
#include "health_gate.h"

#include <stddef.h>

#if defined(ESP_PLATFORM)
#include "esp_log.h"
static const char *TAG = "health_gate";
#define GATE_LOGI(...) ESP_LOGI(TAG, __VA_ARGS__)
#define GATE_LOGE(...) ESP_LOGE(TAG, __VA_ARGS__)
#else
/* Allow host-side compilation of the self-test without ESP-IDF. */
#include <stdio.h>
#define GATE_LOGI(...) do { printf(__VA_ARGS__); printf("\n"); } while (0)
#define GATE_LOGE(...) do { printf(__VA_ARGS__); printf("\n"); } while (0)
#endif

/* Canonical defaults -- MUST equal gate.py DEFAULT_CONFIG and vectors default_config. */
const gate_config_t HEALTH_GATE_DEFAULT_CONFIG = {
    .lut_escalate_frac   = 0.8f,
    .ecc_defer_threshold = 0.02f,
    .pe_defer_threshold  = 50u,
    .max_defers          = 3u,
};

/* True iff the cliff-edge (bad-block-LUT) ESCALATE trigger is met.
 * A zero/invalid capacity is treated as 'LUT full' -> escalate (never divide by zero). */
static bool escalate_condition(const health_telemetry_t *t, const gate_config_t *cfg)
{
    if (t->bbm_lut_capacity == 0u) {
        return true;
    }
    float frac = (float)t->bbm_lut_used / (float)t->bbm_lut_capacity;
    return frac >= cfg->lut_escalate_frac;
}

/* True iff an elevated-wear DEFER trigger is met (before bounded-defer promotion). */
static bool defer_condition(const health_telemetry_t *t, const gate_config_t *cfg)
{
    return (t->ecc_correction_rate >= cfg->ecc_defer_threshold) ||
           (t->pe_fail_count >= cfg->pe_defer_threshold);
}

gate_decision_t health_gate_evaluate(const health_telemetry_t *t,
                                     const gate_config_t *cfg,
                                     uint32_t defers_so_far)
{
    if (cfg == NULL) {
        cfg = &HEALTH_GATE_DEFAULT_CONFIG;
    }

    /* 1. Cliff-edge: bad-block LUT near full -> hard stop. */
    if (escalate_condition(t, cfg)) {
        return GATE_ESCALATE;
    }

    /* 2. Elevated wear -> defer, unless we've already deferred too many times. */
    if (defer_condition(t, cfg)) {
        if (defers_so_far >= cfg->max_defers) {
            return GATE_ESCALATE;   /* bounded-defer promotion */
        }
        return GATE_DEFER;
    }

    /* 3. Healthy. */
    return GATE_ADMIT;
}

const char *gate_decision_str(gate_decision_t d)
{
    switch (d) {
        case GATE_ADMIT:    return "GATE_ADMIT";
        case GATE_DEFER:    return "GATE_DEFER";
        case GATE_ESCALATE: return "GATE_ESCALATE";
        default:            return "GATE_UNKNOWN";
    }
}

/* ------------------------------------------------------------------------- *
 *  Parity self-test -- mirror of gate_test_vectors.json (repo root).
 *  If you edit the JSON, edit this array too (and gate.py stays the source of
 *  truth for the logic). tests/test_gate_parity.py checks the Python side.
 * ------------------------------------------------------------------------- */
typedef struct {
    const char        *name;
    health_telemetry_t t;
    uint32_t           defers_so_far;
    gate_config_t      cfg;       /* full config for the case (defaults pre-filled) */
    gate_decision_t    expected;
} gate_vector_t;

/* default_config from the JSON, reused by most cases. */
#define DC { .lut_escalate_frac = 0.8f, .ecc_defer_threshold = 0.02f, \
             .pe_defer_threshold = 50u, .max_defers = 3u }

static const gate_vector_t kVectors[] = {
    { "healthy_admit",
      { 0.0f, 0, 20, 0 }, 0, DC, GATE_ADMIT },
    { "lightly_worn_still_admit",
      { 0.01f, 4, 20, 10 }, 0, DC, GATE_ADMIT },
    { "ecc_at_threshold_defers",
      { 0.02f, 2, 20, 0 }, 0, DC, GATE_DEFER },
    { "ecc_above_threshold_defers",
      { 0.05f, 2, 20, 0 }, 0, DC, GATE_DEFER },
    { "pe_fail_at_threshold_defers",
      { 0.0f, 1, 20, 50 }, 0, DC, GATE_DEFER },
    { "pe_fail_above_threshold_defers",
      { 0.0f, 1, 20, 120 }, 0, DC, GATE_DEFER },
    { "lut_at_escalate_frac_escalates",
      { 0.0f, 16, 20, 0 }, 0, DC, GATE_ESCALATE },
    { "lut_above_escalate_frac_escalates",
      { 0.0f, 19, 20, 0 }, 0, DC, GATE_ESCALATE },
    { "escalate_dominates_defer_when_both_trip",
      { 0.9f, 18, 20, 999 }, 0, DC, GATE_ESCALATE },
    { "bounded_defer_below_max_still_defers",
      { 0.05f, 2, 20, 0 }, 2, DC, GATE_DEFER },
    { "bounded_defer_at_max_promotes_to_escalate",
      { 0.05f, 2, 20, 0 }, 3, DC, GATE_ESCALATE },
    { "bounded_defer_promotion_does_not_affect_admit",
      { 0.0f, 0, 20, 0 }, 9, DC, GATE_ADMIT },
    { "custom_config_lower_lut_frac_escalates_earlier",
      { 0.0f, 10, 20, 0 }, 0,
      { .lut_escalate_frac = 0.5f, .ecc_defer_threshold = 0.02f,
        .pe_defer_threshold = 50u, .max_defers = 3u }, GATE_ESCALATE },
    { "custom_config_higher_ecc_threshold_admits",
      { 0.05f, 2, 20, 0 }, 0,
      { .lut_escalate_frac = 0.8f, .ecc_defer_threshold = 0.10f,
        .pe_defer_threshold = 50u, .max_defers = 3u }, GATE_ADMIT },
    { "zero_capacity_guard_treated_as_full_escalates",
      { 0.0f, 0, 0, 0 }, 0, DC, GATE_ESCALATE },
};

bool health_gate_selftest(void)
{
    const size_t n = sizeof(kVectors) / sizeof(kVectors[0]);
    size_t passed = 0;
    for (size_t i = 0; i < n; ++i) {
        const gate_vector_t *v = &kVectors[i];
        gate_decision_t got = health_gate_evaluate(&v->t, &v->cfg, v->defers_so_far);
        if (got == v->expected) {
            passed++;
        } else {
            GATE_LOGE("PARITY FAIL [%s]: expected %s, got %s",
                      v->name, gate_decision_str(v->expected), gate_decision_str(got));
        }
    }
    GATE_LOGI("health_gate_selftest: %u/%u vectors passed", (unsigned)passed, (unsigned)n);
    return passed == n;
}
