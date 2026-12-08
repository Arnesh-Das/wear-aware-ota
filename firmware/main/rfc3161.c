/*
 * rfc3161.c -- RFC 3161 TimeStampToken verification on top of the mbedTLS ASN.1/X.509
 * primitives that ship with ESP-IDF. See rfc3161.h for what is checked and why.
 *
 * The parser is deliberately strict: every structure is walked in the order the RFC
 * mandates, and anything unexpected is a hard failure rather than a skipped field. A
 * timestamp we cannot fully verify is worth nothing, so there is no partial-success path.
 */
#include "rfc3161.h"

#include <string.h>
#include "esp_log.h"
#include "mbedtls/asn1.h"
#include "mbedtls/sha256.h"
#include "mbedtls/pk.h"

static const char *TAG = "rfc3161";

/* ---- OIDs (DER content bytes, without the 0x06 tag/length) ---------------- */
static const uint8_t OID_SIGNED_DATA[]    = {0x2A,0x86,0x48,0x86,0xF7,0x0D,0x01,0x07,0x02};
static const uint8_t OID_CT_TSTINFO[]     = {0x2A,0x86,0x48,0x86,0xF7,0x0D,0x01,0x09,0x10,0x01,0x04};
static const uint8_t OID_MESSAGE_DIGEST[] = {0x2A,0x86,0x48,0x86,0xF7,0x0D,0x01,0x09,0x04};
static const uint8_t OID_SHA256[]         = {0x60,0x86,0x48,0x01,0x65,0x03,0x04,0x02,0x01};
static const uint8_t OID_KP_TIMESTAMPING[]= {0x2B,0x06,0x01,0x05,0x05,0x07,0x03,0x08};

#define TAG_CTX_0_CONSTRUCTED (MBEDTLS_ASN1_CONTEXT_SPECIFIC | MBEDTLS_ASN1_CONSTRUCTED | 0)
#define TAG_CTX_1_CONSTRUCTED (MBEDTLS_ASN1_CONTEXT_SPECIFIC | MBEDTLS_ASN1_CONSTRUCTED | 1)
#define TAG_SEQUENCE          (MBEDTLS_ASN1_SEQUENCE | MBEDTLS_ASN1_CONSTRUCTED)
#define TAG_SET               (MBEDTLS_ASN1_SET | MBEDTLS_ASN1_CONSTRUCTED)

const char *rfc3161_err_str(rfc3161_err_t e)
{
    switch (e) {
        case RFC3161_OK:                    return "OK";
        case RFC3161_ERR_MALFORMED:         return "malformed DER";
        case RFC3161_ERR_NOT_SIGNED_DATA:   return "not a CMS SignedData";
        case RFC3161_ERR_NOT_TSTINFO:       return "encapsulated content is not TSTInfo";
        case RFC3161_ERR_DIGEST_MISMATCH:   return "messageImprint does not match image digest";
        case RFC3161_ERR_BAD_HASH_ALG:      return "messageImprint hash algorithm is not SHA-256";
        case RFC3161_ERR_NO_CERT:           return "no TSA certificate in token";
        case RFC3161_ERR_CHAIN:             return "TSA certificate does not chain to trusted root";
        case RFC3161_ERR_NO_TIMESTAMP_EKU:  return "TSA certificate lacks id-kp-timeStamping";
        case RFC3161_ERR_ATTR_MISMATCH:     return "signedAttrs messageDigest mismatch";
        case RFC3161_ERR_SIGNATURE:         return "SignerInfo signature invalid";
        case RFC3161_ERR_BAD_GENTIME:       return "unparseable genTime";
        case RFC3161_ERR_CERT_EXPIRED_AT_SIGNING:
            return "TSA certificate was not valid at the claimed signing time";
        case RFC3161_ERR_TOO_OLD:           return "genTime precedes the freshness floor";
        default:                            return "unknown";
    }
}

/* Compare the OID at *p (expects a full OID TLV) with `oid`; advances *p past it. */
static bool expect_oid(unsigned char **p, const unsigned char *end,
                       const uint8_t *oid, size_t oid_len)
{
    size_t len;
    if (mbedtls_asn1_get_tag(p, end, &len, MBEDTLS_ASN1_OID) != 0) {
        return false;
    }
    bool match = (len == oid_len) && (memcmp(*p, oid, oid_len) == 0);
    *p += len;
    return match;
}

/* Skip one complete TLV at *p. */
static bool skip_tlv(unsigned char **p, const unsigned char *end)
{
    if (*p >= end) return false;
    int tag = **p;
    size_t len;
    if (mbedtls_asn1_get_tag(p, end, &len, tag) != 0) {
        return false;
    }
    *p += len;
    return true;
}

/* Civil date -> UTC unix seconds (Howard Hinnant's days_from_civil). Used for both
 * GeneralizedTime and X.509 validity dates; avoids timegm(), which is not portable
 * across the ESP8266 and ESP32 toolchains. */
static time_t civil_to_unix(int year, int month, int day, int hour, int min, int sec)
{
    int y = year - (month <= 2);
    int era = (y >= 0 ? y : y - 399) / 400;
    unsigned yoe = (unsigned)(y - era * 400);
    unsigned doy = (unsigned)((153 * (month + (month > 2 ? -3 : 9)) + 2) / 5 + day - 1);
    unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    long days = (long)era * 146097 + (long)doe - 719468;
    return (time_t)(days * 86400L + hour * 3600L + min * 60L + sec);
}

/* Parse an ASN.1 GeneralizedTime ("YYYYMMDDHHMMSS[.f...]Z") into UTC unix seconds. */
static bool parse_gentime(const unsigned char *s, size_t len, time_t *out)
{
    if (len < 15) return false;   /* 14 digits + 'Z' minimum */
    for (int i = 0; i < 14; ++i) {
        if (s[i] < '0' || s[i] > '9') return false;
    }
    #define D2(i) ((s[i] - '0') * 10 + (s[(i) + 1] - '0'))
    int year  = D2(0) * 100 + D2(2);
    int month = D2(4);
    int day   = D2(6);
    int hour  = D2(8);
    int min   = D2(10);
    int sec   = D2(12);
    #undef D2
    if (month < 1 || month > 12 || day < 1 || day > 31 ||
        hour > 23 || min > 59 || sec > 60) {
        return false;
    }
    *out = civil_to_unix(year, month, day, hour, min, sec);
    return true;
}

/* mbedtls_x509_time -> UTC unix seconds. */
static time_t x509_time_to_unix(const mbedtls_x509_time *t)
{
    return civil_to_unix(t->year, t->mon, t->day, t->hour, t->min, t->sec);
}

/* Locate the messageDigest attribute inside a SET OF Attribute and compare it to `want`. */
static bool signed_attrs_digest_matches(unsigned char *p, const unsigned char *end,
                                        const uint8_t want[32])
{
    while (p < end) {
        size_t alen;
        if (mbedtls_asn1_get_tag(&p, end, &alen, TAG_SEQUENCE) != 0) {
            return false;
        }
        unsigned char *aend = p + alen;
        size_t olen;
        unsigned char *save = p;
        if (mbedtls_asn1_get_tag(&p, aend, &olen, MBEDTLS_ASN1_OID) != 0) {
            return false;
        }
        bool is_md = (olen == sizeof(OID_MESSAGE_DIGEST)) &&
                     (memcmp(p, OID_MESSAGE_DIGEST, olen) == 0);
        p += olen;
        if (is_md) {
            size_t slen;
            if (mbedtls_asn1_get_tag(&p, aend, &slen, TAG_SET) != 0) return false;
            size_t dlen;
            if (mbedtls_asn1_get_tag(&p, aend, &dlen, MBEDTLS_ASN1_OCTET_STRING) != 0) return false;
            return (dlen == 32) && (memcmp(p, want, 32) == 0);
        }
        (void)save;
        p = aend;   /* not the attribute we want -- move to the next one */
    }
    return false;
}

rfc3161_err_t rfc3161_verify_token(const uint8_t *token, size_t token_len,
                                   const uint8_t expected_digest[32],
                                   mbedtls_x509_crt *trust_anchor,
                                   time_t not_before,
                                   rfc3161_result_t *out)
{
    if (token == NULL || expected_digest == NULL || trust_anchor == NULL || out == NULL) {
        return RFC3161_ERR_MALFORMED;
    }
    memset(out, 0, sizeof(*out));

    unsigned char *p = (unsigned char *)token;
    const unsigned char *end = token + token_len;
    size_t len;

    /* ---- ContentInfo ::= SEQUENCE { contentType, [0] EXPLICIT content } ---- */
    if (mbedtls_asn1_get_tag(&p, end, &len, TAG_SEQUENCE) != 0) return RFC3161_ERR_MALFORMED;
    end = p + len;
    if (!expect_oid(&p, end, OID_SIGNED_DATA, sizeof(OID_SIGNED_DATA))) {
        return RFC3161_ERR_NOT_SIGNED_DATA;
    }
    if (mbedtls_asn1_get_tag(&p, end, &len, TAG_CTX_0_CONSTRUCTED) != 0) return RFC3161_ERR_MALFORMED;

    /* ---- SignedData ::= SEQUENCE ---- */
    if (mbedtls_asn1_get_tag(&p, end, &len, TAG_SEQUENCE) != 0) return RFC3161_ERR_MALFORMED;
    const unsigned char *sd_end = p + len;

    int version;
    if (mbedtls_asn1_get_int(&p, sd_end, &version) != 0) return RFC3161_ERR_MALFORMED;
    if (mbedtls_asn1_get_tag(&p, sd_end, &len, TAG_SET) != 0) return RFC3161_ERR_MALFORMED;
    p += len;   /* digestAlgorithms -- not needed; the SignerInfo carries the real one */

    /* ---- encapContentInfo ::= SEQUENCE { eContentType, [0] EXPLICIT OCTET STRING } ---- */
    if (mbedtls_asn1_get_tag(&p, sd_end, &len, TAG_SEQUENCE) != 0) return RFC3161_ERR_MALFORMED;
    const unsigned char *eci_end = p + len;
    if (!expect_oid(&p, eci_end, OID_CT_TSTINFO, sizeof(OID_CT_TSTINFO))) {
        return RFC3161_ERR_NOT_TSTINFO;
    }
    if (mbedtls_asn1_get_tag(&p, eci_end, &len, TAG_CTX_0_CONSTRUCTED) != 0) return RFC3161_ERR_MALFORMED;
    if (mbedtls_asn1_get_tag(&p, eci_end, &len, MBEDTLS_ASN1_OCTET_STRING) != 0) return RFC3161_ERR_MALFORMED;
    const unsigned char *tstinfo = p;
    const size_t tstinfo_len = len;
    p = (unsigned char *)eci_end;

    /* ---- certificates [0] IMPLICIT CertificateSet OPTIONAL ---- */
    mbedtls_x509_crt tsa_cert;
    mbedtls_x509_crt_init(&tsa_cert);
    bool have_cert = false;
    if (p < sd_end && *p == TAG_CTX_0_CONSTRUCTED) {
        if (mbedtls_asn1_get_tag(&p, sd_end, &len, TAG_CTX_0_CONSTRUCTED) != 0) {
            mbedtls_x509_crt_free(&tsa_cert);
            return RFC3161_ERR_MALFORMED;
        }
        const unsigned char *certs_end = p + len;
        while (p < certs_end) {
            unsigned char *cert_start = p;
            size_t clen;
            if (mbedtls_asn1_get_tag(&p, certs_end, &clen, TAG_SEQUENCE) != 0) break;
            size_t total = (size_t)(p - cert_start) + clen;   /* header + content */
            if (mbedtls_x509_crt_parse_der(&tsa_cert, cert_start, total) == 0) {
                have_cert = true;
            }
            p = cert_start + total;
        }
    }
    if (!have_cert) {
        mbedtls_x509_crt_free(&tsa_cert);
        return RFC3161_ERR_NO_CERT;
    }

    /* crls [1] IMPLICIT OPTIONAL -- skipped; revocation is out of scope on-device. */
    if (p < sd_end && *p == TAG_CTX_1_CONSTRUCTED) {
        if (!skip_tlv(&p, sd_end)) {
            mbedtls_x509_crt_free(&tsa_cert);
            return RFC3161_ERR_MALFORMED;
        }
    }

    rfc3161_err_t rc = RFC3161_ERR_MALFORMED;

    /* ---- TSA certificate: chain + timeStamping EKU ---- */
    uint32_t flags = 0;
    (void)mbedtls_x509_crt_verify(&tsa_cert, trust_anchor, NULL, NULL, &flags, NULL, NULL);
    /* mbedTLS judges validity dates against the DEVICE clock, which is meaningless here
     * (no RTC; establishing time is what this token is for). We drop those two flags and
     * require the cryptographic chain to be sound -- then, once genTime is known, check
     * the certificate was valid AT SIGNING TIME below, which is the check that actually
     * matters and needs no clock. See rfc3161.h and docs/security_model.md. */
    flags &= ~(uint32_t)(MBEDTLS_X509_BADCERT_EXPIRED | MBEDTLS_X509_BADCERT_FUTURE);
    if (flags != 0) {
        ESP_LOGE(TAG, "TSA chain verify failed, flags=0x%08x", (unsigned)flags);
        rc = RFC3161_ERR_CHAIN;
        goto done;
    }
    if (mbedtls_x509_crt_check_extended_key_usage(&tsa_cert,
            (const char *)OID_KP_TIMESTAMPING, sizeof(OID_KP_TIMESTAMPING)) != 0) {
        rc = RFC3161_ERR_NO_TIMESTAMP_EKU;
        goto done;
    }

    /* ---- TSTInfo: messageImprint must equal the image digest; capture genTime ---- */
    {
        unsigned char *tp = (unsigned char *)tstinfo;
        const unsigned char *tend = tstinfo + tstinfo_len;
        size_t tlen;
        if (mbedtls_asn1_get_tag(&tp, tend, &tlen, TAG_SEQUENCE) != 0) goto done;
        const unsigned char *ti_end = tp + tlen;

        int ti_version;
        if (mbedtls_asn1_get_int(&tp, ti_end, &ti_version) != 0) goto done;
        if (!skip_tlv(&tp, ti_end)) goto done;                 /* policy OID */

        /* messageImprint ::= SEQUENCE { hashAlgorithm, hashedMessage } */
        if (mbedtls_asn1_get_tag(&tp, ti_end, &tlen, TAG_SEQUENCE) != 0) goto done;
        const unsigned char *mi_end = tp + tlen;
        if (mbedtls_asn1_get_tag(&tp, mi_end, &tlen, TAG_SEQUENCE) != 0) goto done;
        {   /* AlgorithmIdentifier ::= SEQUENCE { algorithm OID, parameters OPTIONAL } */
            const unsigned char *alg_end = tp + tlen;
            if (!expect_oid(&tp, alg_end, OID_SHA256, sizeof(OID_SHA256))) {
                rc = RFC3161_ERR_BAD_HASH_ALG;
                goto done;
            }
            tp = (unsigned char *)alg_end;
        }
        if (mbedtls_asn1_get_tag(&tp, mi_end, &tlen, MBEDTLS_ASN1_OCTET_STRING) != 0) goto done;
        if (tlen != 32 || memcmp(tp, expected_digest, 32) != 0) {
            rc = RFC3161_ERR_DIGEST_MISMATCH;
            goto done;
        }
        tp = (unsigned char *)mi_end;

        /* serialNumber INTEGER (may exceed 64 bits -- keep the low bytes for the log) */
        if (mbedtls_asn1_get_tag(&tp, ti_end, &tlen, MBEDTLS_ASN1_INTEGER) != 0) goto done;
        for (size_t i = 0; i < tlen; ++i) {
            out->serial_lo = (out->serial_lo << 8) | tp[i];
        }
        tp += tlen;

        /* genTime GeneralizedTime */
        if (mbedtls_asn1_get_tag(&tp, ti_end, &tlen, MBEDTLS_ASN1_GENERALIZED_TIME) != 0) goto done;
        if (!parse_gentime(tp, tlen, &out->gen_time)) {
            rc = RFC3161_ERR_BAD_GENTIME;
            goto done;
        }
    }

    /* ---- Date checks that need no device clock ---------------------------------
     * (a) The TSA certificate must have been valid at the moment it claims to have
     *     signed. This is the meaningful form of "is the certificate expired?" for a
     *     device with no RTC, and it stops a key compromised after expiry from minting
     *     tokens that are accepted indefinitely.
     * (b) genTime must not precede the caller's freshness floor (the last accepted
     *     genTime, or the firmware's own build time). Both are clock-free lower bounds
     *     on "now", and together they stop an expired-cert token being backdated into
     *     its former validity window. */
    {
        time_t nb = x509_time_to_unix(&tsa_cert.valid_from);
        time_t na = x509_time_to_unix(&tsa_cert.valid_to);
        if (out->gen_time < nb || out->gen_time > na) {
            ESP_LOGE(TAG, "genTime %lld outside TSA cert validity [%lld, %lld]",
                     (long long)out->gen_time, (long long)nb, (long long)na);
            rc = RFC3161_ERR_CERT_EXPIRED_AT_SIGNING;
            goto done;
        }
    }
    if (not_before != 0 && out->gen_time < not_before) {
        ESP_LOGE(TAG, "genTime %lld precedes freshness floor %lld",
                 (long long)out->gen_time, (long long)not_before);
        rc = RFC3161_ERR_TOO_OLD;
        goto done;
    }

    /* ---- signerInfos SET OF SignerInfo (we verify the first) ---- */
    if (mbedtls_asn1_get_tag(&p, sd_end, &len, TAG_SET) != 0) goto done;
    if (mbedtls_asn1_get_tag(&p, sd_end, &len, TAG_SEQUENCE) != 0) goto done;
    {
        const unsigned char *si_end = p + len;
        int si_version;
        if (mbedtls_asn1_get_int(&p, si_end, &si_version) != 0) goto done;
        if (!skip_tlv(&p, si_end)) goto done;   /* sid (IssuerAndSerial or [0] SKI) */
        if (!skip_tlv(&p, si_end)) goto done;   /* digestAlgorithm                  */

        /* signedAttrs [0] IMPLICIT SET OF Attribute -- REQUIRED for a TimeStampToken. */
        if (p >= si_end || *p != TAG_CTX_0_CONSTRUCTED) {
            rc = RFC3161_ERR_ATTR_MISMATCH;
            goto done;
        }
        unsigned char *attrs_tlv = p;                     /* points at the 0xA0 tag byte */
        if (mbedtls_asn1_get_tag(&p, si_end, &len, TAG_CTX_0_CONSTRUCTED) != 0) goto done;
        size_t attrs_hdr = (size_t)(p - attrs_tlv);
        size_t attrs_total = attrs_hdr + len;

        /* The messageDigest attribute must equal SHA-256 of the TSTInfo eContent. */
        uint8_t tst_digest[32];
        if (mbedtls_sha256(tstinfo, tstinfo_len, tst_digest, 0) != 0) goto done;
        if (!signed_attrs_digest_matches(p, p + len, tst_digest)) {
            rc = RFC3161_ERR_ATTR_MISMATCH;
            goto done;
        }
        p += len;

        /* RFC 5652 s5.4: the signature is computed over the DER SET OF encoding of
         * SignedAttributes, i.e. the [0] IMPLICIT tag (0xA0) replaced by SET (0x31).
         * Only the first byte changes, so we hash the TLV with a substituted tag. */
        uint8_t attrs_digest[32];
        {
            mbedtls_sha256_context sha;
            mbedtls_sha256_init(&sha);
            int ok = (mbedtls_sha256_starts(&sha, 0) == 0);
            const unsigned char set_tag = TAG_SET;
            if (ok) ok = (mbedtls_sha256_update(&sha, &set_tag, 1) == 0);
            if (ok) ok = (mbedtls_sha256_update(&sha, attrs_tlv + 1, attrs_total - 1) == 0);
            if (ok) ok = (mbedtls_sha256_finish(&sha, attrs_digest) == 0);
            mbedtls_sha256_free(&sha);
            if (!ok) goto done;
        }

        if (!skip_tlv(&p, si_end)) goto done;   /* signatureAlgorithm */
        if (mbedtls_asn1_get_tag(&p, si_end, &len, MBEDTLS_ASN1_OCTET_STRING) != 0) goto done;

        /* mbedtls_pk_verify dispatches on the key type, so both ECDSA and RSA TSAs work. */
        if (mbedtls_pk_verify(&tsa_cert.pk, MBEDTLS_MD_SHA256,
                              attrs_digest, sizeof(attrs_digest), p, len) != 0) {
            rc = RFC3161_ERR_SIGNATURE;
            goto done;
        }
    }

    ESP_LOGI(TAG, "timestamp OK: genTime=%lld serial=0x%llx",
             (long long)out->gen_time, (unsigned long long)out->serial_lo);
    rc = RFC3161_OK;

done:
    mbedtls_x509_crt_free(&tsa_cert);
    return rc;
}
