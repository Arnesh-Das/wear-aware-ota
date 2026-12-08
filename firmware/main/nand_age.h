/*
 * nand_age.h -- accelerated aging of the W25N01GV until it wears out, with bad-block
 * management. Replaces the generic wear_stress loop for this chip.
 *
 * Every run cycle erases, programs (64 pages) and reads back each ACTIVE block once, so all
 * active blocks age together. When a block fails -- P-FAIL, E-FAIL, or a page the ECC could
 * not correct -- it is retired through nand_bbm (A1h link to a spare, using one reserve
 * entry) and a fresh block from the pool takes its place. The run stops when:
 *   - a block fails and the reserve is already 20/20 (it could not be remapped: on a real
 *     device this is the failure that bricks it), or
 *   - no fresh blocks are left in the pool, or
 *   - max_cycles is reached (0 = no limit).
 *
 * Output (115200 baud), readable by tools/capture_wear_run.py:
 *   "# ..." event lines (RETIRED, BLOCK FAILED, RESERVE EXHAUSTED, ARMED, run complete)
 *   one CSV header line starting "cycle," then one row per sample (NAND_AGE_CSV_HEADER).
 * Progress is saved to NVS at every sample, so a reset (power glitch, or opening the serial
 * port) resumes the run instead of restarting it.
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "w25n01_driver.h"
#include "telemetry.h"

#ifdef __cplusplus
extern "C" {
#endif

/* First 9 columns = the existing chip-log schema read by simulator/src/calibration.py. */
#define NAND_AGE_CSV_HEADER \
    "cycle,ecc_correction_rate,bbm_lut_used,bbm_lut_capacity,pe_fail_count," \
    "prog_latency_us,erase_latency_us,prog_max_us,erase_max_us," \
    "ecc_uncorrectable_reads,blocks_retired,lut_full,oldest_block_cycles," \
    "gate_default,gate_operating"

#define NAND_AGE_MAX_SLOTS 8

typedef struct {
    w25n01_dev_t    *dev;
    telemetry_ctx_t *telemetry;
    uint32_t pool_first;    /* blocks aged: pool_first .. pool_first + pool_count - 1      */
    uint32_t pool_count;
    uint32_t slots;         /* blocks aged at the same time (1..NAND_AGE_MAX_SLOTS)        */
    uint32_t sample_every;  /* CSV row every this many run cycles                          */
    uint32_t max_cycles;    /* 0 = until the reserve is exhausted or the pool is empty     */
    bool     fresh_start;   /* true = ignore saved progress (only for a NEW chip)          */
} nand_age_cfg_t;

/* Run the aging loop. Returns when the run is complete (see above). */
esp_err_t nand_age_run(const nand_age_cfg_t *cfg);

#ifdef __cplusplus
}
#endif
