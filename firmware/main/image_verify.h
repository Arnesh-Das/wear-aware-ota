/*
 * image_verify.h -- authenticity, integrity, and freshness checks for an OTA image.
 *
 * This is the substance behind the OTA_VERIFY_SIGNATURE state: the gate must never be
 * asked to spend flash endurance on an image we cannot prove is genuine and current.
 *
 * FOUR INDEPENDENT CHECKS, ALL MUST PASS
 * --------------------------------------
 *   1. INTEGRITY   -- SHA-256 over the image body equals manifest.image_sha256.
 *                     Computed incrementally as the image streams in, so we never need
 *                     to buffer a whole firmware image in RAM.
 *   2. AUTHENTICITY-- ECDSA P-256 signature over the manifest header (which commits to
 *                     the digest) verifies against the vendor public key compiled into
 *                     this firmware. P-256 is used rather than RSA: mbedTLS-native,
 *                     ~72-byte signatures, and far faster on an ESP32.
 *   3. ANTI-ROLLBACK-- manifest.fw_version must be >= the monotonic counter stored in
 *                     NVS. Blocks replay of a genuinely-signed but superseded image.
 *   4. FRESHNESS   -- an RFC 3161 TimeStampToken over the image digest must verify
 *                     against the trusted TSA root, and its genTime must not be older
 *                     than the last accepted timestamp (also in NVS).
 *
 * Checks 3 and 4 are what distinguish "authentic" from "current" -- a signature alone
 * cannot express that an old image should no longer be installed.
 *
 * WIRE FORMAT (little-endian, packed) -- must match tools/sign_image.py exactly:
 *
 *   offset  size  field
 *   ------  ----  ---------------------------------------------------------------
 *        0     4  magic              IMAGE_MANIFEST_MAGIC
 *        4     2  manifest_version   IMAGE_MANIFEST_VERSION
 *        6     2  flags              reserved, must be 0
 *        8     4  image_len          length of the image body following the manifest
 *       12     4  fw_version         monotonic anti-rollback counter
 *       16     8  build_timestamp    unix seconds, informational (TSA genTime is trusted)
 *       24    32  image_sha256       SHA-256 of the image body
 *   ---- end of signed region (IMAGE_MANIFEST_SIGNED_LEN = 56 bytes) ----
 *       56     2  sig_len            ECDSA DER signature length
 *       58    80  sig                ECDSA P-256 signature over bytes [0, 56)
 *      138     2  tsa_token_len      RFC 3161 token length (0 = absent)
 *      140   ...  tsa_token          DER TimeStampToken (variable, <= IMAGE_TSA_TOKEN_MAX)
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include <time.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

#define IMAGE_MANIFEST_MAGIC     0x53484F54u   /* "SHOT" -- storage-health OTA */
#define IMAGE_MANIFEST_VERSION   1u
#define IMAGE_SHA256_LEN         32u
#define IMAGE_SIG_MAX_LEN        80u           /* ECDSA P-256 DER is <= 72 bytes */
#define IMAGE_TSA_TOKEN_MAX      3072u
#define IMAGE_MANIFEST_SIGNED_LEN 56u          /* bytes [0,56) are what the signature covers */

/* NVS keys for the two monotonic freshness anchors (namespace shared with telemetry). */
#define IMAGE_NVS_NAMESPACE      "shota"
#define IMAGE_NVS_KEY_FWVER      "fw_version"
#define IMAGE_NVS_KEY_TSTIME     "tsa_time"

/*
 * Clock-free lower bound on "now": no genuine timestamp can predate the firmware that is
 * checking it. Combined with the stored last-accepted genTime, this is what lets a device
 * with no RTC reject backdated tokens. Set it at build time for a tighter bound:
 *     idf.py build -DIMAGE_BUILD_EPOCH=$(date +%s)
 */
#ifndef IMAGE_BUILD_EPOCH
#define IMAGE_BUILD_EPOCH        1767225600ULL   /* 2026-01-01T00:00:00Z */
#endif

typedef struct __attribute__((packed)) {
    uint32_t magic;
    uint16_t manifest_version;
    uint16_t flags;
    uint32_t image_len;
    uint32_t fw_version;
    uint64_t build_timestamp;
    uint8_t  image_sha256[IMAGE_SHA256_LEN];
    /* --- end of signed region --- */
    uint16_t sig_len;
    uint8_t  sig[IMAGE_SIG_MAX_LEN];
    uint16_t tsa_token_len;
    /* tsa_token_len bytes of DER TimeStampToken follow this header in the stream */
} image_manifest_t;

_Static_assert(offsetof(image_manifest_t, sig_len) == IMAGE_MANIFEST_SIGNED_LEN,
               "signed region must end exactly where the signature field begins");

/* Verification outcome. Distinct codes so a failure can be diagnosed from the log
 * (and reported to the fleet controller) rather than collapsing to "bad image". */
typedef enum {
    IMAGE_VERIFY_OK = 0,
    IMAGE_VERIFY_BAD_MAGIC,
    IMAGE_VERIFY_BAD_MANIFEST_VERSION,
    IMAGE_VERIFY_BAD_LENGTH,
    IMAGE_VERIFY_BAD_HASH,          /* integrity: body digest != manifest digest      */
    IMAGE_VERIFY_BAD_SIGNATURE,     /* authenticity: ECDSA verify failed              */
    IMAGE_VERIFY_ROLLBACK_BLOCKED,  /* freshness: fw_version older than stored        */
    IMAGE_VERIFY_STALE_TIMESTAMP,   /* freshness: TSA genTime older than stored       */
    IMAGE_VERIFY_NO_TIMESTAMP,      /* freshness: token required but absent           */
    IMAGE_VERIFY_BAD_TIMESTAMP,     /* freshness: RFC 3161 verification failed        */
    IMAGE_VERIFY_INTERNAL,          /* crypto/NVS error -- fail closed                */
} image_verify_result_t;

const char *image_verify_result_str(image_verify_result_t r);

/* Streaming verification context. Lives across the whole download. */
typedef struct {
    image_manifest_t manifest;
    uint8_t  tsa_token[IMAGE_TSA_TOKEN_MAX];
    size_t   tsa_token_len;
    void    *sha_ctx;          /* mbedtls_sha256_context, heap-allocated in _begin   */
    size_t   body_seen;        /* image bytes hashed so far                          */
    bool     manifest_ready;
    time_t   verified_time;    /* TSA genTime, valid only after a successful _finish  */
} image_verify_ctx_t;

/*
 * Start a verification pass. `manifest_blob` is the manifest header plus its trailing
 * TSA token, exactly as received. Validates the fixed fields and initialises the
 * incremental SHA-256; does NOT yet check the signature (the digest is not known until
 * the body has streamed through).
 */
image_verify_result_t image_verify_begin(image_verify_ctx_t *ctx,
                                         const uint8_t *manifest_blob, size_t blob_len);

/*
 * Checks 2-4 -- everything that can be settled from the MANIFEST ALONE: ECDSA signature,
 * anti-rollback against NVS, and RFC 3161 timestamp freshness.
 *
 * This is the call the OTA_VERIFY_SIGNATURE state makes, and it is what allows the
 * health gate to run before a single byte is written: the signature commits to the image
 * digest, so authenticity and freshness need no body. Only integrity (check 1) does.
 */
image_verify_result_t image_verify_check_manifest(image_verify_ctx_t *ctx);

/* Feed the next chunk of the image BODY (post-manifest bytes) into the digest. */
image_verify_result_t image_verify_update(image_verify_ctx_t *ctx,
                                          const uint8_t *chunk, size_t len);

/*
 * Check 1 -- integrity. Called once the whole body has streamed through: confirms the
 * accumulated SHA-256 equals the digest the signature already committed to. A failure
 * here means the download was corrupt or tampered with in flight, and the freshly
 * written partition must not be booted.
 */
image_verify_result_t image_verify_finish(image_verify_ctx_t *ctx);

/*
 * Persist fw_version and the TSA genTime as the new freshness floor. Call ONLY after
 * the image has been successfully written and committed, so a failed install cannot
 * lock the device out of retrying the same version.
 */
esp_err_t image_verify_commit(const image_verify_ctx_t *ctx);

/* Release the streaming context (safe to call on a partially-initialised ctx). */
void image_verify_free(image_verify_ctx_t *ctx);

#ifdef __cplusplus
}
#endif
