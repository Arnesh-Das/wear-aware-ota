/*
 * image_verify.c -- streaming integrity/authenticity/freshness verification.
 *
 * See image_verify.h for the wire format and the four checks. The ordering below is
 * deliberate: cheap structural checks first, then the digest (already computed), then
 * the ECDSA verify, then NVS-backed freshness. Every path fails closed.
 */
#include "image_verify.h"

#include <string.h>
#include <stdlib.h>
#include <sys/time.h>
#include "esp_log.h"
#include "nvs.h"
#include "mbedtls/sha256.h"
#include "mbedtls/pk.h"
#include "rfc3161.h"

static const char *TAG = "image_verify";

/* Trust roots, embedded at build time (see main/CMakeLists.txt EMBED_TXTFILES).
 * vendor_pub.pem -- the ECDSA P-256 public key whose private half signs releases.
 * tsa_root.pem   -- the root certificate of the Time Stamping Authority we accept. */
extern const uint8_t vendor_pub_pem_start[] asm("_binary_vendor_pub_pem_start");
extern const uint8_t vendor_pub_pem_end[]   asm("_binary_vendor_pub_pem_end");
extern const uint8_t tsa_root_pem_start[]   asm("_binary_tsa_root_pem_start");
extern const uint8_t tsa_root_pem_end[]     asm("_binary_tsa_root_pem_end");

const char *image_verify_result_str(image_verify_result_t r)
{
    switch (r) {
        case IMAGE_VERIFY_OK:                    return "OK";
        case IMAGE_VERIFY_BAD_MAGIC:             return "BAD_MAGIC";
        case IMAGE_VERIFY_BAD_MANIFEST_VERSION:  return "BAD_MANIFEST_VERSION";
        case IMAGE_VERIFY_BAD_LENGTH:            return "BAD_LENGTH";
        case IMAGE_VERIFY_BAD_HASH:              return "BAD_HASH";
        case IMAGE_VERIFY_BAD_SIGNATURE:         return "BAD_SIGNATURE";
        case IMAGE_VERIFY_ROLLBACK_BLOCKED:      return "ROLLBACK_BLOCKED";
        case IMAGE_VERIFY_STALE_TIMESTAMP:       return "STALE_TIMESTAMP";
        case IMAGE_VERIFY_NO_TIMESTAMP:          return "NO_TIMESTAMP";
        case IMAGE_VERIFY_BAD_TIMESTAMP:         return "BAD_TIMESTAMP";
        case IMAGE_VERIFY_INTERNAL:              return "INTERNAL";
        default:                                 return "UNKNOWN";
    }
}

/* Read a u32/u64 freshness anchor from NVS; absent key means "no floor yet" (0). */
static uint32_t nvs_get_u32_or0(const char *key)
{
    nvs_handle_t h;
    if (nvs_open(IMAGE_NVS_NAMESPACE, NVS_READONLY, &h) != ESP_OK) {
        return 0;
    }
    uint32_t v = 0;
    if (nvs_get_u32(h, key, &v) != ESP_OK) {
        v = 0;
    }
    nvs_close(h);
    return v;
}

static uint64_t nvs_get_u64_or0(const char *key)
{
    nvs_handle_t h;
    if (nvs_open(IMAGE_NVS_NAMESPACE, NVS_READONLY, &h) != ESP_OK) {
        return 0;
    }
    uint64_t v = 0;
    if (nvs_get_u64(h, key, &v) != ESP_OK) {
        v = 0;
    }
    nvs_close(h);
    return v;
}

image_verify_result_t image_verify_begin(image_verify_ctx_t *ctx,
                                         const uint8_t *manifest_blob, size_t blob_len)
{
    if (ctx == NULL || manifest_blob == NULL) {
        return IMAGE_VERIFY_INTERNAL;
    }
    memset(ctx, 0, sizeof(*ctx));

    if (blob_len < sizeof(image_manifest_t)) {
        return IMAGE_VERIFY_BAD_LENGTH;
    }
    memcpy(&ctx->manifest, manifest_blob, sizeof(image_manifest_t));

    if (ctx->manifest.magic != IMAGE_MANIFEST_MAGIC) {
        return IMAGE_VERIFY_BAD_MAGIC;
    }
    if (ctx->manifest.manifest_version != IMAGE_MANIFEST_VERSION || ctx->manifest.flags != 0) {
        return IMAGE_VERIFY_BAD_MANIFEST_VERSION;
    }
    if (ctx->manifest.sig_len == 0 || ctx->manifest.sig_len > IMAGE_SIG_MAX_LEN) {
        return IMAGE_VERIFY_BAD_LENGTH;
    }
    if (ctx->manifest.tsa_token_len > IMAGE_TSA_TOKEN_MAX) {
        return IMAGE_VERIFY_BAD_LENGTH;
    }
    if (blob_len < sizeof(image_manifest_t) + ctx->manifest.tsa_token_len) {
        return IMAGE_VERIFY_BAD_LENGTH;
    }

    ctx->tsa_token_len = ctx->manifest.tsa_token_len;
    if (ctx->tsa_token_len > 0) {
        memcpy(ctx->tsa_token, manifest_blob + sizeof(image_manifest_t), ctx->tsa_token_len);
    }

    mbedtls_sha256_context *sha = calloc(1, sizeof(*sha));
    if (sha == NULL) {
        return IMAGE_VERIFY_INTERNAL;
    }
    mbedtls_sha256_init(sha);
    if (mbedtls_sha256_starts(sha, 0) != 0) {
        mbedtls_sha256_free(sha);
        free(sha);
        return IMAGE_VERIFY_INTERNAL;
    }
    ctx->sha_ctx = sha;
    ctx->manifest_ready = true;

    ESP_LOGI(TAG, "manifest accepted: fw_version=%u image_len=%u tsa_token=%u bytes",
             (unsigned)ctx->manifest.fw_version, (unsigned)ctx->manifest.image_len,
             (unsigned)ctx->tsa_token_len);
    return IMAGE_VERIFY_OK;
}

image_verify_result_t image_verify_update(image_verify_ctx_t *ctx,
                                          const uint8_t *chunk, size_t len)
{
    if (ctx == NULL || !ctx->manifest_ready || ctx->sha_ctx == NULL) {
        return IMAGE_VERIFY_INTERNAL;
    }
    if (len == 0) {
        return IMAGE_VERIFY_OK;
    }
    /* Refuse to hash more than the manifest promised: a body longer than image_len means
     * the stream disagrees with the signed header, which is itself a tamper signal. */
    if (ctx->body_seen + len > ctx->manifest.image_len) {
        ESP_LOGE(TAG, "body overruns signed image_len (%u + %u > %u)",
                 (unsigned)ctx->body_seen, (unsigned)len, (unsigned)ctx->manifest.image_len);
        return IMAGE_VERIFY_BAD_LENGTH;
    }
    if (mbedtls_sha256_update((mbedtls_sha256_context *)ctx->sha_ctx, chunk, len) != 0) {
        return IMAGE_VERIFY_INTERNAL;
    }
    ctx->body_seen += len;
    return IMAGE_VERIFY_OK;
}

/* Check 2: ECDSA P-256 over SHA-256 of the manifest's signed region. */
static image_verify_result_t check_signature(const image_manifest_t *m)
{
    uint8_t hdr_digest[32];
    if (mbedtls_sha256((const unsigned char *)m, IMAGE_MANIFEST_SIGNED_LEN, hdr_digest, 0) != 0) {
        return IMAGE_VERIFY_INTERNAL;
    }

    mbedtls_pk_context pk;
    mbedtls_pk_init(&pk);
    /* EMBED_TXTFILES appends a NUL; mbedTLS requires it to be counted for PEM input. */
    const size_t pem_len = (size_t)(vendor_pub_pem_end - vendor_pub_pem_start);
    image_verify_result_t rc = IMAGE_VERIFY_INTERNAL;
    if (mbedtls_pk_parse_public_key(&pk, vendor_pub_pem_start, pem_len) != 0) {
        ESP_LOGE(TAG, "vendor public key failed to parse -- build is misconfigured");
        goto out;
    }
    if (mbedtls_pk_verify(&pk, MBEDTLS_MD_SHA256, hdr_digest, sizeof(hdr_digest),
                          m->sig, m->sig_len) != 0) {
        rc = IMAGE_VERIFY_BAD_SIGNATURE;
        goto out;
    }
    rc = IMAGE_VERIFY_OK;
out:
    mbedtls_pk_free(&pk);
    return rc;
}

/* Check 4: RFC 3161 token over the image digest, and genTime not older than stored. */
static image_verify_result_t check_timestamp(image_verify_ctx_t *ctx)
{
    if (ctx->tsa_token_len == 0) {
        ESP_LOGE(TAG, "image carries no RFC 3161 timestamp -- refusing (freshness required)");
        return IMAGE_VERIFY_NO_TIMESTAMP;
    }

    mbedtls_x509_crt root;
    mbedtls_x509_crt_init(&root);
    const size_t root_len = (size_t)(tsa_root_pem_end - tsa_root_pem_start);
    image_verify_result_t rc = IMAGE_VERIFY_INTERNAL;
    if (mbedtls_x509_crt_parse(&root, tsa_root_pem_start, root_len) != 0) {
        ESP_LOGE(TAG, "TSA root certificate failed to parse -- build is misconfigured");
        goto out;
    }

    /* Freshness floor: the later of the last token we accepted and this firmware's own
     * build time. Both are lower bounds on "now" that require no device clock, and the
     * verifier additionally checks the TSA certificate was valid at the claimed genTime. */
    uint64_t last = nvs_get_u64_or0(IMAGE_NVS_KEY_TSTIME);
    uint64_t floor_s = (last > IMAGE_BUILD_EPOCH) ? last : (uint64_t)IMAGE_BUILD_EPOCH;

    rfc3161_result_t ts;
    rfc3161_err_t e = rfc3161_verify_token(ctx->tsa_token, ctx->tsa_token_len,
                                           ctx->manifest.image_sha256, &root,
                                           (time_t)floor_s, &ts);
    if (e != RFC3161_OK) {
        ESP_LOGE(TAG, "timestamp rejected: %s", rfc3161_err_str(e));
        /* Distinguish "older than we already accepted" from "structurally invalid" so
         * the fleet controller can tell a replay attempt from a broken signer. */
        rc = (e == RFC3161_ERR_TOO_OLD) ? IMAGE_VERIFY_STALE_TIMESTAMP
                                        : IMAGE_VERIFY_BAD_TIMESTAMP;
        goto out;
    }

    ctx->verified_time = ts.gen_time;

    /* Adopt the attested time as the system clock if we are behind it. The value is
     * TSA-signed and floor-checked, so it is strictly better than the 1970 epoch a
     * clockless boot starts from -- and it gives the TLS stack sane certificate dates
     * for the rest of this session. Never move the clock backwards. */
    struct timeval now = {0};
    if (gettimeofday(&now, NULL) == 0 && now.tv_sec < ts.gen_time) {
        struct timeval adopted = { .tv_sec = ts.gen_time, .tv_usec = 0 };
        if (settimeofday(&adopted, NULL) == 0) {
            ESP_LOGI(TAG, "system clock advanced to attested time %lld",
                     (long long)ts.gen_time);
        }
    }
    rc = IMAGE_VERIFY_OK;
out:
    mbedtls_x509_crt_free(&root);
    return rc;
}

image_verify_result_t image_verify_check_manifest(image_verify_ctx_t *ctx)
{
    if (ctx == NULL || !ctx->manifest_ready) {
        return IMAGE_VERIFY_INTERNAL;
    }

    /* --- Check 2: authenticity --- */
    image_verify_result_t rc = check_signature(&ctx->manifest);
    if (rc != IMAGE_VERIFY_OK) {
        ESP_LOGE(TAG, "signature check failed: %s", image_verify_result_str(rc));
        return rc;
    }

    /* --- Check 3: anti-rollback --- */
    uint32_t stored = nvs_get_u32_or0(IMAGE_NVS_KEY_FWVER);
    if (ctx->manifest.fw_version < stored) {
        ESP_LOGE(TAG, "rollback blocked: image fw_version=%u < installed %u",
                 (unsigned)ctx->manifest.fw_version, (unsigned)stored);
        return IMAGE_VERIFY_ROLLBACK_BLOCKED;
    }

    /* --- Check 4: freshness --- */
    rc = check_timestamp(ctx);
    if (rc != IMAGE_VERIFY_OK) {
        return rc;
    }

    ESP_LOGI(TAG, "manifest VERIFIED: ECDSA ok, fw_version %u>=%u, TSA genTime=%lld "
                  "(integrity still pending until the body streams)",
             (unsigned)ctx->manifest.fw_version, (unsigned)stored,
             (long long)ctx->verified_time);
    return IMAGE_VERIFY_OK;
}

image_verify_result_t image_verify_finish(image_verify_ctx_t *ctx)
{
    if (ctx == NULL || !ctx->manifest_ready || ctx->sha_ctx == NULL) {
        return IMAGE_VERIFY_INTERNAL;
    }

    if (ctx->body_seen != ctx->manifest.image_len) {
        ESP_LOGE(TAG, "truncated image: hashed %u of %u bytes",
                 (unsigned)ctx->body_seen, (unsigned)ctx->manifest.image_len);
        return IMAGE_VERIFY_BAD_LENGTH;
    }

    /* --- Check 1: integrity (the signature already committed to this digest) --- */
    uint8_t digest[32];
    if (mbedtls_sha256_finish((mbedtls_sha256_context *)ctx->sha_ctx, digest) != 0) {
        return IMAGE_VERIFY_INTERNAL;
    }
    if (memcmp(digest, ctx->manifest.image_sha256, sizeof(digest)) != 0) {
        ESP_LOGE(TAG, "SHA-256 mismatch: image body does not match the signed digest");
        return IMAGE_VERIFY_BAD_HASH;
    }

    ESP_LOGI(TAG, "image integrity VERIFIED: %u bytes match the signed SHA-256",
             (unsigned)ctx->body_seen);
    return IMAGE_VERIFY_OK;
}

esp_err_t image_verify_commit(const image_verify_ctx_t *ctx)
{
    if (ctx == NULL || !ctx->manifest_ready) {
        return ESP_ERR_INVALID_ARG;
    }
    nvs_handle_t h;
    esp_err_t err = nvs_open(IMAGE_NVS_NAMESPACE, NVS_READWRITE, &h);
    if (err != ESP_OK) {
        return err;
    }
    err = nvs_set_u32(h, IMAGE_NVS_KEY_FWVER, ctx->manifest.fw_version);
    if (err == ESP_OK) {
        err = nvs_set_u64(h, IMAGE_NVS_KEY_TSTIME, (uint64_t)ctx->verified_time);
    }
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    nvs_close(h);
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "freshness anchors committed: fw_version=%u tsa_time=%lld",
                 (unsigned)ctx->manifest.fw_version, (long long)ctx->verified_time);
    }
    return err;
}

void image_verify_free(image_verify_ctx_t *ctx)
{
    if (ctx == NULL) {
        return;
    }
    if (ctx->sha_ctx != NULL) {
        mbedtls_sha256_free((mbedtls_sha256_context *)ctx->sha_ctx);
        free(ctx->sha_ctx);
        ctx->sha_ctx = NULL;
    }
    ctx->manifest_ready = false;
}
