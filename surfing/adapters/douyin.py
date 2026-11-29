"""Douyin video adapter (api_base parser + public hot billboard + SSR fallback).

v2.14 深度升级：

1. **优先对接 ``douyin_api_base`` 解析服务**（兼容 ``Douyin_TikTok_Download_API``
   标准端点：``/api/douyin/web/fetch_hot_search_result``、``/api/hybrid/video_data``、
   ``/api/douyin/web/fetch_video_comments``）；
2. **内置抖音公开热点视频流回退**：``iesdouyin.com`` 热点视频 / 热点词榜单，并按角色
   ``surfing_preferences`` 做偏好相关性排序；
3. **线上零假数据**：请求失败返回空列表（不再把写死的「纸箱机甲 / 流浪狗买烤肠」写入
   ``surfing_history`` 与记忆库），离线 fixture 仅在显式离线模式启用；
4. **单视频与无水印流解析**：``v.douyin.com`` 短链 302 跟随 + ``iesdouyin.com``
   SSR ``_ROUTER_DATA`` 解析（标题、作者、封面、无水印 ``play`` MP4 直链）。

所有网络访问都收敛到 :meth:`DouyinAdapter._request_json` /
:meth:`DouyinAdapter._request_text`，离线单测可直接替换这两个方法。
"""

import html
import json
import re
import urllib.parse
from typing import Any, Optional

try:
    import httpx
except ImportError:  # pragma: no cover - offline unit tests / no httpx
    httpx = None

from .base import BaseVideoAdapter, VideoItem

_AWEME_ID_PATTERNS = (
    re.compile(r"douyin\.com/video/(\d{6,})"),
    re.compile(r"iesdouyin\.com/share/video/(\d{6,})"),
    re.compile(r"douyin\.com/note/(\d{6,})"),
    re.compile(r"[?&]modal_id=(\d{6,})"),
    re.compile(r"[?&]aweme_id=(\d{6,})"),
    re.compile(r"aweme/detail/(\d{6,})"),
)
_SHORT_LINK_RE = re.compile(r"https?://v\.douyin\.com/[0-9A-Za-z_-]+/?")
_SCRIPT_ROUTER_RE = re.compile(r"_ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", re.DOTALL)
_SCRIPT_RENDER_RE = re.compile(
    r'<script[^>]+id="RENDER_DATA"[^>]*>(.*?)</script>', re.DOTALL
)
_TAG_RE = re.compile(r"<[^>]+>")

_WORD_BILLBOARD_URL = "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/"
_HOT_VIDEO_BILLBOARD_URL = (
    "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/hot_video/"
)
_SSR_SHARE_URL = "https://www.iesdouyin.com/share/video/{aweme_id}/"


class DouyinAdapter(BaseVideoAdapter):
    """Douyin surfing adapter."""

    platform_name = "douyin"

    def __init__(
        self,
        api_base: str = "https://api.douyin.wtf",
        timeout: float = 8.0,
        hot_comments_limit: int = 3,
        offline_mode: Optional[bool] = None,
    ):
        self.api_base = (api_base or "").strip().rstrip("/")
        try:
            self.timeout = max(1.0, float(timeout))
        except (TypeError, ValueError):
            self.timeout = 8.0
        try:
            self.hot_comments_limit = max(0, int(hot_comments_limit))
        except (TypeError, ValueError):
            self.hot_comments_limit = 3
        self.offline_mode = (
            bool(offline_mode) if offline_mode is not None else httpx is None
        )

    # ------------------------------------------------------------------
    # HTTP helpers (single seam for offline tests)
    # ------------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.douyin.com/",
        }

    async def _request_json(
        self, url: str, params: Optional[dict[str, Any]] = None, timeout: Optional[float] = None
    ) -> Any:
        if httpx is None:
            return None
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_for(timeout),
                headers=self._headers(),
                follow_redirects=True,
            ) as client:
                resp = await client.get(url, params=dict(params or {}))
                return resp.json()
        except Exception:  # noqa: BLE001 - degrade, never crash surfing
            return None

    async def _request_text(
        self, url: str, params: Optional[dict[str, Any]] = None, timeout: Optional[float] = None
    ) -> str:
        if httpx is None:
            return ""
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_for(timeout),
                headers=self._headers(),
                follow_redirects=True,
            ) as client:
                resp = await client.get(url, params=dict(params or {}))
                return str(resp.text or "")
        except Exception:  # noqa: BLE001
            return ""

    def _timeout_for(self, timeout: Optional[float]) -> float:
        if timeout is None:
            return self.timeout
        try:
            return max(1.0, min(self.timeout, float(timeout)))
        except (TypeError, ValueError):
            return self.timeout

    async def _resolve_short_link(self, url: str) -> str:
        if httpx is None:
            return url
        try:
            async with httpx.AsyncClient(
                timeout=min(self.timeout, 6.0),
                headers=self._headers(),
                follow_redirects=True,
            ) as client:
                resp = await client.get(url)
                return str(getattr(resp, "url", "") or url)
        except Exception:  # noqa: BLE001
            return url

    # ------------------------------------------------------------------
    # Feed
    # ------------------------------------------------------------------
    async def fetch_recommend_feed(
        self,
        preferences: Optional[list[str]] = None,
        limit: int = 5,
        exclude_ids: Optional[list[str]] = None,
    ) -> list[VideoItem]:
        """Douyin hot topic feed ordered by the Soul's surfing preferences."""
        try:
            wanted = max(1, min(20, int(limit or 5)))
        except (TypeError, ValueError):
            wanted = 5
        excluded = {
            str(item or "").strip()
            for item in (exclude_ids or [])
            if str(item or "").strip()
        }
        if self.offline_mode:
            return [item for item in self._fixtures() if item.video_id not in excluded][:wanted]

        prefs = [
            str(item or "").strip()
            for item in (preferences or [])
            if str(item or "").strip()
        ]
        items: list[VideoItem] = []
        words: list[str] = []

        api_items, api_words = await self._fetch_api_base_feed(wanted)
        items.extend(api_items)
        words.extend(api_words)

        if len(items) < wanted:
            hot_items, hot_words = await self._fetch_hot_billboard(wanted)
            items.extend(hot_items)
            words.extend(hot_words)

        if not items:
            # 线上失败 -> 空列表（本次心跳静默跳过），绝不写入假视频。
            return []

        if prefs:
            for item in items:
                if not item.matched_preference:
                    item.matched_preference = self._match_preference(item, prefs, words)
            items.sort(
                key=lambda item: self._relevance_score(item, prefs, words), reverse=True
            )

        result: list[VideoItem] = []
        seen: set[str] = set()
        for item in items:
            if not item or not item.video_id:
                continue
            if item.video_id in seen or item.video_id in excluded:
                continue
            seen.add(item.video_id)
            result.append(item)
            if len(result) >= wanted:
                break
        return result

    async def _fetch_api_base_feed(
        self, limit: int
    ) -> tuple[list[VideoItem], list[str]]:
        if not self.api_base:
            return [], []
        data = await self._request_json(
            f"{self.api_base}/api/douyin/web/fetch_hot_search_result",
            timeout=min(self.timeout, 4.0),
        )
        if data is None:
            return [], []
        return self._awemes_to_items(data), self._extract_words(data)

    async def _fetch_hot_billboard(
        self, limit: int
    ) -> tuple[list[VideoItem], list[str]]:
        items: list[VideoItem] = []
        words: list[str] = []
        word_data = await self._request_json(_WORD_BILLBOARD_URL)
        if word_data is not None:
            words.extend(self._extract_words(word_data))
            items.extend(self._awemes_to_items(word_data))
        video_data = await self._request_json(
            _HOT_VIDEO_BILLBOARD_URL, {"count": max(10, limit * 3)}
        )
        if video_data is not None:
            words.extend(self._extract_words(video_data))
            items.extend(self._awemes_to_items(video_data))
        return items, words

    # ---- parsing helpers ---------------------------------------------
    @staticmethod
    def _extract_words(data: Any) -> list[str]:
        """Collect hot-search words from any known api_base / billboard shape."""
        words: list[str] = []

        def _push(value: Any) -> None:
            text = str(value or "").strip()
            if text and text not in words:
                words.append(text[:40])

        def _walk(node: Any, depth: int = 0) -> None:
            if depth > 6 or len(words) >= 30:
                return
            if isinstance(node, dict):
                for key in ("word", "hot_word", "word_text", "sentence"):
                    if isinstance(node.get(key), str):
                        _push(node.get(key))
                for key in ("word_list", "hot_word_list", "hot_words", "wordList"):
                    value = node.get(key)
                    if isinstance(value, list):
                        for entry in value:
                            if isinstance(entry, str):
                                _push(entry)
                            elif isinstance(entry, dict):
                                _walk(entry, depth + 1)
                for value in node.values():
                    if isinstance(value, (dict, list)):
                        _walk(value, depth + 1)
            elif isinstance(node, list):
                for entry in node:
                    _walk(entry, depth + 1)

        _walk(data)
        return words

    @classmethod
    def _awemes_to_items(cls, data: Any) -> list[VideoItem]:
        awemes: list[dict[str, Any]] = []
        cls._collect_awemes(data, awemes)
        items: list[VideoItem] = []
        seen: set[str] = set()
        for aweme in awemes:
            item = cls.video_from_aweme(aweme)
            if item is None or item.video_id in seen:
                continue
            seen.add(item.video_id)
            items.append(item)
        return items

    @classmethod
    def _collect_awemes(
        cls, node: Any, out: list[dict[str, Any]], depth: int = 0
    ) -> None:
        if depth > 7 or len(out) >= 40:
            return
        if isinstance(node, dict):
            if "aweme_id" in node and (
                "desc" in node or "video" in node or "author" in node
            ):
                out.append(node)
                return
            for value in node.values():
                if isinstance(value, (dict, list)):
                    cls._collect_awemes(value, out, depth + 1)
        elif isinstance(node, list):
            for entry in node:
                cls._collect_awemes(entry, out, depth + 1)

    @staticmethod
    def _first_url(node: Any) -> str:
        """Extract the first URL from ``{"url_list": [...]}`` / list / string."""
        if isinstance(node, str):
            return node.strip()
        if isinstance(node, dict):
            for key in ("url_list", "urlList", "uri"):
                value = node.get(key)
                if isinstance(value, list) and value:
                    for entry in value:
                        if isinstance(entry, str) and entry.strip():
                            return entry.strip()
                elif isinstance(value, str) and value.strip():
                    return value.strip()
            for key in ("url", "src"):
                value = node.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        if isinstance(node, list):
            for entry in node:
                found = DouyinAdapter._first_url(entry)
                if found:
                    return found
        return ""

    @staticmethod
    def clean_play_url(url: str) -> str:
        """Turn an aweme play URL into a watermark-free ``play`` MP4 URL."""
        text = str(url or "").strip()
        if not text:
            return ""
        text = text.replace("/playwm/", "/play/").replace("playwm", "play")
        if text.startswith("//"):
            text = "https:" + text
        return text

    @classmethod
    def video_from_aweme(
        cls, aweme: dict[str, Any], matched_preference: str = ""
    ) -> Optional[VideoItem]:
        if not isinstance(aweme, dict):
            return None
        aweme_id = str(
            aweme.get("aweme_id") or aweme.get("awemeId") or aweme.get("id") or ""
        ).strip()
        if not aweme_id:
            return None
        video = aweme.get("video") or {}
        author = aweme.get("author") or {}
        statistics = aweme.get("statistics") or {}
        cover = (
            cls._first_url(video.get("cover"))
            or cls._first_url(video.get("origin_cover"))
            or cls._first_url(video.get("dynamic_cover"))
            or cls._first_url(aweme.get("cover"))
        )
        play_url = (
            cls._first_url(video.get("play_addr"))
            or cls._first_url(video.get("play_addr_h264"))
            or cls._first_url(video.get("download_addr"))
            or cls._first_url(aweme.get("play_url"))
        )
        raw_duration = video.get("duration") or aweme.get("duration") or 0
        try:
            duration_ms = int(raw_duration or 0)
        except (TypeError, ValueError):
            duration_ms = 0
        duration = duration_ms // 1000 if duration_ms > 1000 else duration_ms
        tags: list[str] = []
        for extra in aweme.get("text_extra") or []:
            name = str((extra or {}).get("hashtag_name") or "").strip()
            if name and name not in tags:
                tags.append(name)
        for cha in aweme.get("cha_list") or []:
            name = str((cha or {}).get("cha_name") or "").strip()
            if name and name not in tags:
                tags.append(name)
        return VideoItem(
            platform="douyin",
            video_id=aweme_id,
            title=(str(aweme.get("desc") or aweme.get("title") or "").strip() or "抖音视频")[:120],
            author=str(
                author.get("nickname")
                or author.get("unique_id")
                or aweme.get("author_name")
                or "抖音创作者"
            ).strip(),
            share_url=f"https://www.douyin.com/video/{aweme_id}",
            cover_url=cover,
            description=str(aweme.get("desc") or "")[:160],
            duration_sec=max(0, int(duration or 0)),
            tags=tags[:6],
            raw_stream_url=cls.clean_play_url(play_url) or None,
            play_count=cls._as_int(statistics.get("play_count")),
            like_count=cls._as_int(statistics.get("digg_count")),
            matched_preference=str(matched_preference or ""),
        )

    @staticmethod
    def _as_int(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _match_preference(
        item: VideoItem, preferences: list[str], words: list[str]
    ) -> str:
        haystack = " ".join(
            [item.title, item.description, " ".join(item.tags or [])]
        )
        for preference in preferences:
            if preference and preference in haystack:
                return preference
        for preference in preferences:
            if not preference:
                continue
            for word in words:
                if preference in word or word in preference:
                    return preference
        return ""

    @staticmethod
    def _relevance_score(
        item: VideoItem, preferences: list[str], words: list[str]
    ) -> float:
        haystack = " ".join(
            [item.title, item.description, " ".join(item.tags or [])]
        )
        score = 0.0
        if item.matched_preference:
            score += 6.0
        for preference in preferences:
            if preference and preference in haystack:
                score += 4.0
        for word in words:
            if word and word in haystack:
                score += 1.0
        score += min(3.0, item.like_count / 200000.0)
        return score

    # ------------------------------------------------------------------
    # Video detail / raw stream
    # ------------------------------------------------------------------
    @staticmethod
    def extract_aweme_id(target: Any) -> str:
        text = str(target or "").strip()
        if not text:
            return ""
        if text.isdigit() and len(text) >= 6:
            return text
        for pattern in _AWEME_ID_PATTERNS:
            match = pattern.search(text)
            if match:
                return match.group(1)
        return ""

    async def fetch_video_detail(self, video_id_or_url: str) -> Optional[VideoItem]:
        """Parse a short link / share link / aweme id into a full ``VideoItem``."""
        target = str(video_id_or_url or "").strip()
        if not target:
            return None
        aweme_id = self.extract_aweme_id(target)
        if _SHORT_LINK_RE.search(target) or ("v.douyin.com" in target):
            resolved = await self._resolve_short_link(target)
            aweme_id = self.extract_aweme_id(resolved) or aweme_id
            if not aweme_id and resolved != target:
                target = resolved
        # 1) external parser service
        if self.api_base:
            share_target = (
                target
                if target.lower().startswith("http")
                else f"https://www.douyin.com/video/{aweme_id}"
            )
            data = await self._request_json(
                f"{self.api_base}/api/hybrid/video_data", {"url": share_target}
            )
            awemes: list[dict[str, Any]] = []
            self._collect_awemes(data, awemes)
            if awemes:
                video = self.video_from_aweme(awemes[0])
                if video is not None:
                    await self.enrich_video_for_watching(video)
                    return video
        # 2) SSR fallback (iesdouyin share page)
        if aweme_id:
            page = await self._request_text(
                _SSR_SHARE_URL.format(aweme_id=urllib.parse.quote(str(aweme_id)))
            )
            aweme = self.extract_aweme_from_ssr(page)
            if aweme is not None:
                video = self.video_from_aweme(aweme)
                if video is not None:
                    await self.enrich_video_for_watching(video)
                    return video
        return None

    @classmethod
    def extract_aweme_from_ssr(cls, page: str) -> Optional[dict[str, Any]]:
        """Parse ``_ROUTER_DATA`` / ``RENDER_DATA`` from the iesdouyin share page."""
        text = str(page or "")
        if not text:
            return None
        payloads: list[Any] = []
        match = _SCRIPT_ROUTER_RE.search(text)
        if match:
            try:
                payloads.append(json.loads(match.group(1)))
            except Exception:  # noqa: BLE001
                pass
        match = _SCRIPT_RENDER_RE.search(text)
        if match:
            try:
                payloads.append(json.loads(urllib.parse.unquote(match.group(1))))
            except Exception:  # noqa: BLE001
                pass
        for payload in payloads:
            awemes: list[dict[str, Any]] = []
            cls._collect_awemes(payload, awemes)
            if awemes:
                return awemes[0]
        # Last resort: a bare aweme JSON object embedded in the HTML.
        for candidate in re.findall(r"\{[^{}]*\"aweme_id\"[^{}]*\}", text):
            try:
                parsed = json.loads(html.unescape(candidate))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(parsed, dict):
                return parsed
        return None

    async def enrich_video_for_watching(
        self, video: VideoItem, resolve_stream: bool = False
    ) -> VideoItem:
        if video is None:
            return video
        if (not video.cover_url or not video.raw_stream_url) and video.video_id:
            detail = await self.fetch_video_detail(video.video_id)
            if detail is not None:
                video.merge_detail(detail)
        if self.hot_comments_limit > 0 and not video.hot_comments:
            video.hot_comments = await self.fetch_hot_comments(
                video.video_id, limit=self.hot_comments_limit
            )
        if resolve_stream and not video.raw_stream_url and video.video_id:
            video.raw_stream_url = await self.resolve_raw_video_stream(video.video_id)
        return video

    async def fetch_hot_comments(self, video_id: str, limit: int = 5) -> list[str]:
        """Fetch top Douyin comments through the parser service (best effort)."""
        aweme_id = self.extract_aweme_id(video_id)
        try:
            wanted = max(0, int(limit or 0))
        except (TypeError, ValueError):
            wanted = 5
        if not self.api_base or not aweme_id or wanted <= 0:
            return []
        data = await self._request_json(
            f"{self.api_base}/api/douyin/web/fetch_video_comments",
            {"aweme_id": aweme_id, "count": max(wanted, 3)},
        )
        if data is None:
            return []
        comments: list[str] = []

        def _walk(node: Any, depth: int = 0) -> None:
            if depth > 6 or len(comments) >= wanted:
                return
            if isinstance(node, dict):
                text = node.get("text")
                if isinstance(text, str) and text.strip() and text.strip() not in comments:
                    comments.append(text.strip()[:60])
                for value in node.values():
                    if isinstance(value, (dict, list)):
                        _walk(value, depth + 1)
            elif isinstance(node, list):
                for entry in node:
                    _walk(entry, depth + 1)

        _walk(data)
        return comments[:wanted]

    async def resolve_raw_video_stream(self, video_id: str) -> Optional[str]:
        detail = await self.fetch_video_detail(video_id)
        if detail is None:
            return None
        return detail.raw_stream_url

    async def resolve_stream_for(
        self, video_id: str, duration_sec: int = 0
    ) -> Optional[str]:
        try:
            duration = int(duration_sec or 0)
        except (TypeError, ValueError):
            duration = 0
        if duration <= 0 or duration > 180:
            return None
        return await self.resolve_raw_video_stream(video_id)

    # ------------------------------------------------------------------
    # Offline fixtures (explicit offline mode only!)
    # ------------------------------------------------------------------
    @staticmethod
    def _fixtures() -> list[VideoItem]:
        return [
            VideoItem(
                platform="douyin",
                video_id="DY73982104912",
                title="大学生宿舍低成本整活：用纸箱还原大型机甲变身现场",
                author="宿舍整活王",
                share_url="https://www.douyin.com/video/73982104912",
                description="工科宿舍周末闲得发慌，用快递纸箱拼出了全套可动机甲",
                duration_sec=32,
                hot_comments=[
                    "宿管阿姨推门进来那一刻空气都安静了哈哈哈",
                    "别人上大学学知识，你们上大学搞军工是吧",
                ],
                tags=["游戏整活", "日常吐槽"],
                danmaku_sample=["纸箱机甲", "宿舍军工"],
            ),
            VideoItem(
                platform="douyin",
                video_id="DY73985512038",
                title="深夜街边偶遇会自己排队买烤肠的小流浪狗",
                author="夜宵观察员",
                share_url="https://www.douyin.com/video/73985512038",
                description="聪明修狗每天准时蹲在烤肠摊前摇尾巴等投喂",
                duration_sec=25,
                hot_comments=["修狗：老板记刚才那个帅哥账上！"],
                tags=["搞笑动物", "美食探店"],
                danmaku_sample=["修狗成精", "给我来一根"],
            ),
        ]
