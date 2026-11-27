"""Main cyber surfing pipeline (active ONLY when BotState == IDLE).

v2.14 两阶段拟人看片：

1. **第一阶段「挑片」**：按角色 ``surfing_preferences`` / ``hobbies`` / ``likes`` 加分，
   命中 ``dislikes``（雷点）直接划走，不浪费 Vision Token；
2. **第二阶段「立体看片」**：补全官方剧情雪碧图（``videoshot``）/ 高能弹幕 / 热评后，
   把封面 + 多帧剧情图 + 弹幕 + 热评一起喂给 Vision 模型打分；
3. **按角色持久化去重**：``surfing_history`` 内的 ``(soul_id, video_id)`` 才是唯一真源，
   插件重启后绝不重复刷同一角色已看过的视频，不同角色之间完全独立；
4. **按评分分级入库**：<65 分只落库不污染 T1 记忆；65~79 写 T1(importance=3)；
   >=80 写 T1(importance=5) + 进入分享门闸 + 「刷片上头」加钟；
5. **聊天双向看片**：``inspect_shared_video`` 复用已看过的记录实现 0 延迟秒回。
"""

import inspect
import json
import random
import re
import time
from typing import Any, Optional

from .adapters.base import VideoItem
from .adapters.bilibili import BilibiliAdapter
from .adapters.douyin import DouyinAdapter
from .link_resolver import extract_video_id
from .video_vision import VideoReviewResult, VideoVisionProcessor
from ..core.context_budget import SessionBuffer
from ..core.memory_manager import MemoryManager, MemoryTier
from ..core.model_hub import ModelHub
from ..core.schedule_mutator import BoundedScheduleMutator
from ..core.soul_manager import (
    DEFAULT_SURFING_SOURCES,
    SoulProfile,
    normalize_surfing_sources,
)
from ..core.state_machine import BotState, StateController

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover - offline unit tests / no AstrBot container
    import logging

    logger = logging.getLogger("onlyyou.surfing")

_TERM_SPLIT_RE = re.compile(r"[,，、/／|｜\n;；]+")


def _split_terms(value: Any) -> list[str]:
    """Split a textarea / tags field into short preference terms."""
    if isinstance(value, (list, tuple, set)):
        raw = [str(item) for item in value]
    else:
        raw = _TERM_SPLIT_RE.split(str(value or ""))
    result: list[str] = []
    for item in raw:
        term = str(item or "").strip().strip("。.!！~～ ")
        if term and len(term) <= 20 and term not in result:
            result.append(term)
    return result[:40]


def _json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item) for item in raw if str(item or "").strip()]
    try:
        parsed = json.loads(str(raw or "[]"))
    except Exception:  # noqa: BLE001 - malformed legacy rows degrade to empty
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if str(item or "").strip()]


class CyberSurfingPipeline:
    """
    📱 赛博冲浪主控流水线 (`surfing/pipeline.py`):
    - 严格受三态控制器约束：仅在 `BotState.IDLE` 下运行，`RESTING` / `BUSY` 直接挂起！
    - 拉取 B站/抖音推荐流 -> 人设挑片 -> 雪碧图/弹幕/热评立体看片打分 -> 三级记忆分流
    - 若刷到评分 >= `surf_share_min_score` 的好片，进入分享门闸；
      评分 >= `surf_mutation_min_score` 时由 `BoundedScheduleMutator.on_video_input` 加钟。
    """

    def __init__(
        self,
        model_hub: ModelHub,
        memory_manager: MemoryManager,
        session_buffer: SessionBuffer,
        schedule_mutator: BoundedScheduleMutator,
        plugin_config: dict[str, Any],
    ):
        self.model_hub = model_hub
        self.memory_manager = memory_manager
        self.session_buffer = session_buffer
        self.schedule_mutator = schedule_mutator
        self.plugin_config = plugin_config
        self.vision_processor = VideoVisionProcessor(
            model_hub=model_hub, plugin_config=plugin_config
        )
        # v2.14: per-Soul watched set (SQLite-backed, lazily loaded once per Soul).
        self._watched_ids_by_soul: dict[str, set[str]] = {}

    @property
    def cfg(self) -> dict[str, Any]:
        return self.plugin_config.get("surfing_config", {}) or {}

    def _cfg_int(self, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self.cfg.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def _cfg_bool(self, key: str, default: bool) -> bool:
        value = self.cfg.get(key, default)
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in ("1", "true", "yes", "on", "开启"):
            return True
        if text in ("0", "false", "no", "off", "关闭", ""):
            return False
        return default

    def is_enabled(self, soul: Any = None) -> bool:
        """Whether cyber surfing is enabled for ``soul`` (v2.8.2 Pages-only switch).

        The switch is fully owned by the Pages「冲浪」page and persisted in the Soul
        JSON as ``settings.surfing_enabled`` (default ``True``).  The plugin's general
        config intentionally no longer carries a global ``surfing_enabled`` fallback
        (removed from ``_conf_schema.json``) to keep a single source of truth.
        """
        if soul is None:
            return True
        settings = getattr(soul, "settings", None)
        if isinstance(settings, dict) and "surfing_enabled" in settings:
            return bool(settings.get("surfing_enabled"))
        if isinstance(soul, dict) and "surfing_enabled" in soul:
            return bool(soul.get("surfing_enabled"))
        # Tolerate lightweight duck-typed Souls exposing the flag directly.
        attribute = getattr(soul, "surfing_enabled", None)
        if isinstance(attribute, bool):
            return attribute
        return True

    def sources_for_soul(self, soul: Any = None) -> list[str]:
        """Background video sources enabled for ``soul`` (Pages-owned, v2.8.3).

        ``settings.surfing_sources`` is persisted per Soul by the Pages「冲浪」page.
        When the key is absent (old Soul JSON), both B站 + 抖音 stay enabled; an
        explicitly empty list means the background heartbeat should not fetch any
        source (manual surfing with an explicit ``platform_filter`` still works).
        """
        if soul is None:
            return list(DEFAULT_SURFING_SOURCES)
        try:
            value = getattr(soul, "surfing_sources", None)
            if value is not None:
                return normalize_surfing_sources(value)
        except Exception:  # noqa: BLE001 - never gate on a malformed Soul
            pass
        try:
            settings = getattr(soul, "settings", None)
            if isinstance(settings, dict) and "surfing_sources" in settings:
                return normalize_surfing_sources(settings.get("surfing_sources"))
            if isinstance(soul, dict) and "surfing_sources" in soul:
                return normalize_surfing_sources(soul.get("surfing_sources"))
        except Exception:  # noqa: BLE001
            pass
        return list(DEFAULT_SURFING_SOURCES)

    # ==================================================================
    # Per-Soul persistent dedupe (v2.14)
    # ==================================================================
    async def _get_watched_ids(self, soul_id: str) -> set[str]:
        """Load (and memoize) every ``video_id`` this Soul already watched.

        The SQLite ``surfing_history`` table is the single source of truth, so a
        plugin restart can never make a Soul re-watch the same videos, and two
        Souls never share their history.
        """
        key = str(soul_id or "")
        cached = self._watched_ids_by_soul.get(key)
        if cached is not None:
            return cached
        watched: set[str] = set()
        try:
            rows = await self.memory_manager.db.fetchall(
                "SELECT video_id FROM surfing_history WHERE soul_id = ?", (key,)
            )
            for row in rows or []:
                video_id = str((row or {}).get("video_id") or "").strip()
                if video_id:
                    watched.add(video_id)
        except Exception as exc:  # noqa: BLE001 - dedupe must never block surfing
            logger.debug(f"[OnlyYou] load watched ids failed for {key}: {exc}")
        self._watched_ids_by_soul[key] = watched
        return watched

    def _cache_watched(self, soul_id: str, video_id: str) -> None:
        video_id = str(video_id or "").strip()
        if not video_id:
            return
        self._watched_ids_by_soul.setdefault(str(soul_id or ""), set()).add(video_id)

    # ==================================================================
    # Stage 1: pick the best candidate for this Soul's taste
    # ==================================================================
    def _soul_watch_taste(
        self, soul: Any
    ) -> tuple[list[str], list[str], list[str]]:
        """Return ``(surfing_preferences, interest_terms, dislike_terms)``."""
        preferences = [str(item) for item in (getattr(soul, "surfing_preferences", []) or []) if str(item).strip()]
        card = getattr(soul, "card", None)
        if not isinstance(card, dict):
            card = {}
        interests = card.get("interests") or {}
        lifestyle = card.get("lifestyle") or {}
        hobbies = _split_terms(interests.get("hobbies")) + _split_terms(lifestyle.get("hobbies"))
        likes = _split_terms(interests.get("likes")) + _split_terms(lifestyle.get("likes"))
        dislikes = _split_terms(interests.get("dislikes")) + _split_terms(lifestyle.get("dislikes"))
        interest_terms: list[str] = []
        for term in hobbies + likes:
            if term not in interest_terms and term not in preferences:
                interest_terms.append(term)
        return preferences, interest_terms, dislikes

    @staticmethod
    def _candidate_haystack(video: VideoItem) -> str:
        return " ".join(
            [
                str(video.title or ""),
                str(video.description or ""),
                " ".join(str(tag) for tag in (video.tags or [])),
                str(video.matched_preference or ""),
            ]
        )

    def _score_candidate(
        self,
        video: VideoItem,
        preferences: list[str],
        interest_terms: list[str],
        dislike_terms: list[str],
    ) -> Optional[float]:
        """Score one candidate; ``None`` means "hit a dislike -> swipe away"."""
        haystack = self._candidate_haystack(video)
        for term in dislike_terms:
            if term and term in haystack:
                return None
        score = 0.0
        matched = str(getattr(video, "matched_preference", "") or "")
        if matched:
            for preference in preferences:
                if preference and (
                    matched == preference
                    or matched in preference
                    or preference in matched
                ):
                    score += 6.0
                    break
        pref_hits = 0
        for preference in preferences:
            if preference and preference in haystack and pref_hits < 3:
                score += 4.0
                pref_hits += 1
        interest_hits = 0
        for term in interest_terms:
            if term and term in haystack and interest_hits < 4:
                score += 2.5
                interest_hits += 1
        # 小幅随机扰动：同分候选之间轮换，避免永远只点开第一条。
        score += random.uniform(0.0, 1.5)
        return score

    def _select_best_candidate(
        self,
        candidates: list[VideoItem],
        soul: Any,
        watched_ids: Any = None,
    ) -> Optional[VideoItem]:
        """第一阶段「挑片」：过滤已看 -> 雷点划走 -> 人设偏好加分取 Top-1."""
        watched = {str(item) for item in (watched_ids or set())}
        preferences, interest_terms, dislike_terms = self._soul_watch_taste(soul)
        scored: list[tuple[float, VideoItem]] = []
        for video in candidates or []:
            if video is None or not str(video.video_id or "").strip():
                continue
            if video.video_id in watched:
                continue
            score = self._score_candidate(
                video, preferences, interest_terms, dislike_terms
            )
            if score is None:
                logger.info(
                    f"[OnlyYou] Watch candidate skipped (dislike): "
                    f"{video.video_id} 《{video.title[:20]}》"
                )
                continue
            scored.append((score, video))
        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored[0][1]

    # ==================================================================
    # Adapters / enrichment
    # ==================================================================
    def _make_adapter(self, platform: str) -> Any:
        key = str(platform or "").strip().lower()
        timeout = self._cfg_int("surf_http_timeout_seconds", 8, 3, 60)
        comments = self._cfg_int("surf_hot_comments_limit", 3, 0, 10)
        if key == "bilibili":
            cookie = str(self.cfg.get("bili_cookie") or "")
            try:
                return BilibiliAdapter(
                    cookie=cookie, timeout=timeout, hot_comments_limit=comments
                )
            except TypeError:
                # Duck-typed adapter (tests / third-party) only accepts ``cookie``.
                return BilibiliAdapter(cookie=cookie)
        if key == "douyin":
            api_base = str(self.cfg.get("douyin_api_base") or "https://api.douyin.wtf")
            try:
                return DouyinAdapter(
                    api_base=api_base, timeout=timeout, hot_comments_limit=comments
                )
            except TypeError:
                return DouyinAdapter(api_base=api_base)
        return None

    @staticmethod
    async def _call_feed(
        adapter: Any,
        preferences: list[str],
        limit: int,
        exclude_ids: list[str],
    ) -> list[VideoItem]:
        """Call ``fetch_recommend_feed`` with ``exclude_ids``; tolerate old signatures."""
        feeder = getattr(adapter, "fetch_recommend_feed", None)
        if not callable(feeder):
            return []
        try:
            result = await feeder(
                preferences=preferences, limit=limit, exclude_ids=exclude_ids
            )
            return list(result or [])
        except TypeError:
            try:
                result = await feeder(preferences=preferences, limit=limit)
                return list(result or [])
            except Exception:  # noqa: BLE001
                return []
        except Exception as exc:  # noqa: BLE001 - a broken source must not stop the beat
            logger.debug(f"[OnlyYou] fetch_recommend_feed failed: {exc}")
            return []

    def _needs_raw_stream(self, video: VideoItem) -> bool:
        if not self._cfg_bool("send_raw_video", True):
            return False
        try:
            duration = int(video.duration_sec or 0)
        except (TypeError, ValueError):
            duration = 0
        return 0 < duration <= 180

    async def enrich_video_for_watching(self, video: VideoItem) -> VideoItem:
        """Fetch snapshots / danmaku / hot comments before the Vision pass (v2.14)."""
        if video is None:
            return video
        adapter = self._make_adapter(video.platform)
        if adapter is None:
            return video
        resolve_stream = self._needs_raw_stream(video)
        enricher = getattr(adapter, "enrich_video_for_watching", None)
        if callable(enricher):
            try:
                await enricher(video, resolve_stream=resolve_stream)
                return video
            except TypeError:
                try:
                    await enricher(video)
                    return video
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"[OnlyYou] enrich video failed: {exc}")
                    return video
            except Exception as exc:  # noqa: BLE001 - enrichment is best effort
                logger.debug(f"[OnlyYou] enrich video failed: {exc}")
                return video
        detail_getter = getattr(adapter, "fetch_video_detail", None)
        if callable(detail_getter):
            try:
                detail = await detail_getter(video.share_url or video.video_id)
                video.merge_detail(detail)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] fetch_video_detail failed: {exc}")
        return video

    async def _evaluate(
        self, video: VideoItem, soul: Any, umo: Optional[str] = None
    ) -> VideoReviewResult:
        """Call the vision processor, forwarding taste context when supported."""
        preferences = list(getattr(soul, "surfing_preferences", []) or [])
        _prefs, interest_terms, dislike_terms = self._soul_watch_taste(soul)
        kwargs: dict[str, Any] = {
            "video": video,
            "soul_name": str(getattr(soul, "name", "") or "Bot"),
            "soul_archetype": str(getattr(soul, "archetype", "") or ""),
            "surfing_preferences": preferences,
            "umo": umo,
        }
        extras: dict[str, Any] = {
            "soul_speaking_style": str(getattr(soul, "speaking_style", "") or ""),
            "soul_likes": interest_terms,
            "soul_dislikes": dislike_terms,
        }
        evaluator = self.vision_processor.watch_and_evaluate
        try:
            parameters = inspect.signature(evaluator).parameters
            accepts_var_kwargs = any(
                item.kind is inspect.Parameter.VAR_KEYWORD
                for item in parameters.values()
            )
            if accepts_var_kwargs:
                kwargs.update(extras)
            else:
                kwargs.update(
                    {key: value for key, value in extras.items() if key in parameters}
                )
        except (TypeError, ValueError):  # pragma: no cover - exotic callables
            pass
        return await evaluator(**kwargs)

    # ==================================================================
    # Score thresholds & persistence
    # ==================================================================
    def _memory_thresholds(self) -> tuple[int, int]:
        """``(surf_memory_min_score, surf_share_min_score)`` with sane ordering."""
        memory_min = self._cfg_int("surf_memory_min_score", 65, 0, 100)
        share_min = self._cfg_int("surf_share_min_score", 80, 0, 100)
        return memory_min, max(memory_min, share_min)

    async def _persist_history(
        self,
        soul: Any,
        video: VideoItem,
        review: VideoReviewResult,
        worth_sharing: bool,
    ) -> None:
        """Insert one watched video into ``surfing_history`` (never raises)."""
        soul_id = str(getattr(soul, "soul_id", "") or "")
        payload = (
            soul_id,
            video.video_id,
            video.platform,
            video.title,
            video.author,
            video.cover_url,
            video.share_url,
            json.dumps(list(video.tags), ensure_ascii=False),
            json.dumps(list(video.hot_comments), ensure_ascii=False),
            review.visual_notes,
            int(review.score),
            review.commentary,
            1 if worth_sharing else 0,
            int(time.time()),
            json.dumps(list(video.snapshots), ensure_ascii=False),
            json.dumps(list(video.danmaku_sample), ensure_ascii=False),
            video.matched_preference,
            int(video.play_count or 0),
            int(video.like_count or 0),
            int(video.duration_sec or 0),
        )
        try:
            await self.memory_manager.db.execute(
                """
                INSERT INTO surfing_history (
                    soul_id, video_id, platform, title, author, cover_url, share_url,
                    tags_json, hot_comments_json, visual_notes, score, commentary,
                    worth_sharing, watched_at, snapshots_json, danmaku_json,
                    matched_preference, play_count, like_count, duration_sec
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                payload,
            )
            return
        except Exception as exc:  # noqa: BLE001 - pre-v2.14 schema without migration
            logger.debug(f"[OnlyYou] surf history insert (v2.14) failed: {exc}")
        # Legacy fallback: guarantee the dedupe / Pages record is never lost.
        try:
            await self.memory_manager.db.execute(
                """
                INSERT INTO surfing_history (
                    soul_id, video_id, platform, title, author, cover_url, share_url,
                    tags_json, hot_comments_json, visual_notes, score, commentary,
                    worth_sharing, watched_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                payload[:14],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] persist surf history failed: {exc}")

    async def _find_history_row(self, soul_id: str, video_id: str) -> Optional[dict[str, Any]]:
        video_id = str(video_id or "").strip()
        if not video_id:
            return None
        try:
            return await self.memory_manager.db.fetchone(
                """
                SELECT * FROM surfing_history
                WHERE soul_id = ? AND video_id = ?
                ORDER BY watched_at DESC, id DESC
                LIMIT 1
                """,
                (str(soul_id or ""), video_id),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] history lookup failed: {exc}")
            return None

    def _review_from_row(
        self, row: dict[str, Any], video: Optional[VideoItem] = None
    ) -> VideoReviewResult:
        """Rebuild a review from a stored history row (0-latency replay)."""
        if video is None:
            video = VideoItem(
                platform=str(row.get("platform") or ""),
                video_id=str(row.get("video_id") or ""),
                title=str(row.get("title") or ""),
                author=str(row.get("author") or ""),
                share_url=str(row.get("share_url") or ""),
                cover_url=str(row.get("cover_url") or ""),
                duration_sec=int(row.get("duration_sec") or 0),
                tags=_json_list(row.get("tags_json")),
                hot_comments=_json_list(row.get("hot_comments_json")),
                snapshots=_json_list(row.get("snapshots_json")),
                danmaku_sample=_json_list(row.get("danmaku_json")),
                play_count=int(row.get("play_count") or 0),
                like_count=int(row.get("like_count") or 0),
                matched_preference=str(row.get("matched_preference") or ""),
            )
        else:
            # Prefer the fresh metadata, backfill anything the detail call missed.
            if not video.snapshots:
                video.snapshots = _json_list(row.get("snapshots_json"))
            if not video.danmaku_sample:
                video.danmaku_sample = _json_list(row.get("danmaku_json"))
            if not video.hot_comments:
                video.hot_comments = _json_list(row.get("hot_comments_json"))
            if not video.tags:
                video.tags = _json_list(row.get("tags_json"))
            if not video.cover_url:
                video.cover_url = str(row.get("cover_url") or "")
            if not video.duration_sec:
                video.duration_sec = int(row.get("duration_sec") or 0)
            if not video.matched_preference:
                video.matched_preference = str(row.get("matched_preference") or "")
        try:
            score = int(row.get("score") or 0)
        except (TypeError, ValueError):
            score = 0
        return VideoReviewResult(
            video=video,
            score=score,
            commentary=str(row.get("commentary") or ""),
            visual_notes=str(row.get("visual_notes") or ""),
            is_fallback=False,
        )

    # ==================================================================
    # One surfing cycle
    # ==================================================================
    async def surf_once(
        self,
        soul: SoulProfile,
        current_state: BotState,
        umo: Optional[str] = None,
        platform_filter: Optional[str] = None,
        ignore_state_gate: bool = False,
    ) -> Optional[VideoReviewResult]:
        """
        Execute one surfing cycle if `current_state == BotState.IDLE` (or `ignore_state_gate=True`).
        """
        # v2.8 §5.2: the per-Soul / global switch gates even manual triggers.
        if not self.is_enabled(soul):
            return None
        if not ignore_state_gate and not StateController.can_surf_video(current_state):
            return None

        p_filter = (platform_filter or "").strip().lower()
        soul_id = str(getattr(soul, "soul_id", "") or "")
        watched = await self._get_watched_ids(soul_id)
        exclude_ids = sorted(watched)
        candidates: list[VideoItem] = []
        # v2.8.3: per-Soul background source preference (Pages「冲浪」page).  An
        # explicit ``platform_filter`` is a manual/debug override and ignores it.
        soul_sources = set(self.sources_for_soul(soul))

        if p_filter == "bilibili" or (not p_filter and "bilibili" in soul_sources):
            bili = self._make_adapter("bilibili")
            if bili is not None:
                candidates.extend(
                    await self._call_feed(
                        bili,
                        list(getattr(soul, "surfing_preferences", []) or []),
                        self._cfg_int("surf_bili_candidates", 4, 1, 20),
                        exclude_ids,
                    )
                )

        if p_filter == "douyin" or (
            not candidates and not p_filter and "douyin" in soul_sources
        ):
            douyin = self._make_adapter("douyin")
            if douyin is not None:
                candidates.extend(
                    await self._call_feed(
                        douyin,
                        list(getattr(soul, "surfing_preferences", []) or []),
                        self._cfg_int("surf_douyin_candidates", 3, 1, 20),
                        exclude_ids,
                    )
                )

        if not candidates:
            return None

        # Stage 1: 人设偏好挑片（已看 / 雷点过滤，绝不回退 candidates[0]）。
        chosen = self._select_best_candidate(candidates, soul, watched)
        if chosen is None:
            return None
        self._cache_watched(soul_id, chosen.video_id)

        # Stage 2: 详情补全（雪碧图 / 弹幕 / 热评）+ 多图立体看片。
        await self.enrich_video_for_watching(chosen)
        review = await self._evaluate(chosen, soul, umo)

        # 三级评分分流（v2.14）。
        memory_min, share_min = self._memory_thresholds()
        worth_sharing = (not review.is_fallback) and review.score >= share_min
        await self._persist_history(
            soul, chosen, review, worth_sharing=worth_sharing
        )

        if (not review.is_fallback) and review.score >= memory_min:
            importance = 5 if worth_sharing else 3
            summary = (
                f"《{chosen.title}》({chosen.share_url}) —— 我的观后感：{review.commentary}"
            )
            self.session_buffer.record_watched_video(summary)
            if importance >= 5 and review.visual_notes:
                memory_line = (
                    f"刚刷到视频《{chosen.title[:18]}》："
                    f"{(review.visual_notes or review.commentary)[:30]}"
                )
            else:
                memory_line = (
                    f"刚刷到视频《{chosen.title[:22]}》：{review.commentary[:24]}"
                )
            try:
                await self.memory_manager.add_memory(
                    soul_id=soul_id,
                    content=memory_line,
                    keywords=",".join(list(chosen.tags[:2]) + ["刷视频", chosen.platform]),
                    importance=importance,
                    user_id=None,
                    user_tier=1,
                    memory_tier=MemoryTier.EPHEMERAL,
                )
            except Exception as exc:  # noqa: BLE001 - memory write is best effort
                logger.warning(f"[OnlyYou] surf tier1 memory write failed: {exc}")

        # 高分好片才进入「刷片上头」加钟微调（mutator 内部再按分数线把关）。
        if worth_sharing:
            try:
                await self.schedule_mutator.on_video_input(
                    soul=soul,
                    video_title=chosen.title,
                    video_score=review.score,
                    umo=umo,
                )
            except Exception as exc:  # noqa: BLE001 - mutation must never crash surfing
                logger.warning(f"[OnlyYou] surf schedule mutation failed: {exc}")

        return review

    # ==================================================================
    # Chat-side "user sent me a video link" flow (v2.14)
    # ==================================================================
    async def inspect_shared_video(
        self,
        platform: str,
        target: str,
        soul: SoulProfile,
        umo: Optional[str] = None,
    ) -> Optional[VideoReviewResult]:
        """Open & evaluate a video the user shared in chat.

        If this Soul already watched the same video, replay the stored notes /
        commentary with **zero extra network / LLM calls**; otherwise fetch the
        full detail (title / author / cover / snapshots / danmaku / hot comments),
        run the vision pass and persist it into ``surfing_history``.
        """
        key = str(platform or "").strip().lower()
        soul_id = str(getattr(soul, "soul_id", "") or "")
        cheap_id = extract_video_id(key, target)
        if cheap_id:
            row = await self._find_history_row(soul_id, cheap_id)
            if row and str(row.get("commentary") or "").strip():
                logger.info(
                    f"[OnlyYou] shared video {cheap_id} already watched by "
                    f"{soul_id}; replaying stored review (0 latency)."
                )
                return self._review_from_row(row)

        adapter = self._make_adapter(key)
        if adapter is None:
            return None
        detail_getter = getattr(adapter, "fetch_video_detail", None)
        if not callable(detail_getter):
            return None
        try:
            video = await detail_getter(target)
        except Exception as exc:  # noqa: BLE001 - never break the chat reply
            logger.debug(f"[OnlyYou] inspect_shared_video fetch failed: {exc}")
            return None
        if video is None:
            return None

        if video.video_id and str(video.video_id) != cheap_id:
            row = await self._find_history_row(soul_id, str(video.video_id))
            if row and str(row.get("commentary") or "").strip():
                return self._review_from_row(row, video=video)

        await self.enrich_video_for_watching(video)
        review = await self._evaluate(video, soul, umo)

        memory_min, share_min = self._memory_thresholds()
        worth_sharing = (not review.is_fallback) and review.score >= share_min
        self._cache_watched(soul_id, video.video_id)
        await self._persist_history(soul, video, review, worth_sharing=worth_sharing)
        return review

    async def resolve_video_stream(
        self, platform: str, video_id: str, duration_sec: int = 0
    ) -> Optional[str]:
        """Resolve a watermark-free MP4 URL for sharing (<= 180s per product rule)."""
        try:
            duration = int(duration_sec or 0)
        except (TypeError, ValueError):
            duration = 0
        if duration > 180:
            return None
        adapter = self._make_adapter(platform)
        if adapter is None:
            return None
        resolver = getattr(adapter, "resolve_raw_video_stream", None)
        if not callable(resolver):
            return None
        try:
            return await resolver(str(video_id or ""))
        except Exception as exc:  # noqa: BLE001 - direct video is best effort
            logger.debug(f"[OnlyYou] resolve_video_stream failed: {exc}")
            return None

    # ==================================================================
    # History maintenance
    # ==================================================================
    async def trim_history(self, max_per_soul: int = 200) -> int:
        """Cap each Soul's `surfing_history` rows (`surf_history_max_per_soul`).

        Called from the daily GC ticker; returns the number of deleted rows.
        """
        cap = max(1, int(max_per_soul or 200))
        deleted = 0
        try:
            souls = await self.memory_manager.db.fetchall(
                "SELECT DISTINCT soul_id FROM surfing_history"
            )
        except Exception:  # noqa: BLE001 - trimming is best effort
            return 0
        for row in souls or []:
            soul_id = str(row.get("soul_id") or "")
            if not soul_id:
                continue
            try:
                row = await self.memory_manager.db.fetchone(
                    "SELECT COUNT(*) AS n FROM surfing_history WHERE soul_id = ?",
                    (soul_id,),
                )
                before = int((row or {}).get("n") or 0)
                if before <= cap:
                    continue
                await self.memory_manager.db.execute(
                    """
                    DELETE FROM surfing_history
                    WHERE soul_id = ?
                      AND id NOT IN (
                          SELECT id FROM surfing_history
                          WHERE soul_id = ?
                          ORDER BY watched_at DESC, id DESC
                          LIMIT ?
                      )
                    """,
                    (soul_id, soul_id, cap),
                )
                after_row = await self.memory_manager.db.fetchone(
                    "SELECT COUNT(*) AS n FROM surfing_history WHERE soul_id = ?",
                    (soul_id,),
                )
                after = int((after_row or {}).get("n") or 0)
                deleted += max(0, before - after)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] trim surf history failed for {soul_id}: {exc}")
        if deleted:
            logger.info(
                f"[OnlyYou] Trimmed {deleted} surf history row(s) "
                f"(cap {cap}/soul)."
            )
        return deleted

    async def list_history(
        self, soul_id: Optional[str] = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        """List surfed video records from SQLite `surfing_history` table."""
        if soul_id:
            rows = await self.memory_manager.db.fetchall(
                "SELECT * FROM surfing_history WHERE soul_id = ? ORDER BY watched_at DESC, id DESC LIMIT ?",
                (soul_id, int(limit)),
            )
        else:
            rows = await self.memory_manager.db.fetchall(
                "SELECT * FROM surfing_history ORDER BY watched_at DESC, id DESC LIMIT ?",
                (int(limit),),
            )
        items: list[dict[str, Any]] = []
        for r in rows:
            try:
                tags = json.loads(r.get("tags_json") or "[]")
            except Exception:
                tags = []
            try:
                hot_comments = json.loads(r.get("hot_comments_json") or "[]")
            except Exception:
                hot_comments = []
            snapshots = _json_list(r.get("snapshots_json"))
            danmaku = _json_list(r.get("danmaku_json"))
            items.append(
                {
                    "id": int(r["id"]),
                    "soul_id": str(r["soul_id"]),
                    "video_id": str(r["video_id"]),
                    "platform": str(r["platform"]),
                    "title": str(r["title"]),
                    "author": str(r["author"]),
                    "cover_url": str(r.get("cover_url") or ""),
                    "share_url": str(r.get("share_url") or ""),
                    "tags": tags,
                    "hot_comments": hot_comments,
                    "snapshots": snapshots,
                    "danmaku_sample": danmaku,
                    "play_count": int(r.get("play_count") or 0),
                    "like_count": int(r.get("like_count") or 0),
                    "duration_sec": int(r.get("duration_sec") or 0),
                    "matched_preference": str(r.get("matched_preference") or ""),
                    "visual_notes": str(r.get("visual_notes") or ""),
                    "score": int(r.get("score") or 80),
                    "commentary": str(r.get("commentary") or ""),
                    "worth_sharing": bool(r.get("worth_sharing", 1)),
                    "watched_at": int(r.get("watched_at") or 0),
                }
            )
        return items

    async def delete_history_item(self, item_id: Optional[int] = None, video_id: Optional[str] = None) -> None:
        """Delete a video from `surfing_history` by row `id` or `video_id`."""
        if item_id is not None:
            await self.memory_manager.db.execute(
                "DELETE FROM surfing_history WHERE id = ?", (int(item_id),)
            )
        elif video_id:
            await self.memory_manager.db.execute(
                "DELETE FROM surfing_history WHERE video_id = ?", (str(video_id),)
            )
