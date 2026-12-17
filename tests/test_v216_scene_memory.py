"""v3.4 scene-boundary memory tests.

Covers:
- one-time conservative migration of legacy memories (`visibility` / `source_umo`);
- visibility defaults + audience-isolated retrieval for private / group / public;
- real `user_tier` override during extraction (never trust the model value);
- extraction visibility / source_umo for group vs private transcripts;
- existing-memory extraction prompt isolation.
"""

import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import (  # noqa: E402
    DatabaseAsyncTestCase,
    StubModelHub,
    load_plugin_modules,
    make_plugin_config,
)

mods = load_plugin_modules()
DatabaseManager = mods.db.DatabaseManager
MemoryManager = mods.memory_manager.MemoryManager
MemoryTier = mods.memory_manager.MemoryTier
UserRelationManager = mods.user_relation.UserRelationManager
UserTier = mods.state_machine.UserTier


class _NoAdminBridge:
    def get_platform_admins(self, umo=None):
        return []


class SceneMemoryBase(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = make_plugin_config()
        self.hub = StubModelHub()
        self.manager = MemoryManager(self.db, self.hub, self.config)
        self.relation = UserRelationManager(
            self.db, _NoAdminBridge(), self.config
        )
        self.manager.attach_user_relation(self.relation)

    async def _add(self, content, **kwargs):
        mid = await self.manager.add_memory(
            soul_id=kwargs.pop("soul_id", "soul-a"),
            content=content,
            keywords=kwargs.pop("keywords", content),
            **kwargs,
        )
        assert mid > 0
        return mid


class TestVisibilityMigrationAndDefaults(SceneMemoryBase):
    async def test_migration_backfills_old_rows_conservatively(self):
        tmpdir = tempfile.mkdtemp(prefix="onlyyou-vis-")
        path = os.path.join(tmpdir, "legacy.db")
        con = sqlite3.connect(path)
        try:
            con.execute(
                """
                CREATE TABLE memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    soul_id TEXT NOT NULL,
                    user_id TEXT,
                    user_tier INTEGER DEFAULT 1,
                    memory_tier INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    keywords TEXT NOT NULL,
                    importance INTEGER DEFAULT 5,
                    vitality REAL DEFAULT 100.0,
                    access_count INTEGER DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    last_accessed_at INTEGER
                );
                """
            )
            con.execute(
                "INSERT INTO memories (soul_id, user_id, memory_tier, content, keywords,"
                " importance, created_at) VALUES ('s', 'u-1', 2, '私聊旧事', 'k', 5, 1)"
            )
            con.execute(
                "INSERT INTO memories (soul_id, user_id, memory_tier, content, keywords,"
                " importance, created_at) VALUES ('s', NULL, 2, '自己日常', 'k', 5, 2)"
            )
            con.execute(
                """
                CREATE TABLE user_relations (
                    soul_id TEXT NOT NULL,
                    global_uid TEXT NOT NULL,
                    tier INTEGER NOT NULL DEFAULT 1,
                    interaction_count INTEGER NOT NULL DEFAULT 0,
                    affinity REAL NOT NULL DEFAULT 0.0,
                    nickname TEXT NOT NULL DEFAULT '',
                    attitude TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (soul_id, global_uid)
                );
                """
            )
            con.commit()
        finally:
            con.close()

        db = DatabaseManager(path)
        await db.initialize()
        rows = await db.fetchall(
            "SELECT user_id, visibility, source_umo FROM memories ORDER BY id"
        )
        rel_cols = {
            row["name"]
            for row in await db.fetchall("PRAGMA table_info(user_relations)")
        }
        await db.close()
        assert rows[0]["visibility"] == "private"
        assert rows[0]["source_umo"] == ""
        assert rows[1]["visibility"] == "public_safe"
        assert "tier_locked" in rel_cols

    async def test_add_memory_defaults_by_attribution(self):
        private_id = await self._add("阿一的私聊记忆", user_id="u-1")
        public_id = await self._add("今天自己泡了杯茶")
        row_p = await self.db.fetchone(
            "SELECT visibility, source_umo FROM memories WHERE id = ?", (private_id,)
        )
        row_pub = await self.db.fetchone(
            "SELECT visibility, source_umo FROM memories WHERE id = ?", (public_id,)
        )
        assert row_p["visibility"] == "private"
        assert row_pub["visibility"] == "public_safe"

    async def test_explicit_visibility_is_stored(self):
        mid = await self._add(
            "群里的约定",
            user_id="u-1",
            visibility="group",
            source_umo="qq:GroupMessage:g1",
        )
        row = await self.db.fetchone(
            "SELECT visibility, source_umo FROM memories WHERE id = ?", (mid,)
        )
        assert row["visibility"] == "group"
        assert row["source_umo"] == "qq:GroupMessage:g1"
        item = await self.db.fetchone("SELECT * FROM memories WHERE id = ?", (mid,))
        model = mods.memory_manager.MemoryItem.from_row(item)
        assert model.to_dict()["visibility"] == "group"
        assert model.to_dict()["source_umo"] == "qq:GroupMessage:g1"


class TestAudienceIsolatedRetrieval(SceneMemoryBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.priv_a = await self._add(
            "甲私聊秘密",
            user_id="u-a",
            visibility="private",
            source_umo="qq:FriendMessage:a",
            importance=6,
        )
        self.priv_b = await self._add(
            "乙私聊秘密",
            user_id="u-b",
            visibility="private",
            source_umo="qq:FriendMessage:b",
            importance=6,
        )
        self.priv_unowned_a = await self._add(
            "甲的私聊无归属事件",
            user_id=None,
            visibility="private",
            source_umo="qq:FriendMessage:a",
            importance=6,
        )
        self.group1_a = await self._add(
            "一群甲的事",
            user_id="u-a",
            visibility="group",
            source_umo="qq:GroupMessage:g1",
            importance=6,
        )
        self.group1_b = await self._add(
            "一群乙的事",
            user_id="u-b",
            visibility="group",
            source_umo="qq:GroupMessage:g1",
            importance=6,
        )
        self.group2_a = await self._add(
            "二群甲的事",
            user_id="u-a",
            visibility="group",
            source_umo="qq:GroupMessage:g2",
            importance=6,
        )
        self.public = await self._add(
            "角色自己的公开日常",
            visibility="public_safe",
            importance=6,
        )

    async def test_private_recall_scope(self):
        rows = await self.manager.retrieve_candidates(
            "soul-a",
            user_id="u-a",
            scene="private",
            scene_umo="qq:FriendMessage:a",
            limit=50,
        )
        ids = {row.id for row in rows}
        assert self.priv_a in ids
        assert self.priv_unowned_a in ids
        assert self.group1_a in ids
        assert self.group2_a in ids
        assert self.public in ids
        assert self.priv_b not in ids
        assert self.group1_b not in ids

    async def test_private_recall_does_not_include_other_private_session(self):
        rows = await self.manager.retrieve_candidates(
            "soul-a",
            user_id="u-a",
            scene="private",
            scene_umo="qq:FriendMessage:other",
            limit=50,
        )
        ids = {row.id for row in rows}
        assert self.priv_unowned_a not in ids
        assert self.priv_a in ids
        assert self.public in ids

    async def test_group_recall_never_includes_private(self):
        rows = await self.manager.retrieve_candidates(
            "soul-a",
            user_id="u-a",
            scene="group",
            scene_umo="qq:GroupMessage:g1",
            limit=50,
        )
        ids = {row.id for row in rows}
        assert ids == {self.group1_a, self.group1_b, self.public}
        assert self.priv_a not in ids
        assert self.group2_a not in ids

    async def test_public_scene_only_public_safe(self):
        rows = await self.manager.retrieve_candidates(
            "soul-a", scene="public_safe", limit=50
        )
        assert {row.id for row in rows} == {self.public}

    async def test_hybrid_retrieval_uses_same_scene_filters(self):
        rows = await self.manager.retrieve_hybrid_candidates(
            "soul-a",
            user_id="u-a",
            query_text="秘密",
            scene="group",
            scene_umo="qq:GroupMessage:g1",
            limit=50,
        )
        ids = {row.id for row in rows}
        assert self.priv_a not in ids
        assert self.priv_b not in ids
        assert ids <= {self.group1_a, self.group1_b, self.public}

    async def test_muse_sampling_is_target_visible(self):
        private_rows = await self.manager.sample_muse_memories(
            "soul-a",
            pick=10,
            per_bucket_limit=50,
            user_id="u-a",
            scene="private",
            scene_umo="qq:FriendMessage:a",
        )
        private_ids = {row.id for row in private_rows}
        assert self.priv_a in private_ids
        assert self.priv_b not in private_ids
        assert self.group1_b not in private_ids

        group_rows = await self.manager.sample_muse_memories(
            "soul-a",
            pick=10,
            per_bucket_limit=50,
            scene="group",
            scene_umo="qq:GroupMessage:g1",
        )
        group_ids = {row.id for row in group_rows}
        assert group_ids <= {self.group1_a, self.group1_b, self.public}
        assert self.priv_a not in group_ids

        public_rows = await self.manager.sample_muse_memories(
            "soul-a",
            pick=10,
            per_bucket_limit=50,
            scene="public_safe",
        )
        assert {row.id for row in public_rows} == {self.public}

    async def test_dedupe_does_not_cross_visibility_buckets(self):
        group1 = await self._add(
            "同一条内容",
            user_id="u-a",
            visibility="group",
            source_umo="qq:GroupMessage:g1",
            importance=6,
        )
        group2 = await self._add(
            "同一条内容",
            user_id="u-a",
            visibility="group",
            source_umo="qq:GroupMessage:g2",
            importance=6,
        )
        pub = await self._add("同一条内容", visibility="public_safe", importance=6)
        assert len({group1, group2, pub}) == 3


class TestExtractionTierAndVisibility(SceneMemoryBase):
    async def test_real_relation_tier_overrides_model_value(self):
        profile = await self.relation.get_or_create_user(
            "u-a", "阿一", soul_id="soul-a"
        )
        await self.relation.set_user_tier("u-a", UserTier.L2_IMPORTANT, soul_id="soul-a")
        self.hub.json_result = [
            {
                "content": "阿一正在备考",
                "memory_type": "profile",
                "memory_tier": 3,
                "importance": 9,
                "user_tier": 3,
                "user_id": "u-a",
                "keywords": "备考",
            },
            {
                "content": "无归属的公共事件",
                "memory_type": "profile",
                "memory_tier": 3,
                "importance": 9,
                "user_tier": 3,
                "user_id": None,
                "keywords": "公共",
            },
        ]
        count = await self.manager.extract_memories_from_transcript(
            soul_id="soul-a",
            soul_name="星野",
            transcript_text="[2026-11-16 21:10] [L2 阿一(ID:u-a)]: 在备考",
            umo="qq:FriendMessage:a",
        )
        assert count == 2
        rows = await self.db.fetchall(
            "SELECT content, user_tier, memory_tier FROM memories ORDER BY id"
        )
        by_content = {row["content"]: row for row in rows}
        assert by_content["阿一正在备考"]["user_tier"] == 2
        assert by_content["阿一正在备考"]["memory_tier"] == 3
        assert by_content["无归属的公共事件"]["user_tier"] == 1
        assert by_content["无归属的公共事件"]["memory_tier"] == MemoryTier.RECENT

    async def test_group_extraction_writes_group_visibility_and_isolates_prompt(self):
        await self._add(
            "甲在私聊里说的绝密内容",
            user_id="u-a",
            visibility="private",
            source_umo="qq:FriendMessage:a",
        )
        self.hub.json_result = [
            {
                "content": "群友在讨论猫",
                "memory_type": "episode",
                "memory_tier": 2,
                "importance": 5,
                "user_id": "u-a",
                "user_tier": 3,
                "keywords": "猫",
            }
        ]
        count = await self.manager.extract_memories_from_transcript(
            soul_id="soul-a",
            soul_name="星野",
            transcript_text="[2026-11-16 21:10] [L1 阿一(ID:u-a)]: 群里聊猫",
            umo="qq:GroupMessage:g1",
        )
        assert count == 1
        prompt = self.hub.calls[-1]["prompt"]
        assert "甲在私聊里说的绝密内容" not in prompt
        row = await self.db.fetchone(
            "SELECT visibility, source_umo, user_tier FROM memories "
            "WHERE content = '群友在讨论猫'"
        )
        assert row["visibility"] == "group"
        assert row["source_umo"] == "qq:GroupMessage:g1"
        assert row["user_tier"] == 1

    async def test_private_extraction_writes_private_visibility(self):
        self.hub.json_result = [
            {
                "content": "阿一喜欢乌龙茶",
                "memory_type": "profile",
                "memory_tier": 2,
                "importance": 6,
                "user_id": "u-a",
                "user_tier": 3,
                "keywords": "乌龙茶",
            }
        ]
        count = await self.manager.extract_memories_from_transcript(
            soul_id="soul-a",
            soul_name="星野",
            transcript_text="[2026-11-16 21:10] [L1 阿一(ID:u-a)]: 我爱喝乌龙茶",
            umo="qq:FriendMessage:a",
        )
        assert count == 1
        row = await self.db.fetchone(
            "SELECT visibility, source_umo FROM memories WHERE content = '阿一喜欢乌龙茶'"
        )
        assert row["visibility"] == "private"
        assert row["source_umo"] == "qq:FriendMessage:a"

    async def test_extraction_prompt_has_no_hardcoded_user_tier_example(self):
        assert '"user_tier": 3' not in mods.templates.MEMORY_EXTRACT_AND_GRADE_PROMPT


if __name__ == "__main__":
    unittest.main()
