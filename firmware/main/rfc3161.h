/*
 * rfc3161.h -- RFC 3161 trusted-timestamp (TimeStampToken) verification.
 *
 * A TimeStampToken is a CMS SignedData (RFC 5652) whose encapsulated content is a
 * TSTInfo (RFC 3161 s2.4.2). It is an assertion, signed by a Time Stamping Authority,
 * that a given message digest existed at a given time. We use it for OTA *freshness*:
 * the update server obtains a token over the firmware image digest, and the device
 * refuses images whose token is missing, invalid, or older than the last accepted one.
 *
 * WHY THIS MATTERS FOR THE OTA GATE
 * ---------------------------------
 * Signature verification alone proves an image is authentic, not that it is *current*.
 * An attacker who captures a validly-signed old image can replay it forever. The
 * monotonic version counter (image_verify.c) blocks downgrades by version; the RFC 3161
 * token additionally binds the image to a wall-clock instant attested by a third party,
 * which the device can check without trusting its own (battery-less) clock.
 *
 * WHAT IS VERIFIED (all of it, in this order):
 *   1. ContentInfo.contentType == id-signedData.
 *   2. encapContentInfo.eContentType == id-ct-TSTInfo.
 *   3. TSTInfo.messageImprint.hashAlgorithm == SHA-256, and .hashedMessage equals the
 *      caller-supplied expected digest (we timestamp the IMAGE digest -- see note below).
 *   4. The TSA certificate parses, chains to the caller's trusted root, and carries the
 *      id-kp-timeStamping extended key usage (RFC 3161 s2.3 makes this mandatory).
 *   5. SignerInfo.signedAttrs contains a messageDigest attribute equal to SHA-256(TSTInfo).
 *   6. SignerInfo.signature verifies over the DER SET-OF re-encoding of signedAttrs,
 *      using the TSA certificate's public key.
 *   7. TSTInfo.genTime parses as a GeneralizedTime.
 *   8. genTime lies inside the TSA certificate's own validity window, and at or after
 *      `not_before` (the caller's freshness floor). See below.
 *
 * HOW WE VERIFY DATES WITHOUT A TRUSTED CLOCK
 * -------------------------------------------
 * This device has no battery-backed RTC, so it cannot ask "is that certificate valid
 * *now*?" -- and establishing "now" is the very thing the token exists to do. Checking
 * certificate validity against the device clock is therefore meaningless, and simply
 * ignoring validity dates (as a first cut of this file did) leaves a real gap: a TSA key
 * compromised after expiry could mint tokens forever.
 *
 * The correct question is not "is the certificate valid now?" but "was it valid WHEN IT
 * SIGNED?" -- and the token states when that was. So we check
 *
 *     cert.not_before <= genTime <= cert.not_after
 *
 * which needs no device clock at all, and is what standard timestamp validation does.
 * An expired TSA certificate can then only be abused to backdate a token into its own
 * former validity window, which the caller's monotonic `not_before` floor (the last
 * accepted genTime, plus the firmware's own build time) independently blocks.
 *
 * DESIGN NOTE -- WHAT WE TIMESTAMP
 * RFC 3161 permits timestamping any digest. Common CMS practice timestamps the signature
 * value (proving the signature predates certificate expiry). We instead timestamp the
 * IMAGE SHA-256 directly: it is simpler to reason about ("the TSA attests this exact
 * image existed at genTime"), it is independent of our signing key, and it is what the
 * device already has in the manifest. The choice is documented in docs/security_model.md.
 */
#pragma once

#include <stdint.h>
#include <stddef.h>
#include <time.h>
#include "esp_err.h"
#include "mbedtls/x509_crt.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Failure reasons -- surfaced in logs and in ota_ctx_t::last_verify_error. */
typedef enum {
    RFC3161_OK = 0,
    RFC3161_ERR_MALFORMED,        /* DER did not parse where the RFC says it must    */
    RFC3161_ERR_NOT_SIGNED_DATA,  /* ContentInfo is not id-signedData                */
    RFC3161_ERR_NOT_TSTINFO,      /* encapContentInfo is not id-ct-TSTInfo           */
    RFC3161_ERR_DIGEST_MISMATCH,  /* messageImprint != the digest we expected        */
    RFC3161_ERR_BAD_HASH_ALG,     /* messageImprint hash algorithm is not SHA-256    */
    RFC3161_ERR_NO_CERT,          /* no TSA certificate embedded in the token        */
    RFC3161_ERR_CHAIN,            /* TSA cert does not chain to the trusted root     */
    RFC3161_ERR_NO_TIMESTAMP_EKU, /* TSA cert lacks id-kp-timeStamping               */
    RFC3161_ERR_ATTR_MISMATCH,    /* signedAttrs messageDigest != SHA-256(TSTInfo)   */
    RFC3161_ERR_SIGNATURE,        /* SignerInfo signature did not verify             */
    RFC3161_ERR_BAD_GENTIME,      /* genTime was not a parseable GeneralizedTime     */
    RFC3161_ERR_CERT_EXPIRED_AT_SIGNING, /* genTime outside the TSA cert's validity  */
    RFC3161_ERR_TOO_OLD,          /* genTime is before the caller's freshness floor  */
} rfc3161_err_t;

const char *rfc3161_err_str(rfc3161_err_t e);

/* Result of a successful verification. */
typedef struct {
    time_t   gen_time;      /* TSTInfo.genTime, as UTC unix seconds                 */
    uint64_t serial_lo;     /* low 64 bits of TSTInfo.serialNumber (logging/audit)   */
} rfc3161_result_t;

/*
 * Verify a DER-encoded RFC 3161 TimeStampToken.
 *
 *   token/token_len   the TimeStampToken (CMS ContentInfo) DER bytes
 *   expected_digest   32-byte SHA-256 the token must attest to (the image digest)
 *   trust_anchor      parsed, caller-owned trusted TSA root certificate(s)
 *   not_before        freshness floor: reject any genTime strictly before this (UTC
 *                     unix seconds). Pass 0 to disable. Callers should pass the larger
 *                     of the last accepted genTime and the firmware build time -- both
 *                     are clock-free lower bounds on "now".
 *   out               on RFC3161_OK, receives genTime and the token serial
 *
 * Returns RFC3161_OK or the first failing check. Performs no allocation beyond mbedTLS's
 * own certificate parsing, and never consults the device clock.
 */
rfc3161_err_t rfc3161_verify_token(const uint8_t *token, size_t token_len,
                                   const uint8_t expected_digest[32],
                                   mbedtls_x509_crt *trust_anchor,
                                   time_t not_before,
                                   rfc3161_result_t *out);

#ifdef __cplusplus
}
#endif
