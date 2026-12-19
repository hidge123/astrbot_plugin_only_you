"""v3.4 proactive Route-then-Write / busy-boundary regression tests."""

import inspect
import os
import sys
import time
import unittest
from types import MethodType, SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import (  # noqa: E402
    DatabaseAsyncTestCase,
    build_fake_plugin,
    load_plugin_modules,
    make_plugin_config,
    make_run,
    make_slot,
    make_soul,
)
from OnlyYou.main import OnlyYouPlugin  # noqa: E402

mods = load_plugin_modules()
ActionType = mods.state_machine.ActionType
BotState = mods.state_machine.BotState
UserTier = mods.state_machine.UserTier


def bind_methods(fake, names):
    for name in names:
        raw = inspect.getattr_static(OnlyYouPlugin, name)
        if isinstance(raw, staticmethod):
            setattr(fake, name, raw.__func__)
        else:
            setattr(fake, name, MethodType(raw, fake))
    return fake


class _Hub:
    def __init__(self, messages=None):
        self.messages = list(messages or ["主动来一句"])
        self.calls = []

    async def call_llm_json(self, prompt="", role="main", umo=None, default=None, **kwargs):
        self.calls.append({"prompt": prompt, "role": role, "umo": umo})
        if isinstance(self.messages[0], dict):
            return self.messages.pop(0)
        return {"message": self.messages.pop(0)}


class _Bridge:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def apply_reply_decision(self, event, should_reply=False):
        pass

    async def send_proactive_message(
        self,
        umo,
        text,
        session_buffer=None,
        soul_name="Bot",
        audio_path=None,
        on_overflow_callback=None,
        **kwargs,
    ):
        if not self.ok:
            return False
        self.sent.append((umo, text))
        return True


_METHODS = (
    "_run_idle_roam_action",
    "_idle_roam_cooldown_seconds",
    "_idle_roam_trigger_probability",
    "_idle_roam_daily_max",
    "_idle_roam_persona_ratio",
    "_idle_roam_day_key",
    "_idle_roam_daily_count",
    "_record_idle_roam_sent",
    "_anti_repeat_block",
    "_unused_busy_results",
    "_sample_muse_memory",
    "_roguelite_setting",
    "_group_lurk_cooldown_seconds",
    "_private_catchup_cooldown_seconds",
    "_unread_private_reply_enabled",
    "_pick_group_unread_candidate",
    "_decide_group_unread_reply",
    "_resolve_idle_roam_target",
    "_extract_idle_roam_message",
    "_umo_is_group",
    "_uid_for_private_umo",
    "_group_proactive_enabled",
    "_user_proactive_enabled",
    "_proactive_target_allowed",
    "_maybe_synthesize_proactive",
    "_render_soul_summary",
    "_surf_share_cfg",
    "_cfg_bool_value",
    "_topic_terms",
    "_pick_surf_share_target",
    "_latest_l3_umo",
    "_latest_allowed_l3_umo",
    "settle_busy_block",
)


class ProactiveBoundaryBase(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = make_plugin_config(
            roguelite_schedule_config={
                "idle_roam_cooldown_minutes": 0,
                "idle_roam_trigger_probability": 100,
                "idle_roam_persona_topic_ratio": 100,
                "idle_roam_daily_max_count": 0,
                "proactive_target_cooldown_minutes": 0,
                "proactive_target_daily_max": 0,
            },
            surfing_config={"surf_share_allow_groups": True},
        )
        self.plugin, _api = await build_fake_plugin(
            self.db, self.tmpdir, config=self.config
        )
        self.soul = make_soul("soul-scene", settings={"surfing_enabled": True})
        await self.plugin.soul_manager.save_soul(self.soul)
        self.soul = await self.plugin.soul_manager.get_soul_by_id("soul-scene")
        self.plugin.model_hub = _Hub()
        self.plugin.platform_bridge = _Bridge()
        self.plugin._known_l3_umos = {}
        self.plugin._known_group_umos = set()
        self.plugin._last_idle_roam_ts = {}
        self.plugin._last_group_lurk_ts = {}
        self.plugin._last_private_catchup_ts = {}
        self.plugin._recent_proactive_messages = {}
        self.plugin._idle_roam_daily_counts = {}
        self.plugin._mused_busy_keys = {}
        self.plugin._mused_memory_ids = {}
        self.plugin._proactive_target_last_ts = {}
        self.plugin._proactive_target_daily_counts = {}
        bind_methods(self.plugin, _METHODS)
        self.run = make_run("soul-scene")
        self.slot = make_slot(
            state=BotState.IDLE,
            action_type=ActionType.IDLE_ROAM,
            title="发呆",
        )

    async def add_private_target(self, name, native_uid, tier=UserTier.L2_IMPORTANT):
        umo = f"qq:FriendMessage:{native_uid}"
        profile = await self.plugin.user_relation.get_or_create_user(
            native_uid,
            name,
            soul_id="soul-scene",
            platform_id="qq",
        )
        await self.plugin.user_relation.update_user_details(
            profile.global_uid, tier=int(tier.value), soul_id="soul-scene"
        )
        profile = await self.plugin.user_relation.get_user(
            profile.global_uid, soul_id="soul-scene"
        )
        self.plugin.session_buffer.record_user_message(umo, profile, "在吗")
        return umo, profile


class TestRouteThenWriteRotation(ProactiveBoundaryBase):
    async def test_lru_rotation_between_private_targets(self):
        umo1, _p1 = await self.add_private_target("甲", "1001")
        umo2, _p2 = await self.add_private_target("乙", "1002")
        now = time.time()
        self.plugin._proactive_target_last_ts = {
            "soul-scene": {umo1: now - 100, umo2: now - 500}
        }
        self.plugin.model_hub.messages = ["先去陪乙", "再陪甲"]
        assert await self.plugin._run_idle_roam_action(
            self.soul, self.run, self.slot
        ) is True
        assert self.plugin.platform_bridge.sent[0][0] == umo2
        assert await self.plugin._run_idle_roam_action(
            self.soul, self.run, self.slot
        ) is True
        assert [item[0] for item in self.plugin.platform_bridge.sent] == [
            umo2,
            umo1,
        ]
        # Both sends record their per-target bookkeeping.
        last = self.plugin._proactive_target_last_ts["soul-scene"]
        assert last[umo1] > now and last[umo2] > now
        assert self.plugin._proactive_target_daily_counts["soul-scene"][umo1][
            "count"
        ] == 1

    async def test_no_eligible_target_warns_and_never_calls_model(self):
        with mock.patch("OnlyYou.main.logger.warning") as warning:
            sent = await self.plugin._run_idle_roam_action(
                self.soul, self.run, self.slot
            )
        assert sent is False
        assert self.plugin.model_hub.calls == []
        assert any(
            "no eligible proactive target" in str(call.args[0])
            for call in warning.call_args_list
        )

    async def test_per_target_cooldown_and_daily_cap_filter_pool(self):
        umo, _p = await self.add_private_target("甲", "1001")
        now = time.time()
        await self.plugin.config_manager.save(
            {"section": "proactive", "values": {"proactive_target_cooldown_minutes": 180}}
        )
        self.plugin._proactive_target_last_ts = {"soul-scene": {umo: now - 60}}
        with mock.patch("OnlyYou.main.logger.warning") as warning:
            assert await self.plugin._run_idle_roam_action(
                self.soul, self.run, self.slot
            ) is False
        assert self.plugin.model_hub.calls == []
        assert any("no eligible proactive target" in str(c.args[0]) for c in warning.call_args_list)

        # Cooldown passes, but daily cap for the target is exhausted.
        await self.plugin.config_manager.save(
            {
                "section": "proactive",
                "values": {
                    "proactive_target_cooldown_minutes": 0,
                    "proactive_target_daily_max": 1,
                },
            }
        )
        self.plugin._proactive_target_daily_counts = {
            "soul-scene": {
                umo: {
                    "date": time.strftime("%Y-%m-%d", time.localtime(now)),
                    "count": 1,
                }
            }
        }
        assert await self.plugin._run_idle_roam_action(
            self.soul, self.run, self.slot
        ) is False
        assert self.plugin.model_hub.calls == []

    async def test_memory_muse_empty_for_selected_target_skips_no_persona_fallback(self):
        umo, uid = await self.add_private_target("甲", "1001")
        # A private memory owned by someone else must not be sampled for this target.
        await self.plugin.memory_manager.add_memory(
            soul_id="soul-scene",
            content="别人的私聊秘密",
            keywords="秘密",
            importance=6,
            memory_tier=2,
            user_id="qq:9999",
            visibility="private",
            source_umo="qq:FriendMessage:9999",
        )
        await self.plugin.config_manager.save(
            {"section": "proactive", "values": {"idle_roam_persona_topic_ratio": 0}}
        )
        with mock.patch("OnlyYou.main.logger.warning") as warning:
            sent = await self.plugin._run_idle_roam_action(
                self.soul, self.run, self.slot
            )
        assert sent is False
        assert self.plugin.model_hub.calls == []
        assert any(
            "no compliant target-visible memory" in str(c.args[0])
            for c in warning.call_args_list
        )

    async def test_muse_prompt_only_contains_target_visible_memory(self):
        umo, profile = await self.add_private_target("甲", "1001")
        await self.plugin.memory_manager.add_memory(
            soul_id="soul-scene",
            content="甲的私聊爱好是收集手办",
            keywords="手办",
            importance=6,
            memory_tier=2,
            user_id=profile.global_uid,
            visibility="private",
            source_umo=umo,
        )
        await self.plugin.memory_manager.add_memory(
            soul_id="soul-scene",
            content="乙的私聊秘密是怕黑",
            keywords="怕黑",
            importance=6,
            memory_tier=2,
            user_id="qq:1002",
            visibility="private",
            source_umo="qq:FriendMessage:1002",
        )
        await self.plugin.config_manager.save(
            {"section": "proactive", "values": {"idle_roam_persona_topic_ratio": 0}}
        )
        self.plugin.model_hub.messages = ["想起你的手办了"]
        assert await self.plugin._run_idle_roam_action(
            self.soul, self.run, self.slot
        ) is True
        prompt = self.plugin.model_hub.calls[0]["prompt"]
        assert "收集手办" in prompt
        assert "怕黑" not in prompt
        assert "MEMORY_MUSE" in prompt

    async def test_group_target_visible_memory_never_includes_private(self):
        await self.plugin.user_relation.touch_group(
            "qq:GroupMessage:g1",
            group_id="g1",
            platform_id="qq",
            display_name="测试群",
            bound_soul_id="soul-scene",
        )
        self.plugin._known_group_umos = {"qq:GroupMessage:g1"}
        await self.plugin.memory_manager.add_memory(
            soul_id="soul-scene",
            content="群里约定周六开黑",
            keywords="开黑",
            importance=6,
            memory_tier=2,
            user_id="qq:1001",
            visibility="group",
            source_umo="qq:GroupMessage:g1",
        )
        await self.plugin.memory_manager.add_memory(
            soul_id="soul-scene",
            content="私聊里不能说的秘密",
            keywords="秘密",
            importance=6,
            memory_tier=2,
            user_id="qq:1001",
            visibility="private",
            source_umo="qq:FriendMessage:1001",
        )
        await self.plugin.config_manager.save(
            {"section": "proactive", "values": {"idle_roam_persona_topic_ratio": 0}}
        )
        self.plugin.model_hub.messages = ["周六一起开黑吗"]
        assert await self.plugin._run_idle_roam_action(
            self.soul, self.run, self.slot
        ) is True
        assert self.plugin.platform_bridge.sent[0][0] == "qq:GroupMessage:g1"
        prompt = self.plugin.model_hub.calls[0]["prompt"]
        assert "周六开黑" in prompt
        assert "私聊里不能说的秘密" not in prompt
        assert "当前场合：多人公开群聊" in prompt


class TestSurfTargetRotation(ProactiveBoundaryBase):
    async def test_group_participates_in_lru_and_beats_newer_l3(self):
        umo_l3, _p = await self.add_private_target(
            "核心", "2001", tier=UserTier.L3_CORE
        )
        self.plugin._known_l3_umos = {"qq:2001": umo_l3}
        await self.plugin.user_relation.touch_group(
            "qq:GroupMessage:g1",
            group_id="g1",
            platform_id="qq",
            display_name="猫猫群",
            bound_soul_id="soul-scene",
        )
        self.plugin._known_group_umos = {"qq:GroupMessage:g1"}
        now = time.time()
        self.plugin._proactive_target_last_ts = {
            "soul-scene": {
                umo_l3: now - 100,
                "qq:GroupMessage:g1": now - 1000,
            }
        }
        review = SimpleNamespace(
            video=SimpleNamespace(
                title="猫猫第一次见雪", tags=["猫猫"], matched_preference="萌宠"
            )
        )
        assert await self.plugin._pick_surf_share_target(
            self.soul, review
        ) == "qq:GroupMessage:g1"

    async def test_no_eligible_target_returns_empty_with_warning(self):
        with mock.patch("OnlyYou.main.logger.warning") as warning:
            target = await self.plugin._pick_surf_share_target(self.soul)
        assert target == ""
        assert warning.called


class TestBusyInterruptionBoundary(ProactiveBoundaryBase):
    async def test_completion_prompt_and_memory_never_contain_user_name(self):
        busy_slot = self.run.slots[2]
        busy_slot.busy_settled = False
        busy_slot.title = "赶设计稿"
        self.plugin.model_hub.messages = [
            {"completion_memory": "做到一半临时有事被打断了，进度60%", "keywords": "繁忙"}
        ]
        result = await self.plugin.settle_busy_block(
            self.soul,
            self.run,
            busy_slot,
            progress_pct=60,
            interrupted_by="秘密昵称",
        )
        assert "秘密昵称" not in result
        assert "秘密昵称" not in self.plugin.model_hub.calls[0]["prompt"]
        assert busy_slot.interrupted_by_uid == "秘密昵称"
        rows = await self.db.fetchall(
            "SELECT content, visibility, source_umo FROM memories WHERE soul_id = ?",
            ("soul-scene",),
        )
        assert rows
        assert rows[0]["visibility"] == "public_safe"
        assert "秘密昵称" not in rows[0]["content"]

    async def test_mutator_records_global_uid_not_display_name(self):
        mutator = self.plugin.schedule_mutator
        busy_slot = self.run.slots[2]
        self.run.slots[2] = busy_slot
        event = SimpleNamespace(message_str="救命，快看！", unified_msg_origin="qq:GroupMessage:g1")
        user = SimpleNamespace(
            global_uid="qq:1001", display_name="秘密昵称", tier=UserTier.L3_CORE
        )
        # Use the mutator's real planning with a fixed current slot by patching fetch.
        async def fetch(*args, **kwargs):
            return self.run, busy_slot, self.run.slots[3]

        mutator._fetch_current_and_next = fetch
        captured = {}

        async def settler(soul, run, block, pct, interrupted_by):
            captured["interrupted_by"] = interrupted_by
            captured["uid"] = block.interrupted_by_uid

        mutator.busy_settler = settler
        changed = await mutator._execute_mutation(
            soul=self.soul,
            run=self.run,
            current_slot=busy_slot,
            next_slot=self.run.slots[3],
            input_type="USER_MESSAGE",
            input_detail="来自 L3 的紧急呼叫",
            umo="qq:GroupMessage:g1",
            now_dt=__import__("datetime").datetime.now().replace(hour=10, minute=0),
            interrupted_by="qq:1001",
        )
        assert changed is True
        assert captured["interrupted_by"] == "qq:1001"
        assert captured["uid"] == "qq:1001"
        assert busy_slot.interrupted_by_uid == "qq:1001"
        assert "秘密昵称" not in (self.run.last_mutation_log or "")


if __name__ == "__main__":
    unittest.main()
