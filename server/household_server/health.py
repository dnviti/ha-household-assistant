"""Health check of the container: leaves with 0 if the server answers.

Database down or key missing do not count: restarting the server would not solve them. With `--database` the database counts too.
"""

import json
import os
import ssl
import sys
import urllib.request
from pathlib import Path


def main(database: bool = False) -> int:
    token = (Path(os.environ.get("SECRETS_DIR", "/secrets")) / "token").read_text().strip()
    port = os.environ.get("PORT", "8765")
    # The certificate is self-signed and here we only talk to ourselves.
    tls = ssl._create_unverified_context()
    request = urllib.request.Request(f"https://127.0.0.1:{port}/v1/health", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=9, context=tls) as r:
        return 0 if json.load(r)["database"] or not database else 1


if __name__ == "__main__":
    try:
        sys.exit(main("--database" in sys.argv))
    except OSError as err:
        sys.exit(f"The server does not answer: {type(err).__name__}")
