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
import tempfile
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

    def test_settings_search_filters_without_reloading_page(self):
        """搜索输入只局部重绘字段，不能调用 render / 重新加载设置或重建输入框。"""
        with open(
            os.path.join(CONSOLE_DIR, "page-settings.js"), "r", encoding="utf-8"
        ) as handle:
            source = handle.read()
        assert "function refreshSearchResults(container)" in source
        assert 'main.innerHTML = sectionHtml();' in source
        assert 'S.search = target.value || "";\n        render(container, app);' not in source

    @unittest.skipUnless(NODE, "node is not installed; skipping settings search behaviour check")
    def test_settings_search_keeps_focus_and_unsaved_edits(self):
        """用轻量 DOM 桩执行 page-settings.js：搜索不请求后端、不丢草稿、保留搜索框。"""
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");
const data = {
  sections: [
    {
      id: "schedule",
      title: "运行节奏",
      icon: "calendar",
      description: "desc",
      fields: [
        { key: "cat_setting", label: "猫猫设置", hint: "猫猫说明", type: "int", value: 1, default: 1, advanced: false },
        { key: "dog_setting", label: "狗狗设置", hint: "狗狗说明", type: "int", value: 2, default: 2, advanced: false },
        { key: "adv_setting", label: "高级设置", hint: "隐藏项", type: "int", value: 3, default: 3, advanced: true }
      ]
    }
  ]
};
let apiGetCalls = 0;
const app = {
  async apiGet(path) {
    apiGetCalls += 1;
    if (path !== "settings/get") throw new Error("unexpected apiGet " + path);
    return JSON.parse(JSON.stringify(data));
  },
  async apiPost() { return {}; },
  async confirm() { return false; },
  toast() {},
  _renderTopbarIcons() {},
  consumeSettingsSection() { return ""; }
};
const mainEl = { innerHTML: "" };
const container = {
  innerHTML: "",
  querySelector(sel) { return sel === ".settings-main" ? mainEl : null; },
  querySelectorAll() { return []; },
  closest() { return null; }
};
const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  document: { createElement() { return { innerHTML: "", querySelector() { return null; }, firstChild: null }; } },
  window: {}
};
sandbox.window = sandbox;
sandbox.window.OY_ESC = function (s) { return String(s == null ? "" : s); };
sandbox.window.icon = function () { return ""; };
vm.createContext(sandbox);
vm.runInContext(src, sandbox);
(async () => {
  const page = sandbox.window.OY_PAGES.settings;
  await page.render(container, app);
  if (apiGetCalls !== 1) throw new Error("initial apiGetCalls=" + apiGetCalls);
  // 先改一个字段但未保存
  container.oninput({
    target: {
      getAttribute(name) {
        if (name === "data-key") return "cat_setting";
        if (name === "data-section") return "schedule";
        return null;
      },
      type: "number",
      value: "9"
    }
  });
  // 输入搜索词
  const searchInput = {
    type: "search",
    value: "猫猫",
    getAttribute(name) { return name === "data-role" ? "settings-search" : null; }
  };
  container.oninput({ target: searchInput });
  if (apiGetCalls !== 1) throw new Error("search reloaded data: apiGetCalls=" + apiGetCalls);
  if (container.innerHTML.indexOf("加载运行配置") >= 0) throw new Error("search replaced container with loading state");
  if (mainEl.innerHTML.indexOf("猫猫设置") < 0) throw new Error("filtered result missing cat field");
  if (mainEl.innerHTML.indexOf("狗狗设置") >= 0) throw new Error("filtered result still has dog field");
  if (!mainEl.innerHTML.includes('value="9"')) throw new Error("unsaved draft lost");
  if (searchInput.value !== "猫猫") throw new Error("search input value changed");
  process.stdout.write("SETTINGS_SEARCH_OK");
})().catch((err) => { console.error(String((err && err.stack) || err)); process.exit(1); });
"""
        fd, path = tempfile.mkstemp(suffix=".js")
        try:
            os.write(fd, harness.encode("utf-8"))
            os.close(fd)
            result = subprocess.run(
                [NODE, path, os.path.join(CONSOLE_DIR, "page-settings.js")],
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            os.unlink(path)
        assert result.returncode == 0, result.stderr
        assert "SETTINGS_SEARCH_OK" in result.stdout, result.stdout

    @unittest.skipUnless(NODE, "node is not installed; skipping settings global search behaviour check")
    def test_settings_search_is_global_across_all_sections(self):
        """搜索跨越所有设置分组，保留草稿，点击分组退出搜索。"""
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");
const data = {
  sections: [
    {
      id: "schedule",
      title: "运行节奏",
      icon: "calendar",
      description: "日程与节拍",
      fields: [
        { key: "cat_setting", label: "猫猫设置", hint: "猫猫说明", type: "int", value: 1, default: 1, advanced: false }
      ]
    },
    {
      id: "memory",
      title: "记忆与上下文",
      icon: "memory",
      description: "记忆预算",
      fields: [
        { key: "dog_setting", label: "狗狗设置", hint: "跨分组条目", type: "int", value: 2, default: 2, advanced: false },
        { key: "fish_setting", label: "鱼鱼设置", hint: "高级条目", type: "int", value: 3, default: 3, advanced: true }
      ]
    }
  ]
};
let apiGetCalls = 0;
const app = {
  async apiGet(path) {
    apiGetCalls += 1;
    if (path !== "settings/get") throw new Error("unexpected apiGet " + path);
    return JSON.parse(JSON.stringify(data));
  },
  async apiPost() { return {}; },
  async confirm() { return false; },
  toast() {},
  _renderTopbarIcons() {},
  consumeSettingsSection() { return ""; }
};
const mainEl = { innerHTML: "" };
const tabsEl = { innerHTML: "" };
const container = {
  innerHTML: "",
  querySelector(sel) {
    if (sel === ".settings-main") return mainEl;
    if (sel === ".settings-tabs") return tabsEl;
    return null;
  },
  querySelectorAll() { return []; },
  closest() { return null; }
};
const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  document: { createElement() { return { innerHTML: "", querySelector() { return null; }, firstChild: null }; } },
  window: {}
};
sandbox.window = sandbox;
sandbox.window.OY_ESC = function (s) { return String(s == null ? "" : s); };
sandbox.window.icon = function () { return ""; };
vm.createContext(sandbox);
vm.runInContext(src, sandbox);
(async () => {
  const page = sandbox.window.OY_PAGES.settings;
  await page.render(container, app);
  if (apiGetCalls !== 1) throw new Error("initial apiGetCalls=" + apiGetCalls);
  if (container.innerHTML.indexOf("猫猫设置") < 0) throw new Error("active section not rendered");
  if (container.innerHTML.indexOf("狗狗设置") >= 0) throw new Error("non-active section rendered before search");
  // 先改一个字段草稿
  container.oninput({
    target: {
      getAttribute(name) {
        if (name === "data-key") return "cat_setting";
        if (name === "data-section") return "schedule";
        return null;
      },
      type: "number",
      value: "9"
    }
  });
  const searchInput = {
    type: "search",
    value: "狗狗",
    getAttribute(name) { return name === "data-role" ? "settings-search" : null; }
  };
  container.oninput({ target: searchInput });
  if (apiGetCalls !== 1) throw new Error("global search reloaded data");
  if (mainEl.innerHTML.indexOf("狗狗设置") < 0) throw new Error("global search missed other section field");
  if (mainEl.innerHTML.indexOf("猫猫设置") >= 0) throw new Error("global search showed non-matching field");
  if (mainEl.innerHTML.indexOf("全局搜索") < 0) throw new Error("global search summary missing");
  if (mainEl.innerHTML.indexOf("记忆与上下文") < 0) throw new Error("global search section title missing");
  if (mainEl.innerHTML.indexOf("鱼鱼设置") >= 0) throw new Error("advanced non-matching field shown");
  // 分组标题也参与检索：搜「记忆」应命中该组所有条目
  searchInput.value = "记忆";
  container.oninput({ target: searchInput });
  if (mainEl.innerHTML.indexOf("狗狗设置") < 0 || mainEl.innerHTML.indexOf("鱼鱼设置") < 0) {
    throw new Error("section title search did not include all section fields");
  }
  // 回到字段搜索，未保存草稿仍在
  searchInput.value = "猫猫";
  container.oninput({ target: searchInput });
  if (!mainEl.innerHTML.includes('value="9"')) throw new Error("unsaved draft lost during global search");
  if (searchInput.value !== "猫猫") throw new Error("search input value changed");
  // 点击分组 Tab 退出搜索并切到该组
  const actionEl = {
    getAttribute(name) {
      if (name === "data-action") return "select-section";
      if (name === "data-section") return "memory";
      return null;
    }
  };
  container.onclick({ target: { closest() { return actionEl; } } });
  if (container.innerHTML.indexOf("狗狗设置") < 0) throw new Error("tab click did not switch section");
  if (container.innerHTML.indexOf("settings-search-summary") >= 0) throw new Error("tab click did not clear search");
  if (container.innerHTML.indexOf('data-role="settings-search"') < 0 || container.innerHTML.indexOf('value=""') < 0) {
    throw new Error("tab click did not reset search input");
  }
  process.stdout.write("SETTINGS_GLOBAL_SEARCH_OK");
})().catch((err) => { console.error(String((err && err.stack) || err)); process.exit(1); });
"""
        fd, path = tempfile.mkstemp(suffix=".js")
        try:
            os.write(fd, harness.encode("utf-8"))
            os.close(fd)
            result = subprocess.run(
                [NODE, path, os.path.join(CONSOLE_DIR, "page-settings.js")],
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            os.unlink(path)
        assert result.returncode == 0, result.stderr
        assert "SETTINGS_GLOBAL_SEARCH_OK" in result.stdout, result.stdout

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

    def test_models_page_uses_configured_models_and_moves_threshold_to_settings(self):
        """模型页只能从 AstrBot 已配置模型中选择；决策阈值只在设置页配置。"""
        with open(
            os.path.join(CONSOLE_DIR, "page-models.js"), "r", encoding="utf-8"
        ) as handle:
            source = handle.read()
        # 不再远程拉取候选 / 不再提供自由输入模型名
        assert "DECISION_MODEL_SUGGESTIONS" not in source
        assert 'data-action="pull-models"' not in source
        assert 'data-action="pick-model"' not in source
        assert "手动输入模型名" not in source
        # 决策判断阈值不再出现在模型页
        assert "data-decision-field" not in source
        assert "decision-threshold-value" not in source
        assert "回复阈值" not in source or "设置 → 读空气与防抖" in source
        # 模型字段由按源加载的已配置模型下拉渲染
        assert "models/list" in source
        assert "sourceModels" in source
        assert "isConfiguredModel" in source
        assert 'data-model-field="model"' in source
        assert "<select" in source
        # 后端设置页含判断模型回复阈值字段（阈值唯一真源）
        with open(
            os.path.join(PROJECT_ROOT, "core", "config_manager.py"),
            "r",
            encoding="utf-8",
        ) as handle:
            config_source = handle.read()
        assert "decision_reply_threshold" in config_source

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
