/*
 * health_score.h -- the graded composite health score H.
 *
 * DELIBERATELY SEPARATE FROM health_gate.c. The gate is a bit-for-bit parity contract
 * with simulator/src/gate.py and gate_test_vectors.json; this score is NOT part of that
 * contract and must never be able to change a gate decision. Its Python mirror is
 * simulator/src/health_score.py.
 *
 * WHY A SCORE AT ALL, AND WHY NOT A WEIGHTED SUM
 * ----------------------------------------------
 * A plain weighted sum lets healthy signals mask a lethal one: a device whose bad-block
 * reserve is nearly exhausted would still average out "fine" if its CPU, RAM and network
 * numbers were good. Brick-avoidance therefore stays a hard veto in health_gate.c, and
 * this score covers only the GRADED signals (docs/parameters.md layers 2-3).
 *
 * The combination rule is noisy-OR rather than a sum:
 *
 *     r_i = clip((x_i - nominal_i) / (limit_i - nominal_i), 0, 1)
 *     R   = 1 - PROD_i (1 - w_i * r_i)
 *     H   = 1 - R                                  (1 = healthy, 0 = worst)
 *
 * Noisy-OR is dominated by the WORST signal, so one bad reading cannot be diluted by
 * many good ones -- while still being continuous, bounded, and monotonic. Note that
 * `limit` may be BELOW `nominal` for signals where lower is worse (application success
 * rate, free heap); the same expression handles both directions.
 *
 * H is used for two things only: ranking devices for health-ordered rollout, and
 * thresholding deferral. It never overrides a veto.
 */
#pragma once

#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Graded signals. Ordering is stable and mirrored in health_score.py. */
typedef enum {
    HS_PROG_LATENCY = 0,   /* NAND tProg, microseconds -- LOG ONLY, weight 0 */
    HS_OTA_DURATION,       /* partition write duration, ms                   */
    HS_APP_SUCCESS_RATE,   /* 0..1, lower is worse                           */
    HS_HEAP_FAILURES,      /* failed allocations since boot                   */
    HS_BOOT_TIME,          /* boot -> healthy checkpoint, ms                  */
    HS_TEMPERATURE,        /* degrees C                                       */
    HS_POWER_MA,           /* average current draw, mA                        */
    HS_PACKET_LOSS,        /* 0..1                                            */
    HS_CPU_UTIL,           /* 0..1                                            */
    HS_RAM_UTIL,           /* 0..1                                            */
    HS_NET_LATENCY,        /* ms                                              */
    HS_STORAGE_LIFE_USED,  /* storage self-reported life used, percent        */
    HS_SIGNAL_COUNT
} health_signal_t;

/* Per-signal normalisation and weight. weight 0 disables the signal entirely. */
typedef struct {
    float weight;    /* w_i in [0,1] -- importance from docs/parameters.md    */
    float nominal;   /* value at which risk is 0                              */
    float limit;     /* value at which risk saturates to 1 (may be < nominal) */
} health_signal_spec_t;

/* Default specs, one per health_signal_t, weighted per docs/parameters.md. */
extern const health_signal_spec_t HEALTH_SCORE_DEFAULT_SPECS[HS_SIGNAL_COUNT];

/* One observation set. `valid[i] == false` means "not measured" -- the signal is
 * skipped rather than treated as zero, so an unavailable sensor never fakes health. */
typedef struct {
    float values[HS_SIGNAL_COUNT];
    bool  valid[HS_SIGNAL_COUNT];
} health_observation_t;

/* Clear an observation (all signals invalid). */
void health_observation_init(health_observation_t *obs);

/* Record one signal. */
void health_observation_set(health_observation_t *obs, health_signal_t sig, float value);

/* Normalised risk r_i for one signal (0 = nominal or better, 1 = at/past the limit). */
float health_signal_risk(const health_signal_spec_t *spec, float value);

/*
 * Composite health score H in [0,1] (1 = healthy). `specs` may be NULL for the defaults.
 * With no valid signals the result is 1.0 -- absence of evidence is not evidence of
 * damage, and the hard vetoes are what actually protect the device.
 */
float health_score_compute(const health_observation_t *obs,
                           const health_signal_spec_t *specs);

#ifdef __cplusplus
}
#endif
