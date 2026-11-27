"""Abstract base interface and data models for video surfing adapters."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class VideoItem:
    """Standardized video metadata across Bilibili / Douyin.

    v2.14 扩展字段全部带安全默认值，100% 兼容既有调用方：

    - ``snapshots``：官方剧情多帧拼图（B 站 ``videoshot``）或关键帧图 URL 列表；
    - ``danmaku_sample``：高频 / 代表性弹幕抽样（8~12 条）；
    - ``play_count`` / ``like_count``：播放量与点赞量元数据；
    - ``matched_preference``：命中的角色冲浪偏好标签（如 ``"游戏实况"``）；
    - ``aid`` / ``cid``：平台内部标识（B 站取评论 / 弹幕 / 播放流需要）。
    """

    platform: str  # "bilibili" | "douyin"
    video_id: str
    title: str
    author: str
    share_url: str
    cover_url: str = ""
    description: str = ""
    duration_sec: int = 0
    hot_comments: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    raw_stream_url: Optional[str] = None
    # ---- v2.14 deep-watching metadata ----
    snapshots: list[str] = field(default_factory=list)
    danmaku_sample: list[str] = field(default_factory=list)
    play_count: int = 0
    like_count: int = 0
    matched_preference: str = ""
    aid: int = 0
    cid: int = 0

    def format_brief(self) -> str:
        comments_str = " / ".join(self.hot_comments[:3]) if self.hot_comments else "暂无热评"
        stats = ""
        if self.play_count or self.like_count:
            stats = f" | 播放 {self.play_count} / 点赞 {self.like_count}"
        return (
            f"[{self.platform.upper()}] 《{self.title}》(UP/作者: {self.author}) "
            f"| 链接: {self.share_url}{stats} | 热评: {comments_str}"
        )

    def watch_context(self) -> dict[str, Any]:
        """Compact dict used by vision prompts / history persistence."""
        return {
            "title": self.title,
            "author": self.author,
            "duration_sec": int(self.duration_sec),
            "play_count": int(self.play_count),
            "like_count": int(self.like_count),
            "description": self.description,
            "tags": list(self.tags),
            "hot_comments": list(self.hot_comments),
            "danmaku_sample": list(self.danmaku_sample),
            "snapshots": list(self.snapshots),
            "matched_preference": self.matched_preference,
        }

    def merge_detail(self, detail: Optional["VideoItem"]) -> "VideoItem":
        """Fill empty fields from a freshly fetched detail item (in place)."""
        if detail is None:
            return self
        for attr in ("cover_url", "description", "author", "title", "share_url"):
            if not getattr(self, attr, "") and getattr(detail, attr, ""):
                setattr(self, attr, getattr(detail, attr))
        for attr in ("aid", "cid", "duration_sec", "play_count", "like_count"):
            if not getattr(self, attr, 0) and getattr(detail, attr, 0):
                setattr(self, attr, getattr(detail, attr))
        if detail.raw_stream_url and not self.raw_stream_url:
            self.raw_stream_url = detail.raw_stream_url
        if not self.snapshots and detail.snapshots:
            self.snapshots = list(detail.snapshots)
        if not self.danmaku_sample and detail.danmaku_sample:
            self.danmaku_sample = list(detail.danmaku_sample)
        if not self.hot_comments and detail.hot_comments:
            self.hot_comments = list(detail.hot_comments)
        if not self.tags and detail.tags:
            self.tags = list(detail.tags)
        if not self.matched_preference and detail.matched_preference:
            self.matched_preference = detail.matched_preference
        return self


class BaseVideoAdapter(ABC):
    """Abstract interface for platform video fetching & comment scraping."""

    platform_name: str = "base"

    @abstractmethod
    async def fetch_recommend_feed(
        self,
        preferences: Optional[list[str]] = None,
        limit: int = 5,
        exclude_ids: Optional[list[str]] = None,
    ) -> list[VideoItem]:
        """Fetch recommended or trending videos matching preferences.

        ``exclude_ids`` lets the caller skip videos this Soul already watched
        (v2.14 persistent per-Soul dedupe).
        """
        raise NotImplementedError

    @abstractmethod
    async def fetch_hot_comments(self, video_id: str, limit: int = 5) -> list[str]:
        """Fetch top/hot comments for a video."""
        raise NotImplementedError

    async def fetch_video_detail(self, video_id_or_url: str) -> Optional[VideoItem]:
        """Fetch one full video by id or share link (best effort, ``None`` on failure).

        Shared by the background "precise watch" enrichment and the chat-side
        "user sent me a video link" flow.
        """
        return None

    async def enrich_video_for_watching(
        self, video: VideoItem, resolve_stream: bool = False
    ) -> VideoItem:
        """Fill snapshots / danmaku / hot comments / stats before the Vision pass."""
        return video

    async def resolve_raw_video_stream(self, video_id: str) -> Optional[str]:
        """
        Resolve direct watermark-free MP4 stream URL for downloading
        or sending raw video files.
        """
        return None
