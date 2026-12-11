"""Fake OpenAI embeddings endpoint for the image smoke (no real key, no network).

Answers POST /v1/embeddings with deterministic, unit-length 1536-dim vectors, as plain
floats or base64 float32 (the OpenAI SDK asks for base64 by default). Listens on :8080.
"""

import base64
import hashlib
import json
import struct
from http.server import BaseHTTPRequestHandler, HTTPServer

DIM = 1536


def vec(text: str) -> list[float]:
    out: list[float] = []
    i = 0
    while len(out) < DIM:
        h = hashlib.sha256(f"{text}|{i}".encode()).digest()
        i += 1
        out += [(b - 127.5) / 127.5 for b in h]
    v = out[:DIM]
    n = sum(x * x for x in v) ** 0.5
    return [x / n for x in v]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        print("stub", self.path, flush=True)

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        inp = body["input"]
        inputs = [inp] if isinstance(inp, str) else inp
        as_b64 = body.get("encoding_format") == "base64"
        data = []
        for i, t in enumerate(inputs):
            v = vec(t if isinstance(t, str) else str(t))
            e = base64.b64encode(struct.pack(f"<{DIM}f", *v)).decode() if as_b64 else v
            data.append({"object": "embedding", "index": i, "embedding": e})
        payload = json.dumps(
            {
                "object": "list",
                "data": data,
                "model": body.get("model", "stub"),
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8080), Handler).serve_forever()  # noqa: S104
