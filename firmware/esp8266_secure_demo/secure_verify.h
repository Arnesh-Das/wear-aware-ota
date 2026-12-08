/*
 * secure_verify.h -- OTA image verification for the ESP8266 demo.
 *
 * A port of firmware/main/image_verify.c + rfc3161.c to the ESP8266, which has BearSSL
 * (via the Arduino core) rather than mbedTLS. The wire format, the check order, and the
 * decisions are identical; only the crypto backend and two deliberate reductions differ.
 *
 * THE FOUR CHECKS (same as the ESP32 build)
 *   1. INTEGRITY    SHA-256 over the body == manifest.image_sha256
 *   2. AUTHENTICITY ECDSA P-256 over the 56-byte signed header
 *   3. ANTI-ROLLBACK manifest.fw_version >= the stored monotonic counter
 *   4. FRESHNESS    RFC 3161 token over the image digest; genTime >= the stored floor
 *
 * TWO DELIBERATE REDUCTIONS ON THIS PART (stated plainly, not hidden)
 *   a) The TSA signer's public key is PINNED (fixtures.h) instead of building an X.509
 *      chain from the token's embedded certificate. Chain construction needs an X.509
 *      parser and several KB of working RAM the ESP8266 does not have to spare. For a
 *      fixed authority, pinning the signer is cryptographically equivalent -- it is
 *      strictly less flexible, not less sound.
 *   b) Because there is no certificate, there is no "was the cert valid at genTime?"
 *      check. The clock-free freshness floor (stored genTime, and the build epoch) still
 *      applies, and is what actually blocks replay here.
 *
 * Everything else -- the CMS structure walk, the messageImprint comparison, the
 * signedAttrs messageDigest check, and the signature over the SET OF re-encoding -- is
 * verified in full, exactly as the ESP32 build does it.
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    SV_OK = 0,
    SV_BAD_MAGIC,
    SV_BAD_LENGTH,
    SV_BAD_HASH,           /* integrity: body digest != signed digest        */
    SV_BAD_SIGNATURE,      /* authenticity: ECDSA verify failed              */
    SV_ROLLBACK_BLOCKED,   /* freshness: fw_version older than stored        */
    SV_NO_TIMESTAMP,       /* freshness: token absent                        */
    SV_BAD_TIMESTAMP,      /* freshness: RFC 3161 verification failed        */
    SV_STALE_TIMESTAMP,    /* freshness: genTime below the floor             */
} sv_result_t;

const char *sv_result_str(sv_result_t r);

/* Details extracted from a verified image (valid only when SV_OK is returned). */
typedef struct {
    uint32_t fw_version;
    uint64_t gen_time;     /* TSA genTime, UTC unix seconds */
    uint32_t image_len;
} sv_info_t;

/*
 * Verify a complete signed image blob (manifest + token + body).
 *
 *   stored_fw_version  device's monotonic anti-rollback counter
 *   ts_floor           freshness floor: the later of the last accepted genTime and the
 *                      firmware build epoch. genTime below this is rejected.
 *
 * Returns SV_OK only if all four checks pass.
 */
sv_result_t sv_verify_image(const uint8_t *blob, size_t blob_len,
                            uint32_t stored_fw_version, uint64_t ts_floor,
                            sv_info_t *out);

#ifdef __cplusplus
}
#endif
