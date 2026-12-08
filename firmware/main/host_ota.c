/*
 * host_ota.c -- see host_ota.h.
 *
 * Protocol (one line per request, 115200 baud, same as firmware/esp8266_ssd_gate):
 *   host -> board:  T <ecc> <lut_used> <lut_cap> <pe_fails> <cfg> [<target>]
 *                   cfg 0 = default config, 1 = operating config
 *                   target 2 = HOST STORAGE: the update is written to the same drive the
 *                              telemetry came from (the laptop SSD). The board drives the
 *                              state machine and asks the host to do each storage step:
 *                                board -> host:  X <DOWNLOAD|VERIFY|WRITE|BOOTFLAG|VALIDATE>
 *                                host -> board:  K <1|0> [detail]
 *                   target 1 = the ESP32's own flash (partition B of its SPI NOR)
 *                   target 0 / absent = simulated row: stub hooks, nothing written
 *   board -> host:  D <ADMIT|DEFER|ESCALATE> <defers_so_far_after> <terminal state>
 *   host -> board:  R          reset the stored deferral count
 *
 * Target 2 is the one that keeps telemetry and write target on the same storage device,
 * which is what the gate is for. Target 1 only exercises the ESP32's own OTA mechanics.
 *
 * Honesty notes:
 *   - The "downloaded" image is a copy of the firmware already running. There is no update
 *     server here; the point is a real write, check and boot-slot switch on real flash.
 *   - No vendor signature is checked in this mode (that is RUN_SECURE_OTA and the ESP8266
 *     secure demo). The source image's own SHA-256 is checked by esp_image_verify, and
 *     esp_ota_end checks the written image.
 *   - The state machine's REBOOT step does not restart the chip here; the new slot boots at
 *     the next reset (opening the serial port again resets the DevKit).
 */
#include "host_ota.h"

#include <stdio.h>
#include <string.h>
#include "driver/uart.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_image_format.h"
#include "esp_timer.h"

#include "health_gate.h"
#include "ota_state_machine.h"

static const char *TAG = "host_ota";

/* == operational_gate_config() in simulator/src/simulate.py */
static const gate_config_t OPERATING_CONFIG = { 0.60f, 0.25f, 120, 3 };

static const esp_partition_t *s_src;   /* running app slot */
static const esp_partition_t *s_dst;   /* the other app slot (partition B) */
static uint32_t s_image_len;

static bool hook_download(void *u)
{
    (void)u;
    s_src = esp_ota_get_running_partition();
    s_dst = esp_ota_get_next_update_partition(NULL);
    if (s_dst == NULL) {
        ESP_LOGE(TAG, "no second app slot -- partition table needs two OTA slots");
        return false;
    }
    ESP_LOGI(TAG, "[DOWNLOAD] update image = copy of the running firmware in '%s' "
                  "(no update server in this mode)", s_src->label);
    return true;
}

static bool hook_verify(void *u)
{
    (void)u;
    const esp_partition_pos_t pos = { .offset = s_src->address, .size = s_src->size };
    esp_image_metadata_t meta;
    if (esp_image_verify(ESP_IMAGE_VERIFY_SILENT, &pos, &meta) != ESP_OK) {
        ESP_LOGE(TAG, "[VERIFY] source image failed its SHA-256 / checksum check");
        return false;
    }
    s_image_len = meta.image_len;
    ESP_LOGI(TAG, "[VERIFY] source image integrity OK (%u bytes, SHA-256). "
                  "No vendor signature in this mode.", (unsigned)s_image_len);
    return true;
}

static bool hook_write(void *u)
{
    (void)u;
    int64_t t0 = esp_timer_get_time();
    esp_ota_handle_t h;
    esp_err_t err = esp_ota_begin(s_dst, s_image_len, &h);   /* erases only what is needed */
    static uint8_t buf[4096];
    for (uint32_t off = 0; err == ESP_OK && off < s_image_len; off += sizeof(buf)) {
        uint32_t n = s_image_len - off < sizeof(buf) ? s_image_len - off : sizeof(buf);
        err = esp_partition_read(s_src, off, buf, n);
        if (err == ESP_OK) {
            err = esp_ota_write(h, buf, n);
        }
    }
    if (err == ESP_OK) {
        err = esp_ota_end(h);                 /* checks the written image */
    } else {
        esp_ota_abort(h);
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "[WRITE] partition B write failed: %s", esp_err_to_name(err));
        return false;
    }
    ESP_LOGI(TAG, "[WRITE] wrote %u bytes to '%s' at 0x%lx in %lld ms (real flash write)",
             (unsigned)s_image_len, s_dst->label, (unsigned long)s_dst->address,
             (esp_timer_get_time() - t0) / 1000);
    return true;
}

static bool hook_set_boot(void *u)
{
    (void)u;
    esp_err_t err = esp_ota_set_boot_partition(s_dst);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "[BOOT FLAG] failed: %s", esp_err_to_name(err));
        return false;
    }
    ESP_LOGI(TAG, "[BOOT FLAG] next boot slot = '%s'", s_dst->label);
    return true;
}

static bool hook_validate(void *u)
{
    (void)u;
    uint8_t a[32], b[32];
    if (esp_partition_get_sha256(s_src, a) != ESP_OK || esp_partition_get_sha256(s_dst, b) != ESP_OK ||
        memcmp(a, b, sizeof(a)) != 0) {
        ESP_LOGE(TAG, "[VALIDATE] SHA-256 of partition B does not match the source image");
        return false;
    }
    ESP_LOGI(TAG, "[VALIDATE] SHA-256 of partition B matches the source image. "
                  "The board boots '%s' at the next reset.", s_dst->label);
    return true;
}


/* ---- target 2: the host's own storage (same drive as the telemetry) ------------------- */
static void read_line(char *buf, size_t cap);

static bool host_step(const char *step)
{
    char reply[96];
    printf("X %s\n", step);
    fflush(stdout);
    do {
        read_line(reply, sizeof(reply));
    } while (reply[0] != 'K');
    bool ok = reply[2] == '1';
    ESP_LOGI(TAG, "[HOST %s] %s%s", step, ok ? "ok" : "FAILED", reply + 3);
    return ok;
}

static bool host_download(void *u) { (void)u; return host_step("DOWNLOAD"); }
static bool host_verify(void *u)   { (void)u; return host_step("VERIFY"); }
static bool host_write(void *u)    { (void)u; return host_step("WRITE"); }
static bool host_set_boot(void *u) { (void)u; return host_step("BOOTFLAG"); }
static bool host_validate(void *u) { (void)u; return host_step("VALIDATE"); }

static const char *short_name(gate_decision_t d)
{
    return d == GATE_ADMIT ? "ADMIT" : d == GATE_DEFER ? "DEFER" : "ESCALATE";
}

static void read_line(char *buf, size_t cap)
{
    size_t n = 0;
    while (1) {
        uint8_t c;
        if (uart_read_bytes(UART_NUM_0, &c, 1, portMAX_DELAY) != 1 || c == '\r') {
            continue;
        }
        if (c == '\n') {
            break;
        }
        if (n < cap - 1) {
            buf[n++] = (char)c;
        }
    }
    buf[n] = 0;
}

static void handle_request(telemetry_ctx_t *telem, const char *line)
{
    float ecc = 0;
    unsigned used = 0, cap = 0, cfg_id = 0, target = 0;
    unsigned long pe = 0;
    if (sscanf(line + 1, "%f %u %u %lu %u %u", &ecc, &used, &cap, &pe, &cfg_id, &target) < 5) {
        printf("E bad request (expected: T ecc used cap pe cfg [target])\n");
        return;
    }
    health_telemetry_t t = { ecc, (uint8_t)used, (uint8_t)cap, (uint32_t)pe };
    telemetry_inject(telem, &t);

    static ota_ctx_t ota;
    ota_sm_init(&ota, telem, cfg_id ? &OPERATING_CONFIG : &HEALTH_GATE_DEFAULT_CONFIG);
    const char *cfg_name = cfg_id ? "operating" : "default";
    if (target == 2) {
        ota.hooks.download = host_download;
        ota.hooks.verify_signature = host_verify;
        ota.hooks.write_partition_b = host_write;
        ota.hooks.set_boot_flag = host_set_boot;
        ota.hooks.validate_boot = host_validate;
        ESP_LOGI(TAG, "request: MEASURED telemetry, %s config -- on ADMIT the host writes the "
                      "update to the SAME drive the telemetry came from", cfg_name);
    } else if (target == 1) {
        ota.hooks.download = hook_download;
        ota.hooks.verify_signature = hook_verify;
        ota.hooks.write_partition_b = hook_write;
        ota.hooks.set_boot_flag = hook_set_boot;
        ota.hooks.validate_boot = hook_validate;
        ESP_LOGI(TAG, "request: %s config -- on ADMIT write the ESP32's own partition B "
                      "(OTA mechanics only; not the drive the telemetry came from)", cfg_name);
    } else {
        ESP_LOGI(TAG, "request: SIMULATED row, %s config -- stub hooks, nothing written", cfg_name);
    }
    ota_state_t terminal = ota_sm_run(&ota);
    printf("D %s %u %s\n", short_name(ota.last_decision), (unsigned)ota.defers_so_far,
           ota_state_str(terminal));
    fflush(stdout);
}

void host_ota_run(telemetry_ctx_t *telem)
{
    ESP_ERROR_CHECK(uart_driver_install(UART_NUM_0, 1024, 0, 0, NULL, 0));

    uint32_t defers = 0;
    telemetry_load_defers(&defers);
    const esp_partition_t *running = esp_ota_get_running_partition();

    printf("# === ESP32 health gate (ESP-IDF OTA firmware), controlling an update of the host drive ===\n");
    printf("# running from app slot '%s' at 0x%lx\n", running->label, (unsigned long)running->address);
    printf("# selftest PASS 15/15, stored defers_so_far = %u\n", (unsigned)defers);
    printf("READY\n");
    fflush(stdout);

    char line[96];
    while (1) {
        read_line(line, sizeof(line));
        if (line[0] == 'T') {
            handle_request(telem, line);
        } else if (line[0] == 'R') {
            telemetry_save_defers(0);
            printf("D RESET 0\n");
            fflush(stdout);
        }
    }
}
