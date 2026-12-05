"""Offline unit tests for tools/onebot_mock (WebSocket framing, OneBot v11 client, Mock OpenAI, CI bootstrap)."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from tools.onebot_mock.ci_bootstrap import init_astrbot_data
from tools.onebot_mock.client import MockOneBotClient
from tools.onebot_mock.mock_openai import MockOpenAIServer, _build_deterministic_reply
from tools.onebot_mock.ws_client import (
    OP_PING,
    OP_PONG,
    OP_TEXT,
    WebSocketClosed,
    compute_accept_key,
    encode_frame,
    read_frame,
)


class _InMemoryWS:
    """In-memory bidirectional WebSocket transport for sandbox-safe unit tests."""

    def __init__(self) -> None:
        self.closed = False
        self.client_to_server: asyncio.Queue[str] = asyncio.Queue()
        self.server_to_client: asyncio.Queue[str] = asyncio.Queue()

    async def send_text(self, text: str) -> None:
        if self.closed:
            raise WebSocketClosed(1000, "closed")
        await self.client_to_server.put(text)

    async def recv_text(self) -> str:
        item = await self.server_to_client.get()
        if item == "__CLOSE__":
            raise WebSocketClosed(1000, "server closed")
        return item

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        await self.server_to_client.put("__CLOSE__")


class _LoopbackReverseWSServer:
    """Minimal in-process RFC 6455 Reverse WS server mimicking aiocqhttp."""

    def __init__(self, expected_token: str = "") -> None:
        self.expected_token = expected_token
        self.received_headers: Dict[str, str] = {}
        self.received_events: List[Dict[str, Any]] = []
        self.api_responses: Dict[Any, Dict[str, Any]] = {}
        self._writer: Optional[asyncio.StreamWriter] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._connected = asyncio.Event()
        self._response_ready = asyncio.Event()
        self.port = 0

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def stop(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writer = writer
        _ = await reader.readline()
        headers: Dict[str, str] = {}
        while True:
            line = await reader.readline()
            if not line or line in (b"\r\n", b"\n"):
                break
            decoded = line.decode("latin-1").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        self.received_headers = headers

        if self.expected_token:
            auth = headers.get("authorization", "")
            if auth != f"Bearer {self.expected_token}":
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                writer.close()
                return

        accept = compute_accept_key(headers["sec-websocket-key"])
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")
        writer.write(resp)
        await writer.drain()
        self._connected.set()

        try:
            while True:
                _fin, opcode, payload = await read_frame(reader)
                if opcode == OP_PONG:
                    continue
                if opcode == OP_TEXT:
                    obj = json.loads(payload.decode("utf-8"))
                    if "post_type" in obj:
                        self.received_events.append(obj)
                    elif "echo" in obj:
                        echo_key = json.dumps(obj["echo"], sort_keys=True)
                        self.api_responses[echo_key] = obj
                        self._response_ready.set()
                elif opcode == 0x8:
                    break
        except Exception:
            pass

    async def send_action(
        self, action: str, params: Dict[str, Any], seq: int
    ) -> Dict[str, Any]:
        assert self._writer is not None
        echo = {"seq": seq}
        echo_key = json.dumps(echo, sort_keys=True)
        payload = json.dumps(
            {"action": action, "params": params, "echo": echo}, ensure_ascii=False
        ).encode("utf-8")
        self._writer.write(encode_frame(OP_TEXT, payload, masked=False))
        await self._writer.drain()
        for _ in range(50):
            if echo_key in self.api_responses:
                return self.api_responses[echo_key]
            self._response_ready.clear()
            await asyncio.wait_for(self._response_ready.wait(), timeout=2.0)
        raise TimeoutError(f"No API response for {action}")

    async def send_ping(self, data: bytes = b"hi") -> None:
        assert self._writer is not None
        self._writer.write(encode_frame(OP_PING, data, masked=False))
        await self._writer.drain()


class TestWebSocketFraming(unittest.IsolatedAsyncioTestCase):
    async def test_encode_decode_small_and_medium_masked_frames(self) -> None:
        for text in ("hello 世界", "x" * 300):
            raw = encode_frame(OP_TEXT, text.encode("utf-8"), masked=True)
            reader = asyncio.StreamReader()
            reader.feed_data(raw)
            reader.feed_eof()
            fin, opcode, payload = await read_frame(reader)
            self.assertTrue(fin)
            self.assertEqual(opcode, OP_TEXT)
            self.assertEqual(payload.decode("utf-8"), text)

        # RFC 6455 §1.3 official test vector
        self.assertEqual(
            compute_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )


class TestOneBotMockClientInMemory(unittest.IsolatedAsyncioTestCase):
    async def test_events_actions_and_reply_waiters(self) -> None:
        ws = _InMemoryWS()
        client = MockOneBotClient(
            "ws://127.0.0.1:6198/ws",
            self_id=3999900001,
            bot_nickname="灵魂酱",
            heartbeat_interval_ms=0,
        )
        u1 = client.register_user(100001, "路人甲", card="小甲")
        u2 = client.register_user(100002, "熟人乙", card="小乙", role="admin")
        client.register_group(900001, "测试群", members=[u1, u2])

        client._ws = ws  # type: ignore[assignment]
        client._recv_task = asyncio.create_task(client._recv_loop())
        try:
            mid = await client.send_group(
                900001, 100001, "今晚吃啥？", at=[3999900001]
            )
            await client.send_poke(100002, group_id=900001)

            ev1 = json.loads(await asyncio.wait_for(ws.client_to_server.get(), timeout=1.0))
            ev2 = json.loads(await asyncio.wait_for(ws.client_to_server.get(), timeout=1.0))
            self.assertEqual(ev1["post_type"], "message")
            self.assertEqual(ev1["group_id"], 900001)
            self.assertEqual(ev1["message"][0], {"type": "at", "data": {"qq": "3999900001"}})
            self.assertEqual(ev2["post_type"], "notice")
            self.assertEqual(ev2["sub_type"], "poke")

            # Server calls get_msg
            await ws.server_to_client.put(
                json.dumps({"action": "get_msg", "params": {"message_id": mid}, "echo": {"seq": 1}})
            )
            r1 = json.loads(await asyncio.wait_for(ws.client_to_server.get(), timeout=1.0))
            self.assertEqual(r1["retcode"], 0)
            self.assertEqual(r1["data"]["user_id"], 100001)

            # Server calls get_group_member_info
            await ws.server_to_client.put(
                json.dumps(
                    {
                        "action": "get_group_member_info",
                        "params": {"group_id": 900001, "user_id": 100002},
                        "echo": {"seq": 2},
                    }
                )
            )
            r2 = json.loads(await asyncio.wait_for(ws.client_to_server.get(), timeout=1.0))
            self.assertEqual(r2["data"]["card"], "小乙")

            # Server sends bot reply via send_group_msg
            cur = client.clear_outbound()
            await ws.server_to_client.put(
                json.dumps(
                    {
                        "action": "send_group_msg",
                        "params": {
                            "group_id": 900001,
                            "message": [{"type": "text", "data": {"text": "吃火锅吧！"}}],
                        },
                        "echo": {"seq": 3},
                    }
                )
            )
            r3 = json.loads(await asyncio.wait_for(ws.client_to_server.get(), timeout=1.0))
            self.assertEqual(r3["retcode"], 0)
            replies = await client.wait_replies(
                cursor=cur,
                message_type="group",
                target_id=900001,
                timeout=1.0,
                settle_sec=0.05,
            )
            self.assertEqual(len(replies), 1)
            self.assertEqual(replies[0].text, "吃火锅吧！")

            # Silence check
            cur2 = client.clear_outbound()
            silent, leaked = await client.expect_no_reply(cursor=cur2, wait_sec=0.08)
            self.assertTrue(silent)
            self.assertEqual(leaked, [])
        finally:
            await client.close()


class TestOneBotLoopbackSockets(unittest.IsolatedAsyncioTestCase):
    """Real TCP loopback tests (skipped only when OS sandbox blocks loopback sockets)."""

    async def test_real_websocket_handshake_and_ping(self) -> None:
        srv = _LoopbackReverseWSServer(expected_token="secret-123")
        try:
            port = await srv.start()
        except PermissionError:
            self.skipTest("Loopback bind blocked by sandbox")
        try:
            client = MockOneBotClient(
                f"ws://127.0.0.1:{port}/ws",
                self_id=3999900001,
                bot_nickname="灵魂酱",
                access_token="secret-123",
                heartbeat_interval_ms=0,
            )
            try:
                await client.connect(timeout=3.0)
            except PermissionError:
                self.skipTest("Loopback connect blocked by sandbox")
            try:
                await asyncio.wait_for(srv._connected.wait(), timeout=2.0)
                self.assertEqual(srv.received_headers.get("x-self-id"), "3999900001")
                self.assertEqual(srv.received_headers.get("x-client-role"), "Universal")
                await srv.send_ping(b"ping")
                r_login = await srv.send_action("get_login_info", {}, seq=1)
                self.assertEqual(r_login["data"]["user_id"], 3999900001)
            finally:
                await client.close()
        finally:
            await srv.stop()


class TestMockOpenAIAndBootstrap(unittest.TestCase):
    def test_deterministic_reply_rules(self) -> None:
        kind, text = _build_deterministic_reply(
            [
                {"role": "system", "content": '请输出 JSON，字段 "decision": "REPLY" 或 "IGNORE"'},
                {"role": "user", "content": "群友：对个账 [MOCK_IGNORE]"},
            ]
        )
        self.assertEqual(kind, "atmosphere_ignore")
        self.assertEqual(json.loads(text)["decision"], "IGNORE")

        kind2, text2 = _build_deterministic_reply(
            [
                {"role": "system", "content": '请输出 JSON，字段 "decision": "REPLY" 或 "IGNORE"'},
                {"role": "user", "content": "群友：灵魂酱出来聊天呀"},
            ]
        )
        self.assertEqual(kind2, "atmosphere_reply")
        self.assertEqual(json.loads(text2)["decision"], "REPLY")

        kind3, text3 = _build_deterministic_reply(
            [
                {"role": "system", "content": "当前对话人：小乙"},
                {"role": "user", "content": "晚上好呀"},
            ]
        )
        self.assertEqual(kind3, "chat")
        self.assertIn("[MOCK_OK]", text3)
        self.assertIn("[HAS_REL]", text3)

    def test_mock_openai_http_loopback(self) -> None:
        srv = MockOpenAIServer(host="127.0.0.1", port=0)
        try:
            host, port = srv.start()
        except PermissionError:
            self.skipTest("Loopback bind blocked by sandbox")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://{host}:{port}"
        try:
            stream_body = json.dumps(
                {
                    "model": "mock-chat",
                    "stream": True,
                    "messages": [{"role": "user", "content": "晚上好呀"}],
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{base}/v1/chat/completions",
                data=stream_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with opener.open(req, timeout=5.0) as resp:
                    sse = resp.read().decode("utf-8")
            except Exception as exc:
                if "Operation not permitted" in str(exc):
                    self.skipTest("Loopback connect blocked by sandbox")
                raise
            self.assertIn("[MOCK_OK]", sse)
            self.assertIn("data: [DONE]", sse)
        finally:
            srv.stop()

    def test_ci_bootstrap_generates_valid_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            init_astrbot_data(
                data_dir=data_dir,
                platform_id="mock_onebot",
                ws_port=6198,
                ws_token="tok-1",
                dashboard_port=6185,
                dashboard_user="astrbot",
                dashboard_pass="CiTestPass123",
                admin_uid="990003",
                llm_api_base="http://127.0.0.1:18080/v1",
                llm_api_key="k",
                llm_model="mock-chat",
            )
            cfg = json.loads((data_dir / "cmd_config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["platform"][0]["id"], "mock_onebot")
            self.assertEqual(cfg["platform"][0]["ws_reverse_port"], 6198)
            self.assertTrue(
                cfg["dashboard"]["pbkdf2_password"].startswith("pbkdf2_sha256$600000$")
            )
            soul = json.loads(
                (
                    data_dir
                    / "plugin_data"
                    / "astrbot_plugin_only_you"
                    / "souls"
                    / "default_soul.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(soul["bound_platforms"], ["mock_onebot"])
            self.assertEqual(soul["model_config"]["main"]["source_id"], "mock_openai")


if __name__ == "__main__":
    unittest.main()
