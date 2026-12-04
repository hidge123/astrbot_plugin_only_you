"""AstrBot platform configuration bridge (segmented reply, wake control, streaming, TTS)."""

import asyncio
import random
import re
from typing import Any, Optional

try:
    from astrbot.api import logger
    from astrbot.api.event import MessageChain
except ImportError:
    import logging
    logger = logging.getLogger("onlyyou.platform_bridge")
    MessageChain = None

try:
    from astrbot.api.message_components import Record
except ImportError:  # pragma: no cover - local offline tests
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

try:  # v2.14: cover image / raw video components (older AstrBot builds may lack Video)
    from astrbot.api.message_components import Image, Video
except ImportError:  # pragma: no cover - local offline tests

    class Image:  # type: ignore[no-redef]
        def __init__(
            self,
            file: Optional[str] = None,
            url: Optional[str] = None,
            **kwargs: Any,
        ):
            self.file = file
            self.url = url

        def __repr__(self) -> str:
            return f"Image({self.file or self.url!r})"

    class Video:  # type: ignore[no-redef]
        def __init__(
            self,
            file: Optional[str] = None,
            url: Optional[str] = None,
            **kwargs: Any,
        ):
            self.file = file
            self.url = url

        def __repr__(self) -> str:
            return f"Video({self.file or self.url!r})"

try:  # text component used as a fallback when a chain has no ``message()`` helper
    from astrbot.api.message_components import Plain
except ImportError:  # pragma: no cover - local offline tests

    class Plain:  # type: ignore[no-redef]
        def __init__(self, text: str = "", **kwargs: Any):
            self.text = text

        def __repr__(self) -> str:
            return f"Plain({self.text!r})"


class PlatformBridge:
    """
    AstrBot 平台配置协同桥：
    1. 协同控制群聊/私聊唤醒与拦截（适配 AstrBot v4 ProcessStage & should_call_llm）
    2. 后台主动发消息时复用平台 segmented_reply 配置与打字延迟
    3. 感知平台 streaming_response 开关
    4. 枚举 AstrBot 机器人接口（platform_id），供 Soul 绑定与路由
    """

    def __init__(self, context: Any):
        self.context = context

    # ==================================================================
    # Bot platform instances (v2.8: Soul -> platform_id binding)
    # ==================================================================
    @staticmethod
    def extract_platform_id(umo: Any) -> str:
        """``"<platform_id>:<msg_type>:<session_id>"`` -> first segment (``""`` safe)."""
        if not umo:
            return ""
        text = str(umo).strip()
        if not text:
            return ""
        return text.split(":", 1)[0].strip()

    @staticmethod
    def _meta_attr(meta: Any, key: str) -> str:
        try:
            value = getattr(meta, key, "")
            if value is None and isinstance(meta, dict):
                value = meta.get(key)
            return str(value or "").strip()
        except Exception:
            return ""

    def _runtime_instances(self) -> list[dict[str, Any]]:
        """AstrBot currently loaded bot instances (``platform_manager.get_insts()``)."""
        items: list[dict[str, Any]] = []
        try:
            pm = getattr(self.context, "platform_manager", None) if self.context is not None else None
        except Exception as exc:  # noqa: BLE001 - broken contexts must not crash discovery
            logger.debug(f"[OnlyYou] platform_manager unavailable: {exc}")
            pm = None
        if pm is None:
            return items
        getter = getattr(pm, "get_insts", None)
        insts: Any = []
        try:
            if callable(getter):
                insts = getter()
            else:
                insts = getattr(pm, "platform_insts", None) or getattr(pm, "insts", None) or []
        except Exception:
            insts = []
        try:
            for inst in list(insts or []):
                meta = None
                try:
                    meta_getter = getattr(inst, "meta", None)
                    if callable(meta_getter):
                        meta = meta_getter()
                except Exception:
                    meta = None
                platform_id = self._meta_attr(meta, "id") or str(
                    getattr(inst, "platform_id", "") or ""
                ).strip()
                if not platform_id:
                    continue
                # AstrBot's ``PlatformMetadata``: ``name`` is the platform/adapter
                # type (aiocqhttp / telegram / webchat), ``id`` is the configured bot
                # instance id and ``adapter_display_name`` the UI display name.
                type_name = (
                    self._meta_attr(meta, "name")
                    or self._meta_attr(meta, "type")
                    or str(getattr(inst, "platform", "") or "").strip()
                )
                display_name = self._meta_attr(meta, "adapter_display_name")
                items.append(
                    {
                        "platform_id": platform_id,
                        "platform_type": type_name or platform_id,
                        "name": display_name,
                        "enabled": True,
                        "running": True,
                        "source": "runtime",
                    }
                )
        except Exception as exc:  # noqa: BLE001 - discovery must never crash callers
            logger.debug(f"[OnlyYou] runtime platform discovery failed: {exc}")
        return items

    def _config_instances(self) -> list[dict[str, Any]]:
        """AstrBot configured bot instances (``context.get_config()["platform"]``)."""
        items: list[dict[str, Any]] = []
        if self.context is None:
            return items
        try:
            ab_conf = self.context.get_config() or {}
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] platform config discovery failed: {exc}")
            return items
        try:
            for entry in ab_conf.get("platform", []) or []:
                if not isinstance(entry, dict):
                    continue
                platform_id = str(entry.get("id") or "").strip()
                if not platform_id:
                    continue
                enable = entry.get("enable", True)
                items.append(
                    {
                        "platform_id": platform_id,
                        "platform_type": str(entry.get("type") or platform_id).strip(),
                        "name": str(entry.get("name") or "").strip(),
                        "enabled": True if enable is None else bool(enable),
                        "running": False,
                        "source": "config",
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] platform config parse failed: {exc}")
        return items

    @staticmethod
    def _observed_instances(observed_umos: Optional[list[str]]) -> list[dict[str, Any]]:
        """Fallback entries inferred from historical UMOs (``platform:type:session``)."""
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for umo in list(observed_umos or []):
            platform_id = PlatformBridge.extract_platform_id(umo)
            if not platform_id or platform_id in seen:
                continue
            seen.add(platform_id)
            items.append(
                {
                    "platform_id": platform_id,
                    "platform_type": platform_id,
                    "name": platform_id,
                    "enabled": True,
                    "running": False,
                    "source": "observed",
                }
            )
        return items

    def list_platform_instances(
        self, observed_umos: Optional[list[str]] = None
    ) -> list[dict[str, Any]]:
        """Enumerate AstrBot bot instances for the Soul binding UI (v2.8).

        Sources merged by ``platform_id`` (first wins for descriptive fields, flags
        are OR-ed): runtime ``platform_manager.get_insts()`` -> configured
        ``platform`` entries -> historical UMO observations.  Never raises.
        """
        merged: dict[str, dict[str, Any]] = {}

        def _merge(items: list[dict[str, Any]]) -> None:
            for item in items:
                pid = str(item.get("platform_id") or "").strip()
                if not pid:
                    continue
                current = merged.get(pid)
                if current is None:
                    merged[pid] = dict(item)
                    continue
                # Running/enabled are sticky; keep the most informative name/type.
                current["enabled"] = bool(current.get("enabled")) or bool(
                    item.get("enabled")
                )
                current["running"] = bool(current.get("running")) or bool(
                    item.get("running")
                )
                for key in ("platform_type", "name"):
                    if not str(current.get(key) or "").strip() and str(
                        item.get(key) or ""
                    ).strip():
                        current[key] = item[key]

        _merge(self._runtime_instances())
        _merge(self._config_instances())
        _merge(self._observed_instances(observed_umos))
        result = list(merged.values())
        for item in result:
            if not str(item.get("name") or "").strip():
                item["name"] = str(item.get("platform_id") or "").strip()
            if not str(item.get("platform_type") or "").strip():
                item["platform_type"] = item["name"]
        result.sort(key=lambda item: (not bool(item.get("running")), str(item.get("platform_id"))))
        return result

    @staticmethod
    def apply_reply_decision(event: Any, should_reply: bool) -> None:
        """
        Coordinate with AstrBot's native pipeline whether to invoke the main LLM.

        Note on AstrBot v4 internals:
        - In AstrBot's `AstrMessageEvent`, `event.call_llm` means "whether to DISABLE
          the default LLM request in this event" (`False` by default), and
          `event.should_call_llm(val)` sets `self.call_llm = val`.
        - `ProcessStage.process` runs `agent_sub_stage` iff:
          `not event._has_send_oper and event.is_at_or_wake_command and not event.call_llm`.
        - Therefore:
          * When `should_reply=True`: we set `event.is_at_or_wake_command = True` and
            `event.should_call_llm(False)` (`event.call_llm = False`) so the native LLM
            pipeline executes even for un-mentioned group messages that passed AtmosphereReader.
          * When `should_reply=False`: we set `event.is_at_or_wake_command = False` and
            `event.should_call_llm(True)` (`event.call_llm = True`) so the native LLM
            pipeline is silently skipped without breaking event post-processing.
        """
        if should_reply:
            event.is_at_or_wake_command = True
            event.is_wake = True
            if hasattr(event, "should_call_llm"):
                event.should_call_llm(False)
            else:
                event.call_llm = False
        else:
            event.is_at_or_wake_command = False
            if hasattr(event, "should_call_llm"):
                event.should_call_llm(True)
            else:
                event.call_llm = True

    def is_streaming_enabled(self, umo: Optional[str] = None) -> bool:
        """Check if streaming response is enabled in the UMO's platform config."""
        if self.context is None:
            return False
        try:
            ab_conf = self.context.get_config(umo=umo) or {}
            return bool(
                (ab_conf.get("provider_settings") or {}).get("streaming_response", False)
            )
        except Exception:
            return False

    def get_platform_admins(self, umo: Optional[str] = None) -> list[str]:
        """Read admins_id from AstrBot platform config."""
        if self.context is None:
            return []
        try:
            ab_conf = self.context.get_config(umo=umo) or {}
            admins = ab_conf.get("admins_id", []) or []
            return [str(a).strip() for a in admins if str(a).strip()]
        except Exception:
            return []

    def split_by_platform_segmented_config(
        self, text: str, umo: Optional[str] = None
    ) -> tuple[list[str], tuple[float, float]]:
        """
        Split proactive message text using AstrBot's native `platform_settings.segmented_reply`
        rules if enabled, returning `(segments, (min_delay, max_delay))`.
        """
        if not text:
            return [], (0.5, 1.5)

        if self.context is None:
            return [text], (0.5, 1.5)

        try:
            ab_conf = self.context.get_config(umo=umo) or {}
            ps = ab_conf.get("platform_settings", {}) or {}
            enabled = bool(ps.get("enable_segmented_reply", False))
            if not enabled:
                return [text], (0.5, 1.5)

            words_threshold = int(ps.get("words_count_threshold", 150) or 150)
            if len(text) > words_threshold:
                return [text], (0.5, 1.5)

            regex_str = ps.get("split_mode", "") or r".*?[。？！~…]+|.+$"
            interval_str = str(ps.get("interval", "1.5,3.5") or "1.5,3.5")
            parts = [float(x.strip()) for x in interval_str.split(",") if x.strip()]
            delay_range = (
                (parts[0], parts[1]) if len(parts) >= 2 else (1.0, 2.5)
            )

            segments = [s.strip() for s in re.findall(regex_str, text) if s.strip()]
            return (segments or [text]), delay_range
        except Exception as e:
            logger.debug(f"[OnlyYou] split_by_platform_segmented_config fallback: {e}")
            return [text], (0.5, 1.5)

    # ------------------------------------------------------------------
    # Media components (v2.14: video direct-send / cover image card)
    # ------------------------------------------------------------------
    @staticmethod
    def _build_media_component(component_cls: Any, url: str) -> Any:
        """Build ``Image`` / ``Video`` with whichever kwargs this AstrBot accepts."""
        if component_cls is None or not url:
            return None
        for kwargs in ({"file": url, "url": url}, {"url": url}, {"file": url}):
            try:
                return component_cls(**kwargs)
            except TypeError:
                continue
        return None

    @staticmethod
    def build_local_image(path: str) -> Any:
        """Build an ``Image`` component for a **local file** across AstrBot versions.

        Newer AstrBot exposes ``Image.fromFileSystem(path)`` (the canonical local
        file constructor); older builds only accept ``Image(file=path)``.  Both
        are attempted and ``None`` is returned when neither is available so the
        caller can degrade to a text-only reply.
        """
        target = str(path or "").strip()
        if not target:
            return None
        factory = getattr(Image, "fromFileSystem", None)
        if callable(factory):
            try:
                component = factory(target)
                if component is not None:
                    return component
            except Exception as exc:  # noqa: BLE001 - fall back to kwargs form
                logger.debug(f"[OnlyYou] Image.fromFileSystem failed: {exc}")
        return PlatformBridge._build_media_component(Image, target)

    @staticmethod
    def _append_to_chain(chain: Any, item: Any) -> None:
        """Append a component/text to an AstrBot ``MessageChain``.

        AstrBot's ``MessageChain.message()`` is a **text** helper: it wraps its
        argument in ``Plain(...)`` and raises a pydantic validation error for
        message components (``Image`` / ``Video`` / ``Record``).  Components must
        therefore be appended to ``chain.chain`` directly; only strings go through
        ``message()`` (with a ``Plain`` fallback for exotic chain types).
        """
        chain_attr = getattr(chain, "chain", None)
        if isinstance(chain_attr, list):
            if isinstance(item, str):
                try:
                    chain.message(item)
                    return
                except Exception:  # noqa: BLE001 - fall back to a Plain component
                    chain_attr.append(Plain(item))
                    return
            chain_attr.append(item)
            return
        try:
            chain.message(item)
        except (TypeError, AttributeError) as exc:
            raise TypeError("unsupported MessageChain implementation") from exc

    async def _send_components(
        self, umo: str, components: list[Any], fallback_text: str = ""
    ) -> bool:
        """Send one message chain; falls back to plain text when unsupported."""
        if self.context is None or not components:
            return False
        if MessageChain is not None:
            try:
                chain = MessageChain()
                for component in components:
                    self._append_to_chain(chain, component)
                sent = await self.context.send_message(umo, chain)
                # Context.send_message returns False when no platform instance
                # matches the UMO; ``None`` (older builds) is treated as success.
                return True if sent is None else bool(sent)
            except Exception as exc:  # noqa: BLE001 - platform incompatibility
                logger.debug(f"[OnlyYou] send components chain failed: {exc}")
                return False
        if fallback_text:
            try:
                await self.context.send_message(umo, fallback_text)
                return True
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OnlyYou] send fallback text failed: {exc}")
        return False

    async def send_video_message(self, umo: str, video_url: str) -> bool:
        """Send one raw ``Video`` component (``False`` when unsupported/failed)."""
        if not umo or not video_url or self.context is None:
            return False
        component = self._build_media_component(Video, str(video_url))
        if component is None:
            return False
        return await self._send_components(umo, [component])

    async def send_image_message(
        self, umo: str, image_url: str, from_file: bool = False
    ) -> bool:
        """Send one ``Image`` component (URL, or a local file when ``from_file``).

        Local-file stickers use ``Image.fromFileSystem(path)`` when available;
        failures return ``False`` so the caller can keep the text reply intact.
        """
        if not umo or not image_url or self.context is None:
            return False
        if from_file:
            component = self.build_local_image(str(image_url))
        else:
            component = self._build_media_component(Image, str(image_url))
        if component is None:
            return False
        return await self._send_components(umo, [component])

    async def send_proactive_message(
        self,
        umo: str,
        text: str,
        session_buffer: Any = None,
        soul_name: str = "Bot",
        audio_path: Optional[str] = None,
        on_overflow_callback: Any = None,
        image_url: Optional[str] = None,
        video_url: Optional[str] = None,
    ) -> bool:
        """
        Send a proactive message to `umo` reusing AstrBot's `segmented_reply` config,
        and record the proactive message into `session_buffer` so the bot never forgets
        what it proactively said!

        v2.14 media shapes:

        1. **视频直发** (`video_url` given): send the raw ``Video`` component first,
           then the segmented commentary; if the platform rejects the video, fall
           back to the cover ``Image`` (when `image_url` is given).
        2. **封面图文卡片** (`image_url` only): try ``Image`` + commentary in one
           rich message chain; if unsupported, split into cover image + text.
        3. **纯文本保底**: any media failure degrades to the normal text segments so
           a share is never lost.

        When `audio_path` is given (plugin TTS), a `Record` voice message is sent after
        the text segments.

        v2.12: ``on_overflow_callback`` is forwarded to
        ``SessionBuffer.record_assistant_message`` so a proactive message that
        triggers the 15-message eviction still hands the evicted batch to the memory
        extractor instead of silently dropping it (``记忆提炼.md`` §1 boundary bug).
        """
        if not umo or not text or self.context is None:
            return False

        segments, (min_d, max_d) = self.split_by_platform_segmented_config(text, umo=umo)
        sent_any = False
        rich_card_sent = False

        raw_video = str(video_url or "").strip()
        raw_image = str(image_url or "").strip()
        if raw_video:
            video_sent = await self.send_video_message(umo, raw_video)
            sent_any = sent_any or video_sent
            if not video_sent and raw_image:
                sent_any = (await self.send_image_message(umo, raw_image)) or sent_any
        elif raw_image:
            # 首条气泡尝试「封面图 + 文案」图文混排；平台不支持时再拆成图 + 文。
            image_component = self._build_media_component(Image, raw_image)
            if image_component is not None and MessageChain is not None:
                try:
                    chain = MessageChain()
                    self._append_to_chain(chain, image_component)
                    self._append_to_chain(chain, text)
                    await self.context.send_message(umo, chain)
                    rich_card_sent = True
                    sent_any = True
                except Exception as exc:  # noqa: BLE001 - fall back to split sends
                    logger.debug(f"[OnlyYou] rich share card failed, splitting: {exc}")
            if not rich_card_sent:
                sent_any = (await self.send_image_message(umo, raw_image)) or sent_any

        if not rich_card_sent:
            for idx, seg in enumerate(segments):
                try:
                    if MessageChain is not None:
                        chain = MessageChain().message(seg)
                        await self.context.send_message(umo, chain)
                    else:
                        await self.context.send_message(umo, seg)
                    sent_any = True
                except Exception as e:
                    logger.warning(f"[OnlyYou] send_proactive_message to {umo} failed: {e}")
                    break

                if idx < len(segments) - 1:
                    await asyncio.sleep(random.uniform(min_d, max_d))

        if audio_path:
            sent_audio = await self.send_voice_message(
                umo=umo, audio_path=str(audio_path), text=text
            )
            sent_any = sent_any or sent_audio

        if session_buffer is not None:
            session_buffer.record_assistant_message(
                umo=umo,
                content=text,
                is_proactive=True,
                soul_name=soul_name,
                on_overflow_callback=on_overflow_callback,
            )

        return sent_any

    async def send_voice_message(
        self, umo: str, audio_path: str, text: str = ""
    ) -> bool:
        """Send a single `Record` voice message to `umo` (best effort)."""
        if not umo or not audio_path or self.context is None:
            return False
        try:
            if MessageChain is not None:
                chain = MessageChain()
                try:
                    component = Record(file=audio_path, url=audio_path, text=text)
                except TypeError:
                    component = Record(file=audio_path)
                chain_attr = getattr(chain, "chain", None)
                if isinstance(chain_attr, list):
                    chain_attr.append(component)
                await self.context.send_message(umo, chain)
            else:
                await self.context.send_message(umo, audio_path)
            return True
        except Exception as e:
            logger.warning(f"[OnlyYou] send_voice_message to {umo} failed: {e}")
            return False

