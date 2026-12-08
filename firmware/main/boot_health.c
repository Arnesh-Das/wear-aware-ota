/*
 * boot_health.c -- post-write validation signal collection + the COMMIT/ROLLBACK vetoes.
 *
 * See boot_health.h. The counters live in RAM except the consecutive-abnormal-reset
 * count, which must survive the resets it is counting and therefore lives in NVS.
 */
#include "boot_health.h"

#include <string.h>
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "nvs.h"

static const char *TAG = "boot_health";

const boot_health_config_t BOOT_HEALTH_DEFAULT_CONFIG = {
    .max_consecutive_abnormal_resets = 3u,
    .min_app_success_rate            = 0.80f,
    .min_app_ops_for_rate            = 10u,
};

static boot_health_t s_state;

const char *boot_health_verdict_str(boot_health_verdict_t v)
{
    switch (v) {
        case BOOT_HEALTH_OK:               return "OK";
        case BOOT_HEALTH_VETO_NO_BOOT:     return "VETO_NO_BOOT";
        case BOOT_HEALTH_VETO_RESET_LOOP:  return "VETO_RESET_LOOP";
        case BOOT_HEALTH_VETO_APP_FAILURE: return "VETO_APP_FAILURE";
        default:                           return "UNKNOWN";
    }
}

static uint32_t nvs_read_u32(const char *key)
{
    nvs_handle_t h;
    if (nvs_open(BOOT_HEALTH_NVS_NAMESPACE, NVS_READONLY, &h) != ESP_OK) {
        return 0;
    }
    uint32_t v = 0;
    if (nvs_get_u32(h, key, &v) != ESP_OK) {
        v = 0;
    }
    nvs_close(h);
    return v;
}

static esp_err_t nvs_write_u32(const char *key, uint32_t v)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(BOOT_HEALTH_NVS_NAMESPACE, NVS_READWRITE, &h);
    if (err != ESP_OK) {
        return err;
    }
    err = nvs_set_u32(h, key, v);
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    nvs_close(h);
    return err;
}

/* True for reset reasons that indicate the previous boot failed rather than ended. */
static bool reset_reason_is_abnormal(esp_reset_reason_t r)
{
    switch (r) {
        case ESP_RST_PANIC:     /* unhandled exception / abort()      */
        case ESP_RST_INT_WDT:   /* interrupt watchdog                 */
        case ESP_RST_TASK_WDT:  /* task watchdog                      */
        case ESP_RST_WDT:       /* other watchdog                     */
        case ESP_RST_BROWNOUT:  /* supply sag -- often mid-write      */
            return true;
        default:
            return false;
    }
}

/* Heap allocation failures are a graded regression signal, not a veto: a new image that
 * leaks will usually also trip the watchdog or fail its app operations. */
static void IRAM_ATTR on_alloc_failed(size_t size, uint32_t caps, const char *fn)
{
    (void)size; (void)caps; (void)fn;
    s_state.heap_alloc_failures++;
}

esp_err_t boot_health_init(void)
{
    memset(&s_state, 0, sizeof(s_state));

    esp_reset_reason_t reason = esp_reset_reason();
    uint32_t resets = nvs_read_u32(BOOT_HEALTH_KEY_RESETS);

    if (reset_reason_is_abnormal(reason)) {
        resets++;
        (void)nvs_write_u32(BOOT_HEALTH_KEY_RESETS, resets);
        ESP_LOGW(TAG, "abnormal reset (reason=%d) -- consecutive count now %u",
                 (int)reason, (unsigned)resets);
    } else {
        ESP_LOGI(TAG, "clean reset (reason=%d), consecutive abnormal count=%u",
                 (int)reason, (unsigned)resets);
    }
    s_state.consecutive_abnormal_resets = resets;

    /* Mark this boot as unvalidated until the app calls boot_health_mark_boot_ok(). */
    (void)nvs_write_u32(BOOT_HEALTH_KEY_PENDING, 1u);

    esp_err_t err = heap_caps_register_failed_alloc_callback(on_alloc_failed);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "could not register heap failure hook: %s", esp_err_to_name(err));
    }
    return ESP_OK;
}

void boot_health_mark_boot_ok(void)
{
    s_state.boot_completed = true;
    s_state.boot_time_ms = (uint32_t)(esp_timer_get_time() / 1000);
    s_state.consecutive_abnormal_resets = 0;
    (void)nvs_write_u32(BOOT_HEALTH_KEY_RESETS, 0u);
    (void)nvs_write_u32(BOOT_HEALTH_KEY_PENDING, 0u);
    ESP_LOGI(TAG, "boot validated after %u ms -- reset counter cleared",
             (unsigned)s_state.boot_time_ms);
}

void boot_health_note_app_result(bool ok)
{
    s_state.app_ops_total++;
    if (!ok) {
        s_state.app_ops_failed++;
    }
}

void boot_health_note_ota_duration(uint32_t ms)
{
    s_state.ota_duration_ms = ms;
}

void boot_health_snapshot(boot_health_t *out)
{
    if (out == NULL) {
        return;
    }
    s_state.min_free_heap = (uint32_t)esp_get_minimum_free_heap_size();
    *out = s_state;
}

boot_health_verdict_t boot_health_check(const boot_health_config_t *cfg)
{
    if (cfg == NULL) {
        cfg = &BOOT_HEALTH_DEFAULT_CONFIG;
    }

    /* Veto 1: the application never reached its healthy checkpoint. */
    if (!s_state.boot_completed) {
        ESP_LOGE(TAG, "VETO: boot checkpoint never reached -> ROLLBACK");
        return BOOT_HEALTH_VETO_NO_BOOT;
    }

    /* Veto 2: reset loop. Checked even after a successful boot, because the counter
     * reflects how many times this image already failed before finally coming up. */
    if (s_state.consecutive_abnormal_resets >= cfg->max_consecutive_abnormal_resets) {
        ESP_LOGE(TAG, "VETO: %u consecutive abnormal resets (limit %u) -> ROLLBACK",
                 (unsigned)s_state.consecutive_abnormal_resets,
                 (unsigned)cfg->max_consecutive_abnormal_resets);
        return BOOT_HEALTH_VETO_RESET_LOOP;
    }

    /* Veto 3: application success rate, once we have a large enough sample to judge. */
    if (s_state.app_ops_total >= cfg->min_app_ops_for_rate) {
        uint32_t ok_ops = s_state.app_ops_total - s_state.app_ops_failed;
        float rate = (float)ok_ops / (float)s_state.app_ops_total;
        if (rate < cfg->min_app_success_rate) {
            ESP_LOGE(TAG, "VETO: app success rate %.3f below floor %.3f -> ROLLBACK",
                     rate, cfg->min_app_success_rate);
            return BOOT_HEALTH_VETO_APP_FAILURE;
        }
    }

    ESP_LOGI(TAG, "post-write validation passed (resets=%u ops=%u/%u heap_fail=%u) -> COMMIT",
             (unsigned)s_state.consecutive_abnormal_resets,
             (unsigned)(s_state.app_ops_total - s_state.app_ops_failed),
             (unsigned)s_state.app_ops_total,
             (unsigned)s_state.heap_alloc_failures);
    return BOOT_HEALTH_OK;
}
