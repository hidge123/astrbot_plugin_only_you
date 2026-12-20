"""Offline tests for the v3.2 Agent function tools (`core/agent_tools.py`).

Covers the plan's acceptance points:
1. per-turn ``ToolSet`` clone / prune never mutates the shared tool set;
2. ``onlyyou_send_sticker`` streaming-immediate vs non-streaming-after-text and the
   one-call-per-turn hard limit;
3. ``onlyyou_recall_memory`` / ``onlyyou_save_memory`` Soul isolation + no T3 write;
4. ``onlyyou_get_schedule`` readable 24h timeline;
5. ``onlyyou_publish_qzone`` relation-tier / daily-cap gates;
6. ``req.contexts`` in-flight tool-call re-entry protection;
7. the config section + `@filter.llm_tool` registrations.
"""

import ast
import base64
import inspect
import os
import re
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import (  # noqa: E402
    DatabaseAsyncTestCase,
    build_fake_plugin,
    load_plugin_modules,
    make_plugin_config,
)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg=="
)
PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")


# ---------------------------------------------------------------------------
# Lightweight AstrBot stand-ins
# ---------------------------------------------------------------------------
class _Tool:
    def __init__(self, name):
        self.name = name


class _ToolSet:
    """ToolSet duck type; optionally exposes ``get_full_tool_set``."""

    def __init__(self, names, with_full=True):
        self.tools = [_Tool(name) for name in names]
        self.full_calls = 0
        self.has_full = with_full

    def get_full_tool_set(self):
        self.full_calls += 1
        return _ToolSet([tool.name for tool in self.tools], with_full=False)

    def remove_tool(self, name):
        self.tools = [tool for tool in self.tools if tool.name != name]

    def names(self):
        return [tool.name for tool in self.tools]

    def __iter__(self):
        return iter(self.tools)


class _Req:
    def __init__(self, tools=None, prompt="hi", system_prompt="SYS", contexts=None):
        self.prompt = prompt
        self.system_prompt = system_prompt
        self.contexts = list(contexts or [])
        self.func_tool = tools


class _Event:
    def __init__(self, umo="webchat:FriendMessage:agent", message_str="hi"):
        self.unified_msg_origin = umo
        self.message_str = message_str
        self.extras = {}
        self.result = None

    def set_extra(self, key, value):
        self.extras[key] = value

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def get_result(self):
        return self.result


class _Result:
    def __init__(self, chain):
        self.chain = list(chain)


class _User:
    def __init__(self, tier=3, uid="u_agent"):
        self.tier = tier
        self.global_uid = uid
        self.display_name = "测试用户"


class _Bridge:
    def __init__(self, streaming=False):
        self.streaming = streaming
        self.sent = []

    def is_streaming_enabled(self, umo=None):
        return self.streaming

    async def send_image_message(self, umo, path, from_file=False):
        self.sent.append({"umo": umo, "path": path, "from_file": from_file})
        return True


def _slot(action_type, title="测试活动"):
    return SimpleNamespace(action_type=action_type, title=title, slot_key="block_0")


class AgentToolTestBase(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.mods = load_plugin_modules()
        self.config = make_plugin_config(
            stickers_config={
                "sticker_send_enabled": True,
                "sticker_trigger_mode": "tool_call",
                "sticker_send_probability": 100,
                "sticker_cooldown_seconds": 0,
                "sticker_allow_in_busy": False,
                "sticker_recent_avoid_count": 0,
                "sticker_inject_max_items": 24,
                "sticker_max_file_mb": 5,
            },
            agent_tools_config={
                "agent_tools_enabled": True,
                "tool_send_sticker_enabled": True,
                "tool_recall_memory_enabled": True,
                "tool_save_memory_enabled": True,
                "tool_get_schedule_enabled": True,
                "tool_publish_qzone_enabled": True,
                "sticker_tool_send_timing": "after_text",
                "tool_publish_qzone_min_tier": 2,
            },
            qzone_config={
                "qzone_post_cooldown_minutes": 0,
                "qzone_post_daily_max": 2,
            },
        )
        self.plugin, _api = await build_fake_plugin(
            self.db, self.tmpdir, config=self.config
        )
        self.toolkit = self.mods.agent_tools.AgentToolKit(self.plugin)
        self.soul = await self.plugin.soul_manager.resolve_soul(
            umo="", allow_llm_seed=False
        )
        self.soul.settings = dict(self.soul.settings or {})
        self.soul.settings["qzone_enabled"] = True
        self.soul.settings["stickers_enabled"] = True
        self.bridge = _Bridge()
        self.plugin.platform_bridge = self.bridge

    async def prepare(self, event, slot, user=None, req=None):
        user = user or _User()
        req = req or _Req(_ToolSet(self.mods.agent_tools.AGENT_TOOL_NAMES))
        result = await self.toolkit.prepare_request_tools(
            event=event,
            req=req,
            soul=self.soul,
            user=user,
            current_slot=slot,
            umo=event.unified_msg_origin,
        )
        return result, req, user

    async def create_sticker(self, emotion="开心", meaning="开怀大笑"):
        return await self.plugin.sticker_manager.create_sticker(
            self.soul.soul_id,
            data_url=PNG_DATA_URL,
            emotion=emotion,
            meaning=meaning,
            tags=[emotion],
            generate_embedding=False,
        )


# =============================================================================
# 1. ToolSet clone / prune
# =============================================================================
class TestToolSetPrune(unittest.TestCase):
    def test_clone_prefers_get_full_tool_set(self):
        at = load_plugin_modules().agent_tools
        original = _ToolSet(["onlyyou_send_sticker", "other_tool"])
        cloned = at.clone_tool_set(original)
        assert cloned is not original
        assert cloned.names() == original.names()
        assert original.full_calls == 1

    def test_clone_copies_tools_container_without_get_full(self):
        at = load_plugin_modules().agent_tools
        original = _ToolSet(["onlyyou_send_sticker", "other_tool"], with_full=False)
        cloned = at.clone_tool_set(original)
        assert cloned is not original
        assert cloned.tools is not original.tools
        cloned.remove_tool("onlyyou_send_sticker")
        assert "onlyyou_send_sticker" in original.names()

    def test_prune_only_touches_onlyyou_tools_and_never_mutates_shared(self):
        at = load_plugin_modules().agent_tools
        original = _ToolSet(
            [
                "onlyyou_send_sticker",
                "onlyyou_publish_qzone",
                "astrbot_web_search",
                "transfer_to_reviewer",
            ]
        )
        req = _Req(original)
        info = at.prune_request_tools(
            req,
            ["onlyyou_send_sticker", "onlyyou_publish_qzone", "astrbot_web_search"],
        )
        assert req.func_tool is not original
        assert info["removed"] == [
            "onlyyou_send_sticker",
            "onlyyou_publish_qzone",
        ]
        assert req.func_tool.names() == ["astrbot_web_search", "transfer_to_reviewer"]
        assert original.names() == [
            "onlyyou_send_sticker",
            "onlyyou_publish_qzone",
            "astrbot_web_search",
            "transfer_to_reviewer",
        ]

    def test_no_tool_set_is_a_safe_noop(self):
        at = load_plugin_modules().agent_tools
        req = _Req(None)
        info = at.prune_request_tools(req, ["onlyyou_send_sticker"])
        assert info["removed"] == []
        assert req.func_tool is None


# =============================================================================
# 2. prepare_request_tools: dynamic availability
# =============================================================================
class TestPrepareRequestTools(AgentToolTestBase):
    async def test_dynamic_prune_and_sticker_catalogue(self):
        await self.create_sticker()
        event = _Event()
        event.set_extra("enable_streaming", False)
        result, req, _user = await self.prepare(
            event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM)
        )
        assert result["available"]["onlyyou_send_sticker"] is True
        assert result["available"]["onlyyou_publish_qzone"] is True
        assert "onlyyou_send_sticker" in [tool.name for tool in req.func_tool.tools]
        assert "onlyyou_recall_memory" in [tool.name for tool in req.func_tool.tools]
        assert "onlyyou_get_schedule" in [tool.name for tool in req.func_tool.tools]
        # The sticker tool catalogue is the only sticker prompt in tool mode.
        assert "onlyyou_send_sticker" in req.system_prompt
        assert "回复末尾附带" not in req.system_prompt

    async def test_no_sticker_library_hides_sticker_tool(self):
        event = _Event()
        result, req, _user = await self.prepare(
            event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM)
        )
        assert result["available"]["onlyyou_send_sticker"] is False
        assert "onlyyou_send_sticker" not in [
            tool.name for tool in req.func_tool.tools
        ]

    async def test_busy_block_hides_sticker_tool(self):
        await self.create_sticker()
        event = _Event()
        result, req, _user = await self.prepare(
            event, _slot(self.mods.state_machine.ActionType.BUSY_TASK)
        )
        assert result["available"]["onlyyou_send_sticker"] is False
        assert "onlyyou_send_sticker" not in [
            tool.name for tool in req.func_tool.tools
        ]

    async def test_master_switch_disables_every_tool(self):
        await self.plugin.config_manager.save(
            {"agent_tools": {"agent_tools_enabled": False}}
        )
        event = _Event()
        result, req, _user = await self.prepare(
            event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM)
        )
        assert all(value is False for value in result["available"].values())
        assert all(
            name not in [tool.name for tool in req.func_tool.tools]
            for name in self.mods.agent_tools.AGENT_TOOL_NAMES
        )

    async def test_memory_switch_hides_memory_tools(self):
        await self.plugin.config_manager.save(
            {"memory": {"enable_tiered_memory": False}}
        )
        self.plugin.memory_manager.plugin_config = self.plugin.config
        event = _Event()
        result, req, _user = await self.prepare(
            event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM)
        )
        assert result["available"]["onlyyou_recall_memory"] is False
        assert result["available"]["onlyyou_save_memory"] is False
        remaining = [tool.name for tool in req.func_tool.tools]
        assert "onlyyou_recall_memory" not in remaining
        assert "onlyyou_save_memory" not in remaining

    async def test_builtin_send_switch_hides_sticker_tool_only(self):
        await self.create_sticker()
        await self.plugin.config_manager.save(
            {"stickers": {"sticker_send_enabled": False}}
        )
        self.plugin.sticker_manager.plugin_config = self.plugin.config
        event = _Event()
        result, req, _user = await self.prepare(
            event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM)
        )
        assert result["available"]["onlyyou_send_sticker"] is False
        assert result["sticker_block"] is False
        remaining = [tool.name for tool in req.func_tool.tools]
        assert "onlyyou_send_sticker" not in remaining
        assert "onlyyou_send_sticker" not in req.system_prompt
        assert "onlyyou_recall_memory" in remaining
        assert "onlyyou_get_schedule" in remaining

    async def test_external_meme_manager_tools_survive_pruning(self):
        await self.create_sticker()
        await self.plugin.config_manager.save(
            {"stickers": {"sticker_send_enabled": False}}
        )
        self.plugin.sticker_manager.plugin_config = self.plugin.config
        event = _Event()
        external = ["send_meme", "search_memes", "preview_memes"]
        req = _Req(
            _ToolSet(list(self.mods.agent_tools.AGENT_TOOL_NAMES) + external)
        )
        result, req, _user = await self.prepare(
            event,
            _slot(self.mods.state_machine.ActionType.IDLE_ROAM),
            req=req,
        )
        remaining = [tool.name for tool in req.func_tool.tools]
        assert "onlyyou_send_sticker" not in remaining
        for name in external:
            assert name in remaining, name

    async def test_inline_sticker_mode_hides_sticker_tool(self):
        await self.create_sticker()
        await self.plugin.config_manager.save(
            {"stickers": {"sticker_trigger_mode": "inline_tag"}}
        )
        self.plugin.sticker_manager.plugin_config = self.plugin.config
        event = _Event()
        result, req, _user = await self.prepare(
            event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM)
        )
        assert result["available"]["onlyyou_send_sticker"] is False
        assert "onlyyou_send_sticker" not in [
            tool.name for tool in req.func_tool.tools
        ]

    async def test_qzone_tool_respects_relation_tier(self):
        event = _Event()
        result, req, _user = await self.prepare(
            event,
            _slot(self.mods.state_machine.ActionType.IDLE_ROAM),
            user=_User(tier=1),
        )
        assert result["available"]["onlyyou_publish_qzone"] is False
        assert "onlyyou_publish_qzone" not in [
            tool.name for tool in req.func_tool.tools
        ]


# =============================================================================
# 3. onlyyou_send_sticker
# =============================================================================
class TestSendStickerTool(AgentToolTestBase):
    async def test_streaming_turn_sends_immediately(self):
        await self.create_sticker(emotion="无语", meaning="翻白眼")
        event = _Event()
        event.set_extra("enable_streaming", True)
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.SURF))
        text = await self.toolkit.send_sticker(event, "无语")
        assert "已经发" in text
        assert len(self.bridge.sent) == 1
        assert self.bridge.sent[0]["from_file"] is True
        row = await self.db.fetchone(
            "SELECT use_count FROM stickers WHERE soul_id = ?", (self.soul.soul_id,)
        )
        assert row["use_count"] == 1
        # The readable trace is written into the sliding window.
        window = self.plugin.session_buffer.get_window_contents(
            event.unified_msg_origin
        )
        assert any("表情包" in item for item in window)

    async def test_non_streaming_after_text_is_attached_to_reply(self):
        await self.create_sticker(emotion="开心", meaning="开怀大笑")
        event = _Event()
        event.set_extra("enable_streaming", False)
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.SURF))
        text = await self.toolkit.send_sticker(event, "开心")
        assert "文字之后" in text
        assert self.bridge.sent == []
        event.result = _Result([self.mods.platform_bridge.Plain("好耶")])
        attached = await self.toolkit.decorate_pending_sticker(event)
        assert attached is True
        assert len(event.result.chain) == 2
        assert event.result.chain[1].__class__.__name__ == "Image"
        # A second decoration pass is a no-op (extras cleared).
        assert await self.toolkit.decorate_pending_sticker(event) is False
        assert len(event.result.chain) == 2

    async def test_immediate_timing_on_non_streaming_turn(self):
        await self.create_sticker(emotion="贴贴", meaning="贴贴")
        await self.plugin.config_manager.save(
            {"agent_tools": {"sticker_tool_send_timing": "immediate"}}
        )
        event = _Event()
        event.set_extra("enable_streaming", False)
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.SURF))
        text = await self.toolkit.send_sticker(event, "贴贴")
        assert "已经发" in text
        assert len(self.bridge.sent) == 1

    async def test_single_call_per_turn(self):
        await self.create_sticker(emotion="开心", meaning="开心")
        event = _Event()
        event.set_extra("enable_streaming", True)
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.SURF))
        await self.toolkit.send_sticker(event, "开心")
        second = await self.toolkit.send_sticker(event, "开心")
        assert "不要再发" in second
        assert len(self.bridge.sent) == 1

    async def test_builtin_send_switch_off_rejects_tool_call(self):
        await self.create_sticker()
        await self.plugin.config_manager.save(
            {"stickers": {"sticker_send_enabled": False}}
        )
        self.plugin.sticker_manager.plugin_config = self.plugin.config
        event = _Event()
        event.set_extra("enable_streaming", True)
        await self.prepare(
            event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM)
        )
        text = await self.toolkit.send_sticker(event, "开心")
        assert "不可用" in text
        assert self.bridge.sent == []

    async def test_no_match_does_not_raise(self):
        await self.create_sticker(emotion="开心", meaning="开心")
        event = _Event()
        event.set_extra("enable_streaming", True)
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.SURF))
        text = await self.toolkit.send_sticker(event, "火星情绪xyz")
        assert "没有发送" in text or "没找到" in text
        assert self.bridge.sent == []


# =============================================================================
# 4. onlyyou_recall_memory / onlyyou_save_memory
# =============================================================================
class TestMemoryTools(AgentToolTestBase):
    async def test_save_in_group_writes_group_visibility_and_source(self):
        event = _Event(umo="webchat:GroupMessage:g1")
        await self.prepare(
            event,
            _slot(self.mods.state_machine.ActionType.IDLE_ROAM),
            user=_User(tier=2, uid="u_group"),
        )
        await self.toolkit.save_memory(
            event, "群里约定周六一起开黑", "episode", "开黑", 6
        )
        row = await self.db.fetchone(
            "SELECT visibility, source_umo, user_id FROM memories WHERE soul_id = ?",
            (self.soul.soul_id,),
        )
        assert row["visibility"] == "group"
        assert row["source_umo"] == "webchat:GroupMessage:g1"
        assert row["user_id"] == "u_group"

    async def test_recall_in_group_excludes_private_memory(self):
        event = _Event(umo="webchat:GroupMessage:g1")
        await self.prepare(
            event,
            _slot(self.mods.state_machine.ActionType.IDLE_ROAM),
            user=_User(tier=3, uid="u_group"),
        )
        await self.plugin.memory_manager.add_memory(
            soul_id=self.soul.soul_id,
            content="我的私聊专属秘密",
            keywords="秘密",
            importance=6,
            memory_tier=2,
            user_id="u_group",
            visibility="private",
            source_umo="webchat:FriendMessage:u_group",
        )
        await self.plugin.memory_manager.add_memory(
            soul_id=self.soul.soul_id,
            content="群里聊到的周末聚会",
            keywords="周末,聚会",
            importance=6,
            memory_tier=2,
            user_id="u_group",
            visibility="group",
            source_umo="webchat:GroupMessage:g1",
        )
        await self.plugin.memory_manager.add_memory(
            soul_id=self.soul.soul_id,
            content="角色自己的公开日常",
            keywords="日常",
            importance=6,
            memory_tier=2,
            visibility="public_safe",
        )
        recalled = await self.toolkit.recall_memory(event, "周末 秘密 日常")
        assert "周末聚会" in recalled
        assert "公开日常" in recalled
        assert "私聊专属秘密" not in recalled

    async def test_save_forces_tier2_and_clamps_importance(self):
        event = _Event()
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM))
        text = await self.toolkit.save_memory(
            event,
            "阿泽最爱吃火锅，尤其重庆老火锅",
            "profile",
            "火锅,阿泽",
            10,
        )
        assert "记住了" in text
        row = await self.db.fetchone(
            "SELECT memory_tier, importance, user_id, content FROM memories "
            "WHERE soul_id = ?",
            (self.soul.soul_id,),
        )
        assert row["memory_tier"] == 2
        assert row["importance"] == 8
        assert row["user_id"] == "u_agent"
        assert "火锅" in row["content"]

    async def test_save_max_two_per_turn(self):
        event = _Event()
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM))
        await self.toolkit.save_memory(event, "第一条：喜欢喝冰美式", "profile")
        await self.toolkit.save_memory(event, "第二条：周末常去爬山", "profile")
        third = await self.toolkit.save_memory(event, "第三条：不该被记住", "profile")
        assert "不要再写" in third
        rows = await self.db.fetchall(
            "SELECT content FROM memories WHERE soul_id = ?", (self.soul.soul_id,)
        )
        assert len(rows) == 2

    async def test_recall_returns_top_memories_with_time_anchor(self):
        event = _Event()
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM))
        await self.toolkit.save_memory(
            event, "阿泽最爱吃火锅，尤其重庆老火锅", "profile", "火锅,阿泽", 7
        )
        text = await self.toolkit.recall_memory(event, "火锅")
        assert "火锅" in text
        assert "形成于" in text

    async def test_recall_is_soul_scoped(self):
        await self.plugin.memory_manager.add_memory(
            soul_id=self.soul.soul_id,
            content="这个角色记得的火锅店",
            keywords="火锅",
            importance=6,
            memory_tier=2,
        )
        await self.plugin.memory_manager.add_memory(
            soul_id="another_soul",
            content="另一个角色的秘密火锅",
            keywords="火锅",
            importance=6,
            memory_tier=2,
        )
        result = await self.plugin.context_budget.recall_for_tool(
            self.soul,
            _User(tier=3),
            "火锅",
            only_current_user=False,
            umo="",
        )
        assert not any("另一个角色" in line for line in result["lines"])


# =============================================================================
# 5. onlyyou_get_schedule
# =============================================================================
class TestGetScheduleTool(AgentToolTestBase):
    async def test_timeline_marks_current_and_action_labels(self):
        event = _Event()
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM))
        text = await self.toolkit.get_schedule(event)
        assert "24h 日程" in text
        assert "【当前正在进行" in text
        assert "进度" in text
        assert any(label in text for label in ("睡觉", "冲浪", "空闲闲逛", "繁忙主业"))
        assert re.search(r"\d{2}:\d{2}-\d{2}:\d{2}", text)

    async def test_include_completed_false_hides_results(self):
        event = _Event()
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM))
        text = await self.toolkit.get_schedule(event, False)
        assert "成果：" not in text


# =============================================================================
# 6. onlyyou_publish_qzone
# =============================================================================
class TestPublishQzoneTool(AgentToolTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.published = []
        pipeline = self.plugin.qzone_pipeline

        async def _gate(soul_id, now=None):
            return True, "", {}

        async def _publish(soul, content, source_type="MANUAL", force=True, **kwargs):
            self.published.append(
                {"content": content, "source_type": source_type, "force": force}
            )
            return {"ok": True, "tid": "tid_1", "via": "cookie"}

        pipeline.is_enabled = lambda soul: True
        pipeline.publish_gate = _gate
        pipeline.publish_post = _publish

    async def test_default_min_tier_is_admin_only(self):
        """未显式配置 min_tier 时默认 3：L2 被拦、L3（管理员级）可用。"""
        self.plugin.config_manager = None
        self.plugin.config = {
            "agent_tools_config": {"tool_publish_qzone_enabled": True}
        }
        content = "今天天气很好，想出门走走，看看街边慢慢变黄的树叶"
        l2_event = _Event()
        await self.prepare(
            l2_event,
            _slot(self.mods.state_machine.ActionType.IDLE_ROAM),
            user=_User(tier=2),
        )
        blocked = await self.toolkit.publish_qzone(l2_event, content)
        assert "关系还不够熟" in blocked
        assert self.published == []
        l3_event = _Event()
        await self.prepare(
            l3_event,
            _slot(self.mods.state_machine.ActionType.IDLE_ROAM),
            user=_User(tier=3),
        )
        allowed = await self.toolkit.publish_qzone(l3_event, content)
        assert "已经发到" in allowed
        assert len(self.published) == 1

    async def test_l1_user_is_blocked(self):
        event = _Event()
        await self.prepare(
            event,
            _slot(self.mods.state_machine.ActionType.IDLE_ROAM),
            user=_User(tier=1),
        )
        text = await self.toolkit.publish_qzone(
            event, "今天天气很好，想出门走走，看看街边慢慢变黄的树叶"
        )
        assert "关系还不够熟" in text
        assert self.published == []

    async def test_l3_idle_user_publishes_with_agent_tool_source(self):
        event = _Event()
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM))
        text = await self.toolkit.publish_qzone(
            event, "今天天气很好，想出门走走，看看街边慢慢变黄的树叶"
        )
        assert "已经发到" in text
        assert len(self.published) == 1
        assert self.published[0]["source_type"] == "AGENT_TOOL"

    async def test_daily_cap_gate_blocks_publish(self):
        async def _denied(soul_id, now=None):
            return False, "今日发说说已达上限（2/2）", {}

        self.plugin.qzone_pipeline.publish_gate = _denied
        event = _Event()
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM))
        text = await self.toolkit.publish_qzone(
            event, "今天天气很好，想出门走走，看看街边慢慢变黄的树叶"
        )
        assert "上限" in text
        assert self.published == []

    async def test_non_idle_state_blocks_publish(self):
        event = _Event()
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.BUSY_TASK))
        text = await self.toolkit.publish_qzone(
            event, "今天天气很好，想出门走走，看看街边慢慢变黄的树叶"
        )
        assert "不在空闲状态" in text
        assert self.published == []

    async def test_content_length_is_validated(self):
        event = _Event()
        await self.prepare(event, _slot(self.mods.state_machine.ActionType.IDLE_ROAM))
        too_short = await self.toolkit.publish_qzone(event, "好")
        assert "太短" in too_short
        too_long = await self.toolkit.publish_qzone(event, "啊" * 121)
        assert "太长" in too_long
        assert self.published == []


# =============================================================================
# 7. Context re-entry protection
# =============================================================================
class TestToolReentryGuard(unittest.IsolatedAsyncioTestCase):
    def _budget(self):
        mods = load_plugin_modules()
        return mods.context_budget.ContextBudgetManager(
            memory_manager=SimpleNamespace(enabled=True),
            session_buffer=mods.context_budget.SessionBuffer({}),
            plugin_config={},
        )

    def test_detects_tool_roles_and_tool_calls(self):
        cb = load_plugin_modules().context_budget
        assert cb.contains_inflight_tool_context([{"role": "tool", "content": "x"}])
        assert cb.contains_inflight_tool_context(
            [{"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}]
        )
        assert not cb.contains_inflight_tool_context(
            [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
        )
        assert not cb.contains_inflight_tool_context("not-a-list")

    async def test_apply_budget_keeps_inflight_contexts(self):
        cb = load_plugin_modules().context_budget
        event = _Event()
        contexts = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "content": "tool result"},
        ]
        req = _Req(contexts=list(contexts))
        result = await self._budget().apply_context_and_memory_budget(
            event=event,
            req=req,
            soul=None,
            user=None,
            run=None,
            current_slot=None,
        )
        assert result["skipped"] == "tool_reentry"
        assert req.contexts == contexts
        assert req.system_prompt == "SYS"


# =============================================================================
# 8. Config + @filter.llm_tool registration
# =============================================================================
class TestAgentToolConfigAndRegistration(unittest.TestCase):
    def test_agent_tools_section_defaults(self):
        cm = load_plugin_modules().config_manager
        section = cm.SECTION_MAP.get("agent_tools")
        assert section is not None
        assert section.storage_group == "agent_tools_config"
        fields = section.field_map()
        assert fields["agent_tools_enabled"].default is True
        assert fields["tool_send_sticker_enabled"].default is True
        assert fields["tool_recall_memory_enabled"].default is True
        assert fields["tool_save_memory_enabled"].default is True
        assert fields["tool_get_schedule_enabled"].default is True
        assert fields["tool_publish_qzone_enabled"].default is False
        assert fields["sticker_tool_send_timing"].default == "after_text"
        assert fields["tool_publish_qzone_min_tier"].default == 3
        sticker_mode = cm.SECTION_MAP["stickers"].field_map()["sticker_trigger_mode"]
        assert sticker_mode.default == "tool_call"
        assert [option["value"] for option in sticker_mode.options][0] == "tool_call"

    def test_five_llm_tools_are_registered_with_args_docstrings(self):
        import OnlyYou.main as main_module

        expected = set(load_plugin_modules().agent_tools.AGENT_TOOL_NAMES)
        registered = {}
        for name, member in inspect.getmembers(main_module.OnlyYouPlugin):
            if not inspect.isfunction(member):
                continue
            doc = member.__doc__ or ""
            if "Args:" not in doc:
                continue
            # Offline decorator is a no-op; detect the registration by the
            # function-name convention used in main.py.
            if not name.startswith("agent_tool_"):
                continue
            registered[doc.split("\n")[0]] = name
        assert len(registered) == 5
        source = inspect.getsource(main_module.OnlyYouPlugin)
        for tool_name in expected:
            assert f'@filter.llm_tool(name="{tool_name}")' in source

    def test_hook_order_contains_toolkit_calls(self):
        import OnlyYou.main as main_module

        request_hook = inspect.getsource(
            main_module.OnlyYouPlugin.on_llm_request_hook
        )
        assert "prepare_request_tools" in request_hook
        decorating = inspect.getsource(
            main_module.OnlyYouPlugin.on_decorating_result_hook
        )
        assert "decorate_pending_sticker" in decorating
        # The after_text image must attach before the TTS pass.
        assert decorating.index("decorate_pending_sticker") < decorating.index(
            "_hub_tts_config"
        )


if __name__ == "__main__":
    unittest.main()
