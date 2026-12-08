/*
 * telemetry.c -- wear-signal collection + NVS persistence of the P/E-fail counter.
 *
 * Reference firmware (targets ESP-IDF; not compiled in this repo).
 */
#include "telemetry.h"

#include <string.h>
#include "esp_log.h"
#include "nvs.h"
#include "nvs_flash.h"

static const char *TAG = "telemetry";

static esp_err_t load_u32(const char *key, uint32_t *out)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(TELEMETRY_NVS_NAMESPACE, NVS_READONLY, &h);
    if (err == ESP_ERR_NVS_NOT_FOUND) {
        *out = 0;
        return ESP_OK;  /* first boot: counter not yet stored */
    }
    if (err != ESP_OK) {
        return err;
    }
    uint32_t v = 0;
    err = nvs_get_u32(h, key, &v);
    if (err == ESP_ERR_NVS_NOT_FOUND) {
        v = 0;
        err = ESP_OK;
    }
    nvs_close(h);
    *out = v;
    return err;
}

static esp_err_t save_u32(const char *key, uint32_t v)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(TELEMETRY_NVS_NAMESPACE, NVS_READWRITE, &h);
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

esp_err_t telemetry_persist(const telemetry_ctx_t *ctx)
{
    return save_u32(TELEMETRY_NVS_KEY_PEFAIL, ctx->pe_fail_count);
}

esp_err_t telemetry_load_defers(uint32_t *out)
{
    if (out == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    return load_u32(TELEMETRY_NVS_KEY_DEFERS, out);
}

esp_err_t telemetry_save_defers(uint32_t defers_so_far)
{
    return save_u32(TELEMETRY_NVS_KEY_DEFERS, defers_so_far);
}

esp_err_t telemetry_init(telemetry_ctx_t *ctx, w25n01_dev_t *dev, uint32_t rolling_window)
{
    if (ctx == NULL || dev == NULL || rolling_window == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    memset(ctx, 0, sizeof(*ctx));
    ctx->dev = dev;
    ctx->window = rolling_window;
    esp_err_t err = load_u32(TELEMETRY_NVS_KEY_PEFAIL, &ctx->pe_fail_count);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "could not load pe_fail_count from NVS: %s", esp_err_to_name(err));
        ctx->pe_fail_count = 0;
    }
    ESP_LOGI(TAG, "init: pe_fail_count=%u (from NVS), window=%u",
             (unsigned)ctx->pe_fail_count, (unsigned)ctx->window);
    return ESP_OK;
}

void telemetry_note_read(telemetry_ctx_t *ctx, w25n01_ecc_status_t ecc)
{
    /* Reset the rolling window when it fills, so the rate stays "recent". */
    if (ctx->reads_total >= ctx->window) {
        ctx->reads_total = 0;
        ctx->reads_corrected = 0;
    }
    ctx->reads_total++;
    if (ecc == W25N01_ECC_CORRECTED || ecc == W25N01_ECC_CORR_HIGH ||
        ecc == W25N01_ECC_UNCORRECTED) {
        ctx->reads_corrected++;
    }
}

uint32_t telemetry_note_pe_result(telemetry_ctx_t *ctx, bool program_failed, bool erase_failed)
{
    uint32_t before = ctx->pe_fail_count;
    if (program_failed) ctx->pe_fail_count++;
    if (erase_failed)   ctx->pe_fail_count++;
    if (ctx->pe_fail_count != before) {
        esp_err_t err = telemetry_persist(ctx);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "failed to persist pe_fail_count: %s", esp_err_to_name(err));
        }
    }
    return ctx->pe_fail_count;
}

void telemetry_note_prog_latency(telemetry_ctx_t *ctx, uint32_t us)
{
    if (ctx == NULL) return;
    ctx->lat.prog_last_us = us;
    ctx->lat.prog_total_us += us;
    ctx->lat.prog_count++;
    if (us > ctx->lat.prog_max_us) {
        ctx->lat.prog_max_us = us;
    }
}

void telemetry_note_erase_latency(telemetry_ctx_t *ctx, uint32_t us)
{
    if (ctx == NULL) return;
    ctx->lat.erase_last_us = us;
    ctx->lat.erase_total_us += us;
    ctx->lat.erase_count++;
    if (us > ctx->lat.erase_max_us) {
        ctx->lat.erase_max_us = us;
    }
}

uint32_t telemetry_prog_latency_avg_us(const telemetry_ctx_t *ctx)
{
    if (ctx == NULL || ctx->lat.prog_count == 0) {
        return 0;
    }
    return (uint32_t)(ctx->lat.prog_total_us / ctx->lat.prog_count);
}

uint32_t telemetry_erase_latency_avg_us(const telemetry_ctx_t *ctx)
{
    if (ctx == NULL || ctx->lat.erase_count == 0) {
        return 0;
    }
    return (uint32_t)(ctx->lat.erase_total_us / ctx->lat.erase_count);
}

void telemetry_latency_reset(telemetry_ctx_t *ctx)
{
    if (ctx != NULL) {
        memset(&ctx->lat, 0, sizeof(ctx->lat));
    }
}

float telemetry_ecc_rate(const telemetry_ctx_t *ctx)
{
    if (ctx->reads_total == 0) {
        return 0.0f;
    }
    return (float)ctx->reads_corrected / (float)ctx->reads_total;
}

esp_err_t telemetry_snapshot(telemetry_ctx_t *ctx, health_telemetry_t *out)
{
    if (ctx == NULL || out == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    /* Demo / no-NAND: return the injected snapshot without touching the (absent) chip. */
    if (ctx->inject_enabled) {
        *out = ctx->injected;
        return ESP_OK;
    }
    uint8_t lut_used = 0;
    esp_err_t err = w25n01_read_bbm_lut_used(ctx->dev, &lut_used);
    if (err != ESP_OK) {
        return err;
    }
    out->ecc_correction_rate = telemetry_ecc_rate(ctx);
    out->bbm_lut_used = lut_used;
    out->bbm_lut_capacity = W25N01_BBM_LUT_CAPACITY;
    out->pe_fail_count = ctx->pe_fail_count;
    return ESP_OK;
}

void telemetry_inject(telemetry_ctx_t *ctx, const health_telemetry_t *snap)
{
    if (ctx == NULL || snap == NULL) {
        return;
    }
    ctx->injected = *snap;
    ctx->inject_enabled = true;
}
