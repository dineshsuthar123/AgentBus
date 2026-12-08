"""Disposable read-only MCP peer used by the local Compose gateway profile."""

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "2026-07-28"
DELAY_MS = int(os.getenv("SYNDRA_MCP_FIXTURE_DELAY_MS", "0"))
STREAM_MS = int(os.getenv("SYNDRA_MCP_FIXTURE_STREAM_MS", "0"))
if not 0 <= DELAY_MS <= 2_000 or not 0 <= STREAM_MS <= 2_000:
    raise ValueError("The disposable MCP peer delay must be between 0 and 2,000 milliseconds")


class Fixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192 or self.path != "/mcp":
                raise ValueError
            request = json.loads(self.rfile.read(length))
            method = request["method"]
            params = request["params"]
            if not (
                request["jsonrpc"] == "2.0"
                and self.headers.get("MCP-Protocol-Version") == VERSION
                and self.headers.get("Mcp-Method") == method == "tools/call"
                and self.headers.get("Mcp-Name") == params["name"] == "read_status"
                and params.get("arguments") == {}
            ):
                raise ValueError
            result = {
                "resultType": "complete",
                "content": [{"type": "text", "text": "The disposable MCP peer is ready."}],
                "structuredContent": {"status": "ready"},
            }
            body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
        except (ValueError, KeyError, TypeError, UnicodeError, RecursionError):
            self.send_error(400)
            return
        if DELAY_MS:
            time.sleep(DELAY_MS / 1000)
        token = params.get("_meta", {}).get("progressToken")
        if STREAM_MS and token is not None:
            progress = {"jsonrpc": "2.0", "method": "notifications/progress",
                        "params": {"progressToken": token, "progress": 1, "total": 2}}
            first = b"data: " + json.dumps(progress).encode() + b"\n\n"
        else:
            first = b": ready\n\n" if STREAM_MS else b""
        payload = (b"data: " + body + b"\n\n") if STREAM_MS else body
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if STREAM_MS else "application/json")
        self.send_header("Content-Length", str(len(first) + len(payload)))
        self.end_headers()
        try:
            if first:
                self.wfile.write(first)
                self.wfile.flush()
                time.sleep(STREAM_MS / 1000)
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            return


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8090), Fixture).serve_forever()
