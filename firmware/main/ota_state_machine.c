/*
 * ota_state_machine.c -- transition function + runner.
 *
 * Reference firmware (targets ESP-IDF; not compiled in this repo). The transition table
 * in ota_sm_next() is pure and is the figure drawn in the paper. ota_sm_run() drives it
 * using the operation hooks and runs the health gate at the HEALTH_GATE state.
 */
#include "ota_state_machine.h"

#include <assert.h>
#include "esp_log.h"

static const char *TAG = "ota_sm";

/* PRE-WRITE invariant, enforced at compile time: the health gate is the formal step
 * BEFORE the partition write. This ordering is the core distinction from post-write
 * canary/validation prior art. If someone reorders the state enum, this fails to build. */
_Static_assert(OTA_VERIFY_SIGNATURE < OTA_HEALTH_GATE,
               "gate must come after signature verification");
_Static_assert(OTA_HEALTH_GATE < OTA_WRITE_PARTITION_B,
               "PRE-WRITE invariant: HEALTH_GATE must precede WRITE_PARTITION_B");

const char *ota_state_str(ota_state_t s)
{
    switch (s) {
        case OTA_IDLE:             return "IDLE";
        case OTA_DOWNLOADING:      return "DOWNLOADING";
        case OTA_VERIFY_SIGNATURE: return "VERIFY_SIGNATURE";
        case OTA_HEALTH_GATE:      return "HEALTH_GATE";
        case OTA_WRITE_PARTITION_B:return "WRITE_PARTITION_B";
        case OTA_SET_BOOT_FLAG:    return "SET_BOOT_FLAG";
        case OTA_REBOOT:           return "REBOOT";
        case OTA_VALIDATE_BOOT:    return "VALIDATE_BOOT";
        case OTA_COMMIT:           return "COMMIT";
        case OTA_ABORT:            return "ABORT";
        case OTA_DEFERRED:         return "DEFERRED";
        case OTA_ESCALATED:        return "ESCALATED";
        case OTA_ROLLBACK:         return "ROLLBACK";
        default:                   return "UNKNOWN";
    }
}

const char *ota_event_str(ota_event_t e)
{
    switch (e) {
        case EV_START:         return "START";
        case EV_DOWNLOAD_OK:   return "DOWNLOAD_OK";
        case EV_DOWNLOAD_FAIL: return "DOWNLOAD_FAIL";
        case EV_SIG_OK:        return "SIG_OK";
        case EV_SIG_FAIL:      return "SIG_FAIL";
        case EV_GATE_ADMIT:    return "GATE_ADMIT";
        case EV_GATE_DEFER:    return "GATE_DEFER";
        case EV_GATE_ESCALATE: return "GATE_ESCALATE";
        case EV_WRITE_OK:      return "WRITE_OK";
        case EV_WRITE_FAIL:    return "WRITE_FAIL";
        case EV_BOOTFLAG_OK:   return "BOOTFLAG_OK";
        case EV_REBOOTED:      return "REBOOTED";
        case EV_VALIDATE_OK:   return "VALIDATE_OK";
        case EV_VALIDATE_FAIL: return "VALIDATE_FAIL";
        default:               return "UNKNOWN";
    }
}

ota_state_t ota_sm_next(ota_state_t s, ota_event_t e)
{
    ota_state_t next = s;
    switch (s) {
        case OTA_IDLE:
            if (e == EV_START) next = OTA_DOWNLOADING;
            break;
        case OTA_DOWNLOADING:
            if (e == EV_DOWNLOAD_OK)        next = OTA_VERIFY_SIGNATURE;
            else if (e == EV_DOWNLOAD_FAIL) next = OTA_ABORT;
            break;
        case OTA_VERIFY_SIGNATURE:
            if (e == EV_SIG_OK)        next = OTA_HEALTH_GATE;  /* gate is the next step */
            else if (e == EV_SIG_FAIL) next = OTA_ABORT;
            break;
        case OTA_HEALTH_GATE:
            if (e == EV_GATE_ADMIT)         next = OTA_WRITE_PARTITION_B;
            else if (e == EV_GATE_DEFER)    next = OTA_DEFERRED;
            else if (e == EV_GATE_ESCALATE) next = OTA_ESCALATED;
            break;
        case OTA_WRITE_PARTITION_B:
            if (e == EV_WRITE_OK)        next = OTA_SET_BOOT_FLAG;
            else if (e == EV_WRITE_FAIL) next = OTA_ROLLBACK;  /* write failed -> stay on A */
            break;
        case OTA_SET_BOOT_FLAG:
            if (e == EV_BOOTFLAG_OK) next = OTA_REBOOT;
            break;
        case OTA_REBOOT:
            if (e == EV_REBOOTED) next = OTA_VALIDATE_BOOT;
            break;
        case OTA_VALIDATE_BOOT:
            if (e == EV_VALIDATE_OK)        next = OTA_COMMIT;
            else if (e == EV_VALIDATE_FAIL) next = OTA_ROLLBACK;
            break;
        default:
            /* terminal states (COMMIT/ABORT/DEFERRED/ESCALATED/ROLLBACK): no transitions */
            break;
    }

    if (next == s && !(s == OTA_COMMIT || s == OTA_ABORT || s == OTA_DEFERRED ||
                       s == OTA_ESCALATED || s == OTA_ROLLBACK)) {
        ESP_LOGW(TAG, "unhandled transition: state=%s event=%s (no-op)",
                 ota_state_str(s), ota_event_str(e));
    } else {
        ESP_LOGI(TAG, "transition: %s --%s--> %s",
                 ota_state_str(s), ota_event_str(e), ota_state_str(next));
    }
    return next;
}

/* ---- default stub hooks (override for real builds) ---------------------- */
static bool stub_true(void *u)  { (void)u; return true; }
static void stub_notify(void *u, ota_state_t terminal, const health_telemetry_t *t)
{
    (void)u;
    ESP_LOGW(TAG, "[fleet-controller stub] terminal=%s  telemetry{ecc=%.4f lut=%u/%u pe=%u}",
             ota_state_str(terminal),
             t ? t->ecc_correction_rate : 0.0f,
             t ? t->bbm_lut_used : 0, t ? t->bbm_lut_capacity : 0,
             t ? (unsigned)t->pe_fail_count : 0);
}

void ota_sm_init(ota_ctx_t *ctx, telemetry_ctx_t *telemetry, const gate_config_t *gate_cfg)
{
    ctx->state = OTA_IDLE;
    ctx->telemetry = telemetry;
    ctx->gate_cfg = gate_cfg ? *gate_cfg : HEALTH_GATE_DEFAULT_CONFIG;
    /* Bounded deferral only works if the count outlives this attempt and a reboot. */
    if (telemetry_load_defers(&ctx->defers_so_far) != ESP_OK) {
        ESP_LOGW(TAG, "could not load defers_so_far from NVS -- starting at 0");
        ctx->defers_so_far = 0;
    }
    ctx->last_decision = GATE_ADMIT;
    ctx->write_reached = false;
    ctx->last_verify_error = 0;
    ctx->last_verify_detail = NULL;
    ctx->last_boot_verdict = 0;
    ctx->hooks.download = stub_true;
    ctx->hooks.verify_signature = stub_true;
    ctx->hooks.write_partition_b = stub_true;
    ctx->hooks.set_boot_flag = stub_true;
    ctx->hooks.validate_boot = stub_true;
    ctx->hooks.notify_fleet_controller = stub_notify;
    ctx->hooks.user = NULL;
}

/* Run the health gate at the HEALTH_GATE state; returns the corresponding event. */
static ota_event_t run_gate(ota_ctx_t *ctx)
{
    /* PRE-WRITE invariant (runtime): the gate must never be evaluated once the write
     * state has been reached. assert() catches it in debug builds; the release-path
     * guard fails safe (ESCALATE, no write) and logs the violation. */
    assert(!ctx->write_reached && "PRE-WRITE invariant: gate called after WRITE_PARTITION_B");
    if (ctx->write_reached) {
        ESP_LOGE(TAG, "PRE-WRITE VIOLATION: gate invoked after write state -- forbidden; "
                      "failing safe with ESCALATE");
        return EV_GATE_ESCALATE;
    }
    assert(ctx->state == OTA_HEALTH_GATE &&
           "gate may only run in the HEALTH_GATE state");

    health_telemetry_t snap;
    esp_err_t err = telemetry_snapshot(ctx->telemetry, &snap);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "telemetry_snapshot failed: %s -> conservatively ESCALATE",
                 esp_err_to_name(err));
        return EV_GATE_ESCALATE;  /* fail safe: do not write on unreadable telemetry */
    }
    ctx->last_snapshot = snap;
    gate_decision_t d = health_gate_evaluate(&snap, &ctx->gate_cfg, ctx->defers_so_far);
    ctx->last_decision = d;
    /* [PRE-WRITE] marker: this decision happened BEFORE any partition-B write. */
    ESP_LOGI(TAG, "[PRE-WRITE] gate decision: %s  telemetry{ecc=%.4f lut=%u/%u pe=%u defers=%u}",
             gate_decision_str(d), snap.ecc_correction_rate,
             snap.bbm_lut_used, snap.bbm_lut_capacity,
             (unsigned)snap.pe_fail_count, (unsigned)ctx->defers_so_far);
    switch (d) {
        case GATE_ADMIT:    return EV_GATE_ADMIT;
        case GATE_DEFER:
            ctx->defers_so_far++;
            if (telemetry_save_defers(ctx->defers_so_far) != ESP_OK) {
                ESP_LOGE(TAG, "failed to persist defers_so_far=%u -- deferral bound not durable",
                         (unsigned)ctx->defers_so_far);
            }
            return EV_GATE_DEFER;
        case GATE_ESCALATE: return EV_GATE_ESCALATE;
        default:            return EV_GATE_ESCALATE;
    }
}

ota_state_t ota_sm_run(ota_ctx_t *ctx)
{
    ctx->state = ota_sm_next(ctx->state, EV_START);  /* IDLE -> DOWNLOADING */

    while (1) {
        switch (ctx->state) {
            case OTA_DOWNLOADING:
                ctx->state = ota_sm_next(ctx->state,
                    ctx->hooks.download(ctx->hooks.user) ? EV_DOWNLOAD_OK : EV_DOWNLOAD_FAIL);
                break;
            case OTA_VERIFY_SIGNATURE: {
                /* Authenticity + freshness. A rejection here costs zero flash: the
                 * manifest-first flow means nothing has been written yet. */
                bool sig_ok = ctx->hooks.verify_signature(ctx->hooks.user);
                if (!sig_ok) {
                    ESP_LOGE(TAG, "image REJECTED at VERIFY_SIGNATURE: code=%d (%s) "
                                  "-- no flash written, no P/E cycles spent",
                             ctx->last_verify_error,
                             ctx->last_verify_detail ? ctx->last_verify_detail : "unspecified");
                }
                ctx->state = ota_sm_next(ctx->state, sig_ok ? EV_SIG_OK : EV_SIG_FAIL);
                break;
            }
            case OTA_HEALTH_GATE:
                ctx->state = ota_sm_next(ctx->state, run_gate(ctx));
                break;
            case OTA_WRITE_PARTITION_B:
                /* Point of no return for the PRE-WRITE invariant: from here on the gate
                 * must never run again in this update attempt. */
                ctx->write_reached = true;
                ctx->state = ota_sm_next(ctx->state,
                    ctx->hooks.write_partition_b(ctx->hooks.user) ? EV_WRITE_OK : EV_WRITE_FAIL);
                break;
            case OTA_SET_BOOT_FLAG:
                ctx->state = ota_sm_next(ctx->state,
                    ctx->hooks.set_boot_flag(ctx->hooks.user) ? EV_BOOTFLAG_OK : EV_WRITE_FAIL);
                break;
            case OTA_REBOOT:
                /* A real device reboots here; in this reference runner we proceed. */
                ctx->state = ota_sm_next(ctx->state, EV_REBOOTED);
                break;
            case OTA_VALIDATE_BOOT: {
                /* Post-write hard vetoes (boot success / reset loop / app success rate).
                 * Failure here means the new image is live but unhealthy -> ROLLBACK. */
                bool boot_ok = ctx->hooks.validate_boot(ctx->hooks.user);
                if (!boot_ok) {
                    ESP_LOGE(TAG, "post-write validation FAILED: verdict=%d -> ROLLBACK",
                             ctx->last_boot_verdict);
                }
                ctx->state = ota_sm_next(ctx->state, boot_ok ? EV_VALIDATE_OK : EV_VALIDATE_FAIL);
                break;
            }
            /* terminal states */
            case OTA_ESCALATED:
                ctx->hooks.notify_fleet_controller(ctx->hooks.user, OTA_ESCALATED, &ctx->last_snapshot);
                return ctx->state;
            case OTA_DEFERRED:
                ctx->hooks.notify_fleet_controller(ctx->hooks.user, OTA_DEFERRED, &ctx->last_snapshot);
                return ctx->state;
            case OTA_COMMIT:
                /* The only place the deferral count is cleared: the device actually took
                 * an update. ADMIT alone is not enough -- a write that rolls back must not
                 * reset the bound. */
                if (ctx->defers_so_far != 0) {
                    ctx->defers_so_far = 0;
                    if (telemetry_save_defers(0) != ESP_OK) {
                        ESP_LOGE(TAG, "failed to clear defers_so_far after COMMIT");
                    }
                }
                return ctx->state;
            case OTA_ABORT:
            case OTA_ROLLBACK:
                return ctx->state;
            default:
                ESP_LOGE(TAG, "unexpected state %s in runner", ota_state_str(ctx->state));
                return ctx->state;
        }
    }
}
