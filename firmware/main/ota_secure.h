/*
 * ota_secure.h -- the production hook set for ota_state_machine.
 *
 * ota_state_machine.c stays a pure, testable transition function with stub hooks. This
 * module supplies the real ones, binding together the three pieces that make an update
 * both safe and trustworthy:
 *
 *   ota_transport.c  -- TLS fetch, manifest first
 *   image_verify.c   -- SHA-256 + ECDSA + anti-rollback + RFC 3161 freshness
 *   boot_health.c    -- post-write COMMIT/ROLLBACK vetoes
 *
 * ORDER OF OPERATIONS (and why it is this order)
 *   DOWNLOADING       fetch ONLY the manifest (a few hundred bytes over TLS)
 *   VERIFY_SIGNATURE  authenticity + freshness, from the manifest alone
 *   HEALTH_GATE       <-- the storage-wear decision, still zero bytes written
 *   WRITE_PARTITION_B stream the body, write and hash it, verify integrity at the end
 *   VALIDATE_BOOT     post-write vetoes -> COMMIT or ROLLBACK
 *
 * The gate therefore never spends flash endurance on an image that was never going to be
 * installed, and a rejected image costs one small HTTPS request and no P/E cycles.
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"
#include "esp_partition.h"
#include "image_verify.h"
#include "ota_transport.h"
#include "ota_state_machine.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    ota_ctx_t             *ota;          /* back-pointer, so hooks can record reasons  */
    ota_transport_cfg_t    transport;
    image_verify_ctx_t     verify;
    const esp_partition_t *target;       /* partition B (see note in ota_secure.c)     */
    size_t                 body_offset;  /* manifest header + TSA token length         */
    size_t                 written;
    int64_t                write_start_us;
    bool                   write_failed;
    /* Manifest staging buffer: header plus the largest token we accept. */
    uint8_t                manifest_blob[sizeof(image_manifest_t) + IMAGE_TSA_TOKEN_MAX];
} ota_secure_ctx_t;

/*
 * Prepare the secure hook context for `url`. Resolves the OTA target partition. Does no
 * network I/O -- that begins when the state machine enters DOWNLOADING.
 */
esp_err_t ota_secure_init(ota_secure_ctx_t *sc, const char *url);

/* Install the real hooks into `ota` (call after ota_sm_init, before ota_sm_run). */
void ota_secure_attach(ota_secure_ctx_t *sc, ota_ctx_t *ota);

/* Release streaming state. Safe on a partially-initialised context. */
void ota_secure_free(ota_secure_ctx_t *sc);

/*
 * Persist the freshness anchors (fw_version, TSA genTime). Call ONLY after the update
 * has reached COMMIT -- committing earlier would let a failed install lock the device
 * out of ever retrying that version.
 */
esp_err_t ota_secure_commit(ota_secure_ctx_t *sc);

#ifdef __cplusplus
}
#endif
