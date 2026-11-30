#!/usr/bin/env python3
"""Physical trading time series. One caller owns each series type."""

import base64
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8080
# type -> {"owner": str, "points": [point, ...]}
SERIES = {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def caller(self):
        # Gateway CEL already checked User against the CRD subject or an Entra app role.
        user = (self.headers.get("User") or "").strip()
        customer = (self.headers.get("X-Customer") or "").strip()
        return user if user else customer

    def send_json(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def raw_token(self):
        token = (self.headers.get("Token") or "").strip()
        if token:
            return token
        auth = (self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    def revoked(self):
        token = self.raw_token()
        parts = token.split(".")
        if len(parts) < 2:
            return False
        try:
            pad = "=" * (-len(parts[1]) % 4)
            payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
            denied = json.loads(open("/etc/revoked/revoked.json").read()).get("jti") or {}
        except (OSError, ValueError, json.JSONDecodeError):
            return False
        jti = payload.get("jti")
        if not isinstance(jti, str) or jti not in denied:
            return False
        self.send_json(401, {"error": "revoked"})
        return True

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self.send_json(200, {"ok": True})
            return
        if self.revoked():
            return
        prefix = "/time-series/"
        if path.startswith(prefix) and path != prefix:
            caller = self.caller()
            if not caller:
                self.send_json(401, {"error": "missing caller"})
                return
            kind = path[len(prefix):]
            item = SERIES.get(kind)
            if item is None or item["owner"] != caller:
                self.send_json(404, {"error": "not found"})
                return
            self.send_json(200, {"type": kind, "owner": caller, "points": item["points"]})
            return
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.revoked():
            return
        path = self.path.split("?", 1)[0]
        if path != "/time-series":
            self.send_json(404, {"error": "not found"})
            return
        caller = self.caller()
        if not caller:
            self.send_json(401, {"error": "missing caller"})
            return
        try:
            body = json.loads(self.read_body() or b"{}")
        except json.JSONDecodeError:
            self.send_json(400, {"error": "invalid json"})
            return
        kind = body.get("type")
        if not isinstance(kind, str) or not kind or any(k not in body for k in ("instrument", "ts", "value")):
            self.send_json(400, {"error": "type, instrument, ts, and value are required"})
            return
        item = SERIES.get(kind)
        if item is not None and item["owner"] != caller:
            self.send_json(409, {"error": "series type is owned by another customer"})
            return
        if item is None:
            item = {"owner": caller, "points": []}
            SERIES[kind] = item
        item["points"].append(
            {"instrument": body["instrument"], "ts": body["ts"], "value": body["value"]}
        )
        self.send_json(200, {"type": kind, "owner": caller, "points": item["points"]})

    def read_body(self):
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in encoding:
            chunks = []
            while True:
                line = self.rfile.readline().strip()
                size = int(line.split(b";", 1)[0] or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length else b""

    def log_request(self, code="-", size="-"):
        # No client address and no credential headers. The raw IP stays in the
        # ingress tenant. Alloy still redacts a token if one is ever written.
        request_id = (self.headers.get("X-Request-ID") or "").strip()
        path = self.path.split("?", 1)[0]
        sys.stderr.write(json.dumps({
            "log_type": "workload_access",
            "request_id": request_id,
            "http_method": self.command,
            "http_path": path,
            "http_status": code,
        }, separators=(",", ":")) + "\n")
        sys.stderr.flush()

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
