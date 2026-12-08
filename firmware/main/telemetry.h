/*
 * telemetry.h -- collects the three wear signals and builds the gate's input struct.
 *
 * Responsibilities:
 *   - maintain a rolling ECC-correction rate (corrections per N reads),
 *   - count cumulative P-FAIL + E-FAIL events and PERSIST that counter to NVS so it
 *     survives reboot (~8 bytes, brief section 2),
 *   - read the bad-block-LUT fullness,
 *   - assemble a health_telemetry_t for health_gate_evaluate().
 */
#pragma once

#include <stdint.h>
#include "esp_err.h"
#include "w25n01_driver.h"
#include "health_gate.h"

#ifdef __cplusplus
extern "C" {
#endif

/* NVS namespace/key for the persistent P/E-fail counter. */
#define TELEMETRY_NVS_NAMESPACE "shota"
#define TELEMETRY_NVS_KEY_PEFAIL "pe_fail_cnt"
/* NVS key for the bounded-deferral counter. It must survive reboots: a counter held only in
 * RAM restarts at 0 on every update attempt, so a worn device could defer forever. It is
 * cleared only on COMMIT (see ota_state_machine.c), never on ADMIT -- an admitted update
 * that then rolls back must not hand the device a fresh allowance of deferrals. */
#define TELEMETRY_NVS_KEY_DEFERS "defers_cnt"

/*
 * Program/erase latency accumulators -- LOGGED ONLY (docs/parameters.md layer 4).
 *
 * In theory program time rises as cells wear, because more program pulses are needed.
 * In practice, timing measured from the host showed no measurable wear: 0.118 us total
 * drift over 200,000 cycles, below the 1 us timer step, and an earlier apparent trend was
 * the board warming up (docs/wear_experiment.md). So these numbers go to the wear-stress
 * CSV for the record and are NOT scored (weight 0 in health_score.c). Revisit only with
 * NAND BUSY-bit timing and a paired thermal control.
 *
 * Deliberately kept OUT of health_telemetry_t: that struct is the bit-for-bit parity
 * contract with gate.py and gate_test_vectors.json and must not change.
 */
typedef struct {
    uint32_t prog_last_us;
    uint32_t prog_max_us;
    uint64_t prog_total_us;
    uint32_t prog_count;
    uint32_t erase_last_us;
    uint32_t erase_max_us;
    uint64_t erase_total_us;
    uint32_t erase_count;
} latency_stats_t;

typedef struct {
    w25n01_dev_t *dev;
    uint32_t reads_total;       /* reads observed in the current rolling window          */
    uint32_t reads_corrected;   /* of those, how many triggered ECC correction           */
    uint32_t window;            /* rolling-window size N                                  */
    uint32_t pe_fail_count;     /* cumulative P-FAIL + E-FAIL (loaded from / saved to NVS)*/
    bool inject_enabled;        /* demo/no-NAND: snapshot returns `injected`, not the chip*/
    health_telemetry_t injected;/* synthetic snapshot used when inject_enabled            */
    latency_stats_t lat;        /* tProg / tERASE accumulators (see above)                */
} telemetry_ctx_t;

/* Record one program / erase operation's measured duration in microseconds. */
void telemetry_note_prog_latency(telemetry_ctx_t *ctx, uint32_t us);
void telemetry_note_erase_latency(telemetry_ctx_t *ctx, uint32_t us);

/* Mean program / erase latency over all recorded operations (0 if none). */
uint32_t telemetry_prog_latency_avg_us(const telemetry_ctx_t *ctx);
uint32_t telemetry_erase_latency_avg_us(const telemetry_ctx_t *ctx);

/* Reset the latency accumulators (used between wear-stress sample windows). */
void telemetry_latency_reset(telemetry_ctx_t *ctx);

/* Initialise; loads the persistent pe_fail_count from NVS (0 if absent). */
esp_err_t telemetry_init(telemetry_ctx_t *ctx, w25n01_dev_t *dev, uint32_t rolling_window);

/* Call after each page read: updates the rolling ECC-correction-rate counters using the
 * chip's ECC status field. */
void telemetry_note_read(telemetry_ctx_t *ctx, w25n01_ecc_status_t ecc);

/* Call after a program/erase operation: if the chip reports P-FAIL/E-FAIL, increments the
 * cumulative counter AND persists it to NVS. Returns the new count. */
uint32_t telemetry_note_pe_result(telemetry_ctx_t *ctx, bool program_failed, bool erase_failed);

/* Current rolling ECC-correction rate (corrected / total in the window; 0 if no reads). */
float telemetry_ecc_rate(const telemetry_ctx_t *ctx);

/* Read the chip now and assemble the gate's input struct. */
esp_err_t telemetry_snapshot(telemetry_ctx_t *ctx, health_telemetry_t *out);

/*
 * Demo / no-NAND bring-up: force telemetry_snapshot() to return `snap` instead of reading
 * the W25N01GV. Lets the gate + OTA state machine be exercised on an ESP32 with no NAND
 * chip attached (the gate logic and PRE-WRITE ordering are real; only the telemetry source
 * is synthetic). Call telemetry_snapshot() normally afterwards; pass a fresh (zeroed) ctx
 * or re-init to return to reading the chip.
 */
void telemetry_inject(telemetry_ctx_t *ctx, const health_telemetry_t *snap);

/* Persist the current pe_fail_count to NVS (called internally on change; exposed for tests). */
esp_err_t telemetry_persist(const telemetry_ctx_t *ctx);

/* Bounded-deferral counter in NVS (0 if never stored). */
esp_err_t telemetry_load_defers(uint32_t *out);
esp_err_t telemetry_save_defers(uint32_t defers_so_far);

#ifdef __cplusplus
}
#endif
