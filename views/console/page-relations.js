/**
 * OnlyYou Plugin Pages — 关系与群聊页 (`views/console/page-relations.js`)
 *
 * v2.8 重设计（契约 §7.1 / §7.2）：废弃三列看板 / HTML5 拖拽 / 编辑抽屉 / 「⋯」小菜单，
 * 改为「筛选 chips + 即时搜索 + ★L3→◆L2→L1 横向列表行 + 居中宽幅详情弹窗 + 💬群聊卡片」。
 *
 * v2.9 按角色（Soul）作用域（契约 §5）：
 *   - 身份全局、关系按角色：display_name / platform_ids 属全局身份，tier / affinity /
 *     nickname / attitude 属「当前角色」的关系档案；页面头部显示当前角色名与作用域提示。
 *   - 数据源：GET `users/list?soul_id=当前角色` → {
 *       soul_id, users: [UserProfile + soul_id],
 *       counts: { l3_count, l2_count, l1_count, total },
 *       groups: [GroupItem]   // 由后端按当前角色过滤
 *     }
 *     POST `users/update`（update / merge / delete / 群档案 action）请求体统一带 soul_id。
 *   - 合并用户：弹窗改为 `<select>` 下拉选择「当前角色关系列表中的其他用户」，
 *     不再手输 secondary_uid；合并目标不在当前角色列表时展示后端错误 message。
 *
 * ★L3 = 管理员级：不参与好感度计算，也不会被好感度自动晋升（自动晋升只到 L2）。
 * 由 AstrBot admins_id 自动确定，也可在详情弹窗里显式设为 L3。
 *
 * 注册：window.OY_PAGES.relations = { id, title, icon, render(container, ctx), destroy() }
 */
(function () {
  "use strict";

  var TIER_META = {
    3: {
      label: "★L3 核心用户",
      short: "★L3 核心",
      color: "var(--tier-l3)",
      icon: "spark",
      tip: "管理员级：免好感度 · 不参与自动晋升"
    },
    2: {
      label: "◆L2 重要熟人",
      short: "◆L2 重要",
      color: "var(--tier-l2)",
      icon: "heart",
      tip: "重要熟人：好感度自动晋升只到 L2"
    },
    1: {
      label: "L1 普通",
      short: "L1 普通",
      color: "var(--tier-l1)",
      icon: "user",
      tip: "普通群友：互动变多会自动晋升 L2"
    }
  };
  var TIER_ORDER = [3, 2, 1];
  var FILTER_CHIPS = [
    { key: "", label: "全部" },
    { key: "3", label: "★L3 核心" },
    { key: "2", label: "◆L2 重要" },
    { key: "1", label: "L1 普通" },
    { key: "groups", label: "💬 群聊" }
  ];
  var ATTITUDE_MAX = 300;
  var L3_WARNING = "★L3 为管理员级，不参与好感度计算与自动晋升";
  /* AI 印象画像（只读）：固定 5 个分区 + 标签芯片；仅提供清除动作，不提供写入。 */
  var PORTRAIT_META = {
    user: {
      title: "AI 印象画像（只读）",
      clearAction: "clear_user_portrait",
      clearLabel: "清除画像",
      tagsLabel: "印象标签",
      empty:
        "尚未生成 AI 印象画像：AI 会在与该用户的对话积累足够轮数后自动提炼并只读展示在这里，无法手动填写。",
      labels: [
        { key: "identity", label: "身份与近况" },
        { key: "personality", label: "性格与表达风格" },
        { key: "interests", label: "兴趣偏好与雷区" },
        { key: "dynamics", label: "与当前角色的相处模式与边界" }
      ]
    },
    group: {
      title: "AI 印象画像（只读）",
      clearAction: "clear_group_portrait",
      clearLabel: "清除画像",
      tagsLabel: "高频话题标签",
      empty:
        "尚未生成 AI 印象画像：AI 会在本群消息积累足够轮数后自动提炼并只读展示在这里，无法手动填写。",
      labels: [
        { key: "positioning", label: "群定位与常聊主题" },
        { key: "atmosphere", label: "群聊氛围与节奏" },
        { key: "members", label: "群内活跃生态印象" },
        { key: "bot_role", label: "角色在群里的自然定位与插话分寸" }
      ]
    }
  };

  var S = {
    app: null,
    container: null,
    destroyed: false,
    soulId: "",
    users: [],
    groups: [],
    counts: { l3_count: 0, l2_count: 0, l1_count: 0, total: 0 },
    filter: "",
    keyword: "",
    busy: false,
    modalDirty: false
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

  function safeList(value) {
    return Array.isArray(value) ? value : [];
  }

  /** 统一把秒级时间戳归一为秒（兼容毫秒 / 空值）。 */
  function toSeconds(value) {
    var n = Number(value);
    if (!isFinite(n) || n <= 0) return 0;
    if (n > 1e12) n = Math.floor(n / 1000);
    return n;
  }

  /** 相对时间：刚刚 / N 分钟前 / N 小时前 / N 天前 / 日期；0 / 空 → 未知。 */
  function fmtAgo(value) {
    var ts = toSeconds(value);
    if (!ts) return "未知";
    var diff = Math.max(0, Math.floor(Date.now() / 1000) - ts);
    if (diff < 60) return "刚刚";
    if (diff < 3600) return Math.floor(diff / 60) + " 分钟前";
    if (diff < 86400) return Math.floor(diff / 3600) + " 小时前";
    if (diff < 86400 * 30) return Math.floor(diff / 86400) + " 天前";
    var date = new Date(ts * 1000);
    var pad = function (n) {
      return n < 10 ? "0" + n : String(n);
    };
    return date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate());
  }

  function tierMeta(tier) {
    return TIER_META[Number(tier)] || TIER_META[1];
  }

  function computeCounts(users) {
    var counts = { l3_count: 0, l2_count: 0, l1_count: 0, total: users.length };
    users.forEach(function (user) {
      var tier = Number(user && user.tier) || 1;
      if (tier === 3) counts.l3_count += 1;
      else if (tier === 2) counts.l2_count += 1;
      else counts.l1_count += 1;
    });
    return counts;
  }

  function nameOf(user) {
    if (!user) return "未命名用户";
    return String(user.display_name || user.nickname || user.global_uid || "未命名用户");
  }

  function nicknameOf(user) {
    return String((user && user.nickname) || "");
  }

  /** v2.11：主动回复开关（缺省 / 旧数据视为开启）。 */
  function proactiveEnabledOf(item) {
    if (!item) return true;
    var value = item.proactive_enabled;
    if (value === undefined || value === null || value === "") return true;
    if (typeof value === "boolean") return value;
    if (typeof value === "number") return value !== 0;
    var text = String(value).trim().toLowerCase();
    return text !== "0" && text !== "false" && text !== "off" && text !== "no";
  }

  /** v2.11：用户 / 群聊弹窗里的「允许主动回复」开关行（复用全局 .switch 组件）。 */
  function proactiveSwitchHtml(role, enabled, titleHtml, descHtml) {
    return (
      '<div class="field is-full">' +
      '<div class="switch-row">' +
      '<div class="switch-row-text">' +
      '<span class="switch-row-title">' +
      titleHtml +
      "</span>" +
      '<span class="switch-row-desc">' +
      descHtml +
      "</span></div>" +
      '<label class="switch" data-tip="允许当前角色主动回复该会话">' +
      '<input type="checkbox" data-role="' +
      esc(role) +
      '"' +
      (enabled ? " checked" : "") +
      ' /><span class="switch-track"></span></label>' +
      "</div>" +
      '<div class="field-help">关闭后只会停止「Bot 主动发起」的消息；用户 / 群友发来的消息与 @ 仍会正常回复。</div>' +
      "</div>"
    );
  }

  /** 归一化只读画像 payload：{ fields, updated_at, revision, sample_count }。 */
  function normalizePortrait(raw) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
    var rawFields = raw.fields;
    if (!rawFields || typeof rawFields !== "object" || Array.isArray(rawFields)) {
      return null;
    }
    var fields = {};
    Object.keys(rawFields).forEach(function (key) {
      if (key === "tags") return;
      fields[key] = rawFields[key] == null ? "" : String(rawFields[key]);
    });
    fields.tags = safeList(rawFields.tags)
      .map(function (tag) {
        return String(tag == null ? "" : tag).trim();
      })
      .filter(Boolean);
    return {
      fields: fields,
      updated_at: num(raw.updated_at, 0),
      revision: num(raw.revision, 0),
      sample_count: num(raw.sample_count, 0)
    };
  }

  /** 「AI 印象画像（只读）」卡片：空态 / 5 分区 + 标签芯片 / 右上角清除按钮。 */
  function portraitCardHtml(kind, rawPortrait, targetId) {
    var meta = PORTRAIT_META[kind] || PORTRAIT_META.user;
    var portrait = normalizePortrait(rawPortrait);
    var idAttr =
      kind === "group"
        ? ' data-umo="' + esc(targetId == null ? "" : targetId) + '"'
        : ' data-uid="' + esc(targetId == null ? "" : targetId) + '"';
    var head =
      '<div class="rel-portrait-head">' +
      '<div class="rel-portrait-title">' +
      icon("spark", 13) +
      "<span>" +
      esc(meta.title) +
      "</span>" +
      '<span class="rel-portrait-badge" data-tip="由 AI 根据对话自主提炼：页面只读展示，只能清除后等待重新提炼">只读 · AI 自动提炼</span>' +
      "</div>" +
      '<button class="btn btn-outline btn-sm rel-portrait-clear" type="button" data-action="' +
      meta.clearAction +
      '"' +
      idAttr +
      (portrait ? "" : ' disabled data-tip="暂无 AI 印象画像可清除"') +
      ">" +
      icon("trash", 13) +
      esc(meta.clearLabel) +
      "</button></div>";
    if (!portrait) {
      return (
        '<div class="rel-portrait-card is-empty" data-role="portrait-card" data-portrait-kind="' +
        kind +
        '">' +
        head +
        '<div class="rel-portrait-empty">' +
        icon("info", 13) +
        "<span>" +
        esc(meta.empty) +
        "</span></div></div>"
      );
    }
    var fieldsHtml = meta.labels
      .map(function (item) {
        var value = String(
          portrait.fields[item.key] == null ? "" : portrait.fields[item.key]
        ).trim();
        return (
          '<div class="rel-portrait-field' +
          (value ? "" : " is-empty") +
          '" data-portrait-field="' +
          esc(item.key) +
          '">' +
          '<span class="rel-portrait-label">' +
          esc(item.label) +
          "</span>" +
          '<span class="rel-portrait-value">' +
          esc(value || "—") +
          "</span></div>"
        );
      })
      .join("");
    var tags = safeList(portrait.fields.tags);
    var tagsHtml = tags.length
      ? tags
          .map(function (tag) {
            return '<span class="tag rel-portrait-tag">' + esc(tag) + "</span>";
          })
          .join("")
      : '<span class="text-xs muted">暂无标签</span>';
    var metaHtml =
      '<div class="rel-portrait-meta">' +
      icon("clock", 12) +
      "<span>更新于 " +
      esc(fmtAgo(portrait.updated_at)) +
      "</span>" +
      "<span>· 第 " +
      esc(portrait.revision) +
      " 次提炼</span>" +
      "<span>· 累计样本 " +
      esc(portrait.sample_count) +
      " 条</span></div>";
    return (
      '<div class="rel-portrait-card" data-role="portrait-card" data-portrait-kind="' +
      kind +
      '">' +
      head +
      '<div class="rel-portrait-grid">' +
      fieldsHtml +
      '<div class="rel-portrait-field is-full" data-portrait-field="tags">' +
      '<span class="rel-portrait-label">' +
      esc(meta.tagsLabel) +
      "</span>" +
      '<span class="rel-portrait-tags">' +
      tagsHtml +
      "</span></div></div>" +
      metaHtml +
      "</div>"
    );
  }

  /** 清除画像后原位刷新详情弹窗里的只读卡片（不关闭弹窗 / 不丢未保存编辑）。 */
  function refreshPortraitCard(kind, targetId, portrait) {
    if (typeof document === "undefined") return;
    var card = document.querySelector(
      '#modal-root .modal-body [data-role="portrait-card"][data-portrait-kind="' +
        kind +
        '"]'
    );
    if (!card) return;
    card.outerHTML = portraitCardHtml(kind, portrait, targetId);
  }

  function findUser(uid) {
    var wanted = String(uid == null ? "" : uid);
    for (var i = 0; i < S.users.length; i++) {
      if (S.users[i] && String(S.users[i].global_uid) === wanted) return S.users[i];
    }
    return null;
  }

  /* ------------------------------------------------------------------ *
   * v2.9 当前角色作用域
   * ------------------------------------------------------------------ */

  /** 当前角色 soul_id：以 app.state.currentSoulId 为准，加载回显兜底。 */
  function currentSoulId() {
    var state = S.app && S.app.state ? S.app.state : {};
    return String(state.currentSoulId || S.soulId || "");
  }

  /** 当前角色显示名（角色卡 identity.name 优先，回退 soul_id）。 */
  function currentSoulName() {
    var state = S.app && S.app.state ? S.app.state : {};
    var soul = state.currentSoul;
    var name = soul && (soul.name || soul.soul_id);
    return String(name || state.currentSoulId || S.soulId || "");
  }

  /** users/update 的公共作用域字段：所有写操作都带当前角色 soul_id（契约 §5.1）。 */
  function scopeBody(extra) {
    var body = { soul_id: currentSoulId() };
    if (extra) {
      Object.keys(extra).forEach(function (key) {
        body[key] = extra[key];
      });
    }
    return body;
  }

  /** 全局身份字段提示标签（显示名 / 平台账号） */
  function scopeTagHtml(kind) {
    if (kind === "global") {
      return '<span class="rel-scope-tag is-global" data-tip="全局身份：所有角色共用，修改后影响所有角色">全局身份</span>';
    }
    return '<span class="rel-scope-tag" data-tip="当前角色关系：只作用于当前角色，其他角色互不影响">当前角色</span>';
  }

  function normalizeGroup(raw) {
    var group = raw && typeof raw === "object" ? raw : {};
    var umo = String(group.umo || "");
    var groupId = String(group.group_id || "");
    if (!groupId) {
      var parts = umo.split(":");
      groupId = parts.length > 2 ? parts[parts.length - 1] : umo;
    }
    return {
      umo: umo,
      group_id: groupId,
      platform_id: String(group.platform_id || umo.split(":")[0] || ""),
      display_name: String(group.display_name || ("群聊 " + (groupId || "-"))),
      notes: String(group.notes == null ? "" : group.notes),
      bound_soul_id: String(group.bound_soul_id || ""),
      bound_soul_name: String(group.bound_soul_name || ""),
      /* v2.11：主动回复开关必须随 group 档案一起保留，否则保存后重新打开弹窗/
         行标记会因字段丢失而回退成「开启」（normalize 白名单曾漏掉该字段）。 */
      proactive_enabled: proactiveEnabledOf(group),
      /* 只读 AI 画像必须随 normalize 白名单保留，否则保存后重开弹窗会丢失画像。 */
      portrait:
        group.portrait && typeof group.portrait === "object" && !Array.isArray(group.portrait)
          ? group.portrait
          : null,
      window_count: num(group.window_count, 0),
      unread_count: num(group.unread_count, 0),
      last_active_at: num(group.last_active_at, 0)
    };
  }

  function normalizeGroups(list) {
    return safeList(list).map(normalizeGroup);
  }

  function findGroup(umo) {
    var wanted = String(umo == null ? "" : umo);
    for (var i = 0; i < S.groups.length; i++) {
      if (S.groups[i] && S.groups[i].umo === wanted) return S.groups[i];
    }
    return null;
  }

  /** 头像内部 HTML：优先使用 app.renderAvatarInner（图片 / Emoji / 首字回退）。 */
  function avatarInner(avatarVal, fallbackName) {
    if (S.app && typeof S.app.renderAvatarInner === "function") {
      return S.app.renderAvatarInner(avatarVal, fallbackName);
    }
    var raw = String(avatarVal == null ? "" : avatarVal).trim();
    if (raw) return esc(raw);
    var name = String(fallbackName == null ? "" : fallbackName).trim();
    return esc(name ? name.slice(0, 1) : "?");
  }

  function affinityPercent(value) {
    var n = num(value, 0);
    if (n <= 0) return 0;
    return Math.max(2, Math.min(100, n));
  }

  /** 平台标签：从 platform_ids 里按平台聚合（qq:123 / qq:456 → `qq ×2`）。
   *  v2.8.4：不含冒号的旧版裸 ID 不是平台账号，单独渲染为「旧格式」告警标签。 */
  function platformTagsHtml(platformIds, limit) {
    var ids = safeList(platformIds);
    if (!ids.length) return "";
    var order = [];
    var counter = {};
    var legacy = 0;
    ids.forEach(function (item) {
      var text = String(item == null ? "" : item).trim();
      if (!text) return;
      if (text.indexOf(":") < 0) {
        legacy += 1;
        return;
      }
      var platform = text.split(":")[0] || "账号";
      if (!Object.prototype.hasOwnProperty.call(counter, platform)) {
        counter[platform] = 0;
        order.push(platform);
      }
      counter[platform] += 1;
    });
    if (!order.length && !legacy) return "";
    var max = limit || 3;
    var html = order
      .slice(0, max)
      .map(function (platform) {
        var count = counter[platform] > 1 ? " ×" + counter[platform] : "";
        return (
          '<span class="tag rel-platform-tag" data-tip="' +
          esc(platform + " 平台账号") +
          '">' +
          esc(platform + count) +
          "</span>"
        );
      })
      .join("");
    if (order.length > max) {
      html += '<span class="tag tag-muted rel-platform-more">+' + (order.length - max) + "</span>";
    }
    if (legacy) {
      html +=
        '<span class="tag rel-platform-tag is-legacy" data-tip="旧版数据：只有 global_uid、缺少 platform_id 前缀。打开详情补全平台或删除该行。">' +
        icon("alert", 11) +
        " 旧格式 " +
        legacy +
        "</span>";
    }
    return '<span class="rel-platform-tags">' + html + "</span>";
  }

  /** 已知机器人接口（来自角色绑定 / 历史会话 UMO），用于平台账号输入联想。 */
  /** 平台候选：只包含**当前角色**已绑定的机器人接口，未绑定平台不进入下拉。 */
  function knownPlatformIds(app) {
    var state = app && app.state ? app.state : {};
    var soul = state.currentSoul || null;
    if (!soul || !safeList(soul.bound_platforms).length) {
      var currentId = String(state.currentSoulId || "");
      var souls = safeList(state.souls);
      for (var i = 0; i < souls.length; i++) {
        var item = souls[i];
        if (item && String(item.soul_id || "") === currentId) {
          soul = item;
          break;
        }
      }
    }
    var order = [];
    var seen = {};
    safeList(soul && soul.bound_platforms).forEach(function (pid) {
      var text = String(pid == null ? "" : pid).trim();
      if (!text || seen[text]) return;
      seen[text] = 1;
      order.push(text);
    });
    return order;
  }

  /* ------------------------------------------------------------------ *
   * 客户端筛选 / 搜索（即时，与 chips 组合）
   * ------------------------------------------------------------------ */
  function keywordText() {
    return String(S.keyword || "").trim().toLowerCase();
  }

  function userMatches(user) {
    var kw = keywordText();
    if (!kw) return true;
    var text = [
      user.display_name,
      user.nickname,
      user.global_uid,
      safeList(user.platform_ids).join(" "),
      user.attitude,
      user.tier_label
    ]
      .map(function (item) {
        return String(item == null ? "" : item);
      })
      .join(" ")
      .toLowerCase();
    return text.indexOf(kw) >= 0;
  }

  function groupMatches(group) {
    var kw = keywordText();
    if (!kw) return true;
    var text = [
      group.display_name,
      group.group_id,
      group.umo,
      group.platform_id,
      group.notes,
      group.bound_soul_name,
      group.bound_soul_id
    ]
      .map(function (item) {
        return String(item == null ? "" : item);
      })
      .join(" ")
      .toLowerCase();
    return text.indexOf(kw) >= 0;
  }

  function filteredUsers() {
    return S.users.filter(userMatches);
  }

  function filteredGroups() {
    return S.groups.filter(groupMatches);
  }

  /** 当前筛选 chip 下需要展示的用户 / 群聊（搜索已经在内部生效）。 */
  function visibleEntities() {
    if (S.filter === "groups") return { users: [], groups: filteredGroups() };
    if (S.filter) {
      var tier = Number(S.filter);
      return {
        users: filteredUsers().filter(function (user) {
          return (Number(user.tier) || 1) === tier;
        }),
        groups: []
      };
    }
    return { users: filteredUsers(), groups: filteredGroups() };
  }

  /* ------------------------------------------------------------------ *
   * 空态
   * ------------------------------------------------------------------ */
  function emptyStateHtml() {
    var soulName = currentSoulName();
    var title = soulName
      ? "当前角色「" + soulName + "」还没有任何关系或群聊档案"
      : "还没有任何关系或群聊档案";
    var text =
      "在群聊 / 私聊里和 Bot 互动后，用户与群聊会自动出现在这里；也可以在「会话」页查看机器人接口绑定。切换顶部角色可查看其他角色的关系档案。";
    var actions = "";
    if (S.keyword) {
      title = "没有找到匹配的关系或群聊";
      text =
        "关键词「" +
        S.keyword +
        "」没有命中用户名称、昵称、UID、平台账号、专属态度、群名、群号或 UMO。试试换个关键词。";
      actions =
        '<button class="btn btn-outline" type="button" data-action="clear-search">' +
        icon("close", 13) +
        "清空搜索</button>";
    } else if (S.filter === "groups") {
      title = "还没有群聊档案";
      text =
        "Bot 在群聊里收到消息后会自动记录群聊档案（群名、滑窗条数、未读数与最近活跃时间）。";
    } else if (S.filter) {
      var meta = tierMeta(Number(S.filter));
      title = "还没有 " + meta.label + " 用户";
      text =
        Number(S.filter) === 3
          ? "★L3 为管理员级：平台管理员身份会自动成为 L3，也可以在用户详情里显式设置。"
          : "在群聊 / 私聊里和 Bot 互动后，用户会自动出现在这里。";
    }
    return (
      '<div class="card rel-empty-card"><div class="empty">' +
      icon("relations", 32) +
      '<div class="empty-title">' +
      esc(title) +
      "</div>" +
      '<div class="empty-text">' +
      esc(text) +
      "</div>" +
      '<div class="row mt-12">' + actions + "</div>" +
      "</div></div>"
    );
  }

  function sectionEmptyHtml(message) {
    return '<div class="rel-section-empty">' + esc(message) + "</div>";
  }

  /* ------------------------------------------------------------------ *
   * 列表行
   * ------------------------------------------------------------------ */
  function affinityCellHtml(user, tier) {
    if (tier === 3) {
      return (
        '<div class="rel-row-affinity is-admin">' +
        '<span class="tag tag-primary rel-admin-tag">管理员级 · 免好感</span>' +
        '<span class="rel-row-affinity-label">不参与好感度计算</span>' +
        "</div>"
      );
    }
    var affinity = num(user.affinity, 0);
    return (
      '<div class="rel-row-affinity">' +
      '<span class="rel-row-affinity-label"><span>好感度</span><span>' +
      esc(affinity.toFixed(1)) +
      "</span></span>" +
      '<div class="mini-bar"><i style="width:' +
      affinityPercent(affinity).toFixed(1) +
      '%"></i></div></div>'
    );
  }

  function userRowHtml(user) {
    var tier = Number(user.tier) || 1;
    if (!TIER_META[tier]) tier = 1;
    var meta = TIER_META[tier];
    var name = nameOf(user);
    var nickname = nicknameOf(user);
    var uid = String(user.global_uid || "");
    var attitude = String(user.attitude == null ? "" : user.attitude).trim();
    var attitudeSnippet = attitude
      ? attitude.length > 42
        ? attitude.slice(0, 42) + "…"
        : attitude
      : "";
    return (
      '<div class="rel-row" data-uid="' +
      esc(uid) +
      '" data-tier="' +
      tier +
      '" style="--tier-color:' +
      meta.color +
      '" role="button" tabindex="0" aria-label="查看用户 ' +
      esc(name) +
      ' 的详情">' +
      '<span class="avatar rel-avatar">' +
      avatarInner(user.avatar, name) +
      "</span>" +
      '<div class="rel-row-main">' +
      '<div class="rel-row-title">' +
      '<strong class="rel-row-name" title="' +
      esc(name) +
      '">' +
      esc(name) +
      "</strong>" +
      '<span class="tier-pill tier-' +
      tier +
      '">' +
      esc(meta.short) +
      "</span>" +
      (proactiveEnabledOf(user)
        ? ""
        : '<span class="tag tag-muted" data-tip="已关闭主动回复：不会主动补回未读 / 私聊搭话 / 分享视频">🤐 不主动</span>') +
      platformTagsHtml(user.platform_ids, 3) +
      "</div>" +
      '<div class="rel-row-sub">' +
      (uid ? '<span class="rel-row-uid mono" title="global_uid">' + esc(uid) + "</span>" : "") +
      (nickname && nickname !== name
        ? '<span class="rel-row-nickname">专属称呼：' + esc(nickname) + "</span>"
        : "") +
      (attitudeSnippet
        ? '<span class="rel-attitude-snippet" title="' +
          esc(attitude) +
          '">态度：「' +
          esc(attitudeSnippet) +
          "」</span>"
        : "") +
      "</div></div>" +
      affinityCellHtml(user, tier) +
      '<div class="rel-row-metrics"><span>互动 <strong>' +
      esc(num(user.interaction_count, 0)) +
      "</strong> 次</span></div>" +
      '<div class="rel-row-action"><span class="rel-detail-hint">查看详情 ›</span></div></div>'
    );
  }

  function groupRowHtml(group) {
    var unread = num(group.unread_count, 0);
    var bound = group.bound_soul_name || group.bound_soul_id || "-";
    var notes = String(group.notes == null ? "" : group.notes).trim();
    var notesSnippet = notes
      ? notes.length > 48
        ? notes.slice(0, 48) + "…"
        : notes
      : "";
    return (
      '<div class="rel-row is-group" data-umo="' +
      esc(group.umo) +
      '" role="button" tabindex="0" aria-label="查看群聊 ' +
      esc(group.display_name) +
      ' 的详情">' +
      '<span class="avatar rel-avatar rel-group-avatar">' +
      icon("sessions", 18) +
      "</span>" +
      '<div class="rel-row-main">' +
      '<div class="rel-row-title">' +
      '<strong class="rel-row-name" title="' +
      esc(group.display_name) +
      '">' +
      esc(group.display_name) +
      "</strong>" +
      '<span class="tag tag-primary rel-group-tag">💬 群聊</span>' +
      (proactiveEnabledOf(group)
        ? ""
        : '<span class="tag tag-muted" data-tip="已关闭该群主动回复：不会翻群冒泡 / 主动分享视频">🤐 不主动</span>') +
      (group.platform_id
        ? '<span class="tag rel-platform-tag">' + esc(group.platform_id) + "</span>"
        : "") +
      "</div>" +
      '<div class="rel-row-sub">' +
      (group.group_id
        ? '<span class="mono" title="group_id">' + esc(group.group_id) + "</span>"
        : "") +
      "<span>滑窗 <strong>" +
      esc(num(group.window_count, 0)) +
      "</strong> 条</span>" +
      '<span class="rel-group-unread' +
      (unread > 0 ? " is-hot" : "") +
      '">未读 <strong>' +
      esc(unread) +
      "</strong></span>" +
      "<span>绑定：" +
      esc(bound) +
      "</span>" +
      "<span>最近活跃 " +
      esc(fmtAgo(group.last_active_at)) +
      "</span></div>" +
      (notesSnippet
        ? '<div class="rel-row-sub"><span class="rel-attitude-snippet" title="' +
          esc(notes) +
          '">备注：' +
          esc(notesSnippet) +
          "</span></div>"
        : "") +
      "</div>" +
      '<div class="rel-row-action"><button class="btn btn-outline btn-sm" type="button" data-action="detail-group" data-umo="' +
      esc(group.umo) +
      '">' +
      "详情" +
      "</button></div></div>"
    );
  }

  function userSectionHtml(tier, rows) {
    var meta = tierMeta(tier);
    /* 全部筛选下不展示空的用户分组，避免三个空标题占位 */
    if (!S.filter && !rows.length) return "";
    var body = rows.length
      ? '<div class="rel-rows">' + rows.map(userRowHtml).join("") + "</div>"
      : sectionEmptyHtml("该等级下暂无用户");
    return (
      '<section class="rel-section" data-tier-section="' +
      tier +
      '" style="--tier-color:' +
      meta.color +
      '">' +
      '<div class="rel-section-head">' +
      '<span class="rel-section-title">' +
      icon(meta.icon, 14) +
      "<span>" +
      esc(meta.label) +
      "</span></span>" +
      '<span class="rel-section-count">' +
      esc(rows.length) +
      "</span>" +
      '<span class="rel-section-tip">' +
      esc(meta.tip) +
      "</span></div>" +
      body +
      "</section>"
    );
  }

  function groupSectionHtml(rows) {
    var body = rows.length
      ? '<div class="rel-rows">' + rows.map(groupRowHtml).join("") + "</div>"
      : sectionEmptyHtml("没有匹配的群聊档案");
    return (
      '<section class="rel-section rel-group-section" data-group-section="1">' +
      '<div class="rel-section-head">' +
      '<span class="rel-section-title">' +
      icon("sessions", 14) +
      "<span>💬 群聊</span></span>" +
      '<span class="rel-section-count">' +
      esc(rows.length) +
      "</span>" +
      '<span class="rel-section-tip">滑窗 / 未读为内存态 · 群档案持久保存</span></div>' +
      body +
      "</section>"
    );
  }

  function listHtml() {
    var visible = visibleEntities();
    if (!visible.users.length && !visible.groups.length) return emptyStateHtml();
    if (S.filter === "groups") return groupSectionHtml(visible.groups);
    if (S.filter) return userSectionHtml(Number(S.filter), visible.users);
    var html = "";
    TIER_ORDER.forEach(function (tier) {
      var rows = visible.users.filter(function (user) {
        return (Number(user.tier) || 1) === tier;
      });
      html += userSectionHtml(tier, rows);
    });
    if (visible.groups.length) html += groupSectionHtml(visible.groups);
    return html;
  }

  /* ------------------------------------------------------------------ *
   * 页面骨架 / 工具栏
   * ------------------------------------------------------------------ */
  function chipHtml(item) {
    var count = null;
    if (item.key === "3") count = num(S.counts.l3_count, 0);
    else if (item.key === "2") count = num(S.counts.l2_count, 0);
    else if (item.key === "1") count = num(S.counts.l1_count, 0);
    else if (item.key === "groups") count = S.groups.length;
    var active = S.filter === item.key;
    return (
      '<button class="rel-chip' +
      (active ? " is-active" : "") +
      '" type="button" data-action="filter" data-filter="' +
      esc(item.key) +
      '" aria-pressed="' +
      (active ? "true" : "false") +
      '">' +
      '<span class="rel-chip-label">' +
      esc(item.label) +
      "</span>" +
      (count == null ? "" : '<span class="rel-chip-count">' + esc(count) + "</span>") +
      "</button>"
    );
  }

  function pageHeadHtml() {
    var totalUsers = num(S.counts.total, S.users.length);
    var soulName = currentSoulName();
    var scopeBar = soulName
      ? '<div class="rel-scope-bar">' +
        '<span class="rel-scope-chip">' +
        icon("user", 12) +
        "<span>当前角色：<b>" +
        esc(soulName) +
        "</b></span></span>" +
        '<span class="rel-scope-hint">' +
        icon("info", 12) +
        "<span>仅显示当前角色的关系档案</span></span>" +
        "</div>"
      : '<div class="rel-scope-bar"><span class="rel-scope-hint">' +
        icon("info", 12) +
        "<span>全局视图：未选择角色</span></span></div>";
    return (
      '<div class="page-head"><h1 class="page-title">' +
      icon("relations", 18) +
      "关系与群聊" +
      '<span class="card-sub">' +
      esc(totalUsers) +
      " 位用户 · " +
      esc(S.groups.length) +
      " 个群聊</span></h1>" +
      '<div class="page-actions"><button class="btn btn-ghost btn-sm" type="button" data-action="open-settings">' +
      icon("settings", 13) +
      "关系设置</button></div></div>" +
      scopeBar
    );
  }

  function toolbarHtml() {
    var soulName = currentSoulName() || "当前角色";
    return (
      '<div class="card rel-toolbar"><div class="card-body tight">' +
      '<div class="rel-toolbar-row">' +
      '<div class="rel-chips" role="group" aria-label="关系筛选">' +
      FILTER_CHIPS.map(chipHtml).join("") +
      "</div>" +
      '<div class="rel-search">' +
      icon("search", 14) +
      '<input class="input" type="text" data-role="relations-search" autocomplete="off" placeholder="🔍 搜索用户名称、昵称、UID、平台账号、专属态度或群号..." aria-label="搜索关系与群聊" value="' +
      esc(S.keyword) +
      '" />' +
      "</div>" +
      "</div>" +
      '<div class="rel-toolbar-hint">' +
      "<span>" +
      icon("info", 12) +
      " 关系按角色隔离：「" +
      esc(soulName) +
      "」的等级 / 好感度 / 专属称呼 / 专属态度只属于当前角色；显示名称 / 平台账号是全局身份，所有角色共用。</span>" +
      "<span>★L3 管理员级不参与好感度计算与自动晋升；自动晋升只到 L2</span>" +
      "<span>群聊的最近消息与未读是内存态：清空只影响当前运行期间的数据，长期记忆与关系档案不会丢失。</span>" +
      "</div></div></div>"
    );
  }

  function pageHtml() {
    return (
      pageHeadHtml() +
      toolbarHtml() +
      '<div data-role="relations-list">' +
      listHtml() +
      "</div>"
    );
  }

  /* ------------------------------------------------------------------ *
   * 数据加载 / 局部刷新
   * ------------------------------------------------------------------ */
  function applyUsersPayload(data) {
    if (!data || typeof data !== "object") return;
    if (typeof data.soul_id === "string") S.soulId = data.soul_id;
    if (Array.isArray(data.users)) S.users = data.users;
    S.counts =
      data.counts && typeof data.counts === "object" ? data.counts : computeCounts(S.users);
    if (!isFinite(Number(S.counts.total))) S.counts.total = S.users.length;
    if (Array.isArray(data.groups)) S.groups = normalizeGroups(data.groups);
  }

  /** 从 users/update 响应里取原始（未 normalize）的群聊项，用于判断后端是否带字段。 */
  function rawGroupFromPayload(data, umo) {
    var wanted = String(umo == null ? "" : umo);
    var list = data && Array.isArray(data.groups) ? data.groups : [];
    for (var i = 0; i < list.length; i++) {
      var item = list[i];
      if (item && String(item.umo || "") === wanted) return item;
    }
    return null;
  }

  function applyGroupsPayload(data) {
    if (!data || typeof data !== "object") return;
    if (typeof data.soul_id === "string" && !S.soulId) S.soulId = data.soul_id;
    if (Array.isArray(data.groups)) S.groups = normalizeGroups(data.groups);
    if (data.counts && typeof data.counts === "object") S.counts = data.counts;
  }

  async function loadData(app) {
    /* v2.9：按当前角色作用域加载关系档案与群聊（契约 §5.1） */
    var state = app && app.state ? app.state : {};
    var soulId = String(state.currentSoulId || "");
    var data = await app.apiGet("users/list", soulId ? { soul_id: soulId } : {});
    if (!data || typeof data !== "object") throw new Error("GET users/list 返回为空");
    applyUsersPayload(data);
  }

  function listEl() {
    return S.container ? S.container.querySelector('[data-role="relations-list"]') : null;
  }

  function paintList() {
    var el = listEl();
    if (!el) {
      paint();
      return;
    }
    el.innerHTML = listHtml();
  }

  function paintChips() {
    if (!S.container) return;
    S.container.querySelectorAll(".rel-chip[data-action='filter']").forEach(function (chip) {
      var active = chip.getAttribute("data-filter") === S.filter;
      chip.classList.toggle("is-active", active);
      chip.setAttribute("aria-pressed", active ? "true" : "false");
    });
  }

  function setFilter(key) {
    var next = key == null ? "" : String(key);
    if (S.filter === next) return;
    S.filter = next;
    paintChips();
    paintList();
  }

  function paint() {
    if (!S.container || S.destroyed) return;
    var scroller = S.container.closest ? S.container.closest(".main") : null;
    var top = scroller ? scroller.scrollTop : 0;
    var active = document.activeElement;
    var searchFocused = !!(
      active &&
      active.getAttribute &&
      active.getAttribute("data-role") === "relations-search"
    );
    S.container.innerHTML = pageHtml();
    if (scroller) scroller.scrollTop = top;
    if (searchFocused) {
      var input = S.container.querySelector('[data-role="relations-search"]');
      if (input) {
        try {
          input.focus();
          input.setSelectionRange(input.value.length, input.value.length);
        } catch (err) {
          /* ignore */
        }
      }
    }
  }

  function showLoadError(err) {
    if (!S.container) return;
    S.container.innerHTML =
      pageHeadHtml() +
      '<div class="card"><div class="empty">' +
      icon("alert", 32) +
      '<div class="empty-title">关系与群聊加载失败</div>' +
      '<div class="empty-text">' +
      esc((err && (err.message || err)) || "未知错误") +
      "</div>" +
      '<div class="row mt-12"><button class="btn btn-outline" type="button" data-action="reload">重试</button></div>' +
      "</div></div>";
  }

  async function reload(showToast) {
    if (!S.app || S.busy) return;
    S.busy = true;
    try {
      await loadData(S.app);
      paint();
      if (showToast) S.app.toast("已刷新关系与群聊");
    } catch (err) {
      showLoadError(err);
      if (S.app) S.app.toast("刷新失败：" + ((err && (err.message || err)) || "未知错误"), true);
    } finally {
      S.busy = false;
    }
  }

  /* ------------------------------------------------------------------ *
   * 弹窗公共片段
   * ------------------------------------------------------------------ */
  function userIdentityHtml(user, tier) {
    // v2.8.4: global_uid is an internal archive id, not a platform account.
    var meta = tierMeta(tier);
    var name = nameOf(user);
    var nickname = nicknameOf(user);
    var tags = platformTagsHtml(user.platform_ids, 8);
    return (
      '<div class="rel-identity" style="--tier-color:' +
      meta.color +
      '">' +
      '<span class="avatar rel-identity-avatar">' +
      avatarInner(user.avatar, name) +
      "</span>" +
      '<div class="rel-identity-main">' +
      '<div class="rel-identity-name">' +
      esc(name) +
      '<span class="tier-pill tier-' +
      tier +
      '">' +
      esc(meta.label) +
      "</span></div>" +
      '<div class="rel-identity-meta">' +
      '<span class="mono">' +
      esc(user.global_uid || "") +
      "</span>" +
      "<span>互动 " +
      esc(num(user.interaction_count, 0)) +
      " 次</span>" +
      (nickname && nickname !== name
        ? "<span>专属称呼：" + esc(nickname) + "</span>"
        : "") +
      "</div>" +
      '<div class="rel-identity-tags">' +
      (tags || '<span class="text-xs muted">暂无平台账号</span>') +
      "</div></div></div>"
    );
  }

  function tierOptionHtml(value, current) {
    var meta = tierMeta(value);
    var selected = Number(current) === Number(value);
    var label = value === 3 ? "核心用户 · 管理员级" : value === 2 ? "重要熟人" : "普通群友";
    return (
      '<label class="rel-tier-option' +
      (selected ? " is-selected" : "") +
      '" data-tier-option="' +
      esc(value) +
      '">' +
      '<input type="radio" name="rel-tier" value="' +
      esc(value) +
      '"' +
      (selected ? " checked" : "") +
      " />" +
      '<span class="tier-pill tier-' +
      value +
      '">' +
      esc(meta.short) +
      "</span>" +
      '<span class="rel-tier-option-label">' +
      esc(label) +
      "</span></label>"
    );
  }

  function splitPlatformValue(value) {
    var text = String(value == null ? "" : value).trim();
    var index = text.lastIndexOf(":");
    if (index <= 0) return { platform: "", uid: text, legacy: !!text };
    return {
      platform: text.slice(0, index).trim(),
      uid: text.slice(index + 1).trim(),
      legacy: false
    };
  }

  /** 平台下拉选项：已发现 / 已绑定的 platform_id + 自定义 */
  function platformOptionsHtml(current) {
    var app = S.app;
    var ids = knownPlatformIds(app);
    var selected = String(current || "");
    if (selected && ids.indexOf(selected) < 0) ids = ids.concat([selected]);
    var options =
      '<option value="">自定义平台…</option>' +
      ids
        .map(function (pid) {
          return (
            '<option value="' +
            esc(pid) +
            '"' +
            (pid === selected ? " selected" : "") +
            ">" +
            esc(pid) +
            "</option>"
          );
        })
        .join("");
    return options;
  }

  function platformRowHtml(value) {
    var parts = splitPlatformValue(value);
    return (
      '<div class="rel-platform-row' +
      (parts.legacy ? " is-legacy" : "") +
      '" data-role="platform-row">' +
      '<select class="select select-sm rel-platform-select" data-role="platform-select" aria-label="平台接口">' +
      platformOptionsHtml(parts.platform) +
      "</select>" +
      '<span class="rel-platform-sep" aria-hidden="true">:</span>' +
      '<input class="input input-sm mono" type="text" data-role="platform-input" ' +
      'placeholder="账号 UID，例如 123456789" value="' +
      esc(parts.uid) +
      '" />' +
      (parts.legacy
        ? '<span class="rel-platform-legacy-tag" data-tip="旧版数据只有裸 ID：请选择左侧平台并保留 UID，或直接移除该行。">' +
          icon("alert", 12) +
          " 旧格式</span>"
        : "") +
      '<button class="icon-btn" type="button" data-action="remove-platform" data-tip="移除该平台账号" aria-label="移除该平台账号">' +
      icon("trash", 13) +
      "</button></div>"
    );
  }

  function collectPlatformIds(bodyEl) {
    var ids = [];
    bodyEl.querySelectorAll('[data-role="platform-row"]').forEach(function (row) {
      var select = row.querySelector('[data-role="platform-select"]');
      var input = row.querySelector('[data-role="platform-input"]');
      var platform = select ? String(select.value || "").trim() : "";
      var uid = input ? String(input.value || "").trim() : "";
      if (!uid) return;
      /* 兼容用户直接把 platform:uid 粘进 UID 输入框 */
      var parts = splitPlatformValue(uid);
      if (parts.platform && !platform) platform = parts.platform;
      if (parts.platform && platform) uid = parts.uid;
      var value = platform ? platform + ":" + uid : uid;
      if (ids.indexOf(value) < 0) ids.push(value);
    });
    return ids;
  }

  /** 关系等级三选一的联动：★L3 → 好感度输入置灰并提示「管理员级无需好感度」。 */
  function syncTierUi(bodyEl, tier) {
    var isL3 = Number(tier) === 3;
    bodyEl.querySelectorAll("[data-tier-option]").forEach(function (option) {
      option.classList.toggle(
        "is-selected",
        Number(option.getAttribute("data-tier-option")) === Number(tier)
      );
    });
    var warn = bodyEl.querySelector('[data-role="tier-warn"]');
    if (warn) warn.hidden = !isL3;
    var field = bodyEl.querySelector('[data-role="affinity-field"]');
    if (field) field.classList.toggle("is-disabled", isL3);
    var input = bodyEl.querySelector('[data-role="affinity"]');
    if (input) {
      input.disabled = isL3;
      input.placeholder = isL3 ? "管理员级无需好感度" : "0 ~ 100";
    }
    var help = bodyEl.querySelector('[data-role="affinity-help"]');
    if (help) {
      help.textContent = isL3
        ? "管理员级无需好感度：★L3 不参与好感度计算与自动晋升。"
        : "L1 / L2 可手动调整好感度（0 ~ 100）；留空按 0 处理。";
    }
  }

  function bindUserModalEvents(app, bodyEl, user) {
    syncTierUi(bodyEl, Number(user.tier) || 1);
    bodyEl.addEventListener("input", function () {
      S.modalDirty = true;
    });
    bodyEl.addEventListener("change", function (event) {
      var target = event.target;
      if (!target || target.name !== "rel-tier") return;
      syncTierUi(bodyEl, Number(target.value));
    });
    bodyEl.addEventListener("input", function (event) {
      var target = event.target;
      if (!target || !target.getAttribute) return;
      if (target.getAttribute("data-role") !== "attitude") return;
      var counter = bodyEl.querySelector('[data-role="attitude-count"]');
      if (counter) counter.textContent = String(String(target.value || "").length);
    });
    bodyEl.addEventListener("click", function (event) {
      var target = event.target;
      if (!target || !target.closest) return;
      var btn = target.closest("[data-action]");
      if (!btn) return;
      var action = btn.getAttribute("data-action");
      if (action === "add-platform") {
        var rows = bodyEl.querySelector('[data-role="platform-rows"]');
        if (!rows) return;
        rows.insertAdjacentHTML("beforeend", platformRowHtml(""));
        var inputs = rows.querySelectorAll('[data-role="platform-input"]');
        var last = inputs[inputs.length - 1];
        if (last) last.focus();
      } else if (action === "remove-platform") {
        var row = btn.closest(".rel-platform-row");
        if (row && row.parentNode) row.parentNode.removeChild(row);
      } else if (action === "merge-account") {
        toggleInlineMergePanel(app, bodyEl, user);
      } else if (action === "clear-user-portrait") {
        confirmClearUserPortrait(user.global_uid);
      }
    });
  }

  /**
   * #4：在当前详情弹窗内部展开内嵌合并面板，不再关闭详情弹窗。
   */
  function toggleInlineMergePanel(app, bodyEl, user) {
    var existing = bodyEl.querySelector('[data-role="inline-merge"]');
    if (existing) {
      existing.parentNode.removeChild(existing);
      return;
    }
    var primaryUid = String(user.global_uid || "");
    var candidates = S.users.filter(function (item) {
      return String(item.global_uid || "") !== primaryUid;
    });
    var options = candidates
      .map(function (item) {
        return (
          '<option value="' +
          esc(item.global_uid || "") +
          '">' +
          esc(nameOf(item) + " · " + (item.global_uid || "")) +
          "</option>"
        );
      })
      .join("");
    var html =
      '<div class="rel-merge-inline" data-role="inline-merge">' +
      '<div class="rel-form-section-head">' +
      icon("link", 13) +
      "<span>合并其他用户账号到此档案</span></div>" +
      (candidates.length
        ? '<select class="input rel-merge-select" data-role="merge-secondary">' +
          '<option value="">— 请选择要合并到主档案的用户 —</option>' +
          options +
          "</select>" +
          '<div class="rel-merge-actions">' +
          '<button class="btn btn-outline btn-sm" type="button" data-action="cancel-inline-merge">取消</button>' +
          '<button class="btn btn-primary btn-sm" type="button" data-action="confirm-inline-merge">确认合并</button>' +
          "</div>"
        : '<div class="rel-merge-empty">当前角色暂无其他用户可合并：先在群聊 / 私聊里让 Bot 与该用户产生互动，或切换到对应角色后再合并。</div>') +
      '<div class="rel-platform-hint">合并目标只能是当前角色关系列表中的已有用户；合并后平台账号并入主档案，各角色关系档案按等级取高、好感度取高、互动次数相加。</div>' +
      "</div>";
    var anchor = bodyEl.querySelector(".rel-platform-editor");
    if (!anchor) return;
    anchor.insertAdjacentHTML("afterend", html);
    S.modalDirty = true;
    var panel = bodyEl.querySelector('[data-role="inline-merge"]');
    if (!panel) return;
    panel.addEventListener("click", function (event) {
      var target = event.target;
      if (!target || !target.closest) return;
      var btn = target.closest("[data-action]");
      if (!btn) return;
      var action = btn.getAttribute("data-action");
      if (action === "cancel-inline-merge") {
        S.modalDirty = false;
        if (panel.parentNode) panel.parentNode.removeChild(panel);
        return;
      }
      if (action !== "confirm-inline-merge") return;
      var select = panel.querySelector('[data-role="merge-secondary"]');
      var secondary = select ? String(select.value || "").trim() : "";
      if (!secondary) {
        app.toast("请选择要合并的用户", true);
        return;
      }
      btn.disabled = true;
      app
        .apiPost(
          "users/update",
          scopeBody({ action: "merge", primary_uid: primaryUid, secondary_uid: secondary })
        )
        .then(function (data) {
          applyUsersPayload(data);
          S.modalDirty = false;
          app.closeModal("action");
          paint();
          app.toast("已合并用户账号，主档案已更新");
        })
        .catch(function (err) {
          btn.disabled = false;
          app.toast("合并失败：" + (err.message || err), true);
        });
    });
  }

  /* ------------------------------------------------------------------ *
   * 用户详情弹窗
   * ------------------------------------------------------------------ */
  function openUserModal(uid) {
    var app = S.app;
    var user = findUser(uid);
    if (!app || !user) return;
    var tier = Number(user.tier) || 1;
    if (!TIER_META[tier]) tier = 1;
    var nickname = nicknameOf(user);
    var attitude = String(user.attitude == null ? "" : user.attitude);
    var platformIds = safeList(user.platform_ids);
    var rows = platformIds.length
      ? platformIds.map(platformRowHtml).join("")
      : platformRowHtml("");
    var affinityValue = String(num(user.affinity, 0));
    var soulName = currentSoulName() || "当前角色";
    var body =
      userIdentityHtml(user, tier) +
      '<div class="rel-form-section" data-role="global-identity">' +
      '<div class="rel-form-section-head">' +
      icon("user", 13) +
      "<span>全局身份（跨角色共享）</span>" +
      '<span class="rel-form-section-tip">所有角色共用同一份身份档案</span></div>' +
      '<div class="rel-form-grid">' +
      '<label class="field"><span class="field-label">显示名称 <span class="req">*</span>' +
      "</span>" +
      '<input class="input" type="text" data-role="display-name" maxlength="64" value="' +
      esc(user.display_name || nameOf(user)) +
      '" />' +
      '<div class="field-help">修改后所有角色看到的显示名称都会变化。</div></label>' +
      '<div class="field is-full"><span class="field-label">平台账号</span>' +
      '<div class="rel-platform-editor">' +
      '<div class="rel-platform-rows" data-role="platform-rows">' +
      rows +
      "</div>" +
      '<div class="rel-platform-actions">' +
      '<button class="btn btn-outline btn-sm" type="button" data-action="add-platform">' +
      icon("plus", 13) +
      "添加账号</button>" +
      '<button class="btn btn-ghost btn-sm" type="button" data-action="merge-account">' +
      icon("link", 13) +
      "合并其他用户账号到此档案</button>" +
      "</div>" +
      '<datalist id="rel-platform-options">' +
      knownPlatformIds(app)
        .map(function (pid) {
          return '<option value="' + esc(pid + ":") + '"></option>';
        })
        .join("") +
      "</datalist>" +
      '<div class="rel-platform-hint">格式 <code>platform:uid</code>（例如 <code>qq bot:123456789</code>；可从下拉选择接口后补 UID）；一行一个，同一平台多个账号用逗号分隔。<b>平台账号是全局身份</b>，修改后所有角色共用。' +
      "<b>旧格式</b>（只有裸 ID、无冒号）的行请补全平台后再保存，或直接删除该行。</div>" +
      "</div></div></div></div>" +
      '<div class="rel-form-section" data-role="soul-relation">' +
      '<div class="rel-form-section-head">' +
      icon("heart", 13) +
      "<span>当前角色关系（仅对当前角色「" +
      esc(soulName) +
      "」生效）</span>" +
      '<span class="rel-form-section-tip">按角色隔离存储，切换角色互不影响</span></div>' +
      '<div class="rel-form-grid">' +
      '<label class="field"><span class="field-label">角色对 Ta 的专属称呼</span>' +
      '<input class="input" type="text" data-role="nickname" maxlength="64" value="' +
      esc(nickname) +
      '" />' +
      '<div class="field-help">仅「' +
      esc(soulName) +
      "」会这样称呼 Ta；留空使用显示名称。</div></label>" +
      '<div class="field is-full"><span class="field-label">关系等级</span>' +
      '<div class="rel-tier-options" data-role="tier-options">' +
      TIER_ORDER.map(function (value) {
        return tierOptionHtml(value, tier);
      }).join("") +
      "</div>" +
      '<div class="rel-tier-warn" data-role="tier-warn"' +
      (tier === 3 ? "" : " hidden") +
      ">" +
      icon("alert", 13) +
      "<span>" +
      esc(L3_WARNING) +
      "</span></div></div>" +
      '<div class="field is-full' +
      (tier === 3 ? " is-disabled" : "") +
      '" data-role="affinity-field"><span class="field-label">好感度</span>' +
      '<input class="input" type="number" step="0.5" min="0" max="100" data-role="affinity" placeholder="' +
      (tier === 3 ? "管理员级无需好感度" : "0 ~ 100") +
      '" value="' +
      esc(affinityValue) +
      '"' +
      (tier === 3 ? " disabled" : "") +
      " />" +
      '<div class="field-help" data-role="affinity-help">' +
      (tier === 3
        ? "管理员级无需好感度：★L3 不参与好感度计算与自动晋升。"
        : "L1 / L2 可手动调整好感度（0 ~ 100）；留空按 0 处理。只会写入当前角色的关系档案。") +
      "</div></div>" +
      '<div class="field is-full"><span class="field-label">专属态度</span>' +
      '<textarea class="input textarea" rows="3" maxlength="' +
      ATTITUDE_MAX +
      '" data-role="attitude" placeholder="例如：把 Ta 当成最信任的损友，说话可以毒舌一点但关键时刻很护短">' +
      esc(attitude) +
      "</textarea>" +
      '<div class="field-help">最多 ' +
      ATTITUDE_MAX +
      ' 字，会随关系上下文注入 System Prompt，让角色按这里的设定区别对待 Ta；留空则按人设自然相处。仅当前角色「' +
      esc(soulName) +
      '」生效。（<span class="rel-attitude-count" data-role="attitude-count">' +
      esc(attitude.length) +
      "</span>/" +
      ATTITUDE_MAX +
      " 字）</div></div>" +
      proactiveSwitchHtml(
        "proactive-enabled",
        proactiveEnabledOf(user),
        "允许「" + esc(soulName) + "」主动回复 Ta",
        "关闭后：仍会正常回复 Ta 发来的私聊与 @，但不会再主动补回未读、发呆联想私聊或分享视频。只影响当前角色「" + esc(soulName) + "」。"
      ) +
      "</div></div>" +
      portraitCardHtml("user", user.portrait, user.global_uid);
    S.modalDirty = false;
    app.modal({
      title: "用户详情 · " + nameOf(user) + (soulName ? "（" + soulName + "）" : ""),
      wide: true,
      body: body,
      isDirty: function () {
        return !!S.modalDirty;
      },
      actions: [
        {
          label: "移除当前角色的关系档案",
          danger: true,
          icon: "trash",
          onClick: function () {
            /* #4：确认框渲染在独立 #confirm-root 上，详情弹窗与已编辑内容保持不变 */
            confirmDeleteUser(user.global_uid);
            return false;
          }
        },
        { label: "取消" },
        {
          label: "保存修改",
          primary: true,
          icon: "save",
          onClick: function (modalApp, bodyEl) {
            return saveUserChanges(user.global_uid, modalApp, bodyEl);
          }
        }
      ],
      onMount: function (bodyEl) {
        bindUserModalEvents(app, bodyEl, user);
      }
    });
  }

  async function saveUserChanges(uid, modalApp, bodyEl) {
    var app = S.app || modalApp;
    var user = findUser(uid) || { global_uid: uid };
    var displayEl = bodyEl.querySelector('[data-role="display-name"]');
    var nicknameEl = bodyEl.querySelector('[data-role="nickname"]');
    var attitudeEl = bodyEl.querySelector('[data-role="attitude"]');
    var tierEl = bodyEl.querySelector('input[name="rel-tier"]:checked');
    var affinityEl = bodyEl.querySelector('[data-role="affinity"]');
    var proactiveEl = bodyEl.querySelector('[data-role="proactive-enabled"]');
    var displayName = displayEl ? String(displayEl.value || "").trim() : "";
    if (!displayName) {
      app.toast("显示名称不能为空", true);
      return false;
    }
    var tier = tierEl ? Number(tierEl.value) : Number(user.tier) || 1;
    if (TIER_ORDER.indexOf(tier) < 0) tier = 1;
    var platformIds = collectPlatformIds(bodyEl);
    for (var i = 0; i < platformIds.length; i++) {
      if (platformIds[i].indexOf(":") < 0) {
        app.toast(
          "平台账号格式应为 platform:uid（例如 qq:123456789）：" + platformIds[i],
          true
        );
        return false;
      }
    }
    var payload = scopeBody({
      global_uid: uid,
      display_name: displayName,
      nickname: nicknameEl ? String(nicknameEl.value || "").trim() : "",
      tier: tier,
      attitude: attitudeEl
        ? String(attitudeEl.value || "").trim().slice(0, ATTITUDE_MAX)
        : "",
      proactive_enabled: proactiveEl
        ? !!proactiveEl.checked
        : proactiveEnabledOf(user),
      platform_ids: platformIds
    });
    /* ★L3 管理员级：不提交好感度，避免把无意义数值写回档案 */
    if (tier !== 3) {
      var affinity = affinityEl ? Number(affinityEl.value) : num(user.affinity, 0);
      if (!isFinite(affinity)) affinity = 0;
      payload.affinity = Math.max(0, Math.min(100, affinity));
    }
    var data = await app.apiPost("users/update", payload);
    applyUsersPayload(data);
    paint();
    var soulName = currentSoulName();
    app.toast(
      "已保存「" + displayName + "」" + (soulName ? "在角色「" + soulName + "」下" : "") + "的关系档案"
    );
    return true;
  }

  function confirmDeleteUser(uid) {
    var app = S.app;
    var user = findUser(uid);
    if (!app) return;
    var name = user ? nameOf(user) : String(uid);
    var soulName = currentSoulName() || "当前角色";
    app
      .confirm({
        title: "移除当前角色的关系档案",
        message:
          "确定移除当前角色「" +
          soulName +
          "」对用户「" +
          name +
          "」(" +
          uid +
          ") 的关系档案吗？" +
          "移除内容：当前角色下的等级、好感度、专属称呼、专属态度与互动记录；" +
          "不受影响：其他角色对该用户的关系档案，以及各角色的记忆库（memories）与群聊档案。",
        danger: true,
        confirmLabel: "移除当前角色档案",
        onConfirm: async function () {
          var data = await app.apiPost(
            "users/update",
            scopeBody({ action: "delete", global_uid: uid })
          );
          applyUsersPayload(data);
          S.modalDirty = false;
          app.closeModal("action");
          paint();
          app.toast("已移除当前角色「" + soulName + "」对用户「" + name + "」的关系档案");
        }
      })
      .then(function () {
        /* 结果已通过 toast 提示，无需额外处理 */
      });
  }

  /** 清除当前角色的用户 AI 印象画像（只读画像的唯一写操作，带二次确认）。 */
  function confirmClearUserPortrait(uid) {
    var app = S.app;
    if (!app) return;
    var user = findUser(uid);
    var name = user ? nameOf(user) : String(uid);
    var soulName = currentSoulName() || "当前角色";
    app
      .confirm({
        title: "清除 AI 印象画像",
        message:
          "确定清除当前角色「" +
          soulName +
          "」对用户「" +
          name +
          "」(" +
          uid +
          ") 的 AI 印象画像吗？" +
          "清除后无法恢复，只能等待后续与该用户的对话积累后由 AI 重新提炼；" +
          "关系等级、好感度、专属态度与记忆库不受影响。",
        danger: true,
        confirmLabel: "清除画像",
        onConfirm: async function () {
          var data = await app.apiPost(
            "users/update",
            scopeBody({ action: "clear_user_portrait", global_uid: uid })
          );
          applyUsersPayload(data);
          var refreshed = findUser(uid);
          if (refreshed) refreshed.portrait = null;
          refreshPortraitCard("user", uid, null);
          paint();
          app.toast("已清除用户「" + name + "」的 AI 印象画像");
        }
      })
      .then(function () {
        /* 结果已通过 toast 提示，无需额外处理 */
      });
  }

  /* ------------------------------------------------------------------ *
   * 合并其他账号（v2.9：下拉选择当前角色列表中的其他用户）
   * ------------------------------------------------------------------ */

  /** 取当前弹窗底部第 index 个操作按钮（0-based，与 actions 顺序一致）。 */
  function modalActionButton(index) {
    var root = document.getElementById("modal-root");
    if (!root) return null;
    var foot = root.querySelector(".modal-foot");
    if (!foot) return null;
    var buttons = foot.querySelectorAll("button[data-action-index]");
    return buttons[index] || null;
  }

  /** 禁用 / 启用弹窗底部操作按钮（空候选时禁用「确认合并」）。 */
  function setModalActionDisabled(index, disabled, tip) {
    var btn = modalActionButton(index);
    if (!btn) return;
    btn.disabled = !!disabled;
    if (disabled && tip) btn.setAttribute("data-tip", tip);
    else btn.removeAttribute("data-tip");
  }

  function openMergeModal(primaryUid) {
    var app = S.app;
    var user = findUser(primaryUid);
    if (!app || !user) return;
    var primaryName = nameOf(user);
    var soulName = currentSoulName() || "当前角色";
    /* 候选 = 当前角色关系列表（S.users）中的其他用户，排除自己 */
    var candidates = S.users.filter(function (item) {
      return item && String(item.global_uid) !== String(primaryUid);
    });
    var selectHtml;
    if (candidates.length) {
      selectHtml =
        '<select class="input rel-merge-select" data-role="merge-secondary" aria-label="选择要合并到主档案的用户">' +
        '<option value="">— 请选择要合并到主档案的用户 —</option>' +
        candidates
          .map(function (item) {
            var tier = Number(item.tier) || 1;
            if (!TIER_META[tier]) tier = 1;
            var label =
              nameOf(item) + "（" + TIER_META[tier].short + "）· " + String(item.global_uid || "");
            return (
              '<option value="' + esc(item.global_uid) + '">' + esc(label) + "</option>"
            );
          })
          .join("") +
        "</select>" +
        '<div class="field-help">选项来自当前角色「' +
        esc(soulName) +
        "」的关系列表，已排除该用户自己；合并目标必须是当前角色关系列表中的已有用户。</div>";
    } else {
      selectHtml =
        '<select class="input rel-merge-select" data-role="merge-secondary" aria-label="暂无可合并用户" disabled>' +
        '<option value="">— 当前角色暂无可合并的其他用户 —</option>' +
        "</select>" +
        '<div class="rel-merge-empty">' +
        icon("info", 13) +
        "<span>当前角色暂无其他用户可合并。合并目标必须是当前角色关系列表中的已有用户：可先在群聊 / 私聊里让 Bot 与该用户产生互动，或切换到对应角色后再合并。</span></div>";
    }
    var body =
      '<div class="rel-scope-note">' +
      icon("info", 13) +
      "<span>合并目标只能是当前角色「" +
      esc(soulName) +
      "」关系列表中的已有用户；合并后该账号的平台账号并入主档案，各角色的关系档案按等级取高、好感度取高、互动次数相加，被合并账号随后从列表移除。</span></div>" +
      '<div class="rel-merge-primary">' +
      '<span class="avatar rel-avatar" style="--tier-color:var(--tier-l3)">' +
      avatarInner(user.avatar, primaryName) +
      "</span>" +
      '<div class="rel-row-main"><strong>' +
      esc(primaryName) +
      "</strong>" +
      '<span class="text-xs muted mono">' +
      esc(user.global_uid || "") +
      " · 主档案（保留显示名与平台账号）</span></div></div>" +
      '<div class="rel-merge-arrow">' +
      icon("arrow-right", 14) +
      "<span>被合并用户</span></div>" +
      '<div class="field"><span class="field-label">选择被合并的用户 <span class="req">*</span></span>' +
      selectHtml +
      "</div>";
    app.modal({
      title: "合并其他用户账号 · " + primaryName,
      body: body,
      actions: [
        { label: "取消" },
        {
          label: "确认合并",
          primary: true,
          icon: "link",
          onClick: async function (modalApp, bodyEl) {
            var select = bodyEl.querySelector('[data-role="merge-secondary"]');
            var secondary = select ? String(select.value || "").trim() : "";
            if (!secondary) {
              app.toast(
                candidates.length ? "请选择要合并的用户" : "当前角色暂无可合并的其他用户",
                true
              );
              return false;
            }
            if (secondary === String(primaryUid)) {
              app.toast("不能把用户合并到它自己", true);
              return false;
            }
            var secondaryUser = findUser(secondary);
            var secondaryName = secondaryUser ? nameOf(secondaryUser) : secondary;
            /* 后端校验失败时直接展示 message（例如「合并目标必须是当前角色关系列表中的已有用户」） */
            var data = await app.apiPost(
              "users/update",
              scopeBody({
                action: "merge",
                primary_uid: primaryUid,
                secondary_uid: secondary
              })
            );
            applyUsersPayload(data);
            paint();
            app.toast(
              "已将「" +
                secondaryName +
                "」合并到「" +
                primaryName +
                "」（当前角色：" +
                soulName +
                "）"
            );
            return true;
          }
        }
      ],
      onMount: function () {
        /* 空候选：禁用「确认合并」按钮（契约 §5.2） */
        if (!candidates.length) {
          setModalActionDisabled(1, true, "当前角色暂无可合并的其他用户");
        }
      }
    });
  }

  /* ------------------------------------------------------------------ *
   * 群聊详情弹窗
   * ------------------------------------------------------------------ */
  function openGroupModal(umo) {
    var app = S.app;
    var group = findGroup(umo);
    if (!app || !group) return;
    var unread = num(group.unread_count, 0);
    var windowCount = num(group.window_count, 0);
    var bound = group.bound_soul_name || group.bound_soul_id || "-";
    var body =
      '<div class="rel-identity rel-identity-group">' +
      '<span class="avatar rel-identity-avatar rel-group-avatar">' +
      icon("sessions", 20) +
      "</span>" +
      '<div class="rel-identity-main">' +
      '<div class="rel-identity-name">' +
      esc(group.display_name) +
      '<span class="tag tag-primary rel-group-tag">💬 群聊</span>' +
      (proactiveEnabledOf(group)
        ? ""
        : '<span class="tag tag-muted">🤐 已关闭主动回复</span>') +
      "</div>" +
      '<div class="rel-identity-meta"><span>最近活跃 ' +
      esc(fmtAgo(group.last_active_at)) +
      "</span><span>绑定角色：" +
      esc(bound) +
      "</span></div>" +
      '<div class="rel-identity-tags">' +
      '<span class="tag">滑窗 ' +
      esc(windowCount) +
      " 条</span>" +
      '<span class="tag' +
      (unread > 0 ? " tag-danger" : " tag-muted") +
      '">未读 ' +
      esc(unread) +
      "</span>" +
      (group.platform_id
        ? '<span class="tag rel-platform-tag">' + esc(group.platform_id) + "</span>"
        : "") +
      "</div></div></div>" +
      '<div class="rel-info-grid">' +
      '<div class="rel-info-item"><span class="rel-info-label">group_id</span><span class="rel-info-value mono">' +
      esc(group.group_id || "-") +
      "</span></div>" +
      '<div class="rel-info-item"><span class="rel-info-label">platform_id</span><span class="rel-info-value mono">' +
      esc(group.platform_id || "-") +
      "</span></div>" +
      '<div class="rel-info-item"><span class="rel-info-label">管辖角色 soul_id</span><span class="rel-info-value mono">' +
      esc(group.bound_soul_id || "-") +
      "</span></div>" +
      '<div class="rel-info-item"><span class="rel-info-label">内存滑窗 / 未读</span><span class="rel-info-value">' +
      esc(windowCount) +
      " 条 / " +
      esc(unread) +
      " 条</span></div>" +
      '<div class="rel-info-item is-full"><span class="rel-info-label">完整 UMO</span><span class="rel-info-value mono">' +
      esc(group.umo || "-") +
      "</span></div></div>" +
      '<div class="rel-form-grid">' +
      '<label class="field"><span class="field-label">群显示名称</span>' +
      '<input class="input" type="text" data-role="group-name" maxlength="64" value="' +
      esc(group.display_name) +
      '" /></label>' +
      '<div class="field is-full"><span class="field-label">群备注 <span class="mono muted">notes</span></span>' +
      '<textarea class="input textarea" rows="2" data-role="group-notes" maxlength="200" placeholder="例如：酒狐的主场群，晚上最热闹">' +
      esc(group.notes) +
      "</textarea></div>" +
      proactiveSwitchHtml(
        "group-proactive-enabled",
        proactiveEnabledOf(group),
        "允许在当前群主动回复",
        "关闭后：仍会正常执行 @ / 唤醒的被动回复，但不再翻群吃瓜冒泡、主动分享视频或发呆联想冒泡。"
      ) +
      "</div>" +
      portraitCardHtml("group", group.portrait, group.umo) +
      '<div class="rel-group-danger-hint">清空该群内存：只清该群的内存滑窗与未读队列，长期记忆与用户档案不受影响。移除群聊记录：会删除该群档案（下次收到群消息会重新记录）。</div>';
    app.modal({
      title: "群聊详情 · " + group.display_name,
      wide: true,
      body: body,
      actions: [
        {
          label: "移除群聊记录",
          danger: true,
          icon: "trash",
          onClick: function () {
            confirmDeleteGroup(group.umo);
            return false;
          }
        },
        {
          label: "清空该群内存滑窗与未读",
          icon: "refresh",
          onClick: function () {
            confirmClearGroupMemory(group.umo);
            return false;
          }
        },
        { label: "取消" },
        {
          label: "保存修改",
          primary: true,
          icon: "save",
          onClick: function (modalApp, bodyEl) {
            return saveGroupChanges(group.umo, modalApp, bodyEl);
          }
        }
      ],
      onMount: function (bodyEl) {
        bodyEl.addEventListener("click", function (event) {
          var target = event.target;
          if (!target || !target.closest) return;
          var btn = target.closest("[data-action]");
          if (!btn) return;
          if (btn.getAttribute("data-action") === "clear-group-portrait") {
            confirmClearGroupPortrait(group.umo);
          }
        });
      }
    });
  }

  async function saveGroupChanges(umo, modalApp, bodyEl) {
    var app = S.app || modalApp;
    var group = findGroup(umo);
    var nameEl = bodyEl.querySelector('[data-role="group-name"]');
    var notesEl = bodyEl.querySelector('[data-role="group-notes"]');
    var proactiveEl = bodyEl.querySelector('[data-role="group-proactive-enabled"]');
    var displayName = nameEl ? String(nameEl.value || "").trim() : "";
    if (!displayName) {
      app.toast("群显示名称不能为空", true);
      return false;
    }
    var data = await app.apiPost(
      "users/update",
      scopeBody({
        action: "update_group",
        umo: umo,
        display_name: displayName,
        notes: notesEl ? String(notesEl.value || "").trim() : "",
        proactive_enabled: proactiveEl
          ? !!proactiveEl.checked
          : proactiveEnabledOf(group)
      })
    );
    applyGroupsPayload(data);
    var submittedProactive = proactiveEl
      ? !!proactiveEl.checked
      : proactiveEnabledOf(group);
    var refreshed = findGroup(umo);
    if (refreshed) {
      /* 服务端返回为准；仅当响应确实没带该字段（旧版本后端 / 精简 payload）时
         才用刚提交的值兜底，避免旧后端把开关悄悄重置成「开启」。 */
      var raw = rawGroupFromPayload(data, umo);
      if (!raw || raw.proactive_enabled === undefined || raw.proactive_enabled === null) {
        refreshed.proactive_enabled = submittedProactive;
      }
    } else if (group) {
      group.display_name = displayName;
      group.notes = notesEl ? String(notesEl.value || "").trim() : "";
      group.proactive_enabled = submittedProactive;
    }
    paint();
    app.toast("已更新群聊「" + displayName + "」");
    return true;
  }

  function confirmClearGroupMemory(umo) {
    var app = S.app;
    var group = findGroup(umo);
    if (!app) return;
    var name = group ? group.display_name : umo;
    app
      .confirm({
        title: "清空该群内存滑窗与未读",
        message:
          "确定清空群聊「" +
          name +
          "」吗？清空：该群的内存滑窗 + 未读队列。" +
          "保留：长期记忆、用户关系档案与冲浪历史；重启后未读队列本身会重置。",
        danger: true,
        confirmLabel: "清空内存",
        onConfirm: async function () {
          var data = await app.apiPost(
            "users/update",
            scopeBody({
              action: "clear_group_memory",
              umo: umo
            })
          );
          applyGroupsPayload(data);
          paint();
          app.toast("已清空群聊「" + name + "」的内存滑窗与未读");
        }
      })
      .then(function () {
        /* 结果已通过 toast 提示 */
      });
  }

  /** 清除当前角色的群聊 AI 印象画像（只读画像的唯一写操作，带二次确认）。 */
  function confirmClearGroupPortrait(umo) {
    var app = S.app;
    if (!app) return;
    var group = findGroup(umo);
    var name = group ? group.display_name : umo;
    var soulName = currentSoulName() || "当前角色";
    app
      .confirm({
        title: "清除 AI 印象画像",
        message:
          "确定清除当前角色「" +
          soulName +
          "」对群聊「" +
          name +
          "」(" +
          umo +
          ") 的 AI 印象画像吗？" +
          "清除后无法恢复，只能等待本群消息积累后由 AI 重新提炼；" +
          "群档案、长期记忆与用户关系不受影响。",
        danger: true,
        confirmLabel: "清除画像",
        onConfirm: async function () {
          var data = await app.apiPost(
            "users/update",
            scopeBody({ action: "clear_group_portrait", umo: umo })
          );
          applyGroupsPayload(data);
          var refreshed = findGroup(umo);
          if (refreshed) refreshed.portrait = null;
          refreshPortraitCard("group", umo, null);
          paint();
          app.toast("已清除群聊「" + name + "」的 AI 印象画像");
        }
      })
      .then(function () {
        /* 结果已通过 toast 提示 */
      });
  }

  function confirmDeleteGroup(umo) {
    var app = S.app;
    var group = findGroup(umo);
    if (!app) return;
    var name = group ? group.display_name : umo;
    app
      .confirm({
        title: "移除群聊记录",
        message:
          "确定移除群聊「" +
          name +
          "」的档案吗？会删除该群档案并同时清空该群的内存滑窗 + 未读；" +
          "保留长期记忆与用户档案；下次收到群消息会重新记录，重启后未读队列本身会重置。",
        danger: true,
        confirmLabel: "移除记录",
        onConfirm: async function () {
          var data = await app.apiPost(
            "users/update",
            scopeBody({
              action: "delete_group",
              umo: umo
            })
          );
          applyGroupsPayload(data);
          paint();
          app.toast("已移除群聊记录：" + name);
        }
      })
      .then(function () {
        /* 结果已通过 toast 提示 */
      });
  }

  /* ------------------------------------------------------------------ *
   * 事件（全部走委托，无内联事件处理器）
   * ------------------------------------------------------------------ */
  function handleClick(event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var actionEl = target.closest("[data-action]");
    if (actionEl) {
      var action = actionEl.getAttribute("data-action");
      if (action === "reload") {
        reload(true);
      } else if (action === "filter") {
        setFilter(actionEl.getAttribute("data-filter") || "");
      } else if (action === "clear-search") {
        S.keyword = "";
        var input = S.container
          ? S.container.querySelector('[data-role="relations-search"]')
          : null;
        if (input) input.value = "";
        paintList();
      } else if (action === "detail-user") {
        openUserModal(actionEl.getAttribute("data-uid"));
      } else if (action === "detail-group") {
        openGroupModal(actionEl.getAttribute("data-umo"));
      }
      return;
    }
    var groupRow = target.closest(".rel-row.is-group");
    if (groupRow) {
      openGroupModal(groupRow.getAttribute("data-umo"));
      return;
    }
    var row = target.closest(".rel-row");
    if (row) openUserModal(row.getAttribute("data-uid"));
  }

  function handleInput(event) {
    var target = event.target;
    if (!target || !target.getAttribute) return;
    if (target.getAttribute("data-role") !== "relations-search") return;
    S.keyword = String(target.value || "").trim();
    paintList();
  }

  function handleKeydown(event) {
    var target = event.target;
    if (!target || !target.closest) return;
    if (target.closest("button, a, input, select, textarea")) return;
    var row = target.closest(".rel-row");
    if (!row) return;
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    if (row.classList.contains("is-group")) openGroupModal(row.getAttribute("data-umo"));
    else openUserModal(row.getAttribute("data-uid"));
  }

  function bindEvents(container, app) {
    container.addEventListener("click", handleClick);
    container.addEventListener("input", handleInput);
    container.addEventListener("keydown", handleKeydown);
  }

  /* ------------------------------------------------------------------ *
   * 生命周期
   * ------------------------------------------------------------------ */
  async function render(container, app) {
    S.app = app;
    S.container = container;
    S.destroyed = false;
    S.soulId = "";
    S.users = [];
    S.groups = [];
    S.counts = { l3_count: 0, l2_count: 0, l1_count: 0, total: 0 };
    S.filter = "";
    S.keyword = "";
    S.busy = false;

    container.innerHTML =
      '<div class="loading"><span class="spinner"></span><span>加载关系与群聊…</span></div>';
    bindEvents(container, app);
    try {
      await loadData(app);
      if (S.destroyed) return;
      paint();
    } catch (err) {
      console.error("[OnlyYou] 关系页渲染失败：", err);
      if (!S.destroyed) showLoadError(err);
    }
  }

  function destroy() {
    S.destroyed = true;
    S.app = null;
    S.container = null;
    S.soulId = "";
    S.users = [];
    S.groups = [];
    S.counts = { l3_count: 0, l2_count: 0, l1_count: 0, total: 0 };
    S.filter = "";
    S.keyword = "";
    S.busy = false;
  }

  window.OY_PAGES = window.OY_PAGES || {};
  window.OY_PAGES.relations = {
    id: "relations",
    title: "关系",
    icon: "relations",
    render: render,
    destroy: destroy
  };
})();
