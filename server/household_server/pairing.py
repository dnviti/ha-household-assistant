"""Secrets of an installation: made at the first start, then never changed. And what to type into Home Assistant.

  python -m household_server.pairing --create   makes the missing ones
  python -m household_server.pairing            prints address, token and fingerprint
"""

import argparse
import hashlib
import os
import re
import secrets
import ssl
import subprocess
import sys
from pathlib import Path

NAMES = ("token", "db_password", "tls_key", "tls_cert")


def folder() -> Path:
    return Path(os.environ.get("SECRETS_DIR", "/secrets"))


def _write(file: Path, text: str) -> None:
    """Whole or not at all: an interruption must not leave half a secret."""
    temporary = file.with_suffix(".new")
    temporary.write_text(text)
    temporary.chmod(0o400)
    temporary.replace(file)


def create(where: Path) -> None:
    os.umask(0o077)
    where.mkdir(parents=True, exist_ok=True)
    for name in ("token", "db_password"):
        if not (where / name).exists():
            _write(where / name, secrets.token_hex(32))
    # Home Assistant pins its fingerprint: made again, it must be confirmed again.
    if not (where / "tls_cert").exists() or not (where / "tls_key").exists():
        made = subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "7300",
             "-subj", "/CN=household-assistant", "-keyout", "-", "-out", "-"], check=True, capture_output=True, text=True).stdout
        blocks = {m[1]: m[0] + "\n" for m in re.finditer(r"-----BEGIN ([A-Z ]+)-----.*?-----END \1-----", made, re.S)}
        _write(where / "tls_key", blocks["PRIVATE KEY"])
        _write(where / "tls_cert", blocks["CERTIFICATE"])


def pairing(where: Path) -> dict[str, str]:
    """{token, fingerprint}: SHA-256 of the certificate, 64 lower-case hexadecimal digits."""
    certificate = ssl.PEM_cert_to_DER_cert((where / "tls_cert").read_text())
    return {"token": (where / "token").read_text().strip(), "fingerprint": hashlib.sha256(certificate).hexdigest()}


def main() -> int:
    p = argparse.ArgumentParser(prog="household-pairing", description="What Home Assistant needs to connect to this server.")
    p.add_argument("--create", action="store_true", help="make the missing secrets")
    if p.parse_args().create:
        create(folder())
        return 0
    try:
        data = pairing(folder())
    except OSError as err:
        print(f"The secrets are not there yet ({type(err).__name__}): start the server first.", file=sys.stderr)
        return 1
    fingerprint = data["fingerprint"].upper()
    address = os.environ.get("PUBLIC_ADDRESS") or f"https://<address of this computer>:{os.environ.get('PUBLIC_PORT') or 8765}"
    print(f"Address:     {address}")
    print(f"Token:       {data['token']}")
    print(f"Fingerprint: {':'.join(fingerprint[i:i + 2] for i in range(0, len(fingerprint), 2))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
