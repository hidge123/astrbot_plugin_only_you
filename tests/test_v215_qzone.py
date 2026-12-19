"""v2.15 QQ 空间主动发动态与空间互动离线回归测试。

覆盖（全部离线，零网络；HTTP 层与 OneBot 协议端均为 stub）：

1. ``qzone/client.py``：``g_tk`` 算法、Cookie / uin 解析、JSONP 解析、
   协议端自动 Cookie 优先 + 角色设置手动兜底、发 / 删说说、评论拉取与回复、
   点赞、好友动态流解析与接口失败降级；
2. ``qzone/pipeline.py``：四类说说灵感源与兜底文案、每日上限 / 冷却 / 触发概率
   三重门闸、发布落库 + Tier1 记忆 + 空间事件桥接；
3. 第一层 ``PostThreadContext``：原帖锚点 + 评论楼层链 + 关系画像 + 记忆召回，
   单帖单用户往返轮数上限防盖楼、``comment_id`` 幂等去重；
4. 第二层 ``SessionBuffer._recent_qzone_events``：摘要槽去重合并 / 容量 / TTL
   与聊天 System Prompt 注入（仅 IDLE）；
5. 第三层：有效空间互动写 Tier1 记忆并结算好感度；
6. 巡访 ★L3 / ◆L2 好友：关系门禁、``proactive_enabled`` 开关、12 小时时间窗、
   已互动幂等、自动点赞与选择性评论；
7. 配置中心「空间动态」分组与 Web API ``qzone/list_and_trigger`` 全链路。
"""

import inspect
import json
import os
import random
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import (  # noqa: E402
    DatabaseAsyncTestCase,
    FakeEvent,
    FakeRequest,
    FakeSoulManager,
    StubModelHub,
    build_fake_plugin,
    load_plugin_modules,
    make_plugin_config,
    make_run,
    make_slot,
    make_soul,
    make_user,
)

mods = load_plugin_modules()

import OnlyYou.main as main_module  # noqa: E402

qzone_client_mod = mods.qzone_client
qzone_pipeline_mod = mods.qzone_pipeline
QzoneClient = qzone_client_mod.QzoneClient
QzoneComment = qzone_client_mod.QzoneComment
QzoneCredentials = qzone_client_mod.QzoneCredentials
QzoneFeedItem = qzone_client_mod.QzoneFeedItem
QzonePipeline = qzone_pipeline_mod.QzonePipeline
SessionBuffer = mods.context_budget.SessionBuffer
ContextBudgetManager = mods.context_budget.ContextBudgetManager
BotState = mods.state_machine.BotState
UserTier = mods.state_machine.UserTier


# ===========================================================================
# stubs
# ===========================================================================
class FakeHeaders:
    """Minimal ``httpx.Headers`` stand-in supporting multi-value set-cookie."""

    def __init__(self, cookies=None):
        self._cookies = list(cookies or [])

    def get_list(self, key):
        if key.lower() == "set-cookie":
            return list(self._cookies)
        return []

    def get(self, key):
        values = self.get_list(key)
        return values[0] if values else None


class FakeResponse:
    def __init__(self, text="", status_code=200, set_cookies=None):
        self.text = text
        self.status_code = status_code
        self.headers = FakeHeaders(set_cookies)


class FakeHttpClient:
    """Minimal ``httpx.AsyncClient`` stand-in recording every request."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def _next(self):
        return self.responses.pop(0) if self.responses else FakeResponse("{}")

    async def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self._next()

    async def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self._next()

    async def aclose(self):
        pass


class FakeOneBotClient:
    """OneBot v11 client stand-in for ``get_login_info`` / ``get_cookies`` / 空间扩展动作."""

    def __init__(
        self,
        uin="10001",
        cookies="uin=o10001; skey=abc; p_skey=xyz",
        by_domain=None,
        action_results=None,
        unsupported=(),
        version_info=None,
    ):
        self.uin = uin
        self.cookies = cookies
        #: Optional ``{domain: cookie}`` map (mirrors NapCat's per-domain jars).
        self.by_domain = dict(by_domain or {})
        #: ``{action: result}`` for extension actions (send_qzone_msg ...).
        self.action_results = dict(action_results or {})
        #: Actions that raise "不支持的Api" like a protocol side without support.
        self.unsupported = set(unsupported)
        self.version_info = (
            dict(version_info)
            if version_info is not None
            else {"app_name": "NapCat.Onebot", "app_version": "4.9.0", "protocol_version": "v11"}
        )
        self.actions = []

    async def call_action(self, action, **params):
        self.actions.append((action, params))
        if action in self.unsupported:
            raise RuntimeError("不支持的Api " + action)
        if action == "get_login_info":
            return {"user_id": self.uin, "nickname": "Bot"}
        if action == "get_version_info":
            return dict(self.version_info)
        if action == "get_cookies":
            domain = str(params.get("domain") or "")
            if self.by_domain:
                return {"cookies": self.by_domain.get(domain, "")}
            return {"cookies": self.cookies}
        if action in self.action_results:
            return self.action_results[action]
        return None


class FakePlatformInstance:
    def __init__(self, platform_id, client, type_name="aiocqhttp"):
        self._platform_id = platform_id
        self._client = client
        self._type_name = type_name

    def meta(self):
        return SimpleNamespace(id=self._platform_id, name=self._type_name)

    def get_client(self):
        return self._client


class FakePlatformManager:
    def __init__(self, insts):
        self._insts = list(insts)

    def get_insts(self):
        return list(self._insts)


class FakeQzoneClient:
    """Recording Qzone client used by every pipeline test (never hits the network)."""

    def __init__(self):
        self.credentials = QzoneCredentials(
            uin="10001", cookie="uin=o10001; p_skey=xyz", gtk="123", source="manual"
        )
        self.published = []
        self.deleted = []
        self.comments = {}
        self.replies = []
        self.likes = []
        self.feeds = []
        self.user_feeds = {}
        self.publish_ok = True
        self.reply_ok = True
        self.like_ok = True
        self.comment_ok = True
        # OneBot 直发通道（default off so legacy tests keep using the cookie path）
        self.onebot = {
            "bound": True,
            "app": "NapCat.Onebot",
            "version": "4.9.0",
            "uin": "10001",
            "can_post": False,
            "can_delete": False,
            "verified": False,
        }
        self.onebot_publish_ok = False
        self.onebot_delete_ok = False
        self.onebot_posts = []
        self.onebot_deleted = []

    async def resolve_credentials(self, soul):
        return self.credentials

    async def probe(self, soul):
        payload = self.credentials.to_dict()
        payload["ok"] = self.credentials.ready
        payload["message"] = (
            "stub credentials" if self.credentials.ready else "未获取到 QQ 空间凭证"
        )
        return payload

    async def publish_emotion(self, content, credentials=None):
        if not self.publish_ok:
            return None
        tid = f"tid{len(self.published) + 1}"
        self.published.append({"tid": tid, "content": content})
        return tid

    async def delete_emotion(self, tid, credentials=None):
        self.deleted.append(tid)
        return True

    async def fetch_post_detail_and_comments(self, uin, tid, credentials=None):
        return list(self.comments.get(tid, []))

    async def reply_or_comment_post(
        self,
        host_uin,
        tid,
        content,
        reply_comment_id="",
        reply_uin="",
        credentials=None,
    ):
        if not self.reply_ok:
            return False
        self.replies.append(
            {
                "host_uin": host_uin,
                "tid": tid,
                "content": content,
                "comment_id": reply_comment_id,
                "reply_uin": reply_uin,
            }
        )
        return True

    async def like_post(self, host_uin, tid, unikey="", credentials=None):
        if not self.like_ok:
            return False
        self.likes.append({"host_uin": host_uin, "tid": tid, "unikey": unikey})
        return True

    async def fetch_friend_feeds(self, limit=15, credentials=None):
        return list(self.feeds)

    async def fetch_user_feeds(self, uin, limit=10, credentials=None):
        return list(self.user_feeds.get(uin, []))

    # ---- OneBot 直发通道（默认关闭，保持既有用例走 Cookie 路径） ----
    async def onebot_status(self, soul):
        return dict(self.onebot)

    async def onebot_uin(self, soul):
        return str(self.onebot.get("uin") or "")

    async def publish_via_onebot(self, soul, content, ugc_right=1):
        if not self.onebot_publish_ok:
            return None
        tid = f"obtid{len(self.onebot_posts) + 1}"
        self.onebot_posts.append({"tid": tid, "content": content})
        self.onebot["can_post"] = True
        return tid

    async def delete_via_onebot(self, soul, tid):
        if not self.onebot_delete_ok:
            return False
        self.onebot_deleted.append(tid)
        self.onebot["can_delete"] = True
        return True

    async def close(self):
        pass


# ===========================================================================
# 1. qzone/client.py
# ===========================================================================
class TestQzoneClientHelpers(unittest.TestCase):
    def test_gtk_algorithm(self):
        # hash = 5381; for c in key: hash += (hash << 5) + ord(c)
        assert qzone_client_mod.compute_gtk("p_skey=abc") == "193485963"
        # p_skey wins over skey
        assert qzone_client_mod.compute_gtk("skey=aaa; p_skey=abc") == "193485963"
        assert qzone_client_mod.compute_gtk("skey=abc") == "193485963"
        assert qzone_client_mod.compute_gtk("uin=o1") == ""
        assert qzone_client_mod.compute_gtk("") == ""

    def test_uin_extraction_and_normalization(self):
        assert qzone_client_mod.extract_uin_from_cookie("uin=o10001; skey=x") == "10001"
        assert qzone_client_mod.extract_uin_from_cookie("skey=x") == ""
        assert qzone_client_mod.normalize_uin("o10001") == "10001"
        assert qzone_client_mod.normalize_uin(10001) == "10001"
        assert qzone_client_mod.normalize_uin("") == ""

    def test_parse_jsonp(self):
        assert qzone_client_mod.parse_jsonp('{"code": 0}') == {"code": 0}
        assert qzone_client_mod.parse_jsonp('_Callback({"code": 0, "tid": "abc"});') == {
            "code": 0,
            "tid": "abc",
        }
        assert qzone_client_mod.parse_jsonp("frameElement.callback({});") == {}
        assert qzone_client_mod.parse_jsonp("<html>oops</html>") is None
        assert qzone_client_mod.parse_jsonp("") is None

    def test_cookie_helpers(self):
        has = qzone_client_mod.cookie_has_key
        assert has("uin=o1; p_skey=xyz", "p_skey") is True
        assert has("uin=o1; p_skey=", "p_skey") is False
        assert has("uin=o1; qzonetoken=x", "p_skey") is False
        merged = qzone_client_mod.merge_cookies("uin=o1; a=1", "uin=o1; b=2; a=")
        assert "a=1" in merged and "b=2" in merged
        assert merged.startswith("uin=o1")

    def test_cookie_value_shapes(self):
        flatten = qzone_client_mod._normalize_cookie_value
        assert flatten({"cookies": "a=1"}) == "a=1"
        assert flatten({"data": {"cookies": "b=2"}}) == "b=2"
        assert flatten({"uin": "o1", "skey": "s"}) == "uin=o1; skey=s"
        assert flatten("") == ""


class TestQzoneClientCredentials(unittest.IsolatedAsyncioTestCase):
    def make_soul(self, **settings):
        return make_soul("soul_cred", settings=settings)

    async def test_auto_credentials_win_over_manual(self):
        onebot = FakeOneBotClient()
        context = SimpleNamespace(
            platform_manager=FakePlatformManager([FakePlatformInstance("qqbot", onebot)])
        )
        client = QzoneClient(context=context)
        soul = make_soul(
            "soul_cred",
            bound_platforms=["qqbot"],
            settings={"qzone_cookie": "uin=o99999; p_skey=manual", "qzone_uin": "99999"},
        )
        credentials = await client.resolve_credentials(soul)
        assert credentials.ready is True
        assert credentials.source == "auto"
        assert credentials.uin == "10001"
        assert credentials.gtk == qzone_client_mod.compute_gtk(onebot.cookies)
        # get_cookies was asked for the qzone domain first.
        assert ("get_cookies", {"domain": "qzone.qq.com"}) in onebot.actions

    async def test_manual_fallback_when_no_bot_instance(self):
        client = QzoneClient(context=SimpleNamespace(platform_manager=None))
        soul = make_soul(
            "soul_cred",
            settings={"qzone_cookie": "uin=o99999; p_skey=manual", "qzone_uin": "99999"},
        )
        credentials = await client.resolve_credentials(soul)
        assert credentials.ready is True
        assert credentials.source == "manual"
        assert credentials.uin == "99999"

    async def test_manual_fallback_when_cookies_empty(self):
        onebot = FakeOneBotClient(cookies="")
        context = SimpleNamespace(
            platform_manager=FakePlatformManager([FakePlatformInstance("qqbot", onebot)])
        )
        client = QzoneClient(context=context)
        soul = make_soul(
            "soul_cred",
            bound_platforms=["qqbot"],
            settings={"qzone_cookie": "uin=o99999; p_skey=manual", "qzone_uin": "99999"},
        )
        credentials = await client.resolve_credentials(soul)
        assert credentials.ready is True
        assert credentials.source == "manual"

    async def test_auto_credentials_merge_skey_from_generic_jar(self):
        """NapCat 常把 p_skey/skey 放在 qq.com 的 Cookie 罐里，需合并后重算 g_tk。"""
        onebot = FakeOneBotClient(
            by_domain={
                "qzone.qq.com": "uin=o10001; qzonetoken=abc",
                "user.qzone.qq.com": "uin=o10001; qzonetoken=abc",
                "qq.com": "uin=o10001; skey=@abcdef; p_skey=xyz789",
                "": "uin=o10001; qzonetoken=abc",
            }
        )
        context = SimpleNamespace(
            platform_manager=FakePlatformManager([FakePlatformInstance("qqbot", onebot)])
        )
        client = QzoneClient(context=context)
        soul = make_soul("soul_cred", bound_platforms=["qqbot"], settings={})
        credentials = await client.resolve_credentials(soul)
        assert credentials.ready is True, credentials.to_dict()
        assert credentials.source == "auto"
        assert credentials.has_skey is True and credentials.has_p_skey is True
        assert "qzonetoken=abc" in credentials.cookie
        assert credentials.gtk == qzone_client_mod.compute_gtk("p_skey=xyz789")
        domains = [params.get("domain") for action, params in onebot.actions if action == "get_cookies"]
        assert "qq.com" in domains

    async def test_auto_cookie_without_skey_reports_actionable_error(self):
        onebot = FakeOneBotClient(
            by_domain={
                "qzone.qq.com": "uin=o10001; qzonetoken=abc",
                "qq.com": "uin=o10001; qzonetoken=abc",
            }
        )
        context = SimpleNamespace(
            platform_manager=FakePlatformManager([FakePlatformInstance("qqbot", onebot)])
        )
        client = QzoneClient(context=context)
        soul = make_soul("soul_cred", bound_platforms=["qqbot"], settings={})
        probe = await client.probe(soul)
        assert probe["ok"] is False
        assert probe["cookie_present"] is True
        assert probe["gtk_present"] is False
        assert probe["has_skey"] is False and probe["has_p_skey"] is False
        assert "p_skey/skey" in probe["message"]

    async def test_cookie_warm_up_exchanges_skey_for_p_skey(self):
        """只带 skey 的 Cookie 先访问空间首页，用 Set-Cookie 补出 p_skey 再算 g_tk。"""
        http = FakeHttpClient(
            [FakeResponse("", 200, set_cookies=["p_skey=warm123; path=/; domain=.qq.com"])]
        )
        client = QzoneClient(http_client=http)
        soul = make_soul(
            "soul_cred",
            settings={"qzone_cookie": "uin=o99999; skey=@abc", "qzone_uin": "99999"},
        )
        credentials = await client.resolve_credentials(soul)
        assert credentials.ready is True
        assert credentials.has_p_skey is True
        assert credentials.gtk == qzone_client_mod.compute_gtk("p_skey=warm123")
        assert "skey=@abc" in credentials.cookie
        assert http.calls and http.calls[0][0] == "GET"
        assert "user.qzone.qq.com/99999" in http.calls[0][1]
        # The status payload no longer warns once p_skey is present.
        probe = await client.probe(soul)
        assert probe["ok"] is True and not probe.get("warning")

    async def test_skey_only_cookie_is_not_ready_and_explains_p_skey(self):
        http = FakeHttpClient([FakeResponse("", 200, set_cookies=[])])
        client = QzoneClient(http_client=http)
        soul = make_soul(
            "soul_cred",
            settings={"qzone_cookie": "uin=o99999; skey=@abc", "qzone_uin": "99999"},
        )
        probe = await client.probe(soul)
        assert probe["ok"] is False
        assert probe["has_skey"] is True and probe["has_p_skey"] is False
        assert probe["gtk_present"] is True
        assert "p_skey" in probe["message"]

    async def test_manual_cookie_without_skey_is_not_ready(self):
        client = QzoneClient(context=SimpleNamespace(platform_manager=None))
        soul = make_soul(
            "soul_cred",
            settings={"qzone_cookie": "uin=o99999; qzonetoken=abc", "qzone_uin": "99999"},
        )
        probe = await client.probe(soul)
        assert probe["ok"] is False
        assert "p_skey/skey" in probe["message"]

    async def test_publish_via_onebot_returns_tid(self):
        """NapCat send_qzone_msg：不需要任何 Cookie 即可发说说。"""
        onebot = FakeOneBotClient(
            action_results={"send_qzone_msg": {"tid": "qztid1"}}
        )
        context = SimpleNamespace(
            platform_manager=FakePlatformManager([FakePlatformInstance("qqbot", onebot)])
        )
        client = QzoneClient(context=context)
        soul = make_soul("soul_cred", bound_platforms=["qqbot"], settings={})
        assert await client.publish_via_onebot(soul, "今晚的月亮真好看") == "qztid1"
        sent = [params for action, params in onebot.actions if action == "send_qzone_msg"]
        assert sent and sent[0]["content"] == "今晚的月亮真好看"
        assert sent[0]["ugc_right"] == 1
        # Capability learned from the real call -> status reports it.
        status = await client.onebot_status(soul)
        assert status["bound"] is True
        assert status["can_post"] is True
        assert status["app"] == "NapCat.Onebot"

    async def test_publish_via_onebot_unsupported_marks_capability_false(self):
        onebot = FakeOneBotClient(unsupported={"send_qzone_msg"})
        context = SimpleNamespace(
            platform_manager=FakePlatformManager([FakePlatformInstance("qqbot", onebot)])
        )
        client = QzoneClient(context=context)
        soul = make_soul("soul_cred", bound_platforms=["qqbot"], settings={})
        assert await client.publish_via_onebot(soul, "hi") is None
        status = await client.onebot_status(soul)
        assert status["bound"] is True
        assert status["can_post"] is False
        assert status["verified"] is True

    async def test_onebot_status_non_napcat_is_unknown(self):
        onebot = FakeOneBotClient(
            version_info={"app_name": "Lagrange.OneBot", "app_version": "1.2.3"}
        )
        context = SimpleNamespace(
            platform_manager=FakePlatformManager([FakePlatformInstance("qqbot", onebot)])
        )
        client = QzoneClient(context=context)
        soul = make_soul("soul_cred", bound_platforms=["qqbot"], settings={})
        status = await client.onebot_status(soul)
        assert status["bound"] is True
        # Unknown until the first real call -> caller tries once then falls back.
        assert status["can_post"] is None and status["can_delete"] is None
        assert status["uin"] == "10001"

    async def test_delete_via_onebot(self):
        onebot = FakeOneBotClient(action_results={"delete_qzone_msg": None})
        context = SimpleNamespace(
            platform_manager=FakePlatformManager([FakePlatformInstance("qqbot", onebot)])
        )
        client = QzoneClient(context=context)
        soul = make_soul("soul_cred", bound_platforms=["qqbot"], settings={})
        assert await client.delete_via_onebot(soul, "qztid1") is True
        assert ("delete_qzone_msg", {"tid": "qztid1"}) in onebot.actions
        assert (await client.onebot_status(soul))["can_delete"] is True
        # Unsupported implementations degrade to False instead of raising.
        onebot2 = FakeOneBotClient(unsupported={"delete_qzone_msg"})
        client2 = QzoneClient(
            context=SimpleNamespace(
                platform_manager=FakePlatformManager(
                    [FakePlatformInstance("qqbot", onebot2)]
                )
            )
        )
        soul2 = make_soul("soul_cred", bound_platforms=["qqbot"], settings={})
        assert await client2.delete_via_onebot(soul2, "qztid1") is False
        assert (await client2.onebot_status(soul2))["can_delete"] is False

    async def test_no_credentials_reports_error(self):
        client = QzoneClient(context=SimpleNamespace(platform_manager=None))
        soul = make_soul("soul_cred")
        credentials = await client.resolve_credentials(soul)
        assert credentials.ready is False
        assert credentials.error
        probe = await client.probe(soul)
        assert probe["ok"] is False
        assert probe["cookie_present"] is False
        # The status payload must never leak the cookie value itself.
        assert "cookie" not in probe


class TestQzoneClientProtocol(unittest.IsolatedAsyncioTestCase):
    def build(self, responses):
        http = FakeHttpClient(responses)
        client = QzoneClient(http_client=http)
        credentials = QzoneCredentials(
            uin="10001", cookie="uin=o10001; p_skey=xyz", gtk="123", source="manual"
        )
        return client, http, credentials

    async def test_publish_emotion_returns_tid(self):
        client, http, credentials = self.build([FakeResponse('{"code":0,"tid":"abc123"}')])
        tid = await client.publish_emotion("今天天气不错", credentials)
        assert tid == "abc123"
        method, url, kwargs = http.calls[0]
        assert method == "POST"
        assert "emotion_cgi_publish_v6" in url and "g_tk=123" in url
        assert kwargs["data"]["con"] == "今天天气不错"
        assert kwargs["data"]["hostuin"] == "10001"
        assert "Cookie" in kwargs["headers"]

    async def test_publish_emotion_degrades(self):
        client, _http, credentials = self.build(
            [FakeResponse('{"code":-3000,"message":"no permission"}')]
        )
        assert await client.publish_emotion("x", credentials) is None
        client, _http, credentials = self.build([FakeResponse("", 500)])
        assert await client.publish_emotion("x", credentials) is None
        # No credentials -> no request at all.
        client, http, _credentials = self.build([])
        assert await client.publish_emotion("x", None) is None
        assert http.calls == []

    async def test_delete_emotion(self):
        """Endpoint/fields mirror NapCat's tested delete_qzone_msg implementation."""
        client, http, credentials = self.build([FakeResponse('{"subcode":0}')])
        assert await client.delete_emotion("abc123", credentials) is True
        url = http.calls[0][1]
        assert "emotion_cgi_delete_v6" in url and "g_tk=123" in url
        data = http.calls[0][2]["data"]
        assert data["tid"] == "abc123"
        assert data["hostuin"] == "10001"
        assert data["t1_source"] == "1"
        assert data["format"] == "json"
        assert data["qzreferrer"].endswith("/10001")
        # subcode != 0 -> rejected (qzone reports -200 for lost permissions).
        client, _http, credentials = self.build(
            [FakeResponse('{"subcode":-200,"message":"权限不足"}')]
        )
        assert await client.delete_emotion("abc123", credentials) is False
        # Old "del_v6" failure shape (HTTP 500 / empty body) degrades to False.
        client, _http, credentials = self.build([FakeResponse("", 500)])
        assert await client.delete_emotion("abc123", credentials) is False

    async def test_fetch_comments_jsonp(self):
        body = (
            '_Callback({"code":0,"data":{"comments":['
            '{"commentid":"c1","uin":"20002","name":"胡翔宇","content":"快去休息",'
            '"createTime":1763300000},'
            '{"commentid":"c2","uin":"30003","name":"阿泽","content":"哈哈",'
            '"createTime":1763300100}]}});'
        )
        client, http, credentials = self.build([FakeResponse(body)])
        comments = await client.fetch_post_detail_and_comments("10001", "tid1", credentials)
        assert [item.comment_id for item in comments] == ["c1", "c2"]
        assert comments[0].uin == "20002"
        assert comments[0].name == "胡翔宇"
        assert comments[0].content == "快去休息"
        assert "cgi_public_getcomment" in http.calls[0][1]
        assert http.calls[0][2]["params"]["tid"] == "tid1"

    async def test_reply_or_comment_post(self):
        client, http, credentials = self.build([FakeResponse('{"code":0}')])
        sent = await client.reply_or_comment_post(
            "10001", "tid1", "知道啦", reply_comment_id="c1", reply_uin="20002",
            credentials=credentials,
        )
        assert sent is True
        data = http.calls[0][2]["data"]
        assert data["topicId"] == "10001_tid1"
        assert data["content"] == "知道啦"
        assert data["commentId"] == "c1"
        assert data["replyUin"] == "20002"
        # Rejected reply -> False
        client, _http, credentials = self.build([FakeResponse('{"code":-4000}')])
        assert (
            await client.reply_or_comment_post("10001", "tid1", "x", credentials=credentials)
            is False
        )

    async def test_session_expired_flag_from_minus_3000(self):
        client, _http, credentials = self.build(
            [FakeResponse('{"code":-3000,"message":"请先登录空间"}')]
        )
        assert await client.publish_emotion("x", credentials) is None
        soul = make_soul(
            "soul_cred",
            settings={"qzone_cookie": "uin=o10001; p_skey=xyz", "qzone_uin": "10001"},
        )
        probe = await client.probe(soul)
        assert probe["session_expired"] is True
        assert probe.get("warning") is True
        assert "-3000" in probe["message"]
        # A successful call clears the flag.
        client, _http, credentials = self.build([FakeResponse('{"code":0}')])
        await client.publish_emotion("x", credentials)
        assert client._session_expired == {}

    async def test_like_post(self):
        client, http, credentials = self.build([FakeResponse('{"code":0}')])
        assert await client.like_post("20002", "tid1", "unikey-1", credentials) is True
        data = http.calls[0][2]["data"]
        assert data["unikey"] == "unikey-1"
        assert data["opuin"] == "10001"
        assert "internal_dolike_app" in http.calls[0][1]

    async def test_fetch_friend_feeds(self):
        body = (
            '_Callback({"code":0,"msglist":['
            '{"tid":"t1","uin":20002,"name":"胡翔宇","content":"数电逻辑图看到头秃",'
            '"created_time":1763300000,"unikey":"u1","cmtnum":2},'
            '{"tid":"t2","uin":30003,"name":"阿泽","content":"火锅",'
            '"created_time":1763290000,"unikey":"u2"}]});'
        )
        client, http, credentials = self.build([FakeResponse(body)])
        feeds = await client.fetch_friend_feeds(10, credentials=credentials)
        assert [item.tid for item in feeds] == ["t1", "t2"]
        assert feeds[0].uin == "20002"
        assert feeds[0].unikey == "u1"
        assert feeds[0].comment_count == 2
        assert "emotion_cgi_msglist_v6" in http.calls[0][1]


# ===========================================================================
# 2. SessionBuffer 空间事件桥接（第二层）
# ===========================================================================
class TestSessionBufferQzoneEvents(unittest.TestCase):
    def test_record_merge_cap_and_ttl(self):
        buffer = SessionBuffer(make_plugin_config())
        now = time.time()
        buffer.record_qzone_event(
            "soul_a", "你发了说说：「线稿收尾」", key="tid1", timestamp=now
        )
        buffer.record_qzone_event(
            "soul_a",
            "你发了说说：「线稿收尾」",
            key="tid1",
            timestamp=now,
            detail="★L3 胡翔宇 评论：「快去休息」 → 你回复：「知道啦」",
        )
        events = buffer.get_recent_qzone_events("soul_a")
        assert len(events) == 1, events
        assert events[0]["details"][0]["text"].startswith("★L3 胡翔宇")

        text = buffer.format_recent_qzone_events("soul_a", now=now + 120)
        assert "你发了说说" in text
        assert "└─" in text and "2分钟前" in text

        # Capacity: only the newest 5 entries survive.
        for index in range(8):
            buffer.record_qzone_event(
                "soul_a", f"事件{index}", key=f"k{index}", timestamp=now + index
            )
        assert len(buffer.get_recent_qzone_events("soul_a")) == 5

        # TTL: entries older than 24h disappear.
        buffer.record_qzone_event("soul_b", "旧事件", key="old", timestamp=now - 90000)
        assert buffer.get_recent_qzone_events("soul_b") == []
        assert buffer.format_recent_qzone_events("soul_b") == ""

    def test_clear_and_soul_isolation(self):
        buffer = SessionBuffer(make_plugin_config())
        buffer.record_qzone_event("soul_a", "A", key="a")
        buffer.record_qzone_event("soul_b", "B", key="b")
        assert buffer.format_recent_qzone_events("soul_a").strip().endswith("A")
        assert buffer.remove_qzone_event("soul_a", "missing") == 0
        assert buffer.remove_qzone_event("soul_a", "a") == 1
        assert buffer.get_recent_qzone_events("soul_a") == []
        buffer.record_qzone_event("soul_a", "A2", key="a2")
        assert buffer.clear_qzone_events("soul_a") == 1
        assert buffer.get_recent_qzone_events("soul_a") == []
        assert buffer.get_recent_qzone_events("soul_b")
        assert buffer.clear_qzone_events() == 1


class TestQzoneChatInjection(DatabaseAsyncTestCase):
    async def test_idle_prompt_injects_recent_qzone_events(self):
        config = make_plugin_config()
        buffer = SessionBuffer(config)
        budget = ContextBudgetManager(
            memory_manager=StubModelHub() and mods.memory_manager.MemoryManager(
                self.db, StubModelHub(), config
            ),
            session_buffer=buffer,
            plugin_config=config,
            soul_manager=FakeSoulManager([]),
        )
        soul = make_soul("soul_qz")
        user = make_user("user-1", "阿一")
        buffer.record_qzone_event(
            soul.soul_id,
            "你发了说说：「花了小半天总算把线稿收尾了」",
            key="tid1",
            detail="★L3 胡翔宇 评论：「快去休息」 → 你回复：「知道啦」",
            target_uid="user-1",
            is_public_self=True,
        )
        req = FakeRequest(prompt="在干嘛", system_prompt="# Persona Instructions\n\nold\n")
        idle_slot = make_slot(state=BotState.IDLE, action_type="IDLE_ROAM")
        await budget.apply_context_and_memory_budget(
            event=FakeEvent(message_str="在干嘛"),
            req=req,
            soul=soul,
            user=user,
            run=make_run(),
            current_slot=idle_slot,
        )
        assert "[🌟 你近期的 QQ 空间动态与好友互动]" in req.system_prompt
        assert "线稿收尾" in req.system_prompt
        assert "快去休息" in req.system_prompt

        # BUSY blocks must not carry the public-zone summary.
        busy_slot = make_slot(state=BotState.BUSY, action_type="BUSY_TASK")
        req2 = FakeRequest(prompt="在干嘛", system_prompt="base")
        await budget.apply_context_and_memory_budget(
            event=FakeEvent(message_str="在干嘛"),
            req=req2,
            soul=soul,
            user=user,
            run=make_run(),
            current_slot=busy_slot,
        )
        assert "你近期的 QQ 空间动态" not in req2.system_prompt


# ===========================================================================
# 3. pipeline
# ===========================================================================
class QzonePipelineTestBase(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.plugin = None
        self.fake_client = None

    async def build(self, settings=None, config=None):
        config = config or make_plugin_config()
        plugin, api = await build_fake_plugin(self.db, self.tmpdir, config=config)
        soul = make_soul(
            "soul_qz",
            settings=settings
            if settings is not None
            else {
                "qzone_enabled": True,
                "qzone_uin": "10001",
                "qzone_cookie": "uin=o10001; p_skey=xyz",
            },
        )
        await plugin.soul_manager.save_soul(soul)
        self.fake_client = FakeQzoneClient()
        plugin.qzone_client = self.fake_client
        plugin.qzone_pipeline.client = self.fake_client
        plugin.qzone_pipeline.rng = random.Random(7)
        self.plugin = plugin
        self.api = api
        return plugin, api

    async def soul(self):
        return await self.plugin.soul_manager.get_soul_by_id("soul_qz")

    async def add_user(self, uid, name, tier, proactive=True):
        profile = make_user(uid, name, tier=tier)
        profile.soul_id = "soul_qz"
        profile.proactive_enabled = proactive
        await self.plugin.user_relation.save_user(profile)
        return profile


class TestQzonePipelineDrafts(QzonePipelineTestBase):
    async def test_four_source_types_and_skip_without_fallback(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        soul = await self.soul()

        # PERSONA_MOMENT always available.
        pipeline.model_hub = StubModelHub(text_result="午后晒着太阳，猫在旁边打呼。")
        draft = await pipeline.draft_post(soul, source_type="PERSONA_MOMENT")
        assert draft["source_type"] == "PERSONA_MOMENT"
        assert draft["content"] == "午后晒着太阳，猫在旁边打呼。"
        assert draft["fallback"] is False

        # BUSY_AFTERMATH needs a settled BUSY_TASK block on today's run.
        run = make_run()
        run.slots[2].busy_settled = True
        run.slots[2].completion_result = "总算把稿子交了，手腕快断了"
        draft = await pipeline.draft_post(
            soul, run=run, source_type="BUSY_AFTERMATH"
        )
        assert draft["source_type"] == "BUSY_AFTERMATH"
        assert draft["content"] == "午后晒着太阳，猫在旁边打呼。"

        # Requesting a source without material degrades to PERSONA_MOMENT and
        # v3.4: missing material skips the post instead of fabricating prose.
        draft = await pipeline.draft_post(soul, run=None, source_type="BUSY_AFTERMATH")
        assert draft["content"] == ""
        assert draft["skipped"] is True
        assert draft["fallback"] is False

        # SURF_THOUGHT reads a high-score video from surfing_history.
        await self.db.execute(
            "INSERT INTO surfing_history (soul_id, video_id, platform, title, author, "
            "commentary, visual_notes, score, watched_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("soul_qz", "BV1", "bilibili", "猫猫尝雪", "喵星人", "笑死我了", "猫舔雪", 92, int(time.time())),
        )
        draft = await pipeline.draft_post(soul, source_type="SURF_THOUGHT")
        assert draft["source_type"] == "SURF_THOUGHT"

        # MEMORY_ECHO reads a Tier2 memory.
        await plugin.memory_manager.add_memory(
            soul_id="soul_qz",
            content="阿泽最近在准备数电考试，压力很大",
            keywords="数电,备考",
            importance=6,
            memory_tier=2,
            visibility="public_safe",
        )
        draft = await pipeline.draft_post(soul, source_type="MEMORY_ECHO")
        assert draft["source_type"] == "MEMORY_ECHO"

        # LLM unavailable -> warn + skip, never fabricate fallback prose.
        pipeline.model_hub = StubModelHub(text_result="")
        draft = await pipeline.draft_post(soul, source_type="PERSONA_MOMENT")
        assert draft["content"] == ""
        assert draft["skipped"] is True
        assert draft["fallback"] is False

    async def test_auto_source_is_weighted_across_available_material(self):
        """自动选源改为按权重随机，不再让「忙完」一票否决其它主题。"""
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        run = make_run()
        run.slots[2].busy_settled = True
        run.slots[2].completion_result = "总算把稿子交了，手腕快断了"
        # 只有繁忙素材时，权重表里只有一个候选，必然选它。
        assert await pipeline._auto_source_type("soul_qz", run, set()) == "BUSY_AFTERMATH"
        # 补上冲浪与记忆素材后，四类主题都应当被抽到。
        await self.db.execute(
            "INSERT INTO surfing_history (soul_id, video_id, platform, title, author, "
            "commentary, visual_notes, score, watched_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("soul_qz", "BV_weight", "bilibili", "猫猫尝雪", "喵星人",
             "笑死我了", "猫舔雪", 92, int(time.time())),
        )
        await plugin.memory_manager.add_memory(
            soul_id="soul_qz",
            content="阿泽最近在准备数电考试，压力很大",
            keywords="数电,备考",
            importance=6,
            memory_tier=2,
            visibility="public_safe",
        )
        pipeline.rng = random.Random(20261206)
        seen = {
            await pipeline._auto_source_type("soul_qz", run, set())
            for _ in range(300)
        }
        assert seen == {
            "BUSY_AFTERMATH",
            "SURF_THOUGHT",
            "PERSONA_MOMENT",
            "MEMORY_ECHO",
        }, seen
        # 当天已经用过的来源仍然被排除，只剩人设日常兜底。
        posted = {"BUSY_AFTERMATH", "SURF_THOUGHT", "MEMORY_ECHO"}
        for _ in range(20):
            assert await pipeline._auto_source_type("soul_qz", run, posted) == "PERSONA_MOMENT"

    async def test_posted_source_is_skipped_by_database(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        now = time.time()
        await pipeline._insert_post(
            "soul_qz", "tid_busy", "10001", True, "BUSY_AFTERMATH", "忙完了", int(now)
        )
        posted = await pipeline._posted_sources_today("soul_qz", now)
        assert posted == {"BUSY_AFTERMATH"}

    async def test_generated_text_normalization(self):
        normalize = QzonePipeline.normalize_generated_text
        assert normalize("说说：今天好累啊") == "今天好累啊"
        assert normalize("「今天好累啊」") == "今天好累啊"
        assert normalize("```\n今天好累啊\n```") == "今天好累啊"
        assert normalize("第一行\n第二行") == "第一行"
        assert normalize("   ") == ""


class TestQzoneMemoryEchoIsolation(QzonePipelineTestBase):
    async def test_only_public_safe_without_contact_names_is_eligible(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        await self.add_user("qqbot:20002", "胡翔宇", UserTier.L2_IMPORTANT)

        # Private memory (even without a contact name) is never sampled.
        await plugin.memory_manager.add_memory(
            soul_id="soul_qz",
            content="阿泽最近在准备数电考试",
            keywords="数电,备考",
            importance=6,
            memory_tier=2,
            user_id="qqbot:20002",
            visibility="private",
            source_umo="qq:FriendMessage:20002",
        )
        assert await pipeline._pick_memory_material("soul_qz") is None

        # public_safe memory that contains a contact display name is rejected
        # deterministically (content or keyword hit) with a warning.
        await plugin.memory_manager.add_memory(
            soul_id="soul_qz",
            content="胡翔宇说周末要去看展",
            keywords="看展",
            importance=6,
            memory_tier=2,
            visibility="public_safe",
        )
        with mock.patch("OnlyYou.qzone.pipeline.logger.warning") as warning:
            assert await pipeline._pick_memory_material("soul_qz") is None
        assert any(
            "contact name/alias detected" in str(call.args[0])
            for call in warning.call_args_list
        )
        # No cross-user / private / public_safe fallback source material is offered.
        assert await pipeline._auto_source_type("soul_qz", None, set()) == (
            "PERSONA_MOMENT"
        )

        # A compliant public_safe memory becomes eligible.
        await plugin.memory_manager.add_memory(
            soul_id="soul_qz",
            content="最近在学做咖喱，味道还不错",
            keywords="咖喱,做饭",
            importance=6,
            memory_tier=2,
            visibility="public_safe",
        )
        material = await pipeline._pick_memory_material("soul_qz")
        assert material == {"memory_content": "最近在学做咖喱，味道还不错"}


class TestQzonePublishGates(QzonePipelineTestBase):
    async def test_publish_post_persists_and_bridges(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        soul = await self.soul()
        result = await pipeline.publish_post(
            soul, "说说：花了小半天总算把线稿收尾了", source_type="BUSY_AFTERMATH"
        )
        assert result["ok"] is True
        assert result["tid"] == "tid1"
        assert self.fake_client.published[0]["content"] == "花了小半天总算把线稿收尾了"
        rows = await self.db.fetchall(
            "SELECT * FROM qzone_posts WHERE soul_id = ?", ("soul_qz",)
        )
        assert len(rows) == 1 and rows[0]["is_own"] == 1
        assert rows[0]["source_type"] == "BUSY_AFTERMATH"
        # Layer 2: a compact event lands in the chat summary slot.
        events = plugin.session_buffer.get_recent_qzone_events("soul_qz")
        assert events and "线稿收尾" in events[0]["text"]
        # Layer 3: Tier 1 memory.
        memories = await self.db.fetchall(
            "SELECT * FROM memories WHERE soul_id = ? AND memory_tier = 1",
            ("soul_qz",),
        )
        assert any("QQ空间" in row["content"] for row in memories)

    async def test_publish_requires_enabled_switch_and_credentials(self):
        plugin, _api = await self.build(settings={"qzone_enabled": False})
        pipeline = plugin.qzone_pipeline
        soul = await self.soul()
        result = await pipeline.publish_post(soul, "测试")
        assert result["ok"] is False and result["skipped"] is True

        plugin, _api = await self.build()
        plugin.qzone_pipeline.client.credentials = QzoneCredentials()
        soul = await self.soul()
        result = await plugin.qzone_pipeline.publish_post(soul, "测试")
        assert result["ok"] is False
        assert "凭证" in result["message"]

    async def test_daily_cap_and_cooldown_gate(self):
        config = make_plugin_config(
            qzone_config={
                "qzone_post_daily_max": 2,
                "qzone_post_cooldown_minutes": 360,
            }
        )
        plugin, _api = await self.build(config=config)
        pipeline = plugin.qzone_pipeline
        # Anchor at 08:00 local so +400min stays inside the same day regardless of
        # when the suite runs (otherwise the daily counter resets at midnight).
        from datetime import datetime

        now = datetime.now().replace(hour=8, minute=0, second=0, microsecond=0).timestamp()
        assert (await pipeline.publish_gate("soul_qz", now))[0] is True
        await pipeline._insert_post(
            "soul_qz", "tid1", "10001", True, "MANUAL", "第一条", int(now)
        )
        allowed, reason, info = await pipeline.publish_gate("soul_qz", now + 60)
        assert allowed is False and "冷却" in reason
        assert info["posts_today"] == 1
        await pipeline._insert_post(
            "soul_qz", "tid2", "10001", True, "MANUAL", "第二条", int(now)
        )
        allowed, reason, info = await pipeline.publish_gate("soul_qz", now + 400 * 60)
        assert allowed is False and "上限" in reason
        assert info["posts_today"] == 2

    async def test_run_idle_cycle_probability_and_disabled(self):
        plugin, _api = await self.build()
        plugin.qzone_pipeline.model_hub = StubModelHub(
            text_result="下午阳光不错，猫在旁边打呼。"
        )
        soul = await self.soul()
        idle_slot = make_slot(state=BotState.IDLE, action_type="IDLE_ROAM")
        # Trigger probability 0 -> nothing published.
        plugin.config["qzone_config"]["qzone_post_trigger_probability"] = 0
        stats = await plugin.qzone_pipeline.run_idle_cycle(
            soul, run=make_run(), current_slot=idle_slot
        )
        assert stats["posted"] == 0
        assert "概率" in stats["message"] or "触发" in stats["message"]
        # Probability 100 -> one post.
        plugin.config["qzone_config"]["qzone_post_trigger_probability"] = 100
        stats = await plugin.qzone_pipeline.run_idle_cycle(
            soul, run=make_run(), current_slot=idle_slot
        )
        assert stats["posted"] == 1
        # Non-IDLE state -> the whole pipeline is suspended.
        busy_slot = make_slot(state=BotState.BUSY, action_type="BUSY_TASK")
        stats = await plugin.qzone_pipeline.run_idle_cycle(
            soul, run=make_run(), current_slot=busy_slot
        )
        assert stats.get("skipped") is True

    async def test_publish_via_onebot_without_cookie(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        soul = await self.soul()
        plugin.qzone_pipeline.client.credentials = QzoneCredentials()  # 无 Cookie
        self.fake_client.onebot_publish_ok = True
        self.fake_client.onebot["can_post"] = True
        result = await pipeline.publish_post(soul, "今晚的月亮真好看", source_type="MANUAL")
        assert result["ok"] is True, result
        assert result["via"] == "onebot"
        assert self.fake_client.onebot_posts[0]["content"] == "今晚的月亮真好看"
        rows = await self.db.fetchall(
            "SELECT * FROM qzone_posts WHERE soul_id = ?", ("soul_qz",)
        )
        assert len(rows) == 1 and rows[0]["author_uin"] == "10001"

    async def test_publish_falls_back_to_cookie_when_onebot_unsupported(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        soul = await self.soul()
        self.fake_client.onebot_publish_ok = False
        self.fake_client.onebot["can_post"] = False
        result = await pipeline.publish_post(soul, "走 Cookie 通道的说说")
        assert result["ok"] is True
        assert result["via"] == "cookie"
        assert self.fake_client.published[0]["content"] == "走 Cookie 通道的说说"

    async def test_delete_via_onebot_when_available(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        soul = await self.soul()
        self.fake_client.onebot_publish_ok = True
        self.fake_client.onebot["can_post"] = True
        result = await pipeline.publish_post(soul, "待删除的说说")
        self.fake_client.onebot_delete_ok = True
        self.fake_client.onebot["can_delete"] = True
        deleted = await pipeline.delete_post(soul, result["tid"])
        assert deleted["ok"] is True
        assert deleted["remote_deleted"] is True
        assert deleted["via"] == "onebot"
        assert self.fake_client.onebot_deleted == [result["tid"]]

    async def test_run_idle_cycle_publishes_via_onebot_without_cookie(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        pipeline.model_hub = StubModelHub(text_result="今晚月亮真好看。")
        soul = await self.soul()
        pipeline.client.credentials = QzoneCredentials()
        self.fake_client.onebot_publish_ok = True
        self.fake_client.onebot["can_post"] = True
        plugin.config["qzone_config"]["qzone_post_trigger_probability"] = 100
        stats = await pipeline.run_idle_cycle(
            soul, run=make_run(), current_slot=make_slot(state=BotState.IDLE, action_type="IDLE_ROAM")
        )
        assert stats["ok"] is True
        assert stats["posted"] == 1
        # 评论巡检被跳过（没有 Cookie），但发布成功。
        assert stats["replied"] == 0

    async def test_delete_post(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        soul = await self.soul()
        result = await pipeline.publish_post(soul, "要删掉的说说")
        deleted = await pipeline.delete_post(soul, result["tid"])
        assert deleted["ok"] is True
        assert deleted["remote_deleted"] is True
        assert self.fake_client.deleted == [result["tid"]]
        rows = await self.db.fetchall(
            "SELECT * FROM qzone_posts WHERE soul_id = ?", ("soul_qz",)
        )
        assert rows == []
        assert await pipeline.delete_post(soul, "missing") == {
            "ok": False,
            "message": "本地记录里没有这条说说",
        }


class TestQzoneOwnPostComments(QzonePipelineTestBase):
    async def test_reply_then_dedupe_and_round_cap(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        pipeline.model_hub = StubModelHub(
            json_result={"decision": "REPLY", "reply": "知道啦，正准备点奶茶", "reason": "熟人"}
        )
        soul = await self.soul()
        tid = (await pipeline.publish_post(soul, "线稿收尾了，手腕快断了"))["tid"]
        self.fake_client.comments[tid] = [
            QzoneComment(
                comment_id="c1",
                uin="20002",
                name="胡翔宇",
                content="快去休息",
                created_at=int(time.time()),
            )
        ]
        stats = await pipeline.check_and_reply_own_post_comments(soul)
        assert stats["replied"] == 1
        assert self.fake_client.replies[0]["content"] == "知道啦，正准备点奶茶"
        assert self.fake_client.replies[0]["comment_id"] == "c1"
        rows = await self.db.fetchall(
            "SELECT * FROM qzone_interactions WHERE soul_id = ? AND action_type = 'REPLY_COMMENT'",
            ("soul_qz",),
        )
        assert len(rows) == 1 and rows[0]["target_uin"] == "20002"
        # The prompt carried the public-comment boundary + root anchor.
        # Layer 2 summary now carries the reply detail.
        events = plugin.session_buffer.get_recent_qzone_events("soul_qz")
        assert any("你回复" in (detail["text"]) for event in events for detail in event["details"])

        # Second patrol must NOT reply to the same comment again (comment_id dedupe).
        stats = await pipeline.check_and_reply_own_post_comments(soul)
        assert stats["replied"] == 0
        assert len(self.fake_client.replies) == 1

        # A third comment from the same user exceeds the 2-round cap -> IGNORE.
        self.fake_client.comments[tid].append(
            QzoneComment(
                comment_id="c2",
                uin="20002",
                name="胡翔宇",
                content="那喝什么奶茶",
                created_at=int(time.time()) + 5,
            )
        )
        stats = await pipeline.check_and_reply_own_post_comments(soul)
        assert stats["replied"] == 1
        self.fake_client.comments[tid].append(
            QzoneComment(
                comment_id="c3",
                uin="20002",
                name="胡翔宇",
                content="哈哈哈",
                created_at=int(time.time()) + 10,
            )
        )
        stats = await pipeline.check_and_reply_own_post_comments(soul)
        assert stats["replied"] == 0
        assert stats["ignored"] >= 1
        ignored = await self.db.fetchall(
            "SELECT * FROM qzone_interactions WHERE soul_id = ? AND action_type = 'IGNORE_COMMENT'",
            ("soul_qz",),
        )
        assert any(row["comment_id"] == "c3" for row in ignored)

    async def test_bot_own_comment_is_ignored(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        pipeline.model_hub = StubModelHub(json_result={"decision": "REPLY", "reply": "嗯"})
        soul = await self.soul()
        tid = (await pipeline.publish_post(soul, "今天好累"))["tid"]
        self.fake_client.comments[tid] = [
            QzoneComment(
                comment_id="bot1",
                uin="10001",
                name="Bot",
                content="（自己回复自己）",
                created_at=int(time.time()),
            )
        ]
        stats = await pipeline.check_and_reply_own_post_comments(soul)
        assert stats["replied"] == 0
        assert self.fake_client.replies == []

    async def test_decision_ignore_and_model_unavailable(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        soul = await self.soul()
        tid = (await pipeline.publish_post(soul, "今天好累"))["tid"]
        self.fake_client.comments[tid] = [
            QzoneComment(
                comment_id="c9", uin="20009", name="路人", content="666",
                created_at=int(time.time()),
            )
        ]
        # Model says IGNORE.
        pipeline.model_hub = StubModelHub(
            json_result={"decision": "IGNORE", "reply": "", "reason": "水评"}
        )
        stats = await pipeline.check_and_reply_own_post_comments(soul)
        assert stats["replied"] == 0 and stats["ignored"] == 1
        assert self.fake_client.replies == []
        # Model unavailable -> public zone never posts garbage.
        self.fake_client.comments[tid] = [
            QzoneComment(
                comment_id="c10", uin="20009", name="路人", content="在吗",
                created_at=int(time.time()),
            )
        ]
        pipeline.model_hub = StubModelHub(json_result=None)
        stats = await pipeline.check_and_reply_own_post_comments(soul)
        assert stats["replied"] == 0 and stats["ignored"] == 1

    async def test_thread_context_contains_root_anchor_and_relation(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        soul = await self.soul()
        await self.add_user("qqbot:20002", "胡翔宇", UserTier.L3_CORE)
        profile = await plugin.user_relation.get_user("qqbot:20002", soul_id="soul_qz")
        profile.nickname = "阿翔"
        profile.attitude = "把他当最信任的损友"
        await plugin.user_relation.save_user(profile)
        await plugin.memory_manager.add_memory(
            soul_id="soul_qz",
            content="胡翔宇说画完线稿一定要休息，别把手腕熬废",
            keywords="胡翔宇,线稿,休息,手腕",
            importance=6,
            memory_tier=2,
            user_id="qqbot:20002",
            visibility="public_safe",
        )
        tid = (await pipeline.publish_post(soul, "线稿收尾了，手腕快断了"))["tid"]
        target = QzoneComment(
            comment_id="c1", uin="20002", name="胡翔宇", content="快去休息",
            created_at=int(time.time()),
        )
        comments = [
            QzoneComment(
                comment_id="c0", uin="30003", name="阿泽", content="线稿好棒",
                created_at=int(time.time()) - 60,
            ),
            target,
        ]
        captured = {}

        class CaptureHub:
            async def call_llm_json(self, **kwargs):
                captured.update(kwargs)
                return {"decision": "IGNORE", "reply": "", "reason": "test"}

        pipeline.model_hub = CaptureHub()
        profile = await plugin.user_relation.get_user("qqbot:20002", soul_id="soul_qz")
        decision = await pipeline._decide_comment_reply(
            soul,
            {"content": "线稿收尾了，手腕快断了", "created_at": int(time.time())},
            comments,
            target,
            profile,
            1,
            self.fake_client.credentials,
        )
        assert decision["decision"] == "IGNORE"
        prompt = captured["prompt"]
        assert "[场合：QQ 空间公开评论区]" in prompt
        assert "线稿收尾了，手腕快断了" in prompt  # root anchor
        assert "线稿好棒" in prompt and "快去休息" in prompt  # thread chain
        assert "▶" in prompt  # reply target highlighted
        assert "★L3" in prompt and "阿翔" in prompt and "损友" in prompt
        assert "1/2" in prompt  # round counter
        assert "别把手腕熬废" in prompt  # memory recall


class TestQzoneFriendRoam(QzonePipelineTestBase):
    async def test_relation_gate_like_and_comment(self):
        plugin, _api = await self.build()
        pipeline = plugin.qzone_pipeline
        pipeline.model_hub = StubModelHub(
            json_result={"like": True, "comment": "考完请你吃炸鸡", "reason": "熟人近况"}
        )
        soul = await self.soul()
        await self.add_user("qqbot:20002", "胡翔宇", UserTier.L3_CORE)
        await self.add_user("qqbot:30003", "阿泽", UserTier.L2_IMPORTANT)
        await self.add_user("qqbot:40004", "路人甲", UserTier.L1_NORMAL)
        await self.add_user("qqbot:50005", "沉默好友", UserTier.L3_CORE, proactive=False)
        now = int(time.time())
        self.fake_client.feeds = [
            QzoneFeedItem(tid="t1", uin="20002", name="胡翔宇", content="数电逻辑图看到头秃，明天就要考试了", created_at=now - 600),
            QzoneFeedItem(tid="t2", uin="30003", name="阿泽", content="今天吃了火锅，辣得眼泪都出来了", created_at=now - 900),
            QzoneFeedItem(tid="t3", uin="40004", name="路人甲", content="大家好呀我是新来的", created_at=now - 300),
            QzoneFeedItem(tid="t4", uin="50005", name="沉默好友", content="我回来了，最近在忙考试", created_at=now - 300),
            QzoneFeedItem(tid="t5", uin="20002", name="胡翔宇", content="昨天的旧说说已经过期了", created_at=now - 13 * 3600),
            QzoneFeedItem(tid="t6", uin="30003", name="阿泽", content="哈哈", created_at=now - 120),
        ]
        stats = await pipeline.roam_and_interact_friend_feeds(soul)
        assert stats["matched"] == 3, stats
        assert stats["liked"] == 3
        assert stats["commented"] == 3
        liked_tids = {item["tid"] for item in self.fake_client.likes}
        assert liked_tids == {"t1", "t2", "t6"}
        replied_tids = {item["tid"] for item in self.fake_client.replies}
        assert replied_tids == {"t1", "t2", "t6"}
        # L1 / proactive-disabled / stale posts never interact.
        assert "t3" not in liked_tids and "t4" not in liked_tids and "t5" not in liked_tids
        # Friend posts are persisted as is_own=0 for the page timeline.
        rows = await self.db.fetchall(
            "SELECT * FROM qzone_posts WHERE soul_id = ? AND is_own = 0", ("soul_qz",)
        )
        assert {row["tid"] for row in rows} == {"t1", "t2", "t6"}
        # Layer 2 bridge + layer 3 memory + affinity.
        events = plugin.session_buffer.get_recent_qzone_events("soul_qz")
        assert any("点了赞并评论" in event["text"] for event in events)
        memories = await self.db.fetchall(
            "SELECT * FROM memories WHERE soul_id = ? AND memory_tier = 1",
            ("soul_qz",),
        )
        assert any("在空间说" in row["content"] for row in memories)
        # Short / low-substance posts are liked but never memorised (< 12 chars).
        assert not any("哈哈" in row["content"] for row in memories)
        assert not any("路人甲" in row["content"] for row in memories)
        profile = await plugin.user_relation.get_user("qqbot:20002", soul_id="soul_qz")
        assert profile.affinity >= 0.29

    async def test_roam_is_idempotent_and_respects_cooldown(self):
        config = make_plugin_config(
            qzone_config={"qzone_roam_cooldown_minutes": 120}
        )
        plugin, _api = await self.build(config=config)
        pipeline = plugin.qzone_pipeline
        pipeline.model_hub = StubModelHub(
            json_result={"like": True, "comment": "厉害", "reason": "近况"}
        )
        soul = await self.soul()
        await self.add_user("qqbot:20002", "胡翔宇", UserTier.L3_CORE)
        now = int(time.time())
        self.fake_client.feeds = [
            QzoneFeedItem(tid="t1", uin="20002", name="胡翔宇", content="数电逻辑图看到头秃", created_at=now - 60)
        ]
        stats = await pipeline.roam_and_interact_friend_feeds(soul)
        assert stats["liked"] == 1 and stats["commented"] == 1
        # Same post again -> nothing new.
        stats = await pipeline.roam_and_interact_friend_feeds(soul, now=now + 60)
        assert stats["skipped"] == 1 and "冷却" in stats["message"]
        stats = await pipeline.roam_and_interact_friend_feeds(soul, now=now + 3 * 3600)
        assert stats["liked"] == 0 and stats["commented"] == 0
        assert len(self.fake_client.likes) == 1

    async def test_daily_friend_comment_cap(self):
        config = make_plugin_config(
            qzone_config={"qzone_daily_friend_comment_max": 1}
        )
        plugin, _api = await self.build(config=config)
        pipeline = plugin.qzone_pipeline
        pipeline.model_hub = StubModelHub(
            json_result={"like": True, "comment": "厉害", "reason": "近况"}
        )
        soul = await self.soul()
        await self.add_user("qqbot:20002", "胡翔宇", UserTier.L3_CORE)
        now = int(time.time())
        self.fake_client.feeds = [
            QzoneFeedItem(tid="t1", uin="20002", name="胡翔宇", content="数电逻辑图看到头秃", created_at=now - 60),
            QzoneFeedItem(tid="t2", uin="20002", name="胡翔宇", content="今天吃了火锅很开心", created_at=now - 120),
        ]
        stats = await pipeline.roam_and_interact_friend_feeds(soul)
        assert stats["liked"] == 2
        assert stats["commented"] == 1  # daily cap = 1

    async def test_disabled_switches(self):
        config = make_plugin_config(
            qzone_config={
                "qzone_auto_like_friends": False,
                "qzone_auto_comment_friends": False,
            }
        )
        plugin, _api = await self.build(config=config)
        soul = await self.soul()
        stats = await plugin.qzone_pipeline.roam_and_interact_friend_feeds(soul)
        assert stats["skipped"] == 1


# ===========================================================================
# 4. config / web api
# ===========================================================================
class TestQzoneConfig(unittest.TestCase):
    def test_qzone_section_defaults(self):
        section = mods.config_manager.SECTION_MAP["qzone"]
        assert section.title == "空间动态"
        assert section.storage_group == "qzone_config"
        fields = section.field_map()
        assert fields["qzone_post_cooldown_minutes"].default == 360
        assert fields["qzone_post_daily_max"].default == 2
        assert fields["qzone_post_trigger_probability"].default == 30
        assert fields["qzone_auto_reply_comments"].default is True
        assert fields["qzone_auto_like_friends"].default is True
        assert fields["qzone_auto_comment_friends"].default is True
        assert fields["qzone_max_reply_rounds_per_user"].default == 2
        assert fields["qzone_roam_cooldown_minutes"].default == 120
        assert fields["qzone_daily_friend_comment_max"].default == 3
        assert fields["qzone_interact_min_tier"].default == 2
        # Coercion clamps out-of-range values.
        assert (
            mods.config_manager.coerce_field_value(
                fields["qzone_max_reply_rounds_per_user"], 0
            )
            == 1
        )
        assert (
            mods.config_manager.coerce_field_value(
                fields["qzone_interact_min_tier"], 99
            )
            == 3
        )


class TestQzoneWebApi(QzonePipelineTestBase):
    async def call(self, method, handler, query=None, body=None):
        self.api.set_mock_request(method, query=query or {}, body=body or {})
        return await handler()

    async def test_get_payload_shape(self):
        plugin, api = await self.build()
        response = await self.call(
            "GET", api.api_qzone_list_and_trigger, query={"soul_id": "soul_qz"}
        )
        assert response["status"] == "ok"
        data = response["data"]
        assert data["soul_id"] == "soul_qz"
        assert data["qzone_enabled"] is True
        assert data["status"]["enabled"] is True
        assert data["status"]["credentials"]["ready"] is True
        assert data["status"]["can_publish"] is True
        assert isinstance(data["posts"], list) and isinstance(data["interactions"], list)
        assert [item["value"] for item in data["source_types"]] == [
            "BUSY_AFTERMATH",
            "SURF_THOUGHT",
            "PERSONA_MOMENT",
            "MEMORY_ECHO",
        ]
        assert data["manual_cookie_saved"] is True
        assert data["manual_uin"] == "10001"

    async def test_status_cannot_publish_without_credentials(self):
        plugin, api = await self.build()
        plugin.qzone_pipeline.client.credentials = QzoneCredentials()
        response = await self.call(
            "GET", api.api_qzone_list_and_trigger, query={"soul_id": "soul_qz"}
        )
        status = response["data"]["status"]
        assert status["credentials"]["ready"] is False
        assert status["can_publish"] is False
        assert "凭证" in status["publish_blocked_reason"]

    async def test_status_reports_onebot_channel(self):
        plugin, api = await self.build()
        plugin.qzone_pipeline.client.credentials = QzoneCredentials()
        self.fake_client.onebot["can_post"] = True
        response = await self.call(
            "GET", api.api_qzone_list_and_trigger, query={"soul_id": "soul_qz"}
        )
        status = response["data"]["status"]
        assert status["onebot"]["can_post"] is True
        assert status["publish_channel"] == "onebot"
        assert status["can_publish"] is True
        assert status["patrol_available"] is False

    async def test_toggle_and_save_credentials(self):
        plugin, api = await self.build()
        response = await self.call(
            "POST",
            api.api_qzone_list_and_trigger,
            body={"action": "toggle_qzone", "soul_id": "soul_qz", "enabled": False},
        )
        assert response["status"] == "ok"
        assert response["data"]["qzone_enabled"] is False
        soul = await plugin.soul_manager.get_soul_by_id("soul_qz")
        assert soul.settings["qzone_enabled"] is False

        response = await self.call(
            "POST",
            api.api_qzone_list_and_trigger,
            body={
                "action": "save_credentials",
                "soul_id": "soul_qz",
                "cookie": "uin=o10001; p_skey=new",
                "uin": "10001",
            },
        )
        assert response["status"] == "ok"
        soul = await plugin.soul_manager.get_soul_by_id("soul_qz")
        assert soul.settings["qzone_cookie"] == "uin=o10001; p_skey=new"
        assert soul.settings["qzone_uin"] == "10001"

    async def test_draft_publish_delete_and_check(self):
        plugin, api = await self.build()
        plugin.qzone_pipeline.model_hub = StubModelHub(text_result="今天画完线稿了。")
        response = await self.call(
            "POST",
            api.api_qzone_list_and_trigger,
            body={"action": "draft", "soul_id": "soul_qz", "source": "PERSONA_MOMENT"},
        )
        assert response["status"] == "ok"
        assert response["data"]["content"] == "今天画完线稿了。"
        assert response["data"]["source_type"] == "PERSONA_MOMENT"

        response = await self.call(
            "POST",
            api.api_qzone_list_and_trigger,
            body={"action": "publish", "soul_id": "soul_qz", "content": "今天画完线稿了。"},
        )
        assert response["status"] == "ok"
        tid = response["data"]["tid"]
        assert len(response["data"]["posts"]) == 1

        response = await self.call(
            "POST",
            api.api_qzone_list_and_trigger,
            body={"action": "delete", "soul_id": "soul_qz", "tid": tid},
        )
        assert response["status"] == "ok"
        assert response["data"]["posts"] == []

        # check: patrol only, never publishes.
        published_before = len(plugin.qzone_pipeline.client.published)
        plugin.qzone_pipeline.model_hub = StubModelHub(text_result="不该被发布")
        response = await self.call(
            "POST",
            api.api_qzone_list_and_trigger,
            body={"action": "check", "soul_id": "soul_qz"},
        )
        assert response["status"] == "ok"
        assert "stats" in response["data"]
        assert len(plugin.qzone_pipeline.client.published) == published_before

    async def test_error_paths(self):
        plugin, api = await self.build()
        response = await self.call(
            "POST",
            api.api_qzone_list_and_trigger,
            body={"action": "publish", "soul_id": "soul_qz", "content": "  "},
        )
        assert response["status"] == "error"
        response = await self.call(
            "POST",
            api.api_qzone_list_and_trigger,
            body={"action": "delete", "soul_id": "soul_qz"},
        )
        assert response["status"] == "error"
        response = await self.call(
            "POST",
            api.api_qzone_list_and_trigger,
            body={"action": "nope", "soul_id": "soul_qz"},
        )
        assert response["status"] == "error"
        assert "未知" in response["message"]

    async def test_route_registered(self):
        plugin, api = await self.build()
        api.register_routes()
        routes = [
            item for item in plugin.context.registered_routes
            if item["route"].endswith("/qzone/list_and_trigger")
        ]
        assert len(routes) == 1
        assert routes[0]["methods"] == ["GET", "POST"]


# ===========================================================================
# 5. main.py 集成
# ===========================================================================
class TestQzoneMainIntegration(unittest.IsolatedAsyncioTestCase):
    def test_subcommand_and_help_text(self):
        plugin_cls = main_module.OnlyYouPlugin
        assert "qzone" in plugin_cls.ONLYYOU_SUBCOMMANDS
        assert hasattr(plugin_cls, "onlyyou_qzone")
        assert "_dispatch_onlyyou" in inspect.getsource(plugin_cls.onlyyou_qzone)
        assert "permission_type" in inspect.getsource(plugin_cls.onlyyou_qzone)
        text = plugin_cls._onlyyou_help_text(object())
        assert "/onlyyou qzone" in text
        registered = {
            name[len("onlyyou_"):]
            for name in dir(plugin_cls)
            if name.startswith("onlyyou_")
        }
        assert "qzone" in registered

    def test_heartbeat_calls_qzone_tick_defensively(self):
        source = inspect.getsource(main_module.OnlyYouPlugin._dispatch_heartbeat_for_soul)
        assert "_maybe_run_qzone_heartbeat" in source
        assert "callable(qzone_tick)" in source


async def _async_none(*args, **kwargs):
    return None


if __name__ == "__main__":
    unittest.main()
