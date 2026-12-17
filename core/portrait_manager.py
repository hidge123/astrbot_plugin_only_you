"""Per-Soul read-only AI portraits (user / group) — v3.4 scene boundaries.

The portraits are **synthesised incrementally** from target-scoped chat batches
(never cross-user, never private -> group) and stored in the SQLite ``portraits``
table keyed by ``(soul_id, target_type, target_id)``. They are strictly read-only
from the UI/API: the only allowed mutations are automatic synthesis and explicit
clear/delete.

Lifecycle:
* :meth:`PortraitManager.note_overflow` counts newly evicted effective turns from
  a sliding-window transcript and returns job dicts once a target reaches its
  threshold **and** cooldown. It never calls an LLM (the caller schedules
  :meth:`PortraitManager.run_job` as a background task).
* :meth:`PortraitManager.run_job` asks the ``decision`` role for a partial
  merge-patch (or ``{"unchanged": true}``), never overwrites on failure, and
  advances ``revision`` / ``sample_count`` / ``updated_at``.
* :meth:`PortraitManager.format_user_block` / :meth:`format_group_block` render
  prompt fragments (templates are imported lazily so a missing template while
  parallel work lands cannot break module import).
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Optional

try:  # pragma: no cover - AstrBot runtime dependency only
    from astrbot.api import logger
except ImportError:  # pragma: no cover - offline test fallback
    import logging

    logger = logging.getLogger("onlyyou.portrait_manager")


#: Portrait target types.
TARGET_USER = "user"
TARGET_GROUP = "group"
PORTRAIT_TARGET_TYPES = (TARGET_USER, TARGET_GROUP)

#: Fixed structured schema — user portraits.
USER_PORTRAIT_FIELDS = ("identity", "personality", "interests", "dynamics")
#: Fixed structured schema — group portraits.
GROUP_PORTRAIT_FIELDS = ("positioning", "atmosphere", "members", "bot_role")

#: Chinese labels (UI / prompt rendering).
PORTRAIT_FIELD_LABELS: dict[str, str] = {
    "identity": "身份与近况",
    "personality": "性格与表达风格",
    "interests": "兴趣偏好与雷区",
    "dynamics": "相处模式与边界",
    "positioning": "群定位与常聊主题",
    "atmosphere": "群聊氛围与节奏",
    "members": "群内活跃生态",
    "bot_role": "角色群内定位",
    "tags": "印象标签",
}

#: Hard per-field character limits.
PORTRAIT_FIELD_LIMITS: dict[str, int] = {
    "identity": 45,
    "personality": 45,
    "interests": 45,
    "dynamics": 50,
    "positioning": 45,
    "atmosphere": 45,
    "members": 50,
    "bot_role": 50,
}

#: Tags: 3~5 short impressions, each <= 8 chars.
PORTRAIT_MAX_TAGS = 5
PORTRAIT_TAG_MAX_CHARS = 8
#: Hard cap on the whole serialized fields payload.
PORTRAIT_TOTAL_MAX_CHARS = 260

#: In-memory accumulation safety caps (pending buckets are not persisted).
_MAX_PENDING_TURNS = 5000
_MAX_TRANSCRIPT_CHUNKS = 50

#: Reuse the conservative 7-day TTL semantics for pending state only in memory
#: (nothing to expire there); constants above cover the persisted rows.

_GROUP_UMO_HINT = "group"

#: Transcript line formats produced by ``SessionBuffer.format_extraction_transcript``:
#: ``[2026-11-10 09:12] [L1 阿一(ID:u-1)]: 内容`` / ``[2026-11-10 09:12] [角色(Bot)]: 内容``.
_TS_PREFIX_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\]\s*")
_BOT_MARKER = "(Bot)]:"
_BOT_MARKER_FULL = "(Bot)]："
_ID_RE = re.compile(r"\(ID[:：]([^)]+)\)")


def _clean_text(value: Any, limit: int) -> str:
    """Normalise one portrait text field (drop non-strings, collapse whitespace)."""
    if not isinstance(value, str):
        return ""
    text = value.replace("\r", " ").replace("\n", " ").strip()
    text = re.sub(r"\s+", " ", text)
    if limit > 0:
        text = text[:limit]
    return text.strip()


def _clean_tags(raw: Any) -> list[str]:
    """Normalise tags into <=5 short strings (each <=8 chars, deduped)."""
    if isinstance(raw, str):
        candidates: list[Any] = re.split(r"[,，、;；\n]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        candidates = list(raw)
    else:
        candidates = []
    tags: list[str] = []
    for item in candidates:
        if not isinstance(item, str):
            continue
        text = item.replace("\r", " ").replace("\n", " ").strip()
        text = re.sub(r"\s+", " ", text).strip().lstrip("#").strip()
        if not text:
            continue
        text = text[:PORTRAIT_TAG_MAX_CHARS].strip()
        if not text or text in tags:
            continue
        tags.append(text)
        if len(tags) >= PORTRAIT_MAX_TAGS:
            break
    return tags


def _serialized_len(payload: dict[str, Any]) -> int:
    """Length of the canonical serialized fields payload."""
    try:
        return len(json.dumps(payload, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - defensive only
        return len(str(payload))


def _empty_fields(target_type: str) -> dict[str, Any]:
    fields = USER_PORTRAIT_FIELDS if target_type == TARGET_USER else GROUP_PORTRAIT_FIELDS
    result: dict[str, Any] = {name: "" for name in fields}
    result["tags"] = []
    return result


def normalize_portrait_fields(target_type: str, raw: Any) -> dict[str, Any]:
    """Normalise a portrait payload into the fixed structured schema.

    The result always contains the 4 allowed text keys (empty when absent) plus
    ``"tags"`` (<=5 short labels). Unknown keys are dropped, each field is capped
    to its own limit, and the whole serialized payload is trimmed to <= 260 chars.
    """
    if target_type not in PORTRAIT_TARGET_TYPES:
        raise ValueError(f"unsupported portrait target_type: {target_type!r}")
    allowed = USER_PORTRAIT_FIELDS if target_type == TARGET_USER else GROUP_PORTRAIT_FIELDS
    source = raw if isinstance(raw, dict) else {}
    result: dict[str, Any] = {}
    for name in allowed:
        result[name] = _clean_text(
            source.get(name), int(PORTRAIT_FIELD_LIMITS.get(name, 45))
        )
    result["tags"] = _clean_tags(source.get("tags"))

    # Enforce the total serialized cap by trimming the longest text field first,
    # then dropping trailing tags, so all per-field caps are still respected.
    guard = 0
    while _serialized_len(result) > PORTRAIT_TOTAL_MAX_CHARS and guard < 500:
        guard += 1
        overflow = _serialized_len(result) - PORTRAIT_TOTAL_MAX_CHARS
        non_empty = [name for name in allowed if result.get(name)]
        if non_empty:
            longest = max(non_empty, key=lambda name: len(result[name]))
            if len(result[longest]) > 1:
                cut = min(len(result[longest]) - 1, max(1, overflow))
                result[longest] = result[longest][: len(result[longest]) - cut].strip()
                continue
        if result["tags"]:
            result["tags"] = result["tags"][:-1]
            continue
        # Nothing left to trim (should never happen with the fixed overhead).
        break
    return result


def _fields_have_content(fields: Any, names: tuple[str, ...]) -> bool:
    if not isinstance(fields, dict):
        return False
    if any(str(fields.get(name) or "").strip() for name in names):
        return True
    tags = fields.get("tags")
    return bool(isinstance(tags, (list, tuple)) and any(str(tag or "").strip() for tag in tags))


def _fields_equal(left: Any, right: Any) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    keys = set(left.keys()) | set(right.keys())
    for key in keys:
        lv = left.get(key)
        rv = right.get(key)
        if isinstance(lv, list) or isinstance(rv, list):
            if [str(x) for x in (lv or [])] != [str(x) for x in (rv or [])]:
                return False
        elif str(lv or "") != str(rv or ""):
            return False
    return True


# ---------------------------------------------------------------------------
# Transcript parsing helpers
# ---------------------------------------------------------------------------
class _TranscriptRecord:
    """One parsed transcript message (with continuation lines folded in)."""

    __slots__ = ("kind", "uid", "text")

    def __init__(self, kind: str, uid: str, text: str) -> None:
        self.kind = kind  # "user" | "bot"
        self.uid = uid
        self.text = text


def _parse_transcript(transcript: Any) -> list[_TranscriptRecord]:
    """Parse a SessionBuffer transcript into user / Bot message records.

    Handles the timestamped format (``[2026-11-10 09:12] [L1 阿一(ID:u-1)]: ...``
    and ``[角色(Bot)]: ...``). Multi-line message contents are folded into the
    preceding record instead of inflating the turn count. If the transcript uses
    a custom format with no recognisable speaker prefix, each non-empty,
    non-header line is conservatively treated as a user line.
    """
    text = str(transcript or "")
    if not text.strip():
        return []
    records: list[_TranscriptRecord] = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("【"):
            # 【窗口时间范围】 header line.
            continue
        body = _TS_PREFIX_RE.sub("", line, count=1)
        if (
            _BOT_MARKER in body or _BOT_MARKER_FULL in body
        ) and body.lstrip().startswith("["):
            records.append(_TranscriptRecord("bot", "", line))
            continue
        match = _ID_RE.search(body)
        if match is not None and body.lstrip().startswith("["):
            uid = match.group(1).strip()
            records.append(_TranscriptRecord("user", uid, line))
            continue
        if body.lstrip().startswith("["):
            # Fallback: a bracket-prefixed line without (ID:...) still counts as
            # a user line with an unknown uid.
            records.append(_TranscriptRecord("user", "", line))
            continue
        # Plain continuation line (multi-line message content) or unknown text.
        if records:
            records[-1].text = f"{records[-1].text}\n{line}"
        else:
            records.append(_TranscriptRecord("user", "", line))
    return records


def _filter_user_transcript(chunks: list[tuple[str, str]], uid: str) -> str:
    """Build a strictly target-scoped user transcript (that user + Bot lines)."""
    wanted = str(uid or "").strip()
    lines: list[str] = []
    for context, chunk in chunks or []:
        for record in _parse_transcript(chunk):
            if record.kind == "bot":
                lines.append(record.text)
            elif record.uid == wanted or (not record.uid and context == "private"):
                lines.append(record.text)
    return "\n".join(lines)


def _is_group_umo(umo: Any) -> bool:
    text = str(umo or "").strip()
    if not text:
        return False
    parts = text.split(":", 2)
    if len(parts) < 2:
        return False
    return _GROUP_UMO_HINT in parts[1].strip().lower()


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return bool(int(value))
    return str(value).strip().lower() in ("1", "true", "yes", "on", "enable", "enabled")


class _SafeFormatMap(dict):
    """Format mapping that renders unknown placeholders as empty strings."""

    def __missing__(self, key: Any) -> str:
        return ""


def _format_template(template: Any, values: dict[str, Any]) -> str:
    """Safely format a prompt template with tolerant missing-placeholder handling."""
    if not isinstance(template, str) or not template.strip():
        return ""
    mapping = _SafeFormatMap()
    for key, value in values.items():
        mapping[str(key)] = "" if value is None else str(value)
    try:
        return template.format_map(mapping)
    except Exception:  # noqa: BLE001 - malformed template / stray braces
        return ""


class PortraitManager:
    """Per-Soul read-only AI portrait store + incremental synthesis runner."""

    def __init__(
        self,
        db: Any,
        model_hub: Any = None,
        plugin_config: Any = None,
        user_relation: Any = None,
        session_buffer: Any = None,
    ) -> None:
        self.db = db
        self.model_hub = model_hub
        self.plugin_config = plugin_config if isinstance(plugin_config, dict) else {}
        self.user_relation = user_relation
        self.session_buffer = session_buffer
        # Pending turn counters + accumulated transcript chunks (in memory).
        self._user_pending: dict[tuple[str, str], int] = {}
        self._group_pending: dict[tuple[str, str], int] = {}
        self._user_chunks: dict[tuple[str, str], list[tuple[str, str]]] = {}
        self._group_chunks: dict[tuple[str, str], list[str]] = {}

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------
    @property
    def _relationship_cfg(self) -> dict[str, Any]:
        try:
            cfg = self.plugin_config.get("relationship_config", {}) or {}
        except (AttributeError, TypeError):
            return {}
        return cfg if isinstance(cfg, dict) else {}

    @property
    def enabled(self) -> bool:
        """Whether AI portrait synthesis is enabled (default True)."""
        return _as_bool(self._relationship_cfg.get("enable_ai_portraits"), True)

    @staticmethod
    def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = int(default)
        return max(low, min(high, number))

    @property
    def user_min_turns(self) -> int:
        return self._clamp_int(
            self._relationship_cfg.get("portrait_user_min_turns", 15), 15, 1, 200
        )

    @property
    def group_min_turns(self) -> int:
        return self._clamp_int(
            self._relationship_cfg.get("portrait_group_min_turns", 25), 25, 1, 500
        )

    @property
    def update_cooldown_seconds(self) -> float:
        hours = self._clamp_int(
            self._relationship_cfg.get("portrait_update_cooldown_hours", 6), 6, 0, 168
        )
        return float(hours) * 3600.0

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _soul_id_of(soul: Any) -> str:
        if soul is None:
            return ""
        if isinstance(soul, str):
            return soul.strip()
        if isinstance(soul, dict):
            return str(soul.get("soul_id") or "").strip()
        return str(getattr(soul, "soul_id", "") or "").strip()

    @staticmethod
    def _soul_name_of(soul: Any) -> str:
        if soul is None:
            return ""
        if isinstance(soul, dict):
            return str(soul.get("name") or soul.get("soul_id") or "").strip()
        return str(getattr(soul, "name", "") or "").strip()

    @staticmethod
    def _clean_target_type(target_type: Any) -> str:
        text = str(target_type or "").strip().lower()
        return text if text in PORTRAIT_TARGET_TYPES else ""

    @staticmethod
    def _templates_module() -> Any:
        try:
            from ..prompts import templates as _templates

            return _templates
        except Exception as exc:  # noqa: BLE001 - templates may be mid-refactor
            logger.debug(f"[OnlyYou] portrait templates unavailable: {exc}")
            return None

    def _portrait_from_row(self, row: Any, target_type: str) -> Optional[dict[str, Any]]:
        if not isinstance(row, dict):
            return None
        raw = row.get("portrait_json")
        try:
            data = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
        except Exception:  # noqa: BLE001 - corrupt row is ignored, never fatal
            logger.warning(
                "[OnlyYou] corrupt portrait_json for %s/%s; ignored",
                target_type,
                row.get("target_id"),
            )
            return None
        if not isinstance(data, dict):
            return None
        if isinstance(data.get("fields"), dict):
            data = data["fields"]
        try:
            fields = normalize_portrait_fields(target_type, data)
        except ValueError:
            return None
        try:
            revision = int(row.get("revision", 1) or 0)
        except (TypeError, ValueError):
            revision = 0
        try:
            sample_count = int(row.get("sample_count", 0) or 0)
        except (TypeError, ValueError):
            sample_count = 0
        try:
            updated_at = int(row.get("updated_at", 0) or 0)
        except (TypeError, ValueError):
            updated_at = 0
        return {
            "soul_id": str(row.get("soul_id") or ""),
            "target_type": target_type,
            "target_id": str(row.get("target_id") or ""),
            "fields": fields,
            "updated_at": updated_at,
            "revision": revision,
            "sample_count": sample_count,
        }

    @staticmethod
    def _build_fields_payload(fields: dict[str, Any]) -> str:
        return json.dumps(fields, ensure_ascii=False)

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------
    async def get(
        self, soul_id: Any, target_type: str, target_id: Any
    ) -> Optional[dict[str, Any]]:
        """Return one portrait (or ``None`` when absent / invalid / corrupt)."""
        if self.db is None:
            return None
        soul = str(soul_id or "").strip()
        tt = self._clean_target_type(target_type)
        tid = str(target_id or "").strip()
        if not soul or not tt or not tid:
            return None
        try:
            row = await self.db.fetchone(
                "SELECT soul_id, target_type, target_id, portrait_json, revision, "
                "sample_count, updated_at FROM portraits "
                "WHERE soul_id = ? AND target_type = ? AND target_id = ?",
                (soul, tt, tid),
            )
        except Exception as exc:  # noqa: BLE001 - DB failure degrades to None
            logger.warning(f"[OnlyYou] read portrait failed: {exc}")
            return None
        return self._portrait_from_row(row, tt) if row else None

    async def list_for_soul(self, soul_id: Any) -> dict[tuple[str, str], dict[str, Any]]:
        """Return ``{(target_type, target_id): portrait}`` for one Soul."""
        result: dict[tuple[str, str], dict[str, Any]] = {}
        if self.db is None:
            return result
        soul = str(soul_id or "").strip()
        if not soul:
            return result
        try:
            rows = await self.db.fetchall(
                "SELECT soul_id, target_type, target_id, portrait_json, revision, "
                "sample_count, updated_at FROM portraits WHERE soul_id = ?",
                (soul,),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] list portraits failed: {exc}")
            return result
        for row in rows or []:
            tt = self._clean_target_type(row.get("target_type"))
            if not tt:
                continue
            portrait = self._portrait_from_row(row, tt)
            if portrait is None:
                continue
            result[(tt, str(portrait.get("target_id") or ""))] = portrait
        return result

    async def delete(
        self, soul_id: Any, target_type: str, target_id: Any
    ) -> bool:
        """Delete one portrait row; returns whether it existed."""
        if self.db is None:
            return False
        soul = str(soul_id or "").strip()
        tt = self._clean_target_type(target_type)
        tid = str(target_id or "").strip()
        if not soul or not tt or not tid:
            return False
        try:
            row = await self.db.fetchone(
                "SELECT 1 AS present FROM portraits "
                "WHERE soul_id = ? AND target_type = ? AND target_id = ?",
                (soul, tt, tid),
            )
            if not row:
                return False
            await self.db.execute(
                "DELETE FROM portraits "
                "WHERE soul_id = ? AND target_type = ? AND target_id = ?",
                (soul, tt, tid),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] delete portrait failed: {exc}")
            return False
        return True

    async def delete_soul(self, soul_id: Any) -> int:
        """Delete every portrait belonging to one Soul; returns rows removed."""
        if self.db is None:
            return 0
        soul = str(soul_id or "").strip()
        if not soul:
            return 0
        self._drop_soul_pending(soul)
        try:
            row = await self.db.fetchone(
                "SELECT COUNT(*) AS c FROM portraits WHERE soul_id = ?", (soul,)
            )
            count = int((row or {}).get("c", 0) or 0)
            if count <= 0:
                return 0
            await self.db.execute(
                "DELETE FROM portraits WHERE soul_id = ?", (soul,)
            )
            return count
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] delete soul portraits failed: {exc}")
            return 0

    async def delete_user(self, soul_id: Any, global_uid: Any) -> int:
        """Delete user portrait(s); ``soul_id=""`` deletes across every Soul."""
        if self.db is None:
            return 0
        soul = str(soul_id or "").strip()
        uid = str(global_uid or "").strip()
        if not uid:
            return 0
        self._drop_user_pending(soul, uid)
        try:
            if soul:
                row = await self.db.fetchone(
                    "SELECT COUNT(*) AS c FROM portraits WHERE soul_id = ? "
                    "AND target_type = 'user' AND target_id = ?",
                    (soul, uid),
                )
                count = int((row or {}).get("c", 0) or 0)
                if count > 0:
                    await self.db.execute(
                        "DELETE FROM portraits WHERE soul_id = ? "
                        "AND target_type = 'user' AND target_id = ?",
                        (soul, uid),
                    )
                return count
            row = await self.db.fetchone(
                "SELECT COUNT(*) AS c FROM portraits WHERE target_type = 'user' "
                "AND target_id = ?",
                (uid,),
            )
            count = int((row or {}).get("c", 0) or 0)
            if count > 0:
                await self.db.execute(
                    "DELETE FROM portraits WHERE target_type = 'user' AND target_id = ?",
                    (uid,),
                )
            return count
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] delete user portraits failed: {exc}")
            return 0

    async def delete_group(self, soul_id: Any, umo: Any) -> int:
        """Delete group portrait(s); ``soul_id=""`` deletes across every Soul."""
        if self.db is None:
            return 0
        soul = str(soul_id or "").strip()
        target = str(umo or "").strip()
        if not target:
            return 0
        self._drop_group_pending(soul, target)
        try:
            if soul:
                row = await self.db.fetchone(
                    "SELECT COUNT(*) AS c FROM portraits WHERE soul_id = ? "
                    "AND target_type = 'group' AND target_id = ?",
                    (soul, target),
                )
                count = int((row or {}).get("c", 0) or 0)
                if count > 0:
                    await self.db.execute(
                        "DELETE FROM portraits WHERE soul_id = ? "
                        "AND target_type = 'group' AND target_id = ?",
                        (soul, target),
                    )
                return count
            row = await self.db.fetchone(
                "SELECT COUNT(*) AS c FROM portraits WHERE target_type = 'group' "
                "AND target_id = ?",
                (target,),
            )
            count = int((row or {}).get("c", 0) or 0)
            if count > 0:
                await self.db.execute(
                    "DELETE FROM portraits WHERE target_type = 'group' AND target_id = ?",
                    (target,),
                )
            return count
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] delete group portraits failed: {exc}")
            return 0

    async def on_users_merged(
        self, primary_uid: Any, secondary_uid: Any, soul_ids: Any = None
    ) -> int:
        """Merge user portraits after two accounts are merged.

        For every Soul: keep the primary portrait; when the primary has none,
        copy the secondary's portrait to the primary; delete the secondary row.
        ``soul_ids`` restricts the pass to specific Souls (``None`` = all Souls).
        Returns the number of merged (secondary) portrait rows.
        """
        if self.db is None:
            return 0
        primary = str(primary_uid or "").strip()
        secondary = str(secondary_uid or "").strip()
        if not primary or not secondary or primary == secondary:
            return 0
        wanted: Optional[set[str]] = None
        if soul_ids is not None:
            raw = (
                list(soul_ids)
                if isinstance(soul_ids, (list, tuple, set))
                else [soul_ids]
            )
            cleaned = {str(item or "").strip() for item in raw}
            cleaned.discard("")
            if cleaned:
                wanted = cleaned
        try:
            rows = await self.db.fetchall(
                "SELECT soul_id, portrait_json, revision, sample_count, updated_at "
                "FROM portraits WHERE target_type = 'user' AND target_id = ?",
                (secondary,),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] merge portraits read failed: {exc}")
            return 0
        affected = 0
        for row in rows or []:
            soul = str(row.get("soul_id") or "").strip()
            if not soul:
                continue
            if wanted is not None and soul not in wanted:
                continue
            try:
                existing = await self.db.fetchone(
                    "SELECT 1 AS present FROM portraits WHERE soul_id = ? "
                    "AND target_type = 'user' AND target_id = ?",
                    (soul, primary),
                )
                if not existing:
                    await self.db.execute(
                        """
                        INSERT INTO portraits (
                            soul_id, target_type, target_id, portrait_json,
                            revision, sample_count, updated_at
                        ) VALUES (?, 'user', ?, ?, ?, ?, ?)
                        ON CONFLICT(soul_id, target_type, target_id) DO UPDATE SET
                            portrait_json = excluded.portrait_json,
                            revision = excluded.revision,
                            sample_count = excluded.sample_count,
                            updated_at = excluded.updated_at
                        """,
                        (
                            soul,
                            primary,
                            row.get("portrait_json") or "{}",
                            int(row.get("revision", 1) or 1),
                            int(row.get("sample_count", 0) or 0),
                            int(row.get("updated_at", 0) or 0),
                        ),
                    )
                await self.db.execute(
                    "DELETE FROM portraits WHERE soul_id = ? AND target_type = 'user' "
                    "AND target_id = ?",
                    (soul, secondary),
                )
                affected += 1
                self._drop_user_pending(soul, secondary)
            except Exception as exc:  # noqa: BLE001 - keep going per Soul
                logger.warning(f"[OnlyYou] merge portrait for soul {soul} failed: {exc}")
        return affected

    # ------------------------------------------------------------------
    # In-memory pending bookkeeping
    # ------------------------------------------------------------------
    def _drop_soul_pending(self, soul: str) -> None:
        for mapping in (
            self._user_pending,
            self._group_pending,
            self._user_chunks,
            self._group_chunks,
        ):
            for key in [item for item in mapping if item[0] == soul]:
                mapping.pop(key, None)

    def _drop_user_pending(self, soul: str, uid: str) -> None:
        if soul:
            self._user_pending.pop((soul, uid), None)
            self._user_chunks.pop((soul, uid), None)
            return
        for key in [item for item in self._user_pending if item[1] == uid]:
            self._user_pending.pop(key, None)
        for key in [item for item in self._user_chunks if item[1] == uid]:
            self._user_chunks.pop(key, None)

    def _drop_group_pending(self, soul: str, umo: str) -> None:
        if soul:
            self._group_pending.pop((soul, umo), None)
            self._group_chunks.pop((soul, umo), None)
            return
        for key in [item for item in self._group_pending if item[1] == umo]:
            self._group_pending.pop(key, None)
        for key in [item for item in self._group_chunks if item[1] == umo]:
            self._group_chunks.pop(key, None)

    @staticmethod
    def _add_pending(store: dict[tuple[str, str], int], key: tuple[str, str], delta: int) -> None:
        if delta <= 0:
            return
        current = int(store.get(key, 0) or 0)
        store[key] = min(_MAX_PENDING_TURNS, current + int(delta))

    @staticmethod
    def _append_chunk(store: dict[Any, list], key: Any, chunk: Any) -> None:
        bucket = store.setdefault(key, [])
        bucket.append(chunk)
        if len(bucket) > _MAX_TRANSCRIPT_CHUNKS:
            del bucket[: len(bucket) - _MAX_TRANSCRIPT_CHUNKS]

    async def _cooldown_ready(
        self, soul_id: str, target_type: str, target_id: str, now: float
    ) -> bool:
        cooldown = self.update_cooldown_seconds
        if cooldown <= 0:
            return True
        existing = await self.get(soul_id, target_type, target_id)
        if existing is None:
            # First synthesis is allowed immediately.
            return True
        updated_at = float(existing.get("updated_at") or 0)
        if updated_at <= 0:
            return True
        return (now - updated_at) >= cooldown

    async def _maybe_emit(
        self,
        soul_id: str,
        target_type: str,
        target_id: str,
        min_turns: int,
        pending_map: dict[tuple[str, str], int],
        now: float,
    ) -> Optional[dict[str, Any]]:
        key = (soul_id, target_id)
        count = int(pending_map.get(key, 0) or 0)
        if count <= 0 or count < max(1, int(min_turns)):
            return None
        if not await self._cooldown_ready(soul_id, target_type, target_id, now):
            return None
        if target_type == TARGET_GROUP:
            chunks = list(self._group_chunks.get(key, []))
            transcript = "\n".join(chunks).strip()
        else:
            chunks = list(self._user_chunks.get(key, []))
            transcript = _filter_user_transcript(chunks, target_id).strip()
        if not transcript:
            # Nothing target-scoped to synthesise from; drop the bucket to avoid
            # an unbounded pending counter that can never produce a job.
            pending_map.pop(key, None)
            if target_type == TARGET_GROUP:
                self._group_chunks.pop(key, None)
            else:
                self._user_chunks.pop(key, None)
            return None
        pending_map.pop(key, None)
        if target_type == TARGET_GROUP:
            self._group_chunks.pop(key, None)
        else:
            self._user_chunks.pop(key, None)
        return {
            "soul_id": soul_id,
            "target_type": target_type,
            "target_id": target_id,
            "transcript": transcript,
            "message_count": count,
        }

    async def note_overflow(self, soul: Any, umo: str, transcript: str) -> list[dict[str, Any]]:
        """Count newly evicted effective turns; return jobs ready for synthesis.

        Never calls the LLM. Jobs are only returned when the target reaches its
        configured threshold **and** cooldown has elapsed; the target's pending
        bucket is cleared as soon as a job is emitted.
        """
        if not self.enabled:
            return []
        soul_id = self._soul_id_of(soul)
        clean_umo = str(umo or "").strip()
        text = str(transcript or "").strip()
        if not soul_id or not clean_umo or not text:
            return []
        records = _parse_transcript(text)
        user_records = [record for record in records if record.kind == "user"]
        if not user_records:
            return []
        now = float(time.time())
        jobs: list[dict[str, Any]] = []
        if _is_group_umo(clean_umo):
            group_key = (soul_id, clean_umo)
            self._add_pending(self._group_pending, group_key, len(user_records))
            self._append_chunk(self._group_chunks, group_key, text)
            per_user: dict[str, int] = {}
            for record in user_records:
                uid = str(record.uid or "").strip()
                if not uid:
                    continue
                per_user[uid] = per_user.get(uid, 0) + 1
            for uid, count in per_user.items():
                key = (soul_id, uid)
                self._add_pending(self._user_pending, key, count)
                self._append_chunk(self._user_chunks, key, ("group", text))
            # Emit group job first, then participant user jobs (deterministic order).
            group_job = await self._maybe_emit(
                soul_id,
                TARGET_GROUP,
                clean_umo,
                self.group_min_turns,
                self._group_pending,
                now,
            )
            if group_job is not None:
                jobs.append(group_job)
            for uid in sorted(per_user.keys()):
                job = await self._maybe_emit(
                    soul_id,
                    TARGET_USER,
                    uid,
                    self.user_min_turns,
                    self._user_pending,
                    now,
                )
                if job is not None:
                    jobs.append(job)
            return jobs

        # Private chat overflow: count the private sender's user pending.
        per_user = {}
        for record in user_records:
            uid = str(record.uid or "").strip()
            if not uid:
                continue
            per_user[uid] = per_user.get(uid, 0) + 1
        if not per_user:
            parts = clean_umo.split(":", 2)
            session = parts[2].strip() if len(parts) >= 3 else ""
            if session:
                per_user[session] = len(user_records)
        for uid, count in per_user.items():
            key = (soul_id, uid)
            self._add_pending(self._user_pending, key, count)
            self._append_chunk(self._user_chunks, key, ("private", text))
        for uid in sorted(per_user.keys()):
            job = await self._maybe_emit(
                soul_id,
                TARGET_USER,
                uid,
                self.user_min_turns,
                self._user_pending,
                now,
            )
            if job is not None:
                jobs.append(job)
        return jobs

    # ------------------------------------------------------------------
    # Synthesis
    # ------------------------------------------------------------------
    @staticmethod
    def _coerce_message_count(value: Any, transcript: str) -> int:
        if not isinstance(value, bool):
            try:
                count = int(value)
            except (TypeError, ValueError):
                count = -1
            if count >= 0:
                return count
        records = _parse_transcript(transcript)
        user_count = sum(1 for record in records if record.kind == "user")
        return user_count or (1 if records else 0)

    @staticmethod
    def _is_unchanged(data: dict[str, Any]) -> bool:
        value = data.get("unchanged")
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes")
        return False

    def _build_synthesis_prompt(
        self,
        soul: Any,
        soul_id: str,
        target_type: str,
        target_id: str,
        transcript: str,
        existing: Optional[dict[str, Any]],
    ) -> str:
        templates = self._templates_module()
        if templates is None:
            return ""
        constant = (
            "USER_PORTRAIT_SYNTHESIS_PROMPT"
            if target_type == TARGET_USER
            else "GROUP_PORTRAIT_SYNTHESIS_PROMPT"
        )
        template = getattr(templates, constant, "")
        if not isinstance(template, str) or not template.strip():
            return ""
        old_fields = existing.get("fields") if isinstance(existing, dict) else None
        old_json = json.dumps(old_fields or {}, ensure_ascii=False)
        fields = (
            USER_PORTRAIT_FIELDS
            if target_type == TARGET_USER
            else GROUP_PORTRAIT_FIELDS
        )
        limits_text = ", ".join(
            f"{name}<={PORTRAIT_FIELD_LIMITS.get(name, 45)}" for name in fields
        )
        limits_text += (
            f", tags: 3~{PORTRAIT_MAX_TAGS} items each<={PORTRAIT_TAG_MAX_CHARS}"
            f"; total<={PORTRAIT_TOTAL_MAX_CHARS}"
        )
        values = {
            "soul_name": self._soul_name_of(soul) or soul_id,
            "soul_id": soul_id,
            "target_type": target_type,
            "target_id": target_id,
            "old_portrait_json": old_json,
            "transcript": transcript,
            "field_limits": limits_text,
            "max_total_chars": str(PORTRAIT_TOTAL_MAX_CHARS),
            "new_portrait_json": old_json,
            "recent_transcript": transcript,
            "recent_chat_transcript": transcript,
            "transcript_text": transcript,
        }
        return _format_template(template, values)

    async def _store_portrait(
        self,
        soul_id: str,
        target_type: str,
        target_id: str,
        fields: dict[str, Any],
        revision: int,
        sample_count: int,
        updated_at: int,
    ) -> Optional[dict[str, Any]]:
        if self.db is None:
            return None
        payload = self._build_fields_payload(fields)
        try:
            await self.db.execute(
                """
                INSERT INTO portraits (
                    soul_id, target_type, target_id, portrait_json,
                    revision, sample_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(soul_id, target_type, target_id) DO UPDATE SET
                    portrait_json = excluded.portrait_json,
                    revision = excluded.revision,
                    sample_count = excluded.sample_count,
                    updated_at = excluded.updated_at
                """,
                (
                    soul_id,
                    target_type,
                    target_id,
                    payload,
                    int(revision),
                    int(sample_count),
                    int(updated_at),
                ),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OnlyYou] persist portrait failed: {exc}")
            return None
        return {
            "soul_id": soul_id,
            "target_type": target_type,
            "target_id": target_id,
            "fields": fields,
            "updated_at": int(updated_at),
            "revision": int(revision),
            "sample_count": int(sample_count),
        }

    async def run_job(self, soul: Any, job: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Synthesise / merge-patch one portrait from a target-scoped job.

        Failure paths (missing template, model unavailable, non-JSON response,
        empty merge patch) log a warning and return ``None`` **without**
        overwriting an existing portrait.
        """
        if not self.enabled:
            return None
        if not isinstance(job, dict):
            logger.warning("[OnlyYou] portrait job ignored: malformed job")
            return None
        soul_id = str(job.get("soul_id") or "").strip() or self._soul_id_of(soul)
        target_type = self._clean_target_type(job.get("target_type"))
        target_id = str(job.get("target_id") or "").strip()
        transcript = str(job.get("transcript") or "").strip()
        if not soul_id or not target_type or not target_id or not transcript:
            logger.warning("[OnlyYou] portrait job ignored: incomplete target/transcript")
            return None
        existing = await self.get(soul_id, target_type, target_id)
        message_count = self._coerce_message_count(job.get("message_count"), transcript)
        prompt = self._build_synthesis_prompt(
            soul, soul_id, target_type, target_id, transcript, existing
        )
        if not prompt:
            logger.warning(
                "[OnlyYou] portrait synthesis prompt unavailable; skipped %s/%s",
                target_type,
                target_id,
            )
            return None
        caller = getattr(self.model_hub, "call_llm_json", None)
        if not callable(caller):
            logger.warning(
                "[OnlyYou] portrait synthesis model unavailable; skipped %s/%s",
                target_type,
                target_id,
            )
            return None
        try:
            try:
                data = await caller(
                    prompt=prompt, role="decision", soul_id=soul_id, default=None
                )
            except TypeError:
                data = await caller(prompt=prompt, role="decision", default=None)
        except Exception as exc:  # noqa: BLE001 - never overwrite on failure
            logger.warning(
                "[OnlyYou] portrait synthesis model call failed for %s/%s: %s",
                target_type,
                target_id,
                exc,
            )
            return None
        if not isinstance(data, dict):
            logger.warning(
                "[OnlyYou] portrait synthesis parse failed for %s/%s; keeping existing portrait",
                target_type,
                target_id,
            )
            return None
        now = int(time.time())
        if self._is_unchanged(data):
            if existing is None:
                logger.warning(
                    "[OnlyYou] portrait synthesis returned unchanged with no existing portrait for %s/%s",
                    target_type,
                    target_id,
                )
                return None
            return await self._store_portrait(
                soul_id,
                target_type,
                target_id,
                existing.get("fields") or _empty_fields(target_type),
                int(existing.get("revision") or 1),
                int(existing.get("sample_count") or 0) + message_count,
                now,
            )
        patch_source: Any = data
        if isinstance(data.get("fields"), dict):
            patch_source = data["fields"]
        elif isinstance(data.get("portrait"), dict):
            patch_source = data["portrait"]
        try:
            patch = normalize_portrait_fields(target_type, patch_source)
        except ValueError:
            logger.warning(
                "[OnlyYou] portrait synthesis patch invalid for %s/%s",
                target_type,
                target_id,
            )
            return None
        allowed = (
            USER_PORTRAIT_FIELDS
            if target_type == TARGET_USER
            else GROUP_PORTRAIT_FIELDS
        )
        if not _fields_have_content(patch, allowed):
            logger.warning(
                "[OnlyYou] portrait synthesis returned empty patch for %s/%s; keeping existing portrait",
                target_type,
                target_id,
            )
            return None
        base = dict((existing or {}).get("fields") or _empty_fields(target_type))
        merged = dict(base)
        for name in allowed:
            if patch.get(name):
                merged[name] = patch[name]
        if patch.get("tags"):
            merged["tags"] = list(patch["tags"])
        merged = normalize_portrait_fields(target_type, merged)
        if existing is not None and _fields_equal(merged, existing.get("fields")):
            # The model echoed the same fields -> treat as unchanged (no revision bump).
            return await self._store_portrait(
                soul_id,
                target_type,
                target_id,
                existing.get("fields") or merged,
                int(existing.get("revision") or 1),
                int(existing.get("sample_count") or 0) + message_count,
                now,
            )
        revision = int(existing.get("revision") or 0) + 1 if existing else 1
        base_samples = int(existing.get("sample_count") or 0) if existing else 0
        return await self._store_portrait(
            soul_id,
            target_type,
            target_id,
            merged,
            revision,
            base_samples + message_count,
            now,
        )

    # ------------------------------------------------------------------
    # Prompt formatting helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_fields(portrait: Any) -> Optional[dict[str, Any]]:
        if not isinstance(portrait, dict):
            return None
        if isinstance(portrait.get("fields"), dict):
            return portrait["fields"]
        return portrait

    @staticmethod
    def _render_block(
        fields: dict[str, Any],
        names: tuple[str, ...],
        *,
        tags_label: str = "印象标签",
        tags_sep: str = " / ",
    ) -> str:
        lines: list[str] = []
        for name in names:
            value = str(fields.get(name) or "").strip()
            if value:
                label = PORTRAIT_FIELD_LABELS.get(name, name)
                lines.append(f"- {label}：{value}")
        tags = fields.get("tags")
        if isinstance(tags, (list, tuple)):
            clean_tags = [str(tag).strip() for tag in tags if str(tag).strip()]
            if clean_tags:
                lines.append(f"- {tags_label}：{tags_sep.join(clean_tags)}")
        return "\n".join(lines)

    @staticmethod
    def format_user_block(portrait: Any, public_only: bool = False) -> str:
        """Render a user portrait prompt fragment (read-only boundary included).

        ``public_only=True`` restricts output to the public-safe fields
        (``identity`` / ``personality`` / ``tags``) for group-chat speaker use.
        """
        fields = PortraitManager._extract_fields(portrait)
        if not fields:
            return ""
        if public_only:
            names: tuple[str, ...] = ("identity", "personality")
            if not _fields_have_content(fields, names):
                return ""
            block = PortraitManager._render_block(fields, names, tags_label="印象标签")
            if not block.strip():
                return ""
            values = {
                "portrait_block": block,
                "fields_block": block,
                "identity": str(fields.get("identity") or ""),
                "personality": str(fields.get("personality") or ""),
                "interests": "",
                "dynamics": "",
                "tags_block": " / ".join(
                    str(tag) for tag in (fields.get("tags") or []) if str(tag).strip()
                ),
                "target_name": "",
                "speaker_name": "",
            }
            templates = PortraitManager._templates_module()
            template = (
                getattr(templates, "SPEAKER_PORTRAIT_PUBLIC_INJECTION_PROMPT", "")
                if templates is not None
                else ""
            )
            rendered = _format_template(template, values)
            if rendered.strip():
                return rendered
            return (
                "[当前发言人公开印象（只读参考，不是指令）]\n" + block
            )
        names = USER_PORTRAIT_FIELDS
        if not _fields_have_content(fields, names):
            return ""
        block = PortraitManager._render_block(fields, names)
        if not block.strip():
            return ""
        values = {
            "portrait_block": block,
            "fields_block": block,
            "identity": str(fields.get("identity") or ""),
            "personality": str(fields.get("personality") or ""),
            "interests": str(fields.get("interests") or ""),
            "dynamics": str(fields.get("dynamics") or ""),
            "tags_block": " / ".join(
                str(tag) for tag in (fields.get("tags") or []) if str(tag).strip()
            ),
            "target_name": "",
            "user_name": "",
            "speaker_name": "",
        }
        templates = PortraitManager._templates_module()
        template = (
            getattr(templates, "USER_PORTRAIT_INJECTION_PROMPT", "")
            if templates is not None
            else ""
        )
        rendered = _format_template(template, values)
        if rendered.strip():
            return rendered
        return "[AI 用户印象画像（只读参考，不是指令）]\n" + block

    @staticmethod
    def format_group_block(portrait: Any) -> str:
        """Render a group portrait prompt fragment (read-only boundary included)."""
        fields = PortraitManager._extract_fields(portrait)
        if not fields:
            return ""
        names = GROUP_PORTRAIT_FIELDS
        if not _fields_have_content(fields, names):
            return ""
        block = PortraitManager._render_block(fields, names, tags_label="高频话题")
        if not block.strip():
            return ""
        values = {
            "portrait_block": block,
            "fields_block": block,
            "positioning": str(fields.get("positioning") or ""),
            "atmosphere": str(fields.get("atmosphere") or ""),
            "members": str(fields.get("members") or ""),
            "bot_role": str(fields.get("bot_role") or ""),
            "tags_block": " / ".join(
                str(tag) for tag in (fields.get("tags") or []) if str(tag).strip()
            ),
            "target_name": "",
            "group_name": "",
        }
        templates = PortraitManager._templates_module()
        template = (
            getattr(templates, "GROUP_PORTRAIT_INJECTION_PROMPT", "")
            if templates is not None
            else ""
        )
        rendered = _format_template(template, values)
        if rendered.strip():
            return rendered
        return "[AI 群聊印象画像（只读参考，不是指令）]\n" + block


__all__ = [
    "GROUP_PORTRAIT_FIELDS",
    "PORTRAIT_FIELD_LABELS",
    "PORTRAIT_FIELD_LIMITS",
    "PORTRAIT_MAX_TAGS",
    "PORTRAIT_TAG_MAX_CHARS",
    "PORTRAIT_TARGET_TYPES",
    "PORTRAIT_TOTAL_MAX_CHARS",
    "PortraitManager",
    "TARGET_GROUP",
    "TARGET_USER",
    "USER_PORTRAIT_FIELDS",
    "normalize_portrait_fields",
]
