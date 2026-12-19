"""SQLite persistence layer based on aiosqlite (with stdlib sqlite3 fallback) for astrbot_plugin_only_you."""

import json
import os
import sqlite3
import time
from typing import Any, Optional

try:
    import aiosqlite
except ImportError:
    aiosqlite = None

try:  # pragma: no cover - AstrBot runtime dependency only
    from astrbot.api import logger
except ImportError:  # pragma: no cover - offline test fallback
    import logging

    logger = logging.getLogger("onlyyou.db")


#: One-shot migration flag for conservative memory visibility backfill.
MEMORY_VISIBILITY_MIGRATED_KEY = "memory_visibility_migrated_v1"


class DatabaseManager:
    """Async SQLite manager for memories, souls, daily schedules, and user relations."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._conn: Any = None
        self._use_aiosqlite: bool = aiosqlite is not None

    async def initialize(self) -> None:
        """Open connection and initialize schema tables."""
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        if self._use_aiosqlite:
            self._conn = await aiosqlite.connect(self.db_path)
            self._conn.row_factory = aiosqlite.Row
        else:
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row

        await self.execute("PRAGMA journal_mode=WAL;")
        await self.execute("PRAGMA synchronous=NORMAL;")

        # 1. Memories table (exact schema from docs/ARCHITECTURE.md Section 6.1)
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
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
                last_accessed_at INTEGER,
                memory_type TEXT NOT NULL DEFAULT 'episode',
                event_at INTEGER NOT NULL DEFAULT 0,
                embedding_json TEXT NOT NULL DEFAULT '',
                superseded_by INTEGER DEFAULT NULL,
                last_reinforced_at INTEGER NOT NULL DEFAULT 0,
                tier1_since INTEGER NOT NULL DEFAULT 0,
                visibility TEXT NOT NULL DEFAULT 'private',
                source_umo TEXT NOT NULL DEFAULT ''
            );
            """
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_soul_user ON memories(soul_id, user_id);"
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_tier ON memories(memory_tier);"
        )
        # v2.12: RAG / 动态演进的长期记忆字段（幂等迁移，旧库自动补齐）。
        #   memory_type       profile / relationship / state / episode 四类分类
        #   event_at          事件真实发生时间（0 = 未知，回退 created_at 锚点）
        #   embedding_json    SQLite 本地缓存的归一化向量（纯 Python 内积，无外部向量库）
        #   superseded_by     版本替代：旧事实被新记忆取代后指向新记忆 id（归档停用召回）
        #   last_reinforced_at 上次有效召回强化的时间戳（强化冷却防刷）
        await self._ensure_memory_columns()

        # 2. Souls table (caches expanded Persona / custom Roguelite card pools)
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS souls (
                soul_id TEXT PRIMARY KEY,
                persona_hash TEXT NOT NULL,
                profile_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        # Safe idempotent migration for pre-v2.8.1 databases without the monotonic
        # `revision` column (the JSON file is the source of truth; the revision is
        # used to resolve clock rollbacks / manual JSON edits without losing data).
        try:
            columns = await self.fetchall("PRAGMA table_info(souls);")
            column_names = {str(row.get("name") or "") for row in columns or []}
            if "revision" not in column_names:
                await self.execute(
                    "ALTER TABLE souls ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;"
                )
        except Exception:
            pass

        # 3. Daily schedules table (persists DailyScheduleRun per soul_id + date_str)
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_schedules (
                soul_id TEXT NOT NULL,
                date_str TEXT NOT NULL,
                run_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (soul_id, date_str)
            );
            """
        )

        # 4. Users table (tracks three-tier relationships L1/L2/L3 and interaction stats)
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                global_uid TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                nickname TEXT NOT NULL DEFAULT '',
                tier INTEGER NOT NULL DEFAULT 1,
                interaction_count INTEGER NOT NULL DEFAULT 0,
                affinity REAL NOT NULL DEFAULT 0.0,
                platform_ids_json TEXT NOT NULL DEFAULT '[]',
                attitude TEXT NOT NULL DEFAULT '',
                proactive_enabled INTEGER NOT NULL DEFAULT 1,
                aliases_json TEXT NOT NULL DEFAULT '[]',
                updated_at INTEGER NOT NULL
            );
            """
        )
        # Safe migration for existing databases without `nickname` column
        try:
            await self.execute("ALTER TABLE users ADD COLUMN nickname TEXT NOT NULL DEFAULT '';")
        except Exception:
            pass

        # Safe idempotent migration for existing databases without the per-user
        # `attitude` column (v2.6 Phase 2: character-carried tier attitudes were
        # replaced by a single per-user custom attitude).
        try:
            columns = await self.fetchall("PRAGMA table_info(users);")
            column_names = {str(row.get("name") or "") for row in columns or []}
            if "attitude" not in column_names:
                await self.execute(
                    "ALTER TABLE users ADD COLUMN attitude TEXT NOT NULL DEFAULT '';"
                )
            # v2.11: per-user "allow proactive messages" toggle (legacy fallback column;
            # the authoritative value lives in ``user_relations`` when scoped by Soul).
            if "proactive_enabled" not in column_names:
                await self.execute(
                    "ALTER TABLE users ADD COLUMN proactive_enabled INTEGER NOT NULL DEFAULT 1;"
                )
        except Exception:
            pass

        # v2.12: 跨平台 / 多昵称身份归一（曾用名列表），幂等补齐旧库。
        await self._ensure_user_columns()

        # 4b. v2.9: per-Soul relationship state (identity stays in `users`).
        #     One row per (soul_id, global_uid); the legacy users relation columns
        #     remain as a read/write fallback for pre-v2.9 callers.
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS user_relations (
                soul_id TEXT NOT NULL,
                global_uid TEXT NOT NULL,
                tier INTEGER NOT NULL DEFAULT 1,
                interaction_count INTEGER NOT NULL DEFAULT 0,
                affinity REAL NOT NULL DEFAULT 0.0,
                nickname TEXT NOT NULL DEFAULT '',
                attitude TEXT NOT NULL DEFAULT '',
                proactive_enabled INTEGER NOT NULL DEFAULT 1,
                tier_locked INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (soul_id, global_uid)
            );
            """
        )
        # v2.11: per-Soul "allow proactive messages" toggle. Safe idempotent ALTER
        # for databases created before this column existed.
        try:
            columns = await self.fetchall("PRAGMA table_info(user_relations);")
            column_names = {str(row.get("name") or "") for row in columns or []}
            if "proactive_enabled" not in column_names:
                await self.execute(
                    "ALTER TABLE user_relations ADD COLUMN proactive_enabled "
                    "INTEGER NOT NULL DEFAULT 1;"
                )
            # v3.4: manual tier lock flag (Pages / explicit command edits).
            if "tier_locked" not in column_names:
                await self.execute(
                    "ALTER TABLE user_relations ADD COLUMN tier_locked "
                    "INTEGER NOT NULL DEFAULT 0;"
                )
        except Exception:
            pass
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_relations_soul "
            "ON user_relations(soul_id);"
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_relations_uid "
            "ON user_relations(global_uid);"
        )

        # 4c. v3.4: per-Soul read-only AI portraits (user / group). Strictly
        #     isolated from the manually edited `users` / `group_profiles` data.
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS portraits (
                soul_id TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_id TEXT NOT NULL,
                portrait_json TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                sample_count INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (soul_id, target_type, target_id)
            );
            """
        )

        # 5. UMO -> Soul ID explicit routing bindings table (for WebUI Console Module 1)
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS umo_soul_bindings (
                umo TEXT PRIMARY KEY,
                soul_id TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            """
        )

        # 6. Generic plugin settings KV store (plugin-autonomous model config,
        #    default soul routing, migration flags...). Kept out of `AstrBotConfig`
        #    so the platform schema integrity check never deletes undeclared keys.
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS plugin_settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            """
        )
        # One-shot conservative backfill of old memory visibility (flag in
        # plugin_settings; runs after the KV table exists).
        await self._migrate_memory_visibility_once()

        # 7. Surfing video history pool (for WebUI Console Module 5)
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS surfing_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                soul_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                platform TEXT NOT NULL,
                title TEXT NOT NULL,
                author TEXT NOT NULL,
                cover_url TEXT NOT NULL DEFAULT '',
                share_url TEXT NOT NULL DEFAULT '',
                tags_json TEXT NOT NULL DEFAULT '[]',
                hot_comments_json TEXT NOT NULL DEFAULT '[]',
                visual_notes TEXT NOT NULL DEFAULT '',
                score INTEGER NOT NULL DEFAULT 75,
                commentary TEXT NOT NULL DEFAULT '',
                worth_sharing INTEGER NOT NULL DEFAULT 1,
                watched_at INTEGER NOT NULL,
                snapshots_json TEXT NOT NULL DEFAULT '[]',
                danmaku_json TEXT NOT NULL DEFAULT '[]',
                matched_preference TEXT NOT NULL DEFAULT '',
                play_count INTEGER NOT NULL DEFAULT 0,
                like_count INTEGER NOT NULL DEFAULT 0,
                duration_sec INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        # v2.14: 雪碧图 / 弹幕抽样 / 播放点赞 / 命中偏好 / 时长（幂等迁移旧库）。
        await self._ensure_surfing_columns()

        # 8. QQ 空间说说表（Bot 自己发的 + 互动过的好友说说）
        #    ``tid`` 是空间说说的唯一 ID；``is_own`` 区分自己发的与巡访好友看到的。
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS qzone_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                soul_id TEXT NOT NULL,
                tid TEXT NOT NULL,
                author_uin TEXT NOT NULL,
                is_own INTEGER NOT NULL DEFAULT 1,
                source_type TEXT NOT NULL DEFAULT 'PERSONA_MOMENT',
                content TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            """
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_qzone_posts_soul "
            "ON qzone_posts(soul_id, is_own, created_at);"
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_qzone_posts_tid ON qzone_posts(soul_id, tid);"
        )

        # 9. QQ 空间互动幂等记录表（评论 / 点赞 / 已读忽略）
        #    ``comment_id`` + ``action_type`` 是重启后不重复回复同一条评论的唯一真源；
        #    ``tid`` + ``target_uin`` 用于统计单帖单用户往返轮数（防盖楼死循环）。
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS qzone_interactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                soul_id TEXT NOT NULL,
                tid TEXT NOT NULL,
                action_type TEXT NOT NULL,
                target_uin TEXT NOT NULL,
                target_name TEXT NOT NULL DEFAULT '',
                comment_id TEXT NOT NULL DEFAULT '',
                target_content TEXT NOT NULL DEFAULT '',
                bot_reply TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL
            );
            """
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_qzone_interactions_soul "
            "ON qzone_interactions(soul_id, created_at);"
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_qzone_interactions_dedupe "
            "ON qzone_interactions(soul_id, tid, comment_id, action_type);"
        )

        # 10. 表情包元数据表（原图落盘 ``<data dir>/stickers/<soul>/``，
        #     数据库只存相对路径与情绪 / 含义标注，GIF / WebP 动图完整保留）。
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS stickers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                soul_id TEXT NOT NULL,
                file_path TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                emotion TEXT NOT NULL,
                meaning TEXT NOT NULL,
                tags_json TEXT NOT NULL DEFAULT '[]',
                embedding_json TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                use_count INTEGER NOT NULL DEFAULT 0,
                last_used_at INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            """
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_stickers_soul ON stickers(soul_id);"
        )

    async def _table_columns(self, table: str) -> set[str]:
        """Return the existing column names of ``table`` (empty set on failure)."""
        try:
            rows = await self.fetchall(f"PRAGMA table_info({table});")
        except Exception:
            return set()
        return {str(row.get("name") or "") for row in rows or []}

    async def _ensure_column(
        self, table: str, column: str, ddl: str, columns: Optional[set[str]] = None
    ) -> bool:
        """Idempotently ``ALTER TABLE`` one column; returns whether it was added."""
        existing = columns if columns is not None else await self._table_columns(table)
        if column in existing:
            return False
        try:
            await self.execute(f"ALTER TABLE {table} ADD COLUMN {ddl};")
        except Exception:
            # Concurrent ALTER / racing initialisation: a second attempt is a no-op.
            return False
        if columns is not None:
            columns.add(column)
        return True

    async def _ensure_memory_columns(self) -> None:
        """v2.12 幂等迁移 ``memories`` 表的 RAG / 动态演进字段。"""
        columns = await self._table_columns("memories")
        if not columns:
            return
        await self._ensure_column(
            "memories", "memory_type", "memory_type TEXT NOT NULL DEFAULT 'episode'", columns
        )
        await self._ensure_column(
            "memories", "event_at", "event_at INTEGER NOT NULL DEFAULT 0", columns
        )
        await self._ensure_column(
            "memories", "embedding_json", "embedding_json TEXT NOT NULL DEFAULT ''", columns
        )
        await self._ensure_column(
            "memories", "superseded_by", "superseded_by INTEGER DEFAULT NULL", columns
        )
        await self._ensure_column(
            "memories",
            "last_reinforced_at",
            "last_reinforced_at INTEGER NOT NULL DEFAULT 0",
            columns,
        )
        # v2.12: Tier 1 retention start. Set when a memory is created as T1 or
        # downgraded to T1, so a 12-day-old T2 does not become "expired" the moment
        # it is switched to T1. 0 = legacy row -> fall back to created_at.
        await self._ensure_column(
            "memories", "tier1_since", "tier1_since INTEGER NOT NULL DEFAULT 0", columns
        )
        # v3.4: audience visibility + origin session UMO.
        await self._ensure_column(
            "memories",
            "visibility",
            "visibility TEXT NOT NULL DEFAULT 'private'",
            columns,
        )
        await self._ensure_column(
            "memories", "source_umo", "source_umo TEXT NOT NULL DEFAULT ''", columns
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_active "
            "ON memories(soul_id, superseded_by);"
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_type ON memories(memory_type);"
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_visibility "
            "ON memories(soul_id, visibility);"
        )

    async def _migrate_memory_visibility_once(self) -> None:
        """Conservative one-shot backfill of legacy memory visibility.

        Rows already tied to a user stay ``private`` (never leak into groups or
        Qzone); rows with an empty ``user_id`` are the character's own daily
        notes and become ``public_safe``. Idempotent via
        ``plugin_settings["memory_visibility_migrated_v1"]``.
        """
        try:
            already = bool(await self.get_setting(MEMORY_VISIBILITY_MIGRATED_KEY, False))
        except Exception:
            already = False
        if already:
            return
        try:
            await self.execute(
                "UPDATE memories SET visibility = 'public_safe' "
                "WHERE (user_id IS NULL OR TRIM(user_id) = '') "
                "AND (visibility IS NULL OR visibility = '' OR visibility = 'private');"
            )
            await self.execute(
                "UPDATE memories SET visibility = 'private' "
                "WHERE (visibility IS NULL OR TRIM(visibility) = '') "
                "AND user_id IS NOT NULL AND TRIM(user_id) <> '';"
            )
            await self.set_setting(MEMORY_VISIBILITY_MIGRATED_KEY, True)
        except Exception as exc:  # noqa: BLE001 - retry on next startup
            logger.warning(f"[OnlyYou] memory visibility migration failed: {exc}")

    async def _ensure_surfing_columns(self) -> None:
        """v2.14 幂等迁移 ``surfing_history`` 的看片细节字段。

        旧版本只存标题 / 热评 / 观后感；「两阶段立体看片」还需要：
        ``snapshots_json``（官方剧情雪碧图 URL）、``danmaku_json``（高能弹幕抽样）、
        ``matched_preference``（命中的角色冲浪偏好）、``play_count`` / ``like_count``
        （播放点赞元数据）、``duration_sec``（分享时判断能否直发视频）。
        """
        columns = await self._table_columns("surfing_history")
        if not columns:
            return
        await self._ensure_column(
            "surfing_history", "snapshots_json",
            "snapshots_json TEXT NOT NULL DEFAULT '[]'", columns,
        )
        await self._ensure_column(
            "surfing_history", "danmaku_json",
            "danmaku_json TEXT NOT NULL DEFAULT '[]'", columns,
        )
        await self._ensure_column(
            "surfing_history", "matched_preference",
            "matched_preference TEXT NOT NULL DEFAULT ''", columns,
        )
        await self._ensure_column(
            "surfing_history", "play_count",
            "play_count INTEGER NOT NULL DEFAULT 0", columns,
        )
        await self._ensure_column(
            "surfing_history", "like_count",
            "like_count INTEGER NOT NULL DEFAULT 0", columns,
        )
        await self._ensure_column(
            "surfing_history", "duration_sec",
            "duration_sec INTEGER NOT NULL DEFAULT 0", columns,
        )

    async def _ensure_user_columns(self) -> None:
        """v2.12 幂等迁移 ``users`` 表的曾用名列表字段。"""
        columns = await self._table_columns("users")
        if not columns:
            return
        await self._ensure_column(
            "users", "aliases_json", "aliases_json TEXT NOT NULL DEFAULT '[]'", columns
        )

    async def get_setting(self, key: str, default: Any = None) -> Any:
        """Read a JSON value from the generic `plugin_settings` KV table."""
        if not key:
            return default
        row = await self.fetchone(
            "SELECT value_json FROM plugin_settings WHERE key = ?", (str(key),)
        )
        if not row or row.get("value_json") is None:
            return default
        try:
            return json.loads(row["value_json"])
        except Exception:
            return default

    async def set_setting(self, key: str, value: Any) -> None:
        """Upsert a JSON-serialisable value into the generic `plugin_settings` table."""
        if not key:
            return
        payload = json.dumps(value, ensure_ascii=False)
        await self.execute(
            """
            INSERT INTO plugin_settings (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (str(key), payload, int(time.time())),
        )

    async def close(self) -> None:
        """Close the SQLite connection."""
        if self._conn is not None:
            if self._use_aiosqlite:
                await self._conn.close()
            else:
                self._conn.close()
            self._conn = None

    async def execute(self, sql: str, params: tuple = ()) -> int:
        """Execute a write statement and return lastrowid."""
        assert self._conn is not None, "DatabaseManager is not initialized"
        if self._use_aiosqlite:
            async with self._conn.execute(sql, params) as cursor:
                last_id = cursor.lastrowid
            await self._conn.commit()
            return last_id or 0
        else:
            cursor = self._conn.execute(sql, params)
            last_id = cursor.lastrowid
            self._conn.commit()
            return last_id or 0

    async def fetchone(self, sql: str, params: tuple = ()) -> Optional[dict[str, Any]]:
        """Fetch a single row as a dict."""
        assert self._conn is not None, "DatabaseManager is not initialized"
        if self._use_aiosqlite:
            async with self._conn.execute(sql, params) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row is not None else None
        else:
            cursor = self._conn.execute(sql, params)
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    async def fetchall(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        """Fetch all matching rows as a list of dicts."""
        assert self._conn is not None, "DatabaseManager is not initialized"
        if self._use_aiosqlite:
            async with self._conn.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
                return [dict(r) for r in rows]
        else:
            cursor = self._conn.execute(sql, params)
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
