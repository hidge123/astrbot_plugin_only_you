"""QQ 空间协议客户端 (`qzone/client.py`).

职责
----
1. **多角色凭证解析（自动优先 + 手动兜底）**：优先通过角色绑定的 ``aiocqhttp``
   （OneBot v11 / NapCat / Lagrange）实例调用 ``get_login_info`` / ``get_cookies``
   拿实时 Cookie；协议端不支持时回退该角色 ``settings.qzone_cookie`` /
   ``settings.qzone_uin``。
2. **``g_tk`` 计算**：从 Cookie 的 ``p_skey``（缺省回退 ``skey``）按空间标准
   ``hash = 5381; hash += (hash << 5) + ord(c); hash & 0x7fffffff`` 推导。
3. **核心协议方法**：发 / 删说说、拉评论、回复评论、点赞、拉好友动态流。

设计约束
--------
* 全部方法 **纯异步** + 超时 + 异常降级：任何失败都返回 ``None`` / ``False`` /
  空列表，绝不把异常抛给心跳或 Web API。
* ``httpx.AsyncClient`` 惰性创建，测试可注入替身（``http_client=``），因此离线
  单测零网络。
* 空间接口是**非官方**协议：所有解析都做 ``JSON`` / ``JSONP`` 双兼容与字段
  兜底，接口变更时只降级不崩溃（AGENTS.md「接口先行、优雅降级」）。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover - offline unit tests / no AstrBot container
    import logging

    logger = logging.getLogger("onlyyou.qzone")

try:
    import httpx
except ImportError:  # pragma: no cover - offline unit tests without httpx
    httpx = None


#: 空间凭证所属域（OneBot ``get_cookies`` 参数）。
QZONE_COOKIE_DOMAIN = "qzone.qq.com"
#: ``get_cookies`` 的域回退顺序。
#: NapCat / Lagrange 对 ``qzone.qq.com`` 往往只返回 ``uin``（不含 ``p_skey``），
#: 而 ``skey`` / ``p_skey`` 常常挂在 ``qq.com`` 的 Cookie 罐里，所以最后再试一次全局。
QZONE_COOKIE_DOMAINS = (
    QZONE_COOKIE_DOMAIN,
    "user.qzone.qq.com",
    "qq.com",
    "",
)
#: 空间 Web 端根地址。
USER_QZONE_BASE = "https://user.qzone.qq.com"
#: 空间移动端根地址（好友动态流）。
H5_QZONE_BASE = "https://h5.qzone.qq.com"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)

#: 评论 / 说说正文的硬上限（空间接口本身也有长度限制）。
MAX_CONTENT_CHARS = 500

_P_SKEY_RE = re.compile(r"(?:^|;\s*)p_skey=([^;]*)", re.I)
_SKEY_RE = re.compile(r"(?:^|;\s*)skey=([^;]*)", re.I)
_UIN_RE = re.compile(r"(?:^|;\s*)uin=o?([0-9]+)", re.I)
_JSONP_RE = re.compile(r"^[\s\ufeff]*[A-Za-z_$][\w$.]*\s*\((.*)\)\s*;?\s*$", re.S)


def _clean_text(value: Any, max_chars: int = MAX_CONTENT_CHARS) -> str:
    if value is None:
        return ""
    return str(value).strip()[:max_chars]


def compute_gtk(cookie: str) -> str:
    """Compute Qzone's ``g_tk`` from a cookie string (``""`` when no skey)."""
    text = str(cookie or "")
    match = _P_SKEY_RE.search(text) or _SKEY_RE.search(text)
    if not match:
        return ""
    key = (match.group(1) or "").strip()
    if not key:
        return ""
    hash_value = 5381
    for char in key:
        hash_value += (hash_value << 5) + ord(char)
    return str(hash_value & 0x7FFFFFFF)


def extract_uin_from_cookie(cookie: str) -> str:
    """Extract the QQ number from a cookie string (``uin=o01234`` -> ``01234``)."""
    match = _UIN_RE.search(str(cookie or ""))
    if not match:
        return ""
    return match.group(1).strip()


def normalize_uin(value: Any) -> str:
    """Normalize a QQ number / ``o``-prefixed uin / int into digits only."""
    text = _clean_text(value, 40)
    if not text:
        return ""
    if text.lower().startswith("o"):
        text = text[1:]
    digits = re.sub(r"[^0-9]", "", text)
    return digits


def cookie_has_key(cookie: str, key: str) -> bool:
    """Whether the cookie string carries a non-empty ``key=`` pair."""
    if not cookie or not key:
        return False
    pattern = re.compile(r"(?:^|;\s*)" + re.escape(key) + r"=([^;]*)", re.I)
    match = pattern.search(str(cookie))
    return bool(match and (match.group(1) or "").strip())


def merge_cookies(*cookies: str) -> str:
    """Merge several ``k=v; k=v`` cookie strings (first non-empty wins per key)."""
    merged: dict[str, str] = {}
    order: list[str] = []
    for raw in cookies:
        for part in str(raw or "").split(";"):
            text = part.strip()
            if not text or "=" not in text:
                continue
            key, value = text.split("=", 1)
            key = key.strip()
            value = value.strip()
            if not key:
                continue
            if key not in merged:
                merged[key] = value
                order.append(key)
            elif not merged[key] and value:
                merged[key] = value
    return "; ".join(f"{key}={merged[key]}" for key in order)


def parse_jsonp(text: Any) -> Any:
    """Parse a Qzone response body (plain JSON or ``_Callback({...})`` JSONP).

    Returns ``None`` when the body is not decodable; callers treat that as
    "interface unavailable" and degrade gracefully.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001 - Qzone replies are JSONP most of the time
        pass
    match = _JSONP_RE.match(raw)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except Exception:  # noqa: BLE001
        return None


def _normalize_cookie_value(value: Any) -> str:
    """Flatten the many shapes of OneBot ``get_cookies`` into ``k=v; k=v``."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        # ``{"cookies": "..."}`` / ``{"data": {"cookies": "..."}}``
        for key in ("cookies", "cookie", "data"):
            nested = value.get(key)
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
            if isinstance(nested, dict):
                flattened = _normalize_cookie_value(nested)
                if flattened:
                    return flattened
        # ``{"uin": "o123", "skey": "...", "p_skey": "..."}``
        pairs = [
            f"{str(key).strip()}={str(item).strip()}"
            for key, item in value.items()
            if key and item is not None and not isinstance(item, (dict, list))
        ]
        return "; ".join(pairs)
    return ""


@dataclass
class QzoneCredentials:
    """Resolved Qzone credentials for one Soul (never log ``cookie``)."""

    uin: str = ""
    cookie: str = ""
    gtk: str = ""
    #: ``auto`` = 协议端实时 Cookie；``manual`` = 角色设置里的备用 Cookie。
    source: str = ""
    error: str = ""

    @property
    def ready(self) -> bool:
        """Whether the credentials can actually talk to Qzone.

        Qzone derives ``g_tk`` from ``p_skey`` for every write endpoint; a cookie
        that only carries ``skey`` (the i.qq.com portal login) always gets
        ``code=-3000 请先登录空间``. Requiring ``p_skey`` makes the pipeline skip
        those doomed calls and the Pages page show an actionable hint instead.
        """
        return bool(self.uin and self.cookie and self.gtk and self.has_p_skey)

    @property
    def has_skey(self) -> bool:
        return cookie_has_key(self.cookie, "skey")

    @property
    def has_p_skey(self) -> bool:
        return cookie_has_key(self.cookie, "p_skey")

    def to_dict(self) -> dict[str, Any]:
        """Public (cookie-free) status payload for the Pages「动态」page.

        Only booleans / uin are exposed — the cookie value itself never leaves the
        process (Pages must not render credentials).
        """
        return {
            "uin": self.uin,
            "source": self.source,
            "ready": self.ready,
            "cookie_present": bool(self.cookie),
            "gtk_present": bool(self.gtk),
            "has_skey": self.has_skey,
            "has_p_skey": self.has_p_skey,
            "error": self.error,
        }


@dataclass
class QzoneComment:
    """One comment (or reply) under a Qzone post."""

    comment_id: str = ""
    uin: str = ""
    name: str = ""
    content: str = ""
    created_at: int = 0
    parent_id: str = ""
    reply_uin: str = ""

    @property
    def is_valid(self) -> bool:
        return bool(self.comment_id and self.content)

    def to_dict(self) -> dict[str, Any]:
        return {
            "comment_id": self.comment_id,
            "uin": self.uin,
            "name": self.name,
            "content": self.content,
            "created_at": self.created_at,
            "parent_id": self.parent_id,
            "reply_uin": self.reply_uin,
        }


@dataclass
class QzoneFeedItem:
    """One post from the friend feed (or a friend's own timeline)."""

    tid: str = ""
    uin: str = ""
    name: str = ""
    content: str = ""
    created_at: int = 0
    unikey: str = ""
    comment_count: int = 0

    @property
    def is_valid(self) -> bool:
        return bool(self.tid and self.uin)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tid": self.tid,
            "uin": self.uin,
            "name": self.name,
            "content": self.content,
            "created_at": self.created_at,
            "unikey": self.unikey,
            "comment_count": self.comment_count,
        }


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class QzoneClient:
    """QQ 空间协议客户端（凭证解析 + 发说说 / 评论 / 点赞 / 动态流）。"""

    def __init__(
        self,
        context: Any = None,
        http_client: Any = None,
        timeout: float = 10.0,
    ) -> None:
        self.context = context
        self.timeout = max(3.0, float(timeout or 10.0))
        #: Injected httpx-compatible client (tests) or lazily created one.
        self._http_client = http_client
        self._owns_http_client = http_client is None
        #: In-memory cache of warmed-up sessions: ``cookie_hash -> (ts, credentials)``.
        self._warm_cache: dict[str, tuple[float, QzoneCredentials]] = {}
        self._warm_cache_ttl = 600.0

    # ==================================================================
    # HTTP 基础设施
    # ==================================================================
    def _http(self) -> Any:
        if self._http_client is not None:
            return self._http_client
        if httpx is None:  # pragma: no cover - httpx is in requirements.txt
            return None
        try:
            self._http_client = httpx.AsyncClient(
                timeout=self.timeout,
                headers={
                    "User-Agent": DEFAULT_USER_AGENT,
                    "Referer": USER_QZONE_BASE,
                },
                follow_redirects=True,
            )
        except Exception as exc:  # noqa: BLE001 - degraded offline environment
            logger.debug(f"[OnlyYou] qzone httpx client unavailable: {exc}")
            self._http_client = None
        return self._http_client

    @staticmethod
    def _extract_set_cookies(response: Any) -> list[str]:
        """Collect ``Set-Cookie`` header values from an httpx-like response."""
        headers = getattr(response, "headers", None)
        if headers is None:
            return []
        values: list[str] = []
        getter = getattr(headers, "get_list", None)
        if callable(getter):
            try:
                values = [str(item) for item in (getter("set-cookie") or [])]
            except Exception:  # noqa: BLE001 - exotic header containers
                values = []
        if not values:
            raw = None
            try:
                raw = headers.get("set-cookie")
            except Exception:  # noqa: BLE001
                raw = None
            if raw:
                values = [str(raw)]
        pairs: list[str] = []
        for value in values:
            first = str(value).split(";", 1)[0].strip()
            if first and "=" in first:
                pairs.append(first)
        return pairs

    @staticmethod
    def _headers(credentials: QzoneCredentials) -> dict[str, str]:
        return {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": f"{USER_QZONE_BASE}/{credentials.uin or ''}",
            "Cookie": credentials.cookie,
        }

    async def _request_json(
        self,
        method: str,
        url: str,
        credentials: QzoneCredentials,
        params: Optional[dict[str, Any]] = None,
        data: Optional[dict[str, Any]] = None,
    ) -> Any:
        """One request -> parsed JSON/JSONP, or ``None`` on any failure."""
        client = self._http()
        if client is None:
            return None
        try:
            request = getattr(client, method.lower(), None)
            if not callable(request):
                return None
            kwargs: dict[str, Any] = {"headers": self._headers(credentials)}
            if params:
                kwargs["params"] = params
            if data is not None:
                kwargs["data"] = data
            result = request(url, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            status = _as_int(getattr(result, "status_code", 200), 200)
            if status >= 400:
                logger.debug(f"[OnlyYou] qzone {url} -> HTTP {status}")
                return None
            text = getattr(result, "text", "")
            if callable(text):  # pragma: no cover - exotic response shapes
                text = text()
            if inspect.isawaitable(text):  # pragma: no cover
                text = await text
            return parse_jsonp(text)
        except Exception as exc:  # noqa: BLE001 - network failure must never crash
            logger.debug(f"[OnlyYou] qzone request failed ({url}): {exc}")
            return None

    async def close(self) -> None:
        """Close the owned HTTP client (injected clients are left alone)."""
        client = self._http_client
        if client is None or not self._owns_http_client:
            return
        self._http_client = None
        closer = getattr(client, "aclose", None) or getattr(client, "close", None)
        if callable(closer):
            try:
                result = closer()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - shutdown is best effort
                logger.debug(f"[OnlyYou] qzone http client close failed: {exc}")

    # ==================================================================
    # 凭证解析：协议端自动 Cookie 优先，角色设置手动兜底
    # ==================================================================
    def _bound_platform_ids(self, soul: Any) -> list[str]:
        return [
            _clean_text(item, 80)
            for item in (getattr(soul, "bound_platforms", None) or [])
            if _clean_text(item, 80)
        ]

    async def _find_bot_client(self, soul: Any) -> Any:
        """Return the OneBot client of the Soul's bound ``aiocqhttp`` instance.

        ``get_client()`` is synchronous on AstrBot's aiocqhttp adapter, but some
        adapters return an awaitable; both shapes are supported here.
        """
        platform_ids = self._bound_platform_ids(soul)
        if not platform_ids or self.context is None:
            return None
        try:
            manager = getattr(self.context, "platform_manager", None)
            getter = getattr(manager, "get_insts", None) if manager is not None else None
            insts = getter() if callable(getter) else getattr(manager, "platform_insts", None)
        except Exception as exc:  # noqa: BLE001 - discovery must never crash
            logger.debug(f"[OnlyYou] qzone platform discovery failed: {exc}")
            return None
        preferred: Any = None
        for inst in list(insts or []):
            try:
                meta = None
                meta_getter = getattr(inst, "meta", None)
                if callable(meta_getter):
                    meta = meta_getter()
                platform_id = _clean_text(getattr(meta, "id", ""), 80) or _clean_text(
                    getattr(inst, "platform_id", ""), 80
                )
                if platform_id not in platform_ids:
                    continue
                type_name = (
                    _clean_text(getattr(meta, "name", ""), 40)
                    or _clean_text(getattr(meta, "type", ""), 40)
                    or _clean_text(getattr(inst, "platform", ""), 40)
                ).lower()
                client_getter = getattr(inst, "get_client", None)
                if not callable(client_getter):
                    continue
                client = client_getter()
                if inspect.isawaitable(client):
                    client = await client
                if client is None:
                    continue
                if "aiocqhttp" in type_name or "onebot" in type_name:
                    return client
                if preferred is None:
                    preferred = client
            except Exception as exc:  # noqa: BLE001 - skip a broken instance
                logger.debug(f"[OnlyYou] qzone instance probe failed: {exc}")
                continue
        return preferred

    @staticmethod
    async def _call_action(client: Any, action: str, **params: Any) -> Any:
        """Call a OneBot action across the aiocqhttp client shapes."""
        if client is None:
            return None
        candidates = [client, getattr(client, "api", None), getattr(client, "bot", None)]
        for candidate in candidates:
            if candidate is None:
                continue
            caller = getattr(candidate, "call_action", None)
            if not callable(caller):
                continue
            try:
                result = caller(action, **params)
                if inspect.isawaitable(result):
                    result = await result
                return result
            except Exception as exc:  # noqa: BLE001 - unsupported action degrades
                logger.debug(f"[OnlyYou] qzone OneBot action {action} failed: {exc}")
                return None
        return None

    async def _auto_credentials(self, soul: Any) -> QzoneCredentials:
        """Resolve live credentials through the bound OneBot instance.

        Tries each domain in :data:`QZONE_COOKIE_DOMAINS`, preferring the first
        cookie that yields a usable ``g_tk``. When no single domain has ``skey`` /
        ``p_skey`` (common with NapCat, which keeps them on the generic ``qq.com``
        jar) the harvested cookies are merged and ``g_tk`` is recomputed once.
        """
        client = await self._find_bot_client(soul)
        if client is None:
            return QzoneCredentials(error="当前角色没有绑定的 OneBot（aiocqhttp）机器人接口")
        login = await self._call_action(client, "get_login_info")
        uin = normalize_uin(
            (login or {}).get("user_id") if isinstance(login, dict) else ""
        )
        # Harvest every domain and merge: NapCat keeps ``skey`` / ``p_skey`` on
        # the generic ``qq.com`` jar while qzone-only tokens (``qzonetoken``) live
        # on ``qzone.qq.com``; the merge keeps both (earlier domains win on clash).
        cookies: list[str] = []
        for domain in QZONE_COOKIE_DOMAINS:
            raw = await self._call_action(client, "get_cookies", domain=domain)
            cookie = _normalize_cookie_value(raw)
            if cookie:
                cookies.append(cookie)
        chosen = merge_cookies(*cookies)
        if not chosen:
            return QzoneCredentials(
                uin=uin, error="协议端未返回 QQ 的 Cookie（可填备用 Cookie）"
            )
        if not uin:
            uin = extract_uin_from_cookie(chosen)
        gtk = compute_gtk(chosen)
        error = ""
        if not gtk:
            error = (
                "协议端返回的 Cookie 不含 p_skey/skey，无法计算 g_tk；"
                "请在「动态」页折叠区填写备用 Cookie"
            )
        elif not cookie_has_key(chosen, "p_skey"):
            error = (
                "协议端返回的 Cookie 缺少 p_skey（空间写入接口会返回 -3000）；"
                "请填写浏览器里 user.qzone.qq.com 的完整 Cookie"
            )
        return QzoneCredentials(uin=uin, cookie=chosen, gtk=gtk, source="auto", error=error)

    @staticmethod
    def _manual_credentials(soul: Any) -> QzoneCredentials:
        settings = getattr(soul, "settings", None)
        settings = settings if isinstance(settings, dict) else {}
        cookie = _clean_text(settings.get("qzone_cookie"), 8000)
        uin = normalize_uin(settings.get("qzone_uin"))
        if not cookie:
            return QzoneCredentials(uin=uin, error="未配置备用 Cookie")
        if not uin:
            uin = extract_uin_from_cookie(cookie)
        gtk = compute_gtk(cookie)
        error = ""
        if not gtk:
            error = "备用 Cookie 不含 p_skey/skey，无法计算 g_tk（请重新复制完整 Cookie）"
        elif not cookie_has_key(cookie, "p_skey"):
            error = (
                "备用 Cookie 缺少 p_skey：发说说 / 评论 / 点赞会返回 -3000，"
                "请在 user.qzone.qq.com 的 Cookies 面板复制含 p_skey 的完整 Cookie"
            )
        return QzoneCredentials(
            uin=uin, cookie=cookie, gtk=gtk, source="manual", error=error
        )

    async def _warm_up_cookie(self, credentials: QzoneCredentials) -> QzoneCredentials:
        """Exchange an ``skey``-only cookie for a qzone session (adds ``p_skey``).

        Qzone 的写入类接口（发说说 / 评论 / 点赞）用 ``p_skey`` 派生 ``g_tk``；用户从
        浏览器复制的 Cookie 常常只带 ``skey``（``p_skey`` 是 HttpOnly，且只在真正进入
        空间后由 ``Set-Cookie`` 下发）。这里按浏览器行为先访问一次空间首页，把
        ``Set-Cookie`` 合并回 Cookie 并重算 ``g_tk``，尽量免去手工找 ``p_skey``。
        """
        if not credentials or not credentials.cookie or credentials.has_p_skey:
            return credentials
        cache_key = hashlib.sha256(
            f"{credentials.uin}|{credentials.cookie}".encode("utf-8", "ignore")
        ).hexdigest()
        cached = self._warm_cache.get(cache_key)
        if cached and (time.time() - cached[0]) <= self._warm_cache_ttl:
            return cached[1]
        client = self._http()
        if client is None:
            return credentials
        uin = credentials.uin or extract_uin_from_cookie(credentials.cookie)
        url = f"{USER_QZONE_BASE}/{uin}" if uin else USER_QZONE_BASE
        try:
            request = getattr(client, "get", None)
            if not callable(request):
                return credentials
            result = request(url, headers=self._headers(credentials))
            if inspect.isawaitable(result):
                result = await result
            set_cookies = self._extract_set_cookies(result)
        except Exception as exc:  # noqa: BLE001 - warm-up is best effort
            logger.debug(f"[OnlyYou] qzone cookie warm-up failed: {exc}")
            return credentials
        if not set_cookies:
            self._warm_cache[cache_key] = (time.time(), credentials)
            return credentials
        merged = merge_cookies(credentials.cookie, "; ".join(set_cookies))
        gtk = compute_gtk(merged)
        if not gtk:
            return credentials
        logger.info(
            "[OnlyYou] qzone cookie warm-up refreshed session keys "
            f"(p_skey={'yes' if cookie_has_key(merged, 'p_skey') else 'no'})"
        )
        warmed = QzoneCredentials(
            uin=uin,
            cookie=merged,
            gtk=gtk,
            source=credentials.source,
            error="" if cookie_has_key(merged, "p_skey") else credentials.error,
        )
        self._warm_cache[cache_key] = (time.time(), warmed)
        return warmed

    async def resolve_credentials(self, soul: Any) -> QzoneCredentials:
        """Auto (OneBot) credentials first, manual Soul settings as fallback."""
        manual = self._manual_credentials(soul)
        try:
            auto = await self._auto_credentials(soul)
        except Exception as exc:  # noqa: BLE001 - auto path is best effort
            logger.debug(f"[OnlyYou] qzone auto credentials failed: {exc}")
            auto = QzoneCredentials(error=str(exc))
        # Warm-up runs before the readiness check: a cookie that only carries
        # ``skey`` is not "ready" yet, but visiting the space may hand us a
        # ``p_skey`` (cached per cookie, so repeated probes stay cheap).
        try:
            if auto.cookie and not auto.has_p_skey:
                auto = await self._warm_up_cookie(auto)
            if manual.cookie and not manual.has_p_skey:
                manual = await self._warm_up_cookie(manual)
        except Exception as exc:  # noqa: BLE001 - warm-up is best effort
            logger.debug(f"[OnlyYou] qzone warm-up skipped: {exc}")
        if auto.ready:
            return auto
        if manual.ready:
            # Keep the auto error for diagnostics, but the manual cookie wins.
            manual.error = auto.error or ""
            return manual
        # Neither side is ready: surface the most actionable diagnostic. A cookie
        # that exists but lacks ``p_skey`` (or ``g_tk``) explains far more than
        # "no bot instance bound".
        if manual.cookie and not manual.has_p_skey:
            error = manual.error
        elif auto.cookie and not auto.has_p_skey:
            error = auto.error
        elif manual.cookie and not manual.gtk:
            error = manual.error
        elif auto.cookie and not auto.gtk:
            error = auto.error
        else:
            error = auto.error or manual.error
        return QzoneCredentials(
            uin=manual.uin or auto.uin,
            cookie=manual.cookie or auto.cookie,
            gtk=manual.gtk or auto.gtk,
            source="",
            error=error or "未能获取 QQ 空间凭证",
        )

    async def probe(self, soul: Any) -> dict[str, Any]:
        """Credential health check for the Pages「动态」page (never raises)."""
        credentials = await self.resolve_credentials(soul)
        payload = credentials.to_dict()
        payload["ok"] = credentials.ready
        if credentials.ready:
            payload["message"] = (
                f"已获取空间凭证（QQ {credentials.uin}"
                f" · {'协议端自动' if credentials.source == 'auto' else '手动备用 Cookie'}）"
            )
            if not credentials.has_p_skey:
                payload["message"] += "；⚠️ 缺少 p_skey，写入类接口可能返回 -3000"
                payload["warning"] = True
        elif credentials.cookie and not credentials.gtk:
            payload["message"] = (
                credentials.error
                or "协议端返回的 Cookie 不含 p_skey/skey，无法计算 g_tk（请填写备用 Cookie）"
            )
        else:
            payload["message"] = credentials.error or "未能获取 QQ 空间凭证"
        return payload

    # ==================================================================
    # 发说说 / 删说说
    # ==================================================================
    async def publish_emotion(
        self, content: str, credentials: Optional[QzoneCredentials] = None
    ) -> Optional[str]:
        """Publish a text-only Qzone post; returns the ``tid`` or ``None``."""
        text = _clean_text(content)
        if not text or credentials is None or not credentials.ready:
            return None
        url = (
            f"{USER_QZONE_BASE}/proxy/domain/taotao.qzone.qq.com/cgi-bin/"
            f"emotion_cgi_publish_v6?g_tk={credentials.gtk}"
        )
        data = await self._request_json(
            "POST",
            url,
            credentials,
            data={
                "syn_tweet_verson": "1",
                "paramstr": "1",
                "who": "1",
                "con": text,
                "feedversion": "1",
                "ver": "1",
                "ugc_right": "1",
                "to_sign": "0",
                "hostuin": credentials.uin,
                "code_version": "1",
                "format": "json",
                "qzreferrer": f"{USER_QZONE_BASE}/{credentials.uin}",
            },
        )
        if not isinstance(data, dict):
            return None
        tid = _clean_text(data.get("tid"), 80) or _clean_text(data.get("t1_tid"), 80)
        if tid:
            return tid
        logger.info(
            "[OnlyYou] qzone publish returned no tid "
            f"(code={data.get('code')} message={data.get('message') or data.get('msg')})"
        )
        return None

    async def delete_emotion(
        self, tid: str, credentials: Optional[QzoneCredentials] = None
    ) -> bool:
        """Delete one Qzone post by ``tid``.

        Endpoint / fields mirror NapCat's tested ``delete_qzone_msg``
        implementation (``emotion_cgi_delete_v6`` + ``t1_source``); the older
        ``emotion_cgi_del_v6`` path answers HTTP 500 with an empty body.
        """
        post_id = _clean_text(tid, 80)
        if not post_id or credentials is None or not credentials.ready:
            return False
        url = (
            f"{USER_QZONE_BASE}/proxy/domain/taotao.qzone.qq.com/cgi-bin/"
            f"emotion_cgi_delete_v6?g_tk={credentials.gtk}"
        )
        response = await self._request_json(
            "POST",
            url,
            credentials,
            data={
                "hostuin": credentials.uin,
                "tid": post_id,
                "t1_source": "1",
                "code_version": "1",
                "format": "json",
                "qzreferrer": f"{USER_QZONE_BASE}/{credentials.uin}",
            },
        )
        if response is None:
            return False
        if isinstance(response, dict):
            code = response.get("subcode")
            if code is None:
                code = response.get("code")
            if code is not None:
                return _as_int(code, -1) == 0
            if response.get("message") or response.get("msg"):
                logger.info(
                    "[OnlyYou] qzone delete rejected: "
                    f"{response.get('message') or response.get('msg')}"
                )
                return False
            return True
        return True

    # ==================================================================
    # 评论列表 / 发表评论 / 点赞
    # ==================================================================
    @staticmethod
    def _parse_comments(data: Any) -> list[QzoneComment]:
        """Normalize a ``cgi_public_getcomment`` / msglist comment payload."""
        if not isinstance(data, dict):
            return []
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        raw_list = (
            payload.get("comments")
            or payload.get("commentlist")
            or payload.get("commentList")
            or []
        )
        comments: list[QzoneComment] = []
        for item in list(raw_list or []):
            if not isinstance(item, dict):
                continue
            comment = QzoneComment(
                comment_id=_clean_text(
                    item.get("commentid")
                    or item.get("commentId")
                    or item.get("id")
                    or "",
                    80,
                ),
                uin=normalize_uin(
                    item.get("uin") or item.get("userid") or item.get("puin") or ""
                ),
                name=_clean_text(
                    item.get("name") or item.get("nickname") or item.get("nick") or "",
                    60,
                ),
                content=_clean_text(
                    item.get("content")
                    or item.get("htmlContent")
                    or item.get("con")
                    or "",
                    MAX_CONTENT_CHARS,
                ),
                created_at=_as_int(
                    item.get("createTime")
                    or item.get("create_time")
                    or item.get("time")
                    or 0
                ),
                parent_id=_clean_text(
                    item.get("parent_commentid")
                    or item.get("replyId")
                    or item.get("parentid")
                    or "",
                    80,
                ),
                reply_uin=normalize_uin(
                    item.get("reply_uin") or item.get("replyUin") or ""
                ),
            )
            if comment.is_valid:
                comments.append(comment)
        comments.sort(key=lambda item: item.created_at or 0)
        return comments

    async def fetch_post_detail_and_comments(
        self,
        uin: str,
        tid: str,
        credentials: Optional[QzoneCredentials] = None,
    ) -> list[QzoneComment]:
        """Fetch the comments of one post (oldest first; ``[]`` on failure)."""
        host_uin = normalize_uin(uin)
        post_id = _clean_text(tid, 80)
        if not host_uin or not post_id or credentials is None or not credentials.ready:
            return []
        url = (
            f"{USER_QZONE_BASE}/proxy/domain/base.qzone.qq.com/cgi-bin/user/"
            "cgi_public_getcomment"
        )
        data = await self._request_json(
            "GET",
            url,
            credentials,
            params={
                "uin": host_uin,
                "hostuin": host_uin,
                "tid": post_id,
                "orinum": 20,
                "num": 20,
                "inactive": 0,
                "code_version": 1,
                "format": "jsonp",
                "g_tk": credentials.gtk,
            },
        )
        return self._parse_comments(data)

    async def reply_or_comment_post(
        self,
        host_uin: str,
        tid: str,
        content: str,
        reply_comment_id: str = "",
        reply_uin: str = "",
        credentials: Optional[QzoneCredentials] = None,
    ) -> bool:
        """Comment on a post, or reply to one specific comment under it."""
        host = normalize_uin(host_uin)
        post_id = _clean_text(tid, 80)
        text = _clean_text(content)
        if not host or not post_id or not text:
            return False
        if credentials is None or not credentials.ready:
            return False
        url = (
            f"{USER_QZONE_BASE}/proxy/domain/taotao.qzone.qq.com/cgi-bin/"
            f"emotion_cgi_addreply_v6?g_tk={credentials.gtk}"
        )
        data: dict[str, Any] = {
            "topicId": f"{host}_{post_id}",
            "uin": credentials.uin,
            "hostUin": host,
            "content": text,
            "plat": "1",
            "format": "json",
            "qzreferrer": f"{USER_QZONE_BASE}/{credentials.uin}",
        }
        if reply_comment_id:
            data["commentId"] = _clean_text(reply_comment_id, 80)
        if reply_uin:
            data["replyUin"] = normalize_uin(reply_uin)
        response = await self._request_json("POST", url, credentials, data=data)
        if response is None:
            return False
        if isinstance(response, dict):
            code = _as_int(response.get("code", response.get("ret", 0)), 0)
            if code not in (0, 1000):
                logger.info(
                    "[OnlyYou] qzone comment rejected "
                    f"(code={code} message={response.get('message') or response.get('msg')})"
                )
                return False
        return True

    async def like_post(
        self,
        host_uin: str,
        tid: str,
        unikey: str = "",
        credentials: Optional[QzoneCredentials] = None,
    ) -> bool:
        """Like a post through the ``internal_dolike_app`` endpoint."""
        host = normalize_uin(host_uin)
        post_id = _clean_text(tid, 80)
        if not host or not post_id or credentials is None or not credentials.ready:
            return False
        key = _clean_text(unikey, 120) or f"{host}_{post_id}"
        url = (
            f"{USER_QZONE_BASE}/proxy/domain/w.qzone.qq.com/cgi-bin/likes/"
            f"internal_dolike_app?g_tk={credentials.gtk}"
        )
        data = await self._request_json(
            "POST",
            url,
            credentials,
            data={
                "opuin": credentials.uin,
                "unikey": key,
                "curkey": key,
                "appid": "311",
                "fid": post_id,
                "from": "1",
                "type": "0",
                "abtype": "0",
                "qzreferrer": f"{USER_QZONE_BASE}/{credentials.uin}",
            },
        )
        if data is None:
            return False
        if isinstance(data, dict):
            code = _as_int(data.get("code", data.get("ret", 0)), 0)
            return code in (0, 1000)
        return True

    # ==================================================================
    # 好友动态流
    # ==================================================================
    @staticmethod
    def _parse_feed_items(data: Any) -> list[QzoneFeedItem]:
        if not isinstance(data, dict):
            return []
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        raw_list = payload.get("msglist") or payload.get("feeds") or payload.get("data") or []
        items: list[QzoneFeedItem] = []
        for entry in list(raw_list or []):
            if not isinstance(entry, dict):
                continue
            content = _clean_text(
                entry.get("content") or entry.get("con") or entry.get("summary") or "",
                MAX_CONTENT_CHARS,
            )
            item = QzoneFeedItem(
                tid=_clean_text(entry.get("tid") or entry.get("id") or "", 80),
                uin=normalize_uin(entry.get("uin") or entry.get("userid") or ""),
                name=_clean_text(entry.get("name") or entry.get("nickname") or "", 60),
                content=content,
                created_at=_as_int(
                    entry.get("created_time")
                    or entry.get("createTime")
                    or entry.get("time")
                    or 0
                ),
                unikey=_clean_text(entry.get("unikey") or entry.get("curkey") or "", 120),
                comment_count=_as_int(
                    entry.get("cmtnum") or entry.get("comment_count") or 0
                ),
            )
            if item.is_valid:
                items.append(item)
        items.sort(key=lambda item: item.created_at or 0, reverse=True)
        return items

    async def _fetch_msglist(
        self,
        credentials: QzoneCredentials,
        uin: str,
        limit: int,
    ) -> list[QzoneFeedItem]:
        if credentials is None or not credentials.ready:
            return []
        url = (
            f"{H5_QZONE_BASE}/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6"
        )
        data = await self._request_json(
            "GET",
            url,
            credentials,
            params={
                "uin": normalize_uin(uin),
                "ftype": 0,
                "sort": 0,
                "pos": 0,
                "num": max(1, min(50, int(limit))),
                "replynum": 0,
                "g_tk": credentials.gtk,
                "callback": "_Callback",
                "code_version": 1,
                "format": "jsonp",
                "need_private_comment": 1,
            },
        )
        return self._parse_feed_items(data)

    async def fetch_friend_feeds(
        self, limit: int = 15, credentials: Optional[QzoneCredentials] = None
    ) -> list[QzoneFeedItem]:
        """Fetch the "好友动态" stream (latest posts from friends)."""
        return await self._fetch_msglist(credentials, credentials.uin if credentials else "", limit)

    async def fetch_user_feeds(
        self,
        uin: str,
        limit: int = 10,
        credentials: Optional[QzoneCredentials] = None,
    ) -> list[QzoneFeedItem]:
        """Fetch one specific user's timeline (per-friend fallback for the roam)."""
        return await self._fetch_msglist(credentials, uin, limit)


__all__ = [
    "QZONE_COOKIE_DOMAIN",
    "QZONE_COOKIE_DOMAINS",
    "QzoneClient",
    "QzoneComment",
    "QzoneCredentials",
    "QzoneFeedItem",
    "compute_gtk",
    "cookie_has_key",
    "merge_cookies",
    "extract_uin_from_cookie",
    "normalize_uin",
    "parse_jsonp",
]

