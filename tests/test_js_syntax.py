"""Optional front-end syntax check: ``node --check views/console/*.js``.

The front-end is a build-less classic-script AstrBot Plugin Page; ``node --check``
catches syntax errors without any npm dependency.  The whole test is skipped when
the ``node`` binary is not available on the machine.
"""

import glob
import os
import re
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONSOLE_DIR = os.path.join(PROJECT_ROOT, "views", "console")

NODE = shutil.which("node")


class TestFrontendSyntax(unittest.TestCase):
    @unittest.skipUnless(NODE, "node is not installed; skipping JS syntax check")
    def test_console_js_files_pass_node_check(self):
        js_files = sorted(glob.glob(os.path.join(CONSOLE_DIR, "*.js")))
        assert js_files, "no JavaScript files found under views/console"
        failures = []
        for path in js_files:
            result = subprocess.run(
                [NODE, "--check", path],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                failures.append(
                    "%s\n%s" % (os.path.basename(path), (result.stderr or "").strip())
                )
        assert failures == [], "\n\n".join(failures)

    def test_sidebar_groups_pages_under_expected_sections(self):
        """侧栏分组：角色行为（冲浪 / 动态 / 表情包）归入「行为」，不再混进「角色」。

        NAV_CONFIG 是侧栏唯一真源；每个 PAGE_META 页面必须恰好出现一次，
        避免未命名分组把「关系 / 记忆 / 冲浪」错误地挂在「角色」标题下。
        """
        with open(os.path.join(CONSOLE_DIR, "app.js"), "r", encoding="utf-8") as handle:
            source = handle.read()

        nav_match = re.search(r"var NAV_CONFIG = \[(.*?)\];", source, re.S)
        assert nav_match, "NAV_CONFIG not found in app.js"
        groups = []
        for label, pages in re.findall(
            r'\{\s*(?:label:\s*"([^"]+)",\s*)?pages:\s*\[([^\]]*)\]\s*\}',
            nav_match.group(1),
        ):
            groups.append((label, re.findall(r'"([^"]+)"', pages)))

        assert [label for label, _ in groups] == ["运行", "角色", "行为", "系统"]
        mapping = {label: pages for label, pages in groups}
        assert mapping["运行"] == ["overview", "schedule"]
        assert mapping["角色"] == ["character", "relations", "memory"]
        assert mapping["行为"] == ["surfing", "moments", "stickers"]
        assert mapping["系统"] == ["models", "sessions", "settings"]

        meta_match = re.search(r"var PAGE_META = \{(.*?)\n  \};", source, re.S)
        assert meta_match, "PAGE_META not found in app.js"
        known_pages = set(
            re.findall(r"^\s*(\w+): \{ title:", meta_match.group(1), re.M)
        )
        flattened = [page for _, pages in groups for page in pages]
        assert len(flattened) == len(set(flattened)), "duplicate page in NAV_CONFIG"
        assert set(flattened) == known_pages

    def test_settings_page_has_a_single_save_action(self):
        """设置页只保留顶栏一个「保存修改」，不再渲染底部重复保存栏。"""
        with open(
            os.path.join(CONSOLE_DIR, "page-settings.js"), "r", encoding="utf-8"
        ) as handle:
            source = handle.read()
        assert "settings-savebar" not in source
        assert source.count('type="button" data-action="save-settings"') == 1
        with open(
            os.path.join(CONSOLE_DIR, "style.css"), "r", encoding="utf-8"
        ) as handle:
            css = handle.read()
        assert ".settings-savebar" not in css

    def test_relations_platform_options_only_use_current_soul_bindings(self):
        """用户详情的平台下拉不能列出当前角色未绑定的机器人接口。"""
        with open(
            os.path.join(CONSOLE_DIR, "page-relations.js"), "r", encoding="utf-8"
        ) as handle:
            source = handle.read()
        match = re.search(r"function knownPlatformIds\(app\) \{(.*?)\n  \}", source, re.S)
        assert match, "knownPlatformIds not found"
        body = match.group(1)
        assert "currentSoul" in body
        assert "bound_platforms" in body
        assert "knownUmos" not in body
        assert "umoBindings" not in body

    def test_memory_user_filter_is_scoped_to_current_soul(self):
        """记忆页的用户筛选必须按当前角色请求 users/list，不能拉全局用户。"""
        with open(
            os.path.join(CONSOLE_DIR, "page-memory.js"), "r", encoding="utf-8"
        ) as handle:
            source = handle.read()
        match = re.search(
            r"async function fetchUsers\(app\) \{(.*?)\n  \}", source, re.S
        )
        assert match, "fetchUsers not found"
        body = match.group(1)
        assert "soulId()" in body
        assert "soul_id" in body
        assert 'apiGet("users/list", {})' not in body

    def test_index_html_scripts_exist(self):
        index_path = os.path.join(CONSOLE_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as handle:
            html = handle.read()
        expected = [
            "icons.js",
            "charts.js",
            "app.js",
            "page-overview.js",
            "page-schedule.js",
            "page-character.js",
            "page-relations.js",
            "page-memory.js",
            "page-surfing.js",
            "page-moments.js",
            "page-stickers.js",
            "page-models.js",
            "page-sessions.js",
            "page-settings.js",
        ]
        for script in expected:
            assert script in html, script
            assert os.path.isfile(os.path.join(CONSOLE_DIR, script)), script
        # load order: shared shell files before page modules
        assert html.index("app.js") < html.index("page-overview.js")


if __name__ == "__main__":
    unittest.main()
