#!/usr/bin/env python3
"""Generate the trust material the firmware compiles in, plus a local test TSA.

Produces, under ``firmware/main/certs/`` (public halves -- safe to commit) and
``tools/private/`` (private halves -- NEVER commit these)::

    firmware/main/certs/vendor_pub.pem   ECDSA P-256 public key; verifies image manifests
    firmware/main/certs/tsa_root.pem     trusted Time Stamping Authority root
    firmware/main/certs/server_root.pem  pinned update-server TLS root
    tools/private/vendor_priv.pem        image signing key   (keep offline in real use)
    tools/private/tsa_root_priv.pem      test TSA root key
    tools/private/tsa_leaf.pem           test TSA signing certificate (EKU timeStamping)
    tools/private/tsa_leaf_priv.pem      test TSA signing key

WHY A LOCAL TSA
---------------
RFC 3161 freshness normally needs a public TSA over the network. For development and for
the demo we generate our own authority so the whole chain -- request, token, on-device
verification -- can be exercised offline and deterministically. Point the firmware at a
real TSA root instead (and pass --tsa-url to sign_image.py) for production.

Usage:
    python tools/gen_keys.py                 # generate everything (refuses to overwrite)
    python tools/gen_keys.py --force         # regenerate, invalidating existing images
"""

from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

REPO = Path(__file__).resolve().parent.parent
CERTS = REPO / "firmware" / "main" / "certs"
PRIVATE = REPO / "tools" / "private"


def _write(path: Path, data: bytes, *, force: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not force:
        raise SystemExit(f"refusing to overwrite {path} (pass --force)")
    path.write_bytes(data)
    print(f"  wrote {path.relative_to(REPO)}")


def _priv_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _pub_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def _name(cn: str) -> x509.Name:
    return x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Storage-Health-Aware OTA (test)"),
        x509.NameAttribute(NameOID.COMMON_NAME, cn),
    ])


def make_ca(cn: str) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    """Self-signed CA. 10-year validity: the device cannot check dates anyway (it has no
    trusted clock -- that is precisely what the timestamp is for), but a sane lifetime
    keeps the material usable with normal tooling."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(cn))
        .issuer_name(_name(cn))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=True, crl_sign=True,
                content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    return key, cert


def make_tsa_leaf(
    ca_key: ec.EllipticCurvePrivateKey, ca_cert: x509.Certificate
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    """TSA signing certificate. RFC 3161 s2.3 REQUIRES the timeStamping EKU, marked
    critical -- rfc3161.c refuses any token whose signer lacks it."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("Test TSA Signer"))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=True,
                key_cert_sign=False, crl_sign=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return key, cert


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true",
                    help="overwrite existing material (invalidates already-signed images)")
    args = ap.parse_args()

    print("vendor image-signing keypair (ECDSA P-256):")
    vendor = ec.generate_private_key(ec.SECP256R1())
    _write(CERTS / "vendor_pub.pem", _pub_pem(vendor), force=args.force)
    _write(PRIVATE / "vendor_priv.pem", _priv_pem(vendor), force=args.force)

    print("test Time Stamping Authority:")
    tsa_ca_key, tsa_ca = make_ca("Test TSA Root")
    tsa_leaf_key, tsa_leaf = make_tsa_leaf(tsa_ca_key, tsa_ca)
    _write(CERTS / "tsa_root.pem", tsa_ca.public_bytes(serialization.Encoding.PEM),
           force=args.force)
    _write(PRIVATE / "tsa_root_priv.pem", _priv_pem(tsa_ca_key), force=args.force)
    _write(PRIVATE / "tsa_leaf.pem", tsa_leaf.public_bytes(serialization.Encoding.PEM),
           force=args.force)
    _write(PRIVATE / "tsa_leaf_priv.pem", _priv_pem(tsa_leaf_key), force=args.force)

    print("update-server TLS root (placeholder -- replace with your real server root):")
    srv_key, srv_ca = make_ca("Test Update Server Root")
    _write(CERTS / "server_root.pem", srv_ca.public_bytes(serialization.Encoding.PEM),
           force=args.force)
    _write(PRIVATE / "server_root_priv.pem", _priv_pem(srv_key), force=args.force)

    print("\nDone. tools/private/ holds private keys -- it is gitignored; keep it that way.")


if __name__ == "__main__":
    main()
