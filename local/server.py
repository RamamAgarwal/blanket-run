"""Runs Blanket Run without SAM and without an AWS account.

It serves the web page and passes /api calls to the same handler functions that
Lambda runs, using the routes in template.yaml. It is for a laptop and, with
--public, for a small demo on the internet (see the Dockerfile). It does not
replace API Gateway and Lambda: nothing here limits how fast requests may come.
"""

import argparse
import json
import mimetypes
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "local")]

os.environ.setdefault("DYNAMODB_ENDPOINT", "http://127.0.0.1:8000")
# The rest of the settings are shared with "sam local start-api", so both behave alike.
# They are published with the code, so the two secrets among them are for a laptop only.
PUBLISHED = json.loads((ROOT / "local" / "sam-env.json").read_text(encoding="utf-8"))["Parameters"]
for _name, _value in PUBLISHED.items():
    os.environ.setdefault(_name, _value)
SECRETS = {"SESSION_SECRET": 32, "ORGANISER_PIN": 8}  # the fewest characters each may have
MAX_BODY = 20_000  # bytes. A real request is a few hundred.

import demo_data  # noqa: E402
import handlers  # noqa: E402
import template  # noqa: E402
from botocore.exceptions import BotoCoreError, ClientError  # noqa: E402

ROUTES = template.routes()


class Web(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # The next three are switched on only by --public. On a laptop they stay off, so
    # the server there behaves as it always has.
    timeout = None  # seconds a connection may sit silent before it is closed
    max_body = None  # the most bytes one request may carry
    # One answer to "GET /board" is shared by everyone who asks within this many
    # seconds, so a crowd of open pages costs no more than one. Any change throws the
    # shared answer away, so nobody waits to see what they just did.
    share_board_for = 0
    board_lock = threading.Lock()
    board = (0.0, None, None)  # (when it was worked out, the last change it includes, the answer)
    last_change = object()

    def do_GET(self):
        self._serve("GET")

    def do_POST(self):
        self._serve("POST")

    def _serve(self, method):
        try:
            length = int(self.headers.get("content-length") or 0)
        except ValueError:
            length = -1
        if length < 0 or (Web.max_body is not None and length > Web.max_body):
            self.close_connection = True
            return self._send(413, "text/plain", b"Request too large")
        body = self.rfile.read(length).decode("utf-8", "replace")
        path = urlsplit(self.path).path
        if path.startswith("/api/"):
            self._api(method, path[4:], body)
        elif method == "GET":
            self._file(path)
        else:
            self._send(404, "text/plain", b"Not found")

    def _api(self, method, path, body):
        for route_method, pattern, name in ROUTES:
            match = pattern.match(path)
            if match and method == route_method:
                event = {
                    "version": "2.0", "rawPath": path, "body": body or None, "isBase64Encoded": False,
                    "headers": {name.lower(): value for name, value in self.headers.items()},
                    "pathParameters": {k: unquote(v) for k, v in match.groupdict().items()},
                }
                if name == "get_board" and Web.share_board_for:
                    answer = self._shared_board(event)
                else:
                    answer = getattr(handlers, name)(event, None)
                if method == "POST":
                    Web.last_change = object()
                return self._send(answer["statusCode"], "application/json", answer["body"].encode())
        return self._send(404, "application/json", json.dumps({"message": "Not Found"}).encode())

    @staticmethod
    def _shared_board(event):
        with Web.board_lock:  # one at a time: the others wait a moment and share the result
            when, change, answer = Web.board
            if change is not Web.last_change or time.monotonic() - when > Web.share_board_for:
                change = Web.last_change  # noted before reading, so a change during the read is not missed
                answer = handlers.get_board(event, None)
                if answer["statusCode"] == 200:
                    Web.board = (time.monotonic(), change, answer)
            return answer

    def _file(self, path):
        if path == "/config.js":
            # This server is its own API, whatever name or address the page was opened by: a
            # phone on the same Wi-Fi asks by the laptop's address, and must not be sent elsewhere.
            return self._send(200, "text/javascript", b'window.API_BASE = "/api";\n')
        wanted = FRONTEND / "index.html" if path == "/" else (FRONTEND / unquote(path).lstrip("/")).resolve()
        if not wanted.is_relative_to(FRONTEND) or not wanted.is_file():
            return self._send(404, "text/plain", b"Not found")
        kind = mimetypes.guess_type(wanted.name)[0] or "application/octet-stream"
        if wanted.suffix == ".js":  # Windows sometimes has this wrong in its registry
            kind = "text/javascript"
        return self._send(200, kind, wanted.read_bytes())

    def _send(self, status, kind, data):
        self.send_response(status)
        self.send_header("content-type", f"{kind}; charset=utf-8")
        self.send_header("content-length", str(len(data)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, text, *args):
        if "/api/board" not in self.path:  # every open page asks for this every few seconds
            super().log_message(text, *args)


def not_fit_for_the_internet():
    """Why this copy must not be opened to everyone as it is, or None if it may be."""
    for name, fewest in SECRETS.items():
        value = os.environ.get(name, "")
        if value == PUBLISHED.get(name):
            return f"{name} is the one in local/sam-env.json, which anyone can read. Set your own in the environment."
        if len(value) < fewest:
            return f"{name} must have at least {fewest} characters."
    return None


def prepare(patience=30):
    """Wait for DynamoDB Local, then create the table and sample data if missing."""
    store = handlers.get_store()
    for _ in range(patience):
        try:
            tables = store.client.list_tables()["TableNames"]
            break
        except (BotoCoreError, ClientError):
            time.sleep(1)
    else:
        sys.exit("DynamoDB Local is not answering on port 8000. Run: docker compose up -d")
    if store.table not in tables:
        template.create_table(store.client, store.table)
        demo_data.load(store)
    elif store._list("POINT") and not store._list("LOGIN"):
        # Left in DynamoDB Local by a version from before sign-in. It is only ever sample data here.
        print("This table is from an older version of Blanket Run. Loading the sample data again.", flush=True)
        demo_data.load(store)


if __name__ == "__main__":
    options = argparse.ArgumentParser(description="Run Blanket Run without SAM.")
    options.add_argument("--port", type=int, default=8080)
    options.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to open it from a phone on the same Wi-Fi")
    options.add_argument("--prepare-only", action="store_true", help="create the table and sample data, then stop")
    options.add_argument("--public", action="store_true", help="for a copy on the internet: refuse the laptop-only secrets")
    chosen = options.parse_args()
    if chosen.public:
        problem = not_fit_for_the_internet()
        if problem:
            sys.exit("Not starting with --public. " + problem)
        Web.timeout, Web.max_body, Web.share_board_for = 30, MAX_BODY, 2
    prepare(patience=300 if chosen.public else 30)  # a small shared machine starts DynamoDB Local slowly
    if chosen.prepare_only:
        print("The table and sample data are ready.")
        sys.exit()
    print(f"Blanket Run is at http://localhost:{chosen.port}  (Ctrl+C to stop)", flush=True)
    try:
        ThreadingHTTPServer((chosen.host, chosen.port), Web).serve_forever()
    except KeyboardInterrupt:
        pass
