"""按角色隔离的表情包管理器 (`core/sticker_manager.py`).

职责
----
1. **磁盘 + SQLite 分离存储**：原图落在 ``<data dir>/stickers/<safe_soul_id>/``
   （完整保留 GIF / WebP 动图帧），SQLite ``stickers`` 表只存相对路径、MIME、
   文件体积与情绪 / 含义标注。删除表情包 / 删除角色时同步清理原图，不留孤儿文件。
2. **Prompt 注入清单**：按情绪标签聚合去重，按 ``sticker_inject_max_items`` 截断；
   图库超大且配置了 Embedding 角色时，用当前用户消息动态召回 Top-K 标签。
3. **回复标记解析**：``[表情:无语]`` / ``[表情：无语]`` / ``【表情:无语】`` 一律
   干净剥离；多级匹配（精确 emotion / tags → 子串 → Embedding 余弦）后，
   按同会话防复读窗口 + ``last_used_at`` 加权轮换挑一张。
4. **节奏门闸**：单会话冷却、发送概率、单条回复最多 1 张、``BUSY_TASK`` 默认禁发。
5. **AI 辅助识图**：调用角色的 ``vision`` 模型返回 ``{emotion, meaning, tags}``；
   GIF / 动态 WebP 先抽首帧转 PNG Data URL，保证主流视觉模型都能读取。

.. deprecated::
   内置「发送」链路已废弃并默认关闭（``stickers_config.sticker_send_enabled=false``）；
   推荐改用 AstrBot 插件市场的表情包管理器（``astrbot_plugin_meme_manager``）。
   上表 2~4 的发送能力只在总开关开启时生效；图库存储 / CRUD / AI 识图仍可用。

设计约束
--------
* 所有公开方法都是**防御式**的：文件 / 模型 / Embedding 任一环节失败都只降级，
  绝不把异常抛给聊天管线或 Web API。
* 所有对磁盘的读写都先经过 ``_safe_join``，拒绝 ``..`` 路径穿越。
* 数据库是元数据真源；磁盘原图只是附件，缺失时列表里 ``missing`` 标记而不是抛错。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import os
import random
import re
import time
import uuid
from typing import Any, Iterable, Optional

from .character_card import render_card_summary
from .time_utils import format_local_datetime
from ..prompts import templates

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover - offline unit tests / no AstrBot container
    import logging

    logger = logging.getLogger("onlyyou.sticker_manager")


#: 允许的表情包图片格式（严格白名单，扩展名只用于落盘命名）。
MIME_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

#: Data URL 前缀允许的 MIME 别名 -> 规范 MIME。
_MIME_ALIASES = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "image/x-png": "image/png",
}

#: 情绪标签 / 含义 / 关键词的硬上限（防止 LLM 或页面写入超长文本）。
MAX_EMOTION_CHARS = 16
MAX_MEANING_CHARS = 200
MAX_TAG_CHARS = 16
MAX_TAGS = 8
#: Prompt 注入时每条标签的说明最多保留多少字。
MAX_INJECT_MEANING_CHARS = 70
#: 单次 AI 识图请求允许的最大图片体积（GIF 抽帧后另算）。
MAX_AI_IMAGE_BYTES = 8 * 1024 * 1024
#: 列表返回的预览图单张 / 总量预算（Data URL 会随 JSON 一起传输）。
PREVIEW_MAX_BYTES = 1_500_000
PREVIEW_TOTAL_BUDGET = 4_000_000
#: 单会话最近发送记录保留条数。
MAX_RECENT_PER_SESSION = 30
#: Embedding 余弦相似度匹配门槛。
EMBEDDING_MATCH_THRESHOLD = 0.65

#: ``[表情:xxx]`` / ``[表情：xxx]`` / ``【表情:xxx】`` 容错正则。
STICKER_TAG_PATTERN = re.compile(
    r"[\[【［]\s*表情\s*[:：]\s*([^\]】］\n]{1,24})\s*[\]】］]"
)

_SAFE_DIR_RE = re.compile(r"[^0-9A-Za-z_-]+")
_EMPTY_EMOTION = "未分类"


class StickerValidationError(ValueError):
    """User-facing validation failure (bad image / oversize / missing field)."""


# ==============================================================================
# 通用工具
# ==============================================================================
def _clean_text(value: Any, max_chars: int = 400) -> str:
    if value is None:
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text[:max_chars]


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


def _clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(maximum, number))


def _cosine(left: Iterable[Any], right: Iterable[Any]) -> float:
    """Plain-Python cosine similarity (0.0 on any malformed / zero vector)."""
    try:
        a = [float(item) for item in left]
        b = [float(item) for item in right]
    except (TypeError, ValueError):
        return 0.0
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    if norm_a <= 0 or norm_b <= 0:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


def safe_soul_dirname(soul_id: Any) -> str:
    """Map an arbitrary ``soul_id`` (Chinese / emoji / symbols) to a safe directory.

    Keeps ``[0-9A-Za-z_-]`` characters; when anything else was stripped (or the
    name is too long / starts with a dot) a short SHA1 suffix is appended so two
    different Soul ids can never collide on the same directory.
    """
    raw = str(soul_id or "").strip() or "default_soul"
    cleaned = _SAFE_DIR_RE.sub("_", raw).strip("._-")[:64] or "soul"
    if cleaned != raw or len(raw) > 64:
        cleaned = f"{cleaned}_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:8]}"
    return cleaned


def detect_image_mime(head: bytes) -> str:
    """Detect the image MIME type from the file magic bytes (``""`` if unknown)."""
    if not head:
        return ""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""


def normalize_tags(value: Any) -> list[str]:
    """Normalize tags from a list / comma / 、 / newline separated string."""
    if value is None:
        return []
    if isinstance(value, str):
        raw: list[Any] = re.split(r"[,，、/;；\n]+", value)
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = [value]
    result: list[str] = []
    for item in raw:
        text = _clean_text(item, MAX_TAG_CHARS)
        if text and text not in result:
            result.append(text)
    return result[:MAX_TAGS]


def strip_sticker_tags(text: Any) -> tuple[str, list[str]]:
    """Split ``text`` into ``(clean_text, emotion_labels)``.

    Every well-formed marker is removed regardless of whether a sticker is sent,
    so the raw marker can never leak into a chat bubble.
    """
    raw = str(text or "")
    labels: list[str] = []
    for match in STICKER_TAG_PATTERN.finditer(raw):
        label = _clean_text(match.group(1), MAX_EMOTION_CHARS)
        if label and label not in labels:
            labels.append(label)
    if not labels:
        return raw, []
    cleaned = STICKER_TAG_PATTERN.sub("", raw)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip(), labels


def render_readable_trace(text: Any) -> str:
    """Turn inline markers into a readable trace for the chat sliding window.

    ``好家伙[表情:无语]`` -> ``好家伙（附带表情包：无语）``; a pure sticker reply
    becomes ``（发了一个表情包：无语）`` so the next turn still knows what happened.
    """
    cleaned, labels = strip_sticker_tags(text)
    if not labels:
        return str(text or "")
    trace = "、".join(labels[:2])
    if cleaned:
        return f"{cleaned}（附带表情包：{trace}）"
    return f"（发了一个表情包：{trace}）"


def _data_url(mime: str, raw: bytes) -> str:
    try:
        payload = base64.b64encode(raw).decode("ascii")
    except (TypeError, ValueError, binascii.Error):
        return ""
    return f"data:{mime};base64,{payload}"


def _decode_base64(payload: str) -> bytes:
    text = (payload or "").strip()
    if not text:
        return b""
    # Tolerate URL-safe base64 and missing padding from hand-written payloads.
    compact = re.sub(r"\s+", "", text).replace("-", "+").replace("_", "/")
    padding = (-len(compact)) % 4
    if padding:
        compact += "=" * padding
    try:
        return base64.b64decode(compact, validate=False)
    except (binascii.Error, ValueError, TypeError):
        return b""


def decode_image_data_url(data_url: Any, max_bytes: int) -> tuple[str, bytes]:
    """Decode a ``data:image/...;base64`` payload, validating magic + size.

    Returns ``(mime, raw_bytes)``.  Raises :class:`StickerValidationError` with a
    user-facing Chinese message when the payload is not a supported still/animated
    image.
    """
    text = str(data_url or "").strip()
    if not text:
        raise StickerValidationError("缺少图片数据")
    if text.startswith("data:"):
        header, _, payload = text.partition(",")
        if not header or ";base64" not in header.lower():
            raise StickerValidationError("仅支持 Base64 编码的图片 Data URL")
        hint = header[5:].split(";", 1)[0].strip().lower()
        hint = _MIME_ALIASES.get(hint, hint)
        raw = _decode_base64(payload)
    else:
        hint = ""
        raw = _decode_base64(text)
    if not raw:
        raise StickerValidationError("图片 Base64 数据无法解码")
    if len(raw) > max_bytes:
        raise StickerValidationError(
            f"单张表情包不能超过 {max_bytes // (1024 * 1024)} MB"
        )
    mime = detect_image_mime(raw[:32])
    if mime not in MIME_EXTENSIONS:
        raise StickerValidationError("仅支持 PNG / JPG / GIF / WebP 格式的表情包")
    return mime, raw


# ==============================================================================
# StickerManager
# ==============================================================================
class StickerManager:
    """Per-Soul sticker library: disk originals + SQLite metadata + chat matching."""

    def __init__(
        self,
        db: Any,
        model_hub: Any = None,
        plugin_config: Optional[dict[str, Any]] = None,
        data_dir: str = "",
        rng: Optional[random.Random] = None,
    ) -> None:
        self.db = db
        self.model_hub = model_hub
        self.plugin_config = plugin_config if plugin_config is not None else {}
        db_path = str(getattr(db, "db_path", "") or "")
        self.data_dir = str(data_dir or "").strip() or (
            os.path.dirname(os.path.abspath(db_path)) if db_path else os.getcwd()
        )
        self.rng = rng or random.Random()
        #: 单会话最近发送：``f"{soul_id}|{umo}" -> [sticker_id, ...]``.
        self._recent_sent: dict[str, list[int]] = {}
        #: 单会话最后发送时间戳：``f"{soul_id}|{umo}" -> epoch seconds``.
        self._last_sent_ts: dict[str, float] = {}
        #: 情绪标签向量缓存：``(soul_id, emotion) -> vector``.
        self._emotion_vectors: dict[tuple[str, str], list[float]] = {}

    # ==================================================================
    # 配置
    # ==================================================================
    @property
    def cfg(self) -> dict[str, Any]:
        try:
            return self.plugin_config.get("stickers_config", {}) or {}
        except Exception:  # noqa: BLE001 - duck-typed config in tests
            return {}

    def _cfg_int(self, key: str, default: int, low: int, high: int) -> int:
        return _clamp_int(self.cfg.get(key, default), default, low, high)

    def _cfg_bool(self, key: str, default: bool) -> bool:
        return _as_bool(self.cfg.get(key, default), default)

    @property
    def builtin_send_enabled(self) -> bool:
        """Master switch for the deprecated built-in sticker sending paths.

        Defaults to ``False``.  Library management (upload / tag / edit / delete)
        is independent and stays available; when this switch is off, however,
        no prompt block, tool, decoration image, post-match send or test send
        is produced by OnlyYou.
        """
        return self._cfg_bool("sticker_send_enabled", False)

    @property
    def trigger_mode(self) -> str:
        value = str(self.cfg.get("sticker_trigger_mode") or "tool_call").strip().lower()
        if value in ("inline_tag", "post_match", "tool_call"):
            return value
        return "tool_call"

    @property
    def send_probability(self) -> int:
        return self._cfg_int("sticker_send_probability", 60, 0, 100)

    @property
    def cooldown_seconds(self) -> int:
        return self._cfg_int("sticker_cooldown_seconds", 60, 0, 3600)

    @property
    def allow_in_busy(self) -> bool:
        return self._cfg_bool("sticker_allow_in_busy", False)

    @property
    def recent_avoid_count(self) -> int:
        return self._cfg_int("sticker_recent_avoid_count", 3, 0, 20)

    @property
    def inject_max_items(self) -> int:
        return self._cfg_int("sticker_inject_max_items", 24, 1, 100)

    @property
    def max_file_mb(self) -> int:
        return self._cfg_int("sticker_max_file_mb", 5, 1, 20)

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_mb * 1024 * 1024

    # ==================================================================
    # 角色级开关 / 磁盘路径
    # ==================================================================
    @staticmethod
    def is_enabled(soul: Any) -> bool:
        """Per-Soul ``settings.stickers_enabled`` master switch (default ``True``)."""
        settings = getattr(soul, "settings", None)
        if isinstance(settings, dict) and "stickers_enabled" in settings:
            return _as_bool(settings.get("stickers_enabled"), True)
        return True

    def stickers_root(self) -> str:
        return os.path.join(self.data_dir, "stickers")

    def soul_dir(self, soul_id: Any) -> str:
        return os.path.join(self.stickers_root(), safe_soul_dirname(soul_id))

    def absolute_path(self, sticker: Any) -> str:
        """Absolute path of a sticker row's original file (``""`` when unsafe)."""
        rel = ""
        if isinstance(sticker, dict):
            rel = str(sticker.get("file_path") or "")
        else:
            rel = str(getattr(sticker, "file_path", "") or "")
        return self._safe_join(rel)

    def _safe_join(self, relative_path: str) -> str:
        rel = str(relative_path or "").strip().lstrip("/\\")
        if not rel:
            return ""
        try:
            root = os.path.realpath(self.stickers_root())
            target = os.path.realpath(os.path.join(root, rel))
        except (OSError, ValueError):
            return ""
        if target != root and not target.startswith(root + os.sep):
            logger.warning(f"[OnlyYou] refused unsafe sticker path: {relative_path!r}")
            return ""
        return target

    # ==================================================================
    # 行序列化
    # ==================================================================
    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        data = dict(row or {})

        def _int(key: str) -> int:
            try:
                return int(data.get(key) or 0)
            except (TypeError, ValueError):
                return 0

        try:
            tags = json.loads(str(data.get("tags_json") or "[]"))
        except Exception:  # noqa: BLE001 - corrupted tag JSON degrades to empty
            tags = []
        if not isinstance(tags, list):
            tags = []
        return {
            "id": _int("id"),
            "soul_id": str(data.get("soul_id") or ""),
            "file_path": str(data.get("file_path") or ""),
            "mime_type": str(data.get("mime_type") or ""),
            "file_size": _int("file_size"),
            "emotion": str(data.get("emotion") or ""),
            "meaning": str(data.get("meaning") or ""),
            "tags": [str(item) for item in tags if str(item).strip()],
            "embedding_json": str(data.get("embedding_json") or ""),
            "enabled": bool(_int("enabled")),
            "use_count": _int("use_count"),
            "last_used_at": _int("last_used_at"),
            "created_at": _int("created_at"),
            "updated_at": _int("updated_at"),
        }

    @staticmethod
    def public_row(sticker: dict[str, Any]) -> dict[str, Any]:
        """Row payload for the Pages UI (never exposes the raw embedding vector)."""
        data = dict(sticker or {})
        data.pop("embedding_json", None)
        data["has_embedding"] = bool(sticker.get("embedding_json"))
        data["last_used_text"] = format_local_datetime(sticker.get("last_used_at"))
        data["created_at_text"] = format_local_datetime(sticker.get("created_at"))
        return data

    def preview_data_url(self, sticker: Any, max_bytes: int = PREVIEW_MAX_BYTES) -> str:
        """Read the original file and return a Data URL (``""`` when unavailable)."""
        try:
            if isinstance(sticker, dict):
                size = int(sticker.get("file_size") or 0)
            else:
                size = int(getattr(sticker, "file_size", 0) or 0)
        except (TypeError, ValueError):
            size = 0
        if size and size > max_bytes:
            return ""
        path = self.absolute_path(sticker)
        if not path or not os.path.isfile(path):
            return ""
        try:
            if os.path.getsize(path) > max_bytes:
                return ""
            with open(path, "rb") as handle:
                raw = handle.read()
        except OSError:
            return ""
        mime = (
            str(sticker.get("mime_type") or "")
            if isinstance(sticker, dict)
            else str(getattr(sticker, "mime_type", "") or "")
        )
        if not mime:
            mime = detect_image_mime(raw[:32])
        return _data_url(mime, raw) if mime else ""

    # ==================================================================
    # CRUD
    # ==================================================================
    async def list_stickers(
        self, soul_id: Any, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        sid = str(soul_id or "").strip()
        if not sid:
            return []
        sql = "SELECT * FROM stickers WHERE soul_id = ?"
        params: list[Any] = [sid]
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY use_count DESC, last_used_at DESC, id ASC"
        try:
            rows = await self.db.fetchall(sql, tuple(params))
        except Exception as exc:  # noqa: BLE001 - missing table / DB failure
            logger.warning(f"[OnlyYou] list stickers failed: {exc}")
            return []
        return [self._row_to_dict(row) for row in rows or []]

    async def get_sticker(self, soul_id: Any, sticker_id: Any) -> Optional[dict[str, Any]]:
        sid = str(soul_id or "").strip()
        try:
            numeric_id = int(sticker_id)
        except (TypeError, ValueError):
            return None
        if not sid or numeric_id <= 0:
            return None
        try:
            row = await self.db.fetchone(
                "SELECT * FROM stickers WHERE id = ? AND soul_id = ?",
                (numeric_id, sid),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] get sticker failed: {exc}")
            return None
        return self._row_to_dict(row) if row else None

    async def create_sticker(
        self,
        soul_id: Any,
        *,
        data_url: str = "",
        emotion: str = "",
        meaning: str = "",
        tags: Any = None,
        enabled: bool = True,
        raw_bytes: Optional[bytes] = None,
        mime_hint: str = "",
        generate_embedding: bool = True,
    ) -> dict[str, Any]:
        """Validate + persist one sticker (original file on disk, metadata in SQLite)."""
        sid = str(soul_id or "").strip()
        if not sid:
            raise StickerValidationError("缺少 soul_id")
        if raw_bytes is None:
            mime, raw = decode_image_data_url(data_url, self.max_file_bytes)
        else:
            raw = bytes(raw_bytes)
            if not raw:
                raise StickerValidationError("缺少图片数据")
            if len(raw) > self.max_file_bytes:
                raise StickerValidationError(
                    f"单张表情包不能超过 {self.max_file_mb} MB"
                )
            mime = detect_image_mime(raw[:32])
            if mime not in MIME_EXTENSIONS:
                mime = _MIME_ALIASES.get(str(mime_hint or "").lower(), str(mime_hint or "").lower())
            if mime not in MIME_EXTENSIONS:
                raise StickerValidationError("仅支持 PNG / JPG / GIF / WebP 格式的表情包")

        clean_emotion = _clean_text(emotion, MAX_EMOTION_CHARS) or _EMPTY_EMOTION
        clean_meaning = _clean_text(meaning, MAX_MEANING_CHARS)
        clean_tags = normalize_tags(tags)

        safe_dir = safe_soul_dirname(sid)
        dir_path = os.path.join(self.stickers_root(), safe_dir)
        os.makedirs(dir_path, exist_ok=True)
        filename = f"{uuid.uuid4().hex}{MIME_EXTENSIONS[mime]}"
        relative_path = f"{safe_dir}/{filename}"
        absolute = self._safe_join(relative_path)
        if not absolute:
            raise StickerValidationError("表情包存储路径不合法")

        temp_path = absolute + ".tmp"
        try:
            with open(temp_path, "wb") as handle:
                handle.write(raw)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temp_path, absolute)
        except OSError as exc:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass
            raise StickerValidationError(f"保存表情包文件失败: {exc}") from exc

        now = int(time.time())
        embedding_json = ""
        if generate_embedding:
            embedding_json = await self._build_embedding_json(
                sid, clean_emotion, clean_meaning, clean_tags
            )
        try:
            sticker_id = await self.db.execute(
                """
                INSERT INTO stickers (
                    soul_id, file_path, mime_type, file_size, emotion, meaning,
                    tags_json, embedding_json, enabled, use_count, last_used_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (
                    sid,
                    relative_path,
                    mime,
                    len(raw),
                    clean_emotion,
                    clean_meaning,
                    json.dumps(clean_tags, ensure_ascii=False),
                    embedding_json,
                    1 if enabled else 0,
                    now,
                    now,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - never leave an orphan file
            try:
                os.remove(absolute)
            except OSError:
                pass
            logger.warning(f"[OnlyYou] insert sticker failed: {exc}")
            raise StickerValidationError("写入表情包数据库失败") from exc

        self._emotion_vectors.clear()
        created = await self.get_sticker(sid, sticker_id)
        if created is None:  # pragma: no cover - DB accepted the insert
            raise StickerValidationError("表情包写入后读取失败")
        return created

    async def update_sticker(
        self,
        soul_id: Any,
        sticker_id: Any,
        *,
        emotion: Any = None,
        meaning: Any = None,
        tags: Any = None,
        enabled: Any = None,
        refresh_embedding: bool = True,
    ) -> Optional[dict[str, Any]]:
        current = await self.get_sticker(soul_id, sticker_id)
        if current is None:
            return None
        fields: list[str] = []
        params: list[Any] = []
        text_changed = False

        if emotion is not None:
            value = _clean_text(emotion, MAX_EMOTION_CHARS) or _EMPTY_EMOTION
            if value != current["emotion"]:
                fields.append("emotion = ?")
                params.append(value)
                text_changed = True
        if meaning is not None:
            value = _clean_text(meaning, MAX_MEANING_CHARS)
            if value != current["meaning"]:
                fields.append("meaning = ?")
                params.append(value)
                text_changed = True
        if tags is not None:
            value = normalize_tags(tags)
            if value != current["tags"]:
                fields.append("tags_json = ?")
                params.append(json.dumps(value, ensure_ascii=False))
                text_changed = True
        if enabled is not None:
            value = 1 if _as_bool(enabled, True) else 0
            if bool(value) != bool(current["enabled"]):
                fields.append("enabled = ?")
                params.append(value)

        if text_changed and refresh_embedding:
            new_emotion = (
                _clean_text(emotion, MAX_EMOTION_CHARS) or _EMPTY_EMOTION
                if emotion is not None
                else current["emotion"]
            )
            new_meaning = (
                _clean_text(meaning, MAX_MEANING_CHARS)
                if meaning is not None
                else current["meaning"]
            )
            new_tags = normalize_tags(tags) if tags is not None else current["tags"]
            embedding_json = await self._build_embedding_json(
                current["soul_id"], new_emotion, new_meaning, new_tags
            )
            fields.append("embedding_json = ?")
            params.append(embedding_json)

        if not fields:
            return current
        if text_changed:
            self._emotion_vectors.clear()
        fields.append("updated_at = ?")
        params.append(int(time.time()))
        params.extend([int(sticker_id), current["soul_id"]])
        try:
            await self.db.execute(
                f"UPDATE stickers SET {', '.join(fields)} WHERE id = ? AND soul_id = ?",
                tuple(params),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] update sticker failed: {exc}")
            return None
        return await self.get_sticker(current["soul_id"], sticker_id)

    async def delete_sticker(self, soul_id: Any, sticker_id: Any) -> bool:
        current = await self.get_sticker(soul_id, sticker_id)
        if current is None:
            return False
        try:
            await self.db.execute(
                "DELETE FROM stickers WHERE id = ? AND soul_id = ?",
                (int(sticker_id), current["soul_id"]),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] delete sticker failed: {exc}")
            return False
        self._remove_file(current)
        return True

    async def batch_delete(self, soul_id: Any, sticker_ids: Any) -> int:
        removed = 0
        for sticker_id in list(sticker_ids or []):
            if await self.delete_sticker(soul_id, sticker_id):
                removed += 1
        return removed

    async def batch_toggle(self, soul_id: Any, sticker_ids: Any, enabled: Any) -> int:
        changed = 0
        for sticker_id in list(sticker_ids or []):
            updated = await self.update_sticker(
                soul_id, sticker_id, enabled=enabled, refresh_embedding=False
            )
            if updated is not None:
                changed += 1
        return changed

    async def delete_soul_stickers(self, soul_id: Any) -> int:
        """Cascade cleanup when a Soul is deleted (DB rows + disk directory)."""
        sid = str(soul_id or "").strip()
        if not sid:
            return 0
        rows = await self.list_stickers(sid)
        try:
            await self.db.execute("DELETE FROM stickers WHERE soul_id = ?", (sid,))
        except Exception as exc:  # noqa: BLE001 - cleanup must never block deletion
            logger.warning(f"[OnlyYou] delete soul stickers failed: {exc}")
        for row in rows:
            self._remove_file(row)
        dir_path = self.soul_dir(sid)
        try:
            if os.path.isdir(dir_path) and not os.listdir(dir_path):
                os.rmdir(dir_path)
        except OSError:
            pass
        return len(rows)

    def _remove_file(self, sticker: Any) -> None:
        path = self.absolute_path(sticker)
        if not path:
            return
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError as exc:  # noqa: BLE001 - orphan file is reported, not fatal
            logger.warning(f"[OnlyYou] remove sticker file failed: {exc}")
        try:
            parent = os.path.dirname(path)
            if (
                parent
                and os.path.isdir(parent)
                and not os.listdir(parent)
                and os.path.realpath(os.path.dirname(parent))
                == os.path.realpath(self.stickers_root())
            ):
                os.rmdir(parent)
        except OSError:
            pass

    async def purge_orphan_files(self, soul_id: Any) -> int:
        """Remove files in the Soul directory that no DB row references."""
        sid = str(soul_id or "").strip()
        if not sid:
            return 0
        rows = await self.list_stickers(sid)
        known = {os.path.basename(row["file_path"]) for row in rows}
        removed = 0
        dir_path = self.soul_dir(sid)
        try:
            names = os.listdir(dir_path)
        except OSError:
            return 0
        for name in names:
            if name in known or name.endswith(".tmp"):
                continue
            try:
                os.remove(os.path.join(dir_path, name))
                removed += 1
            except OSError:
                continue
        return removed

    # ==================================================================
    # 统计 / 列表（Pages）
    # ==================================================================
    async def stats(self, soul_id: Any) -> dict[str, Any]:
        rows = await self.list_stickers(soul_id)
        emotions: dict[str, int] = {}
        use_count = 0
        enabled = 0
        for row in rows:
            emotions[row["emotion"]] = emotions.get(row["emotion"], 0) + 1
            use_count += int(row["use_count"] or 0)
            if row["enabled"]:
                enabled += 1
        ordered = sorted(emotions.items(), key=lambda item: (-item[1], item[0]))
        return {
            "total": len(rows),
            "enabled": enabled,
            "disabled": len(rows) - enabled,
            "use_count": use_count,
            "emotion_count": len(ordered),
            "emotions": [{"emotion": key, "count": count} for key, count in ordered],
        }

    async def list_for_ui(self, soul_id: Any, with_previews: bool = True) -> list[dict[str, Any]]:
        rows = await self.list_stickers(soul_id)
        result: list[dict[str, Any]] = []
        budget = PREVIEW_TOTAL_BUDGET if with_previews else 0
        for row in rows:
            item = self.public_row(row)
            preview = ""
            if with_previews and budget > 0:
                preview = self.preview_data_url(row)
                budget -= len(preview)
            item["preview"] = preview
            item["preview_omitted"] = bool(with_previews and not preview)
            item["missing"] = not os.path.isfile(self.absolute_path(row))
            result.append(item)
        return result

    async def preview_for(self, soul_id: Any, sticker_id: Any) -> str:
        row = await self.get_sticker(soul_id, sticker_id)
        if row is None:
            return ""
        return self.preview_data_url(row, max_bytes=6 * 1024 * 1024)

    # ==================================================================
    # Prompt 注入
    # ==================================================================
    async def build_prompt_block(
        self,
        soul: Any,
        query_text: str = "",
        umo: Optional[str] = None,
    ) -> str:
        """Render the per-mode sticker catalogue for the System Prompt.

        * ``tool_call``  -> the tool-call catalogue (``STICKER_TOOL_PROMPT_BLOCK``);
        * ``inline_tag`` -> the legacy ``[表情:标签]`` catalogue;
        * ``post_match`` -> empty (the reply is matched after generation).
        """
        if soul is None or not self.is_enabled(soul):
            return ""
        if not self.builtin_send_enabled:
            return ""
        mode = self.trigger_mode
        if mode == "post_match":
            # `post_match` explicitly trades the prompt block for a post-reply
            # semantic match, so the model must not be told to emit markers.
            return ""
        soul_id = str(getattr(soul, "soul_id", "") or "")
        if not soul_id:
            return ""
        rows = await self.list_stickers(soul_id, enabled_only=True)
        if not rows:
            return ""
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault(row["emotion"] or _EMPTY_EMOTION, []).append(row)
        ordered = await self._rank_emotion_groups(
            soul_id, groups, query_text or "", umo=umo
        )
        lines: list[str] = []
        for emotion, items in ordered[: self.inject_max_items]:
            meaning = self._representative_meaning(items)
            suffix = f"（共 {len(items)} 张）"
            if meaning:
                lines.append(f"- {emotion}：{meaning}{suffix}")
            else:
                lines.append(f"- {emotion}{suffix}")
        if not lines:
            return ""
        template = (
            templates.STICKER_TOOL_PROMPT_BLOCK
            if mode == "tool_call"
            else templates.STICKER_PROMPT_BLOCK
        )
        return template.format(sticker_lines="\n".join(lines))

    @staticmethod
    def _representative_meaning(items: list[dict[str, Any]]) -> str:
        meanings: list[str] = []
        for item in sorted(items, key=lambda row: -int(row.get("use_count") or 0)):
            text = _clean_text(item.get("meaning"), MAX_INJECT_MEANING_CHARS)
            if text and text not in meanings:
                meanings.append(text)
            if len(meanings) >= 2:
                break
        joined = "；".join(meanings)
        return joined[:MAX_INJECT_MEANING_CHARS]

    @staticmethod
    def _group_weight(items: list[dict[str, Any]]) -> tuple[int, int]:
        uses = sum(int(item.get("use_count") or 0) for item in items)
        last = max((int(item.get("last_used_at") or 0) for item in items), default=0)
        return uses, last

    @staticmethod
    def _lexical_emotion_score(emotion: str, query: str) -> float:
        label = str(emotion or "").strip().lower()
        text = str(query or "").strip().lower()
        if not label or not text:
            return 0.0
        if label in text:
            return 100.0 + len(label)
        chars = {ch for ch in label if not ch.isspace()}
        if not chars:
            return 0.0
        hits = sum(1 for ch in chars if ch in text)
        return (hits / len(chars)) * 40.0

    async def _rank_emotion_groups(
        self,
        soul_id: str,
        groups: dict[str, list[dict[str, Any]]],
        query_text: str,
        umo: Optional[str] = None,
    ) -> list[tuple[str, list[dict[str, Any]]]]:
        entries = list(groups.items())
        scored: list[tuple[float, int, str, list[dict[str, Any]]]] = []
        for emotion, items in entries:
            lexical = self._lexical_emotion_score(emotion, query_text)
            uses, last = self._group_weight(items)
            scored.append((lexical, uses * 1_000_000 + last, emotion, items))
        scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
        if scored and scored[0][0] <= 0:
            # No lexical hit at all -> fall back to usage / recency ordering.
            scored.sort(key=lambda item: (-item[1], item[2]))
        if len(scored) > self.inject_max_items and self._embedding_available(soul_id):
            semantic = await self._semantic_emotion_scores(
                soul_id, [entry[2] for entry in scored], query_text, umo=umo
            )
            if semantic:
                scored.sort(
                    key=lambda item: (
                        -semantic.get(item[2], 0.0),
                        -item[1],
                        item[2],
                    )
                )
        return [(emotion, items) for _lex, _weight, emotion, items in scored]

    # ==================================================================
    # Embedding（可选）
    # ==================================================================
    def _embedding_available(self, soul_id: str) -> bool:
        hub = self.model_hub
        getter = getattr(hub, "get_embedding_config", None)
        if not callable(getter):
            return False
        try:
            cfg = getter(soul_id) or {}
        except Exception:  # noqa: BLE001
            return False
        if not isinstance(cfg, dict):
            return False
        if str(cfg.get("mode") or "").lower() in ("source", "provider"):
            return True
        return bool(cfg.get("provider_id") or cfg.get("model"))

    @staticmethod
    def _embedding_text(emotion: str, meaning: str, tags: list[str]) -> str:
        parts = [str(emotion or "").strip(), str(meaning or "").strip()]
        if tags:
            parts.append("、".join(tags))
        return " ".join(part for part in parts if part)[:500]

    async def _build_embedding_json(
        self, soul_id: str, emotion: str, meaning: str, tags: list[str]
    ) -> str:
        if not self._embedding_available(soul_id):
            return ""
        getter = getattr(self.model_hub, "get_embedding", None)
        if not callable(getter):
            return ""
        text = self._embedding_text(emotion, meaning, tags)
        try:
            vector = getter(text, soul_id=soul_id)
            if hasattr(vector, "__await__"):
                vector = await vector
        except Exception as exc:  # noqa: BLE001 - embeddings are strictly optional
            logger.debug(f"[OnlyYou] sticker embedding failed: {exc}")
            return ""
        if not isinstance(vector, (list, tuple)) or not vector:
            return ""
        try:
            return json.dumps([round(float(item), 6) for item in vector])
        except (TypeError, ValueError):
            return ""

    async def _semantic_emotion_scores(
        self,
        soul_id: str,
        emotions: list[str],
        query_text: str,
        umo: Optional[str] = None,
    ) -> dict[str, float]:
        query = str(query_text or "").strip()
        labels = list(dict.fromkeys(str(item) for item in emotions if str(item).strip()))
        if not query or not labels:
            return {}
        getter = getattr(self.model_hub, "get_embeddings", None)
        if not callable(getter):
            return {}
        missing = [
            label for label in labels if (soul_id, label) not in self._emotion_vectors
        ]
        texts = [query] + missing
        try:
            vectors = getter(texts, soul_id=soul_id)
            if hasattr(vectors, "__await__"):
                vectors = await vectors
        except Exception as exc:  # noqa: BLE001 - degrade to lexical ordering
            logger.debug(f"[OnlyYou] sticker emotion embedding failed: {exc}")
            return {}
        if not isinstance(vectors, (list, tuple)) or len(vectors) != len(texts):
            return {}
        query_vec = self._coerce_vector(vectors[0])
        if not query_vec:
            return {}
        for label, vector in zip(missing, list(vectors)[1:]):
            parsed = self._coerce_vector(vector)
            if parsed:
                self._emotion_vectors[(soul_id, label)] = parsed
        scores: dict[str, float] = {}
        for label in labels:
            scores[label] = _cosine(query_vec, self._emotion_vectors.get((soul_id, label), []))
        return scores

    @staticmethod
    def _coerce_vector(value: Any) -> list[float]:
        if not isinstance(value, (list, tuple)) or not value:
            return []
        result: list[float] = []
        for item in value:
            try:
                number = float(item)
            except (TypeError, ValueError):
                return []
            if number != number or number in (float("inf"), float("-inf")):
                return []
            result.append(number)
        return result

    # ==================================================================
    # 回复标记处理：门闸 / 匹配 / 轮换
    # ==================================================================
    @staticmethod
    def _session_key(soul_id: str, umo: str) -> str:
        return f"{soul_id or ''}|{umo or 'default_umo'}"

    @staticmethod
    def _is_busy(action_type: Any) -> bool:
        value = getattr(action_type, "value", action_type)
        return str(value or "").strip().upper() == "BUSY_TASK"

    def gate_reason(
        self,
        soul: Any,
        umo: str,
        action_type: Any = None,
        rng: Optional[random.Random] = None,
    ) -> str:
        """Return ``""`` when a sticker may be sent, else a short skip reason."""
        if soul is None or not self.is_enabled(soul):
            return "disabled"
        if not self.builtin_send_enabled:
            return "send_disabled"
        if self._is_busy(action_type) and not self.allow_in_busy:
            return "busy"
        key = self._session_key(str(getattr(soul, "soul_id", "") or ""), umo)
        cooldown = self.cooldown_seconds
        if cooldown > 0:
            last = float(self._last_sent_ts.get(key, 0.0) or 0.0)
            if last > 0 and (time.time() - last) < cooldown:
                return "cooldown"
        probability = self.send_probability
        if probability <= 0:
            return "probability"
        chooser = rng or self.rng
        if probability < 100 and chooser.random() * 100.0 >= probability:
            return "probability"
        return ""

    def tool_gate_reason(
        self,
        soul: Any,
        umo: str,
        action_type: Any = None,
    ) -> str:
        """Cheap availability check for the ``onlyyou_send_sticker`` tool.

        Unlike :meth:`gate_reason` this never rolls the send-probability dice, so the
        tool can be offered to the model without consuming a chance.
        """
        if soul is None or not self.is_enabled(soul):
            return "disabled"
        if not self.builtin_send_enabled:
            return "send_disabled"
        if self.trigger_mode != "tool_call":
            return "mode"
        if self._is_busy(action_type) and not self.allow_in_busy:
            return "busy"
        key = self._session_key(str(getattr(soul, "soul_id", "") or ""), umo)
        cooldown = self.cooldown_seconds
        if cooldown > 0:
            last = float(self._last_sent_ts.get(key, 0.0) or 0.0)
            if last > 0 and (time.time() - last) < cooldown:
                return "cooldown"
        return ""

    async def select_sticker_for_tool(
        self,
        soul: Any,
        umo: str,
        emotion: Any,
        context_hint: Any = "",
        action_type: Any = None,
        rows: Optional[list[dict[str, Any]]] = None,
        rng: Optional[random.Random] = None,
    ) -> dict[str, Any]:
        """Tool-mode sticker selection: gate, match label/hint, then pick (no send).

        Returns ``{"sticker": row|None, "skipped": reason, "emotion": label}``.  The
        caller sends the image (immediately or after the text) and then calls
        :meth:`confirm_sent`, so a failed chain never pollutes usage stats.
        """
        label = _clean_text(emotion, MAX_EMOTION_CHARS)
        result: dict[str, Any] = {"sticker": None, "skipped": "", "emotion": label}
        if not label:
            result["skipped"] = "empty_emotion"
            return result
        reason = self.gate_reason(soul, umo, action_type=action_type, rng=rng)
        if reason:
            result["skipped"] = reason
            return result
        soul_id = str(getattr(soul, "soul_id", "") or "")
        if not soul_id:
            result["skipped"] = "missing_soul"
            return result
        all_rows = rows if rows is not None else await self.list_stickers(
            soul_id, enabled_only=True
        )
        if not all_rows:
            result["skipped"] = "empty_library"
            return result
        candidates = [label]
        hint = _clean_text(context_hint, MAX_MEANING_CHARS)
        if hint and hint != label:
            candidates.append(hint)
        for candidate in candidates:
            row = await self.match_sticker(
                soul, umo, candidate, rows=all_rows, rng=rng
            )
            if row is not None:
                result["sticker"] = row
                return result
        result["skipped"] = "no_match"
        return result

    def _lexical_match_score(self, row: dict[str, Any], label: str) -> int:
        target = _clean_text(label, MAX_EMOTION_CHARS).lower()
        if not target:
            return 0
        emotion = str(row.get("emotion") or "").strip().lower()
        tags = [str(item).strip().lower() for item in row.get("tags") or []]
        if target == emotion or target in tags:
            return 100
        if len(target) >= 2 and (target in emotion or emotion in target):
            return 80
        if len(target) >= 2 and any(
            target in tag or (len(tag) >= 2 and tag in target) for tag in tags
        ):
            return 75
        meaning = str(row.get("meaning") or "").lower()
        if len(target) >= 2 and target in meaning:
            return 60
        return 0

    async def match_sticker(
        self,
        soul: Any,
        umo: str,
        label: str,
        rows: Optional[list[dict[str, Any]]] = None,
        rng: Optional[random.Random] = None,
    ) -> Optional[dict[str, Any]]:
        """Multi-level match (exact -> substring -> embedding) + LRU anti-repeat."""
        soul_id = str(getattr(soul, "soul_id", "") or "")
        if not soul_id:
            return None
        all_rows = rows if rows is not None else await self.list_stickers(
            soul_id, enabled_only=True
        )
        if not all_rows:
            return None
        exact: list[dict[str, Any]] = []
        partial: list[dict[str, Any]] = []
        for row in all_rows:
            score = self._lexical_match_score(row, label)
            if score >= 100:
                exact.append(row)
            elif score >= 60:
                partial.append(row)
        candidates = exact or partial
        if not candidates:
            candidates = await self._embedding_match(soul_id, label, all_rows)
        if not candidates:
            return None
        return self._pick_weighted(candidates, soul_id, umo, rng=rng)

    async def _embedding_match(
        self, soul_id: str, label: str, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if not self._embedding_available(soul_id):
            return []
        getter = getattr(self.model_hub, "get_embedding", None)
        if not callable(getter):
            return []
        try:
            query = getter(label, soul_id=soul_id)
            if hasattr(query, "__await__"):
                query = await query
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] sticker label embedding failed: {exc}")
            return []
        query_vec = self._coerce_vector(query)
        if not query_vec:
            return []
        scored: list[tuple[float, dict[str, Any]]] = []
        for row in rows:
            try:
                vector = json.loads(str(row.get("embedding_json") or "[]"))
            except Exception:  # noqa: BLE001
                continue
            parsed = self._coerce_vector(vector)
            if not parsed:
                continue
            score = _cosine(query_vec, parsed)
            if score >= EMBEDDING_MATCH_THRESHOLD:
                scored.append((score, row))
        scored.sort(key=lambda item: -item[0])
        return [row for _score, row in scored]

    def _pick_weighted(
        self,
        candidates: list[dict[str, Any]],
        soul_id: str,
        umo: str,
        rng: Optional[random.Random] = None,
    ) -> Optional[dict[str, Any]]:
        if not candidates:
            return None
        key = self._session_key(soul_id, umo)
        avoid = self.recent_avoid_count
        recent = list(self._recent_sent.get(key) or [])[-avoid:] if avoid > 0 else []
        avoided = set(recent)
        pool = [row for row in candidates if row.get("id") not in avoided]
        if not pool:
            pool = list(candidates)
        ordered = sorted(
            pool, key=lambda row: (int(row.get("last_used_at") or 0), int(row.get("id") or 0))
        )
        weights = [1.0 / (index + 1) for index in range(len(ordered))]
        chooser = rng or self.rng
        try:
            return chooser.choices(ordered, weights=weights, k=1)[0]
        except (ValueError, IndexError):  # pragma: no cover - defensive
            return ordered[0]

    def _note_sent(self, soul_id: str, umo: str, sticker_id: int) -> None:
        key = self._session_key(soul_id, umo)
        recent = self._recent_sent.setdefault(key, [])
        recent.append(int(sticker_id))
        if len(recent) > MAX_RECENT_PER_SESSION:
            del recent[: len(recent) - MAX_RECENT_PER_SESSION]
        self._last_sent_ts[key] = time.time()

    async def confirm_sent(
        self, soul: Any, umo: str, sticker: dict[str, Any]
    ) -> None:
        """Persist usage stats + session cooldown after a sticker really went out."""
        soul_id = str(getattr(soul, "soul_id", "") or sticker.get("soul_id") or "")
        sticker_id = int(sticker.get("id") or 0)
        if not soul_id or sticker_id <= 0:
            return
        now = int(time.time())
        try:
            await self.db.execute(
                "UPDATE stickers SET use_count = use_count + 1, last_used_at = ? "
                "WHERE id = ? AND soul_id = ?",
                (now, sticker_id, soul_id),
            )
        except Exception as exc:  # noqa: BLE001 - stats failure must not undo a send
            logger.warning(f"[OnlyYou] settle sticker usage failed: {exc}")
        self._note_sent(soul_id, umo, sticker_id)

    async def handle_reply_text(
        self,
        soul: Any,
        umo: str,
        text: Any,
        action_type: Any = None,
        rng: Optional[random.Random] = None,
    ) -> dict[str, Any]:
        """Strip markers and pick (but do not send) a sticker for a reply.

        Returns ``{"text": clean, "labels": [...], "sticker": row|None, "skipped": reason}``.
        The caller appends the ``Image`` component and then calls :meth:`confirm_sent`,
        so a failed chain mutation never pollutes the cooldown / usage stats.
        """
        raw = str(text or "")
        cleaned, labels = strip_sticker_tags(raw)
        result: dict[str, Any] = {
            "text": cleaned if labels else raw,
            "labels": labels,
            "sticker": None,
            "skipped": "",
        }
        if not labels:
            return result
        if not self.builtin_send_enabled:
            result["skipped"] = "send_disabled"
            return result
        if self.trigger_mode != "inline_tag":
            result["skipped"] = "post_match_mode"
            return result
        reason = self.gate_reason(soul, umo, action_type=action_type, rng=rng)
        if reason:
            result["skipped"] = reason
            return result
        soul_id = str(getattr(soul, "soul_id", "") or "")
        rows = await self.list_stickers(soul_id, enabled_only=True)
        for label in labels:
            row = await self.match_sticker(soul, umo, label, rows=rows, rng=rng)
            if row is not None:
                result["sticker"] = row
                return result
        result["skipped"] = "no_match"
        return result

    # ==================================================================
    # 后置自动匹配（post_match 模式）
    # ==================================================================
    async def post_match(
        self,
        soul: Any,
        umo: str,
        reply_text: str,
        action_type: Any = None,
        rng: Optional[random.Random] = None,
    ) -> Optional[dict[str, Any]]:
        """Pick a sticker for an already-generated reply (``post_match`` mode)."""
        if not self.builtin_send_enabled:
            return None
        if self.trigger_mode != "post_match":
            return None
        text = str(reply_text or "").strip()
        if not text or len(text) < 2:
            return None
        soul_id = str(getattr(soul, "soul_id", "") or "")
        if not soul_id:
            return None
        rows = await self.list_stickers(soul_id, enabled_only=True)
        if not rows:
            return None
        if self.gate_reason(soul, umo, action_type=action_type, rng=rng):
            return None
        matched = await self._semantic_reply_match(
            soul_id, text, rows, soul_name=_clean_text(getattr(soul, "name", ""), 40)
        )
        if matched is None:
            return None
        return self._pick_weighted([matched], soul_id, umo, rng=rng)

    async def _semantic_reply_match(
        self,
        soul_id: str,
        reply_text: str,
        rows: list[dict[str, Any]],
        soul_name: str = "",
    ) -> Optional[dict[str, Any]]:
        # 1) embedding cosine (when the role is configured)
        if self._embedding_available(soul_id):
            getter = getattr(self.model_hub, "get_embedding", None)
            if callable(getter):
                try:
                    query = getter(reply_text, soul_id=soul_id)
                    if hasattr(query, "__await__"):
                        query = await query
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"[OnlyYou] post-match embedding failed: {exc}")
                    query = None
                query_vec = self._coerce_vector(query)
                if query_vec:
                    best: tuple[float, Optional[dict[str, Any]]] = (0.0, None)
                    for row in rows:
                        try:
                            vector = json.loads(str(row.get("embedding_json") or "[]"))
                        except Exception:  # noqa: BLE001
                            continue
                        parsed = self._coerce_vector(vector)
                        if not parsed:
                            continue
                        score = _cosine(query_vec, parsed)
                        if score > best[0]:
                            best = (score, row)
                    if best[1] is not None and best[0] >= EMBEDDING_MATCH_THRESHOLD:
                        return best[1]
        # 2) decision model fallback
        return await self._decision_reply_match(
            soul_id, reply_text, rows, soul_name=soul_name
        )

    async def _decision_reply_match(
        self,
        soul_id: str,
        reply_text: str,
        rows: list[dict[str, Any]],
        soul_name: str = "",
    ) -> Optional[dict[str, Any]]:
        hub = self.model_hub
        caller = getattr(hub, "call_llm_json", None)
        if not callable(caller):
            return None
        lines = []
        for row in rows[:40]:
            meaning = _clean_text(row.get("meaning"), 60)
            lines.append(
                f"- id={row['id']}｜{row.get('emotion') or _EMPTY_EMOTION}｜{meaning}"
            )
        prompt = templates.STICKER_POST_MATCH_PROMPT.format(
            soul_name=soul_name or soul_id,
            reply_text=reply_text[:400],
            sticker_lines="\n".join(lines),
        )
        try:
            data = await caller(
                prompt,
                role="decision",
                soul_id=soul_id,
                default=None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OnlyYou] sticker post-match decision failed: {exc}")
            return None
        if not isinstance(data, dict):
            return None
        try:
            wanted_id = int(data.get("sticker_id") or 0)
        except (TypeError, ValueError):
            wanted_id = 0
        if wanted_id > 0:
            for row in rows:
                if int(row.get("id") or 0) == wanted_id:
                    return row
        emotion = _clean_text(data.get("emotion"), MAX_EMOTION_CHARS)
        if emotion:
            for row in rows:
                if str(row.get("emotion") or "") == emotion:
                    return row
        return None

    # ==================================================================
    # AI 辅助识图标记
    # ==================================================================
    async def ai_tag(
        self,
        soul: Any,
        *,
        data_url: str = "",
        sticker_id: Any = None,
        apply: bool = False,
        overwrite: bool = False,
        umo: Optional[str] = None,
    ) -> dict[str, Any]:
        """Run the character's ``vision`` model on one sticker image.

        Accepts either a not-yet-uploaded ``data_url`` or an existing
        ``sticker_id``; when ``apply`` is true the existing row is updated
        (``overwrite`` rewrites non-empty fields, otherwise only blanks are filled).
        """
        soul_id = str(getattr(soul, "soul_id", "") or "")
        if not soul_id:
            return {"ok": False, "message": "缺少 soul_id"}
        row: Optional[dict[str, Any]] = None
        if sticker_id not in (None, "", 0, "0"):
            row = await self.get_sticker(soul_id, sticker_id)
            if row is None:
                return {"ok": False, "message": "未找到该表情包"}
        raw: bytes = b""
        mime = ""
        if data_url:
            try:
                mime, raw = decode_image_data_url(data_url, MAX_AI_IMAGE_BYTES)
            except StickerValidationError as exc:
                return {"ok": False, "message": str(exc)}
        elif row is not None:
            path = self.absolute_path(row)
            try:
                with open(path, "rb") as handle:
                    raw = handle.read(MAX_AI_IMAGE_BYTES + 1)
            except OSError:
                return {"ok": False, "message": "表情包原图已丢失，无法识图"}
            if len(raw) > MAX_AI_IMAGE_BYTES:
                return {"ok": False, "message": "表情包原图过大，无法识图"}
            mime = row.get("mime_type") or detect_image_mime(raw[:32])
        else:
            return {"ok": False, "message": "缺少图片数据或表情包 ID"}
        if not raw or not mime:
            return {"ok": False, "message": "图片数据不可用"}

        vision_url = self._vision_data_url(mime, raw)
        if not vision_url:
            return {"ok": False, "message": "无法为视觉模型准备图片"}
        hub = self.model_hub
        caller = getattr(hub, "call_llm_json", None)
        if not callable(caller):
            return {"ok": False, "message": "视觉模型不可用"}
        try:
            card_summary = _clean_text(
                render_card_summary(getattr(soul, "card", {}) or {}, max_chars=160),
                160,
            )
        except Exception:  # noqa: BLE001 - the summary is only extra context
            card_summary = ""
        prompt = templates.STICKER_AI_TAG_PROMPT.format(
            soul_name=_clean_text(getattr(soul, "name", ""), 40) or "角色",
            soul_archetype=_clean_text(getattr(soul, "archetype", ""), 120) or "未填写",
            speaking_style=_clean_text(getattr(soul, "speaking_style", ""), 120)
            or "自然口语",
            card_summary=card_summary or "（未填写）",
        )
        try:
            data = await caller(
                prompt,
                role="vision",
                image_urls=[vision_url],
                soul_id=soul_id,
                umo=umo,
                default=None,
            )
        except Exception as exc:  # noqa: BLE001 - AI tagging is best effort
            logger.warning(f"[OnlyYou] sticker AI tagging failed: {exc}")
            return {"ok": False, "message": f"AI 识图失败: {exc}"}
        if not isinstance(data, dict):
            return {"ok": False, "message": "视觉模型未返回可解析的 JSON 标记"}

        emotion = _clean_text(data.get("emotion"), MAX_EMOTION_CHARS)
        meaning = _clean_text(data.get("meaning"), MAX_MEANING_CHARS)
        tags = normalize_tags(data.get("tags"))
        if not emotion and not meaning and not tags:
            return {"ok": False, "message": "视觉模型没有识别出有效标记"}

        applied = False
        updated_row: Optional[dict[str, Any]] = None
        if apply and row is not None:
            body: dict[str, Any] = {}
            if overwrite or not str(row.get("emotion") or "").strip() or row.get(
                "emotion"
            ) == _EMPTY_EMOTION:
                if emotion:
                    body["emotion"] = emotion
            if overwrite or not str(row.get("meaning") or "").strip():
                if meaning:
                    body["meaning"] = meaning
            if overwrite or not row.get("tags"):
                if tags:
                    body["tags"] = tags
            if body:
                updated_row = await self.update_sticker(soul_id, row["id"], **body)
                applied = updated_row is not None

        return {
            "ok": True,
            "emotion": emotion,
            "meaning": meaning,
            "tags": tags,
            "applied": applied,
            "sticker": self.public_row(updated_row) if updated_row else None,
            "message": "已写入表情包标注" if applied else "已生成建议标注",
        }

    @staticmethod
    def _vision_data_url(mime: str, raw: bytes) -> str:
        """Vision-friendly Data URL; animated GIF / WebP is reduced to its first frame."""
        needs_frame = mime in ("image/gif", "image/webp")
        if needs_frame:
            try:
                from PIL import Image as PILImage  # type: ignore

                with PILImage.open(io.BytesIO(raw)) as image:
                    frames = int(getattr(image, "n_frames", 1) or 1)
                    if frames > 1 or mime == "image/gif":
                        image.seek(0)
                        frame = image.convert("RGBA")
                        frame.thumbnail((512, 512))
                        buffer = io.BytesIO()
                        frame.save(buffer, format="PNG")
                        return _data_url("image/png", buffer.getvalue())
            except Exception as exc:  # noqa: BLE001 - fall back to the raw bytes
                logger.debug(f"[OnlyYou] sticker first-frame extraction failed: {exc}")
        return _data_url(mime, raw)

    # ==================================================================
    # 测试发送
    # ==================================================================
    async def test_send(
        self, platform_bridge: Any, soul_id: Any, sticker_id: Any, umo: str
    ) -> dict[str, Any]:
        """Send one sticker to ``umo`` for platform connectivity verification."""
        if not self.builtin_send_enabled:
            return {
                "ok": False,
                "message": "内置表情包发送已废弃并关闭；请在「设置 → 表情包（已废弃）」打开总开关，或改用「表情包管理器」",
            }
        row = await self.get_sticker(soul_id, sticker_id)
        if row is None:
            return {"ok": False, "message": "未找到该表情包"}
        target = str(umo or "").strip()
        if not target:
            return {"ok": False, "message": "缺少测试发送目标 UMO"}
        path = self.absolute_path(row)
        if not path or not os.path.isfile(path):
            return {"ok": False, "message": "表情包原图已丢失"}
        sender = getattr(platform_bridge, "send_image_message", None)
        if not callable(sender):
            return {"ok": False, "message": "平台发送桥未初始化"}
        try:
            sent = sender(target, path, from_file=True)
            if hasattr(sent, "__await__"):
                sent = await sent
        except TypeError:
            sent = sender(target, path)
            if hasattr(sent, "__await__"):
                sent = await sent
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": f"发送失败: {exc}"}
        if not sent:
            return {"ok": False, "message": "平台拒绝了图片消息（可能不支持本地图片发送）"}
        return {"ok": True, "message": "测试表情包已发送"}


__all__ = [
    "EMBEDDING_MATCH_THRESHOLD",
    "MAX_EMOTION_CHARS",
    "MIME_EXTENSIONS",
    "STICKER_TAG_PATTERN",
    "StickerManager",
    "StickerValidationError",
    "decode_image_data_url",
    "detect_image_mime",
    "normalize_tags",
    "render_readable_trace",
    "safe_soul_dirname",
    "strip_sticker_tags",
]
