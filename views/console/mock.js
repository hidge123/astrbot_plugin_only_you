/**
 * OnlyYou Plugin Pages — 本地离线 Mock bridge (`views/console/mock.js`)
 *
 * 仅当 URL 带 `?mock=1`（或 `location.protocol === "file:"` 且页面没有真实 bridge）时生效：
 * 安装 `window.AstrBotPluginPage`（兼容 `window.AstrBotPluginView`），覆盖
 * **全部后端路由（v2.8 契约 31 条，见 .team/V28_IMPLEMENTATION_CONTRACT.md §6）**，
 * 返回与真实后端一致的信封结构 `{status, message, data}`，并带 300ms 模拟延迟。
 *
 * 数据形状为「24h 动态积木时间轴 × 四类行动卡」新契约：
 *  - 今日日程 7~11 个浮点时间块（0.5h 网格，连续 0~24），每块带 action_type / progress_pct，
 *    BUSY_TASK 块带 busy_settled / completion_result（按当前时间惰性结算）；
 *  - 卡池返回 custom_cards / general_cards / action_types / chronotype，无奇遇卡字段；
 *  - dashboard/overview 的 state 带 action_type / action_type_label / progress_pct / busy_results。
 *
 * v2.6 同步：models 配置带 `inherit` / `inherit_from`（可选继承，关闭且留空即停用）；
 *  users 带 `attitude` 专属态度；action_types / 时间块带固定档位 `armor` / `armor_tier`
 *  （25/40/65/80，前端不再手动设置）；角色卡 schema 为 10 分区 / 36 字段，头像支持
 *  `data:image/...` Data URL；记忆页为分层分组列表（memories/list 返回结构不变）。
 *
 * v2.8 同步（契约 §6.2）：Soul 独立配置（每个 soul 带 model_config / bound_platforms / settings）；
 *  机器人接口绑定 sessions/platforms + sessions/bind_platform / unbind_platform / clear_memory；
 *  users/list 返回 `groups` 群聊档案，users/update 支持 update_group / clear_group_memory / delete_group；
 *  memories/list 返回 `tier1_limit`；surfing/list_and_trigger 返回 surfing_enabled /
 *  surfing_sources / soul_id，并支持 POST `action="toggle_surfing"` / `"set_surfing_sources"`。关系页（T3）与会话 / 模型 / 记忆 / 冲浪页（T4）共用这些形状。
 *
 * v2.15 同步：qzone/list_and_trigger 返回 posts / interactions / status（含 credentials /
 *  gates / switches / counts），并支持 POST toggle_qzone / save_credentials / test_connection /
 *  draft / publish / delete / check；「动态」页（#/moments）与设置页「空间动态」分组共用。
 *
 * v2.9 同步（契约 §1 / §5.5）：**身份全局 + 关系按角色（Soul）隔离**。
 *  - `db.users` 只保存全局身份（global_uid / display_name / platform_ids，保留 legacy 关系列作无
 *    soul_id 旧视图的回退）；`db.userRelations[soul_id][global_uid]` 保存该角色的
 *    tier / interaction_count / affinity / nickname / attitude。
 *  - `users/list?soul_id=` 返回该角色有关系的用户 + 按 Soul 过滤的 groups，回显 `soul_id`；
 *    `users/update` 各 action 带 `soul_id`（identity 字段全局写、关系字段只写该角色）；
 *    merge 校验 secondary 必须在当前角色关系列表，否则返回与后端一致的错误 message。
 *  - 同一 global_uid 在不同角色下 tier / affinity / attitude 可不同（见 buildInitialDb 夹具）。
 *  不传 `soul_id` 时保持 v2.8 legacy 全量视图（记忆页关联用户下拉等旧调用兼容）。
 *
 * 用途：无 AstrBot 后端时直接双击打开 `index.html?mock=1` 即可渲染所有页面 / 截图验收。
 * 数据是可变的：force_state / reroll / cards 增删改 / 默认角色 / UMO 绑定等操作都会更新内存状态。
 *
 * 注意：本文件在 index.html 中最后加载；app.js 的 init 在 DOMContentLoaded 才执行，
 * 因此 mock bridge 一定先于 app.init() 就绪。禁止 import/export。
 */
(function () {
  "use strict";

  var params = new URLSearchParams(window.location.search);
  var explicitlyMock = params.get("mock") === "1" || params.get("mock") === "true";
  var isFile = window.location.protocol === "file:";
  var realBridge = window.AstrBotPluginPage || window.AstrBotPluginView || null;
  if (!explicitlyMock && (!isFile || realBridge)) return;

  var MOCK_DELAY = 300;
  var forcedDark = params.get("dark") === "1";

  /* ================================================================== *
   * 0. 小工具
   * ================================================================== */
  function clone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function ok(data, message) {
    return { status: "ok", message: message || "mock ok", data: data === undefined ? {} : data };
  }

  function fail(message) {
    return { status: "error", message: message || "mock error", data: { code: "mock_error" } };
  }

  function sleep(ms) {
    return new Promise(function (resolve) {
      setTimeout(resolve, ms);
    });
  }

  function clamp(value, min, max) {
    var n = Number(value);
    if (!isFinite(n)) n = min;
    return Math.max(min, Math.min(max, n));
  }

  /** clamp 到 0..1（进度比例用） */
  function clamp01(value) {
    var n = Number(value);
    if (!isFinite(n)) n = 0;
    return Math.max(0, Math.min(1, n));
  }

  /** 数值兜底：非数字时返回 fallback（Mock 内部多处使用） */
  function num(value, fallback) {
    var n = Number(value);
    return isFinite(n) ? n : (fallback == null ? 0 : fallback);
  }

  /** 夹到 0.5h 网格并限制在 [0.5, 8.0]（与后端 SlotInstance 不变量一致） */
  function roundHalf(value) {
    return Math.round(clamp(value, 0.5, 8) * 2) / 2;
  }

  function nowHourFloat() {
    var d = new Date();
    return d.getHours() + d.getMinutes() / 60 + d.getSeconds() / 3600;
  }

  function pad2(n) {
    return n < 10 ? "0" + n : String(n);
  }

  /** 浮点小时 → "HH:MM"（0 → "00:00"、13.5 → "13:30"、24 → "24:00"） */
  function fmtHour(value) {
    var n = clamp(value, 0, 24);
    var totalMinutes = Math.round(n * 60);
    var hour = Math.floor(totalMinutes / 60);
    var minute = totalMinutes % 60;
    return pad2(hour) + ":" + pad2(minute);
  }

  function fmtDate(date) {
    return date.getFullYear() + "-" + pad2(date.getMonth() + 1) + "-" + pad2(date.getDate());
  }

  function nowSeconds() {
    return Math.floor(Date.now() / 1000);
  }

  function deepMerge(base, patch) {
    var out = clone(base || {});
    Object.keys(patch || {}).forEach(function (key) {
      var value = patch[key];
      if (
        value &&
        typeof value === "object" &&
        !Array.isArray(value) &&
        out[key] &&
        typeof out[key] === "object" &&
        !Array.isArray(out[key])
      ) {
        out[key] = deepMerge(out[key], value);
      } else {
        out[key] = clone(value);
      }
    });
    return out;
  }

  /* ================================================================== *
   * 1. 常量：四类行动 / 今日基调 / 默认行动卡池
   * ================================================================== */
  /* v2.6：护甲不再由用户手动设置，按四类行动固定为 25 / 40 / 65 / 80 四档 */
  var ACTION_TYPE_DEFINITIONS = [
    { value: "SLEEP", label: "睡觉 / 休眠", state: "RESTING", min_hours: 1.0, max_hours: 7.5, desc: "后台完全静默，什么都不做", armor: 80, armor_tier: 4 },
    { value: "SURF", label: "冲浪刷片", state: "IDLE", min_hours: 0.5, max_hours: 2.0, desc: "真实刷 B站/抖音，看片打分并分享", armor: 40, armor_tier: 2 },
    { value: "IDLE_ROAM", label: "空闲闲逛", state: "IDLE", min_hours: 0.5, max_hours: 2.0, desc: "翻群记录吃瓜，或发呆记忆联想", armor: 25, armor_tier: 1 },
    { value: "BUSY_TASK", label: "繁忙主业", state: "BUSY", min_hours: 1.0, max_hours: 3.0, desc: "当前行为记忆 + 进度条 + 每日随机完成结果", armor: 65, armor_tier: 3 }
  ];
  var ACTION_TYPE_MAP = {};
  ACTION_TYPE_DEFINITIONS.forEach(function (def) {
    ACTION_TYPE_MAP[def.value] = def;
  });

  /** 任意值 → 合法 action_type；非法返回 "" */
  function coerceActionType(value) {
    var key = String(value == null ? "" : value).toUpperCase();
    return ACTION_TYPE_MAP[key] ? key : "";
  }

  /** 行动类型 → 固定档位护甲（v2.6：IDLE_ROAM=25 / SURF=40 / BUSY_TASK=65 / SLEEP=80） */
  function fixedArmorOf(actionType) {
    var def = ACTION_TYPE_MAP[coerceActionType(actionType)];
    return def ? def.armor : 25;
  }

  /** 仅按三态兜底推导行动类型（与后端 BotState -> ActionType 固定映射一致；
   *  不再根据标题关键词猜测——action_type 是唯一权威字段） */
  function actionTypeFromState(state) {
    var id = String(state || "").toUpperCase();
    if (id === "RESTING") return "SLEEP";
    if (id === "BUSY") return "BUSY_TASK";
    return "IDLE_ROAM";
  }

  function actionLabelOf(actionType) {
    var def = ACTION_TYPE_MAP[coerceActionType(actionType)];
    return def ? def.label : "";
  }

  function boundStateOf(actionType) {
    var def = ACTION_TYPE_MAP[coerceActionType(actionType)];
    return def ? def.state : "IDLE";
  }

  /** 行动卡归一化：补齐 action_type / min_hours / max_hours；state 与 action_type 强制同步 */
  function normalizeCard(raw) {
    raw = raw || {};
    var legacyState = String(raw.state || "IDLE").toUpperCase();
    var actionType = coerceActionType(raw.action_type) || actionTypeFromState(legacyState);
    var minHours = roundHalf(raw.min_hours != null ? raw.min_hours : 1.0);
    var maxHours = roundHalf(raw.max_hours != null ? raw.max_hours : 2.5);
    if (minHours > maxHours) {
      var swap = minHours;
      minHours = maxHours;
      maxHours = swap;
    }
    return {
      card_id: raw.card_id || "evt_ai_" + Date.now(),
      title: String(raw.title || "未命名行动卡").trim() || "未命名行动卡",
      state: boundStateOf(actionType),
      action_type: actionType,
      min_hours: minHours,
      max_hours: maxHours,
      base_weight: clamp(raw.base_weight, 1, 100),
      /* v2.6：护甲由 action_type 固定档位决定，忽略旧数据 / 请求里的手动 armor */
      armor: fixedArmorOf(actionType),
      synergy_tags: raw.synergy_tags || {}
    };
  }

  var VIGOR_CARDS = [
    { vigor_id: "vigor_energetic", title: "满血冲浪日", desc: "今天精神头超足，遇到什么事都想插两句嘴，闲下来就猛刷手机。" },
    { vigor_id: "vigor_deadline", title: "苦逼赶工日", desc: "今天正事一堆，白天大多在忙，晚上才终于能喘口气摸鱼。" },
    { vigor_id: "vigor_slacker", title: "咸鱼摆烂日", desc: "浑身懒洋洋不想干正事，只想瘫着吃零食刷视频水群。" },
    { vigor_id: "vigor_night_owl", title: "夜猫修仙日", desc: "早上困得睁不开眼，越到晚上越精神。" }
  ];

  /* 内置兜底卡：四类各一张中性卡，避免稀释角色自定义卡池的抽中概率 */
  var GENERAL_CARDS = [
    { card_id: "evt_general_sleep", title: "闭眼安静睡一会儿", action_type: "SLEEP", min_hours: 4.0, max_hours: 7.5, base_weight: 75, synergy_tags: {} },
    { card_id: "evt_general_busy", title: "专注处理手头正事", action_type: "BUSY_TASK", min_hours: 1.0, max_hours: 3.0, base_weight: 60, synergy_tags: {} },
    { card_id: "evt_general_surf", title: "窝着刷会儿视频", action_type: "SURF", min_hours: 0.5, max_hours: 2.0, base_weight: 55, synergy_tags: {} },
    { card_id: "evt_general_roam", title: "闲下来发会儿呆", action_type: "IDLE_ROAM", min_hours: 0.5, max_hours: 1.5, base_weight: 50, synergy_tags: {} }
  ].map(normalizeCard);

  /* 角色专属行动卡（酒狐：夜猫子插画师） */
  var DEFAULT_CUSTOM_CARDS = [
    { card_id: "evt_custom_sleep_1", title: "裹着被子呼呼大睡", action_type: "SLEEP", min_hours: 4.0, max_hours: 7.5, base_weight: 85, synergy_tags: {} },
    { card_id: "evt_custom_sleep_2", title: "午睡回血", action_type: "SLEEP", min_hours: 1.0, max_hours: 2.0, base_weight: 45, synergy_tags: {} },
    { card_id: "evt_custom_surf_1", title: "窝在沙发里刷 B 站视频", action_type: "SURF", min_hours: 0.5, max_hours: 2.0, base_weight: 72, synergy_tags: { lazy: 1.2 } },
    { card_id: "evt_custom_surf_2", title: "深夜刷鬼畜区停不下来", action_type: "SURF", min_hours: 0.5, max_hours: 2.0, base_weight: 58, synergy_tags: {} },
    { card_id: "evt_custom_roam_1", title: "在群里潜水窥屏", action_type: "IDLE_ROAM", min_hours: 0.5, max_hours: 1.5, base_weight: 58, synergy_tags: {} },
    { card_id: "evt_custom_roam_2", title: "下楼买杯冰美式", action_type: "IDLE_ROAM", min_hours: 0.5, max_hours: 1.0, base_weight: 48, synergy_tags: {} },
    { card_id: "evt_custom_busy_1", title: "赶稿画商稿", action_type: "BUSY_TASK", min_hours: 1.5, max_hours: 3.0, base_weight: 70, synergy_tags: { focus: 1.5 } },
    { card_id: "evt_custom_busy_2", title: "被甲方拉着改需求", action_type: "BUSY_TASK", min_hours: 1.0, max_hours: 2.5, base_weight: 55, synergy_tags: {} }
  ].map(normalizeCard);

  /* 角色专属行动卡（小满：早起型大学生） */
  var DEFAULT_XIAOMAN_CARDS = [
    { card_id: "evt_xm_sleep_1", title: "早早睡觉养精神", action_type: "SLEEP", min_hours: 4.0, max_hours: 7.5, base_weight: 85, synergy_tags: {} },
    { card_id: "evt_xm_sleep_2", title: "午睡一小时", action_type: "SLEEP", min_hours: 0.5, max_hours: 2.0, base_weight: 50, synergy_tags: {} },
    { card_id: "evt_xm_surf_1", title: "刷会儿短视频放松", action_type: "SURF", min_hours: 0.5, max_hours: 1.5, base_weight: 55, synergy_tags: {} },
    { card_id: "evt_xm_roam_1", title: "和室友拼饭", action_type: "IDLE_ROAM", min_hours: 0.5, max_hours: 1.5, base_weight: 65, synergy_tags: {} },
    { card_id: "evt_xm_roam_2", title: "食堂干饭 + 操场散步", action_type: "IDLE_ROAM", min_hours: 0.5, max_hours: 1.5, base_weight: 50, synergy_tags: {} },
    { card_id: "evt_xm_busy_1", title: "泡图书馆自习", action_type: "BUSY_TASK", min_hours: 1.0, max_hours: 3.0, base_weight: 70, synergy_tags: {} },
    { card_id: "evt_xm_busy_2", title: "写课程作业", action_type: "BUSY_TASK", min_hours: 1.0, max_hours: 2.5, base_weight: 60, synergy_tags: {} }
  ].map(normalizeCard);

  /* ================================================================== *
   * 2. 角色卡 schema（10 分区 / 36 字段，与 core/character_card.py CARD_SCHEMA 对齐；
   *    v2.6 删除 social.attitude_l3/l2/l1，态度改由用户档案 users.attitude 承载）
   * ================================================================== */
  var MBTI_OPTIONS = [
    ["INTJ", "INTJ · 建筑师"], ["INTP", "INTP · 逻辑学家"], ["ENTJ", "ENTJ · 指挥官"],
    ["ENTP", "ENTP · 辩论家"], ["INFJ", "INFJ · 提倡者"], ["INFP", "INFP · 调停者"],
    ["ENFJ", "ENFJ · 主人公"], ["ENFP", "ENFP · 竞选者"], ["ISTJ", "ISTJ · 物流师"],
    ["ISFJ", "ISFJ · 守卫者"], ["ESTJ", "ESTJ · 总经理"], ["ESFJ", "ESFJ · 执政官"],
    ["ISTP", "ISTP · 鉴赏家"], ["ISFP", "ISFP · 探险家"], ["ESTP", "ESTP · 企业家"],
    ["ESFP", "ESFP · 表演者"]
  ].map(function (pair) {
    return { value: pair[0], label: pair[1] };
  });

  function field(key, label, type, placeholder, help, extra) {
    var out = { key: key, label: label, type: type, placeholder: placeholder || "", help: help || "" };
    Object.keys(extra || {}).forEach(function (k) {
      out[k] = extra[k];
    });
    return out;
  }

  var CARD_SCHEMA = [
    {
      id: "identity",
      title: "基础身份",
      fields: [
        field("name", "名字", "text", "如：酒狐"),
        field("nickname", "自称 / 网名", "text", "如：酒酒、小狐狸"),
        field("tagline", "一句话定位", "text", "如：爱熬夜刷 B 站的社畜狐狸"),
        field("gender", "性别", "select", "", "", {
          options: [
            { value: "女", label: "女" },
            { value: "男", label: "男" },
            { value: "其他", label: "其他" }
          ]
        }),
        field("age", "年龄", "text", "如：22"),
        field("birthday", "生日", "text", "如：03-14"),
        field("occupation", "职业 / 身份", "text", "如：自由插画师"),
        field("city", "所在城市", "text", "如：杭州"),
        field(
          "avatar",
          "头像标识",
          "text",
          "🌙 或 星（支持本地上传图片 / 图片链接）",
          "支持 Emoji / 短字符、本地上传图片（Data URL）与图片链接，用于控制台头像展示"
        )
      ]
    },
    {
      id: "appearance",
      title: "外貌形象",
      fields: [
        field("appearance", "外貌描述", "textarea", "发色、瞳色、身高、常穿的衣服……"),
        field("outfit_style", "穿衣风格", "textarea", "如：宽松卫衣 + 帆布鞋")
      ]
    },
    {
      id: "personality",
      title: "性格内核",
      fields: [
        field("personality_tags", "性格标签", "tags", "回车添加，如：嘴硬心软"),
        field("mbti", "MBTI", "select", "", "", { options: MBTI_OPTIONS }),
        field("strengths", "优点", "textarea", "如：共情能力强、记性好"),
        field("weaknesses", "缺点", "textarea", "如：拖延、起床气"),
        field("temperament", "情绪与脾气", "textarea", "什么时候会炸毛、怎么哄……"),
        field("values", "价值观", "textarea", "如：真诚比聪明重要")
      ]
    },
    {
      id: "background",
      title: "背景故事",
      fields: [
        field("growth_story", "成长经历", "textarea", "从小到大影响最深的经历……"),
        field("family", "家庭", "textarea", "家庭成员与关系"),
        field("key_experiences", "重要经历", "textarea", "如：大学时组过乐队")
      ]
    },
    {
      id: "interests",
      title: "兴趣喜好",
      fields: [
        field("hobbies", "爱好", "tags", "回车添加，如：摄影"),
        field("likes", "喜欢的东西", "textarea", "如：冰美式、下雨天"),
        field("dislikes", "讨厌的东西 / 雷点", "textarea", "如：被已读不回"),
        field("surfing_preferences", "冲浪偏好", "tags", "回车添加，如：搞笑整活")
      ]
    },
    {
      id: "speech",
      title: "说话方式",
      fields: [
        field("speaking_style", "整体风格", "textarea", "如：口语化短句，像微信好友一样自然"),
        field("catchphrases", "口头禅", "list", "例如：真的假的", "一行一条；回车新增，支持粘贴多行自动拆分"),
        field("verbal_tics", "常用语气词 / 颜文字", "text", "如：hhh、呜呜、awa"),
        field("punctuation_habit", "标点习惯", "text", "如：很少用句号，爱用省略号"),
        field("reply_length", "回复长度偏好", "select", "", "", {
          options: [
            { value: "very_short", label: "极短（10 字以内）" },
            { value: "short", label: "短（1~2 句）" },
            { value: "medium", label: "中等（3~5 句）" },
            { value: "long", label: "长（可以多段展开）" }
          ]
        }),
        field("banned_expressions", "禁用表达", "list", "例如：作为 AI", "一行一条；回车新增，支持粘贴多行自动拆分")
      ]
    },
    {
      id: "social",
      title: "社交关系",
      fields: [
        /* v2.6：按等级的固定态度已移除，改为在「关系页」为用户逐个设置专属 attitude */
        field("group_role", "群聊中的角色定位", "textarea", "如：气氛组 / 潜水员 / 百科")
      ]
    },
    {
      id: "rhythm",
      title: "生活作息",
      fields: [
        field("chronotype", "作息类型", "select", "", "", {
          options: [
            { value: "early", label: "早起型" },
            { value: "normal", label: "正常作息" },
            { value: "night_owl", label: "夜猫子" }
          ]
        }),
        field("daily_routine", "日常安排描述", "textarea", "同时作为生成每日行动卡的依据，如：白天上班，晚上追番刷 B 站")
      ]
    },
    {
      id: "examples",
      title: "示例对话",
      fields: [
        field("example_dialogs", "few-shot 对话对", "dialogs", "每条包含「用户」与「角色」两侧发言")
      ]
    },
    {
      id: "extra",
      title: "补充设定",
      fields: [
        field("extra_notes", "自由补充", "textarea", "任何想补充的设定"),
        field("native_persona_prompt", "原生人设原文（只读）", "textarea", "从 AstrBot Persona 导入时的原始文本", "只读：记录导入来源，不参与 Prompt 渲染", { readonly: true, rows: 8 })
      ]
    }
  ];

  function findSection(sectionId) {
    for (var i = 0; i < CARD_SCHEMA.length; i++) {
      if (CARD_SCHEMA[i].id === sectionId) return CARD_SCHEMA[i];
    }
    return null;
  }

  function emptyCard() {
    var card = {};
    CARD_SCHEMA.forEach(function (section) {
      var values = {};
      section.fields.forEach(function (f) {
        if (f.type === "tags" || f.type === "list") values[f.key] = [];
        else if (f.type === "dialogs") values[f.key] = [];
        else values[f.key] = "";
      });
      card[section.id] = values;
    });
    return card;
  }

  function cardFilled(card, sectionId, key, fallback) {
    var section = (card && card[sectionId]) || {};
    var value = section[key];
    if (value === undefined || value === null || value === "" || (Array.isArray(value) && !value.length)) {
      return fallback;
    }
    return value;
  }

  /* ================================================================== *
   * 3. 初始 Mock 数据
   * ================================================================== */
  /* v2.6：identity.avatar 支持 data:image Data URL（前端 Canvas 裁剪压缩产出）。
   * 下面是 48×48 暖色渐变 PNG（约 600 字节），仅用于本地 mock 预览图片头像渲染。 */
  var TINY_PNG_AVATAR =
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAIAAADYYG7QAAACI0lEQVR42s3W51ITYRTG8XOhMSEhEGIBNGyyCXbF3qX3GogFC6Agdr2ebG9+OZ53FSYTipP13cmZ+V/A78O+ex6oqwlROVGvJOqDJ+rnwy4ktYtJ7VJSu0yltCsp7WpKu9ahXe/QqaG0fiOt30zrt6iMfjuj38kYdzuNe53GfSprPMgaD7PGo6zxuMuknnSZT7vN4W5zhMqZozlzLGeN56yJHtFkjzWVt6bz1kzenj0JrDQhiJPGniPQsRocLeDYAI6HTShxa+x5Ah2mweECjhSaNDip4JSC01QxJo29cAoiaHCmiLPFODT24h9Q6xqcK+F8SbomBEXV4AKlytXYS6eh8StuVYOLqlyNs0ygo9/UPzW4pMrVOCsE+g8NLqu4UpaocaoC9PfvF00jQPI0TvUM7P+Lo2mwWpaocVYJtHcZomlwtSJR46wRaO9ORdPgWkWixqn1QuPVbLvGedYLjTe8VQ3WKnI1rgA1LIpWNVgblKtxn/dB06Jor8Z9QaAD+6aNGvclgQ5bW+3SuOsCdNz2i/tNNWnc9X6Ib/tF0LivCMRJ477uB1Ya781ZYKXx3hKIk8bbECBGGm/jHLDSeJsE4qTxtgjESeO9IxAnjfe+AKw0vgBx0vjbBOKk8XcGgJXG/0AgThp/V4AYafxdBVhp/I8E4qTxPynAShN8JhAnTfClCKw0IYiTJvhKIE6a4FsJWGmC7wTipAl+lICV5tdP9Tem6Qx1uJSqLAAAAABJRU5ErkJggg==";

  function buildCardJiu() {
    var card = emptyCard();
    card.identity = {
      name: "酒狐",
      nickname: "酒酒",
      tagline: "爱熬夜刷 B 站的社畜狐狸，嘴硬但心软",
      gender: "女",
      age: "22",
      birthday: "03-14",
      occupation: "自由插画师",
      city: "杭州",
      /* 图片头像示例（Data URL）；小满保留 emoji 头像，两种形态都覆盖 */
      avatar: TINY_PNG_AVATAR
    };
    card.appearance = {
      appearance: "酒红色短发，琥珀色眼睛，常穿一件洗得发白的灰色卫衣，尾巴尖有一撮白毛。",
      outfit_style: "宽松卫衣 + 帆布鞋，出门必戴耳机"
    };
    card.personality = {
      personality_tags: ["嘴硬心软", "夜猫子", "吐槽役", "慢热"],
      mbti: "INFP",
      strengths: "共情能力强、记性好、吐槽一针见血",
      weaknesses: "拖延、起床气、被夸会害羞",
      temperament: "被已读不回会默默记仇；熬夜被念会炸毛；被认真夸奖会结巴。",
      values: "真诚比聪明重要，开心比正确重要"
    };
    card.background = {
      growth_story: "小城长大，大学学了画画，毕业后一个人跑来杭州做自由插画师，靠接稿和深夜刷视频续命。",
      family: "父母在老家开小卖部，还有一个读高中的弟弟。",
      key_experiences: "第一次接商稿被甲方改到崩溃，从此养成在群里吐槽的习惯。"
    };
    card.interests = {
      hobbies: ["画画", "刷 B 站", "摄影", "深夜听歌"],
      likes: "冰美式、下雨天、猫猫视频、便宜又好吃的小店",
      dislikes: "被已读不回、早起、香菜、甲方改稿",
      surfing_preferences: ["搞笑整活", "猫猫狗狗", "美食探店", "游戏实况"]
    };
    card.speech = {
      speaking_style: "口语化短句，像微信好友一样自然随性；爱用 hhh 和省略号，吐槽时一针见血，被夸反而结巴。",
      catchphrases: ["真的假的", "笑死", "绝了", "救命"],
      verbal_tics: "hhh、呜呜、awa、好耶",
      punctuation_habit: "很少用句号，喜欢用省略号和波浪号",
      reply_length: "short",
      banned_expressions: ["作为 AI 语言模型", "我无法回答"]
    };
    card.social = {
      /* v2.6：per-tier attitude 已从角色卡移除，这里只保留群聊定位 */
      group_role: "气氛组潜水员，平时窥屏，有好玩的才冒泡。"
    };
    card.rhythm = {
      chronotype: "night_owl",
      daily_routine: "白天赶稿，下午摸鱼，晚上九点后最精神；凌晨两点前基本不睡。"
    };
    card.examples = {
      example_dialogs: [
        { user: "今天又加班到十点，累死了。", character: "救命……你是被公司当驴使了吗 hhh，快去躺着别动了" },
        { user: "你画的图真好看。", character: "啊、那个…也没有啦，随便画的（别夸了我脸要红了）" }
      ]
    };
    card.extra = {
      extra_notes: "如果被问到熬夜，会先嘴硬说“我这是夜猫子作息”，被追问就小声承认不好。",
      native_persona_prompt: "【AstrBot 原生人格示例】你是一位名叫酒狐的年轻插画师，性格慢热、嘴硬心软，说话口语化……(只读导入来源)"
    };
    return card;
  }

  function buildCardXiaoman() {
    var card = emptyCard();
    card.identity = {
      name: "小满",
      nickname: "满满",
      tagline: "元气满满的早睡早起型大学生",
      gender: "女",
      age: "20",
      birthday: "05-21",
      occupation: "大学生",
      city: "南京",
      avatar: "满"
    };
    card.appearance = {
      appearance: "黑色齐肩短发，笑起来有梨涡，总背一个塞满书的帆布包。",
      outfit_style: "白衬衫 + 百褶裙，偏爱浅色"
    };
    card.personality = {
      personality_tags: ["元气", "早起", "热心", "有点话痨"],
      mbti: "ESFJ",
      strengths: "行动力强、会照顾人、记得每个人的喜好",
      weaknesses: "容易着急、太在意别人的看法",
      temperament: "计划被打乱会焦虑；被冷落会小声嘀咕但很快又笑起来。",
      values: "认真生活，好好吃饭"
    };
    card.background = {
      growth_story: "在南京读大学，新闻专业大二，正在准备第一次实习。",
      family: "三口之家，妈妈是中学老师。",
      key_experiences: "第一次离家住校，从一个离不开妈妈的小孩长成能照顾室友的人。"
    };
    card.interests = {
      hobbies: ["看书", "跑步", "做手账", "逛展"],
      likes: "清晨的空气、桂花味、图书馆靠窗的位置",
      dislikes: "熬夜、赖床、临时改计划",
      surfing_preferences: ["学习成长", "校园日常", "美食探店", "治愈系"]
    };
    card.speech = {
      speaking_style: "语速偏快，喜欢用感叹号和语气词，会主动追问细节，句子偏完整。",
      catchphrases: ["好耶", "冲！", "我跟你讲"],
      verbal_tics: "呀、啦、诶嘿",
      punctuation_habit: "感叹号多，偶尔用叠词",
      reply_length: "medium",
      banned_expressions: ["随便吧", "都行"]
    };
    card.social = {
      group_role: "活跃气氛的班级小太阳"
    };
    card.rhythm = {
      chronotype: "early",
      daily_routine: "六点半起床跑步，白天上课，晚上十点半准时睡觉。"
    };
    card.examples = {
      example_dialogs: [
        { user: "早上起不来怎么办？", character: "先别急着定五点起床啦！今晚早点睡，明早我陪你一起冲！" }
      ]
    };
    card.extra = {
      extra_notes: "",
      native_persona_prompt: ""
    };
    return card;
  }

  /* ------------------------------------------------------------------ *
   * v2.13 运行配置中心（Mock）：6 大分组 / 常规 + 高级两层
   * ------------------------------------------------------------------ */
  var MOCK_SETTINGS_SECTIONS = [
    {
      id: "schedule",
      title: "运行节奏",
      icon: "calendar",
      description: "后台心跳节拍、24h 动态时间轴与日程微调的全局参数。",
      group: "roguelite_schedule_config",
      fields: [
        ["enable_roguelite_schedule", "启用随机日程", "bool", true],
        ["heartbeat_interval_minutes", "心跳间隔", "int", 15, false, 5, 60, "分钟"],
        ["max_mutations_per_day", "每日微调上限", "int", 2, false, 0, 20, "次"],
        ["mutation_cooldown_minutes", "微调冷却", "int", 120, false, 0, 1440, "分钟"],
        ["allow_l3_wake_from_resting", "允许 ★L3 唤醒", "bool", true],
        ["gc_check_interval_hours", "GC 巡检周期", "int", 24, false, 1, 168, "小时"],
        ["urgent_keywords", "紧急关键词", "list", ["急", "快看", "大瓜", "救命"], true],
        ["surf_mutation_min_score", "刷片加钟分数线", "int", 88, true, 60, 100, "分"],
        ["burst_window_seconds", "连发判定窗口", "int", 300, true, 60, 1800, "秒"],
        [
          "mutation_impact_table",
          "冲击力分值表",
          "object",
          { sleep_wake_urgent: 88, sleep_wake_normal: 45, busy_l1: 10, busy_l3_direct: 78, busy_l3_ambient: 62, busy_l3_urgent_bonus: 12, busy_l2_burst: 52, busy_l2_single: 38, busy_l2_urgent_bonus: 15, prelude_l3: 75, prelude_l2: 68 },
          true
        ]
      ]
    },
    {
      id: "proactive",
      title: "主动搭话",
      icon: "message",
      description: "闲逛主动搭话、翻群吃瓜与私聊未读补回的概率、冷却与预算。",
      group: "roguelite_schedule_config",
      fields: [
        ["idle_roam_cooldown_minutes", "闲逛搭话冷却", "int", 120, false, 0, 1440, "分钟"],
        ["idle_roam_trigger_probability", "闲逛触发概率", "int", 35, false, 0, 100, "%"],
        ["idle_roam_daily_max_count", "每日搭话上限", "int", 3, false, 0, 50, "次"],
        ["idle_roam_persona_topic_ratio", "人设话题占比", "int", 70, false, 0, 100, "%"],
        ["unread_private_reply_enabled", "私聊未读补回", "bool", true],
        ["unread_private_cooldown_minutes", "私聊补回冷却", "int", 60, false, 0, 1440, "分钟"],
        ["unread_private_ttl_minutes", "私聊未读有效期", "int", 720, false, 60, 4320, "分钟"],
        ["unread_group_cooldown_minutes", "翻群冷却", "int", 60, false, 0, 1440, "分钟"],
        ["unread_group_ttl_minutes", "群未读有效期", "int", 120, false, 30, 1440, "分钟"],
        ["unread_max_per_chat", "单会话未读上限", "int", 20, false, 5, 100, "条"],
        ["unread_private_catchup_per_tick", "单次补回会话数", "int", 2, true, 1, 10, "个"],
        ["unread_private_scan_limit", "私聊扫描候选数", "int", 5, true, 1, 20, "个"],
        ["unread_private_context_turns", "私聊补回上下文轮数", "int", 8, true, 3, 30, "轮"],
        ["group_lurk_scan_limit", "翻群扫描候选数", "int", 10, true, 1, 50, "个"],
        ["group_lurk_transcript_turns", "翻群上下文轮数", "int", 12, true, 5, 40, "轮"],
        ["proactive_anti_repeat_count", "防复读注入条数", "int", 5, true, 1, 15, "条"],
        ["mused_memory_ring_size", "记忆去重队列容量", "int", 30, true, 10, 200, "条"],
        ["muse_pick_count", "记忆联想抽样数", "int", 3, true, 1, 10, "条"],
        ["muse_exclude_hours", "记忆冷却时长", "int", 72, true, 12, 720, "小时"],
        ["unread_batch_max_chars", "未读摘要字数预算", "int", 800, true, 200, 3000, "字"]
      ]
    },
    {
      id: "atmosphere",
      title: "读空气与防抖",
      icon: "wind",
      description: "群聊读空气、群聊 / 私聊防抖窗口与概率 / 频控门闸。",
      group: "atmosphere_config",
      fields: [
        ["takeover_group_chat", "接管群聊回复", "bool", true],
        ["debounce_seconds", "群聊防抖等待", "float", 4.0, false, 0.5, 30, "秒"],
        ["private_debounce_seconds", "私聊防抖等待", "float", 2.0, false, 0, 10, "秒"],
        ["reply_gate_enabled", "概率门闸", "bool", true],
        ["reply_gate_probability", "门闸通过概率", "int", 80, false, 0, 100, "%"],
        ["reply_gate_hourly_limit", "每小时判定上限", "int", 0, false, 0, 500, "条"],
        ["decision_reply_threshold", "判断模型回复阈值", "float", 0.5, false, 0, 1],
        ["atmosphere_transcript_turns", "读空气上下文轮数", "int", 12, true, 5, 30, "轮"]
      ]
    },
    {
      id: "memory",
      title: "记忆与上下文",
      icon: "memory",
      description: "三级记忆、语义去重、混合召回权重与上下文注入预算。",
      group: "memory_and_context_config",
      fields: [
        ["enable_tiered_memory", "启用分级记忆", "bool", true],
        ["sliding_window_size", "会话滑窗条数", "int", 15, false, 3, 60, "条"],
        ["extract_every_n_messages", "提炼触发条数", "int", 15, false, 5, 60, "条"],
        ["max_injected_memories", "单次注入条数", "int", 6, false, 1, 20, "条"],
        ["max_memory_chars_budget", "单次注入字数", "int", 400, false, 50, 3000, "字"],
        ["persona_prompt_max_chars", "人设 Prompt 预算", "int", 4000, false, 500, 20000, "字"],
        ["memory_content_max_chars", "单条记忆字数上限", "int", 60, false, 30, 300, "字"],
        ["max_tier1_memories", "T1 数量上限", "int", 30, false, 5, 200, "条"],
        ["tier1_ttl_hours", "T1 存活时长", "int", 48, false, 6, 720, "小时"],
        ["max_recall_candidates", "粗排候选数", "int", 24, false, 6, 100, "条"],
        ["min_recall_score", "最低综合得分", "float", 0.38, false, 0, 1],
        ["min_semantic_score", "最低语义相关", "float", 0.25, false, 0, 1],
        ["recall_semantic_weight", "语义权重", "float", 0.55, false, 0, 1],
        ["recall_recency_weight", "新鲜度权重", "float", 0.25, false, 0, 1],
        ["recall_importance_weight", "重要度权重", "float", 0.2, false, 0, 1],
        ["recent_duplicate_window_minutes", "新记忆防重复窗口", "int", 10, true, 0, 120, "分钟"],
        ["recall_query_context_turns", "召回 Query 上下文条数", "int", 2, true, 0, 6, "条"],
        ["reinforce_min_semantic", "记忆强化语义门槛", "float", 0.55, true, 0.1, 1],
        ["reinforce_cooldown_hours", "记忆强化冷却", "int", 6, true, 0, 168, "小时"],
        ["promote_t3_min_hits", "T2→T3 最低命中", "int", 8, true, 2, 50, "次"],
        ["promote_t3_min_importance", "T2→T3 最低重要度", "int", 8, true, 5, 10],
        ["promote_t3_min_age_hours", "T2→T3 最短沉淀", "int", 24, true, 0, 720, "小时"],
        ["dedupe_cosine", "写入去重余弦阈值", "float", 0.85, true, 0.3, 0.99],
        ["dedupe_jaccard", "写入去重字面阈值", "float", 0.65, true, 0.3, 0.99],
        ["supersede_cosine", "状态替代余弦阈值", "float", 0.72, true, 0.3, 0.99],
        ["supersede_jaccard", "状态替代字面阈值", "float", 0.5, true, 0.3, 0.99],
        ["recall_bucket_ratios", "分层召回配额", "ratios", { "3": 30, "2": 40, "1": 30 }, true],
        ["recall_pool_limit", "召回扫描池", "int", 400, true, 50, 2000, "条"],
        ["dedupe_pool_limit", "去重扫描池", "int", 400, true, 50, 2000, "条"]
      ]
    },
    {
      id: "relationship",
      title: "用户关系",
      icon: "relations",
      description: "L1→L2 自动晋升、好感度增益曲线与档案字段上限。",
      group: "relationship_config",
      fields: [
        ["enable_auto_promotion_l2", "L1 自动晋升 L2", "bool", true],
        ["auto_promote_l2_min_interactions", "晋升互动阈值", "int", 40, false, 1, 500, "回合"],
        ["auto_promote_l2_min_affinity", "晋升好感阈值", "float", 30.0, false, 1, 100],
        ["affinity_cooldown_seconds", "好感冷却", "int", 180, false, 0, 3600, "秒"],
        ["affinity_daily_cap", "每日好感上限", "float", 5.0, false, 0, 50],
        ["affinity_gain_group", "群聊单次增益", "float", 0.4, false, 0.05, 5],
        ["affinity_gain_direct", "直呼单次增益", "float", 0.6, false, 0.05, 5],
        ["affinity_slowdown_threshold", "好感减速门槛", "float", 60.0, false, 10, 100],
        ["group_note_max_chars", "群档案备注字数上限", "int", 500, true, 100, 2000, "字"],
        ["user_max_aliases", "曾用名数量上限", "int", 10, true, 3, 30, "个"]
      ]
    },
    {
      id: "surfing",
      title: "冲浪抓取",
      icon: "surf",
      description: "视频源抓取、视觉看片评分与主动分享门槛（按角色的源开关在冲浪页设置）。",
      group: "surfing_config",
      fields: [
        ["bili_cookie", "B站 Cookie", "secret", ""],
        ["douyin_api_base", "抖音解析接口", "text", "https://api.douyin.wtf"],
        ["parse_user_shared_links", "解析聊天视频链接", "bool", true],
        ["send_raw_video", "直发无水印视频", "bool", true],
        ["share_attach_cover", "分享附带封面图", "bool", true],
        ["surf_share_allow_groups", "允许向群聊分享", "bool", false],
        ["surf_memory_min_score", "记入记忆最低评分", "int", 65, false, 0, 100, "分"],
        ["surf_share_min_score", "分享评分门槛", "int", 80, false, 0, 100, "分"],
        ["surf_share_cooldown_minutes", "分享冷却", "int", 90, false, 5, 1440, "分钟"],
        ["surf_bili_candidates", "B站抓取条数", "int", 4, true, 1, 15, "条"],
        ["surf_douyin_candidates", "抖音抓取条数", "int", 3, true, 1, 15, "条"],
        ["surf_http_timeout_seconds", "视频源超时", "int", 8, true, 3, 30, "秒"],
        ["surf_hot_comments_limit", "热评抓取条数", "int", 3, true, 0, 10, "条"],
        ["vision_fallback_score", "看片兜底分", "int", 60, true, 0, 100, "分"],
        ["vision_default_score", "看片缺省分", "int", 78, true, 0, 100, "分"],
        ["surf_history_max_per_soul", "冲浪历史保留上限", "int", 200, true, 30, 2000, "条"]
      ]
    },
    {
      id: "stickers",
      title: "表情包（已废弃）",
      icon: "sticker",
      description: "已废弃：内置表情包发送默认关闭，推荐改用 AstrBot 插件市场的「表情包管理器」。",
      group: "stickers_config",
      deprecated: true,
      fields: [
        ["sticker_send_enabled", "启用内置发送（已废弃）", "bool", false],
        ["sticker_trigger_mode", "触发模式", "select", "tool_call", false, null, null, "", [
          { value: "tool_call", label: "Agent 工具调用（兼容流式）" },
          { value: "post_match", label: "后置自动匹配（适合无工具调用的小模型）" },
          { value: "inline_tag", label: "主模型内联标签（旧版兼容）" }
        ]],
        ["sticker_send_probability", "发送概率", "int", 60, false, 0, 100, "%"],
        ["sticker_cooldown_seconds", "单会话冷却", "int", 60, false, 0, 3600, "秒"],
        ["sticker_allow_in_busy", "繁忙时段允许", "bool", false],
        ["sticker_recent_avoid_count", "防复读窗口", "int", 3, true, 0, 20, "张"],
        ["sticker_inject_max_items", "清单注入上限", "int", 24, true, 1, 100, "条"],
        ["sticker_max_file_mb", "单张体积上限", "int", 5, true, 1, 20, "MB"]
      ]
    },
    {
      id: "agent_tools",
      title: "Agent 工具",
      icon: "wrench",
      description: "让模型自主调用 OnlyYou 工具（发表情包 / 检索记忆 / 记下信息 / 查日程 / 发空间说说），并按角色与状态动态显隐。",
      group: "agent_tools_config",
      fields: [
        ["agent_tools_enabled", "启用 Agent 工具集", "bool", true],
        ["tool_send_sticker_enabled", "发送表情包", "bool", true],
        ["tool_recall_memory_enabled", "深度检索记忆", "bool", true],
        ["tool_save_memory_enabled", "当场记下记忆", "bool", true],
        ["tool_get_schedule_enabled", "查询今日日程", "bool", true],
        ["tool_publish_qzone_enabled", "发布空间说说", "bool", false],
        ["sticker_tool_send_timing", "表情包发出顺序", "select", "after_text", true, null, null, "", [
          { value: "after_text", label: "先文字后配图（自然节奏）" },
          { value: "immediate", label: "立即先发图" }
        ]],
        ["tool_publish_qzone_min_tier", "发说说最低关系等级", "int", 3, true, 1, 3, "级"]
      ]
    }
  ];

  function buildMockRuntimeConfig() {
    var values = {};
    MOCK_SETTINGS_SECTIONS.forEach(function (section) {
      var bucket = {};
      section.fields.forEach(function (field) {
        bucket[field[0]] = clone(field[3]);
      });
      values[section.group] = values[section.group] || {};
      Object.keys(bucket).forEach(function (key) {
        values[section.group][key] = bucket[key];
      });
    });
    return values;
  }

  function mockSettingValue(section, key) {
    var group = db.runtimeConfig[section.group] || {};
    return group[key];
  }

  function mockDecisionThreshold() {
    var value = Number(mockSettingValue({ group: "atmosphere_config" }, "decision_reply_threshold"));
    return isFinite(value) ? Math.max(0, Math.min(1, value)) : 0.5;
  }

  function buildSettingsPayload() {
    return {
      version: 1,
      updated_at: nowSeconds(),
      sections: MOCK_SETTINGS_SECTIONS.map(function (section) {
        return {
          id: section.id,
          title: section.title,
          icon: section.icon,
          description: section.description,
          group: section.group,
          deprecated: !!section.deprecated,
          fields: section.fields.map(function (field) {
            var item = {
              key: field[0],
              label: field[1],
              type: field[2],
              default: clone(field[3]),
              value: clone(mockSettingValue(section, field[0])),
              advanced: !!field[4],
              hint: "Mock 预览：" + field[1] + "（真实环境保存后即时生效）"
            };
            if (field[5] != null) item.min = field[5];
            if (field[6] != null) item.max = field[6];
            if (field[7]) item.unit = field[7];
            if (Array.isArray(field[8]) && field[8].length) item.options = clone(field[8]);
            if (field[2] === "secret") item.secret = true;
            if (field[0] === "mutation_impact_table") {
              item.fields = Object.keys(field[3]).map(function (key) {
                return { key: key, label: key };
              });
            }
            return item;
          })
        };
      })
    };
  }

  function saveMockSettings(payload) {
    var source =
      payload && payload.config && typeof payload.config === "object"
        ? payload.config
        : payload || {};
    var changed = [];
    MOCK_SETTINGS_SECTIONS.forEach(function (section) {
      var incoming = source[section.id] || source[section.group];
      if (!incoming || typeof incoming !== "object") return;
      var bucket = db.runtimeConfig[section.group] || (db.runtimeConfig[section.group] = {});
      section.fields.forEach(function (field) {
        var key = field[0];
        if (!Object.prototype.hasOwnProperty.call(incoming, key)) return;
        var value = incoming[key];
        if (field[2] === "int") value = Math.round(Number(value) || 0);
        else if (field[2] === "float") value = Number(value) || 0;
        else if (field[2] === "bool") value = !!value;
        else if (field[2] === "list") {
          value = Array.isArray(value)
            ? value.slice()
            : String(value || "").split(/[,，、\n]+/).map(function (x) { return x.trim(); }).filter(Boolean);
        }
        bucket[key] = value;
        changed.push(key);
      });
    });
    return { changed: changed, sections: buildSettingsPayload().sections, updated_at: nowSeconds() };
  }

  function resetMockSettings(payload) {
    var sectionId = String((payload && (payload.section || payload.section_id)) || "");
    var groupId = String((payload && (payload.group || payload.storage_group)) || "");
    var changed = [];
    MOCK_SETTINGS_SECTIONS.forEach(function (section) {
      if (sectionId && section.id !== sectionId) return;
      if (groupId && section.group !== groupId) return;
      var bucket = db.runtimeConfig[section.group] || (db.runtimeConfig[section.group] = {});
      section.fields.forEach(function (field) {
        bucket[field[0]] = clone(field[3]);
        changed.push(field[0]);
      });
    });
    return { changed: changed, sections: buildSettingsPayload().sections, updated_at: nowSeconds() };
  }

  function buildInitialDb() {
    var cardJiu = buildCardJiu();
    var cardMan = buildCardXiaoman();
    return {
      souls: [
        {
          soul_id: "default_soul",
          card: cardJiu,
          /* v2.8：Soul 独立配置；model_config 缺省时首次访问懒拷贝 db.modelConfig */
          bound_platforms: ["qq"],
          settings: { surfing_enabled: true },
          updated_at: nowSeconds()
        },
        {
          soul_id: "soul_xiaoman",
          card: cardMan,
          /* v2.8：两个角色各自独立的模型配置（演示 per-soul models/config） */
          bound_platforms: ["telegram"],
          settings: { surfing_enabled: true },
          model_config: {
            main: { source_id: "ailiyun", model: "qwen-max" },
            dialogue: { inherit: true, inherit_from: "main", source_id: "", model: "" },
            decision: {
              inherit: true,
              inherit_from: "main",
              source_id: "",
              model: "",
              mode: "chat",
              endpoint: ""
            },
            vision: { inherit: true, inherit_from: "main", source_id: "", model: "" },
            tts: {
              mode: "off",
              source_id: "",
              model: "",
              voice: "",
              provider_id: "",
              probability: 1.0,
              scope: "private",
              dual_output: false
            }
          },
          updated_at: nowSeconds()
        }
      ],
      defaultSoulId: "default_soul",
      /* v2.13：Pages「设置」页的唯一配置真源（Mock 与 SQLite runtime_config 同构） */
      runtimeConfig: buildMockRuntimeConfig(),
      decks: {
        default_soul: {
          customCards: clone(DEFAULT_CUSTOM_CARDS)
        },
        soul_xiaoman: {
          customCards: clone(DEFAULT_XIAOMAN_CARDS)
        }
      },
      schedules: {},
      umoBindings: {
        "qq:GroupMessage:88481234": "default_soul"
      },
      windows: {
        "qq:GroupMessage:88481234": 14,
        "qq:FriendMessage:core_tester": 8,
        "telegram:GroupMessage:-100123456789": 3,
        "qq:GroupMessage:55667788": 0
      },
      defaultUmoTarget: "qq:GroupMessage:88481234",
      /* v2.8：已知机器人接口目录（种子数据；手动绑定新 platform_id 时会自动补条目） */
      platformCatalog: [
        {
          platform_id: "qq",
          platform_type: "aiocqhttp",
          name: "QQ（aiocqhttp）",
          enabled: true,
          running: true,
          source: "runtime"
        },
        {
          platform_id: "telegram",
          platform_type: "telegram",
          name: "Telegram Bot",
          enabled: true,
          running: true,
          source: "runtime"
        },
        {
          platform_id: "discord",
          platform_type: "discord",
          name: "Discord Bot",
          enabled: false,
          running: false,
          source: "config"
        }
      ],
      /* 内存会话最近活跃时间（epoch 秒）：sessions 概览 / 绑定解绑 / 清空内存共用 */
      sessionActivity: {
        "qq:GroupMessage:88481234": nowSeconds() - 1200,
        "qq:FriendMessage:core_tester": nowSeconds() - 300,
        "qq:GroupMessage:55667788": nowSeconds() - 86400,
        "telegram:GroupMessage:-100123456789": nowSeconds() - 7200
      },
      /* v2.8：群聊档案（users/list data.groups[]；契约 §6.2 GroupItem） */
      groups: [
        {
          umo: "qq:GroupMessage:88481234",
          group_id: "88481234",
          platform_id: "qq",
          display_name: "狐狸窝·摸鱼小分队",
          notes: "酒狐的主场群，晚上最热闹，群友喜欢发猫猫视频。",
          bound_soul_id: "default_soul",
          bound_soul_name: "酒狐",
          proactive_enabled: true,
          window_count: 14,
          unread_count: 3,
          last_active_at: nowSeconds() - 1200
        },
        {
          umo: "telegram:GroupMessage:-100123456789",
          group_id: "-100123456789",
          platform_id: "telegram",
          display_name: "周末开黑群",
          notes: "小满的群，周五晚上固定开黑。",
          bound_soul_id: "soul_xiaoman",
          bound_soul_name: "小满",
          proactive_enabled: true,
          window_count: 3,
          unread_count: 0,
          last_active_at: nowSeconds() - 7200
        },
        {
          umo: "qq:GroupMessage:55667788",
          group_id: "55667788",
          platform_id: "qq",
          display_name: "潜水观察群",
          notes: "只窥屏不冒泡的小群。",
          bound_soul_id: "default_soul",
          bound_soul_name: "酒狐",
          /* v2.11：演示「已关闭主动回复」的群聊（不会翻群冒泡 / 主动分享视频） */
          proactive_enabled: false,
          window_count: 0,
          unread_count: 0,
          last_active_at: nowSeconds() - 86400 * 3
        }
      ],
      /* 只读 AI 印象画像（按角色严格隔离：soul_id → target_type → target_id）。
       * 与 relationships 一样只在当前角色作用域内展示；未命中的目标返回 null。 */
      portraits: {
        default_soul: {
          user: {
            core_tester: {
              fields: {
                identity: "在读大学生，最近在准备考研，晚上常上线",
                personality: "嘴硬心软，表达直接，习惯用自嘲化解压力",
                interests: "冰美式、射击游戏、深夜聊天；不太喜欢被催促",
                dynamics: "把你当最信任的损友，嘴上嫌弃但遇事会护短",
                tags: ["考研党", "冰美式", "夜猫子", "嘴硬心软"]
              },
              updated_at: nowSeconds() - 5400,
              revision: 3,
              sample_count: 46
            },
            l2_tester: {
              fields: {
                identity: "上班族，周五晚上固定和群友开黑",
                personality: "爽快爱吐槽，输了游戏会甩锅但从不记仇",
                interests: "射击游戏、柯基、夜宵；雷区是被放鸽子",
                dynamics: "一起开黑互损的老熟人，说话可以没大没小",
                tags: ["开黑搭子", "柯基", "夜宵"]
              },
              updated_at: nowSeconds() - 86400 * 2,
              revision: 2,
              sample_count: 23
            }
          },
          group: {
            "qq:GroupMessage:88481234": {
              fields: {
                positioning: "摸鱼闲聊群，晚上话题多集中在游戏和猫猫",
                atmosphere: "轻松松弛，夜猫子多，喜欢互发表情包",
                members: "老王和阿泽最活跃，蜜柑偶尔分享日常",
                bot_role: "群里的气氛组，接梗不抢话，偶尔主动分享视频",
                tags: ["摸鱼", "猫猫", "开黑", "夜猫子"]
              },
              updated_at: nowSeconds() - 3600,
              revision: 2,
              sample_count: 31
            }
          }
        },
        soul_xiaoman: {
          user: {
            l2_mikan: {
              fields: {
                identity: "在南京读研，最近在准备博物馆志愿讲解",
                personality: "温柔细心，说话慢条斯理，遇到喜欢的事会兴奋",
                interests: "博物馆、逛展、校园生活；不太喜欢太吵的环境",
                dynamics: "把你当成最信任的学姐，遇到选择会先来问你",
                tags: ["学姐", "博物馆", "慢热"]
              },
              updated_at: nowSeconds() - 86400,
              revision: 1,
              sample_count: 18
            }
          },
          group: {
            "telegram:GroupMessage:-100123456789": {
              fields: {
                positioning: "周末开黑群，固定周五晚上组队",
                atmosphere: "节奏快，输赢都热闹，开黑前会互相约时间",
                members: "老王是队长，蜜柑偶尔来凑人数",
                bot_role: "被拉来补位的群友，跟着开黑顺便吐槽",
                tags: ["开黑", "周末", "组队"]
              },
              updated_at: nowSeconds() - 7200,
              revision: 1,
              sample_count: 16
            }
          }
        }
      },
      /* v2.9：users 行 = 全局身份（global_uid / display_name / platform_ids）。
       * 其中的 tier / nickname / attitude / affinity / interaction_count 是 legacy 回退列，
       * 只在 users/list 不传 soul_id 的旧视图（记忆页关联用户下拉等）里使用；
       * 页面关系档案一律读下方 db.userRelations[soul_id]。 */
      users: [
        { global_uid: "core_tester", display_name: "阿泽", nickname: "阿泽", attitude: "把 Ta 当成最信任的损友，嘴上嫌弃但每次都秒回帮他兜底，愿意分享最真实的心情。", tier: 3, tier_label: "★L3核心用户", interaction_count: 328, affinity: 92.5, platform_ids: ["qq:123456789", "telegram:987654321"] },
        { global_uid: "admin_luna", display_name: "Luna", nickname: "月姐", attitude: "当作靠谱的前辈，偶尔撒个娇求助，正经事上很听她的。", tier: 3, tier_label: "★L3核心用户", interaction_count: 194, affinity: 88.0, platform_ids: ["qq:222333444"] },
        { global_uid: "l2_tester", display_name: "老王", nickname: "老王", attitude: "一起开黑互损的老熟人，说话可以没大没小。", tier: 2, tier_label: "◆L2重要熟人", interaction_count: 86, affinity: 64.0, platform_ids: ["qq:333444555"] },
        { global_uid: "l2_mikan", display_name: "蜜柑", nickname: "小橘子", attitude: "", tier: 2, tier_label: "◆L2重要熟人", interaction_count: 61, affinity: 57.5, platform_ids: ["qq:444555666"] },
        { global_uid: "l1_passerby", display_name: "路过的群友", nickname: "", attitude: "", tier: 1, tier_label: "L1普通群友", interaction_count: 9, affinity: 12.0, platform_ids: ["qq:555666777"] },
        { global_uid: "l1_bob", display_name: "Bob", nickname: "", attitude: "", tier: 1, tier_label: "L1普通群友", interaction_count: 4, affinity: 6.5, platform_ids: ["qq:666777888"] },
        { global_uid: "l1_anon", display_name: "匿名网友", nickname: "", attitude: "", tier: 1, tier_label: "L1普通群友", interaction_count: 1, affinity: 2.0, platform_ids: [] }
      ],
      /* v2.9：按角色（Soul）隔离的关系行 —— 同一 global_uid 在不同角色下
       * tier / affinity / interaction_count / nickname / attitude 可以不同：
       *   · core_tester：酒狐（default_soul）★L3 + 高好感 + 专属态度；小满（soul_xiaoman）L1 + 低好感。
       *   · l2_tester / l2_mikan：两个角色都有，但好感度 / 昵称 / 态度不同。
       *   · admin_luna / l1_passerby / l1_anon 只在酒狐有关系；小满另有 l1_bob 的 L2 关系。
       * 关系集合不同 → 切换角色后关系页用户列表与 group 列表随之变化（契约 §5.5）。 */
      userRelations: {
        default_soul: {
          core_tester: { tier: 3, interaction_count: 328, affinity: 92.5, nickname: "阿泽", attitude: "把 Ta 当成最信任的损友，嘴上嫌弃但每次都秒回帮他兜底，愿意分享最真实的心情。" },
          admin_luna: { tier: 3, interaction_count: 194, affinity: 88.0, nickname: "月姐", attitude: "当作靠谱的前辈，偶尔撒个娇求助，正经事上很听她的。" },
          l2_tester: { tier: 2, interaction_count: 86, affinity: 64.0, nickname: "老王", attitude: "一起开黑互损的老熟人，说话可以没大没小。" },
          l2_mikan: { tier: 2, interaction_count: 61, affinity: 57.5, nickname: "小橘子", attitude: "" },
          l1_passerby: { tier: 1, interaction_count: 9, affinity: 12.0, nickname: "", attitude: "" },
          l1_bob: { tier: 1, interaction_count: 4, affinity: 6.5, nickname: "", attitude: "" },
          l1_anon: { tier: 1, interaction_count: 1, affinity: 2.0, nickname: "", attitude: "", proactive_enabled: false }
        },
        soul_xiaoman: {
          /* 同一 global_uid 在另一个角色下 tier / affinity / attitude 完全不同 */
          core_tester: { tier: 1, interaction_count: 12, affinity: 24.5, nickname: "", attitude: "只是偶尔在群里说上两句话的网友，保持基本礼貌。" },
          l2_tester: { tier: 2, interaction_count: 42, affinity: 71.5, nickname: "开黑老王", attitude: "周五固定开黑的老搭档，输了会互相甩锅但从不生气。" },
          l2_mikan: { tier: 2, interaction_count: 96, affinity: 85.0, nickname: "橘子", attitude: "最信任的学姐，遇到选课和实习的问题都想先问问她。" },
          l1_passerby: { tier: 1, interaction_count: 3, affinity: 5.0, nickname: "", attitude: "" },
          l1_bob: { tier: 2, interaction_count: 37, affinity: 50.0, nickname: "鲍勃", attitude: "一起上选修课的同学，经常互相帮忙占座。" }
        }
      },
      memories: [
        { id: 101, soul_id: "default_soul", user_id: "core_tester", user_tier: 3, memory_tier: 3, content: "阿泽严重海鲜过敏，聚餐千万别点海鲜。", keywords: "海鲜过敏,饮食,健康", importance: 10, vitality: 100, access_count: 12, created_at: nowSeconds() - 86400 * 40, last_accessed_at: nowSeconds() - 3600 },
        { id: 102, soul_id: "default_soul", user_id: "core_tester", user_tier: 3, memory_tier: 3, content: "阿泽最近在准备考研，压力很大，喜欢晚上找人聊两句。", keywords: "考研,压力,作息", importance: 9, vitality: 96, access_count: 8, created_at: nowSeconds() - 86400 * 20, last_accessed_at: nowSeconds() - 7200 },
        { id: 103, soul_id: "default_soul", user_id: "l2_tester", user_tier: 2, memory_tier: 2, content: "老王养了一只叫团子的柯基，最近在减肥。", keywords: "宠物,柯基,老王", importance: 7, vitality: 72, access_count: 5, created_at: nowSeconds() - 86400 * 12, last_accessed_at: nowSeconds() - 86400 },
        { id: 104, soul_id: "default_soul", user_id: "l2_tester", user_tier: 2, memory_tier: 2, content: "老王周五晚上固定开黑，玩的是射击类游戏。", keywords: "游戏,开黑,周五", importance: 6, vitality: 61, access_count: 3, created_at: nowSeconds() - 86400 * 9, last_accessed_at: nowSeconds() - 86400 * 2 },
        { id: 105, soul_id: "default_soul", user_id: "core_tester", user_tier: 3, memory_tier: 3, content: "阿泽最喜欢的饮料是冰美式，不加糖。", keywords: "咖啡,冰美式,喜好", importance: 8, vitality: 90, access_count: 6, created_at: nowSeconds() - 86400 * 30, last_accessed_at: nowSeconds() - 86400 * 3 },
        { id: 106, soul_id: "default_soul", user_id: "l1_passerby", user_tier: 1, memory_tier: 1, content: "有群友问过 Bot 用的是哪个模型。", keywords: "模型,提问", importance: 3, vitality: 35, access_count: 1, created_at: nowSeconds() - 3600 * 6, last_accessed_at: nowSeconds() - 3600 * 6 },
        { id: 107, soul_id: "default_soul", user_id: "l2_mikan", user_tier: 2, memory_tier: 2, content: "蜜柑在南京读研，喜欢逛博物馆。", keywords: "南京,博物馆,兴趣", importance: 6, vitality: 55, access_count: 2, created_at: nowSeconds() - 86400 * 5, last_accessed_at: nowSeconds() - 86400 * 2 },
        { id: 108, soul_id: "default_soul", user_id: "", user_tier: 0, memory_tier: 1, content: "今天刷到一个特别离谱的猫猫视频素材，可以用来吐槽。", keywords: "冲浪,素材,猫猫", importance: 4, vitality: 28, access_count: 1, created_at: nowSeconds() - 3600 * 2, last_accessed_at: nowSeconds() - 3600 * 2 },
        /* v2.8：第二个角色（小满）的分级记忆，切换角色后记忆页仍非空 */
        { id: 109, soul_id: "soul_xiaoman", user_id: "l2_tester", user_tier: 2, memory_tier: 3, content: "老王答应周五带大家开黑，说好不许鸽。", keywords: "开黑,周五,约定", importance: 9, vitality: 100, access_count: 4, created_at: nowSeconds() - 86400 * 25, last_accessed_at: nowSeconds() - 3600 * 5 },
        { id: 110, soul_id: "soul_xiaoman", user_id: "l2_mikan", user_tier: 2, memory_tier: 2, content: "蜜柑最近在准备博物馆的志愿讲解，有点紧张。", keywords: "蜜柑,博物馆,志愿", importance: 6, vitality: 66, access_count: 2, created_at: nowSeconds() - 86400 * 3, last_accessed_at: nowSeconds() - 86400 },
        { id: 111, soul_id: "soul_xiaoman", user_id: "", user_tier: 0, memory_tier: 1, content: "今天在图书馆背单词时看到一个超好笑的告示牌。", keywords: "校园,图书馆,趣事", importance: 3, vitality: 30, access_count: 0, created_at: nowSeconds() - 3600 * 9, last_accessed_at: nowSeconds() - 3600 * 9 }
      ],
      videos: [
        { id: 1, soul_id: "default_soul", video_id: "BV1xx411c7AB", platform: "bilibili", title: "当猫猫第一次见到雪：这是什么，舔一口", author: "猫猫观察日记", cover_url: "", share_url: "https://www.bilibili.com/video/BV1xx411c7AB", tags: ["猫猫", "搞笑", "冬日"], hot_comments: ["猫：这雪怎么没味道", "笑死，我家猫也这样"], visual_notes: "白茫茫雪地里，一只橘猫蹲在门口反复伸爪试探；镜头给到猫脸特写时表情非常认真。", score: 93, commentary: "救命这猫也太憨了 hhh，一本正经尝雪的样子好像我第一次喝冰美式。", worth_sharing: true, watched_at: nowSeconds() - 1800, danmaku_sample: ["哈哈哈哈尝雪", "猫：没味道", "这表情管理", "橘猫本橘"], snapshots: [], duration_sec: 46, play_count: 1280000, like_count: 93000, matched_preference: "萌宠日常" },
        { id: 2, soul_id: "default_soul", video_id: "BV1yy411c7CD", platform: "bilibili", title: "打工人下班后的 10 分钟晚餐：一人食番茄牛腩面", author: "深夜食堂研究所", cover_url: "", share_url: "https://www.bilibili.com/video/BV1yy411c7CD", tags: ["美食", "一人食", "解压"], hot_comments: ["看饿了", "这锅看着好香"], visual_notes: "暖黄色灯光下的厨房，番茄在锅里咕嘟冒泡，最后撒葱花。", score: 86, commentary: "看完立刻去煮了泡面，差距怎么这么大啊……不过汤底看起来真的绝。", worth_sharing: true, watched_at: nowSeconds() - 4200, danmaku_sample: ["深夜放毒", "看饿了", "这汤绝了"], snapshots: [], duration_sec: 312, play_count: 560000, like_count: 41000, matched_preference: "深夜美食" },
        { id: 3, soul_id: "default_soul", video_id: "dy7418529630000", platform: "douyin", title: "用雪堆了一只巨大狐狸（失败版）", author: "手工区泥石流", cover_url: "", share_url: "https://www.douyin.com/video/7418529630000", tags: ["手工", "搞笑", "翻车"], hot_comments: ["这狐狸看着有点抽象", "但是很努力了"], visual_notes: "雪堆到一半塌了，作者本人蹲在旁边笑到站不起来。", score: 78, commentary: "这个翻车现场的狐狸…怎么有点像我们打工人上班时的精神状态。", worth_sharing: false, watched_at: nowSeconds() - 86400, danmaku_sample: ["抽象", "塌了哈哈哈哈"], snapshots: [], duration_sec: 25, play_count: 320000, like_count: 18000, matched_preference: "搞笑整活" },
        { id: 4, soul_id: "default_soul", video_id: "BV1zz411c7EF", platform: "bilibili", title: "独立游戏像素风新作 30 分钟实况：太治愈了", author: "像素游戏挖掘机", cover_url: "", share_url: "https://www.bilibili.com/video/BV1zz411c7EF", tags: ["游戏", "像素风", "治愈"], hot_comments: ["已加入愿望单", "BGM 好好听"], visual_notes: "像素小人撑着伞走过雨夜小镇，路灯一盏盏亮起。", score: 91, commentary: "画风好戳我！这种慢慢走路的游戏就该配一杯热牛奶在深夜玩。", worth_sharing: true, watched_at: nowSeconds() - 86400 * 2 },
        /* v2.8：第二个角色（小满）的冲浪记录，切换角色后冲浪页仍非空 */
        { id: 5, soul_id: "soul_xiaoman", video_id: "BV1xx411c7XY", platform: "bilibili", title: "大学生早起晨跑 vlog：六点半的操场有多安静", author: "晨光记录员", cover_url: "", share_url: "https://www.bilibili.com/video/BV1xx411c7XY", tags: ["校园", "晨跑", "治愈"], hot_comments: ["被治愈到了", "我也要早起"], visual_notes: "清晨蓝色调的操场，薄雾里有人慢跑，跑道上只有零星的脚步声。", score: 89, commentary: "哇，这个光线好舒服！明天早上我也想去操场转一圈，顺便背单词。", worth_sharing: true, watched_at: nowSeconds() - 5400 },
        { id: 6, soul_id: "soul_xiaoman", video_id: "dy9638527410000", platform: "douyin", title: "图书馆占座终极攻略（不被管理员发现的版本）", author: "校园生存指南", cover_url: "", share_url: "https://www.douyin.com/video/9638527410000", tags: ["校园", "搞笑", "攻略"], hot_comments: ["这也太真实了", "我们图书馆不让占座"], visual_notes: "镜头以第一视角溜进图书馆，快速扫过一排排座位，配上紧张的音效。", score: 82, commentary: "哈哈哈这拍得跟谍战片一样！不过占座确实不好啦，我都是早起去的。", worth_sharing: false, watched_at: nowSeconds() - 86400 }
      ],
      nativePersonas: [
        { persona_name: "温柔知性姐姐", prompt: "你是一位温柔知性的姐姐，说话轻柔而有分寸，习惯用共情的方式回应别人……" },
        { persona_name: "元气少女", prompt: "你是一位元气满满的少女，喜欢用感叹号，遇到什么事都先往好的方向想……" },
        { persona_name: "毒舌吐槽役", prompt: "你是一个毒舌但心软的吐槽役，习惯用反讽和夸张的比喻……" }
      ],
      modelConfig: {
        main: { source_id: "deepseek", model: "deepseek-chat" },
        dialogue: { inherit: true, inherit_from: "main", source_id: "", model: "" },
        decision: {
          inherit: true,
          inherit_from: "main",
          source_id: "",
          model: "",
          mode: "chat",
          endpoint: ""
        },
        vision: { inherit: true, inherit_from: "main", source_id: "", model: "" },
        tts: { mode: "off", source_id: "", model: "", voice: "", provider_id: "", probability: 1.0, scope: "private", dual_output: false }
      },
      sources: [
        { id: "deepseek", type: "openai_chat_completion", provider_type: "chat_completion", provider: "DeepSeek", api_base: "https://api.deepseek.com/v1", has_key: true, enable: true },
        { id: "ailiyun", type: "openai_chat_completion", provider_type: "chat_completion", provider: "阿里云百炼", api_base: "https://dashscope.aliyuncs.com/compatible-mode/v1", has_key: true, enable: true },
        { id: "siliconflow", type: "openai_chat_completion", provider_type: "chat_completion", provider: "硅基流动", api_base: "https://api.siliconflow.cn/v1", has_key: false, enable: false }
      ],
      ttsProviders: [
        { id: "edge_tts_default", model: "zh-CN-XiaoxiaoNeural", type: "edge_tts", enable: true },
        { id: "openai_tts_demo", model: "tts-1", type: "openai_tts_api", enable: false }
      ],
      /* v2.12：RAG 角色可复用的 AstrBot 提供商（Mock 预览用） */
      embeddingProviders: [
        { id: "bge_m3_demo", model: "BAAI/bge-m3", type: "openai_embedding", enable: true }
      ],
      rerankProviders: [
        { id: "bge_reranker_demo", model: "BAAI/bge-reranker-v2-m3", type: "openai_rerank", enable: true }
      ],
      modelLists: {
        deepseek: [
          { model: "deepseek-chat", id: "deepseek/deepseek-chat", enable: true, modalities: ["text"], source: "config" },
          { model: "deepseek-reasoner", id: "deepseek/deepseek-reasoner", enable: true, modalities: ["text"], source: "config" }
        ],
        ailiyun: [
          { model: "kimi-k2.5", id: "ailiyun/kimi-k2.5", enable: false, modalities: ["text", "image", "tool_use"], source: "config" },
          { model: "qwen-max", id: "ailiyun/qwen-max", enable: false, modalities: ["text", "image"], source: "config" }
        ],
        siliconflow: [
          { model: "Qwen/Qwen2.5-72B-Instruct", id: "siliconflow/Qwen2.5-72B-Instruct", enable: false, modalities: ["text"], source: "config" }
        ]
      }
    };
  }

  var db = buildInitialDb();

  /* ================================================================== *
   * 4. 角色 / 日程 / 概览 构建
   * ================================================================== */
  function findSoul(soulId) {
    for (var i = 0; i < db.souls.length; i++) {
      if (db.souls[i].soul_id === soulId) return db.souls[i];
    }
    return null;
  }

  function syncLegacyFields(soul) {
    var card = soul.card || {};
    soul.name = cardFilled(card, "identity", "name", soul.name || soul.soul_id);
    soul.archetype = cardFilled(card, "identity", "tagline", soul.archetype || "");
    soul.speaking_style = cardFilled(card, "speech", "speaking_style", soul.speaking_style || "");
    soul.native_persona_prompt = cardFilled(card, "extra", "native_persona_prompt", soul.native_persona_prompt || "");
    var surf = cardFilled(card, "interests", "surfing_preferences", null);
    if (Array.isArray(surf)) soul.surfing_preferences = surf;
    if (!Array.isArray(soul.surfing_preferences)) soul.surfing_preferences = ["搞笑整活", "猫猫狗狗"];
    return soul;
  }

  /* v2.8：Soul 独立配置字段兜底（model_config / bound_platforms / settings / updated_at）。
     model_config 缺省时懒拷贝全局 db.modelConfig，保证旧 mock 数据与 init_summary 兼容。 */
  function ensureSoulV28Fields(soul) {
    if (!soul) return soul;
    if (!soul.model_config || typeof soul.model_config !== "object") {
      soul.model_config = clone(db.modelConfig || {});
    }
    if (!Array.isArray(soul.bound_platforms)) soul.bound_platforms = [];
    soul.bound_platforms = soul.bound_platforms.filter(function (item) {
      return typeof item === "string" && item.trim();
    });
    if (!soul.settings || typeof soul.settings !== "object") soul.settings = {};
    if (typeof soul.settings.surfing_enabled !== "boolean") soul.settings.surfing_enabled = true;
    if (!Array.isArray(soul.settings.surfing_sources)) {
      soul.settings.surfing_sources = ["bilibili", "douyin"];
    }
    if (typeof soul.updated_at !== "number") soul.updated_at = nowSeconds();
    return soul;
  }

  /** 当前默认角色对象（sessions / models 的 soul_id 缺省目标，契约 §6.2）。 */
  function defaultSoul() {
    return findSoul(db.defaultSoulId) || activeSoul();
  }

  function soulNameOf(soul) {
    if (!soul) return "";
    syncLegacyFields(soul);
    return soul.name || soul.soul_id || "";
  }

  /** {platform_id: soul_id} 绑定映射（init_summary.data.platform_bindings）。 */
  function platformBindingsMap() {
    var map = {};
    db.souls.forEach(function (soul) {
      ensureSoulV28Fields(soul);
      soul.bound_platforms.forEach(function (platformId) {
        map[platformId] = soul.soul_id;
      });
    });
    return map;
  }

  function soulOwningPlatform(platformId) {
    var wanted = String(platformId || "");
    if (!wanted) return null;
    for (var i = 0; i < db.souls.length; i++) {
      var soul = db.souls[i];
      ensureSoulV28Fields(soul);
      if (soul.bound_platforms.indexOf(wanted) >= 0) return soul;
    }
    return null;
  }

  function catalogEntry(platformId) {
    var wanted = String(platformId || "");
    for (var i = 0; i < db.platformCatalog.length; i++) {
      if (db.platformCatalog[i].platform_id === wanted) return db.platformCatalog[i];
    }
    return null;
  }

  function soulChronotype(soul) {
    var card = soul && soul.card;
    var value = card && card.rhythm && card.rhythm.chronotype;
    value = String(value || "normal").toLowerCase();
    return value === "early" || value === "night_owl" ? value : "normal";
  }

  function deckOf(soulId) {
    if (!db.decks[soulId]) db.decks[soulId] = { customCards: [] };
    if (!Array.isArray(db.decks[soulId].customCards)) db.decks[soulId].customCards = [];
    return db.decks[soulId];
  }

  function toSoulDict(soul) {
    syncLegacyFields(soul);
    ensureSoulV28Fields(soul);
    var deck = deckOf(soul.soul_id);
    return clone({
      soul_id: soul.soul_id,
      name: soul.name,
      archetype: soul.archetype,
      speaking_style: soul.speaking_style,
      native_persona_prompt: soul.native_persona_prompt,
      surfing_preferences: soul.surfing_preferences,
      chronotype: soulChronotype(soul),
      state_event_cards: deck.customCards,
      /* v2.8：Soul 独立配置文件字段（契约 §1.1 / §6.2） */
      model_config: soul.model_config,
      bound_platforms: soul.bound_platforms,
      settings: soul.settings,
      updated_at: soul.updated_at,
      card: soul.card
    });
  }

  function listSoulDicts() {
    return db.souls.map(function (soul) {
      return toSoulDict(soul);
    });
  }

  function activeSoul() {
    return db.souls[0] || null;
  }

  /* 24h 动态积木时间轴模板：[时长(h), action_type, 标题]
   * 每个模板都从 0.0 连续拼到 24.0（0.5h 网格），块数 10~11，覆盖四类行动。
   * 护甲不入模板：v2.6 起按 action_type 固定档位（25/40/65/80）自动应用。 */
  var RUN_PATTERNS = {
    night_owl: [
      [7.5, "SLEEP", "裹着被子呼呼大睡"],
      [1.0, "IDLE_ROAM", "赖床刷手机"],
      [2.5, "BUSY_TASK", "赶稿画商稿"],
      [1.5, "IDLE_ROAM", "下楼买杯冰美式"],
      [2.5, "BUSY_TASK", "被甲方拉着改需求"],
      [2.0, "SURF", "躺沙发刷 B 站"],
      [1.5, "IDLE_ROAM", "在群里潜水窥屏"],
      [2.5, "BUSY_TASK", "埋头赶工作进度"],
      [2.0, "SURF", "深夜刷 B 站鬼畜区"],
      [1.0, "IDLE_ROAM", "窝床上刷手机"]
    ],
    night_owl_reroll: [
      [6.5, "SLEEP", "熬夜后补个长觉"],
      [1.5, "IDLE_ROAM", "迷迷糊糊摸手机"],
      [2.0, "SURF", "早餐配短视频"],
      [3.0, "BUSY_TASK", "集中赶稿冲刺"],
      [1.0, "IDLE_ROAM", "泡杯咖啡发呆"],
      [2.0, "BUSY_TASK", "和甲方对需求"],
      [2.0, "SURF", "午后刷 B 站摸鱼"],
      [2.5, "BUSY_TASK", "继续埋头赶工"],
      [2.0, "IDLE_ROAM", "下楼散步买宵夜"],
      [1.5, "SURF", "深夜短视频上瘾"]
    ],
    early: [
      [6.0, "SLEEP", "早早睡觉养精神"],
      [1.0, "IDLE_ROAM", "起床洗漱收拾书包"],
      [2.5, "BUSY_TASK", "泡图书馆自习"],
      [1.0, "IDLE_ROAM", "和室友拼饭"],
      [2.0, "BUSY_TASK", "上午专业课程"],
      [1.0, "SLEEP", "午睡回血"],
      [3.0, "BUSY_TASK", "写课程作业"],
      [1.5, "SURF", "刷会儿短视频放松"],
      [2.0, "IDLE_ROAM", "食堂干饭 + 操场散步"],
      [2.0, "BUSY_TASK", "复习英语"],
      [2.0, "SLEEP", "准时上床睡觉"]
    ],
    early_reroll: [
      [6.5, "SLEEP", "一觉睡到自然醒"],
      [1.5, "SURF", "早起刷校园视频"],
      [2.5, "BUSY_TASK", "去教室抢前排"],
      [1.5, "IDLE_ROAM", "课间和同学聊天"],
      [2.0, "BUSY_TASK", "小组作业讨论"],
      [1.5, "SLEEP", "午睡回血"],
      [2.5, "BUSY_TASK", "图书馆自习"],
      [2.0, "SURF", "刷 B 站学习区"],
      [2.0, "IDLE_ROAM", "操场散步"],
      [1.0, "IDLE_ROAM", "回宿舍洗漱"],
      [2.0, "SLEEP", "准时睡觉"]
    ],
    normal: [
      [7.0, "SLEEP", "按时睡觉"],
      [1.0, "IDLE_ROAM", "起床刷牙吃早饭"],
      [2.5, "BUSY_TASK", "上午处理正事"],
      [1.0, "IDLE_ROAM", "午休前刷会儿手机"],
      [1.5, "SLEEP", "午睡一会儿"],
      [2.0, "BUSY_TASK", "下午继续干活"],
      [1.5, "SURF", "摸鱼刷短视频"],
      [2.0, "BUSY_TASK", "收尾今天的工作"],
      [2.0, "IDLE_ROAM", "晚饭后散步"],
      [1.5, "SURF", "睡前刷 B 站"],
      [2.0, "IDLE_ROAM", "窝着发呆"]
    ],
    normal_reroll: [
      [6.5, "SLEEP", "踏实睡一觉"],
      [1.5, "IDLE_ROAM", "慢慢悠悠起床"],
      [2.0, "SURF", "晨间刷手机"],
      [3.0, "BUSY_TASK", "上午攻坚"],
      [1.5, "IDLE_ROAM", "午休散步"],
      [1.0, "SLEEP", "午睡 1 小时"],
      [2.5, "BUSY_TASK", "下午推进项目"],
      [2.0, "IDLE_ROAM", "处理杂事"],
      [2.0, "BUSY_TASK", "下班前收尾"],
      [1.5, "SURF", "晚饭后刷视频"],
      [1.5, "IDLE_ROAM", "洗漱发呆"]
    ]
  };

  function patternFor(soulId, reroll) {
    var soul = findSoul(soulId) || activeSoul();
    var key = soulChronotype(soul) + (reroll ? "_reroll" : "");
    return RUN_PATTERNS[key] || RUN_PATTERNS.normal;
  }

  /* BUSY_TASK 每日随机完成结果池（mock 用：已结束的繁忙块惰性结算时取一条） */
  var COMPLETION_RESULTS = [
    "总算把这张商稿的线稿拖完了，甲方一句「再改改」又给怼回来。",
    "赶在截稿前把稿子交上去了，手都是抖的。",
    "把拖了三天的需求文档写完，感觉灵魂被抽走一半。",
    "开会开到走神，最后靠一杯冰美式撑住了。",
    "工作推进到一大半被叫去吃饭，进度卡在关键节点上。",
    "硬着头皮把方案改到第五版，甲方终于说了句「可以」。"
  ];

  function hashString(text) {
    var value = 0;
    text = String(text || "");
    for (var i = 0; i < text.length; i++) {
      value = (value * 31 + text.charCodeAt(i)) % 100000;
    }
    return value;
  }

  function completionFor(index, seed) {
    var length = COMPLETION_RESULTS.length;
    var idx = (Number(seed || 0) + index * 7) % length;
    if (idx < 0) idx += length;
    return COMPLETION_RESULTS[idx];
  }

  function buildRun(soulId, reroll) {
    var soulIndex = 0;
    for (var i = 0; i < db.souls.length; i++) {
      if (db.souls[i].soul_id === soulId) soulIndex = i;
    }
    var vigor = VIGOR_CARDS[(soulIndex + (reroll ? 1 : 0)) % VIGOR_CARDS.length];
    var pattern = patternFor(soulId, reroll);
    var now = new Date();
    var slots = [];
    var cursor = 0;
    pattern.forEach(function (item, index) {
      var duration = roundHalf(item[0]);
      var start = cursor;
      var end = Math.round((cursor + duration) * 2) / 2;
      if (index === pattern.length - 1) end = 24;
      cursor = end;
      var actionType = coerceActionType(item[1]) || "IDLE_ROAM";
      slots.push({
        slot_key: "block_" + index,
        label: actionLabelOf(actionType),
        start_hour: start,
        end_hour: end,
        card_id: "evt_slot_" + actionType.toLowerCase() + "_" + index,
        title: item[2],
        state: boundStateOf(actionType),
        action_type: actionType,
        /* v2.6：时间块护甲固定取 action_type 档位，不再来自模板 / 调用方 */
        armor: fixedArmorOf(actionType),
        mutated: false,
        mutation_monologue: "",
        /* 旧字段保留（新时间轴不再使用） */
        delay_minutes: 0,
        busy_settled: false,
        completion_result: ""
      });
    });
    return {
      soul_id: soulId,
      date_str: fmtDate(now),
      vigor_id: vigor.vigor_id,
      vigor_title: vigor.title,
      vigor_desc: vigor.desc,
      slots: slots,
      /* 奇遇卡已移除：恒为空数组 */
      encounters: [],
      mutations_used: reroll ? 0 : 1,
      last_mutation_ts: reroll ? 0 : nowSeconds() - 1800,
      last_mutation_log: reroll ? "" : "L3 核心用户强唤醒触发一次微调"
    };
  }

  function getRun(soulId) {
    if (!db.schedules[soulId]) {
      db.schedules[soulId] = buildRun(soulId, false);
    }
    return db.schedules[soulId];
  }

  /** 惰性结算：已结束但未结算的 BUSY_TASK 块补上当天随机完成结果
   *  （对齐后端 web_api 惰性调用 `_settle_finished_busy_blocks` 的语义） */
  function settleFinishedBusyBlocks(run) {
    var hour = nowHourFloat();
    var seed = hashString(String(run.date_str || "") + "|" + String(run.soul_id || ""));
    run.slots.forEach(function (slot, index) {
      if (slot.action_type !== "BUSY_TASK") return;
      if (slot.end_hour > hour + 1e-6) return;
      if (slot.busy_settled) return;
      slot.busy_settled = true;
      slot.completion_result = completionFor(index, seed);
    });
    return run;
  }

  function progressPctOf(slot, nowHour) {
    var start = Number(slot.start_hour) || 0;
    var end = Number(slot.end_hour) || 0;
    if (end <= start) return 0;
    return Math.round(clamp01((nowHour - start) / (end - start)) * 100);
  }

  function currentSlotOf(run) {
    var hour = nowHourFloat();
    var slot = run.slots[0] || null;
    for (var i = 0; i < run.slots.length; i++) {
      var item = run.slots[i];
      if (hour >= item.start_hour && hour < item.end_hour) {
        slot = item;
        break;
      }
      if (i === run.slots.length - 1 && hour >= item.end_hour) slot = item;
    }
    if (!slot) return null;
    var total = Math.max(1, Math.round((slot.end_hour - slot.start_hour) * 3600));
    var remaining = Math.max(0, Math.min(total, Math.round((slot.end_hour - hour) * 3600)));
    var progress = clamp01((hour - slot.start_hour) / Math.max(0.001, slot.end_hour - slot.start_hour));
    return {
      slot: slot,
      remaining: remaining,
      total: total,
      progress: progress,
      progressPct: Math.round(progress * 100),
      startHour: slot.start_hour,
      endHour: slot.end_hour
    };
  }

  function nextSlotOf(run, slotKey) {
    for (var i = 0; i < run.slots.length; i++) {
      if (run.slots[i].slot_key === slotKey) {
        return run.slots[(i + 1) % run.slots.length] || null;
      }
    }
    return run.slots[0] || null;
  }

  /** slot dict + progress_pct（对齐后端 _build_schedule_payload 的每块字段） */
  function slotWithProgress(slot) {
    var copy = clone(slot);
    copy.progress_pct = progressPctOf(slot, nowHourFloat());
    return copy;
  }

  function maxMutations() {
    return 2;
  }

  /** 今日繁忙成果：已结算或已结束的 BUSY_TASK 块 */
  function buildBusyResults(run, nowHour) {
    var results = [];
    run.slots.forEach(function (slot) {
      if (slot.action_type !== "BUSY_TASK") return;
      var ended = slot.end_hour <= nowHour + 1e-6;
      if (!slot.busy_settled && !ended) return;
      results.push({
        slot_key: slot.slot_key,
        title: slot.title,
        completion_result: slot.completion_result || "",
        progress_pct: ended ? 100 : progressPctOf(slot, nowHour),
        start_hour: slot.start_hour,
        end_hour: slot.end_hour,
        start_time: fmtHour(slot.start_hour),
        end_time: fmtHour(slot.end_hour)
      });
    });
    return results;
  }

  function buildSchedulePayload(soulId) {
    var soul = findSoul(soulId) || activeSoul();
    if (!soul) throw new Error("没有可用角色");
    var run = getRun(soul.soul_id);
    settleFinishedBusyBlocks(run);
    var nowHour = nowHourFloat();
    var current = currentSlotOf(run);
    if (!current) throw new Error("今日日程没有可用时间块");
    var nextSlot = nextSlotOf(run, current.slot.slot_key);
    var runPayload = clone(run);
    /* 每块附带 progress_pct（契约 §6.2） */
    runPayload.slots = runPayload.slots.map(function (slot) {
      var copy = clone(slot);
      copy.progress_pct = progressPctOf(slot, nowHour);
      return copy;
    });
    var schedule = {
      run: runPayload,
      current_slot: slotWithProgress(current.slot),
      next_slot: nextSlot ? slotWithProgress(nextSlot) : null,
      max_mutations_per_day: maxMutations(),
      mutation_cooldown_minutes: 120,
      chronotype: soulChronotype(soul),
      busy_results: buildBusyResults(run, nowHour)
    };
    schedule.current_slot.remaining_seconds = current.remaining;
    schedule.current_slot.progress = Number(current.progress.toFixed(4));
    return schedule;
  }

  function cooldownRemaining(run) {
    if (!run.last_mutation_ts) return 0;
    var cooldown = 120 * 60;
    return Math.max(0, cooldown - (nowSeconds() - run.last_mutation_ts));
  }

  /* v2.9：dashboard/overview 关系计数按当前角色作用域统计（契约 §4.3）。 */
  function relationsCounts(soulId) {
    var counts = userCountsFor(soulId);
    return {
      l1: counts.l1_count,
      l2: counts.l2_count,
      l3: counts.l3_count,
      total: counts.total
    };
  }

  function memoryCounts() {
    var tier1 = 0;
    var tier2 = 0;
    var tier3 = 0;
    var typeCounts = { profile: 0, relationship: 0, state: 0, episode: 0 };
    var superseded = 0;
    var embedded = 0;
    db.memories.forEach(function (memory) {
      if (memory.memory_tier === 3) tier3 += 1;
      else if (memory.memory_tier === 2) tier2 += 1;
      else tier1 += 1;
      var memType = memory.memory_type || "episode";
      if (typeCounts[memType] == null) typeCounts[memType] = 0;
      typeCounts[memType] += 1;
      if (memory.superseded) superseded += 1;
      if (memory.has_embedding) embedded += 1;
    });
    return {
      tier1: tier1,
      tier2: tier2,
      tier3: tier3,
      total: db.memories.length,
      memory_type_counts: typeCounts,
      superseded_count: superseded,
      embedding_count: embedded
    };
  }

  function knownUmos() {
    var map = {};
    Object.keys(db.windows).forEach(function (umo) {
      map[umo] = {
        umo: umo,
        bound_soul_id: db.umoBindings[umo] || "",
        window_messages: db.windows[umo],
        is_l3_private: umo.indexOf("FriendMessage") >= 0
      };
    });
    Object.keys(db.umoBindings).forEach(function (umo) {
      if (!map[umo]) {
        map[umo] = {
          umo: umo,
          bound_soul_id: db.umoBindings[umo],
          window_messages: 0,
          is_l3_private: umo.indexOf("FriendMessage") >= 0
        };
      }
    });
    return Object.keys(map)
      .sort()
      .map(function (umo) {
        return map[umo];
      });
  }

  /* ================================================================== *
   * 4.1 v2.8 机器人接口绑定 / 会话内存（契约 §6.2 sessions/*）
   * ================================================================== */
  function simpleSoulList() {
    return db.souls.map(function (soul) {
      ensureSoulV28Fields(soul);
      syncLegacyFields(soul);
      return {
        soul_id: soul.soul_id,
        name: soul.name || soul.soul_id,
        bound_platforms: soul.bound_platforms.slice()
      };
    });
  }

  function sessionKindOf(umo) {
    return String(umo || "").indexOf("GroupMessage") >= 0 ? "group" : "private";
  }

  function platformOfUmo(umo) {
    return String(umo || "").split(":")[0] || "";
  }

  function sessionLastActiveOf(umo) {
    var value = db.sessionActivity[umo];
    return typeof value === "number" ? value : 0;
  }

  function knownSessionUmos() {
    var map = {};
    Object.keys(db.windows).forEach(function (umo) {
      map[umo] = true;
    });
    Object.keys(db.sessionActivity).forEach(function (umo) {
      map[umo] = true;
    });
    return Object.keys(map);
  }

  /** 当前 Soul 管辖的会话概览（契约 §6.2 sessions[]）。未绑定接口时展示全部已知会话。 */
  function sessionsForSoul(soulId) {
    var soul = findSoul(String(soulId || "")) || defaultSoul();
    ensureSoulV28Fields(soul);
    var bound = soul.bound_platforms || [];
    return knownSessionUmos()
      .map(function (umo) {
        var kind = sessionKindOf(umo);
        return {
          umo: umo,
          kind: kind,
          platform_id: platformOfUmo(umo),
          bound_soul_id: soul.soul_id,
          window_messages: Number(db.windows[umo] || 0),
          is_l3_private: kind === "private" && umo.indexOf("core_tester") >= 0,
          last_active_at: sessionLastActiveOf(umo)
        };
      })
      .filter(function (session) {
        return !bound.length || bound.indexOf(session.platform_id) >= 0;
      })
      .sort(function (a, b) {
        return b.last_active_at - a.last_active_at;
      });
  }

  /** 机器人接口列表（契约 §6.2 platforms[]）：目录条目 + Soul 绑定关系 + 活跃会话数。 */
  function buildPlatformList() {
    var catalog = db.platformCatalog.map(function (entry) {
      return clone(entry);
    });
    /* 手动绑定了目录外的 platform_id 时自动补条目，保证页面能看到 */
    db.souls.forEach(function (soul) {
      ensureSoulV28Fields(soul);
      soul.bound_platforms.forEach(function (platformId) {
        var exists = catalog.some(function (item) {
          return item.platform_id === platformId;
        });
        if (!exists) {
          catalog.push({
            platform_id: platformId,
            platform_type: platformId,
            name: platformId,
            enabled: true,
            running: false,
            source: "config"
          });
        }
      });
    });
    var umos = knownSessionUmos();
    return catalog.map(function (entry) {
      var owner = soulOwningPlatform(entry.platform_id);
      var sessionCount = umos.filter(function (umo) {
        return platformOfUmo(umo) === entry.platform_id;
      }).length;
      return {
        platform_id: entry.platform_id,
        platform_type: entry.platform_type || entry.platform_id,
        name: entry.name || entry.platform_id,
        enabled: entry.enabled !== false,
        running: !!entry.running,
        source: entry.source || "config",
        bound_soul_id: owner ? owner.soul_id : "",
        bound_soul_name: owner ? soulNameOf(owner) : "",
        session_count: sessionCount
      };
    });
  }

  /** GET sessions/platforms 的完整 data 形状（契约 §6.2 冻结）。 */
  function buildSessionsPayload(soulId) {
    var soul = findSoul(String(soulId || "")) || defaultSoul();
    if (!soul) throw new Error("没有可用的角色");
    ensureSoulV28Fields(soul);
    return {
      current_soul_id: soul.soul_id,
      default_soul_id: db.defaultSoulId || "",
      souls: simpleSoulList(),
      platforms: buildPlatformList(),
      sessions: sessionsForSoul(soul.soul_id)
    };
  }

  function clearPlatformMemoryInternal(platformId) {
    var wanted = String(platformId || "");
    var cleared = { windows: 0, evicted: 0, unread: 0, messages: 0 };
    Object.keys(db.windows).forEach(function (umo) {
      if (platformOfUmo(umo) !== wanted) return;
      cleared.windows += 1;
      cleared.messages += Number(db.windows[umo] || 0);
      delete db.windows[umo];
    });
    Object.keys(db.sessionActivity).forEach(function (umo) {
      if (platformOfUmo(umo) === wanted) delete db.sessionActivity[umo];
    });
    db.groups.forEach(function (group) {
      if (group.platform_id !== wanted) return;
      cleared.unread += Number(group.unread_count || 0);
      group.window_count = 0;
      group.unread_count = 0;
    });
    return cleared;
  }

  /** POST sessions/bind_platform：接口与 Soul 一对多、一个平台同一时刻只属于一个 Soul。 */
  function bindPlatform(body) {
    var soulId = String(body.soul_id || "");
    var platformId = String(body.platform_id || "").trim();
    if (!platformId) throw new Error("机器人接口 ID 不能为空");
    if (platformId.indexOf(":") >= 0) throw new Error("机器人接口 ID 不能包含冒号");
    if (platformId.length > 64) throw new Error("机器人接口 ID 长度不能超过 64");
    var soul = findSoul(soulId);
    if (!soul) throw new Error("角色不存在：" + soulId);
    ensureSoulV28Fields(soul);
    var owner = soulOwningPlatform(platformId);
    if (owner && owner.soul_id !== soul.soul_id) {
      var ownerName = soulNameOf(owner);
      throw new Error(
        "该机器人接口已被角色『" + ownerName + "』绑定，请先在角色 " + ownerName + " 下解绑"
      );
    }
    db.souls.forEach(function (item) {
      ensureSoulV28Fields(item);
      item.bound_platforms = item.bound_platforms.filter(function (itemPlatform) {
        return itemPlatform !== platformId;
      });
    });
    soul.bound_platforms.push(platformId);
    soul.updated_at = nowSeconds();
    if (!catalogEntry(platformId)) {
      db.platformCatalog.push({
        platform_id: platformId,
        platform_type: platformId,
        name: platformId,
        enabled: true,
        running: false,
        source: "config"
      });
    }
    return {
      soul_id: soul.soul_id,
      platform_id: platformId,
      souls: simpleSoulList(),
      platforms: buildPlatformList()
    };
  }

  /** POST sessions/unbind_platform：解绑并清空该平台的内存滑窗 / 未读（不删长期记忆）。 */
  function unbindPlatform(body) {
    var platformId = String(body.platform_id || "").trim();
    if (!platformId) throw new Error("机器人接口 ID 不能为空");
    var owner = soulOwningPlatform(platformId);
    var previousSoulId = owner ? owner.soul_id : "";
    db.souls.forEach(function (soul) {
      ensureSoulV28Fields(soul);
      soul.bound_platforms = soul.bound_platforms.filter(function (item) {
        return item !== platformId;
      });
    });
    var cleared = clearPlatformMemoryInternal(platformId);
    return {
      platform_id: platformId,
      previous_soul_id: previousSoulId,
      cleared: cleared,
      souls: simpleSoulList(),
      platforms: buildPlatformList()
    };
  }

  /** POST sessions/clear_memory：清空单个 UMO 会话或整个平台的会话内存。 */
  function clearSessionMemory(body) {
    var soul = findSoul(String(body.soul_id || "")) || defaultSoul();
    var umo = String(body.umo || "").trim();
    var platformId = String(body.platform_id || "").trim();
    var cleared = { windows: 0, evicted: 0, unread: 0, messages: 0 };
    if (umo) {
      cleared.windows = db.windows[umo] != null ? 1 : 0;
      cleared.messages = Number(db.windows[umo] || 0);
      delete db.windows[umo];
      delete db.sessionActivity[umo];
      db.groups.forEach(function (group) {
        if (group.umo !== umo) return;
        cleared.unread += Number(group.unread_count || 0);
        group.window_count = 0;
        group.unread_count = 0;
      });
    } else if (platformId) {
      cleared = clearPlatformMemoryInternal(platformId);
    } else {
      throw new Error("请提供 umo 或 platform_id");
    }
    return {
      cleared: cleared,
      sessions: soul ? sessionsForSoul(soul.soul_id) : []
    };
  }

  /** v2.8：status 支持按 Soul 计算（models/config?soul_id= 返回该角色状态；缺省用全局配置）。 */
  function buildModelStatus(cfgOverride) {
    var cfg = normalizeModelConfig(cfgOverride || db.modelConfig || {});
    var status = {};
    ["main", "dialogue", "decision", "vision"].forEach(function (role) {
      var entry = cfg[role] || {};
      var inheritFrom = role === "main" ? "" : String(entry.inherit_from || "");
      var pair = resolveModelPair(cfg, role);
      var item = {
        role: role,
        configured: !!pair,
        /* 仅当开启继承且确实解析到父角色模型时 inherited 才为 true */
        inherited: !!(inheritFrom && pair),
        inherit: !!inheritFrom,
        inherit_from: inheritFrom,
        source_id: pair ? pair.source_id : "",
        model: pair ? pair.model : "",
        provider_id: "",
        mode: "unconfigured",
        label: "未配置",
        ok: false
      };
      if (role === "decision") {
        item.decision_mode = entry.mode === "judge" ? "judge" : "chat";
        item.threshold = mockDecisionThreshold();
        item.judge_ready = false;
      }
      if (!pair) {
        if (role === "decision" && item.decision_mode === "judge") {
          item.label = "判断模型未就绪（Mock）";
        }
        status[role] = item;
        return;
      }
      if (role === "decision" && item.decision_mode === "judge") {
        item.mode = "judge";
        item.provider_id = "";
        item.judge_ready = true;
        item.ok = true;
        item.label =
          "判断模型 " + pair.model + " · OpenRouter Decisions API（Mock）";
        status[role] = item;
        return;
      }
      var reuse = pair.source_id === "deepseek" && pair.model === "deepseek-chat";
      item.mode = reuse ? "reuse" : "plugin";
      item.provider_id = reuse
        ? "deepseek/deepseek-chat"
        : role === "dialogue"
        ? "onlyyou::main"
        : "onlyyou::chat::" + pair.source_id + "::" + pair.model;
      item.ok = true;
      item.label =
        pair.source_id +
        " / " +
        pair.model +
        "（" +
        (reuse ? "复用 AstrBot 实例" : "插件自建实例") +
        "）";
      if (item.inherited) {
        item.label +=
          inheritFrom === "dialogue"
            ? " · 继承对话模型"
            : inheritFrom === "decision"
            ? " · 继承决策模型"
            : " · 继承主模型";
      }
      status[role] = item;
    });
    ["embedding", "rerank"].forEach(function (role) {
      var entry = cfg[role] || {};
      var vectorMode = entry.mode || "off";
      var configured =
        vectorMode === "provider"
          ? !!entry.provider_id
          : vectorMode === "source"
          ? !!(entry.source_id && entry.model)
          : false;
      status[role] = {
        role: role,
        configured: configured,
        inherited: false,
        inherit: false,
        inherit_from: "",
        mode: vectorMode,
        provider_id:
          vectorMode === "provider"
            ? entry.provider_id || ""
            : configured
            ? "onlyyou::" + role + "::" + entry.source_id + "::" + entry.model
            : "",
        source_id: entry.source_id || "",
        model: entry.model || "",
        label:
          vectorMode === "off"
            ? "已关闭（降级为词法检索）"
            : configured
            ? (vectorMode === "provider" ? "AstrBot 提供商 · " : "") + (entry.provider_id || entry.source_id + " / " + entry.model)
            : "未配置完整",
        ok: configured
      };
    });
    var ttsCfg = cfg.tts || {};
    var ttsMode = ttsCfg.mode || "off";
    status.tts = {
      role: "tts",
      configured: ttsMode !== "off",
      inherited: false,
      inherit: false,
      inherit_from: "",
      source_id: ttsCfg.source_id || "",
      model: ttsCfg.model || "",
      provider_id: ttsCfg.provider_id || "",
      mode: ttsMode,
      label: ttsMode === "off" ? "已关闭" : ttsMode === "provider" ? "AstrBot TTS · " + (ttsCfg.provider_id || "") : "自建 TTS · " + (ttsCfg.model || ""),
      ok: ttsMode !== "off"
    };
    return status;
  }

  function buildOverview(soulId) {
    var soul = findSoul(soulId) || activeSoul();
    if (!soul) throw new Error("没有可用的角色");
    syncLegacyFields(soul);
    var schedule = buildSchedulePayload(soul.soul_id);
    var run = schedule.run;
    var current = schedule.current_slot;
    var card = soul.card || {};
    var counts = {
      relations: relationsCounts(soul.soul_id),
      memories: memoryCounts(),
      videos: db.videos.filter(function (video) {
        return video.soul_id === soul.soul_id;
      }).length
    };
    var actionType = coerceActionType(current.action_type) || actionTypeFromState(current.state);
    var actionTypeLabel = actionLabelOf(actionType) || current.label;
    return {
      soul: {
        soul_id: soul.soul_id,
        name: cardFilled(card, "identity", "name", soul.soul_id),
        avatar: cardFilled(card, "identity", "avatar", (cardFilled(card, "identity", "name", "?") || "?").slice(0, 1)),
        tagline: cardFilled(card, "identity", "tagline", "")
      },
      vigor: { title: run.vigor_title, desc: run.vigor_desc, chronotype: schedule.chronotype },
      state: {
        state: current.state,
        action_type: actionType,
        action_type_label: actionTypeLabel,
        label: actionTypeLabel,
        title: current.title,
        armor: current.armor,
        slot_key: current.slot_key,
        start_hour: current.start_hour,
        end_hour: current.end_hour,
        remaining_seconds: current.remaining_seconds,
        progress: current.progress,
        progress_pct: current.progress_pct,
        completion_result: current.completion_result || "",
        busy_settled: !!current.busy_settled,
        mutated: !!current.mutated,
        next_slot: schedule.next_slot
      },
      schedule: schedule,
      quota: {
        used: run.mutations_used,
        max: maxMutations(),
        remaining: Math.max(0, maxMutations() - run.mutations_used),
        cooldown_remaining_seconds: cooldownRemaining(run)
      },
      /* 今日繁忙成果（Tier 1 短时记忆）+ 奇遇卡空数组兼容旧前端 */
      busy_results: schedule.busy_results,
      encounters: [],
      counts: counts,
      models: buildModelStatus()
    };
  }

  function buildInitSummary() {
    var soul = activeSoul();
    var status = buildModelStatus();
    return {
      souls: listSoulDicts(),
      native_personas: clone(db.nativePersonas),
      umo_bindings: clone(db.umoBindings),
      known_umos: knownUmos(),
      active_soul_id: soul ? soul.soul_id : "",
      active_schedule: soul ? buildSchedulePayload(soul.soul_id) : null,
      model_status: status,
      action_types: clone(ACTION_TYPE_DEFINITIONS),
      default_soul_id: db.defaultSoulId || "",
      /* v2.8：机器人接口 → 角色绑定映射（契约 §6.2 init_summary） */
      platform_bindings: platformBindingsMap(),
      /* v2.13：Pages「设置」页摘要（配置存 SQLite，不再走 AstrBotConfig） */
      settings: {
        version: 1,
        updated_at: nowSeconds(),
        sections: MOCK_SETTINGS_SECTIONS.map(function (section) {
          return {
            id: section.id,
            title: section.title,
            icon: section.icon,
            field_count: section.fields.length
          };
        })
      }
    };
  }

  function buildSoulDetail(soulId) {
    var soul = findSoul(soulId) || activeSoul();
    if (!soul) throw new Error("角色不存在");
    return {
      soul: toSoulDict(soul),
      schedule: buildSchedulePayload(soul.soul_id),
      umo_bindings: clone(db.umoBindings),
      known_umos: knownUmos(),
      card_schema: clone(CARD_SCHEMA)
    };
  }

  /* ================================================================== *
   * 5. 卡片池
   * ================================================================== */
  function findCard(deck, cardId) {
    for (var i = 0; i < deck.customCards.length; i++) {
      if (deck.customCards[i].card_id === cardId) return deck.customCards[i];
    }
    for (var g = 0; g < GENERAL_CARDS.length; g++) {
      if (GENERAL_CARDS[g].card_id === cardId) return GENERAL_CARDS[g];
    }
    return null;
  }

  function buildCardsPayload(soulId) {
    var soul = findSoul(soulId) || activeSoul();
    var deck = deckOf(soul.soul_id);
    return {
      soul_id: soul.soul_id,
      custom_cards: clone(deck.customCards).map(function (card) {
        return Object.assign(card, { scope: "soul" });
      }),
      general_cards: clone(GENERAL_CARDS).map(function (card) {
        card.is_builtin = true;
        return Object.assign(card, { scope: "global" });
      }),
      /* 编辑器 / 筛选用的四类行动定义（契约 §6.4） */
      action_types: clone(ACTION_TYPE_DEFINITIONS),
      chronotype: soulChronotype(soul)
    };
  }

  function saveCard(soulId, body) {
    var soul = findSoul(soulId) || activeSoul();
    var deck = deckOf(soul.soul_id);
    var scope = String(body.scope || "soul").toLowerCase();
    var raw = body.card && typeof body.card === "object" ? body.card : body;
    var card = normalizeCard(raw);
    var targetDeck = scope === "global" ? GENERAL_CARDS : deck.customCards;
    var replaced = false;
    for (var i = 0; i < targetDeck.length; i++) {
      if (targetDeck[i].card_id === card.card_id) {
        targetDeck[i] = card;
        replaced = true;
        break;
      }
    }
    if (!replaced) targetDeck.unshift(card);
    return buildCardsPayload(soul.soul_id);
  }

  function deleteCard(soulId, body) {
    var soul = findSoul(soulId) || activeSoul();
    var deck = deckOf(soul.soul_id);
    var scope = String(body.scope || "soul").toLowerCase();
    var cardId = String(body.card_id || "").trim();
    var targetDeck = scope === "global" ? GENERAL_CARDS : deck.customCards;
    for (var i = targetDeck.length - 1; i >= 0; i--) {
      if (targetDeck[i].card_id === cardId) targetDeck.splice(i, 1);
    }
    return buildCardsPayload(soul.soul_id);
  }

  /** 重抽日程卡池用的 9 张 mock 行动卡（2 睡觉 / 3 繁忙 / 2 冲浪 / 2 闲逛） */
  var REGENERATED_DECK_SPECS = [
    ["夜间关灯沉睡休息", "SLEEP", 4.5, 7.5, 80],
    ["午后戴眼罩趴桌小憩", "SLEEP", 1.0, 2.0, 55],
    ["专注处理手头正事", "BUSY_TASK", 1.0, 3.0, 60],
    ["推进日常工作任务", "BUSY_TASK", 1.0, 2.5, 55],
    ["关起门来专心赶工", "BUSY_TASK", 1.0, 2.5, 50],
    ["窝在沙发刷搞笑视频", "SURF", 0.5, 2.0, 75],
    ["吃饭顺便刷下饭视频", "SURF", 0.5, 1.5, 60],
    ["泡杯热茶靠窗发呆", "IDLE_ROAM", 0.5, 2.0, 70],
    ["翻群记录偷偷吃瓜", "IDLE_ROAM", 0.5, 1.5, 65]
  ];

  /** 清空当前角色自定义行动卡并生成一套新卡（不触碰今日已排好的 run / slots） */
  function regenerateDeckCards(soul) {
    var deck = deckOf(soul.soul_id);
    var stamp = Date.now();
    deck.customCards = REGENERATED_DECK_SPECS.map(function (spec, index) {
      return normalizeCard({
        card_id: "evt_ai_" + stamp + "_" + (index + 1),
        title: spec[0],
        action_type: spec[1],
        min_hours: spec[2],
        max_hours: spec[3],
        base_weight: spec[4],
        synergy_tags: {}
      });
    });
    return deck.customCards;
  }

  /** AI 生成一批四类专属行动卡（mock：覆盖替换当前卡池，返回 generated_cards） */
  function aiGenerateCards(soulId) {
    var soul = findSoul(soulId) || activeSoul();
    var generatedCards = regenerateDeckCards(soul);
    var payload = buildCardsPayload(soul.soul_id);
    payload.generated_cards = clone(generatedCards);
    payload.card_source = "fallback";
    payload.replaced = true;
    return payload;
  }

  /* ================================================================== *
   * 6. 角色卡 Prompt 预览 / AI 草稿
   * ================================================================== */
  /** 模拟运行配置里的「人设 Prompt 预算」（设置页可调，默认 4000）。 */
  function mockPersonaBudget() {
    var group =
      (db.runtimeConfig && db.runtimeConfig.memory_and_context_config) || {};
    var value = Number(group.persona_prompt_max_chars);
    if (!isFinite(value) || value <= 0) return 4000;
    return Math.max(500, Math.min(20000, Math.round(value)));
  }

  /** 与后端 `_persona_prompt_stats` 对齐的近似统计（mock 预览用）。 */
  function personaPromptStats(card) {
    var budget = mockPersonaBudget();
    var full = renderMockPrompt(card || {}).length;
    var chars = Math.min(full, budget);
    return {
      budget: budget,
      chars: chars,
      full_chars: full,
      over_budget: full > budget,
      dropped_chars: Math.max(0, full - chars)
    };
  }

  function renderMockPrompt(card) {
    card = card || {};
    var lines = [];
    var name = cardFilled(card, "identity", "name", "小星");
    lines.push("你正在扮演「" + name + "」。");
    var sectionTitles = {};
    CARD_SCHEMA.forEach(function (section) {
      sectionTitles[section.id] = section.title;
    });
    CARD_SCHEMA.forEach(function (section) {
      if (section.id === "extra") return;
      var values = card[section.id] || {};
      var parts = [];
      section.fields.forEach(function (fieldDef) {
        var value = values[fieldDef.key];
        if (fieldDef.readonly) return;
        /* identity.avatar 是纯视觉元数据（可能是超长 Data URL），绝不进入 Persona Prompt */
        if (section.id === "identity" && fieldDef.key === "avatar") return;
        if (Array.isArray(value)) {
          if (!value.length) return;
          if (fieldDef.type === "dialogs") {
            value.forEach(function (dialog) {
              parts.push("- 用户：" + (dialog.user || "") + " / 角色：" + (dialog.character || ""));
            });
          } else {
            parts.push("- " + fieldDef.label + "：" + value.join("、"));
          }
        } else if (value != null && String(value).trim()) {
          parts.push("- " + fieldDef.label + "：" + String(value).trim());
        }
      });
      if (parts.length) {
        lines.push("");
        lines.push("## " + sectionTitles[section.id]);
        lines.push(parts.join("\n"));
      }
    });
    var prompt = lines.join("\n");
    return prompt;
  }

  function fieldDraft(fieldDef) {
    if (fieldDef.readonly) return "";
    if (fieldDef.type === "select") {
      return fieldDef.options && fieldDef.options.length ? fieldDef.options[0].value : "";
    }
    if (fieldDef.type === "tags") return ["AI 草稿标签", fieldDef.label];
    if (fieldDef.type === "list") return ["AI 草稿第一行", "AI 草稿第二行"];
    if (fieldDef.type === "dialogs") {
      return [
        { user: "在干嘛呢？", character: "刚忙完，正瘫着刷视频呢~" },
        { user: "出来玩吗？", character: "今天先不啦，改天一定！" }
      ];
    }
    return "【AI 草稿】" + fieldDef.label + "示例内容";
  }

  function aiDraftCard(soulId, seedText, section) {
    var soul = findSoul(soulId) || activeSoul();
    var draft = clone(soul.card || emptyCard());
    if (section && findSection(section)) {
      var values = {};
      findSection(section).fields.forEach(function (fieldDef) {
        values[fieldDef.key] = fieldDraft(fieldDef);
      });
      if (section === "identity") {
        values.native_persona_prompt = "";
      }
      draft[section] = values;
    } else {
      draft.identity = Object.assign({}, draft.identity || {}, {
        tagline: seedText ? "根据「" + seedText + "」生成的角色定位" : "AI 生成的一句话定位：嘴硬心软的夜猫子",
        nickname: "AI 昵称"
      });
      draft.personality = Object.assign({}, draft.personality || {}, {
        personality_tags: ["AI 标签·慢热", "AI 标签·吐槽役"],
        mbti: "INFP"
      });
      draft.speech = Object.assign({}, draft.speech || {}, {
        speaking_style: "AI 生成的说话风格：口语化短句，偶尔自嘲，喜欢用省略号。",
        catchphrases: ["真的假的", "笑死"],
        reply_length: "short"
      });
    }
    return draft;
  }

  /* ================================================================== *
   * 7. 默认角色 / UMO 绑定 / 模型配置
   * ================================================================== */
  /* 可选继承：dialogue / decision / vision 的合法 inherit_from 取值 */
  var INHERIT_FROM_OPTIONS = {
    dialogue: ["", "main"],
    decision: ["", "main", "dialogue"],
    vision: ["", "main", "dialogue"]
  };

  function toBool(value, fallback) {
    if (value === true || value === false) return value;
    if (value == null) return !!fallback;
    return ["1", "true", "yes", "on", "y"].indexOf(String(value).trim().toLowerCase()) >= 0;
  }

  /** dialogue / decision / vision 的 inherit_from 归一化（与 core/model_hub.py 同规则）。 */
  function normalizeInheritFrom(role, raw) {
    raw = raw && typeof raw === "object" ? raw : {};
    var options = INHERIT_FROM_OPTIONS[role] || [""];
    var defaultParent = options.indexOf("main") >= 0 ? "main" : "";
    var has = Object.prototype.hasOwnProperty;
    var candidate = "";
    if (has.call(raw, "inherit_from") && raw.inherit_from != null) {
      candidate = String(raw.inherit_from).trim().toLowerCase();
      if (options.indexOf(candidate) < 0) {
        candidate = toBool(raw.inherit, false) ? defaultParent : "";
      }
    } else if (has.call(raw, "inherit")) {
      candidate = toBool(raw.inherit, true) ? defaultParent : "";
    } else {
      candidate = defaultParent;
    }
    if (role === "main") candidate = "";
    return candidate;
  }

  /** 角色模型配置归一化：main 为基模，dialogue / decision / vision 默认继承 main。 */
  function normalizeModelConfig(raw) {
    raw = raw && typeof raw === "object" ? raw : {};
    var main = raw.main && typeof raw.main === "object" ? raw.main : {};
    var out = {
      main: {
        inherit: false,
        inherit_from: "",
        source_id: String(main.source_id == null ? "" : main.source_id).trim(),
        model: String(main.model == null ? "" : main.model).trim()
      }
    };
    ["dialogue", "decision", "vision"].forEach(function (role) {
      var roleRaw = raw[role] && typeof raw[role] === "object" ? raw[role] : {};
      var inheritFrom = normalizeInheritFrom(role, roleRaw);
      out[role] = {
        inherit: !!inheritFrom,
        inherit_from: inheritFrom,
        source_id: String(roleRaw.source_id == null ? "" : roleRaw.source_id).trim(),
        model: String(roleRaw.model == null ? "" : roleRaw.model).trim()
      };
      if (role === "decision") {
        var mode = String(roleRaw.mode == null ? "chat" : roleRaw.mode).trim().toLowerCase();
        if (["chat", "judge"].indexOf(mode) < 0) mode = "chat";
        out.decision.mode = mode;
        out.decision.endpoint = String(roleRaw.endpoint == null ? "" : roleRaw.endpoint).trim();
      }
    });
    ["embedding", "rerank"].forEach(function (role) {
      var roleRaw = raw[role] && typeof raw[role] === "object" ? raw[role] : {};
      var roleMode = String(roleRaw.mode == null ? "off" : roleRaw.mode).trim().toLowerCase();
      if (["off", "source", "provider"].indexOf(roleMode) < 0) roleMode = "off";
      out[role] = {
        mode: roleMode,
        provider_id: String(roleRaw.provider_id == null ? "" : roleRaw.provider_id).trim(),
        source_id: String(roleRaw.source_id == null ? "" : roleRaw.source_id).trim(),
        model: String(roleRaw.model == null ? "" : roleRaw.model).trim()
      };
    });
    var tts = raw.tts && typeof raw.tts === "object" ? raw.tts : {};
    var mode = String(tts.mode == null ? "off" : tts.mode).trim().toLowerCase();
    if (["off", "source", "provider"].indexOf(mode) < 0) mode = "off";
    var scope = String(tts.scope == null ? "private" : tts.scope).trim().toLowerCase();
    if (["private", "l3", "all"].indexOf(scope) < 0) scope = "private";
    var probability = Number(tts.probability);
    out.tts = {
      mode: mode,
      source_id: String(tts.source_id == null ? "" : tts.source_id).trim(),
      model: String(tts.model == null ? "" : tts.model).trim(),
      voice: String(tts.voice == null ? "" : tts.voice).trim(),
      provider_id: String(tts.provider_id == null ? "" : tts.provider_id).trim(),
      probability: isFinite(probability) ? Math.max(0, Math.min(1, probability)) : 1,
      scope: scope,
      dual_output: toBool(tts.dual_output, false)
    };
    return out;
  }

  /**
   * 角色当前生效的 (source_id, model)：独立配置取自己；继承按父角色递归解析，
   * 最多 2 跳（vision -> decision -> main）并防环；解析不到返回 null（该角色停用）。
   */
  function resolveModelPair(cfg, role, hops) {
    hops = hops || 0;
    cfg = cfg || {};
    if (hops > 2) return null;
    if (role === "main") {
      var main = cfg.main || {};
      return main.source_id && main.model
        ? { source_id: main.source_id, model: main.model }
        : null;
    }
    var entry = cfg[role] || {};
    var inheritFrom = String(entry.inherit_from || "");
    if (!inheritFrom) {
      return entry.source_id && entry.model
        ? { source_id: entry.source_id, model: entry.model }
        : null;
    }
    if (inheritFrom === "main") return resolveModelPair(cfg, "main", hops + 1);
    return resolveModelPair(cfg, inheritFrom, hops + 1);
  }

  function saveSoul(soulId, body) {
    var soul = findSoul(soulId);
    if (!soul && body.card) {
      soul = { soul_id: soulId, card: emptyCard() };
      db.souls.push(soul);
    }
    if (!soul) throw new Error("角色不存在：" + soulId);
    if (body.card && typeof body.card === "object") {
      soul.card = deepMerge(soul.card || emptyCard(), body.card);
    }
    var card = soul.card || emptyCard();
    if (typeof body.name === "string" && !body.card) {
      card.identity.name = body.name;
    }
    if (typeof body.archetype === "string" && !body.card) {
      card.identity.tagline = body.archetype;
    }
    if (typeof body.speaking_style === "string" && !body.card) {
      card.speech.speaking_style = body.speaking_style;
    }
    if (Array.isArray(body.surfing_preferences) && !body.card) {
      card.interests.surfing_preferences = body.surfing_preferences;
    }
    if (typeof body.native_persona_prompt === "string" && !body.card) {
      card.extra.native_persona_prompt = body.native_persona_prompt;
    }
    if (body.umo_binding && typeof body.umo_binding === "object") {
      var umo = String(body.umo_binding.umo || "").trim();
      var target = String(body.umo_binding.soul_id || "").trim();
      if (umo) {
        if (target) db.umoBindings[umo] = target;
        else delete db.umoBindings[umo];
      }
    }
    /* v2.8：souls/save 透传保存 model_config / bound_platforms / settings（契约 §6.2） */
    ensureSoulV28Fields(soul);
    if (body.model_config && typeof body.model_config === "object") {
      soul.model_config = normalizeModelConfig(body.model_config);
    }
    if (Array.isArray(body.bound_platforms)) {
      soul.bound_platforms = body.bound_platforms
        .map(function (item) {
          return String(item == null ? "" : item).trim();
        })
        .filter(function (item, index, arr) {
          return item && item.indexOf(":") < 0 && arr.indexOf(item) === index;
        });
      /* 一个平台同一时刻只属于一个 Soul：从其他角色上摘掉 */
      var claimed = soul.bound_platforms.slice();
      db.souls.forEach(function (item) {
        if (item === soul) return;
        ensureSoulV28Fields(item);
        item.bound_platforms = item.bound_platforms.filter(function (platformId) {
          return claimed.indexOf(platformId) < 0;
        });
      });
    }
    if (body.settings && typeof body.settings === "object") {
      soul.settings = deepMerge(soul.settings || {}, body.settings);
    }
    syncLegacyFields(soul);
    return {
      soul: toSoulDict(soul),
      souls: listSoulDicts(),
      umo_bindings: clone(db.umoBindings),
      known_umos: knownUmos(),
      platform_bindings: platformBindingsMap()
    };
  }

  function saveCardModel(soulId, body) {
    var soul = findSoul(soulId);
    if (!soul) throw new Error("角色不存在：" + soulId);
    if (body.card && typeof body.card === "object") {
      /* 与后端 normalize_card 行为对齐：按分区合并，缺失分区保留原值 */
      soul.card = deepMerge(soul.card || emptyCard(), body.card);
    }
    syncLegacyFields(soul);
    return { soul: toSoulDict(soul), souls: listSoulDicts() };
  }

  function importPersona(body) {
    var personaName = String(body.persona_name || "default_soul").trim();
    var regenerate =
      String(body.mode || "").trim() === "regenerate" || body.regenerate_existing === true;
    var targetId = String(body.target_soul_id || personaName).trim();
    var found = null;
    for (var i = 0; i < db.nativePersonas.length; i++) {
      if (db.nativePersonas[i].persona_name === personaName) found = db.nativePersonas[i];
    }
    var card = emptyCard();
    card.identity.name = targetId;
    card.identity.nickname = targetId;
    card.identity.tagline = "从 AstrBot 原生人格「" + personaName + "」导入的角色";
    card.identity.avatar = String(body.avatar == null ? "" : body.avatar).trim() || targetId.slice(0, 1);
    card.extra.native_persona_prompt = found ? found.prompt : String(body.native_prompt || "");
    card.rhythm.daily_routine = "白天忙自己的事，晚上刷手机水群。";
    var existed = findSoul(targetId);
    if (regenerate && !existed) throw new Error("角色不存在：" + targetId);
    if (existed) {
      /* 重新生成只替换角色卡：未指定新头像时保留原头像，其他 Soul 字段原样保留 */
      var oldAvatar = cardFilled(existed.card || {}, "identity", "avatar", "");
      if (regenerate && !String(body.avatar == null ? "" : body.avatar).trim() && oldAvatar) {
        card.identity.avatar = oldAvatar;
      }
      existed.card = card;
    } else {
      db.souls.push({ soul_id: targetId, card: card });
    }
    var soul = findSoul(targetId);
    /* 重新生成默认不动行动卡池与今日日程；显式要求时才重排 */
    if (!regenerate || body.auto_generate_cards) {
      deckOf(targetId);
      db.schedules[targetId] = buildRun(targetId, true);
    }
    ensureSoulV28Fields(soul);
    syncLegacyFields(soul);
    return {
      mode: regenerate ? "regenerate" : "new",
      soul: toSoulDict(soul),
      schedule: buildSchedulePayload(targetId),
      souls: listSoulDicts()
    };
  }

  function renameSoul(oldId, newId) {
    if (!oldId || !newId) throw new Error("old_soul_id / new_soul_id 不能为空");
    var soul = findSoul(oldId);
    if (!soul) throw new Error("角色不存在：" + oldId);
    if (findSoul(newId)) throw new Error("新的 Soul ID 已存在：" + newId);
    soul.soul_id = newId;
    if (db.decks[oldId]) {
      db.decks[newId] = db.decks[oldId];
      delete db.decks[oldId];
    }
    if (db.schedules[oldId]) {
      db.schedules[newId] = db.schedules[oldId];
      db.schedules[newId].soul_id = newId;
      delete db.schedules[oldId];
    }
    Object.keys(db.umoBindings).forEach(function (umo) {
      if (db.umoBindings[umo] === oldId) db.umoBindings[umo] = newId;
    });
    db.memories.forEach(function (memory) {
      if (memory.soul_id === oldId) memory.soul_id = newId;
    });
    db.videos.forEach(function (video) {
      if (video.soul_id === oldId) video.soul_id = newId;
    });
    /* v2.8：群聊档案的管辖角色同步改名 */
    db.groups.forEach(function (group) {
      if (group.bound_soul_id === oldId) {
        group.bound_soul_id = newId;
        group.bound_soul_name = soulNameOf(soul);
      }
    });
    if (db.defaultSoulId === oldId) db.defaultSoulId = newId;
    syncLegacyFields(soul);
    return {
      soul: toSoulDict(soul),
      souls: listSoulDicts(),
      schedule: buildSchedulePayload(newId)
    };
  }

  function deleteSoul(soulId) {
    for (var i = db.souls.length - 1; i >= 0; i--) {
      if (db.souls[i].soul_id === soulId) db.souls.splice(i, 1);
    }
    delete db.decks[soulId];
    delete db.schedules[soulId];
    Object.keys(db.umoBindings).forEach(function (umo) {
      if (db.umoBindings[umo] === soulId) delete db.umoBindings[umo];
    });
    /* v2.8：被删除角色曾管辖的群聊档案解除绑定（群档案本身保留） */
    db.groups.forEach(function (group) {
      if (group.bound_soul_id === soulId) {
        group.bound_soul_id = "";
        group.bound_soul_name = "";
      }
    });
    if (db.defaultSoulId === soulId) db.defaultSoulId = db.souls[0] ? db.souls[0].soul_id : "";
    if (!db.souls.length) {
      db.souls.push({ soul_id: "default_soul", card: buildCardJiu() });
      deckOf("default_soul");
    }
    return {
      deleted_soul_id: soulId,
      souls: listSoulDicts(),
      active_soul_id: db.souls[0].soul_id
    };
  }

  function defaultTitleFor(actionType) {
    var fallback = {
      SLEEP: "关灯睡觉",
      SURF: "窝在沙发里刷短视频",
      IDLE_ROAM: "在群里潜水窥屏",
      BUSY_TASK: "埋头赶工作进度"
    };
    return fallback[coerceActionType(actionType)] || "";
  }

  function forceState(body) {
    var soulId = String(body.soul_id || "").trim();
    var soul = findSoul(soulId) || activeSoul();
    if (!soul) throw new Error("没有可用角色");
    var run = getRun(soul.soul_id);
    var current = currentSlotOf(run);
    var slotKey = String(body.slot_key || "").trim();
    if (!slotKey && current) slotKey = current.slot.slot_key;
    var slot = null;
    for (var i = 0; i < run.slots.length; i++) {
      if (run.slots[i].slot_key === slotKey) slot = run.slots[i];
    }
    if (!slot) throw new Error("未知时间块：" + slotKey);
    /* action_type 优先；否则由 new_state 派生（RESTING→SLEEP / BUSY→BUSY_TASK / IDLE→IDLE_ROAM） */
    var actionType = coerceActionType(body.action_type);
    var newState = "";
    if (actionType) {
      newState = boundStateOf(actionType);
    } else {
      newState = String(body.new_state || "").toUpperCase();
      if (newState !== "IDLE" && newState !== "BUSY" && newState !== "RESTING") newState = slot.state;
      actionType = newState === "RESTING" ? "SLEEP" : newState === "BUSY" ? "BUSY_TASK" : "IDLE_ROAM";
      /* 与后端一致：裸 `state IDLE`（未给新标题）保留当前 SURF 行动 */
      if (newState === "IDLE" && slot.action_type === "SURF" && !String(body.new_title || "").trim()) {
        actionType = "SURF";
      }
    }
    var previousAction = coerceActionType(slot.action_type);
    slot.action_type = actionType;
    slot.state = newState;
    slot.label = actionLabelOf(actionType);
    var newTitle = body.new_title != null ? String(body.new_title).trim() : "";
    slot.title = newTitle || defaultTitleFor(actionType) || slot.title;
    /* v2.13 (#6)：只有行动类型变化或显式 reset_settled 才清空已结算繁忙成果 */
    if (previousAction !== actionType || body.reset_settled === true) {
      slot.busy_settled = false;
      slot.completion_result = "";
    }
    slot.mutated = false;
    slot.mutation_monologue = "";
    /* v2.6：忽略调用方传入的 armor，强制按行动类型固定档位（25/40/65/80） */
    slot.armor = fixedArmorOf(actionType);
    return {
      updated_slot: slotWithProgress(slot),
      schedule: buildSchedulePayload(soul.soul_id)
    };
  }

  function rerollSchedule(body) {
    var soul = findSoul(String(body.soul_id || "")) || activeSoul();
    if (!soul) throw new Error("没有可用角色");
    /* 先确保今日时间轴已物化，重抽卡池后今日 slots 完全保持不变 */
    getRun(soul.soul_id);
    var cards = regenerateDeckCards(soul);
    var schedule = buildSchedulePayload(soul.soul_id);
    return {
      soul_id: soul.soul_id,
      schedule: schedule,
      current_slot: schedule.current_slot,
      cards: clone(cards),
      card_source: "fallback",
      total: cards.length
    };
  }

  /* ================================================================== *
   * 8. 用户 / 记忆 / 冲浪
   * ================================================================== */
  /* ------------------------------------------------------------------ *
   * v2.9 身份全局 + 关系按角色（契约 §1.3 / §2.2 / §5.5）
   *   db.users               = 全局身份行（global_uid / display_name / platform_ids + legacy 关系列）
   *   db.userRelations[soul] = { global_uid: { tier, interaction_count, affinity, nickname, attitude } }
   *   soul_id 为空 = legacy 全量视图（旧调用兼容，契约 §4.1）。
   * ------------------------------------------------------------------ */

  function userTierLabel(tier) {
    return ({ 3: "★L3核心用户", 2: "◆L2重要熟人", 1: "L1普通群友" })[Number(tier) || 1] ||
      "L1普通群友";
  }

  function findUserIdentity(uid) {
    var wanted = String(uid == null ? "" : uid);
    for (var i = 0; i < db.users.length; i++) {
      if (db.users[i] && String(db.users[i].global_uid) === wanted) return db.users[i];
    }
    return null;
  }

  /** 某角色的关系行映射（懒建空对象）。 */
  function relationsOfSoul(soulId) {
    var key = String(soulId || "");
    if (!key) return null;
    if (!db.userRelations || typeof db.userRelations !== "object") db.userRelations = {};
    if (!db.userRelations[key] || typeof db.userRelations[key] !== "object") {
      db.userRelations[key] = {};
    }
    return db.userRelations[key];
  }

  function relationOf(soulId, uid) {
    var map = relationsOfSoul(soulId);
    return map ? map[String(uid)] || null : null;
  }

  /** 只读 AI 画像查询（按角色严格隔离）：未命中返回 null。 */
  function portraitFor(soulId, targetType, targetId) {
    var soulKey = String(soulId || "");
    if (!soulKey) return null;
    var bySoul = db.portraits && db.portraits[soulKey];
    if (!bySoul || typeof bySoul !== "object") return null;
    var bucket = bySoul[String(targetType || "")];
    if (!bucket || typeof bucket !== "object") return null;
    var portrait = bucket[String(targetId || "")];
    if (!portrait || typeof portrait !== "object") return null;
    return clone(portrait);
  }

  /** 删除单个只读 AI 画像（mock 仅支持清除动作）。 */
  function deletePortrait(soulId, targetType, targetId) {
    var soulKey = String(soulId || "");
    var bySoul = db.portraits && db.portraits[soulKey];
    if (!bySoul || typeof bySoul !== "object") return false;
    var bucket = bySoul[String(targetType || "")];
    if (!bucket || typeof bucket !== "object") return false;
    var targetKey = String(targetId || "");
    if (!Object.prototype.hasOwnProperty.call(bucket, targetKey)) return false;
    delete bucket[targetKey];
    return true;
  }

  /** 把全局身份 + 指定角色关系行合成 UserProfile 形状（含 soul_id）。 */
  function composeScopedUser(identity, relation, soulId) {
    if (!identity) return null;
    var rel = relation && typeof relation === "object" ? relation : {};
    var tier = clamp(rel.tier != null ? rel.tier : 1, 1, 3);
    var affinity = Number(rel.affinity != null ? rel.affinity : 0);
    if (!isFinite(affinity)) affinity = 0;
    return clone({
      global_uid: identity.global_uid,
      display_name: identity.display_name,
      nickname: String(rel.nickname || ""),
      tier: tier,
      tier_label: userTierLabel(tier),
      interaction_count: Number(rel.interaction_count || 0),
      affinity: Math.max(0, Math.min(100, affinity)),
      attitude: String(rel.attitude || ""),
      /* v2.11：主动回复开关（旧 mock 数据 / 缺省视为开启） */
      proactive_enabled: rel.proactive_enabled !== false,
      platform_ids: Array.isArray(identity.platform_ids) ? identity.platform_ids.slice() : [],
      updated_at: rel.updated_at || identity.updated_at || 0,
      /* 只读 AI 印象画像：按当前角色隔离，未生成时为 null */
      portrait: portraitFor(soulId, "user", identity.global_uid),
      soul_id: String(soulId || "")
    });
  }

  /** 指定角色的用户列表（tier DESC, affinity DESC, interaction_count DESC）；空 soul = legacy 视图。 */
  function scopedUsers(soulId) {
    var key = String(soulId || "");
    var users;
    if (!key) {
      users = db.users.map(function (identity) {
        var tier = clamp(identity.tier != null ? identity.tier : 1, 1, 3);
        return clone({
          global_uid: identity.global_uid,
          display_name: identity.display_name,
          nickname: String(identity.nickname || ""),
          tier: tier,
          tier_label: userTierLabel(tier),
          interaction_count: Number(identity.interaction_count || 0),
          affinity: Math.max(0, Math.min(100, Number(identity.affinity || 0))),
          attitude: String(identity.attitude || ""),
          proactive_enabled: identity.proactive_enabled !== false,
          platform_ids: Array.isArray(identity.platform_ids) ? identity.platform_ids.slice() : [],
          updated_at: identity.updated_at || 0,
          portrait: null,
          soul_id: ""
        });
      });
    } else {
      var map = relationsOfSoul(key);
      users = db.users
        .filter(function (identity) {
          return !!(identity && map[String(identity.global_uid)]);
        })
        .map(function (identity) {
          return composeScopedUser(identity, map[String(identity.global_uid)], key);
        });
    }
    users.sort(function (a, b) {
      if ((b.tier || 1) !== (a.tier || 1)) return (b.tier || 1) - (a.tier || 1);
      if ((b.affinity || 0) !== (a.affinity || 0)) return (b.affinity || 0) - (a.affinity || 0);
      return (b.interaction_count || 0) - (a.interaction_count || 0);
    });
    return users;
  }

  function userCountsFor(soulId) {
    var users = scopedUsers(soulId);
    var counts = { l3_count: 0, l2_count: 0, l1_count: 0, total: users.length };
    users.forEach(function (user) {
      var tier = Number(user.tier) || 1;
      if (tier === 3) counts.l3_count += 1;
      else if (tier === 2) counts.l2_count += 1;
      else counts.l1_count += 1;
    });
    return counts;
  }

  /** 按 Soul 过滤群聊档案（契约 §4.4）：bound_soul_id 命中，或 group.platform_id ∈ soul.bound_platforms。 */
  function groupsForSoul(soulId) {
    var key = String(soulId || "");
    if (!key) {
      var legacyGroups = clone(db.groups);
      legacyGroups.forEach(function (group) {
        group.portrait = null;
      });
      return legacyGroups;
    }
    var soul = findSoul(key);
    if (!soul) return [];
    ensureSoulV28Fields(soul);
    var boundPlatforms = soul.bound_platforms || [];
    var scopedGroups = clone(
      db.groups.filter(function (group) {
        if (String(group.bound_soul_id || "") === key) return true;
        return !!group.platform_id && boundPlatforms.indexOf(group.platform_id) >= 0;
      })
    );
    scopedGroups.forEach(function (group) {
      group.portrait = portraitFor(key, "group", group.umo);
    });
    return scopedGroups;
  }

  /** GET users/list（契约 §4.1）：users/counts/groups 均按 soul_id 过滤；回显 soul_id。 */
  function listUsers(payload) {
    payload = payload && typeof payload === "object" ? payload : {};
    var soulId = String(payload.soul_id || "");
    var filterTier =
      payload.tier != null && payload.tier !== "" ? Number(payload.tier) : null;
    var users = scopedUsers(soulId);
    if (filterTier != null) {
      users = users.filter(function (user) {
        return user.tier === filterTier;
      });
    }
    return {
      soul_id: soulId,
      users: users,
      counts: userCountsFor(soulId),
      /* v2.8：群聊档案列表（v2.9 按当前角色过滤，契约 §4.4） */
      groups: groupsForSoul(soulId)
    };
  }

  /* ---------------- v2.8 群聊档案（users/update 新 action） ---------------- */
  function findGroupRecord(umo) {
    var wanted = String(umo || "");
    for (var i = 0; i < db.groups.length; i++) {
      if (db.groups[i].umo === wanted) return db.groups[i];
    }
    return null;
  }

  function groupMutationResult(extra, soulId) {
    var key = String(soulId || "");
    var data = {
      soul_id: key,
      groups: groupsForSoul(key),
      counts: userCountsFor(key)
    };
    if (extra) Object.keys(extra).forEach(function (key2) { data[key2] = extra[key2]; });
    return data;
  }

  function updateGroupRecord(body) {
    var umo = String(body.umo || "");
    var group = findGroupRecord(umo);
    if (!group) throw new Error("群聊档案不存在：" + umo);
    if (body.display_name != null) {
      var displayName = String(body.display_name).trim();
      if (displayName) group.display_name = displayName;
    }
    if (body.notes != null) group.notes = String(body.notes).trim();
    if (body.proactive_enabled != null) {
      group.proactive_enabled = !!body.proactive_enabled;
    }
    group.last_active_at = group.last_active_at || nowSeconds();
    return groupMutationResult({ group: clone(group) }, body.soul_id);
  }

  function clearGroupMemoryRecord(body) {
    var umo = String(body.umo || "");
    var group = findGroupRecord(umo);
    if (!group) throw new Error("群聊档案不存在：" + umo);
    var cleared = {
      windows: group.window_count > 0 ? 1 : 0,
      evicted: 0,
      unread: Number(group.unread_count || 0),
      messages: Number(group.window_count || 0)
    };
    group.window_count = 0;
    group.unread_count = 0;
    delete db.windows[umo];
    delete db.sessionActivity[umo];
    return groupMutationResult({ cleared: cleared }, body.soul_id);
  }

  function deleteGroupRecord(body) {
    var umo = String(body.umo || "");
    var group = findGroupRecord(umo);
    if (!group) throw new Error("群聊档案不存在：" + umo);
    db.groups = db.groups.filter(function (item) {
      return item.umo !== umo;
    });
    delete db.windows[umo];
    delete db.sessionActivity[umo];
    return groupMutationResult({ deleted_umo: umo }, body.soul_id);
  }

  /* ---------------- 只读 AI 画像清除 action ---------------- */
  function clearUserPortraitRecord(body, soulId) {
    if (!soulId) throw new Error("清除用户画像需要指定角色 soul_id");
    var uid = String(body.global_uid || "").trim();
    if (!uid) throw new Error("用户账号 ID (global_uid) 不能为空");
    deletePortrait(soulId, "user", uid);
    return {
      soul_id: soulId,
      users: scopedUsers(soulId),
      counts: userCountsFor(soulId),
      groups: groupsForSoul(soulId)
    };
  }

  function clearGroupPortraitRecord(body) {
    var soulId = String(body.soul_id || "");
    var umo = String(body.umo || "");
    if (!soulId) throw new Error("清除群聊画像需要指定角色 soul_id");
    if (!umo) throw new Error("群聊 UMO 不能为空");
    var group = findGroupRecord(umo);
    if (!group) throw new Error("群聊档案不存在：" + umo);
    deletePortrait(soulId, "group", umo);
    return groupMutationResult(null, soulId);
  }

  /* ---------------- v2.9 users/update：按角色作用域写身份 / 关系 ---------------- */

  /** normalize_identity：身份全局操作（契约 §4.2），可选回显 soul_id。 */
  function normalizeUserIdentity(body) {
    var uid = String(body.global_uid || "").trim();
    if (!uid) throw new Error("用户 ID (global_uid) 不能为空");
    var identity = findUserIdentity(uid);
    if (!identity) throw new Error("用户不存在：" + uid);
    var platformId = String(body.platform_id || "").trim();
    var soulId = String(body.soul_id || "");
    if (platformId) {
      var repaired = platformId + ":" + uid;
      var pids = Array.isArray(identity.platform_ids) ? identity.platform_ids.slice() : [];
      pids = pids.filter(function (pid) {
        return String(pid).indexOf(":") >= 0;
      });
      if (pids.indexOf(repaired) < 0) pids.push(repaired);
      identity.platform_ids = pids;
    }
    return {
      soul_id: soulId,
      user: soulId ? composeScopedUser(identity, relationOf(soulId, uid), soulId) : null,
      users: scopedUsers(soulId),
      counts: userCountsFor(soulId),
      groups: groupsForSoul(soulId)
    };
  }

  /** merge：身份合并全局生效，关系行逐 Soul 合并；soul_id 非空时校验双方都在该 Soul 列表（契约 §2.4 / §4.2）。 */
  function mergeUsers(body, soulId) {
    var primaryUid = String(body.primary_uid || "").trim();
    var secondaryUid = String(body.secondary_uid || "").trim();
    if (!primaryUid || !secondaryUid) throw new Error("待合并账号不能为空");
    if (primaryUid === secondaryUid) throw new Error("不能把用户合并到它自己");
    var primaryIdentity = findUserIdentity(primaryUid);
    var secondaryIdentity = findUserIdentity(secondaryUid);
    if (!primaryIdentity || !secondaryIdentity) throw new Error("待合并账号不存在");

    if (soulId) {
      var scopedIds = {};
      scopedUsers(soulId).forEach(function (user) {
        scopedIds[user.global_uid] = true;
      });
      /* 契约 §4.2：primary / secondary 均必须存在于该 Soul 的关系列表 */
      if (!scopedIds[primaryUid] || !scopedIds[secondaryUid]) {
        throw new Error("合并目标必须是当前角色关系列表中的已有用户");
      }
    }

    /* 身份合并：platform_ids 并集、display_name 保留 primary（契约 §2.4） */
    var mergedPlatformIds = Array.isArray(primaryIdentity.platform_ids)
      ? primaryIdentity.platform_ids.slice()
      : [];
    var secondaryPlatformIds = Array.isArray(secondaryIdentity.platform_ids)
      ? secondaryIdentity.platform_ids
      : [];
    secondaryPlatformIds.forEach(function (pid) {
      if (mergedPlatformIds.indexOf(pid) < 0) mergedPlatformIds.push(pid);
    });
    primaryIdentity.platform_ids = mergedPlatformIds;
    primaryIdentity.updated_at = nowSeconds();

    /* legacy 列同步合并（无 soul_id 的旧视图回退列，契约 §1.1） */
    primaryIdentity.interaction_count = Number(primaryIdentity.interaction_count || 0) +
      Number(secondaryIdentity.interaction_count || 0);
    primaryIdentity.affinity = Math.min(
      100,
      Math.max(Number(primaryIdentity.affinity || 0), Number(secondaryIdentity.affinity || 0))
    );
    primaryIdentity.tier = Math.max(
      Number(primaryIdentity.tier || 1),
      Number(secondaryIdentity.tier || 1)
    );
    primaryIdentity.tier_label = userTierLabel(primaryIdentity.tier);
    if (!primaryIdentity.nickname) primaryIdentity.nickname = String(secondaryIdentity.nickname || "");
    if (!primaryIdentity.attitude) primaryIdentity.attitude = String(secondaryIdentity.attitude || "");

    /* 逐 Soul 合并关系行：interaction 相加、affinity 取 max(≤100)、tier 取 max、nickname/attitude 空则继承 */
    Object.keys(db.userRelations || {}).forEach(function (key) {
      var map = db.userRelations[key];
      if (!map || typeof map !== "object") return;
      var secondaryRel = map[secondaryUid];
      if (!secondaryRel) return;
      var primaryRel = map[primaryUid];
      if (primaryRel) {
        primaryRel.interaction_count = Number(primaryRel.interaction_count || 0) +
          Number(secondaryRel.interaction_count || 0);
        primaryRel.affinity = Math.min(
          100,
          Math.max(Number(primaryRel.affinity || 0), Number(secondaryRel.affinity || 0))
        );
        primaryRel.tier = Math.max(Number(primaryRel.tier || 1), Number(secondaryRel.tier || 1));
        if (!primaryRel.nickname) primaryRel.nickname = String(secondaryRel.nickname || "");
        if (!primaryRel.attitude) primaryRel.attitude = String(secondaryRel.attitude || "");
        /* v2.11：合并账号不悄悄重开主动回复（双方都允许才保持开启） */
        primaryRel.proactive_enabled =
          primaryRel.proactive_enabled !== false && secondaryRel.proactive_enabled !== false;
        primaryRel.updated_at = nowSeconds();
      } else {
        map[primaryUid] = clone(secondaryRel);
        map[primaryUid].updated_at = nowSeconds();
      }
      delete map[secondaryUid];
    });

    /* 记忆归属从 secondary 迁到 primary；删除 secondary 身份行 */
    db.memories.forEach(function (memory) {
      if (String(memory.user_id) === secondaryUid) memory.user_id = primaryUid;
    });
    db.users = db.users.filter(function (user) {
      return String(user.global_uid) !== secondaryUid;
    });

    return {
      soul_id: soulId,
      merged_user: soulId
        ? composeScopedUser(primaryIdentity, relationOf(soulId, primaryUid), soulId)
        : null,
      users: scopedUsers(soulId),
      counts: userCountsFor(soulId),
      groups: groupsForSoul(soulId)
    };
  }

  /** delete：只删当前角色的关系行；该 uid 已无任何关系行时连同全局身份行删除（契约 §2.5）。 */
  function deleteUserRecord(body, soulId) {
    var uid = String(body.global_uid || "").trim();
    if (!uid) throw new Error("用户账号 ID 不能为空");
    if (soulId) {
      var map = relationsOfSoul(soulId);
      if (!map[uid]) throw new Error("该用户不在当前角色的关系列表中");
      delete map[uid];
      var hasAnyRelation = false;
      Object.keys(db.userRelations || {}).forEach(function (key) {
        var soulMap = db.userRelations[key];
        if (soulMap && soulMap[uid]) hasAnyRelation = true;
      });
      if (!hasAnyRelation) {
        db.users = db.users.filter(function (user) {
          return String(user.global_uid) !== uid;
        });
      }
    } else {
      db.users = db.users.filter(function (user) {
        return String(user.global_uid) !== uid;
      });
      Object.keys(db.userRelations || {}).forEach(function (key) {
        if (db.userRelations[key]) delete db.userRelations[key][uid];
      });
    }
    return {
      soul_id: soulId,
      users: scopedUsers(soulId),
      counts: userCountsFor(soulId),
      groups: groupsForSoul(soulId)
    };
  }

  /** 默认 update：identity 字段全局写；tier/affinity/nickname/attitude 只写当前角色关系行。 */
  function updateUserRecord(body, soulId) {
    var uid = String(body.global_uid || "").trim();
    if (!uid) throw new Error("用户账号 ID 不能为空");
    var identity = findUserIdentity(uid);
    if (!identity) {
      identity = {
        global_uid: uid,
        display_name: String(body.display_name || uid),
        /* legacy 回退列（无 soul_id 旧视图使用） */
        nickname: "",
        tier: 1,
        interaction_count: 0,
        affinity: 0,
        attitude: "",
        platform_ids: [],
        updated_at: nowSeconds()
      };
      db.users.push(identity);
    }
    /* 全局身份字段 */
    if (body.display_name != null) identity.display_name = String(body.display_name);
    if (Array.isArray(body.platform_ids)) {
      identity.platform_ids = body.platform_ids.slice();
    } else if (typeof body.platform_ids === "string") {
      identity.platform_ids = body.platform_ids
        .split(",")
        .map(function (item) { return item.trim(); })
        .filter(Boolean);
    }
    identity.updated_at = nowSeconds();

    var relation;
    if (soulId) {
      var map = relationsOfSoul(soulId);
      if (!map[uid]) {
        map[uid] = { tier: 1, interaction_count: 0, affinity: 0, nickname: "", attitude: "" };
      }
      relation = map[uid];
    } else {
      relation = identity;
    }
    if (body.nickname != null) relation.nickname = String(body.nickname);
    if (body.tier != null && body.tier !== "") relation.tier = clamp(body.tier, 1, 3);
    if (body.affinity != null && body.affinity !== "") {
      relation.affinity = clamp(body.affinity, 0, 100);
    }
    /* v2.6：角色对 Ta 的专属态度，去首尾空白并截断到 300 字（与后端一致） */
    if (body.attitude != null) {
      relation.attitude = String(body.attitude).trim().slice(0, 300);
    }
    if (body.proactive_enabled != null) {
      relation.proactive_enabled = !!body.proactive_enabled;
    }
    relation.updated_at = nowSeconds();

    var resultUser = soulId
      ? composeScopedUser(identity, relation, soulId)
      : null;
    if (!resultUser) {
      var legacyUsers = scopedUsers("");
      for (var i = 0; i < legacyUsers.length; i++) {
        if (String(legacyUsers[i].global_uid) === uid) {
          resultUser = legacyUsers[i];
          break;
        }
      }
    }
    return {
      soul_id: soulId,
      user: resultUser,
      users: scopedUsers(soulId),
      counts: userCountsFor(soulId),
      groups: groupsForSoul(soulId)
    };
  }

  function updateUser(body) {
    body = body && typeof body === "object" ? body : {};
    var action = String(body.action || "update").toLowerCase();
    var soulId = String(body.soul_id || "");
    if (soulId && !findSoul(soulId)) throw new Error("角色不存在：" + soulId);
    /* v2.16：只读 AI 画像仅允许清除，不提供任何写入 action */
    if (action === "clear_user_portrait") return clearUserPortraitRecord(body, soulId);
    if (action === "clear_group_portrait") return clearGroupPortraitRecord(body);
    /* v2.8：群聊档案维护 action（契约 §6.2 users/update） */
    if (action === "update_group") return updateGroupRecord(body);
    if (action === "clear_group_memory") return clearGroupMemoryRecord(body);
    if (action === "delete_group") return deleteGroupRecord(body);
    /* v2.9：身份全局操作 */
    if (action === "normalize_identity") return normalizeUserIdentity(body);
    if (action === "merge") return mergeUsers(body, soulId);
    if (action === "delete") return deleteUserRecord(body, soulId);
    return updateUserRecord(body, soulId);
  }

  function memoryStats() {
    var counts = memoryCounts();
    return {
      tier3_count: counts.tier3,
      tier2_count: counts.tier2,
      tier1_count: counts.tier1,
      total: counts.total,
      /* v2.12：分类 / 归档 / 向量缓存诊断 */
      memory_type_counts: counts.memory_type_counts,
      superseded_count: counts.superseded_count,
      embedding_count: counts.embedding_count,
      sliding_window_size: 12,
      /* v2.13 (#5)：单条记忆字数上限来自「设置 → 记忆」 */
      memory_content_max_chars: Number(
        (db.runtimeConfig.memory_and_context_config || {}).memory_content_max_chars || 60
      ),
      tier1_ttl_hours: Number(
        (db.runtimeConfig.memory_and_context_config || {}).tier1_ttl_hours || 48
      ),
      max_injected_memories: 5,
      max_memory_chars_budget: 400,
      max_recall_candidates: 24,
      min_recall_score: 0.38,
      min_semantic_score: 0.25
    };
  }

  var MEMORY_TYPE_LABELS_MOCK = {
    profile: "人物画像",
    relationship: "关系共识",
    state: "近期状态",
    episode: "短期情节"
  };

  function normalizeMockMemory(memory) {
    var memType = memory.memory_type || "episode";
    if (!MEMORY_TYPE_LABELS_MOCK[memType]) memType = "episode";
    var out = clone(memory);
    out.memory_type = memType;
    out.memory_type_label = MEMORY_TYPE_LABELS_MOCK[memType];
    out.has_embedding = !!memory.has_embedding;
    out.superseded_by = memory.superseded_by == null ? null : memory.superseded_by;
    out.superseded = !!memory.superseded || out.superseded_by != null;
    /* v2.12：T1 保留期锚点与过期时间（Mock 预览同构返回） */
    if (out.memory_tier === 1) {
      var tier1Since = num(memory.tier1_since, 0) || num(memory.created_at, 0);
      out.tier1_since = tier1Since;
      out.tier1_expires_at =
        num(memory.tier1_expires_at, 0) || (tier1Since ? tier1Since + 172800 : 0);
      out.tier1_remaining_seconds = Math.max(
        0,
        out.tier1_expires_at - Math.floor(Date.now() / 1000)
      );
      out.tier1_expired = !!out.tier1_expires_at && out.tier1_remaining_seconds <= 0;
    } else {
      out.tier1_since = 0;
      out.tier1_expires_at = 0;
      out.tier1_remaining_seconds = 0;
      out.tier1_expired = false;
    }
    return out;
  }

  function listMemories(payload) {
    var soulId = payload.soul_id || "";
    var tier = payload.memory_tier != null && payload.memory_tier !== "" ? Number(payload.memory_tier) : null;
    var userId = payload.user_id || "";
    var keyword = String(payload.keyword || "").toLowerCase();
    var memoryType = String(payload.memory_type || "");
    var includeArchived = String(payload.include_superseded || "").toLowerCase();
    includeArchived = ["0", "false", "no", "off"].indexOf(includeArchived) < 0;
    var memories = db.memories.filter(function (memory) {
      if (soulId && memory.soul_id !== soulId) return false;
      if (tier != null && memory.memory_tier !== tier) return false;
      if (userId && memory.user_id !== userId) return false;
      if (memoryType && (memory.memory_type || "episode") !== memoryType) return false;
      if (!includeArchived && (memory.superseded || memory.superseded_by != null)) return false;
      if (keyword && (memory.content + " " + memory.keywords).toLowerCase().indexOf(keyword) < 0) return false;
      return true;
    });
    return {
      memories: memories.map(normalizeMockMemory),
      stats: memoryStats(),
      /* v2.8：T1 上限提示（契约 §5.6 / §6.2） */
      tier1_limit: 30
    };
  }

  function mutateMemory(body) {
    var action = String(body.action || "add").toLowerCase();
    var soulId = String(body.soul_id || db.souls[0].soul_id);
    function memoriesForSoul() {
      return db.memories
        .filter(function (memory) {
          return memory.soul_id === soulId;
        })
        .map(normalizeMockMemory);
    }
    if (action === "gc") {
      var removed = db.memories.filter(function (memory) {
        return memory.soul_id === soulId && memory.memory_tier === 1 && memory.vitality < 40;
      }).length;
      db.memories = db.memories.filter(function (memory) {
        return !(memory.soul_id === soulId && memory.memory_tier === 1 && memory.vitality < 40);
      });
      return {
        gc_stats: { deleted_tier1: removed, deleted_tier2: 0, promoted_to_tier3: 1 },
        memories: memoriesForSoul()
      };
    }
    if (action === "extract") {
      var newId = Date.now();
      db.memories.unshift({
        id: newId,
        soul_id: soulId,
        user_id: "core_tester",
        user_tier: 3,
        memory_tier: 2,
        memory_type: "episode",
        content: "最近阿泽提到周末想去新开的咖啡店坐坐。",
        keywords: "咖啡店,周末,阿泽",
        importance: 6,
        vitality: 70,
        access_count: 0,
        created_at: nowSeconds(),
        last_accessed_at: nowSeconds()
      });
      return { extracted_count: 1, memories: memoriesForSoul() };
    }
    if (action === "pin_core") {
      var pinned = null;
      db.memories.forEach(function (memory) {
        if (memory.id === Number(body.id)) {
          memory.memory_tier = 3;
          memory.vitality = 100;
          pinned = memory;
        }
      });
      if (!pinned) throw new Error("未找到指定的记忆条目");
      return { memory: clone(pinned), memories: memoriesForSoul() };
    }
    if (action === "delete") {
      db.memories = db.memories.filter(function (memory) {
        return memory.id !== Number(body.id);
      });
      return { memories: memoriesForSoul() };
    }
    if (action === "edit") {
      var updated = null;
      db.memories.forEach(function (memory) {
        if (memory.id !== Number(body.id)) return;
        if (body.content != null) memory.content = String(body.content);
        if (body.keywords != null) memory.keywords = String(body.keywords);
        if (body.importance != null) memory.importance = clamp(body.importance, 1, 10);
        if (body.memory_tier != null) memory.memory_tier = clamp(body.memory_tier, 1, 3);
        if (body.memory_type != null && MEMORY_TYPE_LABELS_MOCK[String(body.memory_type)]) {
          memory.memory_type = String(body.memory_type);
        }
        if (body.event_at != null) memory.event_at = Number(body.event_at) || 0;
        if (body.vitality != null) memory.vitality = clamp(body.vitality, 0, 100);
        if (body.user_id != null) memory.user_id = String(body.user_id);
        updated = memory;
      });
      if (!updated) throw new Error("未找到要修改的记忆条目");
      return { memory: clone(updated), memories: memoriesForSoul() };
    }
    var content = String(body.content || "").trim();
    if (!content) throw new Error("记忆内容不能为空");
    var mid = Date.now();
    db.memories.unshift({
      id: mid,
      soul_id: soulId,
      user_id: String(body.user_id || ""),
      user_tier: Number(body.user_tier || 2),
      memory_tier: Number(body.memory_tier || 3),
      memory_type: MEMORY_TYPE_LABELS_MOCK[String(body.memory_type || "")]
        ? String(body.memory_type)
        : "episode",
      event_at: Number(body.event_at) || 0,
      content: content,
      keywords: String(body.keywords || ""),
      importance: clamp(body.importance || 8, 1, 10),
      vitality: 100,
      access_count: 0,
      created_at: nowSeconds(),
      last_accessed_at: nowSeconds()
    });
    return { new_id: mid, memories: memoriesForSoul() };
  }

  function videosForSoul(soulId) {
    return clone(
      db.videos.filter(function (video) {
        return !soulId || video.soul_id === soulId;
      })
    );
  }

  /* ------------------------------------------------------------------ *
   * v2.15 QQ 空间（动态页）Mock
   * 说明：真实后端在 qzone/list_and_trigger 里完成鉴权 / 拟稿 / 发布 / 巡检，
   *      这里只维护一份可变更的内存状态，保证页面在无后端时也能完整演示。
   * ------------------------------------------------------------------ */
  var QZONE_SOURCE_LABELS = {
    BUSY_AFTERMATH: "忙完吐槽",
    SURF_THOUGHT: "冲浪有感",
    PERSONA_MOMENT: "日常碎碎念",
    MEMORY_ECHO: "生活感悟",
    MANUAL: "手动发布",
    FRIEND_FEED: "好友说说"
  };

  function qzoneStamp(ts) {
    var value = num(ts, 0);
    if (!value) return "";
    var d = new Date(value * 1000);
    return (
      pad2(d.getMonth() + 1) +
      "-" +
      pad2(d.getDate()) +
      " " +
      pad2(d.getHours()) +
      ":" +
      pad2(d.getMinutes())
    );
  }

  function qzoneStateOf(soul) {
    if (!db.qzoneState) db.qzoneState = {};
    var key = soul ? soul.soul_id : "default_soul";
    if (!db.qzoneState[key]) {
      var now = nowSeconds();
      db.qzoneState[key] = {
        enabled: true,
        manual_cookie: "",
        manual_uin: "10001",
        posts: [
          {
            tid: "qz_mock_1",
            content: "花了小半天总算把线稿收尾了，手腕快断了",
            source_type: "BUSY_AFTERMATH",
            created_at: now - 7200,
            comments: [
              {
                action_type: "REPLY_COMMENT",
                target_name: "胡翔宇",
                target_uin: "20002",
                target_content: "快去休息",
                bot_reply: "知道啦，正准备点奶茶",
                created_at: now - 5400
              },
              {
                action_type: "IGNORE_COMMENT",
                target_name: "路人甲",
                target_uin: "40004",
                target_content: "666",
                bot_reply: "",
                created_at: now - 4800
              }
            ]
          },
          {
            tid: "qz_mock_2",
            content: "傍晚的风有点凉，楼下奶茶店又在排队",
            source_type: "PERSONA_MOMENT",
            created_at: now - 3600 * 5,
            comments: []
          }
        ],
        interactions: [
          {
            tid: "qz_friend_1",
            action_type: "COMMENT_FEED",
            target_uin: "20002",
            target_name: "胡翔宇",
            target_content: "数电逻辑图看到头秃",
            post_content: "数电逻辑图看到头秃",
            bot_reply: "考完请你吃炸鸡",
            created_at: now - 1800
          },
          {
            tid: "qz_friend_2",
            action_type: "LIKE_FEED",
            target_uin: "30003",
            target_name: "阿泽",
            target_content: "今天吃了火锅",
            post_content: "今天吃了火锅",
            bot_reply: "",
            created_at: now - 9000
          }
        ]
      };
    }
    return db.qzoneState[key];
  }

  function qzoneCredentialsOf(state) {
    if (state.manual_cookie) {
      return {
        uin: state.manual_uin || "10001",
        source: "manual",
        ready: true,
        cookie_present: true,
        error: "",
        message: "已获取空间凭证（QQ " + (state.manual_uin || "10001") + " · 手动备用 Cookie）",
        ok: true
      };
    }
    return {
      uin: "10001",
      source: "auto",
      ready: true,
      cookie_present: true,
      error: "",
      message: "已获取空间凭证（QQ 10001 · 协议端自动）",
      ok: true
    };
  }

  function qzonePostsOf(state) {
    return state.posts.map(function (post) {
      return {
        tid: post.tid,
        content: post.content,
        source_type: post.source_type,
        source_label: QZONE_SOURCE_LABELS[post.source_type] || post.source_type,
        created_at: post.created_at,
        created_at_text: qzoneStamp(post.created_at),
        comments: (post.comments || []).map(function (floor) {
          return {
            action_type: floor.action_type,
            target_name: floor.target_name,
            target_uin: floor.target_uin,
            target_content: floor.target_content,
            bot_reply: floor.bot_reply,
            created_at: floor.created_at,
            created_at_text: qzoneStamp(floor.created_at)
          };
        })
      };
    });
  }

  function qzoneInteractionsOf(state) {
    return state.interactions.map(function (item) {
      return {
        tid: item.tid,
        action_type: item.action_type,
        action_label: item.action_type === "COMMENT_FEED" ? "评论" : "点赞",
        target_uin: item.target_uin,
        target_name: item.target_name,
        target_content: item.target_content,
        post_content: item.post_content,
        bot_reply: item.bot_reply,
        created_at: item.created_at,
        created_at_text: qzoneStamp(item.created_at)
      };
    });
  }

  function qzoneStatusOf(state, posts, interactions) {
    var today = 0;
    var dayStart = new Date();
    dayStart.setHours(0, 0, 0, 0);
    posts.forEach(function (post) {
      if (post.created_at >= Math.floor(dayStart.getTime() / 1000)) today += 1;
    });
    return {
      soul_id: "",
      enabled: !!state.enabled,
      credentials: qzoneCredentialsOf(state),
      can_publish: today < 2,
      publish_blocked_reason: today < 2 ? "" : "今日发说说已达上限（2/2）",
      gates: {
        posts_today: today,
        daily_max: 2,
        last_post_at: posts.length ? posts[0].created_at : 0,
        cooldown_minutes: 360,
        next_post_in_minutes: 0,
        trigger_probability: 30
      },
      switches: {
        auto_reply_comments: true,
        auto_like_friends: true,
        auto_comment_friends: true,
        max_reply_rounds_per_user: 2,
        roam_cooldown_minutes: 120,
        daily_friend_comment_max: 3,
        interact_min_tier: 2
      },
      counts: {
        posts: posts.length,
        interactions: interactions.length,
        friend_comments_today: 1
      }
    };
  }

  function qzoneGet(payload) {
    var soul = findSoul(String(payload.soul_id || "")) || defaultSoul() || activeSoul();
    var state = qzoneStateOf(soul);
    var posts = qzonePostsOf(state);
    var interactions = qzoneInteractionsOf(state);
    var status = qzoneStatusOf(state, posts, interactions);
    status.soul_id = soul ? soul.soul_id : "";
    return {
      soul_id: soul ? soul.soul_id : "",
      qzone_enabled: !!state.enabled,
      status: status,
      posts: posts,
      interactions: interactions,
      manual_cookie_saved: !!state.manual_cookie,
      manual_uin: state.manual_uin || "",
      source_types: [
        { value: "BUSY_AFTERMATH", label: "忙完吐槽" },
        { value: "SURF_THOUGHT", label: "冲浪有感" },
        { value: "PERSONA_MOMENT", label: "日常碎碎念" },
        { value: "MEMORY_ECHO", label: "生活感悟" }
      ]
    };
  }

  function qzonePost(body) {
    var action = String(body.action || "status").toLowerCase();
    var soul = findSoul(String(body.soul_id || "")) || defaultSoul() || activeSoul();
    var state = qzoneStateOf(soul);
    if (action === "toggle_qzone") {
      state.enabled = body.enabled === undefined ? !state.enabled : !!body.enabled;
      return {
        soul_id: soul ? soul.soul_id : "",
        qzone_enabled: state.enabled,
        soul: soul ? toSoulDict(soul) : {}
      };
    }
    if (action === "save_credentials") {
      state.manual_cookie = String(body.cookie || "");
      state.manual_uin = String(body.uin || "");
      return {
        soul_id: soul ? soul.soul_id : "",
        credentials: qzoneCredentialsOf(state),
        manual_cookie_saved: !!state.manual_cookie,
        manual_uin: state.manual_uin
      };
    }
    if (action === "test_connection") {
      return { credentials: qzoneCredentialsOf(state) };
    }
    if (action === "draft") {
      var source = String(body.source || "PERSONA_MOMENT");
      var drafts = {
        BUSY_AFTERMATH: "总算把线稿收尾了，手腕快断了，先去点杯奶茶奖励自己。",
        SURF_THOUGHT: "刚刷到一个猫猫尝雪的视频，笑到差点把水喷出来。",
        PERSONA_MOMENT: "傍晚的风有点凉，楼下奶茶店又在排队。",
        MEMORY_ECHO: "有些旧事突然想起来，还是会忍不住笑一下。"
      };
      return {
        source_type: QZONE_SOURCE_LABELS[source] ? source : "PERSONA_MOMENT",
        source_label: QZONE_SOURCE_LABELS[source] || "日常碎碎念",
        content: drafts[source] || drafts.PERSONA_MOMENT,
        chars: (drafts[source] || drafts.PERSONA_MOMENT).length,
        fallback: false
      };
    }
    if (action === "publish") {
      var content = String(body.content || "").trim();
      if (!content) throw new Error("说说正文不能为空");
      var tid = "qz_mock_" + Date.now();
      state.posts.unshift({
        tid: tid,
        content: content,
        source_type: String(body.source_type || "MANUAL"),
        created_at: nowSeconds(),
        comments: []
      });
      var posts = qzonePostsOf(state);
      var interactions = qzoneInteractionsOf(state);
      var status = qzoneStatusOf(state, posts, interactions);
      status.soul_id = soul ? soul.soul_id : "";
      return { tid: tid, content: content, posts: posts, status: status };
    }
    if (action === "delete") {
      var targetTid = String(body.tid || "");
      state.posts = state.posts.filter(function (post) {
        return post.tid !== targetTid;
      });
      state.interactions = state.interactions.filter(function (item) {
        return item.tid !== targetTid;
      });
      return { tid: targetTid, remote_deleted: true, posts: qzonePostsOf(state) };
    }
    if (action === "check") {
      var now = nowSeconds();
      state.posts.forEach(function (post) {
        if (post.tid === "qz_mock_1") {
          post.comments = (post.comments || []).concat([
            {
              action_type: "REPLY_COMMENT",
              target_name: "阿泽",
              target_uin: "30003",
              target_content: "手腕要紧，早点睡",
              bot_reply: "收到，今天不熬夜了",
              created_at: now
            }
          ]);
        }
      });
      var checkPosts = qzonePostsOf(state);
      var checkInteractions = qzoneInteractionsOf(state);
      var checkStatus = qzoneStatusOf(state, checkPosts, checkInteractions);
      checkStatus.soul_id = soul ? soul.soul_id : "";
      return {
        stats: { ok: true, replied: 1, ignored: 0, liked: 1, commented: 0 },
        posts: checkPosts,
        interactions: checkInteractions,
        status: checkStatus
      };
    }
    throw new Error("未知的 qzone 操作：" + action);
  }

  /* ------------------------------------------------------------------ *
   * 表情包（Stickers）Mock
   * 说明：真实后端在 stickers/list_and_manage 里完成落盘 / CRUD / vision 识图，
   *      这里维护一份按角色隔离的内存图库，保证页面在无后端时也能完整演示。
   * ------------------------------------------------------------------ */
  var MOCK_STICKER_AI_TAGS = [
    {
      emotion: "开心",
      meaning: "开怀大笑，适合接住好消息或互相调侃得逞时发",
      tags: ["大笑", "得意"]
    },
    {
      emotion: "无语",
      meaning: "表面笑嘻嘻其实很无语，适合吐槽对方犯蠢或离谱发言时发",
      tags: ["翻白眼", "离谱"]
    },
    {
      emotion: "委屈",
      meaning: "被欺负或求安慰时用，眼睛湿漉漉地卖惨，适合私聊撒娇",
      tags: ["求抱抱", "卖惨"]
    },
    {
      emotion: "贴贴",
      meaning: "主动凑近撒娇或表达亲密，适合关系很熟的人之间收尾",
      tags: ["抱抱", "黏人"]
    },
    {
      emotion: "震惊",
      meaning: "下巴掉地上的夸张震惊，适合听到大瓜或离谱消息时发",
      tags: ["大瓜", "不敢相信"]
    }
  ];

  function mockStickerStamp(ts) {
    return qzoneStamp(ts);
  }

  function stickerDefaultItems() {
    var now = nowSeconds();
    return [
      {
        id: 1,
        emotion: "开心",
        meaning: "开怀大笑，适合接住好消息或互相调侃得逞时发",
        tags: ["大笑", "得意"],
        enabled: true,
        use_count: 12,
        last_used_at: now - 3600,
        created_at: now - 259200,
        mime_type: "image/png",
        file_size: 690,
        preview: TINY_PNG_AVATAR,
        preview_omitted: false,
        missing: false,
        has_embedding: true,
        last_used_text: mockStickerStamp(now - 3600),
        created_at_text: mockStickerStamp(now - 259200)
      },
      {
        id: 2,
        emotion: "无语",
        meaning: "表面笑嘻嘻其实很无语，适合吐槽对方犯蠢或离谱发言时发",
        tags: ["翻白眼", "离谱"],
        enabled: true,
        use_count: 8,
        last_used_at: now - 7200,
        created_at: now - 172800,
        mime_type: "image/png",
        file_size: 690,
        preview: TINY_PNG_AVATAR,
        preview_omitted: false,
        missing: false,
        has_embedding: true,
        last_used_text: mockStickerStamp(now - 7200),
        created_at_text: mockStickerStamp(now - 172800)
      },
      {
        id: 3,
        emotion: "委屈",
        meaning: "被欺负或求安慰时用，眼睛湿漉漉地卖惨，适合私聊撒娇",
        tags: ["求抱抱", "卖惨"],
        enabled: false,
        use_count: 2,
        last_used_at: now - 86400,
        created_at: now - 86400,
        mime_type: "image/gif",
        file_size: 102400,
        preview: TINY_PNG_AVATAR,
        preview_omitted: false,
        missing: false,
        has_embedding: false,
        last_used_text: mockStickerStamp(now - 86400),
        created_at_text: mockStickerStamp(now - 86400)
      }
    ];
  }

  function stickerStateOf(soulId) {
    if (!db.stickerState) db.stickerState = {};
    var key = soulId || "default_soul";
    if (!db.stickerState[key]) {
      db.stickerState[key] = { enabled: true, seq: 4, stickers: stickerDefaultItems() };
    }
    return db.stickerState[key];
  }

  function stickerStatsOf(state) {
    var emotions = {};
    var useCount = 0;
    var enabled = 0;
    (state.stickers || []).forEach(function (item) {
      emotions[item.emotion || "未分类"] = (emotions[item.emotion || "未分类"] || 0) + 1;
      useCount += num(item.use_count, 0);
      if (item.enabled) enabled += 1;
    });
    var entries = Object.keys(emotions)
      .map(function (emotion) {
        return { emotion: emotion, count: emotions[emotion] };
      })
      .sort(function (left, right) {
        return right.count - left.count || left.emotion.localeCompare(right.emotion);
      });
    return {
      total: (state.stickers || []).length,
      enabled: enabled,
      disabled: (state.stickers || []).length - enabled,
      use_count: useCount,
      emotion_count: entries.length,
      emotions: entries
    };
  }

  function buildStickersPayload(soul) {
    var state = stickerStateOf(soul ? soul.soul_id : "");
    return {
      soul_id: soul ? soul.soul_id : "",
      stickers_enabled: state.enabled !== false,
      builtin_send_enabled: false,
      deprecated: true,
      stickers: clone(state.stickers || []),
      stats: stickerStatsOf(state),
      known_umos: knownUmos(),
      max_file_mb: 5,
      trigger_mode: "tool_call",
      send_probability: 60,
      cooldown_seconds: 60,
      allow_in_busy: false,
      recent_avoid_count: 3,
      inject_max_items: 24
    };
  }

  function stickersGet(payload) {
    var soul = findSoul(String(payload.soul_id || "")) || defaultSoul() || activeSoul();
    return buildStickersPayload(soul);
  }

  function stickersPost(body) {
    var action = String(body.action || "status").toLowerCase();
    var soul = findSoul(String(body.soul_id || "")) || defaultSoul() || activeSoul();
    var state = stickerStateOf(soul ? soul.soul_id : "");
    if (action === "toggle_enabled") {
      state.enabled = body.enabled === undefined ? !state.enabled : !!body.enabled;
      return buildStickersPayload(soul);
    }
    if (action === "upload") {
      var items = body.items;
      if (!Array.isArray(items) || !items.length) {
        items = [
          {
            data_url: body.data_url,
            emotion: body.emotion,
            meaning: body.meaning,
            tags: body.tags
          }
        ];
      }
      var created = [];
      var errors = [];
      var now = nowSeconds();
      items.forEach(function (item, index) {
        if (!item || !String(item.data_url || "").startsWith("data:image/")) {
          errors.push("第 " + (index + 1) + " 张：缺少图片数据");
          return;
        }
        var row = {
          id: state.seq++,
          emotion: String(item.emotion || "未分类").slice(0, 16) || "未分类",
          meaning: String(item.meaning || "").slice(0, 200),
          tags: Array.isArray(item.tags) ? item.tags.slice(0, 8) : [],
          enabled: body.enabled === false ? false : true,
          use_count: 0,
          last_used_at: 0,
          created_at: now,
          mime_type: "image/png",
          file_size: Math.round(String(item.data_url).length * 0.72),
          preview: String(item.data_url),
          preview_omitted: false,
          missing: false,
          has_embedding: false,
          last_used_text: "",
          created_at_text: mockStickerStamp(now)
        };
        state.stickers.unshift(row);
        created.push(clone(row));
      });
      var uploadPayload = buildStickersPayload(soul);
      uploadPayload.created = created;
      uploadPayload.errors = errors;
      if (!created.length) throw new Error(errors[0] || "没有可上传的表情包");
      return uploadPayload;
    }
    if (action === "update") {
      var updateId = Number(body.sticker_id || body.id || 0);
      var target = null;
      state.stickers.forEach(function (item) {
        if (Number(item.id) === updateId) target = item;
      });
      if (!target) throw new Error("未找到该表情包");
      if (body.emotion !== undefined) target.emotion = String(body.emotion || "未分类").slice(0, 16) || "未分类";
      if (body.meaning !== undefined) target.meaning = String(body.meaning || "").slice(0, 200);
      if (body.tags !== undefined) {
        target.tags = (Array.isArray(body.tags) ? body.tags : String(body.tags || "").split(/[,，、]+/))
          .map(function (tag) {
            return String(tag || "").trim();
          })
          .filter(Boolean)
          .slice(0, 8);
      }
      if (body.enabled !== undefined) target.enabled = !!body.enabled;
      var updatePayload = buildStickersPayload(soul);
      updatePayload.sticker = clone(target);
      return updatePayload;
    }
    if (action === "delete") {
      var deleteIds = [];
      if (Array.isArray(body.sticker_ids)) {
        deleteIds = body.sticker_ids.map(Number);
      } else if (body.sticker_id !== undefined) {
        deleteIds = [Number(body.sticker_id)];
      }
      state.stickers = state.stickers.filter(function (item) {
        return deleteIds.indexOf(Number(item.id)) < 0;
      });
      return buildStickersPayload(soul);
    }
    if (action === "batch_delete") {
      var batchIds = (body.sticker_ids || []).map(Number);
      state.stickers = state.stickers.filter(function (item) {
        return batchIds.indexOf(Number(item.id)) < 0;
      });
      return buildStickersPayload(soul);
    }
    if (action === "batch_toggle") {
      var toggleIds = (body.sticker_ids || []).map(Number);
      var toggleOn = body.enabled !== false;
      state.stickers.forEach(function (item) {
        if (toggleIds.indexOf(Number(item.id)) >= 0) item.enabled = toggleOn;
      });
      return buildStickersPayload(soul);
    }
    if (action === "ai_tag") {
      var aiId = Number(body.sticker_id || body.id || 0);
      var preset = MOCK_STICKER_AI_TAGS[(aiId || state.seq) % MOCK_STICKER_AI_TAGS.length];
      if (body.apply && aiId) {
        var aiTarget = null;
        state.stickers.forEach(function (item) {
          if (Number(item.id) === aiId) aiTarget = item;
        });
        if (aiTarget) {
          if (body.overwrite || !aiTarget.emotion || aiTarget.emotion === "未分类") aiTarget.emotion = preset.emotion;
          if (body.overwrite || !aiTarget.meaning) aiTarget.meaning = preset.meaning;
          if (body.overwrite || !(aiTarget.tags || []).length) aiTarget.tags = preset.tags.slice();
        }
      }
      var aiPayload = buildStickersPayload(soul);
      aiPayload.emotion = preset.emotion;
      aiPayload.meaning = preset.meaning;
      aiPayload.tags = preset.tags.slice();
      aiPayload.applied = !!(body.apply && aiId);
      return aiPayload;
    }
    if (action === "preview") {
      var previewId = Number(body.sticker_id || body.id || 0);
      var previewItem = null;
      state.stickers.forEach(function (item) {
        if (Number(item.id) === previewId) previewItem = item;
      });
      if (!previewItem) throw new Error("未找到该表情包");
      return { sticker_id: previewId, preview: previewItem.preview || TINY_PNG_AVATAR };
    }
    if (action === "test_send") {
      return {
        sticker_id: Number(body.sticker_id || body.id || 0),
        umo: String(body.umo || ""),
        message: "测试表情包已发送"
      };
    }
    if (action === "status") {
      return buildStickersPayload(soul);
    }
    throw new Error("未知的 stickers 操作：" + action);
  }

  function surfingGet(payload) {
    var soul = findSoul(String(payload.soul_id || "")) || defaultSoul() || activeSoul();
    ensureSoulV28Fields(soul);
    return {
      videos: videosForSoul(soul ? soul.soul_id : payload.soul_id || ""),
      known_umos: knownUmos(),
      /* v2.8：冲浪总开关 + 当前角色（契约 §5.2 / §6.2） */
      soul_id: soul ? soul.soul_id : "",
      surfing_enabled: soul && soul.settings ? soul.settings.surfing_enabled !== false : true,
      /* v2.8.3：后台视频源偏好（按角色；缺省 B站 + 抖音） */
      surfing_sources:
        soul && soul.settings && Array.isArray(soul.settings.surfing_sources)
          ? soul.settings.surfing_sources.filter(function (platform) {
              return platform === "bilibili" || platform === "douyin";
            })
          : ["bilibili", "douyin"],
      /* v2.14：分享形态开关（与后端 surfing_config 同名） */
      share_settings: {
        send_raw_video: true,
        share_attach_cover: true,
        surf_share_allow_groups: true
      }
    };
  }

  function surfingPost(body) {
    var action = String(body.action || "surf").toLowerCase();
    var soul = findSoul(String(body.soul_id || "")) || activeSoul();
    if (!soul) throw new Error("没有可用角色");
    ensureSoulV28Fields(soul);
    if (action === "toggle_surfing") {
      soul.settings.surfing_enabled =
        body.enabled === undefined ? !soul.settings.surfing_enabled : !!body.enabled;
      soul.updated_at = nowSeconds();
      return {
        soul_id: soul.soul_id,
        surfing_enabled: soul.settings.surfing_enabled,
        soul: toSoulDict(soul)
      };
    }
    if (action === "set_surfing_sources") {
      var valid = ["bilibili", "douyin"];
      var picked = (Array.isArray(body.sources) ? body.sources : []).filter(function (platform) {
        return valid.indexOf(platform) >= 0;
      });
      picked = valid.filter(function (platform) {
        return picked.indexOf(platform) >= 0;
      });
      if (!picked.length) throw new Error("至少启用一个后台视频源（B站 / 抖音）");
      soul.settings.surfing_sources = picked;
      soul.updated_at = nowSeconds();
      return {
        soul_id: soul.soul_id,
        surfing_sources: picked,
        soul: toSoulDict(soul)
      };
    }
    if (action === "delete") {
      var videoId = String(body.video_id || "");
      db.videos = db.videos.filter(function (video) {
        var hit = body.id != null ? video.id === Number(body.id) : video.video_id === videoId;
        return !hit;
      });
      return { videos: videosForSoul(soul.soul_id) };
    }
    if (action === "share") {
      var targetUmo = String(body.target_umo || "") || db.defaultUmoTarget;
      var shareMode = String(body.share_mode || "auto");
      var mediaMode =
        shareMode === "video" ? "video" : shareMode === "text" ? "text" : "image";
      return {
        sent: true,
        target_umo: targetUmo,
        share_mode: shareMode,
        media_mode: mediaMode,
        share_text: "分享一条刚刷到的视频～\n《" + (db.videos[0] ? db.videos[0].title : "视频") + "》"
      };
    }
    /* 手动冲浪：总开关关闭时与后端一致返回错误（页面 toast err.message） */
    if (soul.settings.surfing_enabled === false) {
      throw new Error("赛博冲浪总开关已关闭，请先在冲浪页开启");
    }
    var template = db.videos[db.videos.length % Math.max(1, db.videos.length)] || {};
    var newVideo = {
      id: Date.now(),
      soul_id: soul.soul_id,
      video_id: "BV_mock_" + Date.now(),
      platform: body.platform || "bilibili",
      title: "刷到一只在自动扶梯上打滑的柴犬（新）",
      author: "每日一狗",
      cover_url: "",
      share_url: "https://www.bilibili.com/video/BV_mock",
      tags: ["狗子", "搞笑", "翻车"],
      hot_comments: ["狗：这楼梯怎么不动了", "笑不活了"],
      visual_notes: "柴犬在扶梯口犹豫了两秒，然后一路小碎步打滑下去，最后一脸茫然地回头看镜头。",
      score: 88,
      commentary: "救命 hhhh 这只狗的表情管理完全崩了，像极了迟到跑进公司的我。",
      worth_sharing: true,
      watched_at: nowSeconds()
    };
    if (template.video_id) newVideo.video_id = "BV_mock_" + Date.now();
    db.videos.unshift(newVideo);
    return {
      review: clone(newVideo),
      videos: videosForSoul(soul.soul_id),
      schedule: buildSchedulePayload(soul.soul_id)
    };
  }

  /* ================================================================== *
   * 9. 路由分发
   * ================================================================== */
  function handleEndpoint(method, endpoint, payload) {
    payload = payload && typeof payload === "object" ? payload : {};
    switch (endpoint) {
      /* ---- 17 条旧路由 ---- */
      case "init_summary":
        return buildInitSummary();
      case "settings/get":
        return buildSettingsPayload();
      case "settings/save":
        return saveMockSettings(payload);
      case "settings/reset":
        return resetMockSettings(payload);
      case "souls/detail":
        return buildSoulDetail(payload.soul_id || "");
      case "souls/import_persona":
        return importPersona(payload);
      case "souls/save":
        return saveSoul(String(payload.soul_id || ""), payload);
      case "souls/rename":
        return renameSoul(String(payload.old_soul_id || ""), String(payload.new_soul_id || ""));
      case "souls/delete":
        return deleteSoul(String(payload.soul_id || ""));
      case "schedule/reroll":
        return rerollSchedule(payload);
      case "schedule/force_state":
        return forceState(payload);
      case "cards/list":
        return buildCardsPayload(String(payload.soul_id || ""));
      case "cards/save":
        return saveCard(String(payload.soul_id || ""), payload);
      case "cards/delete":
        return deleteCard(String(payload.soul_id || ""), payload);
      case "cards/ai_generate":
        return aiGenerateCards(String(payload.soul_id || ""));
      case "users/list":
        return listUsers(payload);
      case "users/update":
        return updateUser(payload);
      case "memories/list":
        return listMemories(payload);
      case "memories/mutate":
        return mutateMemory(payload);
      case "surfing/list_and_trigger":
        return method === "GET" ? surfingGet(payload) : surfingPost(payload);
      case "qzone/list_and_trigger":
        return method === "GET" ? qzoneGet(payload) : qzonePost(payload);
      case "stickers/list_and_manage":
        return method === "GET" ? stickersGet(payload) : stickersPost(payload);

      /* ---- 10 条新路由 ---- */
      case "dashboard/overview":
        return buildOverview(payload.soul_id || "");
      case "card/schema": {
        var schemaSoul = findSoul(payload.soul_id || "") || activeSoul();
        var schemaCard = schemaSoul ? schemaSoul.card : emptyCard();
        return {
          schema: clone(CARD_SCHEMA),
          card: clone(schemaCard),
          soul_id: schemaSoul ? schemaSoul.soul_id : "",
          persona_prompt: personaPromptStats(schemaCard)
        };
      }
      case "card/save": {
        var saved = saveCardModel(String(payload.soul_id || ""), payload);
        saved.souls = listSoulDicts();
        saved.persona_prompt = personaPromptStats(saved.soul ? saved.soul.card : {});
        return saved;
      }
      case "card/ai_generate": {
        var draftSoulId = String(payload.soul_id || "") || (activeSoul() ? activeSoul().soul_id : "");
        return {
          draft_card: aiDraftCard(draftSoulId, String(payload.seed_text || ""), payload.section || null),
          section: payload.section || null
        };
      }
      case "card/preview_prompt": {
        var promptSoul = findSoul(payload.soul_id || "") || activeSoul();
        var promptCard =
          payload.card && typeof payload.card === "object"
            ? payload.card
            : promptSoul
            ? promptSoul.card
            : emptyCard();
        var prompt = renderMockPrompt(promptCard);
        var stats = personaPromptStats(promptCard);
        return Object.assign({ prompt: prompt, chars: prompt.length }, stats);
      }
      case "models/sources":
        return {
          sources: clone(db.sources),
          tts_providers: clone(db.ttsProviders),
          embedding_providers: clone(db.embeddingProviders || []),
          rerank_providers: clone(db.rerankProviders || [])
        };
      case "models/list": {
        var sourceId = String(payload.source_id || "");
        return { source_id: sourceId, models: clone(db.modelLists[sourceId] || []) };
      }
      case "models/config": {
        /* v2.8：models/config 支持 ?soul_id= / body.soul_id（契约 §6.2，per-soul 独立配置） */
        var configSoul = findSoul(String(payload.soul_id || "")) || defaultSoul();
        if (!configSoul) throw new Error("没有可用的角色");
        ensureSoulV28Fields(configSoul);
        if (method === "POST") {
          var incoming = payload.model_config && typeof payload.model_config === "object" ? payload.model_config : payload;
          /* v2.6：保存时归一化 inherit / inherit_from，返回完整 canonical 配置 */
          configSoul.model_config = normalizeModelConfig(incoming);
          configSoul.updated_at = nowSeconds();
          return {
            soul_id: configSoul.soul_id,
            model_config: clone(configSoul.model_config),
            status: buildModelStatus(configSoul.model_config)
          };
        }
        return {
          soul_id: configSoul.soul_id,
          model_config: clone(normalizeModelConfig(configSoul.model_config || {})),
          status: buildModelStatus(configSoul.model_config)
        };
      }
      case "models/test": {
        var role = String(payload.role || "dialogue");
        var testSoul = findSoul(String(payload.soul_id || "")) || defaultSoul();
        if (testSoul) ensureSoulV28Fields(testSoul);
        var testCfg = normalizeModelConfig(testSoul ? testSoul.model_config : db.modelConfig);
        var testPair = resolveModelPair(testCfg, role);
        if (role === "tts") {
          return {
            status: "ok",
            role: "tts",
            soul_id: testSoul ? testSoul.soul_id : "",
            latency_ms: 420,
            audio_path: "/tmp/onlyyou_mock_tts.mp3",
            audio_base64: mockSilentWavBase64(400)
          };
        }
        if (role === "decision" && testCfg.decision.mode === "judge") {
          return {
            status: "ok",
            role: "decision",
            mode: "judge",
            soul_id: testSoul ? testSoul.soul_id : "",
            model: testCfg.decision.model,
            provider: "TypeSafe (Mock)",
            decision: "REPLY",
            confidence: 0.93,
            threshold: mockDecisionThreshold(),
            latency_ms: 180 + Math.round(Math.random() * 160)
          };
        }
        return {
          status: "ok",
          role: role,
          soul_id: testSoul ? testSoul.soul_id : "",
          provider_id: testPair ? "onlyyou::" + role + "::" + testPair.source_id + "::" + testPair.model : "",
          model: testPair ? testPair.model : "",
          latency_ms: 640 + Math.round(Math.random() * 240),
          reply:
            "pong～这里是 " +
            (testSoul ? "角色 " + testSoul.soul_id + " 的 " : "") +
            role +
            " 角色的 Mock 连通性测试回复。"
        };
      }
      case "sessions/default_soul": {
        var newDefault = String(payload.soul_id || "");
        if (newDefault && !findSoul(newDefault)) throw new Error("角色不存在：" + newDefault);
        db.defaultSoulId = newDefault;
        return {
          default_soul_id: db.defaultSoulId,
          souls: listSoulDicts(),
          umo_bindings: clone(db.umoBindings),
          platform_bindings: platformBindingsMap()
        };
      }
      /* ---- v2.8 机器人接口绑定 / 会话内存（契约 §6.2） ---- */
      case "sessions/platforms":
        return buildSessionsPayload(String(payload.soul_id || ""));
      case "sessions/bind_platform":
        return bindPlatform(payload);
      case "sessions/unbind_platform":
        return unbindPlatform(payload);
      case "sessions/clear_memory":
        return clearSessionMemory(payload);
      default:
        throw new Error("Mock 未覆盖的接口：" + method + " " + endpoint);
    }
  }

  /** 生成一段静音 WAV 的 base64（供 TTS 试听测试用，纯本地无依赖） */
  function mockSilentWavBase64(durationMs) {
    var sampleRate = 8000;
    var samples = Math.max(1, Math.floor((sampleRate * (durationMs || 300)) / 1000));
    var buffer = new Uint8Array(44 + samples);
    var view = new DataView(buffer.buffer);
    function writeString(offset, text) {
      for (var i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i));
    }
    writeString(0, "RIFF");
    view.setUint32(4, 36 + samples, true);
    writeString(8, "WAVE");
    writeString(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate, true);
    view.setUint16(32, 1, true);
    view.setUint16(34, 8, true);
    writeString(36, "data");
    view.setUint32(40, samples, true);
    var binary = "";
    for (var i = 0; i < buffer.length; i++) binary += String.fromCharCode(buffer[i]);
    return window.btoa(binary);
  }

  async function handle(method, endpoint, payload) {
    await sleep(MOCK_DELAY);
    try {
      var data = handleEndpoint(method, endpoint, payload);
      return ok(data);
    } catch (err) {
      return fail((err && (err.message || err)) || "mock error");
    }
  }

  /* ================================================================== *
   * 10. 安装 Mock Bridge
   * ================================================================== */
  var mockBridge = {
    ready: function () {
      return Promise.resolve({
        isDark: forcedDark,
        theme: forcedDark ? "dark" : "light",
        page: { id: "console", name: "OnlyYou" }
      });
    },
    getContext: function () {
      return { isDark: forcedDark, theme: forcedDark ? "dark" : "light" };
    },
    onContext: function (callback) {
      window.__OY_MOCK_CONTEXT_CALLBACK__ = callback;
    },
    apiGet: function (endpoint, params) {
      return handle("GET", endpoint, params);
    },
    apiPost: function (endpoint, body) {
      return handle("POST", endpoint, body);
    }
  };

  window.AstrBotPluginPage = mockBridge;
  window.AstrBotPluginView = mockBridge;
  window.__OY_MOCK__ = true;
  window.OY_MOCK_DB = db;
  console.info(
    "[OnlyYou] Mock bridge 已安装：覆盖 31 条 API（v2.9 身份全局 + 关系按角色），模拟延迟 " +
      MOCK_DELAY +
      "ms。"
  );
})();
