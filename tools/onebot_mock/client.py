"""OneBot v11 Universal Reverse WebSocket Mock Client for AstrBot (aiocqhttp).

Simulates a complete QQ / OneBot v11 protocol backend (like NapCat / Lagrange)
in memory so AstrBot and the OnlyYou plugin can be tested end-to-end across
multi-user group chats, private chats, @mentions, reply quotes, notices (pokes),
segmented replies, and proactive messages without needing a real QQ account.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from .ws_client import AsyncWebSocketClient, WebSocketClosed

logger = logging.getLogger("onlyyou.onebot_mock")


@dataclass
class VirtualUser:
    """A simulated QQ user in the virtual test world."""

    user_id: int
    nickname: str
    card: str = ""
    role: str = "member"  # owner | admin | member
    sex: str = "unknown"
    age: int = 20

    def sender_dict(self, *, is_group: bool = False) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "user_id": self.user_id,
            "nickname": self.nickname,
            "sex": self.sex,
            "age": self.age,
        }
        if is_group:
            data["card"] = self.card or self.nickname
            data["role"] = self.role
            data["area"] = ""
            data["level"] = "1"
            data["title"] = ""
        return data


@dataclass
class VirtualGroup:
    """A simulated QQ group in the virtual test world."""

    group_id: int
    group_name: str
    members: Dict[int, VirtualUser] = field(default_factory=dict)


@dataclass
class OutboundMessage:
    """A message sent by AstrBot back to the simulated platform."""

    message_id: int
    action: str
    message_type: str  # "group" | "private"
    target_id: int  # group_id or user_id
    segments: List[Dict[str, Any]]
    raw_params: Dict[str, Any]
    timestamp: float = field(default_factory=time.time)

    @property
    def text(self) -> str:
        parts: List[str] = []
        for seg in self.segments:
            if not isinstance(seg, dict):
                continue
            stype = seg.get("type")
            data = seg.get("data") or {}
            if stype == "text":
                parts.append(str(data.get("text") or ""))
            elif stype == "at":
                parts.append(f"@{data.get('qq', '')}")
        return "".join(parts).strip()

    @property
    def segment_types(self) -> List[str]:
        return [
            str(seg.get("type") or "")
            for seg in self.segments
            if isinstance(seg, dict)
        ]


def _normalize_segments(message: Any) -> List[Dict[str, Any]]:
    if isinstance(message, str):
        return [{"type": "text", "data": {"text": message}}]
    if isinstance(message, dict):
        return [message]
    if isinstance(message, list):
        out: List[Dict[str, Any]] = []
        for item in message:
            if isinstance(item, dict):
                out.append(item)
            elif isinstance(item, str):
                out.append({"type": "text", "data": {"text": item}})
        return out
    return []


class MockOneBotClient:
    """Simulated OneBot v11 Universal Reverse WebSocket client.

    Connects to AstrBot's ``aiocqhttp`` adapter (``ws://<host>:<port>/ws``) with
    ``X-Self-ID`` and ``X-Client-Role: Universal``, emits standard OneBot v11
    events, handles inbound API calls, and captures every outbound bot message.
    """

    def __init__(
        self,
        ws_url: str,
        *,
        self_id: int = 3999900001,
        bot_nickname: str = "灵魂酱",
        access_token: str = "",
        heartbeat_interval_ms: int = 30000,
        qzone_supported: bool = False,
        mock_cookies: str = "",
    ) -> None:
        self.ws_url = ws_url
        self.self_id = int(self_id)
        self.bot_nickname = bot_nickname
        self.access_token = access_token
        self.heartbeat_interval_ms = int(heartbeat_interval_ms)
        self.qzone_supported = qzone_supported
        self.mock_cookies = mock_cookies

        self._ws: Optional[AsyncWebSocketClient] = None
        self._recv_task: Optional[asyncio.Task[None]] = None
        self._hb_task: Optional[asyncio.Task[None]] = None
        self._msg_id_seq = 10000

        # Virtual world registries
        self.users: Dict[int, VirtualUser] = {
            self.self_id: VirtualUser(
                user_id=self.self_id,
                nickname=self.bot_nickname,
                card=self.bot_nickname,
                role="member",
            )
        }
        self.groups: Dict[int, VirtualGroup] = {}
        self.message_store: Dict[int, Dict[str, Any]] = {}

        # Captured activity
        self.outbound_messages: List[OutboundMessage] = []
        self.api_calls: List[Dict[str, Any]] = []
        self.qzone_posts: Dict[str, str] = {}
        self._message_waiters: List[asyncio.Event] = []
        self._custom_action_handlers: Dict[str, Callable[[Dict[str, Any]], Any]] = {}

    # ------------------------------------------------------------------
    # Virtual world helpers
    # ------------------------------------------------------------------
    def register_user(
        self,
        user_id: int,
        nickname: str,
        *,
        card: str = "",
        role: str = "member",
    ) -> VirtualUser:
        user = VirtualUser(
            user_id=int(user_id),
            nickname=nickname,
            card=card or nickname,
            role=role,
        )
        self.users[user.user_id] = user
        return user

    def register_group(
        self,
        group_id: int,
        group_name: str,
        members: Optional[Sequence[VirtualUser]] = None,
    ) -> VirtualGroup:
        grp = VirtualGroup(group_id=int(group_id), group_name=group_name)
        # Always include the bot itself as a group member
        grp.members[self.self_id] = self.users[self.self_id]
        for m in members or ():
            self.users[m.user_id] = m
            grp.members[m.user_id] = m
        self.groups[grp.group_id] = grp
        return grp

    def register_action_handler(
        self, action: str, handler: Callable[[Dict[str, Any]], Any]
    ) -> None:
        self._custom_action_handlers[action] = handler

    def _next_message_id(self) -> int:
        self._msg_id_seq += 1
        return self._msg_id_seq

    def _get_or_create_user(self, user_id: int, nickname: str = "") -> VirtualUser:
        uid = int(user_id)
        user = self.users.get(uid)
        if user is None:
            user = self.register_user(uid, nickname or f"User{uid}")
        return user

    def _get_or_create_group(self, group_id: int, group_name: str = "") -> VirtualGroup:
        gid = int(group_id)
        grp = self.groups.get(gid)
        if grp is None:
            grp = self.register_group(gid, group_name or f"TestGroup{gid}")
        return grp

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------
    async def connect(self, *, timeout: float = 10.0) -> None:
        headers = {
            "X-Self-ID": str(self.self_id),
            "X-Client-Role": "Universal",
        }
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"

        self._ws = await AsyncWebSocketClient.connect(
            self.ws_url, headers=headers, timeout=timeout
        )
        self._recv_task = asyncio.create_task(self._recv_loop())
        await self.send_raw_event(
            {
                "time": int(time.time()),
                "self_id": self.self_id,
                "post_type": "meta_event",
                "meta_event_type": "lifecycle",
                "sub_type": "connect",
            }
        )
        if self.heartbeat_interval_ms > 0:
            self._hb_task = asyncio.create_task(self._heartbeat_loop())

    async def close(self) -> None:
        for task in (self._hb_task, self._recv_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._hb_task = None
        self._recv_task = None
        if self._ws is not None:
            await self._ws.close()
            self._ws = None

    async def __aenter__(self) -> "MockOneBotClient":
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def _heartbeat_loop(self) -> None:
        interval_sec = max(1.0, self.heartbeat_interval_ms / 1000.0)
        while self._ws is not None and not self._ws.closed:
            await asyncio.sleep(interval_sec)
            try:
                await self.send_raw_event(
                    {
                        "time": int(time.time()),
                        "self_id": self.self_id,
                        "post_type": "meta_event",
                        "meta_event_type": "heartbeat",
                        "status": {"online": True, "good": True},
                        "interval": self.heartbeat_interval_ms,
                    }
                )
            except Exception:
                break

    async def _recv_loop(self) -> None:
        assert self._ws is not None
        while not self._ws.closed:
            try:
                raw = await self._ws.recv_text()
            except WebSocketClosed:
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("MockOneBot recv loop ended: %s", exc)
                break

            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            if "action" in payload:
                asyncio.create_task(self._handle_action_request(payload))

    # ------------------------------------------------------------------
    # Inbound OneBot v11 action handling (AstrBot -> Mock Platform)
    # ------------------------------------------------------------------
    async def _handle_action_request(self, req: Dict[str, Any]) -> None:
        action = str(req.get("action") or "")
        params = req.get("params") or {}
        echo = req.get("echo")
        self.api_calls.append({"action": action, "params": params, "time": time.time()})

        status = "ok"
        retcode = 0
        data: Any = {}
        message = ""

        try:
            if action in self._custom_action_handlers:
                result = self._custom_action_handlers[action](params)
                if asyncio.iscoroutine(result):
                    result = await result
                data = result
            elif action in ("send_group_msg", "send_private_msg", "send_msg"):
                data = self._record_outbound(action, params)
            elif action in ("send_group_forward_msg", "send_private_forward_msg"):
                msg_type = "group" if "group" in action else "private"
                target_id = int(params.get("group_id") or params.get("user_id") or 0)
                nodes = params.get("messages") or []
                data = self._record_outbound(
                    action,
                    {
                        "message_type": msg_type,
                        "group_id": target_id if msg_type == "group" else None,
                        "user_id": target_id if msg_type == "private" else None,
                        "message": [{"type": "forward", "data": {"messages": nodes}}],
                    },
                )
            elif action == "get_login_info":
                data = {"user_id": self.self_id, "nickname": self.bot_nickname}
            elif action == "get_version_info":
                data = {
                    "app_name": "OnlyYou-MockOneBot",
                    "app_version": "1.0.0",
                    "protocol_version": "v11",
                }
            elif action == "get_msg":
                mid = int(params.get("message_id") or 0)
                stored = self.message_store.get(mid)
                if stored is None:
                    status, retcode, data, message = "failed", 102, None, "message not found"
                else:
                    data = dict(stored)
            elif action == "get_group_info":
                gid = int(params.get("group_id") or 0)
                grp = self._get_or_create_group(gid)
                data = {
                    "group_id": grp.group_id,
                    "group_name": grp.group_name,
                    "member_count": len(grp.members),
                    "max_member_count": 500,
                }
            elif action == "get_group_member_info":
                gid = int(params.get("group_id") or 0)
                uid = int(params.get("user_id") or 0)
                grp = self._get_or_create_group(gid)
                user = grp.members.get(uid) or self._get_or_create_user(uid)
                data = {
                    "group_id": grp.group_id,
                    "user_id": user.user_id,
                    "nickname": user.nickname,
                    "card": user.card or user.nickname,
                    "sex": user.sex,
                    "age": user.age,
                    "role": user.role,
                    "title": "",
                }
            elif action == "get_group_member_list":
                gid = int(params.get("group_id") or 0)
                grp = self._get_or_create_group(gid)
                data = [
                    {
                        "group_id": grp.group_id,
                        "user_id": u.user_id,
                        "nickname": u.nickname,
                        "card": u.card or u.nickname,
                        "role": u.role,
                    }
                    for u in grp.members.values()
                ]
            elif action == "get_stranger_info":
                uid = int(params.get("user_id") or 0)
                user = self._get_or_create_user(uid)
                data = {
                    "user_id": user.user_id,
                    "nickname": user.nickname,
                    "nick": user.nickname,
                    "sex": user.sex,
                    "age": user.age,
                }
            elif action == "get_cookies":
                data = {"cookies": self.mock_cookies}
            elif action == "send_qzone_msg":
                if self.qzone_supported:
                    tid = f"mock_tid_{self._next_message_id()}"
                    self.qzone_posts[tid] = str(params.get("content") or "")
                    data = {"tid": tid}
                else:
                    status, retcode, data, message = "failed", 1404, None, "不支持的Api"
            elif action == "delete_qzone_msg":
                if self.qzone_supported:
                    tid = str(params.get("tid") or "")
                    self.qzone_posts.pop(tid, None)
                    data = {"ok": True}
                else:
                    status, retcode, data, message = "failed", 1404, None, "不支持的Api"
            else:
                data = {}
        except Exception as exc:
            status, retcode, data, message = "failed", 200, None, str(exc)

        resp: Dict[str, Any] = {
            "status": status,
            "retcode": retcode,
            "data": data,
            "echo": echo,
        }
        if message:
            resp["message"] = message
            resp["wording"] = message

        if self._ws is not None and not self._ws.closed:
            await self._ws.send_text(json.dumps(resp, ensure_ascii=False))

    def _record_outbound(self, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        msg_id = self._next_message_id()
        if action == "send_group_msg" or params.get("message_type") == "group" or (
            params.get("group_id") is not None and action != "send_private_msg"
        ):
            msg_type = "group"
            target_id = int(params.get("group_id") or 0)
        else:
            msg_type = "private"
            target_id = int(params.get("user_id") or 0)

        segments = _normalize_segments(params.get("message"))
        out = OutboundMessage(
            message_id=msg_id,
            action=action,
            message_type=msg_type,
            target_id=target_id,
            segments=segments,
            raw_params=dict(params),
        )
        self.outbound_messages.append(out)

        # Store bot's own outbound message so users can reply/quote it via get_msg!
        stored: Dict[str, Any] = {
            "time": int(out.timestamp),
            "self_id": self.self_id,
            "post_type": "message",
            "message_type": msg_type,
            "message_id": msg_id,
            "real_id": msg_id,
            "user_id": self.self_id,
            "sender": self.users[self.self_id].sender_dict(is_group=(msg_type == "group")),
            "message": segments,
            "raw_message": out.text,
        }
        if msg_type == "group":
            stored["group_id"] = target_id
        self.message_store[msg_id] = stored

        for waiter in list(self._message_waiters):
            waiter.set()
        return {"message_id": msg_id}

    # ------------------------------------------------------------------
    # Outbound OneBot v11 event emitters (Mock Platform -> AstrBot)
    # ------------------------------------------------------------------
    async def send_raw_event(self, event: Dict[str, Any]) -> None:
        if self._ws is None or self._ws.closed:
            raise RuntimeError("MockOneBotClient is not connected")
        await self._ws.send_text(json.dumps(event, ensure_ascii=False))

    async def send_group(
        self,
        group_id: int,
        user_id: int,
        text: str = "",
        *,
        at: Optional[Sequence[Union[int, str]]] = None,
        reply_to: Optional[int] = None,
        extra_segments: Optional[Sequence[Dict[str, Any]]] = None,
        group_name: str = "",
        nickname: str = "",
    ) -> int:
        """Emit a OneBot v11 group message event and return its ``message_id``."""
        grp = self._get_or_create_group(group_id, group_name=group_name)
        user = self._get_or_create_user(user_id, nickname=nickname)
        grp.members[user.user_id] = user

        segments: List[Dict[str, Any]] = []
        if reply_to is not None:
            segments.append({"type": "reply", "data": {"id": str(reply_to)}})
        for target in at or ():
            segments.append({"type": "at", "data": {"qq": str(target)}})
        if text:
            segments.append({"type": "text", "data": {"text": text}})
        if extra_segments:
            segments.extend(extra_segments)

        msg_id = self._next_message_id()
        now = int(time.time())
        event: Dict[str, Any] = {
            "time": now,
            "self_id": self.self_id,
            "post_type": "message",
            "message_type": "group",
            "sub_type": "normal",
            "message_id": msg_id,
            "real_id": msg_id,
            "group_id": grp.group_id,
            "group_name": grp.group_name,
            "user_id": user.user_id,
            "anonymous": None,
            "message": segments,
            "raw_message": text,
            "font": 0,
            "sender": user.sender_dict(is_group=True),
        }
        self.message_store[msg_id] = dict(event)
        await self.send_raw_event(event)
        return msg_id

    async def send_private(
        self,
        user_id: int,
        text: str = "",
        *,
        reply_to: Optional[int] = None,
        extra_segments: Optional[Sequence[Dict[str, Any]]] = None,
        nickname: str = "",
    ) -> int:
        """Emit a OneBot v11 private message event and return its ``message_id``."""
        user = self._get_or_create_user(user_id, nickname=nickname)

        segments: List[Dict[str, Any]] = []
        if reply_to is not None:
            segments.append({"type": "reply", "data": {"id": str(reply_to)}})
        if text:
            segments.append({"type": "text", "data": {"text": text}})
        if extra_segments:
            segments.extend(extra_segments)

        msg_id = self._next_message_id()
        now = int(time.time())
        event: Dict[str, Any] = {
            "time": now,
            "self_id": self.self_id,
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "message_id": msg_id,
            "real_id": msg_id,
            "user_id": user.user_id,
            "message": segments,
            "raw_message": text,
            "font": 0,
            "sender": user.sender_dict(is_group=False),
        }
        self.message_store[msg_id] = dict(event)
        await self.send_raw_event(event)
        return msg_id

    async def send_poke(
        self,
        user_id: int,
        *,
        group_id: Optional[int] = None,
        target_id: Optional[int] = None,
    ) -> None:
        """Emit a OneBot v11 poke notice event (group or private)."""
        event: Dict[str, Any] = {
            "time": int(time.time()),
            "self_id": self.self_id,
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "user_id": int(user_id),
            "target_id": int(target_id if target_id is not None else self.self_id),
        }
        if group_id is not None:
            event["group_id"] = int(group_id)
        await self.send_raw_event(event)

    # ------------------------------------------------------------------
    # Assertion & waiting helpers
    # ------------------------------------------------------------------
    def clear_outbound(self) -> int:
        """Return a cursor index pointing past all messages captured so far."""
        return len(self.outbound_messages)

    def _matching_since(
        self,
        cursor: int,
        *,
        message_type: Optional[str] = None,
        target_id: Optional[int] = None,
    ) -> List[OutboundMessage]:
        out: List[OutboundMessage] = []
        for msg in self.outbound_messages[cursor:]:
            if message_type and msg.message_type != message_type:
                continue
            if target_id is not None and msg.target_id != int(target_id):
                continue
            out.append(msg)
        return out

    async def wait_replies(
        self,
        *,
        cursor: int = 0,
        message_type: Optional[str] = None,
        target_id: Optional[int] = None,
        timeout: float = 20.0,
        settle_sec: float = 1.5,
        min_count: int = 1,
    ) -> List[OutboundMessage]:
        """Wait for at least ``min_count`` outbound messages, then settle for segmented parts."""
        deadline = time.monotonic() + timeout
        waiter = asyncio.Event()
        self._message_waiters.append(waiter)
        try:
            while True:
                matches = self._matching_since(
                    cursor, message_type=message_type, target_id=target_id
                )
                if len(matches) >= min_count:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return matches
                waiter.clear()
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    return self._matching_since(
                        cursor, message_type=message_type, target_id=target_id
                    )

            # Once first reply arrives, allow a quiet settle window to collect segmented_reply chunks
            if settle_sec > 0:
                last_count = len(
                    self._matching_since(
                        cursor, message_type=message_type, target_id=target_id
                    )
                )
                while True:
                    waiter.clear()
                    try:
                        await asyncio.wait_for(waiter.wait(), timeout=settle_sec)
                    except asyncio.TimeoutError:
                        break
                    new_count = len(
                        self._matching_since(
                            cursor, message_type=message_type, target_id=target_id
                        )
                    )
                    if new_count == last_count:
                        break
                    last_count = new_count

            return self._matching_since(
                cursor, message_type=message_type, target_id=target_id
            )
        finally:
            if waiter in self._message_waiters:
                self._message_waiters.remove(waiter)

    async def expect_no_reply(
        self,
        *,
        cursor: int,
        message_type: Optional[str] = None,
        target_id: Optional[int] = None,
        wait_sec: float = 4.0,
    ) -> Tuple[bool, List[OutboundMessage]]:
        """Wait ``wait_sec`` seconds and verify no matching outbound message arrived."""
        msgs = await self.wait_replies(
            cursor=cursor,
            message_type=message_type,
            target_id=target_id,
            timeout=wait_sec,
            settle_sec=0.0,
            min_count=1,
        )
        return (len(msgs) == 0), msgs
