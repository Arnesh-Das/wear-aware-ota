#!/usr/bin/env python3
"""Verify a signed OTA image the same way the firmware does -- a host-side mirror.

This deliberately walks the SAME structures in the SAME order as
firmware/main/image_verify.c and firmware/main/rfc3161.c, so that running it proves the
bytes tools/sign_image.py produces are the bytes the device will accept. It is the
practical substitute for flashing an ESP32 during development, and it is what catches
wire-format drift between the signer and the C parser.

    python tools/verify_image.py build/app.signed.bin
    python tools/verify_image.py build/app.signed.bin --expect-fail   # tamper testing
"""

from __future__ import annotations

import argparse
import hashlib
import struct
import sys
from datetime import datetime, timezone
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

REPO = Path(__file__).resolve().parent.parent
CERTS = REPO / "firmware" / "main" / "certs"

MAGIC = 0x53484F54
MANIFEST_VERSION = 1
SIGNED_LEN = 56
HEADER_LEN = 140            # 56 + 2 + 80 + 2

OID_SIGNED_DATA = "1.2.840.113549.1.7.2"
OID_CT_TSTINFO = "1.2.840.113549.1.9.16.1.4"
OID_MESSAGE_DIGEST = "1.2.840.113549.1.9.4"
OID_SHA256 = "2.16.840.1.101.3.4.2.1"
OID_KP_TIMESTAMPING = "1.3.6.1.5.5.7.3.8"


class VerifyError(Exception):
    pass


# ---- minimal DER reader (mirrors the mbedtls_asn1_get_tag walk in rfc3161.c) ----

class Der:
    def __init__(self, buf: bytes, start: int = 0, end: int | None = None):
        self.buf = buf
        self.pos = start
        self.end = len(buf) if end is None else end

    def peek(self) -> int:
        if self.pos >= self.end:
            raise VerifyError("unexpected end of DER")
        return self.buf[self.pos]

    def read_tlv(self, expect: int | None = None) -> tuple[int, int, int]:
        """Return (tag, content_start, content_end) and advance past the whole TLV."""
        if self.pos >= self.end:
            raise VerifyError("unexpected end of DER")
        tag = self.buf[self.pos]
        if expect is not None and tag != expect:
            raise VerifyError(f"expected tag 0x{expect:02X}, found 0x{tag:02X}")
        i = self.pos + 1
        n = self.buf[i]
        i += 1
        if n & 0x80:
            k = n & 0x7F
            n = int.from_bytes(self.buf[i:i + k], "big")
            i += k
        cs, ce = i, i + n
        if ce > self.end:
            raise VerifyError("DER length overruns buffer")
        self.pos = ce
        return tag, cs, ce

    def enter(self, expect: int) -> "Der":
        _, cs, ce = self.read_tlv(expect)
        return Der(self.buf, cs, ce)

    def content(self, expect: int) -> bytes:
        _, cs, ce = self.read_tlv(expect)
        return self.buf[cs:ce]


def oid_to_str(raw: bytes) -> str:
    out = [str(raw[0] // 40), str(raw[0] % 40)]
    v = 0
    for b in raw[1:]:
        v = (v << 7) | (b & 0x7F)
        if not (b & 0x80):
            out.append(str(v))
            v = 0
    return ".".join(out)


def _pk_verify(pubkey, signature: bytes, message: bytes) -> None:
    """Match mbedtls_pk_verify's dispatch on key type."""
    if isinstance(pubkey, ec.EllipticCurvePublicKey):
        pubkey.verify(signature, message, ec.ECDSA(hashes.SHA256()))
    elif isinstance(pubkey, rsa.RSAPublicKey):
        pubkey.verify(signature, message, padding.PKCS1v15(), hashes.SHA256())
    else:
        raise VerifyError(f"unsupported key type {type(pubkey).__name__}")


# ---- RFC 3161 (mirror of rfc3161.c) ----

def verify_token(token: bytes, expected_digest: bytes, root: x509.Certificate,
                 not_before: datetime | None = None) -> datetime:
    top = Der(token)
    ci = top.enter(0x30)                                  # ContentInfo ::= SEQUENCE
    if oid_to_str(ci.content(0x06)) != OID_SIGNED_DATA:
        raise VerifyError("ContentInfo is not id-signedData")
    inner = ci.enter(0xA0)                                # [0] EXPLICIT
    sd = inner.enter(0x30)                                # SignedData ::= SEQUENCE

    sd.read_tlv(0x02)                                     # version
    sd.read_tlv(0x31)                                     # digestAlgorithms

    eci = sd.enter(0x30)                                  # encapContentInfo
    if oid_to_str(eci.content(0x06)) != OID_CT_TSTINFO:
        raise VerifyError("encapsulated content is not TSTInfo")
    econtent = eci.enter(0xA0)
    tst_info = econtent.content(0x04)

    # certificates [0] IMPLICIT
    if sd.peek() != 0xA0:
        raise VerifyError("no TSA certificate embedded (was certReq set?)")
    certs = sd.enter(0xA0)
    leaf = None
    while certs.pos < certs.end:
        start = certs.pos
        certs.read_tlv(0x30)
        der = certs.buf[start:certs.pos]
        leaf = x509.load_der_x509_certificate(der)
    if leaf is None:
        raise VerifyError("certificate set was empty")

    # chain: the device tolerates date flags (it has no trusted clock) but the signature
    # over the leaf must be genuine.
    try:
        _pk_verify(root.public_key(), leaf.signature, leaf.tbs_certificate_bytes)
    except InvalidSignature as e:
        raise VerifyError("TSA leaf is not signed by the trusted root") from e

    ekus = [e.dotted_string for e in leaf.extensions.get_extension_for_class(
        x509.ExtendedKeyUsage).value]
    if OID_KP_TIMESTAMPING not in ekus:
        raise VerifyError("TSA certificate lacks id-kp-timeStamping")

    # --- TSTInfo ---
    ti = Der(tst_info).enter(0x30)
    ti.read_tlv(0x02)                                     # version
    ti.read_tlv(0x06)                                     # policy
    mi = ti.enter(0x30)                                   # messageImprint
    alg = mi.enter(0x30)
    if oid_to_str(alg.content(0x06)) != OID_SHA256:
        raise VerifyError("messageImprint hash algorithm is not SHA-256")
    hashed = mi.content(0x04)
    if hashed != expected_digest:
        raise VerifyError("messageImprint does not match the image digest")
    ti.read_tlv(0x02)                                     # serialNumber
    gen_raw = ti.content(0x18).decode("ascii")
    gen_time = datetime.strptime(gen_raw[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)

    # --- SignerInfo ---
    sis = sd.enter(0x31)
    si = sis.enter(0x30)
    si.read_tlv(0x02)                                     # version
    si.read_tlv()                                         # sid
    si.read_tlv(0x30)                                     # digestAlgorithm

    if si.peek() != 0xA0:
        raise VerifyError("signedAttrs missing (required for a TimeStampToken)")
    attrs_start = si.pos
    _, acs, ace = si.read_tlv(0xA0)
    attrs_tlv = si.buf[attrs_start:ace]

    # messageDigest attribute must equal SHA-256(TSTInfo)
    want = hashlib.sha256(tst_info).digest()
    attrs = Der(si.buf, acs, ace)
    found = None
    while attrs.pos < attrs.end:
        a = attrs.enter(0x30)
        if oid_to_str(a.content(0x06)) == OID_MESSAGE_DIGEST:
            vals = a.enter(0x31)
            found = vals.content(0x04)
            break
    if found != want:
        raise VerifyError("signedAttrs messageDigest does not match TSTInfo")

    si.read_tlv(0x30)                                     # signatureAlgorithm
    signature = si.content(0x04)

    # RFC 5652 s5.4: sign the SET OF re-encoding (0xA0 -> 0x31), first byte only.
    signed_bytes = b"\x31" + attrs_tlv[1:]
    try:
        _pk_verify(leaf.public_key(), signature, signed_bytes)
    except InvalidSignature as e:
        raise VerifyError("SignerInfo signature is invalid") from e

    # Date checks that need no device clock -- mirrors rfc3161.c. The meaningful question
    # for a clockless device is not "is the cert valid now?" but "was it valid when it
    # signed?", which the token itself states.
    if not (leaf.not_valid_before_utc <= gen_time <= leaf.not_valid_after_utc):
        raise VerifyError(
            f"TSA certificate was not valid at genTime {gen_time.isoformat()} "
            f"(valid {leaf.not_valid_before_utc.isoformat()} .. "
            f"{leaf.not_valid_after_utc.isoformat()})"
        )
    if not_before is not None and gen_time < not_before:
        raise VerifyError(
            f"genTime {gen_time.isoformat()} precedes the freshness floor "
            f"{not_before.isoformat()}"
        )

    return gen_time


# ---- manifest (mirror of image_verify.c) ----

BUILD_EPOCH = 1767225600     # == IMAGE_BUILD_EPOCH in firmware/main/image_verify.h (2026-01-01Z)


def verify_blob(blob: bytes, build_epoch: int = BUILD_EPOCH, stored_version: int | None = None,
                log=print) -> tuple[int, bytes]:
    """Run the device's checks on a signed image; return (fw_version, body).

    Raises VerifyError on the first failed check. With `stored_version`, check 3 is enforced
    the way the device enforces it (fw_version must be newer than the installed one)."""
    if len(blob) < HEADER_LEN:
        raise VerifyError("file shorter than the manifest header")

    magic, mver, flags, image_len, fw_version, ts, digest = struct.unpack_from(
        "<IHHIIQ32s", blob, 0)
    if magic != MAGIC:
        raise VerifyError(f"bad magic 0x{magic:08X}")
    if mver != MANIFEST_VERSION or flags != 0:
        raise VerifyError("unsupported manifest version/flags")
    sig_len, sig_raw, token_len = struct.unpack_from("<H80sH", blob, SIGNED_LEN)
    sig = sig_raw[:sig_len]
    token = blob[HEADER_LEN:HEADER_LEN + token_len]
    body = blob[HEADER_LEN + token_len:]

    log(f"  manifest     : format {mver}, fw_version={fw_version}, image_len={image_len}")
    log(f"  build time   : {datetime.fromtimestamp(ts, timezone.utc).isoformat()}")

    # Check 1: integrity
    actual = hashlib.sha256(body).digest()
    if len(body) != image_len:
        raise VerifyError(f"body is {len(body)} bytes, manifest says {image_len}")
    if actual != digest:
        raise VerifyError("SHA-256 mismatch: body does not match the signed digest")
    log(f"  [1] integrity: OK ({actual.hex()[:32]}...)")

    # Check 2: authenticity
    pub = serialization.load_pem_public_key((CERTS / "vendor_pub.pem").read_bytes())
    try:
        _pk_verify(pub, sig, blob[:SIGNED_LEN])
    except InvalidSignature as e:
        raise VerifyError("ECDSA signature does not verify") from e
    log(f"  [2] signature: OK ({sig_len}-byte ECDSA P-256)")

    # Check 3: anti-rollback (device state)
    if stored_version is None:
        log(f"  [3] rollback : image fw_version={fw_version} "
            f"(device rejects if < its stored counter)")
    elif fw_version <= stored_version:
        raise VerifyError(f"rollback blocked: image fw_version={fw_version} is not newer than "
                          f"the installed version {stored_version}")
    else:
        log(f"  [3] rollback : OK (image v{fw_version} > installed v{stored_version})")

    # Check 4: freshness
    if token_len == 0:
        raise VerifyError("no RFC 3161 token -- a stock device rejects this image")
    root = x509.load_pem_x509_certificate((CERTS / "tsa_root.pem").read_bytes())
    floor = datetime.fromtimestamp(build_epoch, timezone.utc)
    gen_time = verify_token(token, digest, root, not_before=floor)
    log(f"  [4] timestamp: OK (genTime={gen_time.isoformat()}, {token_len} bytes)")
    log(f"      cert valid at signing time; genTime >= floor {floor.isoformat()}")
    return fw_version, body


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image", type=Path, help="signed image produced by sign_image.py")
    ap.add_argument("--expect-fail", action="store_true",
                    help="exit 0 only if verification FAILS (for tamper tests)")
    ap.add_argument("--build-epoch", type=int, default=BUILD_EPOCH,
                    help="freshness floor in unix seconds; must match IMAGE_BUILD_EPOCH "
                         "in firmware/main/image_verify.h (default: 2026-01-01Z)")
    args = ap.parse_args()

    blob = args.image.read_bytes()
    try:
        verify_blob(blob, args.build_epoch)
    except (VerifyError, ValueError, struct.error) as e:
        if args.expect_fail:
            print(f"REJECTED as expected: {e}")
            return 0
        print(f"VERIFICATION FAILED: {e}", file=sys.stderr)
        return 1

    if args.expect_fail:
        print("ERROR: expected verification to fail, but it passed", file=sys.stderr)
        return 1
    print("\nAll four checks passed -- the device would ADMIT this image to the health gate.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
