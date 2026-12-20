/**
 * OnlyYou Plugin Pages — 表情包页 (`views/console/page-stickers.js`)
 *
 * 按角色隔离的表情包图库管理（上传 / 情绪标注 / AI 识图 / 启停 / 删除 / 测试发送）。
 *
 * 数据源：
 *   GET  `stickers/list_and_manage?soul_id=` →
 *        { soul_id, stickers_enabled, stickers: [{id, emotion, meaning, tags, enabled,
 *          use_count, last_used_at, created_at, last_used_text, created_at_text,
 *          mime_type, file_size, preview, preview_omitted, missing, has_embedding}],
 *          stats: {total, enabled, disabled, use_count, emotion_count,
 *                  emotions: [{emotion, count}]},
 *          known_umos: [{umo, bound_soul_id, window_messages, is_l3_private}],
 *          max_file_mb, trigger_mode, send_probability, cooldown_seconds,
 *          allow_in_busy, recent_avoid_count, inject_max_items }
 *   POST `stickers/list_and_manage` { action, soul_id, ... } →
 *        toggle_enabled {enabled}          → 完整列表 payload
 *        upload {items:[{data_url,emotion,meaning,tags}]} → payload + created/errors
 *        update {sticker_id, emotion|meaning|tags|enabled} → payload + sticker
 *        delete / batch_delete {sticker_id|sticker_ids}   → payload
 *        batch_toggle {sticker_ids, enabled}              → payload
 *        ai_tag {data_url|sticker_id, apply, overwrite}   → payload + emotion/meaning/tags
 *        preview {sticker_id}              → {preview}
 *        test_send {sticker_id, umo}       → ok/error
 *
 * 注册：window.OY_PAGES.stickers = { id, title, icon, render(container, ctx), destroy() }
 */
(function () {
  "use strict";

  var API_ENDPOINT = "stickers/list_and_manage";
  var QUICK_EMOTIONS = [
    "开心",
    "大笑",
    "无语",
    "委屈",
    "生气",
    "震惊",
    "害羞",
    "贴贴",
    "嘲讽",
    "加油",
    "晚安",
    "摸鱼"
  ];
  var ALLOWED_MIME = ["image/png", "image/jpeg", "image/gif", "image/webp"];
  var AI_CONCURRENCY = 2;

  var S = {
    app: null,
    container: null,
    destroyed: false,
    loaded: false,
    busy: false,
    /* payload */
    enabled: true,
    builtinSendEnabled: false,
    stickers: [],
    stats: {},
    knownUmos: [],
    maxFileMb: 5,
    triggerMode: "tool_call",
    sendProbability: 60,
    cooldownSeconds: 60,
    allowInBusy: false,
    /* filters */
    emotion: "",
    status: "all",
    query: "",
    /* batch management */
    batchMode: false,
    selected: {},
    aiProgress: null,
    /* upload modal queue */
    uploadItems: [],
    uploadSeq: 0,
    uploadBusy: false,
    uploadProgress: { done: 0, total: 0 }
  };

  /* ------------------------------------------------------------------ *
   * 工具
   * ------------------------------------------------------------------ */
  function esc(str) {
    if (window.OY_ESC) return window.OY_ESC(str);
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function icon(name, size) {
    return typeof window.icon === "function" ? window.icon(name, size || 16) : "";
  }

  function num(value, fallback) {
    var n = Number(value);
    return isFinite(n) ? n : fallback || 0;
  }

  function soulId() {
    return (S.app && S.app.state && S.app.state.currentSoulId) || "";
  }

  function bytesText(value) {
    var bytes = num(value, 0);
    if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + " MB";
    if (bytes >= 1024) return Math.round(bytes / 1024) + " KB";
    return bytes + " B";
  }

  function modeLabel(mode) {
    if (mode === "tool_call") return "Agent 工具调用";
    return mode === "post_match" ? "后置自动匹配" : "主模型内联标签";
  }

  function triggerModeHint(mode) {
    if (mode === "tool_call") {
      return "当前为「Agent 工具调用」模式：模型会按需调用 onlyyou_send_sticker 发图，兼容流式输出，也不会泄露 [表情:xxx] 标记；可用性仍受下方发送概率 / 冷却 / 繁忙时段开关约束。";
    }
    if (mode === "post_match") {
      return "当前为「后置自动匹配」模式：文字回复发出后再按语义补一张图，兼容流式输出，但需要配置 Embedding 或决策模型。";
    }
    return "当前为「主模型内联标签」旧版模式：模型在回复末尾写 [表情:标签]，由插件替换成图片；流式输出回合会自动停用。建议切换到 Agent 工具调用。";
  }

  function findSticker(id) {
    var key = String(id);
    for (var i = 0; i < S.stickers.length; i++) {
      if (String(S.stickers[i].id) === key) return S.stickers[i];
    }
    return null;
  }

  function applyPayload(data) {
    if (!data || typeof data !== "object") return;
    if (data.stickers) S.stickers = data.stickers;
    if (data.stats) S.stats = data.stats;
    if (data.known_umos) S.knownUmos = data.known_umos;
    if (data.stickers_enabled !== undefined) S.enabled = data.stickers_enabled !== false;
    if (data.builtin_send_enabled !== undefined) {
      S.builtinSendEnabled = !!data.builtin_send_enabled;
    }
    if (data.max_file_mb !== undefined) S.maxFileMb = num(data.max_file_mb, 5);
    if (data.trigger_mode) S.triggerMode = String(data.trigger_mode);
    if (data.send_probability !== undefined) {
      S.sendProbability = num(data.send_probability, 60);
    }
    if (data.cooldown_seconds !== undefined) {
      S.cooldownSeconds = num(data.cooldown_seconds, 60);
    }
    if (data.allow_in_busy !== undefined) S.allowInBusy = !!data.allow_in_busy;
    var existing = {};
    S.stickers.forEach(function (item) {
      existing[String(item.id)] = true;
    });
    Object.keys(S.selected).forEach(function (key) {
      if (!existing[key]) delete S.selected[key];
    });
    S.loaded = true;
  }

  async function loadData(app) {
    var data = await app.apiGet(API_ENDPOINT, { soul_id: soulId() });
    applyPayload(data);
  }

  async function reload(app, keepToast) {
    try {
      await loadData(app);
      if (!keepToast) paint();
    } catch (err) {
      if (S.destroyed) return;
      app.toast("刷新表情包失败：" + (err.message || err), true);
    }
  }

  function selectedIds() {
    return Object.keys(S.selected)
      .filter(function (key) {
        return S.selected[key];
      })
      .map(function (key) {
        return Number(key);
      })
      .filter(function (value) {
        return value > 0;
      });
  }

  function filteredStickers() {
    var keyword = String(S.query || "").trim().toLowerCase();
    return S.stickers.filter(function (item) {
      if (S.status === "enabled" && !item.enabled) return false;
      if (S.status === "disabled" && item.enabled) return false;
      if (S.emotion && String(item.emotion || "") !== S.emotion) return false;
      if (!keyword) return true;
      var haystack = [
        item.emotion,
        item.meaning,
        (item.tags || []).join(" "),
        item.mime_type,
        item.id
      ]
        .join(" ")
        .toLowerCase();
      return haystack.indexOf(keyword) >= 0;
    });
  }

  /* ------------------------------------------------------------------ *
   * HTML：页面头 + 控制栏
   * ------------------------------------------------------------------ */
  function pageHeadHtml() {
    return (
      '<div class="page-head"><h1 class="page-title">' +
      icon("sticker", 18) +
      "表情包" +
      '<span class="tag tag-warn">已废弃</span></h1>' +
      '<div class="page-head-actions">' +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="open-settings">' +
      icon("sliders", 13) +
      "发送设置</button>" +
      "</div></div>"
    );
  }

  function deprecatedBannerHtml() {
    var enabled = S.builtinSendEnabled === true;
    return (
      '<div class="deprecated-banner" role="note">' +
      icon("alert", 16) +
      '<div class="deprecated-banner-main">' +
      '<div class="deprecated-banner-title">内置表情包发送已废弃（默认关闭）</div>' +
      '<div class="deprecated-banner-desc">推荐改用 AstrBot 插件市场的「表情包管理器」（astrbot_plugin_meme_manager）。图库仍可上传、整理与 AI 标注；' +
      (enabled
        ? "当前旧版发送总开关为<strong>开启</strong>状态，请避免同时启用表情包管理器的自动配图，以免重复发送。"
        : "旧版发送总开关当前<strong>关闭</strong>，不会注入表情清单、不会调用 onlyyou_send_sticker，也不做内联 / 后置配图。") +
      "</div></div>" +
      '<button class="btn btn-ghost btn-sm deprecated-banner-action" type="button" data-action="open-settings">' +
      icon("sliders", 13) +
      "去设置</button>" +
      "</div>"
    );
  }

  function controlCardHtml() {
    var stats = S.stats || {};
    var on = S.enabled !== false;
    return (
      '<div class="card sticker-control"><div class="card-body tight">' +
      '<div class="sticker-control-top">' +
      '<label class="switch-row is-clickable" data-tip="表情包总开关按当前角色独立保存">' +
      '<div class="switch-row-text">' +
      '<span class="switch-row-title">启用该角色的表情包发送</span>' +
      '<span class="switch-row-desc">关闭后不再向该角色的回复注入表情清单，也不会配图；图库仍可继续管理。</span>' +
      "</div>" +
      '<span class="switch"><input type="checkbox" data-role="stickers-enabled"' +
      (on ? " checked" : "") +
      ' /><span class="switch-track"></span></span>' +
      "</label>" +
      '<div class="row wrap" style="gap:8px">' +
      '<button class="btn btn-primary btn-sm" type="button" data-action="open-upload">' +
      icon("upload", 13) +
      "上传表情包</button>" +
      '<button class="btn btn-outline btn-sm" type="button" data-action="toggle-batch">' +
      icon("grid", 13) +
      (S.batchMode ? "退出批量管理" : "批量管理") +
      "</button>" +
      "</div></div>" +
      '<div class="row wrap mt-12" style="gap:6px">' +
      '<span class="tag ' +
      (S.builtinSendEnabled ? "tag-warn" : "tag-muted") +
      '">内置发送总开关 ' +
      (S.builtinSendEnabled ? "已开启" : "已关闭") +
      "</span>" +
      '<span class="tag tag-primary">启用 ' +
      esc(num(stats.enabled, 0)) +
      " / " +
      esc(num(stats.total, 0)) +
      " 张</span>" +
      '<span class="tag">情绪标签 ' +
      esc(num(stats.emotion_count, 0)) +
      " 种</span>" +
      '<span class="tag">累计发送 ' +
      esc(num(stats.use_count, 0)) +
      " 次</span>" +
      '<span class="tag" data-tip="设置 → 表情包">触发模式 ' +
      esc(modeLabel(S.triggerMode)) +
      "</span>" +
      '<span class="tag">发送概率 ' +
      esc(S.sendProbability) +
      "%</span>" +
      '<span class="tag">冷却 ' +
      esc(S.cooldownSeconds) +
      " 秒</span>" +
      '<span class="tag">单张上限 ' +
      esc(S.maxFileMb) +
      " MB</span>" +
      (S.allowInBusy ? '<span class="tag tag-muted">繁忙时段可发</span>' : "") +
      "</div>" +
      '<div class="text-xs muted mt-8">' +
      esc(triggerModeHint(S.triggerMode)) +
      "</div>" +
      "</div></div>"
    );
  }

  /* ------------------------------------------------------------------ *
   * HTML：筛选与批量工具条
   * ------------------------------------------------------------------ */
  function emotionChipsHtml() {
    var emotions = (S.stats && S.stats.emotions) || [];
    var chips =
      '<button class="chip' +
      (S.emotion === "" ? " is-active" : "") +
      '" type="button" data-action="filter-emotion" data-emotion="">全部</button>';
    emotions.forEach(function (entry) {
      chips +=
        '<button class="chip' +
        (S.emotion === entry.emotion ? " is-active" : "") +
        '" type="button" data-action="filter-emotion" data-emotion="' +
        esc(entry.emotion) +
        '">' +
        esc(entry.emotion) +
        '<span class="sticker-chip-count">' +
        esc(num(entry.count, 0)) +
        "</span></button>";
    });
    return '<div class="chip-row sticker-emotion-chips">' + chips + "</div>";
  }

  function statusSegmentsHtml() {
    var options = [
      { value: "all", label: "全部" },
      { value: "enabled", label: "已启用" },
      { value: "disabled", label: "已停用" }
    ];
    var html = '<div class="segmented sticker-status-filter">';
    options.forEach(function (option) {
      html +=
        '<button class="seg-btn' +
        (S.status === option.value ? " active" : "") +
        '" type="button" data-action="filter-status" data-status="' +
        option.value +
        '">' +
        option.label +
        "</button>";
    });
    return html + "</div>";
  }

  function toolbarHtml() {
    return (
      '<div class="card sticker-toolbar"><div class="card-body tight">' +
      '<div class="row-between wrap" style="gap:10px">' +
      emotionChipsHtml() +
      '<div class="row wrap" style="gap:8px">' +
      statusSegmentsHtml() +
      '<span class="sticker-search">' +
      icon("search", 13) +
      '<input class="input" type="search" data-role="sticker-search" placeholder="搜索情绪 / 含义 / 关键词" value="' +
      esc(S.query) +
      '" /></span>' +
      "</div></div>" +
      batchBarHtml() +
      "</div></div>"
    );
  }

  function batchBarHtml() {
    if (!S.batchMode) return "";
    var count = selectedIds().length;
    var progress = S.aiProgress
      ? '<span class="tag tag-primary" data-role="batch-ai-progress">✨ AI 标记中 ' +
        esc(num(S.aiProgress.done, 0)) +
        " / " +
        esc(num(S.aiProgress.total, 0)) +
        "</span>"
      : "";
    return (
      '<div class="sticker-batchbar mt-12">' +
      '<span class="sticker-batchbar-count">已选 ' +
      esc(count) +
      " " +
      '</span><div class="row wrap" style="gap:6px">' +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="select-all">全选</button>' +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="select-untagged">全选未填含义</button>' +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="clear-selection">清空选择</button>' +
      '<button class="btn btn-outline btn-sm" type="button" data-action="batch-ai"' +
      (count ? "" : " disabled") +
      ">" +
      icon("sparkles", 13) +
      "✨ AI 批量标记</button>" +
      '<button class="btn btn-outline btn-sm" type="button" data-action="batch-enable"' +
      (count ? "" : " disabled") +
      ">启用</button>" +
      '<button class="btn btn-outline btn-sm" type="button" data-action="batch-disable"' +
      (count ? "" : " disabled") +
      ">停用</button>" +
      '<button class="btn btn-danger btn-sm" type="button" data-action="batch-delete"' +
      (count ? "" : " disabled") +
      ">删除</button>" +
      progress +
      "</div></div>"
    );
  }

  /* ------------------------------------------------------------------ *
   * HTML：卡片墙
   * ------------------------------------------------------------------ */
  function cardThumbHtml(item) {
    if (item.missing) {
      return (
        '<div class="sticker-thumb-empty is-missing">' +
        icon("alert", 22) +
        "<span>原图丢失</span></div>"
      );
    }
    if (item.preview) {
      return (
        '<img class="sticker-thumb-img" src="' +
        esc(item.preview) +
        '" alt="' +
        esc(item.emotion || "表情包") +
        '" loading="lazy" />'
      );
    }
    return (
      '<button class="sticker-thumb-empty" type="button" data-action="load-preview" data-id="' +
      esc(item.id) +
      '" data-tip="' +
      esc(bytesText(item.file_size) + " · 点击加载预览") +
      '">' +
      icon("sticker", 22) +
      "<span>加载预览</span></button>"
    );
  }

  function tagsHtml(tags) {
    if (!tags || !tags.length) return "";
    return (
      '<div class="sticker-tags">' +
      tags
        .slice(0, 4)
        .map(function (tag) {
          return '<span class="tag tag-muted">' + esc(tag) + "</span>";
        })
        .join("") +
      "</div>"
    );
  }

  function cardHtml(item) {
    var isSelected = !!S.selected[String(item.id)];
    return (
      '<div class="sticker-card' +
      (item.enabled ? "" : " is-disabled") +
      (isSelected ? " is-selected" : "") +
      (S.batchMode ? " is-batch" : "") +
      '" data-id="' +
      esc(item.id) +
      '">' +
      '<div class="sticker-thumb">' +
      cardThumbHtml(item) +
      '<span class="sticker-emotion-badge">' +
      esc(item.emotion || "未分类") +
      "</span>" +
      (S.batchMode
        ? '<label class="sticker-select-box"><input type="checkbox" data-role="sticker-select" data-id="' +
          esc(item.id) +
          '"' +
          (isSelected ? " checked" : "") +
          " /></label>"
        : "") +
      "</div>" +
      '<div class="sticker-body">' +
      '<div class="row-between" style="gap:8px">' +
      '<span class="sticker-emotion">' +
      esc(item.emotion || "未分类") +
      "</span>" +
      '<label class="switch" data-tip="启用 / 停用该表情包">' +
      '<input type="checkbox" data-role="sticker-card-enabled" data-id="' +
      esc(item.id) +
      '"' +
      (item.enabled ? " checked" : "") +
      ' /><span class="switch-track"></span></label>' +
      "</div>" +
      '<div class="sticker-meaning' +
      (item.meaning ? "" : " is-empty") +
      '">' +
      esc(item.meaning || "还没有填写含义与适用语境") +
      "</div>" +
      tagsHtml(item.tags) +
      '<div class="sticker-meta">' +
      '<span>发送 ' +
      esc(num(item.use_count, 0)) +
      " 次</span>" +
      (item.last_used_text ? "<span>最近 " + esc(item.last_used_text) + "</span>" : "") +
      "<span>" +
      esc(bytesText(item.file_size)) +
      "</span>" +
      (item.has_embedding ? "<span>已向量化</span>" : "") +
      "</div>" +
      '<div class="sticker-card-actions">' +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="edit-sticker" data-id="' +
      esc(item.id) +
      '">' +
      icon("edit", 12) +
      "编辑</button>" +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="test-sticker" data-id="' +
      esc(item.id) +
      '">' +
      icon("message", 12) +
      "测试发送</button>" +
      '<button class="btn btn-ghost btn-sm sticker-danger-link" type="button" data-action="delete-sticker" data-id="' +
      esc(item.id) +
      '">' +
      icon("trash", 12) +
      "删除</button>" +
      "</div></div></div>"
    );
  }

  function gridHtml() {
    if (!S.stickers.length) {
      return (
        '<div class="card"><div class="empty">' +
        icon("sticker", 34) +
        '<div class="empty-title">还没有表情包</div>' +
        '<div class="empty-text">先上传几张常用表情包，再让 AI 帮你识别情绪与适用语境。</div>' +
        '<div class="row mt-12" style="justify-content:center">' +
        '<button class="btn btn-primary" type="button" data-action="open-upload">' +
        icon("upload", 14) +
        "上传第一批表情包</button></div>" +
        "</div></div>"
      );
    }
    var items = filteredStickers();
    if (!items.length) {
      return (
        '<div class="card"><div class="empty">' +
        icon("search", 30) +
        '<div class="empty-title">没有匹配的表情包</div>' +
        '<div class="empty-text">换个情绪标签或关键词试试。</div>' +
        "</div></div>"
      );
    }
    return (
      '<div class="sticker-grid" data-role="sticker-grid">' +
      items.map(cardHtml).join("") +
      "</div>"
    );
  }

  function errorHtml(err) {
    return (
      '<div class="page-head"><h1 class="page-title">' +
      icon("sticker", 18) +
      "表情包</h1></div>" +
      '<div class="card"><div class="empty">' +
      icon("alert", 32) +
      '<div class="empty-title">表情包加载失败</div>' +
      '<div class="empty-text">' +
      esc((err && (err.message || err)) || "未知错误") +
      "</div>" +
      '<div class="row mt-12"><button class="btn btn-outline" type="button" data-action="reload">重试</button></div>' +
      "</div></div>"
    );
  }

  async function retryLoad() {
    if (!S.app || !S.container || S.destroyed) return;
    S.container.innerHTML =
      '<div class="loading"><span class="spinner"></span><span>加载表情包…</span></div>';
    try {
      await loadData(S.app);
      paint();
    } catch (err) {
      if (S.destroyed) return;
      S.container.innerHTML = errorHtml(err);
    }
  }

  function pageHtml() {
    return (
      pageHeadHtml() +
      deprecatedBannerHtml() +
      controlCardHtml() +
      toolbarHtml() +
      '<div class="mt-16" data-role="sticker-grid-wrap">' +
      gridHtml() +
      "</div>"
    );
  }

  function paint() {
    if (!S.container || S.destroyed) return;
    S.container.innerHTML = pageHtml();
  }

  function paintToolbar() {
    if (!S.container || S.destroyed) return;
    var toolbar = S.container.querySelector(".sticker-toolbar");
    if (toolbar) toolbar.outerHTML = toolbarHtml();
    else paint();
  }

  function paintGrid() {
    if (!S.container || S.destroyed) return;
    var wrap = S.container.querySelector('[data-role="sticker-grid-wrap"]');
    if (!wrap) {
      paint();
      return;
    }
    wrap.innerHTML = gridHtml();
  }

  function updateBatchProgress() {
    if (!S.container || S.destroyed) return;
    var existing = S.container.querySelector('[data-role="batch-ai-progress"]');
    if (!S.aiProgress) {
      if (existing && existing.parentNode) existing.parentNode.removeChild(existing);
      return;
    }
    var text =
      "✨ AI 标记中 " + num(S.aiProgress.done, 0) + " / " + num(S.aiProgress.total, 0);
    if (existing) {
      existing.textContent = text;
    } else {
      var bar = S.container.querySelector(".sticker-batchbar .row");
      if (bar) {
        var span = document.createElement("span");
        span.className = "tag tag-primary";
        span.setAttribute("data-role", "batch-ai-progress");
        span.textContent = text;
        bar.appendChild(span);
      }
    }
  }

  /* ------------------------------------------------------------------ *
   * 上传弹窗
   * ------------------------------------------------------------------ */
  function uploadItemHtml(item, index) {
    var status = "";
    if (item.aiBusy) {
      status = '<span class="sticker-upload-status">✨ 识别中…</span>';
    } else if (item.error) {
      status = '<span class="sticker-upload-status is-error">' + esc(item.error) + "</span>";
    } else if (item.aiDone) {
      status = '<span class="sticker-upload-status is-done">✨ 已标记</span>';
    }
    var chips = QUICK_EMOTIONS.map(function (emotion) {
      return (
        '<button class="chip chip-xs' +
        (item.emotion === emotion ? " is-active" : "") +
        '" type="button" data-action="quick-emotion" data-index="' +
        index +
        '" data-emotion="' +
        esc(emotion) +
        '">' +
        esc(emotion) +
        "</button>"
      );
    }).join("");
    return (
      '<div class="sticker-upload-item" data-index="' +
      index +
      '">' +
      '<div class="sticker-upload-thumb"><img src="' +
      esc(item.dataUrl) +
      '" alt="' +
      esc(item.name) +
      '" /></div>' +
      '<div class="sticker-upload-fields">' +
      '<div class="row-between" style="gap:8px">' +
      '<span class="text-xs muted sticker-upload-name" data-tip="' +
      esc(item.name) +
      '">' +
      esc(item.name) +
      " · " +
      esc(bytesText(item.size)) +
      "</span>" +
      status +
      "</div>" +
      '<input class="input mt-6" type="text" data-role="upload-emotion" data-index="' +
      index +
      '" maxlength="16" placeholder="情绪标签（如 无语 / 开心）" value="' +
      esc(item.emotion || "") +
      '" />' +
      '<div class="sticker-quick-chips">' +
      chips +
      "</div>" +
      '<textarea class="textarea mt-6" rows="2" data-role="upload-meaning" data-index="' +
      index +
      '" maxlength="200" placeholder="含义与适用语境，如：表面笑嘻嘻其实很无语，适合吐槽对方犯蠢时发">' +
      esc(item.meaning || "") +
      "</textarea>" +
      '<input class="input mt-6" type="text" data-role="upload-tags" data-index="' +
      index +
      '" placeholder="补充关键词，用逗号分隔（如：翻白眼, 离谱）" value="' +
      esc((item.tags || []).join("，")) +
      '" />' +
      "</div>" +
      '<div class="sticker-upload-side">' +
      '<button class="btn btn-outline btn-sm" type="button" data-action="ai-one" data-index="' +
      index +
      '"' +
      (item.aiBusy ? " disabled" : "") +
      ">" +
      icon("sparkles", 12) +
      "AI 标记</button>" +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="remove-upload" data-index="' +
      index +
      '">移除</button>' +
      "</div></div>"
    );
  }

  function uploadQueueHtml() {
    if (!S.uploadItems.length) {
      return (
        '<div class="sticker-upload-empty">' +
        icon("sticker", 26) +
        "<span>还没有选择图片。拖拽或点上方选择文件，可一次选多张。</span></div>"
      );
    }
    return S.uploadItems.map(uploadItemHtml).join("");
  }

  function uploadModalHtml() {
    return (
      '<div class="sticker-uploader">' +
      '<div class="sticker-dropzone" data-role="sticker-dropzone">' +
      icon("upload", 26) +
      '<div class="sticker-dropzone-title">拖拽图片到这里，或' +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="pick-files">选择文件</button></div>' +
      '<div class="field-help">支持 PNG / JPG / GIF / WebP，单张 ≤ ' +
      esc(S.maxFileMb) +
      " MB；GIF 按原始二进制上传，完整保留动图。</div>" +
      '<input type="file" accept="image/png,image/jpeg,image/gif,image/webp" multiple data-role="sticker-file-input" hidden />' +
      "</div>" +
      '<div class="sticker-upload-toolbar">' +
      '<span class="text-xs muted" data-role="upload-progress">共 ' +
      esc(S.uploadItems.length) +
      " 张</span>" +
      '<div class="row wrap" style="gap:6px">' +
      '<input class="input sticker-unify-input" type="text" maxlength="16" data-role="unified-emotion" placeholder="统一情绪标签" />' +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="apply-unified-emotion"' +
      (S.uploadItems.length ? "" : " disabled") +
      ">应用到全部</button>" +
      '<button class="btn btn-outline btn-sm" type="button" data-action="ai-batch-upload"' +
      (S.uploadItems.length ? "" : " disabled") +
      ">" +
      icon("sparkles", 13) +
      "✨ AI 批量标记</button>" +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="clear-upload"' +
      (S.uploadItems.length ? "" : " disabled") +
      ">清空</button></div></div>" +
      '<div class="sticker-upload-queue" data-role="upload-queue">' +
      uploadQueueHtml() +
      "</div></div>"
    );
  }

  function updateUploadProgress(text) {
    if (!S.uploadModalBody) return;
    var el = S.uploadModalBody.querySelector('[data-role="upload-progress"]');
    if (!el) return;
    if (text) {
      el.textContent = text;
      return;
    }
    if (S.uploadBusy) {
      el.textContent =
        "正在上传 " +
        num(S.uploadProgress.done, 0) +
        " / " +
        num(S.uploadProgress.total, 0);
    } else {
      el.textContent = "共 " + S.uploadItems.length + " 张";
    }
  }

  function renderUploadQueue() {
    if (!S.uploadModalBody) return;
    var queue = S.uploadModalBody.querySelector('[data-role="upload-queue"]');
    if (queue) queue.innerHTML = uploadQueueHtml();
    var aiBatch = S.uploadModalBody.querySelector('[data-action="ai-batch-upload"]');
    if (aiBatch) aiBatch.disabled = !S.uploadItems.length || S.uploadBusy;
    var unify = S.uploadModalBody.querySelector('[data-action="apply-unified-emotion"]');
    if (unify) unify.disabled = !S.uploadItems.length || S.uploadBusy;
    var clear = S.uploadModalBody.querySelector('[data-action="clear-upload"]');
    if (clear) clear.disabled = !S.uploadItems.length || S.uploadBusy;
    updateUploadProgress();
  }

  function readFileAsDataUrl(file) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onerror = function () {
        reject(new Error("读取文件失败"));
      };
      reader.onload = function () {
        resolve(String(reader.result || ""));
      };
      reader.readAsDataURL(file);
    });
  }

  async function addFiles(fileList) {
    var files = Array.prototype.slice.call(fileList || []);
    if (!files.length) return;
    var errors = [];
    for (var i = 0; i < files.length; i++) {
      var file = files[i];
      var type = String(file.type || "").toLowerCase();
      if (ALLOWED_MIME.indexOf(type) < 0) {
        errors.push(file.name + "：仅支持 PNG / JPG / GIF / WebP");
        continue;
      }
      if (file.size > S.maxFileMb * 1024 * 1024) {
        errors.push(file.name + "：超过 " + S.maxFileMb + " MB");
        continue;
      }
      try {
        var dataUrl = await readFileAsDataUrl(file);
        if (!/^data:image\//i.test(dataUrl)) {
          errors.push(file.name + "：不是有效的图片");
          continue;
        }
        S.uploadSeq += 1;
        S.uploadItems.push({
          uid: "u" + S.uploadSeq,
          name: file.name || "sticker" + S.uploadSeq,
          size: file.size || 0,
          dataUrl: dataUrl,
          emotion: "",
          meaning: "",
          tags: [],
          aiBusy: false,
          aiDone: false,
          error: ""
        });
      } catch (err) {
        errors.push(file.name + "：" + (err.message || err));
      }
    }
    renderUploadQueue();
    if (errors.length && S.app) {
      S.app.toast(errors[0] + (errors.length > 1 ? "（等 " + errors.length + " 个文件）" : ""), true);
    }
  }

  async function runUploadAiBatch() {
    var pending = S.uploadItems.filter(function (item) {
      return !item.aiBusy;
    });
    if (!pending.length || !S.app) return;
    var queue = pending.slice();
    var total = queue.length;
    var done = 0;
    var failures = 0;
    updateUploadProgress("✨ AI 标记中 0 / " + total);

    async function worker() {
      while (queue.length) {
        var item = queue.shift();
        item.aiBusy = true;
        renderUploadQueue();
        try {
          var data = await S.app.apiPost(API_ENDPOINT, {
            action: "ai_tag",
            soul_id: soulId(),
            data_url: item.dataUrl
          });
          item.emotion = String(data.emotion || item.emotion || "").slice(0, 16);
          item.meaning = String(data.meaning || item.meaning || "").slice(0, 200);
          item.tags = Array.isArray(data.tags) ? data.tags.slice(0, 8) : item.tags;
          item.aiDone = true;
          item.error = "";
        } catch (err) {
          failures += 1;
          item.error = String((err && (err.message || err)) || "AI 标记失败");
        } finally {
          item.aiBusy = false;
          done += 1;
          updateUploadProgress("✨ AI 标记中 " + done + " / " + total);
          renderUploadQueue();
        }
      }
    }

    await Promise.all([worker(), worker()]);
    renderUploadQueue();
    if (S.app) {
      S.app.toast(
        failures
          ? "AI 标记完成，失败 " + failures + " 张（可手动填写或重试）"
          : "AI 已标记 " + total + " 张，可微调后保存",
        failures > 0
      );
    }
  }

  async function runUploadAiOne(index) {
    var item = S.uploadItems[index];
    if (!item || item.aiBusy || !S.app) return;
    item.aiBusy = true;
    item.error = "";
    renderUploadQueue();
    try {
      var data = await S.app.apiPost(API_ENDPOINT, {
        action: "ai_tag",
        soul_id: soulId(),
        data_url: item.dataUrl
      });
      item.emotion = String(data.emotion || "").slice(0, 16);
      item.meaning = String(data.meaning || "").slice(0, 200);
      item.tags = Array.isArray(data.tags) ? data.tags.slice(0, 8) : [];
      item.aiDone = true;
    } catch (err) {
      item.error = String((err && (err.message || err)) || "AI 标记失败");
    } finally {
      item.aiBusy = false;
      renderUploadQueue();
    }
  }

  async function saveUpload(app) {
    if (S.uploadBusy) return false;
    if (!S.uploadItems.length) {
      app.toast("请先选择要上传的图片", true);
      return false;
    }
    var pending = S.uploadItems.slice();
    var total = pending.length;
    var failed = [];
    S.uploadBusy = true;
    S.uploadProgress = { done: 0, total: total };
    renderUploadQueue();
    updateUploadProgress();
    var payload = null;
    for (var i = 0; i < pending.length; i++) {
      var item = pending[i];
      try {
        payload = await app.apiPost(API_ENDPOINT, {
          action: "upload",
          soul_id: soulId(),
          items: [
            {
              data_url: item.dataUrl,
              emotion: item.emotion || "",
              meaning: item.meaning || "",
              tags: item.tags || []
            }
          ]
        });
        item.error = "";
      } catch (err) {
        item.error = String((err && (err.message || err)) || "上传失败");
        failed.push(item);
      }
      S.uploadProgress.done = i + 1;
      updateUploadProgress();
    }
    S.uploadBusy = false;
    if (payload) applyPayload(payload);
    if (failed.length) {
      S.uploadItems = failed;
      renderUploadQueue();
      updateUploadProgress();
      app.toast("有 " + failed.length + " 张上传失败，可修正后重试", true);
      if (S.stickers.length) paint();
      return false;
    }
    S.uploadItems = [];
    S.uploadModalBody = null;
    paint();
    app.toast("已上传 " + total + " 张表情包");
    return true;
  }

  function bindUploadBody(bodyEl) {
    S.uploadModalBody = bodyEl;
    var dropzone = bodyEl.querySelector('[data-role="sticker-dropzone"]');
    var fileInput = bodyEl.querySelector('[data-role="sticker-file-input"]');
    if (fileInput) {
      fileInput.addEventListener("change", function () {
        addFiles(fileInput.files);
        fileInput.value = "";
      });
    }
    if (dropzone) {
      ["dragenter", "dragover"].forEach(function (name) {
        dropzone.addEventListener(name, function (event) {
          event.preventDefault();
          dropzone.classList.add("is-dragover");
        });
      });
      ["dragleave", "dragend"].forEach(function (name) {
        dropzone.addEventListener(name, function (event) {
          event.preventDefault();
          dropzone.classList.remove("is-dragover");
        });
      });
      dropzone.addEventListener("drop", function (event) {
        event.preventDefault();
        dropzone.classList.remove("is-dragover");
        var files = event.dataTransfer ? event.dataTransfer.files : null;
        if (files && files.length) addFiles(files);
      });
    }
    bodyEl.addEventListener("click", function (event) {
      var target = event.target;
      if (!target || !target.closest) return;
      var actionEl = target.closest("[data-action]");
      if (!actionEl) return;
      var action = actionEl.getAttribute("data-action");
      var index = parseInt(actionEl.getAttribute("data-index"), 10);
      if (action === "pick-files" && fileInput) {
        fileInput.click();
      } else if (action === "ai-batch-upload") {
        runUploadAiBatch();
      } else if (action === "ai-one") {
        runUploadAiOne(index);
      } else if (action === "remove-upload") {
        if (!isNaN(index) && index >= 0) {
          S.uploadItems.splice(index, 1);
          renderUploadQueue();
        }
      } else if (action === "clear-upload") {
        S.uploadItems = [];
        renderUploadQueue();
      } else if (action === "apply-unified-emotion") {
        var unifyInput = bodyEl.querySelector('[data-role="unified-emotion"]');
        var unified = String((unifyInput && unifyInput.value) || "").trim();
        if (!unified) {
          if (S.app) S.app.toast("请先填写要统一应用的情绪标签", true);
          return;
        }
        S.uploadItems.forEach(function (item) {
          item.emotion = unified.slice(0, 16);
        });
        renderUploadQueue();
      } else if (action === "quick-emotion") {
        var item = S.uploadItems[index];
        if (item) {
          item.emotion = actionEl.getAttribute("data-emotion") || "";
          renderUploadQueue();
        }
      }
    });
    bodyEl.addEventListener("input", function (event) {
      var target = event.target;
      if (!target || !target.getAttribute) return;
      var role = target.getAttribute("data-role");
      var index = parseInt(target.getAttribute("data-index"), 10);
      var item = S.uploadItems[index];
      if (!item || isNaN(index)) return;
      if (role === "upload-emotion") item.emotion = String(target.value || "");
      else if (role === "upload-meaning") item.meaning = String(target.value || "");
      else if (role === "upload-tags") {
        item.tags = String(target.value || "")
          .split(/[,，、\n]+/)
          .map(function (part) {
            return part.trim();
          })
          .filter(Boolean);
      }
    });
  }

  function openUploadModal() {
    if (!S.app) return;
    S.uploadItems = [];
    S.uploadBusy = false;
    S.uploadProgress = { done: 0, total: 0 };
    S.app.modal({
      title: "上传表情包",
      wide: true,
      body: uploadModalHtml(),
      actions: [
        {
          label: "全部保存上传",
          primary: true,
          icon: "upload",
          onClick: function (app) {
            return saveUpload(app);
          }
        },
        { label: "取消" }
      ],
      isDirty: function () {
        return S.uploadItems.length > 0;
      },
      onMount: bindUploadBody,
      onClose: function () {
        S.uploadModalBody = null;
        S.uploadItems = [];
        S.uploadBusy = false;
        S.uploadProgress = { done: 0, total: 0 };
      }
    });
  }

  /* ------------------------------------------------------------------ *
   * 编辑 / 删除 / 测试发送
   * ------------------------------------------------------------------ */
  function openEditModal(id, app) {
    var item = findSticker(id);
    if (!item) return;
    var body =
      '<div class="sticker-edit-preview">' +
      (item.preview
        ? '<img src="' + esc(item.preview) + '" alt="' + esc(item.emotion || "表情包") + '" />'
        : '<div class="sticker-thumb-empty">' + icon("sticker", 22) + "<span>无预览</span></div>") +
      '<div class="sticker-edit-meta"><div class="text-xs muted">' +
      esc(bytesText(item.file_size)) +
      " · 累计发送 " +
      esc(num(item.use_count, 0)) +
      " 次</div>" +
      '<div class="text-xs muted">最近发送：' +
      esc(item.last_used_text || "从未发送") +
      "</div>" +
      '<div class="text-xs muted">创建于 ' +
      esc(item.created_at_text || "—") +
      "</div></div></div>" +
      '<div class="field"><span class="field-label">情绪标签</span>' +
      '<input class="input" type="text" data-role="edit-emotion" maxlength="16" value="' +
      esc(item.emotion || "") +
      '" placeholder="2~6 个字，如：无语 / 贴贴" />' +
      '<div class="sticker-quick-chips" data-role="edit-quick">' +
      QUICK_EMOTIONS.map(function (emotion) {
        return (
          '<button class="chip chip-xs" type="button" data-action="edit-quick-emotion" data-emotion="' +
          esc(emotion) +
          '">' +
          esc(emotion) +
          "</button>"
        );
      }).join("") +
      "</div></div>" +
      '<div class="field"><span class="field-label">含义与适用语境</span>' +
      '<textarea class="textarea" rows="3" data-role="edit-meaning" maxlength="200" placeholder="15~45 字，写清画面与适合发送的聊天场景">' +
      esc(item.meaning || "") +
      "</textarea></div>" +
      '<div class="field"><span class="field-label">补充关键词</span>' +
      '<input class="input" type="text" data-role="edit-tags" value="' +
      esc((item.tags || []).join("，")) +
      '" placeholder="用逗号分隔，如：翻白眼, 离谱" /></div>' +
      '<div class="row" style="gap:8px">' +
      '<button class="btn btn-outline btn-sm" type="button" data-action="edit-ai-retag">' +
      icon("sparkles", 13) +
      "✨ AI 重新识别</button>" +
      '<span class="text-xs muted" data-role="edit-ai-status"></span></div>';

    app.modal({
      title: "编辑表情包标注",
      wide: true,
      body: body,
      actions: [
        {
          label: "保存",
          primary: true,
          icon: "save",
          onClick: async function (app2, bodyEl) {
            var emotion = String(
              (bodyEl.querySelector('[data-role="edit-emotion"]') || {}).value || ""
            ).trim();
            var meaning = String(
              (bodyEl.querySelector('[data-role="edit-meaning"]') || {}).value || ""
            ).trim();
            var tags = String(
              (bodyEl.querySelector('[data-role="edit-tags"]') || {}).value || ""
            )
              .split(/[,，、\n]+/)
              .map(function (part) {
                return part.trim();
              })
              .filter(Boolean);
            try {
              var data = await app2.apiPost(API_ENDPOINT, {
                action: "update",
                soul_id: soulId(),
                sticker_id: item.id,
                emotion: emotion,
                meaning: meaning,
                tags: tags
              });
              applyPayload(data);
              paint();
              app2.toast("表情包标注已更新");
              return true;
            } catch (err) {
              app2.toast("保存失败：" + (err.message || err), true);
              return false;
            }
          }
        },
        { label: "取消" }
      ],
      onMount: function (bodyEl) {
        bodyEl.addEventListener("click", function (event) {
          var target = event.target;
          if (!target || !target.closest) return;
          var quick = target.closest('[data-action="edit-quick-emotion"]');
          var input = bodyEl.querySelector('[data-role="edit-emotion"]');
          if (quick && input) {
            input.value = quick.getAttribute("data-emotion") || "";
            return;
          }
          var retag = target.closest('[data-action="edit-ai-retag"]');
          if (!retag) return;
          var statusEl = bodyEl.querySelector('[data-role="edit-ai-status"]');
          retag.disabled = true;
          if (statusEl) statusEl.textContent = "✨ 正在识别…";
          app
            .apiPost(API_ENDPOINT, {
              action: "ai_tag",
              soul_id: soulId(),
              sticker_id: item.id,
              apply: true,
              overwrite: true
            })
            .then(function (data) {
              if (input) input.value = data.emotion || input.value;
              var meaningEl = bodyEl.querySelector('[data-role="edit-meaning"]');
              if (meaningEl) meaningEl.value = data.meaning || meaningEl.value;
              var tagsEl = bodyEl.querySelector('[data-role="edit-tags"]');
              if (tagsEl && Array.isArray(data.tags)) tagsEl.value = data.tags.join("，");
              if (statusEl) statusEl.textContent = "已重新识别，可继续微调后保存";
              app.toast("AI 已重新识别该表情包");
              reload(app, true);
            })
            .catch(function (err) {
              if (statusEl) statusEl.textContent = "识别失败：" + (err.message || err);
              app.toast("AI 识别失败：" + (err.message || err), true);
            })
            .then(function () {
              retag.disabled = false;
            });
        });
      }
    });
  }

  function confirmDelete(id, app) {
    var item = findSticker(id);
    if (!item) return;
    app.confirm({
      title: "删除表情包",
      message: "确定删除「" + (item.emotion || "未分类") + "」这张表情包吗？",
      danger: true,
      confirmLabel: "删除",
      cancelLabel: "取消",
      lines: ["数据库记录与本地原图会一起删除", "该角色的回复不会再使用这张图"],
      onConfirm: async function () {
        var data = await app.apiPost(API_ENDPOINT, {
          action: "delete",
          soul_id: soulId(),
          sticker_id: item.id
        });
        applyPayload(data);
        paint();
        app.toast("已删除该表情包");
        return true;
      }
    });
  }

  function openTestModal(id, app) {
    var item = findSticker(id);
    if (!item) return;
    var options = (S.knownUmos || [])
      .map(function (entry) {
        return entry.umo;
      })
      .filter(Boolean);
    var body;
    if (options.length) {
      body =
        '<div class="field"><span class="field-label">发送目标会话</span>' +
        '<select class="select" data-role="test-umo">' +
        options
          .map(function (umo) {
            return '<option value="' + esc(umo) + '">' + esc(umo) + "</option>";
          })
          .join("") +
        "</select>" +
        '<div class="field-help">测试发送会真正向该会话发一张图，用于验证平台连通性；不计入表情包发送统计。</div></div>';
    } else {
      body =
        '<div class="field"><span class="field-label">发送目标 UMO</span>' +
        '<input class="input" type="text" data-role="test-umo" placeholder="platform:FriendMessage:123456" />' +
        '<div class="field-help">当前还没有观察到任何会话，可手动填写 AstrBot UMO。</div></div>';
    }
    if (!S.builtinSendEnabled) {
      body +=
        '<div class="field-help deprecated-inline-hint">内置表情包发送总开关已关闭，测试发送会被拒绝；请先到设置中开启旧版总开关。</div>';
    }
    body +=
      '<div class="sticker-edit-preview">' +
      (item.preview
        ? '<img src="' + esc(item.preview) + '" alt="' + esc(item.emotion || "表情包") + '" />'
        : '<div class="sticker-thumb-empty">' + icon("sticker", 22) + "<span>无预览</span></div>") +
      '<div class="sticker-edit-meta"><div class="text-sm">' +
      esc(item.emotion || "未分类") +
      '</div><div class="text-xs muted">' +
      esc(item.meaning || "") +
      "</div></div></div>";
    app.modal({
      title: "测试发送表情包",
      body: body,
      actions: [
        {
          label: "立即发送",
          primary: true,
          icon: "message",
          onClick: async function (app2, bodyEl) {
            var input = bodyEl.querySelector('[data-role="test-umo"]');
            var umo = String((input && input.value) || "").trim();
            if (!umo) {
              app2.toast("请填写要发送的会话", true);
              return false;
            }
            try {
              await app2.apiPost(API_ENDPOINT, {
                action: "test_send",
                soul_id: soulId(),
                sticker_id: item.id,
                umo: umo
              });
              app2.toast("测试表情包已发送");
              return true;
            } catch (err) {
              app2.toast("发送失败：" + (err.message || err), true);
              return false;
            }
          }
        },
        { label: "取消" }
      ]
    });
  }

  /* ------------------------------------------------------------------ *
   * 图库批量 AI
   * ------------------------------------------------------------------ */
  function openBatchAiModal(app) {
    var ids = selectedIds();
    if (!ids.length) {
      app.toast("请先勾选要标记的表情包", true);
      return;
    }
    var mode = "fill";
    app.modal({
      title: "✨ AI 批量标记（" + ids.length + " 张）",
      body:
        '<div class="field"><span class="field-label">标记模式</span>' +
        '<label class="radio-row is-clickable"><input type="radio" name="sticker-ai-mode" value="fill" checked /> ' +
        "<span><b>仅补全空白字段</b><br /><span class=\"text-xs muted\">保留已填写的情绪与含义，只补空缺。</span></span></label>" +
        '<label class="radio-row is-clickable mt-8"><input type="radio" name="sticker-ai-mode" value="overwrite" /> ' +
        "<span><b>覆盖重写标签与含义</b><br /><span class=\"text-xs muted\">按视觉模型结果整组替换，适合之前标注写得不好。</span></span></label>" +
        '<div class="field-help">逐张调用当前角色的 vision 模型（受控并发 2），失败不会中断其余图片。</div></div>',
      actions: [
        {
          label: "开始标记",
          primary: true,
          icon: "sparkles",
          onClick: function (app2, bodyEl) {
            var checked = bodyEl.querySelector('input[name="sticker-ai-mode"]:checked');
            mode = checked ? checked.value : "fill";
            return true;
          }
        },
        { label: "取消" }
      ],
      onClose: function (reason) {
        if (reason === "action") runLibraryAiTag(ids, mode);
      }
    });
  }

  async function runLibraryAiTag(ids, mode) {
    var app = S.app;
    if (!app || !ids.length) return;
    S.batchMode = true;
    S.aiProgress = { done: 0, total: ids.length };
    paintToolbar();
    paintGrid();
    var queue = ids.slice();
    var done = 0;
    var failures = 0;

    async function worker() {
      while (queue.length) {
        var id = queue.shift();
        try {
          await app.apiPost(API_ENDPOINT, {
            action: "ai_tag",
            soul_id: soulId(),
            sticker_id: id,
            apply: true,
            overwrite: mode === "overwrite"
          });
        } catch (err) {
          failures += 1;
        }
        done += 1;
        S.aiProgress.done = done;
        updateBatchProgress();
      }
    }

    await Promise.all([worker(), worker()]);
    S.aiProgress = null;
    await reload(app, true);
    paint();
    app.toast(
      failures
        ? "AI 批量标记完成，失败 " + failures + " 张"
        : "AI 已标记 " + ids.length + " 张表情包",
      failures > 0
    );
  }

  /* ------------------------------------------------------------------ *
   * 事件
   * ------------------------------------------------------------------ */
  function toggleMaster(enabled) {
    var app = S.app;
    if (!app) return;
    app
      .apiPost(API_ENDPOINT, {
        action: "toggle_enabled",
        soul_id: soulId(),
        enabled: enabled
      })
      .then(function (data) {
        applyPayload(data);
        paint();
        app.toast(enabled ? "已开启表情包发送" : "已关闭表情包发送");
      })
      .catch(function (err) {
        app.toast("切换表情包开关失败：" + (err.message || err), true);
        paint();
      });
  }

  function toggleCardEnabled(id, enabled) {
    var app = S.app;
    if (!app) return;
    app
      .apiPost(API_ENDPOINT, {
        action: "update",
        soul_id: soulId(),
        sticker_id: id,
        enabled: enabled
      })
      .then(function (data) {
        applyPayload(data);
        paintGrid();
        paintToolbar();
      })
      .catch(function (err) {
        app.toast("更新启用状态失败：" + (err.message || err), true);
        paintGrid();
      });
  }

  function batchToggle(enabled) {
    var app = S.app;
    var ids = selectedIds();
    if (!app || !ids.length) return;
    app
      .apiPost(API_ENDPOINT, {
        action: "batch_toggle",
        soul_id: soulId(),
        sticker_ids: ids,
        enabled: enabled
      })
      .then(function (data) {
        applyPayload(data);
        paint();
        app.toast((enabled ? "已启用 " : "已停用 ") + ids.length + " 张表情包");
      })
      .catch(function (err) {
        app.toast("批量操作失败：" + (err.message || err), true);
      });
  }

  function batchDelete() {
    var app = S.app;
    var ids = selectedIds();
    if (!app || !ids.length) return;
    app.confirm({
      title: "批量删除表情包",
      message: "确定删除选中的 " + ids.length + " 张表情包吗？",
      danger: true,
      confirmLabel: "全部删除",
      cancelLabel: "取消",
      lines: ["数据库记录与本地原图会一起删除", "该操作不可撤销"],
      onConfirm: async function () {
        var data = await app.apiPost(API_ENDPOINT, {
          action: "batch_delete",
          soul_id: soulId(),
          sticker_ids: ids
        });
        S.selected = {};
        applyPayload(data);
        paint();
        app.toast("已删除 " + ids.length + " 张表情包");
        return true;
      }
    });
  }

  function loadPreview(id) {
    var app = S.app;
    if (!app) return;
    var card = S.container
      ? S.container.querySelector('.sticker-card[data-id="' + String(id) + '"] .sticker-thumb')
      : null;
    if (card) card.classList.add("is-loading-preview");
    app
      .apiPost(API_ENDPOINT, {
        action: "preview",
        soul_id: soulId(),
        sticker_id: id
      })
      .then(function (data) {
        var item = findSticker(id);
        if (item && data.preview) item.preview = data.preview;
        paintGrid();
      })
      .catch(function (err) {
        app.toast("加载预览失败：" + (err.message || err), true);
        if (card) card.classList.remove("is-loading-preview");
      });
  }

  function handleClick(event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var actionEl = target.closest("[data-action]");
    if (!actionEl || !S.app) return;
    var action = actionEl.getAttribute("data-action");
    var id = actionEl.getAttribute("data-id");
    if (action === "reload") {
      retryLoad();
    } else if (action === "open-upload") {
      openUploadModal();
    } else if (action === "open-settings") {
      if (typeof S.app.openSettings === "function") S.app.openSettings("stickers");
      else S.app.navigate("settings");
    } else if (action === "toggle-batch") {
      S.batchMode = !S.batchMode;
      S.selected = {};
      paint();
    } else if (action === "filter-emotion") {
      S.emotion = actionEl.getAttribute("data-emotion") || "";
      paintToolbar();
      paintGrid();
    } else if (action === "filter-status") {
      S.status = actionEl.getAttribute("data-status") || "all";
      paintToolbar();
      paintGrid();
    } else if (action === "select-all") {
      filteredStickers().forEach(function (item) {
        S.selected[String(item.id)] = true;
      });
      paintToolbar();
      paintGrid();
    } else if (action === "select-untagged") {
      filteredStickers().forEach(function (item) {
        if (!String(item.meaning || "").trim() || !String(item.emotion || "").trim()) {
          S.selected[String(item.id)] = true;
        }
      });
      paintToolbar();
      paintGrid();
    } else if (action === "clear-selection") {
      S.selected = {};
      paintToolbar();
      paintGrid();
    } else if (action === "batch-ai") {
      openBatchAiModal(S.app);
    } else if (action === "batch-enable") {
      batchToggle(true);
    } else if (action === "batch-disable") {
      batchToggle(false);
    } else if (action === "batch-delete") {
      batchDelete();
    } else if (action === "edit-sticker") {
      openEditModal(id, S.app);
    } else if (action === "delete-sticker") {
      confirmDelete(id, S.app);
    } else if (action === "test-sticker") {
      openTestModal(id, S.app);
    } else if (action === "load-preview") {
      loadPreview(id);
    }
  }

  function handleChange(event) {
    var target = event.target;
    if (!target || !target.getAttribute) return;
    var role = target.getAttribute("data-role");
    if (role === "stickers-enabled") {
      toggleMaster(!!target.checked);
    } else if (role === "sticker-card-enabled") {
      var id = target.getAttribute("data-id");
      if (id) toggleCardEnabled(id, !!target.checked);
    } else if (role === "sticker-select") {
      var selectId = target.getAttribute("data-id");
      if (selectId) {
        if (target.checked) S.selected[String(selectId)] = true;
        else delete S.selected[String(selectId)];
        paintToolbar();
        var card = target.closest(".sticker-card");
        if (card) card.classList.toggle("is-selected", !!target.checked);
      }
    }
  }

  function handleInput(event) {
    var target = event.target;
    if (!target || !target.getAttribute) return;
    if (target.getAttribute("data-role") === "sticker-search") {
      S.query = String(target.value || "");
      paintGrid();
    }
  }

  function bindEvents(container) {
    container.addEventListener("click", handleClick);
    container.addEventListener("change", handleChange);
    container.addEventListener("input", handleInput);
  }

  /* ------------------------------------------------------------------ *
   * 生命周期
   * ------------------------------------------------------------------ */
  async function render(container, app) {
    S.app = app;
    S.container = container;
    S.destroyed = false;
    S.loaded = false;
    S.busy = false;
    S.enabled = true;
    S.stickers = [];
    S.stats = {};
    S.knownUmos = [];
    S.emotion = "";
    S.status = "all";
    S.query = "";
    S.batchMode = false;
    S.selected = {};
    S.aiProgress = null;
    S.uploadItems = [];
    S.uploadBusy = false;
    S.uploadModalBody = null;

    container.innerHTML =
      '<div class="loading"><span class="spinner"></span><span>加载表情包…</span></div>';
    bindEvents(container);
    try {
      await loadData(app);
      paint();
    } catch (err) {
      console.error("[OnlyYou] 表情包页渲染失败：", err);
      container.innerHTML = errorHtml(err);
    }
  }

  function destroy() {
    S.destroyed = true;
    S.app = null;
    S.container = null;
    S.stickers = [];
    S.stats = {};
    S.selected = {};
    S.uploadItems = [];
    S.loaded = false;
  }

  window.OY_PAGES = window.OY_PAGES || {};
  window.OY_PAGES.stickers = {
    id: "stickers",
    title: "表情包",
    icon: "sticker",
    render: render,
    destroy: destroy,
    isDirty: function () {
      return false;
    }
  };
})();
