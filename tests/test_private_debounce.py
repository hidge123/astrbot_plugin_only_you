"""Offline tests for the private-chat burst debounce (and the shared group window).

A private-chat burst is a set of consecutive messages that belong to one turn
("在吗" + "想问你个事" + "明天有空吗"). The reader takes a per-session sequence
number for each decision call and only the newest call may reply after the
quiet window; older calls return ``False`` without touching the model.

Run with: ``python3 -m unittest tests.test_private_debounce -v`` (stdlib only).
"""

import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import (  # noqa: E402
    StubModelHub,
    load_plugin_modules,
    make_plugin_config,
    make_slot,
    make_soul,
    make_user,
)

mods = load_plugin_modules()
SessionBuffer = mods.context_budget.SessionBuffer
AtmosphereReader = mods.atmosphere_reader.AtmosphereReader
BotState = mods.state_machine.BotState
ActionType = mods.state_machine.ActionType


class _PrivateEvent:
    def __init__(self, message_str="在吗", umo="aiocqhttp:FriendMessage:u-1"):
        self.message_str = message_str
        self.unified_msg_origin = umo

    def is_private_chat(self):
        return True

    def get_group_id(self):
        return None


class _GroupEvent(_PrivateEvent):
    def __init__(self, message_str="今天这瓜也太大了", umo="aiocqhttp:GroupMessage:g1"):
        super().__init__(message_str=message_str, umo=umo)

    def is_private_chat(self):
        return False

    def get_group_id(self):
        return "g1"


class PrivateDebounceTestBase(unittest.IsolatedAsyncioTestCase):
    def build(self, **atmosphere_overrides):
        config = make_plugin_config()
        atmosphere = {
            "takeover_group_chat": True,
            "debounce_seconds": 0.05,
            "private_debounce_seconds": 0.05,
            "reply_gate_enabled": False,
        }
        atmosphere.update(atmosphere_overrides)
        config["atmosphere_config"] = atmosphere
        self.config = config
        self.buffer = SessionBuffer(config)
        self.hub = StubModelHub(json_result={"decision": "REPLY", "confidence": 0.9})
        self.reader = AtmosphereReader(self.buffer, self.hub, config)
        self.soul = make_soul("soul-private-debounce")
        self.slot = make_slot(state=BotState.IDLE, action_type=ActionType.IDLE_ROAM)
        self.user = make_user("u-1", "阿一")
        return self.reader

    async def answer(self, event):
        return await self.reader.evaluate_should_reply(
            event=event,
            soul=self.soul,
            user=self.user,
            current_slot=self.slot,
            is_direct_mention=False,
        )

    async def burst(self, events):
        """Start the first decision, let it enter the wait, then start the rest."""
        tasks = [asyncio.create_task(self.answer(events[0]))]
        await asyncio.sleep(0)
        for event in events[1:]:
            tasks.append(asyncio.create_task(self.answer(event)))
        return await asyncio.gather(*tasks)


class TestPrivateBurstDebounce(PrivateDebounceTestBase):
    async def test_burst_is_answered_once_by_the_final_message(self):
        self.build(private_debounce_seconds=0.05)
        results = await self.burst(
            [
                _PrivateEvent("在吗"),
                _PrivateEvent("想问你个事"),
                _PrivateEvent("明天有空吗"),
            ]
        )
        assert results == [False, False, True]

    async def test_single_private_message_still_replies(self):
        self.build(private_debounce_seconds=0.05)
        assert await self.answer(_PrivateEvent("在吗")) is True

    async def test_zero_disables_private_coalescing(self):
        self.build(private_debounce_seconds=0)
        results = await self.burst([_PrivateEvent("在吗"), _PrivateEvent("在吗？")])
        assert results == [True, True]

    async def test_empty_private_text_is_not_delayed(self):
        self.build(private_debounce_seconds=5)
        # No text -> no LLM turn is expected either way; just don't wait 5s.
        loop = asyncio.get_running_loop()
        started = loop.time()
        assert await self.answer(_PrivateEvent("")) is True
        assert loop.time() - started < 0.5

    async def test_private_debounce_is_clamped(self):
        self.build(private_debounce_seconds=99)
        assert self.reader.private_debounce_seconds == 10.0
        self.build(private_debounce_seconds=-3)
        assert self.reader.private_debounce_seconds == 0.0
        self.build(private_debounce_seconds="not-a-number")
        assert self.reader.private_debounce_seconds == 2.0


class TestGroupDebounceStillWorks(PrivateDebounceTestBase):
    async def test_group_burst_is_still_answered_by_the_newest_message(self):
        self.build(debounce_seconds=0.05, private_debounce_seconds=0)
        results = await self.burst(
            [
                _GroupEvent("今天这瓜也太大了"),
                _GroupEvent("你看了吗"),
            ]
        )
        assert results == [False, True]
        assert len(self.hub.calls) == 1, "only the newest group message reaches read-air"


if __name__ == "__main__":
    unittest.main()
