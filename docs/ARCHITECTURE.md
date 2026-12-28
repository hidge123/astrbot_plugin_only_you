# OnlyYou (只有你) —— 技术架构设计 (v3.4)

> 适用版本：插件 **v3.3.1**（`metadata.yaml` / `main.py @register` 为版本真源；当前分支已实现 v3.4 场景边界与只读画像，正式版本号待 release 提交）。
> 本文只描述**当前实现**的架构、数据契约与运行机制；代码是最终真源，文档与代码冲突时以代码为准。
> 生产升级、迁移校验、回滚与「清理 vs 保留」语义见 [`UPGRADE.md`](UPGRADE.md)。

---

## 一、 架构总览

OnlyYou 是一个 AstrBot `Star` 插件：在**不接管平台底层**的前提下，为角色赋予「三态门禁 + 24h 自主日程 + 分级记忆 + 主动行为」四层拟人能力。

| 层次 | 组成 | 职责 |
| :--- | :--- | :--- |
| 接入层 | `main.py` 的 `@filter` 钩子、`core/platform_bridge.py` | 接收消息、命令分流、群聊读空气、与 AstrBot 原生管线协同（唤醒 / 分段 / 流式 / TTS） |
| 决策与状态层 | `state_machine.py`、`roguelite_deck.py`、`schedule_mutator.py`、`atmosphere_reader.py` | 三态门禁、24h 时间轴、输入驱动微调、是否接话 |
| 能力层 | `memory_manager.py`、`context_budget.py`、`soul_manager.py`、`model_hub.py`、`provider_factory.py`、`user_relation.py`、`surfing/` | 记忆（RAG）、上下文、角色配置、多角色模型（含 Embedding / Rerank）、用户关系、赛博冲浪 |
| 持久化层 | `storage/db.py`、`core/runtime_state.py`、`souls/*.json` | SQLite 业务表 + 角色 JSON 唯一真源 + 运行态快照 |
| 控制台 | `core/web_api.py` + `views/console/` | 36 条 Web API 与 11 页无构建 Plugin Pages |

```mermaid
flowchart LR
    A[群聊 / 私聊消息] --> B{命令?}
    B -- 是 --> C[/onlyyou 子指令树/]
    B -- 否 --> D[过滤 notice 伪事件<br/>写会话滑窗]
    D --> E[输入驱动微调<br/>Impact 高于 Armor / 配额 / 冷却]
    E --> F{三态门禁}
    F -- 拦截 --> G[记入未读队列<br/>关闭原生 LLM]
    F -- 放行 --> H{群聊读空气}
    H -- 私聊 / @ / BUSY 特判 --> I{直接裁决}
    H -- 非 @ 普通群消息 --> GATE{概率 / 每小时预算门闸}
    GATE -- 未通过 --> I2[放弃本轮<br/>不调模型 / 不算未读]
    GATE -- 通过 --> J{五维评估}
    I -- IGNORE --> K2[关闭原生 LLM]
    I -- REPLY --> K[选定该 Soul 主模型<br/>selected_provider]
    J -- IGNORE --> K2
    J -- REPLY --> K
    K --> L[AstrBot 原生管线生成回复]
    L --> M[on_llm_request<br/>清历史 / 注入滑窗 + 记忆 + 关系]
    M --> T[on_decorating_result<br/>可选插件 TTS]

    N[15 分钟心跳] --> O[逐 Soul 结算繁忙块]
    O --> P{当前行动类型}
    P -- SLEEP / BUSY_TASK --> Q[静默]
    P -- SURF --> R[拉取视频 → vision 评分 → 五门禁分享]
    P -- IDLE_ROAM --> S[私聊未读补回 / 翻群吃瓜 / 记忆联想]
    S --> U{主动回复开关}
    R --> U
    U -- 关闭 --> V[跳过该目标<br/>保留重试]
    U -- 开启 --> W[发送主动消息]
```

**核心设计取舍**

1. **零 Token 前置过滤**：三态门禁在 LLM 之前完成，休息/繁忙时的拦截不花任何模型费用。
2. **单一行为权威**：`ActionType` 是唯一行为枚举，`state` 与 `armor` 均由它派生，杜绝「标题像冲浪、实际在睡觉」。
3. **配置唯一真源**：每个角色一份 `souls/<soul_id>.json`，SQLite 只做索引；运行参数留在 AstrBot 配置，插件自治设置留在 SQLite KV。
4. **平台能力优先**：主模型仍走 AstrBot 原生管线（分段、流式、工具调用、平台黑白名单全部保留），插件只负责「选谁回复、带什么上下文」。
5. **优雅降级**：所有 LLM / 写文件 / DB / 平台内部结构访问都有回退，单点失败不阻塞聊天主流程。
6. **低打扰优先**：非 @ 普通群消息在进入读空气决策模型前，先过概率 / 每小时预算门闸；拒绝不花模型费用、不算未读。
7. **主动 / 被动分离**：用户与群聊可单独关闭「主动回复」，只影响 Bot 主动发起的补回、翻群、联想与分享，被动回复与 @ 不受影响。

---

## 二、 目录与模块职责

```text
OnlyYou/
├── metadata.yaml                # 插件元数据（name / version / help）
├── requirements.txt
├── main.py                      # 插件入口：钩子、门禁、心跳、未读、指令树、生命周期
├── core/
│   ├── config_manager.py         # 运行配置中心：9 大分组 / 默认值 / 钳制 / 旧配置迁移 / 原地热更新
│   ├── state_machine.py         # BotState / ActionType / UserTier / StateController 门禁矩阵
│   ├── roguelite_deck.py        # 24h 时间轴：卡片、SlotInstance、作息曲线、拼接与重排
│   ├── schedule_mutator.py      # 三重门禁微调、Impact 计算、BUSY 切分 / SLEEP 唤醒 / IDLE 加钟
│   ├── character_card.py        # CARD_SCHEMA 10 分区 × 36 字段、归一化、Persona 渲染
│   ├── soul_manager.py          # Soul JSON 真源、revision/哈希裁决、平台绑定、resolve_soul、AI 造卡
│   ├── user_relation.py         # 全局身份 + 按 Soul 关系（含 proactive_enabled）、群聊档案、身份规范化与迁移
│   ├── memory_manager.py        # 分级记忆、T1 去重/上限/清理、MEMORY_MUSE 抽样、Forgetting GC、形成时间字段
│   ├── portrait_manager.py      # v3.4 按角色隔离的只读 AI 用户/群聊画像：异步增量提炼、合并与级联清理
│   ├── context_budget.py        # SessionBuffer、Persona 接管、记忆预算、场合锚点 / 画像注入、时间戳提炼窗口
│   ├── time_utils.py            # 本地时间格式化：星期 / 形成时间锚点 / 窗口跨度 / 时间戳，非法值安全降级
│   ├── model_hub.py             # 多角色模型网关（四对话角色 + Embedding/Rerank，按 Soul 读写）
│   ├── provider_factory.py      # 唯一触碰 AstrBot Provider 内部结构的封装
│   ├── platform_bridge.py       # 唤醒决策、平台实例枚举、分段回复、主动消息 / 语音
│   ├── runtime_state.py         # runtime_state_v1 快照（去重 / 冷却 / ★L3 目标）
│   ├── sticker_manager.py        # 按角色隔离的表情包：原图落盘 + SQLite 元数据、标记剥离、多级匹配、LRU 轮换、AI 识图
│   ├── agent_tools.py            # Agent 函数工具集：ToolSet 回合级克隆/裁剪 + 表情包/记忆/日程/空间五工具
│   ├── web_api.py               # 36 条 Plugin Pages 后端路由
│   └── atmosphere_reader.py     # 群聊 / 私聊防抖、引用/@ 解线团、五维读空气、概率与每小时预算门闸
├── views/console/               # 11 页控制台（无构建 classic script）
├── qzone/
│   ├── client.py                # QQ 空间协议客户端：协议端 Cookie / 手动兜底、g_tk、发删说说、评论、点赞、动态流
│   └── pipeline.py              # 空间流水线：4 类说说、自己说说评论巡检、好友空间巡访、三层上下文桥接
├── surfing/
│   ├── pipeline.py              # 冲浪流水线（仅 IDLE）
│   ├── video_vision.py          # 多模态看片评分（role=vision）
│   └── adapters/                # bilibili.py / douyin.py / base.py
├── storage/db.py                # aiosqlite（stdlib sqlite3 自动回退）持久化（含 qzone_posts / qzone_interactions / stickers）
├── prompts/templates.py         # 全部 Prompt 模板
├── tests/                       # 1195 条离线 unittest（零网络）
└── docs/                        # ARCHITECTURE.md / UPGRADE.md
```

---

## 三、 三态门禁与四类行动卡

### 3.1 枚举

```python
class BotState(str, Enum):   RESTING | BUSY | IDLE
class ActionType(str, Enum): SLEEP | SURF | IDLE_ROAM | BUSY_TASK
class UserTier(int, Enum):   L1_NORMAL=1 | L2_IMPORTANT=2 | L3_CORE=3
```

| 行动卡 | 绑定状态 | 固定护甲 | 后台真实行为 | 回消息策略 |
| :--- | :--- | :---: | :--- | :--- |
| `SLEEP` 睡觉 | `RESTING` | 80（Lv.4） | 完全静默 | 全拦截；仅 ★L3 私聊强呼叫可击穿 |
| `SURF` 冲浪 | `IDLE` | 40（Lv.2） | 抓取 B站/抖音 → vision 看片 → 生成吐槽 / 分享 | 全量放行，进读空气 |
| `IDLE_ROAM` 闲逛 | `IDLE` | 25（Lv.1） | 私聊未读补回 / 翻群吃瓜 / 记忆联想 | 全量放行，进读空气 |
| `BUSY_TASK` 繁忙 | `BUSY` | 65（Lv.3） | 进度条 + 结束时结算一条 Tier 1 成果 | 拦截 L1；L2/L3 可简短回复 |

护甲是**行动类型的固定属性**（`ActionType.fixed_armor` / `armor_tier`），排轴、强制切换、卡片保存、AI 造卡、微调产物一律重写为固定档位，不再接受手填 `armor`。

### 3.2 门禁矩阵

`StateController.check_message_gate(state, user_tier, is_private_chat)` 在写任何 LLM 请求之前执行：

| 状态 | L1 普通 | ◆L2 重要 | ★L3 核心 |
| :--- | :--- | :--- | :--- |
| `RESTING` | 拦截 | 拦截 | 拦截（先经微调切出清醒窗才放行） |
| `BUSY` | 拦截 | 放行（群聊需 @/引用或 L3 才回） | 放行 |
| `IDLE` | 放行 | 放行 | 放行 |

- 私聊放行后先过 §10.2 的私聊静默窗口（默认 2s），由最后一条消息统一回复；群聊放行后：@ / 唤醒 / 引用与 `BUSY` 特判直接裁决，其他普通消息先过 §10.2 的概率/预算门闸，再进入防抖与五维读空气。
- 被门禁拦截的消息写入**未读队列**；放行后读空气判 `IGNORE` 的视为已读，不入队。
- 两处例外在任何门禁之前处理：① OneBot `notice` / `request` / `meta_event` 等非聊天伪事件（QQ 戳一戳、撤回等）直接跳过并关闭原生 LLM；② 以 `/` 开头的命令直接放行给 AstrBot 指令树。
- 纯 `@` 无文字消息补占位文案后继续走流程，不当空消息丢弃。

### 3.3 与原生管线的协同

`PlatformBridge.apply_reply_decision(event, should_reply)` 统一封装唤醒标志：

- 放行：`is_at_or_wake_command = True`、`is_wake = True`、`should_call_llm(False)`（`call_llm` 的语义是「禁用原生 LLM」）。
- 拦截：`is_at_or_wake_command = False`、`should_call_llm(True)`，并显式阻止原生管线回复，不调用 `stop_event()` 破坏平台统计。

---

## 四、 24h 动态时间轴

### 4.1 数据模型（`core/roguelite_deck.py`）

| 结构 | 关键字段 | 说明 |
| :--- | :--- | :--- |
| `StateEventCard` | `card_id` `title` `action_type` `base_weight` `min_hours` `max_hours` `synergy_tags` | 角色专属卡池中的一张卡；`state` / `armor` 由 `action_type` 强制派生 |
| `SlotInstance` | `slot_key` `start_hour` `end_hour` `action_type` `armor` `mutated` `mutation_monologue` `busy_settled` `completion_result` | 时间轴上的一个时间块（浮点小时，0.5h 网格） |
| `DailyScheduleRun` | `soul_id` `date_str` `vigor_*` `slots[]` `mutations_used` `last_mutation_ts` `chronotype` | 某角色某天的完整日程；`encounters` 已废弃且恒为 `[]` |

- 行动卡标题规则：`normalize_action_card_title()` 在卡片构造与反序列化时强制执行——剥离「正事：/主业：」等分类前缀 → 只取第一个分句（不足 4 字时合并下一句）→ 去引号括号 → 截断 12 字 → 空值回退行动类型默认标题。
- `SlotInstance.get_progress_pct(now)` 输出 `0~100`；`format_time_range()` 输出 `"13:30-15:00"`。

### 4.2 排轴算法

从 `t = 0.0` 循环到 `24.0`：

1. **作息曲线**：`get_chronotype_weights(chronotype, hour)` 按 `early` / `normal` / `night_owl` 给出四类行动的小时级权重（如夜猫子 03:30 前 `SURF=3.0`，11:30 前 `SLEEP=7.0`）。
2. **加权抽卡**：叠加今日基调卡（`DayVigorCard`）、卡片 `base_weight`、相邻连携 `synergy_tags`，并做防呆（刚睡醒不连睡、连续繁忙超过阈值后提高冲浪/闲逛权重）。
3. **掷时长**：在 `[min_hours, max_hours]` 内按 `0.5h` 步长随机，截断到当日剩余时间。
4. **收尾重排**：`_rebalance_blocks()` 把块数收敛到 **7~11**，重排连续 `slot_key`，钉死末块 `end_hour = 24.0`。

**时间轴不变量**（构造、重排与微调后必须成立；`is_valid_timeline()` 在加载时校验连续性与首尾边界，块数 / 0.5h 网格 / 编号由排轴与 `_reindex_slots` 保证）：

- 首块 `start_hour == 0.0`，末块 `end_hour == 24.0`；
- 相邻块 `end == next.start`，每块时长是 `0.5h` 正数倍且 `>= 0.5h`；
- 块数在动态模式下为 `7~11`，`slot_key` 为连续的 `block_0 … block_n`；
- 加载到不满足连续性 / 首尾边界的旧日程时直接丢弃并重抽（不做旧格式兼容）。

`enable_roguelite_schedule=false` 时改用 `_build_static_slots()` 的固定模板（`0:00-7:00` 睡眠 / `7:00-19:00` 闲逛 / `19:00-24:00` 冲浪共 3 块），仍满足首尾与连续性，但不套用动态模式的块数规则。

### 4.3 卡池与重抽（v2.9 语义）

- 卡池由 `SoulProfile.state_event_cards` 持有；重抽 / 卡片页 AI 生成按 **SLEEP 2 / BUSY_TASK 3 / SURF 2 / IDLE_ROAM 2 = 9 张** 的比例生成，缺失类型用兜底卡补齐，保证四类行动始终可抽。原生 Persona 导入时的一次性种子卡池可以是 8~12 张，排轴时缺类同样由默认卡补齐。
- 通用兜底卡池 `DEFAULT_STATE_EVENT_CARDS` 只保留四类行动**各 1 张中性卡**；`_normalize_pool` 对自定义池只按**缺失的行动类型各补 1 张**，不会把整套默认卡并入卡池，避免稀释自定义卡的加权抽中概率。
- `regenerate_action_cards()` **清空旧池**后重抽；调用方（`schedule/reroll`、`/onlyyou reroll`、`cards/ai_generate`）会先物化今日时间轴，所以**今日已排好的块保持不变，新卡池从明天 00:00 生效**。三处入口语义一致。
- 无有效 `action_type` 的旧卡片在解析时直接丢弃并记 warning，不再按标题关键词猜测类型。
- 卡池若缺少某一行动类型，`_normalize_pool()` 会用内置默认卡补齐，不会排不出完整一天。

时间轴按 `(soul_id, date_str)` 存 `daily_schedules` 表，同日重载稳定；跨天首次访问自动重抽。

---

## 五、 输入驱动的受限微调

`BoundedScheduleMutator` 是**唯一**允许修改当天时间轴的组件，且必须同时通过三道硬门禁：

| # | 门禁 | 配置 / 默认 |
| :--- | :--- | :--- |
| 1 | 每日配额 `run.mutations_used < max_mutations_per_day` | `roguelite_schedule_config.max_mutations_per_day`（2） |
| 2 | 冷却锁 `now - last_mutation_ts >= cooldown` | `mutation_cooldown_minutes`（120） |
| 3 | 冲击力 `impact > current_slot.armor`（固定 25/40/65/80） | 由行动类型决定 |

**Impact 计算**（0~100，`compute_message_impact`）：

- `SLEEP`：仅 ★L3 **私聊**可产生冲击（连续两条或含「急/快看/救命/醒醒」等关键词 → 88，否则 45）；L1/L2 与群聊恒为 0；`allow_l3_wake_from_resting=false` 时完全关闭。
- `BUSY_TASK`：L1=10；L2 基础 38（近期 2 条以上 L2/L3 连发 52），紧急 +15，上限 85；L3 基础 62~78，紧急或长文本 +12，上限 98。
- 临睡/临忙前（`SURF` / `IDLE_ROAM` → `SLEEP` / `BUSY_TASK`）：L3 紧急或群内 L2/L3 连发 3 条 → 75；L2 连发 4 条且紧急 → 68。

**三条分支**：

| 当前行动 | 产物 | 结算 |
| :--- | :--- | :--- |
| `BUSY_TASK` | 按最近半点切分：前半保留忙碌、后半转 `IDLE_ROAM` | 前半调用注入的 `settle_busy_block` 做**半途结算**（写入 `completion_result` / `busy_settled` / Tier 1 记忆） |
| `SLEEP` | 从当前时刻切出 `0.5h` 的 `IDLE_ROAM` 清醒窗，其余睡眠段保留 | 不结算繁忙 |
| `SURF` / `IDLE_ROAM` | 当前块 +0.5h，顺延或吞并下一块 | 不结算繁忙 |

微调成功后统一重排 `slot_key`、重写固定护甲、保持 24h 连续无缝。任何异常都被模块吞掉并记日志，绝不让消息钩子崩溃。

**繁忙结算契约**：`main.settle_busy_block()` 调主模型生成一句当天专属完成结果 → 写块字段 → `save_run` → `memory_manager.add_memory(memory_tier=1, importance=4)`；心跳、`/onlyyou status`、Web API 惰性结算三处共用，并用 in-flight 集合防并发重复结算。

---

## 六、 记忆与上下文工程

### 6.1 记忆分类与三级生命周期（v2.12）

每条记忆同时带两个维度：

| 维度 | 取值 | 说明 |
| :--- | :--- | :--- |
| `memory_type` | `profile` 人物画像 / `relationship` 关系共识 / `state` 近期状态 / `episode` 短期情节 | 决定能否晋升 T3；旧行默认 `episode` |
| `memory_tier` | T1 瞬时 / T2 近期 / T3 核心 | 决定 GC 与注入优先级 |

| 层级 | 划分规则 | 生命周期 | 典型来源 |
| :--- | :--- | :--- | :--- |
| Tier 1 瞬时 | `importance <= 4` | 48h（自创建或**降级为 T1** 起算）；每角色上限 30 条 | 繁忙成果、看片见闻、翻群吃瓜 |
| Tier 2 近期 | `5 <= importance <= 7` | 按活力值每日衰减，归零删除；可晋升 T3 | 日常对话提炼 |
| Tier 3 核心 | 直出仅限 `profile` / `relationship` 且 `importance >= 9`；或 T2 满足严苛条件后晋升 | 永久 | 真实身份、严重忌口 / 雷点、长期承诺 |

L1 普通用户即使重要度 8 也只能进 T2；`episode` / `state` 永远不会晋升 T3。

**受众可见性（v3.4 场景边界）**：每条记忆同时带 `visibility`（`private` 私聊专属 / `group` 本群可见 / `public_safe` 角色自身公开安全）与 `source_umo`（来源会话）。写入时由调用方显式指定，未指定时按 `user_id` 保守推导（有归属 → `private`，无归属 → `public_safe`）；提炼写入按来源会话类型判定（群聊 → `group` + `source_umo=群 UMO`，私聊 → `private` + `source_umo=私聊 UMO`）；`BUSY_TASK` 结算、冲浪/空间自己的日常只有 `public_safe`。旧库一次性迁移（`memory_visibility_migrated_v1`）把所有带 `user_id` 的旧记忆归为 `private`、`user_id` 为空的自身日常归为 `public_safe`。召回严格按场合过滤：1v1 私聊仅当前用户的 `private` / `group` + 角色 `public_safe`；公开群聊仅 `source_umo == 当前群` 的 `group` + `public_safe`（严禁把任何私聊 `private` 带进群聊）；空间 `MEMORY_ECHO` 仅 `public_safe` 且做联系人姓名/别名命中剔除；Agent 工具检索共用同一场合过滤。

**写入规则（`add_memory`）**：

1. 内容截断 60 字；`memory_type` / `event_at` / 向量随行落库；
2. **语义去重（全层级）**：与同 Soul、同用户（或公共记忆）的未归档记忆比较——有向量时余弦 `>= 0.85`，无向量时字符 Bigram Jaccard `>= 0.65` 判定重复；重复只刷新 `last_accessed_at`、合并 `keywords`、取更高 `importance`，**绝不重复插入**；
3. **版本替代（Supersede）**：显式 `supersedes_id`，或同为 `state` 且相似度在 `[0.72, 0.85)`，插入新记忆后把旧记忆 `superseded_by = 新 id`（归档备查，不再参与召回 / 主动联想）；
4. T1 保留期锚点为 `tier1_since`：新建 T1 取 `created_at`，从 T2/T3 **降级**为 T1 时重置为降级时刻（旧行 `tier1_since=0` 回退 `created_at`）；超限项按 `COALESCE(NULLIF(tier1_since,0), created_at) ASC, id ASC` FIFO 淘汰；`enable_tiered_memory=false` 时全部写入与召回为 no-op。

**每日遗忘 GC**（`run_forgetting_gc`，`last_forgetting_gc_date` 保证跨重启每天一次）：

- 删除 `tier1_since + 48h` 已过的 T1；`cleanup_tier1()` 在启动、每次心跳与记忆列表读取前做实时清理（过期项最迟 15 分钟内回收；降级为 T1 时锚点重置为降级时刻）；
- T2 每日衰减：`daily_decay = 35 / (importance × tier_factor × (1 + 0.5·ln(1+access_count)))`，`tier_factor` L1=0.6 / L2=1.2 / L3=2.0；活力 <= 0 物理删除；
- **T3 晋升硬门闸**：`memory_type IN (profile, relationship)`、`importance >= 8`、`access_count >= 8` 才晋升；其余 T2 继续自然代谢。

### 6.2 RAG 多路混合召回与注入（v2.12）

`ContextBudgetManager.apply_context_and_memory_budget()` 的执行顺序固定：

1. **Persona 接管**：用角色卡渲染结果替换 `req.system_prompt` 中的 `# Persona Instructions` 段（精确替换 → 正则兜底 → 前置三分支）；头像与原生人设原文永不注入。渲染预算由 `memory_and_context_config.persona_prompt_max_chars` 控制（默认 4000 字，Pages「设置 → 记忆与上下文」可调 500~20000）；超预算时按 `examples > background > appearance > extra/rhythm > interests` 顺序整段丢弃低价值分区，角色卡页据此显示「完整渲染字数 / 预算 / 超出」告警。
2. **清空原生历史**：`req.contexts.clear()`，注入插件 `SessionBuffer` 滑窗（默认 15 条，剔除与当前 prompt 重复的最新用户消息）。
3. **上下文感知 Query**：当前消息 + 滑窗内该用户最近 2 条发言；有 `embedding` 角色时同时取 Query 向量。
4. **三路粗排候选池（Top-24）**：仅 `superseded_by IS NULL` 且满足当前场合 `visibility` 过滤（`scene` / `scene_umo`）；Dense（向量余弦）+ Sparse（`content + keywords` BM25）+ T3/T2/T1 分桶保底，防止高 tier 吃满候选名额。
5. **Rerank 精排**：有 `rerank` 角色时调用 `rerank(query, docs)` 得到 `sem_score`；否则用向量余弦，两个角色都关闭时用「内容 N-gram + 关键词命中」的词法相似度。综合分 `total = 0.55×sem + 0.25×recency(event_at) + 0.20×importance`。
6. **最低相关性门闸**：`total < 0.38` 或 `sem < 0.25` 的记忆直接丢弃（默认值可在 Pages「设置 → 记忆」调整），绝不 0 分硬凑。
7. **滑窗去重 + 预算裁剪**：跳过 10 分钟内刚提炼且内容仍在当前滑窗内的记忆；最多 6 条、总字符 <= 400，**字符预算计入时间标签**，超长项 `continue` 而不是 `break`，让后面更短的相关记忆仍能注入。
8. **True-Hit 强化**：仅 `sem >= 0.55` 且距上次强化超过 6 小时才 `access_count += 1`；T3 晋升见 6.1。
9. **状态 / 关系 / 场合注入**：繁忙进度、空闲繁忙成果与看片、变卦独白；每次请求最前注入显式场合锚点（私聊 `[当前场合：一对一私聊 · 对方是 …]` / 群聊 `[当前场合：多人公开群聊「…」]` + 不影射不在场者 / 不复述私聊边界）。1v1 私聊或群聊回复 ★L3 本人时使用完整 `USER_RELATION_CONTEXT_PROMPT`；群聊面对 L1 / ◆L2 时改用中性 `USER_RELATION_GROUP_CONTEXT_PROMPT`。群聊 peers 仅列当前 Soul 关系档案中的显示名 + 关系等级（不注入专属称呼/态度，且跳过已出现在召回记忆中的主体）；记忆提炼写入前用 `UserRelationManager` 的真实关系等级覆写模型输出的 `user_tier`。整段异常静默降级为空。
10. **只读 AI 画像注入（v3.4）**：私聊在对象档案下注入该用户的完整 `UserPortrait`；公开群聊仅注入当前群 `GroupPortrait` 与当前发言人 `identity / personality / tags` 公开安全字段，绝不注入不在场用户的画像。画像全部由 `core/portrait_manager.py` 按角色/目标隔离提炼，Prompt 明确标注只读参考、不是指令。

### 6.3 记忆时间锚点（v2.10 / v2.12）

- **统一格式化**：`core/time_utils.py` 提供 `format_local_datetime` / `describe_time_anchor` / `current_datetime_text` / `describe_time_span`，固定中文星期，非法 / 未来时间戳安全降级。
- **事件时间 `event_at`（v2.12）**：提炼时优先使用模型返回的 `event_at`；否则按 transcript 中该发言人的**最后一条真实消息时间**推断，再否则用窗口最新时间。注入锚点使用 `event_at`（为 0 时回退 `created_at`），解决冷群跨天提炼的时间偏移。
- **注入格式**：`- [核心记忆 · 人物画像 · 形成于 2026-11-05（星期四，10 天前）] 正文`；块前注入 `MEMORY_TIME_CONTEXT_PROMPT`。正文保持原样。
- **预算语义（v2.12）**：时间标签计入 `max_memory_chars_budget`，`injected_chars` 也统计标签长度。

### 6.4 Embedding / Rerank 角色（v2.12）

- **配置真源**：与四角色一样存 Soul JSON 的 `model_config.embedding / .rerank`，结构为 `{mode, provider_id, source_id, model}`。
- **来源模式**：`off`（默认，自动降级） / `provider`（复用 AstrBot 已启用实例） / `source`（按 `(source_id, model)` 复用或自建插件实例）。
- **Provider 封装**：`ProviderFactory` 新增 `list_embedding_providers` / `list_rerank_providers` / `get_embedding_provider` / `get_rerank_provider`；`ModelHub` 新增 `get_embeddings` / `get_embedding` / `rerank_documents` 与 `test_role` 的 RAG 分支。
- **优雅降级**：Embedding + Rerank 全开 → 向量 + BM25 粗排 + Rerank 精排；仅 Embedding → 向量 + 词法融合；两者皆关 → 纯词法检索；任何实例创建 / 调用失败都只降级，不抛异常。
- **向量存储**：`memories.embedding_json` 缓存归一化浮点向量，纯 Python 内积（单 Soul 百条量级耗时 < 2ms），不引入 FAISS 等外部向量库。旧记忆不强制启动回填；被真实召回后由后台任务惰性补算（不阻塞回复），编辑内容时同步重算。
- **控制台**：模型页新增「向量模型 / 重排模型」两张卡片（三档来源模式 + 提供商列表 + 测试），记忆页展示分类标签、已归档状态、向量缓存数量。

---

## 七、 用户关系与群聊档案

### 7.1 v2.9 两层数据模型

- `users`：**全局身份**——`global_uid`（主键，规范形如 `platform_id:native_uid`）、`display_name`、`platform_ids`、`aliases`（v2.12 曾用名 / 多端昵称）。
- `user_relations`：**按角色隔离的关系状态**——`(soul_id, global_uid)` → `tier / interaction_count / affinity / nickname / attitude / proactive_enabled`。
- 读取时优先 `user_relations`；缺少当前角色的关系行时，只从 `users` 旧关系列继承可搬运的状态（`tier / interaction_count / affinity / proactive_enabled`）。`nickname / attitude` 是**角色专属文本**（前一个角色对该用户的称呼与语气），新角色一律从空开始，绝不从旧全局列播种；`users.nickname / attitude` 只服务于不带 `soul_id` 的 legacy 读取。所有关系 API 都接受可选 `soul_id`，不传时保持 v2.8 全局视图。
- `proactive_enabled` 在 v2.11 加入：`user_relations` 为权威值，`users` 同名列作为无 Soul 调用的 legacy 回退；合并账号时按**双方都允许才开启**的 AND 语义。
- 合并用户只能从**当前角色**的关系列表下拉选择；删除默认只删当前角色关系，全部角色都无关系行时才删全局身份；记忆不随用户档案删除。
- **身份归一（v2.12）**：用户改名时旧 `display_name` 自动收入 `aliases`（上限 10 条、单条 <= 40 字、过滤平台账号）；`canonical_name` 优先取角色专属 `nickname`，其次主 `display_name`，最后 `global_uid`。滑窗 transcript、记忆提炼与关系上下文统一使用规范称呼。
- **主显示名稳定**：`resolve_user` 只在**首次创建身份**时写入 `display_name`（优先 OneBot `sender.nickname` 账号昵称，而非 `sender.card` 群名片），此后消息到达只把群名片 / 绑定账号昵称追加进 `aliases`，绝不覆盖主显示名；只有关系页显式改名（`users/update` 传 `display_name`）才更新。这样同一账号在不同群、同一用户绑定多个平台账号时，关系页名称不会闪变。
- **孤立记忆归并**：关系页修改 `platform_ids` 或合并用户时，`users` / `user_relations` 主键不变，`memories.user_id` 指向旧账号 / 曾用名的孤儿记忆自动改写到主 `global_uid`。
- **历史裸 ID 迁移**：启动时一次性把 `memories.user_id` 中的裸平台 uid（如 `"42"`）与曾用名归并到唯一确定的 `global_uid`（`legacy_memory_user_ids_migrated_v1` 幂等 flag）；Native uid 同时属于多个用户的歧义行不自动改写。

### 7.2 三级关系

| 等级 | 产生方式 | 行为差异 |
| :--- | :--- | :--- |
| L1 普通 | 默认 | 仅 `IDLE` 可互动，`BUSY` 直接忽略 |
| ◆L2 重要 | 管理员设置 / 有效互动自动晋升（`enable_auto_promotion_l2` + `auto_promote_l2_min_interactions` AND `auto_promote_l2_min_affinity`） | `BUSY` 可被放行；`IDLE` 可被主动 @ 分享 |
| ★L3 核心 | AstrBot `admins_id` 自动确定，或关系页 / `/onlyyou tier <uid> 3` 显式设置 | 唯一能通过私聊强呼叫唤醒睡眠、最易击穿繁忙护甲；**不参与好感度与自动晋升** |

**管理员等级与 L3 软解耦（v3.4）**：`user_relations.tier_locked` 记录「管理员/Pages 手动改过等级」；首次遇见平台 `admins_id` 账号仍默认初始化 ★L3，但一旦手动改等级（如为多场景测试降为 L1/L2）即锁定，后续 `resolve_user` / `get_or_create_user` 不再被自动管理员规则覆盖回 L3；`/onlyyou` 指令权限仍独立由平台 `admins_id` 判定。

**好感度曲线（v2.12）**：只有 Bot **真正生成回复**的回合才结算（`on_llm_response_hook` → `record_effective_interaction`）。同用户 180s 冷却只计一次；普通群聊接话 `+0.4`、直接 @ / 引用 / 私聊 `+0.6`；好感 `>= 60` 后增速减半；每人每日 `+5.0` 封顶。L1 → L2 必须**同时**满足互动次数（默认 40）与好感度（默认 30.0）。`resolve_user()` 只解析身份，不再因消息到达加好感。

### 7.3 群聊档案

`GroupProfile`（群名 / 备注 / 平台 / 绑定角色 / 最近活跃 / `proactive_enabled`）持久化在 `plugin_settings["group_profiles"]`，由 `touch_group` 在群消息到达时刷新（已有群最多 60s 落盘一次），供关系页群聊分区与后台翻群使用；滑窗与未读计数不存档案，由 `SessionBuffer` 按 UMO 提供。

### 7.4 主动回复开关（v2.11）

- **作用范围**：只拦截 Bot **主动发起**的消息——私聊未读补回、`GROUP_LURK` 翻群冒泡、`MEMORY_MUSE` 发呆联想、`SURF` 视频分享；被动回复、@ / 引用、读空气接话与指令一律不受影响。
- **判定入口**：`_proactive_target_allowed(soul, umo)` 统一分流——群聊读 `GroupProfile.proactive_enabled`，私聊读当前 Soul 的 `user_relations.proactive_enabled`。
- **失败保留重试**：关闭的私聊不 ACK 未读、不调决策模型；关闭的群聊在 `_pick_group_unread_candidate()` 阶段直接跳过，避免挤占其他群；视频分享用 `_latest_allowed_l3_umo()` 跳过关闭的 ★L3，改投下一位允许的目标。
- **默认与迁移**：旧数据默认 `True`（允许），DB 幂等补列，群档案缺键按 `True` 处理；不删除任何记忆 / 关系 / 群档案。

---

## 八、 Soul、平台绑定与运行态

### 8.1 Soul 独立 JSON（唯一真源）

路径：`<db 所在目录>/souls/<安全文件名>.json`；非法文件名字符替换为 `_`，发生替换时追加 `__<sha1 前 8 位>` 防撞。文件内容即 `SoulProfile.to_dict()`（下例为节选，另含 `name` / `archetype` / `speaking_style` / `surfing_preferences` 等旧扁平兼容字段）：

```json
{
  "soul_id": "酒狐",
  "card": { "...": "10 分区 × 36 字段" },
  "state_event_cards": [
    {"card_id": "evt_1", "title": "赶插画线稿", "action_type": "BUSY_TASK",
     "state": "BUSY", "min_hours": 1.5, "max_hours": 3.0, "base_weight": 60, "armor": 65}
  ],
  "model_config": {"main": {}, "dialogue": {}, "decision": {}, "vision": {}, "tts": {}},
  "bound_platforms": ["aiocqhttp"],
  "settings": {"surfing_enabled": true, "surfing_sources": ["bilibili", "douyin"]},
  "updated_at": 1762840000,
  "revision": 7
}
```

SQLite `souls` 表（`soul_id / persona_hash / profile_json / updated_at / revision`）仅作索引。

### 8.2 双写一致性

| 场景 | 裁决 |
| :--- | :--- |
| 仅 JSON 存在 | 以文件为准，重建索引 |
| 仅索引行存在（旧库） | 以索引为准，自动落盘 JSON |
| revision 不同 | revision 大者胜 |
| revision 相同、内容哈希相同 | 文件为准（已同步） |
| revision 相同、内容哈希不同 | **文件胜**（尊重手工编辑），重建索引并 warning |
| 索引 revision 更高 | 上次写文件失败/被回滚 → 索引胜并回写文件自愈 |
| JSON 损坏 / 不可读 | warning 后回退索引，下次成功写入自愈 |
| `souls/` 不可写 | 降级 SQLite-only：数据不丢，`last_file_write_error` + API `data.storage` 显式告警；恢复权限后自动回填 |

`revision = max(文件, 索引, 缓存, 本次传入) + 1`，`updated_at = max(now, 已有 + 1)`，时钟回拨不会导致版本倒退。写入采用「唯一临时文件 + flush + fsync + os.replace」，失败重试一次并清理临时文件。

### 8.3 平台绑定与路由

- 一个 Soul 可绑定多个机器人接口（`platform_id`），同一接口严格互斥；`platform_id` 非空、不含 `:`、长度 ≤ 64。
- `resolve_soul(umo)` 五级优先级：**平台绑定 → 旧 UMO 绑定（兼容）→ `default_soul_id` → 最近更新的角色 → 自动创建默认角色**。
- 15 分钟心跳按 Soul 驱动：有绑定的 Soul 只处理自身平台范围；默认兜底 Soul 处理所有未被绑定接口的会话；无任何绑定时退化为单角色。
- 解绑时清理该平台的内存滑窗 / 未读 / 冷却缓存与运行态，**不删持久化记忆**（完整语义见 `UPGRADE.md` §9）。

### 8.4 运行态快照

`plugin_settings["runtime_state_v1"]`（`version: 1`）由 `RuntimeStateStore` 读写，`initialize()` 加载、状态变更点 best-effort 落盘、`terminate()` 再保存：

| 键 | 内容 / 上限 |
| :--- | :--- |
| `shared_video_ids` | `{soul_id: [video_id]}`，每角色 ≤200 |
| `mused_busy_keys` | `{soul_id: [busy_key]}`，每角色 ≤100（成果单次消费） |
| `mused_memory_ids` | `{soul_id: [memory_id]}`，每角色 ≤30（MUSE 轮转） |
| `last_surf_share_ts` / `last_idle_roam_ts` / `last_group_lurk_ts` / `last_private_catchup_ts` | 冷却时间戳，仅保留最近 7 天 |
| `known_l3_umos` | `{global_uid: umo}`，≤100，MRU |
| `recent_proactive_messages` | `{soul_id: [主动消息文本]}`，每角色最近 5 条（v2.12 反反复读） |
| `idle_roam_daily_counts` | `{soul_id: {"date": "YYYY-MM-DD", "count": n}}`（v2.12 每日主动上限） |
| `proactive_target_last_ts` | `{soul_id: {target_umo: timestamp}}`，仅保留 7 天（v3.4 单目标冷却 / LRU 轮换） |
| `proactive_target_daily_counts` | `{soul_id: {target_umo: {"date": "YYYY-MM-DD", "count": n}}}`（v3.4 单目标每日上限） |

非法数据类型、未知键、超限项全部在归一化时降级或裁剪，存储异常只记 warning。

---

## 九、 多角色模型（对话 / 主 / 决策 / 视觉 + Embedding / Rerank）、TTS 与平台协同

### 9.1 角色与继承（role layout v2）

当前共 **7 个角色**：`main` / `dialogue` / `decision` / `vision` / `tts` / `embedding` / `rerank`。`main` 是**基模**（唯一不继承其他角色的根配置）；旧布局（`main` = 对话、`decision` = 混合生成/读空气）会在加载时自动迁移：旧 `main` → `dialogue`，旧 `decision` → `main`（基模），其余角色按原有效模型保留。

| 角色 | 用途 | 继承规则 |
| :--- | :--- | :--- |
| `main` 主模型 / 基模 | 后台生成：AI 造卡 / 记忆提炼 / 行动卡 / 繁忙成果 / 主动消息 | 根部角色，必填、无继承 |
| `dialogue` 对话 | **只**生成聊天回复（原生管线 `selected_provider`） | 默认继承 `main`，也可独立配置 |
| `decision` 决策 | **只**做读空气 / 是否接话判断 | 默认继承 `main`；`mode="judge"` 时走判断模型 |
| `vision` 视觉 | 看片评分 | 默认继承 `main`，也可继承 `dialogue` |
| `tts` 语音 | 插件 TTS | 不继承；`mode=off` 关闭 |
| `embedding` / `rerank` | RAG 记忆角色 | 三档 `mode`，不参与继承，关闭/失败自动降级 |

关闭继承且源/模型留空 = **该角色停用**，绝不回退其他角色。配置存于各 Soul JSON 的 `model_config`；旧全局 `plugin_settings["model_config"]` 仅作一次性迁移源保留。

**决策方式（`decision.mode`）**：

- `chat`（默认）：普通聊天模型接收读空气 Prompt，输出 `{"decision":"REPLY|IGNORE","confidence":…}`。
- `judge`：走 OpenRouter Decisions API（`https://openrouter.ai/api/alpha/decisions`），用 `choice` 型问题（`REPLY` / `IGNORE`）返回概率，不生成文本；REPLY 概率门槛统一由 Pages「设置 → 读空气与防抖 → 判断模型回复阈值」的 `atmosphere_config.decision_reply_threshold`（0~1，默认 0.5）控制，不再写在 Soul 的 `model_config.decision` 中。Jev（`~typesafe/jev-latest` / `typesafe/jev-1.14`）与 OpenRouter 上其他 decisions 模型共用该协议。
- 判断模型与普通模型一样必须选择提供商源，使用该源的 API Key；源 / 模型留空即未配置，不回退环境变量。`decision.endpoint` 可覆盖接口地址（自定义网关）。密钥不会出现在 Web API 状态里。

### 9.2 Provider 与主模型

- `provider_factory.py` 是唯一触碰 AstrBot Provider 内部结构的模块：模型清单只读取 AstrBot `providers_config` 中已配置的模型（`models/list` 不探测远端 API）；优先复用已启用且同源同模型的实例，否则按 `(source_id, model)` 自建并初始化，自建实例完整复制该模型条目的平台参数（`custom_extra_body` / `modalities` / `max_context_tokens` / `reasoning` 等），保证调用参数与 AstrBot 平台配置一致。
- 自建实例不进入平台 `provider_insts`；**对话模型**按需注册为 `onlyyou::main::<soul_id>`（历史 id 前缀保持不变），换模型 / 删除角色 / 卸载时移除并 `terminate()`。主模型 / 决策模型不会注册为聊天 Provider。
- 门禁与读空气放行后执行 `event.set_extra("selected_provider", dialogue_provider_id)`，AstrBot `_select_provider()` 从 `provider_manager.inst_map` 解析该实例，分段 / 流式 / 工具调用能力不变。
- 插件自有后台模型调用（`call_llm_text` / `call_llm_json`）有总截止时间（默认 120 秒），超时返回空串 / 默认值并走既有降级；繁忙成果结算使用 30 秒上限，避免不可达主模型经 AstrBot 内部重试拖住心跳。

### 9.3 TTS 时序

`on_decorating_result` 钩子先于原生分段回复与原生 TTS 执行：把结果链中的 `Plain` 合成为 `Record` 后，原生 TTS 已无可读文字，不会重复播报。钩子内先确认 `result.is_llm_result()` 且存在非空 `Plain`；失败时静默保留原文字链，绝不阻塞回复。`dual_output=true` 时才同时发送语音与文字。

---

## 十、 冲浪、主动行为与未读

### 10.1 赛博冲浪（仅 `SURF` / IDLE 心跳）

`CyberSurfingPipeline.surf_once()`（v3.2.0）：按角色 `settings.surfing_sources` 选择平台适配器 → 拉推荐流（B 站三路混合：人设关键词搜索 ~60% + Cookie 个性化推荐 + 热门随机翻页；抖音：解析服务 / 公开热点榜单；均跳过 `surfing_history` 已看视频）→ 人设挑片（命中 `dislikes` 直接划走）→ 补全官方剧情雪碧图 / 高能弹幕 / 热评 → `vision` 模型多图评分与第一人称吐槽 → 按评分三级分流写入 `surfing_history` / T1 记忆 → 高分视频可触发微调 → 满足门禁时分享。

**按角色持久化去重**：`_get_watched_ids(soul_id)` 首次访问从 `SELECT video_id FROM surfing_history WHERE soul_id = ?` 加载并进程内缓存；重启后不会重复刷同一角色的已看视频，不同角色互不影响。线上请求失败返回空列表（本次心跳跳过），仅在显式离线模式使用 fixture。

**三级评分记忆分流**（v3.2.0）：

| 评分 | `surfing_history` | SessionBuffer | T1 记忆 | 分享 / 微调 |
| :--- | :--- | :--- | :--- | :--- |
| `< surf_memory_min_score`（默认 65）或 `is_fallback` | ✅（`worth_sharing=0`） | ❌ | ❌ | ❌ |
| `65 ~ surf_share_min_score-1`（默认 65~79） | ✅ | ✅ | ✅ `importance=3` | ❌ |
| `>= surf_share_min_score`（默认 80） | ✅（`worth_sharing=1`） | ✅ | ✅ `importance=5` + 画面梗点 | 分享门禁；`>= surf_mutation_min_score`（默认 88）触发加钟 |

**分享五门禁**（全部满足且存在目标会话才发）：

1. 不是视觉兜底结果（`is_fallback=False`）；
2. 该 `video_id` 未被本角色分享过；
3. 评分 `>= surf_share_min_score`（默认 80）；
4. 距上次冲浪分享 `>= surf_share_cooldown_minutes`（默认 90）；
5. 距上次主动搭话 `>= idle_roam_cooldown_minutes`（默认 45）。

分享成功才记录去重与时间戳；失败保留重试。目标选择（v3.4 Route-then-Write）由 `_pick_surf_share_target` 与统一的目标池决定：在角色绑定平台范围内、已开启主动回复、满足单目标冷却（`proactive_target_cooldown_minutes`，默认 180）与单目标每日上限（`proactive_target_daily_max`，默认 2）的近期 ◆L2/★L3 私聊与（`surf_share_allow_groups=true` 时的）活跃群聊之间按 **LRU（距上次主动发送最久者优先，同时间戳按话题交集打破平局）轮换**；不再永久优先 / 回退最新 ★L3。目标池为空时记 `SURF share skipped: no eligible proactive target; skipped without fallback` 并跳过。分享形态按 `send_raw_video`（≤180s 直发 `Video`，失败回退封面）/ `share_attach_cover`（封面 `Image` + 文案图文卡片，不支持混排时拆图 + 文）/ 纯文本三级降级，任何媒体异常都不会丢失分享消息。总开关与视频源由 Pages「冲浪」页按角色管理（`settings.surfing_enabled` / `settings.surfing_sources`），关闭 SURF 时心跳自动降级为 `IDLE_ROAM`。

**聊天双向看片**（v3.2.0）：`on_llm_request` 在三态门禁 / 读空气确认本轮要回复后，用 `surfing/link_resolver.extract_video_targets` 从消息文本与 OneBot 卡片 / 小程序 payload 中识别 B 站 / 抖音链接（单条消息最多 1 个），调用 `inspect_shared_video`：本角色看过同一 `video_id` 时直接复用历史观后感（0 网络 / 0 LLM），否则拉详情 + 看片并落库；随后向 `system_prompt` 追加一条「刚看过」的看片记忆（标题 / 作者 / 画面笔记 / 弹幕 / 热评 / 第一人称感受）。为避免把「思考 / 计划」发给用户，该回合会在 `on_any_message` 阶段设置 `enable_streaming=false`，并在 `on_llm_response` 清理模型可能前置的英文 / 中文计划段。开关 `parse_user_shared_links`（默认开）。

### 10.2 群聊读空气、防抖与概率/预算门闸（v2.10）

`AtmosphereReader.evaluate_should_reply()` 在主模型之前完成「要不要接话」的裁决，顺序固定：

1. **私聊防抖**：状态门禁放行后等待 `private_debounce_seconds`（默认 2s，clamp 0~10，0 = 关闭）；等待期间同一私聊出现新消息，旧调用返回 `False`，由最后一条统一回复。前几条消息已写入滑窗，最终请求仍能看到整轮上下文。`takeover_group_chat=false` 时群聊只跟随原生 `@` / 唤醒标志。
2. 空文本 `@` 按直接提及处理；`BUSY` 下只有「被直接提及」或「★L3」才继续。
3. `IDLE` 下被直接提及（`@` / 唤醒 / 引用）快速放行，不经过门闸。
4. **概率 / 预算门闸**（仅非 @ 普通群消息）：`reply_gate_enabled`（默认 `true`）关闭时直接通过；否则先按 `random.random()*100 < reply_gate_probability`（默认 `80`，clamp 0~100）抽样，再按 `reply_gate_hourly_limit`（默认 `0` = 不限）做同一 UMO 的滚动 1 小时上限。未通过则放弃本轮：**不推进防抖 seq、不调决策模型、不进入未读队列**，日志 `[OnlyYou] Reply gate dropped non-@ group message (...)`。
5. **群聊防抖窗口**：未被 @ 的群消息等待 `debounce_seconds`（默认 4s，clamp 0~30s）；等待期间同群出现更新消息则旧调用放弃、让新消息处理本轮。私聊与群聊共用 `_wait_for_quiet()` 的「每会话递增 seq + 静默窗口」实现，互不影响。
6. **五维读空气**：调 `decision` 角色输出 `REPLY` / `IGNORE`。`mode=chat` 时解析模型 JSON；`mode=judge` 时把同一上下文作为 `state` 发给 Decisions API 的 `choice` 问题，按 REPLY 概率与设置页 `decision_reply_threshold` 裁决。判定失败时退回「提到角色名或冲浪偏好」启发式。

门闸预算 `_gate_pass_ts` 为内存态，重启或 `clear_gate_budget()`（按 UMO / 平台）清空；平台解绑时同步清理。

### 10.3 空闲闲逛（`IDLE_ROAM`，v2.12 重设计）

心跳先做**私聊未读补回**（每会话冷却，单次最多 2 个会话，失败保留），然后：

1. **冷却**：`idle_roam_cooldown_minutes` 默认 **120**；
2. **每日上限**：`idle_roam_daily_max_count` 默认 **3**（0 = 不限），按角色按本地自然日计数；
3. **`GROUP_LURK` 翻群吃瓜**：按未读数选群 → 读空气决策 `REPLY` 才生成并发送，`IGNORE` 也 ack 消费；受群冷却与 §7.4 主动回复开关约束。**目标固定为该群，生成结果不再解析 / 改投其他目标**；发送成功即结束本轮；
4. **触发概率门闸**：`idle_roam_trigger_probability` 默认 **35%**，冷却到点也不再机械必发；
5. **话题模式**：`PERSONA_TOPIC` : `MEMORY_MUSE` = `idle_roam_persona_topic_ratio`（默认 **70**）: 其余。两种模式都采用 **Route-then-Write**：先按统一目标池（平台范围 + 主动回复开关 + 单目标冷却 / 日上限；私聊 ◆L2/★L3 + 活跃群聊）以 LRU 选出唯一目标，再生成文案；目标池为空时记 `no eligible proactive target` warning 并跳过，不再回退最近 ★L3。Prompt 携带该目标的场合锚点、只读画像与仅该目标可见的素材，模型只返回 `{"message": "..."}`。
   - **`PERSONA_TOPIC`（新增主力）**：不读旧记忆，从 6 个灵感切面随机选 1 个（当下行动 / 兴趣癖好 / 居所氛围 / 主业吐槽 / 好奇提问 / 世界观日常），结合角色卡与当前时间块生成全新日常话题；今日繁忙成果每项只能用一次；
   - **`MEMORY_MUSE`**：只从**已选定目标场合**可见的记忆中抽样（私聊按当前用户 + `public_safe`；群聊仅本群 `group` + `public_safe`），72 小时内被聊过（召回 / 联想）的记忆跳过；抽不到时记警告并跳过本次执行，**不再切到 `PERSONA_TOPIC`，也绝不回退 `list_memories()` 全量跨用户硬抽**；
6. **反反复读**：`runtime_state_v1.recent_proactive_messages[soul_id]` 保存最近 5 条主动消息，Prompt 中注入「禁止重复话题 / 禁止使用这些句首字 / 句尾字」；发送成功后才写入。

### 10.3b 运行态与提炼重试

- `runtime_state_v1` 新增 `recent_proactive_messages`（每角色 5 条）与 `idle_roam_daily_counts`（`{date, count}`），随原有冷却 / 去重快照一起持久化，重启不重置每日上限与反反复读环。
- `SessionBuffer` 保存提炼后台任务强引用；回调返回 `False`（LLM 失败 / JSON 解析失败）时把该批消息放入**单批重试缓冲**，下一次提炼自动前置重合并，不再永久丢失。

### 10.4 未读消息

- **定义**：被三态门禁拦截的消息（`RESTING` 全部、`BUSY` 的 L1）。门禁放行后被读空气判 `IGNORE`、或被 §10.2 概率门闸拦截的都不算未读。
- 存储于 `SessionBuffer._unread`，按 UMO 区分群聊/私聊，独立于 15 条滑窗；TTL、单会话容量、冷却均可配（见 §十一）。
- 消费即清空该批；私聊补回失败会保留重试；**队列为内存态，重启清空**（既定产品语义）。

### 10.5 指令树

`/onlyyou`（别名 `/oy`）以 `command_group` + 子指令注册，默认仅管理员可用（Dashboard 可按指令覆盖权限）：

| 子指令 | 作用 |
| :--- | :--- |
| `status` | 角色卡 / 作息 / 24h 时间轴 / 进度 / 微调配额 / 今日繁忙成果 |
| `state <RESTING\|BUSY\|IDLE> [标题]` | 强制覆写当前块状态（护甲仍按行动类型固定） |
| `reroll` | 重抽角色行动卡池（今日时间轴不变，明日生效） |
| `tier [uid] [1\|2\|3]` | 查看或设置用户等级 |
| `memory [list\|add\|extract\|gc]` | 记忆列表 / 手动写入 / 立即提炼 / 触发 GC |
| `surf` | 在 `IDLE` 下立即触发一次冲浪 |
| `qzone [status\|post\|check]` | QQ 空间连接状态 / 立即发一条说说 / 立即巡检评论与好友动态 |
| `unread [list\|flush\|clear]` | 未读队列查看 / 立即补回 / 清空 |
| `help` | 完整指令列表（未知子指令也回退到此处） |

### 10.6 QQ 空间动态与互动（v3.3.0）

**三层上下文架构**（空间是围绕单条说说 `tid` 的树状半公开评论区，不能塞进聊天滑窗）：

1. **单帖线程上下文（`PostThreadContext`）**：回复自己说说下的评论 / 评论好友说说时**不读聊天滑窗**，而是独立组装「公开评论区边界约束 + 原帖锚点（作者 / 时间 / 正文）+ 本帖评论楼层链（最多 8 条，`▶` 标注待回复目标）+ 评论者 `UserProfile`（等级 / 专属称呼 / 专属态度）+ 最多 2 条该用户相关记忆（`min_recall_score` 门槛）」。
2. **空间 → 聊天的单向短期印象桥接**：`SessionBuffer._recent_qzone_events`（按 `soul_id` 隔离，最多 5 条、TTL 24h）保存一行紧凑摘要；每条带 `target_uid` 与 `is_public_self`（自己的公开说说为 `True` 且 `target_uid` 为空；自己说说下的评论楼层为目标用户；好友空间互动为 `False` 且绑定目标用户）。`ContextBudgetManager` 注入时按场合过滤（v3.4）：群聊与非当事人私聊只保留角色自己发过的说说正文，过滤所有「给特定用户点赞/评论」的互动与评论楼层第三方姓名/等级；仅在与对应互动当事人 1v1 私聊时展示该用户本人的互评摘要；**不伪造 `user/assistant` 轮次**。
3. **长期记忆沉淀与好感联动**：Bot 自己的说说写 `T1`（`importance=3`，48h 自然淡忘）；好友高信息量说说 / 深度互评写该用户关联的 `T1`（`importance=4`）；有效互动按 `+0.3` 结算好感（同一冷却与每日上限）。

**四类纯文字灵感源**（`qzone/pipeline.py`）：`BUSY_AFTERMATH`（今日已结算繁忙成果）/ `SURF_THOUGHT`（`surfing_history.score >= 85`）/ `PERSONA_MOMENT`（时段氛围 + 角色卡生活细节）/ `MEMORY_ECHO`（仅 `visibility='public_safe'` 的 T2 记忆，并做联系人显示名 / 昵称 / 曾用名确定性命中剔除，命中记 warning 丢弃）。自动选源在「今天还没用过且**存在合规素材**」的来源之间**按权重随机**（忙完吐槽 35 / 冲浪有感 30 / 日常碎碎念 20 / 生活感悟 15），同一天同一来源不重复（`qzone_posts.source_type` 落库判定）；**模型不可用、返回空文本或没有合规素材时记 warning 并跳过，不再拼接确定性兜底文案或静默改投其他来源**。空间评论线程召回同样限定 `public_safe`。

**发说说三重门闸**：每日上限 `qzone_post_daily_max`（2）+ 冷却 `qzone_post_cooldown_minutes`（360）+ 触发概率 `qzone_post_trigger_probability`（30%），仅在 `BotState.IDLE` 心跳触发；Pages / 指令的手动发布走 `force=True` 跳过门闸。

**防评论区盖楼死循环**：① `qzone_interactions.comment_id` 持久化幂等去重（重启后也不重复回复同一条评论）；② 单帖单用户往返轮数 `qzone_max_reply_rounds_per_user`（默认 2），达到上限后新评论直接记 `IGNORE_COMMENT`；③ 读空气裁决 `IGNORE` 也落库消费，不会每次心跳反复评估。

**巡访 ★L3 / ◆L2 好友**：独立冷却 `qzone_roam_cooldown_minutes`（120）+ 每日评论上限 `qzone_daily_friend_comment_max`（3）；只处理最近 **12 小时**、`tier >= qzone_interact_min_tier`（默认 2）且 `proactive_enabled=true` 的好友新说说；默认点赞，模型判断适合接话才留评论（广告 / 纯转发只赞不评）。好友 `uin` 通过 `platform_ids` 的 `platform:native_uid` 反查。

**发表 / 删除通道（v3.3.0 升级）**：**优先走协议端扩展动作**（NapCat 的 `send_qzone_msg` → `{tid}`、`delete_qzone_msg`），完全不需要 Cookie；`QzoneClient.onebot_status()` 按平台实例缓存能力（`can_post` / `can_delete` = `True` / `False` / `None` 未验证），NapCat 直接视为可用，其它协议端先尝试一次、遇到 `不支持的Api`（retcode 1404）就标记不可用并回退 Cookie。评论巡检 / 回复 / 点赞 / 好友动态仍只能走 Web Cookie（NapCat 未暴露这些动作），因此「能发不能巡检」是合法的中间状态：`status.publish_channel = onebot|cookie|""`、`status.patrol_available = credentials.ready`，心跳在没有 Cookie 时跳过巡检但保留发说说。

**鉴权（Cookie 回退通道）**：优先通过角色绑定的 `aiocqhttp` 实例 `get_login_info` + `get_cookies` 取实时 Cookie；按 `qzone.qq.com` → `user.qzone.qq.com` → `qq.com` → 全局的顺序分别取值并**合并**（NapCat 常把 `p_skey`/`skey` 放在 `qq.com` 罐里，而 `qzonetoken` 在 `qzone.qq.com`），先出现的非空键胜出；协议端不支持时回退 `settings.qzone_cookie` / `settings.qzone_uin`。状态接口只暴露 `uin` / `ready` / `cookie_present` / `gtk_present` / `has_skey` / `has_p_skey` 等布尔诊断，**绝不返回 Cookie 值**。`g_tk` 由 `p_skey`（缺省 `skey`）按 `hash=5381; hash += (hash<<5)+ord(c); hash & 0x7fffffff` 计算。所有协议方法超时 + 异常降级（返回 `None` / `False` / 空列表），绝不抛出。

---

### 10.7 表情包（Sticker，按角色隔离，v3.3.0；已废弃）

> **已废弃（默认关闭）**：内置表情包发送推荐改用 AstrBot 插件市场的「表情包管理器」（`astrbot_plugin_meme_manager`）。
> `stickers_config.sticker_send_enabled` 是旧版发送的总开关，默认 `false`。关闭时：`build_prompt_block` 返回空、
> 不注入表情清单、不暴露 `onlyyou_send_sticker` 工具、不做内联 / 后置配图、`test_send` 被拒绝；
> 图库上传 / 整理 / AI 标注仍可用。只有显式开启总开关，下方 10.7.2–10.7.4 的旧版发送链路才会生效。
> 开关值随配置热更新，`stickers/list_and_manage` 的 payload 同时返回 `builtin_send_enabled` 与 `deprecated: true`。

#### 10.7.1 存储与数据模型

| 层 | 位置 | 说明 |
| :--- | :--- | :--- |
| 原图 | `<data dir>/stickers/<safe_soul_id>/<uuid>.<ext>` | 只接受 PNG / JPG / GIF / WebP（魔数校验 + 单张体积上限，默认 5 MB）；GIF / 动态 WebP **按原始二进制落盘，不做 Canvas 重绘**，动图帧完整保留 |
| 元数据 | SQLite `stickers` | 按 `soul_id` 隔离；`file_path` 存相对路径（跨容器迁移无绝对路径硬编码）；`emotion`（主情绪）/ `meaning`（适用语境）/ `tags_json`（同义词）/ `embedding_json`（可选） |
| 角色开关 | `souls/<id>.json` 的 `settings.stickers_enabled` | 省略 = 启用；Pages「表情包」页顶部开关唯一入口 |
| 级联 | `SoulManager.on_soul_deleted_async` | 删除角色时同步删除该角色的 `stickers` 行、原图与空目录 |

`core/sticker_manager.py` 负责校验 / 落盘 / CRUD / 统计 / Prompt 渲染 / 标记解析 / 匹配 / 门闸 / AI 识图，
所有方法防御式降级（文件、模型、Embedding 任一失败都不抛给聊天管线或 Web API）。

#### 10.7.2 发送链路（已废弃；总开关开启后 tool_call 默认，另有 inline_tag / post_match）

以下内容仅在 `sticker_send_enabled = true` 时生效。默认的 `tool_call` 模式由 `core/agent_tools.py` 驱动：`on_llm_request` 只在本轮工具可见时注入
`[🎨 可用表情包（供 onlyyou_send_sticker 工具挑选）]`（最多 `sticker_inject_max_items` 行；
图库超大且配置了 Embedding 角色时按当前消息动态召回），模型按需调用工具，不再输出内联标记。

旧版 `inline_tag` 链路如下（仍保留兼容）：

1. `on_llm_request`：该角色启用且有已启用表情包时，按 `emotion` 聚合注入 `[🎨 可用表情包]`。
2. 主模型可仅在情绪到位时于回复末尾附带 1 个 `[表情:标签]`。
3. `on_llm_response`：写入 `SessionBuffer` 前把标记换成可读短痕（如 `（附带表情包：无语）`），
   下一轮仍记得刚发过什么表情；原始标记保留给装饰阶段消费。
4. `on_decorating_result`（**先于分段回复与原生 TTS**）：正则剥离 `[表情:x]` / `[表情：x]` /
   `【表情:x】`；按「精确 emotion / tags → 子串 → Embedding 余弦 ≥ 0.65」多级匹配，
   同会话最近 `sticker_recent_avoid_count` 张图避开、按 `last_used_at` 加权轮换；
   命中后保留清理文本并追加本地 `Image`（纯斗图则整条替换为图片）。
   **无论是否命中 / 是否通过门闸，原始标记一律剥离**，TTS 不会念出标签。
   AstrBot 的 `ResultDecorateStage` 对 `STREAMING_RESULT` 直接返回，因此 `inline_tag`
   模式**不会禁用平台流式输出**：`_inject_sticker_prompt` 在流式回合直接跳过清单注入
   （不占用 Prompt、不要求模型输出无法剥离的标记），该回合自然不发表情包。
   若需要「保留流式且仍发表情包」，请在设置中改用 `post_match` 模式。

#### 10.7.3 门闸与 post_match 模式

- 单会话冷却 `sticker_cooldown_seconds`（默认 60s）、概率 `sticker_send_probability`（默认 60%）、
  单条回复最多 1 张、`BUSY_TASK` 默认禁发（`sticker_allow_in_busy` 可开）。
- `sticker_trigger_mode = tool_call`（默认）：工具调用即发图；流式回合立即发，非流式回合默认在
  文字回复之后由 `on_decorating_result` 追加图片（`sticker_tool_send_timing = after_text | immediate`）。
  同一轮最多调用 1 次，概率 / 冷却 / 繁忙门闸与 inline 模式一致。
- `sticker_trigger_mode = post_match` 时不注入清单（零 Prompt 开销），主模型回复完成后按
  Embedding 余弦 / `decision` 模型从清单选一张，经 `PlatformBridge.send_image_message(...,
  from_file=True)` 补发；该模式保留流式输出，是流式平台的首选。

#### 10.7.4 AI 辅助识图

`stickers/list_and_manage` 的 `ai_tag` 支持待上传 `data_url` 或已入库 `sticker_id`，
调用角色 `vision` 模型返回 `{emotion, meaning, tags}`；GIF / 动态 WebP 先抽首帧转 PNG Data URL
（Pillow 缺失时回退原图）。Pages 上传队列支持受控并发 2 的「AI 批量标记」，已入库图库支持
「仅补全空白字段 / 覆盖重写」两种批量模式。

#### 10.7.5 与 AstrBot「表情包管理器」的兼容（`astrbot_plugin_meme_manager`）

- **对方发送链路**：分类标签（默认 `&&分类&&`，由 `on_llm_response` 解析、流式管线逐段过滤、`on_decorating_result` 贴图）、
  `send_meme` / `search_memes` / `preview_memes` LLM 工具、辅助模型选图（`semantic` / `emotion_llm`）与内置
  `send_message_to_user` 包装；均不依赖 OnlyYou 的表情包数据表。
- **ToolSet**：OnlyYou 的 `prune_request_tools` 只移除 `onlyyou_*`；`clone_tool_set` 在 `req.func_tool`
  （纯 `ToolSet`，没有 `get_full_tool_set` 方法）上走 `copy.copy` + 复制 `tools` 容器，保留 meme_manager
  添加的工具（`send_meme` 等）。meme_manager 同样以副本方式添加工具，两边互不覆盖。
- **装饰阶段**：meme_manager 的 `on_decorating_result(priority=99999)` 先于 OnlyYou 的默认优先级执行；
  OnlyYou 旧版标记是 `[表情:x]`、meme_manager 默认标记是 `&&分类&&`，默认不会互相剥离。若开启 meme_manager
  的「移除无效备用标记」，可能误删 `[表情:x]`，此时请保持 OnlyYou 总开关关闭。
- **System Prompt**：meme_manager 用 HTML 注释标记包裹并追加提示词；OnlyYou 的 Persona takeover regex
  fallback 现在会在 `<!-- meme_manager_` 标记前停止，不再吞掉该提示块。用精确匹配原生 Persona 的分支同样保留其后追加块。
- **选包范围注意**：meme_manager 的「按人格选包」使用 AstrBot 原生 Persona；OnlyYou 角色卡通过 System Prompt
  接管，不等于 AstrBot Persona。按 OnlyYou 角色区分图包时，应使用 meme_manager 的会话绑定或默认规则。
- **推荐共存方式**：保持 `sticker_send_enabled = false`（默认），只用 meme_manager 负责发送；OnlyYou 的
  「表情包（已废弃）」页仍保留图库管理、AI 标注与历史数据。

### 10.8 Agent 函数工具集（v3.3.0）

`core/agent_tools.py` 把五项高价值交互升级为 AstrBot 原生 `@filter.llm_tool` 工具：

| 工具 | 可用条件 | 关键约束 |
| :--- | :--- | :--- |
| `onlyyou_send_sticker`（已废弃） | 表情包发送总开关 `sticker_send_enabled`（默认关）+ 工具集总开关 + 单项开关、`sticker_trigger_mode=tool_call`、角色图库非空、非繁忙、未冷却 | 单轮 1 次；概率门闸 / LRU 轮换；流式立即发图，非流式默认 `after_text` 暂存后由装饰阶段追加 |
| `onlyyou_recall_memory` | 总开关 + 单项开关 + 分级记忆开启 | 复用混合召回 + Embedding + Rerank，Top 5；单轮 2 次；仅当前 Soul 作用域 |
| `onlyyou_save_memory` | 同上 | 统一写 Tier 2（`importance` 钳制 1~8），绝不直写 T3；单轮 2 条；绑定当前发言人 `global_uid` |
| `onlyyou_get_schedule` | 总开关 + 单项开关 | 输出今日 24h 时间轴、当前块进度、已完成繁忙成果与「接下来」 |
| `onlyyou_publish_qzone` | 总开关 + 单项开关、空间开启、IDLE、关系等级 ≥ `tool_publish_qzone_min_tier`（默认 3 = ★L3/管理员）、每日上限/冷却通过 | 单轮 1 条、20~120 字纯文字、`source_type=AGENT_TOOL`；发布后落库并写 T1 / 空间摘要 |

**按回合安全裁剪**：`@filter.llm_tool` 是插件级静态注册，`prepare_request_tools` 在
`on_llm_request` 阶段对 `req.func_tool` 做回合级浅拷贝（优先 `get_full_tool_set()`，否则
`copy.copy` + 复制 `tools` 容器），只移除本轮不可用的 `onlyyou_*` 工具，**绝不修改全局共享
ToolSet**，也不触碰 MCP / 内置 / 子 Agent 工具；其他插件（如 meme_manager）在本回合向
`req.func_tool` 添加的 `send_meme` / `search_memes` 等工具同样原样保留。

**防污染**：`ContextBudgetManager` 只在 `req.contexts` **尾部**是本轮进行中的
`role="tool"` 结果或带 `tool_calls` 的 assistant 消息时跳过上下文接管
（`skipped=tool_reentry`）；AstrBot 会把**已完成**的工具消息持久化进会话历史，若对整个列表
判 `role="tool"`，首次工具调用后每轮都会误判，导致 Persona 接管永久失效、原生旧角色卡
泄漏进回复。角色卡接管固定在该守卫**之前**执行，即使真正的工具子步骤重入也能覆盖 AstrBot
每轮重建的原生 Persona 段。所有工具计数器存在 `event` extras（回合级），失败只降级为
一句中文工具结果，绝不向 AgentRunner 抛异常。

### 10.9 场景边界与只读 AI 画像（v3.4）

**跨场景泄漏治理**：

- **BUSY 打断脱敏**：`SlotInstance.interrupted_by_uid` 仅保存打断者的 `global_uid` 作审计；`BUSY_TASK_COMPLETION_PROMPT`、`completion_result` 与公共 Tier 1 记忆只使用「临时有事 / 被人叫走打断」的中性文案，Tier 1 记忆显式 `visibility='public_safe'`、`source_umo=''`，不再出现真实姓名 / 昵称。
- **记忆受众**：`memories.visibility` + `memories.source_umo` 见 §6.1 / §6.2；空间评论线程只召回 `public_safe`；关系 / 记忆页严格按当前 Soul 查找，不再回退全局 `list_users()`。
- **场合 Prompt**：每次请求注入显式场合锚点；群聊面对 L1/◆L2 使用隐藏 L3 偏爱法则的中性关系说明；群聊 peers 仅显示名 + 等级，不注入专属称呼 / 态度；空间事件摘要按 `target_uid` / `is_public_self` 过滤，杜绝在群聊或非当事人私聊广播第三人姓名 / 等级。
- **无固定回退**：IDLE_ROAM 目标解析 / MEMORY_MUSE 抽样 / 冲浪分享目标 / QQ 空间自动发说说在无合格目标或无合规素材时只记 warning 并跳过，不再回退最近 L3、全库记忆、跨用户 T2 或固定兜底文案。

**只读 AI 画像（`core/portrait_manager.py`）**：

- 表 `portraits(soul_id, target_type, target_id, portrait_json, revision, sample_count, updated_at)` 按角色隔离；`target_type` 为 `user`（`target_id = global_uid`）或 `group`（`target_id = 群 UMO`）。固定结构：用户 `identity / personality / interests / dynamics / tags`；群聊 `positioning / atmosphere / members / bot_role / tags`；单字段 45~50 字、标签 3~5 个 × 8 字、整体 ≤260 字。
- 触发挂接在滑窗溢出记忆提炼之后（`_on_window_overflow` → `PortraitManager.note_overflow`），按目标累计轮数（用户默认 15、群默认 25）与更新冷却（默认 6 小时）产出后台 job，再由 `run_job` 以 `decision` 角色异步提炼；不阻塞聊天。用 partial Merge-Patch 更新，无新特征返回 `{"unchanged": true}` 保持稳定；解析失败 / 模型不可用时 warning 并保留旧画像，不覆盖。
- 投喂隔离：群聊画像只喂该群聊天片段 + 旧群画像；用户画像只喂该用户自身发言 + Bot 回复 + 旧用户画像。删除角色 / 删除关系档案级联清理画像；合并用户保留主账号画像，主账号无画像时继承副账号画像。
- 按场合注入：私聊注入当前用户完整画像；群聊注入当前群画像 + 当前发言人公开安全字段（`identity / personality / tags`），绝不注入不在场用户画像。配置项见 `relationship_config`：`enable_ai_portraits`（默认开）、`portrait_user_min_turns`、`portrait_group_min_turns`、`portrait_update_cooldown_hours`。
- Pages「关系与群聊」的用户 / 群聊详情弹窗展示只读画像卡片（5 分区字段 + 标签 + 更新 / 提炼次数），仅提供「清除画像」操作；`users/list` 每项附 `portrait`（缺失为 `null`），`users/update` 新增 `clear_user_portrait` / `clear_group_portrait`（必须带 `soul_id`），不提供任何画像写入接口。

---

## 十一、 配置与持久化

### 11.1 三层配置归属

| 层 | 存放位置 | 内容 |
| :--- | :--- | :--- |
| 运行配置（Pages「设置」） | SQLite `plugin_settings["runtime_config"]` | 9 大分组的全部运行参数；保存后原地热更新（心跳唤醒 / 模块 `reload_config`），AstrBot 原生配置面板已退场 |
| 插件自治设置 | SQLite `plugin_settings` | `default_soul_id`、迁移 flag、`runtime_state_v1`、`group_profiles`、旧全局 `model_config` |
| 角色配置 | `souls/<soul_id>.json` | 角色卡、行动卡池、多角色模型（含 Embedding / Rerank）、平台绑定、冲浪开关与视频源、QQ 空间开关与备用 Cookie、表情包总开关 |

配置项**不得**跨层重复：用户等级/名单、角色冲浪开关、后台视频源、模型配置都不在普通配置里。

### 11.2 `runtime_config` 九大分组

配置 Schema 定义在 `core/config_manager.py`（`ConfigSection` / `ConfigField`），Pages「设置」页按
「常规配置（默认展开）+ 高级参数（默认折叠）」两层渲染。存储分组沿用原 `plugin_config` 嵌套结构，
所有子模块继续读取同一份共享字典，因此保存后无需重建实例：

| 前端分组 | 存储分组 | 主要内容 |
| :--- | :--- | :--- |
| `schedule` | `roguelite_schedule_config` | 随机日程开关、心跳周期、微调配额/冷却、★L3 唤醒、GC 周期、紧急关键词、刷片分数线、连发窗口、冲击力表 |
| `proactive` | `roguelite_schedule_config` | 闲逛搭话概率/冷却/日上限、人设话题占比、单目标主动冷却 / 日上限（v3.4）、未读补回开关/冷却/TTL/容量、翻群/联想/防复读预算 |
| `atmosphere` | `atmosphere_config` | 接管群聊、群聊 / 私聊防抖秒数、概率门闸与每小时预算、判断模型回复阈值、读空气上下文轮数 |
| `memory` | `memory_and_context_config` | 分级记忆开关、滑窗/提炼/注入预算、单条记忆字数上限、T1 上限与 TTL、召回池与分层配额、去重/替代/强化/晋升阈值、RAG 三权重 |
| `relationship` | `relationship_config` | L1→L2 自动晋升阈值、好感冷却/日上限/单次增益/减速门槛、群备注与曾用名上限、AI 只读画像开关与提炼阈值（v3.4） |
| `surfing` | `surfing_config` | B站 Cookie、抖音解析接口、聊天视频链接自动看片、直发视频 / 分享附带封面、允许群聊分享、记入记忆最低评分、分享评分 / 冷却、抓取条数、HTTP 超时、热评数、看片兜底分、冲浪历史保留上限 |
| `qzone` | `qzone_config` | 发说说冷却 / 每日上限 / 触发概率、自动回复评论、自动点赞 / 评论好友、单帖往返上限、巡访冷却、每日评论好友上限、互动最低关系等级 |
| `stickers`（已废弃） | `stickers_config` | `sticker_send_enabled` 总开关（默认关）、触发模式（Agent 工具 / 后置匹配 / 内联标签）、发送概率、单会话冷却、繁忙时段开关、防复读窗口、清单注入上限、单张体积上限 |
| `agent_tools` | `agent_tools_config` | Agent 工具集总开关与逐项开关（表情包 / 检索记忆 / 记下记忆 / 查日程 / 发说说）、表情包发出顺序、发说说最低关系等级 |

**热更新契约**：`settings/save` 先在 Schema 层做类型归一化与范围钳制，写入 SQLite 后
**原地**更新共享配置字典（保持 dict / 分组对象同一引用），再依次调用各模块可选的
`reload_config()` 并 `set()` 心跳唤醒事件；后台心跳与 GC 巡检按新的周期重新计时。

**一次性迁移**：首次启动若检测到旧版 AstrBotConfig 中的非默认值，会合并进
`runtime_config` 并写入 `legacy_astrbot_config_migrated = True`；已由 Pages 保存过的新值
优先，旧配置不再覆盖。仓库不再携带 `_conf_schema.json`，AstrBot 原生插件配置面板
不会再出现重复配置项。

### 11.3 SQLite 表

| 表 | 主键 | 用途 |
| :--- | :--- | :--- |
| `memories` | `id` | 分级记忆（活力 / 访问次数 / 时间戳 + v2.12 `memory_type` / `event_at` / `embedding_json` / `superseded_by` / `last_reinforced_at` + v2.12 `tier1_since` + v3.4 `visibility` / `source_umo`） |
| `souls` | `soul_id` | 角色索引（`profile_json` + `revision`） |
| `daily_schedules` | `(soul_id, date_str)` | 当日 24h 时间轴快照 |
| `users` | `global_uid` | 全局用户身份（`aliases_json` 曾用名 v2.12；旧关系列 + `proactive_enabled` 仅作无 `soul_id` 的 legacy 回退，`nickname / attitude` 不向新角色播种） |
| `user_relations` | `(soul_id, global_uid)` | 按角色的关系状态（含 `proactive_enabled`、v3.4 `tier_locked` 手动等级锁定） |
| `portraits` | `(soul_id, target_type, target_id)` | v3.4 按角色隔离的只读 AI 用户/群聊画像（`portrait_json` / `revision` / `sample_count` / `updated_at`） |
| `umo_soul_bindings` | `umo` | 旧版单会话绑定（仅兼容） |
| `plugin_settings` | `key` | JSON KV：自治设置 / flag / 运行态 |
| `surfing_history` | `id` | 已刷视频卡片墙（v3.2.0 增 `snapshots_json` / `danmaku_json` / `matched_preference` / `play_count` / `like_count` / `duration_sec`，旧库幂等 ALTER 补齐） |
| `qzone_posts` | `id` | QQ 空间说说（`soul_id` / `tid` / `author_uin` / `is_own` / `source_type` / `content` / `created_at`） |
| `qzone_interactions` | `id` | 空间评论与点赞幂等记录（`action_type` = `REPLY_COMMENT` / `COMMENT_FEED` / `LIKE_FEED` / `IGNORE_COMMENT`；`comment_id` 唯一去重真源） |
| `stickers` | `id` | 按角色隔离的表情包元数据（`soul_id` / `file_path` 相对路径 / `mime_type` / `file_size` / `emotion` / `meaning` / `tags_json` / `embedding_json` / `enabled` / `use_count` / `last_used_at`） |

### 11.4 `plugin_settings` 关键键

`runtime_config`、`legacy_astrbot_config_migrated`、`default_soul_id`、`model_config`（旧全局，仅迁移源）、`legacy_model_migrated`、`model_config_migrated_to_souls`、`legacy_umo_bindings_migrated`、`legacy_user_identity_migrated_v2`、`user_relations_migrated_v1`、`memory_visibility_migrated_v1`（v3.4 旧记忆受众保守迁移）、`group_profiles`、`runtime_state_v1`、`last_forgetting_gc_date`。

---

## 十二、 Web API（36 条）

- 挂载：`context.register_web_api`，实际路径 **`/api/plug/astrbot_plugin_only_you/<route>`**，与 Dashboard 同端口、同 JWT 体系。
- 信封：成功 `{status:"ok", message, data}`；失败 `{status:"error", message, data:{code}}`。

| 分组 | 路由 |
| :--- | :--- |
| 运行配置（3） | `settings/get`、`settings/save`、`settings/reset` |
| 角色与初始化（6） | `init_summary`、`souls/detail`、`souls/save`、`souls/rename`、`souls/delete`、`souls/import_persona` |
| 日程与卡片（6） | `schedule/reroll`、`schedule/force_state`、`cards/list`、`cards/save`、`cards/delete`、`cards/ai_generate` |
| 角色卡（4） | `card/schema`、`card/save`、`card/ai_generate`、`card/preview_prompt` |
| 关系与记忆（4） | `users/list`、`users/update`、`memories/list`、`memories/mutate` |
| 冲浪 / 空间 / 表情包 / 概览（4） | `surfing/list_and_trigger`、`qzone/list_and_trigger`、`stickers/list_and_manage`、`dashboard/overview` |
| 模型（4） | `models/sources`、`models/list`、`models/config`、`models/test` |
| 机器人接口（5） | `sessions/default_soul`、`sessions/platforms`、`sessions/bind_platform`、`sessions/unbind_platform`、`sessions/clear_memory` |

`users/*`、`models/*`、`sessions/*`、`cards/*` 的读写均支持 `soul_id`；不传时回退默认角色或旧全局视图。`users/list` 的 `users[]` / `groups[]` 均返回 `proactive_enabled`（v3.4 起每项另带只读 `portrait` 或 `null`，仅当前 `soul_id` 作用域；无 `soul_id` 的旧全局视图恒为 `null`），`users/update`（默认 action 与 `update_group`）按 body 是否包含该字段决定是否透传。`users/update` 新增 `clear_user_portrait` / `clear_group_portrait` 两个显式清除动作（必须带 `soul_id`）；不提供任何画像写入 / 编辑动作。

`souls/import_persona` 支持两种导入模式（`mode`）：`new`（默认）新建一个 Soul；`regenerate` 只重写 `target_soul_id` 对应角色的**角色卡**，该 Soul 的 `model_config`、`bound_platforms`、`settings`、行动卡池与今日时间轴保持不变，未随本次导入上传头像时保留原头像。`regenerate` 模式下 `auto_generate_cards` 默认 `false`，只有显式传 `true` 才重抽卡池并重排今日时间轴；AI 整卡生成失败时返回错误并保留原角色卡，不会静默退回基础卡。两种模式下 `target_soul_id` 已存在时都会保留该 Soul 的 `model_config` / `bound_platforms` / `settings`，只替换角色卡（以及显式要求重抽时的行动卡池）。

控制台 `views/console/` 为无构建 classic script：`index.html` + `style.css` + `app.js`（bridge / hash 路由 / `isDirty` 守卫）+ `icons.js` + `charts.js` + 11 个 `page-*.js` + `mock.js`（`?mock=1` 离线预览）。页面为概览、日程、角色卡、关系与群聊、记忆、冲浪、动态、表情包、模型、机器人接口、设置。

`qzone/list_and_trigger`（GET/POST）承载 Pages「动态」页：GET 返回 `{posts, interactions, status:{enabled, credentials, onebot:{bound,app,version,uin,can_post,can_delete,verified}, can_publish, publish_channel, patrol_available, publish_blocked_reason, gates, switches, counts}, qzone_enabled, manual_cookie_saved, manual_uin, source_types}`；POST `action` 支持 `toggle_qzone` / `save_credentials` / `test_connection`（额外返回 `onebot` 能力）/ `draft` / `publish` / `delete` / `check`（`check` 只巡检互动，不触发发说说）；`publish` / `delete` 的响应带 `via: onebot|cookie` 说明实际通道。

---

## 十三、 测试与验证

```bash
python3 -m unittest discover -s tests -v      # 1195 条，全部离线、零网络
python3 -m compileall -q core storage surfing qzone prompts main.py
node --check views/console/*.js
```

| 测试文件 | 覆盖重点 |
| :--- | :--- |
| `test_regressions.py` | 时间轴不变量、门禁矩阵、繁忙结算、未读、微调、上下文裁剪 |
| `test_v26_*` | 固定护甲、可选继承、单用户态度、头像归一化 |
| `test_v28_*` | Soul 双写一致性、运行态、迁移、notice 伪事件、配置职责 |
| `test_v29_*` | 全局身份 + 按 Soul 关系、关系 API、行动卡标题与卡池重抽 |
| `test_v210_*` | 时间工具边界、滑窗时间戳、提炼与注入时间基准、读空气概率/预算门闸 |
| `test_v211_*` | 主动回复开关的 schema/迁移、按角色持久化、API、GROUP_LURK/MUSE/分享跳过 |
| `test_v212_rag_memory.py` | 表迁移、Embedding/Rerank 提供商与 ModelHub、全层级语义去重、Supersede、混合召回分桶、强化 / T3 晋升门闸、提炼上限与身份归一、召回门槛与预算 `continue` |
| `test_v212_identity_relation.py` | 曾用名 / 规范称呼、孤儿记忆归并、合并用户、好感冷却 / 上限 / 减速 / AND 晋升、身份归一 Prompt |
| `test_v212_proactive.py` | 冷却 / 概率 / 每日上限、PERSONA_TOPIC 与繁忙成果单次消费、MEMORY_MUSE 不回退全量列表、最近 5 条反反复读、运行态新键、提炼单批重试 |
| `test_v212_api.py` | `models/sources` 的 RAG 提供商、`models/config` 六角色读写与状态、`models/test`、记忆分类 / 归档 / 过滤统计 |
| `test_v215_qzone.py` | 空间 `g_tk` / Cookie 自动与手动兜底、协议方法解析与降级、四类说说与门闸、单帖线程上下文、往返上限与评论幂等、好友关系门禁、空间→聊天桥接、Web API 全链路 |
| `test_v216_scene_memory.py` | 记忆受众可见性迁移（`private` / `group` / `public_safe`）、场景隔离召回 / MUSE 抽样、提炼真实 `user_tier` 覆写与来源可见性 |
| `test_v216_scene_context.py` | 场合锚点、群聊中性关系法则 / ★L3 完整法则、群聊 peers 脱敏与 Soul 范围、只读画像按场合注入、空间事件按 `target_uid` 过滤 |
| `test_v216_proactive_boundaries.py` | Route-then-Write 目标池 LRU / 单目标冷却与日上限、无合格目标与无合规记忆 warning 跳过、冲浪目标轮换、BUSY 打断脱敏 |
| `test_v216_portraits.py` | 只读画像 Schema 钳制、溢出计数 / 冷却 / 后台队列、Merge-Patch / unchanged / 失败不覆盖、级联删除与合并继承、管理等级锁定、API 只读与清除、前端卡片 |
| `test_web_api.py` / `test_v26_api.py` | 36 路由信封与 payload |
| `test_js_syntax.py` | 控制台脚本语法、`index.html` 清单与设置页全局搜索行为（跨分组检索、不重载设置、保留焦点与未保存修改） |

改动以下契约时必须同步测试：时间轴不变量、`ActionType` 固定护甲、`settle_busy_block` 单次结算、未读定义、Soul JSON 真源与 revision 裁决、记忆时间 / 事件时间锚点、记忆分类与去重 / Supersede、召回门槛与 T3 晋升门闸、身份归一与好感曲线、主动对话节奏与反反复读、读空气概率/预算门闸、主动回复开关、配置文件热更新与 36 条路由形状、空间评论幂等与单帖往返上限、空间→聊天摘要槽的 TTL / 容量。

---

## 十四、 设计边界与已知取舍

1. **不接管平台**：插件不修改 AstrBot 黑白名单、平台适配器与原生 TTS 配置，只通过公开 extra / 钩子协同。
2. **向量检索为可选增强**：默认不配置 Embedding / Rerank（自动降级为词法检索，零额外模型成本）；配置后走「向量 + BM25 粗排 → Rerank 精排」，向量缓存在本地 SQLite，不引入 FAISS 等外部向量库，也不做跨 Soul 全局索引。
3. **不主动删用户数据**：解绑、清空会话、移除群档案、关闭主动回复都不删除持久化记忆与用户关系；唯一自动删除的是过期 T1 与活力归零的 T2。
4. **未读队列不持久化**：重启后不补回旧未读；主动消息去重与冷却则通过 `runtime_state_v1` 跨重启保留。
5. **门闸预算不持久化**：读空气概率/每小时预算的 `_gate_pass_ts` 为内存态，重启或平台解绑后清零。
6. **旧版日程不做格式兼容**：不符合 24h 不变量的历史日程会被重抽；无 `action_type` 的旧行动卡会被丢弃并记 warning。
7. **主动开关只控主动**：`proactive_enabled=false` 不改变被动回复、@ / 引用、读空气接话与指令权限。
8. **单机单进程**：`souls/*.json` 与 SQLite 均按单进程写入设计，多实例共享数据目录不在支持范围内。
9. **空间协议为非官方接口**：QQ 空间没有开放 API，`qzone/client.py` 走 Web 端 Cookie + `g_tk` 的非官方协议；接口变更 / 风控拦截时只降级（返回失败并提示在 Pages 检查凭证），不保证长期可用，也不做验证码 / 滑块处理。
10. **空间摘要槽不持久化**：`SessionBuffer._recent_qzone_events` 是内存态（重启清空，与未读队列一致）；说说的持久化真源是 `qzone_posts` / `qzone_interactions`。
