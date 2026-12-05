"""Minimal pure-stdlib async RFC 6455 WebSocket client (zero third-party dependencies).

Designed for OneBot v11 Reverse WebSocket communication with AstrBot's ``aiocqhttp``
adapter across Python 3.9+.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import ssl
import struct
from typing import Dict, Optional, Tuple
from urllib.parse import urlsplit

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


class WebSocketError(Exception):
    """Raised on WebSocket handshake or framing failures."""


class WebSocketClosed(WebSocketError):
    """Raised when the peer closes the WebSocket connection."""

    def __init__(self, code: int = 1000, reason: str = "") -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"WebSocket closed (code={code}, reason={reason!r})")


def _mask_bytes(data: bytes, mask_key: bytes) -> bytes:
    if not data:
        return b""
    out = bytearray(len(data))
    m0, m1, m2, m3 = mask_key[0], mask_key[1], mask_key[2], mask_key[3]
    for i, b in enumerate(data):
        rem = i & 3
        if rem == 0:
            out[i] = b ^ m0
        elif rem == 1:
            out[i] = b ^ m1
        elif rem == 2:
            out[i] = b ^ m2
        else:
            out[i] = b ^ m3
    return bytes(out)


def compute_accept_key(sec_key: str) -> str:
    """Compute RFC 6455 ``Sec-WebSocket-Accept`` header value."""
    digest = hashlib.sha1((sec_key.strip() + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_frame(opcode: int, payload: bytes = b"", *, masked: bool = True) -> bytes:
    """Encode a single FIN WebSocket frame."""
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    length = len(payload)
    mask_bit = 0x80 if masked else 0x00
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))

    if masked:
        mask_key = os.urandom(4)
        header.extend(mask_key)
        header.extend(_mask_bytes(payload, mask_key))
    else:
        header.extend(payload)
    return bytes(header)


async def read_frame(reader: asyncio.StreamReader) -> Tuple[bool, int, bytes]:
    """Read a single WebSocket frame -> ``(fin, opcode, payload)``."""
    try:
        head = await reader.readexactly(2)
    except asyncio.IncompleteReadError as exc:
        raise WebSocketClosed(1006, "EOF") from exc

    b1, b2 = head[0], head[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F

    if length == 126:
        ext = await reader.readexactly(2)
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = await reader.readexactly(8)
        length = struct.unpack("!Q", ext)[0]

    mask_key = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(length) if length else b""
    if masked:
        payload = _mask_bytes(payload, mask_key)
    return fin, opcode, payload


class AsyncWebSocketClient:
    """Lightweight RFC 6455 WebSocket client built on ``asyncio.open_connection``."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._send_lock = asyncio.Lock()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    @classmethod
    async def connect(
        cls,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 10.0,
    ) -> "AsyncWebSocketClient":
        parsed = urlsplit(url)
        if parsed.scheme not in ("ws", "wss"):
            raise WebSocketError(f"Unsupported WebSocket scheme: {parsed.scheme!r}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        ssl_ctx = ssl.create_default_context() if parsed.scheme == "wss" else None
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ssl_ctx),
            timeout=timeout,
        )

        sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = f"{host}:{port}" if parsed.port else host
        req_headers = {
            "Host": host_header,
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": sec_key,
            "Sec-WebSocket-Version": "13",
        }
        if headers:
            req_headers.update(headers)

        lines = [f"GET {path} HTTP/1.1"]
        for k, v in req_headers.items():
            lines.append(f"{k}: {v}")
        raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")

        writer.write(raw_req)
        await asyncio.wait_for(writer.drain(), timeout=timeout)

        status_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not status_line:
            writer.close()
            raise WebSocketError("Empty HTTP handshake response")
        status_text = status_line.decode("latin-1").strip()
        parts = status_text.split(" ", 2)
        if len(parts) < 2 or parts[1] != "101":
            writer.close()
            raise WebSocketError(f"WebSocket upgrade rejected: {status_text}")

        resp_headers: Dict[str, str] = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not line or line in (b"\r\n", b"\n"):
                break
            decoded = line.decode("latin-1").strip()
            if ":" in decoded:
                hk, hv = decoded.split(":", 1)
                resp_headers[hk.strip().lower()] = hv.strip()

        expected_accept = compute_accept_key(sec_key)
        actual_accept = resp_headers.get("sec-websocket-accept", "")
        if actual_accept != expected_accept:
            writer.close()
            raise WebSocketError(
                f"Invalid Sec-WebSocket-Accept: {actual_accept!r} != {expected_accept!r}"
            )

        return cls(reader, writer)

    async def send_text(self, text: str) -> None:
        if self._closed:
            raise WebSocketClosed(1000, "already closed")
        frame = encode_frame(OP_TEXT, text.encode("utf-8"), masked=True)
        async with self._send_lock:
            self._writer.write(frame)
            await self._writer.drain()

    async def send_pong(self, payload: bytes = b"") -> None:
        if self._closed:
            return
        frame = encode_frame(OP_PONG, payload, masked=True)
        async with self._send_lock:
            self._writer.write(frame)
            await self._writer.drain()

    async def send_ping(self, payload: bytes = b"") -> None:
        if self._closed:
            return
        frame = encode_frame(OP_PING, payload, masked=True)
        async with self._send_lock:
            self._writer.write(frame)
            await self._writer.drain()

    async def recv_text(self) -> str:
        """Receive the next complete text message (handling pings and fragmentation)."""
        chunks = []
        collecting = False
        while True:
            fin, opcode, payload = await read_frame(self._reader)
            if opcode == OP_PING:
                await self.send_pong(payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                code = 1000
                reason = ""
                if len(payload) >= 2:
                    code = struct.unpack("!H", payload[:2])[0]
                    reason = payload[2:].decode("utf-8", errors="replace")
                await self.close(code=code, reason=reason)
                raise WebSocketClosed(code, reason)
            if opcode == OP_TEXT:
                chunks = [payload]
                collecting = True
                if fin:
                    return payload.decode("utf-8")
            elif opcode == OP_CONT and collecting:
                chunks.append(payload)
                if fin:
                    return b"".join(chunks).decode("utf-8")
            elif opcode == OP_BINARY:
                if fin:
                    return payload.decode("utf-8", errors="replace")

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        try:
            payload = struct.pack("!H", code) + reason.encode("utf-8")
            frame = encode_frame(OP_CLOSE, payload, masked=True)
            async with self._send_lock:
                self._writer.write(frame)
                await self._writer.drain()
        except Exception:
            pass
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception:
            pass
