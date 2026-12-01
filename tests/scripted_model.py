"""A scripted stand-in for a model: an OpenAI-compatible endpoint on loopback.

Each request answers with the next scripted tool call (counted by the tool results
already in the conversation), then with a final text. It lets tests drive a real Pi
worker, with its extensions, without a model or network access.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _chunk(delta: dict, finish: str | None = None) -> dict:
    return {"id": "scripted", "object": "chat.completion.chunk", "created": 0,
            "model": "scripted", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _last_user_text(request: dict) -> str:
    for message in reversed(request.get("messages", [])):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if p.get("type") == "text")
        return str(content or "")
    return ""


def _reply(calls: list[tuple[str, dict]], request: dict) -> tuple[dict, str]:
    done = sum(1 for m in request.get("messages", []) if m.get("role") == "tool")
    if done < len(calls):
        name, args = calls[done]
        call = {"index": 0, "id": f"call_{done}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}
        return {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"
    # Echo the prompt being answered, so tests can match answers to prompts.
    text = f"scripted run finished: {_last_user_text(request)[-80:]}"
    return {"role": "assistant", "content": text}, "stop"


class _Handler(BaseHTTPRequestHandler):
    calls: list[tuple[str, dict]] = []
    delay: float = 0.0

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - quiet tests
        pass

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.delay:
            time.sleep(self.delay)
        delta, finish = _reply(self.calls, body)
        if not body.get("stream"):
            message = {k: v for k, v in delta.items() if k != "index"}
            if "tool_calls" in message:
                message["tool_calls"] = [{k: v for k, v in c.items() if k != "index"}
                                         for c in message["tool_calls"]]
            payload = {"id": "scripted", "object": "chat.completion", "created": 0,
                       "model": "scripted",
                       "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                       "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        events = [_chunk(delta), _chunk({}, finish),
                  {"id": "scripted", "object": "chat.completion.chunk", "created": 0,
                   "model": "scripted", "choices": [],
                   "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}]
        for event in events:
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


@contextlib.contextmanager
def scripted_model(calls: list[tuple[str, dict]], delay: float = 0.0) -> Generator[str]:
    """Serve the script; yields the base URL (``http://127.0.0.1:<port>/v1``).

    ``delay`` holds every model response that long, so a test can act mid-run.
    """
    handler = type("ScriptedHandler", (_Handler,), {"calls": calls, "delay": delay})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


def write_instance(home: Path, base_url: str, tier: str | None = None) -> None:
    """A minimal instance: signing key, profiles and the scripted model for every tier."""
    (home / "secrets").mkdir(parents=True, exist_ok=True)
    (home / "secrets" / "tool_hmac_key").write_text("test-key-" + "x" * 40 + "\n")
    (home / "profiles.yaml").write_text(
        "defaults:\n  '*':\n"
        "    quick: {model: dagent-test/scripted, thinking: off}\n"
        "    research: {model: dagent-test/scripted, thinking: off}\n")
    for name in ([tier] if tier else ["public", "team", "private"]):
        agent = home / "agents" / name
        agent.mkdir(parents=True, exist_ok=True)
        (agent / "models.json").write_text(json.dumps({"providers": {"dagent-test": {
            "baseUrl": base_url, "api": "openai-completions", "apiKey": "test",
            "models": [{"id": "scripted", "reasoning": False}]}}}))
