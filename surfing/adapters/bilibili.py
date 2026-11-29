"""Bilibili video adapter (WBI search / rcmd / popular + videoshot + danmaku).

v2.14 深度升级：

1. **轻量内置 WBI 签名**：``/x/web-interface/nav`` 获取 ``img_key`` / ``sub_key``
   （内存缓存 6 小时，失败时平滑降级免签名接口），按 B 站标准 64 位混淆表生成
   ``w_rid`` / ``wts``，不引入任何重型第三方依赖；
2. **三路混合推荐流**：人设偏好关键词搜索（约 60%）+ Cookie 首页个性化推荐 +
   全站热门随机翻页（跳过 ``exclude_ids`` 已看视频）；
3. **真实数据优先**：线上请求失败时返回已抓到的有效列表（为空则本次心跳静默跳过），
   仅在显式离线模式（或 ``httpx`` 未安装的离线单测环境）启用离线 fixture；
4. **两阶段看片补全**：``videoshot`` 官方剧情雪碧图 + 高能弹幕抽样 + 热评 + 单视频详情；
5. **无水印 MP4 直链解析**（``dash`` / ``durl``）。

所有网络访问都收敛到 :meth:`BilibiliAdapter._request_json` /
:meth:`BilibiliAdapter._request_bytes`，离线单测可直接替换这两个方法。
"""

import hashlib
import html
import random
import re
import time
import urllib.parse
import zlib
from typing import Any, Optional

try:
    import httpx
except ImportError:  # pragma: no cover - offline unit tests / no httpx
    httpx = None

from .base import BaseVideoAdapter, VideoItem

#: B 站标准 WBI mixin key 混淆表（64 位）。
_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_AID_RE = re.compile(r"av(\d+)", re.IGNORECASE)
_B23_RE = re.compile(r"https?://b23\.tv/[0-9A-Za-z]+")
_EM_RE = re.compile(r"</?em[^>]*>")
_DM_P_RE = re.compile(r'<d\s+p="([^"]*)"[^>]*>(.*?)</d>', re.DOTALL)

_NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
_SEARCH_URL = "https://api.bilibili.com/x/web-interface/wbi/search/type"
_POPULAR_URL = "https://api.bilibili.com/x/web-interface/popular"
_RCMD_URL = "https://api.bilibili.com/x/web-interface/wbi/index/top/feed/rcmd"
_VIDEOSHOT_URL = "https://api.bilibili.com/x/player/videoshot"
_DANMAKU_URL = "https://api.bilibili.com/x/v1/dm/list.so"
_REPLY_URL = "https://api.bilibili.com/x/v2/reply/main"
_PLAYURL_URL = "https://api.bilibili.com/x/player/playurl"
_FINGER_SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"

#: WBI 签名缓存时长（秒）。
_WBI_CACHE_SECONDS = 6 * 3600

#: 匿名设备指纹（buvid3/buvid4）缓存时长：B 站风控 ``-412`` 的最小必要条件。
_BUVID_CACHE_SECONDS = 12 * 3600


def clean_search_title(text: Any) -> str:
    """Strip B 站 search highlight tags and unescape HTML entities."""
    raw = _EM_RE.sub("", str(text or ""))
    return html.unescape(raw).strip()


def parse_duration_text(text: Any) -> int:
    """``"12:34"`` / ``"1:02:03"`` / ``123`` -> seconds (0 on failure)."""
    if isinstance(text, (int, float)):
        try:
            return max(0, int(text))
        except (TypeError, ValueError):
            return 0
    raw = str(text or "").strip()
    if not raw:
        return 0
    if raw.isdigit():
        return int(raw)
    seconds = 0
    for part in raw.split(":"):
        try:
            seconds = seconds * 60 + int(part.strip() or 0)
        except (TypeError, ValueError):
            return 0
    return max(0, seconds)


def normalize_pic_url(url: Any) -> str:
    """B 站接口常返回 ``//i0.hdslb.com/...`` 协议相对地址。"""
    text = str(url or "").strip()
    if not text:
        return ""
    if text.startswith("//"):
        return "https:" + text
    return text


def sample_danmaku(entries: list[tuple[float, str]], duration: int = 0, limit: int = 10) -> list[str]:
    """Pick representative danmaku: time-bucket spread first, then by frequency."""
    if not entries:
        return []
    limit = max(1, int(limit or 10))
    counts: dict[str, int] = {}
    first_seen: dict[str, float] = {}
    for ts, text in entries:
        clean = str(text or "").strip()
        if not clean or len(clean) > 80:
            continue
        counts[clean] = counts.get(clean, 0) + 1
        first_seen.setdefault(clean, float(ts or 0.0))
    if not counts:
        return []
    span = float(duration or 0)
    if span <= 0:
        span = max(first_seen.values()) or 1.0
    buckets: dict[int, list[str]] = {}
    for text in counts:
        bucket = int(min(9, max(0, (first_seen[text] / span) * 10)))
        buckets.setdefault(bucket, []).append(text)
    picked: list[str] = []
    for bucket in sorted(buckets):
        candidates = buckets[bucket]
        candidates.sort(key=lambda item: (-counts[item], first_seen[item]))
        for text in candidates:
            if text not in picked:
                picked.append(text)
                break
        if len(picked) >= limit:
            break
    if len(picked) < limit:
        for text in sorted(counts, key=lambda item: (-counts[item], first_seen[item])):
            if text not in picked:
                picked.append(text)
            if len(picked) >= limit:
                break
    picked.sort(key=lambda item: first_seen.get(item, 0.0))
    return picked[:limit]


class BilibiliAdapter(BaseVideoAdapter):
    """Bilibili surfing adapter."""

    platform_name = "bilibili"

    #: 进程级共享的 WBI 密钥缓存：``(img_key, sub_key, fetched_at)``。
    _wbi_cache: Optional[tuple[str, str, float]] = None
    #: 进程级共享的匿名设备指纹缓存：``({"buvid3": ..., "buvid4": ...}, fetched_at)``。
    _buvid_cache: Optional[tuple[dict[str, str], float]] = None

    def __init__(
        self,
        cookie: str = "",
        timeout: float = 8.0,
        hot_comments_limit: int = 3,
        offline_mode: Optional[bool] = None,
    ):
        self.cookie = (cookie or "").strip()
        try:
            self.timeout = max(1.0, float(timeout))
        except (TypeError, ValueError):
            self.timeout = 8.0
        try:
            self.hot_comments_limit = max(0, int(hot_comments_limit))
        except (TypeError, ValueError):
            self.hot_comments_limit = 3
        # ``None`` -> auto: no httpx means we are in an offline unit-test env.
        self.offline_mode = (
            bool(offline_mode) if offline_mode is not None else httpx is None
        )

    # ------------------------------------------------------------------
    # HTTP helpers (single seam for offline tests)
    # ------------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        # 注：Cookie 统一走 client.cookies（见 ``_attach_cookies``），避免与匿名 buvid 冲突。
        return {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.bilibili.com/",
        }

    @staticmethod
    def parse_cookie_header(cookie: str) -> dict[str, str]:
        """Parse a ``Cookie: a=b; c=d`` config string into a dict."""
        result: dict[str, str] = {}
        for part in str(cookie or "").split(";"):
            if "=" not in part:
                continue
            key, _, value = part.partition("=")
            key = key.strip()
            value = value.strip()
            if key and value:
                result[key] = value
        return result

    async def _get_buvid(self, client: Any) -> dict[str, str]:
        """Anonymous device fingerprint (``buvid3`` / ``buvid4``) for B 站 risk control.

        Real-machine finding: ``/x/web-interface/view`` answers ``-412 request was
        banned`` from datacenter IPs unless a ``buvid3`` cookie is present.  The
        fingerprint is anonymous (no account credential), fetched from B 站's own
        public ``finger/spi`` endpoint and cached for 12 hours.
        """
        cached = type(self)._buvid_cache
        now = time.time()
        if cached and now - cached[1] < _BUVID_CACHE_SECONDS:
            return dict(cached[0])
        try:
            resp = await client.get(_FINGER_SPI_URL)
            data = (resp.json() or {}).get("data") or {}
            buvid: dict[str, str] = {}
            if data.get("b_3"):
                buvid["buvid3"] = str(data["b_3"])
            if data.get("b_4"):
                buvid["buvid4"] = str(data["b_4"])
            if buvid:
                type(self)._buvid_cache = (dict(buvid), now)
                return buvid
        except Exception:  # noqa: BLE001 - fingerprint is best effort
            pass
        return {}

    async def _attach_cookies(self, client: Any) -> None:
        """Merge configured cookies + anonymous buvid into the client jar."""
        cookies = self.parse_cookie_header(self.cookie)
        if not cookies.get("buvid3"):
            buvid = await self._get_buvid(client)
            for key, value in buvid.items():
                cookies.setdefault(key, value)
        if cookies:
            try:
                jar = getattr(client, "cookies", None)
                if hasattr(jar, "set"):
                    for key, value in cookies.items():
                        jar.set(key, value)
                elif hasattr(jar, "update"):
                    jar.update(cookies)
            except Exception:  # noqa: BLE001 - exotic client stub
                pass

    async def _request_json(
        self, url: str, params: Optional[dict[str, Any]] = None, sign: bool = False
    ) -> Any:
        """GET JSON (``None`` on any failure); optionally WBI-signed."""
        if httpx is None:
            return None
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                headers=self._headers(),
                follow_redirects=True,
            ) as client:
                await self._attach_cookies(client)
                query = dict(params or {})
                if sign:
                    keys = await self._get_wbi_keys(client)
                    if keys:
                        query = self.sign_wbi_params(query, keys[0], keys[1])
                    else:  # graceful degradation: unsigned request
                        query["wts"] = int(time.time())
                resp = await client.get(url, params=query)
                return resp.json()
        except Exception:  # noqa: BLE001 - network failure must degrade, not crash
            return None

    async def _request_bytes(
        self, url: str, params: Optional[dict[str, Any]] = None
    ) -> Optional[bytes]:
        if httpx is None:
            return None
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                headers=self._headers(),
                follow_redirects=True,
            ) as client:
                await self._attach_cookies(client)
                resp = await client.get(url, params=dict(params or {}))
                return resp.content
        except Exception:  # noqa: BLE001
            return None

    async def _resolve_short_link(self, url: str) -> str:
        """Follow a ``b23.tv`` short link; return the original URL on failure."""
        if httpx is None:
            return url
        try:
            async with httpx.AsyncClient(
                timeout=min(self.timeout, 6.0),
                headers=self._headers(),
                follow_redirects=True,
            ) as client:
                await self._attach_cookies(client)
                resp = await client.get(url)
                return str(getattr(resp, "url", "") or url)
        except Exception:  # noqa: BLE001
            return url

    # ------------------------------------------------------------------
    # WBI signing
    # ------------------------------------------------------------------
    @staticmethod
    def _mixin_key(img_key: str, sub_key: str) -> str:
        orig = str(img_key or "") + str(sub_key or "")
        if len(orig) < 64:
            return ""
        return "".join(orig[index] for index in _MIXIN_KEY_ENC_TAB)[:32]

    @classmethod
    def sign_wbi_params(
        cls,
        params: dict[str, Any],
        img_key: str,
        sub_key: str,
        wts: Optional[int] = None,
    ) -> dict[str, Any]:
        """Return ``params`` + ``wts`` + ``w_rid`` per B 站 WBI spec."""
        signed = {str(key): value for key, value in dict(params or {}).items()}
        signed["wts"] = int(wts if wts is not None else time.time())
        filtered = {
            key: re.sub(r"[!'()*]", "", str(value))
            for key, value in signed.items()
            if value is not None
        }
        query = urllib.parse.urlencode(sorted(filtered.items()))
        mixin_key = cls._mixin_key(img_key, sub_key)
        if mixin_key:
            signed["w_rid"] = hashlib.md5(
                (query + mixin_key).encode("utf-8")
            ).hexdigest()
        return signed

    async def _get_wbi_keys(self, client: Any) -> Optional[tuple[str, str]]:
        cached = type(self)._wbi_cache
        now = time.time()
        if cached and now - cached[2] < _WBI_CACHE_SECONDS:
            return cached[0], cached[1]
        try:
            resp = await client.get(_NAV_URL)
            data = resp.json()
            wbi_img = ((data or {}).get("data") or {}).get("wbi_img") or {}
            img_key = self._key_from_url(wbi_img.get("img_url"))
            sub_key = self._key_from_url(wbi_img.get("sub_url"))
            if img_key and sub_key:
                type(self)._wbi_cache = (img_key, sub_key, now)
                return img_key, sub_key
        except Exception:  # noqa: BLE001 - degrade to unsigned requests
            pass
        return None

    @staticmethod
    def _key_from_url(url: Any) -> str:
        raw = str(url or "").strip()
        if not raw:
            return ""
        name = raw.rsplit("/", 1)[-1]
        return name.split(".", 1)[0]

    # ------------------------------------------------------------------
    # Feed
    # ------------------------------------------------------------------
    async def fetch_recommend_feed(
        self,
        preferences: Optional[list[str]] = None,
        limit: int = 5,
        exclude_ids: Optional[list[str]] = None,
    ) -> list[VideoItem]:
        """Three-stream mixed recommendation feed (preferences + rcmd + popular)."""
        try:
            wanted = max(1, min(20, int(limit or 5)))
        except (TypeError, ValueError):
            wanted = 5
        excluded = {str(item or "").strip() for item in (exclude_ids or []) if str(item or "").strip()}
        if self.offline_mode:
            return [item for item in self._fixtures() if item.video_id not in excluded][:wanted]

        prefs = [str(item or "").strip() for item in (preferences or []) if str(item or "").strip()]
        collected: list[VideoItem] = []
        # 1) 人设偏好关键词搜索流（优先，约占 60% 候选）
        if prefs:
            pref_cap = max(1, int(round(wanted * 0.6 + 0.4)))
            collected.extend(
                await self._search_by_preferences(prefs, pref_cap, excluded)
            )
        # 2) Cookie 首页个性化推荐流
        if self.cookie and len(collected) < wanted:
            collected.extend(
                await self._fetch_rcmd(max(1, wanted - len(collected)), excluded)
            )
        # 3) 全站热门随机翻页流（兜底 / 补足）
        if len(collected) < wanted:
            collected.extend(
                await self._fetch_popular(max(1, wanted - len(collected)), excluded)
            )

        result: list[VideoItem] = []
        seen: set[str] = set()
        for item in collected:
            if not item or not item.video_id:
                continue
            if item.video_id in seen or item.video_id in excluded:
                continue
            seen.add(item.video_id)
            result.append(item)
            if len(result) >= wanted:
                break
        return result

    async def _search_by_preferences(
        self, preferences: list[str], cap: int, excluded: set[str]
    ) -> list[VideoItem]:
        try:
            picks = random.sample(
                preferences, k=min(len(preferences), random.choice([1, 2]))
            )
        except (ValueError, IndexError):
            picks = preferences[:1]
        items: list[VideoItem] = []
        for preference in picks:
            if len(items) >= cap:
                break
            order = random.choice(("totalrank", "click", "dm"))
            page = random.randint(1, 3)
            data = await self._request_json(
                _SEARCH_URL,
                {
                    "search_type": "video",
                    "keyword": preference,
                    "order": order,
                    "page": page,
                    "page_size": max(10, cap * 5),
                },
                sign=True,
            )
            result = ((data or {}).get("data") or {}).get("result") or []
            for entry in result:
                if not isinstance(entry, dict):
                    continue
                item = self._video_from_search(entry, preference)
                if item is None or item.video_id in excluded:
                    continue
                if any(existing.video_id == item.video_id for existing in items):
                    continue
                items.append(item)
                if len(items) >= cap:
                    break
        return items

    async def _fetch_popular(self, need: int, excluded: set[str]) -> list[VideoItem]:
        # 随机翻页 1..5，彻底解决以往死锁第 1 页前 4 条的问题。
        for _ in range(2):
            page = random.randint(1, 5)
            data = await self._request_json(
                _POPULAR_URL,
                {"ps": max(10, min(50, need * 5)), "pn": page},
            )
            raw_list = ((data or {}).get("data") or {}).get("list") or []
            items = [
                self._video_from_popular(entry)
                for entry in raw_list
                if isinstance(entry, dict)
            ]
            items = [
                item for item in items if item is not None and item.video_id not in excluded
            ]
            if items:
                return items
        return []

    async def _fetch_rcmd(self, need: int, excluded: set[str]) -> list[VideoItem]:
        data = await self._request_json(
            _RCMD_URL,
            {
                "fresh_type": 4,
                "fresh_idx": random.randint(1, 20),
                "ps": max(6, need * 3),
            },
            sign=True,
        )
        raw_list = ((data or {}).get("data") or {}).get("item") or []
        items = [
            self._video_from_rcmd(entry)
            for entry in raw_list
            if isinstance(entry, dict)
        ]
        return [
            item for item in items if item is not None and item.video_id not in excluded
        ]

    # ---- feed parsers -------------------------------------------------
    def _video_from_search(self, entry: dict[str, Any], preference: str) -> Optional[VideoItem]:
        bvid = str(entry.get("bvid") or "").strip()
        aid = entry.get("aid") or entry.get("id") or 0
        if not bvid:
            return None
        title = clean_search_title(entry.get("title")) or "B站视频"
        author = clean_search_title(entry.get("author")) or "UP主"
        tags = [
            part.strip()
            for part in str(entry.get("tag") or "").split(",")
            if part.strip()
        ]
        return VideoItem(
            platform="bilibili",
            video_id=bvid,
            title=title,
            author=author,
            share_url=f"https://www.bilibili.com/video/{bvid}",
            cover_url=normalize_pic_url(entry.get("pic")),
            description=clean_search_title(entry.get("description"))[:160],
            duration_sec=parse_duration_text(entry.get("duration")),
            tags=tags[:6] or ["热门"],
            play_count=self._as_count(entry.get("play")),
            like_count=self._as_count(entry.get("like")),
            matched_preference=str(preference or ""),
            aid=int(aid or 0) if str(aid or "").isdigit() else 0,
        )

    def _video_from_popular(self, entry: dict[str, Any]) -> Optional[VideoItem]:
        bvid = str(entry.get("bvid") or "").strip()
        aid = str(entry.get("aid") or "").strip()
        if not bvid:
            return None
        reason = ""
        raw_reason = entry.get("rcmd_reason")
        if isinstance(raw_reason, dict):
            reason = str(raw_reason.get("content") or "").strip()
        elif raw_reason:
            reason = str(raw_reason).strip()
        stat = entry.get("stat") or {}
        return VideoItem(
            platform="bilibili",
            video_id=bvid,
            title=str(entry.get("title") or "B站热门视频").strip(),
            author=str((entry.get("owner") or {}).get("name") or "UP主").strip(),
            share_url=f"https://www.bilibili.com/video/{bvid}",
            cover_url=normalize_pic_url(entry.get("pic")),
            description=str(entry.get("desc") or "")[:160],
            duration_sec=parse_duration_text(entry.get("duration")),
            hot_comments=[reason] if reason else [],
            tags=[str(entry.get("tname") or "热门")],
            play_count=self._as_count(stat.get("view")),
            like_count=self._as_count(stat.get("like")),
            aid=int(aid) if aid.isdigit() else 0,
        )

    def _video_from_rcmd(self, entry: dict[str, Any]) -> Optional[VideoItem]:
        bvid = str(entry.get("bvid") or "").strip()
        aid = str(entry.get("id") or entry.get("aid") or "").strip()
        if not bvid:
            return None
        reason = entry.get("rcmd_reason")
        if isinstance(reason, dict):
            reason = reason.get("content")
        stat = entry.get("stat") or {}
        return VideoItem(
            platform="bilibili",
            video_id=bvid,
            title=clean_search_title(entry.get("title")) or "B站推荐视频",
            author=str((entry.get("owner") or {}).get("name") or "UP主").strip(),
            share_url=f"https://www.bilibili.com/video/{bvid}",
            cover_url=normalize_pic_url(entry.get("pic")),
            description=str(entry.get("desc") or "")[:160],
            duration_sec=parse_duration_text(entry.get("duration")),
            hot_comments=[str(reason)] if reason else [],
            tags=[str(entry.get("tname") or "推荐")],
            play_count=self._as_count(stat.get("view")),
            like_count=self._as_count(stat.get("like")),
            aid=int(aid) if aid.isdigit() else 0,
        )

    @staticmethod
    def _as_count(value: Any) -> int:
        if isinstance(value, (int, float)):
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                return 0
        raw = str(value or "").strip()
        if not raw:
            return 0
        multiplier = 1
        if raw.endswith("万"):
            multiplier = 10000
            raw = raw[:-1]
        elif raw.endswith("亿"):
            multiplier = 100000000
            raw = raw[:-1]
        try:
            return max(0, int(float(raw) * multiplier))
        except (TypeError, ValueError):
            return 0

    # ------------------------------------------------------------------
    # Video detail / deep-watch enrichment
    # ------------------------------------------------------------------
    @staticmethod
    def extract_video_id(target: Any) -> tuple[str, int]:
        """``(bvid, aid)`` from a BV id / av id / bilibili URL (best effort)."""
        text = str(target or "").strip()
        bv_match = _BV_RE.search(text)
        if bv_match:
            return bv_match.group(1), 0
        aid_match = _AID_RE.search(text)
        if aid_match:
            return "", int(aid_match.group(1))
        return "", 0

    async def fetch_video_detail(self, video_id_or_url: str) -> Optional[VideoItem]:
        """Fetch one complete video by BV/av id or share link (incl. b23 short link)."""
        target = str(video_id_or_url or "").strip()
        if not target:
            return None
        if "b23.tv" in target:
            target = await self._resolve_short_link(target)
        bvid, aid = self.extract_video_id(target)
        if not bvid and not aid:
            return None
        params = {"bvid": bvid} if bvid else {"aid": aid}
        data = await self._request_json(_VIEW_URL, params)
        detail = ((data or {}).get("data") or {})
        if not isinstance(detail, dict) or not detail:
            return None
        video = self._video_from_view(detail)
        try:
            await self.enrich_video_for_watching(video)
        except Exception:  # noqa: BLE001 - enrichment is best effort
            pass
        return video

    def _video_from_view(self, detail: dict[str, Any]) -> VideoItem:
        bvid = str(detail.get("bvid") or "").strip()
        aid = detail.get("aid") or 0
        stat = detail.get("stat") or {}
        pages = detail.get("pages") or []
        cid = 0
        if pages and isinstance(pages[0], dict):
            cid = int(pages[0].get("cid") or 0)
        owner = detail.get("owner") or {}
        return VideoItem(
            platform="bilibili",
            video_id=bvid or (f"av{aid}" if aid else ""),
            title=str(detail.get("title") or "B站视频").strip(),
            author=str(owner.get("name") or "UP主").strip(),
            share_url=f"https://www.bilibili.com/video/{bvid}" if bvid else f"https://www.bilibili.com/video/av{aid}",
            cover_url=normalize_pic_url(detail.get("pic")),
            description=str(detail.get("desc") or "")[:200],
            duration_sec=parse_duration_text(detail.get("duration")),
            tags=[str(detail.get("tname") or "热门")],
            play_count=self._as_count(stat.get("view")),
            like_count=self._as_count(stat.get("like") or stat.get("favorite")),
            aid=int(aid or 0),
            cid=cid,
        )

    async def enrich_video_for_watching(
        self, video: VideoItem, resolve_stream: bool = False
    ) -> VideoItem:
        """Fill snapshots / danmaku / hot comments / stats before the Vision pass."""
        if video is None:
            return video
        bvid, aid = self.extract_video_id(video.video_id or video.share_url)
        bvid = bvid or (video.video_id if video.video_id.startswith("BV") else "")
        aid = int(video.aid or aid or 0)
        cid = int(video.cid or 0)
        if (not aid or not cid or not video.duration_sec) and (bvid or aid):
            params = {"bvid": bvid} if bvid else {"aid": aid}
            data = await self._request_json(_VIEW_URL, params)
            detail = (data or {}).get("data") or {}
            if isinstance(detail, dict) and detail:
                view_item = self._video_from_view(detail)
                video.merge_detail(view_item)
                aid = aid or view_item.aid
                cid = cid or view_item.cid
        # 1) 官方时间轴雪碧拼图
        if bvid and not video.snapshots:
            video.snapshots = await self.fetch_videoshot(bvid)
        # 2) 高能弹幕抽样
        if cid and not video.danmaku_sample:
            video.danmaku_sample = await self.fetch_danmaku_sample(
                cid, limit=10, duration_sec=int(video.duration_sec or 0)
            )
        # 3) 热评补全（feed 里的 rcmd_reason 不算真热评，不足时再补）
        if (
            aid
            and self.hot_comments_limit > 0
            and len(video.hot_comments) < self.hot_comments_limit
        ):
            comments = await self.fetch_hot_comments(
                str(aid), limit=self.hot_comments_limit
            )
            if comments:
                video.hot_comments = comments
        # 4) 无水印播放流（分享直发需要；无官方雪碧图时也用于 FFmpeg 九宫格兜底）
        if (resolve_stream or not video.snapshots) and (bvid or aid) and not video.raw_stream_url:
            video.raw_stream_url = await self._resolve_stream_with(bvid, aid, cid)
        return video

    async def fetch_videoshot(self, bvid: str, limit: int = 2) -> list[str]:
        """Official storyboard sprite URLs (``/x/player/videoshot``).

        B 站预先为整条视频生成若干张多帧拼图（一张图内按时间顺序含多个关键画面），
        无需下载视频 / 跑 FFmpeg 即可让 Vision 模型看到全片发展。
        """
        target = str(bvid or "").strip()
        if not target:
            return []
        shot = await self._request_json(
            _VIDEOSHOT_URL, {"bvid": target, "index": 1}
        )
        images = ((shot or {}).get("data") or {}).get("image") or []
        try:
            wanted = max(1, int(limit or 1))
        except (TypeError, ValueError):
            wanted = 1
        return [
            normalize_pic_url(item)
            for item in images[:wanted]
            if str(item or "").strip()
        ]

    async def fetch_danmaku_sample(
        self, cid: Any, limit: int = 10, duration_sec: int = 0
    ) -> list[str]:
        """Sample representative danmaku from the B 站 danmaku pool (XML/deflate)."""
        try:
            oid = int(str(cid or "0"))
        except (TypeError, ValueError):
            return []
        if oid <= 0:
            return []
        raw = await self._request_bytes(_DANMAKU_URL, {"oid": oid})
        if not raw:
            return []
        text = self._decode_danmaku(raw)
        entries: list[tuple[float, str]] = []
        for attr, body in _DM_P_RE.findall(text):
            try:
                ts = float(str(attr).split(",", 1)[0])
            except (TypeError, ValueError):
                ts = 0.0
            clean = html.unescape(re.sub(r"<[^>]+>", "", body or "")).strip()
            if clean:
                entries.append((ts, clean))
        duration = int(duration_sec or 0)
        if duration <= 0:
            duration = int(max((entry[0] for entry in entries), default=0))
        return sample_danmaku(entries, duration=duration, limit=max(1, int(limit or 10)))

    @staticmethod
    def _decode_danmaku(raw: bytes) -> str:
        for wbits in (15, -15, 47):
            try:
                return zlib.decompress(raw, wbits).decode("utf-8", "ignore")
            except Exception:  # noqa: BLE001 - try the next window size
                continue
        try:
            return raw.decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            return ""

    async def fetch_hot_comments(self, video_id: str, limit: int = 5) -> list[str]:
        """Fetch top replies for an aid / BV id on Bilibili."""
        try:
            wanted = max(0, int(limit or 0))
        except (TypeError, ValueError):
            wanted = 5
        if wanted <= 0:
            return []
        oid = str(video_id or "").strip()
        if not oid.isdigit():
            bvid, aid = self.extract_video_id(oid)
            if not aid and bvid:
                data = await self._request_json(_VIEW_URL, {"bvid": bvid})
                aid = int(((data or {}).get("data") or {}).get("aid") or 0)
            oid = str(aid)
        if not oid.isdigit() or int(oid) <= 0:
            return []
        data = await self._request_json(
            _REPLY_URL,
            {"type": 1, "oid": oid, "mode": 3, "ps": max(wanted, 3)},
        )
        payload = (data or {}).get("data") or {}
        replies = list(payload.get("top_replies") or []) + list(payload.get("replies") or [])
        comments: list[str] = []
        for reply in replies:
            message = str(((reply or {}).get("content") or {}).get("message") or "").strip()
            if message and message not in comments:
                comments.append(message[:60])
            if len(comments) >= wanted:
                break
        return comments

    async def resolve_raw_video_stream(self, video_id: str) -> Optional[str]:
        """Resolve a direct MP4 stream URL (``dash`` first, then legacy ``durl``)."""
        bvid, aid = self.extract_video_id(video_id)
        if not bvid and not aid:
            return None
        return await self._resolve_stream_with(bvid, aid, 0)

    async def _resolve_stream_with(
        self, bvid: str, aid: int = 0, cid: int = 0
    ) -> Optional[str]:
        """Internal resolver that reuses an already-known ``cid`` (avoids a view call)."""
        params: dict[str, Any] = {"bvid": bvid} if bvid else {"aid": aid}
        if not cid:
            view = await self._request_json(_VIEW_URL, params)
            detail = (view or {}).get("data") or {}
            pages = detail.get("pages") or []
            if pages and isinstance(pages[0], dict):
                cid = int(pages[0].get("cid") or 0)
            if not bvid:
                bvid = str(detail.get("bvid") or "")
        if not cid:
            return None
        play_params: dict[str, Any] = {
            "cid": cid,
            "fnval": 16,
            "qn": 32,
            "fourk": 1,
        }
        if bvid:
            play_params["bvid"] = bvid
        elif aid:
            play_params["avid"] = aid
        play = await self._request_json(_PLAYURL_URL, play_params)
        data = (play or {}).get("data") or {}
        dash = data.get("dash") or {}
        videos = dash.get("video") or []
        if videos and isinstance(videos[0], dict):
            stream = (
                videos[0].get("baseUrl")
                or videos[0].get("base_url")
                or (videos[0].get("backupUrl") or videos[0].get("backup_url") or [None])[0]
            )
            if stream:
                return str(stream)
        durl = data.get("durl") or []
        if durl and isinstance(durl[0], dict) and durl[0].get("url"):
            return str(durl[0]["url"])
        return None

    async def resolve_stream_for(
        self, video_id: str, duration_sec: int = 0
    ) -> Optional[str]:
        """Only resolve when the video is short enough to be sent as a raw file."""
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
        """Curated offline sample (never written to the DB unless offline mode)."""
        return [
            VideoItem(
                platform="bilibili",
                video_id="BV1xx411c7mD",
                title="当小猫咪发现自己假装晕倒就能骗到罐头后，演技彻底刹不住了",
                author="喵星观察局",
                share_url="https://www.bilibili.com/video/BV1xx411c7mD",
                description="橘猫为了骗零食上演奥斯卡级碰瓷",
                duration_sec=48,
                hot_comments=[
                    "奥斯卡欠它一座小金人哈哈哈哈",
                    "最后那个偷瞄铲屎官的小眼神绝了",
                    "猫：这罐头我吃得凭本事！",
                ],
                tags=["搞笑动物", "萌宠日常"],
                danmaku_sample=["哈哈哈哈哈哈", "影帝猫", "这演技绝了"],
            ),
            VideoItem(
                platform="bilibili",
                video_id="BV1yy411c7CD",
                title="打工人下班后的 10 分钟晚餐：一人食番茄牛腩面",
                author="深夜食堂研究所",
                share_url="https://www.bilibili.com/video/BV1yy411c7CD",
                description="暖黄色灯光下的一人食治愈晚餐",
                duration_sec=312,
                hot_comments=["看饿了", "这锅看着好香"],
                tags=["美食探店", "一人食"],
                danmaku_sample=["看饿了", "深夜放毒"],
            ),
        ]
