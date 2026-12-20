"""AstrBot Agent 函数工具集（``@filter.llm_tool`` 的业务实现）(`core/agent_tools.py`).

职责
----
1. **按回合安全裁剪 ``ToolSet``**：``@filter.llm_tool`` 是插件级静态注册的，本轮
   不可用的工具（角色没图库 / 关了空间 / 繁忙 / 冷却 / 关系等级不够）必须从
   ``req.func_tool`` 中移除。这里先做回合级浅拷贝（优先
   ``get_full_tool_set()``，否则 ``copy.copy`` + 复制 ``tools`` 列表），**绝不修改
   全局共享的 ToolSet**。
2. **五个工具的可用性判定与执行**（其中 ``onlyyou_send_sticker`` 属已废弃的内置
   表情包发送，受 ``sticker_send_enabled`` 总开关控制，默认关闭）：
   ``onlyyou_send_sticker`` / ``onlyyou_recall_memory`` / ``onlyyou_save_memory`` /
   ``onlyyou_get_schedule`` / ``onlyyou_publish_qzone``。
3. **单轮频控与滑窗留痕**：所有计数器存在 ``event`` extras（回合级），失败 / 冷却
   只降级成一句中文工具结果，绝不把异常抛给 AgentRunner。
4. **非流式「先文字后配图」**：``after_text`` 模式把命中的表情包暂存在 event
   extras，由 ``on_decorating_result``（先于原生 TTS）挂到文字之后。

设计约束
--------
* 只依赖鸭子类型：离线测试用 ``SimpleNamespace`` 假插件即可跑通。
* 所有公开方法都防御式返回字符串（工具结果），不向框架抛异常。
"""

from __future__ import annotations

import copy
import inspect
import re
from datetime import datetime
from typing import Any, Optional

from .platform_bridge import PlatformBridge
from .state_machine import ActionType

try:  # pragma: no cover - exercises the real AstrBot package when available
    from astrbot.api import logger
except ImportError:  # offline unit tests / no AstrBot container
    import logging

    logger = logging.getLogger("onlyyou.agent_tools")


#: 本插件注册的全部 Agent 工具名（顺序即提示词里的展示顺序）。
AGENT_TOOL_NAMES = (
    "onlyyou_send_sticker",
    "onlyyou_recall_memory",
    "onlyyou_save_memory",
    "onlyyou_get_schedule",
    "onlyyou_publish_qzone",
)

#: 工具名 -> 普通配置里的逐项开关。
TOOL_ENABLE_KEYS = {
    "onlyyou_send_sticker": "tool_send_sticker_enabled",
    "onlyyou_recall_memory": "tool_recall_memory_enabled",
    "onlyyou_save_memory": "tool_save_memory_enabled",
    "onlyyou_get_schedule": "tool_get_schedule_enabled",
    "onlyyou_publish_qzone": "tool_publish_qzone_enabled",
}

#: 除「发布空间说说」外默认开启。
TOOL_ENABLE_DEFAULTS = {
    "onlyyou_send_sticker": True,
    "onlyyou_recall_memory": True,
    "onlyyou_save_memory": True,
    "onlyyou_get_schedule": True,
    "onlyyou_publish_qzone": False,
}

#: 回合级 extras 键。
TOOL_CONTEXT_KEY = "onlyyou_agent_tool_context"
PENDING_STICKER_KEY = "onlyyou_pending_tool_sticker"
TOOL_AVAILABLE_KEY = "onlyyou_agent_tools_available"
_COUNT_KEYS = {
    "onlyyou_send_sticker": "onlyyou_tool_sticker_calls",
    "onlyyou_recall_memory": "onlyyou_tool_recall_calls",
    "onlyyou_save_memory": "onlyyou_tool_save_calls",
    "onlyyou_get_schedule": "onlyyou_tool_schedule_calls",
    "onlyyou_publish_qzone": "onlyyou_tool_qzone_calls",
}
_MAX_CALLS = {
    "onlyyou_send_sticker": 1,
    "onlyyou_recall_memory": 2,
    "onlyyou_save_memory": 2,
    "onlyyou_get_schedule": 3,
    "onlyyou_publish_qzone": 1,
}

_MISSING = object()
_WHITESPACE_RE = re.compile(r"\s+")


# ==============================================================================
# 通用小工具
# ==============================================================================
def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on", "enable", "enabled", "开启"):
            return True
        if text in ("0", "false", "no", "off", "disable", "disabled", "关闭", ""):
            return False
    return default


def _as_int(value: Any, default: int, low: Optional[int] = None, high: Optional[int] = None) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = default
    if low is not None:
        number = max(low, number)
    if high is not None:
        number = min(high, number)
    return number


def _clean(value: Any, max_chars: int = 400) -> str:
    if value is None:
        return ""
    return _WHITESPACE_RE.sub(" ", str(value)).strip()[:max_chars]


def _soul_id(soul: Any) -> str:
    return str(getattr(soul, "soul_id", "") or "")


def _soul_name(soul: Any) -> str:
    return _clean(getattr(soul, "name", ""), 40) or "角色"


def _user_tier(user: Any) -> int:
    raw = getattr(user, "tier", 1)
    try:
        return max(1, min(3, int(raw)))
    except (TypeError, ValueError):
        return 1


def _user_uid(user: Any) -> str:
    return str(getattr(user, "global_uid", "") or "")


def _action_type(value: Any) -> Optional[ActionType]:
    if isinstance(value, ActionType):
        return value
    raw = getattr(value, "action_type", value)
    return ActionType.coerce(raw, None)


def _event_get_extra(event: Any, key: str, default: Any = None) -> Any:
    getter = getattr(event, "get_extra", None)
    if callable(getter):
        try:
            return getter(key, default)
        except TypeError:
            try:
                value = getter(key)
                return default if value is None else value
            except Exception:  # noqa: BLE001 - fake event without extras
                return default
        except Exception:  # noqa: BLE001
            return default
    extras = getattr(event, "_extras", None)
    if isinstance(extras, dict):
        return extras.get(key, default)
    return default


def _event_set_extra(event: Any, key: str, value: Any) -> None:
    setter = getattr(event, "set_extra", None)
    if callable(setter):
        try:
            setter(key, value)
        except Exception:  # noqa: BLE001 - extras are best effort
            pass


def _cfg_get(plugin: Any, key: str, default: Any = None) -> Any:
    manager = getattr(plugin, "config_manager", None)
    if manager is not None:
        getter = getattr(manager, "get", None)
        if callable(getter):
            try:
                value = getter(key, _MISSING)
                if value is not _MISSING:
                    return value
            except Exception:  # noqa: BLE001 - duck-typed config in tests
                pass
    config = getattr(plugin, "config", None) or {}
    try:
        for group in config.values():
            if isinstance(group, dict) and key in group:
                return group[key]
    except Exception:  # noqa: BLE001
        pass
    return default


def _cfg_bool(plugin: Any, key: str, default: bool) -> bool:
    return _as_bool(_cfg_get(plugin, key, default), default)


def _cfg_int(plugin: Any, key: str, default: int, low: int, high: int) -> int:
    return _as_int(_cfg_get(plugin, key, default), default, low, high)


def _cfg_text(plugin: Any, key: str, default: str) -> str:
    value = _cfg_get(plugin, key, default)
    text = str(value or "").strip().lower()
    return text or default


def _memory_enabled(plugin: Any) -> bool:
    manager = getattr(plugin, "memory_manager", None)
    if manager is None:
        return False
    return bool(getattr(manager, "enabled", True))


def _master_enabled(plugin: Any) -> bool:
    return _cfg_bool(plugin, "agent_tools_enabled", True)


def _tool_enabled(plugin: Any, tool_name: str) -> bool:
    key = TOOL_ENABLE_KEYS.get(tool_name, "")
    if not key:
        return False
    return _cfg_bool(plugin, key, TOOL_ENABLE_DEFAULTS.get(tool_name, False))


def _bump_call_count(event: Any, tool_name: str) -> bool:
    """Increase the per-turn call counter; ``False`` when the hard limit is hit."""
    limit = _MAX_CALLS.get(tool_name, 1)
    key = _COUNT_KEYS.get(tool_name, "")
    if not key:
        return True
    used = _as_int(_event_get_extra(event, key, 0), 0, 0)
    if used >= limit:
        return False
    _event_set_extra(event, key, used + 1)
    return True


def _turn_streaming(plugin: Any, event: Any, umo: str) -> bool:
    extra = _event_get_extra(event, "enable_streaming", None)
    if extra is not None:
        return _as_bool(extra, False)
    bridge = getattr(plugin, "platform_bridge", None)
    checker = getattr(bridge, "is_streaming_enabled", None)
    if callable(checker):
        try:
            return bool(checker(umo))
        except Exception:  # noqa: BLE001 - degrade to non-streaming
            return False
    return False


# ==============================================================================
# ToolSet 安全克隆 / 裁剪
# ==============================================================================
class _FallbackToolSet:
    """Minimal ToolSet duck type for offline tests / exotic framework versions."""

    def __init__(self, tools: Optional[list[Any]] = None) -> None:
        self.tools = list(tools or [])

    def empty(self) -> bool:
        return not self.tools

    def add_tool(self, tool: Any) -> None:
        self.tools.append(tool)

    def remove_tool(self, name: str) -> None:
        self.tools = [tool for tool in self.tools if getattr(tool, "name", "") != name]

    def get_tool(self, name: str) -> Any:
        for tool in self.tools:
            if getattr(tool, "name", "") == name:
                return tool
        return None

    def names(self) -> list[str]:
        return [str(getattr(tool, "name", "")) for tool in self.tools]

    def merge(self, other: Any) -> None:
        for tool in getattr(other, "tools", []) or []:
            self.add_tool(tool)

    def __len__(self) -> int:
        return len(self.tools)

    def __iter__(self):
        return iter(self.tools)

    def __bool__(self) -> bool:
        return bool(self.tools)


def clone_tool_set(tool_set: Any) -> Any:
    """Return a per-turn copy; the shared/global ``ToolSet`` is never mutated."""
    if tool_set is None:
        return None
    full_getter = getattr(tool_set, "get_full_tool_set", None)
    if callable(full_getter):
        try:
            cloned = full_getter()
            if (
                cloned is not None
                and cloned is not tool_set
                and hasattr(cloned, "tools")
            ):
                return cloned
        except Exception as exc:  # noqa: BLE001 - fall back to copy.copy
            logger.debug(f"[OnlyYou] get_full_tool_set failed: {exc}")
    try:
        cloned = copy.copy(tool_set)
        tools = list(getattr(tool_set, "tools", []) or [])
        try:
            cloned.tools = tools
        except Exception:  # noqa: BLE001 - read-only attribute -> proxy
            return _FallbackToolSet(tools)
        return cloned
    except Exception as exc:  # noqa: BLE001 - exotic tool set -> proxy
        logger.debug(f"[OnlyYou] clone tool set failed: {exc}")
        return _FallbackToolSet(list(getattr(tool_set, "tools", []) or []))


def _tool_names(tool_set: Any) -> list[str]:
    names: list[str] = []
    for tool in getattr(tool_set, "tools", []) or []:
        name = str(getattr(tool, "name", "") or "")
        if name:
            names.append(name)
    return names


def prune_request_tools(req: Any, disabled_tool_names: Any) -> dict[str, Any]:
    """Clone ``req.func_tool`` and remove the disabled ``onlyyou_*`` tools.

    Returns ``{"cloned": bool, "removed": [...], "remaining": [...]}``.  Only names
    in :data:`AGENT_TOOL_NAMES` are ever touched, so unrelated framework tools
    (MCP / builtin / subagent handoffs) are preserved byte-for-byte.
    """
    result: dict[str, Any] = {"cloned": False, "removed": [], "remaining": []}
    tool_set = getattr(req, "func_tool", None)
    if tool_set is None:
        return result
    cloned = clone_tool_set(tool_set)
    if cloned is None:
        return result
    wanted = {
        str(name)
        for name in (disabled_tool_names or [])
        if str(name) in AGENT_TOOL_NAMES
    }
    present = set(_tool_names(cloned))
    removals = [name for name in AGENT_TOOL_NAMES if name in wanted and name in present]
    for name in removals:
        remover = getattr(cloned, "remove_tool", None)
        if callable(remover):
            try:
                remover(name)
                continue
            except Exception as exc:  # noqa: BLE001 - fall back to list filtering
                logger.debug(f"[OnlyYou] remove_tool({name}) failed: {exc}")
        try:
            cloned.tools = [
                tool
                for tool in getattr(cloned, "tools", []) or []
                if str(getattr(tool, "name", "") or "") != name
            ]
        except Exception:  # noqa: BLE001 - can't mutate -> rebuild a proxy
            cloned = _FallbackToolSet(
                [
                    tool
                    for tool in getattr(cloned, "tools", []) or []
                    if str(getattr(tool, "name", "") or "") != name
                ]
            )
    try:
        req.func_tool = cloned
        result["cloned"] = True
    except Exception as exc:  # noqa: BLE001 - read-only request in tests
        logger.debug(f"[OnlyYou] assign pruned tool set failed: {exc}")
    result["removed"] = removals
    result["remaining"] = _tool_names(cloned)
    return result


# ==============================================================================
# AgentToolKit
# ==============================================================================
class AgentToolKit:
    """Business implementation behind the five ``@filter.llm_tool`` methods."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------
    # 可用性判定
    # ------------------------------------------------------------------
    async def available_tools(
        self,
        soul: Any,
        user: Any,
        action_type: Any = None,
        umo: str = "",
    ) -> dict[str, bool]:
        """Compute which tools are usable for this turn (no side effects)."""
        master = _master_enabled(self.plugin)
        availability = {name: bool(master and _tool_enabled(self.plugin, name)) for name in AGENT_TOOL_NAMES}
        if not master:
            return availability

        # --- sticker ---
        if availability["onlyyou_send_sticker"]:
            availability["onlyyou_send_sticker"] = await self._sticker_available(
                soul, umo, action_type
            )
        # --- memory tools ---
        if not _memory_enabled(self.plugin):
            availability["onlyyou_recall_memory"] = False
            availability["onlyyou_save_memory"] = False
        # --- schedule ---
        if getattr(self.plugin, "deck_engine", None) is None:
            availability["onlyyou_get_schedule"] = False
        # --- qzone ---
        if availability["onlyyou_publish_qzone"]:
            availability["onlyyou_publish_qzone"] = await self._qzone_available(
                soul, user, action_type
            )
        return availability

    async def _sticker_available(
        self, soul: Any, umo: str, action_type: Any = None
    ) -> bool:
        manager = getattr(self.plugin, "sticker_manager", None)
        if manager is None or soul is None:
            return False
        try:
            if not getattr(manager, "builtin_send_enabled", False):
                return False
            if manager.trigger_mode != "tool_call":
                return False
            if manager.tool_gate_reason(soul, umo, action_type=action_type):
                return False
            rows = await manager.list_stickers(_soul_id(soul), enabled_only=True)
            return bool(rows)
        except Exception as exc:  # noqa: BLE001 - availability is best effort
            logger.debug(f"[OnlyYou] sticker tool availability failed: {exc}")
            return False

    async def _qzone_available(
        self, soul: Any, user: Any, action_type: Any = None
    ) -> bool:
        pipeline = getattr(self.plugin, "qzone_pipeline", None)
        if pipeline is None or soul is None:
            return False
        try:
            if not pipeline.is_enabled(soul):
                return False
            if _action_type(action_type) not in (ActionType.SURF, ActionType.IDLE_ROAM):
                # Only IDLE blocks (SURF / IDLE_ROAM) may publish a post.
                return False
            min_tier = _cfg_int(self.plugin, "tool_publish_qzone_min_tier", 3, 1, 3)
            if _user_tier(user) < min_tier:
                return False
            gate = getattr(pipeline, "publish_gate", None)
            if callable(gate):
                allowed, _reason, _info = await gate(_soul_id(soul))
                return bool(allowed)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] qzone tool availability failed: {exc}")
            return False

    async def prepare_request_tools(
        self,
        event: Any,
        req: Any,
        soul: Any,
        user: Any,
        current_slot: Any = None,
        umo: Optional[str] = None,
    ) -> dict[str, Any]:
        """Prune per-turn tools, inject the tool catalogue and remember the context."""
        umo = str(umo or getattr(event, "unified_msg_origin", "") or "default_umo")
        action = _action_type(current_slot) if current_slot is not None else None
        availability = await self.available_tools(soul, user, action, umo=umo)

        # The sticker tool prompt block doubles as the availability proof (empty
        # means the role has no enabled stickers) and as the model's picklist.
        sticker_block = ""
        if availability.get("onlyyou_send_sticker"):
            manager = getattr(self.plugin, "sticker_manager", None)
            if manager is None:
                availability["onlyyou_send_sticker"] = False
            else:
                try:
                    sticker_block = await manager.build_prompt_block(
                        soul,
                        query_text=str(getattr(req, "prompt", "") or ""),
                        umo=umo,
                    )
                except Exception as exc:  # noqa: BLE001 - optional prompt block
                    logger.warning(f"[OnlyYou] sticker tool prompt failed: {exc}")
                    sticker_block = ""
                if not sticker_block:
                    availability["onlyyou_send_sticker"] = False

        disabled = [name for name in AGENT_TOOL_NAMES if not availability.get(name)]
        prune_info = prune_request_tools(req, disabled)

        if sticker_block:
            try:
                system_prompt = str(getattr(req, "system_prompt", "") or "")
                req.system_prompt = (system_prompt + "\n\n" + sticker_block).strip()
            except Exception as exc:  # noqa: BLE001 - read-only request degrades
                logger.debug(f"[OnlyYou] attach sticker tool prompt failed: {exc}")

        context = {
            "soul_id": _soul_id(soul),
            "soul_name": _soul_name(soul),
            "umo": umo,
            "global_uid": _user_uid(user),
            "user_tier": _user_tier(user),
            "action_type": action.value if action is not None else "",
            "streaming": _turn_streaming(self.plugin, event, umo),
            "soul": soul,
            "user": user,
        }
        _event_set_extra(event, TOOL_CONTEXT_KEY, context)
        _event_set_extra(
            event,
            TOOL_AVAILABLE_KEY,
            [name for name in AGENT_TOOL_NAMES if availability.get(name)],
        )
        return {
            "available": availability,
            "removed": prune_info.get("removed", []),
            "remaining": prune_info.get("remaining", []),
            "sticker_block": bool(sticker_block),
        }

    # ------------------------------------------------------------------
    # 回合上下文
    # ------------------------------------------------------------------
    async def _turn_context(self, event: Any) -> dict[str, Any]:
        context = _event_get_extra(event, TOOL_CONTEXT_KEY, None)
        if isinstance(context, dict) and context.get("soul") is not None:
            return context
        if isinstance(context, dict) and context.get("umo"):
            umo = str(context.get("umo"))
        else:
            umo = str(getattr(event, "unified_msg_origin", "") or "default_umo")
        soul = None
        resolver = getattr(getattr(self.plugin, "soul_manager", None), "resolve_soul", None)
        if callable(resolver):
            try:
                soul = await resolver(umo=umo, allow_llm_seed=False)
            except TypeError:
                soul = await resolver(umo=umo)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] tool soul resolve failed: {exc}")
        user = None
        relation = getattr(self.plugin, "user_relation", None)
        user_resolver = getattr(relation, "resolve_user", None)
        if callable(user_resolver):
            try:
                user = await user_resolver(event, soul_id=_soul_id(soul))
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] tool user resolve failed: {exc}")
        action = None
        deck = getattr(self.plugin, "deck_engine", None)
        get_slot = getattr(deck, "get_current_slot", None)
        if callable(get_slot) and soul is not None:
            try:
                action = _action_type(
                    await get_slot(
                        soul_id=_soul_id(soul),
                        custom_cards=getattr(soul, "state_event_cards", None),
                        chronotype=getattr(soul, "chronotype", "normal"),
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] tool schedule resolve failed: {exc}")
        context = {
            "soul_id": _soul_id(soul),
            "soul_name": _soul_name(soul),
            "umo": umo,
            "global_uid": _user_uid(user),
            "user_tier": _user_tier(user),
            "action_type": action.value if action is not None else "",
            "streaming": _turn_streaming(self.plugin, event, umo),
            "soul": soul,
            "user": user,
        }
        _event_set_extra(event, TOOL_CONTEXT_KEY, context)
        return context

    # ------------------------------------------------------------------
    # 1. onlyyou_send_sticker
    # ------------------------------------------------------------------
    async def send_sticker(
        self, event: Any, emotion: Any, context_hint: Any = ""
    ) -> str:
        context = await self._turn_context(event)
        soul = context.get("soul")
        umo = str(context.get("umo") or "default_umo")
        if not _master_enabled(self.plugin) or not _tool_enabled(
            self.plugin, "onlyyou_send_sticker"
        ):
            return "表情包工具当前不可用，请直接用文字回复。"
        manager = getattr(self.plugin, "sticker_manager", None)
        if manager is None or soul is None:
            return "表情包工具当前不可用，请直接用文字回复。"
        if not getattr(manager, "builtin_send_enabled", False):
            return "表情包工具当前不可用，请直接用文字回复。"
        if manager.trigger_mode != "tool_call":
            return "当前表情包触发模式不是 Agent 工具调用，请直接用文字回复。"
        if not _bump_call_count(event, "onlyyou_send_sticker"):
            return "本轮已经调用过表情包工具了，不要再发第二张，继续用文字回复。"

        label = _clean(emotion, 16)
        if not label:
            return "缺少表情情绪标签，本轮不发图，继续用文字回复。"
        try:
            outcome = await manager.select_sticker_for_tool(
                soul,
                umo,
                label,
                context_hint=_clean(context_hint, 200),
                action_type=_action_type(context.get("action_type")),
            )
        except Exception as exc:  # noqa: BLE001 - never break the tool loop
            logger.warning(f"[OnlyYou] sticker tool select failed: {exc}")
            return "这次没找到合适的表情包，继续用文字回复即可。"
        sticker = outcome.get("sticker")
        if sticker is None:
            logger.info(
                "[OnlyYou] sticker tool skipped (%s) emotion=%s",
                outcome.get("skipped"),
                label,
            )
            return "这次没有发送表情包（可能超出概率或没有匹配项），不要向用户解释，继续正常文字回复。"

        path = manager.absolute_path(sticker)
        if not path:
            return "表情包文件已丢失，这次不发图，继续用文字回复。"
        timing = _cfg_text(self.plugin, "sticker_tool_send_timing", "after_text")
        streaming = bool(context.get("streaming")) or _turn_streaming(
            self.plugin, event, umo
        )
        if streaming or timing == "immediate":
            bridge = getattr(self.plugin, "platform_bridge", None)
            sent = False
            try:
                sender = getattr(bridge, "send_image_message", None)
                if callable(sender):
                    sent = sender(umo, path, from_file=True)
                    if inspect.isawaitable(sent):
                        sent = await sent
            except Exception as exc:  # noqa: BLE001 - send failure is reported
                logger.warning(f"[OnlyYou] sticker tool immediate send failed: {exc}")
                sent = False
            if sent:
                await manager.confirm_sent(soul, umo, sticker)
                self._record_sticker_trace(soul, umo, sticker)
                logger.info(
                    "[OnlyYou] sticker tool sent immediately: id=%s emotion=%s",
                    sticker.get("id"),
                    sticker.get("emotion"),
                )
                return "表情包已经发出去了。请继续用文字自然回复，不要描述或解释这张图。"
            return "表情包发送失败，不要告诉用户，继续正常文字回复即可。"

        _event_set_extra(
            event,
            PENDING_STICKER_KEY,
            {
                "soul_id": _soul_id(soul),
                "umo": umo,
                "soul": soul,
                "sticker": sticker,
                "emotion": str(sticker.get("emotion") or label),
            },
        )
        logger.info(
            "[OnlyYou] sticker tool queued after text: id=%s emotion=%s",
            sticker.get("id"),
            sticker.get("emotion"),
        )
        return "表情包已准备好在文字之后自动发出。请直接输出文字回复，不要提及表情包或工具。"

    def _record_sticker_trace(self, soul: Any, umo: str, sticker: dict[str, Any]) -> None:
        buffer = getattr(self.plugin, "session_buffer", None)
        recorder = getattr(buffer, "record_assistant_message", None)
        if not callable(recorder):
            return
        emotion = _clean(sticker.get("emotion"), 16) or "表情"
        try:
            recorder(
                umo=umo,
                content=f"（发了一张「{emotion}」表情包）",
                is_proactive=False,
                soul_name=_soul_name(soul),
                on_overflow_callback=getattr(self.plugin, "_on_window_overflow", None),
            )
        except Exception as exc:  # noqa: BLE001 - the trace is best effort
            logger.debug(f"[OnlyYou] sticker trace record failed: {exc}")

    async def decorate_pending_sticker(self, event: Any) -> bool:
        """Attach a queued ``after_text`` sticker in ``on_decorating_result``."""
        pending = _event_get_extra(event, PENDING_STICKER_KEY, None)
        if not isinstance(pending, dict):
            return False
        _event_set_extra(event, PENDING_STICKER_KEY, None)
        soul = pending.get("soul")
        sticker = pending.get("sticker")
        umo = str(pending.get("umo") or getattr(event, "unified_msg_origin", "") or "")
        manager = getattr(self.plugin, "sticker_manager", None)
        if soul is None or not isinstance(sticker, dict) or manager is None:
            return False
        if not getattr(manager, "builtin_send_enabled", False):
            return False
        path = manager.absolute_path(sticker)
        if not path:
            return False
        image = PlatformBridge.build_local_image(path)
        if image is None:
            logger.warning("[OnlyYou] build pending sticker image failed")
            return False
        try:
            result = event.get_result()
        except Exception:  # noqa: BLE001 - fake events may not expose a result
            result = None
        chain = getattr(result, "chain", None)
        if result is None or chain is None:
            return False
        try:
            new_chain = list(chain)
        except TypeError:
            return False
        new_chain.append(image)
        result.chain = new_chain
        await manager.confirm_sent(soul, umo, sticker)
        self._record_sticker_trace(soul, umo, sticker)
        logger.info(
            "[OnlyYou] pending sticker attached after text: id=%s emotion=%s",
            sticker.get("id"),
            sticker.get("emotion"),
        )
        return True

    # ------------------------------------------------------------------
    # 2. onlyyou_recall_memory
    # ------------------------------------------------------------------
    async def recall_memory(
        self, event: Any, query: Any, only_current_user: Any = False
    ) -> str:
        context = await self._turn_context(event)
        if not _master_enabled(self.plugin) or not _tool_enabled(
            self.plugin, "onlyyou_recall_memory"
        ):
            return "记忆检索工具当前不可用，请根据上下文直接回答。"
        if not _memory_enabled(self.plugin):
            return "分级记忆当前已关闭，请根据上下文直接回答。"
        if not _bump_call_count(event, "onlyyou_recall_memory"):
            return "本轮检索记忆的次数已用完，请基于已获得的信息回答，不要反复搜索。"
        text = _clean(query, 120)
        if not text:
            return "缺少检索关键词，请根据上下文直接回答。"
        soul = context.get("soul")
        user = context.get("user")
        if soul is None:
            return "当前角色不可用，无法检索记忆。"
        budget = getattr(self.plugin, "context_budget", None)
        recall = getattr(budget, "recall_for_tool", None)
        result: dict[str, Any] = {}
        try:
            if callable(recall):
                result = await recall(
                    soul,
                    user,
                    text,
                    only_current_user=_as_bool(only_current_user, False),
                    limit=5,
                    umo=str(context.get("umo") or ""),
                )
        except Exception as exc:  # noqa: BLE001 - recall failure is silent
            logger.warning(f"[OnlyYou] tool recall failed: {exc}")
            result = {}
        lines = list(result.get("lines") or [])
        if not lines:
            return f"没有检索到与「{text}」相关的记忆。"
        return "检索到以下相关记忆（按相关度排序）：\n" + "\n".join(lines)

    # ------------------------------------------------------------------
    # 3. onlyyou_save_memory
    # ------------------------------------------------------------------
    async def save_memory(
        self,
        event: Any,
        content: Any,
        memory_type: Any = "episode",
        keywords: Any = "",
        importance: Any = 6,
    ) -> str:
        context = await self._turn_context(event)
        if not _master_enabled(self.plugin) or not _tool_enabled(
            self.plugin, "onlyyou_save_memory"
        ):
            return "记忆写入工具当前不可用。"
        manager = getattr(self.plugin, "memory_manager", None)
        if manager is None or not _memory_enabled(self.plugin):
            return "分级记忆当前已关闭，本次没有记录。"
        if not _bump_call_count(event, "onlyyou_save_memory"):
            return "本轮已经记下两条信息了，不要再写，继续正常回复。"
        text = _clean(content, 400)
        if not text:
            return "缺少要记住的内容，本次没有记录。"
        soul = context.get("soul")
        if soul is None:
            return "当前角色不可用，本次没有记录。"
        type_value = str(memory_type or "episode").strip().lower()
        if type_value not in ("profile", "relationship", "state", "episode"):
            type_value = "episode"
        imp = _as_int(importance, 6, 1, 8)
        keyword_text = _clean(keywords, 120)
        umo_text = str(context.get("umo") or "").strip()
        parts = umo_text.split(":", 2)
        in_group = (
            len(parts) >= 2 and "group" in parts[1].strip().lower()
        )
        uid_text = str(context.get("global_uid") or "").strip()
        if umo_text and umo_text != "default_umo":
            from_scope = "group" if in_group else "private"
        else:
            from_scope = "private" if uid_text else "public_safe"
        try:
            memory_id = await manager.add_memory(
                soul_id=_soul_id(soul),
                content=text,
                keywords=keyword_text,
                importance=imp,
                user_id=uid_text or None,
                user_tier=int(context.get("user_tier") or 1),
                memory_tier=2,
                memory_type=type_value,
                visibility=from_scope,
                source_umo=umo_text if umo_text != "default_umo" else "",
            )
        except Exception as exc:  # noqa: BLE001 - memory writes never break a reply
            logger.warning(f"[OnlyYou] tool save_memory failed: {exc}")
            return "这次没能记住（内部错误），不要告诉用户，继续正常回复即可。"
        if not memory_id:
            return "本次没有写入新记忆（可能内容重复或记忆已关闭）。"
        return f"已经记住了（记忆 #{memory_id}）：{text}"

    # ------------------------------------------------------------------
    # 4. onlyyou_get_schedule
    # ------------------------------------------------------------------
    async def get_schedule(self, event: Any, include_completed: Any = True) -> str:
        context = await self._turn_context(event)
        if not _master_enabled(self.plugin) or not _tool_enabled(
            self.plugin, "onlyyou_get_schedule"
        ):
            return "日程查询工具当前不可用。"
        soul = context.get("soul")
        deck = getattr(self.plugin, "deck_engine", None)
        if soul is None or deck is None:
            return "当前角色的日程暂时不可用。"
        try:
            run, current_slot, _next_slot = await deck.get_current_and_next_slot(
                soul_id=_soul_id(soul),
                custom_cards=getattr(soul, "state_event_cards", None),
                chronotype=getattr(soul, "chronotype", "normal"),
            )
        except Exception as exc:  # noqa: BLE001 - schedule is optional context
            logger.warning(f"[OnlyYou] tool get_schedule failed: {exc}")
            return "今天的日程暂时读不到。"
        show_completed = _as_bool(include_completed, True)
        try:
            current_index = next(
                index
                for index, slot in enumerate(run.slots)
                if getattr(slot, "slot_key", "") == getattr(current_slot, "slot_key", "")
            )
        except StopIteration:
            current_index = -1
        chronotype = str(getattr(soul, "chronotype", "") or "normal")
        lines = [
            f"今日 24h 日程（{datetime.now().strftime('%Y-%m-%d')} · 作息：{chronotype}）："
        ]
        for index, slot in enumerate(run.slots):
            action = _action_type(slot)
            action_label = action.label if action is not None else str(
                getattr(slot, "state", "") or ""
            )
            title = _clean(getattr(slot, "title", ""), 60) or "未命名活动"
            time_range = ""
            formatter = getattr(slot, "format_time_range", None)
            if callable(formatter):
                try:
                    time_range = str(formatter())
                except Exception:  # noqa: BLE001
                    time_range = ""
            if index == current_index:
                progress = 0
                getter = getattr(slot, "get_progress_pct", None)
                if callable(getter):
                    try:
                        progress = int(getter())
                    except Exception:  # noqa: BLE001
                        progress = 0
                status = f"【当前正在进行 · 进度 {progress}%】"
            elif index < current_index:
                status = "【已结束】"
            else:
                status = "【接下来】"
            line = f"- {time_range} | {action_label} | {title} {status}"
            completion = _clean(getattr(slot, "completion_result", ""), 120)
            if show_completed and completion:
                line += f" 成果：{completion}"
            lines.append(line)
        current_title = _clean(getattr(current_slot, "title", ""), 60)
        if current_title:
            lines.append(f"\n你现在正在做的事：{current_title}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 5. onlyyou_publish_qzone
    # ------------------------------------------------------------------
    async def publish_qzone(self, event: Any, content: Any) -> str:
        context = await self._turn_context(event)
        if not _master_enabled(self.plugin) or not _tool_enabled(
            self.plugin, "onlyyou_publish_qzone"
        ):
            return "空间发布工具当前不可用。"
        pipeline = getattr(self.plugin, "qzone_pipeline", None)
        soul = context.get("soul")
        user = context.get("user")
        if pipeline is None or soul is None:
            return "QQ 空间流水线未初始化，本次没有发布。"
        text = _clean(content, 300)
        if len(text) < 20:
            return "说说太短了（至少 20 字），本次没有发布；如果想发，请写一条 20~120 字的第一人称说说再调用。"
        if len(text) > 120:
            return "说说太长了（最多 120 字），本次没有发布；请精简到 20~120 字再调用。"
        try:
            if not pipeline.is_enabled(soul):
                return "当前角色的 QQ 空间动态已关闭，本次没有发布。"
        except Exception:  # noqa: BLE001
            return "QQ 空间动态状态未知，本次没有发布。"
        action = _action_type(context.get("action_type"))
        if action not in (ActionType.IDLE_ROAM, ActionType.SURF):
            return "现在不在空闲状态，不方便发空间说说，本次没有发布。"
        min_tier = _cfg_int(self.plugin, "tool_publish_qzone_min_tier", 3, 1, 3)
        if _user_tier(user) < min_tier:
            return "这段对话的关系还不够熟，不适合公开分享到空间，本次没有发布。"
        if not _bump_call_count(event, "onlyyou_publish_qzone"):
            return "本轮已经发过一条说说了，不要再发。"
        try:
            allowed, reason, _info = await pipeline.publish_gate(_soul_id(soul))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] qzone tool gate failed: {exc}")
            allowed, reason = False, "空间门闸不可用"
        if not allowed:
            return f"这次没有发说说（{reason}）。不要向用户解释，继续正常聊天即可。"
        try:
            outcome = await pipeline.publish_post(
                soul,
                text,
                source_type="AGENT_TOOL",
                force=False,
            )
        except Exception as exc:  # noqa: BLE001 - publishing is best effort
            logger.warning(f"[OnlyYou] tool publish_qzone failed: {exc}")
            return "这次发说说失败了，不要告诉用户，继续正常聊天即可。"
        if not outcome.get("ok"):
            return f"这次没有发说说（{outcome.get('message') or '发布失败'}）。继续正常聊天即可。"
        logger.info(
            "[OnlyYou] agent tool published qzone post: tid=%s via=%s",
            outcome.get("tid"),
            outcome.get("via"),
        )
        return "说说已经发到 QQ 空间了。请继续像平时一样聊天，不要在聊天里复述说说内容。"


__all__ = [
    "AGENT_TOOL_NAMES",
    "AgentToolKit",
    "PENDING_STICKER_KEY",
    "TOOL_AVAILABLE_KEY",
    "TOOL_CONTEXT_KEY",
    "TOOL_ENABLE_KEYS",
    "clone_tool_set",
    "prune_request_tools",
]
