"""Deterministic pure-stdlib OpenAI-compatible Mock LLM server for zero-token E2E CI.

Implements:
- ``GET /v1/models``
- ``POST /v1/chat/completions`` (both standard JSON and ``stream: true`` SSE)
- ``GET /_mock/requests`` (inspect recorded LLM requests for white-box assertions)
- ``POST /_mock/reset`` (clear recorded requests)

Smart rule routing for OnlyYou prompts:
- AtmosphereReader / 读空气 decision prompts -> returns JSON ``{"decision": "REPLY"|"IGNORE", ...}``
  (returns ``IGNORE`` when user content contains ``[MOCK_IGNORE]``, else ``REPLY``).
- ScheduleMutator / impact prompts -> returns JSON ``{"impact": 90, ...}`` when user content
  contains ``[MOCK_WAKE]`` or ``救命``, else low impact.
- Memory extraction / busy settlement / proactive prompts -> returns clean valid outputs.
- Standard dialogue -> returns a concise reply including deterministic tags so E2E tests
  can verify persona takeover, attitude injection, and reply-chain context.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return str(content or "")


def _build_deterministic_reply(messages: List[Dict[str, Any]]) -> Tuple[str, str]:
    """Return ``(kind, reply_text)`` based on the incoming OpenAI chat messages."""
    system_text = "\n".join(
        _flatten_content(m.get("content"))
        for m in messages
        if str(m.get("role") or "") == "system"
    )
    user_texts = [
        _flatten_content(m.get("content"))
        for m in messages
        if str(m.get("role") or "") == "user"
    ]
    full_text = system_text + "\n" + "\n".join(user_texts)
    latest_user = user_texts[-1] if user_texts else ""

    # 0. Normal dialogue injected by OnlyYou ContextBudgetManager always carries
    # USER_RELATION_CONTEXT_PROMPT ("[用户关系等级与重要度法则]:") and must never
    # be misclassified as an internal utility prompt (busy_settle / proactive).
    is_main_chat = "[用户关系等级与重要度法则]:" in full_text

    if not is_main_chat:
        # 1. AtmosphereReader decision prompt
        if (
            '"decision"' in full_text
            or ("REPLY" in full_text and "IGNORE" in full_text and "JSON" in full_text.upper())
        ):
            if "[MOCK_IGNORE]" in full_text:
                return (
                    "atmosphere_ignore",
                    json.dumps(
                        {
                            "decision": "IGNORE",
                            "reason": "mock_ignore_marker",
                            "confidence": 0.95,
                        },
                        ensure_ascii=False,
                    ),
                )
            return (
                "atmosphere_reply",
                json.dumps(
                    {
                        "decision": "REPLY",
                        "reason": "mock_reply_engaged",
                        "confidence": 0.95,
                    },
                    ensure_ascii=False,
                ),
            )

        # 2. ScheduleMutator impact evaluation prompt
        if '"impact"' in full_text or ("护甲" in full_text and "impact" in full_text.lower()):
            high = "[MOCK_WAKE]" in full_text or "救命" in full_text or "出大事" in full_text
            return (
                "schedule_mutator",
                json.dumps(
                    {
                        "impact": 92 if high else 20,
                        "should_mutate": high,
                        "reason": "mock_urgent" if high else "mock_normal",
                    },
                    ensure_ascii=False,
                ),
            )

        # 3. Memory extraction prompt
        if '"memories"' in full_text or ("记忆提炼" in full_text and "JSON" in full_text.upper()):
            return (
                "memory_extract",
                json.dumps({"memories": []}, ensure_ascii=False),
            )

        # 4. Busy task completion result prompt
        if "刚刚结束了一段繁忙事项" in full_text:
            return ("busy_settle", "刚刚把测试手稿顺手整理完啦，效率拉满。")

        # 5. Proactive unread catch-up / IDLE_ROAM group lurk
        if "角色【" in full_text and ("未读" in full_text or "冒泡" in full_text or "补回" in full_text):
            return ("proactive", "刚刚在忙没来得及看手机，现在回来啦～[MOCK_PROACTIVE]")

    # 6. Normal conversation reply (keep concise & avoid splitting into too many segments)
    markers = ["[MOCK_OK]"]
    if "当前对话人" in full_text or "用户关系" in full_text:
        markers.append("[HAS_REL]")
    if "当前群聊其他活跃对话者" in full_text:
        markers.append("[HAS_PEERS]")
    if "回复了" in full_text or "引用" in latest_user:
        markers.append("[HAS_REPLY]")
    snippet = latest_user.strip().replace("\n", " ")[:40]
    return ("chat", f"收到啦：{snippet} {' '.join(markers)}")


class MockOpenAIServer:
    """Thread-backed OpenAI-compatible mock HTTP server."""

    def __init__(self, host: str = "127.0.0.1", port: int = 18080) -> None:
        self.host = host
        self.port = int(port)
        self._lock = threading.Lock()
        self.recorded_requests: List[Dict[str, Any]] = []
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def _record(self, entry: Dict[str, Any]) -> None:
        with self._lock:
            self.recorded_requests.append(entry)

    def get_requests(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self.recorded_requests)

    def reset(self) -> None:
        with self._lock:
            self.recorded_requests.clear()

    def start(self) -> Tuple[str, int]:
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, obj: Any) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path in ("/v1/models", "/models"):
                    self._send_json(
                        200,
                        {
                            "object": "list",
                            "data": [
                                {
                                    "id": "mock-chat",
                                    "object": "model",
                                    "created": 1700000000,
                                    "owned_by": "onlyyou-mock",
                                }
                            ],
                        },
                    )
                elif path == "/_mock/requests":
                    self._send_json(200, {"requests": server_ref.get_requests()})
                elif path == "/health":
                    self._send_json(200, {"status": "ok"})
                else:
                    self._send_json(404, {"error": f"not found: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                length = int(self.headers.get("Content-Length") or 0)
                body_bytes = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(body_bytes.decode("utf-8"))
                except json.JSONDecodeError:
                    payload = {}

                if path == "/_mock/reset":
                    server_ref.reset()
                    self._send_json(200, {"status": "ok"})
                    return

                if path not in ("/v1/chat/completions", "/chat/completions"):
                    self._send_json(404, {"error": f"not found: {path}"})
                    return

                messages = payload.get("messages") or []
                model = str(payload.get("model") or "mock-chat")
                stream = bool(payload.get("stream", False))
                kind, reply_text = _build_deterministic_reply(messages)

                server_ref._record(
                    {
                        "timestamp": time.time(),
                        "model": model,
                        "stream": stream,
                        "kind": kind,
                        "messages": messages,
                        "reply": reply_text,
                    }
                )

                cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
                created = int(time.time())

                if not stream:
                    self._send_json(
                        200,
                        {
                            "id": cid,
                            "object": "chat.completion",
                            "created": created,
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {
                                        "role": "assistant",
                                        "content": reply_text,
                                    },
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 32,
                                "completion_tokens": 16,
                                "total_tokens": 48,
                            },
                        },
                    )
                    return

                # SSE streaming response
                chunks = [
                    {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": reply_text},
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                ]
                sse_payload = "".join(
                    f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks
                ) + "data: [DONE]\n\n"
                raw = sse_payload.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        actual_host, actual_port = self._httpd.server_address
        self.port = int(actual_port)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="onlyyou-mock-openai",
            daemon=True,
        )
        self._thread.start()
        return str(actual_host), int(actual_port)

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Mock OpenAI server for OnlyYou E2E CI.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    args = parser.parse_args()

    srv = MockOpenAIServer(host=args.host, port=args.port)
    host, port = srv.start()
    print(f"[MockOpenAI] Listening on http://{host}:{port}/v1", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.stop()


if __name__ == "__main__":
    main()
