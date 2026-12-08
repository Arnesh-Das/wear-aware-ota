/*
 * boot_health.h -- post-write validation signals and the COMMIT/ROLLBACK vetoes.
 *
 * Where health_gate.c protects flash endurance BEFORE the write, this module protects
 * the device AFTER it: it decides whether a freshly-booted image is healthy enough to
 * COMMIT, or must be rolled back to partition A. It is the substance behind the
 * OTA_VALIDATE_BOOT state.
 *
 * TWO CLASSES OF SIGNAL (see docs/parameters.md)
 * ----------------------------------------------
 *  HARD VETOES -- boolean, cannot be averaged away by a good score:
 *      1. boot success       -- the app never reached its healthy checkpoint
 *      2. watchdog/reset loop-- N consecutive abnormal resets (WDT, panic, brownout)
 *      3. app success rate   -- below the configured floor over the sample window
 *  GRADED -- fed to health_score.c for ranking, never able to override a veto:
 *      heap allocation failures, boot time, min free heap, OTA duration.
 *
 * The reset-loop counter is the important one: a new image that panics on boot would
 * otherwise reboot forever. The counter lives in NVS so it survives the very resets it
 * is counting, and is cleared only once the app proves itself via
 * boot_health_mark_boot_ok().
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

#define BOOT_HEALTH_NVS_NAMESPACE  "shota"
#define BOOT_HEALTH_KEY_RESETS     "abn_resets"
#define BOOT_HEALTH_KEY_PENDING    "boot_pending"

/* Snapshot of every post-write signal we collect. */
typedef struct {
    bool     boot_completed;              /* app reached its healthy checkpoint        */
    uint32_t consecutive_abnormal_resets; /* WDT/panic/brownout resets in a row        */
    uint32_t app_ops_total;               /* application operations attempted          */
    uint32_t app_ops_failed;              /* of those, how many failed                 */
    uint32_t heap_alloc_failures;         /* failed allocations since boot             */
    uint32_t boot_time_ms;                /* boot -> healthy checkpoint                */
    uint32_t min_free_heap;               /* low-water mark, bytes                     */
    uint32_t ota_duration_ms;             /* last OTA write duration (0 if unknown)    */
} boot_health_t;

/* Veto thresholds. Defaults in BOOT_HEALTH_DEFAULT_CONFIG. */
typedef struct {
    uint32_t max_consecutive_abnormal_resets; /* veto at or above this            */
    float    min_app_success_rate;            /* veto below this (0..1)           */
    uint32_t min_app_ops_for_rate;            /* ignore the rate below this sample */
} boot_health_config_t;

extern const boot_health_config_t BOOT_HEALTH_DEFAULT_CONFIG;

/* Why validation failed -- logged and reported to the fleet controller. */
typedef enum {
    BOOT_HEALTH_OK = 0,
    BOOT_HEALTH_VETO_NO_BOOT,      /* checkpoint never reached                   */
    BOOT_HEALTH_VETO_RESET_LOOP,   /* too many consecutive abnormal resets       */
    BOOT_HEALTH_VETO_APP_FAILURE,  /* application success rate under the floor    */
} boot_health_verdict_t;

const char *boot_health_verdict_str(boot_health_verdict_t v);

/*
 * Call once, early in app_main, BEFORE anything else can crash. Reads the reset reason:
 * an abnormal reason increments the persistent consecutive-reset counter, a clean
 * power-on/software reset leaves it alone. Also registers the heap-failure hook.
 */
esp_err_t boot_health_init(void);

/*
 * Call when the application has proved itself (services up, first work item done).
 * Clears the abnormal-reset counter and records the boot time. Until this is called,
 * the device is considered to be in an unvalidated boot.
 */
void boot_health_mark_boot_ok(void);

/* Application-level outcome accounting -- drives the app success rate. */
void boot_health_note_app_result(bool ok);

/* Record how long the last partition write took (a graded degradation signal). */
void boot_health_note_ota_duration(uint32_t ms);

/* Current snapshot of all post-write signals. */
void boot_health_snapshot(boot_health_t *out);

/*
 * Evaluate the three hard vetoes. Returns BOOT_HEALTH_OK to COMMIT; anything else means
 * ROLLBACK. Pass NULL for `cfg` to use BOOT_HEALTH_DEFAULT_CONFIG.
 */
boot_health_verdict_t boot_health_check(const boot_health_config_t *cfg);

#ifdef __cplusplus
}
#endif
