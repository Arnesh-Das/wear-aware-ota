/*
 * ota_state_machine.h -- the A/B secure OTA update state machine.
 *
 * Modeled as an explicit state enum + a pure transition function (ota_sm_next), so the
 * machine is inspectable and is exactly what the paper draws. The HEALTH_GATE state is
 * the formal step between signature verification and the partition-B write.
 *
 * Happy path:
 *   IDLE -> DOWNLOADING -> VERIFY_SIGNATURE -> HEALTH_GATE -> WRITE_PARTITION_B
 *        -> SET_BOOT_FLAG -> REBOOT -> VALIDATE_BOOT -> COMMIT
 * Failure transitions:
 *   signature fail        -> ABORT      (reject image)
 *   gate DEFER            -> DEFERRED   (schedule retry, increment defer counter)
 *   gate ESCALATE         -> ESCALATED  (notify fleet controller stub, do not write)
 *   boot validation fail  -> ROLLBACK   (revert to partition A)
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"
#include "telemetry.h"
#include "health_gate.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    OTA_IDLE = 0,
    OTA_DOWNLOADING,
    OTA_VERIFY_SIGNATURE,
    OTA_HEALTH_GATE,
    OTA_WRITE_PARTITION_B,
    OTA_SET_BOOT_FLAG,
    OTA_REBOOT,
    OTA_VALIDATE_BOOT,
    OTA_COMMIT,
    /* terminal/failure states */
    OTA_ABORT,
    OTA_DEFERRED,
    OTA_ESCALATED,
    OTA_ROLLBACK,
} ota_state_t;

typedef enum {
    EV_START = 0,
    EV_DOWNLOAD_OK,
    EV_DOWNLOAD_FAIL,
    EV_SIG_OK,
    EV_SIG_FAIL,
    EV_GATE_ADMIT,
    EV_GATE_DEFER,
    EV_GATE_ESCALATE,
    EV_WRITE_OK,
    EV_WRITE_FAIL,
    EV_BOOTFLAG_OK,
    EV_REBOOTED,
    EV_VALIDATE_OK,
    EV_VALIDATE_FAIL,
} ota_event_t;

const char *ota_state_str(ota_state_t s);
const char *ota_event_str(ota_event_t e);

/* Pure transition function: given a state and an event, return the next state. Logs the
 * transition. Unhandled (state, event) pairs return the state unchanged (a no-op) and log
 * a warning. This is the single source of truth for the diagram. */
ota_state_t ota_sm_next(ota_state_t s, ota_event_t e);

/* Operation hooks. Each returns true on success. Defaults are stubs that log; a real build
 * wires these to esp_https_ota / image signature verification / the W25N01GV write path. */
typedef struct {
    bool (*download)(void *user);
    bool (*verify_signature)(void *user);
    bool (*write_partition_b)(void *user);
    bool (*set_boot_flag)(void *user);
    bool (*validate_boot)(void *user);
    void (*notify_fleet_controller)(void *user, ota_state_t terminal, const health_telemetry_t *t);
    void *user;
} ota_hooks_t;

typedef struct {
    ota_state_t      state;
    telemetry_ctx_t *telemetry;
    gate_config_t    gate_cfg;
    uint32_t         defers_so_far;   /* bounded-defer counter; loaded from NVS at init, saved on
                                         every DEFER, cleared only on COMMIT                 */
    ota_hooks_t      hooks;
    health_telemetry_t last_snapshot; /* telemetry that produced the last gate decision      */
    gate_decision_t  last_decision;
    bool             write_reached;   /* set once WRITE_PARTITION_B is entered; the gate must
                                         NEVER run after this (PRE-WRITE invariant -- the core
                                         distinction from post-write canary prior art)        */
    /* Diagnostics. Held as plain ints so this header stays independent of image_verify.h
     * and boot_health.h; the hook that sets them owns the interpretation:
     *   last_verify_error  <- image_verify_result_t (0 == IMAGE_VERIFY_OK)
     *   last_boot_verdict  <- boot_health_verdict_t (0 == BOOT_HEALTH_OK)
     * A single SIG_FAIL/VALIDATE_FAIL event keeps the transition table (the figure in the
     * paper) unchanged, while the reason survives for the log and the fleet controller. */
    int              last_verify_error;
    const char      *last_verify_detail;  /* static string, never freed */
    int              last_boot_verdict;
} ota_ctx_t;

/* Initialise with default stub hooks (override fields of ctx->hooks afterwards as needed). */
void ota_sm_init(ota_ctx_t *ctx, telemetry_ctx_t *telemetry, const gate_config_t *gate_cfg);

/* Drive one full update attempt from IDLE to a terminal state, calling hooks and running
 * the gate at HEALTH_GATE. Returns the terminal state reached. Every transition is logged. */
ota_state_t ota_sm_run(ota_ctx_t *ctx);

#ifdef __cplusplus
}
#endif
