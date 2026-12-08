/*
 * ota_transport.c -- HTTPS fetch for the manifest-first OTA flow. See ota_transport.h.
 *
 * TLS is mandatory here. The image signature already proves authenticity, so TLS is not
 * load-bearing for integrity -- but without it an observer learns exactly which firmware
 * version each device runs, which is precisely the reconnaissance an attacker wants
 * before replaying an old signed image. The server root is pinned (embedded at build
 * time) rather than trusting the whole CA bundle.
 */
#include "ota_transport.h"

#include <string.h>
#include "esp_log.h"
#include "esp_http_client.h"

static const char *TAG = "ota_transport";

/* Pinned update-server root certificate (main/CMakeLists.txt EMBED_TXTFILES). */
extern const uint8_t server_root_pem_start[] asm("_binary_server_root_pem_start");
extern const uint8_t server_root_pem_end[]   asm("_binary_server_root_pem_end");

static esp_http_client_handle_t open_client(const ota_transport_cfg_t *cfg)
{
    esp_http_client_config_t hcfg = {
        .url = cfg->url,
        .cert_pem = (const char *)server_root_pem_start,
        .timeout_ms = (int)(cfg->timeout_ms ? cfg->timeout_ms : 15000),
        .skip_cert_common_name_check = cfg->skip_common_name_check,
        .keep_alive_enable = true,
    };
    return esp_http_client_init(&hcfg);
}

esp_err_t ota_transport_fetch_manifest(const ota_transport_cfg_t *cfg,
                                       uint8_t *buf, size_t buf_len,
                                       size_t want, size_t *out_len)
{
    if (cfg == NULL || cfg->url == NULL || buf == NULL || out_len == NULL || want == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (want > buf_len) {
        want = buf_len;
    }
    *out_len = 0;

    esp_http_client_handle_t c = open_client(cfg);
    if (c == NULL) {
        return ESP_FAIL;
    }

    /* Ask for just the head of the resource. If the server ignores Range and sends the
     * whole image, we stop reading at `want` anyway -- correctness does not depend on
     * the server honouring it, only efficiency does. */
    char range[48];
    snprintf(range, sizeof(range), "bytes=0-%u", (unsigned)(want - 1));
    esp_http_client_set_header(c, "Range", range);

    esp_err_t err = esp_http_client_open(c, 0);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "connect failed: %s", esp_err_to_name(err));
        esp_http_client_cleanup(c);
        return err;
    }
    (void)esp_http_client_fetch_headers(c);

    int status = esp_http_client_get_status_code(c);
    if (status != 200 && status != 206) {
        ESP_LOGE(TAG, "manifest fetch HTTP %d", status);
        esp_http_client_close(c);
        esp_http_client_cleanup(c);
        return ESP_FAIL;
    }

    size_t got = 0;
    while (got < want) {
        int r = esp_http_client_read(c, (char *)buf + got, (int)(want - got));
        if (r < 0) {
            err = ESP_FAIL;
            break;
        }
        if (r == 0) {
            break;   /* server closed early -- caller validates the short length */
        }
        got += (size_t)r;
    }
    *out_len = got;

    esp_http_client_close(c);
    esp_http_client_cleanup(c);
    ESP_LOGI(TAG, "manifest fetch: %u bytes (HTTP %d)", (unsigned)got, status);
    return err;
}

esp_err_t ota_transport_stream_body(const ota_transport_cfg_t *cfg, size_t offset,
                                    ota_body_cb_t cb, void *user)
{
    if (cfg == NULL || cfg->url == NULL || cb == NULL) {
        return ESP_ERR_INVALID_ARG;
    }

    esp_http_client_handle_t c = open_client(cfg);
    if (c == NULL) {
        return ESP_FAIL;
    }

    char range[48];
    snprintf(range, sizeof(range), "bytes=%u-", (unsigned)offset);
    esp_http_client_set_header(c, "Range", range);

    esp_err_t err = esp_http_client_open(c, 0);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "connect failed: %s", esp_err_to_name(err));
        esp_http_client_cleanup(c);
        return err;
    }
    (void)esp_http_client_fetch_headers(c);

    int status = esp_http_client_get_status_code(c);
    if (status != 200 && status != 206) {
        ESP_LOGE(TAG, "body fetch HTTP %d", status);
        esp_http_client_close(c);
        esp_http_client_cleanup(c);
        return ESP_FAIL;
    }

    /* A server that ignored our Range header replies 200 and starts at byte 0; skip the
     * manifest bytes ourselves so the body offset is correct either way. */
    size_t to_skip = (status == 200) ? offset : 0;

    static uint8_t chunk[1024];
    while (1) {
        int r = esp_http_client_read(c, (char *)chunk, (int)sizeof(chunk));
        if (r < 0) {
            err = ESP_FAIL;
            break;
        }
        if (r == 0) {
            break;   /* end of stream */
        }
        size_t n = (size_t)r;
        const uint8_t *p = chunk;
        if (to_skip > 0) {
            size_t s = (to_skip < n) ? to_skip : n;
            p += s;
            n -= s;
            to_skip -= s;
            if (n == 0) {
                continue;
            }
        }
        if (!cb(user, p, n)) {
            ESP_LOGW(TAG, "body transfer aborted by callback");
            err = ESP_FAIL;
            break;
        }
    }

    esp_http_client_close(c);
    esp_http_client_cleanup(c);
    return err;
}
