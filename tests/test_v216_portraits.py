"""v3.4 read-only AI portrait tests: schema, synthesis, lifecycle, config, API, UI."""

import asyncio
import json
import os
import sqlite3
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import (  # noqa: E402
    DatabaseAsyncTestCase,
    StubModelHub,
    build_fake_plugin,
    load_plugin_modules,
    make_plugin_config,
    make_soul,
    make_user,
)

mods = load_plugin_modules()
PortraitManager = mods.portrait_manager.PortraitManager
normalize_portrait_fields = mods.portrait_manager.normalize_portrait_fields
UserRelationManager = mods.user_relation.UserRelationManager
UserTier = mods.state_machine.UserTier
config_manager = mods.config_manager


class _NoAdminBridge:
    def get_platform_admins(self, umo=None):
        return []


class _AdminBridge:
    def __init__(self, admins=None):
        self.admins = list(admins or [])

    def get_platform_admins(self, umo=None):
        return list(self.admins)


def _transcript(lines):
    return "\n".join(lines)


class TestPortraitNormalization(unittest.TestCase):
    def test_user_fields_are_clamped_and_unknown_dropped(self):
        fields = normalize_portrait_fields(
            "user",
            {
                "identity": "甲" * 100,
                "personality": "乙" * 100,
                "interests": "丙" * 100,
                "dynamics": "丁" * 100,
                "tags": ["一" * 20, "二" * 20, "三", "四", "五", "六", "七"],
                "unknown": "drop me",
            },
        )
        assert set(fields) == {
            "identity",
            "personality",
            "interests",
            "dynamics",
            "tags",
        }
        assert len(fields["identity"]) <= 45
        assert len(fields["personality"]) <= 45
        assert len(fields["interests"]) <= 45
        assert len(fields["dynamics"]) <= 50
        assert 1 <= len(fields["tags"]) <= 5
        assert all(len(tag) <= 8 for tag in fields["tags"])
        assert len(json.dumps(fields, ensure_ascii=False)) <= 260
        assert "unknown" not in fields

    def test_group_fields_use_group_schema(self):
        fields = normalize_portrait_fields(
            "group",
            {
                "positioning": "考研学习群",
                "atmosphere": "互相打气",
                "members": "几个固定的老群友",
                "bot_role": "偶尔插话吐槽",
                "tags": ["学习", "考研", "打卡"],
            },
        )
        assert set(fields) == {
            "positioning",
            "atmosphere",
            "members",
            "bot_role",
            "tags",
        }
        assert len(fields["members"]) <= 50
        assert len(fields["bot_role"]) <= 50

    def test_invalid_target_type_raises(self):
        with self.assertRaises(ValueError):
            normalize_portrait_fields("other", {})


class PortraitTestBase(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = make_plugin_config()
        self.config["relationship_config"].update(
            {
                "enable_ai_portraits": True,
                "portrait_user_min_turns": 2,
                "portrait_group_min_turns": 2,
                "portrait_update_cooldown_hours": 0,
            }
        )
        self.relation = UserRelationManager(
            self.db, _NoAdminBridge(), self.config
        )
        self.buffer = mods.context_budget.SessionBuffer(self.config)
        self.hub = StubModelHub()
        self.manager = PortraitManager(
            self.db,
            self.hub,
            self.config,
            user_relation=self.relation,
            session_buffer=self.buffer,
        )
        self.relation.set_portrait_manager(self.manager)
        self.soul = make_soul("soul-a")

    async def _insert(self, target_type, target_id, fields, soul_id="soul-a",
                      revision=1, sample_count=0, updated_at=None):
        await self.db.execute(
            "INSERT INTO portraits (soul_id, target_type, target_id, portrait_json,"
            " revision, sample_count, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                soul_id,
                target_type,
                target_id,
                json.dumps(fields, ensure_ascii=False),
                revision,
                sample_count,
                int(updated_at if updated_at is not None else time.time()),
            ),
        )


class TestPortraitSynthesis(PortraitTestBase):
    async def test_private_overflow_job_is_user_scoped(self):
        text = _transcript(
            [
                "[2026-11-16 21:10] [L1 阿一(ID:u-1)]: 我去买猫粮",
                "[2026-11-16 21:11] [星野(Bot)]: 好呀，顺便带瓶水",
                "[2026-11-16 21:12] [L1 阿一(ID:u-1)]: 最近总熬夜",
                "[2026-11-16 21:13] [L1 乙(ID:u-2)]: 别人说的话",
            ]
        )
        jobs = await self.manager.note_overflow(
            self.soul, "qq:FriendMessage:u-1", text
        )
        assert len(jobs) == 1
        job = jobs[0]
        assert job["target_type"] == "user"
        assert job["target_id"] == "u-1"
        assert job["message_count"] == 2
        assert "我去买猫粮" in job["transcript"]
        assert "星野(Bot)" in job["transcript"]
        # Strict user isolation: no other user's message in a user job.
        assert "别人说的话" not in job["transcript"]

    async def test_group_overflow_job_is_group_scoped_and_never_mixes_private(self):
        # First accumulate a private chunk (high user threshold, so no user job).
        self.config["relationship_config"]["portrait_user_min_turns"] = 99
        private_text = _transcript(
            ["[2026-11-16 21:10] [L1 阿一(ID:u-1)]: 私聊里的秘密"]
        )
        assert await self.manager.note_overflow(
            self.soul, "qq:FriendMessage:u-1", private_text
        ) == []

        group_text = _transcript(
            [
                "[2026-11-16 21:12] [L1 阿一(ID:u-1)]: 群里聊猫",
                "[2026-11-16 21:13] [L1 乙(ID:u-2)]: 猫粮推荐",
            ]
        )
        jobs = await self.manager.note_overflow(
            self.soul, "qq:GroupMessage:g1", group_text
        )
        assert len(jobs) == 1
        job = jobs[0]
        assert job["target_type"] == "group"
        assert job["target_id"] == "qq:GroupMessage:g1"
        assert job["message_count"] == 2
        assert "猫粮推荐" in job["transcript"]
        assert "私聊里的秘密" not in job["transcript"]

    async def test_group_overflow_also_emits_ready_user_jobs(self):
        self.config["relationship_config"]["portrait_user_min_turns"] = 2
        self.config["relationship_config"]["portrait_group_min_turns"] = 99
        group_text = _transcript(
            [
                "[2026-11-16 21:12] [L1 阿一(ID:u-1)]: 第一句",
                "[2026-11-16 21:13] [L1 阿一(ID:u-1)]: 第二句",
                "[2026-11-16 21:14] [L1 乙(ID:u-2)]: 别人一句",
            ]
        )
        jobs = await self.manager.note_overflow(
            self.soul, "qq:GroupMessage:g1", group_text
        )
        assert [j["target_id"] for j in jobs] == ["u-1"]
        assert jobs[0]["target_type"] == "user"
        assert "第一句" in jobs[0]["transcript"]
        assert "别人一句" not in jobs[0]["transcript"]

    async def test_cooldown_keeps_pending_until_due(self):
        self.config["relationship_config"]["portrait_user_min_turns"] = 1
        self.config["relationship_config"]["portrait_update_cooldown_hours"] = 6
        now = time.time()
        await self._insert(
            "user",
            "u-1",
            {
                "identity": "旧身份",
                "personality": "旧性格",
                "interests": "旧兴趣",
                "dynamics": "旧关系",
                "tags": ["旧标签", "旧标签2", "旧标签3"],
            },
            updated_at=now,
        )
        text = _transcript(["[2026-11-16 21:10] [L1 阿一(ID:u-1)]: 新消息"])
        assert await self.manager.note_overflow(
            self.soul, "qq:FriendMessage:u-1", text
        ) == []
        # Pending count was retained; once cooldown passes the next overflow emits.
        await self.db.execute(
            "UPDATE portraits SET updated_at = ? WHERE target_id = 'u-1'",
            (int(now - 7 * 3600),),
        )
        jobs = await self.manager.note_overflow(
            self.soul, "qq:FriendMessage:u-1", text
        )
        assert len(jobs) == 1
        assert jobs[0]["message_count"] == 2

    async def test_disabled_portraits_do_not_schedule(self):
        self.config["relationship_config"]["enable_ai_portraits"] = False
        text = _transcript(["[2026-11-16 21:10] [L1 阿一(ID:u-1)]: 消息"])
        assert await self.manager.note_overflow(
            self.soul, "qq:FriendMessage:u-1", text
        ) == []
        assert await self.manager.get("soul-a", "user", "u-1") is None

    async def test_merge_patch_updates_only_changed_fields(self):
        await self._insert(
            "user",
            "u-1",
            {
                "identity": "旧身份",
                "personality": "旧性格",
                "interests": "旧兴趣",
                "dynamics": "旧关系",
                "tags": ["旧标签", "旧标签2", "旧标签3"],
            },
            revision=2,
            sample_count=4,
        )
        self.hub.json_result = {
            "identity": "新身份",
            "tags": ["新甲", "新乙", "新丙"],
        }
        job = {
            "soul_id": "soul-a",
            "target_type": "user",
            "target_id": "u-1",
            "transcript": "[2026-11-16 21:10] [L1 阿一(ID:u-1)]: 要搬到杭州了",
            "message_count": 3,
        }
        updated = await self.manager.run_job(self.soul, job)
        assert updated is not None
        assert updated["fields"]["identity"] == "新身份"
        assert updated["fields"]["personality"] == "旧性格"
        assert updated["fields"]["interests"] == "旧兴趣"
        assert updated["fields"]["tags"] == ["新甲", "新乙", "新丙"]
        assert updated["revision"] == 3
        assert updated["sample_count"] == 7
        call = self.hub.calls[-1]
        assert call["role"] == "decision"
        assert "旧身份" in call["prompt"] and "要搬到杭州了" in call["prompt"]
        # persisted
        assert (await self.manager.get("soul-a", "user", "u-1"))["fields"] == (
            updated["fields"]
        )

    async def test_unchanged_keeps_revision_and_fields(self):
        fields = {
            "identity": "稳定身份",
            "personality": "稳定性格",
            "interests": "稳定兴趣",
            "dynamics": "稳定关系",
            "tags": ["甲", "乙", "丙"],
        }
        await self._insert("user", "u-1", fields, revision=4, sample_count=10)
        self.hub.json_result = {"unchanged": True}
        job = {
            "soul_id": "soul-a",
            "target_type": "user",
            "target_id": "u-1",
            "transcript": "闲聊",
            "message_count": 2,
        }
        updated = await self.manager.run_job(self.soul, job)
        assert updated is not None
        assert updated["fields"] == normalize_portrait_fields("user", fields)
        assert updated["revision"] == 4
        assert updated["sample_count"] == 12

    async def test_failure_never_overwrites_existing_portrait(self):
        fields = {
            "identity": "原身份",
            "personality": "原性格",
            "interests": "原兴趣",
            "dynamics": "原关系",
            "tags": ["原甲", "原乙", "原丙"],
        }
        await self._insert("user", "u-1", fields, revision=5, sample_count=8)
        before = await self.manager.get("soul-a", "user", "u-1")
        self.hub.json_result = None
        job = {
            "soul_id": "soul-a",
            "target_type": "user",
            "target_id": "u-1",
            "transcript": "[2026-11-16 21:10] [L1 阿一(ID:u-1)]: 消息",
            "message_count": 3,
        }
        with mock.patch("OnlyYou.core.portrait_manager.logger.warning") as warning:
            result = await self.manager.run_job(self.soul, job)
        assert result is None
        after = await self.manager.get("soul-a", "user", "u-1")
        assert after == before
        assert warning.called

    async def test_group_portrait_run_job_uses_group_schema(self):
        self.hub.json_result = {
            "positioning": "学习打卡群",
            "atmosphere": "气氛轻松",
            "members": "几个熟悉群友",
            "bot_role": "偶尔接梗吐槽",
            "tags": ["学习", "打卡", "闲聊"],
        }
        job = {
            "soul_id": "soul-a",
            "target_type": "group",
            "target_id": "qq:GroupMessage:g1",
            "transcript": "[2026-11-16 21:10] [L1 阿一(ID:u-1)]: 群里聊猫",
            "message_count": 5,
        }
        updated = await self.manager.run_job(self.soul, job)
        assert updated is not None
        assert updated["target_type"] == "group"
        assert updated["fields"]["positioning"] == "学习打卡群"
        assert updated["revision"] == 1
        assert updated["sample_count"] == 5


class TestPortraitLifecycle(PortraitTestBase):
    async def test_delete_user_group_and_merge(self):
        fields = {
            "identity": "身份",
            "personality": "性格",
            "interests": "兴趣",
            "dynamics": "关系",
            "tags": ["甲", "乙", "丙"],
        }
        for soul in ("soul-a", "soul-b"):
            await self._insert("user", "u1", fields, soul_id=soul)
            await self._insert("user", "u2", fields, soul_id=soul)
        await self._insert("group", "qq:GroupMessage:g1", {
            "positioning": "群定位",
            "atmosphere": "群氛围",
            "members": "群成员",
            "bot_role": "群角色",
            "tags": ["甲", "乙", "丙"],
        })

        await self.manager.delete_user("soul-a", "u1")
        assert await self.manager.get("soul-a", "user", "u1") is None
        assert await self.manager.get("soul-b", "user", "u1") is not None

        await self.manager.delete_user("", "u2")
        assert await self.manager.get("soul-a", "user", "u2") is None
        assert await self.manager.get("soul-b", "user", "u2") is None

        await self.manager.delete_group("", "qq:GroupMessage:g1")
        assert await self.manager.get("soul-a", "group", "qq:GroupMessage:g1") is None

        # Merge: primary wins when present; otherwise secondary is inherited.
        await self.manager.delete_user("", "u1")
        await self.manager.delete_user("", "u2")
        await self._insert("user", "primary", fields, soul_id="soul-a")
        await self._insert("user", "second", {
            **fields, "identity": "副号身份"
        }, soul_id="soul-a")
        await self._insert("user", "second", {
            **fields, "identity": "副号身份B"
        }, soul_id="soul-b")
        await self.manager.on_users_merged("primary", "second")
        assert (await self.manager.get("soul-a", "user", "primary"))["fields"][
            "identity"
        ] == "身份"
        assert await self.manager.get("soul-a", "user", "second") is None
        inherited = await self.manager.get("soul-b", "user", "primary")
        assert inherited is not None
        assert inherited["fields"]["identity"] == "副号身份B"
        assert await self.manager.get("soul-b", "user", "second") is None

    async def test_relation_delete_cascades_portraits(self):
        fields = {
            "identity": "身份",
            "personality": "性格",
            "interests": "兴趣",
            "dynamics": "关系",
            "tags": ["甲", "乙", "丙"],
        }
        await self.relation.update_user_details(
            "u1", display_name="阿一", soul_id="soul-a"
        )
        await self.relation.update_user_details(
            "u1", display_name="阿一", soul_id="soul-b"
        )
        await self.relation.touch_group(
            "qq:GroupMessage:g1", group_id="g1", platform_id="qq", bound_soul_id="soul-a"
        )
        await self._insert("user", "u1", fields, soul_id="soul-a")
        await self._insert("user", "u1", fields, soul_id="soul-b")
        await self._insert("group", "qq:GroupMessage:g1", {
            "positioning": "群定位", "atmosphere": "群氛围",
            "members": "群成员", "bot_role": "群角色",
            "tags": ["甲", "乙", "丙"],
        })
        await self.relation.delete_user("u1", soul_id="soul-a")
        assert await self.manager.get("soul-a", "user", "u1") is None
        assert await self.manager.get("soul-b", "user", "u1") is not None
        await self.relation.delete_user("u1")
        assert await self.manager.get("soul-b", "user", "u1") is None
        await self.relation.delete_group("qq:GroupMessage:g1")
        assert await self.manager.get("soul-a", "group", "qq:GroupMessage:g1") is None


class TestTierLock(PortraitTestBase):
    async def test_first_admin_is_l3_but_manual_downgrade_sticks(self):
        relation = UserRelationManager(
            self.db, _AdminBridge(["admin-uid"]), self.config
        )
        profile = await relation.get_or_create_user(
            "admin-uid",
            "管理员",
            umo="qq:GroupMessage:g1",
            platform_id="qq",
            soul_id="soul-a",
        )
        uid = profile.global_uid
        assert profile.tier == UserTier.L3_CORE
        assert profile.tier_locked is False

        lowered = await relation.update_user_details(
            uid, tier=1, soul_id="soul-a"
        )
        assert lowered.tier == UserTier.L1_NORMAL
        assert lowered.tier_locked is True
        assert (await self.manager.get("soul-a", "user", "admin-uid")) is None

        # Later admin messages / resolves must not undo the manual downgrade.
        again = await relation.get_or_create_user(
            "admin-uid",
            "管理员",
            umo="qq:GroupMessage:g1",
            platform_id="qq",
            soul_id="soul-a",
            is_event_admin=True,
        )
        assert again.tier == UserTier.L1_NORMAL
        assert again.tier_locked is True
        assert again.to_dict()["tier_locked"] is True

    async def test_manual_set_user_tier_sets_lock(self):
        relation = UserRelationManager(
            self.db, _AdminBridge(["admin-uid"]), self.config
        )
        profile = await relation.get_or_create_user(
            "admin-uid", "管理员", umo="qq:GroupMessage:g1", platform_id="qq",
            soul_id="soul-a", is_event_admin=True,
        )
        await relation.set_user_tier(
            profile.global_uid, UserTier.L2_IMPORTANT, soul_id="soul-a"
        )
        loaded = await relation.get_user(profile.global_uid, soul_id="soul-a")
        assert loaded.tier == UserTier.L2_IMPORTANT
        assert loaded.tier_locked is True


class TestPortraitConfig(unittest.TestCase):
    def test_new_config_fields_exist_with_defaults(self):
        fields = config_manager.SECTION_MAP["proactive"].field_map()
        assert fields["proactive_target_cooldown_minutes"].default == 180
        assert fields["proactive_target_daily_max"].default == 2
        relationship = config_manager.SECTION_MAP["relationship"].field_map()
        assert relationship["enable_ai_portraits"].default is True
        assert relationship["portrait_user_min_turns"].default == 15
        assert relationship["portrait_group_min_turns"].default == 25
        assert relationship["portrait_update_cooldown_hours"].default == 6
        hints = config_manager.SECTION_MAP["proactive"].field_map()
        assert "0 = 关闭主动搭话" in hints["idle_roam_trigger_probability"].hint
        assert "0 = 不限次数" in hints["idle_roam_daily_max_count"].hint


class TestPortraitWebApi(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.plugin, self.api = await build_fake_plugin(self.db, self.tmpdir)
        await self.plugin.soul_manager.save_soul(make_soul("soul-a"))
        await self.plugin.soul_manager.save_soul(make_soul("soul-b"))
        await self.plugin.user_relation.update_user_details(
            "u1", display_name="阿一", tier=2, soul_id="soul-a"
        )
        await self.plugin.user_relation.update_user_details(
            "u1", display_name="阿一", tier=1, soul_id="soul-b"
        )
        await self.plugin.user_relation.touch_group(
            "qq:GroupMessage:g1",
            group_id="g1",
            platform_id="qq",
            display_name="测试群",
            bound_soul_id="soul-a",
        )
        self.now = int(time.time())
        user_fields = {
            "identity": "阿一的身份",
            "personality": "直率爱吐槽",
            "interests": "喜欢猫",
            "dynamics": "像老朋友",
            "tags": ["猫奴", "直率", "老友"],
        }
        group_fields = {
            "positioning": "闲聊群",
            "atmosphere": "轻松热闹",
            "members": "几个老群友",
            "bot_role": "偶尔接梗",
            "tags": ["闲聊", "热闹", "老友"],
        }
        await self.db.execute(
            "INSERT INTO portraits VALUES (?,?,?,?,?,?,?)",
            (
                "soul-a", "user", "u1",
                json.dumps(user_fields, ensure_ascii=False), 3, 12, self.now,
            ),
        )
        await self.db.execute(
            "INSERT INTO portraits VALUES (?,?,?,?,?,?,?)",
            (
                "soul-a", "group", "qq:GroupMessage:g1",
                json.dumps(group_fields, ensure_ascii=False), 2, 8, self.now,
            ),
        )
        # Same user in another soul has no portrait; surplus row in soul-b must
        # never appear in soul-a responses.
        await self.db.execute(
            "INSERT INTO portraits VALUES (?,?,?,?,?,?,?)",
            (
                "soul-b", "user", "u1",
                json.dumps({**user_fields, "identity": "B角色看到的阿一"}, ensure_ascii=False),
                1, 3, self.now,
            ),
        )

    async def call(self, method, handler, query=None, body=None):
        self.api.set_mock_request(method, query=query or {}, body=body or {})
        return await handler()

    async def test_users_list_exposes_read_only_portraits_scoped_to_soul(self):
        response = await self.call(
            "GET", self.api.api_users_list, query={"soul_id": "soul-a"}
        )
        assert response["status"] == "ok"
        data = response["data"]
        user = next(item for item in data["users"] if item["global_uid"] == "u1")
        assert user["portrait"] == {
            "fields": {
                "identity": "阿一的身份",
                "personality": "直率爱吐槽",
                "interests": "喜欢猫",
                "dynamics": "像老朋友",
                "tags": ["猫奴", "直率", "老友"],
            },
            "updated_at": self.now,
            "revision": 3,
            "sample_count": 12,
        }
        group = data["groups"][0]
        assert group["portrait"]["fields"]["positioning"] == "闲聊群"
        assert group["portrait"]["revision"] == 2

        # soul-b only sees its own user portrait; no group under soul-a.
        response_b = await self.call(
            "GET", self.api.api_users_list, query={"soul_id": "soul-b"}
        )
        user_b = response_b["data"]["users"][0]
        assert user_b["portrait"]["fields"]["identity"] == "B角色看到的阿一"
        assert response_b["data"]["groups"] == []

        # Legacy unscoped view never falls back to another Soul's portrait.
        legacy = await self.call("GET", self.api.api_users_list)
        for item in legacy["data"]["users"]:
            assert item["portrait"] is None

    async def test_clear_user_portrait_action(self):
        response = await self.call(
            "POST",
            self.api.api_users_update,
            body={
                "action": "clear_user_portrait",
                "soul_id": "soul-a",
                "global_uid": "u1",
            },
        )
        assert response["status"] == "ok"
        user = next(
            item
            for item in response["data"]["users"]
            if item["global_uid"] == "u1"
        )
        assert user["portrait"] is None
        assert await self.plugin.portrait_manager.get("soul-a", "user", "u1") is None
        # Other Soul portrait untouched.
        assert await self.plugin.portrait_manager.get("soul-b", "user", "u1") is not None
        # Idempotent re-clear.
        again = await self.call(
            "POST",
            self.api.api_users_update,
            body={
                "action": "clear_user_portrait",
                "soul_id": "soul-a",
                "global_uid": "u1",
            },
        )
        assert again["status"] == "ok"

    async def test_clear_group_portrait_action(self):
        response = await self.call(
            "POST",
            self.api.api_users_update,
            body={
                "action": "clear_group_portrait",
                "soul_id": "soul-a",
                "umo": "qq:GroupMessage:g1",
            },
        )
        assert response["status"] == "ok"
        group = response["data"]["groups"][0]
        assert group["portrait"] is None
        assert (
            await self.plugin.portrait_manager.get(
                "soul-a", "group", "qq:GroupMessage:g1"
            )
            is None
        )

    async def test_clear_requires_soul_id_and_portrait_is_not_writable(self):
        missing_soul = await self.call(
            "POST",
            self.api.api_users_update,
            body={
                "action": "clear_user_portrait",
                "global_uid": "u1",
            },
        )
        assert missing_soul["status"] == "error"
        missing_soul_group = await self.call(
            "POST",
            self.api.api_users_update,
            body={"action": "clear_group_portrait", "umo": "qq:GroupMessage:g1"},
        )
        assert missing_soul_group["status"] == "error"

        original = await self.plugin.portrait_manager.get("soul-a", "user", "u1")
        # A generic update carrying a forged portrait field must not modify it.
        await self.call(
            "POST",
            self.api.api_users_update,
            body={
                "soul_id": "soul-a",
                "global_uid": "u1",
                "attitude": "新态度",
                "portrait": {
                    "fields": {"identity": "伪造画像"},
                    "revision": 99,
                },
            },
        )
        after = await self.plugin.portrait_manager.get("soul-a", "user", "u1")
        assert after == original

    async def test_soul_delete_cascades_portraits(self):
        await self.plugin.soul_manager.delete_soul("soul-a")
        assert (
            await self.plugin.portrait_manager.get("soul-a", "user", "u1") is None
        )
        assert (
            await self.plugin.portrait_manager.get(
                "soul-a", "group", "qq:GroupMessage:g1"
            )
            is None
        )


class TestPortraitUiContract(unittest.TestCase):
    def _read(self, name):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "views", "console", name), encoding="utf-8") as f:
            return f.read()

    def test_relations_page_has_read_only_portrait_card_and_clear(self):
        source = self._read("page-relations.js")
        assert "AI 印象画像（只读）" in source
        assert "clear_user_portrait" in source
        assert "clear_group_portrait" in source
        for label in (
            "身份与近况",
            "性格与表达风格",
            "兴趣偏好与雷区",
            "与当前角色的相处模式与边界",
            "群定位与常聊主题",
            "群聊氛围与节奏",
            "群内活跃生态印象",
            "角色在群里的自然定位与插话分寸",
        ):
            assert label in source, label
        assert "清除画像" in source

    def test_mock_exposes_portrait_samples_and_clear_actions(self):
        source = self._read("mock.js")
        assert "clear_user_portrait" in source
        assert "clear_group_portrait" in source
        assert "portrait" in source


class TestMainOverflowPortraitQueue(unittest.IsolatedAsyncioTestCase):
    async def test_window_overflow_queues_background_jobs_without_blocking(self):
        from types import MethodType

        from OnlyYou.main import OnlyYouPlugin

        soul = make_soul("soul-a")
        started = asyncio.Event()
        release = asyncio.Event()
        ran = []

        class _Memory:
            last_extraction_failed = False

            def __init__(self):
                self.calls = []

            async def extract_memories_from_transcript(self, **kwargs):
                self.calls.append(kwargs)
                return 1

        class _Portraits:
            def note_overflow(self, soul_arg, umo, transcript):
                return [{"job": "portrait", "target_type": "user"}]

            async def run_job(self, soul_arg, job):
                started.set()
                await release.wait()
                ran.append(job)
                return {"ok": True}

        class _Souls:
            async def resolve_soul(self, umo=None, allow_llm_seed=False):
                return soul

        fake = SimpleNamespace(
            soul_manager=_Souls(),
            memory_manager=_Memory(),
            portrait_manager=_Portraits(),
        )
        fake._on_window_overflow = MethodType(
            OnlyYouPlugin._on_window_overflow, fake
        )
        result = await asyncio.wait_for(
            fake._on_window_overflow("qq:FriendMessage:u1", "transcript"),
            timeout=1,
        )
        assert result is True
        assert len(fake.memory_manager.calls) == 1
        await asyncio.wait_for(started.wait(), timeout=1)
        # run_job is still blocked -> extraction callback already returned.
        assert ran == []
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert ran == [{"job": "portrait", "target_type": "user"}]


if __name__ == "__main__":
    unittest.main()
