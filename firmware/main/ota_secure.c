/*
 * ota_secure.c -- real hook implementations for the OTA state machine. See ota_secure.h.
 *
 * PARTITION TARGET NOTE
 * In the full hardware scope, partition B lives on the external W25N01GV NAND and the
 * write path below is the spi_nand_flash component. On a bare ESP32 (no NAND attached)
 * the same flow runs against the internal-flash OTA partition via esp_ota_ops, which is
 * what makes the security path demonstrable without the NAND chip. Only the write
 * primitive differs; the gate, verification, and validation logic are identical.
 */
#include "ota_secure.h"

#include <string.h>
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_timer.h"
#include "boot_health.h"
#include "health_score.h"

static const char *TAG = "ota_secure";

/* ---- DOWNLOADING: fetch the manifest only -------------------------------- */
static bool hook_download(void *user)
{
    ota_secure_ctx_t *sc = (ota_secure_ctx_t *)user;
    size_t got = 0;

    /* Ask for the header plus the largest token we accept. A server that returns less
     * is fine as long as it covers the header and the token the header declares. */
    esp_err_t err = ota_transport_fetch_manifest(&sc->transport,
                                                 sc->manifest_blob, sizeof(sc->manifest_blob),
                                                 sizeof(sc->manifest_blob), &got);
    if (err != ESP_OK || got < sizeof(image_manifest_t)) {
        ESP_LOGE(TAG, "manifest download failed (err=%s, got=%u bytes)",
                 esp_err_to_name(err), (unsigned)got);
        return false;
    }

    image_verify_result_t r = image_verify_begin(&sc->verify, sc->manifest_blob, got);
    if (r != IMAGE_VERIFY_OK) {
        ESP_LOGE(TAG, "manifest rejected: %s", image_verify_result_str(r));
        if (sc->ota) {
            sc->ota->last_verify_error = (int)r;
            sc->ota->last_verify_detail = image_verify_result_str(r);
        }
        return false;
    }

    sc->body_offset = sizeof(image_manifest_t) + sc->verify.manifest.tsa_token_len;
    ESP_LOGI(TAG, "manifest staged: body starts at offset %u, %u bytes expected",
             (unsigned)sc->body_offset, (unsigned)sc->verify.manifest.image_len);
    return true;
}

/* ---- VERIFY_SIGNATURE: authenticity + freshness, no body needed ---------- */
static bool hook_verify_signature(void *user)
{
    ota_secure_ctx_t *sc = (ota_secure_ctx_t *)user;
    image_verify_result_t r = image_verify_check_manifest(&sc->verify);
    if (sc->ota) {
        sc->ota->last_verify_error = (int)r;
        sc->ota->last_verify_detail = image_verify_result_str(r);
    }
    return (r == IMAGE_VERIFY_OK);
}

/* ---- WRITE_PARTITION_B: stream, write, hash, then confirm integrity ------ */
static bool body_chunk_cb(void *user, const uint8_t *chunk, size_t len)
{
    ota_secure_ctx_t *sc = (ota_secure_ctx_t *)user;

    if (image_verify_update(&sc->verify, chunk, len) != IMAGE_VERIFY_OK) {
        sc->write_failed = true;
        return false;
    }
    esp_err_t err = esp_partition_write(sc->target, sc->written, chunk, len);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "partition write failed at offset %u: %s",
                 (unsigned)sc->written, esp_err_to_name(err));
        sc->write_failed = true;
        return false;
    }
    sc->written += len;
    return true;
}

static bool hook_write_partition_b(void *user)
{
    ota_secure_ctx_t *sc = (ota_secure_ctx_t *)user;
    if (sc->target == NULL) {
        ESP_LOGE(TAG, "no OTA target partition resolved");
        return false;
    }

    const size_t need = sc->verify.manifest.image_len;
    if (need > sc->target->size) {
        ESP_LOGE(TAG, "image (%u B) larger than target partition (%u B)",
                 (unsigned)need, (unsigned)sc->target->size);
        return false;
    }

    sc->write_start_us = esp_timer_get_time();
    sc->written = 0;
    sc->write_failed = false;

    esp_err_t err = esp_partition_erase_range(sc->target, 0,
                                              (need + 4095) & ~((size_t)4095));
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "erase failed: %s", esp_err_to_name(err));
        return false;
    }

    err = ota_transport_stream_body(&sc->transport, sc->body_offset, body_chunk_cb, sc);
    uint32_t duration_ms = (uint32_t)((esp_timer_get_time() - sc->write_start_us) / 1000);
    boot_health_note_ota_duration(duration_ms);

    if (err != ESP_OK || sc->write_failed) {
        ESP_LOGE(TAG, "body transfer failed after %u bytes in %u ms",
                 (unsigned)sc->written, (unsigned)duration_ms);
        return false;
    }

    /* Integrity is checked LAST, against the digest the signature already committed to.
     * A mismatch here means the bytes now on flash are not the bytes that were signed,
     * so the boot flag must never be set. */
    image_verify_result_t r = image_verify_finish(&sc->verify);
    if (sc->ota) {
        sc->ota->last_verify_error = (int)r;
        sc->ota->last_verify_detail = image_verify_result_str(r);
    }
    if (r != IMAGE_VERIFY_OK) {
        ESP_LOGE(TAG, "post-write integrity check FAILED: %s -- refusing to boot it",
                 image_verify_result_str(r));
        return false;
    }

    ESP_LOGI(TAG, "wrote %u bytes in %u ms, integrity verified",
             (unsigned)sc->written, (unsigned)duration_ms);
    return true;
}

/* ---- SET_BOOT_FLAG ------------------------------------------------------- */
static bool hook_set_boot_flag(void *user)
{
    ota_secure_ctx_t *sc = (ota_secure_ctx_t *)user;
    esp_err_t err = esp_ota_set_boot_partition(sc->target);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_ota_set_boot_partition failed: %s", esp_err_to_name(err));
        return false;
    }
    return true;
}

/* ---- VALIDATE_BOOT: the post-write hard vetoes --------------------------- */
static bool hook_validate_boot(void *user)
{
    ota_secure_ctx_t *sc = (ota_secure_ctx_t *)user;
    boot_health_verdict_t v = boot_health_check(NULL);
    if (sc->ota) {
        sc->ota->last_boot_verdict = (int)v;
    }
    return (v == BOOT_HEALTH_OK);
}

/* ---- terminal notification: report the graded score alongside the verdict -- */
static void hook_notify(void *user, ota_state_t terminal, const health_telemetry_t *t)
{
    ota_secure_ctx_t *sc = (ota_secure_ctx_t *)user;
    (void)sc;

    boot_health_t bh;
    boot_health_snapshot(&bh);

    health_observation_t obs;
    health_observation_init(&obs);
    health_observation_set(&obs, HS_HEAP_FAILURES, (float)bh.heap_alloc_failures);
    health_observation_set(&obs, HS_BOOT_TIME,     (float)bh.boot_time_ms);
    health_observation_set(&obs, HS_OTA_DURATION,  (float)bh.ota_duration_ms);
    if (bh.app_ops_total > 0) {
        float rate = (float)(bh.app_ops_total - bh.app_ops_failed) / (float)bh.app_ops_total;
        health_observation_set(&obs, HS_APP_SUCCESS_RATE, rate);
    }
    float h = health_score_compute(&obs, NULL);

    ESP_LOGW(TAG, "[fleet-controller] terminal=%s health_score=%.3f "
                  "telemetry{ecc=%.4f lut=%u/%u pe=%u}",
             ota_state_str(terminal), h,
             t ? t->ecc_correction_rate : 0.0f,
             t ? t->bbm_lut_used : 0, t ? t->bbm_lut_capacity : 0,
             t ? (unsigned)t->pe_fail_count : 0);
}

/* ---- lifecycle ----------------------------------------------------------- */
esp_err_t ota_secure_init(ota_secure_ctx_t *sc, const char *url)
{
    if (sc == NULL || url == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    memset(sc, 0, sizeof(*sc));
    sc->transport.url = url;
    sc->transport.timeout_ms = 15000;

    sc->target = esp_ota_get_next_update_partition(NULL);
    if (sc->target == NULL) {
        ESP_LOGE(TAG, "no OTA update partition available (check the partition table)");
        return ESP_ERR_NOT_FOUND;
    }
    ESP_LOGI(TAG, "OTA target: %s at 0x%08x (%u bytes)",
             sc->target->label, (unsigned)sc->target->address, (unsigned)sc->target->size);
    return ESP_OK;
}

void ota_secure_attach(ota_secure_ctx_t *sc, ota_ctx_t *ota)
{
    if (sc == NULL || ota == NULL) {
        return;
    }
    sc->ota = ota;
    ota->hooks.download                = hook_download;
    ota->hooks.verify_signature        = hook_verify_signature;
    ota->hooks.write_partition_b       = hook_write_partition_b;
    ota->hooks.set_boot_flag           = hook_set_boot_flag;
    ota->hooks.validate_boot           = hook_validate_boot;
    ota->hooks.notify_fleet_controller = hook_notify;
    ota->hooks.user                    = sc;
}

esp_err_t ota_secure_commit(ota_secure_ctx_t *sc)
{
    if (sc == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    return image_verify_commit(&sc->verify);
}

void ota_secure_free(ota_secure_ctx_t *sc)
{
    if (sc == NULL) {
        return;
    }
    image_verify_free(&sc->verify);
}
