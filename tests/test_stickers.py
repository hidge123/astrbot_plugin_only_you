"""Offline tests for the per-Soul sticker library (``core/sticker_manager.py``).

Covers the contract introduced by the sticker feature:

1. strict per-Soul isolation + Soul deletion cascade (DB rows **and** disk files);
2. PNG / JPG / GIF / WebP magic-byte validation, size limits, path-traversal guard,
   and byte-for-byte GIF preservation (no Canvas re-encoding);
3. ``[表情:xxx]`` / ``【表情：xxx】`` stripping, readable sliding-window traces and
   "never leak a raw marker" guarantees on miss / gate rejection;
4. same-emotion LRU anti-repeat rotation, single-session cooldown, probability and
   ``BUSY_TASK`` gates;
5. label aggregation for the System Prompt (max-items budget);
6. ``post_match`` auto matching (embedding + decision-model fallback);
7. single / batch AI vision tagging with fill-vs-overwrite semantics;
8. the chat pipeline ordering contract (sticker decoration before TTS) and the
   readable-trace / post-match hooks in ``main.py``;
9. the ``stickers/list_and_manage`` Web API (GET + every action + envelope).
"""

import base64
import inspect
import json
import os
import sys
import unittest
from types import MethodType, SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import (  # noqa: E402
    DatabaseAsyncTestCase,
    build_fake_plugin,
    load_plugin_modules,
    make_plugin_config,
    make_soul,
)

mods = load_plugin_modules()
StickerManager = mods.sticker_manager.StickerManager
StickerValidationError = mods.sticker_manager.StickerValidationError

#: 1x1 transparent PNG (valid magic + IEND).
PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)
#: Magic-valid payloads are enough for upload validation (bytes are preserved as-is).
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 60 + b"\xff\xd9"
GIF_BYTES = b"GIF89a" + b"\x00" * 80 + b"\x3b"
WEBP_BYTES = b"RIFF" + (24).to_bytes(4, "little") + b"WEBP" + b"VP8 " + b"\x00" * 20


def _data_url(mime, raw):
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))


PNG_DATA_URL = _data_url("image/png", PNG_BYTES)


class StubModelHub:
    """Model hub double: deterministic AI tags / vectors for sticker tests."""

    def __init__(self, tag_result=None, embedding_mode="off", vector=None):
        self.tag_result = tag_result
        self.embedding_mode = embedding_mode
        self.vector = list(vector or [])
        self.calls = []

    def get_embedding_config(self, soul_id=None):
        return {"mode": self.embedding_mode, "source_id": "", "model": "stub-embed"}

    async def get_embedding(self, text, soul_id=None, umo=None):
        return list(self.vector)

    async def get_embeddings(self, texts, soul_id=None, umo=None):
        return [list(self.vector) for _ in texts]

    async def call_llm_json(self, prompt, **kwargs):
        self.calls.append({"prompt": prompt, "role": kwargs.get("role")})
        return self.tag_result


def _stub_soul(soul_id="soul_a", settings=None, name="星野", archetype="邻家网友"):
    return SimpleNamespace(
        soul_id=soul_id,
        settings=settings if settings is not None else {},
        name=name,
        archetype=archetype,
        speaking_style="口语化短句",
    )


class RecordingRng:
    """Deterministic RNG that records the candidate pool passed to ``choices``."""

    def __init__(self, value=0.0):
        self.value = value
        self.pools = []

    def random(self):
        return self.value

    def choices(self, population, weights=None, k=1):
        self.pools.append([row.get("id") for row in population])
        return [population[0]]


class StickerTestBase(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = make_plugin_config(
            stickers_config={
                "sticker_send_enabled": True,
                "sticker_trigger_mode": "inline_tag",
                "sticker_send_probability": 100,
                "sticker_cooldown_seconds": 0,
                "sticker_allow_in_busy": False,
                "sticker_recent_avoid_count": 3,
                "sticker_inject_max_items": 24,
                "sticker_max_file_mb": 5,
            }
        )
        self.hub = StubModelHub()
        self.manager = StickerManager(
            db=self.db,
            model_hub=self.hub,
            plugin_config=self.config,
            data_dir=self.tmpdir,
        )

    async def create(self, soul_id="soul_a", **kwargs):
        payload = {
            "raw_bytes": PNG_BYTES,
            "emotion": "开心",
            "meaning": "开怀大笑",
            "tags": ["笑死"],
            "generate_embedding": False,
        }
        payload.update(kwargs)
        return await self.manager.create_sticker(soul_id, **payload)


# =============================================================================
# 1. Validation / disk layout
# =============================================================================
class TestStickerValidation(unittest.IsolatedAsyncioTestCase):
    def test_magic_bytes_detection(self):
        detect = mods.sticker_manager.detect_image_mime
        assert detect(PNG_BYTES[:16]) == "image/png"
        assert detect(JPEG_BYTES[:16]) == "image/jpeg"
        assert detect(GIF_BYTES[:16]) == "image/gif"
        assert detect(WEBP_BYTES[:16]) == "image/webp"
        assert detect(b"<svg></svg>") == ""
        assert detect(b"") == ""

    def test_data_url_rejects_unsupported_and_oversize(self):
        decode = mods.sticker_manager.decode_image_data_url
        mime, raw = decode(PNG_DATA_URL, 1024)
        assert mime == "image/png" and raw == PNG_BYTES
        with self.assertRaises(StickerValidationError):
            decode(_data_url("image/svg+xml", b"<svg/>"), 1024)
        with self.assertRaises(StickerValidationError):
            decode("data:image/png;base64,%%%", 1024)
        with self.assertRaises(StickerValidationError):
            decode(PNG_DATA_URL, 10)
        with self.assertRaises(StickerValidationError):
            decode("", 1024)

    def test_safe_soul_dirname(self):
        safe = mods.sticker_manager.safe_soul_dirname
        assert safe("default_soul") == "default_soul"
        assert safe("酒狐") != "酒狐"
        assert "/" not in safe("酒狐")
        assert safe("../evil").startswith("evil_")
        assert safe("a_b") == "a_b"
        assert safe("a b") != "a_b"


class TestStickerDisk(StickerTestBase):
    async def test_gif_is_preserved_byte_for_byte(self):
        row = await self.create(emotion="大笑", raw_bytes=GIF_BYTES, tags=[])
        assert row["mime_type"] == "image/gif"
        path = self.manager.absolute_path(row)
        assert os.path.isfile(path)
        with open(path, "rb") as handle:
            assert handle.read() == GIF_BYTES
        assert path.endswith(".gif")
        assert row["file_path"].startswith("soul_a/")

    async def test_mime_extension_and_webp(self):
        row = await self.create(raw_bytes=WEBP_BYTES)
        assert row["mime_type"] == "image/webp"
        assert row["file_path"].endswith(".webp")

    async def test_corrupt_or_oversize_file_rejected_without_leftovers(self):
        with self.assertRaises(StickerValidationError):
            await self.manager.create_sticker(
                "soul_a", raw_bytes=b"not-an-image", emotion="x"
            )
        soul_dir = self.manager.soul_dir("soul_a")
        files = os.listdir(soul_dir) if os.path.isdir(soul_dir) else []
        assert files == []
        self.config["stickers_config"]["sticker_max_file_mb"] = 1
        with self.assertRaises(StickerValidationError):
            await self.manager.create_sticker(
                "soul_a", raw_bytes=PNG_BYTES + b"\x00" * (1024 * 1024 + 1)
            )

    async def test_path_traversal_row_is_never_resolved(self):
        await self.db.execute(
            "INSERT INTO stickers (soul_id, file_path, mime_type, file_size, emotion, "
            "meaning, tags_json, embedding_json, enabled, use_count, last_used_at, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0)",
            ("soul_a", "../../etc/passwd", "image/png", 10, "x", "", "[]", "", 1),
        )
        row = (await self.manager.list_stickers("soul_a"))[0]
        assert self.manager.absolute_path(row) == ""
        assert self.manager.preview_data_url(row) == ""


# =============================================================================
# 2. Isolation / CRUD / cascade
# =============================================================================
class TestStickerIsolation(StickerTestBase):
    async def test_per_soul_isolation(self):
        await self.create(soul_id="soul_a")
        await self.create(soul_id="soul_b", emotion="无语")
        assert len(await self.manager.list_stickers("soul_a")) == 1
        assert len(await self.manager.list_stickers("soul_b")) == 1
        assert (await self.manager.stats("soul_a"))["emotions"] == [
            {"emotion": "开心", "count": 1}
        ]
        # Updating / deleting one Soul never touches the other.
        row = (await self.manager.list_stickers("soul_a"))[0]
        assert await self.manager.delete_sticker("soul_b", row["id"]) is False
        assert len(await self.manager.list_stickers("soul_a")) == 1

    async def test_update_and_batch_operations(self):
        first = await self.create(emotion="开心")
        second = await self.create(emotion="无语", meaning="无语子")
        updated = await self.manager.update_sticker(
            "soul_a", first["id"], emotion="大笑", meaning="笑出声", tags="笑死，哈哈"
        )
        assert updated["emotion"] == "大笑"
        assert updated["tags"] == ["笑死", "哈哈"]
        assert await self.manager.batch_toggle("soul_a", [first["id"]], False) == 1
        assert (await self.manager.get_sticker("soul_a", first["id"]))["enabled"] is False
        assert await self.manager.batch_delete("soul_a", [first["id"], second["id"]]) == 2
        assert await self.manager.list_stickers("soul_a") == []
        # the last file deletion also removes the now-empty per-Soul directory
        assert not os.path.isdir(self.manager.soul_dir("soul_a"))

    async def test_delete_soul_stickers_cleans_files_and_dir(self):
        row = await self.create()
        path = self.manager.absolute_path(row)
        removed = await self.manager.delete_soul_stickers("soul_a")
        assert removed == 1
        assert not os.path.exists(path)
        assert not os.path.isdir(self.manager.soul_dir("soul_a"))
        assert await self.manager.list_stickers("soul_a") == []

    async def test_soul_deletion_cascade_hook(self):
        plugin, _api = await build_fake_plugin(self.db, self.tmpdir)
        plugin.soul_manager.on_soul_deleted_async = (
            plugin.sticker_manager.delete_soul_stickers
        )
        soul = make_soul("cascade_soul")
        await plugin.soul_manager.save_soul(soul)
        row = await plugin.sticker_manager.create_sticker(
            "cascade_soul", raw_bytes=PNG_BYTES, emotion="贴贴", generate_embedding=False
        )
        path = plugin.sticker_manager.absolute_path(row)
        assert os.path.isfile(path)
        await plugin.soul_manager.delete_soul("cascade_soul")
        assert await plugin.sticker_manager.list_stickers("cascade_soul") == []
        assert not os.path.exists(path)


# =============================================================================
# 3. Marker parsing / readable trace
# =============================================================================
class TestStickerMarkers(unittest.TestCase):
    def test_strip_every_marker_variant(self):
        strip = mods.sticker_manager.strip_sticker_tags
        assert strip("好家伙[表情:无语]") == ("好家伙", ["无语"])
        assert strip("好家伙[表情：无语]") == ("好家伙", ["无语"])
        assert strip("好家伙【表情:无语】") == ("好家伙", ["无语"])
        assert strip("好家伙【表情：无语】") == ("好家伙", ["无语"])
        assert strip("好家伙［表情：无语］") == ("好家伙", ["无语"])
        assert strip("[表情:无语]") == ("", ["无语"])
        assert strip("好家伙") == ("好家伙", [])
        # malformed markers must survive untouched (never over-strip user text)
        assert strip("这个[表情包]很好笑") == ("这个[表情包]很好笑", [])
        assert strip("数组[表情: ]") == ("数组[表情: ]", [])

    def test_readable_trace(self):
        trace = mods.sticker_manager.render_readable_trace
        assert trace("好家伙[表情:无语]") == "好家伙（附带表情包：无语）"
        assert trace("[表情:贴贴]") == "（发了一个表情包：贴贴）"
        assert trace("没有标记") == "没有标记"

    def test_normalize_tags(self):
        tags = mods.sticker_manager.normalize_tags
        assert tags("翻白眼, 离谱，笑死") == ["翻白眼", "离谱", "笑死"]
        assert tags(["a", "a", "b"]) == ["a", "b"]
        assert tags(None) == []
        assert len(tags(["t%d" % index for index in range(20)])) == 8


# =============================================================================
# 4. Gates / matching / LRU rotation
# =============================================================================
class TestStickerGates(StickerTestBase):
    async def test_cooldown_probability_busy_and_disable(self):
        soul = _stub_soul("soul_a")
        rng = RecordingRng(0.5)
        assert self.manager.gate_reason(soul, "umo", None, rng=rng) == ""
        # probability 60%: 50 < 60 passes, 70 fails
        self.config["stickers_config"]["sticker_send_probability"] = 60
        assert self.manager.gate_reason(soul, "umo", None, rng=RecordingRng(0.5)) == ""
        assert (
            self.manager.gate_reason(soul, "umo", None, rng=RecordingRng(0.7))
            == "probability"
        )
        # cooldown
        self.config["stickers_config"]["sticker_send_probability"] = 100
        self.config["stickers_config"]["sticker_cooldown_seconds"] = 60
        row = await self.create()
        await self.manager.confirm_sent(soul, "umo", row)
        assert self.manager.gate_reason(soul, "umo", None) == "cooldown"
        assert self.manager.gate_reason(soul, "other-umo", None) == ""
        # BUSY_TASK
        self.config["stickers_config"]["sticker_cooldown_seconds"] = 0
        from OnlyYou.core.state_machine import ActionType

        assert self.manager.gate_reason(soul, "umo", ActionType.BUSY_TASK) == "busy"
        self.config["stickers_config"]["sticker_allow_in_busy"] = True
        assert self.manager.gate_reason(soul, "umo", ActionType.BUSY_TASK) == ""
        # per-Soul master switch
        disabled = _stub_soul("soul_a", settings={"stickers_enabled": False})
        assert self.manager.gate_reason(disabled, "umo", None) == "disabled"

    async def test_no_match_strips_marker_and_skips(self):
        await self.create(emotion="开心")
        outcome = await self.manager.handle_reply_text(
            _stub_soul("soul_a"), "umo", "好家伙[表情:完全不存在]"
        )
        assert outcome["text"] == "好家伙"
        assert outcome["sticker"] is None
        assert outcome["skipped"] == "no_match"

    async def test_same_emotion_lru_rotation_avoids_recent(self):
        rows = []
        for index in range(4):
            rows.append(await self.create(emotion="开心", meaning="第%d张" % index))
        soul = _stub_soul("soul_a")
        rng = RecordingRng()
        picked = []
        for _ in range(4):
            outcome = await self.manager.handle_reply_text(
                soul, "umo", "[表情:开心]", rng=rng
            )
            sticker = outcome["sticker"]
            assert sticker is not None
            picked.append(sticker["id"])
            await self.manager.confirm_sent(soul, "umo", sticker)
        assert picked == [rows[0]["id"], rows[1]["id"], rows[2]["id"], rows[3]["id"]]
        # 4th pick (recent = 1,2,3) may only use the remaining image
        assert rng.pools[3] == [rows[3]["id"]]
        # 5th pick (recent = 2,3,4) must rotate back to image 1
        outcome = await self.manager.handle_reply_text(
            soul, "umo", "[表情:开心]", rng=rng
        )
        assert outcome["sticker"]["id"] == rows[0]["id"]

    async def test_confirm_sent_updates_usage_and_last_used(self):
        row = await self.create()
        soul = _stub_soul("soul_a")
        await self.manager.confirm_sent(soul, "umo", row)
        refreshed = await self.manager.get_sticker("soul_a", row["id"])
        assert refreshed["use_count"] == 1
        assert refreshed["last_used_at"] > 0
        stats = await self.manager.stats("soul_a")
        assert stats["use_count"] == 1

    async def test_exact_tag_alias_match(self):
        row = await self.create(emotion="委屈", tags=["求抱抱"])
        outcome = await self.manager.handle_reply_text(
            _stub_soul("soul_a"), "umo", "[表情:求抱抱]"
        )
        assert outcome["sticker"]["id"] == row["id"]

    async def test_embedding_match_fallback(self):
        self.hub.embedding_mode = "source"
        self.hub.vector = [1.0, 0.0, 0.0]
        row = await self.create(emotion="贴贴", generate_embedding=True)
        assert row["embedding_json"]
        outcome = await self.manager.handle_reply_text(
            _stub_soul("soul_a"), "umo", "[表情:喵喵喵]"
        )
        assert outcome["sticker"] is not None
        assert outcome["sticker"]["id"] == row["id"]


# =============================================================================
# 4b. Deprecated built-in send master switch (default off)
# =============================================================================
class TestStickerBuiltinSendSwitch(StickerTestBase):
    async def test_master_switch_defaults_off_and_section_deprecated(self):
        from OnlyYou.core.config_manager import SECTION_MAP

        section = SECTION_MAP["stickers"]
        assert section.deprecated is True
        fields = section.field_map()
        assert fields["sticker_send_enabled"].type == "bool"
        assert fields["sticker_send_enabled"].default is False
        empty_manager = StickerManager(
            db=self.db,
            model_hub=self.hub,
            plugin_config=make_plugin_config(),
            data_dir=self.tmpdir,
        )
        assert empty_manager.builtin_send_enabled is False

    async def test_off_blocks_every_send_path_but_keeps_library_management(self):
        self.config["stickers_config"]["sticker_send_enabled"] = False
        row = await self.create(emotion="开心", meaning="开怀大笑")
        soul = _stub_soul("soul_a")
        assert await self.manager.build_prompt_block(soul, umo="umo") == ""
        assert self.manager.gate_reason(soul, "umo") == "send_disabled"
        assert self.manager.tool_gate_reason(soul, "umo") == "send_disabled"

        outcome = await self.manager.handle_reply_text(
            soul, "umo", "好家伙[表情:开心]"
        )
        assert outcome["text"] == "好家伙"
        assert outcome["sticker"] is None
        assert outcome["skipped"] == "send_disabled"

        self.config["stickers_config"]["sticker_trigger_mode"] = "post_match"
        assert await self.manager.post_match(soul, "umo", "好家伙") is None
        self.config["stickers_config"]["sticker_trigger_mode"] = "tool_call"
        outcome = await self.manager.select_sticker_for_tool(soul, "umo", "开心")
        assert outcome["sticker"] is None
        assert outcome["skipped"] == "send_disabled"

        failed = await self.manager.test_send(
            SimpleNamespace(send_image_message=lambda *a, **k: True),
            "soul_a",
            row["id"],
            "umo",
        )
        assert failed["ok"] is False
        assert "已废弃" in failed["message"]
        # The library / metadata / statistics keep working independent of sending.
        listed = await self.manager.list_for_ui("soul_a")
        assert listed and listed[0]["emotion"] == "开心"
        stats = await self.manager.stats("soul_a")
        assert stats["total"] == 1 and stats["use_count"] == 0

    async def test_explicitly_enabling_restores_legacy_send_paths(self):
        self.config["stickers_config"]["sticker_send_enabled"] = True
        await self.create(emotion="开心")
        soul = _stub_soul("soul_a")
        assert await self.manager.build_prompt_block(soul, umo="umo")
        assert self.manager.gate_reason(soul, "umo") == ""
        outcome = await self.manager.handle_reply_text(soul, "umo", "[表情:开心]")
        assert outcome["sticker"] is not None


# =============================================================================
# 5. Prompt aggregation
# =============================================================================
class TestStickerPrompt(StickerTestBase):
    async def test_prompt_aggregates_and_respects_disabled_switch(self):
        await self.create(emotion="开心", meaning="开怀大笑")
        await self.create(emotion="开心", meaning="得意炫耀")
        await self.create(emotion="无语", meaning="表面笑嘻嘻其实很无语")
        block = await self.manager.build_prompt_block(_stub_soul("soul_a"))
        assert "[🎨 可用表情包]" in block
        assert "- 开心：" in block and "（共 2 张）" in block
        assert "- 无语：" in block
        disabled = _stub_soul("soul_a", settings={"stickers_enabled": False})
        assert await self.manager.build_prompt_block(disabled) == ""

    async def test_inject_max_items_truncates(self):
        for emotion in ("开心", "无语", "委屈"):
            await self.create(emotion=emotion)
        self.config["stickers_config"]["sticker_inject_max_items"] = 2
        block = await self.manager.build_prompt_block(_stub_soul("soul_a"))
        assert block.count("\n- ") == 2

    async def test_lexical_query_ranks_matching_emotion(self):
        for emotion in ("开心", "无语", "委屈"):
            await self.create(emotion=emotion)
        self.config["stickers_config"]["sticker_inject_max_items"] = 1
        block = await self.manager.build_prompt_block(
            _stub_soul("soul_a"), query_text="你这话很无语"
        )
        assert "- 无语：" in block


# =============================================================================
# 6. post_match mode
# =============================================================================
class TestStickerPostMatch(StickerTestBase):
    async def test_inline_mode_never_post_matches(self):
        row = await self.create()
        self.hub.tag_result = {"sticker_id": row["id"]}
        assert (
            await self.manager.post_match(_stub_soul("soul_a"), "umo", "好家伙")
            is None
        )

    async def test_decision_model_picks_sticker(self):
        self.config["stickers_config"]["sticker_trigger_mode"] = "post_match"
        row = await self.create(emotion="无语")
        self.hub.tag_result = {"sticker_id": row["id"], "reason": "吐槽"}
        matched = await self.manager.post_match(
            _stub_soul("soul_a"), "umo", "你这也太离谱了吧"
        )
        assert matched is not None and matched["id"] == row["id"]

    async def test_decision_model_none_skips(self):
        self.config["stickers_config"]["sticker_trigger_mode"] = "post_match"
        await self.create(emotion="无语")
        self.hub.tag_result = {"sticker_id": 0, "emotion": "", "reason": "不需要"}
        assert (
            await self.manager.post_match(_stub_soul("soul_a"), "umo", "今天几号")
            is None
        )


# =============================================================================
# 7. AI tagging
# =============================================================================
class TestStickerAiTag(StickerTestBase):
    async def test_tag_pending_data_url(self):
        self.hub.tag_result = {
            "emotion": "无语",
            "meaning": "表面笑嘻嘻其实很无语，适合吐槽对方犯蠢",
            "tags": ["翻白眼", "离谱"],
        }
        result = await self.manager.ai_tag(_stub_soul("soul_a"), data_url=PNG_DATA_URL)
        assert result["ok"] is True
        assert result["emotion"] == "无语"
        assert result["tags"] == ["翻白眼", "离谱"]
        assert result["applied"] is False

    async def test_apply_fill_vs_overwrite(self):
        row = await self.create(emotion="开心", meaning="", tags=[])
        self.hub.tag_result = {
            "emotion": "无语",
            "meaning": "识图含义",
            "tags": ["新标签"],
        }
        filled = await self.manager.ai_tag(
            _stub_soul("soul_a"), sticker_id=row["id"], apply=True, overwrite=False
        )
        assert filled["applied"] is True
        refreshed = await self.manager.get_sticker("soul_a", row["id"])
        assert refreshed["emotion"] == "开心"  # non-empty field kept
        assert refreshed["meaning"] == "识图含义"
        assert refreshed["tags"] == ["新标签"]

        overwritten = await self.manager.ai_tag(
            _stub_soul("soul_a"), sticker_id=row["id"], apply=True, overwrite=True
        )
        assert overwritten["applied"] is True
        refreshed = await self.manager.get_sticker("soul_a", row["id"])
        assert refreshed["emotion"] == "无语"

    async def test_model_failure_degrades(self):
        self.hub.tag_result = None
        result = await self.manager.ai_tag(_stub_soul("soul_a"), data_url=PNG_DATA_URL)
        assert result["ok"] is False
        assert result["message"]

    async def test_gif_first_frame_falls_back_without_pillow(self):
        url = StickerManager._vision_data_url("image/gif", GIF_BYTES)
        assert url.startswith("data:image/")
        assert "base64," in url

    async def test_batch_loop_keeps_going_after_one_failure(self):
        """The API loops per image; a failed decode must not abort the rest."""
        self.hub.tag_result = {"emotion": "开心", "meaning": "好", "tags": []}
        results = []
        for data_url in ("not-a-data-url", PNG_DATA_URL):
            results.append(
                await self.manager.ai_tag(_stub_soul("soul_a"), data_url=data_url)
            )
        assert results[0]["ok"] is False
        assert results[1]["ok"] is True


# =============================================================================
# 8. Chat pipeline ordering contract
# =============================================================================
class _FakeResult:
    def __init__(self, chain):
        self.chain = chain

    def is_llm_result(self):
        return True


class _FakeEvent:
    def __init__(self, result):
        self._result = result
        self.unified_msg_origin = "aiocqhttp:FriendMessage:1"

    def get_result(self):
        return self._result


class _StubSoulManager:
    def __init__(self, soul):
        self.soul = soul

    async def resolve_soul(self, **_kwargs):
        return self.soul


class _StubDeck:
    async def get_current_slot(self, **_kwargs):
        return SimpleNamespace(action_type=None)


class TestStickerDecoration(StickerTestBase):
    def _build_fake_plugin(self):
        import OnlyYou.main as main_module

        soul = _stub_soul("soul_a")
        fake = SimpleNamespace(
            sticker_manager=self.manager,
            soul_manager=_StubSoulManager(soul),
            deck_engine=_StubDeck(),
        )
        fake._sticker_manager = MethodType(
            main_module.OnlyYouPlugin._sticker_manager, fake
        )
        fake._sticker_current_action_type = MethodType(
            main_module.OnlyYouPlugin._sticker_current_action_type, fake
        )
        return main_module, fake, soul

    async def test_inline_marker_becomes_plain_plus_image(self):
        main_module, fake, _soul = self._build_fake_plugin()
        row = await self.create(emotion="开心")
        _ = row
        event = _FakeEvent(
            _FakeResult([main_module.Plain("好家伙[表情:开心]")])
        )
        await main_module.OnlyYouPlugin._decorate_sticker_result(fake, event)
        chain = event.get_result().chain
        assert len(chain) == 2
        assert isinstance(chain[0], main_module.Plain)
        assert chain[0].text == "好家伙"
        assert chain[1].__class__.__name__ == "Image"
        assert "[表情:" not in chain[0].text

    async def test_pure_sticker_reply_becomes_image_only(self):
        main_module, fake, _soul = self._build_fake_plugin()
        await self.create(emotion="贴贴")
        event = _FakeEvent(_FakeResult([main_module.Plain("[表情:贴贴]")]))
        await main_module.OnlyYouPlugin._decorate_sticker_result(fake, event)
        chain = event.get_result().chain
        assert len(chain) == 1
        assert chain[0].__class__.__name__ == "Image"

    async def test_gate_rejection_strips_marker_and_never_sends(self):
        main_module, fake, _soul = self._build_fake_plugin()
        await self.create(emotion="开心")
        self.config["stickers_config"]["sticker_send_probability"] = 0
        event = _FakeEvent(
            _FakeResult([main_module.Plain("好家伙[表情:开心]")])
        )
        await main_module.OnlyYouPlugin._decorate_sticker_result(fake, event)
        chain = event.get_result().chain
        assert len(chain) == 1
        assert chain[0].text == "好家伙"
        assert "[表情:" not in chain[0].text

    def test_hook_sources_freeze_ordering_and_trace(self):
        import OnlyYou.main as main_module

        hook = inspect.getsource(main_module.OnlyYouPlugin.on_decorating_result_hook)
        assert "_decorate_sticker_result" in hook
        assert "_force_strip_sticker_markers" in hook
        assert hook.index("_decorate_sticker_result") < hook.index("_hub_tts_config")
        request_hook = inspect.getsource(
            main_module.OnlyYouPlugin.on_llm_request_hook
        )
        assert "_inject_sticker_prompt" in request_hook
        response_hook = inspect.getsource(
            main_module.OnlyYouPlugin.on_llm_response_hook
        )
        assert "render_readable_trace" in response_hook
        assert "_maybe_post_match_sticker" in response_hook
        gate_src = inspect.getsource(main_module.OnlyYouPlugin.on_any_message)
        assert "_maybe_disable_streaming_for_stickers" not in gate_src
        request_hook = inspect.getsource(
            main_module.OnlyYouPlugin._inject_sticker_prompt
        )
        assert "_turn_streaming_enabled" in request_hook


# =============================================================================
# 8b. Streaming compatibility (inline stickers are disabled on streamed turns)
# =============================================================================
class _StreamEvent:
    def __init__(self, extras=None):
        self.extras = dict(extras or {})

    def set_extra(self, key, value):
        self.extras[key] = value

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)


class _StubStickerManager:
    def __init__(self, trigger_mode="inline_tag", enabled=True, rows=None, block=""):
        self.trigger_mode = trigger_mode
        self.enabled = enabled
        self.rows = list(rows or [])
        self.block = block
        self.prompt_calls = 0

    def is_enabled(self, soul):
        return self.enabled

    async def list_stickers(self, soul_id, enabled_only=False):
        return list(self.rows)

    async def build_prompt_block(self, soul, query_text="", umo=None):
        self.prompt_calls += 1
        return self.block


class _StubPlatformBridge:
    def __init__(self, streaming):
        self.streaming = streaming

    def is_streaming_enabled(self, umo=None):
        return self.streaming


class TestStickerStreamingMode(unittest.IsolatedAsyncioTestCase):
    def _fake(self, manager, streaming=False):
        import OnlyYou.main as main_module

        fake = SimpleNamespace(
            sticker_manager=manager,
            platform_bridge=_StubPlatformBridge(streaming),
        )
        fake._sticker_manager = MethodType(
            main_module.OnlyYouPlugin._sticker_manager, fake
        )
        fake._turn_streaming_enabled = MethodType(
            main_module.OnlyYouPlugin._turn_streaming_enabled, fake
        )
        fake._inject_sticker_prompt = MethodType(
            main_module.OnlyYouPlugin._inject_sticker_prompt, fake
        )
        return main_module, fake

    def test_inline_tags_never_disable_streaming(self):
        import OnlyYou.main as main_module

        # Regression for the v3.2.1 behavior change: streaming must stay enabled;
        # inline stickers are simply not injected on a streaming turn.
        assert not hasattr(
            main_module.OnlyYouPlugin, "_maybe_disable_streaming_for_stickers"
        )
        gate_src = inspect.getsource(main_module.OnlyYouPlugin.on_any_message)
        assert "_maybe_disable_streaming_for_stickers" not in gate_src

    async def test_prompt_catalogue_skipped_when_streaming_still_on(self):
        manager = _StubStickerManager(rows=[{"id": 1}], block="[🎨 可用表情包]")
        main_module, fake = self._fake(manager, streaming=True)
        event = _StreamEvent()
        req = SimpleNamespace(prompt="hi", system_prompt="SYS")
        await main_module.OnlyYouPlugin._inject_sticker_prompt(
            fake, event, req, _stub_soul("soul_a"), "umo"
        )
        assert req.system_prompt == "SYS"
        # Streaming turns return before any catalogue query / injection.
        assert manager.prompt_calls == 0

    async def test_prompt_catalogue_skipped_when_builtin_send_disabled(self):
        manager = _StubStickerManager(rows=[{"id": 1}], block="[🎨 可用表情包]")
        manager.builtin_send_enabled = False
        main_module, fake = self._fake(manager, streaming=False)
        event = _StreamEvent()
        req = SimpleNamespace(prompt="hi", system_prompt="SYS")
        await main_module.OnlyYouPlugin._inject_sticker_prompt(
            fake, event, req, _stub_soul("soul_a"), "umo"
        )
        assert req.system_prompt == "SYS"
        assert manager.prompt_calls == 0

    async def test_prompt_catalogue_injected_when_turn_is_not_streaming(self):
        manager = _StubStickerManager(rows=[{"id": 1}], block="[🎨 可用表情包]")
        main_module, fake = self._fake(manager, streaming=True)
        event = _StreamEvent({"enable_streaming": False})
        req = SimpleNamespace(prompt="hi", system_prompt="SYS")
        await main_module.OnlyYouPlugin._inject_sticker_prompt(
            fake, event, req, _stub_soul("soul_a"), "umo"
        )
        assert req.system_prompt == "SYS\n\n[🎨 可用表情包]"
        assert manager.prompt_calls == 1


# =============================================================================
# 9. Settings schema + Web API
# =============================================================================
class TestStickerConfigSchema(unittest.TestCase):
    def test_section_and_select_coercion(self):
        section = mods.config_manager.SECTION_MAP.get("stickers")
        assert section is not None
        assert section.storage_group == "stickers_config"
        fields = section.field_map()
        assert fields["sticker_trigger_mode"].type == "select"
        assert fields["sticker_trigger_mode"].default == "tool_call"
        assert fields["sticker_send_probability"].default == 60
        assert fields["sticker_cooldown_seconds"].default == 60
        assert fields["sticker_allow_in_busy"].default is False
        coerce = mods.config_manager.coerce_field_value
        mode = fields["sticker_trigger_mode"]
        assert coerce(mode, "post_match") == "post_match"
        assert coerce(mode, "garbage") == "tool_call"
        schema = mods.config_manager.PluginConfigManager.schema
        # schema() is an instance method; build a lightweight instance over a fake DB.
        manager = mods.config_manager.PluginConfigManager(SimpleNamespace(), {})
        item = next(
            field
            for section_dict in schema(manager)
            if section_dict["id"] == "stickers"
            for field in section_dict["fields"]
            if field["key"] == "sticker_trigger_mode"
        )
        assert item["options"][0]["value"] == "tool_call"


class StickerApiTest(DatabaseAsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.plugin, self.api = await build_fake_plugin(
            self.db,
            self.tmpdir,
            config=make_plugin_config(
                stickers_config={"sticker_send_enabled": True}
            ),
        )
        self.soul = await self.plugin.soul_manager.resolve_soul(
            umo="", allow_llm_seed=False
        )
        self.plugin.sticker_manager.model_hub = StubModelHub(
            tag_result={
                "emotion": "无语",
                "meaning": "AI 识图含义",
                "tags": ["翻白眼"],
            }
        )

    async def call(self, method, handler, query=None, body=None):
        self.api.set_mock_request(method, query=query or {}, body=body or {})
        return await handler()

    def assert_ok(self, response):
        assert response["status"] == "ok", response
        assert isinstance(response["message"], str)
        assert isinstance(response["data"], dict)
        return response["data"]

    def assert_error(self, response):
        assert response["status"] == "error", response
        assert isinstance(response["message"], str) and response["message"]
        return response

    async def test_get_payload(self):
        data = self.assert_ok(
            await self.call(
                "GET",
                self.api.api_stickers_list_and_manage,
                query={"soul_id": self.soul.soul_id},
            )
        )
        assert data["soul_id"] == self.soul.soul_id
        assert data["stickers"] == []
        assert data["stats"]["total"] == 0
        assert data["stickers_enabled"] is True
        assert data["builtin_send_enabled"] is True
        assert data["deprecated"] is True
        assert data["max_file_mb"] == 5
        assert data["trigger_mode"] == "tool_call"
        assert "known_umos" in data

    async def test_upload_update_toggle_preview_delete_flow(self):
        uploaded = self.assert_ok(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "upload",
                    "soul_id": self.soul.soul_id,
                    "items": [
                        {
                            "data_url": PNG_DATA_URL,
                            "emotion": "开心",
                            "meaning": "开怀大笑",
                            "tags": ["笑死"],
                        }
                    ],
                },
            )
        )
        assert len(uploaded["created"]) == 1
        sticker_id = uploaded["created"][0]["id"]
        assert uploaded["stickers"][0]["preview"].startswith("data:image/png")

        updated = self.assert_ok(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "update",
                    "soul_id": self.soul.soul_id,
                    "sticker_id": sticker_id,
                    "emotion": "大笑",
                    "meaning": "笑出声",
                    "tags": "笑死，哈哈",
                },
            )
        )
        assert updated["sticker"]["emotion"] == "大笑"
        assert updated["sticker"]["tags"] == ["笑死", "哈哈"]

        toggled = self.assert_ok(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "batch_toggle",
                    "soul_id": self.soul.soul_id,
                    "sticker_ids": [sticker_id],
                    "enabled": False,
                },
            )
        )
        assert toggled["stickers"][0]["enabled"] is False

        preview = self.assert_ok(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "preview",
                    "soul_id": self.soul.soul_id,
                    "sticker_id": sticker_id,
                },
            )
        )
        assert preview["preview"].startswith("data:image/png")

        ai = self.assert_ok(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "ai_tag",
                    "soul_id": self.soul.soul_id,
                    "sticker_id": sticker_id,
                    "apply": True,
                    "overwrite": True,
                },
            )
        )
        assert ai["emotion"] == "无语"
        assert ai["applied"] is True

        deleted = self.assert_ok(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "delete",
                    "soul_id": self.soul.soul_id,
                    "sticker_id": sticker_id,
                },
            )
        )
        assert deleted["stickers"] == []

    async def test_upload_rejects_bad_payload(self):
        response = self.assert_error(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "upload",
                    "soul_id": self.soul.soul_id,
                    "data_url": "data:text/plain;base64,aGVsbG8=",
                },
            )
        )
        assert "表情包" in response["message"] or "图片" in response["message"]

    async def test_toggle_master_switch_persists(self):
        data = self.assert_ok(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "toggle_enabled",
                    "soul_id": self.soul.soul_id,
                    "enabled": False,
                },
            )
        )
        assert data["stickers_enabled"] is False
        stored = await self.plugin.soul_manager.get_soul_by_id(self.soul.soul_id)
        assert stored.settings["stickers_enabled"] is False
        again = self.assert_ok(
            await self.call(
                "GET",
                self.api.api_stickers_list_and_manage,
                query={"soul_id": self.soul.soul_id},
            )
        )
        assert again["stickers_enabled"] is False

    async def test_test_send_uses_platform_bridge(self):
        uploaded = self.assert_ok(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "upload",
                    "soul_id": self.soul.soul_id,
                    "data_url": PNG_DATA_URL,
                    "emotion": "开心",
                },
            )
        )
        sticker_id = uploaded["created"][0]["id"]
        calls = []

        async def fake_send(umo, path, from_file=False):
            calls.append((umo, path, from_file))
            return True

        self.plugin.platform_bridge.send_image_message = fake_send
        data = self.assert_ok(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "test_send",
                    "soul_id": self.soul.soul_id,
                    "sticker_id": sticker_id,
                    "umo": "aiocqhttp:FriendMessage:1",
                },
            )
        )
        assert data["umo"] == "aiocqhttp:FriendMessage:1"
        assert calls and calls[0][2] is True
        assert calls[0][1].endswith(".png")

    async def test_master_switch_off_blocks_test_send(self):
        uploaded = self.assert_ok(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "upload",
                    "soul_id": self.soul.soul_id,
                    "data_url": PNG_DATA_URL,
                    "emotion": "开心",
                },
            )
        )
        sticker_id = uploaded["created"][0]["id"]
        await self.plugin.config_manager.save(
            {"stickers": {"sticker_send_enabled": False}}
        )
        self.plugin.sticker_manager.plugin_config = self.plugin.config
        payload = self.assert_ok(
            await self.call(
                "GET",
                self.api.api_stickers_list_and_manage,
                query={"soul_id": self.soul.soul_id},
            )
        )
        assert payload["builtin_send_enabled"] is False
        response = self.assert_error(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={
                    "action": "test_send",
                    "soul_id": self.soul.soul_id,
                    "sticker_id": sticker_id,
                    "umo": "webchat:FriendMessage:1",
                },
            )
        )
        assert "已废弃" in response["message"]

    async def test_unknown_action_and_missing_umo(self):
        self.assert_error(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={"action": "nope", "soul_id": self.soul.soul_id},
            )
        )
        self.assert_error(
            await self.call(
                "POST",
                self.api.api_stickers_list_and_manage,
                body={"action": "test_send", "soul_id": self.soul.soul_id},
            )
        )


if __name__ == "__main__":
    unittest.main()
