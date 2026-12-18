"""Starts the whole app in one container: DynamoDB Local and local/server.py.

The Dockerfile runs this, for a public demo on a host such as Render. The data is
kept in memory, so every start is a fresh sample night. If either program stops,
this stops too, and the host starts a fresh container.

Only the app's port is meant to be reached from outside. Render sends internet
traffic to the port in PORT and to no other, so DynamoDB Local on 8000 stays
inside the container.
"""

import os
import signal
import subprocess
import sys
import time

DATABASE = [
    "java", "-Xmx192m", "-XX:+UseSerialGC", "-Djava.library.path=/dynamodb/DynamoDBLocal_lib",
    "-jar", "/dynamodb/DynamoDBLocal.jar", "-inMemory", "-sharedDb", "-port", "8000",
]
APP = [sys.executable, "local/server.py", "--public", "--host", "0.0.0.0", "--port", os.environ.get("PORT", "10000")]


def main():
    running = [subprocess.Popen(DATABASE, stdout=subprocess.DEVNULL), subprocess.Popen(APP)]
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # the host is stopping us: leave through "finally"
    try:
        while all(program.poll() is None for program in running):
            time.sleep(1)
        return 1  # one of them stopped by itself
    finally:
        for program in running:
            if program.poll() is None:
                program.terminate()


if __name__ == "__main__":
    sys.exit(main())
