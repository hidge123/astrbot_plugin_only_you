"""Pure-stdlib client for AstrBot Dashboard auth and OnlyYou Plugin Web APIs.

Used alongside :class:`MockOneBotClient` to configure deterministic test setup
(force schedule state, set user tiers/attitudes/proactive flags, inspect
memories/sessions, adjust runtime settings, and restore original state).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from typing import Any, Dict, Optional

PLUGIN_API_PREFIX = "/api/plug/astrbot_plugin_only_you"


class DashboardApiError(RuntimeError):
    """Raised when an AstrBot Dashboard or OnlyYou Plugin Web API request fails."""


class DashboardClient:
    """HTTP client for AstrBot Dashboard & OnlyYou Plugin Pages Web APIs."""

    def __init__(
        self,
        base_url: str,
        *,
        username: str = "astrbot",
        password: str = "astrbot",
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = float(timeout)
        self.token: str = ""
        self._cookie_jar = CookieJar()
        # Disable system proxies so local SSH tunnels (127.0.0.1:16185) are never routed to proxy.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        if query:
            qs = urllib.parse.urlencode(
                {k: v for k, v in query.items() if v is not None}
            )
            if qs:
                url = f"{url}?{qs}"

        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        data_bytes: Optional[bytes] = None
        if body is not None:
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(
            url, data=data_bytes, headers=headers, method=method.upper()
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise DashboardApiError(
                f"HTTP {exc.code} on {method} {path}: {err_body[:300]}"
            ) from exc
        except Exception as exc:
            raise DashboardApiError(f"Request failed on {method} {path}: {exc}") from exc

        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise DashboardApiError(
                f"Invalid JSON from {method} {path}: {raw[:200]}"
            ) from exc
        return parsed if isinstance(parsed, dict) else {"data": parsed}

    def login(self) -> str:
        """Authenticate against AstrBot Dashboard and retain JWT + session cookie."""
        # AstrBot v4 supports /api/auth/login (or /api/v1/auth/login). Try both.
        last_err: Optional[Exception] = None
        for path in ("/api/v1/auth/login", "/api/auth/login"):
            try:
                resp = self._request(
                    "POST",
                    path,
                    body={"username": self.username, "password": self.password},
                )
                status = str(resp.get("status") or "").lower()
                data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
                token = str(data.get("token") or resp.get("token") or "")
                if status == "ok" and token:
                    self.token = token
                    return token
                last_err = DashboardApiError(f"Login rejected at {path}: {resp}")
            except Exception as exc:
                last_err = exc
        raise DashboardApiError(f"Dashboard login failed: {last_err}")

    def plugin_get(
        self, route: str, *, query: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        route = route.lstrip("/")
        resp = self._request("GET", f"{PLUGIN_API_PREFIX}/{route}", query=query)
        if str(resp.get("status") or "").lower() not in ("ok", "success", ""):
            raise DashboardApiError(f"Plugin GET {route} failed: {resp}")
        return resp.get("data") if isinstance(resp.get("data"), dict) else resp

    def plugin_post(
        self, route: str, body: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        route = route.lstrip("/")
        resp = self._request("POST", f"{PLUGIN_API_PREFIX}/{route}", body=body or {})
        if str(resp.get("status") or "").lower() not in ("ok", "success", ""):
            raise DashboardApiError(f"Plugin POST {route} failed: {resp}")
        return resp.get("data") if isinstance(resp.get("data"), dict) else resp

    # ------------------------------------------------------------------
    # High-level OnlyYou helpers
    # ------------------------------------------------------------------
    def get_overview(self, soul_id: str) -> Dict[str, Any]:
        return self.plugin_get("dashboard/overview", query={"soul_id": soul_id})

    def force_state(
        self,
        soul_id: str,
        *,
        action_type: str,
        title: str = "",
        slot_index: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "soul_id": soul_id,
            "action_type": action_type,
        }
        if title:
            payload["title"] = title
        if slot_index is not None:
            payload["slot_index"] = slot_index
        return self.plugin_post("schedule/force_state", payload)

    def list_users(self, soul_id: str) -> Dict[str, Any]:
        return self.plugin_get("users/list", query={"soul_id": soul_id})

    def update_user(
        self,
        soul_id: str,
        global_uid: str,
        *,
        tier: Optional[int] = None,
        affinity: Optional[float] = None,
        nickname: Optional[str] = None,
        attitude: Optional[str] = None,
        proactive_enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"soul_id": soul_id, "global_uid": global_uid}
        if tier is not None:
            payload["tier"] = int(tier)
        if affinity is not None:
            payload["affinity"] = float(affinity)
        if nickname is not None:
            payload["nickname"] = nickname
        if attitude is not None:
            payload["attitude"] = attitude
        if proactive_enabled is not None:
            payload["proactive_enabled"] = bool(proactive_enabled)
        return self.plugin_post("users/update", payload)

    def update_group(
        self,
        soul_id: str,
        umo: str,
        *,
        proactive_enabled: Optional[bool] = None,
        nickname: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "action": "update_group",
            "soul_id": soul_id,
            "umo": umo,
        }
        if proactive_enabled is not None:
            payload["proactive_enabled"] = bool(proactive_enabled)
        if nickname is not None:
            payload["nickname"] = nickname
        return self.plugin_post("users/update", payload)

    def bind_platform(self, soul_id: str, platform_id: str) -> Dict[str, Any]:
        return self.plugin_post(
            "sessions/bind_platform",
            {"soul_id": soul_id, "platform_id": platform_id},
        )

    def clear_memory(
        self, *, platform_id: Optional[str] = None, umo: Optional[str] = None
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        if platform_id:
            payload["platform_id"] = platform_id
        if umo:
            payload["umo"] = umo
        return self.plugin_post("sessions/clear_memory", payload)

    def get_settings(self) -> Dict[str, Any]:
        return self.plugin_get("settings/get")

    def save_settings(self, values: Dict[str, Any]) -> Dict[str, Any]:
        return self.plugin_post("settings/save", values)

    def get_models_config(self, soul_id: str) -> Dict[str, Any]:
        return self.plugin_get("models/config", query={"soul_id": soul_id})

    def save_models_config(self, soul_id: str, config: Dict[str, Any]) -> Dict[str, Any]:
        return self.plugin_post(
            "models/config", {"soul_id": soul_id, "config": config}
        )
