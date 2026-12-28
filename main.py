"""Main entry point for astrbot_plugin_only_you (OnlyYou / 只有你)."""

import asyncio
import inspect
import json
import os
import random
import re
import time
from datetime import datetime
from typing import Any, Optional

try:
    from astrbot.api import AstrBotConfig, logger
    from astrbot.api.event import AstrMessageEvent, MessageChain, filter
    from astrbot.api.provider import LLMResponse, ProviderRequest
    from astrbot.api.star import Context, Star, StarTools, register
except ImportError:
    # Fallback stubs for local unit testing outside AstrBot container
    import logging

    logger = logging.getLogger("onlyyou.main")
    AstrBotConfig = dict
    AstrMessageEvent = Any
    LLMResponse = Any
    ProviderRequest = Any
    Context = Any

    class Star:
        def __init__(self, context: Any = None, config: Any = None):
            self.context = context
            self.config = config or {}

    class StarTools:
        @staticmethod
        def get_data_dir(plugin_name: str = "astrbot_plugin_only_you") -> str:
            return os.path.join(os.getcwd(), "data", plugin_name)

    def register(*args, **kwargs):
        def _decorator(cls):
            return cls
        return _decorator

    class _CommandGroupStub:
        """Minimal stand-in for AstrBot's ``RegisteringCommandable``.

        Only used when AstrBot is not importable (offline unit tests); real
        sub-command handlers are still plain functions so tests can call them.
        """

        def __init__(self, fn):
            self._fn = fn

        def command(self, *args, **kwargs):
            def _dec(fn):
                return fn
            return _dec

    class _FilterStub:
        class EventMessageType:
            ALL = "ALL"

        @staticmethod
        def event_message_type(*args, **kwargs):
            def _dec(fn):
                return fn
            return _dec

        class PermissionType:
            ADMIN = "admin"
            MEMBER = "member"
            GROUP_ADMIN = "group_admin"
            SHARED_GROUP_ADMIN = "shared_group_admin"

        @staticmethod
        def permission_type(*args, **kwargs):
            def _dec(fn):
                return fn
            return _dec

        @staticmethod
        def command_group(*args, **kwargs):
            def _dec(fn):
                return _CommandGroupStub(fn)
            return _dec

        @staticmethod
        def on_llm_request(*args, **kwargs):
            def _dec(fn):
                return fn
            return _dec

        @staticmethod
        def on_llm_response(*args, **kwargs):
            def _dec(fn):
                return fn
            return _dec

        @staticmethod
        def on_decorating_result(*args, **kwargs):
            def _dec(fn):
                return fn
            return _dec

        @staticmethod
        def llm_tool(*args, **kwargs):
            def _dec(fn):
                return fn
            return _dec

        @staticmethod
        def command(*args, **kwargs):
            def _dec(fn):
                return fn
            return _dec

    filter = _FilterStub()

try:
    from astrbot.api.message_components import Image, Plain, Record
except ImportError:
    # Minimal message component stubs so the plugin stays importable offline.
    class Plain:  # type: ignore[no-redef]
        def __init__(self, text: str = "", **kwargs: Any):
            self.text = text

        def __repr__(self) -> str:
            return f"Plain({self.text!r})"

    class Image:  # type: ignore[no-redef]
        def __init__(
            self,
            file: Optional[str] = None,
            url: Optional[str] = None,
            **kwargs: Any,
        ):
            self.file = file
            self.url = url

        @classmethod
        def fromFileSystem(cls, path: str):
            return cls(file=path, url=path)

        def __repr__(self) -> str:
            return f"Image({self.file or self.url!r})"

    class Record:  # type: ignore[no-redef]
        def __init__(
            self,
            file: Optional[str] = None,
            url: Optional[str] = None,
            text: Optional[str] = None,
            **kwargs: Any,
        ):
            self.file = file
            self.url = url
            self.text = text

        def __repr__(self) -> str:
            return f"Record({self.file!r})"

    class MessageChain:  # type: ignore[no-redef]
        """Minimal MessageChain stub used by off-line unit tests."""

        def __init__(self, chain: Optional[list] = None, **kwargs: Any):
            self.chain = list(chain or [])
            self.type = kwargs.get("type")

        def message(self, text: str):
            self.chain.append(Plain(text))
            return self

from .core.agent_tools import AgentToolKit
from .core.atmosphere_reader import AtmosphereReader, build_atmosphere_decision_payload
from .core.config_manager import PluginConfigManager
from .core.context_budget import ContextBudgetManager, SessionBuffer
from .core.memory_manager import MemoryManager, MemoryTier
from .core.model_hub import ModelHub
from .core.platform_bridge import PlatformBridge
from .core.provider_factory import ProviderFactory
from .core.roguelite_deck import RogueliteDeckEngine, SlotInstance
from .core.runtime_state import (
    MAX_KNOWN_L3_UMOS,
    MAX_MUSED_MEMORY_IDS_PER_SOUL,
    RuntimeStateStore,
)
from .core.schedule_mutator import BoundedScheduleMutator
from .core.soul_manager import SoulManager
from .core.state_machine import ActionType, BotState, StateController, UserTier
from .core.sticker_manager import (
    STICKER_TAG_PATTERN,
    StickerManager,
    render_readable_trace,
)
from .core.time_utils import describe_time_anchor
from .core.user_relation import UserRelationManager
from .core.web_api import OnlyYouWebAPI
from .prompts.templates import (
    ATMOSPHERE_EVAL_PROMPT,
    BUSY_TASK_COMPLETION_PROMPT,
    IDLE_ROAM_PROACTIVE_PROMPT,
    PERSONA_RANDOM_TOPIC_PROMPT,
    PERSONA_TOPIC_FACETS,
    PROACTIVE_CHAT_PROMPT,
    SHARED_VIDEO_CONTEXT_PROMPT,
    UNREAD_PRIVATE_CATCHUP_PROMPT,
)
from .qzone.client import QzoneClient
from .qzone.pipeline import QzonePipeline
from .storage.db import DatabaseManager
from .surfing.link_resolver import extract_video_targets
from .surfing.pipeline import CyberSurfingPipeline

try:
    from .core.character_card import render_card_summary
except ImportError:  # pragma: no cover - character_card is created in parallel
    def render_card_summary(card: Any, max_chars: int = 200) -> str:
        """Fallback summary renderer (kept importable until character_card lands)."""
        try:
            if not isinstance(card, dict):
                return ""
            identity = card.get("identity") or {}
            personality = card.get("personality") or {}
            speech = card.get("speech") or {}
            parts = []
            name = str(identity.get("name") or "").strip()
            tagline = str(identity.get("tagline") or "").strip()
            if name:
                parts.append(f"「{name}」")
            if tagline:
                parts.append(tagline)
            tags = personality.get("personality_tags") or []
            if isinstance(tags, list) and tags:
                parts.append("性格：" + "、".join(str(t) for t in tags[:4]))
            style = str(speech.get("speaking_style") or "").strip()
            if style:
                parts.append("说话方式：" + style)
            text = "；".join(part for part in parts if part)
            return text[:max_chars]
        except Exception:
            return ""



# ==========================================================================
# v2.13 module-level runtime-config helpers
#
# Offline tests bind selected ``OnlyYouPlugin`` methods onto a lightweight
# ``SimpleNamespace`` fake that has no ``_runtime_*`` helpers.  All new call
# sites therefore go through these module-level functions (which tolerate a
# missing ``config_manager`` / missing ``config``), while the instance methods
# remain thin aliases for readability.
# ==========================================================================
_CONFIG_MISSING = object()

#: Busy-block settlement runs inside the heartbeat.  Keep its one-line
#: completion call on a short leash so an unreachable main model's provider
#: retry chain cannot hold the heartbeat for minutes; on timeout the existing
#: neutral template fallback is used.
BUSY_SETTLEMENT_LLM_TIMEOUT_SECONDS = 30.0


def _plugin_runtime_setting(plugin: Any, key: str, default: Any = None) -> Any:
    manager = getattr(plugin, "config_manager", None)
    if manager is not None:
        try:
            value = manager.get(key, _CONFIG_MISSING)
            if value is not _CONFIG_MISSING:
                return value
        except Exception:  # noqa: BLE001 - fake plugins in tests have no manager
            pass
    try:
        for group in (getattr(plugin, "config", None) or {}).values():
            if isinstance(group, dict) and key in group:
                return group[key]
    except (AttributeError, TypeError):
        pass
    return default


def _plugin_runtime_int(plugin: Any, key: str, default: int) -> int:
    try:
        return int(_plugin_runtime_setting(plugin, key, default))
    except (TypeError, ValueError):
        return int(default)


def _plugin_runtime_float(plugin: Any, key: str, default: float) -> float:
    try:
        return float(_plugin_runtime_setting(plugin, key, default))
    except (TypeError, ValueError):
        return float(default)


def _plugin_runtime_bool(plugin: Any, key: str, default: bool = True) -> bool:
    value = _plugin_runtime_setting(plugin, key, default)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "off", "no", "")
    return bool(value)


def _callable_accepts_media(fn: Any) -> bool:
    """Whether a duck-typed ``send_proactive_message`` accepts media parameters."""
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):  # pragma: no cover - exotic callables
        return False
    if any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    ):
        return True
    return "image_url" in parameters and "video_url" in parameters


_CJK_TEXT_RE = re.compile(r"[\u4e00-\u9fff]")
#: 模型在注入看片上下文后偶尔会先输出一段英文「思考 / 计划」再给正文。
_MODEL_PLAN_MARKERS = (
    "reply",
    "respond",
    "answer",
    "react",
    "no tool",
    "no need",
    "user sent",
    "the user",
    "i should",
    "i need",
    "in character",
    "about the video",
    "tool call",
    "tool needed",
)


#: 回复常见的开场语气词：计划文本通常出现在它们之前。
_REPLY_OPENERS = (
    "笑死",
    "哈哈哈哈",
    "哈哈哈",
    "哈哈",
    "救命",
    "我服了",
    "好家伙",
    "家人们",
    "有一说一",
    "讲真",
    "说实话",
    "不是，",
    "诶",
    "哎",
    "绝了",
    "离谱",
    "草，",
)
#: 计划段落的弱标记（命中 ≥2 个才算计划）。
_PLAN_HINTS = (
    "用户",
    "对方",
    "回答",
    "回复",
    "工具",
    "人设",
    "语气",
    "要点",
    "内容：",
    "笑点：",
    "风格",
    "口语",
    "短句",
    "嘴碎",
    "video",
    "memory",
    "answer",
    "reply",
    "respond",
    "react",
    "persona",
    "explain",
    "keep",
)
#: 计划段落的强标记（命中 1 个即可）。
_PLAN_STRONG_HINTS = (
    "工具",
    "人设",
    "回答",
    "回复",
    "要点",
    "回答我",
    "no tool",
    "persona",
    "respond",
    "explain",
    "answer in",
    "keep it",
)


def _strip_plan_before_reply_opener(text: str) -> str:
    """Cut a planning paragraph that sits before a strong conversational opener."""
    raw = str(text or "")
    if not raw:
        return raw
    head = raw[:1000]
    for opener in _REPLY_OPENERS:
        index = head.find(opener)
        if index < 12:
            continue
        prefix = head[:index]
        lowered = prefix.lower()
        hits = sum(1 for hint in _PLAN_HINTS if hint in lowered)
        strong = any(hint in lowered for hint in _PLAN_STRONG_HINTS)
        if hits < 2 and not strong:
            continue
        rest = raw[index:].strip()
        if len(rest) >= 4:
            return rest
    return raw


def _strip_leading_model_plan(text: str) -> str:
    """Iteratively drop model planning preambles (English / Chinese / style lines)."""
    current = str(text or "")
    for _ in range(3):
        cleaned = _strip_leading_model_plan_once(current)
        if cleaned == current:
            break
        current = cleaned
    return current


def _strip_leading_model_plan_once(text: str) -> str:
    """Drop a leading English planning paragraph emitted before the actual reply.

    Real-machine finding: after the shared-video memory block is injected, some
    main models prepend an English plan (e.g. ``Just react to the video. No tool
    needed.``).  Only a strongly-marked English prefix followed by Chinese content
    is removed; normal Chinese / English replies are returned untouched.
    """
    raw = str(text or "")
    if not raw:
        return raw
    head = raw[:1000]
    for match in re.finditer(r"[.!?:](?=\s|[\u4e00-\u9fff])|\n+", head):
        boundary = match.end()
        prefix = head[:boundary]
        if len(prefix) > 700:
            break
        lowered = prefix.lower()
        if not any(marker in lowered for marker in _MODEL_PLAN_MARKERS):
            continue
        ascii_chars = sum(1 for char in prefix if ord(char) < 128)
        if ascii_chars / max(1, len(prefix)) < 0.65:
            continue
        rest = raw[boundary:].lstrip()
        if rest and _CJK_TEXT_RE.match(rest):
            return rest
    cleaned = _strip_chinese_model_plan(raw)
    if cleaned != raw:
        return cleaned
    return _strip_plan_before_reply_opener(raw)


_CN_PLAN_MARKERS = (
    "用户问",
    "用户说",
    "对方问",
    "对方说",
    "回答",
    "回复",
    "工具",
    "人设",
    "不需要",
    "保持人设",
    "自然吐槽",
    "直接输出",
    "思考",
    "分析",
    "按要求",
    "口语化",
)


_STYLE_PLAN_RE = re.compile(
    r"^(?:用|以|要|保持|直接|别|不要).{0,16}(?:语气|风格|口吻|人设|身份|短句|口语|真诚|嘴碎)"
    r"|^(?:要点|内容|笑点|计划|分析|思考|大纲)\s*[：:]"
    r"|^(?:短一点|短句|嘴碎|真诚|口语化)"
)


def _strip_chinese_model_plan(text: str) -> str:
    """Strip a leading Chinese planning paragraph (e.g. 「用户问我…保持人设。」)."""
    raw = str(text or "")
    if not raw:
        return raw
    head = raw[:400]
    cut = 0
    checked = 0
    for match in re.finditer(r"[。！？!?]\s*|\n+", head):
        sentence = raw[cut:match.end()].strip()
        if not sentence:
            cut = match.end()
            continue
        body = sentence.rstrip("。！？!? \n")
        hits = sum(1 for marker in _CN_PLAN_MARKERS if marker in body)
        is_plan = (
            hits >= 2
            or (("用户" in body or "对方" in body) and hits >= 1)
            or (len(body) <= 20 and hits >= 1)
            or bool(_STYLE_PLAN_RE.match(body))
        )
        if not is_plan:
            break
        cut = match.end()
        checked += 1
        if checked >= 4:
            break
    if cut <= 0:
        return raw
    rest = raw[cut:].lstrip()
    if len(rest) >= 4 and _CJK_TEXT_RE.search(rest):
        return rest
    return raw


def _format_duration_text(seconds: Any) -> str:
    """``125`` -> ``"2:05"`` (``"未知"`` when the duration is unknown)."""
    try:
        total = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        return "未知"
    minutes, sec = divmod(total, 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes}:{sec:02d}"


# ==========================================================================
# v2.8 module-level helpers (usable from ``OnlyYouPlugin`` unbound methods that
# offline tests bind onto lightweight SimpleNamespace fakes).
# ==========================================================================
async def _hub_call_json(
    model_hub: Any,
    prompt: str,
    role: str = "decision",
    umo: Optional[str] = None,
    default: Any = None,
    soul: Any = None,
) -> Any:
    """``model_hub.call_llm_json`` with an optional per-Soul config (TypeError safe)."""
    soul_id = str(getattr(soul, "soul_id", "") or "").strip()
    kwargs: dict[str, Any] = {"prompt": prompt, "role": role, "umo": umo, "default": default}
    if soul_id:
        try:
            return await model_hub.call_llm_json(soul_id=soul_id, **kwargs)
        except TypeError:
            pass
    return await model_hub.call_llm_json(**kwargs)


async def _hub_call_text(
    model_hub: Any,
    prompt: str,
    role: str = "decision",
    umo: Optional[str] = None,
    soul: Any = None,
) -> str:
    """``model_hub.call_llm_text`` with an optional per-Soul config (TypeError safe)."""
    soul_id = str(getattr(soul, "soul_id", "") or "").strip()
    kwargs: dict[str, Any] = {"prompt": prompt, "role": role, "umo": umo}
    if soul_id:
        try:
            return await model_hub.call_llm_text(soul_id=soul_id, **kwargs)
        except TypeError:
            pass
    return await model_hub.call_llm_text(**kwargs)

async def _hub_judge_choice(
    model_hub: Any,
    prompt: str,
    umo: Optional[str] = None,
    soul: Any = None,
    **payload: Any,
) -> Any:
    """``model_hub.judge_choice`` with an optional per-Soul config (TypeError safe)."""
    soul_id = str(getattr(soul, "soul_id", "") or "").strip()
    kwargs: dict[str, Any] = {"prompt": prompt, "umo": umo}
    kwargs.update(payload)
    if soul_id:
        try:
            return await model_hub.judge_choice(soul_id=soul_id, **kwargs)
        except TypeError:
            pass
    return await model_hub.judge_choice(**kwargs)


def _hub_tts_config(model_hub: Any, soul: Any = None) -> dict:
    """Read the TTS config of one Soul (falls back to the old no-arg signature)."""
    soul_id = str(getattr(soul, "soul_id", "") or "").strip()
    if soul_id:
        try:
            return dict(model_hub.get_tts_config(soul_id=soul_id) or {})
        except TypeError:
            pass
    try:
        return dict(model_hub.get_tts_config() or {})
    except Exception:
        return {}


async def _hub_synthesize(model_hub: Any, text: str, soul: Any = None) -> Optional[str]:
    """Synthesize proactive speech with the Soul's TTS config (TypeError safe)."""
    soul_id = str(getattr(soul, "soul_id", "") or "").strip()
    if soul_id:
        try:
            return await model_hub.synthesize(text, soul_id=soul_id)
        except TypeError:
            pass
    return await model_hub.synthesize(text)


async def _hub_main_provider_id(model_hub: Any, soul: Any = None) -> str:
    """Resolve the native-pipeline ``selected_provider`` id for one Soul."""
    soul_id = str(getattr(soul, "soul_id", "") or "").strip()
    if soul_id:
        try:
            return str(await model_hub.get_main_provider_id(soul_id=soul_id) or "")
        except TypeError:
            pass
    return str(await model_hub.get_main_provider_id() or "")


def _extract_group_meta(event: Any, umo: str) -> tuple[str, str]:
    """Best-effort ``(group_id, group_name)`` of a group event / UMO."""
    group_id = ""
    group_name = ""
    for attr in ("get_group_id",):
        getter = getattr(event, attr, None)
        if callable(getter):
            try:
                group_id = str(getter() or "").strip()
            except Exception:
                group_id = ""
            if group_id:
                break
    if not group_id:
        try:
            parts = str(umo or "").split(":")
            if len(parts) >= 3 and "group" in parts[1].lower():
                group_id = parts[2].split("!")[0].strip()
        except Exception:
            group_id = ""
    for attr in ("get_group_name",):
        getter = getattr(event, attr, None)
        if callable(getter):
            try:
                group_name = str(getter() or "").strip()
            except Exception:
                group_name = ""
            if group_name:
                break
    if not group_name:
        group_name = str(getattr(event, "group_name", "") or "").strip()
    return group_id, group_name


def _umo_in_platform_scope(
    umo: str, allowed_platforms: Any = None, blocked_platforms: Any = None
) -> bool:
    """Whether a UMO belongs to a Soul's bot-platform scope (None = no filter)."""
    platform_id = PlatformBridge.extract_platform_id(umo)
    if allowed_platforms is not None:
        try:
            if platform_id not in set(allowed_platforms):
                return False
        except Exception:
            return False
    if blocked_platforms is not None:
        try:
            if platform_id in set(blocked_platforms):
                return False
        except Exception:
            pass
    return True


# ==========================================================================
# v3.4 Route-then-Write proactive-target helpers
#
# Every helper here is module-level on purpose: the offline test-suite binds
# only a subset of ``OnlyYouPlugin`` methods onto lightweight fakes, so new
# shared logic must not depend on newly-added *bound* instance methods.
# ==========================================================================
_SCENE_ANCHOR_PRIVATE_FALLBACK = "[当前场合：一对一私聊 · 对方是 {canonical_name}]"
_SCENE_ANCHOR_GROUP_FALLBACK = (
    "[当前场合：多人公开群聊「{group_name}」]"
    "（多人可见，兼顾群内氛围，不要主动点名或影射不在当前会话/话题中的人，"
    "严禁复述与他人的私聊内容）"
)
_PUBLIC_TARGET_RETENTION_SECONDS = 7 * 24 * 60 * 60
_ACTIVE_GROUP_WINDOW_SECONDS = 7 * 24 * 60 * 60


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _template_constant(name: str, default: str = "") -> str:
    """Lazy read of a prompt template constant (tolerant of partial deployments)."""
    try:
        from .prompts import templates as _templates

        value = getattr(_templates, name, "")
        return str(value) if value else default
    except Exception:  # noqa: BLE001 - templates must never break scheduling
        return default


def _safe_format_prompt(template: Any, fields: dict[str, Any]) -> str:
    """``str.format`` that degrades to blank placeholders instead of raising."""
    text = str(template or "")
    if not text:
        return ""
    try:
        return text.format(**fields)
    except (KeyError, IndexError, ValueError):
        class _Blank(dict):
            def __missing__(self, key: str) -> str:
                return ""

        try:
            return text.format_map(_Blank(fields))
        except Exception:  # noqa: BLE001 - malformed template
            return text


def _build_private_scene_anchor(canonical_name: str) -> str:
    name = str(canonical_name or "").strip() or "对方"
    template = _template_constant(
        "SCENE_ANCHOR_PRIVATE_PROMPT", _SCENE_ANCHOR_PRIVATE_FALLBACK
    )
    anchor = _safe_format_prompt(
        template,
        {
            "canonical_name": name,
            "display_name": name,
            "user_name": name,
            "name": name,
        },
    ).strip()
    if "当前场合" not in anchor:
        anchor = _SCENE_ANCHOR_PRIVATE_FALLBACK.format(canonical_name=name)
    return anchor


def _parse_proactive_chat_output(raw: Any) -> str:
    """Parse a surf-share proactive reply (JSON ``{"message": ...}`` or raw text)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    candidate = text
    if candidate.startswith("```"):
        candidate = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", candidate)
        if candidate.endswith("```"):
            candidate = candidate[:-3]
        candidate = candidate.strip()
    if candidate.startswith("{"):
        try:
            data = json.loads(candidate)
        except (TypeError, ValueError):
            data = None
        if isinstance(data, dict):
            message = str(data.get("message") or "").strip()
            message = message.strip("\"'“”「」")
            return message[:120]
        # Malformed JSON-looking output must not be sent verbatim.
        return ""
    return text.strip().strip("\"'“”「」")[:120]


def _build_group_scene_anchor(group_name: str) -> str:
    name = str(group_name or "").strip() or "群聊"
    template = _template_constant(
        "SCENE_ANCHOR_GROUP_PROMPT", _SCENE_ANCHOR_GROUP_FALLBACK
    )
    anchor = _safe_format_prompt(
        template,
        {
            "group_name": name,
            "group_display_name": name,
            "group": name,
            "display_name": name,
            "name": name,
        },
    ).strip()
    if "当前场合" not in anchor:
        anchor = _SCENE_ANCHOR_GROUP_FALLBACK.format(group_name=name)
    return anchor


def _format_portrait_block(portrait_manager: Any, target_type: str, portrait: Any) -> str:
    """Render one portrait via :class:`PortraitManager` (empty when unavailable)."""
    if portrait_manager is None or not portrait:
        return ""
    method_name = "format_group_block" if target_type == "group" else "format_user_block"
    formatter = getattr(portrait_manager, method_name, None)
    text = ""
    if callable(formatter):
        try:
            if target_type == "user":
                try:
                    text = str(formatter(portrait, public_only=False) or "")
                except TypeError:
                    text = str(formatter(portrait) or "")
            else:
                text = str(formatter(portrait) or "")
        except Exception as exc:  # noqa: BLE001 - portrait formatting is optional
            logger.debug(f"[OnlyYou] format portrait failed: {exc}")
            text = ""
    if not text and isinstance(portrait, dict):
        fields = portrait.get("fields")
        if isinstance(fields, dict):
            lines = [
                f"- {label}：{value}"
                for label, value in fields.items()
                if str(value or "").strip()
            ]
            text = "\n".join(lines)
    if not text:
        return ""
    # ``PortraitManager.format_*_block`` already wraps the block in the
    # read-only injection template; only the dict fallback needs a header.
    if callable(formatter) and text and not text.lstrip().startswith("["):
        header = (
            "[当前群聊的只读 AI 印象画像]"
            if target_type == "group"
            else "[当前对话对象的只读 AI 印象画像]"
        )
        text = f"{header}\n{text}"
    return text


def _is_group_umo_text(umo: Any) -> bool:
    parts = str(umo or "").strip().split(":", 2)
    if len(parts) < 2:
        return False
    return "group" in parts[1].strip().lower()


def _known_l3_uid_for_umo(plugin: Any, umo: str) -> str:
    known = getattr(plugin, "_known_l3_umos", None)
    if isinstance(known, dict):
        for uid, value in known.items():
            if str(value or "") == umo:
                return str(uid or "")
    return ""


def _private_uid_from_umo(plugin: Any, umo: str) -> str:
    uid = _known_l3_uid_for_umo(plugin, umo)
    if uid:
        return uid
    parts = str(umo or "").strip().split(":", 2)
    if len(parts) >= 3:
        session = parts[2].strip()
        if session and "!" not in session and ":" not in session:
            return session
    return ""


def _obj_value(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _profile_tier_value(profile: Any) -> int:
    tier = _obj_value(profile, "tier", 0)
    if hasattr(tier, "value"):
        tier = tier.value
    try:
        return int(tier)
    except (TypeError, ValueError):
        return 0


def _profile_matches_private(profile: Any, uid: str, umo: str) -> bool:
    candidates = {str(uid or "").strip()}
    parts = str(umo or "").split(":", 2)
    if len(parts) >= 3 and parts[2].strip():
        candidates.add(parts[2].strip())
    candidates.discard("")
    if not candidates:
        return False
    global_uid = str(_obj_value(profile, "global_uid", "") or "")
    if global_uid in candidates:
        return True
    if any(global_uid.endswith(":" + item) for item in candidates):
        return True
    for raw in list(_obj_value(profile, "platform_ids", []) or []):
        text = str(raw or "")
        if not text:
            continue
        if text in candidates:
            return True
        if text.split(":")[-1] in candidates:
            return True
    return False


async def _lookup_user_profile(plugin: Any, soul: Any, uid: str, umo: str = "") -> Any:
    manager = getattr(plugin, "user_relation", None)
    if manager is None or not uid:
        return None
    soul_id = str(getattr(soul, "soul_id", "") or "")
    getter = getattr(manager, "get_user", None)
    if callable(getter):
        try:
            if soul_id:
                try:
                    profile = getter(uid, soul_id=soul_id)
                except TypeError:
                    profile = getter(uid)
            else:
                profile = getter(uid)
            profile = await _maybe_await(profile)
            if profile is not None:
                return profile
        except Exception as exc:  # noqa: BLE001 - lookup is best effort
            logger.debug(f"[OnlyYou] get_user failed: {exc}")
    lister = getattr(manager, "list_users", None)
    if callable(lister):
        try:
            if soul_id:
                try:
                    users = lister(soul_id=soul_id)
                except TypeError:
                    users = lister()
            else:
                users = lister()
            users = await _maybe_await(users)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] list_users failed: {exc}")
            return None
        for profile in users or []:
            if _profile_matches_private(profile, uid, umo):
                return profile
    return None


async def _get_group_profile(plugin: Any, umo: str) -> Any:
    manager = getattr(plugin, "user_relation", None)
    getter = getattr(manager, "get_group", None) if manager is not None else None
    if not callable(getter):
        return None
    try:
        return await _maybe_await(getter(umo))
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[OnlyYou] get_group failed: {exc}")
        return None


async def _list_group_profiles(plugin: Any, soul: Any) -> list[Any]:
    manager = getattr(plugin, "user_relation", None)
    lister = getattr(manager, "list_groups", None) if manager is not None else None
    if not callable(lister):
        return []
    soul_id = str(getattr(soul, "soul_id", "") or "")
    try:
        try:
            result = lister(soul_id) if soul_id else lister()
        except TypeError:
            result = lister()
        result = await _maybe_await(result)
    except Exception as exc:  # noqa: BLE001 - never block proactive routing
        logger.debug(f"[OnlyYou] list_groups failed: {exc}")
        return []
    return list(result or [])


def _collect_private_umos(plugin: Any) -> list[str]:
    umos: list[str] = []

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        if not text or text == "default_umo" or _is_group_umo_text(text):
            return
        if text not in umos:
            umos.append(text)

    known = getattr(plugin, "_known_l3_umos", None)
    if isinstance(known, dict):
        for value in known.values():
            _add(value)
    session_buffer = getattr(plugin, "session_buffer", None)
    lister = getattr(session_buffer, "list_window_umos", None)
    if callable(lister):
        try:
            for value in lister() or []:
                _add(value)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] list_window_umos failed: {exc}")
    return umos


def _derive_group_display_name(umo: str) -> str:
    parts = str(umo or "").split(":", 2)
    if len(parts) >= 3 and parts[2].strip():
        return f"群聊 {parts[2].split('!')[0].strip()}"
    return "群聊"


async def _user_target_proactive_allowed(
    plugin: Any, soul: Any, uid: str, profile: Any = None
) -> bool:
    checker = getattr(plugin, "_user_proactive_enabled", None)
    if callable(checker):
        try:
            return bool(await _maybe_await(checker(soul, uid)))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] user proactive check failed: {exc}")
    allowed = getattr(plugin, "_proactive_target_allowed", None)
    if callable(allowed):
        try:
            return bool(await _maybe_await(allowed(soul, "", uid)))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] proactive target check failed: {exc}")
    if profile is not None:
        return bool(_obj_value(profile, "proactive_enabled", True))
    return True


async def _group_target_proactive_allowed(
    plugin: Any, umo: str, profile: Any = None
) -> bool:
    if profile is not None:
        return bool(_obj_value(profile, "proactive_enabled", True))
    checker = getattr(plugin, "_group_proactive_enabled", None)
    if callable(checker):
        try:
            return bool(await _maybe_await(checker(umo)))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] group proactive check failed: {exc}")
    return True


def _target_last_ts(plugin: Any, soul_id: str, target_umo: str) -> float:
    mapping = getattr(plugin, "_proactive_target_last_ts", None)
    if not isinstance(mapping, dict):
        return 0.0
    payload = mapping.get(str(soul_id or ""))
    if not isinstance(payload, dict):
        return 0.0
    try:
        return max(0.0, float(payload.get(target_umo, 0.0) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _target_daily_count(plugin: Any, soul_id: str, target_umo: str, day: str) -> int:
    mapping = getattr(plugin, "_proactive_target_daily_counts", None)
    if not isinstance(mapping, dict):
        return 0
    payload = mapping.get(str(soul_id or ""))
    if not isinstance(payload, dict):
        return 0
    entry = payload.get(target_umo)
    if not isinstance(entry, dict):
        return 0
    if str(entry.get("date") or "") != day:
        return 0
    try:
        return max(0, int(entry.get("count") or 0))
    except (TypeError, ValueError):
        return 0


def _target_limits_allow(
    plugin: Any, soul_id: str, target_umo: str, now: float
) -> bool:
    cooldown_minutes = _plugin_runtime_int(
        plugin, "proactive_target_cooldown_minutes", 180
    )
    cooldown_seconds = max(0, cooldown_minutes) * 60
    last_ts = _target_last_ts(plugin, soul_id, target_umo)
    if cooldown_seconds > 0 and last_ts > 0 and (now - last_ts) < cooldown_seconds:
        return False
    daily_max = max(0, _plugin_runtime_int(plugin, "proactive_target_daily_max", 2))
    if daily_max > 0:
        day = datetime.now().strftime("%Y-%m-%d")
        if _target_daily_count(plugin, soul_id, target_umo, day) >= daily_max:
            return False
    return True


def _default_topic_terms(text: str) -> list[str]:
    raw = str(text or "")
    terms: list[str] = []
    for token in re.split(
        r"[\s,，。！？!?、/|:：;；\-—~～()（）\[\]【】\"'“”‘’]+", raw
    ):
        token = token.strip()
        if len(token) >= 2 and token not in terms:
            terms.append(token)
    return terms[:20]


def _review_topic_terms(plugin: Any, review: Any) -> list[str]:
    video = getattr(review, "video", None)
    if video is None:
        return []
    tokenizer = getattr(plugin, "_topic_terms", None)

    def _terms(text: str) -> list[str]:
        if callable(tokenizer):
            try:
                return list(tokenizer(text) or [])
            except Exception:  # noqa: BLE001
                pass
        return _default_topic_terms(text)

    terms: list[str] = []
    for tag in list(getattr(video, "tags", []) or [])[:6]:
        terms.extend(_terms(str(tag)))
    terms.extend(_terms(str(getattr(video, "title", "") or "")))
    matched = str(getattr(video, "matched_preference", "") or "")
    if matched:
        terms.extend(_terms(matched))
    unique: list[str] = []
    for term in terms:
        if term and term not in unique:
            unique.append(term)
    return unique[:12]


async def _collect_eligible_proactive_targets(
    plugin: Any,
    soul: Any,
    *,
    allowed_platforms: Any = None,
    blocked_platforms: Any = None,
    allow_groups: bool = True,
    review: Any = None,
) -> list[dict[str, Any]]:
    """Build the eligible proactive-target pool (Route-then-Write, v3.4).

    A target must be: inside the Soul's bound platform scope, proactive-enabled,
    an L2/L3 private chat (recently active) or an active group, allowed by the
    per-target cooldown + per-target daily cap. No fallback target is ever added.
    """
    soul_id = str(getattr(soul, "soul_id", "") or "")
    now = time.time()
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    for umo in _collect_private_umos(plugin):
        if umo in seen:
            continue
        if not _umo_in_platform_scope(
            umo,
            allowed_platforms=allowed_platforms,
            blocked_platforms=blocked_platforms,
        ):
            continue
        uid = _private_uid_from_umo(plugin, umo)
        if not uid:
            continue
        known_l3_uid = _known_l3_uid_for_umo(plugin, umo)
        profile = await _lookup_user_profile(plugin, soul, uid, umo)
        # The per-Soul relation profile is authoritative (admins can downgrade a
        # former ★L3); the known-L3 cache is only used when no profile is found.
        tier = (
            _profile_tier_value(profile)
            if profile is not None
            else (3 if known_l3_uid else 0)
        )
        if tier < 2:
            continue
        # v3.4: memories / portraits are keyed by the canonical global_uid
        # (e.g. "qq:1001"), not the native session id parsed from the UMO.
        canonical_uid = ""
        if profile is not None:
            canonical_uid = str(_obj_value(profile, "global_uid", "") or "").strip()
        canonical_uid = canonical_uid or known_l3_uid or uid
        if not await _user_target_proactive_allowed(
            plugin, soul, canonical_uid, profile
        ):
            continue
        display = ""
        if profile is not None:
            display = str(
                _obj_value(profile, "canonical_name", "")
                or _obj_value(profile, "display_name", "")
                or ""
            ).strip()
        display = display or uid
        seen.add(umo)
        candidates.append(
            {
                "umo": umo,
                "is_group": False,
                "user_uid": canonical_uid,
                "tier": tier,
                "display_name": display,
                "canonical_name": display,
                "overlap": 0,
                "profile": profile,
            }
        )

    if allow_groups:
        group_umos: list[str] = []
        groups_map: dict[str, Any] = {}
        for group in await _list_group_profiles(plugin, soul):
            group_umo = str(_obj_value(group, "umo", "") or "").strip()
            if not group_umo:
                continue
            groups_map[group_umo] = group
            if group_umo not in group_umos:
                group_umos.append(group_umo)
        known_groups = getattr(plugin, "_known_group_umos", None)
        if isinstance(known_groups, (set, list, tuple)):
            for value in known_groups:
                text = str(value or "").strip()
                if text and text != "default_umo" and text not in group_umos:
                    group_umos.append(text)
        for umo in group_umos:
            if umo in seen or not _is_group_umo_text(umo):
                continue
            if not _umo_in_platform_scope(
                umo,
                allowed_platforms=allowed_platforms,
                blocked_platforms=blocked_platforms,
            ):
                continue
            profile = groups_map.get(umo)
            if profile is None:
                profile = await _get_group_profile(plugin, umo)
            if not await _group_target_proactive_allowed(plugin, umo, profile):
                continue
            if profile is not None:
                try:
                    last_active = int(_obj_value(profile, "last_active_at", 0) or 0)
                except (TypeError, ValueError):
                    last_active = 0
                if last_active and (now - last_active) > _ACTIVE_GROUP_WINDOW_SECONDS:
                    continue
            display = str(_obj_value(profile, "display_name", "") or "").strip()
            display = display or _derive_group_display_name(umo)
            seen.add(umo)
            candidates.append(
                {
                    "umo": umo,
                    "is_group": True,
                    "user_uid": "",
                    "tier": 0,
                    "display_name": display,
                    "canonical_name": display,
                    "overlap": 0,
                    "profile": profile,
                }
            )

    eligible = [
        candidate
        for candidate in candidates
        if _target_limits_allow(plugin, soul_id, candidate["umo"], now)
    ]
    if not eligible:
        return []

    if review is not None:
        video_terms = _review_topic_terms(plugin, review)
        if video_terms:
            session_buffer = getattr(plugin, "session_buffer", None)
            for candidate in eligible:
                if not candidate.get("is_group"):
                    continue
                window_text = ""
                getter = getattr(session_buffer, "get_window_contents", None)
                if callable(getter):
                    try:
                        window_text = " ".join(
                            str(item or "")
                            for item in (getter(candidate["umo"]) or [])
                        )
                    except Exception:  # noqa: BLE001
                        window_text = ""
                candidate["overlap"] = sum(
                    1 for term in video_terms if term and term in window_text
                )
    return eligible


async def _select_proactive_target(
    plugin: Any,
    soul: Any,
    *,
    allowed_platforms: Any = None,
    blocked_platforms: Any = None,
    allow_groups: bool = True,
    review: Any = None,
) -> Optional[dict[str, Any]]:
    """Pick the least-recently-contacted eligible target (LRU rotation)."""
    candidates = await _collect_eligible_proactive_targets(
        plugin,
        soul,
        allowed_platforms=allowed_platforms,
        blocked_platforms=blocked_platforms,
        allow_groups=allow_groups,
        review=review,
    )
    if not candidates:
        return None
    soul_id = str(getattr(soul, "soul_id", "") or "")
    for candidate in candidates:
        candidate["last_ts"] = _target_last_ts(plugin, soul_id, candidate["umo"])
    return min(
        candidates,
        key=lambda item: (
            float(item.get("last_ts") or 0.0),
            -int(item.get("overlap") or 0),
            str(item.get("umo") or ""),
        ),
    )


async def _resolve_proactive_target_info(
    plugin: Any, soul: Any, umo: Any
) -> dict[str, Any]:
    """Describe one concrete target UMO (scene anchor / portrait metadata)."""
    clean = str(umo or "").strip()
    is_group = _is_group_umo_text(clean)
    if is_group:
        profile = await _get_group_profile(plugin, clean)
        display = str(_obj_value(profile, "display_name", "") or "").strip()
        display = display or _derive_group_display_name(clean)
        return {
            "umo": clean,
            "is_group": True,
            "user_uid": "",
            "tier": 0,
            "display_name": display,
            "canonical_name": display,
            "profile": profile,
        }
    uid = _private_uid_from_umo(plugin, clean)
    profile = await _lookup_user_profile(plugin, soul, uid, clean) if uid else None
    known_l3 = bool(_known_l3_uid_for_umo(plugin, clean))
    canonical_uid = ""
    if profile is not None:
        canonical_uid = str(_obj_value(profile, "global_uid", "") or "").strip()
    canonical_uid = canonical_uid or uid
    tier = (
        _profile_tier_value(profile)
        if profile is not None
        else (3 if known_l3 else 0)
    )
    display = ""
    if profile is not None:
        display = str(
            _obj_value(profile, "canonical_name", "")
            or _obj_value(profile, "display_name", "")
            or ""
        ).strip()
    display = display or canonical_uid or clean
    return {
        "umo": clean,
        "is_group": False,
        "user_uid": canonical_uid,
        "tier": tier,
        "display_name": display,
        "canonical_name": display,
        "profile": profile,
    }


async def _build_target_scene_context(
    plugin: Any, soul: Any, target: dict[str, Any]
) -> tuple[str, str]:
    """Return ``(scene_anchor, portrait_block)`` for the already-selected target."""
    is_group = bool(target.get("is_group"))
    if is_group:
        scene_anchor = _build_group_scene_anchor(
            str(target.get("display_name") or target.get("umo") or "")
        )
        target_type = "group"
        target_id = str(target.get("umo") or "")
    else:
        display = str(
            target.get("canonical_name")
            or target.get("display_name")
            or target.get("user_uid")
            or ""
        )
        scene_anchor = _build_private_scene_anchor(display)
        target_type = "user"
        target_id = str(target.get("user_uid") or "")
    portrait_block = ""
    portrait_manager = getattr(plugin, "portrait_manager", None)
    if portrait_manager is not None and target_id:
        getter = getattr(portrait_manager, "get", None)
        if callable(getter):
            soul_id = str(getattr(soul, "soul_id", "") or "")
            try:
                portrait = await _maybe_await(
                    getter(soul_id, target_type, target_id)
                )
            except Exception as exc:  # noqa: BLE001 - portrait is optional context
                logger.debug(f"[OnlyYou] portrait lookup failed: {exc}")
                portrait = None
            portrait_block = _format_portrait_block(
                portrait_manager, target_type, portrait
            )
    return scene_anchor, portrait_block


def _format_proactive_prompt(
    template: Any,
    fields: dict[str, Any],
    *,
    scene_anchor: str = "",
    portrait_block: str = "",
) -> str:
    """Format a proactive prompt and guarantee scene anchor + portrait presence."""
    prompt = _safe_format_prompt(template, fields)
    if scene_anchor and scene_anchor not in prompt:
        prompt = f"{scene_anchor}\n\n{prompt}"
    if portrait_block and portrait_block not in prompt:
        prompt = f"{prompt}\n\n{portrait_block}"
    return prompt


def _record_proactive_target_sent(
    plugin: Any, soul_id: Any, target_umo: Any, now: Optional[float] = None
) -> None:
    """Record per-target last-send timestamp + per-target daily count (v3.4)."""
    sid = str(soul_id or "").strip()
    target = str(target_umo or "").strip()
    if not sid or not target:
        return
    timestamp = float(now if now is not None else time.time())
    try:
        last_map = getattr(plugin, "_proactive_target_last_ts", None)
        if not isinstance(last_map, dict):
            last_map = {}
            setattr(plugin, "_proactive_target_last_ts", last_map)
        sub = last_map.get(sid)
        if not isinstance(sub, dict):
            sub = {}
            last_map[sid] = sub
        min_ts = timestamp - _PUBLIC_TARGET_RETENTION_SECONDS
        for key in list(sub.keys()):
            try:
                if float(sub.get(key) or 0.0) < min_ts:
                    sub.pop(key, None)
            except (TypeError, ValueError):
                sub.pop(key, None)
        sub[target] = timestamp
    except Exception:  # noqa: BLE001 - bookkeeping must never break a send
        pass
    try:
        daily_map = getattr(plugin, "_proactive_target_daily_counts", None)
        if not isinstance(daily_map, dict):
            daily_map = {}
            setattr(plugin, "_proactive_target_daily_counts", daily_map)
        day_map = daily_map.get(sid)
        if not isinstance(day_map, dict):
            day_map = {}
            daily_map[sid] = day_map
        day = datetime.now().strftime("%Y-%m-%d")
        for key in list(day_map.keys()):
            entry = day_map.get(key)
            if isinstance(entry, dict) and str(entry.get("date") or "") != day:
                day_map.pop(key, None)
        entry = day_map.get(target)
        if not isinstance(entry, dict) or str(entry.get("date") or "") != day:
            entry = {"date": day, "count": 0}
        try:
            count = int(entry.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        entry["count"] = count + 1
        day_map[target] = entry
    except Exception:  # noqa: BLE001
        pass


def _memory_visible_for_target(
    item: Any, scene: str, scene_umo: str, user_id: str
) -> bool:
    """Local visibility check (defense in depth for MEMORY_MUSE targets)."""
    visibility = str(getattr(item, "visibility", "private") or "private").strip().lower()
    if visibility in ("public", "public-safe", "publicsafe"):
        visibility = "public_safe"
    source_umo = str(getattr(item, "source_umo", "") or "").strip()
    owner = str(getattr(item, "user_id", "") or "").strip()
    target_uid = str(user_id or "").strip()
    umo = str(scene_umo or "").strip()
    if scene == "group":
        if visibility == "public_safe":
            return True
        return visibility == "group" and bool(umo) and source_umo == umo
    if scene == "private":
        if visibility == "public_safe":
            return True
        if visibility == "private":
            if target_uid and owner == target_uid:
                return True
            if not owner and umo and source_umo == umo:
                return True
            return False
        if visibility == "group":
            return bool(target_uid) and owner == target_uid
        return False
    return visibility == "public_safe"


def _callable_accepts_keyword(func: Any, keyword: str) -> bool:
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):  # pragma: no cover - builtins/mocks
        return False
    if keyword in parameters:
        return True
    return any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    )


@register(
    "astrbot_plugin_only_you",
    "hidge123",
    "OnlyYou (只有你) —— 具备生命节律、三级记忆与赛博冲浪能力的高自治 AI 伴侣与数字网友插件",
    "3.3.1",
    "https://github.com/hidge123/astrbot_plugin_only_you",
)
class OnlyYouPlugin(Star):
    """
    OnlyYou (只有你) 核心插件主类:
    - 三态模型 (RESTING / BUSY / IDLE) × 两大原子行为 (MESSAGE / SURF_VIDEO)
    - Roguelite 24h 动态弹性时间轴引擎（SLEEP / SURF / IDLE_ROAM / BUSY_TASK 四类行动卡）
    - 输入驱动的受限日程状态微调器 (三重硬性门禁)
    - 三级用户关系体系 (L1普通 / ◆L2重要熟人 / ★L3核心用户)
    - 精简版三级记忆 + 定时自动遗忘清理 (Forgetting GC) + 上下文预算管理器
    """

    #: All valid `/onlyyou` (`/oy`) sub-commands. Must stay in sync with the
    #: ``@onlyyou.command(...)`` registrations below: AstrBot's dashboard
    #: command list is rendered from those CommandFilters, and the listener
    #: below uses this set to catch typos before they fall through to the LLM.
    ONLYYOU_SUBCOMMANDS = frozenset(
        {
            "status",
            "state",
            "reroll",
            "tier",
            "memory",
            "surf",
            "qzone",
            "unread",
            "help",
        }
    )

    #: Reply sent when a non-admin tries the bare group name or an unknown
    #: sub-command (both bypass AstrBot's PermissionTypeFilter).
    _ADMIN_ONLY_HINT = "⛔ /onlyyou（/oy）指令仅管理员可用。"

    def __init__(self, context: Context, config: Optional[AstrBotConfig] = None):
        super().__init__(context)
        self.context = context
        self.config: dict[str, Any] = config if config is not None else {}

        try:
            data_dir = str(StarTools.get_data_dir("astrbot_plugin_only_you"))
        except Exception:
            data_dir = "/AstrBot/data/plugin_data/astrbot_plugin_only_you"
        os.makedirs(data_dir, exist_ok=True)
        self.db_path = os.path.join(data_dir, "only_you.db")

        # Initialize core components
        self.db = DatabaseManager(self.db_path)
        # v2.13: single source of truth for runtime configuration.  The shared
        # ``self.config`` dict is kept in the legacy nested-group shape and is
        # updated **in place** by the manager, so every sub-module that holds a
        # reference sees new values without a plugin reload.
        self.config_manager = PluginConfigManager(self.db, self.config)
        self._heartbeat_wake_event: Optional[asyncio.Event] = None
        self._gc_wake_event: Optional[asyncio.Event] = None
        # v2.8: restart-safe snapshot of the proactive-message runtime bookkeeping
        # (shared video ids / cooldowns / MEMORY_MUSE rotation / ★L3 targets).
        # ``RuntimeStateStore`` no-ops safely when the DB is unavailable.
        self.runtime_state_store = RuntimeStateStore(self.db, plugin_config=self.config)
        self.provider_factory = ProviderFactory(self.context)
        self.model_hub = ModelHub(
            context=self.context,
            plugin_config=self.config,
            db=self.db,
            provider_factory=self.provider_factory,
        )
        self.platform_bridge = PlatformBridge(context=self.context)
        self.soul_manager = SoulManager(
            context=self.context, db=self.db, model_hub=self.model_hub
        )
        # v2.8: four-role model configs live in each Soul's own JSON file.
        self.model_hub.attach_soul_manager(self.soul_manager)
        self.deck_engine = RogueliteDeckEngine(db=self.db, plugin_config=self.config)
        self.schedule_mutator = BoundedScheduleMutator(
            deck_engine=self.deck_engine,
            model_hub=self.model_hub,
            plugin_config=self.config,
        )
        # v2.13: per-Soul urgent keywords / impact table overrides live in the
        # config manager; the mutator reads them lazily on every input.
        self.schedule_mutator.config_manager = self.config_manager
        self.user_relation = UserRelationManager(
            db=self.db,
            platform_bridge=self.platform_bridge,
            plugin_config=self.config,
        )
        self.memory_manager = MemoryManager(
            db=self.db, model_hub=self.model_hub, plugin_config=self.config
        )
        # v2.12: the extraction prompt needs canonical names / aliases to keep one
        # person as one memory subject (identity normalisation).
        attach_relation = getattr(self.memory_manager, "attach_user_relation", None)
        if callable(attach_relation):
            try:
                attach_relation(self.user_relation)
            except Exception as exc:  # noqa: BLE001 - identity block is optional
                logger.debug(f"[OnlyYou] attach user_relation failed: {exc}")
        self.session_buffer = SessionBuffer(plugin_config=self.config)
        # v3.4 scene boundaries: read-only AI portraits (user / group), per-Soul
        # isolated. Imported lazily so the plugin still boots if the optional
        # module is unavailable (defensive for partial deployments / tests).
        self.portrait_manager = None
        try:
            from .core.portrait_manager import PortraitManager

            self.portrait_manager = PortraitManager(
                db=self.db,
                model_hub=self.model_hub,
                plugin_config=self.config,
                user_relation=self.user_relation,
                session_buffer=self.session_buffer,
            )
        except Exception as exc:  # noqa: BLE001 - portraits are optional
            logger.warning(f"[OnlyYou] PortraitManager unavailable: {exc}")
        if self.portrait_manager is not None:
            relation_manager = getattr(self, "user_relation", None)
            if relation_manager is not None:
                setter = getattr(relation_manager, "set_portrait_manager", None)
                if callable(setter):
                    try:
                        result = setter(self.portrait_manager)
                        if inspect.isawaitable(result):
                            result.close()
                    except Exception as exc:  # noqa: BLE001 - optional hook
                        logger.debug(
                            f"[OnlyYou] relation set_portrait_manager failed: {exc}"
                        )
                try:
                    if getattr(relation_manager, "portrait_manager", None) is None:
                        relation_manager.portrait_manager = self.portrait_manager
                except Exception as exc:  # noqa: BLE001 - optional attribute
                    logger.debug(f"[OnlyYou] relation portrait_manager attach failed: {exc}")
        budget_kwargs: dict[str, Any] = {
            "memory_manager": self.memory_manager,
            "session_buffer": self.session_buffer,
            "plugin_config": self.config,
            "soul_manager": self.soul_manager,
            # v2.6: per-user 专属称呼/专属态度 need the relation profiles for the
            # system-prompt block (window peers included).
            "user_relation": self.user_relation,
        }
        if self.portrait_manager is not None:
            try:
                signature = inspect.signature(ContextBudgetManager)
                parameters = signature.parameters
                if "portrait_manager" in parameters or any(
                    item.kind is inspect.Parameter.VAR_KEYWORD
                    for item in parameters.values()
                ):
                    budget_kwargs["portrait_manager"] = self.portrait_manager
            except (TypeError, ValueError):  # pragma: no cover - exotic callable
                pass
        self.context_budget = ContextBudgetManager(**budget_kwargs)
        if self.portrait_manager is not None:
            try:
                if getattr(self.context_budget, "portrait_manager", None) is None:
                    self.context_budget.portrait_manager = self.portrait_manager
            except Exception as exc:  # noqa: BLE001 - optional attribute
                logger.debug(f"[OnlyYou] context_budget portrait attach failed: {exc}")
            attach_portraits = getattr(
                self.memory_manager, "attach_portrait_manager", None
            )
            if callable(attach_portraits):
                try:
                    result = attach_portraits(self.portrait_manager)
                    if inspect.isawaitable(result):
                        result.close()
                except Exception as exc:  # noqa: BLE001 - optional hook
                    logger.debug(f"[OnlyYou] memory portrait attach failed: {exc}")
            try:
                if getattr(self.memory_manager, "portrait_manager", None) is None:
                    self.memory_manager.portrait_manager = self.portrait_manager
            except Exception as exc:  # noqa: BLE001 - optional attribute
                logger.debug(f"[OnlyYou] memory portrait attribute failed: {exc}")
        self.atmosphere_reader = AtmosphereReader(
            session_buffer=self.session_buffer,
            model_hub=self.model_hub,
            plugin_config=self.config,
        )
        self.surfing_pipeline = CyberSurfingPipeline(
            model_hub=self.model_hub,
            memory_manager=self.memory_manager,
            session_buffer=self.session_buffer,
            schedule_mutator=self.schedule_mutator,
            plugin_config=self.config,
        )
        # v2.15: QQ 空间主动发说说 + 空间互动（仅 IDLE 心跳 / 手动触发）。
        self.qzone_client = QzoneClient(context=self.context)
        self.qzone_pipeline = QzonePipeline(
            client=self.qzone_client,
            model_hub=self.model_hub,
            memory_manager=self.memory_manager,
            session_buffer=self.session_buffer,
            user_relation=self.user_relation,
            db=self.db,
            plugin_config=self.config,
        )
        # 表情包：原图落盘 + SQLite 元数据，按角色严格隔离。
        self.sticker_manager = StickerManager(
            db=self.db,
            model_hub=self.model_hub,
            plugin_config=self.config,
            data_dir=data_dir,
        )
        # v3.2: Agent 函数工具集（@filter.llm_tool 的业务实现 + 按回合裁剪 ToolSet）。
        self.agent_tools = AgentToolKit(self)
        self.web_api = OnlyYouWebAPI(plugin=self)
        self.web_api.register_routes()

        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._bg_tasks: list[asyncio.Task] = []
        self._known_l3_umos: dict[str, str] = {}
        # umo -> tier of the last user message; used by the TTS scope check without
        # touching the DB (avoids double interaction counting).
        self._last_message_tier: dict[str, UserTier] = {}

        # 24h dynamic timeline runtime state (Phase 3):
        # - group UMOs observed from non-private chats (IDLE_ROAM GROUP_LURK);
        # - last IDLE_ROAM proactive action timestamp per soul (cooldown gate);
        # - BUSY_TASK completion settler injected into the schedule mutator.
        self._known_group_umos: set[str] = set()
        self._last_idle_roam_ts: dict[str, float] = {}
        # Unread backlog consumption gates:
        # - per-group GROUP_LURK cooldown (avoid re-reading the same group);
        # - per-private-chat catch-up cooldown (avoid double-messaging).
        self._last_group_lurk_ts: dict[str, float] = {}
        self._last_private_catchup_ts: dict[str, float] = {}
        # (soul_id, slot_key) currently being settled; guards the heartbeat / Web API
        # / mutator call sites against double-settling the same block across awaits.
        self._busy_settling: set[tuple[str, str]] = set()
        self.schedule_mutator.busy_settler = self.settle_busy_block

        # ---- v2.8 proactive-message / memory runtime state ----
        # SURF sharing gates: shared video ids + last share timestamp per Soul.
        self._shared_video_ids: dict[str, set[str]] = {}
        self._last_surf_share_ts: dict[str, float] = {}
        # MEMORY_MUSE rotation: busy results already mused (slot keys) and the
        # recently mused memory ids per Soul (ring buffer, keeps the buckets rotating).
        self._mused_busy_keys: dict[str, set[str]] = {}
        self._mused_memory_ids: dict[str, list[int]] = {}
        # v2.12 anti-repetition guard: the last 5 proactive messages per Soul, plus
        # the per-Soul daily IDLE_ROAM counter ({"date": "YYYY-MM-DD", "count": n}).
        self._recent_proactive_messages: dict[str, list[str]] = {}
        self._idle_roam_daily_counts: dict[str, dict[str, Any]] = {}
        # v3.4 Route-then-Write per-target proactive rotation bookkeeping:
        # {soul_id: {target_umo: last_ts}} and
        # {soul_id: {target_umo: {"date": "YYYY-MM-DD", "count": n}}}.
        self._proactive_target_last_ts: dict[str, dict[str, float]] = {}
        self._proactive_target_daily_counts: dict[str, dict[str, dict[str, Any]]] = {}
        # Strong references to background portrait-synthesis jobs.
        self._portrait_tasks: set[asyncio.Task] = set()

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if not self._initialized:
                await self.db.initialize()
                await self.model_hub.load()
                self._initialized = True

    async def initialize(self) -> None:
        """AstrBot Star lifecycle initialization hook."""
        await self._ensure_initialized()
        # v2.13: restore the Pages-owned runtime config (legacy AstrBotConfig is
        # migrated once) before any background task starts using the values.
        config_manager = getattr(self, "config_manager", None)
        if config_manager is not None:
            try:
                await config_manager.load()
                config_manager.bind_change_hook(self._on_runtime_config_changed)
            except Exception as exc:  # noqa: BLE001 - defaults keep the plugin usable
                logger.warning(f"[OnlyYou] runtime config load failed: {exc}")
        try:
            self._heartbeat_wake_event = asyncio.Event()
            self._gc_wake_event = asyncio.Event()
        except Exception:  # noqa: BLE001 - degraded environment without a loop
            self._heartbeat_wake_event = None
            self._gc_wake_event = None
        # v2.8.2: QQ「戳一戳」/ 撤回 / 群文件等 OneBot notice 会被 AstrBot 适配器
        # 转成空文本伪消息事件；标记启动以便线上日志确认过滤器已生效。
        logger.info(
            "[OnlyYou] Ignoring QQ poke/notice pseudo-message events "
            "(OneBot notice/request are not chat input)."
        )
        # v2.8: restore the proactive-message dedupe / cooldown / ★L3 bookkeeping
        # right after the DB is available (defensive: defaults on any failure).
        await self._load_runtime_state()
        # v2.9: Soul deletion cascades per-Soul relationship rows + their cache.
        purge = getattr(
            getattr(self, "user_relation", None), "purge_soul_cache", None
        )
        if callable(purge):
            try:
                self.soul_manager.on_soul_deleted = purge
            except Exception:  # noqa: BLE001 - defensive: optional hook
                pass
        # 表情包按角色级联清理（数据库行 + 磁盘原图目录）。删除角色是异步流程，
        # 因此挂在 SoulManager 的可选异步钩子上（同步钩子无法 safely await DB）。
        sticker_manager = getattr(self, "sticker_manager", None)
        if sticker_manager is not None:
            try:
                self.soul_manager.on_soul_deleted_async = (
                    sticker_manager.delete_soul_stickers
                )
            except Exception as exc:  # noqa: BLE001 - optional hook
                logger.warning(f"[OnlyYou] bind sticker cascade hook failed: {exc}")
        # v2.8: migrate legacy per-UMO bindings into bot-instance (platform) bindings
        # and catch up a missed daily Forgetting GC after a restart.
        try:
            await self.soul_manager.migrate_legacy_umo_bindings()
        except Exception as exc:  # noqa: BLE001 - migration must never block startup
            logger.warning(f"[OnlyYou] legacy umo binding migration failed: {exc}")
        # v2.8.4: upgrade legacy bare user ids (only ``global_uid``) into the
        # canonical ``platform_id:native_uid`` account form, using persisted UMO
        # evidence; ambiguous rows are left for the Pages「关系与群聊」manual repair.
        identity_manager = getattr(self, "user_relation", None)
        identity_migrator = (
            getattr(identity_manager, "migrate_legacy_user_identities", None)
            if identity_manager is not None
            else None
        )
        try:
            identity_stats = (
                await identity_migrator() if callable(identity_migrator) else None
            )
            if isinstance(identity_stats, dict) and identity_stats.get(
                "accounts_converted"
            ):
                logger.info(
                    "[OnlyYou] Migrated %s legacy user platform id(s) into "
                    "platform:uid form (%s user(s) updated).",
                    identity_stats.get("accounts_converted"),
                    identity_stats.get("users_updated"),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] legacy user identity migration failed: {exc}")
        # v2.12: fold legacy bare ``memories.user_id`` values (bare platform uid /
        # old display name) into the canonical global identity. Only unambiguous
        # owners are rewritten; ambiguous ones stay for manual repair.
        memory_identity_migrator = (
            getattr(identity_manager, "migrate_legacy_memory_user_ids", None)
            if identity_manager is not None
            else None
        )
        if callable(memory_identity_migrator):
            try:
                memory_identity_stats = await memory_identity_migrator()
                if isinstance(memory_identity_stats, dict) and memory_identity_stats.get(
                    "updated"
                ):
                    logger.info(
                        "[OnlyYou] Folded %s legacy memory row(s) into canonical users.",
                        memory_identity_stats.get("updated"),
                    )
            except Exception as exc:  # noqa: BLE001 - migration must not block startup
                logger.warning(f"[OnlyYou] legacy memory user-id migration failed: {exc}")
        # v2.9: split the legacy global relationship columns into per-Soul
        # ``user_relations`` rows (identity stays in ``users``). Idempotent flag;
        # failure leaves the flag unset so the next startup retries.
        relation_migrator = (
            getattr(identity_manager, "migrate_user_relations", None)
            if identity_manager is not None
            else None
        )
        try:
            if callable(relation_migrator):
                bindings = {}
                soul_ids: list[str] = []
                default_soul_id = ""
                try:
                    bindings = dict(
                        await self.soul_manager.get_platform_bindings() or {}
                    )
                except Exception:  # noqa: BLE001
                    bindings = {}
                try:
                    soul_ids = [
                        str(getattr(soul, "soul_id", "") or "")
                        for soul in (await self.soul_manager.list_souls() or [])
                    ]
                    soul_ids = [item for item in soul_ids if item]
                except Exception:  # noqa: BLE001
                    soul_ids = []
                try:
                    default_soul_id = str(
                        await self.soul_manager.get_default_soul_id() or ""
                    )
                except Exception:  # noqa: BLE001
                    default_soul_id = ""
                if not default_soul_id:
                    # Match runtime routing: ``resolve_soul`` falls back to the latest
                    # Soul when no default_soul_id is configured, so attribute users
                    # without platform evidence to that same Soul.
                    try:
                        fallback = await self.soul_manager.resolve_soul(umo="")
                        default_soul_id = str(
                            getattr(fallback, "soul_id", "") or ""
                        )
                    except Exception:  # noqa: BLE001
                        default_soul_id = ""
                relation_stats = await relation_migrator(
                    bindings, default_soul_id, soul_ids
                )
                if isinstance(relation_stats, dict) and (
                    relation_stats.get("relations_created")
                    or relation_stats.get("skipped")
                ):
                    logger.info(
                        "[OnlyYou] Migrated legacy user relationships into "
                        "per-Soul user_relations: %s",
                        relation_stats,
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] user_relations migration failed: {exc}")
        try:
            await self._maybe_run_scheduled_gc()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] startup Forgetting GC failed: {exc}")
        self.web_api.register_routes()
        self._bg_tasks.append(asyncio.create_task(self._heartbeat_loop()))
        self._bg_tasks.append(asyncio.create_task(self._daily_gc_loop()))
        logger.info("[OnlyYou] Plugin initialized successfully.")

    async def terminate(self) -> None:
        """AstrBot Star lifecycle termination hook."""
        for task in self._bg_tasks:
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
        portrait_tasks = getattr(self, "_portrait_tasks", None)
        if isinstance(portrait_tasks, set):
            for task in list(portrait_tasks):
                if not task.done():
                    task.cancel()
            portrait_tasks.clear()
        try:
            await self.model_hub.dispose()
        except Exception as e:
            logger.warning(f"[OnlyYou] model_hub dispose failed: {e}")
        qzone_client = getattr(self, "qzone_client", None)
        if qzone_client is not None:
            try:
                await qzone_client.close()
            except Exception as e:  # noqa: BLE001 - shutdown must never be blocked
                logger.debug(f"[OnlyYou] qzone client close failed: {e}")
        # v2.8: flush the runtime-state snapshot **before** closing the DB. The
        # persister swallows its own errors, so shutdown is never blocked.
        persister = getattr(self, "_persist_runtime_state", None)
        if callable(persister):
            try:
                await persister()
            except Exception as exc:  # noqa: BLE001 - never break shutdown
                logger.debug(f"[OnlyYou] persist runtime state failed: {exc}")
        await self.db.close()
        logger.info("[OnlyYou] Plugin terminated cleanly.")

    # ==========================================================================
    # v2.8 runtime-state persistence: restart-safe proactive-message bookkeeping
    # ==========================================================================
    async def _load_runtime_state(self) -> None:
        """Restore dedupe / cooldown / ★L3 runtime maps from ``plugin_settings``.

        Only the proactive-message bookkeeping is restored — the **unread backlog
        itself is intentionally in-memory** (a restart clears it, product contract).
        Attribute names and container types stay exactly as in ``__init__``:
        ``dict[str, set[str]]`` / ``dict[str, list[int]]`` / ``dict[str, float]`` /
        ``dict[str, str]``.
        """
        store = getattr(self, "runtime_state_store", None)
        if store is None:
            return
        try:
            snapshot = await store.load()
        except Exception as exc:  # noqa: BLE001 - store.load already swallows
            logger.warning(f"[OnlyYou] load runtime state failed: {exc}")
            return
        if not isinstance(snapshot, dict):
            return

        def _dict_of_sets(attr: str, key: str) -> None:
            mapping = getattr(self, attr, None)
            if not isinstance(mapping, dict):
                mapping = {}
                try:
                    setattr(self, attr, mapping)
                except Exception:  # pragma: no cover - defensive
                    return
            raw = snapshot.get(key)
            if not isinstance(raw, dict):
                return
            for map_key, values in raw.items():
                if not isinstance(map_key, str) or not map_key:
                    continue
                if not isinstance(values, (list, tuple, set)):
                    continue
                cleaned = {
                    str(item) for item in values if isinstance(item, str) and item
                }
                if not cleaned:
                    continue
                current = mapping.get(map_key)
                if not isinstance(current, set):
                    current = set(current) if isinstance(current, (list, tuple)) else set()
                    mapping[map_key] = current
                current.update(cleaned)

        def _dict_of_float(attr: str, key: str) -> None:
            mapping = getattr(self, attr, None)
            if not isinstance(mapping, dict):
                mapping = {}
                try:
                    setattr(self, attr, mapping)
                except Exception:  # pragma: no cover - defensive
                    return
            raw = snapshot.get(key)
            if not isinstance(raw, dict):
                return
            for map_key, value in raw.items():
                if not isinstance(map_key, str) or not map_key:
                    continue
                try:
                    timestamp = float(value)
                except (TypeError, ValueError):
                    continue
                if timestamp > 0:
                    mapping[map_key] = timestamp

        def _dict_of_memory_ids() -> None:
            mapping = getattr(self, "_mused_memory_ids", None)
            if not isinstance(mapping, dict):
                mapping = {}
                try:
                    self._mused_memory_ids = mapping
                except Exception:  # pragma: no cover - defensive
                    return
            raw = snapshot.get("mused_memory_ids")
            if not isinstance(raw, dict):
                return
            for map_key, values in raw.items():
                if not isinstance(map_key, str) or not map_key:
                    continue
                if not isinstance(values, (list, tuple)):
                    continue
                cleaned: list[int] = []
                for value in values:
                    if isinstance(value, bool):
                        continue
                    if isinstance(value, int):
                        memory_id = value
                    elif isinstance(value, float) and value.is_integer():
                        memory_id = int(value)
                    else:
                        continue
                    if memory_id > 0:
                        cleaned.append(memory_id)
                if cleaned:
                    current = mapping.get(map_key)
                    ring = list(current) if isinstance(current, list) else []
                    mapping[map_key] = (
                        ring + cleaned
                    )[-MAX_MUSED_MEMORY_IDS_PER_SOUL:]

        def _recent_proactive() -> None:
            mapping = getattr(self, "_recent_proactive_messages", None)
            if not isinstance(mapping, dict):
                mapping = {}
                try:
                    self._recent_proactive_messages = mapping
                except Exception:  # pragma: no cover - defensive
                    return
            raw = snapshot.get("recent_proactive_messages")
            if not isinstance(raw, dict):
                return
            for soul_key, values in raw.items():
                if not isinstance(soul_key, str) or not soul_key:
                    continue
                if not isinstance(values, (list, tuple)):
                    continue
                cleaned = [
                    str(item).strip() for item in values if isinstance(item, str) and item.strip()
                ]
                if cleaned:
                    mapping[soul_key] = cleaned[
                        -max(
                            1,
                            _plugin_runtime_int(
                                self, "proactive_anti_repeat_count", 5
                            ),
                        ) :
                    ]

        def _idle_roam_daily() -> None:
            mapping = getattr(self, "_idle_roam_daily_counts", None)
            if not isinstance(mapping, dict):
                mapping = {}
                try:
                    self._idle_roam_daily_counts = mapping
                except Exception:  # pragma: no cover - defensive
                    return
            raw = snapshot.get("idle_roam_daily_counts")
            if not isinstance(raw, dict):
                return
            for soul_key, payload in raw.items():
                if not isinstance(soul_key, str) or not soul_key:
                    continue
                if not isinstance(payload, dict):
                    continue
                date_text = str(payload.get("date") or "").strip()
                try:
                    count_value = int(payload.get("count") or 0)
                except (TypeError, ValueError):
                    continue
                if date_text and count_value > 0:
                    mapping[soul_key] = {"date": date_text, "count": count_value}

        def _known_l3() -> None:
            mapping = getattr(self, "_known_l3_umos", None)
            if not isinstance(mapping, dict):
                mapping = {}
                try:
                    self._known_l3_umos = mapping
                except Exception:  # pragma: no cover - defensive
                    return
            raw = snapshot.get("known_l3_umos")
            if not isinstance(raw, dict):
                return
            for uid, umo in raw.items():
                if not isinstance(uid, str) or not uid:
                    continue
                if not isinstance(umo, str) or not umo:
                    continue
                # MRU: a restored target is the most recently seen insertion.
                mapping.pop(uid, None)
                mapping[uid] = umo
            overflow = len(mapping) - MAX_KNOWN_L3_UMOS
            if overflow > 0:
                for stale_uid in list(mapping.keys())[:overflow]:
                    mapping.pop(stale_uid, None)

        def _nested_float_map(attr: str, key: str) -> None:
            """Restore ``{soul_id: {target_umo: timestamp}}`` (7-day TTL clamp)."""
            mapping = getattr(self, attr, None)
            if not isinstance(mapping, dict):
                mapping = {}
                try:
                    setattr(self, attr, mapping)
                except Exception:  # pragma: no cover - defensive
                    return
            raw = snapshot.get(key)
            if not isinstance(raw, dict):
                return
            now = time.time()
            min_ts = now - 7 * 24 * 60 * 60
            for soul_key, payload in raw.items():
                if not isinstance(soul_key, str) or not soul_key:
                    continue
                if not isinstance(payload, dict):
                    continue
                cleaned: dict[str, float] = {}
                for target, value in payload.items():
                    if not isinstance(target, str) or not target:
                        continue
                    try:
                        timestamp = float(value)
                    except (TypeError, ValueError):
                        continue
                    if timestamp <= 0 or timestamp < min_ts:
                        continue
                    if timestamp > now:
                        timestamp = now
                    cleaned[target] = timestamp
                if cleaned:
                    current = mapping.get(soul_key)
                    merged = dict(current) if isinstance(current, dict) else {}
                    merged.update(cleaned)
                    mapping[soul_key] = merged

        def _nested_daily_map(attr: str, key: str) -> None:
            """Restore ``{soul_id: {target_umo: {"date", "count"}}}``."""
            mapping = getattr(self, attr, None)
            if not isinstance(mapping, dict):
                mapping = {}
                try:
                    setattr(self, attr, mapping)
                except Exception:  # pragma: no cover - defensive
                    return
            raw = snapshot.get(key)
            if not isinstance(raw, dict):
                return
            for soul_key, payload in raw.items():
                if not isinstance(soul_key, str) or not soul_key:
                    continue
                if not isinstance(payload, dict):
                    continue
                cleaned: dict[str, dict[str, Any]] = {}
                for target, entry in payload.items():
                    if not isinstance(target, str) or not target:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    date_text = str(entry.get("date") or "").strip()
                    try:
                        count_value = int(entry.get("count") or 0)
                    except (TypeError, ValueError):
                        continue
                    if date_text and count_value > 0:
                        cleaned[target] = {"date": date_text, "count": count_value}
                if cleaned:
                    current = mapping.get(soul_key)
                    merged = dict(current) if isinstance(current, dict) else {}
                    merged.update(cleaned)
                    mapping[soul_key] = merged

        try:
            _dict_of_sets("_shared_video_ids", "shared_video_ids")
            _dict_of_sets("_mused_busy_keys", "mused_busy_keys")
            _dict_of_memory_ids()
            for attr, key in (
                ("_last_surf_share_ts", "last_surf_share_ts"),
                ("_last_idle_roam_ts", "last_idle_roam_ts"),
                ("_last_group_lurk_ts", "last_group_lurk_ts"),
                ("_last_private_catchup_ts", "last_private_catchup_ts"),
            ):
                _dict_of_float(attr, key)
            _known_l3()
            _recent_proactive()
            _idle_roam_daily()
            _nested_float_map(
                "_proactive_target_last_ts", "proactive_target_last_ts"
            )
            _nested_daily_map(
                "_proactive_target_daily_counts", "proactive_target_daily_counts"
            )
        except Exception as exc:  # noqa: BLE001 - a dirty snapshot must not block boot
            logger.warning(f"[OnlyYou] restore runtime state failed: {exc}")

    async def _persist_runtime_state(self) -> None:
        """Snapshot the in-memory runtime bookkeeping into ``plugin_settings``.

        Best-effort by contract: the store normalizes + swallows errors, and this
        method also guards the snapshot assembly so call sites never need a try.
        """

        def _string_list_map(attr: str) -> dict[str, list[str]]:
            raw = getattr(self, attr, None)
            result: dict[str, list[str]] = {}
            if not isinstance(raw, dict):
                return result
            for map_key, values in raw.items():
                if not isinstance(map_key, str) or not map_key:
                    continue
                if not isinstance(values, (set, list, tuple)):
                    continue
                cleaned = [
                    str(item) for item in values if isinstance(item, str) and item
                ]
                if cleaned:
                    result[map_key] = cleaned
            return result

        def _memory_id_map() -> dict[str, list[int]]:
            raw = getattr(self, "_mused_memory_ids", None)
            result: dict[str, list[int]] = {}
            if not isinstance(raw, dict):
                return result
            for map_key, values in raw.items():
                if not isinstance(map_key, str) or not map_key:
                    continue
                if not isinstance(values, (list, tuple)):
                    continue
                cleaned: list[int] = []
                for value in values:
                    if isinstance(value, bool):
                        continue
                    try:
                        memory_id = int(value)
                    except (TypeError, ValueError):
                        continue
                    if memory_id > 0:
                        cleaned.append(memory_id)
                if cleaned:
                    result[map_key] = cleaned
            return result

        def _float_map(attr: str) -> dict[str, float]:
            raw = getattr(self, attr, None)
            result: dict[str, float] = {}
            if not isinstance(raw, dict):
                return result
            for map_key, value in raw.items():
                if not isinstance(map_key, str) or not map_key:
                    continue
                try:
                    timestamp = float(value)
                except (TypeError, ValueError):
                    continue
                if timestamp > 0:
                    result[map_key] = timestamp
            return result

        def _string_map(attr: str) -> dict[str, str]:
            raw = getattr(self, attr, None)
            result: dict[str, str] = {}
            if not isinstance(raw, dict):
                return result
            for map_key, value in raw.items():
                if not isinstance(map_key, str) or not map_key:
                    continue
                if isinstance(value, str) and value:
                    result[map_key] = value
            return result

        def _recent_proactive_map() -> dict[str, list[str]]:
            raw = getattr(self, "_recent_proactive_messages", None)
            result: dict[str, list[str]] = {}
            if not isinstance(raw, dict):
                return result
            for soul_key, values in raw.items():
                if not isinstance(soul_key, str) or not soul_key:
                    continue
                if not isinstance(values, (list, tuple)):
                    continue
                cleaned = [
                    str(item).strip() for item in values if isinstance(item, str) and item.strip()
                ]
                if cleaned:
                    result[soul_key] = cleaned[
                        -max(
                            1,
                            _plugin_runtime_int(
                                self, "proactive_anti_repeat_count", 5
                            ),
                        ) :
                    ]
            return result

        def _idle_roam_daily_map() -> dict[str, dict[str, Any]]:
            raw = getattr(self, "_idle_roam_daily_counts", None)
            result: dict[str, dict[str, Any]] = {}
            if not isinstance(raw, dict):
                return result
            for soul_key, payload in raw.items():
                if not isinstance(soul_key, str) or not soul_key:
                    continue
                if not isinstance(payload, dict):
                    continue
                date_text = str(payload.get("date") or "").strip()
                try:
                    count_value = int(payload.get("count") or 0)
                except (TypeError, ValueError):
                    continue
                if date_text and count_value > 0:
                    result[soul_key] = {"date": date_text, "count": count_value}
            return result

        def _nested_float_payload(attr: str) -> dict[str, dict[str, float]]:
            raw = getattr(self, attr, None)
            result: dict[str, dict[str, float]] = {}
            if not isinstance(raw, dict):
                return result
            now = time.time()
            min_ts = now - 7 * 24 * 60 * 60
            for soul_key, payload in raw.items():
                if not isinstance(soul_key, str) or not soul_key:
                    continue
                if not isinstance(payload, dict):
                    continue
                cleaned: dict[str, float] = {}
                for target, value in payload.items():
                    if not isinstance(target, str) or not target:
                        continue
                    try:
                        timestamp = float(value)
                    except (TypeError, ValueError):
                        continue
                    if timestamp <= 0 or timestamp < min_ts:
                        continue
                    if timestamp > now:
                        timestamp = now
                    cleaned[target] = timestamp
                if cleaned:
                    result[soul_key] = cleaned
            return result

        def _nested_daily_payload(attr: str) -> dict[str, dict[str, dict[str, Any]]]:
            raw = getattr(self, attr, None)
            result: dict[str, dict[str, dict[str, Any]]] = {}
            if not isinstance(raw, dict):
                return result
            for soul_key, payload in raw.items():
                if not isinstance(soul_key, str) or not soul_key:
                    continue
                if not isinstance(payload, dict):
                    continue
                cleaned: dict[str, dict[str, Any]] = {}
                for target, entry in payload.items():
                    if not isinstance(target, str) or not target:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    date_text = str(entry.get("date") or "").strip()
                    try:
                        count_value = int(entry.get("count") or 0)
                    except (TypeError, ValueError):
                        continue
                    if date_text and count_value > 0:
                        cleaned[target] = {"date": date_text, "count": count_value}
                if cleaned:
                    result[soul_key] = cleaned
            return result

        store = getattr(self, "runtime_state_store", None)
        if store is None:
            return
        try:
            snapshot = {
                "version": 1,
                "shared_video_ids": _string_list_map("_shared_video_ids"),
                "mused_busy_keys": _string_list_map("_mused_busy_keys"),
                "mused_memory_ids": _memory_id_map(),
                "last_surf_share_ts": _float_map("_last_surf_share_ts"),
                "last_idle_roam_ts": _float_map("_last_idle_roam_ts"),
                "last_group_lurk_ts": _float_map("_last_group_lurk_ts"),
                "last_private_catchup_ts": _float_map("_last_private_catchup_ts"),
                "known_l3_umos": _string_map("_known_l3_umos"),
                "recent_proactive_messages": _recent_proactive_map(),
                "idle_roam_daily_counts": _idle_roam_daily_map(),
                "proactive_target_last_ts": _nested_float_payload(
                    "_proactive_target_last_ts"
                ),
                "proactive_target_daily_counts": _nested_daily_payload(
                    "_proactive_target_daily_counts"
                ),
            }
            await store.save(snapshot)
        except Exception as exc:  # noqa: BLE001 - persistence is best-effort only
            logger.debug(f"[OnlyYou] persist runtime state failed: {exc}")

    # ==========================================================================
    # 0. BUSY_TASK 每日随机完成结果结算 + IDLE_ROAM 空闲游荡主动行为 (Phase 3)
    # ==========================================================================
    def _latest_l3_umo(self, allowed_platforms: Any = None) -> str:
        """Return the most recently seen ★L3 private-chat UMO (empty if none)."""
        try:
            values = list(self._known_l3_umos.values())
        except Exception:
            return ""
        for umo in reversed(values):
            if _umo_in_platform_scope(str(umo or ""), allowed_platforms=allowed_platforms):
                return str(umo or "")
        return ""

    @staticmethod
    def _umo_is_group(umo: Any) -> bool:
        """``platform:GroupMessage:session`` -> True; private sessions -> False."""
        text = str(umo or "").strip()
        if not text:
            return False
        parts = text.split(":", 2)
        if len(parts) < 2:
            return False
        return "group" in parts[1].strip().lower()

    def _uid_for_private_umo(self, umo: Any) -> str:
        """Resolve the user id behind a private-chat UMO (best effort, ``""``)."""
        clean = str(umo or "").strip()
        if not clean:
            return ""
        try:
            for uid, value in self._known_l3_umos.items():
                if str(value or "") == clean:
                    return str(uid)
        except Exception:  # noqa: BLE001 - detection must never break the action
            pass
        parts = clean.split(":", 2)
        session = parts[2] if len(parts) >= 3 else ""
        if session and "!" not in session and ":" not in session:
            # aiocqhttp private UMO carries the native uid as its last segment.
            return session
        return ""

    async def _group_proactive_enabled(self, umo: Any) -> bool:
        """Whether the group's profile allows **proactive** messages (default True)."""
        manager = getattr(self, "user_relation", None)
        getter = getattr(manager, "get_group", None) if manager is not None else None
        if not callable(getter):
            return True
        try:
            group = getter(str(umo or "").strip())
            if inspect.isawaitable(group):
                group = await group
        except Exception as exc:  # noqa: BLE001 - default allow on lookup failure
            logger.debug(f"[OnlyYou] group proactive lookup failed: {exc}")
            return True
        if group is None:
            return True
        return bool(getattr(group, "proactive_enabled", True))

    async def _user_proactive_enabled(self, soul: Any, user_uid: Any) -> bool:
        """Whether this Soul may proactively message ``user_uid`` (default True)."""
        uid = str(user_uid or "").strip()
        if not uid:
            return True
        manager = getattr(self, "user_relation", None)
        getter = getattr(manager, "get_user", None) if manager is not None else None
        if not callable(getter):
            return True
        soul_id = str(getattr(soul, "soul_id", "") or "")
        profile = None
        try:
            profile = getter(uid, soul_id=soul_id) if soul_id else getter(uid)
            if inspect.isawaitable(profile):
                profile = await profile
        except TypeError:  # partial manager without the v2.9 ``soul_id`` keyword
            try:
                profile = getter(uid)
                if inspect.isawaitable(profile):
                    profile = await profile
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] user proactive lookup failed: {exc}")
                return True
        except Exception as exc:  # noqa: BLE001 - default allow on lookup failure
            logger.debug(f"[OnlyYou] user proactive lookup failed: {exc}")
            return True
        if profile is None:
            return True
        return bool(getattr(profile, "proactive_enabled", True))

    async def _proactive_target_allowed(
        self, soul: Any, umo: Any, user_uid: Any = ""
    ) -> bool:
        """v2.11: per-session "allow proactive messages" decision (default True).

        Groups consult ``GroupProfile.proactive_enabled``; private chats consult the
        per-Soul ``user_relations.proactive_enabled`` of the target user. Only
        bot-initiated messages are gated — passive replies are never affected.
        """
        clean = str(umo or "").strip()
        if not clean:
            return True
        if self._umo_is_group(clean):
            return await self._group_proactive_enabled(clean)
        uid = str(user_uid or "").strip() or self._uid_for_private_umo(clean)
        return await self._user_proactive_enabled(soul, uid)

    async def _latest_allowed_l3_umo(
        self, soul: Any, allowed_platforms: Any = None
    ) -> str:
        """Most recent ★L3 private UMO whose proactive switch is still enabled."""
        try:
            items = list(self._known_l3_umos.items())
        except Exception:  # noqa: BLE001
            return ""
        for uid, umo in reversed(items):
            candidate = str(umo or "")
            if not candidate or not _umo_in_platform_scope(
                candidate, allowed_platforms=allowed_platforms
            ):
                continue
            if await self._user_proactive_enabled(soul, str(uid)):
                return candidate
        return ""

    def _surf_share_cfg(self) -> dict[str, Any]:
        """Current ``surfing_config`` group (never raises)."""
        try:
            return dict(self.config.get("surfing_config") or {})
        except Exception:  # noqa: BLE001 - duck-typed config in tests
            return {}

    @staticmethod
    def _cfg_bool_value(value: Any, default: bool) -> bool:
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

    @staticmethod
    def _topic_terms(text: str) -> list[str]:
        """Small token set used to match a video against a group's recent chatter."""
        raw = str(text or "")
        terms: list[str] = []
        for token in re.split(r"[\s,，。！？!?、/|:：;；\-—~～()（）\[\]【】\"'“”‘’]+", raw):
            token = token.strip()
            if len(token) >= 2 and token not in terms:
                terms.append(token)
        return terms[:20]

    async def _pick_surf_share_target(
        self,
        soul: Any,
        review: Any = None,
        allowed_platforms: Any = None,
        blocked_platforms: Any = None,
    ) -> str:
        """Pick where a surfed video is shared (v3.4, no L3 priority).

        Uses the same eligible proactive pool as IDLE_ROAM (bound platform scope,
        proactive enabled, per-target cooldown + daily cap; private L2/L3 recent
        chats, plus active groups when ``surf_share_allow_groups`` is on) and
        rotates by LRU (oldest last-sent target; topic overlap breaks ties).
        An empty pool logs a warning and returns ``""`` — no latest-L3 fallback.
        """
        cfg = self._surf_share_cfg()
        allow_groups = self._cfg_bool_value(
            cfg.get("surf_share_allow_groups", False), False
        )
        target = await _select_proactive_target(
            self,
            soul,
            allowed_platforms=allowed_platforms,
            blocked_platforms=blocked_platforms,
            allow_groups=allow_groups,
            review=review,
        )
        if target is None or not target.get("umo"):
            logger.warning(
                "[OnlyYou] SURF share skipped: no eligible proactive target; "
                "skipped without fallback"
            )
            return ""
        target_umo = str(target.get("umo") or "")
        logger.info(
            f"[OnlyYou] SURF share target = {target_umo} "
            f"(LRU rotation, topic overlap={int(target.get('overlap') or 0)})"
        )
        return target_umo

    def _surfing_enabled(self, soul: Any) -> bool:
        """Per-Soul cyber-surfing switch (``settings.surfing_enabled``, default True)."""
        try:
            return bool(getattr(soul, "surfing_enabled", True))
        except Exception:
            return True

    async def clear_platform_memory_state(self, platform_id: str) -> dict[str, int]:
        """Drop all **in-memory** chat state of one bot instance (Soul unbind).

        Persisted data (SQLite memories / users / surfing_history) is untouched.
        """
        clean = str(platform_id or "").strip()
        stats: dict[str, int] = {
            "windows": 0,
            "evicted": 0,
            "unread": 0,
            "messages": 0,
            "groups": 0,
            "l3": 0,
            "caches": 0,
        }
        if not clean:
            return stats
        prefix = f"{clean}:"

        clearer = getattr(self.session_buffer, "clear_platform_memory", None)
        if callable(clearer):
            try:
                raw = clearer(clean) or {}
                for key in ("windows", "evicted", "unread", "messages"):
                    stats[key] = int(raw.get(key, 0) or 0)
            except Exception as exc:  # noqa: BLE001 - unbind must never crash
                logger.warning(f"[OnlyYou] clear_platform_memory failed: {exc}")

        for attr in ("_last_group_lurk_ts", "_last_private_catchup_ts"):
            mapping = getattr(self, attr, None)
            if isinstance(mapping, dict):
                doomed = [key for key in mapping.keys() if str(key).startswith(prefix)]
                for key in doomed:
                    mapping.pop(key, None)
                stats["caches"] += len(doomed)

        # v3.4: per-target proactive rotation bookkeeping keyed by target UMO.
        for attr in (
            "_proactive_target_last_ts",
            "_proactive_target_daily_counts",
        ):
            nested = getattr(self, attr, None)
            if not isinstance(nested, dict):
                continue
            for soul_key, payload in list(nested.items()):
                if not isinstance(payload, dict):
                    continue
                doomed_targets = [
                    key for key in payload.keys() if str(key).startswith(prefix)
                ]
                for key in doomed_targets:
                    payload.pop(key, None)
                stats["caches"] += len(doomed_targets)
                if not payload:
                    nested.pop(soul_key, None)

        # v2.10: the read-air probability gate keeps a rolling hourly budget per UMO.
        reader = getattr(self, "atmosphere_reader", None)
        gate_clearer = getattr(reader, "clear_gate_budget", None)
        if callable(gate_clearer):
            try:
                stats["caches"] += int(gate_clearer(platform_id=clean) or 0)
            except Exception as exc:  # noqa: BLE001 - unbind must never crash
                logger.debug(f"[OnlyYou] clear reply-gate budget failed: {exc}")

        l3 = getattr(self, "_known_l3_umos", None)
        if isinstance(l3, dict):
            doomed_l3 = [key for key, value in l3.items() if str(value).startswith(prefix)]
            for key in doomed_l3:
                l3.pop(key, None)
            stats["l3"] = len(doomed_l3)

        groups = getattr(self, "_known_group_umos", None)
        if isinstance(groups, set):
            doomed_groups = [umo for umo in list(groups) if str(umo).startswith(prefix)]
            for umo in doomed_groups:
                groups.discard(umo)
            stats["groups"] = len(doomed_groups)

        if stats["windows"] or stats["unread"] or stats["groups"]:
            logger.info(f"[OnlyYou] Cleared platform memory of {clean}: {stats}")
        # v2.8: keep the persisted snapshot in sync so the cleared ★L3 targets /
        # cooldowns cannot resurrect after a restart (unbind semantics).
        persister = getattr(self, "_persist_runtime_state", None)
        if callable(persister):
            try:
                await persister()
            except Exception as exc:  # noqa: BLE001 - never break the unbind flow
                logger.debug(f"[OnlyYou] persist runtime state failed: {exc}")
        return stats

    async def _maybe_run_scheduled_gc(self) -> dict[str, int]:
        """Persisted daily Forgetting GC + realtime T1 trimming (restart safe)."""
        stats: dict[str, int] = {
            "gc_ran": 0,
            "deleted_expired": 0,
            "deleted_overflow": 0,
            "deleted_tier1": 0,
            "deleted_tier2": 0,
            "decayed_tier2": 0,
            "promoted_to_tier3": 0,
            "surf_history_trimmed": 0,
        }
        cleaner = getattr(self.memory_manager, "cleanup_tier1", None)
        if callable(cleaner):
            try:
                trimmed = await cleaner()
                if isinstance(trimmed, dict):
                    for key in ("deleted_expired", "deleted_overflow"):
                        stats[key] = int(trimmed.get(key, 0) or 0)
            except Exception as exc:  # noqa: BLE001 - never break the heartbeat
                logger.warning(f"[OnlyYou] realtime T1 cleanup failed: {exc}")

        today = datetime.now().strftime("%Y-%m-%d")
        last_date = ""
        try:
            last_date = str(await self.db.get_setting("last_forgetting_gc_date", "") or "")
        except Exception:
            last_date = ""
        if last_date == today:
            return stats

        runner = getattr(self.memory_manager, "run_forgetting_gc", None)
        if callable(runner):
            try:
                full = await runner()
                if isinstance(full, dict):
                    for key in (
                        "deleted_tier1",
                        "deleted_tier2",
                        "decayed_tier2",
                        "promoted_to_tier3",
                    ):
                        stats[key] = int(full.get(key, 0) or 0)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[OnlyYou] daily Forgetting GC failed: {exc}")
        # v2.13: cap each Soul's surf history (`surf_history_max_per_soul`).
        surfing_pipeline = getattr(self, "surfing_pipeline", None)
        trimmer = getattr(surfing_pipeline, "trim_history", None)
        if callable(trimmer):
            try:
                trimmed = await trimmer(
                    max_per_soul=max(
                        30, _plugin_runtime_int(self, "surf_history_max_per_soul", 200)
                    )
                )
                if isinstance(trimmed, int):
                    stats["surf_history_trimmed"] = trimmed
            except Exception as exc:  # noqa: BLE001 - never break the heartbeat
                logger.warning(f"[OnlyYou] surf history trim failed: {exc}")
        stats["gc_ran"] = 1
        try:
            await self.db.set_setting("last_forgetting_gc_date", today)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] persist forgetting gc date failed: {exc}")
        return stats

    def _idle_roam_cooldown_seconds(self) -> int:
        """IDLE_ROAM proactive-action cooldown in seconds (`idle_roam_cooldown_minutes`)."""
        try:
            minutes = int(
                (self.config.get("roguelite_schedule_config") or {}).get(
                    "idle_roam_cooldown_minutes", 120
                )
            )
        except (TypeError, ValueError, AttributeError):
            minutes = 120
        return max(0, minutes) * 60

    def _roguelite_setting(self, key: str, default: Any) -> Any:
        try:
            return (self.config.get("roguelite_schedule_config") or {}).get(key, default)
        except (AttributeError, TypeError):
            return default

    # ------------------------------------------------------------------
    # v2.13 centralized runtime config helpers (Pages「设置」page)
    # ------------------------------------------------------------------
    _CONFIG_MISSING = object()

    def _runtime_setting(self, key: str, default: Any = None) -> Any:
        """Read one runtime config field (Pages-owned; legacy dict fallback)."""
        manager = getattr(self, "config_manager", None)
        if manager is not None:
            try:
                value = manager.get(key, self._CONFIG_MISSING)
                if value is not self._CONFIG_MISSING:
                    return value
            except Exception:  # noqa: BLE001 - fake plugins in tests have no manager
                pass
        try:
            for group in (self.config or {}).values():
                if isinstance(group, dict) and key in group:
                    return group[key]
        except (AttributeError, TypeError):
            pass
        return default

    def _runtime_int(self, key: str, default: int) -> int:
        try:
            return int(self._runtime_setting(key, default))
        except (TypeError, ValueError):
            return int(default)

    def _runtime_float(self, key: str, default: float) -> float:
        try:
            return float(self._runtime_setting(key, default))
        except (TypeError, ValueError):
            return float(default)

    def _runtime_bool(self, key: str, default: bool = True) -> bool:
        value = self._runtime_setting(key, default)
        if isinstance(value, str):
            return value.strip().lower() not in ("0", "false", "off", "no", "")
        return bool(value)

    def _heartbeat_interval_seconds(self) -> int:
        """Background heartbeat period (`heartbeat_interval_minutes`, 5~60)."""
        minutes = max(5, min(60, _plugin_runtime_int(self, "heartbeat_interval_minutes", 15)))
        return minutes * 60

    def _gc_interval_seconds(self) -> int:
        """Forgetting-GC / surf-history trim period (`gc_check_interval_hours`)."""
        hours = max(1, min(168, _plugin_runtime_int(self, "gc_check_interval_hours", 24)))
        return hours * 3600

    async def _on_runtime_config_changed(self, changed: Any = None) -> None:
        """Hot-reload hook fired after Pages「设置」saves / resets config."""
        wake = getattr(self, "_heartbeat_wake_event", None)
        if wake is not None:
            try:
                wake.set()
            except Exception:  # noqa: BLE001 - never break saving
                pass
        gc_wake = getattr(self, "_gc_wake_event", None)
        if gc_wake is not None:
            try:
                gc_wake.set()
            except Exception:  # noqa: BLE001
                pass
        for attr in (
            "deck_engine",
            "schedule_mutator",
            "user_relation",
            "memory_manager",
            "session_buffer",
            "context_budget",
            "atmosphere_reader",
            "surfing_pipeline",
        ):
            module = getattr(self, attr, None)
            hook = getattr(module, "reload_config", None)
            if not callable(hook):
                continue
            try:
                result = hook()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - one module must not block others
                logger.warning(f"[OnlyYou] reload_config failed for {attr}: {exc}")
        logger.info("[OnlyYou] Runtime config hot-reloaded (%s).", changed or [])

    def _group_lurk_cooldown_seconds(self) -> int:
        """Per-group GROUP_LURK cooldown (`unread_group_cooldown_minutes`, default 60)."""
        try:
            minutes = int(self._roguelite_setting("unread_group_cooldown_minutes", 60))
        except (TypeError, ValueError):
            minutes = 60
        return max(0, minutes) * 60

    def _private_catchup_cooldown_seconds(self) -> int:
        """Per-private-chat catch-up cooldown (`unread_private_cooldown_minutes`, default 60)."""
        try:
            minutes = int(
                self._roguelite_setting("unread_private_cooldown_minutes", 60)
            )
        except (TypeError, ValueError):
            minutes = 60
        return max(0, minutes) * 60

    def _unread_private_reply_enabled(self) -> bool:
        value = self._roguelite_setting("unread_private_reply_enabled", True)
        if isinstance(value, str):
            return value.strip().lower() not in ("0", "false", "off", "no")
        return bool(value)

    @staticmethod
    def _fallback_busy_completion(
        task_title: str, progress: int, interrupted_by: str = ""
    ) -> str:
        """Neutral random 4-flavor fallback when the completion LLM is unavailable.

        v3.4 scene boundaries: ``interrupted_by`` is accepted for signature
        compatibility but never appears in the text — this string becomes a
        public-safe Tier 1 memory / Qzone source.
        """
        title = (task_title or "手头的事").strip() or "手头的事"
        if progress < 100:
            templates = [
                f"{title}刚做到一半就被人叫走打断了，心里有点痒痒的，回头还得接着弄",
                f"本来在{title}，临时有事被打断，进度停在{progress}%有点不甘心",
                f"{title}做到{progress}%只好先放下，杯子里的水都还没喝完，临时有事就先忙别的去了",
                f"差一点点就能把{title}收尾了，被人叫走一打岔全乱套，回头再收拾吧",
            ]
        else:
            templates = [
                f"总算把{title}弄完了，中途差点把水杯碰翻，好险",
                f"{title}磕磕绊绊搞定了，窗外刚好下过一阵雨，回过神来天都暗了",
                f"花了小半天把{title}做完，最后发现有个小地方要返工，气死",
                f"{title}终于收尾，顺手奖励自己一颗糖，甜得值了",
            ]
        return random.choice(templates)

    async def settle_busy_block(
        self,
        soul: Any,
        run: Any,
        block: Any,
        progress_pct: int = 100,
        interrupted_by: str = "",
    ) -> str:
        """Settle one ``BUSY_TASK`` block: today's random one-line completion result.

        Called from the heartbeat / Web API lazy settlement and from
        ``BoundedScheduleMutator._execute_mutation`` (``busy_settler`` injection) when a
        busy block is interrupted halfway. The result is persisted on the block
        (``completion_result`` + ``busy_settled``) and written into Tier 1 memory.
        """
        settle_key: tuple[str, str] = ("", "")
        inflight: Optional[set[tuple[str, str]]] = None
        try:
            if block is None or run is None:
                return ""
            if getattr(block, "busy_settled", False):
                return str(getattr(block, "completion_result", "") or "")

            # Guard against double settlement: the LLM await below is an interleaving
            # point for the heartbeat sweep / Web API lazy settle / mutator settler.
            settle_key = (
                str(getattr(soul, "soul_id", "") or ""),
                str(getattr(block, "slot_key", "") or ""),
            )
            inflight = getattr(self, "_busy_settling", None)
            if inflight is not None:
                if settle_key in inflight:
                    return ""
                inflight.add(settle_key)

            try:
                progress = max(0, min(100, int(progress_pct)))
            except (TypeError, ValueError):
                progress = 100
            interrupted_uid = str(interrupted_by or "").strip() or str(
                getattr(block, "interrupted_by_uid", "") or ""
            ).strip()
            # Audit-only: the uid stays on the block and never enters the prompt,
            # completion_result or the public Tier 1 memory.
            if interrupted_uid:
                try:
                    block.interrupted_by_uid = interrupted_uid
                except Exception:  # pragma: no cover - stub tolerance
                    pass
            status_desc = (
                "顺利100%完成"
                if progress >= 100
                else f"做到{progress}%时临时有事被打断了"
            )
            block_title = str(getattr(block, "title", "") or "").strip() or "手头的事"

            prompt = BUSY_TASK_COMPLETION_PROMPT.format(
                soul_name=getattr(soul, "name", "") or "她",
                archetype=getattr(soul, "archetype", "") or "普通网友",
                task_title=block_title,
                progress_pct=progress,
                status_desc=status_desc,
                today_date=datetime.now().strftime("%Y-%m-%d"),
            )
            try:
                data = await self.model_hub.call_llm_json(
                    prompt=prompt,
                    role="main",
                    default=None,
                    timeout=BUSY_SETTLEMENT_LLM_TIMEOUT_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 - fall back to templates
                logger.warning(f"[OnlyYou] busy completion LLM failed: {exc}")
                data = None

            completion_memory = ""
            keywords = ""
            if isinstance(data, dict):
                completion_memory = str(data.get("completion_memory") or "").strip()
                keywords = str(data.get("keywords") or "").strip()
            if not completion_memory:
                completion_memory = self._fallback_busy_completion(
                    block_title, progress, interrupted_uid
                )
            completion_memory = completion_memory[:60]
            if not keywords:
                keywords = f"繁忙,{block_title}"

            block.completion_result = completion_memory
            block.busy_settled = True
            await self.deck_engine.save_run(run)

            try:
                add_kwargs = {
                    "soul_id": soul.soul_id,
                    "content": completion_memory,
                    "keywords": keywords,
                    "importance": 4,
                    "memory_tier": 1,
                    "visibility": "public_safe",
                    "source_umo": "",
                }
                try:
                    await self.memory_manager.add_memory(**add_kwargs)
                except TypeError:
                    # Minimal stubs predating visibility support.
                    add_kwargs.pop("visibility", None)
                    add_kwargs.pop("source_umo", None)
                    await self.memory_manager.add_memory(**add_kwargs)
            except Exception as exc:  # noqa: BLE001 - never break the mutator/heartbeat
                logger.warning(f"[OnlyYou] busy completion memory write failed: {exc}")
            if inflight is not None:
                inflight.discard(settle_key)
            return completion_memory
        except Exception as exc:  # noqa: BLE001 - must never break mutator/heartbeat
            if inflight is not None:
                try:
                    inflight.discard(settle_key)
                except Exception:  # pragma: no cover - defensive
                    pass
            logger.warning(f"[OnlyYou] settle_busy_block failed: {exc}")
            return ""

    async def _settle_finished_busy_blocks(
        self, soul: Any, run: Any, now_dt: Optional[datetime] = None
    ) -> list[str]:
        """Settle every finished-but-unsettled ``BUSY_TASK`` block of today's run."""
        results: list[str] = []
        try:
            now = now_dt or datetime.now()
            now_hour = now.hour + now.minute / 60.0 + now.second / 3600.0
            for slot in list(getattr(run, "slots", None) or []):
                try:
                    action = ActionType.coerce(getattr(slot, "action_type", None), None)
                    state = getattr(slot, "state", None)
                    if action != ActionType.BUSY_TASK and state != BotState.BUSY:
                        continue
                    if getattr(slot, "busy_settled", False):
                        continue
                    end_hour = float(getattr(slot, "end_hour", 24.0))
                    if end_hour > now_hour:
                        continue
                    text = await self.settle_busy_block(
                        soul, run, slot, progress_pct=100
                    )
                    if text:
                        results.append(text)
                except Exception as exc:  # noqa: BLE001 - one bad block must not stop the loop
                    logger.warning(
                        f"[OnlyYou] settle finished busy block failed: {exc}"
                    )
        except Exception as exc:  # noqa: BLE001 - never break the heartbeat/web API
            logger.warning(f"[OnlyYou] _settle_finished_busy_blocks failed: {exc}")
        return results

    async def _pick_group_unread_candidate(
        self,
        allowed_platforms: Any = None,
        blocked_platforms: Any = None,
        soul_id: str = "",
    ) -> Optional[tuple[str, list[Any], str]]:
        """Pick the group with the most / freshest **unread backlog**.

        "Unread" = user messages blocked by the three-state gate while the bot was
        unavailable (RESTING: all tiers / BUSY: L1). Messages the atmosphere model
        judged as IGNORE are read and never enter the backlog.
        """
        now = time.time()
        cooldown = self._group_lurk_cooldown_seconds()
        try:
            chats = self.session_buffer.list_unread_chats(
                private=False, limit=_plugin_runtime_int(self, "group_lurk_scan_limit", 10)
            )
        except Exception as exc:  # noqa: BLE001 - never break the heartbeat
            logger.warning(f"[OnlyYou] list_unread_chats failed: {exc}")
            chats = []
        candidates: list[tuple[str, list[Any], str]] = []
        for umo, batch in chats:
            if not umo or umo == "default_umo" or not batch:
                continue
            if not _umo_in_platform_scope(
                umo,
                allowed_platforms=allowed_platforms,
                blocked_platforms=blocked_platforms,
            ):
                continue
            if cooldown > 0 and (now - self._last_group_lurk_ts.get(umo, 0.0)) < cooldown:
                continue
            # v2.11: a group whose profile disables proactive messages is skipped
            # entirely so it cannot starve other eligible groups.
            if not await self._group_proactive_enabled(umo):
                continue
            try:
                transcript = self.session_buffer.get_window_transcript(
                    umo,
                    max_turns=_plugin_runtime_int(self, "group_lurk_transcript_turns", 12),
                )
            except Exception:
                transcript = "（暂无近期对话）"
            candidates.append((umo, batch, transcript))
        if not candidates:
            return None
        candidates.sort(
            key=lambda item: (
                -len(item[1]),
                -float(getattr(item[1][-1], "timestamp", 0.0) or 0.0),
            )
        )
        return candidates[0]

    async def _decide_group_unread_reply(
        self,
        soul: Any,
        run: Any,
        current_slot: Any,
        umo: str,
        batch: list[Any],
        transcript: str,
    ) -> bool:
        """Run the atmosphere/decision model over a group's unread backlog.

        This keeps the "先决策后回复" contract: the bot only chimes in when the
        decision model says REPLY. On LLM failure / malformed output we degrade
        to IGNORE (consume silently) so a broken decision model can never spam.
        """
        if not batch:
            return False
        last = batch[-1]
        try:
            unread_text = self.session_buffer.format_unread_batch(batch)
            window_text = (
                "【未读消息（Bot 当时在休息/忙，没有处理）】\n"
                + unread_text
                + "\n\n【最近群聊窗口】\n"
                + str(transcript or "（暂无近期对话）")
            )
            state_value = getattr(current_slot, "state", BotState.IDLE)
            state_text = (
                state_value.value if isinstance(state_value, BotState) else str(state_value)
            )
            prompt = ATMOSPHERE_EVAL_PROMPT.format(
                soul_name=getattr(soul, "name", "") or "小星",
                soul_archetype=getattr(soul, "archetype", "") or "普通网友",
                soul_summary=self._render_soul_summary(soul),
                current_state=state_text,
                current_slot_title=str(getattr(current_slot, "title", "") or "发呆闲逛"),
                window_transcript=window_text,
                sender_name=str(getattr(last, "sender_name", "") or "群友"),
                sender_id=str(getattr(last, "sender_id", "") or "unknown"),
                user_tier_label=str(
                    getattr(last, "user_tier_label", "") or "L1普通群友"
                ),
                latest_message=str(getattr(last, "content", "") or ""),
                is_direct_mention="否",
                surfing_preferences="、".join(getattr(soul, "surfing_preferences", []) or [])
                or "（无）",
            )
            payload = build_atmosphere_decision_payload(
                soul=soul,
                current_state=state_text,
                current_slot_title=str(
                    getattr(current_slot, "title", "") or "发呆闲逛"
                ),
                window_transcript=window_text,
                sender_name=str(getattr(last, "sender_name", "") or "群友"),
                sender_id=str(getattr(last, "sender_id", "") or "unknown"),
                user_tier_label=str(
                    getattr(last, "user_tier_label", "") or "L1普通群友"
                ),
                latest_message=str(getattr(last, "content", "") or ""),
                is_direct_mention=False,
                surfing_preferences=getattr(soul, "surfing_preferences", []) or [],
                soul_summary=self._render_soul_summary(soul),
            )
            judge = getattr(self.model_hub, "judge_choice", None)
            if callable(judge):
                data = await _hub_judge_choice(
                    self.model_hub, prompt, umo=umo, soul=soul, **payload
                )
            else:  # legacy stub / partial ModelHub
                data = await _hub_call_json(
                    self.model_hub,
                    prompt,
                    role="decision",
                    umo=umo,
                    default=None,
                    soul=soul,
                )
        except Exception as exc:  # noqa: BLE001 - never break the heartbeat
            logger.warning(f"[OnlyYou] group unread decision failed: {exc}")
            return False
        if not isinstance(data, dict):
            logger.info("[OnlyYou] group unread decision: no JSON -> degrade to IGNORE")
            return False
        verdict = getattr(self.model_hub, "verdict_is_reply", None)
        if callable(verdict):
            return bool(verdict(data))
        decision = str(data.get("decision") or "").strip().upper()
        return decision == "REPLY"

    @staticmethod
    def _extract_idle_roam_message(data: Any) -> str:
        """Extract the 30-char-ish proactive message from the roam LLM JSON."""
        if not isinstance(data, dict):
            return ""
        message = str(data.get("message") or "").strip()
        message = message.strip("\"'“”「」")
        return message[:60]

    def _resolve_idle_roam_target(
        self, data: Any, group_hint: str = "", allowed_platforms: Any = None
    ) -> str:
        """Legacy helper kept for test compatibility only.

        v3.4 Route-then-Write selects the target *before* generation, so LLM output
        never redirects a proactive message. Only an explicit ``GROUP_LURK`` group
        hint resolves; the latest-L3 fallback is gone and production never calls
        this method.
        """
        if not isinstance(data, dict) or not group_hint:
            return ""
        target = str(data.get("target") or "").strip().upper()
        if target in ("GROUP", "GROUP_LURK"):
            return group_hint
        return ""

    @staticmethod
    def _pick_memory_muse_material(run: Any, memories: list[Any]) -> list[Any]:
        """Pick 1~2 memories, preferring today's settled BUSY_TASK result memories."""
        settled_texts: list[str] = []
        try:
            for slot in run.settled_busy_results():
                text = str(getattr(slot, "completion_result", "") or "").strip()
                if text:
                    settled_texts.append(text)
        except Exception:
            settled_texts = []
        priority: list[Any] = []
        for memory in memories:
            try:
                is_tier1 = int(getattr(memory, "memory_tier", 0) or 0) == 1
                content = str(getattr(memory, "content", "") or "")
            except Exception:
                continue
            if is_tier1 and any(
                text in content or content in text for text in settled_texts
            ):
                priority.append(memory)
        pool = priority or list(memories or [])
        if not pool:
            return []
        count = 1 if len(pool) <= 1 else 2
        return random.sample(pool, k=count)

    # ==================================================================
    # v2.12 IDLE_ROAM 主动对话节奏 (冷却 / 概率 / 每日上限 / 人设话题)
    # ==================================================================
    def _idle_roam_trigger_probability(self) -> int:
        """Chance (%) that a cooled-down IDLE_ROAM tick actually speaks."""
        try:
            value = int(self._roguelite_setting("idle_roam_trigger_probability", 35))
        except (TypeError, ValueError):
            value = 35
        return max(0, min(100, value))

    def _idle_roam_daily_max(self) -> int:
        """Max proactive IDLE_ROAM messages per Soul per day (0 = unlimited)."""
        try:
            value = int(self._roguelite_setting("idle_roam_daily_max_count", 3))
        except (TypeError, ValueError):
            value = 3
        return max(0, value)

    def _idle_roam_persona_ratio(self) -> int:
        """Share (%) of new-topic (PERSONA_TOPIC) vs memory-muse messages."""
        try:
            value = int(self._roguelite_setting("idle_roam_persona_topic_ratio", 70))
        except (TypeError, ValueError):
            value = 70
        return max(0, min(100, value))

    @staticmethod
    def _idle_roam_day_key() -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def _idle_roam_daily_count(self, soul_id: str) -> int:
        """Today's proactive IDLE_ROAM count of one Soul (reset at midnight)."""
        mapping = getattr(self, "_idle_roam_daily_counts", None)
        if not isinstance(mapping, dict):
            return 0
        entry = mapping.get(str(soul_id or ""))
        if not isinstance(entry, dict):
            return 0
        if str(entry.get("date") or "") != self._idle_roam_day_key():
            return 0
        try:
            return max(0, int(entry.get("count") or 0))
        except (TypeError, ValueError):
            return 0

    def _record_idle_roam_sent(self, soul_id: str, message: str) -> None:
        """Bookkeeping after a successful proactive send (cooldown/day/anti-repeat)."""
        sid = str(soul_id or "")
        if not sid:
            return
        try:
            self._last_idle_roam_ts[sid] = time.time()
        except Exception:  # noqa: BLE001 - bookkeeping must never break a send
            pass
        day = self._idle_roam_day_key()
        counts = getattr(self, "_idle_roam_daily_counts", None)
        if not isinstance(counts, dict):
            counts = {}
            try:
                self._idle_roam_daily_counts = counts
            except Exception:  # noqa: BLE001
                counts = {}
        entry = counts.get(sid)
        if not isinstance(entry, dict) or str(entry.get("date") or "") != day:
            entry = {"date": day, "count": 0}
        try:
            count = int(entry.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        entry["count"] = count + 1
        counts[sid] = entry
        recent = getattr(self, "_recent_proactive_messages", None)
        if not isinstance(recent, dict):
            recent = {}
            try:
                self._recent_proactive_messages = recent
            except Exception:  # noqa: BLE001
                recent = {}
        max_recent = 5
        try:
            max_recent = max(1, _plugin_runtime_int(self, "proactive_anti_repeat_count", 5))
        except Exception:  # noqa: BLE001 - fake plugin in tests
            max_recent = 5
        text = str(message or "").strip()
        if text:
            ring = list(recent.get(sid, []))
            ring.append(text)
            recent[sid] = ring[-max(1, max_recent):]

    def _anti_repeat_block(self, soul_id: str) -> str:
        """Negative prompt block built from recent proactive messages."""
        sid = str(soul_id or "")
        recent = getattr(self, "_recent_proactive_messages", None)
        if not isinstance(recent, dict):
            return (
                "（暂无近期主动消息记录；仍不要用「在干嘛 / 干嘛呢 / 睡了吗」"
                "这类烂大街开场。）"
            )
        limit = max(1, _plugin_runtime_int(self, "proactive_anti_repeat_count", 5))
        messages = list(recent.get(sid, []))[-limit:]
        if not messages:
            return (
                "（暂无近期主动消息记录；仍不要用「在干嘛 / 干嘛呢 / 睡了吗」"
                "这类烂大街开场。）"
            )
        lines = [
            f"你最近 {len(messages)} 条主动消息如下（**严禁**重复它们聊过的话题，"
            "**严禁**写近似的句式）："
        ]
        lines.extend(f"- {text}" for text in messages)
        starters = sorted({text[0] for text in messages if text})
        enders = sorted({text[-1] for text in messages if text})
        if starters:
            lines.append("本次**严禁**用这些字开头：" + "、".join(starters))
        if enders:
            lines.append("本次**严禁**用这些字结尾：" + "、".join(enders))
        return "\n".join(lines)

    def _unused_busy_results(self, soul_id: str, run: Any) -> tuple[list[str], list[str]]:
        """Settled BUSY_TASK results not mused yet (each may be used exactly once)."""
        mused = getattr(self, "_mused_busy_keys", None)
        if not isinstance(mused, dict):
            mused = {}
            try:
                self._mused_busy_keys = mused
            except Exception:  # pragma: no cover - defensive
                pass
        used = mused.setdefault(str(soul_id or ""), set())
        texts: list[str] = []
        keys: list[str] = []
        try:
            slots = run.settled_busy_results()
        except Exception:
            slots = []
        for slot in slots:
            text = str(getattr(slot, "completion_result", "") or "").strip()
            slot_key = str(getattr(slot, "slot_key", "") or "")
            if not text or not slot_key or slot_key in used:
                continue
            texts.append(text)
            keys.append(slot_key)
            if len(texts) >= 2:
                break
        return texts, keys

    async def _sample_muse_memory(
        self,
        soul_id: str,
        target_umo: str = "",
        target_is_group: bool = False,
        target_uid: str = "",
    ) -> list[Any]:
        """Pick one target-visible memory not mused for 72h (no fallback).

        v3.4 scene boundaries: MEMORY_MUSE must only use material visible for the
        already-selected target session (``private``/``group`` scene + own
        ``public_safe``). An empty result is a skip, never a global re-sample.
        """
        sampler = getattr(self.memory_manager, "sample_muse_memories", None)
        if not callable(sampler) or not str(target_umo or "").strip():
            return []
        scene_umo = str(target_umo or "").strip()
        scene = "group" if target_is_group else "private"
        target_uid = str(target_uid or "").strip()
        recent_ids = list((getattr(self, "_mused_memory_ids", None) or {}).get(soul_id, []))
        sampler_kwargs: dict[str, Any] = {
            "soul_id": soul_id,
            "exclude_ids": recent_ids,
            "pick": _plugin_runtime_int(self, "muse_pick_count", 3),
        }
        for key, value in (
            ("scene", scene),
            ("scene_umo", scene_umo),
            ("user_id", target_uid),
        ):
            if _callable_accepts_keyword(sampler, key):
                sampler_kwargs[key] = value
        try:
            sampled = await sampler(**sampler_kwargs)
        except TypeError:
            try:
                # Older sampler signatures: sample, then enforce visibility locally.
                sampled = await sampler(
                    soul_id=soul_id,
                    exclude_ids=recent_ids,
                    pick=_plugin_runtime_int(self, "muse_pick_count", 3),
                )
            except Exception as exc:  # noqa: BLE001 - never break the heartbeat
                logger.warning(f"[OnlyYou] sample_muse_memories failed: {exc}")
                return []
        except Exception as exc:  # noqa: BLE001 - never break the heartbeat
            logger.warning(f"[OnlyYou] sample_muse_memories failed: {exc}")
            return []
        # ``exclude_ids`` is the persisted rotation ring; additionally a memory that
        # was actually talked about (recalled or mused) within 72h is skipped, while
        # a brand-new memory (created moments ago, never recalled) is still eligible.
        now = time.time()
        excluded = set()
        for value in recent_ids or []:
            try:
                excluded.add(int(value))
            except (TypeError, ValueError):
                continue
        for item in sampled or []:
            if not _memory_visible_for_target(item, scene, scene_umo, target_uid):
                continue
            try:
                memory_id = int(getattr(item, "id", 0) or 0)
                created_at = int(getattr(item, "created_at", 0) or 0)
                last_accessed = int(getattr(item, "last_accessed_at", 0) or 0)
            except (TypeError, ValueError):
                continue
            if memory_id and memory_id in excluded:
                continue
            # A later access than creation means it was recalled/mused -> 72h cooldown.
            if (
                created_at
                and last_accessed > created_at + 60
                and (now - last_accessed)
                < _plugin_runtime_int(self, "muse_exclude_hours", 72) * 3600
            ):
                continue
            return [item]
        return []

    async def _run_idle_roam_action(
        self,
        soul: Any,
        run: Any,
        current_slot: Any,
        allowed_platforms: Any = None,
        blocked_platforms: Any = None,
    ) -> bool:
        """Execute one ``IDLE_ROAM`` proactive action (v3.4 Route-then-Write).

        Order of gates:

        1. cooldown (default 120min) and per-day cap (default 3);
        2. branch A ``GROUP_LURK`` — reply to a group unread backlog when the
           atmosphere decision says REPLY (consumed even on IGNORE). The target
           is pinned to the selected group; LLM output never redirects it;
        3. trigger probability gate (default 35%);
        4. weighted mode pick (default 70% ``PERSONA_TOPIC`` / 30% ``MEMORY_MUSE``);
        5. build the eligible target pool (bound platforms + proactive enabled +
           per-target cooldown/daily cap; private L2/L3 + active groups), pick the
           LRU target. Empty pool -> warning + skip (never fall back to latest L3);
        6. ``MEMORY_MUSE`` samples only target-visible memories; empty -> warning +
           skip (never fall back to ``PERSONA_TOPIC``);
        7. prompt receives the selected scene anchor + portrait; the model only
           writes ``{"message": "..."}``;
        8. anti-repetition guard built from the last 5 proactive messages.

        Returns True only when a proactive message was actually sent.
        """
        try:
            now = time.time()
            soul_id = str(getattr(soul, "soul_id", "") or "")
            cooldown = self._idle_roam_cooldown_seconds()
            if (
                cooldown > 0
                and (now - self._last_idle_roam_ts.get(soul_id, 0.0)) < cooldown
            ):
                return False

            daily_max = self._idle_roam_daily_max()
            sent_today = self._idle_roam_daily_count(soul_id)
            if daily_max > 0 and sent_today >= daily_max:
                logger.info(
                    "[OnlyYou] IDLE_ROAM skipped: daily proactive limit reached "
                    f"({sent_today}/{daily_max}) for soul={soul_id}"
                )
                return False

            slot_title = str(getattr(current_slot, "title", "") or "发呆闲逛")
            current_time = datetime.now().strftime("%H:%M")
            anti_repeat = self._anti_repeat_block(soul_id)

            # ---- 分支 A：翻群记录吃瓜 (GROUP_LURK，先决策后回复) ----
            lurked = await self._pick_group_unread_candidate(
                allowed_platforms=allowed_platforms,
                blocked_platforms=blocked_platforms,
                soul_id=soul_id,
            )
            if lurked is not None:
                umo, batch, transcript = lurked
                seqs = [int(getattr(message, "seq", 0) or 0) for message in batch]
                decision_reply = await self._decide_group_unread_reply(
                    soul, run, current_slot, umo, batch, transcript
                )
                if decision_reply:
                    unread_text = self.session_buffer.format_unread_batch(batch)
                    target_info = await _resolve_proactive_target_info(self, soul, umo)
                    scene_anchor, portrait_block = await _build_target_scene_context(
                        self, soul, target_info
                    )
                    prompt = _format_proactive_prompt(
                        IDLE_ROAM_PROACTIVE_PROMPT,
                        {
                            "soul_name": soul.name,
                            "speaking_style": soul.speaking_style or "自然口语短句",
                            "current_slot_title": slot_title,
                            "roam_mode": "GROUP_LURK",
                            "context_material": (
                                f"群〖{umo}〗里你休息/忙时错过的未读消息：\n{unread_text}\n\n"
                                f"最近群聊上下文：\n{transcript}"
                            ),
                            "current_time": current_time,
                            "anti_repeat_block": anti_repeat,
                            "scene_anchor": scene_anchor,
                            "portrait_block": portrait_block,
                        },
                        scene_anchor=scene_anchor,
                        portrait_block=portrait_block,
                    )
                    data = await _hub_call_json(
                        self.model_hub,
                        prompt,
                        role="main",
                        umo=umo,
                        default=None,
                        soul=soul,
                    )
                    # Route-then-Write: target pinned to the selected unread group.
                    target_umo = umo
                    message = self._extract_idle_roam_message(data)
                    if target_umo and message:
                        audio_path = await self._maybe_synthesize_proactive(message, soul)
                        sent = await self.platform_bridge.send_proactive_message(
                            umo=target_umo,
                            text=message,
                            session_buffer=self.session_buffer,
                            soul_name=soul.name,
                            audio_path=audio_path,
                            on_overflow_callback=getattr(self, "_on_window_overflow", None),
                        )
                        if sent:
                            self._last_group_lurk_ts[umo] = now
                            self._record_idle_roam_sent(soul_id, message)
                            _record_proactive_target_sent(self, soul_id, target_umo, now)
                            self.session_buffer.ack_unread(umo, seqs)
                            logger.info(
                                "[OnlyYou] IDLE_ROAM(GROUP_LURK) proactive message sent "
                                f"to {target_umo} (consumed {len(batch)} unread)"
                            )
                            persister = getattr(self, "_persist_runtime_state", None)
                            if callable(persister):
                                try:
                                    await persister()
                                except Exception as exc:  # noqa: BLE001 - best-effort
                                    logger.debug(
                                        f"[OnlyYou] persist runtime state failed: {exc}"
                                    )
                            return True
                    # Decision said REPLY but generation/send failed: keep the
                    # backlog for a later retry, but cool this group down.
                    self._last_group_lurk_ts[umo] = now
                    logger.info(
                        "[OnlyYou] IDLE_ROAM(GROUP_LURK) decision=REPLY but send "
                        "failed; unread kept for retry"
                    )
                    persister = getattr(self, "_persist_runtime_state", None)
                    if callable(persister):
                        try:
                            await persister()
                        except Exception as exc:  # noqa: BLE001 - best-effort
                            logger.debug(
                                f"[OnlyYou] persist runtime state failed: {exc}"
                            )
                else:
                    # Decision model judged IGNORE -> these messages are consumed
                    # silently (read but not worth replying), never re-evaluated.
                    self.session_buffer.ack_unread(umo, seqs)
                    self._last_group_lurk_ts[umo] = now
                    logger.info(
                        "[OnlyYou] IDLE_ROAM(GROUP_LURK) decided IGNORE, consumed "
                        f"{len(batch)} unread from {umo}"
                    )
                    persister = getattr(self, "_persist_runtime_state", None)
                    if callable(persister):
                        try:
                            await persister()
                        except Exception as exc:  # noqa: BLE001 - best-effort
                            logger.debug(
                                f"[OnlyYou] persist runtime state failed: {exc}"
                            )

            # ---- 概率门闸：冷却到点也不再机械必发 ----
            probability = self._idle_roam_trigger_probability()
            if probability <= 0 or random.randint(1, 100) > probability:
                logger.info(
                    "[OnlyYou] IDLE_ROAM skipped: trigger probability not hit "
                    f"({probability}%)"
                )
                return False

            # ---- 按权重选择话题模式（人设新话题 vs 旧记忆联想） ----
            persona_ratio = self._idle_roam_persona_ratio()
            use_persona = random.randint(1, 100) <= persona_ratio

            # ---- Route-then-Write: choose the target BEFORE generating ----
            target = await _select_proactive_target(
                self,
                soul,
                allowed_platforms=allowed_platforms,
                blocked_platforms=blocked_platforms,
                allow_groups=True,
            )
            if target is None:
                logger.warning(
                    "[OnlyYou] IDLE_ROAM skipped: no eligible proactive target; "
                    "skipped without fallback"
                )
                return False
            target_umo = str(target.get("umo") or "")
            target_uid = str(target.get("user_uid") or "")
            target_is_group = bool(target.get("is_group"))
            if not target_umo:
                logger.warning(
                    "[OnlyYou] IDLE_ROAM skipped: no eligible proactive target; "
                    "skipped without fallback"
                )
                return False

            picked_memories: list[Any] = []
            if not use_persona:
                picked_memories = await self._sample_muse_memory(
                    soul_id,
                    target_umo=target_umo,
                    target_is_group=target_is_group,
                    target_uid=target_uid,
                )
                if not picked_memories:
                    # v3.4: no compliant target-visible memory -> warning + skip.
                    # Never fall back to PERSONA_TOPIC or a global memory sample.
                    logger.warning(
                        "[OnlyYou] IDLE_ROAM(MEMORY_MUSE) skipped: no compliant "
                        "target-visible memory; skipped without fallback"
                    )
                    return False

            scene_anchor, portrait_block = await _build_target_scene_context(
                self, soul, target
            )

            busy_texts: list[str] = []
            busy_keys: list[str] = []
            if use_persona:
                inspire = random.choice(PERSONA_TOPIC_FACETS).format(
                    current_slot_title=slot_title
                )
                busy_texts, busy_keys = self._unused_busy_results(soul_id, run)
                prompt = _format_proactive_prompt(
                    PERSONA_RANDOM_TOPIC_PROMPT,
                    {
                        "soul_name": soul.name,
                        "soul_archetype": soul.archetype or "有生活气息的普通网友",
                        "speaking_style": soul.speaking_style or "自然口语短句",
                        "current_time": current_time,
                        "current_slot_title": slot_title,
                        "soul_summary": self._render_soul_summary(soul)
                        or "（角色卡暂无摘要）",
                        "busy_results_text": (
                            "\n".join(f"- {text}" for text in busy_texts)
                            or "今天暂时还没忙完什么"
                        ),
                        "inspiration_facet": inspire,
                        "anti_repeat_block": anti_repeat,
                        "scene_anchor": scene_anchor,
                        "portrait_block": portrait_block,
                        "target_label": target.get("display_name")
                        or target_umo,
                    },
                    scene_anchor=scene_anchor,
                    portrait_block=portrait_block,
                )
                roam_mode = "PERSONA_TOPIC"
            else:
                context_material = "\n".join(
                    f"- 【记忆 · "
                    f"{describe_time_anchor(getattr(item, 'created_at', 0), now) or '时间未知'}】"
                    f"{getattr(item, 'content', '')}"
                    for item in picked_memories
                )
                prompt = _format_proactive_prompt(
                    IDLE_ROAM_PROACTIVE_PROMPT,
                    {
                        "soul_name": soul.name,
                        "speaking_style": soul.speaking_style or "自然口语短句",
                        "current_slot_title": slot_title,
                        "roam_mode": "MEMORY_MUSE",
                        "context_material": context_material,
                        "current_time": current_time,
                        "anti_repeat_block": anti_repeat,
                        "scene_anchor": scene_anchor,
                        "portrait_block": portrait_block,
                        "target_label": target.get("display_name")
                        or target_umo,
                    },
                    scene_anchor=scene_anchor,
                    portrait_block=portrait_block,
                )
                roam_mode = "MEMORY_MUSE"

            data = await _hub_call_json(
                self.model_hub,
                prompt,
                role="main",
                umo=target_umo,
                default=None,
                soul=soul,
            )
            # Route-then-Write: only the message is taken; any legacy ``target``
            # key in the model output is tolerated and ignored.
            message = self._extract_idle_roam_message(data)
            if not message:
                logger.info(
                    f"[OnlyYou] IDLE_ROAM({roam_mode}) skipped: empty message"
                )
                return False

            audio_path = await self._maybe_synthesize_proactive(message, soul)
            sent = await self.platform_bridge.send_proactive_message(
                umo=target_umo,
                text=message,
                session_buffer=self.session_buffer,
                soul_name=soul.name,
                audio_path=audio_path,
                on_overflow_callback=getattr(self, "_on_window_overflow", None),
            )
            if not sent:
                logger.info(
                    f"[OnlyYou] IDLE_ROAM({roam_mode}) send failed; nothing consumed"
                )
                return False

            self._record_idle_roam_sent(soul_id, message)
            _record_proactive_target_sent(self, soul_id, target_umo, now)
            if busy_keys:
                mused = getattr(self, "_mused_busy_keys", None)
                if isinstance(mused, dict):
                    mused.setdefault(soul_id, set()).update(busy_keys)
            if picked_memories:
                memory_ids = [
                    int(getattr(item, "id", 0) or 0) for item in picked_memories
                ]
                memory_ids = [mid for mid in memory_ids if mid > 0]
                toucher = getattr(self.memory_manager, "touch_memories_for_muse", None)
                if memory_ids and callable(toucher):
                    try:
                        await toucher(memory_ids)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(f"[OnlyYou] touch muse memories failed: {exc}")
                muse_ids = getattr(self, "_mused_memory_ids", None)
                if not isinstance(muse_ids, dict):
                    muse_ids = {}
                    try:
                        self._mused_memory_ids = muse_ids
                    except Exception:  # pragma: no cover - defensive
                        pass
                ring = list(muse_ids.get(soul_id, [])) + memory_ids
                ring_size = max(1, _plugin_runtime_int(self, "mused_memory_ring_size", 30))
                muse_ids[soul_id] = ring[-ring_size:]

            logger.info(
                f"[OnlyYou] IDLE_ROAM({roam_mode}) proactive message sent to "
                f"{target_umo} (day {sent_today + 1}"
                + (f"/{daily_max}" if daily_max > 0 else "")
                + ")"
            )
            persister = getattr(self, "_persist_runtime_state", None)
            if callable(persister):
                try:
                    await persister()
                except Exception as exc:  # noqa: BLE001 - best-effort
                    logger.debug(f"[OnlyYou] persist runtime state failed: {exc}")
            return True
        except Exception as exc:  # noqa: BLE001 - never break the heartbeat loop
            logger.warning(f"[OnlyYou] _run_idle_roam_action failed: {exc}")
            return False

    @staticmethod
    def _fallback_private_catchup(sender_name: str, count: int) -> str:
        """Deterministic fallback when the catch-up LLM is unavailable."""
        name = (sender_name or "").strip()
        templates = [
            "刚看到你发的消息，之前睡着了/在忙没顾上，现在才回你～",
            f"刚忙完才翻到手机，{name or '你'}发的消息我都看到啦，别急～",
            "刚才没看手机，看到消息啦，这就回你！",
            f"抱歉抱歉，之前没顾上回，攒了{count}条我这就看~",
        ]
        return random.choice(templates)

    async def _catch_up_private_unread(
        self,
        soul: Any,
        run: Any = None,
        current_slot: Any = None,
        allowed_platforms: Any = None,
        blocked_platforms: Any = None,
    ) -> int:
        """Proactively catch up private chats whose messages were missed.

        Only messages blocked by the three-state gate (RESTING: all / BUSY: L1)
        live in the unread backlog; when the bot is IDLE it sends one natural
        catch-up message per private chat (bounded per heartbeat, per-chat
        cooldown), then ACKs the consumed backlog.

        Returns the number of private chats caught up.
        """
        if not self._unread_private_reply_enabled():
            return 0
        try:
            candidates = self.session_buffer.list_unread_chats(
                private=True,
                limit=_plugin_runtime_int(self, "unread_private_scan_limit", 5),
            )
        except Exception as exc:  # noqa: BLE001 - never break the heartbeat
            logger.warning(f"[OnlyYou] private unread listing failed: {exc}")
            return 0
        if not candidates:
            return 0

        now = time.time()
        soul_id = str(getattr(soul, "soul_id", "") or "")
        cooldown = self._private_catchup_cooldown_seconds()
        slot_title = str(getattr(current_slot, "title", "") or "休息/忙档")
        current_time = datetime.now().strftime("%H:%M")
        processed = 0
        max_per_tick = max(1, _plugin_runtime_int(self, "unread_private_catchup_per_tick", 2))
        for umo, batch in candidates:
            if processed >= max_per_tick:
                break
            if not umo or not batch:
                continue
            if not _umo_in_platform_scope(
                umo,
                allowed_platforms=allowed_platforms,
                blocked_platforms=blocked_platforms,
            ):
                continue
            if cooldown > 0 and (now - self._last_private_catchup_ts.get(umo, 0.0)) < cooldown:
                continue
            # v2.11: respect the per-user "allow proactive messages" switch. The
            # backlog is kept (not ACKed) so re-enabling the switch can still catch up.
            last_message = batch[-1]
            if not await self._user_proactive_enabled(
                soul, getattr(last_message, "sender_id", "")
            ):
                logger.info(
                    "[OnlyYou] UNREAD_PRIVATE_CATCHUP skipped: proactive disabled for "
                    f"{umo}"
                )
                continue
            # cool down even if the send fails, so we never tight-loop a broken chat
            self._last_private_catchup_ts[umo] = now
            persister = getattr(self, "_persist_runtime_state", None)
            if callable(persister):
                try:
                    await persister()
                except Exception as exc:  # noqa: BLE001 - best-effort
                    logger.debug(f"[OnlyYou] persist runtime state failed: {exc}")
            last = batch[-1]
            sender_name = str(getattr(last, "sender_name", "") or "")
            try:
                recent_text = self.session_buffer.get_window_transcript(
                    umo,
                    max_turns=_plugin_runtime_int(self, "unread_private_context_turns", 8),
                )
                prompt = UNREAD_PRIVATE_CATCHUP_PROMPT.format(
                    soul_name=getattr(soul, "name", "") or "小星",
                    soul_archetype=getattr(soul, "archetype", "") or "普通网友",
                    speaking_style=getattr(soul, "speaking_style", "") or "自然口语短句",
                    current_slot_title=slot_title,
                    current_time=current_time,
                    user_tier_label=str(
                        getattr(last, "user_tier_label", "") or "L1普通群友"
                    ),
                    user_name=sender_name or "对方",
                    unread_messages_text=self.session_buffer.format_unread_batch(batch),
                    recent_window_text=recent_text,
                )
                msg = await _hub_call_text(
                    self.model_hub, prompt, role="main", umo=umo, soul=soul
                )
            except Exception as exc:  # noqa: BLE001 - fall back instead of crashing
                logger.warning(f"[OnlyYou] private unread catch-up LLM failed: {exc}")
                msg = ""
            text = str(msg or "").strip().strip("\"'“”「」")
            if not text:
                text = self._fallback_private_catchup(sender_name, len(batch))
            text = text[:120]
            try:
                audio_path = await self._maybe_synthesize_proactive(text, soul)
                sent = await self.platform_bridge.send_proactive_message(
                    umo=umo,
                    text=text,
                    session_buffer=self.session_buffer,
                    soul_name=getattr(soul, "name", "Bot") or "Bot",
                    audio_path=audio_path,
                    on_overflow_callback=getattr(self, "_on_window_overflow", None),
                )
            except Exception as exc:  # noqa: BLE001 - keep unread for a later retry
                logger.warning(f"[OnlyYou] private unread catch-up send failed: {exc}")
                sent = False
            if not sent:
                logger.info(
                    f"[OnlyYou] UNREAD_PRIVATE_CATCHUP send failed for {umo}; backlog kept"
                )
                continue
            self.session_buffer.ack_unread(
                umo, [int(getattr(message, "seq", 0) or 0) for message in batch]
            )
            _record_proactive_target_sent(self, soul_id, umo, now)
            processed += 1
            logger.info(
                "[OnlyYou] UNREAD_PRIVATE_CATCHUP sent to %s (consumed %d unread)",
                umo,
                len(batch),
            )
        if processed > 0:
            persister = getattr(self, "_persist_runtime_state", None)
            if callable(persister):
                try:
                    await persister()
                except Exception as exc:  # noqa: BLE001 - best-effort
                    logger.debug(f"[OnlyYou] persist runtime state failed: {exc}")
        return processed

    # ==========================================================================
    # Background Loops: 24h dynamic timeline dispatch + Forgetting GC
    # ==========================================================================
    async def _souls_for_heartbeat(self) -> list[Any]:
        """Souls driven by the 15-minute heartbeat (bound platforms + default Soul)."""
        try:
            souls = await self.soul_manager.list_souls()
        except Exception as exc:  # noqa: BLE001 - never break the heartbeat
            logger.warning(f"[OnlyYou] heartbeat list_souls failed: {exc}")
            return []
        if not souls:
            return []
        try:
            bindings = await self.soul_manager.get_platform_bindings()
        except Exception:
            bindings = {}
        if not bindings:
            # Backward compatible: no bot instance bound yet -> single default Soul.
            default_id = ""
            try:
                default_id = str(await self.soul_manager.get_default_soul_id() or "")
            except Exception:
                default_id = ""
            for soul in souls:
                if soul.soul_id == default_id:
                    return [soul]
            return [souls[0]]
        selected = [
            soul
            for soul in souls
            if list(getattr(soul, "bound_platforms", None) or [])
        ]
        default_id = ""
        try:
            default_id = str(await self.soul_manager.get_default_soul_id() or "")
        except Exception:
            default_id = ""
        if default_id:
            for soul in souls:
                if soul.soul_id == default_id and soul not in selected:
                    selected.append(soul)
        return selected or [souls[0]]

    async def _dispatch_heartbeat_for_soul(
        self, soul: Any, bindings: Optional[dict[str, str]] = None, sole_soul: bool = False
    ) -> None:
        """Run one Soul's 15-minute dispatch on its own timeline / model config."""
        bindings = dict(bindings or {})
        default_id = ""
        try:
            default_id = str(await self.soul_manager.get_default_soul_id() or "")
        except Exception:
            default_id = ""
        bound = set(getattr(soul, "bound_platforms", None) or [])
        if sole_soul:
            allowed_platforms: Any = None
            blocked_platforms: Any = None
        elif bound:
            allowed_platforms = bound
            blocked_platforms = None
        elif default_id and soul.soul_id == default_id:
            # Default Soul is the fallback for bot instances nobody bound.
            allowed_platforms = None
            blocked_platforms = set(bindings.keys())
        else:
            allowed_platforms = set()
            blocked_platforms = None

        run, current_slot, _ = await self.deck_engine.get_current_and_next_slot(
            soul_id=soul.soul_id,
            custom_cards=soul.state_event_cards,
            chronotype=soul.chronotype,
        )

        # 1) Lazily settle every BUSY_TASK block that already reached 100%.
        await self._settle_finished_busy_blocks(soul, run)

        # 2) Dispatch on the current block's action type (state fallback).
        action = ActionType.coerce(getattr(current_slot, "action_type", None), None)
        if action is None:
            if current_slot.state == BotState.RESTING:
                action = ActionType.SLEEP
            elif current_slot.state == BotState.BUSY:
                action = ActionType.BUSY_TASK
            else:
                action = ActionType.SURF

        if action in (ActionType.SLEEP, ActionType.BUSY_TASK):
            return

        # Any IDLE block: first catch up private chats blocked while resting/busy.
        await self._catch_up_private_unread(
            soul,
            run,
            current_slot,
            allowed_platforms=allowed_platforms,
            blocked_platforms=blocked_platforms,
        )

        if action == ActionType.SURF:
            if not self._surfing_enabled(soul):
                # v2.8: cyber-surfing switched off -> degrade to idle roaming.
                logger.info(
                    f"[OnlyYou] SURF disabled for soul={soul.soul_id}; "
                    "degrading to IDLE_ROAM."
                )
                await self._run_idle_roam_action(
                    soul,
                    run,
                    current_slot,
                    allowed_platforms=allowed_platforms,
                    blocked_platforms=blocked_platforms,
                )
            else:
                review = await self.surfing_pipeline.surf_once(
                    soul=soul, current_state=BotState.IDLE
                )
                share_kwargs: dict[str, Any] = {}
                share_fn = getattr(self, "_maybe_share_surfed_video", None)
                if callable(share_fn):
                    if _callable_accepts_keyword(share_fn, "allowed_platforms"):
                        share_kwargs["allowed_platforms"] = allowed_platforms
                    if _callable_accepts_keyword(share_fn, "blocked_platforms"):
                        share_kwargs["blocked_platforms"] = blocked_platforms
                await self._maybe_share_surfed_video(
                    soul, run, current_slot, review, **share_kwargs
                )
        elif action == ActionType.IDLE_ROAM:
            await self._run_idle_roam_action(
                soul,
                run,
                current_slot,
                allowed_platforms=allowed_platforms,
                blocked_platforms=blocked_platforms,
            )

        # v2.15: QQ 空间巡检（回复自己说说下的新评论 / 巡访 ★L3·◆L2 好友 / 可能发一条说说）。
        qzone_tick = getattr(self, "_maybe_run_qzone_heartbeat", None)
        if callable(qzone_tick):
            await qzone_tick(soul, run, current_slot)

    async def _maybe_run_qzone_heartbeat(
        self, soul: Any, run: Any = None, current_slot: Any = None
    ) -> dict[str, Any]:
        """Run one QQ Zone heartbeat tick for an IDLE Soul (never raises)."""
        pipeline = getattr(self, "qzone_pipeline", None)
        if pipeline is None:
            return {"ok": False, "message": "qzone pipeline unavailable"}
        try:
            if not pipeline.is_enabled(soul):
                return {"ok": False, "skipped": True, "message": "空间动态总开关已关闭"}
            stats = await pipeline.run_idle_cycle(
                soul=soul, run=run, current_slot=current_slot
            )
            if stats.get("replied") or stats.get("liked") or stats.get("commented") or stats.get(
                "posted"
            ):
                logger.info(
                    "[OnlyYou] Qzone heartbeat: replied=%s liked=%s commented=%s posted=%s",
                    stats.get("replied"),
                    stats.get("liked"),
                    stats.get("commented"),
                    stats.get("posted"),
                )
            return stats if isinstance(stats, dict) else {"ok": True}
        except Exception as exc:  # noqa: BLE001 - never break the heartbeat loop
            logger.warning(f"[OnlyYou] Qzone heartbeat failed: {exc}")
            return {"ok": False, "message": str(exc)}

    async def _build_surf_share_media(
        self, soul: Any, video: Any, review: Any = None
    ) -> tuple[Optional[str], Optional[str]]:
        """Decide the cover image / raw video URLs for one surf share (v2.14).

        - ``send_raw_video`` + 时长 <= 180s + 成功解析直链 -> 发视频（失败回退封面）；
        - ``share_attach_cover`` -> 附带封面图（图文卡片）；
        - 两者都不满足 -> 纯文本分享。
        """
        cfg = self._surf_share_cfg()
        attach_cover = self._cfg_bool_value(cfg.get("share_attach_cover", True), True)
        send_raw_video = self._cfg_bool_value(cfg.get("send_raw_video", True), True)
        cover_url = str(getattr(video, "cover_url", "") or "").strip()
        if not attach_cover:
            cover_url = ""
        video_url = ""
        try:
            duration = int(getattr(video, "duration_sec", 0) or 0)
        except (TypeError, ValueError):
            duration = 0
        if send_raw_video and 0 < duration <= 180:
            stream = str(getattr(video, "raw_stream_url", "") or "").strip()
            if not stream:
                resolver = getattr(self.surfing_pipeline, "resolve_video_stream", None)
                if callable(resolver):
                    try:
                        stream = (
                            await resolver(
                                str(getattr(video, "platform", "") or ""),
                                str(getattr(video, "video_id", "") or ""),
                                duration,
                            )
                            or ""
                        )
                    except Exception as exc:  # noqa: BLE001 - text fallback remains
                        logger.debug(f"[OnlyYou] share video resolve failed: {exc}")
                        stream = ""
            video_url = stream
        return (cover_url or None, video_url or None)

    async def _maybe_share_surfed_video(
        self,
        soul: Any,
        run: Any,
        current_slot: Any,
        review: Any,
        allowed_platforms: Any = None,
        blocked_platforms: Any = None,
    ) -> bool:
        """Share one surfed video when all v2.8/v2.14 gates pass.

        Gates: not a degraded vision fallback + video never shared before +
        ``score >= surf_share_min_score`` + surf-share cooldown + IDLE_ROAM cooldown.
        Target (v3.4): same eligible pool as IDLE_ROAM (no ★L3 priority), rotated
        by LRU; groups participate only when ``surf_share_allow_groups`` is on.
        Media: raw video (<=180s) -> cover image card -> plain text degradation.
        """
        try:
            if review is None:
                return False
            video = getattr(review, "video", None)
            video_id = str(getattr(video, "video_id", "") or "").strip()
            if not video:
                return False
            if bool(getattr(review, "is_fallback", False)):
                logger.info("[OnlyYou] SURF share skipped: vision fallback result")
                return False
            if not video_id:
                return False
            soul_id = str(getattr(soul, "soul_id", "") or "")

            shared_map = getattr(self, "_shared_video_ids", None)
            if not isinstance(shared_map, dict):
                shared_map = {}
                try:
                    self._shared_video_ids = shared_map
                except Exception:
                    pass
            shared_ids = shared_map.setdefault(soul_id, set())
            if video_id in shared_ids:
                logger.info("[OnlyYou] SURF share skipped: video already shared")
                return False

            surf_cfg = {}
            try:
                surf_cfg = dict(self.config.get("surfing_config") or {})
            except Exception:
                surf_cfg = {}
            try:
                min_score = int(surf_cfg.get("surf_share_min_score", 80) or 80)
            except (TypeError, ValueError):
                min_score = 80
            try:
                # Keep the effective share threshold consistent with the pipeline
                # (v2.14 three-tier routing: share tier must never sit below memory tier).
                memory_min = int(surf_cfg.get("surf_memory_min_score", 65) or 65)
            except (TypeError, ValueError):
                memory_min = 65
            min_score = max(min_score, memory_min)
            try:
                score = int(getattr(review, "score", 0) or 0)
            except (TypeError, ValueError):
                score = 0
            if score < min_score:
                logger.info(
                    f"[OnlyYou] SURF share skipped: score {score} < min {min_score}"
                )
                return False

            now = time.time()
            try:
                cooldown_minutes = int(
                    surf_cfg.get("surf_share_cooldown_minutes", 90) or 90
                )
            except (TypeError, ValueError):
                cooldown_minutes = 90
            last_share_map = getattr(self, "_last_surf_share_ts", None)
            if not isinstance(last_share_map, dict):
                last_share_map = {}
                try:
                    self._last_surf_share_ts = last_share_map
                except Exception:
                    pass
            last_share = float(last_share_map.get(soul_id, 0.0) or 0.0)
            if cooldown_minutes > 0 and (now - last_share) < cooldown_minutes * 60:
                logger.info(
                    "[OnlyYou] SURF share skipped: surf-share cooldown "
                    f"({cooldown_minutes}min)"
                )
                return False

            idle_cooldown = self._idle_roam_cooldown_seconds()
            try:
                last_roam = float(
                    (getattr(self, "_last_idle_roam_ts", None) or {}).get(soul_id, 0.0)
                    or 0.0
                )
            except Exception:
                last_roam = 0.0
            if idle_cooldown > 0 and (now - last_roam) < idle_cooldown:
                logger.info(
                    "[OnlyYou] SURF share skipped: IDLE_ROAM cooldown "
                    f"({idle_cooldown // 60}min)"
                )
                return False

            picker = getattr(self, "_pick_surf_share_target", None)
            if callable(picker):
                picker_kwargs: dict[str, Any] = {}
                if _callable_accepts_keyword(picker, "allowed_platforms"):
                    picker_kwargs["allowed_platforms"] = allowed_platforms
                if _callable_accepts_keyword(picker, "blocked_platforms"):
                    picker_kwargs["blocked_platforms"] = blocked_platforms
                target_umo = await picker(soul, review, **picker_kwargs)
            else:  # pragma: no cover - duck-typed fakes without the picker
                allow_groups_for_target = _plugin_runtime_bool(
                    self, "surf_share_allow_groups", False
                )
                selected = await _select_proactive_target(
                    self,
                    soul,
                    allowed_platforms=allowed_platforms,
                    blocked_platforms=blocked_platforms,
                    allow_groups=allow_groups_for_target,
                    review=review,
                )
                target_umo = str(selected.get("umo") or "") if selected else ""
            if not target_umo:
                logger.warning(
                    "[OnlyYou] SURF share skipped: no eligible proactive target; "
                    "skipped without fallback"
                )
                return False

            video_text = (
                f"《{getattr(video, 'title', '')}》"
                f"({getattr(video, 'share_url', '')}) - {getattr(review, 'commentary', '')}"
            )
            target_info = await _resolve_proactive_target_info(self, soul, target_umo)
            scene_anchor, portrait_block = await _build_target_scene_context(
                self, soul, target_info
            )
            prompt = _format_proactive_prompt(
                PROACTIVE_CHAT_PROMPT,
                {
                    "soul_name": soul.name,
                    "soul_archetype": soul.archetype,
                    "speaking_style": soul.speaking_style,
                    "soul_summary": self._render_soul_summary(soul),
                    "current_slot_title": str(
                        getattr(current_slot, "title", "") or "刷视频"
                    ),
                    "video_text": video_text,
                    "scene_anchor": scene_anchor,
                    "portrait_block": portrait_block,
                    "target_label": target_info.get("display_name") or target_umo,
                },
                scene_anchor=scene_anchor,
                portrait_block=portrait_block,
            )
            raw_msg = await _hub_call_text(
                self.model_hub, prompt, role="main", umo=target_umo, soul=soul
            )
            msg = _parse_proactive_chat_output(raw_msg)
            if not msg:
                return False
            audio_path = await self._maybe_synthesize_proactive(msg, soul)
            builder = getattr(self, "_build_surf_share_media", None)
            if callable(builder):
                image_url, video_share_url = await builder(soul, video, review)
            else:  # pragma: no cover - duck-typed fakes without the v2.14 helper
                image_url = str(getattr(video, "cover_url", "") or "") or None
                video_share_url = str(getattr(video, "raw_stream_url", "") or "") or None
            share_url = str(getattr(video, "share_url", "") or "").strip()
            if not video_share_url and share_url and share_url not in msg:
                # 封面图文 / 纯文本形态：把原视频链接补在吐槽后面。
                msg = f"{msg}\n🔗 {share_url}"
            send_kwargs: dict[str, Any] = {
                "umo": target_umo,
                "text": msg,
                "session_buffer": self.session_buffer,
                "soul_name": soul.name,
                "audio_path": audio_path,
                "on_overflow_callback": getattr(self, "_on_window_overflow", None),
            }
            if _callable_accepts_media(self.platform_bridge.send_proactive_message):
                send_kwargs["image_url"] = image_url
                send_kwargs["video_url"] = video_share_url
            sent = await self.platform_bridge.send_proactive_message(**send_kwargs)
            if sent:
                shared_ids.add(video_id)
                last_share_map[soul_id] = now
                _record_proactive_target_sent(self, soul_id, target_umo, now)
                logger.info(
                    f"[OnlyYou] SURF share sent to {target_umo} "
                    f"(video={video_id}, score={score})"
                )
                # v2.8: persist only after a successful send so a failed share keeps
                # its retry chance, while a restart can never re-share this video.
                persister = getattr(self, "_persist_runtime_state", None)
                if callable(persister):
                    try:
                        await persister()
                    except Exception as exc:  # noqa: BLE001 - best-effort
                        logger.debug(f"[OnlyYou] persist runtime state failed: {exc}")
            return bool(sent)
        except Exception as exc:  # noqa: BLE001 - never break the heartbeat
            logger.warning(f"[OnlyYou] _maybe_share_surfed_video failed: {exc}")
            return False

    async def _heartbeat_loop(self) -> None:
        """Dynamic heartbeat: per-Soul busy settlement + action dispatch.

        The period comes from ``heartbeat_interval_minutes`` (Pages「设置」), so a
        config save wakes this loop immediately and it restarts on the new period.
        v2.8 drives **every Soul that owns bot instances** (plus the default Soul as
        the fallback for unbound platforms), each with its own timeline, model config
        and platform-scoped unread backlog.  Also runs the restart-safe daily GC.
        """
        while True:
            try:
                event = self._heartbeat_wake_event
                if event is not None:
                    try:
                        await asyncio.wait_for(
                            event.wait(), timeout=self._heartbeat_interval_seconds()
                        )
                        event.clear()
                        continue
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(self._heartbeat_interval_seconds())
                await self._ensure_initialized()
                await self._maybe_run_scheduled_gc()
                souls = await self._souls_for_heartbeat()
                try:
                    bindings = await self.soul_manager.get_platform_bindings()
                except Exception:
                    bindings = {}
                sole_soul = len(souls) <= 1 and not bindings
                for soul in souls:
                    try:
                        await self._dispatch_heartbeat_for_soul(
                            soul, bindings=bindings, sole_soul=sole_soul
                        )
                    except Exception as exc:  # noqa: BLE001 - one Soul must not stop others
                        logger.warning(
                            f"[OnlyYou] Heartbeat dispatch failed for soul="
                            f"{getattr(soul, 'soul_id', '?')}: {exc}"
                        )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[OnlyYou] Heartbeat loop error: {e}")

    async def _daily_gc_loop(self) -> None:
        """Forgetting-GC ticker; period follows ``gc_check_interval_hours``.

        The persisted GC date keeps the actual cleanup idempotent, while the wake
        event makes an interval change take effect without a plugin restart.
        """
        while True:
            try:
                event = self._gc_wake_event
                if event is not None:
                    try:
                        await asyncio.wait_for(
                            event.wait(), timeout=self._gc_interval_seconds()
                        )
                        event.clear()
                        continue
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(self._gc_interval_seconds())
                await self._ensure_initialized()
                await self._maybe_run_scheduled_gc()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[OnlyYou] Daily Forgetting GC error: {e}")

    async def _on_window_overflow(self, umo: str, transcript: str) -> bool:
        """Callback triggered when `SessionBuffer` evicts `extract_every_n_messages` messages.

        v2.12: returns ``False`` when the extraction LLM call / JSON parse failed so
        ``SessionBuffer`` can keep exactly one retry batch instead of silently losing
        the evicted messages.

        v3.4: after memory extraction, queue read-only portrait synthesis jobs
        (``PortraitManager.note_overflow`` is pure in-memory counting and never
        calls the LLM; each returned job runs as a strongly-tracked background
        task so chat latency is unaffected).
        """
        soul = await self.soul_manager.resolve_soul(umo=umo, allow_llm_seed=False)
        await self.memory_manager.extract_memories_from_transcript(
            soul_id=soul.soul_id,
            soul_name=soul.name,
            transcript_text=transcript,
            umo=umo,
        )
        portrait_manager = getattr(self, "portrait_manager", None)
        if portrait_manager is not None:
            jobs: list[Any] = []
            note = getattr(portrait_manager, "note_overflow", None)
            if callable(note):
                try:
                    result = note(soul, umo, transcript)
                    if inspect.isawaitable(result):
                        result = await result
                    if isinstance(result, list):
                        jobs = result
                except Exception as exc:  # noqa: BLE001 - portraits never block chat
                    logger.warning(f"[OnlyYou] portrait note_overflow failed: {exc}")
            runner = getattr(portrait_manager, "run_job", None)
            if jobs and callable(runner):
                for job in jobs:
                    if not isinstance(job, dict):
                        continue
                    try:
                        coro = runner(soul, job)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"[OnlyYou] portrait job start failed: {exc}")
                        continue
                    if not inspect.isawaitable(coro):
                        continue
                    try:
                        task = asyncio.create_task(coro)
                    except RuntimeError as exc:  # no running loop (shutdown/tests)
                        try:
                            coro.close()
                        except Exception:  # pragma: no cover - defensive
                            pass
                        logger.debug(f"[OnlyYou] portrait job not scheduled: {exc}")
                        continue
                    tasks = getattr(self, "_portrait_tasks", None)
                    if not isinstance(tasks, set):
                        tasks = set()
                        try:
                            self._portrait_tasks = tasks
                        except Exception:  # pragma: no cover - defensive
                            pass
                    tasks.add(task)

                    def _discard_task(done_task: Any, bucket: set = tasks) -> None:
                        bucket.discard(done_task)
                        try:
                            done_task.exception()
                        except BaseException:  # noqa: BLE001 - cancelled / failed task
                            pass

                    task.add_done_callback(_discard_task)
        return not bool(getattr(self.memory_manager, "last_extraction_failed", False))

    @staticmethod
    def _render_soul_summary(soul: Any) -> str:
        """Build the compact `{soul_summary}` snippet for prompts (safe fallback)."""
        try:
            card = getattr(soul, "card", None)
            if not card:
                return ""
            return render_card_summary(card)
        except Exception as exc:
            logger.debug(f"[OnlyYou] render_card_summary failed: {exc}")
            return ""

    async def _maybe_synthesize_proactive(
        self, text: str, soul: Any = None
    ) -> Optional[str]:
        """Synthesize a proactive message with the Soul's TTS config (best effort)."""
        try:
            tts_cfg = _hub_tts_config(self.model_hub, soul)
            if (tts_cfg.get("mode") or "off") == "off" or not text:
                return None
            try:
                probability = float(tts_cfg.get("probability", 1.0))
            except (TypeError, ValueError):
                probability = 1.0
            if random.random() > probability:
                return None
            return await _hub_synthesize(self.model_hub, text, soul)
        except Exception as exc:
            logger.debug(f"[OnlyYou] proactive TTS skipped: {exc}")
            return None

    # ==========================================================================
    # 1. Three-State Message Gate (`priority=999`)
    # ==========================================================================
    @staticmethod
    def _is_non_chat_platform_event(event: Any) -> bool:
        """Detect adapter-synthesized **non-chat** events (QQ 戳一戳 / notice / request).

        AstrBot's aiocqhttp adapter converts *every* OneBot v11 ``notice`` event
        （戳一戳 poke、撤回、群文件上传、好友添加、输入状态等）and ``request`` event
        into an ``AstrBotMessage`` whose ``message_str`` is empty. Private chats are
        wake-by-default, so without this guard those pseudo-messages reach the gate
        and make the bot answer an empty prompt (the 戳一戳 auto-reply bug).

        Detection is payload-based: prefer the raw OneBot ``post_type`` and fall back
        to a message chain made only of ``Poke`` components, so genuine messages
        (including @-only / image-only ones) are never dropped.
        """
        try:
            message_obj = getattr(event, "message_obj", None)
        except Exception:  # noqa: BLE001 - hostile / partial event objects
            return False
        if message_obj is None:
            return False
        try:
            raw_message = getattr(message_obj, "raw_message", None)
            post_type = ""
            if isinstance(raw_message, dict) or hasattr(raw_message, "get"):
                post_type = str(raw_message.get("post_type") or "").strip().lower()
            elif raw_message is not None:
                post_type = str(
                    getattr(raw_message, "post_type", "") or ""
                ).strip().lower()
            if post_type and post_type != "message":
                # notice / request / meta_event / message_sent -> not user chat input
                return True

            components = list(getattr(message_obj, "message", None) or [])
            if not components:
                return False
            component_types: list[str] = []
            for component in components:
                component_type = getattr(component, "type", None)
                if not component_type:
                    component_type = type(component).__name__
                component_types.append(str(component_type).strip().lower())
            # A chain made only of poke/nudge components is a nudge, not a message.
            return bool(component_types) and all(
                item in ("poke", "nudge") for item in component_types
            )
        except Exception:  # noqa: BLE001 - detection must never break the gate
            return False

    @filter.event_message_type(filter.EventMessageType.ALL, priority=999)
    async def on_any_message(self, event: AstrMessageEvent):
        """
        First-stage gate for every incoming group/private message:
        0. Drop adapter-synthesized non-chat events (QQ 戳一戳 / notice / request)
        1. Pass through system/plugin commands (`/onlyyou`, `/oy`, `/...`)
        2. Silently record message into sliding window (`SessionBuffer`)
        3. Check input-driven bounded schedule mutation (`BoundedScheduleMutator`)
        4. Enforce 3-state gate (`RESTING` blocks all, `BUSY` blocks L1, `IDLE` allows all)
        5. Run group `AtmosphereReader` and coordinate with native pipeline via `PlatformBridge`
        """
        await self._ensure_initialized()

        if self._is_non_chat_platform_event(event):
            # QQ 戳一戳等 OneBot notice 不是聊天输入：不写滑窗/群档案、不走门禁、
            # 不触发 LLM；同时明确关闭原生管线，避免私聊 notice 被当成空消息回复。
            logger.debug(
                "[OnlyYou] Ignored non-chat platform event (%s)",
                getattr(
                    getattr(event, "message_obj", None), "raw_message", None
                ),
            )
            try:
                self.platform_bridge.apply_reply_decision(event, False)
            except Exception as exc:  # noqa: BLE001 - never break event handling
                logger.debug(f"[OnlyYou] suppress non-chat event failed: {exc}")
            return

        # v2.14: a shared video link makes some main models prepend a plan; disable
        # streaming for this turn so the response hook can clean the final text.
        try:
            self._maybe_disable_streaming_for_video_link(event)
        except Exception as exc:  # noqa: BLE001 - never block the gate
            logger.debug(f"[OnlyYou] prepare shared-video turn failed: {exc}")

        msg_str = (getattr(event, "message_str", "") or "").strip()
        if not msg_str:
            # AstrBot folds ``At`` components out of ``message_str``: an "@bot" ping
            # without extra text arrives with an empty string. It is still a direct
            # wake-up and must NOT be dropped here (v2.8.1 fix), otherwise it never
            # appears in the sliding window / group cards and the bot never replies.
            if not bool(getattr(event, "is_at_or_wake_command", False)):
                return
            msg_str = "（对方只是@了你一下，没有附带文字）"
            try:
                event.message_str = msg_str
            except Exception:
                pass

        # Allow commands through without interference
        lower_msg = msg_str.lower()
        if (
            msg_str.startswith("/")
            or lower_msg == "onlyyou"
            or lower_msg.startswith("onlyyou ")
            or lower_msg == "oy"
            or lower_msg.startswith("oy ")
        ):
            # ``/onlyyou`` is admin-only by default: every sub-command handler
            # carries AstrBot's PermissionTypeFilter(ADMIN), which the dashboard
            # "指令管理" panel can override per command. Two cases bypass that
            # filter and are handled here instead:
            #   1. AstrBot's command-group matcher only *wakes* the event for an
            #      unknown sub-command (no CommandFilter matches), so the typo
            #      would fall through to the main LLM;
            #   2. the bare group name (`/onlyyou`) makes AstrBot raise the
            #      "参数不足" command tree before permission filters run.
            cmd_tokens = msg_str.split()
            cmd_name = cmd_tokens[0].lstrip("/").lower() if cmd_tokens else ""
            if cmd_name in ("onlyyou", "oy"):
                sub = cmd_tokens[1].lower() if len(cmd_tokens) > 1 else ""
                is_admin = bool(getattr(event, "is_admin", None) and event.is_admin())
                if not is_admin:
                    event.stop_event()
                    await event.send(
                        MessageChain().message(self._ADMIN_ONLY_HINT)
                    )
                elif sub and sub not in self.ONLYYOU_SUBCOMMANDS:
                    event.stop_event()
                    await event.send(MessageChain().message(self._onlyyou_help_text()))
            return

        umo = getattr(event, "unified_msg_origin", "") or "default_umo"
        soul = await self.soul_manager.resolve_soul(umo=umo)
        # v2.9: relationship state (tier/affinity/nickname/attitude) is per Soul.
        user = await self.user_relation.resolve_user(event, soul_id=soul.soul_id)
        self._last_message_tier[umo] = user.tier

        if user.tier == UserTier.L3_CORE and self.atmosphere_reader.is_private_event(event):
            # Track known ★L3 private chats (MRU) for diagnostics / legacy helpers;
            # proactive routing no longer falls back to this cache.
            self._known_l3_umos.pop(user.global_uid, None)
            self._known_l3_umos[user.global_uid] = umo
            # v2.8: the ★L3 private target must survive a restart (one KV upsert per
            # L3 private message is cheap and keeps PROACTIVE_CHAT/SHARE targets warm).
            persister = getattr(self, "_persist_runtime_state", None)
            if callable(persister):
                try:
                    await persister()
                except Exception as exc:  # noqa: BLE001 - never block message handling
                    logger.debug(f"[OnlyYou] persist runtime state failed: {exc}")

        # 1. Record into sliding window & extract reply topology
        _, is_direct_mention, buffered_message = self.atmosphere_reader.record_message(
            event=event,
            user=user,
            on_overflow_callback=getattr(self, "_on_window_overflow", None),
        )

        is_private = self.atmosphere_reader.is_private_event(event)
        if not is_private and umo and umo != "default_umo":
            # Remember active groups for IDLE_ROAM(GROUP_LURK) proactive actions.
            self._known_group_umos.add(umo)
            # v2.8: maintain the persisted group card / last-active profile.
            touch_group = getattr(self.user_relation, "touch_group", None)
            if callable(touch_group):
                try:
                    group_id, group_name = _extract_group_meta(event, umo)
                    await touch_group(
                        umo=umo,
                        group_id=group_id,
                        platform_id=PlatformBridge.extract_platform_id(umo),
                        display_name=group_name,
                        bound_soul_id=str(getattr(soul, "soul_id", "") or ""),
                    )
                except Exception as exc:  # noqa: BLE001 - never block message handling
                    logger.warning(f"[OnlyYou] touch_group failed: {exc}")
        recent_burst = self.session_buffer.get_recent_l2_l3_burst_count(umo=umo)

        # 2. Check if high-impact message mutates the current/next slot state
        await self.schedule_mutator.on_message_input(
            soul=soul,
            event=event,
            user=user,
            is_private_chat=is_private,
            is_direct_mention=is_direct_mention,
            recent_l2_l3_burst_count=recent_burst,
        )

        current_slot = await self.deck_engine.get_current_slot(
            soul_id=soul.soul_id,
            custom_cards=soul.state_event_cards,
            chronotype=soul.chronotype,
        )

        # 3. Three-state message gate (zero-token pre-filter)
        gate = StateController.check_message_gate(
            state=current_slot.state,
            user_tier=user.tier,
            is_private_chat=is_private,
        )
        if not gate.allowed:
            logger.info(
                f"[OnlyYou] Gate intercepted message from {user.display_name}({user.tier.label}): {gate.reason}"
            )
            # Unread definition: messages that the state gate blocked (RESTING: all
            # tiers / BUSY: L1) were "missed while unavailable" -> backlog.
            # Messages that pass the gate but are judged IGNORE by the atmosphere
            # model are considered read and never enter this backlog.
            self.session_buffer.mark_unread(
                umo, buffered_message, is_private=is_private
            )
            self.platform_bridge.apply_reply_decision(event, should_reply=False)
            return

        # 4. Atmosphere evaluation for group chats (or direct pass for private chats)
        should_reply = await self.atmosphere_reader.evaluate_should_reply(
            event=event,
            soul=soul,
            user=user,
            current_slot=current_slot,
            is_direct_mention=is_direct_mention,
        )
        # Let AstrBot's native pipeline (`_select_provider`) use our main model.
        if should_reply:
            try:
                # per-Soul model: get_main_provider_id(soul_id=...) via the
                # TypeError-safe helper (legacy hubs without soul_id still work)
                main_provider_id = await _hub_main_provider_id(self.model_hub, soul)
                if main_provider_id:
                    event.set_extra("selected_provider", main_provider_id)
            except Exception as e:
                logger.warning(f"[OnlyYou] resolve main provider failed: {e}")
        self.platform_bridge.apply_reply_decision(event, should_reply=should_reply)

    # ==========================================================================
    # 2. Context & Token Budget Hook (`on_llm_request`)
    # ==========================================================================
    def _maybe_disable_streaming_for_video_link(self, event: Any) -> None:
        """Disable platform streaming for a turn that shares a video link (v2.14).

        Streaming bypasses ``on_llm_response`` / pre-send hooks, so a model that
        prepends an English/Chinese plan would leak it to the user.  Turning streaming
        off for this single turn lets the response hook strip the plan reliably.
        """
        try:
            surf_cfg = dict(self.config.get("surfing_config") or {})
        except Exception:  # noqa: BLE001 - duck-typed config in tests
            surf_cfg = {}
        if not self._cfg_bool_value(surf_cfg.get("parse_user_shared_links", True), True):
            return
        text = str(getattr(event, "message_str", "") or "")
        try:
            targets = extract_video_targets(text, raw_event=event)
        except Exception:  # noqa: BLE001 - parsing must never break the gate
            return
        if not targets:
            return
        setter = getattr(event, "set_extra", None)
        if not callable(setter):
            return
        try:
            setter("enable_streaming", False)
            logger.info("[OnlyYou] streaming disabled for shared-video turn")
        except Exception:  # noqa: BLE001
            pass

    async def _inject_shared_video_context(
        self, event: Any, req: Any, soul: Any, umo: str
    ) -> None:
        """v2.14 聊天「双向看片」：用户发视频链接时自动点开看并注入看片上下文。

        Runs inside ``on_llm_request`` — i.e. only after the three-state gate and the
        group atmosphere decision already confirmed this turn needs a reply.
        """
        try:
            getter = getattr(event, "get_extra", None)
            if callable(getter) and getter("onlyyou_shared_video_injected"):
                return
        except Exception:  # noqa: BLE001 - fake events may not support extras
            pass
        try:
            surf_cfg = dict(self.config.get("surfing_config") or {})
        except Exception:  # noqa: BLE001
            surf_cfg = {}
        if not self._cfg_bool_value(surf_cfg.get("parse_user_shared_links", True), True):
            return
        pipeline = getattr(self, "surfing_pipeline", None)
        inspector = getattr(pipeline, "inspect_shared_video", None)
        if not callable(inspector):
            return
        text = str(
            getattr(event, "message_str", "")
            or getattr(req, "prompt", "")
            or ""
        )
        try:
            targets = extract_video_targets(text, raw_event=event)
        except Exception as exc:  # noqa: BLE001 - link parsing must never break a reply
            logger.debug(f"[OnlyYou] shared video link parse failed: {exc}")
            return
        if not targets:
            return
        platform, target = targets[0]
        try:
            review = await inspector(
                platform=platform, target=target, soul=soul, umo=umo
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] inspect shared video failed: {exc}")
            return
        if review is None:
            return
        video = getattr(review, "video", None)
        if video is None:
            return
        block = SHARED_VIDEO_CONTEXT_PROMPT.format(
            video_title=str(getattr(video, "title", "") or "未命名视频"),
            platform=str(getattr(video, "platform", "") or platform),
            video_author=str(getattr(video, "author", "") or "未知作者"),
            duration=_format_duration_text(getattr(video, "duration_sec", 0)),
            play_count=int(getattr(video, "play_count", 0) or 0) or "未知",
            like_count=int(getattr(video, "like_count", 0) or 0) or "未知",
            visual_notes=str(getattr(review, "visual_notes", "") or "（没看清画面）"),
            danmaku=" / ".join(list(getattr(video, "danmaku_sample", []) or [])[:8])
            or "（没抓到弹幕）",
            hot_comments=" / ".join(list(getattr(video, "hot_comments", []) or [])[:5])
            or "（没抓到热评）",
            commentary=str(getattr(review, "commentary", "") or ""),
        )
        # 采用「记忆补注 + 最高优先级输出约束」；实测部分主模型会把看片资料当成新任务
        # 先输出一段计划，因此在 system prompt 顶部显式禁止任何思考 / 计划 / 工具说明。
        try:
            current = str(getattr(req, "system_prompt", "") or "")
            directive = (
                "【最高优先级】你是角色本人，直接输出要发给对方的中文口语回复；"
                "禁止向用户输出思考过程、分析、计划、英文说明，也不要解释工具调用；"
                "需要调用工具时正常调用即可。\n\n"
            )
            req.system_prompt = (directive + current + "\n\n" + block).strip()
        except Exception as exc:  # noqa: BLE001 - a read-only request degrades
            logger.debug(f"[OnlyYou] shared video context injection failed: {exc}")
            return
        logger.info(
            f"[OnlyYou] injected shared video context: {platform} "
            f"{getattr(video, 'video_id', '')} score={getattr(review, 'score', 0)}"
        )
        try:
            setter = getattr(event, "set_extra", None)
            if callable(setter):
                setter("onlyyou_shared_video_injected", True)
        except Exception:  # noqa: BLE001
            pass

    # ==========================================================================
    # 2b. 表情包：Prompt 注入 / 回复配图 / 后置补发
    # ==========================================================================
    def _sticker_manager(self) -> Any:
        return getattr(self, "sticker_manager", None)

    def _turn_streaming_enabled(self, event: AstrMessageEvent, umo: str) -> bool:
        """Whether this turn will use AstrBot's streaming response path.

        ``event.get_extra("enable_streaming")`` is the per-turn override consumed by
        AstrBot's agent sub-stage; when absent, fall back to the platform config.
        """
        try:
            extra = event.get_extra("enable_streaming")
        except Exception:  # noqa: BLE001 - fake events may not support extras
            extra = None
        if extra is not None:
            return bool(extra)
        try:
            return bool(self.platform_bridge.is_streaming_enabled(umo))
        except Exception:  # noqa: BLE001 - degrade to non-streaming
            return False

    async def _sticker_current_action_type(self, soul: Any) -> Any:
        """Current 24h block action type (``BUSY_TASK`` gates sticker sending)."""
        try:
            slot = await self.deck_engine.get_current_slot(
                soul_id=soul.soul_id,
                custom_cards=getattr(soul, "state_event_cards", None),
                chronotype=getattr(soul, "chronotype", "normal"),
            )
            return getattr(slot, "action_type", None)
        except Exception as exc:  # noqa: BLE001 - never block a reply on schedule
            logger.debug(f"[OnlyYou] resolve sticker action type failed: {exc}")
            return None

    async def _inject_sticker_prompt(
        self, event: AstrMessageEvent, req: ProviderRequest, soul: Any, umo: str
    ) -> None:
        """Append the per-Soul usable-sticker catalogue to the System Prompt.

        AstrBot's ``ResultDecorateStage`` returns immediately for streamed replies,
        so ``on_decorating_result`` cannot strip ``[表情:x]`` or attach an image on
        a streaming turn.  ``inline_tag`` mode is therefore **disabled per streaming
        turn** (no catalogue, no marker expected) instead of forcing the platform
        out of streaming; ``post_match`` mode remains the supported way to send
        stickers without giving up streaming.

        ``tool_call`` mode is handled by :class:`AgentToolKit.prepare_request_tools`
        (tool catalogue + per-turn ToolSet pruning), so this legacy inline pass is a
        no-op there.
        """
        manager = self._sticker_manager()
        if manager is None:
            return
        # 已废弃的内置发送总开关：默认关闭。关闭时不注入任何表情清单
        # （inline / post_match / tool_call 全部静默），图库管理不受影响。
        if not getattr(manager, "builtin_send_enabled", True):
            return
        if manager.trigger_mode == "tool_call":
            return
        if self._turn_streaming_enabled(event, umo):
            logger.debug(
                "[OnlyYou] inline sticker catalogue skipped: streaming response"
            )
            return
        try:
            block = await manager.build_prompt_block(
                soul,
                query_text=str(getattr(req, "prompt", "") or ""),
                umo=umo,
            )
        except Exception as exc:  # noqa: BLE001 - optional prompt block
            logger.warning(f"[OnlyYou] sticker prompt injection failed: {exc}")
            return
        if not block:
            return
        try:
            system_prompt = getattr(req, "system_prompt", "") or ""
            req.system_prompt = (system_prompt + "\n\n" + block).strip()
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] attach sticker prompt failed: {exc}")

    async def _decorate_sticker_result(self, event: AstrMessageEvent) -> None:
        """Strip ``[表情:xxx]`` markers and append the matched local image.

        Runs at the very start of ``on_decorating_result`` (before native segmented
        reply / TTS), so the marker is never spoken by TTS and never leaks to chat.
        """
        manager = self._sticker_manager()
        if manager is None:
            return
        try:
            result = event.get_result()
        except Exception:  # noqa: BLE001 - fake events may not expose a result
            return
        if result is None:
            return
        is_llm_result = getattr(result, "is_llm_result", None)
        if callable(is_llm_result):
            try:
                if not is_llm_result():
                    return
            except Exception:
                pass
        chain = getattr(result, "chain", None)
        if not chain:
            return
        text = "".join(
            str(getattr(comp, "text", "") or "")
            for comp in chain
            if isinstance(comp, Plain)
        )
        if not text or not STICKER_TAG_PATTERN.search(text):
            return
        umo = getattr(event, "unified_msg_origin", "") or "default_umo"
        try:
            soul = await self.soul_manager.resolve_soul(umo=umo, allow_llm_seed=False)
        except Exception as exc:  # noqa: BLE001 - keep the raw text if Soul is missing
            logger.warning(f"[OnlyYou] sticker decoration soul resolve failed: {exc}")
            return
        action_type = await self._sticker_current_action_type(soul)
        outcome = await manager.handle_reply_text(
            soul, umo, text, action_type=action_type
        )
        clean_text = str(outcome.get("text") or "")
        sticker = outcome.get("sticker")

        image_component = None
        if sticker is not None:
            image_path = manager.absolute_path(sticker)
            if image_path:
                image_component = PlatformBridge.build_local_image(image_path)
            if image_component is None:
                logger.warning(
                    "[OnlyYou] build sticker image component failed: %s",
                    sticker.get("file_path"),
                )

        new_chain: list[Any] = []
        inserted_plain = False
        for comp in chain:
            if isinstance(comp, Plain):
                if not inserted_plain and clean_text.strip():
                    new_chain.append(Plain(clean_text))
                    inserted_plain = True
                continue
            new_chain.append(comp)
        if clean_text.strip() and not inserted_plain:
            new_chain.insert(0, Plain(clean_text))
        if image_component is not None:
            new_chain.append(image_component)
            await manager.confirm_sent(soul, umo, sticker)
            logger.info(
                "[OnlyYou] sticker attached: id=%s emotion=%s",
                sticker.get("id"),
                sticker.get("emotion"),
            )
        elif outcome.get("skipped"):
            logger.info(
                "[OnlyYou] sticker skipped (%s): labels=%s",
                outcome.get("skipped"),
                outcome.get("labels"),
            )
        result.chain = new_chain

    @staticmethod
    def _force_strip_sticker_markers(event: AstrMessageEvent) -> None:
        """Best-effort marker removal used when the full decoration pass failed."""
        try:
            result = event.get_result()
            chain = getattr(result, "chain", None)
            if not chain:
                return
            new_chain: list[Any] = []
            for comp in chain:
                if isinstance(comp, Plain):
                    text = str(getattr(comp, "text", "") or "")
                    if STICKER_TAG_PATTERN.search(text):
                        cleaned = STICKER_TAG_PATTERN.sub("", text).strip()
                        if cleaned:
                            new_chain.append(Plain(cleaned))
                        continue
                new_chain.append(comp)
            result.chain = new_chain
        except Exception:  # noqa: BLE001 - the safety net itself must never raise
            pass

    async def _maybe_post_match_sticker(
        self, soul: Any, umo: str, reply_text: str, action_type: Any = None
    ) -> None:
        """``post_match`` mode: send a matching sticker after the text reply."""
        manager = self._sticker_manager()
        if manager is None or manager.trigger_mode != "post_match":
            return
        if not getattr(manager, "builtin_send_enabled", True):
            return
        try:
            sticker = await manager.post_match(
                soul, umo, reply_text, action_type=action_type
            )
        except Exception as exc:  # noqa: BLE001 - post matching is best effort
            logger.warning(f"[OnlyYou] sticker post-match failed: {exc}")
            return
        if sticker is None:
            return
        image_path = manager.absolute_path(sticker)
        if not image_path:
            return
        sent = await self.platform_bridge.send_image_message(
            umo, image_path, from_file=True
        )
        if sent:
            await manager.confirm_sent(soul, umo, sticker)
            logger.info(
                "[OnlyYou] post-match sticker sent: id=%s emotion=%s",
                sticker.get("id"),
                sticker.get("emotion"),
            )

    # ==========================================================================
    # 2c. Agent 函数工具（@filter.llm_tool）
    #     静态注册 + 回合级动态裁剪：prepare_request_tools 会把本轮不可用的
    #     onlyyou_* 工具从 req.func_tool 的副本里移除，业务逻辑统一在
    #     core/agent_tools.py，避免主入口膨胀。
    # ==========================================================================
    def _agent_toolkit(self) -> Any:
        return getattr(self, "agent_tools", None)

    @filter.llm_tool(name="onlyyou_send_sticker")
    async def agent_tool_send_sticker(
        self,
        event: AstrMessageEvent,
        emotion: str = "",
        context_hint: str = "",
    ) -> str:
        """发送一张表情包来表达此刻的情绪。

        Args:
            emotion(string): 想表达的情绪标签，从系统提示的可用表情清单里挑选（如 无语 / 开心）
            context_hint(string): 可选，一句话说明当下语境，用于在同标签多图或近义标签间精准匹配
        """
        toolkit = self._agent_toolkit()
        if toolkit is None:
            return "表情包工具当前不可用，请直接用文字回复。"
        return await toolkit.send_sticker(event, emotion, context_hint)

    @filter.llm_tool(name="onlyyou_recall_memory")
    async def agent_tool_recall_memory(
        self,
        event: AstrMessageEvent,
        query: str = "",
        only_current_user: bool = False,
    ) -> str:
        """主动深度检索与当前话题相关的长期记忆。

        Args:
            query(string): 想回忆的关键事件、话题或关键词
            only_current_user(boolean): 是否只检索与当前对话对象有关的记忆，默认 false（检索当前角色全部相关记忆）
        """
        toolkit = self._agent_toolkit()
        if toolkit is None:
            return "记忆检索工具当前不可用。"
        return await toolkit.recall_memory(event, query, only_current_user)

    @filter.llm_tool(name="onlyyou_save_memory")
    async def agent_tool_save_memory(
        self,
        event: AstrMessageEvent,
        content: str = "",
        memory_type: str = "episode",
        keywords: str = "",
        importance: int = 6,
    ) -> str:
        """当场记下重要信息、偏好或约定，方便以后想起。

        Args:
            content(string): 高度概括的一句话事实，尽量简短（受单条记忆字数上限约束）
            memory_type(string): 记忆类型：profile（长期偏好/身份）/ relationship（关系共识/约定）/ state（近期状态）/ episode（值得记住的事），默认 episode
            keywords(string): 可选，逗号分隔的检索关键词
            importance(number): 重要度 1~8，默认 6（越高越容易被以后想起，但不会直写核心记忆）
        """
        toolkit = self._agent_toolkit()
        if toolkit is None:
            return "记忆写入工具当前不可用。"
        return await toolkit.save_memory(
            event, content, memory_type, keywords, importance
        )

    @filter.llm_tool(name="onlyyou_get_schedule")
    async def agent_tool_get_schedule(
        self,
        event: AstrMessageEvent,
        include_completed: bool = True,
    ) -> str:
        """查询自己今天的 24 小时日程，回答「待会儿干嘛 / 今晚几点睡」之类的问题。

        Args:
            include_completed(boolean): 是否包含已结束时间块的繁忙成果，默认 true
        """
        toolkit = self._agent_toolkit()
        if toolkit is None:
            return "日程查询工具当前不可用。"
        return await toolkit.get_schedule(event, include_completed)

    @filter.llm_tool(name="onlyyou_publish_qzone")
    async def agent_tool_publish_qzone(
        self,
        event: AstrMessageEvent,
        content: str = "",
    ) -> str:
        """在聊得开心时主动发一条 QQ 空间说说（公开可见）。

        Args:
            content(string): 20~120 字的第一人称纯文字说说，不要包含私聊隐私、用户裸 ID 或敏感信息
        """
        toolkit = self._agent_toolkit()
        if toolkit is None:
            return "空间发布工具当前不可用。"
        return await toolkit.publish_qzone(event, content)

    @filter.on_llm_request()
    async def on_llm_request_hook(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        Take over `req.contexts` (`req.contexts.clear()`), inject sliding window,
        recall & score memories within hard char/count budget, and inject 3-state prompt.
        """
        await self._ensure_initialized()
        # Defensive: non-chat events (QQ 戳一戳 / notice / request) must never get
        # age-injected persona/context even if another stage somehow reaches the LLM.
        if self._is_non_chat_platform_event(event):
            return
        umo = getattr(event, "unified_msg_origin", "") or "default_umo"
        # @-only pings may reach the native pipeline with an empty prompt; give the
        # model a neutral description so the persona can still answer naturally.
        try:
            if not str(getattr(req, "prompt", "") or "").strip():
                req.prompt = "（对方只是@了你一下，没有附带文字）"
        except Exception:
            pass
        soul = await self.soul_manager.resolve_soul(umo=umo, allow_llm_seed=False)
        user = await self.user_relation.resolve_user(event, soul_id=soul.soul_id)
        run, current_slot, _ = await self.deck_engine.get_current_and_next_slot(
            soul_id=soul.soul_id,
            custom_cards=soul.state_event_cards,
            chronotype=soul.chronotype,
        )

        await self.context_budget.apply_context_and_memory_budget(
            event=event,
            req=req,
            soul=soul,
            user=user,
            run=run,
            current_slot=current_slot,
        )

        # v2.14: 三态门禁 / 读空气已确认本轮需要回复 -> 用户发来的视频链接自动看片。
        try:
            await self._inject_shared_video_context(event, req, soul, umo)
        except Exception as exc:  # noqa: BLE001 - never block the reply
            logger.warning(f"[OnlyYou] shared video context hook failed: {exc}")

        # 表情包：只有该角色启用了表情包且图库非空时才注入清单，零 Token 开销。
        # （inline_tag / post_match 由这里处理；tool_call 由 Agent 工具集处理）
        await self._inject_sticker_prompt(event, req, soul, umo)

        # Agent 工具集：按当前 Soul / 状态 / 关系等级 / 冷却动态裁剪 req.func_tool，
        # 并只对可用工具注入提示词目录（表情清单只在 tool_call 模式下出现）。
        toolkit = self._agent_toolkit()
        if toolkit is not None:
            try:
                await toolkit.prepare_request_tools(
                    event=event,
                    req=req,
                    soul=soul,
                    user=user,
                    current_slot=current_slot,
                    umo=umo,
                )
            except Exception as exc:  # noqa: BLE001 - tool pruning must never block
                logger.warning(f"[OnlyYou] prepare agent tools failed: {exc}")

    # ==========================================================================
    # 3. Response Recording & Mutation Monologue Consumption (`on_llm_response`)
    # ==========================================================================
    @filter.on_llm_response()
    async def on_llm_response_hook(self, event: AstrMessageEvent, resp: LLMResponse):
        """Record the bot's reply into ``SessionBuffer`` and consume the one-shot mutation monologue."""
        await self._ensure_initialized()
        reply_text = (getattr(resp, "completion_text", "") or "").strip()
        if not reply_text:
            return

        umo = getattr(event, "unified_msg_origin", "") or "default_umo"
        soul = await self.soul_manager.resolve_soul(umo=umo, allow_llm_seed=False)

        # v2.14: some models prepend an English plan when the shared-video memory
        # block is present; strip it before recording / sending the reply.
        try:
            shared_video_turn = bool(event.get_extra("onlyyou_shared_video_injected"))
        except Exception:  # noqa: BLE001 - fake events may not support extras
            shared_video_turn = False
        if shared_video_turn:
            cleaned = _strip_leading_model_plan(reply_text)
            if cleaned != reply_text:
                logger.info(
                    "[OnlyYou] stripped %d chars of model plan from shared-video reply",
                    len(reply_text) - len(cleaned),
                )
                reply_text = cleaned
                try:
                    resp.completion_text = cleaned
                except Exception as exc:  # noqa: BLE001 - recording still uses cleaned
                    logger.debug(f"[OnlyYou] rewrite completion_text failed: {exc}")

        # 表情包：写入滑窗时把 `[表情:无语]` 换成可读短痕，既不留语法指令，
        # 也让下一轮记得自己刚发过什么表情（原始标记继续留给装饰阶段消费）。
        record_text = reply_text
        try:
            record_text = render_readable_trace(reply_text)
        except Exception as exc:  # noqa: BLE001 - recording must never break replies
            logger.debug(f"[OnlyYou] render sticker trace failed: {exc}")

        self.session_buffer.record_assistant_message(
            umo=umo,
            content=record_text,
            is_proactive=False,
            soul_name=soul.name,
            on_overflow_callback=getattr(self, "_on_window_overflow", None),
        )

        # v2.12: affinity is settled **only** for a turn the bot really answered
        # (cooldown + daily cap + AND promotion inside the relation manager).
        try:
            reply_user = await self.user_relation.resolve_user(
                event, soul_id=soul.soul_id
            )
            is_private = self.atmosphere_reader.is_private_event(event)
            is_direct = bool(getattr(event, "is_at_or_wake_command", False)) or is_private
            settle = getattr(
                self.user_relation, "record_effective_interaction", None
            )
            if callable(settle):
                before = (
                    int(getattr(reply_user, "interaction_count", 0) or 0),
                    round(float(getattr(reply_user, "affinity", 0.0) or 0.0), 2),
                )
                await settle(
                    soul.soul_id,
                    reply_user,
                    is_direct_mention=is_direct,
                    is_private=is_private,
                )
                after = (
                    int(getattr(reply_user, "interaction_count", 0) or 0),
                    round(float(getattr(reply_user, "affinity", 0.0) or 0.0), 2),
                )
                if after != before:
                    logger.info(
                        "[OnlyYou] Effective interaction settled for %s: "
                        "interactions %s -> %s, affinity %s -> %s",
                        getattr(reply_user, "global_uid", "?"),
                        before[0],
                        after[0],
                        before[1],
                        after[1],
                    )
        except Exception as exc:  # noqa: BLE001 - settlement must never break replies
            logger.warning(f"[OnlyYou] settle effective interaction failed: {exc}")

        # Consume the one-shot mutation monologue after the first post-mutation reply.
        run, current_slot, _ = await self.deck_engine.get_current_and_next_slot(
            soul_id=soul.soul_id,
            custom_cards=soul.state_event_cards,
            chronotype=soul.chronotype,
        )
        if current_slot.mutation_monologue:
            current_slot.mutation_monologue = ""
            await self.deck_engine.save_run(run)

        # 后置自动匹配模式：文本已经生成，按语义挑一张图补发（流式输出也安全）。
        try:
            await self._maybe_post_match_sticker(
                soul, umo, reply_text, action_type=current_slot.action_type
            )
        except Exception as exc:  # noqa: BLE001 - never break response recording
            logger.warning(f"[OnlyYou] post-match sticker hook failed: {exc}")

    # ==========================================================================
    # 4. Plugin-autonomous TTS (`on_decorating_result`, runs before native TTS)
    # ==========================================================================
    async def _tts_scope_matches(self, event: AstrMessageEvent, scope: str) -> bool:
        """Whether the current session falls into the configured TTS scope."""
        try:
            if scope == "all":
                return True
            is_private = self.atmosphere_reader.is_private_event(event)
            if scope == "private":
                return is_private
            if scope == "l3":
                umo = getattr(event, "unified_msg_origin", "") or "default_umo"
                tier = self._last_message_tier.get(umo)
                if tier is not None:
                    return tier == UserTier.L3_CORE
                # L3 private sessions are recorded by the message gate
                return umo in self._known_l3_umos.values()
        except Exception as exc:
            logger.debug(f"[OnlyYou] TTS scope check failed: {exc}")
        return False

    @filter.on_decorating_result()
    async def on_decorating_result_hook(self, event: AstrMessageEvent):
        """Decorate the outgoing chain: stickers first, then plugin TTS.

        AstrBot's ``ResultDecorateStage`` runs ``on_decorating_result`` hooks *before*
        segmented reply and native TTS.  Sticker markers must therefore be stripped
        and replaced with an ``Image`` **before** TTS reads the text (otherwise TTS
        would speak ``[表情:无语]``); the TTS pass then only rewrites the remaining
        ``Plain`` segments into a ``Record`` (unless ``dual_output`` is enabled).
        """
        try:
            await self._decorate_sticker_result(event)
        except Exception as exc:  # noqa: BLE001 - a sticker failure must not block
            logger.warning(f"[OnlyYou] sticker decorating hook failed: {exc}")
            # Safety net: even if matching / DB access failed, the raw marker must
            # never reach the chat bubble or the TTS synthesizer.
            self._force_strip_sticker_markers(event)
        # Agent 工具 after_text 模式：把工具暂存的表情包接在文字之后（仍先于 TTS）。
        toolkit = self._agent_toolkit()
        if toolkit is not None:
            try:
                await toolkit.decorate_pending_sticker(event)
            except Exception as exc:  # noqa: BLE001 - never block the reply
                logger.warning(f"[OnlyYou] pending sticker decoration failed: {exc}")
        try:
            umo = getattr(event, "unified_msg_origin", "") or "default_umo"
            try:
                soul = await self.soul_manager.resolve_soul(
                    umo=umo, allow_llm_seed=False
                )
            except Exception:
                soul = None
            tts_cfg = _hub_tts_config(self.model_hub, soul)
            if (tts_cfg.get("mode") or "off") == "off":
                return
            try:
                probability = float(tts_cfg.get("probability", 1.0))
            except (TypeError, ValueError):
                probability = 1.0
            if random.random() > probability:
                return
            scope = str(tts_cfg.get("scope") or "private")
            if not await self._tts_scope_matches(event, scope):
                return

            result = event.get_result()
            if result is None:
                return
            chain = getattr(result, "chain", None)
            if not chain:
                return
            is_llm_result = getattr(result, "is_llm_result", None)
            if callable(is_llm_result):
                try:
                    if not is_llm_result():
                        return
                except Exception:
                    pass

            plain_texts = []
            for comp in chain:
                if isinstance(comp, Plain):
                    plain_texts.append(str(getattr(comp, "text", "") or ""))
            text = "".join(plain_texts).strip()
            if not text:
                return

            audio_path = await _hub_synthesize(self.model_hub, text, soul)
            if not audio_path:
                return

            dual_output = bool(tts_cfg.get("dual_output"))
            new_chain = []
            replaced = False
            for comp in chain:
                if isinstance(comp, Plain):
                    if replaced:
                        continue
                    if dual_output:
                        new_chain.append(Plain(text))
                    try:
                        new_chain.append(
                            Record(file=audio_path, url=audio_path, text=text)
                        )
                    except TypeError:  # older AstrBot Record signature
                        new_chain.append(Record(file=audio_path))
                    replaced = True
                else:
                    new_chain.append(comp)
            if replaced:
                result.chain = new_chain
        except Exception as exc:
            logger.warning(f"[OnlyYou] TTS decorating hook failed: {exc}")

    # ==========================================================================
    # 5. Diagnostic & Management Command (`/onlyyou`, alias `/oy`)
    # ==========================================================================
    # Registered as an AstrBot **command group** so that the AstrBot dashboard
    # command manager nests every sub-command (status / state / reroll / tier /
    # memory / surf / unread / help) under `onlyyou` instead of listing them as
    # standalone root commands. Each sub-command handler below is a thin
    # delegate; all real logic lives in `_dispatch_onlyyou`.
    #
    # NOTE: the group function itself is never executed by AstrBot (the wake
    # stage only uses its CommandGroupFilter for matching and for the
    # "参数不足" command tree); keep it as a no-op.
    #
    # NOTE: `@onlyyou.command(...)` MUST be the decorator applied first, i.e.
    # the one closest to `def` (below `@filter.permission_type`). AstrBot's
    # `get_handler_or_create()` returns the already-created metadata and drops
    # the `sub_command=True` marker when any other decorator touches the
    # handler first — the dashboard then shows `/onlyyou status` etc. as
    # ordinary root commands and the group has no `sub_commands`.
    # `test_onlyyou_subcommands_register_before_permission` freezes this order.
    @filter.command_group("onlyyou", alias={"oy"})
    def onlyyou(self):
        """OnlyYou 调试与管理指令组（状态 / 日程 / 关系 / 记忆 / 冲浪 / 未读）"""
        pass

    @filter.permission_type(filter.PermissionType.ADMIN)
    @onlyyou.command("status")
    async def onlyyou_status(self, event: AstrMessageEvent):
        """查看角色卡、24h 动态时间轴、固定护甲档位与进度、微调配额、今日繁忙成果"""
        async for result in self._dispatch_onlyyou(event, "status"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @onlyyou.command("state")
    async def onlyyou_state(self, event: AstrMessageEvent):
        """强制切换当前时间块状态（RESTING|BUSY|IDLE [标题]；护甲按行动类型自动取固定档位）"""
        async for result in self._dispatch_onlyyou(event, "state"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @onlyyou.command("reroll")
    async def onlyyou_reroll(self, event: AstrMessageEvent):
        """按专属行动卡池与作息曲线重新抽取今日 24h 动态时间轴"""
        async for result in self._dispatch_onlyyou(event, "reroll"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @onlyyou.command("tier")
    async def onlyyou_tier(self, event: AstrMessageEvent):
        """查看或修改用户关系等级（1=L1普通 / 2=L2重要 / 3=★L3核心管理员级）"""
        async for result in self._dispatch_onlyyou(event, "tier"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @onlyyou.command("memory")
    async def onlyyou_memory(self, event: AstrMessageEvent):
        """管理分级记忆与遗忘 GC（list / add / extract / gc）"""
        async for result in self._dispatch_onlyyou(event, "memory"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @onlyyou.command("surf")
    async def onlyyou_surf(self, event: AstrMessageEvent):
        """在 IDLE 状态下立即触发一次赛博冲浪看片与吐槽分享"""
        async for result in self._dispatch_onlyyou(event, "surf"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @onlyyou.command("qzone")
    async def onlyyou_qzone(self, event: AstrMessageEvent):
        """QQ 空间动态：status 连接状态 / post 立即发一条说说 / check 立即巡检评论与好友动态"""
        async for result in self._dispatch_onlyyou(event, "qzone"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @onlyyou.command("unread")
    async def onlyyou_unread(self, event: AstrMessageEvent):
        """查看未读消息队列 / 立即补回 / 清空（list / flush / clear）"""
        async for result in self._dispatch_onlyyou(event, "unread"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @onlyyou.command("help")
    async def onlyyou_help(self, event: AstrMessageEvent):
        """显示 OnlyYou 完整指令列表"""
        async for result in self._dispatch_onlyyou(event, "help"):
            yield result

    def _onlyyou_help_text(self) -> str:
        """Complete `/onlyyou` command list (shared by `help` and typo fallback)."""
        return (
            "OnlyYou 指令列表（别名 /oy，仅管理员可用；直接发送 /onlyyou 可查看指令树）：\n"
            "• /onlyyou status - 查看 24h 动态时间轴、繁忙进度与今日繁忙成果\n"
            "• /onlyyou state <RESTING|BUSY|IDLE> [标题] - 切换当前时间块状态（护甲按行动类型固定档位）\n"
            "• /onlyyou reroll - 重抽专属行动卡池（今日时间轴保持不变，明日生效）\n"
            "• /onlyyou tier [user_id] [1|2|3] - 查看或修改用户关系等级（★L3=管理员级，无好感度）\n"
            "• /onlyyou memory [list|gc|extract|add] - 管理三级记忆与遗忘GC\n"
            "• /onlyyou surf - 在 IDLE 状态下触发一次刷视频\n"
            "• /onlyyou qzone [status|post|check] - QQ 空间连接状态 / 立即发一条说说 / 立即巡检评论与好友动态\n"
            "• /onlyyou unread [list|flush|clear] - 查看/立即补回/清空因休息或繁忙错过的未读消息\n"
            "• /onlyyou help - 显示本指令列表"
        )

    async def _dispatch_onlyyou(self, event: AstrMessageEvent, default_sub: str = "status"):
        """Shared implementation for every `/onlyyou` sub-command."""
        await self._ensure_initialized()
        umo = getattr(event, "unified_msg_origin", "") or "default_umo"
        raw_msg = (getattr(event, "message_str", "") or "").strip()
        tokens = raw_msg.split()
        # Strip command token ("/onlyyou", "onlyyou", "/oy", "oy")
        if tokens and tokens[0].lstrip("/").lower() in ("onlyyou", "oy"):
            tokens = tokens[1:]

        sub = tokens[0].lower() if tokens else default_sub
        soul = await self.soul_manager.resolve_soul(umo=umo)
        user = await self.user_relation.resolve_user(event, soul_id=soul.soul_id)

        if sub == "status":
            run, cur_slot, next_slot = await self.deck_engine.get_current_and_next_slot(
                soul_id=soul.soul_id,
                custom_cards=soul.state_event_cards,
                chronotype=soul.chronotype,
            )
            # Lazily settle finished BUSY_TASK blocks so "今日繁忙成果" is fresh.
            await self._settle_finished_busy_blocks(soul, run)

            chrono_label = {
                "early": "早起型",
                "normal": "规律型",
                "night_owl": "夜猫子",
            }.get(soul.chronotype, "规律型")
            progress_pct = cur_slot.get_progress_pct()
            start_time, end_time = cur_slot.format_time_range().split("-")
            mut_tag = " [⚡已微调]" if cur_slot.mutated else ""
            slot_lines = []
            for s in run.slots:
                marker = "👉 " if s.slot_key == cur_slot.slot_key else "   "
                s_mut_tag = " [⚡已微调]" if s.mutated else ""
                slot_lines.append(
                    f"{marker}{s.format_time_range()} [{s.action.label}] "
                    f"{s.state.value} | {s.title} (护甲:Lv.{s.action.armor_tier}·{s.armor}){s_mut_tag}"
                )
            busy_results = [
                s for s in run.settled_busy_results() if s.completion_result
            ]
            if busy_results:
                busy_lines = [
                    f"- 【{s.title}】{s.completion_result}" for s in busy_results
                ]
            else:
                busy_lines = ["- （还没有忙完什么事）"]
            text = (
                f"🌟 【OnlyYou 状态面板】\n"
                f"• 当前角色卡：{soul.name} ({soul.soul_id}) —— {soul.archetype} (作息:{chrono_label})\n"
                f"• 你的关系等级：{user.tier.label} (ID: {user.global_uid}, 互动:{user.interaction_count}次)\n"
                f"• 今日基调卡：【{run.vigor_title}】{run.vigor_desc}\n"
                f"• 当前时间块：【{cur_slot.action.label}】{cur_slot.state.value} | "
                f"{cur_slot.title} (护甲:Lv.{cur_slot.action.armor_tier}·{cur_slot.armor}){mut_tag}\n"
                f"• 当前进度：{progress_pct}% ({start_time}-{end_time})\n"
                f"• 今日微调配额：{run.mutations_used}/{self.schedule_mutator.max_mutations_per_day} 次\n"
                f"• 未读消息：群聊 {self.session_buffer.get_unread_count(is_private=False)} 条 / "
                f"私聊 {self.session_buffer.get_unread_count(is_private=True)} 条"
                f"（/onlyyou unread 查看 · flush 立即补回）\n"
                f"\n📅 【今日动态时间轴 ({run.date_str})】\n"
                + "\n".join(slot_lines)
                + "\n\n🏆 【今日繁忙成果】\n"
                + "\n".join(busy_lines)
            )
            yield event.plain_result(text)
            return

        if sub == "unread":
            action = tokens[1].lower() if len(tokens) >= 2 else "list"
            if action == "clear":
                removed = self.session_buffer.clear_unread()
                yield event.plain_result(f"🧹 已清空未读消息队列（{removed} 条）。")
                return
            if action == "flush":
                run, cur_slot, _ = await self.deck_engine.get_current_and_next_slot(
                    soul_id=soul.soul_id,
                    custom_cards=soul.state_event_cards,
                    chronotype=soul.chronotype,
                )
                await self._settle_finished_busy_blocks(soul, run)
                if cur_slot.state != BotState.IDLE:
                    yield event.plain_result(
                        f"⛔ 当前处于【{cur_slot.state.value} ({cur_slot.title})】，"
                        "未读补回仅在 IDLE 空闲状态下执行（休息/繁忙时不打扰）。"
                    )
                    return
                private_done = await self._catch_up_private_unread(
                    soul, run, cur_slot
                )
                group_sent = await self._run_idle_roam_action(soul, run, cur_slot)
                yield event.plain_result(
                    "📨 未读补回执行完毕：\n"
                    f"• 私聊主动补回：{private_done} 个会话\n"
                    f"• 群聊翻群/记忆联想：{'已发送' if group_sent else '本次未发送'}\n"
                    f"• 剩余未读：群 {self.session_buffer.get_unread_count(is_private=False)} 条 / "
                    f"私聊 {self.session_buffer.get_unread_count(is_private=True)} 条"
                )
                return

            group_chats = self.session_buffer.list_unread_chats(private=False, limit=20)
            private_chats = self.session_buffer.list_unread_chats(private=True, limit=20)
            lines = [
                "📬 【OnlyYou 未读消息队列】"
                f"共 {self.session_buffer.get_unread_total()} 条"
            ]
            if group_chats:
                lines.append("👥 群聊：")
                for umo, batch in group_chats:
                    latest = batch[-1]
                    lines.append(
                        f"- {umo}: {len(batch)} 条 | 最近 "
                        f"{str(getattr(latest, 'sender_name', '') or '')}: "
                        f"{str(getattr(latest, 'content', '') or '')[:28]}"
                    )
            if private_chats:
                lines.append("💬 私聊：")
                for umo, batch in private_chats:
                    latest = batch[-1]
                    lines.append(
                        f"- {umo}: {len(batch)} 条 | 来自 "
                        f"{str(getattr(latest, 'sender_name', '') or '')} "
                        f"({str(getattr(latest, 'user_tier_label', '') or '')})"
                    )
            if not group_chats and not private_chats:
                lines.append("- （当前没有未读消息）")
            lines.append("提示：/onlyyou unread flush 在 IDLE 下立即补回；clear 清空。")
            yield event.plain_result("\n".join(lines))
            return

        if sub == "state":
            if len(tokens) < 2:
                yield event.plain_result("用法：/onlyyou state <RESTING|BUSY|IDLE> [事件标题]（护甲按行动类型自动取固定档位）")
                return
            state_name = tokens[1].upper()
            if state_name not in BotState.__members__:
                yield event.plain_result("状态必须是 RESTING、BUSY 或 IDLE 之一。")
                return
            new_state = BotState(state_name)
            new_title = tokens[2] if len(tokens) >= 3 else None
            # v2.6: armor is a fixed per-action tier now (ActionType.fixed_armor);
            # the legacy 4th token is intentionally ignored.
            slot = await self.deck_engine.force_set_current_state(
                soul_id=soul.soul_id,
                new_state=new_state,
                new_title=new_title,
            )
            yield event.plain_result(
                f"✅ 已将当前时段【{slot.label}】强制切换为：{slot.state.value} —— {slot.title} "
                f"(护甲档位: Lv.{slot.action.armor_tier}·{slot.armor})"
            )
            return

        if sub == "reroll":
            # v2.9: freeze today's already-materialized timeline first, then clear
            # the Soul's action-card pool and generate a brand-new one (tomorrow on).
            run = await self.deck_engine.get_or_build_today_run(
                soul_id=soul.soul_id,
                custom_cards=soul.state_event_cards,
                force_reroll=False,
                chronotype=soul.chronotype,
            )
            _, cur_slot, _ = await self.deck_engine.get_current_and_next_slot(
                soul_id=soul.soul_id,
                custom_cards=soul.state_event_cards,
                chronotype=soul.chronotype,
            )
            try:
                cards, card_source = await self.soul_manager.regenerate_action_cards(
                    soul.soul_id
                )
            except Exception as e:
                yield event.plain_result(f"❌ 重抽专属行动卡池失败：{e}")
                return
            source_label = "AI 生成" if card_source == "ai" else "离线兜底"
            card_lines = "\n".join(
                f"- [{card.action.label}] {card.title}"
                f"（{card.min_hours:g}~{card.max_hours:g}h）"
                for card in cards
            )
            yield event.plain_result(
                f"🎲 已重抽专属行动卡池（{len(cards)} 张 · {source_label}）！\n"
                f"• 今日时间轴保持不变：{len(run.slots)} 块"
                f"（当前：【{cur_slot.action.label}】{cur_slot.state.value} | {cur_slot.title}）\n"
                f"• 新行动卡池（明日 00:00 起从新卡池抽取）：\n{card_lines}"
            )
            return

        if sub == "tier":
            if len(tokens) == 1:
                if user.tier == UserTier.L3_CORE:
                    yield event.plain_result(
                        f"💖 你的当前关系等级：{user.tier.label} (ID: {user.global_uid}, "
                        f"互动:{user.interaction_count}次) —— ★L3 管理员级（不需要好感度；"
                        f"可在关系页「⋯」菜单或 /onlyyou tier <uid> 3 调整）"
                    )
                else:
                    yield event.plain_result(
                        f"💖 你的当前关系等级：{user.tier.label} (ID: {user.global_uid}, "
                        f"互动:{user.interaction_count}次, 好感:{user.affinity:.1f})"
                    )
                return
            if len(tokens) >= 3 and tokens[2] in ("1", "2", "3"):
                target_uid = tokens[1]
                new_tier = UserTier(int(tokens[2]))
                updated = await self.user_relation.set_user_tier(
                    target_uid, new_tier, soul_id=soul.soul_id
                )
                extra = ""
                if new_tier == UserTier.L3_CORE:
                    extra = (
                        " —— ★L3 = 管理员级：不参与好感度、不会被自动晋升，"
                        "请在控制台关系页「⋯」菜单管理"
                    )
                yield event.plain_result(
                    f"✅ 已将用户 `{updated.global_uid}` 的关系等级设置为：{updated.tier.label}{extra}"
                )
                return
            yield event.plain_result(
                "用法：/onlyyou tier [user_id] [1|2|3]（1=L1普通 / 2=L2重要 / 3=★L3管理员级）"
            )
            return

        if sub == "memory":
            action = tokens[1].lower() if len(tokens) >= 2 else "list"
            if action == "gc":
                stats = await self.memory_manager.run_forgetting_gc()
                yield event.plain_result(
                    f"🗑️ 定时遗忘清理 (Forgetting GC) 执行完毕：\n"
                    f"- 清理过期 Tier1 瞬时记忆：{stats['deleted_tier1']} 条\n"
                    f"- 活力归零物理删除 Tier2 记忆：{stats['deleted_tier2']} 条\n"
                    f"- 衰减结算 Tier2 记忆：{stats['decayed_tier2']} 条\n"
                    f"- 访问强化晋升 Tier3 核心记忆：{stats['promoted_to_tier3']} 条"
                )
                return
            if action == "extract":
                # v2.10: the extraction transcript carries one [YYYY-MM-DD HH:MM]
                # stamp per message plus the covered window range.
                transcript = self.session_buffer.get_extraction_transcript(
                    umo=umo, max_turns=15
                )
                count = await self.memory_manager.extract_memories_from_transcript(
                    soul_id=soul.soul_id,
                    soul_name=soul.name,
                    transcript_text=transcript,
                    umo=umo,
                )
                yield event.plain_result(f"🧠 已从当前会话滑窗提炼并入库 {count} 条分级记忆。")
                return
            if action == "add" and len(tokens) >= 6:
                if not self.memory_manager.enabled:
                    yield event.plain_result(
                        "🧠 分级记忆已在 Pages「设置 → 记忆」中关闭（enable_tiered_memory=false），"
                        "本次未写入。"
                    )
                    return
                mtier = int(tokens[2]) if tokens[2] in ("1", "2", "3") else 2
                imp = int(tokens[3]) if tokens[3].isdigit() else 6
                kws = tokens[4]
                content = " ".join(tokens[5:])
                mid = await self.memory_manager.add_memory(
                    soul_id=soul.soul_id,
                    content=content,
                    keywords=kws,
                    importance=imp,
                    user_id=user.global_uid,
                    user_tier=int(user.tier.value),
                    memory_tier=mtier,
                )
                yield event.plain_result(f"✅ 已写入记忆 ID={mid} (Tier={mtier}, 重要度={imp})：{content[:50]}")
                return

            # v2.12: reclaim overdue T1 rows before showing the list.
            cleaner = getattr(self.memory_manager, "cleanup_tier1", None)
            if callable(cleaner):
                try:
                    await cleaner()
                except Exception as exc:  # noqa: BLE001 - list must still render
                    logger.debug(f"[OnlyYou] list-time T1 cleanup failed: {exc}")
            mems = await self.memory_manager.retrieve_candidates(
                soul_id=soul.soul_id, user_id=user.global_uid, limit=15
            )
            if not mems:
                yield event.plain_result("🧠 当前暂无存储的分级记忆。")
                return
            lines = [f"🧠 【{soul.name} 的分级记忆库 (Top {len(mems)})】"]
            for m in mems:
                t_label = {1: "T1瞬时", 2: "T2近期", 3: "T3核心"}[m.memory_tier]
                # v2.10: show the memory formation time (its relative-time anchor).
                formed = describe_time_anchor(m.created_at)
                formed_text = f"|形成:{formed}" if formed else ""
                # v2.12: four-value classification (and archive marker).
                type_text = f"|{m.to_dict().get('memory_type_label') or '短期情节'}"
                archived_text = "|已归档" if m.is_superseded else ""
                lines.append(
                    f"- #{m.id} [{t_label}{type_text}|重要度:{m.importance}"
                    f"|活力:{m.vitality:.0f}|召回:{m.access_count}"
                    f"{formed_text}{archived_text}] {m.content} (关键词:{m.keywords})"
                )
            yield event.plain_result("\n".join(lines))
            return

        if sub == "qzone":
            pipeline = getattr(self, "qzone_pipeline", None)
            if pipeline is None:
                yield event.plain_result("❌ QQ 空间流水线未初始化。")
                return
            action = tokens[1].lower() if len(tokens) >= 2 else "status"
            if action == "status":
                status = await pipeline.status(soul)
                credentials = status.get("credentials") or {}
                gates = status.get("gates") or {}
                switches = status.get("switches") or {}
                lines = [
                    "🌌 【OnlyYou QQ 空间状态】",
                    "• 总开关："
                    + ("已开启" if status.get("enabled") else "已关闭（Pages「动态」页可开启）"),
                    "• 空间凭证："
                    + ("✅ " if credentials.get("ready") else "⚠️ ")
                    + str(credentials.get("message") or credentials.get("error") or "未获取"),
                ]
                if credentials.get("uin"):
                    source_label = (
                        "协议端自动" if credentials.get("source") == "auto" else "手动备用 Cookie"
                    )
                    lines.append(f"• 绑定 QQ：{credentials.get('uin')}（{source_label}）")
                lines.append(
                    f"• 今日已发：{gates.get('posts_today', 0)}/"
                    f"{gates.get('daily_max', 0) or '不限'} 条"
                    f" | 冷却 {gates.get('cooldown_minutes', 0)} 分钟"
                    f" | 触发概率 {gates.get('trigger_probability', 0)}%"
                )
                lines.append(
                    "• 巡检开关：回复评论 "
                    + ("开" if switches.get("auto_reply_comments") else "关")
                    + " / 点赞好友 "
                    + ("开" if switches.get("auto_like_friends") else "关")
                    + " / 评论好友 "
                    + ("开" if switches.get("auto_comment_friends") else "关")
                )
                onebot = status.get("onebot") or {}
                channel = str(status.get("publish_channel") or "")
                if channel == "onebot":
                    lines.append(
                        "• 发布通道：协议端直发"
                        f"（{onebot.get('app') or 'OneBot'} {onebot.get('version') or ''}，发/删免 Cookie）"
                    )
                elif channel == "cookie":
                    lines.append("• 发布通道：Web Cookie（备用凭证）")
                elif onebot.get("bound"):
                    lines.append(
                        "• 发布通道：协议端直发待验证"
                        f"（{onebot.get('app') or 'OneBot'}）；评论巡检仍需要 Cookie"
                    )
                else:
                    lines.append("• 发布通道：未绑定 OneBot 协议端，且没有可用 Cookie")
                if status.get("can_publish"):
                    lines.append("• 当前可自动发说说：✅（冷却与每日上限均已通过）")
                else:
                    lines.append(
                        "• 当前不可自动发说说："
                        + str(status.get("publish_blocked_reason") or "未知原因")
                    )
                yield event.plain_result("\n".join(lines))
                return
            if not pipeline.is_enabled(soul):
                yield event.plain_result(
                    "📴 空间动态总开关已关闭：请先在 Pages「动态」页开启该角色的 QQ 空间动态。"
                )
                return
            run, cur_slot, _ = await self.deck_engine.get_current_and_next_slot(
                soul_id=soul.soul_id,
                custom_cards=soul.state_event_cards,
                chronotype=soul.chronotype,
            )
            await self._settle_finished_busy_blocks(soul, run)
            if action == "post":
                draft = await pipeline.draft_post(
                    soul, run=run, current_slot=cur_slot
                )
                if not draft.get("content"):
                    yield event.plain_result("🌌 本次没有生成出可发布的说说草稿。")
                    return
                result = await pipeline.publish_post(
                    soul,
                    draft["content"],
                    source_type=draft["source_type"],
                    run=run,
                    current_slot=cur_slot,
                    force=True,
                )
                if not result.get("ok"):
                    yield event.plain_result(f"❌ 发说说失败：{result.get('message')}")
                    return
                yield event.plain_result(
                    f"🌌 【已发布 QQ 空间说说 · {draft.get('source_label')}】\n"
                    f"{result.get('content')}\n"
                    f"• tid: {result.get('tid')}"
                )
                return
            if action == "check":
                if cur_slot.state != BotState.IDLE:
                    yield event.plain_result(
                        f"⛔ 当前处于【{cur_slot.state.value} ({cur_slot.title})】，"
                        "空间巡检仅在 IDLE 空闲状态下执行（休息 / 繁忙时不打扰）。"
                    )
                    return
                stats = await pipeline.run_idle_cycle(
                    soul=soul,
                    run=run,
                    current_slot=cur_slot,
                    allow_publish=False,
                )
                if not stats.get("ok"):
                    yield event.plain_result(
                        f"⚠️ 空间巡检未完成：{stats.get('message') or '未知原因'}"
                    )
                    return
                yield event.plain_result(
                    "🌌 【QQ 空间巡检完成】\n"
                    f"• 回复自己说说的新评论：{stats.get('replied', 0)} 条"
                    f"（忽略 {stats.get('ignored', 0)} 条）\n"
                    f"• 给好友说说点赞：{stats.get('liked', 0)} 条"
                    f" / 评论：{stats.get('commented', 0)} 条"
                )
                return
            yield event.plain_result("用法：/onlyyou qzone [status|post|check]")
            return

        if sub == "surf":
            if not self._surfing_enabled(soul):
                yield event.plain_result(
                    "📴 赛博冲浪总开关已关闭：当前角色不再主动刷视频，"
                    "SURF 时段会自动降级为空闲闲逛。请先在 Pages「冲浪」页开启总开关。"
                )
                return
            cur_slot = await self.deck_engine.get_current_slot(
                soul_id=soul.soul_id,
                custom_cards=soul.state_event_cards,
                chronotype=soul.chronotype,
            )
            if not StateController.can_surf_video(cur_slot.state):
                yield event.plain_result(
                    f"⛔ 当前处于【{cur_slot.state.value} ({cur_slot.title})】，冲浪管线已挂起（仅在 IDLE 空闲状态下刷视频）。"
                )
                return
            review = await self.surfing_pipeline.surf_once(
                soul=soul, current_state=cur_slot.state, umo=umo
            )
            if not review:
                yield event.plain_result("📱 本次冲浪未获取到新视频。")
                return
            yield event.plain_result(
                f"📱 【赛博冲浪完成】\n"
                f"• 视频：《{review.video.title}》(UP: {review.video.author})\n"
                f"• 链接：{review.video.share_url}\n"
                f"• 多模态评分：{review.score}/100\n"
                f"• {soul.name}的观后吐槽：{review.commentary}"
            )
            return

        yield event.plain_result(self._onlyyou_help_text())
