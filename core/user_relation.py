"""Three-tier user relationship manager (L1 Normal / L2 Important / L3 Core).

v2.8 additionally keeps a lightweight **group profile** registry (``GroupProfile``)
persisted in ``plugin_settings["group_profiles"]``: it backs the console
关系页 group section and is refreshed by ``main.on_any_message`` through
``touch_group`` (contract §4.2 / §6.3).
"""

import copy
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from .platform_bridge import PlatformBridge
from .state_machine import UserTier
from ..storage.db import DatabaseManager

try:  # pragma: no cover - AstrBot runtime dependency only
    from astrbot.api import logger
except ImportError:  # pragma: no cover - offline test fallback
    import logging

    logger = logging.getLogger("onlyyou.user_relation")


# plugin_settings KV key holding the persisted group profile list (contract §6.3).
GROUP_SETTING_KEY = "group_profiles"

# Existing group profile: persist the refreshed ``last_active_at`` at most this
# often (contract §6.3: 已有群最多每 60s 持久化一次).
GROUP_PERSIST_THROTTLE_SECONDS = 60.0

# Hard caps guarding malformed client payloads (never part of the frozen contract,
# purely defensive so one bad console edit cannot bloat plugin_settings forever).
_GROUP_NAME_MAX_CHARS = 120
_GROUP_NOTES_MAX_CHARS = 500

#: One-shot migration flag for legacy bare ``global_uid`` platform ids (v2.8.4).
LEGACY_USER_IDENTITY_MIGRATED_KEY = "legacy_user_identity_migrated_v2"

#: v2.12: one-shot flag folding legacy bare ``memories.user_id`` values.
LEGACY_MEMORY_USER_IDS_KEY = "legacy_memory_user_ids_migrated_v1"


def split_platform_account(value: Any) -> Optional[tuple[str, str]]:
    """Parse ``"platform_id:native_uid"`` -> ``(platform_id, native_uid)``.

    Legacy rows only stored the bare ``global_uid`` (e.g. a QQ number) without a
    platform prefix; those return ``None`` and are surfaced as legacy entries.
    """
    text = str(value or "").strip()
    if not text or ":" not in text:
        return None
    platform_id, native_uid = text.split(":", 1)
    platform_id = platform_id.strip()
    native_uid = native_uid.strip()
    if not platform_id or not native_uid or ":" in platform_id:
        return None
    return platform_id, native_uid


def make_platform_account(platform_id: Any, native_uid: Any) -> str:
    """Build the canonical ``platform_id:native_uid`` platform account string."""
    pid = str(platform_id or "").strip()
    uid = str(native_uid or "").strip()
    if not pid or not uid or ":" in pid:
        return ""
    return f"{pid}:{uid}"


def _platform_id_from_umo(umo: Any) -> str:
    """``"<platform_id>:<msg_type>:<session>"`` -> platform id (``""`` safe)."""
    text = str(umo or "").strip()
    if not text or ":" not in text:
        return ""
    return text.split(":", 1)[0].strip()


def _is_qualified_account(value: Any) -> bool:
    return split_platform_account(value) is not None


def _as_enabled(value: Any, default: bool = True) -> bool:
    """Coerce a stored toggle into bool (``None``/empty -> ``default``).

    v2.11: used by the per-user / per-group ``proactive_enabled`` flag, which is
    stored as ``INTEGER 0/1`` in SQLite but must tolerate legacy rows that predate
    the column as well as string payloads coming from the Pages API.
    """
    if value is None or value == "":
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(int(value))
    return str(value).strip().lower() not in ("0", "false", "no", "off", "none")


def _normalize_platform_ids(values: Any) -> list[str]:
    """Normalize console/user payloads into canonical platform account strings.

    Accepts ``["platform:uid", {"platform_id": ..., "native_uid": ...}, "platform:uid"]``
    and legacy bare ids. Qualified accounts win over a bare id with the same native
    uid (the bare legacy entry is dropped as a "shadow" duplicate).
    """
    if values is None:
        return []
    if isinstance(values, str):
        items: list[Any] = [values]
    elif isinstance(values, (list, tuple, set)):
        items = list(values)
    else:
        items = []
    accounts: list[str] = []
    seen: set[str] = set()
    for item in items:
        candidates: list[str] = []
        if isinstance(item, dict):
            platform_id = item.get("platform_id") or item.get("platform") or ""
            native_uid = (
                item.get("native_uid")
                or item.get("uid")
                or item.get("user_id")
                or item.get("global_uid")
                or ""
            )
            if platform_id and native_uid:
                candidates.append(make_platform_account(platform_id, native_uid))
            account = str(item.get("account") or "").strip()
            if account:
                candidates.append(account)
        else:
            text = str(item or "").strip()
            if text:
                candidates.append(text)
        for text in candidates:
            if not text:
                continue
            parsed = split_platform_account(text)
            canonical = f"{parsed[0]}:{parsed[1]}" if parsed else text
            if canonical in seen:
                continue
            seen.add(canonical)
            accounts.append(canonical)
    # Drop legacy bare ids that are already represented by a qualified account of
    # the same native uid (e.g. ["2975066889", "qq bot:2975066889"] -> the latter).
    qualified_uids = {
        parsed[1]
        for parsed in (split_platform_account(account) for account in accounts)
        if parsed is not None
    }
    return [
        account
        for account in accounts
        if _is_qualified_account(account) or account not in qualified_uids
    ]


def _dedupe_keep_order(values: Any) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in list(values or []):
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


#: v2.12: 曾用名列表上限（防止群名片频繁改名把身份行撑爆）。
MAX_ALIASES = 10
MAX_ALIAS_CHARS = 40


def _clean_alias(value: Any) -> str:
    """Validate one alias: trimmed, <=40 chars, not a platform-account string."""
    text = str(value or "").strip()
    if not text or len(text) > MAX_ALIAS_CHARS:
        return ""
    # Platform accounts ("qq bot:123") are handled by ``platform_ids``, not aliases.
    if ":" in text:
        return ""
    if text.lower() in ("anonymous", "群友", "null", "none", "bot"):
        return ""
    return text


def _normalize_aliases(
    values: Any,
    *,
    canonical: str = "",
    exclude: Any = (),
    max_aliases: int = MAX_ALIASES,
) -> list[str]:
    """Dedupe / cap / filter an alias list (newest last, FIFO capped)."""
    blocked = {str(item or "").strip() for item in (exclude or []) if str(item or "").strip()}
    blocked.add(str(canonical or "").strip())
    aliases: list[str] = []
    for value in list(values or []):
        text = _clean_alias(value)
        if not text or text in aliases or text in blocked:
            continue
        aliases.append(text)
    return aliases[-max(1, int(max_aliases or MAX_ALIASES)):]


@dataclass
class UserProfile:
    """User relationship profile across platforms."""

    global_uid: str
    display_name: str
    tier: UserTier = UserTier.L1_NORMAL
    interaction_count: int = 0
    affinity: float = 0.0
    platform_ids: list[str] = field(default_factory=list)
    nickname: str = ""
    # v2.6: the character's custom attitude / tone reserved for this exact user.
    attitude: str = ""
    # v2.11: whether this Soul may **proactively** message this user (unread catch-up /
    # MEMORY_MUSE DM / surf-video share). Passive replies are never affected.
    proactive_enabled: bool = True
    # v2.9: relationship scope. ``""`` = legacy/global callers; otherwise the relation
    # fields (tier/affinity/interaction/nickname/attitude/proactive_enabled) belong to
    # this Soul.
    soul_id: str = ""
    # v2.12: 曾用名 / 多端昵称（同一用户在不同群名片、不同平台的历史名字）。
    aliases: list[str] = field(default_factory=list)
    # v3.4: 管理员 / Pages 手动设定等级的锁定标记；锁定时自动管理员身份不再
    # 把等级强行覆盖回 ★L3。
    tier_locked: bool = False

    @property
    def canonical_name(self) -> str:
        """Stable display name: character nickname -> display name -> uid."""
        return (self.nickname or self.display_name or self.global_uid or "").strip()

    def to_dict(self) -> dict[str, Any]:
        accounts: list[dict[str, Any]] = []
        legacy_ids: list[str] = []
        for raw in list(self.platform_ids):
            text = str(raw or "").strip()
            if not text:
                continue
            parsed = split_platform_account(text)
            if parsed is None:
                legacy_ids.append(text)
                accounts.append(
                    {
                        "account": text,
                        "platform_id": "",
                        "uid": text,
                        "legacy": True,
                    }
                )
            else:
                accounts.append(
                    {
                        "account": f"{parsed[0]}:{parsed[1]}",
                        "platform_id": parsed[0],
                        "uid": parsed[1],
                        "legacy": False,
                    }
                )
        return {
            "global_uid": self.global_uid,
            "display_name": self.display_name,
            "nickname": self.nickname,
            "attitude": self.attitude,
            # v2.11: per-Soul proactive-message switch (default True).
            "proactive_enabled": bool(self.proactive_enabled),
            "tier_locked": bool(self.tier_locked),
            "tier": int(self.tier.value),
            "tier_label": self.tier.label,
            "interaction_count": self.interaction_count,
            "affinity": round(float(self.affinity), 1),
            "platform_ids": list(self.platform_ids),
            # v2.8.4: parsed platform accounts + legacy (bare-id) diagnostics.
            "platform_accounts": accounts,
            "legacy_platform_ids": legacy_ids,
            "has_legacy_platform_ids": bool(legacy_ids),
            # v2.12: 身份归一（同一用户的多昵称 / 多账号）。
            "aliases": list(self.aliases),
            "canonical_name": self.canonical_name,
            "soul_id": self.soul_id,
        }


@dataclass
class GroupProfile:
    """A discovered group chat (contract §6.3).

    ``user_relation`` only records *metadata*; the sliding window / unread backlog
    itself lives in ``SessionBuffer`` and is looked up by ``umo`` on the Web API side.
    """

    umo: str
    group_id: str = ""
    platform_id: str = ""
    display_name: str = ""
    notes: str = ""
    bound_soul_id: str = ""
    # v2.11: whether the governing Soul may proactively bubble up in this group
    # (GROUP_LURK / surf share / MEMORY_MUSE). Default True for legacy profiles.
    proactive_enabled: bool = True
    last_active_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "umo": self.umo,
            "group_id": self.group_id,
            "platform_id": self.platform_id,
            "display_name": self.display_name,
            "notes": self.notes,
            "bound_soul_id": self.bound_soul_id,
            "proactive_enabled": bool(self.proactive_enabled),
            "last_active_at": int(self.last_active_at or 0),
        }

    @classmethod
    def from_dict(cls, data: Any) -> Optional["GroupProfile"]:
        """Best-effort parse of one stored entry (``None`` for malformed rows)."""
        if not isinstance(data, dict):
            return None
        umo = str(data.get("umo") or "").strip()
        if not umo:
            return None
        try:
            last_active_at = int(data.get("last_active_at") or 0)
        except (TypeError, ValueError):
            last_active_at = 0
        return cls(
            umo=umo,
            group_id=str(data.get("group_id") or "").strip(),
            platform_id=str(data.get("platform_id") or "").strip(),
            display_name=str(data.get("display_name") or "").strip(),
            notes=str(data.get("notes") or "").strip(),
            bound_soul_id=str(data.get("bound_soul_id") or "").strip(),
            # v2.11: missing key (pre-v2.11 profile) means "allowed".
            proactive_enabled=_as_enabled(data.get("proactive_enabled"), True),
            last_active_at=last_active_at,
        )


class UserRelationManager:
    """
    三级用户关系管理器:
    - ★ L3_CORE (3): 管理员 / OnlyYou（由平台 admins_id 自动确定，或 Pages「关系与群聊」页显式设置）
    - ◆ L2_IMPORTANT (2): 重要熟人（Pages 显式设置，或通过良性互动从 L1 自动晋升）
    - ○ L1_NORMAL (1): 普通用户（群友）
    """

    AUTO_PROMOTE_INTERACTION_THRESHOLD = 40
    AUTO_PROMOTE_AFFINITY_THRESHOLD = 30.0
    #: v2.12 affinity curve: one settlement per user per cooldown window.
    AFFINITY_COOLDOWN_SECONDS = 180
    AFFINITY_GAIN_GROUP = 0.4
    AFFINITY_GAIN_DIRECT = 0.6
    AFFINITY_DAILY_CAP = 5.0
    AFFINITY_SLOWDOWN_THRESHOLD = 60.0

    def __init__(
        self,
        db: DatabaseManager,
        platform_bridge: PlatformBridge,
        plugin_config: dict[str, Any],
        portrait_manager: Any = None,
    ):
        self.db = db
        self.platform_bridge = platform_bridge
        self.plugin_config = plugin_config
        # v3.4: optional read-only portrait manager used for cascade cleanup /
        # account-merge inheritance. When absent a lightweight DB-only instance
        # is created lazily so deletion / merge still cascades correctly.
        self.portrait_manager = portrait_manager
        self._portrait_store_fallback: Any = None
        self._cache: dict[str, UserProfile] = {}
        # ---- v2.9 per-Soul relationship rows: (soul_id, global_uid) -> row dict ----
        self._relation_cache: dict[tuple[str, str], dict[str, Any]] = {}
        # ---- v2.8 group profiles (plugin_settings["group_profiles"]) ----
        self._groups_cache: Optional[dict[str, GroupProfile]] = None
        self._group_persist_ts: dict[str, float] = {}
        # ---- v2.12 affinity settlement bookkeeping (in-memory, per process) ----
        self._last_affinity_ts: dict[tuple[str, str], float] = {}
        self._daily_affinity: dict[tuple[str, str, str], float] = {}

    @property
    def cfg(self) -> dict[str, Any]:
        return self.plugin_config.get("relationship_config", {}) or {}

    # ------------------------------------------------------------------
    # v3.4: portrait cascade helpers
    # ------------------------------------------------------------------
    def set_portrait_manager(self, portrait_manager: Any) -> None:
        """Attach the shared :class:`PortraitManager` (called by the plugin)."""
        self.portrait_manager = portrait_manager

    def _portrait_store(self) -> Any:
        if self.portrait_manager is not None:
            return self.portrait_manager
        if self._portrait_store_fallback is None:
            try:
                from .portrait_manager import PortraitManager

                self._portrait_store_fallback = PortraitManager(
                    self.db, None, self.plugin_config
                )
            except Exception as exc:  # noqa: BLE001 - cascade is best-effort
                logger.debug(f"[OnlyYou] portrait store fallback unavailable: {exc}")
                return None
        return self._portrait_store_fallback

    async def _cascade_delete_portraits(
        self, target_type: str, target_id: str, soul_id: str = ""
    ) -> None:
        """Delete portrait rows for a removed user / group (never raises)."""
        tid = str(target_id or "").strip()
        if not tid:
            return
        store = self._portrait_store()
        handler = None
        if store is not None:
            handler = getattr(
                store, "delete_user" if target_type == "user" else "delete_group", None
            )
        if callable(handler):
            try:
                await handler(str(soul_id or ""), tid)
                return
            except Exception as exc:  # noqa: BLE001 - fall through to direct SQL
                logger.warning(f"[OnlyYou] cascade delete portrait failed: {exc}")
        try:
            if soul_id:
                await self.db.execute(
                    "DELETE FROM portraits WHERE soul_id = ? AND target_type = ? AND target_id = ?",
                    (str(soul_id), str(target_type), tid),
                )
            else:
                await self.db.execute(
                    "DELETE FROM portraits WHERE target_type = ? AND target_id = ?",
                    (str(target_type), tid),
                )
        except Exception as exc:  # noqa: BLE001 - older DBs may lack portraits
            logger.debug(f"[OnlyYou] cascade delete portrait SQL failed: {exc}")

    # ------------------------------------------------------------------
    # v2.12: slower, effective-reply-only affinity curve
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # v2.13: Pages「设置」驱动的参数
    # ------------------------------------------------------------------
    def _cfg_int(self, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self.cfg.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def _cfg_float(self, key: str, default: float, low: float, high: float) -> float:
        try:
            value = float(self.cfg.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    @property
    def affinity_gain_group(self) -> float:
        return self._cfg_float("affinity_gain_group", self.AFFINITY_GAIN_GROUP, 0.0, 100.0)

    @property
    def affinity_gain_direct(self) -> float:
        return self._cfg_float("affinity_gain_direct", self.AFFINITY_GAIN_DIRECT, 0.0, 100.0)

    @property
    def affinity_slowdown_threshold(self) -> float:
        return self._cfg_float(
            "affinity_slowdown_threshold", self.AFFINITY_SLOWDOWN_THRESHOLD, 0.0, 100.0
        )

    @property
    def group_note_max_chars(self) -> int:
        return self._cfg_int("group_note_max_chars", 500, 50, 10000)

    @property
    def user_max_aliases(self) -> int:
        return self._cfg_int("user_max_aliases", MAX_ALIASES, 1, 200)

    @property
    def auto_promote_min_interactions(self) -> int:
        """L1 -> L2 minimum effective interactions (default 40)."""
        try:
            return max(
                1,
                int(
                    self.cfg.get(
                        "auto_promote_l2_min_interactions",
                        self.AUTO_PROMOTE_INTERACTION_THRESHOLD,
                    )
                ),
            )
        except (TypeError, ValueError):
            return self.AUTO_PROMOTE_INTERACTION_THRESHOLD

    @property
    def auto_promote_min_affinity(self) -> float:
        """L1 -> L2 minimum affinity (default 30.0)."""
        try:
            return max(
                0.0,
                float(
                    self.cfg.get(
                        "auto_promote_l2_min_affinity",
                        self.AUTO_PROMOTE_AFFINITY_THRESHOLD,
                    )
                ),
            )
        except (TypeError, ValueError):
            return self.AUTO_PROMOTE_AFFINITY_THRESHOLD

    @property
    def affinity_cooldown_seconds(self) -> float:
        """Per-user settlement cooldown (default 180s; 0 disables it)."""
        try:
            return max(
                0.0,
                float(self.cfg.get("affinity_cooldown_seconds", self.AFFINITY_COOLDOWN_SECONDS)),
            )
        except (TypeError, ValueError):
            return float(self.AFFINITY_COOLDOWN_SECONDS)

    @property
    def affinity_daily_cap(self) -> float:
        """Per-user daily affinity gain cap (default +5.0; 0 disables it)."""
        try:
            return max(
                0.0,
                float(self.cfg.get("affinity_daily_cap", self.AFFINITY_DAILY_CAP)),
            )
        except (TypeError, ValueError):
            return float(self.AFFINITY_DAILY_CAP)

    def _should_auto_promote(self, profile: UserProfile) -> bool:
        """L1 -> L2 requires **both** thresholds (AND, never OR) — v2.12."""
        if profile is None or profile.tier != UserTier.L1_NORMAL:
            return False
        if not bool(self.cfg.get("enable_auto_promotion_l2", True)):
            return False
        try:
            interactions = int(profile.interaction_count)
            affinity = float(profile.affinity)
        except (TypeError, ValueError):
            return False
        return (
            interactions >= self.auto_promote_min_interactions
            and affinity >= self.auto_promote_min_affinity
        )

    async def record_effective_interaction(
        self,
        soul_id: Optional[str],
        user: Optional[UserProfile],
        is_direct_mention: bool = False,
        is_private: bool = False,
        now: Optional[float] = None,
        gain_override: Optional[float] = None,
    ) -> Optional[UserProfile]:
        """Settle affinity **only for a turn the bot really answered** (v2.12).

        Called from ``on_llm_response_hook`` after a reply was generated. Rules:

        * per-user cooldown (default 180s): burst messages count once;
        * small gains (``+0.4`` group / ``+0.6`` direct / private), halved above
          ``AFFINITY_SLOWDOWN_THRESHOLD`` (60);
        * hard daily cap (``+5.0``) so one afternoon of spam cannot max affinity;
        * L1 -> L2 promotion requires interactions **AND** affinity thresholds.

        ``gain_override`` (v2.15) lets a non-chat effective interaction (a Qzone
        comment reply / friend-feed comment) settle a smaller, fixed gain while
        still obeying the same cooldown and daily cap.
        """
        if user is None:
            return None
        uid = str(getattr(user, "global_uid", "") or "").strip()
        if not uid:
            return None
        soul = self._soul_key(soul_id)
        now_ts = float(now if now is not None else time.time())
        key = (soul, uid)

        cooldown = self.affinity_cooldown_seconds
        last_settled = float(self._last_affinity_ts.get(key, 0.0) or 0.0)
        if cooldown > 0 and last_settled and (now_ts - last_settled) < cooldown:
            return user

        day = time.strftime("%Y-%m-%d", time.localtime(now_ts))
        daily_key = (soul, uid, day)
        used_today = float(self._daily_affinity.get(daily_key, 0.0) or 0.0)
        cap = self.affinity_daily_cap
        if cap > 0 and used_today >= cap:
            return user

        gain = (
            self.affinity_gain_direct
            if (is_direct_mention or is_private)
            else self.affinity_gain_group
        )
        if gain_override is not None:
            try:
                gain = float(gain_override)
            except (TypeError, ValueError):
                pass
        try:
            current_affinity = float(user.affinity)
        except (TypeError, ValueError):
            current_affinity = 0.0
        if current_affinity >= self.affinity_slowdown_threshold:
            gain *= 0.5
        if cap > 0:
            gain = min(gain, max(0.0, cap - used_today))
        if gain <= 0:
            return user

        user.interaction_count = int(user.interaction_count or 0) + 1
        user.affinity = min(100.0, current_affinity + gain)
        self._last_affinity_ts[key] = now_ts
        self._daily_affinity[daily_key] = used_today + gain
        self._prune_daily_affinity(day)
        if self._should_auto_promote(user):
            user.tier = UserTier.L2_IMPORTANT
        await self.save_user(user)
        return user

    def _prune_daily_affinity(self, today: str) -> None:
        """Drop yesterday's counters once the map grows (bounded memory)."""
        if len(self._daily_affinity) <= 512:
            return
        for key in list(self._daily_affinity.keys()):
            if key[2] != today:
                self._daily_affinity.pop(key, None)

    def _get_configured_tier(
        self, sender_id: str, umo: Optional[str] = None, is_event_admin: bool = False
    ) -> Optional[UserTier]:
        """Resolve the auto-determined L3 tier (Pages / SQLite owns the rest).

        v2.8.2: the plugin's general config no longer carries per-user ID lists
        (``core_user_ids`` / ``important_user_ids``); user tiers are managed in the
        Pages「关系与群聊」page (``users`` table) and L3 is auto-determined only by
        the platform admin identity (``admins_id`` / event admin flag).
        """
        sid = str(sender_id).strip()
        if not sid:
            return None
        platform_admins = set(self.platform_bridge.get_platform_admins(umo=umo))
        account = make_platform_account(_platform_id_from_umo(umo), sid)
        if (
            sid in platform_admins
            or (account and account in platform_admins)
            or is_event_admin
        ):
            return UserTier.L3_CORE
        return None

    @staticmethod
    def _event_sender_names(event: Any) -> tuple[str, str, list[str]]:
        """Return ``(stable_name, observed_name, alias_candidates)`` for an event.

        AstrBot's ``get_sender_name()`` resolves to the OneBot ``sender.card`` for
        group messages (a per-group nickname), while ``raw_message.sender.nickname``
        is the account-level nickname shared by every group / private chat. The
        relations page must not flicker as the user talks in different groups, so
        the account nickname is the display-name candidate and the group card is
        only recorded as an alias.
        """
        observed = ""
        if hasattr(event, "get_sender_name"):
            observed = str(event.get_sender_name() or "").strip()

        stable = ""
        card = ""
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        getter = getattr(raw, "get", None)
        sender = getter("sender") if callable(getter) else None
        if isinstance(sender, Mapping):
            stable = str(sender.get("nickname") or "").strip()
            card = str(sender.get("card") or "").strip()
        elif sender is not None:
            stable = str(getattr(sender, "nickname", "") or "").strip()
            card = str(getattr(sender, "card", "") or "").strip()

        if not stable:
            stable = observed
        if not observed:
            observed = stable

        aliases: list[str] = []
        for candidate in (card, observed):
            text = str(candidate or "").strip()
            if text and text != stable and text not in aliases:
                aliases.append(text)
        return stable, observed, aliases

    async def resolve_user(
        self,
        event: Any,
        soul_id: Optional[str] = None,
        bump_interaction: bool = False,
    ) -> UserProfile:
        """Resolve UserProfile from an incoming AstrMessageEvent.

        v2.9: pass ``soul_id`` so tier/affinity/nickname/attitude are read & updated in
        the per-Soul ``user_relations`` row (identity stays global).
        v2.12: **does not bump affinity by default** — mere message arrival is not a
        conversation. ``on_llm_response_hook`` settles a real reply turn through
        :meth:`record_effective_interaction` instead.

        The primary display name is **sticky** for existing identities: incoming
        group cards / nicknames from linked accounts are recorded as aliases and
        never overwrite it. Only an explicit console edit renames the user.
        """
        sender_id = ""
        umo = getattr(event, "unified_msg_origin", None)
        is_admin = False

        if hasattr(event, "get_sender_id"):
            sender_id = str(event.get_sender_id() or "").strip()
        if not sender_id:
            sender_id = str(getattr(event, "sender_id", "") or "anonymous").strip()

        stable_name, _observed_name, alias_names = self._event_sender_names(event)
        # An event without any sender name (offline FakeEvent) keeps the historical
        # uid fallback instead of creating a "群友" identity for everyone.
        display_name = stable_name or sender_id

        if hasattr(event, "is_admin"):
            try:
                is_admin = bool(event.is_admin())
            except Exception:
                is_admin = False

        return await self.get_or_create_user(
            user_id=sender_id,
            display_name=display_name,
            umo=umo,
            is_event_admin=is_admin,
            bump_interaction=bump_interaction,
            platform_id=_platform_id_from_umo(umo),
            soul_id=soul_id,
            alias_names=alias_names,
            update_display_name=False,
        )

    # ------------------------------------------------------------------
    # v2.8.4: canonical platform-account identity helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _pids_from_row(row: dict[str, Any]) -> list[str]:
        try:
            pids = json.loads(row.get("platform_ids_json") or "[]")
        except Exception:
            pids = []
        if not isinstance(pids, list):
            return []
        cleaned: list[str] = []
        for item in pids:
            text = str(item or "").strip()
            if text and text not in cleaned:
                cleaned.append(text)
        return cleaned

    def _profile_from_row(self, row: dict[str, Any]) -> UserProfile:
        raw_tier = int(row.get("tier", 1))
        tier = UserTier(raw_tier) if raw_tier in (1, 2, 3) else UserTier.L1_NORMAL
        global_uid = str(row.get("global_uid") or "").strip()
        # Keep the raw (deduped) list here: legacy bare ids must stay visible in the
        # console and detectable by the migration. ``save_user`` performs the final
        # canonicalization (drops bare ids shadowed by a qualified account).
        pids = _dedupe_keep_order(self._pids_from_row(row))
        if not pids:
            pids = [global_uid]
        try:
            raw_aliases = json.loads(row.get("aliases_json") or "[]")
        except Exception:
            raw_aliases = []
        if not isinstance(raw_aliases, list):
            raw_aliases = []
        nickname = str(row.get("nickname") or "")
        display_name = str(row.get("display_name") or global_uid)
        aliases = _normalize_aliases(
            raw_aliases,
            canonical=nickname or display_name,
            exclude=[global_uid, display_name, nickname],
            max_aliases=self.user_max_aliases,
        )
        return UserProfile(
            global_uid=global_uid,
            display_name=display_name,
            tier=tier,
            interaction_count=int(row.get("interaction_count", 0)),
            affinity=float(row.get("affinity", 0.0)),
            platform_ids=pids,
            nickname=nickname,
            attitude=str(row.get("attitude") or ""),
            proactive_enabled=_as_enabled(row.get("proactive_enabled"), True),
            aliases=aliases,
            tier_locked=_as_enabled(row.get("tier_locked"), False),
        )

    def _remember_alias(self, profile: UserProfile, name: Any) -> bool:
        """Append a previous display name to ``profile.aliases`` (bounded/deduped).

        The old *display name* is exactly what we are about to replace, so it must
        not be filtered out as "the current canonical name"; only the character
        nickname (the stable canonical name) is excluded.
        """
        if profile is None:
            return False
        candidate = _clean_alias(name)
        if not candidate:
            return False
        canonical = str(profile.nickname or "").strip()
        if candidate == profile.global_uid or (canonical and candidate == canonical):
            return False
        if candidate in profile.aliases:
            return False
        profile.aliases = _normalize_aliases(
            list(profile.aliases) + [candidate],
            canonical=canonical,
            exclude=[profile.global_uid],
            max_aliases=self.user_max_aliases,
        )
        return candidate in profile.aliases

    @staticmethod
    def _heal_profile_identity(
        profile: UserProfile, native_uid: str, account: str
    ) -> bool:
        """Upgrade a legacy bare platform id to ``platform:native_uid`` in place.

        Called on every incoming message (the platform is known from the UMO), so
        historical users are repaired lazily without a destructive big-bang rewrite.
        """
        if profile is None or not native_uid or not account:
            return False
        before = list(profile.platform_ids)
        healed: list[str] = []
        for value in before:
            if split_platform_account(value) is None and str(value).strip() == native_uid:
                healed.append(account)
            else:
                healed.append(value)
        if account not in healed:
            healed.append(account)
        normalized = _normalize_platform_ids(healed)
        if normalized and normalized != before:
            profile.platform_ids = normalized
            return True
        return False

    async def _lookup_profile_by_identity(
        self, account: str, bare_uid: str
    ) -> Optional[UserProfile]:
        """Locate an existing profile by canonical account / legacy bare id."""
        for key in (account, bare_uid):
            if not key:
                continue
            cached = self._cache.get(key)
            if cached is None:
                continue
            # Never trust an unrelated cache entry that only shares a bare id.
            if key == bare_uid and (
                cached.global_uid != bare_uid and bare_uid not in cached.platform_ids
            ):
                continue
            # v2.9: return a clone so per-Soul overlays never mutate cached identity.
            return self._clone_identity(cached)

        for key in (account, bare_uid):
            if not key:
                continue
            row = await self.db.fetchone(
                "SELECT * FROM users WHERE global_uid = ?", (key,)
            )
            if row:
                return self._profile_from_row(row)

        if not account and not bare_uid:
            return None
        rows = await self.db.fetchall("SELECT * FROM users")
        account_matches: list[dict[str, Any]] = []
        bare_matches: list[dict[str, Any]] = []
        for row in rows:
            pids = self._pids_from_row(row)
            if account and account in pids:
                account_matches.append(row)
            if bare_uid and bare_uid in pids:
                bare_matches.append(row)
        if account_matches:
            return self._profile_from_row(account_matches[0])
        if len(bare_matches) == 1:
            # Unique legacy owner -> adopt it and upgrade its id to qualified form.
            return self._profile_from_row(bare_matches[0])
        if len(bare_matches) > 1:
            exact = [
                row
                for row in bare_matches
                if str(row.get("global_uid") or "").strip() == bare_uid
            ]
            if len(exact) == 1:
                return self._profile_from_row(exact[0])
            logger.warning(
                "[OnlyYou] Ambiguous legacy user id '%s' (matches %d profiles); "
                "creating a platform-qualified profile instead of auto-merging",
                bare_uid,
                len(bare_matches),
            )
        return None

    # ------------------------------------------------------------------
    # v2.9: per-Soul relationship rows (identity stays in ``users``)
    # ------------------------------------------------------------------
    @staticmethod
    def _soul_key(soul_id: Any) -> str:
        return str(soul_id or "").strip()

    @staticmethod
    def _clone_identity(profile: UserProfile) -> UserProfile:
        """Copy an identity+legacy profile so per-Soul overlays never mutate caches."""
        return UserProfile(
            global_uid=profile.global_uid,
            display_name=profile.display_name,
            tier=profile.tier,
            interaction_count=profile.interaction_count,
            affinity=profile.affinity,
            platform_ids=list(profile.platform_ids),
            nickname=profile.nickname,
            attitude=profile.attitude,
            proactive_enabled=profile.proactive_enabled,
            soul_id="",
            aliases=list(profile.aliases),
            tier_locked=profile.tier_locked,
        )

    @staticmethod
    def _relation_fields(row: Optional[dict[str, Any]]) -> dict[str, Any]:
        if not row:
            return {}
        raw_tier = int(row.get("tier", 1))
        return {
            "tier": UserTier(raw_tier) if raw_tier in (1, 2, 3) else UserTier.L1_NORMAL,
            "interaction_count": int(row.get("interaction_count", 0)),
            "affinity": float(row.get("affinity", 0.0)),
            "nickname": str(row.get("nickname") or ""),
            "attitude": str(row.get("attitude") or ""),
            # v2.11: proactive-message switch (legacy rows without the column default
            # to True, i.e. exactly the pre-v2.11 behavior).
            "proactive_enabled": _as_enabled(row.get("proactive_enabled"), True),
            # v3.4: explicit manual tier lock (auto-admin L3 no longer overrides it).
            "tier_locked": _as_enabled(row.get("tier_locked"), False),
        }

    def _apply_relation(
        self, profile: UserProfile, soul_id: str, row: Optional[dict[str, Any]]
    ) -> UserProfile:
        profile.soul_id = soul_id
        for key, value in self._relation_fields(row).items():
            setattr(profile, key, value)
        return profile

    def purge_soul_cache(self, soul_id: str) -> None:
        """Drop cached relation rows for a deleted Soul (called by SoulManager)."""
        soul = self._soul_key(soul_id)
        if not soul:
            return
        for key in [item for item in self._relation_cache if item[0] == soul]:
            self._relation_cache.pop(key, None)

    async def _load_relation(
        self, soul_id: str, global_uid: str
    ) -> Optional[dict[str, Any]]:
        """Read one ``(soul_id, global_uid)`` relation row (cache first)."""
        soul = self._soul_key(soul_id)
        uid = str(global_uid or "").strip()
        if not soul or not uid:
            return None
        cache_key = (soul, uid)
        cached = self._relation_cache.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)
        row = await self.db.fetchone(
            "SELECT * FROM user_relations WHERE soul_id = ? AND global_uid = ?",
            (soul, uid),
        )
        if row:
            self._relation_cache[cache_key] = dict(row)
            return dict(row)
        return None

    async def _ensure_relation_row(
        self, soul_id: str, profile: UserProfile
    ) -> dict[str, Any]:
        """Load a Soul relation row, seeding the portable fields once.

        ``users.nickname`` / ``users.attitude`` are the pre-v2.9 **global** columns
        of a single-character install. They remain the read/write fallback for
        callers without ``soul_id``, but they must never be copied into a brand-new
        Soul's relation row: that nickname / attitude was written for a *different*
        role, so seeding it makes every new role inherit the old role's pet name and
        tone ("旧昵称串味"). Only portable relationship state — tier, interaction
        count, affinity and the proactive-message consent — is seeded; the two
        character-specific text fields start empty and are only filled by explicit
        edits for that Soul (legacy rows are imported by ``migrate_user_relations``).
        """
        soul = self._soul_key(soul_id)
        uid = str(profile.global_uid or "").strip()
        existing = await self._load_relation(soul, uid)
        if existing is not None:
            return existing
        now = int(time.time())
        seed = {
            "soul_id": soul,
            "global_uid": uid,
            "tier": int(profile.tier.value),
            "interaction_count": int(profile.interaction_count),
            "affinity": float(profile.affinity),
            # Character-specific: never inherit the legacy global columns here.
            "nickname": "",
            "attitude": "",
            "proactive_enabled": 1 if profile.proactive_enabled else 0,
            "tier_locked": 0,
            "updated_at": now,
        }
        try:
            await self.db.execute(
                """
                INSERT OR IGNORE INTO user_relations (
                    soul_id, global_uid, tier, interaction_count, affinity,
                    nickname, attitude, proactive_enabled, tier_locked, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    soul,
                    uid,
                    seed["tier"],
                    seed["interaction_count"],
                    seed["affinity"],
                    seed["nickname"],
                    seed["attitude"],
                    seed["proactive_enabled"],
                    seed["tier_locked"],
                    now,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - degrade to in-memory defaults
            logger.warning(f"[OnlyYou] seed user_relations failed: {exc}")
        row = await self.db.fetchone(
            "SELECT * FROM user_relations WHERE soul_id = ? AND global_uid = ?",
            (soul, uid),
        )
        final = dict(row) if row else seed
        self._relation_cache[(soul, uid)] = final
        return dict(final)

    async def _upsert_relation(self, profile: UserProfile) -> None:
        soul = self._soul_key(profile.soul_id)
        uid = str(profile.global_uid or "").strip()
        if not soul or not uid:
            return
        now = int(time.time())
        payload = (
            int(profile.tier.value),
            int(profile.interaction_count),
            float(profile.affinity),
            profile.nickname or "",
            profile.attitude or "",
            1 if profile.proactive_enabled else 0,
            1 if profile.tier_locked else 0,
            now,
        )
        await self.db.execute(
            """
            INSERT INTO user_relations (
                soul_id, global_uid, tier, interaction_count, affinity,
                nickname, attitude, proactive_enabled, tier_locked, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(soul_id, global_uid) DO UPDATE SET
                tier = excluded.tier,
                interaction_count = excluded.interaction_count,
                affinity = excluded.affinity,
                nickname = excluded.nickname,
                attitude = excluded.attitude,
                proactive_enabled = excluded.proactive_enabled,
                tier_locked = excluded.tier_locked,
                updated_at = excluded.updated_at
            """,
            (soul, uid) + payload,
        )
        self._relation_cache[(soul, uid)] = {
            "soul_id": soul,
            "global_uid": uid,
            "tier": int(profile.tier.value),
            "interaction_count": int(profile.interaction_count),
            "affinity": float(profile.affinity),
            "nickname": profile.nickname or "",
            "attitude": profile.attitude or "",
            "proactive_enabled": 1 if profile.proactive_enabled else 0,
            "tier_locked": 1 if profile.tier_locked else 0,
            "updated_at": now,
        }

    async def get_or_create_user(
        self,
        user_id: str,
        display_name: str = "",
        umo: Optional[str] = None,
        is_event_admin: bool = False,
        bump_interaction: bool = False,
        platform_id: Optional[str] = None,
        soul_id: Optional[str] = None,
        *,
        alias_names: Optional[list[Any]] = None,
        update_display_name: bool = True,
    ) -> UserProfile:
        """Get or create a UserProfile by platform identity (identity + per-Soul relation).

        v2.8.4: identity is the canonical ``platform_id:native_uid`` account.
        v2.9: when ``soul_id`` is given, the relationship fields come from the
        ``user_relations(soul_id, global_uid)`` row. A missing row is seeded with
        the portable legacy state only (tier / affinity / interactions / proactive
        consent) — the legacy global ``nickname`` / ``attitude`` belong to another
        role and are never inherited. Without ``soul_id`` the legacy ``users``
        columns are used (backward compatibility).

        ``update_display_name=False`` keeps an existing identity's display name
        stable and only records the observed name(s) as aliases; ``resolve_user``
        uses it so per-group cards / linked-account nicknames cannot make the
        relations page flicker. Explicit callers (console rename / merge) keep
        the historical rename behavior (default ``True``).
        """
        uid = str(user_id).strip() or "anonymous"
        name = (display_name or uid).strip()
        pid = str(platform_id or "").strip() or _platform_id_from_umo(umo)
        account = make_platform_account(pid, uid) if pid else ""
        soul = self._soul_key(soul_id)
        cfg_tier = self._get_configured_tier(uid, umo=umo, is_event_admin=is_event_admin)

        profile = await self._lookup_profile_by_identity(account, uid)
        if profile is not None:
            self._heal_profile_identity(profile, uid, account)
        else:
            new_uid = account or uid
            profile = UserProfile(
                global_uid=new_uid,
                display_name=name,
                tier=UserTier.L1_NORMAL,
                interaction_count=0,
                affinity=0.0,
                platform_ids=[new_uid],
                nickname="",
                attitude="",
            )

        requested_name = (display_name or "").strip()
        if requested_name and requested_name != profile.global_uid:
            current_name = (profile.display_name or "").strip()
            if not current_name or current_name == profile.global_uid:
                # Placeholder profile (created programmatically without a name).
                profile.display_name = requested_name
            elif requested_name != current_name:
                if update_display_name:
                    # v2.12 explicit/manual rename: keep the previous name as an
                    # alias so the same person is never split into two subjects.
                    self._remember_alias(profile, current_name)
                    profile.display_name = requested_name
                else:
                    # Message-driven resolution: the primary display name is
                    # sticky; group cards / linked-account nicknames are aliases.
                    self._remember_alias(profile, requested_name)
        for alias_name in alias_names or []:
            candidate = str(alias_name or "").strip()
            if candidate and candidate != profile.display_name:
                self._remember_alias(profile, candidate)

        if soul:
            await self._ensure_relation_row(soul, profile)
            relation = await self._load_relation(soul, profile.global_uid)
            self._apply_relation(profile, soul, relation)
        else:
            profile.soul_id = ""

        if (
            cfg_tier is not None
            and not profile.tier_locked
            and cfg_tier.value > profile.tier.value
        ):
            profile.tier = cfg_tier

        if bump_interaction:
            # Legacy path (kept for pre-v2.12 callers / tests): a fixed +1.5 gain
            # with the **AND** promotion gate. Production settles affinity through
            # ``record_effective_interaction`` on real replies only.
            profile.interaction_count += 1
            profile.affinity = min(100.0, float(profile.affinity) + 1.5)
            if self._should_auto_promote(profile):
                profile.tier = UserTier.L2_IMPORTANT

        await self.save_user(profile)
        return profile

    async def get_user(
        self, global_uid: str, soul_id: Optional[str] = None
    ) -> Optional[UserProfile]:
        """Return one user's identity (+ optional per-Soul relation), or ``None``."""
        uid = str(global_uid or "").strip()
        if not uid:
            return None
        profile = await self._lookup_profile_by_identity(uid, uid)
        if profile is None:
            return None
        soul = self._soul_key(soul_id)
        if soul:
            relation = await self._load_relation(soul, profile.global_uid)
            if relation is None:
                return None
            self._apply_relation(profile, soul, relation)
        else:
            profile.soul_id = ""
        return profile

    async def normalize_user_identity(
        self, user_id: str, platform_id: str = ""
    ) -> UserProfile:
        """One-click repair of legacy bare platform ids (Pages「补全平台」).

        ``platform_id`` is the platform to use when the legacy entry has no prefix.
        """
        target = str(user_id or "").strip()
        if not target:
            raise ValueError("用户 ID 不能为空")
        pid_hint = str(platform_id or "").strip()
        profile = await self._lookup_profile_by_identity(target, target)
        if profile is None:
            profile = await self.get_or_create_user(target)
        repaired: list[str] = []
        for value in list(profile.platform_ids):
            parsed = split_platform_account(value)
            if parsed is not None:
                repaired.append(value)
                continue
            if not pid_hint:
                repaired.append(value)
                continue
            account = make_platform_account(pid_hint, value)
            repaired.append(account or value)
        if not pid_hint:
            # No explicit platform: infer from any single known platform evidence.
            evidence = await self._collect_platform_evidence()
            inferred: list[str] = []
            for value in list(profile.platform_ids):
                parsed = split_platform_account(value)
                if parsed is not None:
                    inferred.append(value)
                    continue
                candidates = evidence.get(value, set())
                if len(candidates) == 1:
                    account = make_platform_account(next(iter(candidates)), value)
                    inferred.append(account or value)
                else:
                    inferred.append(value)
            repaired = inferred
        normalized = _normalize_platform_ids(repaired)
        if normalized:
            profile.platform_ids = normalized
        await self.save_user(profile)
        return profile

    # ------------------------------------------------------------------
    # v2.8.4: legacy bare platform id migration (evidence based, non-destructive)
    # ------------------------------------------------------------------
    async def _collect_platform_evidence(self) -> dict[str, set[str]]:
        """Infer ``{native_uid: {platform_id}}`` from persisted UMO evidence.

        Sources: legacy ``umo_soul_bindings`` rows and the persisted runtime-state
        ``known_l3_umos`` UMOs — only **private-chat** UMOs whose session id is the
        user's native id can prove a platform. Group UMOs are ignored (their session
        id is a group id, never a user id).
        """
        evidence: dict[str, set[str]] = {}

        def _add_umo(umo: Any) -> None:
            text = str(umo or "").strip()
            parts = text.split(":")
            if len(parts) < 3:
                return
            platform_id = parts[0].strip()
            msg_type = parts[1].strip().lower()
            session_id = parts[2].strip()
            if not platform_id or not session_id:
                return
            is_private = ("friend" in msg_type) or ("private" in msg_type)
            if not is_private:
                return
            evidence.setdefault(session_id, set()).add(platform_id)

        try:
            rows = await self.db.fetchall(
                "SELECT umo FROM umo_soul_bindings WHERE umo IS NOT NULL"
            )
            for row in rows:
                _add_umo(row.get("umo"))
        except Exception as exc:  # noqa: BLE001 - migration must not crash startup
            logger.debug(f"[OnlyYou] read umo bindings for identity migration failed: {exc}")
        try:
            snapshot = await self.db.get_setting("runtime_state_v1", {}) or {}
            known = (
                snapshot.get("known_l3_umos")
                if isinstance(snapshot, dict)
                else None
            )
            if isinstance(known, dict):
                for umo in known.values():
                    _add_umo(umo)
            elif isinstance(known, list):
                for umo in known:
                    _add_umo(umo)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] read runtime_state for identity migration failed: {exc}")
        return evidence

    async def migrate_legacy_memory_user_ids(self) -> dict[str, int]:
        """Fold legacy bare / aliased ``memories.user_id`` values into the identity.

        Old versions could store a bare platform uid (``"42"``) or a previous
        display name instead of the canonical ``global_uid``. Those rows become
        invisible to ``retrieve_*`` once identity normalisation lands, so this
        one-shot migration re-points **unambiguous** matches to the owner
        ``global_uid``; ambiguous bare ids (two users share the native uid) are
        left untouched for manual repair. Idempotent via
        ``plugin_settings["legacy_memory_user_ids_migrated_v1"]``.
        """
        stats = {"updated": 0, "ambiguous": 0}
        try:
            already = bool(await self.db.get_setting(LEGACY_MEMORY_USER_IDS_KEY, False))
        except Exception:
            already = False
        if already:
            return stats

        try:
            rows = await self.db.fetchall(
                "SELECT global_uid, platform_ids_json, aliases_json FROM users"
            )
        except Exception as exc:  # noqa: BLE001 - migration must never block startup
            logger.warning(f"[OnlyYou] legacy memory user-id migration read users failed: {exc}")
            return stats

        # bare key (native uid / alias) -> set of owning global_uid values
        candidates: dict[str, set[str]] = {}
        for row in rows:
            owner = str(row.get("global_uid") or "").strip()
            if not owner:
                continue
            keys: set[str] = set()
            try:
                platform_ids = json.loads(row.get("platform_ids_json") or "[]")
            except Exception:
                platform_ids = []
            for value in platform_ids if isinstance(platform_ids, list) else []:
                parsed = split_platform_account(value)
                if parsed is not None:
                    keys.add(parsed[1].strip())
            try:
                aliases = json.loads(row.get("aliases_json") or "[]")
            except Exception:
                aliases = []
            for value in aliases if isinstance(aliases, list) else []:
                cleaned = _clean_alias(value)
                if cleaned:
                    keys.add(cleaned)
            for key in keys:
                if key and key != owner:
                    candidates.setdefault(key, set()).add(owner)

        for bare, owners in candidates.items():
            if len(owners) != 1:
                stats["ambiguous"] += 1
                continue
            owner = next(iter(owners))
            try:
                pending = await self.db.fetchall(
                    "SELECT id FROM memories WHERE user_id = ?", (bare,)
                )
            except Exception:  # noqa: BLE001 - best effort
                continue
            if not pending:
                continue
            try:
                await self.db.execute(
                    "UPDATE memories SET user_id = ? WHERE user_id = ?", (owner, bare)
                )
                stats["updated"] += len(pending)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] legacy memory user-id migrate {bare} failed: {exc}")

        try:
            await self.db.set_setting(LEGACY_MEMORY_USER_IDS_KEY, True)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] persist memory user-id migration flag failed: {exc}")
        if stats["updated"] or stats["ambiguous"]:
            logger.info("[OnlyYou] Legacy memory user-id migration: %s", stats)
        return stats

    async def migrate_legacy_user_identities(self) -> dict[str, int]:
        """Upgrade legacy bare ``platform_ids`` to ``platform_id:native_uid`` form.

        Only entries with **unambiguous** evidence (exactly one private-chat
        platform) are rewritten; ambiguous / unknown ones are kept for manual
        completion in the Pages console (never guessed destructively).
        Idempotent via ``plugin_settings["legacy_user_identity_migrated_v1"]``.
        """
        stats = {"users_updated": 0, "accounts_converted": 0, "ambiguous": 0}
        try:
            already = bool(
                await self.db.get_setting(LEGACY_USER_IDENTITY_MIGRATED_KEY, False)
            )
        except Exception:
            already = False
        if already:
            return stats

        evidence = await self._collect_platform_evidence()
        try:
            rows = await self.db.fetchall("SELECT * FROM users")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] identity migration read users failed: {exc}")
            return stats

        for row in rows:
            profile = self._profile_from_row(row)
            rewritten: list[str] = []
            changed = False
            for value in list(profile.platform_ids):
                parsed = split_platform_account(value)
                if parsed is not None:
                    rewritten.append(value)
                    continue
                candidates = evidence.get(value, set())
                if len(candidates) == 1:
                    account = make_platform_account(next(iter(candidates)), value)
                    if account:
                        rewritten.append(account)
                        stats["accounts_converted"] += 1
                        changed = True
                        continue
                stats["ambiguous"] += 1
                rewritten.append(value)
            if not changed:
                continue
            normalized = _normalize_platform_ids(rewritten)
            if not normalized:
                continue
            profile.platform_ids = normalized
            await self.save_user(profile)
            stats["users_updated"] += 1
        try:
            await self.db.set_setting(LEGACY_USER_IDENTITY_MIGRATED_KEY, True)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] persist identity migration flag failed: {exc}")
        if stats["accounts_converted"] or stats["ambiguous"]:
            logger.info(
                "[OnlyYou] Legacy user identity migration: %s",
                stats,
            )
        return stats

    async def set_user_tier(
        self,
        user_id: str,
        new_tier: UserTier,
        display_name: str = "",
        soul_id: Optional[str] = None,
    ) -> UserProfile:
        """Manually set a user's relationship tier (e.g. via `/onlyyou tier`).

        v2.9: with ``soul_id`` only that Soul's relation row is changed.
        """
        profile = await self.get_or_create_user(
            user_id=user_id, display_name=display_name, soul_id=soul_id
        )
        profile.tier = new_tier
        # v3.4: an explicit manual tier edit locks the tier against auto-admin L3.
        profile.tier_locked = True
        await self.save_user(profile)
        return profile

    async def _upsert_identity(self, profile: UserProfile) -> None:
        """Write only the global identity columns (legacy relation columns untouched)."""
        await self.db.execute(
            """
            INSERT INTO users (
                global_uid, display_name, nickname, tier, interaction_count,
                affinity, platform_ids_json, attitude, aliases_json, updated_at
            )
            VALUES (?, ?, '', 1, 0, 0.0, ?, '', ?, ?)
            ON CONFLICT(global_uid) DO UPDATE SET
                display_name = excluded.display_name,
                platform_ids_json = excluded.platform_ids_json,
                aliases_json = excluded.aliases_json,
                updated_at = excluded.updated_at
            """,
            (
                profile.global_uid,
                profile.display_name,
                json.dumps(profile.platform_ids, ensure_ascii=False),
                json.dumps(
                    _normalize_aliases(
                        profile.aliases,
                        canonical=profile.canonical_name,
                        max_aliases=self.user_max_aliases,
                    ),
                    ensure_ascii=False,
                ),
                int(time.time()),
            ),
        )

    def _drop_identity_cache(self, global_uid: str) -> None:
        uid = str(global_uid or "").strip()
        if not uid:
            return
        self._cache.pop(uid, None)
        for key, value in list(self._cache.items()):
            if value is not None and value.global_uid == uid:
                self._cache.pop(key, None)

    async def save_user(self, profile: UserProfile) -> None:
        """Persist UserProfile (identity globally; relation per Soul when scoped).

        v2.8.4: platform ids are normalized to ``platform:native_uid`` (bare legacy
        ids shadowed by a qualified account are dropped) and the cache never lets a
        shared bare id silently overwrite another profile.
        v2.9: ``profile.soul_id`` -> write ``user_relations``; identity columns are
        updated globally. Without ``soul_id`` the legacy users columns are used.
        """
        normalized = _normalize_platform_ids(profile.platform_ids)
        if normalized:
            profile.platform_ids = normalized
        elif profile.global_uid:
            profile.platform_ids = [profile.global_uid]
        soul = self._soul_key(profile.soul_id)

        if soul:
            await self._upsert_identity(profile)
            await self._upsert_relation(profile)
            # Legacy cache must not leak this Soul's relation fields.
            self._drop_identity_cache(profile.global_uid)
            return

        self._cache[profile.global_uid] = profile
        for pid in profile.platform_ids:
            existing = self._cache.get(pid)
            if (
                existing is not None
                and existing is not profile
                and existing.global_uid != profile.global_uid
                and not _is_qualified_account(pid)
            ):
                logger.warning(
                    "[OnlyYou] legacy platform id '%s' already cached for user %s; "
                    "skip cache overwrite for user %s",
                    pid,
                    existing.global_uid,
                    profile.global_uid,
                )
                continue
            self._cache[pid] = profile
        await self.db.execute(
            """
            INSERT INTO users (
                global_uid, display_name, nickname, tier, interaction_count, affinity,
                platform_ids_json, attitude, proactive_enabled, aliases_json, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(global_uid) DO UPDATE SET
                display_name = excluded.display_name,
                nickname = excluded.nickname,
                tier = excluded.tier,
                interaction_count = excluded.interaction_count,
                affinity = excluded.affinity,
                platform_ids_json = excluded.platform_ids_json,
                attitude = excluded.attitude,
                proactive_enabled = excluded.proactive_enabled,
                aliases_json = excluded.aliases_json,
                updated_at = excluded.updated_at
            """,
            (
                profile.global_uid,
                profile.display_name,
                profile.nickname,
                int(profile.tier.value),
                profile.interaction_count,
                profile.affinity,
                json.dumps(profile.platform_ids, ensure_ascii=False),
                profile.attitude,
                1 if profile.proactive_enabled else 0,
                json.dumps(
                    _normalize_aliases(
                        profile.aliases,
                        canonical=profile.canonical_name,
                        max_aliases=self.user_max_aliases,
                    ),
                    ensure_ascii=False,
                ),
                int(time.time()),
            ),
        )

    async def list_users(
        self, tier_filter: Optional[int] = None, soul_id: Optional[str] = None
    ) -> list[UserProfile]:
        """List known users.

        ``soul_id`` scoped: only users with a relation row for that Soul, ordered by
        that Soul's tier/affinity/interactions. ``soul_id=None`` keeps the legacy
        global list from the ``users`` columns (backward compatibility).
        """
        soul = self._soul_key(soul_id)
        users: list[UserProfile] = []
        if soul:
            clauses = ["r.soul_id = ?"]
            params: list[Any] = [soul]
            if tier_filter in (1, 2, 3):
                clauses.append("r.tier = ?")
                params.append(int(tier_filter))
            rows = await self.db.fetchall(
                f"""
                SELECT u.global_uid AS identity_uid,
                       u.display_name AS display_name,
                       u.platform_ids_json AS platform_ids_json,
                       u.aliases_json AS aliases_json,
                       r.tier AS rel_tier,
                       r.interaction_count AS rel_interaction_count,
                       r.affinity AS rel_affinity,
                       r.nickname AS rel_nickname,
                       r.attitude AS rel_attitude,
                       r.proactive_enabled AS rel_proactive_enabled,
                       r.tier_locked AS rel_tier_locked,
                       r.updated_at AS rel_updated_at
                FROM user_relations r
                JOIN users u ON u.global_uid = r.global_uid
                WHERE {' AND '.join(clauses)}
                ORDER BY r.tier DESC, r.affinity DESC, r.interaction_count DESC
                """,
                tuple(params),
            )
            for row in rows:
                try:
                    profile = self._profile_from_row(
                        {
                            "global_uid": row.get("identity_uid"),
                            "display_name": row.get("display_name"),
                            "platform_ids_json": row.get("platform_ids_json"),
                            "aliases_json": row.get("aliases_json"),
                        }
                    )
                    relation = {
                        "tier": row.get("rel_tier", 1),
                        "interaction_count": row.get("rel_interaction_count", 0),
                        "affinity": row.get("rel_affinity", 0.0),
                        "nickname": row.get("rel_nickname", ""),
                        "attitude": row.get("rel_attitude", ""),
                        "proactive_enabled": row.get("rel_proactive_enabled", 1),
                        "tier_locked": row.get("rel_tier_locked", 0),
                    }
                    self._apply_relation(profile, soul, relation)
                    relation["soul_id"] = soul
                    relation["global_uid"] = profile.global_uid
                    relation["updated_at"] = int(row.get("rel_updated_at") or 0)
                    self._relation_cache[(soul, profile.global_uid)] = relation
                    users.append(profile)
                except Exception as exc:  # noqa: BLE001 - one bad row must not break the list
                    logger.warning(f"[OnlyYou] Failed to parse user relation row: {exc}")
            return users

        if tier_filter in (1, 2, 3):
            rows = await self.db.fetchall(
                "SELECT * FROM users WHERE tier = ? ORDER BY tier DESC, affinity DESC, interaction_count DESC",
                (int(tier_filter),),
            )
        else:
            rows = await self.db.fetchall(
                "SELECT * FROM users ORDER BY tier DESC, affinity DESC, interaction_count DESC"
            )
        for r in rows:
            try:
                u = self._profile_from_row(r)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[OnlyYou] Failed to parse user row: {exc}")
                continue
            self._cache[u.global_uid] = u
            users.append(u)
        return users

    async def update_user_details(
        self,
        global_uid: str,
        display_name: Optional[str] = None,
        nickname: Optional[str] = None,
        tier: Optional[int] = None,
        affinity: Optional[float] = None,
        platform_ids: Optional[list[Any]] = None,
        attitude: Optional[str] = None,
        soul_id: Optional[str] = None,
        proactive_enabled: Optional[bool] = None,
    ) -> UserProfile:
        """Update identity fields globally and relationship fields for one Soul.

        v2.9: with ``soul_id`` the tier/affinity/nickname/attitude are written to that
        Soul's relation row only; ``display_name`` / ``platform_ids`` are global
        identity fields. Without ``soul_id`` the legacy users columns are updated.
        """
        soul = self._soul_key(soul_id)
        previous_accounts: list[str] = []
        if platform_ids is not None:
            try:
                existing_profile = await self.get_user(global_uid, soul_id=soul or None)
            except Exception:  # noqa: BLE001 - identity merge is best effort
                existing_profile = None
            if existing_profile is not None:
                previous_accounts = list(existing_profile.platform_ids) + list(
                    existing_profile.aliases
                )
        profile = await self.get_or_create_user(
            user_id=global_uid,
            display_name=display_name or "",
            soul_id=soul or None,
        )
        if display_name is not None and display_name.strip():
            new_name = display_name.strip()
            if (
                profile.display_name
                and new_name != profile.display_name
                and profile.display_name != profile.global_uid
            ):
                self._remember_alias(profile, profile.display_name)
            profile.display_name = new_name
        if nickname is not None:
            profile.nickname = nickname.strip()
        if attitude is not None:
            # v2.6: per-user custom attitude, hard-capped at 300 chars.
            profile.attitude = attitude.strip()[:300]
        if proactive_enabled is not None:
            # v2.11: per-Soul proactive-message switch (passive replies unaffected).
            profile.proactive_enabled = bool(proactive_enabled)
        if tier in (1, 2, 3):
            new_tier = UserTier(int(tier))
            if new_tier != profile.tier:
                # v3.4: a manual Page edit changes the tier explicitly -> lock it
                # so the platform-admin auto-L3 rule never overrides it back.
                profile.tier = new_tier
                profile.tier_locked = True
        if affinity is not None:
            profile.affinity = max(0.0, min(100.0, float(affinity)))
        if platform_ids is not None:
            cleaned = _normalize_platform_ids(platform_ids)
            if not cleaned:
                raise ValueError(
                    "至少保留一个平台账号（格式 platform_id:native_uid，例如 qq bot:123456）"
                )
            profile.platform_ids = cleaned
        await self.save_user(profile)
        if previous_accounts:
            # v2.12: binding extra platform accounts folds orphaned memories of those
            # accounts into the primary identity (contract §3.1).
            await self._reconcile_user_memories(profile, previous_accounts)
        return profile

    async def _reconcile_user_memories(
        self, profile: UserProfile, extra_keys: Any = None
    ) -> dict[str, int]:
        """Re-point memories owned by aliases / platform accounts to ``global_uid``."""
        stats = {"memories": 0}
        if profile is None:
            return stats
        primary = str(profile.global_uid or "").strip()
        if not primary:
            return stats
        keys: set[str] = set()
        for value in list(extra_keys or []) + list(profile.platform_ids or []) + list(
            profile.aliases or []
        ):
            text = str(value or "").strip()
            if text and text != primary:
                keys.add(text)
        for key in keys:
            try:
                rows = await self.db.fetchall(
                    "SELECT id FROM memories WHERE user_id = ?", (key,)
                )
            except Exception:  # noqa: BLE001 - memory reconcile is best effort
                continue
            if not rows:
                continue
            try:
                await self.db.execute(
                    "UPDATE memories SET user_id = ? WHERE user_id = ?",
                    (primary, key),
                )
                stats["memories"] += len(rows)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] reconcile memories for {key} failed: {exc}")
        return stats

    async def merge_users(
        self,
        primary_uid: str,
        secondary_uid: str,
        soul_id: Optional[str] = None,
    ) -> UserProfile:
        """Merge ``secondary_uid`` into ``primary_uid``.

        v2.9: identity is merged globally; relation rows are merged **per Soul** so
        every role keeps its own relationship state. With ``soul_id`` both users must
        already exist in that Soul's relation list (Pages merge dropdown contract);
        otherwise the user only has to exist.
        """
        p_id = (primary_uid or "").strip()
        s_id = (secondary_uid or "").strip()
        if not p_id or not s_id or p_id == s_id:
            raise ValueError("请选择两个不同的用户进行合并")
        soul = self._soul_key(soul_id)

        primary = await self._lookup_profile_by_identity(p_id, p_id)
        secondary = await self._lookup_profile_by_identity(s_id, s_id)
        if primary is None or secondary is None:
            raise ValueError("合并目标必须是当前角色关系列表中的已有用户")
        if soul and (
            await self._load_relation(soul, primary.global_uid) is None
            or await self._load_relation(soul, secondary.global_uid) is None
        ):
            raise ValueError("合并目标必须是当前角色关系列表中的已有用户")

        primary_uid_value = primary.global_uid
        secondary_uid_value = secondary.global_uid
        merged_pids = _normalize_platform_ids(
            list(primary.platform_ids)
            + [p_id, s_id]
            + list(secondary.platform_ids)
        )
        primary.platform_ids = merged_pids
        # v2.12: both sides' previous names become aliases of the merged identity.
        primary.aliases = _normalize_aliases(
            list(primary.aliases)
            + list(secondary.aliases)
            + [secondary.display_name, secondary_uid_value]
            + [p_id, s_id],
            canonical=primary.canonical_name,
            exclude=[primary_uid_value],
            max_aliases=self.user_max_aliases,
        )
        primary.soul_id = ""
        await self._upsert_identity(primary)
        # Legacy columns (pre-v2.9 fallback) keep the historical merge semantics.
        try:
            await self.db.execute(
                """
                UPDATE users SET
                    nickname = ?, tier = ?, interaction_count = ?, affinity = ?,
                    attitude = ?, proactive_enabled = ?
                WHERE global_uid = ?
                """,
                (
                    primary.nickname or secondary.nickname or "",
                    max(int(primary.tier.value), int(secondary.tier.value)),
                    int(primary.interaction_count) + int(secondary.interaction_count),
                    min(
                        100.0,
                        max(float(primary.affinity), float(secondary.affinity))
                        + float(secondary.affinity) * 0.5,
                    ),
                    primary.attitude or secondary.attitude or "",
                    # v2.11: merging accounts must never silently re-enable a
                    # proactive-message opt-out (both sides must allow).
                    1
                    if (primary.proactive_enabled and secondary.proactive_enabled)
                    else 0,
                    primary_uid_value,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - legacy fallback only
            logger.warning(f"[OnlyYou] merge legacy relation columns failed: {exc}")

        # Merge every Soul's relation rows (not only the currently selected one).
        try:
            soul_rows = await self.db.fetchall(
                "SELECT DISTINCT soul_id FROM user_relations WHERE global_uid IN (?, ?)",
                (primary_uid_value, secondary_uid_value),
            )
        except Exception:
            soul_rows = []
        for row in soul_rows:
            row_soul = self._soul_key(row.get("soul_id"))
            if not row_soul:
                continue
            rel_p = await self._load_relation(row_soul, primary_uid_value) or {
                "tier": 1,
                "interaction_count": 0,
                "affinity": 0.0,
                "nickname": "",
                "attitude": "",
                "proactive_enabled": 1,
                "tier_locked": 0,
            }
            rel_s = await self._load_relation(row_soul, secondary_uid_value)
            if rel_s is not None:
                merged = {
                    "tier": max(int(rel_p.get("tier", 1)), int(rel_s.get("tier", 1))),
                    "interaction_count": int(rel_p.get("interaction_count", 0))
                    + int(rel_s.get("interaction_count", 0)),
                    "affinity": min(
                        100.0,
                        max(
                            float(rel_p.get("affinity", 0.0)),
                            float(rel_s.get("affinity", 0.0)),
                        )
                        + float(rel_s.get("affinity", 0.0)) * 0.5,
                    ),
                    "nickname": rel_p.get("nickname") or rel_s.get("nickname") or "",
                    "attitude": rel_p.get("attitude") or rel_s.get("attitude") or "",
                    "proactive_enabled": 1
                    if (
                        _as_enabled(rel_p.get("proactive_enabled"), True)
                        and _as_enabled(rel_s.get("proactive_enabled"), True)
                    )
                    else 0,
                    # v3.4: a manually locked tier stays locked after a merge.
                    "tier_locked": 1
                    if (
                        _as_enabled(rel_p.get("tier_locked"), False)
                        or _as_enabled(rel_s.get("tier_locked"), False)
                    )
                    else 0,
                }
            else:
                merged = dict(rel_p)
            await self.db.execute(
                """
                INSERT INTO user_relations (
                    soul_id, global_uid, tier, interaction_count, affinity,
                    nickname, attitude, proactive_enabled, tier_locked, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(soul_id, global_uid) DO UPDATE SET
                    tier = excluded.tier,
                    interaction_count = excluded.interaction_count,
                    affinity = excluded.affinity,
                    nickname = excluded.nickname,
                    attitude = excluded.attitude,
                    proactive_enabled = excluded.proactive_enabled,
                    tier_locked = excluded.tier_locked,
                    updated_at = excluded.updated_at
                """,
                (
                    row_soul,
                    primary_uid_value,
                    int(merged.get("tier", 1)),
                    int(merged.get("interaction_count", 0)),
                    float(merged.get("affinity", 0.0)),
                    merged.get("nickname") or "",
                    merged.get("attitude") or "",
                    int(merged.get("proactive_enabled", 1)),
                    int(merged.get("tier_locked", 0)),
                    int(time.time()),
                ),
            )
            self._relation_cache[(row_soul, primary_uid_value)] = {
                "soul_id": row_soul,
                "global_uid": primary_uid_value,
                "tier": int(merged.get("tier", 1)),
                "interaction_count": int(merged.get("interaction_count", 0)),
                "affinity": float(merged.get("affinity", 0.0)),
                "nickname": merged.get("nickname") or "",
                "attitude": merged.get("attitude") or "",
                "proactive_enabled": int(merged.get("proactive_enabled", 1)),
                "tier_locked": int(merged.get("tier_locked", 0)),
                "updated_at": int(time.time()),
            }
            await self.db.execute(
                "DELETE FROM user_relations WHERE soul_id = ? AND global_uid = ?",
                (row_soul, secondary_uid_value),
            )
            self._relation_cache.pop((row_soul, secondary_uid_value), None)

        await self.db.execute(
            "UPDATE memories SET user_id = ? WHERE user_id IN (?, ?)",
            (primary_uid_value, secondary_uid_value, s_id),
        )
        # v2.12: fold memories stored under either side's aliases / platform accounts.
        await self._reconcile_user_memories(
            primary,
            list(primary.aliases)
            + list(secondary.aliases)
            + list(primary.platform_ids)
            + list(secondary.platform_ids),
        )
        await self.db.execute(
            "DELETE FROM user_relations WHERE global_uid = ?", (secondary_uid_value,)
        )
        await self.db.execute(
            "DELETE FROM users WHERE global_uid = ?", (secondary_uid_value,)
        )
        self._drop_identity_cache(secondary_uid_value)
        self._drop_identity_cache(primary_uid_value)
        # v3.4: merge read-only user portraits for every Soul (primary wins;
        # otherwise the secondary portrait is inherited, then deleted).
        store = self._portrait_store()
        merge_handler = getattr(store, "on_users_merged", None) if store else None
        if callable(merge_handler):
            try:
                await merge_handler(primary_uid_value, secondary_uid_value)
            except Exception as exc:  # noqa: BLE001 - portrait merge is best-effort
                logger.warning(f"[OnlyYou] merge user portraits failed: {exc}")
        else:
            try:
                await self.db.execute(
                    "DELETE FROM portraits WHERE target_type = 'user' AND target_id = ?",
                    (secondary_uid_value,),
                )
            except Exception as exc:  # noqa: BLE001 - older DBs may lack portraits
                logger.debug(f"[OnlyYou] merge portrait SQL cleanup failed: {exc}")

        if soul:
            merged_profile = await self.get_user(primary_uid_value, soul_id=soul)
            return merged_profile or primary
        return await self.get_or_create_user(primary_uid_value)

    async def delete_user(
        self, global_uid: str, soul_id: Optional[str] = None
    ) -> None:
        """Delete a user record.

        v2.9: with ``soul_id`` only the current Soul's relation row is removed; the
        global identity row is removed only when no other Soul keeps a relation.
        Without ``soul_id`` the whole identity + all relation rows are deleted
        (legacy semantics). ``memories`` rows are never deleted here.
        """
        uid = (global_uid or "").strip()
        if not uid:
            return
        soul = self._soul_key(soul_id)
        if soul:
            await self.db.execute(
                "DELETE FROM user_relations WHERE soul_id = ? AND global_uid = ?",
                (soul, uid),
            )
            self._relation_cache.pop((soul, uid), None)
            remaining = await self.db.fetchone(
                "SELECT COUNT(*) AS c FROM user_relations WHERE global_uid = ?",
                (uid,),
            )
            if not remaining or int(remaining.get("c", 0) or 0) == 0:
                await self.db.execute("DELETE FROM users WHERE global_uid = ?", (uid,))
                self._drop_identity_cache(uid)
                # The identity is gone -> its portraits in every Soul are orphaned.
                await self._cascade_delete_portraits("user", uid, "")
            else:
                # v3.4: deleting one Soul's relation removes only that Soul's portrait.
                await self._cascade_delete_portraits("user", uid, soul)
            return
        await self.db.execute(
            "DELETE FROM user_relations WHERE global_uid = ?", (uid,)
        )
        for key in [item for item in self._relation_cache if item[1] == uid]:
            self._relation_cache.pop(key, None)
        await self.db.execute("DELETE FROM users WHERE global_uid = ?", (uid,))
        self._drop_identity_cache(uid)
        await self._cascade_delete_portraits("user", uid, "")

    async def migrate_user_relations(
        self,
        platform_to_soul: dict[str, str],
        default_soul_id: str = "",
        soul_ids: Optional[list[str]] = None,
    ) -> dict[str, int]:
        """One-shot migration: legacy users columns -> per-Soul ``user_relations``.

        Splits each identity row by the Soul owning its platform accounts; accounts
        without a binding fall back to ``default_soul_id`` (or the only Soul if there
        is exactly one). Idempotent via ``plugin_settings["user_relations_migrated_v1"]``
        which is only written after a fully successful pass.
        """
        stats = {"users_processed": 0, "relations_created": 0, "skipped": 0}
        try:
            already = bool(
                await self.db.get_setting("user_relations_migrated_v1", False)
            )
        except Exception:
            already = False
        if already:
            return stats
        souls = [str(item or "").strip() for item in (soul_ids or [])]
        souls = [item for item in souls if item]
        if not souls:
            return stats
        fallback_soul = str(default_soul_id or "").strip()
        if not fallback_soul and len(souls) == 1:
            fallback_soul = souls[0]
        mapping = {
            str(platform or "").strip(): str(soul or "").strip()
            for platform, soul in dict(platform_to_soul or {}).items()
            if str(platform or "").strip() and str(soul or "").strip()
        }
        try:
            rows = await self.db.fetchall("SELECT * FROM users")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] user_relations migration read users failed: {exc}")
            return stats
        try:
            evidence = await self._collect_platform_evidence()
        except Exception:  # noqa: BLE001 - evidence inference is best-effort
            evidence = {}
        try:
            for row in rows:
                identity = self._profile_from_row(row)
                target_souls: set[str] = set()
                for account in identity.platform_ids:
                    parsed = split_platform_account(account)
                    if parsed is not None:
                        bound = mapping.get(parsed[0], "")
                        if bound:
                            target_souls.add(bound)
                    else:
                        # Legacy bare id: infer its platform from persisted private
                        # UMO evidence first, then fall back to the default/routing Soul.
                        for platform_id in sorted(evidence.get(account, set())):
                            bound = mapping.get(platform_id, "")
                            if bound:
                                target_souls.add(bound)
                        if not target_souls and fallback_soul:
                            target_souls.add(fallback_soul)
                if not target_souls and fallback_soul:
                    target_souls.add(fallback_soul)
                if not target_souls:
                    stats["skipped"] += 1
                    continue
                for soul in sorted(target_souls):
                    if await self._load_relation(soul, identity.global_uid) is not None:
                        continue
                    await self.db.execute(
                        """
                        INSERT OR IGNORE INTO user_relations (
                            soul_id, global_uid, tier, interaction_count, affinity,
                            nickname, attitude, proactive_enabled, tier_locked, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            soul,
                            identity.global_uid,
                            int(identity.tier.value),
                            int(identity.interaction_count),
                            float(identity.affinity),
                            identity.nickname or "",
                            identity.attitude or "",
                            1 if identity.proactive_enabled else 0,
                            0,
                            int(time.time()),
                        ),
                    )
                    self._relation_cache[(soul, identity.global_uid)] = {
                        "soul_id": soul,
                        "global_uid": identity.global_uid,
                        "tier": int(identity.tier.value),
                        "interaction_count": int(identity.interaction_count),
                        "affinity": float(identity.affinity),
                        "nickname": identity.nickname or "",
                        "attitude": identity.attitude or "",
                        "proactive_enabled": 1 if identity.proactive_enabled else 0,
                        "tier_locked": 0,
                        "updated_at": int(time.time()),
                    }
                    stats["relations_created"] += 1
                stats["users_processed"] += 1
            # Users skipped for lack of any platform/default evidence are retried on
            # the next startup (they would otherwise never join a Soul list); once a
            # default Soul exists the fallback guarantees they are processed.
            if stats["skipped"] == 0 or fallback_soul:
                await self.db.set_setting("user_relations_migrated_v1", True)
        except Exception as exc:  # noqa: BLE001 - retry next startup
            logger.warning(f"[OnlyYou] user_relations migration incomplete: {exc}")
            return stats
        if stats["relations_created"] or stats["skipped"]:
            logger.info(
                "[OnlyYou] user_relations migration: %s", stats
            )
        return stats

    # ==================================================================
    # v2.8 group chat profiles (contract §4.2 / §6.3)
    # ==================================================================
    @staticmethod
    def _default_group_display_name(group_id: str = "", umo: str = "") -> str:
        """``群聊 {group_id or umo tail}`` (contract §6.3 fallback display name)."""
        name = (group_id or "").strip()
        if not name:
            parts = (umo or "").strip().split(":")
            name = (parts[2].strip() if len(parts) >= 3 else (umo or "").strip()) or ""
        return f"群聊 {name}" if name else "群聊"

    async def _ensure_groups_loaded(self) -> dict[str, GroupProfile]:
        """Load ``plugin_settings["group_profiles"]`` once (never raises)."""
        if self._groups_cache is not None:
            return self._groups_cache
        groups: dict[str, GroupProfile] = {}
        raw: Any = []
        try:
            raw = await self.db.get_setting(GROUP_SETTING_KEY, [])
        except Exception as exc:  # malformed / missing storage must never break chat
            logger.warning(f"[OnlyYou] load group_profiles failed: {exc}")
            raw = []
        # Tolerate an accidental mapping payload as well as a proper list.
        if isinstance(raw, dict):
            raw = list(raw.values())
        if isinstance(raw, (list, tuple)):
            for item in raw:
                profile = GroupProfile.from_dict(item)
                if profile is not None:
                    groups[profile.umo] = profile
        self._groups_cache = groups
        return groups

    async def _persist_groups(self) -> None:
        """Flush the whole group registry to ``plugin_settings`` (never raises)."""
        groups = await self._ensure_groups_loaded()
        try:
            await self.db.set_setting(
                GROUP_SETTING_KEY, [group.to_dict() for group in groups.values()]
            )
        except Exception as exc:
            logger.warning(f"[OnlyYou] persist group_profiles failed: {exc}")

    async def list_groups(self, soul_id: Optional[str] = None) -> list[GroupProfile]:
        """List group profiles (optionally only the ones governed by ``soul_id``)."""
        try:
            groups = list((await self._ensure_groups_loaded()).values())
        except Exception as exc:  # pragma: no cover - purely defensive
            logger.warning(f"[OnlyYou] list_groups failed: {exc}")
            return []
        wanted = (soul_id or "").strip()
        if wanted:
            groups = [group for group in groups if group.bound_soul_id == wanted]
        groups.sort(key=lambda group: (-int(group.last_active_at or 0), group.umo))
        return groups

    async def get_group(self, umo: str) -> Optional[GroupProfile]:
        """Return one group profile by its full UMO (``None`` when unknown)."""
        clean = (umo or "").strip()
        if not clean:
            return None
        try:
            return (await self._ensure_groups_loaded()).get(clean)
        except Exception as exc:  # pragma: no cover - purely defensive
            logger.warning(f"[OnlyYou] get_group failed: {exc}")
            return None

    async def touch_group(
        self,
        umo: str,
        group_id: str = "",
        platform_id: str = "",
        display_name: str = "",
        bound_soul_id: str = "",
    ) -> GroupProfile:
        """Create/refresh a group profile from an incoming group message.

        Called by ``main.on_any_message`` (contract §4.2) on every group message, so
        this method is intentionally cheap and **never raises**: a new group persists
        immediately, an existing group's ``last_active_at`` is persisted at most once
        per :data:`GROUP_PERSIST_THROTTLE_SECONDS` (default 60s, contract §6.3).
        """
        clean_umo = str(umo or "").strip()
        clean_group_id = str(group_id or "").strip()
        clean_platform_id = str(platform_id or "").strip()
        clean_bound = str(bound_soul_id or "").strip()

        try:
            groups = await self._ensure_groups_loaded()
        except Exception:  # pragma: no cover - _ensure_groups_loaded never raises
            groups = {}
        if not clean_umo:
            # No UMO -> nothing addressable/persistable; return a usable stand-in.
            profile = GroupProfile(
                umo="", group_id=clean_group_id, platform_id=clean_platform_id
            )
            profile.display_name = self._default_group_display_name(clean_group_id)
            return profile

        existing = groups.get(clean_umo)
        is_new = existing is None
        profile = existing or GroupProfile(umo=clean_umo)
        now = int(time.time())

        if clean_group_id:
            profile.group_id = clean_group_id
        elif not profile.group_id:
            parts = clean_umo.split(":")
            profile.group_id = parts[2].strip() if len(parts) >= 3 else clean_umo
        if clean_platform_id:
            profile.platform_id = clean_platform_id
        elif not profile.platform_id:
            profile.platform_id = clean_umo.split(":", 1)[0].strip()
        if clean_bound:
            profile.bound_soul_id = clean_bound

        default_name = self._default_group_display_name(profile.group_id, profile.umo)
        provided_name = str(display_name or "").strip()
        if provided_name and (
            not profile.display_name or profile.display_name.startswith("群聊 ")
        ):
            # Fill / upgrade the auto placeholder, but never clobber a custom name.
            profile.display_name = provided_name[:_GROUP_NAME_MAX_CHARS]
        if not profile.display_name:
            profile.display_name = default_name
        profile.last_active_at = now
        groups[clean_umo] = profile
        self._groups_cache = groups

        last_persist = self._group_persist_ts.get(clean_umo, 0.0)
        if is_new or (time.time() - last_persist) >= GROUP_PERSIST_THROTTLE_SECONDS:
            self._group_persist_ts[clean_umo] = time.time()
            await self._persist_groups()
        return profile

    async def update_group(
        self,
        umo: str,
        display_name: Optional[str] = None,
        notes: Optional[str] = None,
        proactive_enabled: Optional[bool] = None,
    ) -> Optional[GroupProfile]:
        """Edit a group's display name / notes / proactive-message switch.

        Returns ``None`` when the group is unknown. v2.11 adds
        ``proactive_enabled`` (``None`` = leave unchanged).
        """
        clean = (umo or "").strip()
        if not clean:
            return None
        try:
            groups = await self._ensure_groups_loaded()
        except Exception:  # pragma: no cover - purely defensive
            return None
        profile = groups.get(clean)
        if profile is None:
            return None
        if display_name is not None:
            name = str(display_name).strip()
            profile.display_name = (
                name[:_GROUP_NAME_MAX_CHARS]
                if name
                else self._default_group_display_name(profile.group_id, profile.umo)
            )
        if notes is not None:
            profile.notes = str(notes).strip()[: self.group_note_max_chars]
        if proactive_enabled is not None:
            profile.proactive_enabled = bool(proactive_enabled)
        await self._persist_groups()
        return profile

    async def delete_group(self, umo: str, soul_id: Optional[str] = None) -> bool:
        """Remove one group profile; returns whether it existed (never raises).

        v3.4: also cascades the read-only group portrait(s) — all Souls by default,
        or only ``soul_id`` when explicitly scoped.
        """
        clean = (umo or "").strip()
        if not clean:
            return False
        try:
            groups = await self._ensure_groups_loaded()
        except Exception:  # pragma: no cover - purely defensive
            return False
        existed = groups.pop(clean, None) is not None
        self._groups_cache = groups
        self._group_persist_ts.pop(clean, None)
        if existed:
            await self._persist_groups()
        await self._cascade_delete_portraits("group", clean, soul_id or "")
        return existed
