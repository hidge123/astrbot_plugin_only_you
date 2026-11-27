"""Chat-side video link / mini-App card resolver (`surfing/link_resolver.py`).

自动从用户消息文本以及 OneBot 卡片 / 小程序 payload 中识别 B 站 / 抖音视频：

- **B 站**：``bilibili.com/video/(BV…|av…)``、``b23.tv/…`` 短链、独立 ``BV…`` 番号、
  小程序卡片中的 ``qqdocurl`` / ``jumpUrl``；
- **抖音**：``v.douyin.com/…`` 短链、``douyin.com/video/…``、
  ``iesdouyin.com/share/video/…``。

为控制回复延迟，一条消息最多返回 **第 1 个** 视频目标。
"""

import re
from typing import Any, Iterable, Optional

#: ``(platform, compiled pattern, match_group)``.
#: URL 模式取整个 match（``0``）；裸番号模式取第 1 个捕获组（``1``）。
_VIDEO_PATTERNS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    (
        "bilibili",
        re.compile(
            r"https?://(?:www\.|m\.)?bilibili\.com/video/(BV[0-9A-Za-z]{10}|av\d+)",
            re.IGNORECASE,
        ),
        0,
    ),
    (
        "bilibili",
        re.compile(
            r"(?:www\.|m\.)?bilibili\.com/video/(BV[0-9A-Za-z]{10}|av\d+)",
            re.IGNORECASE,
        ),
        0,
    ),
    ("bilibili", re.compile(r"https?://b23\.tv/[0-9A-Za-z]+", re.IGNORECASE), 0),
    ("bilibili", re.compile(r"b23\.tv/[0-9A-Za-z]+", re.IGNORECASE), 0),
    (
        "bilibili",
        re.compile(r"(?<![0-9A-Za-z])(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])"),
        1,
    ),
    (
        "bilibili",
        re.compile(r"(?<![0-9A-Za-z])(av\d{5,})(?![0-9A-Za-z])", re.IGNORECASE),
        1,
    ),
    (
        "douyin",
        re.compile(r"https?://v\.douyin\.com/[0-9A-Za-z_-]+/?", re.IGNORECASE),
        0,
    ),
    ("douyin", re.compile(r"v\.douyin\.com/[0-9A-Za-z_-]+/?", re.IGNORECASE), 0),
    (
        "douyin",
        re.compile(r"https?://(?:www\.)?douyin\.com/video/(\d{6,})", re.IGNORECASE),
        0,
    ),
    (
        "douyin",
        re.compile(r"(?:www\.)?douyin\.com/video/(\d{6,})", re.IGNORECASE),
        0,
    ),
    (
        "douyin",
        re.compile(
            r"https?://(?:www\.)?iesdouyin\.com/share/video/(\d{6,})", re.IGNORECASE
        ),
        0,
    ),
    (
        "douyin",
        re.compile(
            r"(?:www\.)?iesdouyin\.com/share/video/(\d{6,})", re.IGNORECASE
        ),
        0,
    ),
    (
        "douyin",
        re.compile(r"https?://(?:www\.)?douyin\.com/note/(\d{6,})", re.IGNORECASE),
        0,
    ),
    (
        "douyin",
        re.compile(r"(?:www\.)?douyin\.com/note/(\d{6,})", re.IGNORECASE),
        0,
    ),
)

_TRAILING_PUNCT = "，。,.!！?？)）】]】>'\""

#: Scheme-less link hosts that should be normalized to ``https://`` before fetching.
_LINK_HOSTS = (
    "bilibili.com",
    "www.bilibili.com",
    "m.bilibili.com",
    "b23.tv",
    "douyin.com",
    "www.douyin.com",
    "v.douyin.com",
    "iesdouyin.com",
    "www.iesdouyin.com",
)

#: Attributes worth traversing on duck-typed AstrBot events / OneBot payloads.
_EVENT_ATTRS = (
    "data",
    "url",
    "qqdocurl",
    "jumpUrl",
    "jump_url",
    "json_payload",
    "content",
    "text",
    "message",
    "message_str",
    "raw_message",
    "chain",
    "message_obj",
)


def _collect_strings(
    node: Any,
    out: list[str],
    depth: int = 0,
    seen: Optional[set[int]] = None,
) -> None:
    """Collect bounded string leaves from arbitrary events / payloads."""
    if node is None or depth > 6 or len(out) >= 400:
        return
    if seen is None:
        seen = set()
    if isinstance(node, str):
        if node.strip():
            out.append(node)
        return
    if isinstance(node, (bytes, bytearray)):
        try:
            out.append(node.decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001
            pass
        return
    if isinstance(node, (int, float, bool)):
        return
    node_id = id(node)
    if node_id in seen:
        return
    seen.add(node_id)
    if isinstance(node, dict):
        for value in node.values():
            _collect_strings(value, out, depth + 1, seen)
        return
    if isinstance(node, (list, tuple, set, frozenset)):
        for value in node:
            _collect_strings(value, out, depth + 1, seen)
        return
    for attr in _EVENT_ATTRS:
        try:
            if not hasattr(node, attr):
                continue
            _collect_strings(getattr(node, attr), out, depth + 1, seen)
        except Exception:  # noqa: BLE001 - duck-typed objects may raise
            continue


def _candidate_chunks(text: Any, raw_event: Any = None) -> list[str]:
    chunks: list[str] = []
    if isinstance(text, str) and text.strip():
        chunks.append(text)
    elif text is not None:
        _collect_strings(text, chunks)
    if raw_event is not None:
        _collect_strings(raw_event, chunks)
    return chunks


def extract_video_targets(
    text: str, raw_event: Any = None
) -> list[tuple[str, str]]:
    """Return **at most one** ``(platform, id_or_url)`` parsed from a chat message.

    ``platform`` is ``"bilibili"`` or ``"douyin"``; ``target`` is a share URL when one
    was matched, otherwise a bare video id (``BV…`` / ``av…`` / aweme id).
    """
    matches: list[tuple[int, str, str]] = []
    for chunk in _candidate_chunks(text, raw_event):
        for platform, pattern, group_index in _VIDEO_PATTERNS:
            for match in pattern.finditer(chunk):
                target = match.group(group_index)
                target = target.rstrip(_TRAILING_PUNCT).strip()
                if not target:
                    continue
                lowered = target.lower()
                if not lowered.startswith("http") and lowered.startswith(_LINK_HOSTS):
                    target = "https://" + target
                matches.append((match.start(), platform, target))
    if not matches:
        return []
    matches.sort(key=lambda item: item[0])
    result: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for _index, platform, target in matches:
        video_id = extract_video_id(platform, target)
        key = (platform, video_id or target)
        if key in seen:
            continue
        seen.add(key)
        result.append((platform, target))
        break  # 单条消息最多解析第 1 个视频链接
    return result


def extract_video_id(platform: str, target: Any) -> str:
    """Cheaply normalize a target to its stable video id (``""`` when unknown)."""
    text = str(target or "").strip()
    if not text:
        return ""
    platform = str(platform or "").strip().lower()
    if platform == "bilibili":
        match = re.search(r"(BV[0-9A-Za-z]{10})", text)
        if match:
            return match.group(1)
        match = re.search(r"av(\d+)", text, re.IGNORECASE)
        if match:
            return "av" + match.group(1)
        return ""
    if platform == "douyin":
        match = re.search(r"(?:video|note|share/video|modal_id=|aweme_id=|detail)/(\d{6,})", text)
        if match:
            return match.group(1)
        if text.isdigit() and len(text) >= 6:
            return text
        return ""
    return ""


def contains_video_link(text: str, raw_event: Any = None) -> bool:
    """Whether a chat message carries at least one B 站 / 抖音 video link."""
    return bool(extract_video_targets(text, raw_event))
