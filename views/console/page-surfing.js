/**
 * OnlyYou Plugin Pages — 冲浪页 (`views/console/page-surfing.js`)
 *
 * 数据源（v2.14）：
 *   GET  `surfing/list_and_trigger?soul_id=`    → { videos: [...], known_umos: [...],
 *                                                   surfing_enabled: bool,
 *                                                   surfing_sources: ["bilibili","douyin"],
 *                                                   share_settings: {send_raw_video, share_attach_cover},
 *                                                   soul_id }
 *   POST `surfing/list_and_trigger` { action }   → surf / share / delete / toggle_surfing /
 *                                                   set_surfing_sources
 *          toggle_surfing body {soul_id, enabled} → {soul_id, surfing_enabled, soul}
 *          set_surfing_sources body {soul_id, sources} → {soul_id, surfing_sources, soul}
 *          share body {soul_id, video_id, target_umo, share_mode}
 *            share_mode: auto（跟随后台设置）/ cover（封面图文）+ video（尝试直发）/
 *                        text（仅纯文本） → {sent, target_umo, share_text, share_mode, media_mode}
 *
 * 页面结构：顶部「赛博冲浪总开关」+「后台视频源（B站 / 抖音）」（均按角色独立保存，乐观更新 +
 * 失败回滚）→ 工具栏（平台筛选 / 忽略状态门禁 / 统计 / 手动冲浪）→ 视频卡片墙（封面、标题、
 * UP 主、评分徽章、吐槽、平台标签、高能弹幕摘要）；卡片悬浮菜单：分享（可选目标 UMO +
 * 发送方式）/ 删除。分享弹窗展示完整看片详情：画面笔记、高能弹幕、网友热评。
 * 关闭总开关时顶部显示「已关闭：SURF 时段将自动降级为空闲闲逛，不再主动刷视频」，手动冲浪按钮保留，
 * 后端拒绝时以 toast 展示错误。后台视频源仅影响 SURF 心跳，手动冲浪的「平台筛选」不受其限制。
 *
 * 注册：window.OY_PAGES.surfing = { id, title, icon, render(container, ctx), destroy() }
 */
(function () {
  "use strict";

  var PLATFORM_LABEL = { bilibili: "B站", douyin: "抖音" };

  var S = {
    app: null,
    container: null,
    destroyed: false,
    videos: [],
    knownUmos: [],
    /* v2.8：赛博冲浪总开关（Soul settings.surfing_enabled，来自 GET；默认 true） */
    surfingEnabled: true,
    toggleBusy: false,
    /* v2.8.3：后台视频源（Soul settings.surfing_sources，来自 GET；默认 B站 + 抖音） */
    surfingSources: ["bilibili", "douyin"],
    sourceBusy: false,
    /* 手动抓取选项：会话内保持（不再每次刷新强制重置） */
    platform: "",
    ignoreGate: false,
    manualOpen: false,
    /* #18/#23：视频卡片墙的真正列表筛选 */
    filter: "all",
    expandedNotes: {},
    busy: false
  };

  /* ------------------------------------------------------------------ *
   * 工具
   * ------------------------------------------------------------------ */
  function esc(str) {
    return window.OY_ESC ? window.OY_ESC(str) : String(str == null ? "" : str);
  }

  function icon(name, size) {
    return typeof window.icon === "function" ? window.icon(name, size || 16) : "";
  }

  function num(value, fallback) {
    var n = Number(value);
    return isFinite(n) ? n : fallback || 0;
  }

  function pad2(n) {
    return n < 10 ? "0" + n : String(n);
  }

  function fmtAgo(seconds) {
    var ts = num(seconds, 0);
    if (!ts) return "";
    var now = Math.floor(Date.now() / 1000);
    var diff = Math.max(0, now - ts);
    if (diff < 60) return "刚刚";
    if (diff < 3600) return Math.floor(diff / 60) + " 分钟前";
    if (diff < 86400) return Math.floor(diff / 3600) + " 小时前";
    if (diff < 86400 * 30) return Math.floor(diff / 86400) + " 天前";
    var d = new Date(ts * 1000);
    return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate());
  }

  function platformLabel(platform) {
    var key = String(platform || "").toLowerCase();
    return PLATFORM_LABEL[key] || key || "视频";
  }

  /** v2.14：秒数 -> "12:34" / "1:02:03"（分享弹窗展示视频时长）。 */
  function fmtDuration(seconds) {
    var total = Math.max(0, Math.floor(num(seconds, 0)));
    if (!total) return "";
    var minutes = Math.floor(total / 60);
    var sec = total % 60;
    if (minutes >= 60) {
      var hours = Math.floor(minutes / 60);
      minutes = minutes % 60;
      return hours + ":" + pad2(minutes) + ":" + pad2(sec);
    }
    return minutes + ":" + pad2(sec);
  }

  function soulId() {
    return (S.app && S.app.state && S.app.state.currentSoulId) || "";
  }

  function videoById(videoId, rowId) {
    for (var i = 0; i < S.videos.length; i++) {
      var item = S.videos[i];
      if (!item) continue;
      if (videoId && String(item.video_id) === String(videoId)) return item;
      if (rowId != null && String(item.id) === String(rowId)) return item;
    }
    return null;
  }

  /* ------------------------------------------------------------------ *
   * HTML
   * ------------------------------------------------------------------ */
  function normalizeSources(sources) {
    var valid = ["bilibili", "douyin"];
    var list = Array.isArray(sources) ? sources : [];
    return valid.filter(function (platform) {
      return list.indexOf(platform) >= 0;
    });
  }

  function sourcesLabel(sources) {
    var list = normalizeSources(sources);
    return list.length
      ? list
          .map(function (platform) {
            return platformLabel(platform);
          })
          .join(" + ")
      : "未启用";
  }

  function sourceSwitchesHtml() {
    var has = function (platform) {
      return normalizeSources(S.surfingSources).indexOf(platform) >= 0;
    };
    return (
      '<div class="row wrap" style="gap:16px;margin-top:10px;padding-top:10px;border-top:1px dashed var(--border)" data-role="surf-sources">' +
      '<span class="text-xs" style="font-weight:600">后台视频源</span>' +
      '<label class="switch-label" data-tip="关闭后后台 SURF 心跳不再抓取 B 站；手动冲浪不受影响">' +
      '<span class="switch"><input type="checkbox" data-role="source-bilibili"' +
      (has("bilibili") ? " checked" : "") +
      ' /><span class="switch-track"></span></span>B站</label>' +
      '<label class="switch-label" data-tip="关闭后后台 SURF 心跳不再用抖音兜底；手动冲浪不受影响">' +
      '<span class="switch"><input type="checkbox" data-role="source-douyin"' +
      (has("douyin") ? " checked" : "") +
      ' /><span class="switch-track"></span></span>抖音</label>' +
      '<span class="text-xs muted">仅影响后台自动冲浪，至少保留一个</span>' +
      "</div>"
    );
  }

  function manualOptionsHtml() {
    if (!S.manualOpen) return "";
    var options = [
      { value: "", label: "跟随后台视频源" },
      { value: "bilibili", label: "仅 B站" },
      { value: "douyin", label: "仅抖音" }
    ];
    return (
      '<div class="card manual-options" data-role="manual-options"><div class="card-body tight">' +
      '<div class="row wrap" style="gap:14px">' +
      '<span class="text-xs" style="font-weight:600">本次手动抓取平台</span>' +
      '<div class="segmented" data-role="platform-seg">' +
      options
        .map(function (item) {
          return (
            '<button type="button" class="seg-btn' +
            (String(S.platform) === item.value ? " active" : "") +
            '" data-action="set-platform" data-platform="' +
            esc(item.value) +
            '">' +
            esc(item.label) +
            "</button>"
          );
        })
        .join("") +
      "</div>" +
      '<label class="switch-label" data-tip="仅调试用：开启后即使不在 IDLE 空闲状态也会立即抓取视频">' +
      '<span class="switch"><input type="checkbox" data-role="ignore-gate"' +
      (S.ignoreGate ? " checked" : "") +
      ' /><span class="switch-track"></span></span>' +
      "调试：忽略三态门禁强制抓取</label>" +
      "</div>" +
      '<div class="text-xs muted mt-8">当前设置只在本次页面会话内保持；「跟随后台视频源」不会覆盖角色在下方保存的 B站 / 抖音开关。</div>' +
      "</div></div>"
    );
  }

  function filterSegHtml() {
    var items = [
      { id: "all", label: "全部" },
      { id: "bilibili", label: "B站" },
      { id: "douyin", label: "抖音" },
      { id: "shared", label: "已分享" }
    ];
    return (
      '<div class="segmented" data-role="video-filter">' +
      items
        .map(function (item) {
          return (
            '<button type="button" class="seg-btn' +
            (S.filter === item.id ? " active" : "") +
            '" data-action="set-filter" data-filter="' +
            esc(item.id) +
            '">' +
            esc(item.label) +
            "</button>"
          );
        })
        .join("") +
      "</div>"
    );
  }

  function filteredVideos() {
    if (S.filter === "shared") {
      return S.videos.filter(function (video) {
        /* 后端 v2.13 返回真实 shared；旧数据回退「值得分享」 */
        return video.shared != null ? !!video.shared : !!video.worth_sharing;
      });
    }
    if (S.filter === "bilibili" || S.filter === "douyin") {
      return S.videos.filter(function (video) {
        return String(video.platform || "").toLowerCase() === S.filter;
      });
    }
    return S.videos.slice();
  }

  function statsHtml() {
    var total = S.videos.length;
    var scoreSum = 0;
    var shareCount = 0;
    S.videos.forEach(function (video) {
      scoreSum += num(video.score, 0);
      if (video.worth_sharing) shareCount += 1;
    });
    var avg = total ? Math.round(scoreSum / total) : 0;
    return (
      '<div class="row wrap" style="gap:6px" data-role="surf-stats">' +
      '<span class="tag">' +
      (S.filter === "all" ? "共 " + esc(total) + " 条" : "显示 " + esc(filteredVideos().length) + " / " + esc(total) + " 条") +
      "</span>" +
      '<span class="tag">平均评分 ' +
      esc(avg) +
      "</span>" +
      '<span class="tag tag-primary">值得分享 ' +
      esc(shareCount) +
      "</span>" +
      "</div>"
    );
  }

  function pageHeadHtml() {
    return (
      '<div class="page-head"><h1 class="page-title">' +
      icon("surf", 18) +
      "冲浪" +
      '<span class="card-sub">' +
      esc(S.videos.length) +
      " 条冲浪记录</span></h1>" +
      '<div class="page-actions">' +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="open-settings">' +
      icon("settings", 13) +
      "冲浪设置</button>" +
      '<button class="btn btn-outline btn-sm" type="button" data-action="toggle-manual-options" aria-expanded="' +
      (S.manualOpen ? "true" : "false") +
      '">' +
      icon("sliders", 13) +
      "手动抓取选项 " +
      (S.manualOpen ? "▴" : "▾") +
      "</button>" +
      '<button class="btn btn-primary btn-sm" type="button" data-action="surf">' +
      icon("play", 13) +
      "手动冲浪</button>" +
      "</div></div>"
    );
  }

  function toolbarHtml() {
    return (
      '<div class="card"><div class="card-body tight"><div class="row-between wrap">' +
      '<div class="row wrap" style="gap:8px">' +
      '<span class="text-xs" style="font-weight:600">列表筛选</span>' +
      filterSegHtml() +
      "</div>" +
      statsHtml() +
      "</div>" +
      '<div class="text-xs muted mt-8" data-tip="冲浪只在 IDLE 空闲状态下自动触发；手动触发用于调试平台抓取与看片评分流程。">IDLE 空闲时自动冲浪；手动抓取用于调试</div>' +
      "</div></div>"
    );
  }

  /**
   * v2.8：赛博冲浪总开关。
   * 绑定 Soul 的 settings.surfing_enabled；关闭时 SURF 时段自动降级为空闲闲逛。
   */
  function masterSwitchHtml() {
    var on = S.surfingEnabled !== false;
    return (
      '<div class="card" data-role="surf-master"><div class="card-body tight">' +
      '<label class="switch-row is-clickable" data-tip="赛博冲浪总开关（按当前角色独立保存）">' +
      '<div class="switch-row-text">' +
      '<span class="switch-row-title">启用该角色赛博冲浪</span>' +
      '<span class="switch-row-desc">按当前角色独立保存：开启后 SURF 时段会主动刷 B 站 / 抖音视频并看片吐槽；关闭后不再主动刷视频。</span>' +
      '<span class="tag ' +
      (on ? "tag-primary" : "tag-muted") +
      '" data-role="surfing-state-text">' +
      (on ? "已开启" : "已关闭") +
      "</span>" +
      "</div>" +
      '<span class="switch">' +
      '<input type="checkbox" data-role="surfing-enabled"' +
      (on ? " checked" : "") +
      ' /><span class="switch-track"></span></span>' +
      "</label>" +
      (on
        ? ""
        : '<div class="text-xs muted mt-8" data-role="surfing-off-hint">已关闭：SURF 时段将自动降级为空闲闲逛，不再主动刷视频</div>') +
      sourceSwitchesHtml() +
      "</div></div>"
    );
  }

  function videoCardHtml(video) {
    var cover = String(video.cover_url || "").trim();
    var shareUrl = String(video.share_url || "").trim();
    var score = num(video.score, 0);
    var tags = Array.isArray(video.tags) ? video.tags : [];
    var shownTags = tags.slice(0, 4);
    var extraTags = tags.slice(4);
    var tagHtml = shownTags
      .map(function (tag) {
        return '<span class="tag">' + esc(tag) + "</span>";
      })
      .join("");
    if (extraTags.length) {
      tagHtml +=
        '<span class="tag tag-muted" data-tip="' +
        esc(extraTags.join(" / ")) +
        '" title="' +
        esc(extraTags.join(" / ")) +
        '">+' +
        extraTags.length +
        "</span>";
    }
    var coverInner = cover
      ? '<img src="' +
        esc(cover) +
        '" alt="' +
        esc(video.title || "视频封面") +
        '" loading="lazy" referrerpolicy="no-referrer" />'
      : '<div class="video-cover-placeholder">' + icon("video", 30) + "</div>";
    var coverBlock =
      '<div class="video-cover">' +
      (shareUrl
        ? '<a href="' +
          esc(shareUrl) +
          '" target="_blank" rel="noopener noreferrer" style="display:block;width:100%;height:100%" aria-label="打开原视频">' +
          coverInner +
          "</a>"
        : coverInner) +
      '<span class="score-badge" data-tip="视频评分（0-100）">' +
      icon("spark", 11) +
      esc(score) +
      "</span>" +
      '<div class="video-menu">' +
      '<button class="icon-btn" type="button" data-action="share-video" data-video-id="' +
      esc(video.video_id) +
      '" data-row-id="' +
      esc(video.id) +
      '" data-tip="分享到会话" aria-label="分享">' +
      icon("link", 13) +
      "</button>" +
      '<button class="icon-btn" type="button" data-action="delete-video" data-video-id="' +
      esc(video.video_id) +
      '" data-row-id="' +
      esc(video.id) +
      '" data-tip="从冲浪池删除" aria-label="删除">' +
      icon("trash", 13) +
      "</button></div></div>";
    var titleText = String(video.title || "未命名视频");
    var titleHtml = shareUrl
      ? '<a class="video-title" style="color:var(--text)" title="' +
        esc(titleText) +
        '" data-tip="' +
        esc(titleText) +
        '" href="' +
        esc(shareUrl) +
        '" target="_blank" rel="noopener noreferrer">' +
        esc(titleText) +
        "</a>"
      : '<div class="video-title" title="' +
        esc(titleText) +
        '" data-tip="' +
        esc(titleText) +
        '">' +
        esc(titleText) +
        "</div>";
    return (
      '<div class="video-card" data-video-card="' +
      esc(video.id) +
      '">' +
      coverBlock +
      '<div class="video-card-body">' +
      titleHtml +
      '<div class="row wrap" style="gap:6px">' +
      '<span class="video-author">' +
      icon("user", 11) +
      " " +
      esc(video.author || "未知 UP 主") +
      "</span>" +
      '<span class="tag">' +
      esc(platformLabel(video.platform)) +
      "</span>" +
      (video.shared
        ? '<span class="tag tag-primary">已分享</span>'
        : video.worth_sharing
        ? '<span class="tag tag-primary">值得分享</span>'
        : "") +
      "</div>" +
      (video.commentary
        ? '<div class="video-commentary" data-tip="' +
          esc(video.commentary) +
          '">' +
          esc(video.commentary) +
          "</div>"
        : "") +
      danmakuChipsHtml(video) +
      (tagHtml ? '<div class="video-tags">' + tagHtml + "</div>" : "") +
      videoNotesHtml(video) +
      '<div class="row-between mt-4"><span class="text-xs muted">' +
      esc(fmtAgo(video.watched_at)) +
      "</span></div></div></div>"
    );
  }

  /** #15：看片笔记直接渲染正文，超过 2 行可展开；不再只显示「看片笔记」四个字。 */
  function videoNotesHtml(video) {
    var notes = String(video.visual_notes || "").trim();
    if (!notes) return "";
    var key = String(video.id != null ? video.id : video.video_id || "");
    var expanded = !!S.expandedNotes[key];
    var needsToggle = notes.length > 56;
    return (
      '<div class="video-notes-wrap">' +
      '<div class="video-notes' +
      (needsToggle && !expanded ? " is-clamped" : "") +
      '" data-tip="' +
      esc(notes) +
      '">' +
      esc(notes) +
      "</div>" +
      (needsToggle
        ? '<button class="video-notes-toggle" type="button" data-action="toggle-notes" data-note-key="' +
          esc(key) +
          '">' +
          (expanded ? "收起笔记" : "展开笔记") +
          "</button>"
        : "") +
      "</div>"
    );
  }

  /** v2.14：卡片上只展示 3 条高能弹幕摘要，完整列表在分享 / 详情弹窗里看。 */
  function danmakuChipsHtml(video) {
    var list = Array.isArray(video.danmaku_sample) ? video.danmaku_sample : [];
    var shown = list.slice(0, 3);
    if (!shown.length) return "";
    return (
      '<div class="row wrap mt-4" style="gap:4px" data-role="surf-danmaku">' +
      '<span class="text-xs muted">弹幕</span>' +
      shown
        .map(function (item) {
          return (
            '<span class="tag tag-muted" data-tip="高能弹幕抽样">' +
            esc(item) +
            "</span>"
          );
        })
        .join("") +
      (list.length > shown.length
        ? '<span class="tag tag-muted">+' + (list.length - shown.length) + "</span>"
        : "") +
      "</div>"
    );
  }

  /** v2.14：分享弹窗里的完整看片详情（弹幕 + 热评）。 */
  function shareDetailHtml(video) {
    var danmaku = Array.isArray(video.danmaku_sample) ? video.danmaku_sample : [];
    var comments = Array.isArray(video.hot_comments) ? video.hot_comments : [];
    var danmakuHtml = "";
    if (danmaku.length) {
      danmakuHtml =
        '<div class="mt-8"><div class="text-xs" style="font-weight:600">高能弹幕</div>' +
        '<div class="row wrap" style="gap:4px;margin-top:4px">' +
        danmaku
          .slice(0, 10)
          .map(function (item) {
            return '<span class="tag tag-muted">' + esc(item) + "</span>";
          })
          .join("") +
        "</div></div>";
    }
    var commentsHtml = "";
    if (comments.length) {
      commentsHtml =
        '<div class="mt-8"><div class="text-xs" style="font-weight:600">网友热评</div>' +
        '<ul class="text-xs text-2" style="margin:4px 0 0 16px;padding:0">' +
        comments
          .slice(0, 5)
          .map(function (item) {
            return "<li>" + esc(item) + "</li>";
          })
          .join("") +
        "</ul></div>";
    }
    return danmakuHtml + commentsHtml;
  }

  var SHARE_MODES = [
    { value: "auto", label: "跟随后台设置" },
    { value: "cover", label: "封面图文 + 链接" },
    { value: "video", label: "尝试直发视频（≤180s）" },
    { value: "text", label: "仅纯文本" }
  ];

  function gridHtml() {
    var videos = filteredVideos();
    if (!S.videos.length) {
      return (
        '<div class="card"><div class="empty">' +
        icon("surf", 32) +
        '<div class="empty-title">还没有冲浪记录</div>' +
        '<div class="empty-text">在 IDLE 空闲状态下 Bot 会自动刷 B 站 / 抖音热门视频并生成吐槽；也可以点下方按钮立即手动抓取一条。</div>' +
        '<div class="row mt-12"><button class="btn btn-outline" type="button" data-action="surf">' +
        icon("play", 13) +
        "手动冲浪</button></div>" +
        "</div></div>"
      );
    }
    if (!videos.length) {
      return (
        '<div class="card"><div class="empty">' +
        icon("filter", 30) +
        '<div class="empty-title">当前筛选下没有视频</div>' +
        '<div class="empty-text">切换到「全部」或其他平台筛选再看看。</div></div></div>'
      );
    }
    return '<div class="video-grid">' + videos.map(videoCardHtml).join("") + "</div>";
  }

  function pageHtml() {
    return (
      pageHeadHtml() +
      manualOptionsHtml() +
      masterSwitchHtml() +
      toolbarHtml() +
      gridHtml()
    );
  }

  function paint() {
    if (!S.container || S.destroyed) return;
    var scroller = S.container.closest ? S.container.closest(".main") : null;
    var top = scroller ? scroller.scrollTop : 0;
    S.container.innerHTML = pageHtml();
    if (scroller) scroller.scrollTop = top;
  }

  /* ------------------------------------------------------------------ *
   * 数据加载
   * ------------------------------------------------------------------ */
  async function loadData(app) {
    var data = await app.apiGet("surfing/list_and_trigger", soulId() ? { soul_id: soulId() } : {});
    if (!data || typeof data !== "object") throw new Error("GET surfing/list_and_trigger 返回为空");
    S.videos = Array.isArray(data.videos) ? data.videos : [];
    S.knownUmos = Array.isArray(data.known_umos) ? data.known_umos : [];
    /* v2.8：总开关按当前角色返回；旧后端缺字段时保持当前值（默认开启） */
    if (data.surfing_enabled != null) S.surfingEnabled = !!data.surfing_enabled;
    /* v2.8.3：后台视频源按当前角色返回；旧后端缺字段时默认 B站 + 抖音 */
    if (Array.isArray(data.surfing_sources)) {
      S.surfingSources = normalizeSources(data.surfing_sources);
    }
  }

  async function reload(showToast) {
    if (!S.app || S.busy) return;
    S.busy = true;
    try {
      await loadData(S.app);
      paint();
      if (showToast) S.app.toast("冲浪池已刷新");
    } catch (err) {
      S.app.toast("刷新冲浪池失败：" + (err.message || err), true);
    } finally {
      S.busy = false;
    }
  }

  /* ------------------------------------------------------------------ *
   * 操作：赛博冲浪总开关（乐观更新 + 失败回滚）
   * ------------------------------------------------------------------ */
  async function toggleSurfing(enabled) {
    var app = S.app;
    if (!app || S.destroyed) return;
    if (S.toggleBusy) {
      /* 请求进行中再次切换：以服务端中的状态为准重绘，避免并发覆盖 */
      paint();
      return;
    }
    var previous = S.surfingEnabled !== false;
    var next = !!enabled;
    if (next === previous) return;
    /* 先乐观更新 UI（开关 + 关闭提示），失败时回滚 */
    S.surfingEnabled = next;
    paint();
    S.toggleBusy = true;
    try {
      var data = await app.apiPost("surfing/list_and_trigger", {
        action: "toggle_surfing",
        soul_id: soulId(),
        enabled: next
      });
      if (S.destroyed) return;
      if (data && typeof data.surfing_enabled === "boolean") {
        S.surfingEnabled = data.surfing_enabled;
      }
      paint();
      app.toast(S.surfingEnabled ? "赛博冲浪已开启" : "赛博冲浪已关闭：SURF 时段将降级为空闲闲逛");
    } catch (err) {
      if (S.destroyed) return;
      /* 回滚到切换前的状态 */
      S.surfingEnabled = previous;
      paint();
      app.toast("切换赛博冲浪总开关失败：" + (err.message || err), true);
    } finally {
      S.toggleBusy = false;
    }
  }

  /* ------------------------------------------------------------------ *
   * 操作：后台视频源（B站 / 抖音，按角色保存；乐观更新 + 失败回滚）
   * ------------------------------------------------------------------ */
  async function toggleSurfingSource(platform, enabled) {
    var app = S.app;
    if (!app || S.destroyed) return;
    if (S.sourceBusy) {
      /* 请求进行中再次切换：以服务端中的状态为准重绘 */
      paint();
      return;
    }
    var previous = normalizeSources(S.surfingSources);
    var next = previous.filter(function (item) {
      return item !== platform;
    });
    if (enabled) next.push(platform);
    next = normalizeSources(next);
    if (!next.length) {
      paint();
      app.toast("至少保留一个后台视频源（B站 / 抖音）", true);
      return;
    }
    if (next.join(",") === previous.join(",")) return;
    S.surfingSources = next;
    paint();
    S.sourceBusy = true;
    try {
      var data = await app.apiPost("surfing/list_and_trigger", {
        action: "set_surfing_sources",
        soul_id: soulId(),
        sources: next
      });
      if (S.destroyed) return;
      if (data && Array.isArray(data.surfing_sources)) {
        S.surfingSources = normalizeSources(data.surfing_sources);
      }
      paint();
      app.toast("后台视频源已更新：" + sourcesLabel(S.surfingSources));
    } catch (err) {
      if (S.destroyed) return;
      S.surfingSources = previous;
      paint();
      app.toast("更新后台视频源失败：" + (err.message || err), true);
    } finally {
      S.sourceBusy = false;
    }
  }

  /* ------------------------------------------------------------------ *
   * 操作：手动冲浪 / 分享 / 删除
   * ------------------------------------------------------------------ */
  async function triggerSurf(buttonEl) {
    var app = S.app;
    if (!app || S.busy) return;
    S.busy = true;
    if (buttonEl) buttonEl.classList.add("is-loading");
    var targetBtn = buttonEl;
    try {
      app.toast("正在抓取视频并生成看片吐槽…");
      var body = {
        action: "surf",
        soul_id: soulId(),
        ignore_state_gate: !!S.ignoreGate
      };
      if (S.platform) body.platform = S.platform;
      var data = await app.apiPost("surfing/list_and_trigger", body);
      if (data && Array.isArray(data.videos)) S.videos = data.videos;
      if (data && data.review) {
        app.toast(
          "冲浪完成：《" +
            String(data.review.title || "").slice(0, 24) +
            "》 评分 " +
            num(data.review.score, 0)
        );
      } else {
        app.toast("冲浪完成");
      }
      paint();
    } catch (err) {
      app.toast("手动冲浪失败：" + (err.message || err), true);
      if (targetBtn) targetBtn.classList.remove("is-loading");
    } finally {
      S.busy = false;
    }
  }

  function openShareModal(videoId, rowId) {
    var app = S.app;
    var video = videoById(videoId, rowId);
    if (!app || !video) return;
    var options = '<option value="">自动选择（最近 L3 私聊 / 活跃会话）</option>';
    S.knownUmos.forEach(function (item) {
      var umo = item && item.umo ? String(item.umo) : "";
      if (!umo) return;
      var tags = [];
      if (item.is_l3_private) tags.push("L3 私聊");
      if (item.bound_soul_id) tags.push("已绑定 " + item.bound_soul_id);
      options +=
        '<option value="' +
        esc(umo) +
        '">' +
        esc(umo + (tags.length ? "（" + tags.join(" · ") + "）" : "")) +
        "</option>";
    });
    var body =
      '<div class="card" style="background:var(--surface-2);border:0"><div class="card-body tight">' +
      '<div class="text-sm" style="font-weight:600">' +
      esc(video.title || "未命名视频") +
      "</div>" +
      '<div class="text-xs muted mt-4">' +
      esc(platformLabel(video.platform)) +
      " · " +
      esc(video.author || "未知 UP 主") +
      " · 评分 " +
      esc(num(video.score, 0)) +
      (num(video.duration_sec, 0) > 0 ? " · " + fmtDuration(video.duration_sec) : "") +
      "</div>" +
      (video.commentary
        ? '<div class="text-xs text-2 mt-8">' + esc(video.commentary) + "</div>"
        : "") +
      (String(video.visual_notes || "").trim()
        ? '<div class="text-xs text-2 mt-8"><span style="font-weight:600">画面笔记：</span>' +
          esc(video.visual_notes) +
          "</div>"
        : "") +
      shareDetailHtml(video) +
      "</div></div>" +
      '<div class="field mt-12"><span class="field-label">发送方式</span>' +
      '<select class="select" data-role="share-mode">' +
      SHARE_MODES.map(function (item) {
        return (
          '<option value="' + esc(item.value) + '">' + esc(item.label) + "</option>"
        );
      }).join("") +
      "</select>" +
      '<div class="field-help">「跟随后台设置」按「设置 → 冲浪抓取」里的直发视频 / 封面图开关执行；直发失败会自动回退封面图或纯文本。</div></div>' +
      '<div class="field mt-12"><span class="field-label">分享目标会话</span>' +
      '<select class="select" data-role="target-umo">' +
      options +
      "</select>" +
      '<div class="field-help">会以角色口吻把吐槽 + 视频标题 + 链接发送到目标会话；不选择时自动寻找最近活跃的 L3 私聊 / 会话。</div></div>';
    app.modal({
      title: "分享视频",
      body: body,
      actions: [
        { label: "取消" },
        {
          label: "分享",
          primary: true,
          icon: "link",
          onClick: async function (modalApp, bodyEl) {
            var selectEl = bodyEl.querySelector('[data-role="target-umo"]');
            var modeEl = bodyEl.querySelector('[data-role="share-mode"]');
            var targetUmo = selectEl ? String(selectEl.value || "").trim() : "";
            var shareMode = modeEl ? String(modeEl.value || "auto").trim() : "auto";
            var payload = {
              action: "share",
              soul_id: soulId(),
              video_id: String(video.video_id || video.id || ""),
              share_mode: shareMode
            };
            if (targetUmo) payload.target_umo = targetUmo;
            var data = await modalApp.apiPost("surfing/list_and_trigger", payload);
            var sentTo = (data && data.target_umo) || targetUmo || "默认会话";
            if (data && data.sent === false) {
              modalApp.toast("分享未送达（目标会话不在线），已记录到默认会话窗口");
            } else {
              var modeLabel = "";
              if (shareMode === "video") modeLabel = "（直发视频）";
              else if (shareMode === "cover") modeLabel = "（封面图文）";
              else if (shareMode === "text") modeLabel = "（纯文本）";
              modalApp.toast("已分享到 " + sentTo + modeLabel);
            }
            return true;
          }
        }
      ]
    });
  }

  function confirmDeleteVideo(videoId, rowId) {
    var app = S.app;
    var video = videoById(videoId, rowId);
    if (!app || !video) return;
    app
      .confirm({
        title: "删除冲浪记录",
        message:
          "确定从冲浪池删除《" +
          String(video.title || "未命名视频") +
          "》吗？删除后该视频不会再出现在分享列表里（不会影响原平台视频）。",
        danger: true,
        confirmLabel: "删除",
        onConfirm: async function () {
          var payload = {
            action: "delete",
            soul_id: soulId(),
            video_id: String(video.video_id || "")
          };
          if (video.id != null) payload.id = video.id;
          var data = await app.apiPost("surfing/list_and_trigger", payload);
          if (data && Array.isArray(data.videos)) S.videos = data.videos;
          paint();
          app.toast("已从冲浪池删除该视频");
        }
      })
      .then(function () {
        /* 结果已通过 toast 提示 */
      });
  }

  /* ------------------------------------------------------------------ *
   * 事件
   * ------------------------------------------------------------------ */
  function handleClick(event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var actionEl = target.closest("[data-action]");
    if (!actionEl) return;
    var action = actionEl.getAttribute("data-action");
    var app = S.app;
    if (!app) return;
    if (action === "open-settings") {
      app.openSettings("surfing");
    } else if (action === "reload") {
      reload(true);
    } else if (action === "toggle-manual-options") {
      S.manualOpen = !S.manualOpen;
      paint();
    } else if (action === "set-filter") {
      S.filter = actionEl.getAttribute("data-filter") || "all";
      paint();
    } else if (action === "toggle-notes") {
      var noteKey = actionEl.getAttribute("data-note-key") || "";
      S.expandedNotes[noteKey] = !S.expandedNotes[noteKey];
      paint();
    } else if (action === "surf") {
      triggerSurf(actionEl);
    } else if (action === "share-video") {
      openShareModal(actionEl.getAttribute("data-video-id"), actionEl.getAttribute("data-row-id"));
    } else if (action === "delete-video") {
      confirmDeleteVideo(actionEl.getAttribute("data-video-id"), actionEl.getAttribute("data-row-id"));
    } else if (action === "set-platform") {
      S.platform = actionEl.getAttribute("data-platform") || "";
      paint();
    }
  }

  function bindEvents(container, app) {
    container.addEventListener("click", handleClick);
    container.addEventListener("change", function (event) {
      var target = event.target;
      if (!target || !target.getAttribute) return;
      var role = target.getAttribute("data-role");
      if (role === "ignore-gate") {
        S.ignoreGate = !!target.checked;
      } else if (role === "surfing-enabled") {
        toggleSurfing(!!target.checked);
      } else if (role === "source-bilibili") {
        toggleSurfingSource("bilibili", !!target.checked);
      } else if (role === "source-douyin") {
        toggleSurfingSource("douyin", !!target.checked);
      }
    });
  }

  /* ------------------------------------------------------------------ *
   * 生命周期
   * ------------------------------------------------------------------ */
  async function render(container, app) {
    S.app = app;
    S.container = container;
    S.destroyed = false;
    S.videos = [];
    S.knownUmos = [];
    S.surfingEnabled = true;
    S.toggleBusy = false;
    S.busy = false;

    container.innerHTML =
      '<div class="loading"><span class="spinner"></span><span>加载冲浪池…</span></div>';
    bindEvents(container, app);
    try {
      await loadData(app);
      paint();
    } catch (err) {
      console.error("[OnlyYou] 冲浪页渲染失败：", err);
      container.innerHTML =
        '<div class="page-head"><h1 class="page-title">' +
        icon("surf", 18) +
        "冲浪</h1></div>" +
        '<div class="card"><div class="empty">' +
        icon("alert", 32) +
        '<div class="empty-title">冲浪池加载失败</div>' +
        '<div class="empty-text">' +
        esc((err && (err.message || err)) || "未知错误") +
        "</div>" +
        '<div class="row mt-12"><button class="btn btn-outline" type="button" data-action="reload">重试</button></div>' +
        "</div></div>";
    }
  }

  function destroy() {
    S.destroyed = true;
    S.app = null;
    S.container = null;
    S.videos = [];
    S.knownUmos = [];
    S.surfingEnabled = true;
    S.toggleBusy = false;
    S.busy = false;
  }

  window.OY_PAGES = window.OY_PAGES || {};
  window.OY_PAGES.surfing = {
    id: "surfing",
    title: "冲浪",
    icon: "surf",
    render: render,
    destroy: destroy
  };
})();
