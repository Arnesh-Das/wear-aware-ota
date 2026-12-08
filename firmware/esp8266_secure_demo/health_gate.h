/*
 * health_gate.h -- THE health gate (device side).
 *
 * This is the C side of a TWO-implementation contract. The Python mirror is
 * simulator/src/gate.py, and BOTH are validated against the shared, repo-root
 * gate_test_vectors.json. The logic here must stay bit-for-bit identical to the
 * Python gate; health_gate_selftest() runs the (compiled-in) vectors to prove it.
 *
 * The gate is the formal decision step between signature-verification and the
 * partition-B write in the OTA state machine (see ota_state_machine.c). Given a
 * snapshot of flash-wear telemetry it returns ADMIT / DEFER / ESCALATE.
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Mirror of HealthTelemetry in gate.py. This struct shape is one of only two things
 * shared across the firmware/simulator seam (the other is the test vectors). */
typedef struct {
    float    ecc_correction_rate;  /* corrections per N reads, rolling                 */
    uint8_t  bbm_lut_used;         /* entries used in the bad-block LUT                 */
    uint8_t  bbm_lut_capacity;     /* total LUT entries (~20 on the W25N01GV)           */
    uint32_t pe_fail_count;        /* cumulative P-FAIL + E-FAIL events (from NVS)      */
} health_telemetry_t;

/* Mirror of GateConfig in gate.py. All thresholds configurable; nothing hardcoded.
 * The defaults in HEALTH_GATE_DEFAULT_CONFIG MUST equal default_config in
 * gate_test_vectors.json and DEFAULT_CONFIG in gate.py. */
typedef struct {
    float    lut_escalate_frac;    /* escalate when LUT this full (fraction of cap)     */
    float    ecc_defer_threshold;  /* defer when rolling ECC correction rate >= this    */
    uint32_t pe_defer_threshold;   /* defer when cumulative P/E-fail count >= this       */
    uint32_t max_defers;           /* promote DEFER -> ESCALATE once this many defers    */
} gate_config_t;

/* Mirror of GateDecision. Integer values are stable and match the test-vector strings
 * by position (ADMIT/DEFER/ESCALATE). */
typedef enum {
    GATE_ADMIT    = 0,
    GATE_DEFER    = 1,
    GATE_ESCALATE = 2,
} gate_decision_t;

/* Canonical default thresholds (== gate.py defaults == vectors default_config). */
extern const gate_config_t HEALTH_GATE_DEFAULT_CONFIG;

/*
 * Evaluate the gate. Pure function: no side effects, deterministic.
 *
 *   t              telemetry snapshot that produced the decision
 *   cfg            thresholds (pass &HEALTH_GATE_DEFAULT_CONFIG for defaults)
 *   defers_so_far  how many times this device has already been deferred; once it
 *                  reaches cfg->max_defers, an otherwise-DEFER decision is promoted to
 *                  ESCALATE (bounded deferral: a worn device cannot skip patches forever)
 *
 * ESCALATE dominates DEFER dominates ADMIT.
 */
gate_decision_t health_gate_evaluate(const health_telemetry_t *t,
                                     const gate_config_t *cfg,
                                     uint32_t defers_so_far);

/* Human-readable decision name ("GATE_ADMIT" etc.) -- matches the vector strings. */
const char *gate_decision_str(gate_decision_t d);

/*
 * Run the compiled-in parity vectors (mirrored from gate_test_vectors.json) and log
 * each case. Returns true iff every case matches. Call this once at boot; a failure
 * means the C gate has drifted from the shared contract and must not ship.
 */
bool health_gate_selftest(void);

#ifdef __cplusplus
}
#endif
