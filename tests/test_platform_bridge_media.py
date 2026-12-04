"""Regression tests for ``PlatformBridge`` message-component sending.

Background: AstrBot's ``MessageChain.message()`` is a **text helper** that wraps
its argument in ``Plain(...)``.  Passing an ``Image`` / ``Video`` / ``Record``
component raises a pydantic ``ValidationError`` (str type expected), so the old
``_append_to_chain`` implementation made every local-file / cover-image send
silently fail.  These tests freeze the corrected contract:

1. components are appended to ``chain.chain`` directly;
2. strings still go through ``message()`` and degrade to ``Plain`` if needed;
3. ``send_image_message(..., from_file=True)`` sends exactly one ``Image``;
4. a platform that returns ``False`` (unknown UMO / unsupported) is reported as
   a failed send instead of being treated as success.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import load_plugin_modules  # noqa: E402

mods = load_plugin_modules()
platform_bridge = mods.platform_bridge


class _PydanticLikeError(ValueError):
    """Mimics AstrBot's pydantic ``ValidationError`` for non-str components."""


class _FakeChain:
    def __init__(self):
        self.chain = []

    def message(self, item):
        if not isinstance(item, str):
            raise _PydanticLikeError("str type expected (type=type_error.str)")
        self.chain.append(item)


class _FakeComponent:
    def __init__(self, name="component"):
        self.name = name


class _FakeContext:
    def __init__(self, result=True, raises=None):
        self.result = result
        self.raises = raises
        self.sent = []

    async def send_message(self, umo, chain):
        if self.raises is not None:
            raise self.raises
        self.sent.append((umo, chain))
        return self.result


class TestAppendToChain(unittest.TestCase):
    def test_component_is_appended_to_chain_list(self):
        chain = _FakeChain()
        component = _FakeComponent("image")
        platform_bridge.PlatformBridge._append_to_chain(chain, component)
        assert chain.chain == [component]

    def test_text_still_uses_message_helper(self):
        chain = _FakeChain()
        platform_bridge.PlatformBridge._append_to_chain(chain, "hello")
        assert chain.chain == ["hello"]

    def test_text_falls_back_to_plain_when_message_raises(self):
        class _BrokenChain:
            def __init__(self):
                self.chain = []

            def message(self, item):
                raise RuntimeError("unsupported")

        chain = _BrokenChain()
        platform_bridge.PlatformBridge._append_to_chain(chain, "hi")
        assert len(chain.chain) == 1
        assert chain.chain[0].text == "hi"

    def test_exotic_chain_without_list_still_raises(self):
        class _NoListChain:
            def message(self, item):
                raise AttributeError("no message")

        with self.assertRaises(TypeError):
            platform_bridge.PlatformBridge._append_to_chain(
                _NoListChain(), _FakeComponent()
            )


class TestSendComponents(unittest.IsolatedAsyncioTestCase):
    async def test_send_image_from_file_appends_component_not_text(self):
        context = _FakeContext(result=True)
        bridge = platform_bridge.PlatformBridge(context)
        old_chain_cls = platform_bridge.MessageChain
        platform_bridge.MessageChain = _FakeChain
        try:
            sent = await bridge.send_image_message(
                "aiocqhttp:FriendMessage:1", "/tmp/sticker.png", from_file=True
            )
        finally:
            platform_bridge.MessageChain = old_chain_cls
        assert sent is True
        assert len(context.sent) == 1
        chain = context.sent[0][1]
        assert len(chain.chain) == 1
        component = chain.chain[0]
        assert type(component).__name__ == "Image"
        # The local file path is preserved by Image.fromFileSystem / Image(file=...).
        assert str(getattr(component, "file", "") or "").endswith("sticker.png")

    async def test_platform_not_found_returns_false(self):
        context = _FakeContext(result=False)
        bridge = platform_bridge.PlatformBridge(context)
        old_chain_cls = platform_bridge.MessageChain
        platform_bridge.MessageChain = _FakeChain
        try:
            sent = await bridge.send_image_message(
                "unknown:FriendMessage:x", "/tmp/sticker.png", from_file=True
            )
        finally:
            platform_bridge.MessageChain = old_chain_cls
        assert sent is False

    async def test_send_exception_returns_false(self):
        context = _FakeContext(raises=RuntimeError("boom"))
        bridge = platform_bridge.PlatformBridge(context)
        old_chain_cls = platform_bridge.MessageChain
        platform_bridge.MessageChain = _FakeChain
        try:
            sent = await bridge.send_image_message(
                "aiocqhttp:FriendMessage:1", "/tmp/sticker.png", from_file=True
            )
        finally:
            platform_bridge.MessageChain = old_chain_cls
        assert sent is False

    def test_local_image_builder_returns_component(self):
        component = platform_bridge.PlatformBridge.build_local_image(
            "/tmp/sticker.png"
        )
        assert component is not None
        assert str(getattr(component, "file", "") or "").endswith("sticker.png")


if __name__ == "__main__":
    unittest.main()
