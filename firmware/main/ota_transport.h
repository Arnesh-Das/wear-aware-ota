/*
 * ota_transport.h -- TLS transport for the OTA image.
 *
 * MANIFEST-FIRST DESIGN (this is what preserves the PRE-WRITE invariant)
 * ---------------------------------------------------------------------
 * The naive secure-OTA flow streams the whole image straight into partition B and only
 * then checks it. That is unacceptable here: writing the image is exactly the flash
 * expenditure the health gate exists to avoid, so we must decide BEFORE any write.
 *
 * The manifest makes this possible. Because the ECDSA signature covers a header that
 * *commits to* the image digest, everything except integrity can be settled from the
 * manifest alone:
 *
 *   1. HTTP Range request for the manifest only (a few hundred bytes).
 *      -> signature, anti-rollback, and RFC 3161 freshness all verified here.
 *   2. Run the health gate. If it does not ADMIT, we stop having written nothing
 *      and having downloaded almost nothing.
 *   3. Only on ADMIT: stream the body, writing to partition B while hashing it, and
 *      abort the write if the final digest disagrees with the signed manifest.
 *
 * So an unauthenticated, stale, or replayed image never costs a single P/E cycle, and a
 * healthy-but-corrupt download is caught before the boot flag is set.
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Called for each body chunk as it arrives. Return false to abort the transfer. */
typedef bool (*ota_body_cb_t)(void *user, const uint8_t *chunk, size_t len);

typedef struct {
    const char *url;             /* https:// URL of the manifest+image blob        */
    uint32_t    timeout_ms;      /* per-request timeout                            */
    bool        skip_common_name_check; /* leave false in production               */
} ota_transport_cfg_t;

/*
 * Fetch the leading `want` bytes (manifest header + TSA token) using a Range request.
 * Writes at most `buf_len` bytes into `buf` and reports how many arrived in `out_len`.
 * Servers that ignore Range are handled: we simply stop reading once `want` is met.
 */
esp_err_t ota_transport_fetch_manifest(const ota_transport_cfg_t *cfg,
                                       uint8_t *buf, size_t buf_len,
                                       size_t want, size_t *out_len);

/*
 * Stream the image body, i.e. the bytes from `offset` to the end of the resource, into
 * `cb`. Used only after the gate has ADMITted. Returns ESP_FAIL if the callback aborted.
 */
esp_err_t ota_transport_stream_body(const ota_transport_cfg_t *cfg, size_t offset,
                                    ota_body_cb_t cb, void *user);

#ifdef __cplusplus
}
#endif
