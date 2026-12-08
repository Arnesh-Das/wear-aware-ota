/*
 * w25n01_driver.h -- thin telemetry layer over the Winbond W25N01GV raw NAND chip.
 *
 * The bulk read/write/erase path uses Espressif's official `spi_nand_flash` managed
 * component (see CMakeLists / idf_component.yml). This file adds ONLY the wear-telemetry
 * reads the gate needs, which that component does not expose: status-register parsing
 * (ECC status, P/E-FAIL flags, LUT-full) and a bad-block-LUT fullness count.
 *
 * IMPORTANT W25N01GV facts (do not guess):
 *   - raw NAND, 1 Gbit (128 MB), 3.3 V, SPI; NOT NOR. The ESP32 cannot boot from it
 *     (needs 32-bit addressing); it is the *target* storage for the OTA image (partition B).
 *   - Status registers are read with the 0x0F command + register address.
 *   - Do NOT use ESP32 transparent flash encryption with this chip (unsupported).
 *
 * Wiring: MOSI->GPIO23, MISO->GPIO19, CLK->GPIO18, CS->GPIO5, plus 3V3 and GND.
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"
#include "driver/spi_master.h"

#ifdef __cplusplus
extern "C" {
#endif

/* SPI pin map (brief section 2). */
#define W25N01_PIN_MOSI 23
#define W25N01_PIN_MISO 19
#define W25N01_PIN_CLK  18
#define W25N01_PIN_CS    5

/* SPI clock. 10 MHz is safe over breadboard jumper wires. If the live test reads back with
 * zero mismatches, 20 MHz roughly halves the time per aging cycle (page loads dominate). */
#ifndef W25N01_SPI_HZ
#define W25N01_SPI_HZ (10 * 1000 * 1000)
#endif

/* SPI commands used for telemetry. */
#define W25N01_CMD_READ_STATUS_REG 0x0F  /* read a status register (+ reg address)        */
#define W25N01_CMD_WRITE_STATUS_REG 0x1F /* write a status register                       */
#define W25N01_CMD_READ_BBM_LUT    0xA5  /* read the bad-block-management LUT              */
#define W25N01_CMD_JEDEC_ID        0x9F

/* Status-register addresses. */
#define W25N01_SR_PROTECT  0xA0  /* SR1 */
#define W25N01_SR_CONFIG   0xB0  /* SR2 */
#define W25N01_SR_STATUS   0xC0  /* SR3 -- the one we care about */

/* SR3 (0xC0) bit masks. */
#define W25N01_SR3_BUSY    (1u << 0)
#define W25N01_SR3_WEL     (1u << 1)
#define W25N01_SR3_EFAIL   (1u << 2)  /* erase failure                                   */
#define W25N01_SR3_PFAIL   (1u << 3)  /* program failure                                 */
#define W25N01_SR3_ECC0    (1u << 4)  /* ECC status bit 0                                */
#define W25N01_SR3_ECC1    (1u << 5)  /* ECC status bit 1                                */
#define W25N01_SR3_LUTF    (1u << 6)  /* bad-block LUT full                              */

/* ECC status field (ECC1:ECC0), per W25N01GV datasheet. */
typedef enum {
    W25N01_ECC_NONE        = 0,  /* 00: no bit errors                                    */
    W25N01_ECC_CORRECTED   = 1,  /* 01: 1..4 bit errors detected & corrected             */
    W25N01_ECC_UNCORRECTED = 2,  /* 10: >bitflips than ECC can correct (uncorrectable)   */
    W25N01_ECC_CORR_HIGH   = 3,  /* 11: corrected, but at/above the report threshold     */
} w25n01_ecc_status_t;

/* The chip's reserved bad-block LUT holds up to this many remap entries. */
#define W25N01_BBM_LUT_CAPACITY 20

typedef struct {
    spi_device_handle_t spi;     /* handle from spi_bus_add_device (telemetry transactions) */
} w25n01_dev_t;

/* Initialise the telemetry SPI device on the given host (bus must already be initialised,
 * e.g. by the spi_nand_flash component). Fills dev->spi. */
esp_err_t w25n01_telemetry_init(w25n01_dev_t *dev, spi_host_device_t host);

/* Expected JEDEC ID (0x9F + 1 dummy byte): Winbond, W25N01GV. */
#define W25N01_JEDEC_MFR    0xEF
#define W25N01_JEDEC_DEV_HI 0xAA
#define W25N01_JEDEC_DEV_LO 0x21

/* Bring-up check: read the JEDEC ID and fail with ESP_ERR_NOT_FOUND (and a wiring hint) if
 * it is not EF AA 21. Without this a floating MISO reads as all-ones, which the telemetry
 * layer turns into a full bad-block table and a misleading ESCALATE. */
esp_err_t w25n01_check_jedec_id(w25n01_dev_t *dev);

/* Read a single status register (0x0F <addr>). */
esp_err_t w25n01_read_status_register(w25n01_dev_t *dev, uint8_t reg_addr, uint8_t *out);

/* Decode the ECC status field from SR3. */
esp_err_t w25n01_read_ecc_status(w25n01_dev_t *dev, w25n01_ecc_status_t *out);

/* True if the most recent program/erase failed (SR3 P-FAIL/E-FAIL set). */
esp_err_t w25n01_read_pe_fail_flags(w25n01_dev_t *dev, bool *program_failed, bool *erase_failed);

/* True if the bad-block LUT is full (SR3 LUT-F). */
esp_err_t w25n01_is_lut_full(w25n01_dev_t *dev, bool *full);

/* Count the bad-block LUT entries currently in use (0..W25N01_BBM_LUT_CAPACITY) by
 * reading the LUT (0xA5) and counting valid LBA-PBA pairs. This is the cliff-edge signal. */
esp_err_t w25n01_read_bbm_lut_used(w25n01_dev_t *dev, uint8_t *used);

#ifdef __cplusplus
}
#endif
