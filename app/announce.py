"""Tells Home Assistant where the server is, with the token to use and the certificate to expect."""

import json
import os
import socket
import sys
import time
import urllib.request

from household_server import health, pairing

ATTEMPTS, PAUSE_S = 10, 30


def main() -> int:
    for _ in range(120):
        try:
            if health.main() == 0:
                break
        except OSError:
            pass
        time.sleep(1)
    else:
        print("The server does not answer: Home Assistant was not told about it", file=sys.stderr)
        return 1
    # The name of the container is also its name on the network of the apps.
    config = {"host": socket.gethostname(), "port": 8765} | pairing.pairing(pairing.folder())
    request = urllib.request.Request(
        "http://supervisor/discovery", data=json.dumps({"service": "household_assistant", "config": config}).encode(),
        headers={"Authorization": f"Bearer {os.environ['SUPERVISOR_TOKEN']}", "Content-Type": "application/json"})
    for _ in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=15):
                print("Home Assistant knows about the server: look among the discovered devices")
                return 0
        except OSError as err:
            # Never the configuration: it holds the token.
            print(f"The Supervisor did not accept the discovery ({err})", file=sys.stderr)
        time.sleep(PAUSE_S)
    print("Home Assistant was not told about the server: restart the app to try again", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
