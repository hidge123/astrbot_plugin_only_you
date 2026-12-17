"""QQ 空间主控流水线 (`qzone/pipeline.py`).

职责
----
1. **四类纯文字发说说引擎**（`BUSY_AFTERMATH` / `SURF_THOUGHT` /
   `PERSONA_MOMENT` / `MEMORY_ECHO`）：只在角色启用空间动态、当前处于
   ``BotState.IDLE``、且通过「每日上限 + 冷却间隔 + 触发概率」三重门闸时触发。
2. **巡检一：回复自己说说下的新评论** —— 组装第一层 ``PostThreadContext``
   （原帖锚点 + 本帖评论楼层链 + 评论者关系画像 + 轻量记忆召回），由模型裁决
   ``REPLY`` / ``IGNORE``；``comment_id`` 落盘幂等去重，单帖单用户往返轮数
   上限彻底防盖楼死循环。
3. **巡检二：巡访 ★L3 / ◆L2 好友空间** —— 只处理最近 12 小时内、尚未互动过的
   新说说：默认点赞 + 选择性评论（广告 / 纯转发只赞不评）。
4. **三层上下文桥接**：互动完成后写一行摘要进 ``SessionBuffer`` 的近期空间事件
   槽（第二层，注入聊天 System Prompt），并把有价值的事实沉淀进分级记忆
   （第三层，Tier 1）。

设计约束
--------
* 空间是**公开评论区**：所有互评 Prompt 都带公开场合边界约束，严禁复述私聊隐私。
* 任何网络 / 模型失败都只降级（返回 ``ok=False`` 与可读 message），绝不把异常
  抛给心跳或 Web API。
* 幂等真源是 SQLite：``qzone_posts``（说说）+ ``qzone_interactions``（互动），
  重启后不会重复回复同一条评论，也不会重复给同一条好友说说点赞。
"""

from __future__ import annotations

import random
import re
import time
from datetime import datetime
from typing import Any, Optional

from ..core.character_card import render_card_summary
from ..core.context_budget import SessionBuffer
from ..core.memory_manager import MemoryManager, retrieval_similarity
from ..core.model_hub import ModelHub
from ..core.state_machine import BotState, UserTier
from ..prompts import templates
from .client import (
    QzoneClient,
    QzoneComment,
    QzoneCredentials,
    QzoneFeedItem,
    normalize_uin,
)

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover - offline unit tests / no AstrBot container
    import logging

    logger = logging.getLogger("onlyyou.qzone.pipeline")


#: 四类说说灵感源（顺序即自动选源的优先级）。
QZONE_SOURCE_TYPES = (
    "BUSY_AFTERMATH",
    "SURF_THOUGHT",
    "PERSONA_MOMENT",
    "MEMORY_ECHO",
)

#: 自动选源权重（只在「今天还没用过且有素材」的来源之间分配）：
#: 忙完吐槽 35 / 冲浪有感 30 / 日常碎碎念 20 / 生活感悟 15。
QZONE_SOURCE_WEIGHTS = {
    "BUSY_AFTERMATH": 35,
    "SURF_THOUGHT": 30,
    "MEMORY_ECHO": 15,
    "PERSONA_MOMENT": 20,
}

#: 巡访时只看最近 12 小时内的好友新说说。
FRIEND_FEED_WINDOW_SECONDS = 12 * 3600
#: 单次巡访最多处理几条好友说说（控制网络与 Token 消耗）。
MAX_FEED_ITEMS_PER_ROAM = 6
#: 拉取好友动态流的条数。
FRIEND_FEED_FETCH_LIMIT = 15
#: 单帖评论楼层链最多保留条数。
MAX_THREAD_COMMENTS = 8
#: 空间互评时召回的该用户相关记忆条数上限。
THREAD_MEMORY_LIMIT = 2
#: 自己说说评论巡检的时间窗（48h）与帖子数上限（最新 3 条）。
OWN_POST_WINDOW_SECONDS = 48 * 3600
OWN_POST_CHECK_LIMIT = 3
#: 一次有效空间互动结算的好感度（受同一冷却与每日上限约束）。
QZONE_AFFINITY_GAIN = 0.3
#: 说说正文长度硬上限（空间接口限制 + 产品预期 20~80 字）。
POST_MAX_CHARS = 300
#: 空间评论回复长度上限（产品预期 10~35 字）。
COMMENT_MAX_CHARS = 80

_SOURCE_LABELS = dict(getattr(templates, "QZONE_SOURCE_LABELS", {}) or {})

_PREFIX_RE = re.compile(
    r"^(?:说说|空间说说|QQ\s*空间|动态|内容|正文)\s*[:：]\s*", re.I
)


def _clean_text(value: Any, max_chars: int = 400) -> str:
    if value is None:
        return ""
    return str(value).strip()[:max_chars]


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on", "enable", "enabled"):
            return True
        if text in ("0", "false", "no", "off", "disable", "disabled", ""):
            return False
    return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _fmt_stamp(timestamp: Any) -> str:
    """``1763308800`` -> ``10-12 21:04`` (local time; safe on bad input)."""
    try:
        ts = int(timestamp or 0)
    except (TypeError, ValueError):
        return "时间未知"
    if ts <= 0:
        return "时间未知"
    try:
        return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "时间未知"


def time_period_label(now_dt: Optional[datetime] = None) -> str:
    """Map the current hour into a Chinese day-period label."""
    moment = now_dt or datetime.now()
    hour = moment.hour
    if hour < 5:
        return "凌晨"
    if hour < 8:
        return "清晨"
    if hour < 11:
        return "上午"
    if hour < 13:
        return "中午"
    if hour < 17:
        return "午后"
    if hour < 19:
        return "傍晚"
    if hour < 23:
        return "夜晚"
    return "深夜"


class QzonePipeline:
    """QQ 空间主动发说说 + 空间互动主控流水线。"""

    def __init__(
        self,
        client: QzoneClient,
        model_hub: ModelHub,
        memory_manager: MemoryManager,
        session_buffer: SessionBuffer,
        user_relation: Any,
        db: Any,
        plugin_config: dict[str, Any],
        rng: Optional[random.Random] = None,
    ) -> None:
        self.client = client
        self.model_hub = model_hub
        self.memory_manager = memory_manager
        self.session_buffer = session_buffer
        self.user_relation = user_relation
        self.db = db
        self.plugin_config = plugin_config
        #: Injectable RNG so offline tests can make the probability gate deterministic.
        self.rng = rng or random.Random()

    # ==================================================================
    # 配置
    # ==================================================================
    @property
    def cfg(self) -> dict[str, Any]:
        return self.plugin_config.get("qzone_config", {}) or {}

    def _cfg_int(self, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self.cfg.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def _cfg_bool(self, key: str, default: bool) -> bool:
        return _as_bool(self.cfg.get(key, default), default)

    @property
    def post_cooldown_seconds(self) -> int:
        return self._cfg_int("qzone_post_cooldown_minutes", 360, 0, 1440) * 60

    @property
    def post_daily_max(self) -> int:
        return self._cfg_int("qzone_post_daily_max", 2, 0, 20)

    @property
    def post_trigger_probability(self) -> int:
        return self._cfg_int("qzone_post_trigger_probability", 30, 0, 100)

    @property
    def auto_reply_comments(self) -> bool:
        return self._cfg_bool("qzone_auto_reply_comments", True)

    @property
    def auto_like_friends(self) -> bool:
        return self._cfg_bool("qzone_auto_like_friends", True)

    @property
    def auto_comment_friends(self) -> bool:
        return self._cfg_bool("qzone_auto_comment_friends", True)

    @property
    def max_reply_rounds_per_user(self) -> int:
        return self._cfg_int("qzone_max_reply_rounds_per_user", 2, 1, 10)

    @property
    def roam_cooldown_seconds(self) -> int:
        return self._cfg_int("qzone_roam_cooldown_minutes", 120, 0, 1440) * 60

    @property
    def daily_friend_comment_max(self) -> int:
        return self._cfg_int("qzone_daily_friend_comment_max", 3, 0, 30)

    @property
    def min_interact_tier(self) -> int:
        return self._cfg_int("qzone_interact_min_tier", 2, 1, 3)

    # ==================================================================
    # 角色级开关 / 设置
    # ==================================================================
    @staticmethod
    def _soul_settings(soul: Any) -> dict[str, Any]:
        settings = getattr(soul, "settings", None)
        return settings if isinstance(settings, dict) else {}

    def is_enabled(self, soul: Any) -> bool:
        """Per-Soul ``settings.qzone_enabled`` master switch (default ``False``)."""
        settings = self._soul_settings(soul)
        if "qzone_enabled" not in settings:
            return False
        return _as_bool(settings.get("qzone_enabled"), False)

    @staticmethod
    def _soul_id(soul: Any) -> str:
        return _clean_text(getattr(soul, "soul_id", ""), 120)

    @staticmethod
    def _profile_uid(profile: Any, fallback_uin: str = "") -> str:
        """Canonical global uid of an interaction partner (falls back to QQ uin)."""
        uid = _clean_text(getattr(profile, "global_uid", ""), 120)
        if uid:
            return uid
        return normalize_uin(fallback_uin)

    def _record_qzone_event(
        self,
        soul_id: str,
        text: str,
        *,
        kind: str = "post",
        key: str = "",
        timestamp: Optional[float] = None,
        detail: str = "",
        target_uid: str = "",
        is_public_self: bool = False,
    ) -> None:
        """Bridge one event into the chat summary slot with scene metadata.

        Kept as a small wrapper so older ``SessionBuffer`` signatures remain
        usable offline while the full contract passes ``target_uid`` /
        ``is_public_self`` through.
        """
        kwargs = {
            "kind": kind,
            "key": key,
            "timestamp": timestamp,
            "detail": detail,
        }
        try:
            self.session_buffer.record_qzone_event(
                soul_id,
                text,
                target_uid=target_uid,
                is_public_self=is_public_self,
                **kwargs,
            )
        except TypeError:
            self.session_buffer.record_qzone_event(soul_id, text, **kwargs)

    # ==================================================================
    # SQLite 读写（幂等真源）
    # ==================================================================
    @staticmethod
    def _today_start(now: float) -> int:
        moment = datetime.fromtimestamp(now)
        return int(moment.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

    async def _count_posts_today(self, soul_id: str, now: float) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM qzone_posts "
            "WHERE soul_id = ? AND is_own = 1 AND created_at >= ?",
            (soul_id, self._today_start(now)),
        )
        return _as_int((row or {}).get("n"), 0)

    async def _last_own_post_ts(self, soul_id: str) -> float:
        row = await self.db.fetchone(
            "SELECT MAX(created_at) AS ts FROM qzone_posts "
            "WHERE soul_id = ? AND is_own = 1",
            (soul_id,),
        )
        return float(_as_int((row or {}).get("ts"), 0) or 0.0)

    async def _posted_sources_today(self, soul_id: str, now: float) -> set[str]:
        rows = await self.db.fetchall(
            "SELECT DISTINCT source_type FROM qzone_posts "
            "WHERE soul_id = ? AND is_own = 1 AND created_at >= ?",
            (soul_id, self._today_start(now)),
        )
        return {
            _clean_text((row or {}).get("source_type"), 40).upper()
            for row in rows or []
            if (row or {}).get("source_type")
        }

    async def _count_friend_comments_today(self, soul_id: str, now: float) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM qzone_interactions "
            "WHERE soul_id = ? AND action_type = 'COMMENT_FEED' AND created_at >= ?",
            (soul_id, self._today_start(now)),
        )
        return _as_int((row or {}).get("n"), 0)

    async def _last_roam_ts(self, soul_id: str) -> float:
        row = await self.db.fetchone(
            "SELECT MAX(created_at) AS ts FROM qzone_interactions "
            "WHERE soul_id = ? AND action_type IN ('LIKE_FEED', 'COMMENT_FEED')",
            (soul_id,),
        )
        return float(_as_int((row or {}).get("ts"), 0) or 0.0)

    async def _seen_comment_ids(self, soul_id: str, tid: str) -> set[str]:
        rows = await self.db.fetchall(
            "SELECT comment_id FROM qzone_interactions "
            "WHERE soul_id = ? AND tid = ? AND comment_id != ''",
            (soul_id, tid),
        )
        return {
            _clean_text((row or {}).get("comment_id"), 80)
            for row in rows or []
            if (row or {}).get("comment_id")
        }

    async def _reply_rounds(self, soul_id: str, tid: str, uin: str) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM qzone_interactions "
            "WHERE soul_id = ? AND tid = ? AND target_uin = ? "
            "AND action_type = 'REPLY_COMMENT'",
            (soul_id, tid, _clean_text(uin, 40)),
        )
        return _as_int((row or {}).get("n"), 0)

    async def _interaction_exists(
        self, soul_id: str, tid: str, action_types: tuple[str, ...]
    ) -> bool:
        if not action_types:
            return False
        placeholders = ",".join("?" for _ in action_types)
        row = await self.db.fetchone(
            f"SELECT id FROM qzone_interactions WHERE soul_id = ? AND tid = ? "
            f"AND action_type IN ({placeholders}) LIMIT 1",
            (soul_id, tid, *action_types),
        )
        return row is not None

    async def _insert_post(
        self,
        soul_id: str,
        tid: str,
        author_uin: str,
        is_own: bool,
        source_type: str,
        content: str,
        created_at: Optional[int] = None,
    ) -> int:
        if not soul_id or not tid:
            return 0
        return await self.db.execute(
            "INSERT INTO qzone_posts "
            "(soul_id, tid, author_uin, is_own, source_type, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                soul_id,
                _clean_text(tid, 120),
                normalize_uin(author_uin),
                1 if is_own else 0,
                _clean_text(source_type, 40).upper() or "PERSONA_MOMENT",
                _clean_text(content, POST_MAX_CHARS),
                int(created_at if created_at is not None else time.time()),
            ),
        )

    async def _record_interaction(
        self,
        soul_id: str,
        tid: str,
        action_type: str,
        target_uin: str,
        target_name: str = "",
        comment_id: str = "",
        target_content: str = "",
        bot_reply: str = "",
        created_at: Optional[int] = None,
    ) -> int:
        return await self.db.execute(
            "INSERT INTO qzone_interactions "
            "(soul_id, tid, action_type, target_uin, target_name, comment_id, "
            "target_content, bot_reply, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                soul_id,
                _clean_text(tid, 120),
                _clean_text(action_type, 40).upper(),
                normalize_uin(target_uin),
                _clean_text(target_name, 60),
                _clean_text(comment_id, 80),
                _clean_text(target_content, POST_MAX_CHARS),
                _clean_text(bot_reply, COMMENT_MAX_CHARS),
                int(created_at if created_at is not None else time.time()),
            ),
        )

    # ==================================================================
    # 关系画像 / QQ 号互通
    # ==================================================================
    def _soul_platform_ids(self, soul: Any) -> list[str]:
        return [
            _clean_text(item, 80)
            for item in (getattr(soul, "bound_platforms", None) or [])
            if _clean_text(item, 80)
        ]

    async def _profile_for_uin(self, soul: Any, uin: Any) -> Any:
        """Resolve a commenter / friend's ``UserProfile`` from their QQ number."""
        qq = normalize_uin(uin)
        if not qq or self.user_relation is None:
            return None
        soul_id = self._soul_id(soul)
        accounts = [f"{pid}:{qq}" for pid in self._soul_platform_ids(soul)] or [qq]
        for account in accounts:
            try:
                profile = await self.user_relation.get_user(account, soul_id=soul_id)
            except Exception as exc:  # noqa: BLE001 - lookup is best effort
                logger.debug(f"[OnlyYou] qzone profile lookup failed: {exc}")
                profile = None
            if profile is not None:
                return profile
        # Fallback: the identity may exist without a per-Soul relation row yet.
        try:
            profiles = await self.user_relation.list_users(soul_id=soul_id)
        except Exception:  # noqa: BLE001
            profiles = []
        for profile in profiles or []:
            for account in getattr(profile, "platform_ids", None) or []:
                text = _clean_text(account, 120)
                if text == qq or text.endswith(":" + qq):
                    return profile
        return None

    def _uin_for_profile(self, soul: Any, profile: Any) -> str:
        """Extract the friend's QQ number from their platform accounts."""
        if profile is None:
            return ""
        platform_ids = set(self._soul_platform_ids(soul))
        candidates = list(getattr(profile, "platform_ids", None) or [])
        for account in candidates:
            text = _clean_text(account, 120)
            if ":" not in text:
                continue
            platform_id, native = text.split(":", 1)
            if platform_ids and platform_id not in platform_ids:
                continue
            qq = normalize_uin(native)
            if qq:
                return qq
        for account in candidates:
            text = _clean_text(account, 120)
            if text.isdigit():
                return text
        return ""

    # ==================================================================
    # 模型调用（TypeError 安全的 per-Soul 路由）
    # ==================================================================
    async def _call_text(self, prompt: str, soul: Any, role: str = "main") -> str:
        hub = self.model_hub
        if hub is None:
            return ""
        soul_id = self._soul_id(soul)
        try:
            if soul_id:
                return await hub.call_llm_text(prompt=prompt, role=role, soul_id=soul_id)
            return await hub.call_llm_text(prompt=prompt, role=role)
        except TypeError:
            try:
                return await hub.call_llm_text(prompt=prompt, role=role)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] qzone llm text failed: {exc}")
                return ""
        except Exception as exc:  # noqa: BLE001 - never break the pipeline
            logger.debug(f"[OnlyYou] qzone llm text failed: {exc}")
            return ""

    async def _call_json(self, prompt: str, soul: Any, role: str = "decision") -> Any:
        hub = self.model_hub
        if hub is None:
            return None
        soul_id = self._soul_id(soul)
        try:
            if soul_id:
                return await hub.call_llm_json(
                    prompt=prompt, role=role, default=None, soul_id=soul_id
                )
            return await hub.call_llm_json(prompt=prompt, role=role, default=None)
        except TypeError:
            try:
                return await hub.call_llm_json(prompt=prompt, role=role, default=None)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] qzone llm json failed: {exc}")
                return None
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] qzone llm json failed: {exc}")
            return None

    # ==================================================================
    # 文本归一化
    # ==================================================================
    @staticmethod
    def normalize_generated_text(text: Any, max_chars: int = 120) -> str:
        """Strip markdown / quotes / 「说说：」prefixes from a generated post."""
        value = str(text or "").strip()
        if not value:
            return ""
        value = re.sub(r"```[a-zA-Z]*", "", value).strip()
        lines = [line.strip() for line in value.splitlines() if line.strip()]
        value = lines[0] if lines else ""
        value = value.strip("「」『』\"'“”‘’ ")
        value = _PREFIX_RE.sub("", value).strip()
        value = value.strip("「」『』\"'“”‘’ ")
        value = re.sub(r"\s+", " ", value).strip()
        return value[: max(1, int(max_chars))]

    # ==================================================================
    # 三层上下文：第一层 PostThreadContext
    # ==================================================================
    def _render_thread_chain(
        self,
        comments: list[QzoneComment],
        target: Optional[QzoneComment],
        bot_uin: str,
    ) -> str:
        """Render the post's comment floors, marking the reply target."""
        lines: list[str] = []
        for comment in list(comments or [])[-MAX_THREAD_COMMENTS:]:
            if bot_uin and comment.uin == bot_uin:
                who = "你（Bot）"
            else:
                who = _clean_text(comment.name, 40) or f"QQ {comment.uin}"
            marker = "▶ " if target is not None and comment.comment_id == target.comment_id else "  "
            lines.append(f"{marker}[{_fmt_stamp(comment.created_at)}] {who}：{comment.content}")
        return "\n".join(lines) if lines else "（这条说说下暂时还没有评论）"

    async def _recall_thread_memories(
        self, soul: Any, query_text: str, profile: Any
    ) -> str:
        """Recall up to 2 memories relevant to this user + this thread."""
        memory_manager = self.memory_manager
        if memory_manager is None or not getattr(memory_manager, "enabled", False):
            return ""
        soul_id = self._soul_id(soul)
        user_uid = _clean_text(getattr(profile, "global_uid", ""), 120) or None
        try:
            candidates = await memory_manager.retrieve_candidates(
                soul_id=soul_id,
                user_id=user_uid,
                limit=24,
                scene="public_safe",
            )
        except Exception as exc:  # noqa: BLE001 - recall is best effort
            logger.debug(f"[OnlyYou] qzone thread recall failed: {exc}")
            return ""
        try:
            threshold = float(
                self.plugin_config.get("memory_and_context_config", {}).get(
                    "min_recall_score", 0.38
                )
            )
        except (TypeError, ValueError, AttributeError):
            threshold = 0.38
        scored: list[tuple[float, Any]] = []
        for memory in candidates or []:
            try:
                score = retrieval_similarity(
                    query_text,
                    getattr(memory, "content", ""),
                    getattr(memory, "keywords", ""),
                )
            except Exception:  # noqa: BLE001
                continue
            if score >= threshold:
                scored.append((score, memory))
        scored.sort(key=lambda item: item[0], reverse=True)
        lines = [
            f"- {getattr(memory, 'content', '')}"
            for _score, memory in scored[:THREAD_MEMORY_LIMIT]
        ]
        return "\n".join(lines) if lines else "（暂时没有与 Ta 特别相关的记忆）"

    def _target_profile_text(self, profile: Any) -> dict[str, str]:
        """Tier label / nickname / attitude of the reply target (safe defaults)."""
        if profile is None:
            return {
                "tier_label": UserTier.L1_NORMAL.label,
                "nickname": "默认自然称呼",
                "attitude": "按关系等级与你的人设性格自然相处",
            }
        tier = getattr(profile, "tier", None)
        return {
            "tier_label": _clean_text(getattr(tier, "label", ""), 40)
            or UserTier.L1_NORMAL.label,
            "nickname": _clean_text(getattr(profile, "nickname", ""), 60)
            or "默认自然称呼",
            "attitude": _clean_text(getattr(profile, "attitude", ""), 200)
            or "按关系等级与你的人设性格自然相处",
        }

    # ==================================================================
    # 四类说说素材 + 生成
    # ==================================================================
    def _pick_busy_material(self, run: Any) -> Optional[dict[str, str]]:
        if run is None:
            return None
        try:
            slots = list(getattr(run, "settled_busy_results", lambda: [])() or [])
        except Exception:  # noqa: BLE001 - malformed run must not break posting
            slots = []
        candidates = [
            slot
            for slot in slots
            if _clean_text(getattr(slot, "completion_result", ""), 200)
        ]
        if not candidates:
            return None
        slot = candidates[-1]
        return {
            "task_title": _clean_text(getattr(slot, "title", ""), 80) or "手头的正事",
            "completion_result": _clean_text(
                getattr(slot, "completion_result", ""), 200
            ),
        }

    async def _pick_surf_material(self, soul_id: str) -> Optional[dict[str, Any]]:
        try:
            rows = await self.db.fetchall(
                "SELECT video_id, title, author, commentary, visual_notes, score "
                "FROM surfing_history WHERE soul_id = ? AND score >= 85 "
                "ORDER BY watched_at DESC LIMIT 8",
                (soul_id,),
            )
        except Exception as exc:  # noqa: BLE001 - old DB without the table
            logger.debug(f"[OnlyYou] qzone surf material query failed: {exc}")
            return None
        rows = [row for row in rows or [] if _clean_text(row.get("title"), 120)]
        if not rows:
            return None
        row = self.rng.choice(rows[:5])
        return {
            "video_id": _clean_text(row.get("video_id"), 120),
            "video_title": _clean_text(row.get("title"), 120),
            "video_author": _clean_text(row.get("author"), 60) or "某位 UP 主",
            "video_commentary": _clean_text(row.get("commentary"), 200)
            or "看得挺上头",
            "visual_notes": _clean_text(row.get("visual_notes"), 200) or "画面挺有梗",
        }

    async def _contact_identity_names(self, soul_id: str) -> list[str]:
        """Display names / nicknames / aliases of the current Soul's contacts.

        Used for deterministic leak validation of ``public_safe`` material fed to
        ``MEMORY_ECHO``. Strictly scoped to ``soul_id`` (never a global user list).
        """
        lister = (
            getattr(self.user_relation, "list_users", None)
            if self.user_relation is not None
            else None
        )
        if not callable(lister):
            return []
        try:
            profiles = await lister(soul_id=soul_id)
        except TypeError:
            # Legacy relation managers without soul scoping: validation is not
            # possible, and we must not fall back to a global list.
            return []
        except Exception as exc:  # noqa: BLE001 - validation is best effort
            logger.debug(f"[OnlyYou] qzone contact listing failed: {exc}")
            return []
        names: set[str] = set()
        for profile in profiles or []:
            for attr in ("display_name", "nickname"):
                name = _clean_text(getattr(profile, attr, ""), 80).casefold()
                if name:
                    names.add(name)
            aliases = getattr(profile, "aliases", None) or []
            if isinstance(aliases, str):
                aliases = [aliases]
            for alias in aliases:
                name = _clean_text(alias, 80).casefold()
                if name:
                    names.add(name)
        return sorted(names, key=lambda item: (-len(item), item))

    @staticmethod
    def _mentions_any_contact(text: str, names: list[str]) -> bool:
        folded = str(text or "").casefold()
        return any(name and name in folded for name in names)

    async def _pick_memory_material(self, soul_id: str) -> Optional[dict[str, str]]:
        """Pick a compliant memory for ``MEMORY_ECHO``.

        Only ``visibility='public_safe'`` memories are eligible. Any candidate
        containing a contact display name / nickname / alias is deterministically
        rejected with a warning; there is no cross-user or global memory sampling.
        """
        try:
            rows = await self.db.fetchall(
                "SELECT content, keywords FROM memories "
                "WHERE soul_id = ? AND memory_tier = 2 AND superseded_by IS NULL "
                "AND visibility = 'public_safe' "
                "ORDER BY vitality DESC, created_at DESC LIMIT 12",
                (soul_id,),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] qzone memory material query failed: {exc}")
            return None
        contact_names = await self._contact_identity_names(soul_id)
        compliant: list[dict[str, str]] = []
        for row in rows or []:
            content = _clean_text(row.get("content"), 200)
            if not content:
                continue
            haystack = f"{content} {_clean_text(row.get('keywords'), 200)}"
            if contact_names and self._mentions_any_contact(haystack, contact_names):
                logger.warning(
                    "[OnlyYou] Qzone MEMORY_ECHO skipped public_safe memory: "
                    f"contact name/alias detected (soul={soul_id})"
                )
                continue
            compliant.append({"memory_content": content})
        if not compliant:
            return None
        return self.rng.choice(compliant[:6])

    async def _auto_source_type(
        self, soul_id: str, run: Any, posted_today: set[str]
    ) -> str:
        """Pick an inspiration source by weight among those with unused material.

        四类素材按权重随机（忙完 35 / 冲浪 30 / 日常 20 / 感悟 15），不再让
        「当天有繁忙成果」一票否决其它主题（旧逻辑会连续多天只发忙完吐槽）。
        当天已经用过的来源直接排除，``PERSONA_MOMENT`` 永远可选作为兜底。
        """
        available: list[str] = []
        if "BUSY_AFTERMATH" not in posted_today and self._pick_busy_material(run):
            available.append("BUSY_AFTERMATH")
        if "SURF_THOUGHT" not in posted_today and await self._pick_surf_material(soul_id):
            available.append("SURF_THOUGHT")
        if "MEMORY_ECHO" not in posted_today and await self._pick_memory_material(soul_id):
            available.append("MEMORY_ECHO")
        # PERSONA_MOMENT never runs out of material (pure persona + current time).
        available.append("PERSONA_MOMENT")
        weights = [QZONE_SOURCE_WEIGHTS.get(item, 10) for item in available]
        try:
            return self.rng.choices(available, weights=weights, k=1)[0]
        except (ValueError, TypeError):  # pragma: no cover - defensive
            return available[-1]

    def _soul_summary(self, soul: Any) -> str:
        try:
            return render_card_summary(getattr(soul, "card", None) or {}, 600)
        except Exception:  # noqa: BLE001 - summary is optional
            return ""

    async def _generate_post_text(
        self,
        soul: Any,
        source_type: str,
        run: Any = None,
        current_slot: Any = None,
    ) -> tuple[str, bool, str]:
        """Return ``(text, used_fallback, effective_source_type)``.

        Missing material or a failed model call returns an empty text with a
        warning; the pipeline never fabricates deterministic fallback prose.
        ``used_fallback`` is kept in the tuple for backward compatibility and is
        always ``False`` now.
        """
        soul_id = self._soul_id(soul)
        now_dt = datetime.now()
        current_time = now_dt.strftime("%H:%M")
        slot_title = _clean_text(getattr(current_slot, "title", ""), 80) or "发呆闲逛"
        soul_name = _clean_text(getattr(soul, "name", ""), 60) or "OnlyYou"
        archetype = _clean_text(getattr(soul, "archetype", ""), 200) or "有生活气息的普通网友"
        speaking_style = _clean_text(getattr(soul, "speaking_style", ""), 200) or "自然口语短句"

        prompt = ""
        skip_reason = ""
        if source_type == "BUSY_AFTERMATH":
            material = self._pick_busy_material(run)
            if material:
                prompt = templates.QZONE_POST_BUSY_AFTERMATH_PROMPT.format(
                    soul_name=soul_name,
                    archetype=archetype,
                    speaking_style=speaking_style,
                    current_time=current_time,
                    task_title=material["task_title"],
                    completion_result=material["completion_result"],
                )
            else:
                skip_reason = "no settled BUSY_TASK material"
        elif source_type == "SURF_THOUGHT":
            material = await self._pick_surf_material(soul_id)
            if material:
                prompt = templates.QZONE_POST_SURF_THOUGHT_PROMPT.format(
                    soul_name=soul_name,
                    speaking_style=speaking_style,
                    current_time=current_time,
                    video_title=material["video_title"],
                    video_author=material["video_author"],
                    video_commentary=material["video_commentary"],
                    visual_notes=material["visual_notes"],
                )
            else:
                skip_reason = "no high-score SURF material"
        elif source_type == "MEMORY_ECHO":
            material = await self._pick_memory_material(soul_id)
            if material:
                prompt = templates.QZONE_POST_MEMORY_ECHO_PROMPT.format(
                    soul_name=soul_name,
                    archetype=archetype,
                    speaking_style=speaking_style,
                    current_time=current_time,
                    memory_content=material["memory_content"],
                )
            else:
                skip_reason = "no compliant public_safe memory material"
        elif source_type == "PERSONA_MOMENT":
            prompt = templates.QZONE_POST_PERSONA_MOMENT_PROMPT.format(
                soul_name=soul_name,
                archetype=archetype,
                speaking_style=speaking_style,
                current_time=current_time,
                time_period=time_period_label(now_dt),
                current_slot_title=slot_title,
                soul_summary=self._soul_summary(soul) or "（角色卡暂无摘要）",
            )
        else:
            skip_reason = f"unknown source type {source_type}"
        if not prompt:
            logger.warning(
                f"[OnlyYou] Qzone post skipped: {skip_reason or 'no compliant material'} "
                f"(source={source_type}, soul={soul_id})"
            )
            return "", False, source_type

        raw = await self._call_text(prompt, soul, role="main")
        text = self.normalize_generated_text(raw, 120)
        if not text:
            logger.warning(
                "[OnlyYou] Qzone post skipped: model returned empty text "
                f"(source={source_type}, soul={soul_id})"
            )
            return "", False, source_type
        return text, False, source_type

    async def draft_post(
        self,
        soul: Any,
        run: Any = None,
        current_slot: Any = None,
        source_type: str = "",
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        """Draft one text-only Qzone post (does not publish, does not consume gates)."""
        now_ts = float(now if now is not None else time.time())
        soul_id = self._soul_id(soul)
        requested = _clean_text(source_type, 40).upper()
        if requested not in QZONE_SOURCE_TYPES:
            posted_today = await self._posted_sources_today(soul_id, now_ts)
            requested = await self._auto_source_type(soul_id, run, posted_today)
        text, used_fallback, effective_source = await self._generate_post_text(
            soul, requested, run=run, current_slot=current_slot
        )
        draft = {
            "source_type": effective_source,
            "source_label": _SOURCE_LABELS.get(effective_source, effective_source),
            "content": text,
            "chars": len(text),
            "fallback": used_fallback,
            "skipped": not text,
        }
        if not text:
            draft["message"] = "没有合规素材或模型未生成内容，已跳过本次发说说"
        return draft

    # ==================================================================
    # 发说说 / 删说说
    # ==================================================================
    async def publish_gate(
        self, soul_id: str, now: Optional[float] = None
    ) -> tuple[bool, str, dict[str, Any]]:
        """Daily cap + cooldown gate for **automatic** posting (probability separate)."""
        now_ts = float(now if now is not None else time.time())
        posts_today = await self._count_posts_today(soul_id, now_ts)
        last_ts = await self._last_own_post_ts(soul_id)
        cooldown = self.post_cooldown_seconds
        wait_seconds = max(0.0, cooldown - max(0.0, now_ts - last_ts)) if cooldown else 0.0
        info = {
            "posts_today": posts_today,
            "daily_max": self.post_daily_max,
            "last_post_at": int(last_ts),
            "cooldown_minutes": cooldown // 60,
            "next_post_in_minutes": int(round(wait_seconds / 60.0)),
            "trigger_probability": self.post_trigger_probability,
        }
        if self.post_daily_max > 0 and posts_today >= self.post_daily_max:
            return False, f"今日发说说已达上限（{posts_today}/{self.post_daily_max}）", info
        if cooldown > 0 and wait_seconds > 0:
            return False, f"发说说冷却中（还需约 {int(round(wait_seconds / 60.0))} 分钟）", info
        return True, "", info

    async def publish_post(
        self,
        soul: Any,
        content: str,
        source_type: str = "MANUAL",
        run: Any = None,
        current_slot: Any = None,
        credentials: Optional[QzoneCredentials] = None,
        force: bool = True,
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        """Publish one text-only post. ``force=False`` applies the heartbeat gates."""
        soul_id = self._soul_id(soul)
        if not self.is_enabled(soul):
            return {"ok": False, "skipped": True, "message": "当前角色的空间动态总开关已关闭"}
        text = self.normalize_generated_text(content, POST_MAX_CHARS)
        if not text:
            return {"ok": False, "message": "说说正文为空，未发布"}
        now_ts = float(now if now is not None else time.time())
        if not force:
            allowed, reason, _info = await self.publish_gate(soul_id, now_ts)
            if not allowed:
                return {"ok": False, "skipped": True, "message": reason}
        # ---- 通道一：协议端直发（NapCat send_qzone_msg，免 Cookie） ----
        tid = ""
        via = ""
        author_uin = ""
        onebot = {"bound": False, "can_post": False}
        try:
            onebot = await self.client.onebot_status(soul)
        except Exception as exc:  # noqa: BLE001 - discovery is best effort
            logger.debug(f"[OnlyYou] qzone onebot status failed: {exc}")
        if onebot.get("can_post") is not False:
            onebot_tid = await self.client.publish_via_onebot(soul, text)
            if onebot_tid:
                tid = onebot_tid
                via = "onebot"
                author_uin = _clean_text(onebot.get("uin"), 40) or await self.client.onebot_uin(soul)
                logger.info("[OnlyYou] Qzone post published via OneBot send_qzone_msg")
        # ---- 通道二：Web Cookie 回退 ----
        if not tid:
            if credentials is None:
                credentials = await self.client.resolve_credentials(soul)
            if credentials is not None and credentials.ready:
                tid = await self.client.publish_emotion(text, credentials) or ""
                if tid:
                    via = "cookie"
                    author_uin = credentials.uin
            if not tid:
                if onebot.get("bound") and onebot.get("can_post") is False:
                    message = (
                        "发布失败：协议端不支持空间直发，且未获取到可用的 QQ 空间凭证"
                        f"（{(credentials.error if credentials else '') or '未配置'}）"
                    )
                else:
                    message = (
                        (credentials.error if credentials else "")
                        or "发布到 QQ 空间失败（协议端与 Cookie 均不可用）"
                    )
                return {"ok": False, "message": message}
        source = _clean_text(source_type, 40).upper() or "MANUAL"
        await self._insert_post(
            soul_id, tid, author_uin, True, source, text, int(now_ts)
        )
        try:
            self._record_qzone_event(
                soul_id,
                f"你发了说说：「{text[:60]}」",
                kind="post",
                key=tid,
                timestamp=now_ts,
                target_uid="",
                is_public_self=True,
            )
        except Exception as exc:  # noqa: BLE001 - bridge is best effort
            logger.debug(f"[OnlyYou] qzone event record failed: {exc}")
        try:
            await self.memory_manager.add_memory(
                soul_id=soul_id,
                content=f"我在QQ空间发了说说：{text}",
                keywords="QQ空间,说说,近况",
                importance=3,
                memory_tier=1,
                memory_type="episode",
                visibility="public_safe",
                source_umo="",
            )
        except Exception as exc:  # noqa: BLE001 - memory is best effort
            logger.debug(f"[OnlyYou] qzone post memory failed: {exc}")
        return {
            "ok": True,
            "tid": tid,
            "via": via,
            "source_type": source,
            "source_label": _SOURCE_LABELS.get(source, source),
            "content": text,
            "message": (
                "已通过协议端直发到 QQ 空间"
                if via == "onebot"
                else "已发布到 QQ 空间"
            ),
        }

    async def delete_post(
        self,
        soul: Any,
        tid: str,
        credentials: Optional[QzoneCredentials] = None,
    ) -> dict[str, Any]:
        """Delete one post remotely (best effort) and always drop the local rows."""
        soul_id = self._soul_id(soul)
        post_id = _clean_text(tid, 120)
        if not post_id:
            return {"ok": False, "message": "缺少说说 tid"}
        row = await self.db.fetchone(
            "SELECT tid FROM qzone_posts WHERE soul_id = ? AND tid = ? LIMIT 1",
            (soul_id, post_id),
        )
        if row is None:
            return {"ok": False, "message": "本地记录里没有这条说说"}
        remote_deleted = False
        via = ""
        # ---- 通道一：协议端直删（NapCat delete_qzone_msg，免 Cookie） ----
        onebot = {"bound": False, "can_delete": False}
        try:
            onebot = await self.client.onebot_status(soul)
        except Exception as exc:  # noqa: BLE001 - discovery is best effort
            logger.debug(f"[OnlyYou] qzone onebot status failed: {exc}")
        if onebot.get("can_delete") is not False:
            if await self.client.delete_via_onebot(soul, post_id):
                remote_deleted = True
                via = "onebot"
                logger.info("[OnlyYou] Qzone post deleted via OneBot delete_qzone_msg")
        # ---- 通道二：Web Cookie 回退 ----
        if not remote_deleted:
            if credentials is None:
                credentials = await self.client.resolve_credentials(soul)
            if credentials is not None and credentials.ready:
                if await self.client.delete_emotion(post_id, credentials):
                    remote_deleted = True
                    via = "cookie"
        await self.db.execute(
            "DELETE FROM qzone_posts WHERE soul_id = ? AND tid = ?", (soul_id, post_id)
        )
        await self.db.execute(
            "DELETE FROM qzone_interactions WHERE soul_id = ? AND tid = ?",
            (soul_id, post_id),
        )
        try:
            self.session_buffer.remove_qzone_event(soul_id, post_id)
        except Exception:  # noqa: BLE001 - best effort
            pass
        if via == "onebot":
            message = "已通过协议端删除说说与本地记录"
        elif remote_deleted:
            message = "已删除说说与本地记录"
        else:
            message = (
                "已删除本地记录（线上删除未确认：协议端与 Cookie 均不可用，"
                "可在空间手动删除）"
            )
        return {
            "ok": True,
            "tid": post_id,
            "remote_deleted": remote_deleted,
            "via": via,
            "message": message,
        }

    # ==================================================================
    # 巡检一：回复自己说说下的新评论
    # ==================================================================
    async def _recent_own_posts(
        self, soul_id: str, now: float, limit: int = OWN_POST_CHECK_LIMIT
    ) -> list[dict[str, Any]]:
        return await self.db.fetchall(
            "SELECT * FROM qzone_posts WHERE soul_id = ? AND is_own = 1 "
            "AND created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (soul_id, int(now - OWN_POST_WINDOW_SECONDS), int(limit)),
        )

    async def _decide_comment_reply(
        self,
        soul: Any,
        post: dict[str, Any],
        comments: list[QzoneComment],
        target: QzoneComment,
        profile: Any,
        rounds_used: int,
        credentials: QzoneCredentials,
    ) -> dict[str, str]:
        """Ask the model whether (and how) to reply to one comment."""
        profile_text = self._target_profile_text(profile)
        query_text = f"{post.get('content', '')} {target.content}"
        memories_text = await self._recall_thread_memories(soul, query_text, profile)
        prompt = templates.QZONE_COMMENT_REPLY_PROMPT.format(
            soul_name=_clean_text(getattr(soul, "name", ""), 60) or "OnlyYou",
            speaking_style=_clean_text(getattr(soul, "speaking_style", ""), 200)
            or "自然口语短句",
            boundary_block=templates.QZONE_THREAD_BOUNDARY_PROMPT,
            post_time=_fmt_stamp(post.get("created_at")),
            post_content=_clean_text(post.get("content"), POST_MAX_CHARS),
            thread_chain=self._render_thread_chain(comments, target, credentials.uin),
            target_commenter=_clean_text(target.name, 60)
            or f"QQ {target.uin}",
            target_tier=profile_text["tier_label"],
            target_nickname=profile_text["nickname"],
            target_attitude=profile_text["attitude"],
            target_comment=_clean_text(target.content, POST_MAX_CHARS),
            rounds_used=int(rounds_used),
            rounds_max=self.max_reply_rounds_per_user,
            memories_text=memories_text,
        )
        data = await self._call_json(prompt, soul, role="decision")
        if not isinstance(data, dict):
            return {"decision": "IGNORE", "reply": "", "reason": "决策模型不可用"}
        decision = _clean_text(data.get("decision"), 20).upper()
        reply = self.normalize_generated_text(data.get("reply"), COMMENT_MAX_CHARS)
        reason = _clean_text(data.get("reason"), 60)
        if decision != "REPLY" or not reply:
            return {"decision": "IGNORE", "reply": "", "reason": reason or "话题已收尾"}
        return {"decision": "REPLY", "reply": reply, "reason": reason}

    async def check_and_reply_own_post_comments(
        self,
        soul: Any,
        credentials: Optional[QzoneCredentials] = None,
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        """Patrol the Soul's own posts (48h / latest 3) and reply to new comments."""
        stats: dict[str, Any] = {
            "ok": True,
            "checked_posts": 0,
            "replied": 0,
            "ignored": 0,
            "failed": 0,
            "skipped": 0,
            "message": "",
        }
        soul_id = self._soul_id(soul)
        if not self.is_enabled(soul):
            stats.update(ok=False, message="当前角色的空间动态总开关已关闭")
            return stats
        now_ts = float(now if now is not None else time.time())
        if credentials is None:
            credentials = await self.client.resolve_credentials(soul)
        if credentials is None or not credentials.ready:
            stats.update(
                ok=False,
                message=(credentials.error if credentials else "") or "未获取到 QQ 空间凭证",
            )
            return stats
        posts = await self._recent_own_posts(soul_id, now_ts)
        if not posts:
            stats["message"] = "最近 48 小时没有发布过说说"
            return stats
        for post in posts:
            stats["checked_posts"] += 1
            tid = _clean_text(post.get("tid"), 120)
            host_uin = _clean_text(post.get("author_uin"), 40) or credentials.uin
            try:
                comments = await self.client.fetch_post_detail_and_comments(
                    host_uin, tid, credentials
                )
            except Exception as exc:  # noqa: BLE001 - one post must not stop the patrol
                logger.debug(f"[OnlyYou] qzone fetch comments failed: {exc}")
                comments = []
            if not comments:
                continue
            seen = await self._seen_comment_ids(soul_id, tid)
            for comment in comments:
                if not comment.is_valid:
                    continue
                if credentials.uin and comment.uin == credentials.uin:
                    continue  # never reply to the bot's own floor
                if comment.comment_id in seen:
                    continue
                seen.add(comment.comment_id)
                profile = await self._profile_for_uin(soul, comment.uin)
                rounds_used = await self._reply_rounds(soul_id, tid, comment.uin)
                if rounds_used >= self.max_reply_rounds_per_user:
                    await self._record_interaction(
                        soul_id,
                        tid,
                        "IGNORE_COMMENT",
                        comment.uin,
                        _clean_text(comment.name, 60),
                        comment.comment_id,
                        comment.content,
                        "",
                        int(now_ts),
                    )
                    stats["ignored"] += 1
                    logger.info(
                        "[OnlyYou] Qzone comment skipped: reply-round cap reached "
                        f"({rounds_used}/{self.max_reply_rounds_per_user}) "
                        f"tid={tid} uin={comment.uin}"
                    )
                    continue
                decision = await self._decide_comment_reply(
                    soul, post, comments, comment, profile, rounds_used, credentials
                )
                if decision["decision"] != "REPLY" or not decision["reply"]:
                    await self._record_interaction(
                        soul_id,
                        tid,
                        "IGNORE_COMMENT",
                        comment.uin,
                        _clean_text(comment.name, 60),
                        comment.comment_id,
                        comment.content,
                        "",
                        int(now_ts),
                    )
                    stats["ignored"] += 1
                    continue
                sent = await self.client.reply_or_comment_post(
                    host_uin,
                    tid,
                    decision["reply"],
                    reply_comment_id=comment.comment_id,
                    reply_uin=comment.uin,
                    credentials=credentials,
                )
                if not sent:
                    stats["failed"] += 1
                    continue
                await self._record_interaction(
                    soul_id,
                    tid,
                    "REPLY_COMMENT",
                    comment.uin,
                    _clean_text(comment.name, 60),
                    comment.comment_id,
                    comment.content,
                    decision["reply"],
                    int(now_ts),
                )
                stats["replied"] += 1
                await self._after_space_interaction(
                    soul,
                    profile=profile,
                    tid=tid,
                    post_content=_clean_text(post.get("content"), POST_MAX_CHARS),
                    comment=comment,
                    reply_text=decision["reply"],
                    now=now_ts,
                )
        stats["message"] = (
            f"巡检 {stats['checked_posts']} 条说说：回复 {stats['replied']} 条 / "
            f"忽略 {stats['ignored']} 条 / 失败 {stats['failed']} 条"
        )
        return stats

    async def _after_space_interaction(
        self,
        soul: Any,
        profile: Any,
        tid: str,
        post_content: str,
        comment: QzoneComment,
        reply_text: str,
        now: float,
    ) -> None:
        """Bridge one successful public interaction into layer 2 + layer 3."""
        soul_id = self._soul_id(soul)
        profile_text = self._target_profile_text(profile)
        target_uid = self._profile_uid(profile, comment.uin)
        try:
            self._record_qzone_event(
                soul_id,
                f"你发了说说：「{post_content[:50]}」",
                kind="post",
                key=tid,
                timestamp=now,
                detail=(
                    f"{profile_text['tier_label']} "
                    f"{_clean_text(comment.name, 40) or '好友'} 评论："
                    f"「{_clean_text(comment.content, 60)}」 → 你回复：「{reply_text[:60]}」"
                ),
                target_uid=target_uid,
                is_public_self=True,
            )
        except Exception as exc:  # noqa: BLE001 - bridge is best effort
            logger.debug(f"[OnlyYou] qzone event record failed: {exc}")
        try:
            await self.memory_manager.add_memory(
                soul_id=soul_id,
                content=(
                    f"{_clean_text(comment.name, 20) or '有人'}在我的空间评论"
                    f"「{_clean_text(comment.content, 30)}」，我回复了「{reply_text[:30]}」"
                ),
                keywords="QQ空间,评论,互动",
                importance=4,
                user_id=_clean_text(getattr(profile, "global_uid", ""), 120) or None,
                user_tier=int(getattr(getattr(profile, "tier", None), "value", 1) or 1),
                memory_tier=1,
                memory_type="episode",
                visibility="private",
                source_umo="",
            )
        except Exception as exc:  # noqa: BLE001 - memory is best effort
            logger.debug(f"[OnlyYou] qzone interaction memory failed: {exc}")
        await self._settle_affinity(soul, profile, now)

    async def _settle_affinity(self, soul: Any, profile: Any, now: float) -> None:
        if profile is None or self.user_relation is None:
            return
        settler = getattr(self.user_relation, "record_effective_interaction", None)
        if not callable(settler):
            return
        try:
            result = settler(
                self._soul_id(soul),
                profile,
                False,
                False,
                now,
                gain_override=QZONE_AFFINITY_GAIN,
            )
            if hasattr(result, "__await__"):
                await result
        except TypeError:
            # Older signature without ``gain_override`` (defensive).
            try:
                result = settler(self._soul_id(soul), profile, False, False, now)
                if hasattr(result, "__await__"):
                    await result
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] qzone affinity settle failed: {exc}")
        except Exception as exc:  # noqa: BLE001 - affinity is best effort
            logger.debug(f"[OnlyYou] qzone affinity settle failed: {exc}")

    # ==================================================================
    # 巡检二：巡访 ★L3 / ◆L2 好友空间并点赞 / 评论
    # ==================================================================
    async def _collect_friend_feeds(
        self, soul: Any, credentials: QzoneCredentials
    ) -> list[QzoneFeedItem]:
        """Friend feed stream first, per-friend timeline as fallback."""
        try:
            feeds = await self.client.fetch_friend_feeds(
                FRIEND_FEED_FETCH_LIMIT, credentials=credentials
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] qzone friend feed failed: {exc}")
            feeds = []
        if feeds:
            return feeds
        collected: list[QzoneFeedItem] = []
        if self.user_relation is None:
            return collected
        try:
            profiles = await self.user_relation.list_users(soul_id=self._soul_id(soul))
        except Exception:  # noqa: BLE001
            profiles = []
        for profile in profiles or []:
            if int(getattr(getattr(profile, "tier", None), "value", 1) or 1) < self.min_interact_tier:
                continue
            if not _as_bool(getattr(profile, "proactive_enabled", True), True):
                continue
            uin = self._uin_for_profile(soul, profile)
            if not uin:
                continue
            try:
                items = await self.client.fetch_user_feeds(
                    uin, limit=3, credentials=credentials
                )
            except Exception:  # noqa: BLE001
                items = []
            collected.extend(items or [])
        return collected

    async def _decide_friend_comment(
        self,
        soul: Any,
        item: QzoneFeedItem,
        profile: Any,
    ) -> dict[str, Any]:
        """Ask the model whether to comment on a friend's post (and what)."""
        profile_text = self._target_profile_text(profile)
        memories_text = await self._recall_thread_memories(
            soul, item.content, profile
        )
        prompt = templates.QZONE_FRIEND_FEED_JUDGE_PROMPT.format(
            soul_name=_clean_text(getattr(soul, "name", ""), 60) or "OnlyYou",
            speaking_style=_clean_text(getattr(soul, "speaking_style", ""), 200)
            or "自然口语短句",
            boundary_block=templates.QZONE_THREAD_BOUNDARY_PROMPT,
            friend_name=_clean_text(item.name, 60) or f"QQ {item.uin}",
            friend_tier=profile_text["tier_label"],
            friend_nickname=profile_text["nickname"],
            friend_attitude=profile_text["attitude"],
            post_time=_fmt_stamp(item.created_at),
            post_content=_clean_text(item.content, POST_MAX_CHARS),
            memories_text=memories_text,
        )
        data = await self._call_json(prompt, soul, role="decision")
        if not isinstance(data, dict):
            return {"like": True, "comment": "", "reason": "决策模型不可用，只赞不评"}
        comment = self.normalize_generated_text(data.get("comment"), COMMENT_MAX_CHARS)
        return {
            "like": _as_bool(data.get("like", True), True),
            "comment": comment,
            "reason": _clean_text(data.get("reason"), 60),
        }

    async def roam_and_interact_friend_feeds(
        self,
        soul: Any,
        credentials: Optional[QzoneCredentials] = None,
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        """Visit ★L3 / ◆L2 friends' recent posts: like by default, comment selectively."""
        stats: dict[str, Any] = {
            "ok": True,
            "matched": 0,
            "liked": 0,
            "commented": 0,
            "failed": 0,
            "skipped": 0,
            "message": "",
        }
        soul_id = self._soul_id(soul)
        if not self.is_enabled(soul):
            stats.update(ok=False, message="当前角色的空间动态总开关已关闭")
            return stats
        if not (self.auto_like_friends or self.auto_comment_friends):
            stats.update(skipped=1, message="自动点赞 / 评论好友均已关闭")
            return stats
        now_ts = float(now if now is not None else time.time())
        cooldown = self.roam_cooldown_seconds
        last_roam = await self._last_roam_ts(soul_id)
        if cooldown > 0 and last_roam and (now_ts - last_roam) < cooldown:
            stats.update(
                skipped=1,
                message=f"巡访冷却中（还需约 {int(round((cooldown - (now_ts - last_roam)) / 60))} 分钟）",
            )
            return stats
        if credentials is None:
            credentials = await self.client.resolve_credentials(soul)
        if credentials is None or not credentials.ready:
            stats.update(
                ok=False,
                message=(credentials.error if credentials else "") or "未获取到 QQ 空间凭证",
            )
            return stats
        feeds = await self._collect_friend_feeds(soul, credentials)
        if not feeds:
            stats["message"] = "没有拉取到好友动态"
            return stats
        comments_today = await self._count_friend_comments_today(soul_id, now_ts)
        processed = 0
        for item in feeds:
            if processed >= MAX_FEED_ITEMS_PER_ROAM:
                break
            if not item.is_valid:
                continue
            if credentials.uin and item.uin == credentials.uin:
                continue
            if item.created_at and (now_ts - float(item.created_at)) > FRIEND_FEED_WINDOW_SECONDS:
                continue
            profile = await self._profile_for_uin(soul, item.uin)
            if profile is None:
                continue
            tier_value = int(getattr(getattr(profile, "tier", None), "value", 1) or 1)
            if tier_value < self.min_interact_tier:
                continue
            if not _as_bool(getattr(profile, "proactive_enabled", True), True):
                continue
            liked_before = await self._interaction_exists(soul_id, item.tid, ("LIKE_FEED",))
            commented_before = await self._interaction_exists(
                soul_id, item.tid, ("COMMENT_FEED",)
            )
            need_like = self.auto_like_friends and not liked_before
            need_comment = self.auto_comment_friends and not commented_before
            if not need_like and not need_comment:
                continue
            processed += 1
            stats["matched"] += 1
            liked = False
            commented = False
            if need_like:
                liked = await self.client.like_post(
                    item.uin, item.tid, item.unikey, credentials=credentials
                )
                if liked:
                    await self._record_interaction(
                        soul_id,
                        item.tid,
                        "LIKE_FEED",
                        item.uin,
                        _clean_text(item.name, 60) or _clean_text(profile.display_name, 60),
                        "",
                        _clean_text(item.content, POST_MAX_CHARS),
                        "",
                        int(now_ts),
                    )
                    stats["liked"] += 1
                else:
                    stats["failed"] += 1
            comment_text = ""
            daily_max = self.daily_friend_comment_max
            if need_comment and (daily_max <= 0 or comments_today < daily_max):
                decision = await self._decide_friend_comment(soul, item, profile)
                comment_text = _clean_text(decision.get("comment"), COMMENT_MAX_CHARS)
                if comment_text:
                    sent = await self.client.reply_or_comment_post(
                        item.uin,
                        item.tid,
                        comment_text,
                        credentials=credentials,
                    )
                    if sent:
                        commented = True
                        comments_today += 1
                        stats["commented"] += 1
                        await self._record_interaction(
                            soul_id,
                            item.tid,
                            "COMMENT_FEED",
                            item.uin,
                            _clean_text(item.name, 60)
                            or _clean_text(profile.display_name, 60),
                            "",
                            _clean_text(item.content, POST_MAX_CHARS),
                            comment_text,
                            int(now_ts),
                        )
                        await self._after_friend_interaction(
                            soul,
                            profile=profile,
                            item=item,
                            comment_text=comment_text,
                            now=now_ts,
                        )
                    else:
                        stats["failed"] += 1
            if liked or commented:
                await self._remember_friend_post(soul_id, item, now_ts)
                await self._remember_friend_fact(soul, profile, item)
        stats["message"] = (
            f"巡访 {stats['matched']} 条好友说说：点赞 {stats['liked']} / "
            f"评论 {stats['commented']} / 失败 {stats['failed']}"
        )
        return stats

    async def _remember_friend_post(
        self, soul_id: str, item: QzoneFeedItem, now: float
    ) -> None:
        """Persist an interacted friend post into ``qzone_posts`` (is_own=0)."""
        try:
            exists = await self.db.fetchone(
                "SELECT id FROM qzone_posts WHERE soul_id = ? AND tid = ? AND is_own = 0 LIMIT 1",
                (soul_id, item.tid),
            )
            if exists is None:
                await self._insert_post(
                    soul_id,
                    item.tid,
                    item.uin,
                    False,
                    "FRIEND_FEED",
                    item.content,
                    int(item.created_at or now),
                )
        except Exception as exc:  # noqa: BLE001 - bookkeeping is best effort
            logger.debug(f"[OnlyYou] qzone remember friend post failed: {exc}")

    async def _after_friend_interaction(
        self,
        soul: Any,
        profile: Any,
        item: QzoneFeedItem,
        comment_text: str,
        now: float,
    ) -> None:
        """Layer 2 summary bridge + affinity for one friend-feed interaction.

        The Tier 1 memory sink lives in :meth:`_remember_friend_fact` so it also
        fires for like-only interactions (plan §1.3).
        """
        soul_id = self._soul_id(soul)
        profile_text = self._target_profile_text(profile)
        friend_name = _clean_text(item.name, 40) or "好友"
        target_uid = self._profile_uid(profile, item.uin)
        try:
            self._record_qzone_event(
                soul_id,
                (
                    f"你给 {profile_text['tier_label']} {friend_name} 的说说"
                    f"「{_clean_text(item.content, 40)}」点了赞并评论：「{comment_text[:60]}」"
                ),
                kind="friend",
                key=item.tid,
                timestamp=now,
                target_uid=target_uid,
                is_public_self=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] qzone event record failed: {exc}")
        await self._settle_affinity(soul, profile, now)

    async def _remember_friend_fact(
        self, soul: Any, profile: Any, item: QzoneFeedItem
    ) -> None:
        """Sink a substantive friend post into that user's Tier 1 memory (plan §1.3).

        Only posts with real content (``>= 12`` chars) qualify, so pure emoji /
        repost / one-liners never pollute the memory pool.
        """
        content = _clean_text(item.content, 400)
        if len(content) < 12:
            return
        friend_name = _clean_text(item.name, 40) or "好友"
        try:
            await self.memory_manager.add_memory(
                soul_id=self._soul_id(soul),
                content=f"{friend_name}在空间说：{_clean_text(content, 40)}",
                keywords="QQ空间,好友近况",
                importance=4,
                user_id=_clean_text(getattr(profile, "global_uid", ""), 120) or None,
                user_tier=int(getattr(getattr(profile, "tier", None), "value", 1) or 1),
                memory_tier=1,
                memory_type="episode",
                visibility="private",
                source_umo="",
            )
        except Exception as exc:  # noqa: BLE001 - memory is best effort
            logger.debug(f"[OnlyYou] qzone friend memory failed: {exc}")

    # ==================================================================
    # 心跳总入口
    # ==================================================================
    async def run_idle_cycle(
        self,
        soul: Any,
        run: Any = None,
        current_slot: Any = None,
        now: Optional[float] = None,
        allow_publish: bool = True,
    ) -> dict[str, Any]:
        """One IDLE heartbeat tick: comment patrol -> friend roam -> maybe publish.

        ``allow_publish=False`` runs the two interaction patrols only (used by
        ``/onlyyou qzone check`` and the Pages「立即巡检」button).
        """
        stats: dict[str, Any] = {
            "ok": True,
            "replied": 0,
            "ignored": 0,
            "liked": 0,
            "commented": 0,
            "posted": 0,
            "message": "",
        }
        if not self.is_enabled(soul):
            stats.update(ok=False, skipped=True, message="空间动态总开关已关闭")
            return stats
        if current_slot is not None and getattr(current_slot, "state", None) not in (
            None,
            BotState.IDLE,
        ):
            stats.update(ok=False, skipped=True, message="非 IDLE 状态，空间流水线挂起")
            return stats
        now_ts = float(now if now is not None else time.time())
        credentials = await self.client.resolve_credentials(soul)
        cred_ready = bool(credentials is not None and credentials.ready)
        try:
            onebot = await self.client.onebot_status(soul)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] qzone onebot status failed: {exc}")
            onebot = {"bound": False, "can_post": False}
        onebot_post = bool(onebot.get("can_post"))
        # 评论巡检 / 好友互动只能走 Web Cookie；没有 Cookie 但协议端可直发时，
        # 仍然允许「发说说」这一条链路继续跑下去。
        if not cred_ready and not onebot_post:
            stats.update(
                ok=False,
                message=(credentials.error if credentials else "") or "未获取到 QQ 空间凭证",
            )
            return stats
        try:
            if self.auto_reply_comments and cred_ready:
                reply_stats = await self.check_and_reply_own_post_comments(
                    soul, credentials=credentials, now=now_ts
                )
                stats["replied"] += _as_int(reply_stats.get("replied"), 0)
                stats["ignored"] += _as_int(reply_stats.get("ignored"), 0)
        except Exception as exc:  # noqa: BLE001 - patrol must never break the tick
            logger.warning(f"[OnlyYou] Qzone own-post patrol failed: {exc}")
        try:
            if (self.auto_like_friends or self.auto_comment_friends) and cred_ready:
                roam_stats = await self.roam_and_interact_friend_feeds(
                    soul, credentials=credentials, now=now_ts
                )
                stats["liked"] += _as_int(roam_stats.get("liked"), 0)
                stats["commented"] += _as_int(roam_stats.get("commented"), 0)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] Qzone friend roam failed: {exc}")
        # ---- 发说说：每日上限 + 冷却 + 触发概率 ----
        if not allow_publish:
            if not stats["message"]:
                stats["message"] = (
                    f"空间巡检完成：回复 {stats['replied']} / 点赞 {stats['liked']} / "
                    f"评论 {stats['commented']}"
                )
            return stats
        try:
            allowed, reason, _info = await self.publish_gate(self._soul_id(soul), now_ts)
            if not allowed:
                stats["message"] = reason
            elif self.post_trigger_probability <= 0:
                stats["message"] = "发说说触发概率为 0"
            elif self.rng.randint(1, 100) > self.post_trigger_probability:
                stats["message"] = f"触发概率未命中（{self.post_trigger_probability}%）"
            else:
                draft = await self.draft_post(
                    soul, run=run, current_slot=current_slot, now=now_ts
                )
                if draft.get("content"):
                    result = await self.publish_post(
                        soul,
                        draft["content"],
                        source_type=draft["source_type"],
                        run=run,
                        current_slot=current_slot,
                        credentials=credentials if cred_ready else None,
                        force=True,
                        now=now_ts,
                    )
                    if result.get("ok"):
                        stats["posted"] += 1
                        stats["message"] = f"已发布说说（{draft['source_label']}）"
                    else:
                        stats["message"] = str(result.get("message") or "发布失败")
                elif draft.get("skipped"):
                    stats["message"] = str(
                        draft.get("message")
                        or "没有合规素材或模型未生成内容，已跳过本次发说说"
                    )
        except Exception as exc:  # noqa: BLE001 - publishing must never break the tick
            logger.warning(f"[OnlyYou] Qzone publish failed: {exc}")
        if not stats["message"]:
            stats["message"] = (
                f"空间巡检完成：回复 {stats['replied']} / 点赞 {stats['liked']} / "
                f"评论 {stats['commented']}"
            )
        return stats

    # ==================================================================
    # Pages「动态」页数据
    # ==================================================================
    async def status(self, soul: Any, now: Optional[float] = None) -> dict[str, Any]:
        """Connection / gate / switch status for the Pages「动态」page."""
        now_ts = float(now if now is not None else time.time())
        soul_id = self._soul_id(soul)
        probe = await self.client.probe(soul)
        try:
            onebot = await self.client.onebot_status(soul)
        except Exception as exc:  # noqa: BLE001 - status must never fail
            logger.debug(f"[OnlyYou] qzone onebot status failed: {exc}")
            onebot = {"bound": False, "can_post": False, "can_delete": False}
        allowed, reason, gate_info = await self.publish_gate(soul_id, now_ts)
        # "Can publish" needs the rhythm gates AND at least one working channel:
        # the protocol side's extension action (NapCat, no cookie) or the Web
        # cookie. Comments / likes still require the cookie.
        cred_ready = bool(probe.get("ready"))
        onebot_post = bool(onebot.get("can_post"))
        can_publish = bool(allowed and (cred_ready or onebot_post))
        if not allowed:
            blocked_reason = reason
        elif cred_ready or onebot_post:
            blocked_reason = ""
        else:
            blocked_reason = probe.get("message") or "未获取到 QQ 空间凭证"
        try:
            posts_total = _as_int(
                (
                    await self.db.fetchone(
                        "SELECT COUNT(*) AS n FROM qzone_posts WHERE soul_id = ? AND is_own = 1",
                        (soul_id,),
                    )
                    or {}
                ).get("n"),
                0,
            )
        except Exception:  # noqa: BLE001
            posts_total = 0
        try:
            interactions_total = _as_int(
                (
                    await self.db.fetchone(
                        "SELECT COUNT(*) AS n FROM qzone_interactions WHERE soul_id = ?",
                        (soul_id,),
                    )
                    or {}
                ).get("n"),
                0,
            )
        except Exception:  # noqa: BLE001
            interactions_total = 0
        try:
            friend_comments_today = await self._count_friend_comments_today(
                soul_id, now_ts
            )
        except Exception:  # noqa: BLE001
            friend_comments_today = 0
        return {
            "soul_id": soul_id,
            "enabled": self.is_enabled(soul),
            "credentials": probe,
            "onebot": onebot,
            "can_publish": can_publish,
            "publish_channel": (
                "onebot" if onebot_post else ("cookie" if cred_ready else "")
            ),
            "patrol_available": cred_ready,
            "publish_blocked_reason": blocked_reason,
            "gates": gate_info,
            "switches": {
                "auto_reply_comments": self.auto_reply_comments,
                "auto_like_friends": self.auto_like_friends,
                "auto_comment_friends": self.auto_comment_friends,
                "max_reply_rounds_per_user": self.max_reply_rounds_per_user,
                "roam_cooldown_minutes": self.roam_cooldown_seconds // 60,
                "daily_friend_comment_max": self.daily_friend_comment_max,
                "interact_min_tier": self.min_interact_tier,
            },
            "counts": {
                "posts": posts_total,
                "interactions": interactions_total,
                "friend_comments_today": friend_comments_today,
            },
        }

    async def list_posts(
        self, soul: Any, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Own posts (newest first) with their interaction floors attached."""
        soul_id = self._soul_id(soul)
        rows = await self.db.fetchall(
            "SELECT * FROM qzone_posts WHERE soul_id = ? AND is_own = 1 "
            "ORDER BY created_at DESC LIMIT ?",
            (soul_id, max(1, min(100, int(limit)))),
        )
        interactions = await self.db.fetchall(
            "SELECT * FROM qzone_interactions WHERE soul_id = ? "
            "ORDER BY created_at ASC LIMIT 500",
            (soul_id,),
        )
        by_tid: dict[str, list[dict[str, Any]]] = {}
        for row in interactions or []:
            by_tid.setdefault(_clean_text(row.get("tid"), 120), []).append(row)
        posts: list[dict[str, Any]] = []
        for row in rows or []:
            tid = _clean_text(row.get("tid"), 120)
            source = _clean_text(row.get("source_type"), 40).upper()
            item = dict(row)
            item["source_label"] = _SOURCE_LABELS.get(source, source or "说说")
            item["created_at_text"] = _fmt_stamp(row.get("created_at"))
            item["comments"] = [
                {
                    "action_type": _clean_text(entry.get("action_type"), 40),
                    "target_name": _clean_text(entry.get("target_name"), 60),
                    "target_uin": _clean_text(entry.get("target_uin"), 40),
                    "target_content": _clean_text(entry.get("target_content"), POST_MAX_CHARS),
                    "bot_reply": _clean_text(entry.get("bot_reply"), COMMENT_MAX_CHARS),
                    "created_at": _as_int(entry.get("created_at"), 0),
                    "created_at_text": _fmt_stamp(entry.get("created_at")),
                }
                for entry in by_tid.get(tid, [])
                if _clean_text(entry.get("action_type"), 40)
                in ("REPLY_COMMENT", "IGNORE_COMMENT")
            ]
            posts.append(item)
        return posts

    async def list_interactions(
        self, soul: Any, limit: int = 30
    ) -> list[dict[str, Any]]:
        """Recent friend-feed like / comment records (newest first)."""
        soul_id = self._soul_id(soul)
        rows = await self.db.fetchall(
            "SELECT i.*, p.content AS post_content, p.source_type AS post_source "
            "FROM qzone_interactions i "
            "LEFT JOIN qzone_posts p ON p.soul_id = i.soul_id AND p.tid = i.tid "
            "WHERE i.soul_id = ? AND i.action_type IN ('LIKE_FEED', 'COMMENT_FEED') "
            "ORDER BY i.created_at DESC LIMIT ?",
            (soul_id, max(1, min(100, int(limit)))),
        )
        items: list[dict[str, Any]] = []
        for row in rows or []:
            item = dict(row)
            item["action_label"] = (
                "评论" if _clean_text(row.get("action_type"), 40) == "COMMENT_FEED" else "点赞"
            )
            item["created_at_text"] = _fmt_stamp(row.get("created_at"))
            items.append(item)
        return items


__all__ = [
    "FRIEND_FEED_WINDOW_SECONDS",
    "QZONE_AFFINITY_GAIN",
    "QZONE_SOURCE_TYPES",
    "QzonePipeline",
    "time_period_label",
]
