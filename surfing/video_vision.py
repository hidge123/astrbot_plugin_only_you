"""Multimodal video preprocessor (cover + storyboard sprite & danmaku-aware scoring).

v2.14 两阶段拟人看片：

1. ``build_3x3_keyframe_grid``：当视频没有官方 ``videoshot`` 剧情雪碧图时，若已解析出
   ``raw_stream_url`` 且系统装好 ``ffmpeg``，用 ``asyncio.create_subprocess_exec`` 抽 9 帧
   拼成 3×3 九宫格临时图，看片结束后自动清理；
2. ``watch_and_evaluate``：``image_urls`` 同时传入 **封面图 + 剧情多帧雪碧图**，Prompt 中
   注入角色人设 / 说话风格 / 冲浪偏好、标题作者时长播放量、简介、**高能弹幕梗**、
   **网友热评**，并要求评分拉开区分度（<65 无感 / 65~79 日常 / 80~87 值得分享 / >=88 神作）。
"""

import asyncio
import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Any, Optional

from .adapters.base import VideoItem
from ..core.model_hub import ModelHub

#: 评分区间契约（与 surf_memory_min_score / surf_share_min_score / surf_mutation_min_score 对齐）。
SCORE_BAND_GUIDE = (
    "<65 分 = 无感划走（不感兴趣、和我的口味不搭）；\n"
    "65~79 分 = 日常消遣（还行，看完就忘，聊天时可以随口提一句）；\n"
    "80~87 分 = 值得分享（真的好看 / 好笑，想发给朋友）；\n"
    ">=88 分 = 神作上头（笑到捶桌 / 戳中内心，必须立刻分享）。"
)


@dataclass
class VideoReviewResult:
    """Result of watching and scoring a video via Vision / Fast LLM."""

    video: VideoItem
    score: int  # 0 ~ 100 (>=88 triggers bounded schedule mutation "刷片上头")
    commentary: str  # First-person reaction/commentary
    visual_notes: str = ""  # Multimodal visual scene summary notes
    is_fallback: bool = False  # True when the vision LLM failed / output was malformed

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video.video_id,
            "platform": self.video.platform,
            "title": self.video.title,
            "author": self.video.author,
            "cover_url": self.video.cover_url,
            "share_url": self.video.share_url,
            "description": self.video.description,
            "duration_sec": int(self.video.duration_sec),
            "tags": list(self.video.tags),
            "hot_comments": list(self.video.hot_comments),
            "snapshots": list(self.video.snapshots),
            "danmaku_sample": list(self.video.danmaku_sample),
            "play_count": int(self.video.play_count),
            "like_count": int(self.video.like_count),
            "matched_preference": self.video.matched_preference,
            "raw_stream_url": self.video.raw_stream_url or "",
            "score": self.score,
            "commentary": self.commentary,
            "visual_notes": self.visual_notes,
            "is_fallback": bool(self.is_fallback),
        }


def _fmt_duration(seconds: int) -> str:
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


class VideoVisionProcessor:
    """
    多模态视频预处理器 (`surfing/video_vision.py`):
    - `build_3x3_keyframe_grid`：FFmpeg 抽帧拼接 3x3 时间戳九宫格（可选兜底）
    - `watch_and_evaluate`：封面 + 剧情雪碧图 + 弹幕 + 热评的立体看片评分与第一人称吐槽
    """

    def __init__(
        self,
        model_hub: ModelHub,
        plugin_config: Optional[dict[str, Any]] = None,
        grid_timeout_seconds: float = 25.0,
    ):
        self.model_hub = model_hub
        self.plugin_config = plugin_config if plugin_config is not None else {}
        try:
            self.grid_timeout_seconds = max(5.0, float(grid_timeout_seconds))
        except (TypeError, ValueError):
            self.grid_timeout_seconds = 25.0
        self._temp_files: list[str] = []

    def _cfg_int(self, key: str, default: int, low: int, high: int) -> int:
        """Read a Pages「设置」score (`vision_*`) with a safe fallback."""
        try:
            value = int((self.plugin_config.get("surfing_config", {}) or {}).get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    @property
    def fallback_score(self) -> int:
        return self._cfg_int("vision_fallback_score", 60, 0, 100)

    @property
    def default_score(self) -> int:
        return self._cfg_int("vision_default_score", 78, 0, 100)

    @staticmethod
    def ffmpeg_path() -> str:
        """Absolute ``ffmpeg`` path, or ``""`` when unavailable."""
        try:
            return shutil.which("ffmpeg") or ""
        except Exception:  # noqa: BLE001 - defensive (broken PATH)
            return ""

    async def build_3x3_keyframe_grid(
        self, video_stream_url: str, duration_sec: int = 60
    ) -> Optional[str]:
        """Extract 9 evenly spaced frames via FFmpeg into one temp 3×3 grid image.

        Returns the local image path (registered for cleanup) or ``None`` when
        ``ffmpeg`` / the stream URL is unavailable or the extraction failed.
        """
        stream = str(video_stream_url or "").strip()
        ffmpeg = self.ffmpeg_path()
        if not stream or not stream.lower().startswith("http") or not ffmpeg:
            return None
        try:
            duration = max(1, int(duration_sec or 60))
        except (TypeError, ValueError):
            duration = 60
        fps = max(0.005, 9.0 / float(duration))
        path = ""
        process: Any = None
        try:
            fd, path = tempfile.mkstemp(prefix="onlyyou_grid_", suffix=".png")
            os.close(fd)
            command = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                stream,
                "-vf",
                f"fps={fps:.5f},scale=320:-1,tile=3x3",
                "-frames:v",
                "1",
                path,
            ]
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(
                process.communicate(), timeout=self.grid_timeout_seconds
            )
            if (
                process.returncode == 0
                and os.path.exists(path)
                and os.path.getsize(path) > 0
            ):
                self._temp_files.append(path)
                return path
        except (asyncio.TimeoutError, OSError, ValueError):
            try:
                if process is not None and process.returncode is None:
                    process.kill()
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001 - FFmpeg is strictly best effort
            pass
        self._safe_remove(path)
        return None

    def _safe_remove(self, path: str) -> None:
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except OSError:
            pass

    def cleanup_temp_files(self) -> None:
        """Remove every temporary grid image produced by this processor."""
        for path in list(self._temp_files):
            self._safe_remove(path)
        self._temp_files.clear()

    # ------------------------------------------------------------------
    # Prompt assembly
    # ------------------------------------------------------------------
    def _build_prompt(
        self,
        video: VideoItem,
        soul_name: str,
        soul_archetype: str,
        surfing_preferences: list[str],
        soul_speaking_style: str = "",
        soul_likes: Optional[list[str]] = None,
        soul_dislikes: Optional[list[str]] = None,
        snapshot_hint: str = "",
    ) -> str:
        prefs = "、".join([item for item in surfing_preferences[:6] if item]) or "无特别偏好"
        likes = "、".join([item for item in (soul_likes or [])[:6] if item]) or "未填写"
        dislikes = "、".join([item for item in (soul_dislikes or [])[:6] if item]) or "未填写"
        danmaku = " | ".join(video.danmaku_sample[:8]) or "（没抓到弹幕）"
        comments = " | ".join(video.hot_comments[:5]) or "（没抓到热评）"
        vision_note = snapshot_hint or (
            "我给了你视频封面图；如果没有画面，就结合标题、弹幕和热评判断。"
        )
        stats = f"播放 {video.play_count} / 点赞 {video.like_count}" if (
            video.play_count or video.like_count
        ) else "未知"
        matched = video.matched_preference or "无"
        style = (soul_speaking_style or "口语化、自然").strip()
        return (
            f"你是【{soul_name}】（设定：{soul_archetype}；说话风格：{style}）。\n"
            f"你的冲浪偏好：{prefs}；喜欢：{likes}；雷点：{dislikes}。\n"
            f"你刚在空闲时间点开了这个视频：\n"
            f"- 标题：《{video.title}》(作者：{video.author})\n"
            f"- 时长：{_fmt_duration(video.duration_sec)}；平台数据：{stats}；命中偏好：{matched}\n"
            f"- 简介：{video.description or '（无）'}\n"
            f"- 高能弹幕梗：{danmaku}\n"
            f"- 网友热评：{comments}\n\n"
            f"{vision_note}\n\n"
            "请以第一人称给这个视频打一个感兴趣 / 好笑 / 上头程度分：\n"
            f"{SCORE_BAND_GUIDE}\n"
            "评分必须拉开区分度：不要都给 80 分上下，无感就大胆打 40~60 分，"
            "真神作就打到 90+。\n"
            "并总结一句画面与笑点看片笔记（`visual_notes`，40 字以内，写清具体画面/梗），"
            "写一句你想发给好友分享或吐槽的话（`commentary`，35 字以内，"
            f"用【{soul_name}】的口吻，口语自然，可以带口头禅）。\n"
            '请仅输出合法 JSON：{"score": 85, "visual_notes": "...", "commentary": "..."}'
        )

    def _image_refs(self, video: VideoItem, grid_path: str = "") -> Optional[list[str]]:
        refs: list[str] = []
        cover = str(video.cover_url or "").strip()
        if cover.lower().startswith("http"):
            refs.append(cover)
        for snapshot in list(video.snapshots or [])[:1]:
            url = str(snapshot or "").strip()
            if url.lower().startswith("http") and url not in refs:
                refs.append(url)
        if grid_path and os.path.exists(grid_path):
            # Providers expect image URLs, so inline the local 3×3 grid as a data URL.
            data_url = self._file_to_data_url(grid_path)
            if data_url:
                refs.append(data_url)
        return refs or None

    @staticmethod
    def _file_to_data_url(path: str) -> str:
        try:
            import base64

            with open(path, "rb") as handle:
                payload = handle.read()
            if not payload:
                return ""
            return "data:image/png;base64," + base64.b64encode(payload).decode("ascii")
        except Exception:  # noqa: BLE001 - best effort, vision can run text-only
            return ""

    async def watch_and_evaluate(
        self,
        video: VideoItem,
        soul_name: str,
        soul_archetype: str,
        surfing_preferences: list[str],
        umo: Optional[str] = None,
        soul_speaking_style: str = "",
        soul_likes: Optional[list[str]] = None,
        soul_dislikes: Optional[list[str]] = None,
    ) -> VideoReviewResult:
        """Evaluate a video using Vision/Small LLM and generate first-person commentary."""
        grid_path = ""
        try:
            if not video.snapshots and video.raw_stream_url:
                grid_path = (
                    await self.build_3x3_keyframe_grid(
                        video.raw_stream_url, duration_sec=video.duration_sec
                    )
                    or ""
                )
            if video.snapshots:
                snapshot_hint = (
                    "我给了你两张图：第 1 张是视频封面，第 2 张是 B 站官方的剧情多帧雪碧拼图"
                    "（一张图里按时间顺序含全片关键画面）。请把两张图结合起来看剧情发展。"
                )
            elif grid_path:
                snapshot_hint = (
                    "我给了你两张图：第 1 张是视频封面，第 2 张是我从视频里抽的 3×3 九宫格"
                    "关键帧（按从左到右、从上到下为时间顺序）。请结合起来判断剧情和笑点。"
                )
            else:
                snapshot_hint = ""
            prompt = self._build_prompt(
                video=video,
                soul_name=soul_name,
                soul_archetype=soul_archetype,
                surfing_preferences=list(surfing_preferences or []),
                soul_speaking_style=soul_speaking_style,
                soul_likes=list(soul_likes or []),
                soul_dislikes=list(soul_dislikes or []),
                snapshot_hint=snapshot_hint,
            )
            image_urls = self._image_refs(video, grid_path=grid_path)
            try:
                res: Any = await self.model_hub.call_llm_json(
                    prompt=prompt,
                    role="vision",
                    umo=umo,
                    image_urls=image_urls,
                    default=None,
                )
            except Exception:  # noqa: BLE001 - vision failure must degrade, not crash
                res = None
        finally:
            # 3x3 九宫格是临时文件：看片结束后立即清理。
            if grid_path:
                self.cleanup_temp_files()

        default_notes = (
            f"画面主题围绕《{video.title[:18]}》，"
            f"弹幕“{video.danmaku_sample[0][:16]}”和热评“{video.hot_comments[0][:16]}”最戳笑点"
            if video.hot_comments
            else f"视频《{video.title[:22]}》节奏明快，适合摸鱼下饭"
        )

        if isinstance(res, dict) and "commentary" in res:
            commentary = str(res.get("commentary") or "").strip()
            try:
                score = max(0, min(100, int(res.get("score") or self.default_score)))
            except (TypeError, ValueError):
                score = None
            v_notes = str(res.get("visual_notes") or default_notes).strip()
            if score is not None and commentary:
                return VideoReviewResult(
                    video=video,
                    score=score,
                    commentary=commentary,
                    visual_notes=v_notes,
                    is_fallback=False,
                )

        # Vision failed / output unparseable -> fallback score + is_fallback=True so
        # the share gate never shares an unverified video and the memory router can
        # drop it below the short-term-memory threshold.
        return VideoReviewResult(
            video=video,
            score=self.fallback_score,
            commentary=f"刚刷到《{video.title}》，评论区笑死我了hhh",
            visual_notes=default_notes,
            is_fallback=True,
        )
