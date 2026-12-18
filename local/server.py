"""Runs Blanket Run on this laptop, without SAM and without an AWS account.

It serves the web page and passes /api calls to the same handler functions that
Lambda runs, using the routes in template.yaml. It is for development only.
"""

import argparse
import json
import mimetypes
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "local")]

os.environ.setdefault("DYNAMODB_ENDPOINT", "http://127.0.0.1:8000")
# The rest of the settings are shared with "sam local start-api", so both behave alike.
for _name, _value in json.loads((ROOT / "local" / "sam-env.json").read_text(encoding="utf-8"))["Parameters"].items():
    os.environ.setdefault(_name, _value)

import demo_data  # noqa: E402
import handlers  # noqa: E402
import template  # noqa: E402
from botocore.exceptions import BotoCoreError, ClientError  # noqa: E402

ROUTES = template.routes()


class Web(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self._serve("GET")

    def do_POST(self):
        self._serve("POST")

    def _serve(self, method):
        body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode("utf-8", "replace")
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
                answer = getattr(handlers, name)(event, None)
                return self._send(answer["statusCode"], "application/json", answer["body"].encode())
        return self._send(404, "application/json", json.dumps({"message": "Not Found"}).encode())

    def _file(self, path):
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


def prepare():
    """Wait for DynamoDB Local, then create the table and sample data if missing."""
    store = handlers.get_store()
    for _ in range(30):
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
    options = argparse.ArgumentParser(description="Run Blanket Run on this laptop.")
    options.add_argument("--port", type=int, default=8080)
    options.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to open it from a phone on the same Wi-Fi")
    options.add_argument("--prepare-only", action="store_true", help="create the table and sample data, then stop")
    chosen = options.parse_args()
    prepare()
    if chosen.prepare_only:
        print("The table and sample data are ready.")
        sys.exit()
    print(f"Blanket Run is at http://localhost:{chosen.port}  (Ctrl+C to stop)", flush=True)
    try:
        ThreadingHTTPServer((chosen.host, chosen.port), Web).serve_forever()
    except KeyboardInterrupt:
        pass
