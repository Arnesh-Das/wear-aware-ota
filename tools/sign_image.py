#!/usr/bin/env python3
"""Build and sign an OTA image for the storage-health-aware updater.

Output layout (consumed by firmware/main/image_verify.c -- keep the two in sync)::

    [ 56 B signed header ][ 2 B sig_len ][ 80 B sig ][ 2 B token_len ][ token ][ body ]

The signature is ECDSA P-256 over SHA-256 of the 56-byte signed header, which itself
commits to the SHA-256 of the body. That indirection is what lets the device verify
authenticity and freshness from the manifest ALONE -- so the health gate can run, and
reject the update, before a single byte is written to flash.

Timestamping: an RFC 3161 TimeStampToken over the body digest is embedded so the device
can tell "authentic" from "current". Use the offline test authority from gen_keys.py, or
point --tsa-url at a real TSA.

Usage:
    python tools/sign_image.py build/app.bin --fw-version 7 -o build/app.signed.bin
    python tools/sign_image.py build/app.bin --fw-version 7 --tsa-url https://freetsa.org/tsr
    python tools/sign_image.py build/app.bin --fw-version 7 --no-timestamp   # dev only
"""

from __future__ import annotations

import argparse
import hashlib
import os
import struct
import time
from datetime import datetime, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

REPO = Path(__file__).resolve().parent.parent
PRIVATE = REPO / "tools" / "private"

MAGIC = 0x53484F54          # "SHOT"
MANIFEST_VERSION = 1
SIG_MAX = 80
TOKEN_MAX = 3072
SIGNED_LEN = 56             # must equal IMAGE_MANIFEST_SIGNED_LEN

# ---------------------------------------------------------------------------
# Minimal DER encoder. We build a CMS SignedData by hand rather than pulling in
# asn1crypto/rfc3161ng so the toolchain stays dependency-light and the exact bytes the
# firmware parses are visible here.
# ---------------------------------------------------------------------------

def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    out = b""
    while n:
        out = bytes([n & 0xFF]) + out
        n >>= 8
    return bytes([0x80 | len(out)]) + out


def tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(content)) + content


def der_int(v: int) -> bytes:
    if v == 0:
        return tlv(0x02, b"\x00")
    raw = v.to_bytes((v.bit_length() + 7) // 8, "big")
    if raw[0] & 0x80:            # keep it positive
        raw = b"\x00" + raw
    return tlv(0x02, raw)


def der_oid(dotted: str) -> bytes:
    parts = [int(x) for x in dotted.split(".")]
    body = bytes([parts[0] * 40 + parts[1]])
    for p in parts[2:]:
        chunk = bytes([p & 0x7F])
        p >>= 7
        while p:
            chunk = bytes([(p & 0x7F) | 0x80]) + chunk
            p >>= 7
        body += chunk
    return tlv(0x06, body)


def der_seq(*items: bytes) -> bytes:
    return tlv(0x30, b"".join(items))


def der_set(*items: bytes) -> bytes:
    return tlv(0x31, b"".join(items))


def der_octet(b: bytes) -> bytes:
    return tlv(0x04, b)


def der_ctx(n: int, content: bytes, constructed: bool = True) -> bytes:
    return tlv(0xA0 | n if constructed else 0x80 | n, content)


def der_gentime(when: datetime) -> bytes:
    return tlv(0x18, when.strftime("%Y%m%d%H%M%SZ").encode("ascii"))


OID_SIGNED_DATA = "1.2.840.113549.1.7.2"
OID_CT_TSTINFO = "1.2.840.113549.1.9.16.1.4"
OID_CONTENT_TYPE = "1.2.840.113549.1.9.3"
OID_MESSAGE_DIGEST = "1.2.840.113549.1.9.4"
OID_SHA256 = "2.16.840.1.101.3.4.2.1"
OID_ECDSA_SHA256 = "1.2.840.10045.4.3.2"

ALG_SHA256 = der_seq(der_oid(OID_SHA256))


def _read_der_tlv(buf: bytes, off: int) -> tuple[int, int, int]:
    """Return (tag, content_start, total_end) for the TLV at `off`."""
    tag = buf[off]
    i = off + 1
    n = buf[i]
    i += 1
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(buf[i:i + k], "big")
        i += k
    return tag, i, i + n


# ---------------------------------------------------------------------------
# RFC 3161
# ---------------------------------------------------------------------------

def build_tsq(digest: bytes) -> bytes:
    """TimeStampReq over `digest`. certReq=TRUE so the reply embeds the TSA certificate --
    rfc3161.c has no other way to obtain the signer's public key."""
    message_imprint = der_seq(ALG_SHA256, der_octet(digest))
    return der_seq(der_int(1), message_imprint, tlv(0x01, b"\xff"))


def fetch_remote_token(url: str, digest: bytes, timeout: int = 20) -> bytes:
    """POST a TimeStampReq to a real TSA and extract the TimeStampToken from the reply."""
    import urllib.request

    req = urllib.request.Request(
        url, data=build_tsq(digest),
        headers={"Content-Type": "application/timestamp-query"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()

    # TimeStampResp ::= SEQUENCE { status PKIStatusInfo, timeStampToken TimeStampToken }
    _, start, end = _read_der_tlv(body, 0)
    _, _, status_end = _read_der_tlv(body, start)   # skip PKIStatusInfo
    if status_end >= end:
        raise SystemExit("TSA returned no token (check the status in the reply)")
    return body[status_end:end]


def build_local_token(digest: bytes) -> bytes:
    """Issue a TimeStampToken with the offline test authority from gen_keys.py.

    Produces the same CMS structure a real TSA would, so the on-device verifier is
    exercised for real -- signedAttrs, certificate chain, timeStamping EKU and all.
    """
    leaf_pem = (PRIVATE / "tsa_leaf.pem").read_bytes()
    key_pem = (PRIVATE / "tsa_leaf_priv.pem").read_bytes()
    leaf = x509.load_pem_x509_certificate(leaf_pem)
    key = serialization.load_pem_private_key(key_pem, password=None)

    # --- TSTInfo (the thing being signed) ---
    now = datetime.now(timezone.utc)
    tst_info = der_seq(
        der_int(1),                                   # version
        der_oid("1.3.6.1.4.1.99999.1"),               # policy (private arc, test use)
        der_seq(ALG_SHA256, der_octet(digest)),       # messageImprint
        der_int(int(time.time())),                    # serialNumber
        der_gentime(now),                             # genTime
    )

    # --- signedAttrs: contentType + messageDigest (RFC 5652 s5.3) ---
    attrs = [
        der_seq(der_oid(OID_CONTENT_TYPE), der_set(der_oid(OID_CT_TSTINFO))),
        der_seq(der_oid(OID_MESSAGE_DIGEST),
                der_set(der_octet(hashlib.sha256(tst_info).digest()))),
    ]
    # The signature covers the SET OF encoding; the token carries the same bytes under
    # the [0] IMPLICIT tag. Only the leading tag byte differs -- see rfc3161.c.
    signed_attrs_set = der_set(*attrs)
    signed_attrs_implicit = b"\xA0" + signed_attrs_set[1:]
    signature = key.sign(signed_attrs_set, ec.ECDSA(hashes.SHA256()))

    signer_info = der_seq(
        der_int(1),
        der_seq(leaf.issuer.public_bytes(), der_int(leaf.serial_number)),
        ALG_SHA256,
        signed_attrs_implicit,
        der_seq(der_oid(OID_ECDSA_SHA256)),
        der_octet(signature),
    )

    signed_data = der_seq(
        der_int(3),
        der_set(ALG_SHA256),
        der_seq(der_oid(OID_CT_TSTINFO), der_ctx(0, der_octet(tst_info))),
        der_ctx(0, leaf.public_bytes(serialization.Encoding.DER)),   # certificates
        der_set(signer_info),
    )
    return der_seq(der_oid(OID_SIGNED_DATA), der_ctx(0, signed_data))


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

def build_manifest(body: bytes, fw_version: int, token: bytes, key) -> bytes:
    digest = hashlib.sha256(body).digest()
    header = struct.pack(
        "<IHHIIQ32s",
        MAGIC, MANIFEST_VERSION, 0, len(body), fw_version,
        int(time.time()), digest,
    )
    assert len(header) == SIGNED_LEN, f"signed header is {len(header)}B, expected {SIGNED_LEN}"

    sig = key.sign(header, ec.ECDSA(hashes.SHA256()))
    if len(sig) > SIG_MAX:
        raise SystemExit(f"signature {len(sig)}B exceeds IMAGE_SIG_MAX_LEN ({SIG_MAX})")
    if len(token) > TOKEN_MAX:
        raise SystemExit(f"token {len(token)}B exceeds IMAGE_TSA_TOKEN_MAX ({TOKEN_MAX})")

    tail = struct.pack("<H80sH", len(sig), sig.ljust(SIG_MAX, b"\x00"), len(token))
    return header + tail + token


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image", type=Path, help="raw firmware binary to sign")
    ap.add_argument("-o", "--output", type=Path, help="output path (default: <image>.signed)")
    ap.add_argument("--fw-version", type=int, required=True,
                    help="monotonic anti-rollback counter; must not decrease across releases")
    ap.add_argument("--key", type=Path, default=PRIVATE / "vendor_priv.pem")
    ap.add_argument("--tsa-url", help="real RFC 3161 TSA endpoint (default: local test TSA)")
    ap.add_argument("--no-timestamp", action="store_true",
                    help="omit the token -- the device REJECTS such images unless built "
                         "with freshness disabled; development use only")
    args = ap.parse_args()

    body = args.image.read_bytes()
    digest = hashlib.sha256(body).digest()

    if args.no_timestamp:
        token = b""
        print("WARNING: no RFC 3161 token -- image will be rejected by a stock device")
    elif args.tsa_url:
        print(f"requesting timestamp from {args.tsa_url} ...")
        token = fetch_remote_token(args.tsa_url, digest)
    else:
        token = build_local_token(digest)

    key = serialization.load_pem_private_key(args.key.read_bytes(), password=None)
    manifest = build_manifest(body, args.fw_version, token, key)

    out = args.output or args.image.with_suffix(args.image.suffix + ".signed")
    out.write_bytes(manifest + body)

    print(f"  image body   : {len(body)} bytes")
    print(f"  sha256       : {digest.hex()}")
    print(f"  fw_version   : {args.fw_version}")
    print(f"  tsa token    : {len(token)} bytes")
    print(f"  manifest     : {len(manifest)} bytes")
    print(f"  wrote        : {out}  ({os.path.getsize(out)} bytes total)")


if __name__ == "__main__":
    main()
