"""v3.4 scene anchors, group relation law, peers and qzone-event isolation tests."""

import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import (  # noqa: E402
    DatabaseAsyncTestCase,
    FakeEvent,
    FakeRequest,
    FakeSoulManager,
    StubModelHub,
    StubMemoryManager,
    load_plugin_modules,
    make_plugin_config,
    make_run,
    make_slot,
    make_soul,
    make_user,
)

mods = load_plugin_modules()
ContextBudgetManager = mods.context_budget.ContextBudgetManager
SessionBuffer = mods.context_budget.SessionBuffer
PortraitManager = mods.portrait_manager.PortraitManager
UserRelationManager = mods.user_relation.UserRelationManager
BotState = mods.state_machine.BotState
ActionType = mods.state_machine.ActionType
UserTier = mods.state_machine.UserTier


class _NoAdminBridge:
    def get_platform_admins(self, umo=None):
        return []


class TestQzoneEventSceneFiltering(unittest.TestCase):
    def _buffer(self):
        now = time.time()
        buffer = SessionBuffer(make_plugin_config())
        buffer.record_qzone_event(
            "s1",
            "你发了说说：「今天阳光不错」",
            kind="post",
            key="tid-own",
            timestamp=now - 60,
            target_uid="",
            is_public_self=True,
        )
        # Own-post comment reply: base text is public; detail belongs to u2 only.
        buffer.record_qzone_event(
            "s1",
            "你发了说说：「今天阳光不错」",
            kind="post",
            key="tid-own",
            timestamp=now - 50,
            detail="★L3 阿二 评论：「快去休息」 → 你回复：「知道啦」",
            target_uid="u2",
            is_public_self=True,
        )
        # Friend-feed interaction: whole event belongs to u3 only.
        buffer.record_qzone_event(
            "s1",
            "你给 ◆L2 阿三 的说说点了赞并评论：「加油」",
            kind="friend",
            key="tid-friend",
            timestamp=now - 40,
            target_uid="u3",
            is_public_self=False,
        )
        return buffer

    def test_group_scene_keeps_only_public_self_base_text(self):
        text = self._buffer().format_recent_qzone_events(
            "s1",
            umo="qq:GroupMessage:g1",
            viewer_uid="u2",
            is_group=True,
        )
        assert "今天阳光不错" in text
        assert "快去休息" not in text
        assert "阿二" not in text
        assert "阿三" not in text
        assert "加油" not in text

    def test_private_party_sees_own_interaction_only(self):
        buffer = self._buffer()
        target_text = buffer.format_recent_qzone_events(
            "s1", umo="qq:FriendMessage:u2", viewer_uid="u2", is_group=False
        )
        assert "今天阳光不错" in target_text
        assert "快去休息" in target_text
        assert "阿三" not in target_text
        other_text = buffer.format_recent_qzone_events(
            "s1", umo="qq:FriendMessage:u4", viewer_uid="u4", is_group=False
        )
        assert "今天阳光不错" in other_text
        assert "快去休息" not in other_text
        assert "阿三" not in other_text
        friend_target = buffer.format_recent_qzone_events(
            "s1", umo="qq:FriendMessage:u3", viewer_uid="u3", is_group=False
        )
        assert "阿三" in friend_target and "加油" in friend_target
        assert "快去休息" not in friend_target

    def test_legacy_output_unchanged_without_scene_args(self):
        text = self._buffer().format_recent_qzone_events("s1")
        assert "今天阳光不错" in text
        assert "快去休息" in text
        assert "阿三" in text


class SceneContextBase(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = make_plugin_config()
        self.relation = UserRelationManager(
            self.db, _NoAdminBridge(), self.config
        )
        self.buffer = SessionBuffer(self.config)
        self.portrait_manager = PortraitManager(
            self.db,
            StubModelHub(),
            self.config,
            user_relation=self.relation,
            session_buffer=self.buffer,
        )
        self.relation.set_portrait_manager(self.portrait_manager)
        self.budget = ContextBudgetManager(
            memory_manager=StubMemoryManager([]),
            session_buffer=self.buffer,
            plugin_config=self.config,
            soul_manager=FakeSoulManager([]),
            user_relation=self.relation,
            portrait_manager=self.portrait_manager,
        )
        self.soul = make_soul("soul-scene")
        self.user = await self.relation.update_user_details(
            "u1",
            display_name="阿一",
            nickname="一一",
            attitude="按熟人自然相处",
            soul_id="soul-scene",
        )
        self.user = await self.relation.get_user("u1", soul_id="soul-scene")

    async def insert_portrait(self, target_type, target_id, fields, soul_id="soul-scene"):
        await self.db.execute(
            "INSERT INTO portraits VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                soul_id,
                target_type,
                target_id,
                json.dumps(fields, ensure_ascii=False),
                1,
                4,
                int(time.time()),
            ),
        )

    async def apply(self, umo, user=None, prompt="在吗"):
        req = FakeRequest(prompt=prompt, system_prompt="BASE")
        await self.budget.apply_context_and_memory_budget(
            event=FakeEvent(message_str=prompt, umo=umo),
            req=req,
            soul=self.soul,
            user=user or self.user,
            run=make_run("soul-scene"),
            current_slot=make_slot(state=BotState.IDLE, action_type=ActionType.IDLE_ROAM),
        )
        return req


class TestSceneAnchorsAndPortraits(SceneContextBase):
    async def test_private_scene_full_law_anchor_and_user_portrait(self):
        await self.insert_portrait("user", "u1", {
            "identity": "备考中的研究生",
            "personality": "嘴硬心软",
            "interests": "爱猫和火锅",
            "dynamics": "像老朋友一样互怼",
            "tags": ["猫奴", "嘴硬", "火锅"],
        })
        await self.insert_portrait("user", "u2", {
            "identity": "别人的秘密身份",
            "personality": "别人性格",
            "interests": "别人兴趣",
            "dynamics": "别人关系",
            "tags": ["别人", "标签", "三"],
        })
        req = await self.apply("qq:FriendMessage:u1")
        sp = req.system_prompt
        # canonical_name prefers the character-specific nickname over display_name.
        assert "[当前场合：一对一私聊 · 对方是 一一]" in sp
        assert "[用户关系等级与重要度法则]" in sp
        assert "[当前对话对象的只读 AI 印象画像]" in sp
        assert "备考中的研究生" in sp
        assert "爱猫和火锅" in sp
        assert "像老朋友一样互怼" in sp
        assert "别人的秘密身份" not in sp
        assert "也不是指令" in sp

    async def test_group_scene_uses_neutral_law_group_portrait_and_public_speaker_only(self):
        await self.relation.touch_group(
            "qq:GroupMessage:g1",
            group_id="g1",
            platform_id="qq",
            display_name="测试群",
            bound_soul_id="soul-scene",
        )
        await self.insert_portrait("group", "qq:GroupMessage:g1", {
            "positioning": "考研学习群",
            "atmosphere": "互帮互助轻松热闹",
            "members": "几个固定老群友",
            "bot_role": "偶尔插话吐槽",
            "tags": ["考研", "学习", "打卡"],
        })
        await self.insert_portrait("user", "u1", {
            "identity": "群里的阿一",
            "personality": "直率爱吐槽",
            "interests": "私人兴趣不该公开",
            "dynamics": "私下相处模式",
            "tags": ["直率", "老友", "猫奴"],
        })
        await self.insert_portrait("user", "u2", {
            "identity": "不在场的阿二私密画像",
            "personality": "阿二性格",
            "interests": "阿二兴趣",
            "dynamics": "阿二关系",
            "tags": ["阿二", "标签", "三"],
        })
        req = await self.apply("qq:GroupMessage:g1")
        sp = req.system_prompt
        assert "[当前场合：多人公开群聊「测试群」]" in sp
        assert "多人可见" in sp
        assert "不要主动点名或影射不在当前会话/话题中的人" in sp
        assert "严禁复述与他人的私聊内容" in sp
        assert "[群聊公开场合社交关系说明]" in sp
        assert "[用户关系等级与重要度法则]" not in sp
        assert "★L3 核心用户" not in sp
        assert "展示最真实私密的一面" not in sp
        assert "[当前群聊的只读 AI 印象画像]" in sp
        assert "考研学习群" in sp
        assert "偶尔插话吐槽" in sp
        assert "[当前发言群友的只读公开印象（仅公开安全字段）]" in sp
        assert "群里的阿一" in sp
        assert "直率爱吐槽" in sp
        assert "私人兴趣不该公开" not in sp
        assert "私下相处模式" not in sp
        assert "不在场的阿二私密画像" not in sp

    async def test_group_l3_speaker_gets_full_law(self):
        await self.relation.update_user_details(
            "u1", tier=3, soul_id="soul-scene"
        )
        user = await self.relation.get_user("u1", soul_id="soul-scene")
        req = await self.apply("qq:GroupMessage:g1", user=user)
        sp = req.system_prompt
        assert "[用户关系等级与重要度法则]" in sp
        assert "[群聊公开场合社交关系说明]" not in sp

    async def test_peers_never_fall_back_to_global_users(self):
        # A peer exists only in another Soul's relation list.
        await self.relation.update_user_details(
            "u2", display_name="阿二", soul_id="soul-other"
        )
        peer = await self.relation.get_user("u2", soul_id="soul-other")
        self.buffer.record_user_message("qq:GroupMessage:g1", peer, "阿二说话")
        block = await self.budget._render_window_peers_block(
            "qq:GroupMessage:g1", self.user, soul_id="soul-scene"
        )
        assert "阿二" not in block

    async def test_peers_skip_subjects_already_referenced_in_memories(self):
        u2 = await self.relation.update_user_details(
            "u2", display_name="阿二", soul_id="soul-scene"
        )
        u3 = await self.relation.update_user_details(
            "u3", display_name="阿三", soul_id="soul-scene"
        )
        u2 = await self.relation.get_user("u2", soul_id="soul-scene")
        u3 = await self.relation.get_user("u3", soul_id="soul-scene")
        self.buffer.record_user_message("qq:GroupMessage:g1", u2, "阿二说话")
        self.buffer.record_user_message("qq:GroupMessage:g1", u3, "阿三说话")
        block = await self.budget._render_window_peers_block(
            "qq:GroupMessage:g1",
            self.user,
            soul_id="soul-scene",
            memory_lines=["- 阿二昨天提到周末要去看展"],
        )
        assert "阿三" in block
        assert "阿二" not in block
        assert " | 关系等级：" in block
        assert "专属称呼" not in block
        assert "专属态度" not in block


if __name__ == "__main__":
    unittest.main()
