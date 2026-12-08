/*
 * secure_verify.cpp -- ESP8266 implementation. See secure_verify.h for the check list
 * and the two stated reductions relative to the ESP32 build.
 *
 * Self-contained: a minimal DER walker plus BearSSL for SHA-256 and ECDSA P-256. No
 * dynamic allocation, so the whole verification runs in a few hundred bytes of stack.
 */
#include "secure_verify.h"
#include "fixtures.h"

#include <string.h>
#include <bearssl/bearssl.h>

/* ---- wire format (mirrors image_verify.h) -------------------------------- */
#define MANIFEST_MAGIC      0x53484F54u
#define MANIFEST_VERSION    1u
#define SIGNED_LEN          56u
#define HEADER_LEN          140u
#define SHA256_LEN          32u

/* ---- little-endian loads: the blob is packed, the Xtensa is alignment-fussy ---- */
static uint16_t rd16(const uint8_t *p) { return (uint16_t)(p[0] | (p[1] << 8)); }
static uint32_t rd32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

const char *sv_result_str(sv_result_t r)
{
    switch (r) {
        case SV_OK:                return "OK";
        case SV_BAD_MAGIC:         return "BAD_MAGIC";
        case SV_BAD_LENGTH:        return "BAD_LENGTH";
        case SV_BAD_HASH:          return "BAD_HASH";
        case SV_BAD_SIGNATURE:     return "BAD_SIGNATURE";
        case SV_ROLLBACK_BLOCKED:  return "ROLLBACK_BLOCKED";
        case SV_NO_TIMESTAMP:      return "NO_TIMESTAMP";
        case SV_BAD_TIMESTAMP:     return "BAD_TIMESTAMP";
        case SV_STALE_TIMESTAMP:   return "STALE_TIMESTAMP";
        default:                   return "UNKNOWN";
    }
}

/* ---- minimal DER walker -------------------------------------------------- */
typedef struct { const uint8_t *p; const uint8_t *end; } der_t;

/* Read the TLV at d->p, require `tag`, hand back the content span, advance past it. */
static bool der_get(der_t *d, uint8_t tag, const uint8_t **content, size_t *len)
{
    if (d->p >= d->end || *d->p != tag) return false;
    const uint8_t *q = d->p + 1;
    if (q >= d->end) return false;
    size_t n = *q++;
    if (n & 0x80) {
        size_t k = n & 0x7F;
        if (k == 0 || k > 4 || q + k > d->end) return false;
        n = 0;
        while (k--) n = (n << 8) | *q++;
    }
    if (q + n > d->end) return false;
    if (content) *content = q;
    if (len) *len = n;
    d->p = q + n;
    return true;
}

/* Enter a constructed TLV: `inner` walks its content, outer advances past the whole. */
static bool der_enter(der_t *d, uint8_t tag, der_t *inner)
{
    const uint8_t *c; size_t n;
    if (!der_get(d, tag, &c, &n)) return false;
    inner->p = c;
    inner->end = c + n;
    return true;
}

/* Skip one TLV of any tag. */
static bool der_skip(der_t *d)
{
    if (d->p >= d->end) return false;
    return der_get(d, *d->p, NULL, NULL);
}

#define TAG_SEQ 0x30
#define TAG_SET 0x31
#define TAG_OID 0x06
#define TAG_OCT 0x04
#define TAG_INT 0x02
#define TAG_GEN 0x18
#define TAG_C0  0xA0

static const uint8_t OID_SIGNED_DATA[]    = {0x2A,0x86,0x48,0x86,0xF7,0x0D,0x01,0x07,0x02};
static const uint8_t OID_CT_TSTINFO[]     = {0x2A,0x86,0x48,0x86,0xF7,0x0D,0x01,0x09,0x10,0x01,0x04};
static const uint8_t OID_MESSAGE_DIGEST[] = {0x2A,0x86,0x48,0x86,0xF7,0x0D,0x01,0x09,0x04};
static const uint8_t OID_SHA256[]         = {0x60,0x86,0x48,0x01,0x65,0x03,0x04,0x02,0x01};

static bool der_expect_oid(der_t *d, const uint8_t *oid, size_t oid_len)
{
    const uint8_t *c; size_t n;
    if (!der_get(d, TAG_OID, &c, &n)) return false;
    return (n == oid_len) && (memcmp(c, oid, n) == 0);
}

/* ---- crypto helpers ------------------------------------------------------ */
static void sha256(const uint8_t *data, size_t len, uint8_t out[32])
{
    br_sha256_context ctx;
    br_sha256_init(&ctx);
    br_sha256_update(&ctx, data, len);
    br_sha256_out(&ctx, out);
}

/* ECDSA P-256 over a SHA-256 digest, DER-encoded signature, raw uncompressed pubkey. */
static bool ecdsa_verify(const uint8_t *pub_point, size_t pub_len,
                         const uint8_t hash[32], const uint8_t *sig, size_t sig_len)
{
    br_ec_public_key pk;
    pk.curve = BR_EC_secp256r1;
    pk.q = (unsigned char *)pub_point;
    pk.qlen = pub_len;

    br_ecdsa_vrfy vrfy = br_ecdsa_vrfy_asn1_get_default();
    const br_ec_impl *ec = br_ec_get_default();
    return vrfy(ec, hash, 32, &pk, sig, sig_len) == 1;
}

/* ---- GeneralizedTime ----------------------------------------------------- */
static bool parse_gentime(const uint8_t *s, size_t len, uint64_t *out)
{
    if (len < 15) return false;
    for (int i = 0; i < 14; ++i) if (s[i] < '0' || s[i] > '9') return false;
    #define D2(i) ((s[i] - '0') * 10 + (s[(i) + 1] - '0'))
    int year = D2(0) * 100 + D2(2), month = D2(4), day = D2(6);
    int hour = D2(8), min = D2(10), sec = D2(12);
    #undef D2
    if (month < 1 || month > 12 || day < 1 || day > 31) return false;
    /* days_from_civil -- same algorithm as the ESP32 build, no timegm() needed. */
    int y = year - (month <= 2);
    int era = (y >= 0 ? y : y - 399) / 400;
    unsigned yoe = (unsigned)(y - era * 400);
    unsigned doy = (unsigned)((153 * (month + (month > 2 ? -3 : 9)) + 2) / 5 + day - 1);
    unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    long days = (long)era * 146097 + (long)doe - 719468;
    *out = (uint64_t)((long long)days * 86400LL + hour * 3600 + min * 60 + sec);
    return true;
}

/* ---- RFC 3161 ------------------------------------------------------------ */
static sv_result_t verify_token(const uint8_t *token, size_t token_len,
                                const uint8_t expected_digest[32], uint64_t *gen_time)
{
    der_t top = { token, token + token_len }, ci, inner, sd;

    /* ContentInfo ::= SEQUENCE { contentType, [0] EXPLICIT SignedData } */
    if (!der_enter(&top, TAG_SEQ, &ci)) return SV_BAD_TIMESTAMP;
    if (!der_expect_oid(&ci, OID_SIGNED_DATA, sizeof(OID_SIGNED_DATA))) return SV_BAD_TIMESTAMP;
    if (!der_enter(&ci, TAG_C0, &inner)) return SV_BAD_TIMESTAMP;
    if (!der_enter(&inner, TAG_SEQ, &sd)) return SV_BAD_TIMESTAMP;

    if (!der_skip(&sd)) return SV_BAD_TIMESTAMP;                 /* version           */
    if (!der_get(&sd, TAG_SET, NULL, NULL)) return SV_BAD_TIMESTAMP; /* digestAlgorithms */

    /* encapContentInfo ::= SEQUENCE { eContentType, [0] EXPLICIT OCTET STRING } */
    der_t eci, econ;
    if (!der_enter(&sd, TAG_SEQ, &eci)) return SV_BAD_TIMESTAMP;
    if (!der_expect_oid(&eci, OID_CT_TSTINFO, sizeof(OID_CT_TSTINFO))) return SV_BAD_TIMESTAMP;
    if (!der_enter(&eci, TAG_C0, &econ)) return SV_BAD_TIMESTAMP;
    const uint8_t *tstinfo; size_t tstinfo_len;
    if (!der_get(&econ, TAG_OCT, &tstinfo, &tstinfo_len)) return SV_BAD_TIMESTAMP;

    /* certificates [0] IMPLICIT -- present, but we pin the signer key instead of
     * building a chain from it (see the header note). Skipped, not trusted. */
    if (sd.p < sd.end && *sd.p == TAG_C0) {
        if (!der_get(&sd, TAG_C0, NULL, NULL)) return SV_BAD_TIMESTAMP;
    }
    if (sd.p < sd.end && *sd.p == 0xA1) {                        /* crls [1] OPTIONAL  */
        if (!der_get(&sd, 0xA1, NULL, NULL)) return SV_BAD_TIMESTAMP;
    }

    /* --- TSTInfo: messageImprint must equal the image digest --- */
    {
        der_t t = { tstinfo, tstinfo + tstinfo_len }, ti, mi, alg;
        if (!der_enter(&t, TAG_SEQ, &ti)) return SV_BAD_TIMESTAMP;
        if (!der_skip(&ti)) return SV_BAD_TIMESTAMP;             /* version            */
        if (!der_skip(&ti)) return SV_BAD_TIMESTAMP;             /* policy             */
        if (!der_enter(&ti, TAG_SEQ, &mi)) return SV_BAD_TIMESTAMP;
        if (!der_enter(&mi, TAG_SEQ, &alg)) return SV_BAD_TIMESTAMP;
        if (!der_expect_oid(&alg, OID_SHA256, sizeof(OID_SHA256))) return SV_BAD_TIMESTAMP;
        const uint8_t *hashed; size_t hashed_len;
        if (!der_get(&mi, TAG_OCT, &hashed, &hashed_len)) return SV_BAD_TIMESTAMP;
        if (hashed_len != 32 || memcmp(hashed, expected_digest, 32) != 0) {
            return SV_BAD_TIMESTAMP;
        }
        if (!der_skip(&ti)) return SV_BAD_TIMESTAMP;             /* serialNumber       */
        const uint8_t *gt; size_t gt_len;
        if (!der_get(&ti, TAG_GEN, &gt, &gt_len)) return SV_BAD_TIMESTAMP;
        if (!parse_gentime(gt, gt_len, gen_time)) return SV_BAD_TIMESTAMP;
    }

    /* --- SignerInfo --- */
    der_t sis, si;
    if (!der_enter(&sd, TAG_SET, &sis)) return SV_BAD_TIMESTAMP;
    if (!der_enter(&sis, TAG_SEQ, &si)) return SV_BAD_TIMESTAMP;
    if (!der_skip(&si)) return SV_BAD_TIMESTAMP;                 /* version            */
    if (!der_skip(&si)) return SV_BAD_TIMESTAMP;                 /* sid                */
    if (!der_skip(&si)) return SV_BAD_TIMESTAMP;                 /* digestAlgorithm    */

    /* signedAttrs [0] IMPLICIT SET OF Attribute -- required for a TimeStampToken. */
    if (si.p >= si.end || *si.p != TAG_C0) return SV_BAD_TIMESTAMP;
    const uint8_t *attrs_tlv = si.p;
    const uint8_t *attrs; size_t attrs_len;
    if (!der_get(&si, TAG_C0, &attrs, &attrs_len)) return SV_BAD_TIMESTAMP;
    size_t attrs_total = (size_t)(attrs - attrs_tlv) + attrs_len;

    /* messageDigest attribute must equal SHA-256(TSTInfo). */
    {
        uint8_t want[32];
        sha256(tstinfo, tstinfo_len, want);
        der_t a = { attrs, attrs + attrs_len };
        bool matched = false;
        while (a.p < a.end) {
            der_t attr;
            if (!der_enter(&a, TAG_SEQ, &attr)) return SV_BAD_TIMESTAMP;
            const uint8_t *oid; size_t oid_len;
            if (!der_get(&attr, TAG_OID, &oid, &oid_len)) return SV_BAD_TIMESTAMP;
            if (oid_len == sizeof(OID_MESSAGE_DIGEST) &&
                memcmp(oid, OID_MESSAGE_DIGEST, oid_len) == 0) {
                der_t vals;
                if (!der_enter(&attr, TAG_SET, &vals)) return SV_BAD_TIMESTAMP;
                const uint8_t *dg; size_t dg_len;
                if (!der_get(&vals, TAG_OCT, &dg, &dg_len)) return SV_BAD_TIMESTAMP;
                if (dg_len != 32 || memcmp(dg, want, 32) != 0) return SV_BAD_TIMESTAMP;
                matched = true;
                break;
            }
        }
        if (!matched) return SV_BAD_TIMESTAMP;
    }

    /* RFC 5652 s5.4: the signature covers the SET OF encoding, i.e. the [0] IMPLICIT tag
     * (0xA0) replaced by SET (0x31). Only the first byte differs, so hash it separately. */
    uint8_t attrs_digest[32];
    {
        br_sha256_context c;
        const uint8_t set_tag = TAG_SET;
        br_sha256_init(&c);
        br_sha256_update(&c, &set_tag, 1);
        br_sha256_update(&c, attrs_tlv + 1, attrs_total - 1);
        br_sha256_out(&c, attrs_digest);
    }

    if (!der_skip(&si)) return SV_BAD_TIMESTAMP;                 /* signatureAlgorithm */
    const uint8_t *sig; size_t sig_len;
    if (!der_get(&si, TAG_OCT, &sig, &sig_len)) return SV_BAD_TIMESTAMP;

    /* Pinned TSA signer key (see header note (a)). */
    uint8_t tsa_pub[sizeof(TSA_PUB_POINT)];
    memcpy_P(tsa_pub, TSA_PUB_POINT, sizeof(tsa_pub));
    if (!ecdsa_verify(tsa_pub, sizeof(tsa_pub), attrs_digest, sig, sig_len)) {
        return SV_BAD_TIMESTAMP;
    }
    return SV_OK;
}

/* ---- top level ----------------------------------------------------------- */
sv_result_t sv_verify_image(const uint8_t *blob, size_t blob_len,
                            uint32_t stored_fw_version, uint64_t ts_floor,
                            sv_info_t *out)
{
    if (blob == NULL || blob_len < HEADER_LEN) return SV_BAD_LENGTH;

    if (rd32(blob) != MANIFEST_MAGIC) return SV_BAD_MAGIC;
    if (rd16(blob + 4) != MANIFEST_VERSION || rd16(blob + 6) != 0) return SV_BAD_MAGIC;

    uint32_t image_len  = rd32(blob + 8);
    uint32_t fw_version = rd32(blob + 12);
    const uint8_t *digest = blob + 24;
    uint16_t sig_len   = rd16(blob + SIGNED_LEN);
    const uint8_t *sig = blob + SIGNED_LEN + 2;
    uint16_t token_len = rd16(blob + 138);
    const uint8_t *token = blob + HEADER_LEN;

    if (sig_len == 0 || sig_len > 80) return SV_BAD_LENGTH;
    if ((size_t)HEADER_LEN + token_len + image_len != blob_len) return SV_BAD_LENGTH;

    const uint8_t *body = token + token_len;

    /* --- Check 1: integrity --- */
    uint8_t actual[32];
    sha256(body, image_len, actual);
    if (memcmp(actual, digest, 32) != 0) return SV_BAD_HASH;

    /* --- Check 2: authenticity (ECDSA over SHA-256 of the 56-byte signed header) --- */
    uint8_t hdr_digest[32];
    sha256(blob, SIGNED_LEN, hdr_digest);
    uint8_t vendor_pub[sizeof(VENDOR_PUB_POINT)];
    memcpy_P(vendor_pub, VENDOR_PUB_POINT, sizeof(vendor_pub));
    if (!ecdsa_verify(vendor_pub, sizeof(vendor_pub), hdr_digest, sig, sig_len)) {
        return SV_BAD_SIGNATURE;
    }

    /* --- Check 3: anti-rollback --- */
    if (fw_version < stored_fw_version) return SV_ROLLBACK_BLOCKED;

    /* --- Check 4: freshness --- */
    if (token_len == 0) return SV_NO_TIMESTAMP;
    uint64_t gen_time = 0;
    sv_result_t r = verify_token(token, token_len, digest, &gen_time);
    if (r != SV_OK) return r;
    if (gen_time < ts_floor) return SV_STALE_TIMESTAMP;

    if (out != NULL) {
        out->fw_version = fw_version;
        out->gen_time = gen_time;
        out->image_len = image_len;
    }
    return SV_OK;
}
