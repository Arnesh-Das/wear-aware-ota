/*
 * sd_health.h -- read the self-reported health of an industrial microSD card (Stage 1
 * hardware, see firmware/HARDWARE_BRINGUP.md).
 *
 * SanDisk Industrial cards answer the SD "general command" CMD56 (argument 0x00000001)
 * with a 512-byte vendor health block. Field offsets are taken from sdmon
 * (github.com/Ognian/sdmon, src/sdmon.c), not guessed:
 *
 *   [0..1]   signature 0x44 0x53 ("DS") or 0x44 0x57 ("DW")
 *   [2..7]   manufacture date, ASCII "YYMMDD"
 *   [8]      healthStatusPercentUsed -- estimated life used, percent (1% steps)
 *   [11]     featureRevision
 *   [14]     generationIdentifier
 *   [24..26] powerOnTimes, 24-bit big-endian
 *   [49..80] productString, 32 ASCII bytes
 *
 * WHAT THIS IS NOT. "Percent used" is the card's own estimate of wear, derived mostly from
 * how much data has been written. It is NOT the spare-block reserve that the patent's gate
 * is keyed on (that is the W25N01GV bad-block table, Stage 2). It is mapped into the gate's
 * input as a clearly labelled PROXY so the real gate can run on real, device-reported
 * health -- see sd_health_to_telemetry().
 *
 * CMD56 needs a native SD host. It does NOT pass through USB card readers and is not
 * available in SPI mode on these cards, so the ESP32 SDMMC peripheral (slot 1) is used.
 *
 * Python mirror of the parser and mapping: tools/sd_health_parse.py (tested by
 * simulator/tests/test_sd_health_parse.py).
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"
#include "health_gate.h"

#ifdef __cplusplus
extern "C" {
#endif

#define SD_HEALTH_BLOCK_LEN        512u
#define SD_HEALTH_SANDISK_CMD56_ARG 0x00000001u

/* ESP32 SDMMC slot 1 pins (fixed by IO_MUX on the classic ESP32; 1-bit mode uses the
 * first four). They do not overlap the W25N01GV SPI pins (5, 18, 19, 23). */
#define SD_HEALTH_PIN_CLK  14
#define SD_HEALTH_PIN_CMD  15
#define SD_HEALTH_PIN_D0    2
#define SD_HEALTH_PIN_D3   13

/* Proxy scale: percent-used is reported to the gate as "used out of 100". With the
 * default lut_escalate_frac 0.8 the gate ESCALATEs at 80% life used. */
#define SD_HEALTH_PROXY_CAPACITY   100u

typedef struct {
    char     manufacture_yymmdd[7];  /* NUL-terminated                                  */
    uint8_t  percent_used;           /* may exceed 100 on a card past its rated life     */
    uint8_t  feature_revision;
    uint8_t  generation;
    uint32_t power_on_times;
    char     product[33];            /* NUL-terminated                                  */
} sd_health_sandisk_t;

/* Pure parser (no I/O). Returns false if the signature does not match -- i.e. the card is
 * not a SanDisk health-reporting card, or it ignored CMD56 and returned filler. */
bool sd_health_parse_sandisk(const uint8_t *block, sd_health_sandisk_t *out);

/* Map percent-used into the gate's input struct as a PROXY:
 *   bbm_lut_used     = min(percent_used, 100)
 *   bbm_lut_capacity = 100
 *   ecc_correction_rate = 0, pe_fail_count = 0   (the card does not report these)
 * health_gate.c is untouched; only the telemetry source changes. */
void sd_health_to_telemetry(const sd_health_sandisk_t *h, health_telemetry_t *out);

/* Bring up the SDMMC host on slot 1 in 1-bit mode and initialise the card. */
esp_err_t sd_health_init(void);

/* Send CMD56 and parse the answer. ESP_ERR_NOT_SUPPORTED if the card answered but the
 * signature is wrong (consumer card / unsupported vendor). */
esp_err_t sd_health_read_sandisk(sd_health_sandisk_t *out);

#ifdef __cplusplus
}
#endif
