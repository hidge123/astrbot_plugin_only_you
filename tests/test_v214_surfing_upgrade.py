"""v2.14 赛博冲浪深度升级离线回归测试。

覆盖：

1. ``surfing/link_resolver``：B 站 / 抖音链接、短链、裸 BV 番号与小程序的识别；
2. ``VideoItem`` 扩展字段（snapshots / danmaku / play / like / matched_preference）；
3. B 站适配器：WBI 签名、三路混合推荐（偏好搜索 / 随机热门翻页 / 排除已看）、
   ``videoshot`` 剧情雪碧图 + 弹幕抽样 + 热评 + 单视频详情，线上失败零假数据；
4. 抖音适配器：解析服务 / 公开热点榜单 / SSR ``_ROUTER_DATA``、无水印直链、失败零假数据；
5. ``VideoVisionProcessor``：封面 + 雪碧图多图输入、弹幕 / 热评 Prompt、评分区间、
   FFmpeg 九宫格临时文件清理；
6. ``CyberSurfingPipeline``：按角色 SQLite 持久化去重、人设挑片与雷点过滤、
   三级评分记忆分流、``inspect_shared_video`` 的 0 延迟复用；
7. ``PlatformBridge``：视频直发 / 封面图文 / 纯文本三级降级链路；
8. ``main``：``_pick_surf_share_target`` 群聊分享与 ``_inject_shared_video_context`` 注入；
9. 配置中心新增 4 个字段与 Web API ``share_mode`` / 弹幕详情。

全部离线（网络层与 Vision LLM 全部替换为 stub），使用临时 SQLite。
"""

import inspect
import json
import os
import sys
import tempfile
import time
import unittest
import zlib
from types import MethodType, SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import (  # noqa: E402
    DatabaseAsyncTestCase,
    FakeEvent,
    FakePlugin,
    FakeRequest,
    StubModelHub,
    build_fake_plugin,
    card_with,
    load_plugin_modules,
    make_plugin_config,
    make_soul,
)

mods = load_plugin_modules()

import OnlyYou.main as main_module  # noqa: E402
import OnlyYou.surfing.link_resolver as link_resolver  # noqa: E402
import OnlyYou.surfing.video_vision as video_vision_module  # noqa: E402

CyberSurfingPipeline = mods.surfing_pipeline.CyberSurfingPipeline
VideoItem = mods.surfing_pipeline.VideoItem
VideoReviewResult = mods.surfing_pipeline.VideoReviewResult
VideoVisionProcessor = video_vision_module.VideoVisionProcessor
BilibiliAdapter = mods.surfing_pipeline.BilibiliAdapter
DouyinAdapter = mods.surfing_pipeline.DouyinAdapter
MemoryManager = mods.memory_manager.MemoryManager
SessionBuffer = mods.context_budget.SessionBuffer
platform_bridge_module = mods.platform_bridge
PlatformBridge = mods.platform_bridge.PlatformBridge


# ===========================================================================
# helpers
# ===========================================================================
def bind_methods(fake, names):
    """Bind real unbound ``OnlyYouPlugin`` methods onto a fake ``self``."""
    for name in names:
        raw = inspect.getattr_static(main_module.OnlyYouPlugin, name)
        if isinstance(raw, staticmethod):
            setattr(fake, name, raw.__func__)
        else:
            setattr(fake, name, MethodType(raw, fake))
    return fake


class _RecordingMutator:
    def __init__(self):
        self.calls = []

    async def on_video_input(self, **kwargs):
        self.calls.append(kwargs)


class _FakeVision:
    def __init__(self, score=85, is_fallback=False):
        self.score = score
        self.is_fallback = is_fallback
        self.calls = []

    async def watch_and_evaluate(
        self, video, soul_name, soul_archetype, surfing_preferences, umo=None, **kwargs
    ):
        self.calls.append(
            {
                "video": video,
                "soul_name": soul_name,
                "soul_archetype": soul_archetype,
                "surfing_preferences": list(surfing_preferences or []),
                "umo": umo,
                "extras": dict(kwargs),
            }
        )
        return VideoReviewResult(
            video=video,
            score=self.score,
            commentary="笑死我了hhh",
            visual_notes="猫猫一本正经地尝了一口雪",
            is_fallback=self.is_fallback,
        )


def _video(video_id="BV1xx411c7mD", **kwargs):
    payload = {
        "platform": "bilibili",
        "video_id": video_id,
        "title": "猫猫第一次见到雪",
        "author": "猫猫观察日记",
        "share_url": f"https://www.bilibili.com/video/{video_id}",
        "cover_url": "https://i0.hdslb.com/cover.jpg",
        "duration_sec": 48,
        "tags": ["萌宠日常"],
        "hot_comments": ["笑死我了"],
        "danmaku_sample": ["哈哈哈哈"],
        "snapshots": ["https://i0.hdslb.com/shot.jpg"],
        "play_count": 120000,
        "like_count": 9000,
    }
    payload.update(kwargs)
    return VideoItem(**payload)


def _router(routes):
    """Build an async ``_request_json`` replacement keyed by URL substring."""

    async def _fake(url, params=None, sign=False, **kwargs):
        for needle, value in routes.items():
            if needle in str(url):
                return value(params) if callable(value) else value
        return None

    return _fake


# ===========================================================================
# 1. link_resolver
# ===========================================================================
class TestLinkResolver(unittest.TestCase):
    def test_bilibili_full_url(self):
        targets = link_resolver.extract_video_targets(
            "快看这个 https://www.bilibili.com/video/BV1xx411c7mD?share_source=qq 笑死"
        )
        assert targets == [
            ("bilibili", "https://www.bilibili.com/video/BV1xx411c7mD")
        ]
        assert link_resolver.extract_video_id("bilibili", targets[0][1]) == "BV1xx411c7mD"

    def test_bare_bv_and_first_link_only(self):
        targets = link_resolver.extract_video_targets(
            "BV1xx411c7mD 和 https://www.douyin.com/video/7418529630000"
        )
        assert targets == [("bilibili", "BV1xx411c7mD")]

    def test_av_number(self):
        targets = link_resolver.extract_video_targets("老视频 av170001 你看过没")
        assert targets == [("bilibili", "av170001")]
        assert link_resolver.extract_video_id("bilibili", "av170001") == "av170001"

    def test_b23_short_link(self):
        targets = link_resolver.extract_video_targets(
            "https://b23.tv/AbCd123，这个真的好笑"
        )
        assert targets == [("bilibili", "https://b23.tv/AbCd123")]

    def test_douyin_short_link(self):
        targets = link_resolver.extract_video_targets(
            "9.99 复制打开抖音 https://v.douyin.com/iRNBho6u/ 看看这个"
        )
        assert targets == [("douyin", "https://v.douyin.com/iRNBho6u/")]

    def test_douyin_video_and_iesdouyin(self):
        for text in (
            "https://www.douyin.com/video/7418529630000",
            "https://www.iesdouyin.com/share/video/7418529630000/?region=CN",
        ):
            targets = link_resolver.extract_video_targets(text)
            assert targets and targets[0][0] == "douyin"
            assert link_resolver.extract_video_id("douyin", targets[0][1]) == "7418529630000"

    def test_miniapp_card_payload(self):
        card = SimpleNamespace(
            message_obj=SimpleNamespace(
                message=[
                    SimpleNamespace(
                        data={"qqdocurl": "https://b23.tv/CardLink1"}
                    )
                ]
            )
        )
        targets = link_resolver.extract_video_targets("", raw_event=card)
        assert targets == [("bilibili", "https://b23.tv/CardLink1")]

    def test_qq_json_card_string_payload(self):
        payload = {
            "post_type": "message",
            "message": [
                {
                    "type": "json",
                    "data": {
                        "data": json.dumps(
                            {
                                "app": "com.tencent.miniapp_01",
                                "meta": {
                                    "detail_1": {
                                        "qqdocurl": "https://www.douyin.com/video/7418529630000"
                                    }
                                },
                            }
                        )
                    },
                }
            ],
        }
        targets = link_resolver.extract_video_targets("", raw_event=payload)
        assert targets == [("douyin", "https://www.douyin.com/video/7418529630000")]

    def test_scheme_less_links_are_normalized(self):
        targets = link_resolver.extract_video_targets(
            "bilibili.com/video/BV1xx411c7mD 和 v.douyin.com/abc123"
        )
        assert targets == [
            ("bilibili", "https://bilibili.com/video/BV1xx411c7mD")
        ]
        assert link_resolver.extract_video_targets("b23.tv/NoScheme") == [
            ("bilibili", "https://b23.tv/NoScheme")
        ]

    def test_no_link(self):
        assert link_resolver.extract_video_targets("今天天气真好", raw_event=None) == []
        assert link_resolver.contains_video_link("没有链接") is False

    def test_trailing_punctuation_is_stripped(self):
        targets = link_resolver.extract_video_targets("看这个 BV1xx411c7mD，笑死")
        assert targets == [("bilibili", "BV1xx411c7mD")]


# ===========================================================================
# 2. VideoItem extended fields
# ===========================================================================
class TestVideoItemExtensions(unittest.TestCase):
    def test_defaults_are_backward_compatible(self):
        item = VideoItem(
            platform="bilibili",
            video_id="BV1xx411c7mD",
            title="t",
            author="a",
            share_url="u",
        )
        assert item.snapshots == []
        assert item.danmaku_sample == []
        assert item.play_count == 0
        assert item.like_count == 0
        assert item.matched_preference == ""
        assert item.aid == 0 and item.cid == 0
        assert "暂无热评" in item.format_brief()

    def test_watch_context_and_merge_detail(self):
        item = _video(snapshots=[], danmaku_sample=[], hot_comments=[], play_count=0)
        context = item.watch_context()
        assert context["title"] == "猫猫第一次见到雪"
        detail = _video(
            cover_url="https://cdn/cover2.jpg",
            snapshots=["https://cdn/shot.jpg"],
            danmaku_sample=["弹幕A"],
            hot_comments=["热评A"],
            play_count=999,
            cid=123,
            raw_stream_url="https://cdn/v.mp4",
        )
        item.merge_detail(detail)
        assert item.snapshots == ["https://cdn/shot.jpg"]
        assert item.danmaku_sample == ["弹幕A"]
        assert item.hot_comments == ["热评A"]
        assert item.play_count == 999
        assert item.cid == 123
        assert item.raw_stream_url == "https://cdn/v.mp4"


# ===========================================================================
# 3. Bilibili adapter
# ===========================================================================
class TestBilibiliAdapter(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        BilibiliAdapter._wbi_cache = None
        BilibiliAdapter._buvid_cache = None

    def test_cookie_header_parsing(self):
        cookies = BilibiliAdapter.parse_cookie_header(
            "SESSDATA=abc; bili_jct=def; broken; empty="
        )
        assert cookies == {"SESSDATA": "abc", "bili_jct": "def"}

    async def test_anonymous_buvid_is_attached(self):
        class _SpiResponse:
            def json(self):
                return {"code": 0, "data": {"b_3": "BUV3", "b_4": "BUV4"}}

        class _FakeClient:
            def __init__(self):
                self.cookies = {}
                self.calls = 0

            async def get(self, url):
                self.calls += 1
                return _SpiResponse()

        adapter = BilibiliAdapter(offline_mode=False)
        client = _FakeClient()
        await adapter._attach_cookies(client)
        assert client.cookies == {"buvid3": "BUV3", "buvid4": "BUV4"}
        assert client.calls == 1
        # second call reuses the process-level cache
        client2 = _FakeClient()
        await adapter._attach_cookies(client2)
        assert client2.cookies["buvid3"] == "BUV3"
        assert client2.calls == 0

    async def test_configured_buvid_skips_fingerprint_fetch(self):
        class _FakeClient:
            def __init__(self):
                self.cookies = {}
                self.calls = 0

            async def get(self, url):
                self.calls += 1
                raise AssertionError("must not fetch spi when buvid is configured")

        adapter = BilibiliAdapter(
            cookie="SESSDATA=abc; buvid3=CONFIGURED", offline_mode=False
        )
        client = _FakeClient()
        await adapter._attach_cookies(client)
        assert client.cookies["buvid3"] == "CONFIGURED"
        assert client.cookies["SESSDATA"] == "abc"
        assert client.calls == 0

    def test_wbi_signing_is_stable_and_sanitized(self):
        img_key, sub_key = "a" * 32, "b" * 32
        signed = BilibiliAdapter.sign_wbi_params(
            {"foo": "bar", "baz": 1}, img_key, sub_key, wts=1700000000
        )
        assert signed["wts"] == 1700000000
        assert len(signed["w_rid"]) == 32
        reordered = BilibiliAdapter.sign_wbi_params(
            {"baz": 1, "foo": "bar"}, img_key, sub_key, wts=1700000000
        )
        assert reordered["w_rid"] == signed["w_rid"]
        changed = BilibiliAdapter.sign_wbi_params(
            {"foo": "bar", "baz": 1}, img_key, sub_key, wts=1700000001
        )
        assert changed["w_rid"] != signed["w_rid"]
        # B 站要求过滤 !'()* 字符
        dirty = BilibiliAdapter.sign_wbi_params(
            {"q": "a!'()*b"}, img_key, sub_key, wts=1700000000
        )
        clean = BilibiliAdapter.sign_wbi_params(
            {"q": "ab"}, img_key, sub_key, wts=1700000000
        )
        assert dirty["w_rid"] == clean["w_rid"]
        mixin = BilibiliAdapter._mixin_key(img_key, sub_key)
        assert len(mixin) == 32 and set(mixin) <= {"a", "b"}

    async def test_preference_search_stream(self):
        adapter = BilibiliAdapter(offline_mode=False, hot_comments_limit=0)
        calls = []

        def search(params):
            calls.append(("search", params))
            return {
                "code": 0,
                "data": {
                    "result": [
                        {
                            "bvid": "BV1xx411c7mD",
                            "title": '<em class="keyword">搞笑</em>整活名场面',
                            "author": "整活UP",
                            "pic": "//i0.hdslb.com/pic.jpg",
                            "duration": "1:30",
                            "tag": "搞笑,整活",
                            "play": "12.3万",
                            "like": 4567,
                        }
                    ]
                },
            }

        adapter._request_json = _router({"search/type": search})
        items = await adapter.fetch_recommend_feed(
            preferences=["搞笑整活"], limit=3, exclude_ids=[]
        )
        assert len(items) == 1
        item = items[0]
        assert item.video_id == "BV1xx411c7mD"
        assert item.title == "搞笑整活名场面"  # <em> 标签已清理
        assert item.cover_url == "https://i0.hdslb.com/pic.jpg"
        assert item.duration_sec == 90
        assert item.play_count == 123000
        assert item.like_count == 4567
        assert item.matched_preference == "搞笑整活"
        assert calls and calls[0][1]["page"] in (1, 2, 3)
        assert calls[0][1]["order"] in ("totalrank", "click", "dm")

    async def test_fetch_videoshot_storyboard(self):
        adapter = BilibiliAdapter(offline_mode=False)
        adapter._request_json = _router(
            {
                "videoshot": {
                    "data": {
                        "image": [
                            "//i0.hdslb.com/shot1.jpg",
                            "//i0.hdslb.com/shot2.jpg",
                            "//i0.hdslb.com/shot3.jpg",
                        ]
                    }
                }
            }
        )
        shots = await adapter.fetch_videoshot("BV1xx411c7mD")
        assert shots == [
            "https://i0.hdslb.com/shot1.jpg",
            "https://i0.hdslb.com/shot2.jpg",
        ]

    async def test_popular_random_page_skips_watched(self):
        adapter = BilibiliAdapter(offline_mode=False, hot_comments_limit=0)
        pages = []

        def popular(params):
            pages.append(params["pn"])
            return {
                "code": 0,
                "data": {
                    "list": [
                        {"bvid": "BVwatched01", "title": "已看过", "aid": 1},
                        {"bvid": "BVfresh0001", "title": "没看过", "aid": 2},
                    ]
                },
            }

        adapter._request_json = _router({"popular": popular})
        items = await adapter.fetch_recommend_feed(
            preferences=None, limit=3, exclude_ids=["BVwatched01"]
        )
        assert [item.video_id for item in items] == ["BVfresh0001"]
        assert pages and all(1 <= page <= 5 for page in pages)

    async def test_online_failure_never_fabricates_videos(self):
        adapter = BilibiliAdapter(offline_mode=False)

        async def failing(url, params=None, sign=False):
            return None

        adapter._request_json = failing
        assert await adapter.fetch_recommend_feed(preferences=["美食"], limit=4) == []
        assert await adapter.fetch_recommend_feed(preferences=None, limit=4) == []

    async def test_offline_mode_returns_fixtures(self):
        adapter = BilibiliAdapter(offline_mode=True)
        items = await adapter.fetch_recommend_feed(preferences=[], limit=5)
        assert items and all(item.platform == "bilibili" for item in items)
        assert items[0].video_id == "BV1xx411c7mD"

    async def test_video_detail_videoshot_danmaku_and_comments(self):
        adapter = BilibiliAdapter(offline_mode=False, hot_comments_limit=2)
        view = {
            "code": 0,
            "data": {
                "bvid": "BV1xx411c7mD",
                "aid": 12345678,
                "title": "猫猫尝雪",
                "desc": "猫第一次见到雪",
                "pic": "//i0.hdslb.com/cover.jpg",
                "duration": 47,
                "tname": "萌宠",
                "owner": {"name": "猫猫观察日记"},
                "stat": {"view": 120000, "like": 9000},
                "pages": [{"cid": 987654}],
            },
        }
        shot = {
            "code": 0,
            "data": {
                "image": ["//i0.hdslb.com/shot1.jpg", "//i0.hdslb.com/shot2.jpg"],
                "index": [0, 5, 10],
            },
        }
        replies = {
            "code": 0,
            "data": {
                "replies": [
                    {"content": {"message": "笑死我了"}},
                    {"content": {"message": "猫：雪没味道"}},
                ]
            },
        }
        danmaku_xml = (
            '<?xml version="1.0" encoding="UTF-8"?><i>'
            '<d p="1.0,1,25,16777215,1,0,abc,1">哈哈哈哈</d>'
            '<d p="2.0,1,25,16777215,1,0,abc,2">猫猫好憨</d>'
            '<d p="30.0,1,25,16777215,1,0,abc,3">雪：我被舔了</d>'
            '<d p="40.0,1,25,16777215,1,0,abc,4">哈哈哈哈</d>'
            "</i>"
        ).encode("utf-8")

        adapter._request_json = _router(
            {"videoshot": shot, "reply/main": replies, "web-interface/view": view}
        )

        async def fake_bytes(url, params=None):
            return danmaku_xml

        adapter._request_bytes = fake_bytes
        video = await adapter.fetch_video_detail("BV1xx411c7mD")
        assert video is not None
        assert video.title == "猫猫尝雪"
        assert video.author == "猫猫观察日记"
        assert video.play_count == 120000 and video.like_count == 9000
        assert video.duration_sec == 47
        assert video.cid == 987654 and video.aid == 12345678
        assert video.snapshots == [
            "https://i0.hdslb.com/shot1.jpg",
            "https://i0.hdslb.com/shot2.jpg",
        ]
        assert "哈哈哈哈" in video.danmaku_sample
        assert 1 <= len(video.danmaku_sample) <= 10
        assert video.hot_comments == ["笑死我了", "猫：雪没味道"]

    async def test_video_detail_resolves_b23_short_link(self):
        adapter = BilibiliAdapter(offline_mode=False)
        view = {
            "code": 0,
            "data": {
                "bvid": "BV1yy411c7CD",
                "aid": 2,
                "title": "短链视频",
                "owner": {"name": "UP"},
                "pages": [{"cid": 3}],
            },
        }

        async def fake_resolve(url):
            return "https://www.bilibili.com/video/BV1yy411c7CD"

        adapter._resolve_short_link = fake_resolve
        adapter._request_json = _router(
            {"web-interface/view": view, "videoshot": {"data": {"image": []}}}
        )

        async def empty_bytes(url, params=None):
            return b""

        adapter._request_bytes = empty_bytes
        video = await adapter.fetch_video_detail("https://b23.tv/xyz")
        assert video is not None and video.video_id == "BV1yy411c7CD"

    async def test_compressed_danmaku_is_decoded(self):
        adapter = BilibiliAdapter(offline_mode=False)
        xml = (
            '<i><d p="1.0,1,25,0,1,0,a,1">压缩弹幕</d></i>'
        ).encode("utf-8")
        compressor = zlib.compressobj(wbits=-15)
        compressed = compressor.compress(xml) + compressor.flush()

        async def fake_bytes(url, params=None):
            return compressed

        adapter._request_bytes = fake_bytes
        sample = await adapter.fetch_danmaku_sample(123, limit=5, duration_sec=10)
        assert sample == ["压缩弹幕"]


# ===========================================================================
# 4. Douyin adapter
# ===========================================================================
class TestDouyinAdapter(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _aweme(aweme_id, desc, author, duration_ms=45000, digg=12000, play="playwm", hashtag="深夜食堂"):
        return {
            "aweme_id": aweme_id,
            "desc": desc,
            "author": {"nickname": author},
            "video": {
                "cover": {"url_list": ["https://cdn/cover.jpg"]},
                "duration": duration_ms,
                "play_addr": {
                    "url_list": [
                        f"https://aweme.snssdk.com/aweme/v1/{play}/?video_id=v1"
                    ]
                },
            },
            "statistics": {"digg_count": digg, "play_count": 300000},
            "text_extra": [{"hashtag_name": hashtag}],
        }

    async def test_hot_billboard_feed_sorted_by_preference(self):
        adapter = DouyinAdapter(api_base="https://parser.example", offline_mode=False)
        match = self._aweme("7400000000000000001", "深夜食堂一人食拉面", "食堂阿婆")
        other = self._aweme(
            "7400000000000000002", "城市夜景延时摄影", "摄影师", hashtag="城市夜景"
        )
        adapter._request_json = _router(
            {
                "fetch_hot_search_result": {
                    "data": {"data": {"word_list": [{"word": "深夜食堂"}]}}
                },
                "billboard/word": {"word_list": [{"word": "深夜食堂"}]},
                "billboard/hot_video": {"aweme_list": [other, match]},
            }
        )
        items = await adapter.fetch_recommend_feed(
            preferences=["深夜食堂"], limit=5, exclude_ids=[]
        )
        assert len(items) == 2
        assert items[0].video_id == "7400000000000000001"
        assert items[0].matched_preference == "深夜食堂"
        assert items[0].duration_sec == 45
        assert items[0].like_count == 12000
        assert items[0].raw_stream_url.endswith("/play/?video_id=v1")
        assert "playwm" not in items[0].raw_stream_url
        assert items[0].share_url == (
            "https://www.douyin.com/video/7400000000000000001"
        )

    async def test_feed_failure_returns_empty_not_fixtures(self):
        adapter = DouyinAdapter(api_base="https://parser.example", offline_mode=False)

        async def failing(url, params=None, **kwargs):
            return None

        adapter._request_json = failing
        assert await adapter.fetch_recommend_feed(preferences=["美食"], limit=5) == []

    async def test_offline_mode_returns_fixtures(self):
        adapter = DouyinAdapter(offline_mode=True)
        items = await adapter.fetch_recommend_feed(preferences=[], limit=5)
        assert items and all(item.platform == "douyin" for item in items)

    async def test_ssr_video_detail(self):
        adapter = DouyinAdapter(api_base="", offline_mode=False)
        aweme = self._aweme(
            "7400000000000000001", "深夜食堂一人食拉面", "食堂阿婆", play="play"
        )
        payload = {
            "loaderData": {
                "video_(id)/page": {"videoInfoRes": {"item_list": [aweme]}}
            }
        }
        page = (
            "<html><script>window._ROUTER_DATA = "
            + json.dumps(payload)
            + "</script></html>"
        )

        async def no_json(url, params=None, **kwargs):
            return None

        async def fake_text(url, params=None, **kwargs):
            return page

        adapter._request_json = no_json
        adapter._request_text = fake_text
        video = await adapter.fetch_video_detail(
            "https://www.douyin.com/video/7400000000000000001"
        )
        assert video is not None
        assert video.video_id == "7400000000000000001"
        assert video.title == "深夜食堂一人食拉面"
        assert video.author == "食堂阿婆"
        assert video.raw_stream_url.endswith("/play/?video_id=v1")

    async def test_short_link_resolution(self):
        adapter = DouyinAdapter(api_base="", offline_mode=False)
        aweme = self._aweme("7400000000000000009", "短链视频", "作者", play="play")

        async def fake_resolve(url):
            return "https://www.iesdouyin.com/share/video/7400000000000000009/"

        async def no_json(url, params=None, **kwargs):
            return None

        async def fake_text(url, params=None, **kwargs):
            return (
                "<script>window._ROUTER_DATA = "
                + json.dumps(
                    {
                        "loaderData": {
                            "video": {"videoInfoRes": {"item_list": [aweme]}}
                        }
                    }
                )
                + "</script>"
            )

        adapter._resolve_short_link = fake_resolve
        adapter._request_json = no_json
        adapter._request_text = fake_text
        video = await adapter.fetch_video_detail("https://v.douyin.com/abc123/")
        assert video is not None and video.video_id == "7400000000000000009"


# ===========================================================================
# 5. VideoVisionProcessor
# ===========================================================================
class _CaptureHub:
    def __init__(self, result=None, raise_error=False):
        self.result = result
        self.raise_error = raise_error
        self.calls = []

    async def call_llm_json(self, **kwargs):
        self.calls.append(kwargs)
        if self.raise_error:
            raise RuntimeError("vision down")
        return self.result


class TestVideoVisionProcessor(unittest.IsolatedAsyncioTestCase):
    async def test_multi_image_prompt_with_danmaku_and_comments(self):
        hub = _CaptureHub(
            {"score": 90, "visual_notes": "猫猫尝雪", "commentary": "笑死我了"}
        )
        processor = VideoVisionProcessor(model_hub=hub)
        video = _video(
            snapshots=["https://i0.hdslb.com/shot.jpg"],
            danmaku_sample=["哈哈哈哈", "猫：没味道"],
            hot_comments=["笑死我了", "演技满分"],
        )
        result = await processor.watch_and_evaluate(
            video=video,
            soul_name="星野",
            soul_archetype="爱冲浪的邻家女孩",
            surfing_preferences=["萌宠日常"],
            soul_speaking_style="口语化短句，爱吐槽",
            soul_likes=["猫"],
            soul_dislikes=["恐怖"],
        )
        assert result.score == 90 and result.is_fallback is False
        prompt = hub.calls[0]["prompt"]
        assert "星野" in prompt and "萌宠日常" in prompt and "口语化短句" in prompt
        assert "哈哈哈哈" in prompt and "猫：没味道" in prompt
        assert "笑死我了" in prompt and "演技满分" in prompt
        assert ">=88" in prompt and "65~79" in prompt and "雷点" in prompt
        assert "剧情多帧雪碧拼图" in prompt
        assert hub.calls[0]["image_urls"] == [
            "https://i0.hdslb.com/cover.jpg",
            "https://i0.hdslb.com/shot.jpg",
        ]

    async def test_to_dict_includes_v214_fields(self):
        result = VideoReviewResult(
            video=_video(danmaku_sample=["弹幕"], snapshots=["https://x/shot.jpg"]),
            score=88,
            commentary="好看",
            visual_notes="画面",
        )
        payload = result.to_dict()
        assert payload["danmaku_sample"] == ["弹幕"]
        assert payload["snapshots"] == ["https://x/shot.jpg"]
        assert payload["play_count"] == 120000
        assert payload["duration_sec"] == 48

    async def test_vision_failure_falls_back(self):
        processor = VideoVisionProcessor(model_hub=_CaptureHub(raise_error=True))
        result = await processor.watch_and_evaluate(
            video=_video(), soul_name="星野", soul_archetype="", surfing_preferences=[]
        )
        assert result.score == 60 and result.is_fallback is True
        assert result.commentary

    async def test_grid_generation_skips_without_ffmpeg(self):
        processor = VideoVisionProcessor(model_hub=_CaptureHub())
        processor.ffmpeg_path = lambda: ""
        assert (
            await processor.build_3x3_keyframe_grid("https://cdn/v.mp4", 60) is None
        )
        assert (
            await processor.build_3x3_keyframe_grid("not-a-url", 60) is None
        )

    async def test_grid_file_is_inlined_as_data_url(self):
        processor = VideoVisionProcessor(model_hub=_CaptureHub())
        fd, path = tempfile.mkstemp(prefix="onlyyou_grid_", suffix=".png")
        with os.fdopen(fd, "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\nfake")
        try:
            refs = processor._image_refs(_video(snapshots=[]), grid_path=path)
        finally:
            os.remove(path)
        assert refs and refs[-1].startswith("data:image/png;base64,")

    async def test_cleanup_temp_files(self):
        processor = VideoVisionProcessor(model_hub=_CaptureHub())
        fd, path = tempfile.mkstemp(prefix="onlyyou_grid_test_", suffix=".png")
        os.close(fd)
        processor._temp_files.append(path)
        processor.cleanup_temp_files()
        assert not os.path.exists(path)


# ===========================================================================
# 6. Pipeline: dedupe / candidate selection / tiered memory / inspect
# ===========================================================================
class SurfPipelineTestBase(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = make_plugin_config(
            surfing_config={
                "surf_memory_min_score": 65,
                "surf_share_min_score": 80,
                "surf_share_cooldown_minutes": 0,
                "send_raw_video": False,
                "share_attach_cover": True,
            }
        )
        self.memory = MemoryManager(self.db, StubModelHub(), self.config)
        self.session_buffer = SessionBuffer(self.config)
        self.mutator = _RecordingMutator()
        self.pipeline = CyberSurfingPipeline(
            model_hub=StubModelHub(),
            memory_manager=self.memory,
            session_buffer=self.session_buffer,
            schedule_mutator=self.mutator,
            plugin_config=self.config,
        )
        self.bili_feed = []
        self.douyin_feed = []
        self.vision = _FakeVision()
        self.pipeline.vision_processor = self.vision
        self._patch_adapters()
        self.soul = make_soul(
            "soul_a",
            card=card_with(
                identity={"name": "星野", "tagline": "爱冲浪的邻家女孩"},
                speech={"speaking_style": "口语化短句，爱吐槽"},
                interests={
                    "surfing_preferences": ["萌宠日常"],
                    "hobbies": ["做饭"],
                    "likes": "深夜食堂、猫",
                    "dislikes": "鬼畜、恐怖",
                },
            ),
        )

    def _patch_adapters(self):
        test = self

        class _FakeBilibili:
            def __init__(self, cookie="", **kwargs):
                self.cookie = cookie
                self.enriched = []
                self.details = []

            async def fetch_recommend_feed(self, preferences=None, limit=5, exclude_ids=None):
                return list(test.bili_feed)

            async def enrich_video_for_watching(self, video, resolve_stream=False):
                self.enriched.append(video.video_id)
                return video

        class _FakeDouyin:
            def __init__(self, api_base="", **kwargs):
                pass

            async def fetch_recommend_feed(self, preferences=None, limit=5, exclude_ids=None):
                return list(test.douyin_feed)

        from unittest import mock

        self._bili_patcher = mock.patch.object(
            mods.surfing_pipeline, "BilibiliAdapter", _FakeBilibili
        )
        self._douyin_patcher = mock.patch.object(
            mods.surfing_pipeline, "DouyinAdapter", _FakeDouyin
        )
        self._bili_patcher.start()
        self._douyin_patcher.start()
        self.addCleanup(self._bili_patcher.stop)
        self.addCleanup(self._douyin_patcher.stop)

    async def _history_rows(self, soul_id=None):
        if soul_id:
            return await self.db.fetchall(
                "SELECT * FROM surfing_history WHERE soul_id = ? ORDER BY id", (soul_id,)
            )
        return await self.db.fetchall("SELECT * FROM surfing_history ORDER BY id")

    async def _tier1_rows(self, soul_id):
        return await self.db.fetchall(
            "SELECT * FROM memories WHERE soul_id = ? AND memory_tier = 1",
            (soul_id,),
        )


class TestPerSoulPersistentDedupe(SurfPipelineTestBase):
    async def test_watched_ids_loaded_from_database_per_soul(self):
        await self.db.execute(
            "INSERT INTO surfing_history (soul_id, video_id, platform, title, author, "
            "watched_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("soul_a", "BVold000001", "bilibili", "旧视频", "UP", int(time.time())),
        )
        assert await self.pipeline._get_watched_ids("soul_a") == {"BVold000001"}
        assert await self.pipeline._get_watched_ids("soul_b") == set()

    async def test_restart_never_rewatches(self):
        self.bili_feed = [_video("BVonly00001")]
        first = await self.pipeline.surf_once(
            self.soul, mods.state_machine.BotState.IDLE
        )
        assert first is not None

        # Simulate a plugin restart: a brand-new pipeline instance shares the DB.
        restarted = CyberSurfingPipeline(
            model_hub=StubModelHub(),
            memory_manager=self.memory,
            session_buffer=self.session_buffer,
            schedule_mutator=self.mutator,
            plugin_config=self.config,
        )
        restarted.vision_processor = self.vision
        second = await restarted.surf_once(
            self.soul, mods.state_machine.BotState.IDLE
        )
        assert second is None
        assert len(self.vision.calls) == 1
        assert len(await self._history_rows("soul_a")) == 1

    async def test_souls_do_not_share_history(self):
        self.bili_feed = [_video("BVshared001")]
        first = await self.pipeline.surf_once(
            self.soul, mods.state_machine.BotState.IDLE
        )
        assert first is not None
        other_soul = make_soul("soul_b")
        second = await self.pipeline.surf_once(
            other_soul, mods.state_machine.BotState.IDLE
        )
        assert second is not None and second.video.video_id == "BVshared001"
        third = await self.pipeline.surf_once(
            self.soul, mods.state_machine.BotState.IDLE
        )
        assert third is None


class TestCandidateSelection(SurfPipelineTestBase):
    async def test_dislikes_are_filtered_before_vision(self):
        self.bili_feed = [
            _video("BVboring001", title="鬼畜区循环神曲合集", tags=["鬼畜"], matched_preference=""),
            _video("BVmatch0001", title="深夜食堂：一个人做饭也太治愈", tags=["美食"], matched_preference=""),
            _video("BVother0001", title="城市夜景航拍延时", tags=["摄影"], matched_preference=""),
        ]
        review = await self.pipeline.surf_once(
            self.soul, mods.state_machine.BotState.IDLE
        )
        assert review is not None
        assert review.video.video_id == "BVmatch0001"
        assert self.vision.calls[0]["video"].video_id == "BVmatch0001"
        assert self.vision.calls[0]["extras"]["soul_dislikes"] == ["鬼畜", "恐怖"]
        assert "猫" in self.vision.calls[0]["extras"]["soul_likes"]

    async def test_all_candidates_disliked_returns_none(self):
        self.bili_feed = [
            _video("BVhorror001", title="恐怖游戏深夜实况", tags=["恐怖"]),
            _video("BVguichu001", title="鬼畜调音名场面", tags=["鬼畜"]),
        ]
        review = await self.pipeline.surf_once(
            self.soul, mods.state_machine.BotState.IDLE
        )
        assert review is None
        assert self.vision.calls == []
        assert await self._history_rows("soul_a") == []

    async def test_watched_candidates_are_skipped(self):
        self.bili_feed = [_video("BVold000002"), _video("BVnew000002")]
        await self.db.execute(
            "INSERT INTO surfing_history (soul_id, video_id, platform, title, author, "
            "watched_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("soul_a", "BVold000002", "bilibili", "旧", "UP", int(time.time())),
        )
        review = await self.pipeline.surf_once(
            self.soul, mods.state_machine.BotState.IDLE
        )
        assert review is not None and review.video.video_id == "BVnew000002"


class TestTieredMemoryRouting(SurfPipelineTestBase):
    async def _watch_with_score(self, score, *, is_fallback=False):
        self.bili_feed = [_video(f"BVscore{score:03d}")]
        self.vision.score = score
        self.vision.is_fallback = is_fallback
        return await self.pipeline.surf_once(
            self.soul, mods.state_machine.BotState.IDLE
        )

    async def test_low_score_only_persists_history(self):
        review = await self._watch_with_score(50)
        assert review is not None and review.score == 50
        rows = await self._history_rows("soul_a")
        assert len(rows) == 1 and rows[0]["worth_sharing"] == 0
        assert await self._tier1_rows("soul_a") == []
        assert self.session_buffer._watched_videos == []
        assert self.mutator.calls == []

    async def test_mid_score_writes_tier1_importance_3(self):
        review = await self._watch_with_score(70)
        assert review is not None
        rows = await self._history_rows("soul_a")
        assert rows and rows[0]["worth_sharing"] == 0
        memories = await self._tier1_rows("soul_a")
        assert len(memories) == 1 and memories[0]["importance"] == 3
        assert "猫猫第一次见到雪" in self.session_buffer.get_recent_watched_video_text()
        assert self.mutator.calls == []

    async def test_high_score_writes_tier1_importance_5_and_mutation(self):
        review = await self._watch_with_score(90)
        assert review is not None
        rows = await self._history_rows("soul_a")
        assert rows and rows[0]["worth_sharing"] == 1
        memories = await self._tier1_rows("soul_a")
        assert len(memories) == 1 and memories[0]["importance"] == 5
        assert "一本正经" in memories[0]["content"]
        assert self.mutator.calls and self.mutator.calls[0]["video_score"] == 90

    async def test_vision_fallback_never_pollutes_memory(self):
        review = await self._watch_with_score(92, is_fallback=True)
        assert review is not None and review.is_fallback is True
        rows = await self._history_rows("soul_a")
        assert rows and rows[0]["worth_sharing"] == 0
        assert await self._tier1_rows("soul_a") == []
        assert self.session_buffer._watched_videos == []
        assert self.mutator.calls == []

    async def test_history_persists_v214_detail_columns(self):
        review = await self._watch_with_score(90)
        assert review is not None
        rows = await self._history_rows("soul_a")
        row = rows[0]
        assert json.loads(row["snapshots_json"]) == ["https://i0.hdslb.com/shot.jpg"]
        assert json.loads(row["danmaku_json"]) == ["哈哈哈哈"]
        assert row["play_count"] == 120000 and row["like_count"] == 9000
        assert row["duration_sec"] == 48
        listed = await self.pipeline.list_history(soul_id="soul_a")
        assert listed[0]["danmaku_sample"] == ["哈哈哈哈"]
        assert listed[0]["snapshots"] == ["https://i0.hdslb.com/shot.jpg"]
        assert listed[0]["duration_sec"] == 48


class TestInspectSharedVideo(SurfPipelineTestBase):
    async def test_already_watched_replays_without_network_or_vision(self):
        video = _video("BVwatched001")
        review = VideoReviewResult(
            video=video, score=91, commentary="这个我早就看过了", visual_notes="旧笔记"
        )
        await self.pipeline._persist_history(
            self.soul, video, review, worth_sharing=True
        )

        class _ExplodingAdapter:
            calls = 0

            async def fetch_video_detail(self, target):
                _ExplodingAdapter.calls += 1
                raise AssertionError("must not hit the network for a watched video")

        self.pipeline._make_adapter = lambda platform: _ExplodingAdapter()
        result = await self.pipeline.inspect_shared_video(
            "bilibili", "https://www.bilibili.com/video/BVwatched001", self.soul
        )
        assert result is not None
        assert result.score == 91 and result.commentary == "这个我早就看过了"
        assert result.video.danmaku_sample == ["哈哈哈哈"]
        assert _ExplodingAdapter.calls == 0
        assert self.vision.calls == []

    async def test_new_shared_video_is_watched_and_persisted(self):
        detail = _video("BVnewshare1", title="朋友发来的视频")

        class _DetailAdapter:
            calls = 0

            async def fetch_video_detail(self, target):
                _DetailAdapter.calls += 1
                assert target == "https://b23.tv/newshare"
                return detail

            async def enrich_video_for_watching(self, video, resolve_stream=False):
                return video

        self.pipeline._make_adapter = lambda platform: _DetailAdapter()
        self.vision.score = 84
        result = await self.pipeline.inspect_shared_video(
            "bilibili", "https://b23.tv/newshare", self.soul, umo="aiocqhttp:FriendMessage:1"
        )
        assert result is not None and result.score == 84
        assert _DetailAdapter.calls == 1
        assert self.vision.calls[0]["umo"] == "aiocqhttp:FriendMessage:1"
        rows = await self._history_rows("soul_a")
        assert rows and rows[0]["video_id"] == "BVnewshare1"
        assert rows[0]["worth_sharing"] == 1
        assert "BVnewshare1" in await self.pipeline._get_watched_ids("soul_a")

    async def test_unresolvable_shared_video_returns_none(self):
        class _NoneAdapter:
            async def fetch_video_detail(self, target):
                return None

        self.pipeline._make_adapter = lambda platform: _NoneAdapter()
        assert (
            await self.pipeline.inspect_shared_video(
                "douyin", "https://v.douyin.com/missing/", self.soul
            )
            is None
        )


# ===========================================================================
# 7. PlatformBridge media degradation chain
# ===========================================================================
class _ChainStub:
    def __init__(self):
        self.chain = []

    def message(self, item):
        self.chain.append(item)
        return self


class _CaptureContext:
    def __init__(self):
        self.sent = []
        self.fail_first = 0

    def get_config(self, umo=None):
        return {}

    async def send_message(self, umo, message):
        if self.fail_first > 0:
            self.fail_first -= 1
            raise RuntimeError("platform rejected this message")
        self.sent.append((umo, message))


class TestPlatformBridgeMedia(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._chain_patcher = unittest.mock.patch.object(
            platform_bridge_module, "MessageChain", _ChainStub
        )
        self._chain_patcher.start()
        self.addCleanup(self._chain_patcher.stop)
        self.context = _CaptureContext()
        self.bridge = PlatformBridge(self.context)
        self.buffer = SessionBuffer(make_plugin_config())

    async def test_video_is_sent_before_text(self):
        sent = await self.bridge.send_proactive_message(
            umo="aiocqhttp:FriendMessage:1",
            text="快看这个视频，笑死我了",
            session_buffer=self.buffer,
            video_url="https://cdn.example/v.mp4",
            image_url="https://cdn.example/cover.jpg",
        )
        assert sent is True
        assert len(self.context.sent) == 2
        first_chain = self.context.sent[0][1]
        assert isinstance(first_chain, _ChainStub)
        assert isinstance(first_chain.chain[0], platform_bridge_module.Video)
        second_chain = self.context.sent[1][1]
        assert second_chain.chain == ["快看这个视频，笑死我了"]
        assert self.buffer.get_window_contents("aiocqhttp:FriendMessage:1") == [
            "快看这个视频，笑死我了"
        ]

    async def test_video_failure_falls_back_to_cover(self):
        async def failed_video(umo, url):
            return False

        self.bridge.send_video_message = failed_video
        sent = await self.bridge.send_proactive_message(
            umo="umo",
            text="封面也不错",
            video_url="https://cdn.example/v.mp4",
            image_url="https://cdn.example/cover.jpg",
        )
        assert sent is True
        first_chain = self.context.sent[0][1]
        assert isinstance(first_chain.chain[0], platform_bridge_module.Image)
        assert self.context.sent[1][1].chain == ["封面也不错"]

    async def test_cover_rich_card_is_one_message(self):
        sent = await self.bridge.send_proactive_message(
            umo="umo",
            text="图文分享文案",
            image_url="https://cdn.example/cover.jpg",
        )
        assert sent is True
        assert len(self.context.sent) == 1
        chain = self.context.sent[0][1]
        assert isinstance(chain.chain[0], platform_bridge_module.Image)
        assert chain.chain[1] == "图文分享文案"

    async def test_rich_card_failure_splits_image_and_text(self):
        self.context.fail_first = 1
        sent = await self.bridge.send_proactive_message(
            umo="umo",
            text="拆成两条",
            image_url="https://cdn.example/cover.jpg",
        )
        assert sent is True
        assert len(self.context.sent) == 2
        assert isinstance(self.context.sent[0][1].chain[0], platform_bridge_module.Image)
        assert self.context.sent[1][1].chain == ["拆成两条"]

    async def test_media_failure_degrades_to_plain_text(self):
        async def failed(umo, url):
            return False

        self.bridge.send_video_message = failed
        self.bridge.send_image_message = failed
        sent = await self.bridge.send_proactive_message(
            umo="umo",
            text="至少还有文字",
            video_url="https://cdn.example/v.mp4",
            image_url="https://cdn.example/cover.jpg",
        )
        assert sent is True
        assert len(self.context.sent) == 1
        assert self.context.sent[0][1].chain == ["至少还有文字"]


# ===========================================================================
# 8. main.py: share target picking & shared-video context injection
# ===========================================================================
GROUP_A = "aiocqhttp:GroupMessage:111"
GROUP_B = "aiocqhttp:GroupMessage:222"
GROUP_C = "aiocqhttp:GroupMessage:333"


class TestSurfShareTarget(unittest.IsolatedAsyncioTestCase):
    def _build(self, *, allow_groups=True, groups=None, l3=None):
        self.buffer = SessionBuffer(make_plugin_config())
        config = make_plugin_config(
            surfing_config={"surf_share_allow_groups": allow_groups}
        )

        async def list_groups(soul_id=None):
            return list(groups or [])

        fake = FakePlugin(
            config=config,
            user_relation=SimpleNamespace(list_groups=list_groups),
            session_buffer=self.buffer,
        )
        fake._known_l3_umos = dict(l3 or {})
        bind_methods(
            fake,
            [
                "_pick_surf_share_target",
                "_latest_allowed_l3_umo",
                "_user_proactive_enabled",
                "_umo_is_group",
                "_surf_share_cfg",
                "_cfg_bool_value",
                "_topic_terms",
            ],
        )
        return fake

    @staticmethod
    def _group(umo, *, proactive=True, age_seconds=3600):
        return SimpleNamespace(
            umo=umo,
            proactive_enabled=proactive,
            last_active_at=int(time.time()) - age_seconds,
        )

    async def test_l3_private_wins_over_groups(self):
        fake = self._build(
            groups=[self._group(GROUP_A)], l3={"user-1": "aiocqhttp:FriendMessage:1"}
        )
        assert await fake._pick_surf_share_target(make_soul()) == (
            "aiocqhttp:FriendMessage:1"
        )

    async def test_topic_overlap_group_is_preferred(self):
        fake = self._build(groups=[self._group(GROUP_B), self._group(GROUP_A)])
        self.buffer.record_assistant_message(
            umo=GROUP_A, content="今天又刷到猫猫视频了，好可爱", soul_name="星野"
        )
        self.buffer.record_assistant_message(
            umo=GROUP_B, content="大家下班了吗", soul_name="星野"
        )
        review = SimpleNamespace(
            video=_video(tags=["猫猫", "萌宠日常"], title="猫猫第一次见到雪")
        )
        assert await fake._pick_surf_share_target(make_soul(), review) == GROUP_A

    async def test_disabled_group_is_skipped(self):
        fake = self._build(
            groups=[self._group(GROUP_A, proactive=False), self._group(GROUP_B)]
        )
        self.buffer.record_assistant_message(
            umo=GROUP_A, content="猫猫视频", soul_name="星野"
        )
        review = SimpleNamespace(video=_video(tags=["猫猫"]))
        assert await fake._pick_surf_share_target(make_soul(), review) == GROUP_B

    async def test_groups_disabled_by_config(self):
        fake = self._build(allow_groups=False, groups=[self._group(GROUP_A)])
        assert await fake._pick_surf_share_target(make_soul()) == ""

    async def test_no_target_returns_empty(self):
        fake = self._build(groups=[])
        assert await fake._pick_surf_share_target(make_soul()) == ""


class TestSurfShareMedia(unittest.IsolatedAsyncioTestCase):
    def _build(self, piping_config, resolver=None):
        config = make_plugin_config(surfing_config=piping_config)

        async def default_resolver(platform, video_id, duration):
            return None

        pipeline = SimpleNamespace(
            resolve_video_stream=resolver or default_resolver
        )
        fake = FakePlugin(config=config, surfing_pipeline=pipeline)
        bind_methods(
            fake,
            ["_build_surf_share_media", "_surf_share_cfg", "_cfg_bool_value"],
        )
        return fake

    async def test_direct_video_url_is_used(self):
        fake = self._build(
            {"send_raw_video": True, "share_attach_cover": True}
        )
        video = _video(duration_sec=60, raw_stream_url="https://cdn.example/v.mp4")
        image_url, video_url = await fake._build_surf_share_media(make_soul(), video)
        assert image_url == "https://i0.hdslb.com/cover.jpg"
        assert video_url == "https://cdn.example/v.mp4"

    async def test_long_video_never_resolves_stream(self):
        called = []

        async def resolver(platform, video_id, duration):
            called.append((platform, video_id, duration))
            return "https://cdn.example/long.mp4"

        fake = self._build({"send_raw_video": True}, resolver=resolver)
        video = _video(duration_sec=600, raw_stream_url="")
        image_url, video_url = await fake._build_surf_share_media(make_soul(), video)
        assert video_url is None and image_url
        assert called == []

    async def test_lazy_resolution_when_stream_missing(self):
        async def resolver(platform, video_id, duration):
            return "https://cdn.example/lazy.mp4"

        fake = self._build({"send_raw_video": True}, resolver=resolver)
        video = _video(duration_sec=45, raw_stream_url="")
        _image, video_url = await fake._build_surf_share_media(make_soul(), video)
        assert video_url == "https://cdn.example/lazy.mp4"

    async def test_cover_can_be_disabled(self):
        fake = self._build(
            {"send_raw_video": False, "share_attach_cover": False}
        )
        image_url, video_url = await fake._build_surf_share_media(
            make_soul(), _video(duration_sec=60)
        )
        assert image_url is None and video_url is None


class _InspectEvent(FakeEvent):
    def __init__(self, message_str="", message_obj=None):
        super().__init__(message_str=message_str)
        self.message_obj = message_obj
        self._extra = {}

    def get_extra(self, key):
        return self._extra.get(key)

    def set_extra(self, key, value):
        self._extra[key] = value


class TestSharedVideoContextInjection(unittest.IsolatedAsyncioTestCase):
    def _review(self):
        return VideoReviewResult(
            video=_video(
                title="朋友发来的猫猫视频",
                author="猫猫观察日记",
                danmaku_sample=["哈哈哈哈", "猫：没味道"],
                hot_comments=["笑死我了", "演技满分"],
                play_count=120000,
                like_count=9000,
                duration_sec=48,
            ),
            score=91,
            commentary="这猫也太憨了",
            visual_notes="橘猫一本正经地尝雪",
        )

    def _build(self, *, enabled=True, review=None):
        class _Inspector:
            def __init__(self):
                self.calls = []
                self.review = review

            async def inspect_shared_video(self, platform, target, soul, umo=None):
                self.calls.append(
                    {"platform": platform, "target": target, "umo": umo}
                )
                return self.review

        inspector = _Inspector()
        config = make_plugin_config(
            surfing_config={"parse_user_shared_links": enabled}
        )
        fake = FakePlugin(config=config, surfing_pipeline=inspector)
        bind_methods(fake, ["_inject_shared_video_context", "_cfg_bool_value"])
        return fake, inspector

    async def test_bilibili_link_injects_watch_context(self):
        review = self._review()
        fake, inspector = self._build(review=review)
        event = _InspectEvent(
            "快看 https://www.bilibili.com/video/BV1xx411c7mD 笑死我了"
        )
        req = FakeRequest(prompt="快看", system_prompt="BASE PROMPT")
        await fake._inject_shared_video_context(
            event, req, make_soul("soul_a"), "aiocqhttp:FriendMessage:1"
        )
        assert inspector.calls == [
            {
                "platform": "bilibili",
                "target": "https://www.bilibili.com/video/BV1xx411c7mD",
                "umo": "aiocqhttp:FriendMessage:1",
            }
        ]
        assert "BASE PROMPT" in req.system_prompt
        assert "最高优先级" in req.system_prompt
        assert "朋友发来的猫猫视频" in req.system_prompt
        assert "这猫也太憨了" in req.system_prompt
        assert event.get_extra("onlyyou_shared_video_injected") is True

    async def test_same_turn_is_not_inspected_twice(self):
        fake, inspector = self._build(review=self._review())
        event = _InspectEvent("https://b23.tv/xyz")
        req = FakeRequest(prompt="看看")
        await fake._inject_shared_video_context(
            event, req, make_soul("soul_a"), "umo"
        )
        await fake._inject_shared_video_context(
            event, req, make_soul("soul_a"), "umo"
        )
        assert len(inspector.calls) == 1
        assert req.system_prompt.count("朋友发来的猫猫视频") == 1

    async def test_disabled_switch_skips_inspection(self):
        fake, inspector = self._build(enabled=False, review=self._review())
        event = _InspectEvent("https://b23.tv/xyz")
        req = FakeRequest(prompt="看看", system_prompt="BASE")
        await fake._inject_shared_video_context(
            event, req, make_soul("soul_a"), "umo"
        )
        assert inspector.calls == []
        assert req.system_prompt == "BASE"

    async def test_no_link_and_failed_inspection_are_noops(self):
        fake, inspector = self._build(review=self._review())
        event = _InspectEvent("今天天气真好")
        req = FakeRequest(prompt="天气", system_prompt="BASE")
        await fake._inject_shared_video_context(
            event, req, make_soul("soul_a"), "umo"
        )
        assert inspector.calls == [] and req.system_prompt == "BASE"

        fake, inspector = self._build(review=None)
        event = _InspectEvent("https://b23.tv/xyz")
        req = FakeRequest(prompt="看看", system_prompt="BASE")
        await fake._inject_shared_video_context(
            event, req, make_soul("soul_a"), "umo"
        )
        assert inspector.calls and req.system_prompt == "BASE"

    async def test_miniapp_card_payload_is_detected(self):
        fake, inspector = self._build(review=self._review())
        payload = SimpleNamespace(
            message=[
                SimpleNamespace(
                    data={"qqdocurl": "https://www.bilibili.com/video/BV1xx411c7mD"}
                )
            ]
        )
        event = _InspectEvent("", message_obj=payload)
        req = FakeRequest(prompt="")
        await fake._inject_shared_video_context(
            event, req, make_soul("soul_a"), "umo"
        )
        assert inspector.calls and inspector.calls[0]["platform"] == "bilibili"


class TestModelPlanSanitizer(unittest.TestCase):
    """Real-machine finding: some main models prepend an English plan."""

    SAMPLES = (
        (
            "Reply naturally, no tools needed.看过了看过了，刚点开的",
            "看过了看过了，刚点开的",
        ),
        (
            "Just respond in character about the video.家人们，标题先给我干懵了",
            "家人们，标题先给我干懵了",
        ),
        (
            "Just react to the video. No tool needed.哈哈哈哈我刚点开看完",
            "哈哈哈哈我刚点开看完",
        ),
        (
            "Answer as 灵魂酱, chatting naturally about the video. No tools needed.笑死 这个真的好笑",
            "笑死 这个真的好笑",
        ),
        (
            "User sent a video link, and the system already gave me a simulated "
            '"watched" context for it. I should respond in persona with my reaction. '
            "No need to call tools.\n\nRespond naturally: 看了一眼…家人们",
            "看了一眼…家人们",
        ),
        (
            "用户问我那个视频好笑在哪。就自然吐槽回答，不需要工具。保持人设。笑死，好笑在「离谱」这俩字",
            "笑死，好笑在「离谱」这俩字",
        ),
        (
            "用户问的是刚发的东堂葵视频哪里好笑。直接聊就行，不用工具。用灵魂酱的语气。笑死，主要好笑在一点——东堂这家伙",
            "笑死，主要好笑在一点——东堂这家伙",
        ),
        (
            "用户发了个BV号问我觉得哪里好笑。这个是关于我刚看完的视频《东堂葵》。"
            "直接聊就行，不用工具。\n\n用灵魂酱的语气回答。要具体讲好笑点。笑死，这台词你听出来了吗",
            "笑死，这台词你听出来了吗",
        ),
        (
            "User asks about a Bilibili video — which relates to the memory: the video I just watched. "
            "Answer in persona.\n\nThe humor: swaps positions. Keep it short. 哈哈哈哈这个啊，我刚刷完",
            "哈哈哈哈这个啊，我刚刷完",
        ),
        (
            "我需要保持人设回答。这个视频太搞笑了",
            "这个视频太搞笑了",
        ),
    )

    def test_observed_plan_prefixes_are_stripped(self):
        for raw, expected in self.SAMPLES:
            assert main_module._strip_leading_model_plan(raw) == expected, raw

    def test_normal_replies_are_untouched(self):
        for raw in (
            "家人们，这个视频太好笑了",
            "OK. 这个我也看过",
            "Just kidding. 笑死",
            "hhh 笑死我了",
            "Just react to the video.",
            "这个视频太好笑了。我看完笑死",
            "我看完这个视频了，太好笑",
            "用户说的那个视频我也看过",
            "用户跟我讲了个笑话，笑死我了",
            "",
        ):
            assert main_module._strip_leading_model_plan(raw) == raw, raw

    def test_response_hook_uses_sanitizer(self):
        source = inspect.getsource(main_module.OnlyYouPlugin.on_llm_response_hook)
        assert "_strip_leading_model_plan" in source
        assert "onlyyou_shared_video_injected" in source


class TestSharedVideoStreamingSwitch(unittest.TestCase):
    def _build(self, enabled=True):
        config = make_plugin_config(
            surfing_config={"parse_user_shared_links": enabled}
        )
        fake = FakePlugin(config=config)
        bind_methods(
            fake, ["_maybe_disable_streaming_for_video_link", "_cfg_bool_value"]
        )
        return fake

    def test_link_turn_disables_streaming(self):
        fake = self._build()
        event = _InspectEvent("快看 https://www.bilibili.com/video/BV1xx411c7mD")
        fake._maybe_disable_streaming_for_video_link(event)
        assert event.get_extra("enable_streaming") is False

    def test_plain_turn_keeps_streaming(self):
        fake = self._build()
        event = _InspectEvent("今天天气真好")
        fake._maybe_disable_streaming_for_video_link(event)
        assert event.get_extra("enable_streaming") is None

    def test_disabled_switch_keeps_streaming(self):
        fake = self._build(enabled=False)
        event = _InspectEvent("https://b23.tv/xyz")
        fake._maybe_disable_streaming_for_video_link(event)
        assert event.get_extra("enable_streaming") is None


class TestMainHookContract(unittest.TestCase):
    def test_hook_calls_shared_video_injection(self):
        source = inspect.getsource(main_module.OnlyYouPlugin.on_llm_request_hook)
        assert "_inject_shared_video_context" in source

    def test_v214_helpers_exist(self):
        for name in (
            "_pick_surf_share_target",
            "_build_surf_share_media",
            "_inject_shared_video_context",
        ):
            assert hasattr(main_module.OnlyYouPlugin, name), name
        for name in (
            "_get_watched_ids",
            "_select_best_candidate",
            "inspect_shared_video",
            "enrich_video_for_watching",
            "resolve_video_stream",
            "_persist_history",
        ):
            assert hasattr(CyberSurfingPipeline, name), name


class TestSurfShareDispatch(unittest.IsolatedAsyncioTestCase):
    """End-to-end proactive share: media kwargs + link append."""

    class _Bridge:
        def __init__(self):
            self.sent = []

        async def send_proactive_message(
            self,
            umo,
            text,
            session_buffer=None,
            soul_name="Bot",
            audio_path=None,
            on_overflow_callback=None,
            image_url=None,
            video_url=None,
        ):
            self.sent.append(
                {
                    "umo": umo,
                    "text": text,
                    "image_url": image_url,
                    "video_url": video_url,
                }
            )
            return True

    class _Hub:
        async def call_llm_text(self, prompt="", role="main", umo=None, **kwargs):
            return "这只猫也太憨了 hhh"

        def get_tts_config(self, soul_id=None):
            return {"mode": "off"}

    def _build(self, **surfing_overrides):
        from _helpers import make_run

        config = make_plugin_config(
            surfing_config={
                "surf_share_min_score": 80,
                "surf_share_cooldown_minutes": 0,
                **surfing_overrides,
            }
        )
        self.bridge = self._Bridge()
        self.buffer = SessionBuffer(config)
        soul = make_soul("soul_a")
        fake = FakePlugin(
            config=config,
            session_buffer=self.buffer,
            platform_bridge=self.bridge,
            model_hub=self._Hub(),
        )
        fake._known_l3_umos = {"user-1": "aiocqhttp:FriendMessage:1"}
        bind_methods(
            fake,
            [
                "_maybe_share_surfed_video",
                "_build_surf_share_media",
                "_surf_share_cfg",
                "_cfg_bool_value",
                "_latest_allowed_l3_umo",
                "_user_proactive_enabled",
                "_pick_surf_share_target",
                "_umo_is_group",
                "_idle_roam_cooldown_seconds",
                "_render_soul_summary",
                "_maybe_synthesize_proactive",
            ],
        )
        run = make_run(soul_id=soul.soul_id)
        return fake, soul, run, run.slots[0]

    async def test_video_share_does_not_append_link(self):
        fake, soul, run, slot = self._build(send_raw_video=True)
        review = SimpleNamespace(
            video=_video(
                duration_sec=45,
                raw_stream_url="https://cdn.example/v.mp4",
                share_url="https://www.bilibili.com/video/BV1xx411c7mD",
            ),
            score=90,
            commentary="笑死",
            visual_notes="",
            is_fallback=False,
        )
        assert await fake._maybe_share_surfed_video(soul, run, slot, review) is True
        record = self.bridge.sent[0]
        assert record["video_url"] == "https://cdn.example/v.mp4"
        assert record["image_url"] == "https://i0.hdslb.com/cover.jpg"
        assert "🔗" not in record["text"]

    async def test_cover_share_appends_original_link(self):
        fake, soul, run, slot = self._build(send_raw_video=False)
        review = SimpleNamespace(
            video=_video(
                duration_sec=45,
                raw_stream_url="",
                share_url="https://www.bilibili.com/video/BV1xx411c7mD",
            ),
            score=90,
            commentary="笑死",
            visual_notes="",
            is_fallback=False,
        )
        assert await fake._maybe_share_surfed_video(soul, run, slot, review) is True
        record = self.bridge.sent[0]
        assert record["video_url"] is None
        assert record["image_url"] == "https://i0.hdslb.com/cover.jpg"
        assert "https://www.bilibili.com/video/BV1xx411c7mD" in record["text"]


class TestSurfingHistoryMigration(DatabaseAsyncTestCase):
    async def test_legacy_table_gets_v214_columns(self):
        await self.db.execute("DROP TABLE surfing_history")
        await self.db.execute(
            """
            CREATE TABLE surfing_history (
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
                watched_at INTEGER NOT NULL
            );
            """
        )
        await self.db._ensure_surfing_columns()
        columns = await self.db._table_columns("surfing_history")
        for column in (
            "snapshots_json",
            "danmaku_json",
            "matched_preference",
            "play_count",
            "like_count",
            "duration_sec",
        ):
            assert column in columns, column
        # Legacy rows keep safe defaults, new writes can persist v2.14 metadata.
        await self.db.execute(
            "INSERT INTO surfing_history (soul_id, video_id, platform, title, author, "
            "watched_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("soul_a", "BVlegacy001", "bilibili", "旧记录", "UP", int(time.time())),
        )
        row = await self.db.fetchone(
            "SELECT * FROM surfing_history WHERE video_id = ?", ("BVlegacy001",)
        )
        assert row["duration_sec"] == 0
        assert row["snapshots_json"] == "[]"


# ===========================================================================
# 9. Config center + Web API
# ===========================================================================
class TestConfigCenterV214(unittest.TestCase):
    def test_new_surfing_fields(self):
        fields = mods.config_manager.SECTION_MAP["surfing"].field_map()
        assert fields["parse_user_shared_links"].type == "bool"
        assert fields["parse_user_shared_links"].default is True
        assert fields["surf_memory_min_score"].type == "int"
        assert fields["surf_memory_min_score"].default == 65
        assert fields["share_attach_cover"].type == "bool"
        assert fields["share_attach_cover"].default is True
        assert fields["surf_share_allow_groups"].type == "bool"
        assert fields["surf_share_allow_groups"].default is False

    def test_memory_threshold_clamping(self):
        field = mods.config_manager.SECTION_MAP["surfing"].field_map()[
            "surf_memory_min_score"
        ]
        assert mods.config_manager.coerce_field_value(field, 999) == 100
        assert mods.config_manager.coerce_field_value(field, -5) == 0
        assert mods.config_manager.coerce_field_value(field, "72") == 72


class TestWebApiSurfShareModes(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.plugin, self.api = await build_fake_plugin(
            self.db, self.tmpdir, config=make_plugin_config()
        )
        self.soul = (await self.plugin.soul_manager.list_souls())[0]
        self.video = _video(
            video_id="BVshare0001",
            title="待分享视频",
            duration_sec=60,
            cover_url="https://cdn.example/cover.jpg",
        )
        self.review = VideoReviewResult(
            video=self.video, score=90, commentary="超好笑", visual_notes="画面笔记"
        )
        await self.plugin.surfing_pipeline._persist_history(
            self.soul, self.video, self.review, worth_sharing=True
        )
        self.sent = []

        async def fake_send(**kwargs):
            self.sent.append(kwargs)
            return True

        self.plugin.platform_bridge.send_proactive_message = fake_send

    async def call(self, method, handler, query=None, body=None):
        self.api.set_mock_request(method, query=query or {}, body=body or {})
        return await handler()

    async def _share(self, share_mode):
        self.sent.clear()
        response = await self.call(
            "POST",
            self.api.api_surfing_list_and_trigger,
            body={
                "action": "share",
                "soul_id": self.soul.soul_id,
                "video_id": self.video.video_id,
                "target_umo": "aiocqhttp:FriendMessage:1",
                "share_mode": share_mode,
            },
        )
        assert response["status"] == "ok", response
        return response["data"]

    async def test_get_returns_share_settings_and_detail(self):
        response = await self.call(
            "GET",
            self.api.api_surfing_list_and_trigger,
            query={"soul_id": self.soul.soul_id},
        )
        data = response["data"]
        assert data["share_settings"]["send_raw_video"] is True
        assert data["share_settings"]["share_attach_cover"] is True
        video = data["videos"][0]
        assert video["danmaku_sample"] == ["哈哈哈哈"]
        assert video["snapshots"] == ["https://i0.hdslb.com/shot.jpg"]
        assert video["duration_sec"] == 60

    async def test_cover_share_mode(self):
        data = await self._share("cover")
        assert data["media_mode"] == "image"
        assert self.sent[0]["image_url"] == "https://cdn.example/cover.jpg"
        assert not self.sent[0]["video_url"]

    async def test_text_share_mode(self):
        data = await self._share("text")
        assert data["media_mode"] == "text"
        assert not self.sent[0]["image_url"]
        assert not self.sent[0]["video_url"]

    async def test_video_share_mode_resolves_stream(self):
        async def resolver(platform, video_id, duration):
            return "https://cdn.example/v.mp4"

        self.plugin.surfing_pipeline.resolve_video_stream = resolver
        data = await self._share("video")
        assert data["media_mode"] == "video"
        assert self.sent[0]["video_url"] == "https://cdn.example/v.mp4"

    async def test_video_mode_falls_back_to_cover_on_failure(self):
        async def resolver(platform, video_id, duration):
            return None

        self.plugin.surfing_pipeline.resolve_video_stream = resolver
        data = await self._share("video")
        assert data["media_mode"] == "image"
        assert self.sent[0]["image_url"] == "https://cdn.example/cover.jpg"

    async def test_auto_mode_follows_config(self):
        async def resolver(platform, video_id, duration):
            return "https://cdn.example/auto.mp4"

        self.plugin.surfing_pipeline.resolve_video_stream = resolver
        data = await self._share("auto")
        assert data["media_mode"] == "video"
        assert self.sent[0]["video_url"] == "https://cdn.example/auto.mp4"


if __name__ == "__main__":
    unittest.main()
