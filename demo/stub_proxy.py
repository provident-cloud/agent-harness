#!/usr/bin/env python3
"""Stub for the LiteLLM proxy, for the recorded demo only.

Answers the four endpoints the harness calls, on loopback:

  GET  /health/liveliness     200
  GET  /v1/models             the three aliases
  POST /v1/chat/completions   canned text, picked from the prompt
  POST /v1/embeddings         hashed bag-of-words vectors (deterministic)

No model runs. The replies are fixed text written for demo/fixtures, so the
recording is the same on every machine and needs no Ollama, key or network.
Stdlib only.  Usage: stub_proxy.py [port]   (default 4999)
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ALIASES = ["local-big", "local-fast", "local-embed", "local-big-remote"]
DIM = 512

PARTIAL = "Part summary: build steps ran; see failures below if any."

BRIEF = """\
Build FAILED in acme-web, stage `e2e` (all other stages passed).

- 1 failing test: `e2e/orders.spec.ts > order detail shows fulfillment ETA`
- Error: `expected "fulfillment_eta" in e2e/fixtures/orders.json:12, got undefined`
- Cause: the API schema gained `fulfillment_eta`; the e2e fixture was not updated.
- Fix: add `fulfillment_eta` to `e2e/fixtures/orders.json`, re-run `npm run e2e`."""

COMMIT = """\
Show fulfillment ETA on the order detail page

Render the new optional fulfillment_eta field from the Order schema in
OrderDetail, behind a null check so older API responses still render.
Update the e2e orders fixture so the end-to-end run has the field."""


def reply_for(messages: list[dict]) -> str:
    text = "\n".join(str(m.get("content") or "") for m in messages)
    if "git commit messages" in text or "staged diff" in text:
        return COMMIT
    if "This is part " in text and "Summarize THIS part only" in text:
        return PARTIAL
    if "Merge" in text or "Summarize the material below" in text:
        return BRIEF
    return "ok"


def tokens(text: str) -> list[str]:
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return [t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) > 1]


def vector(text: str) -> list[float]:
    vec = [0.0] * DIM
    for tok in tokens(text):
        digest = hashlib.blake2b(tok.encode(), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % DIM
        vec[idx] += 1.0 if digest[4] & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:  # keep the demo terminal clean
        pass

    def _send(self, body: dict, status: int = 200) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path.startswith("/health"):
            self._send({"status": "ok"})
        elif self.path.rstrip("/") in ("/v1/models", "/models"):
            self._send({"data": [{"id": a, "object": "model"} for a in ALIASES]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(length) or b"{}")
        model = str(req.get("model") or "local-big")
        if self.path.endswith("/chat/completions"):
            messages = req.get("messages") or []
            out = reply_for(messages)
            prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
            time.sleep(0.15)  # a visible beat, not a benchmark
            self._send(
                {
                    "id": "stub",
                    "object": "chat.completion",
                    "model": model,
                    "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": out},
                         "finish_reason": "stop"}
                    ],
                    "usage": {
                        "prompt_tokens": prompt_chars // 4,
                        "completion_tokens": len(out) // 4,
                        "total_tokens": prompt_chars // 4 + len(out) // 4,
                    },
                }
            )
        elif self.path.endswith("/embeddings"):
            inputs = req.get("input") or []
            if isinstance(inputs, str):
                inputs = [inputs]
            self._send(
                {
                    "object": "list",
                    "model": model,
                    "data": [
                        {"object": "embedding", "index": i, "embedding": vector(t)}
                        for i, t in enumerate(inputs)
                    ],
                    "usage": {"prompt_tokens": sum(len(t) for t in inputs) // 4},
                }
            )
        else:
            self._send({"error": "not found"}, 404)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 4999
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
