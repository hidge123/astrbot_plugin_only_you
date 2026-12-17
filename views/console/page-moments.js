/**
 * OnlyYou Plugin Pages — 动态页 (`views/console/page-moments.js`)
 *
 * QQ 空间（Qzone）主动发说说与空间互动的管理页（v2.15）。
 *
 * 数据源：
 *   GET  `qzone/list_and_trigger?soul_id=` →
 *        { soul_id, qzone_enabled, manual_cookie_saved, manual_uin,
 *          status: { enabled, credentials: {uin, source, ready, cookie_present, error, message, ok},
 *                    can_publish, publish_blocked_reason,
 *                    gates: {posts_today, daily_max, last_post_at, cooldown_minutes,
 *                            next_post_in_minutes, trigger_probability},
 *                    switches: {auto_reply_comments, auto_like_friends, auto_comment_friends,
 *                               max_reply_rounds_per_user, roam_cooldown_minutes,
 *                               daily_friend_comment_max, interact_min_tier},
 *                    counts: {posts, interactions, friend_comments_today} },
 *          posts: [{tid, content, source_type, source_label, created_at, created_at_text,
 *                   comments: [{action_type, target_name, target_uin, target_content,
 *                               bot_reply, created_at_text}]}],
 *          interactions: [{tid, action_type, action_label, target_name, target_content,
 *                          bot_reply, post_content, created_at_text}],
 *          source_types: [{value, label}] }
 *   POST `qzone/list_and_trigger` { action, soul_id, ... } →
 *        toggle_qzone   {enabled}              → {qzone_enabled, soul}
 *        save_credentials {cookie, uin}        → {credentials, manual_cookie_saved, manual_uin}
 *        test_connection                       → {credentials}
 *        draft {source}                        → {content, source_type, source_label, chars, fallback}
 *        publish {content, source_type}        → {tid, content, posts, status}
 *        delete {tid}                          → {tid, remote_deleted, posts}
 *        check                                 → {stats, posts, interactions, status}
 *
 * 页面结构：顶部「角色空间状态卡」（总开关 + 鉴权状态 + 折叠的备用手动 Cookie / QQ 号 +
 * 测试连接）→ 创作与发布区（灵感切面 + ✨AI 拟稿 + 字数统计 + 发布）→ 双栏列表
 * （左：我的说说与评论区；右：好友空间互动记录）。
 *
 * 注册：window.OY_PAGES.moments = { id, title, icon, render(container, ctx), destroy() }
 */
(function () {
  "use strict";

  var SOURCE_HINTS = {
    "": "按当前状态自动挑选：优先刚忙完的事 / 近期冲浪观后感，其次人设日常",
    BUSY_AFTERMATH: "用今天刚结算的繁忙成果，写忙完那一刻的状态",
    SURF_THOUGHT: "结合最近刷到的高分视频，写刷完后的碎碎念",
    PERSONA_MOMENT: "结合当前时段氛围与角色卡里的生活细节，写日常",
    MEMORY_ECHO: "从近期记忆里提炼一条生活感慨（自动脱敏，不提具体人名）"
  };

  var TIER_LABELS = { 1: "L1 普通", 2: "◆L2 重要熟人", 3: "★L3 核心用户" };

  var S = {
    app: null,
    container: null,
    destroyed: false,
    loaded: false,
    busy: false,
    posts: [],
    interactions: [],
    status: null,
    enabled: false,
    sourceTypes: [],
    manualCookieSaved: false,
    manualCookieText: null,
    manualUin: "",
    /* composer */
    source: "",
    draftText: "",
    draftBusy: false,
    publishBusy: false,
    draftFallback: false,
    /* credential editor */
    credOpen: false,
    credBusy: false,
    credBaseline: "",
    /* per-card expanded floors */
    expanded: {}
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

  function soulId() {
    return (S.app && S.app.state && S.app.state.currentSoulId) || "";
  }

  function sourceLabel(value) {
    for (var i = 0; i < S.sourceTypes.length; i++) {
      if (S.sourceTypes[i].value === value) return S.sourceTypes[i].label;
    }
    return value || "说说";
  }

  function sourceOptions() {
    var items = [{ value: "", label: "自动挑选切面" }].concat(S.sourceTypes || []);
    return items;
  }

  /* ------------------------------------------------------------------ *
   * HTML：状态卡
   * ------------------------------------------------------------------ */
  function credentials() {
    return (S.status && S.status.credentials) || {};
  }

  function onebot() {
    return (S.status && S.status.onebot) || {};
  }

  function channelLabel() {
    var channel = (S.status && S.status.publish_channel) || "";
    if (channel === "onebot") return "协议端直发";
    if (channel === "cookie") return "Web Cookie";
    return "未就绪";
  }

  function statusCardHtml() {
    var on = S.enabled !== false;
    var cred = credentials();
    var ready = !!cred.ready;
    var gates = (S.status && S.status.gates) || {};
    var counts = (S.status && S.status.counts) || {};
    var dailyMax = num(gates.daily_max, 0);
    var stateTag = ready
      ? '<span class="tag tag-primary">' + icon("check", 11) + " 已连接</span>"
      : '<span class="tag tag-danger">未连接</span>';
    return (
      '<div class="card moment-status" data-role="qzone-status"><div class="card-body tight">' +
      '<label class="switch-row is-clickable" data-tip="QQ 空间动态总开关（按当前角色独立保存）">' +
      '<div class="switch-row-text">' +
      '<span class="switch-row-title">启用该角色 QQ 空间动态与互动</span>' +
      '<span class="switch-row-desc">开启后 IDLE 空闲心跳会主动发说说、回复自己说说下的好友评论，并巡访 ★L3 / ◆L2 好友空间点赞评论。</span>' +
      '<span class="tag ' +
      (on ? "tag-primary" : "tag-muted") +
      '" data-role="qzone-state-text">' +
      (on ? "已开启" : "已关闭") +
      "</span>" +
      "</div>" +
      '<span class="switch"><input type="checkbox" data-role="qzone-enabled"' +
      (on ? " checked" : "") +
      ' /><span class="switch-track"></span></span>' +
      "</label>" +
      (on
        ? ""
        : '<div class="text-xs muted mt-8" data-role="qzone-off-hint">已关闭：心跳不会再发说说或巡检空间，手动操作仍可用</div>') +
      /* ---- 鉴权状态 ---- */
      '<div class="moment-auth mt-12">' +
      '<div class="row-between wrap">' +
      '<div class="row wrap" style="gap:8px">' +
      '<span class="text-xs" style="font-weight:600">空间鉴权</span>' +
      stateTag +
      (cred.uin
        ? '<span class="tag tag-muted" data-tip="当前使用的 QQ 号">QQ ' +
          esc(cred.uin) +
          "</span>"
        : "") +
      (cred.source
        ? '<span class="tag tag-muted" data-tip="自动 = 协议端实时 Cookie；手动 = 备用 Cookie">' +
          esc(cred.source === "auto" ? "协议端自动" : "手动备用 Cookie") +
          "</span>"
        : "") +
      (onebot().can_post === true
        ? '<span class="tag tag-primary" data-tip="NapCat send_qzone_msg：发表 / 删除说说走协议端，不需要 Cookie">' +
          icon("zap", 11) +
          " 协议端直发" +
          "</span>"
        : "") +
      "</div>" +
      '<div class="row wrap" style="gap:6px">' +
      '<button class="btn btn-outline btn-sm" type="button" data-action="test-connection">' +
      icon("link", 13) +
      "测试空间连接</button>" +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="toggle-credentials" aria-expanded="' +
      (S.credOpen ? "true" : "false") +
      '">' +
      icon("key", 13) +
      "备用凭证 " +
      (S.credOpen ? "▴" : "▾") +
      "</button>" +
      "</div></div>" +
      '<div class="text-xs ' +
      (ready ? "muted" : "moment-warn") +
      '" data-role="qzone-cred-message">' +
      esc(cred.message || cred.error || "尚未获取空间凭证") +
      "</div>" +
      credentialEditorHtml() +
      "</div>" +
      /* ---- 门闸概览 ---- */
      '<div class="row wrap mt-12" style="gap:6px" data-role="qzone-gates">' +
      '<span class="tag">今日已发 ' +
      esc(num(gates.posts_today, 0)) +
      " / " +
      (dailyMax > 0 ? esc(dailyMax) : "不限") +
      " 条</span>" +
      '<span class="tag">发说说冷却 ' +
      esc(num(gates.cooldown_minutes, 0)) +
      " 分钟</span>" +
      '<span class="tag">触发概率 ' +
      esc(num(gates.trigger_probability, 0)) +
      "%</span>" +
      '<span class="tag">说说 ' +
      esc(num(counts.posts, 0)) +
      " 条</span>" +
      '<span class="tag">互动 ' +
      esc(num(counts.interactions, 0)) +
      " 次</span>" +
      '<span class="tag" data-tip="发表说说当前走的通道">通道 ' +
      esc(channelLabel()) +
      "</span>" +
      (S.status && S.status.can_publish === false
        ? '<span class="tag tag-muted" data-tip="' +
          esc(S.status.publish_blocked_reason || "") +
          '">' +
          esc(S.status.publish_blocked_reason || "当前不可自动发说说") +
          "</span>"
        : "") +
      "</div>" +
      "</div></div>"
    );
  }

  function credentialEditorHtml() {
    if (!S.credOpen) return "";
    return (
      '<div class="moment-cred-editor mt-8" data-role="qzone-cred-editor">' +
      '<div class="field"><span class="field-label">备用手动 Cookie</span>' +
      '<textarea class="textarea" rows="3" data-role="qzone-cookie" placeholder="uin=o0123456789; skey=...; p_skey=...">' +
      esc(S.manualCookieText || "") +
      "</textarea>" +
      '<div class="field-help">协议端不支持 get_cookies（或临时掉线）时使用。Cookie 只保存在该角色的 Soul JSON 里，不会写进日志。</div></div>' +
      '<div class="field"><span class="field-label">备用 QQ 号</span>' +
      '<input class="input" type="text" data-role="qzone-uin" placeholder="0123456789" value="' +
      esc(S.manualUin || "") +
      '" />' +
      '<div class="field-help">留空时自动从 Cookie 的 uin 字段解析。</div></div>' +
      '<div class="row" style="gap:8px">' +
      '<button class="btn btn-primary btn-sm" type="button" data-action="save-credentials">' +
      icon("save", 13) +
      "保存备用凭证</button>" +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="toggle-credentials">取消</button>' +
      "</div></div>"
    );
  }

  /* ------------------------------------------------------------------ *
   * HTML：创作与发布
   * ------------------------------------------------------------------ */
  function composerHtml() {
    var chars = (S.draftText || "").length;
    var options = sourceOptions()
      .map(function (item) {
        return (
          '<option value="' +
          esc(item.value) +
          '"' +
          (S.source === item.value ? " selected" : "") +
          ">" +
          esc(item.label) +
          "</option>"
        );
      })
      .join("");
    return (
      '<div class="card" data-role="qzone-composer"><div class="card-head"><div class="card-title">' +
      icon("sparkles", 15) +
      "创作与发布" +
      '<span class="card-sub">AI 拟稿后可自由修改</span></div>' +
      '<div class="card-actions">' +
      '<button class="btn btn-outline btn-sm" type="button" data-action="draft"' +
      (S.draftBusy ? ' disabled aria-busy="true"' : "") +
      ">" +
      icon("wand", 13) +
      (S.draftBusy ? "正在拟稿…" : "✨ AI 拟一条草稿") +
      "</button></div></div>" +
      '<div class="card-body tight">' +
      '<div class="field"><span class="field-label">灵感切面</span>' +
      '<select class="select" data-role="qzone-source">' +
      options +
      "</select>" +
      '<div class="field-help" data-role="qzone-source-hint">' +
      esc(SOURCE_HINTS[S.source] || SOURCE_HINTS[""]) +
      "</div></div>" +
      '<div class="field"><span class="field-label">说说正文</span>' +
      '<textarea class="textarea" rows="4" data-role="qzone-draft" placeholder="写点什么发到 QQ 空间…（20~80 字最像真人）">' +
      esc(S.draftText || "") +
      "</textarea>" +
      '<div class="row-between mt-4"><span class="text-xs muted">' +
      (S.draftFallback ? "⚠️ 没有合规素材或模型未生成内容，本次已跳过" : "发布前请确认不含隐私信息") +
      "</span>" +
      '<span class="text-xs muted" data-role="qzone-char-count">' +
      esc(chars) +
      " 字</span></div></div>" +
      '<div class="row" style="gap:8px">' +
      '<button class="btn btn-primary btn-sm" type="button" data-action="publish"' +
      (S.publishBusy || !String(S.draftText || "").trim() ? ' disabled' : "") +
      ">" +
      icon("upload", 13) +
      (S.publishBusy ? "正在发布…" : "发布到 QQ 空间") +
      "</button>" +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="clear-draft">清空</button>' +
      "</div>" +
      "</div></div>"
    );
  }

  /* ------------------------------------------------------------------ *
   * HTML：我的说说与评论区
   * ------------------------------------------------------------------ */
  function floorHtml(floor) {
    var isReply = String(floor.action_type || "") === "REPLY_COMMENT";
    var name = floor.target_name || floor.target_uin || "好友";
    if (isReply) {
      return (
        '<div class="moment-floor">' +
        '<div class="moment-floor-head"><span class="moment-floor-name">' +
        esc(name) +
        "</span><span class=\"text-xs muted\">" +
        esc(floor.created_at_text || "") +
        "</span></div>" +
        '<div class="moment-floor-text">' +
        esc(floor.target_content || "") +
        "</div>" +
        '<div class="moment-floor-reply">' +
        icon("arrow-right", 11) +
        "<span>你回复：" +
        esc(floor.bot_reply || "") +
        "</span></div></div>"
      );
    }
    return (
      '<div class="moment-floor is-ignored">' +
      '<div class="moment-floor-head"><span class="moment-floor-name">' +
      esc(name) +
      "</span><span class=\"text-xs muted\">" +
      esc(floor.created_at_text || "") +
      "</span></div>" +
      '<div class="moment-floor-text">' +
      esc(floor.target_content || "") +
      "</div>" +
      '<div class="text-xs muted">已读未回复（水评 / 话题已收尾 / 已达单帖往返上限）</div></div>'
    );
  }

  function postCardHtml(post) {
    var comments = Array.isArray(post.comments) ? post.comments : [];
    var replies = comments.filter(function (item) {
      return String(item.action_type) === "REPLY_COMMENT";
    });
    var tid = String(post.tid || "");
    var expanded = !!S.expanded[tid];
    var shown = expanded ? comments : replies.slice(-2);
    var floors = shown.map(floorHtml).join("");
    return (
      '<div class="moment-card" data-tid="' +
      esc(tid) +
      '">' +
      '<div class="moment-card-head">' +
      '<span class="tag tag-primary moment-source">' +
      esc(post.source_label || "说说") +
      "</span>" +
      '<span class="text-xs muted">' +
      esc(post.created_at_text || "") +
      "</span>" +
      '<span class="moment-spacer"></span>' +
      '<button class="icon-btn" type="button" data-action="delete-post" data-tid="' +
      esc(tid) +
      '" data-tip="删除这条说说" aria-label="删除说说">' +
      icon("trash", 13) +
      "</button></div>" +
      '<div class="moment-content">' +
      esc(post.content || "") +
      "</div>" +
      '<div class="moment-floors">' +
      (floors || '<div class="text-xs muted">这条说说下暂时还没有好友评论</div>') +
      "</div>" +
      (comments.length > replies.slice(-2).length
        ? '<div class="moment-card-foot"><button class="btn btn-ghost btn-xs" type="button" data-action="toggle-floors" data-tid="' +
          esc(tid) +
          '">' +
          (expanded
            ? "收起评论区"
            : "展开全部 " + comments.length + " 条评论") +
          "</button></div>"
        : "") +
      "</div>"
    );
  }

  function myPostsHtml() {
    if (!S.posts.length) {
      return (
        '<div class="card"><div class="empty">' +
        icon("moments", 32) +
        '<div class="empty-title">还没有发过说说</div>' +
        '<div class="empty-text">在上方创作区拟一条草稿发布，或在 IDLE 空闲时等心跳按灵感自动发一条。</div>' +
        "</div></div>"
      );
    }
    return S.posts.map(postCardHtml).join("");
  }

  /* ------------------------------------------------------------------ *
   * HTML：好友空间互动记录
   * ------------------------------------------------------------------ */
  function interactionHtml(item) {
    var isComment = String(item.action_type || "") === "COMMENT_FEED";
    return (
      '<div class="moment-interaction">' +
      '<div class="moment-interaction-head">' +
      '<span class="tag ' +
      (isComment ? "tag-primary" : "tag-muted") +
      '">' +
      esc(item.action_label || (isComment ? "评论" : "点赞")) +
      "</span>" +
      '<span class="moment-floor-name">' +
      esc(item.target_name || item.target_uin || "好友") +
      "</span>" +
      '<span class="text-xs muted">' +
      esc(item.created_at_text || "") +
      "</span></div>" +
      '<div class="moment-interaction-post">' +
      esc(item.post_content || item.target_content || "") +
      "</div>" +
      (isComment && item.bot_reply
        ? '<div class="moment-floor-reply">' + icon("arrow-right", 11) + "<span>你评论：" + esc(item.bot_reply) + "</span></div>"
        : "") +
      "</div>"
    );
  }

  function interactionsHtml() {
    if (!S.interactions.length) {
      return (
        '<div class="card"><div class="empty">' +
        icon("heart", 30) +
        '<div class="empty-title">还没有互动记录</div>' +
        '<div class="empty-text">IDLE 心跳巡访 ★L3 / ◆L2 好友空间时，会自动点赞并对适合接话的说说留一句评论。</div>' +
        "</div></div>"
      );
    }
    return S.interactions.map(interactionHtml).join("");
  }

  /* ------------------------------------------------------------------ *
   * 页面骨架
   * ------------------------------------------------------------------ */
  function pageHeadHtml() {
    var cred = credentials();
    return (
      '<div class="page-head"><h1 class="page-title">' +
      icon("moments", 18) +
      "动态" +
      '<span class="card-sub">' +
      esc(S.posts.length) +
      " 条说说 · " +
      esc(S.interactions.length) +
      " 次好友互动" +
      "</span></h1>" +
      '<div class="page-actions">' +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="reload">' +
      icon("refresh", 13) +
      "刷新</button>" +
      '<button class="btn btn-outline btn-sm" type="button" data-action="check"' +
      (S.busy ? ' disabled aria-busy="true"' : "") +
      ">" +
      icon("activity", 13) +
      (S.busy ? "巡检中…" : "立即巡检互动") +
      "</button>" +
      '<button class="btn btn-primary btn-sm" type="button" data-action="draft"' +
      (S.draftBusy ? " disabled" : "") +
      ">" +
      icon("wand", 13) +
      "AI 拟稿</button>" +
      "</div></div>" +
      (cred.ready
        ? ""
        : onebot().can_post === true
        ? '<div class="card moment-banner"><div class="card-body tight"><div class="row" style="gap:8px">' +
          icon("info", 14) +
          "<span class=\"text-xs\">发表 / 删除说说由协议端直接完成（免 Cookie）。回复评论、点赞好友与巡访好友动态仍需要一份浏览器 Cookie，可在下方「备用凭证」填写。</span>" +
          "</div></div></div>"
        : '<div class="card moment-banner"><div class="card-body tight"><div class="row" style="gap:8px">' +
          icon("alert", 14) +
          "<span class=\"text-xs\">尚未获取到 QQ 空间凭证：请先在「机器人接口」页把该角色绑定到 aiocqhttp 机器人，或在下方填写备用 Cookie。</span>" +
          "</div></div></div>")
    );
  }

  function listsHtml() {
    return (
      '<div class="grid-2 moment-lists">' +
      '<div class="moment-column"><div class="card"><div class="card-head"><div class="card-title">' +
      icon("message", 15) +
      "我的说说与评论区" +
      '<span class="card-sub">' +
      esc(S.posts.length) +
      " 条</span></div></div>" +
      '<div class="card-body flush"><div class="moment-list">' +
      myPostsHtml() +
      "</div></div></div></div>" +
      '<div class="moment-column"><div class="card"><div class="card-head"><div class="card-title">' +
      icon("heart", 15) +
      "好友空间互动记录" +
      '<span class="card-sub">' +
      esc(S.interactions.length) +
      " 次</span></div></div>" +
      '<div class="card-body flush"><div class="moment-list">' +
      interactionsHtml() +
      "</div></div></div></div>" +
      "</div>"
    );
  }

  function pageHtml() {
    return (
      pageHeadHtml() +
      statusCardHtml() +
      composerHtml() +
      listsHtml()
    );
  }

  function paint() {
    if (!S.container || S.destroyed) return;
    var scroller = S.container.closest ? S.container.closest(".main") : null;
    var top = scroller ? scroller.scrollTop : 0;
    var active = document.activeElement;
    var focusRole = active && active.getAttribute ? active.getAttribute("data-role") : "";
    S.container.innerHTML = pageHtml();
    if (scroller) scroller.scrollTop = top;
    if (focusRole) {
      var next = S.container.querySelector('[data-role="' + focusRole + '"]');
      if (next && next.focus) {
        try {
          next.focus();
        } catch (err) {
          /* ignore */
        }
      }
    }
  }

  /* ------------------------------------------------------------------ *
   * 数据加载
   * ------------------------------------------------------------------ */
  async function loadData(app) {
    var query = soulId() ? { soul_id: soulId() } : {};
    var data = await app.apiGet("qzone/list_and_trigger", query);
    if (!data || typeof data !== "object") {
      throw new Error("GET qzone/list_and_trigger 返回为空");
    }
    S.posts = Array.isArray(data.posts) ? data.posts : [];
    S.interactions = Array.isArray(data.interactions) ? data.interactions : [];
    S.status = data.status && typeof data.status === "object" ? data.status : null;
    S.enabled = data.qzone_enabled != null ? !!data.qzone_enabled : false;
    S.manualCookieSaved = !!data.manual_cookie_saved;
    S.manualUin = String(data.manual_uin || "");
    S.sourceTypes = Array.isArray(data.source_types) ? data.source_types : [];
    S.loaded = true;
    if (S.manualCookieText == null) S.manualCookieText = "";
  }

  async function reload(showToast) {
    if (!S.app || S.busy) return;
    S.busy = true;
    try {
      await loadData(S.app);
      paint();
      if (showToast) S.app.toast("空间动态已刷新");
    } catch (err) {
      S.app.toast("刷新空间动态失败：" + (err.message || err), true);
    } finally {
      S.busy = false;
    }
  }

  /* ------------------------------------------------------------------ *
   * 操作：总开关 / 凭证
   * ------------------------------------------------------------------ */
  async function toggleEnabled(enabled) {
    var app = S.app;
    if (!app || S.destroyed) return;
    var previous = S.enabled;
    var next = !!enabled;
    if (next === previous) return;
    S.enabled = next;
    paint();
    try {
      var data = await app.apiPost("qzone/list_and_trigger", {
        action: "toggle_qzone",
        soul_id: soulId(),
        enabled: next
      });
      if (S.destroyed) return;
      if (data && typeof data.qzone_enabled === "boolean") S.enabled = data.qzone_enabled;
      paint();
      app.toast(
        S.enabled
          ? "已开启该角色的 QQ 空间动态"
          : "已关闭：心跳不再发说说或巡检空间"
      );
    } catch (err) {
      if (S.destroyed) return;
      S.enabled = previous;
      paint();
      app.toast("切换空间动态总开关失败：" + (err.message || err), true);
    }
  }

  async function saveCredentials() {
    var app = S.app;
    if (!app || S.credBusy) return;
    var cookieEl = S.container.querySelector('[data-role="qzone-cookie"]');
    var uinEl = S.container.querySelector('[data-role="qzone-uin"]');
    var cookie = cookieEl ? String(cookieEl.value || "").trim() : "";
    var uin = uinEl ? String(uinEl.value || "").trim() : "";
    S.manualCookieText = cookie;
    S.manualUin = uin;
    S.credBusy = true;
    try {
      var data = await app.apiPost("qzone/list_and_trigger", {
        action: "save_credentials",
        soul_id: soulId(),
        cookie: cookie,
        uin: uin
      });
      if (S.destroyed) return;
      if (data && data.credentials) {
        S.status = Object.assign({}, S.status || {}, { credentials: data.credentials });
      }
      S.manualCookieSaved = !!(data && data.manual_cookie_saved);
      S.credOpen = false;
      paint();
      app.toast((data && data.message) || "备用凭证已保存");
    } catch (err) {
      if (S.destroyed) return;
      app.toast("保存备用凭证失败：" + (err.message || err), true);
    } finally {
      S.credBusy = false;
    }
  }

  async function testConnection() {
    var app = S.app;
    if (!app) return;
    try {
      var data = await app.apiPost("qzone/list_and_trigger", {
        action: "test_connection",
        soul_id: soulId()
      });
      if (S.destroyed) return;
      if (data && data.credentials) {
        S.status = Object.assign({}, S.status || {}, { credentials: data.credentials });
      }
      paint();
      var cred = (data && data.credentials) || {};
      app.toast(
        (data && data.message) || (cred.ready ? "空间连接正常" : "未能获取空间凭证"),
        !cred.ready
      );
    } catch (err) {
      if (S.destroyed) return;
      app.toast("测试空间连接失败：" + (err.message || err), true);
    }
  }

  /* ------------------------------------------------------------------ *
   * 操作：AI 拟稿 / 发布 / 删除 / 巡检
   * ------------------------------------------------------------------ */
  async function draft() {
    var app = S.app;
    if (!app || S.draftBusy) return;
    S.draftBusy = true;
    paint();
    try {
      var data = await app.apiPost("qzone/list_and_trigger", {
        action: "draft",
        soul_id: soulId(),
        source: S.source
      });
      if (S.destroyed) return;
      if (data && data.content) {
        S.draftText = String(data.content);
        S.draftFallback = !!data.fallback;
        if (data.source_type) S.source = data.source_type;
        app.toast(
          "已拟好一条" + (data.source_label || "说说") + "草稿" +
            (data.fallback ? "（模型不可用，使用兜底文案）" : "")
        );
      } else {
        S.draftFallback = !!(data && data.skipped);
        app.toast(
          (data && data.message) || "没有合规素材或模型未生成内容，本次已跳过",
          true
        );
      }
    } catch (err) {
      if (S.destroyed) return;
      app.toast("AI 拟稿失败：" + (err.message || err), true);
    } finally {
      S.draftBusy = false;
      paint();
    }
  }

  async function publish() {
    var app = S.app;
    if (!app || S.publishBusy) return;
    var text = String(S.draftText || "").trim();
    if (!text) {
      app.toast("说说正文不能为空", true);
      return;
    }
    S.publishBusy = true;
    paint();
    try {
      var data = await app.apiPost("qzone/list_and_trigger", {
        action: "publish",
        soul_id: soulId(),
        content: text,
        source_type: S.source || "MANUAL"
      });
      if (S.destroyed) return;
      if (data && Array.isArray(data.posts)) S.posts = data.posts;
      if (data && data.status) S.status = data.status;
      S.draftText = "";
      S.draftFallback = false;
      var via = (data && data.via) || "";
      app.toast(
        (data && data.message) || "已发布到 QQ 空间" + (via === "onebot" ? "（协议端直发）" : "")
      );
    } catch (err) {
      if (S.destroyed) return;
      app.toast("发布失败：" + (err.message || err), true);
    } finally {
      S.publishBusy = false;
      paint();
    }
  }

  function confirmDelete(post) {
    var app = S.app;
    if (!app) return;
    app
      .confirm({
        title: "删除说说",
        message:
          "确定删除这条说说吗？\n\n「" +
          String(post.content || "").slice(0, 60) +
          "」\n\n会同时尝试删除 QQ 空间线上的说说与本地互动记录。",
        danger: true,
        confirmLabel: "删除",
        onConfirm: async function () {
          var data = await app.apiPost("qzone/list_and_trigger", {
            action: "delete",
            soul_id: soulId(),
            tid: String(post.tid || "")
          });
          if (data && Array.isArray(data.posts)) S.posts = data.posts;
          paint();
          app.toast(
            (data && data.message) ||
              ((data && data.via === "onebot" ? "已通过协议端删除说说" : "已删除说说")),
            data && data.remote_deleted === false
          );
        }
      })
      .then(function () {
        /* toast already reported the result */
      });
  }

  async function checkNow() {
    var app = S.app;
    if (!app || S.busy) return;
    S.busy = true;
    paint();
    try {
      var data = await app.apiPost("qzone/list_and_trigger", {
        action: "check",
        soul_id: soulId()
      });
      if (S.destroyed) return;
      if (data && Array.isArray(data.posts)) S.posts = data.posts;
      if (data && Array.isArray(data.interactions)) S.interactions = data.interactions;
      if (data && data.status) S.status = data.status;
      var stats = (data && data.stats) || {};
      app.toast(
        (data && data.message) ||
          "巡检完成：回复 " +
            num(stats.replied, 0) +
            " / 点赞 " +
            num(stats.liked, 0) +
            " / 评论 " +
            num(stats.commented, 0)
      );
    } catch (err) {
      if (S.destroyed) return;
      app.toast("巡检空间互动失败：" + (err.message || err), true);
    } finally {
      S.busy = false;
      paint();
    }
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
    if (!S.app) return;
    if (action === "reload") {
      reload(true);
    } else if (action === "toggle-credentials") {
      S.credOpen = !S.credOpen;
      if (S.credOpen) {
        if (S.manualCookieText == null) S.manualCookieText = "";
        S.credBaseline = String(S.manualCookieText || "");
      }
      paint();
    } else if (action === "save-credentials") {
      saveCredentials();
    } else if (action === "test-connection") {
      testConnection();
    } else if (action === "draft") {
      draft();
    } else if (action === "publish") {
      publish();
    } else if (action === "clear-draft") {
      S.draftText = "";
      S.draftFallback = false;
      paint();
    } else if (action === "check") {
      checkNow();
    } else if (action === "delete-post") {
      var tid = actionEl.getAttribute("data-tid") || "";
      var post = null;
      for (var i = 0; i < S.posts.length; i++) {
        if (String(S.posts[i].tid) === tid) {
          post = S.posts[i];
          break;
        }
      }
      if (post) confirmDelete(post);
    } else if (action === "toggle-floors") {
      var key = actionEl.getAttribute("data-tid") || "";
      S.expanded[key] = !S.expanded[key];
      paint();
    }
  }

  function handleInput(event) {
    var target = event.target;
    if (!target || !target.getAttribute) return;
    var role = target.getAttribute("data-role");
    if (role === "qzone-draft") {
      S.draftText = String(target.value || "");
      S.draftFallback = false;
      var counter = S.container.querySelector('[data-role="qzone-char-count"]');
      if (counter) counter.textContent = S.draftText.length + " 字";
      var publishBtn = S.container.querySelector('[data-action="publish"]');
      if (publishBtn) publishBtn.disabled = !S.draftText.trim();
    } else if (role === "qzone-cookie") {
      S.manualCookieText = String(target.value || "");
    } else if (role === "qzone-uin") {
      S.manualUin = String(target.value || "");
    }
  }

  function handleChange(event) {
    var target = event.target;
    if (!target || !target.getAttribute) return;
    var role = target.getAttribute("data-role");
    if (role === "qzone-enabled") {
      toggleEnabled(!!target.checked);
    } else if (role === "qzone-source") {
      S.source = String(target.value || "");
      paint();
    }
  }

  function bindEvents(container) {
    container.addEventListener("click", handleClick);
    container.addEventListener("input", handleInput);
    container.addEventListener("change", handleChange);
  }

  /**
   * 页面未保存修改守卫（app.js 路由 / 切换角色 / beforeunload 会调用）：
   * 草稿正文有内容，或备用凭证编辑区里有未保存的 Cookie，都视为 dirty。
   */
  function isDirty() {
    if (!S.loaded || S.destroyed) return false;
    if (String(S.draftText || "").trim()) return true;
    if (S.credOpen) {
      var cookie = String(S.manualCookieText || "").trim();
      if (cookie && cookie !== String(S.credBaseline || "")) return true;
    }
    return false;
  }

  /* ------------------------------------------------------------------ *
   * 生命周期
   * ------------------------------------------------------------------ */
  async function render(container, app) {
    S.app = app;
    S.container = container;
    S.destroyed = false;
    S.posts = [];
    S.interactions = [];
    S.status = null;
    S.enabled = false;
    S.busy = false;
    S.draftBusy = false;
    S.publishBusy = false;
    S.credBusy = false;
    S.credOpen = false;
    S.credBaseline = "";
    S.manualCookieText = null;
    S.manualUin = "";
    S.source = "";
    S.draftText = "";
    S.draftFallback = false;
    S.expanded = {};

    container.innerHTML =
      '<div class="loading"><span class="spinner"></span><span>加载 QQ 空间动态…</span></div>';
    bindEvents(container);
    try {
      await loadData(app);
      paint();
    } catch (err) {
      console.error("[OnlyYou] 动态页渲染失败：", err);
      container.innerHTML =
        '<div class="page-head"><h1 class="page-title">' +
        icon("moments", 18) +
        "动态</h1></div>" +
        '<div class="card"><div class="empty">' +
        icon("alert", 32) +
        '<div class="empty-title">空间动态加载失败</div>' +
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
    S.posts = [];
    S.interactions = [];
    S.status = null;
    S.loaded = false;
  }

  window.OY_PAGES = window.OY_PAGES || {};
  window.OY_PAGES.moments = {
    id: "moments",
    title: "动态",
    icon: "moments",
    render: render,
    destroy: destroy,
    isDirty: isDirty
  };
})();
