# 记忆–认知共同接口契约（v0.2-baseline）

> **状态：`proposed-baseline`（未经认知主 Agent 确认）**
> 本文件正文自《记忆模块实施任务书》附录 A **逐字复制**，未改写任何字段、枚举或语义。
> 与《认知模型模块实施任务书》附录 A 应同源同文；若发现差异，按 A.11 提案处理，不得静默改写。
> 契约正式生效条件见 A.14：需双方主 Agent 在下方「签认记录」各写一行真实审核记录。

## 签认记录（A.14）

| 角色 | Agent 标识 | 审阅版本 | 日期 | 结论 | 条件/备注 |
|---|---|---|---|---|---|
| 记忆主 Agent | 记忆模块主 Agent（TRAE） | v0.2-baseline | 2026-12-10 | approved_with_conditions | 以仓库真实代码为准；R1/R4/R5 修复列入阶段 2；DP-1/2/3/4/5 按附录 A.13 默认执行并标注 |
| 认知主 Agent | （待确认） | — | — | — | 尚无对方审核记录，不得代签 |

---
## 附录 A：共同接口基线契约 v0.2-baseline（两份任务书逐字相同）

> 本附录在「记忆模块任务书」与「认知模型模块任务书」中**逐字相同**（由同一源文本生成，可用哈希核对）。
> 它是两个主 Agent 的共同起点，**不是已经双方确认的正式契约**。正式契约是仓库中的 `docs/architecture/memory-cognitive-contract.md`，其生效条件见 A.14。

### A.0 地位与使用规则

1. 本基线来源于两份已完成的专项调研（长时记忆调研报告、专用认知模型调研报告）及其中已记录的项目负责人决策 D-001 / D-002 / D-003（2026-12-10）。
2. 调研报告写于特定仓库快照（记忆报告记录 HEAD `c171808`，2026-12-09）。**你必须以仓库当前真实代码为准**：凡本基线与真实代码冲突，以代码为事实，并通过 A.11 提交变更提案，不得静默改写任一方。
3. 基线中带「【待确认】」的条目是尚未由项目负责人拍板的口径（见 A.13）。在拍板前按其「基线默认」执行，并在阶段报告中显式标注为「按默认假设执行」。
4. 本基线只规定**跨模块可见的部分**。各模块内部表结构、算法、任务调度由各自主 Agent 自主设计，但不得与本基线冲突。
5. 字段名、枚举值、状态名以本附录为唯一口径。任务书正文若与本附录出现表述差异，以本附录为准，并在阶段报告中指出差异。

### A.1 四类数据与认识论边界

| 类别 | 含义 | 权威方 / 写入方 | 典型载体 | 他方能否写 |
|---|---|---|---|---|
| **事实（Fact）** | 已发生的原始业务事件，只追加 | `attempts` / 对话会话模块 | `attempt_events`（更正用反向事件，`corrects_attempt_id`）、原始对话消息记录 | 否 |
| **记忆（Memory）** | 对事实与用户明确陈述的可治理表达：断言、摘要、关系；有来源、状态、权威等级 | 记忆模块 | `memory_*` 表（含由现有 `user_memory_facts` 迁移而来的断言） | 否（认知模块只读） |
| **推断（Inference）** | 模型/统计算法对个体模式的估计，可撤销、可重算 | 认知模块 | 认知模块自有推断台账（暂名 `inference_ledger`） | 否（记忆模块只读，且 V1 不消费） |
| **业务决策（Decision）** | 掌握度、测评、计划、排序等业务结论 | `attempts` / `assessment` / `planning` / `tutor` 等业务模块 | `user_knowledge_states`、`user_capability_states`、`goals/plans/tasks` 等 | 否 |

**硬规则**：任何一条数据必须能回答「它属于哪一类」。四类之间**禁止混存、禁止互相冒充**。尤其：掌握度（`user_knowledge_states`，Beta 后验 `evid_a/evid_b`）是 `attempts` 的业务权威，认知模块不得产出与之并列的权威数值；AI 推测不得冒充用户主动陈述。

### A.2 模块职责与依赖方向

```
            上层（tutor / planning / diagnosis / 前端 / 评估层）
               │ 读记忆契约          │ 读推断契约
               ▼                     ▼
   ┌──────── 记忆模块 ◄──────── 认知模块 ────────┐
   │ 拥有 memory_* 表   只读依赖  拥有推断台账    │
   │ 提供：事件读取门面、断言/摘要读取、变更流    │
   └────────────┬────────────────────┬───────────┘
                ▼ 只读镜像            ▼ 只读（经记忆契约或 attempts/planning 公开契约）
              attempts / 对话源       attempts / planning（权威业务模块）
```

**依赖方向（单向）**：认知 → 记忆（只读，经契约）；认知 → `attempts` / `planning`（只读，经各自公开契约或记忆提供的事件读取门面）；记忆 → `attempts` / 原始对话消息（只读镜像/引用）。**记忆模块不得 import 认知模块的任何代码，不得依赖其表。**

**禁止的数据流**：

| 编号 | 禁止流 | 理由 |
|---|---|---|
| P-1 | 认知推断 → 写入任何记忆断言（任何状态，含 `proposed`） | 推断与事实混存；自我确认偏差 |
| P-2 | 记忆模块调用认知模块 | 记忆必须独立运行，不得与未来模型绑死 |
| P-3 | 认知模块写 `attempt_events` / `user_knowledge_states` / `user_capability_states` / `user_memory_facts` / `memory_*` 或直连其他模块内部表 | 越权，破坏单一权威与模块边界 |
| P-4 | 记忆或认知模块跨用户批量读取（显式授权的离线评估作业除外，且只读聚合） | 隔离红线 |
| P-5 | 上层把推断当作事实展示（缺少不确定性标注）或当作指令执行 | 推断 ≠ 事实，建议 ≠ 指令 |
| P-6 | 任何一方自行新增跨模块字段/接口而不走 A.11 | 契约漂移 |

跨模块调用方式：本项目为模块化单体（报告记录 FastAPI + SQLAlchemy 2 async，各模块有 `contracts.py` 与 `depends_on`）。**跨模块主通道是进程内服务契约（Python Protocol + Pydantic 模型）**；HTTP 接口面向前端/上层/运维。具体包路径与注册方式以仓库真实惯例为准，不得臆造。

### A.3 身份、时间与标识契约

**身份与权限**

| 项 | 规则 |
|---|---|
| `user_id` | 只来自认证上下文（`ctx`），**绝不接受客户端传入**；所有读写在仓储层强制注入；按 id 读取时归属不符一律表现为「不存在」（404 语义，防枚举），即 fail-closed |
| `space_id` | 【待确认 DP-1】基线默认：仅记录来源，读取为账号级；可作为可选过滤条件，不得作为权限边界；未经负责人拍板不得改变该语义 |
| 调用上下文 | 跨模块调用必须传 `ctx`（含 `user_id`、`request_id`、`actor_type ∈ {user, system, job}`、`purpose`）；`purpose` 用于用途限制与审计 |
| 响应 | 统一携带 `request_id`；错误体 `{code, message, details, request_id}` |

**统一标识**

| 标识 | 规则 |
|---|---|
| `event_id` | = `attempt_events.attempt_id`（UUID）。学习事件的唯一跨模块标识 |
| `message_id` / `session_id` | 用户主动陈述所锚定的原始对话消息 ID 与会话 ID（UUID/规范字符串），必须与 `utterance_hash` 配对校验 |
| `client_attempt_id` | 端侧幂等键，同一值 = 同一事件（保留，供未来端云合并，当前不实现端侧） |
| `assertion_id` / `summary_id` / `change_id` / `inference_id` / `run_id` | UUID，由各自所有者生成 |
| `change_seq` | 记忆变更流的单调递增序号（同一变更流内严格递增，允许空洞） |
| `EventCursor` / `ChangeCursor` | 不透明字符串（服务端编码，客户端不得解析）；事件游标按**服务端写入顺序**（`created_at`, `attempt_id`）而非业务发生时间 |
| `scope_hash` | `sha256(规范化 JSON)`，规范化规则（键排序、UTC 时间、去空白）写入契约文件并有测试向量 |

**时间字段（全部 UTC，ISO-8601，带时区）**

| 字段 | 含义 | 谁写 |
|---|---|---|
| `occurred_at` | 业务发生时间（来自事件或用户发言） | 事实 |
| `recorded_at` | 系统记录时间 | 各所有者 |
| `valid_from` / `valid_to` | 业务有效区间；`valid_to IS NULL` = 当前有效 | 记忆断言 |
| `as_of` | 计算所依据的数据截止点（事件游标或时间） | 认知推断、历史检索 |
| `computed_at` | 推断实际计算时间 | 认知推断 |
| `deleted_at` | 软删时间（D-002） | 所有者 |

**证据引用（`EvidenceRef`，两个模块共用的值对象）**

| 字段 | 说明 |
|---|---|
| `kind` | `event_set`（显式事件 id 集合，固定）、`event_query`（可重算的查询：`user_id` + 过滤条件 + `as_of`）、`user_utterance_set`（经核验的用户主动陈述消息集合，仅用于用户明确表达的偏好/目标/习惯/纠正）或 `composite`（上述来源的组合） |
| `event_ids` | `kind=event_set` 或含事件时必填（大集合允许存哈希 + 条数并附可展开方法，由契约文件规定上限） |
| `utterance_refs[]`（可选） | `[{message_id, session_id, utterance_hash, recorded_at}]`；用户主动陈述作为独立证据时必填，禁止仅凭 AI 总结构造 |
| `query` | `kind=event_query` 时必填（过滤条件的规范化 JSON） |
| `count` | 证据总条数（`len(event_ids) + len(utterance_refs)`） |
| `scope_hash` | 见上 |
| `memory_refs[]`（可选） | `[{assertion_id, version}]`，仅认知侧在读取记忆断言作为输入时使用 |
| `planning_refs[]`（可选） | `[{entity_type, entity_id, version}]`（`entity_type ∈ {task, capacity_ledger, exam_date}`），仅认知侧在读取 Planning 公开契约作为输入时使用 |
| `source_of_truth` | 数组，取值子集自 `{attempt_events, conversation_messages, planning_public_contract}`（扩展来源须走 A.11） |

### A.4 统一词表（枚举唯一口径）

**记忆断言状态 `memory_assertion.status`（规范名）**

| 状态 | 含义 | 允许迁移 |
|---|---|---|
| `proposed` | 候选，未治理 | → `accepted` / `rejected` |
| `accepted` | 当前有效 | → `superseded` / `conflicted` / `retracted` / `archived` |
| `conflicted` | 与其他断言矛盾，待裁决 | → `accepted` / `superseded` |
| `superseded` | 被新断言取代 | → `conflicted`（仅用户可重开） |
| `rejected` | 治理拒绝 | 终态（可重提为新 `proposed`） |
| `retracted` | 用户撤回 | 终态 |
| `archived` | 归档，不参与默认检索 | → `accepted`（恢复） |
| `deleted` | 物理删除（仅删除日志保留） | 终态 |

**遗留别名（兼容现有 API/数据）**：现有表值 `active` ≡ `accepted`，`archived` ≡ `archived`。现有 `/api/v1/memory/facts*` 四个接口的请求/响应枚举保持原样（`active/archived`），内部映射到规范名；新接口使用规范名。映射表写入契约文件并有测试。

**权威等级 `authority_level`（仅记忆断言使用）**

| 等级 | 四值枚举 | 含义 | 默认 confidence |
|---|---|---|---|
| L0 | `official` | 官方/系统权威（考纲、教材、系统规则） | 0.95 |
| L1 | `verified` | 已核验（教师确认、人工复核） | 0.85 |
| L2 | `self_report` | 用户自述（须绑定可核验 `user_utterance` 证据） | 0.60 |
| L3 | `model_inference` | 模型/LLM 抽取的观察、摘要 | 0.50 |
| L4 | `self_report` + `source_trust=external_unverified` | 外部未核验 | 0.40 |

冲突默认 L0 > L1 > L2 > L3 > L4；同级比 `valid_from`；同时间保留 `conflicted` 交用户裁决；用户可覆盖 L3/L4，不可静默覆盖 L0（需显式 `override_reason`）。【待确认 DP-3】
`confidence` 是**来源可靠度启发值，默认未校准**，响应中必须带 `confidence_calibrated=false`（除非有校准证据）。**记忆断言的 `authority_level`/`confidence` 与认知推断的不确定性不可比较，上层不得混用。**

**证据来源类型 `evidence.source_kind`（严格区分证据门与断言来源）**

| 取值 | 含义 | 可否直接支撑 `accepted` |
|---|---|---|
| `attempt_event` | `attempt_events` 中的学习/作答事实事件 | 是（过证据门后） |
| `user_utterance` | 用户主动陈述的原话（必须绑定 `message_id`、`session_id`、`utterance_hash`） | 是（形成 `proposed` 候选，经用户显式确认或既定确认规则后可转 `accepted`） |
| `system_observation` | 系统规则从客观行为/日程观测到的统计事实 | 是（过规则证据门后） |
| `ai_extraction` | LLM/模型从对话或事件中抽取、总结的推测 | **否**（仅可形成 `proposed` 候选且 `authority_level=L3 model_inference`，必须经用户确认或独立客观证据核验后方可转 `accepted`，严禁冒充 `user_utterance`） |

**其他记忆枚举**

| 名称 | 取值 |
|---|---|
| `assertion_type` | `fact` / `preference` / `goal` / `observation` / `summary` |
| `origin_type` | `user_stated` / `system_observed` / `ai_inferred` |
| `evidence_role` | `supports` / `contradicts` / `context` |
| 冲突 `kind` / `status` | `time_varying` / `fixed`；`detected` / `conflicting` / `resolved` / `superseded` |
| 记忆层级 `tier` | `short`（轨迹）/ `mid`（摘要）/ `long`（综合） |

**认知推断状态 `inference.status`**

| 状态 | 含义 | 允许迁移 |
|---|---|---|
| `active` | 当前有效 | → `superseded` / `revoked` / `expired` / `stale` |
| `stale` | 依据可能已变化，等待重算；默认不返回 | → `superseded`（重算产生新记录）/ `revoked` / `expired` |
| `superseded` | 已被新版本/新证据的结果取代 | 终态 |
| `revoked` | 撤销（证据失效、用户申诉、治理） | 终态，不得回到 `active`，需新建 |
| `expired` | 超过有效期 | 终态 |

软删与状态**正交**：`deleted_at IS NOT NULL` 即对一切读取不可见；保留期内可恢复；到期由独立清理任务物理删除（D-002，须待 DP-4 确认后方可启用生产物理清理）。状态变更以**追加状态事件**表达，不覆盖历史。

`recompute_state`（独立字段）：`none` / `requested` / `running` / `failed`，附 `recompute_reason`、`last_recomputed_at`。

**推断输出模式与证据阶段**

| 字段 | 取值 |
|---|---|
| `output_mode` | `abstained`（拒绝输出）/ `interval_only`（只给区间）/ `point_with_interval`（点估计 + 区间） |
| `evidence_stage` | `S0` 无数据（有效样本 0）/ `S1` 极稀疏（1–4）/ `S2` 稀疏（5–15）/ `S3` 中等（16–40）/ `S4` 充分（>40）——阈值为调研推荐值，认知主 Agent 须在仓库内以实测校验，改动走 A.11 |
| `abstain_reason`（`abstained` 必填） | `insufficient_data` / `interval_too_wide` / `data_quality_failed` / `censoring_unavailable` / `version_unsupported` / `policy_blocked` / `source_unavailable` |
| `calibration.status` | `calibrated` / `uncalibrated` / `insufficient_data` |

**变更流种类 `change.kind`**

`event_corrected`、`event_deleted`、`message_deleted`（用户原始发言被删除）、`events_erased`（账号/范围擦除）、`assertion_created`、`assertion_accepted`、`assertion_superseded`、`assertion_conflicted`、`assertion_rejected`、`assertion_retracted`、`assertion_archived`、`assertion_deleted`、`summary_rebuilt`、`memory_erased`。
新事件的**追加**不进入变更流，由事件游标读取（见 A.5 MR-1）。

### A.5 记忆 → 认知：数据契约（记忆模块为提供方）

> 所有接口均为只读，均要求 `ctx`，均带 `contract_version`。**不支持的能力必须显式返回 `capability_unsupported`，禁止静默返回空结果**（空结果与「不支持」是两种完全不同的语义）。

| 编号 | 接口（Protocol 名为建议） | 输入概念 | 输出概念 | 失败语义 |
|---|---|---|---|---|
| **MR-0** | `ContractCapabilities.get()` | — | `contract_version`、各 MR 接口支持情况（`supported/unsupported/degraded`）、事件载荷白名单版本、是否存在变更流 | 永不因功能缺失而失败 |
| **MR-1** | `EvidenceEventReader.list_events` / `get_events` | `user_id`（来自 ctx）；`time_range`（按 `occurred_at`）；`after: EventCursor`；`limit`；`filters`（`knowledge_point_ids`、`question_ids`、`evidence_type`、`space_id` 可选）；`as_of`；`event_ids`（get） | `EventView[]` + `next_cursor` + `watermark` | 事件不属于该用户 → 视为不存在；游标非法 → `invalid_cursor` |
| **MR-2** | `MemoryReadService.list_assertions` / `get_assertion` | `status` 过滤（默认仅 `accepted` 且 `valid_to IS NULL`）；`valid_at`/`as_of`；`subject`；`predicate`；`authority_min`；`origin_type`；`updated_since`；分页 | `AssertionView[]` | 非本人 → 视为不存在 |
| **MR-3** | `MemoryReadService.get_assertion_evidence` | `assertion_id` | `EvidenceLink[]`（`source_kind`、`event_id?`、`message_id?`、`session_id?`、`utterance_hash?`、`evidence_role`、`quote?`、`relevance_score?`） | 同上 |
| **MR-4** | `MemoryReadService.list_summaries` | `tier`、`scope`、`generated_since`、分页 | `SummaryView[]`（派生物，可重建） | 层级未启用 → `capability_unsupported` |
| **MR-5** | `SourceChangeFeed.get_changes` | `after: ChangeCursor`；`limit`；`kinds` 过滤；`user_id` 可选（缺省为授权范围内全部用户，仅 `actor_type=job`） | `ChangeRecord[]` + `next_cursor` + `feed_watermark` | **无变更记录机制 → `capability_unsupported`，不得返回空列表** |
| **MR-6** | `SourceChangeFeed.find_references` | `event_ids[]` / `message_ids[]` | 引用这些事件或消息的记忆断言 id 列表（推断侧反查由认知模块自己提供，见 A.6） | 不存在 → 空列表（不是错误） |

**`EventView`（事件的只读投影）**：`event_id`、`user_id`、`space_id?`、`question_id?`、`knowledge_point_id?`、`evidence_type`、`is_correct?`、`occurred_at`、`recorded_at`、`payload_hash`、`corrects_event_id?`、`event_schema_version`、`payload_projection`。
- `payload_projection` 是**白名单键投影**（最小必要原则），每个键标注 `provenance ∈ {parsed, fallback, absent}`；白名单内容（如是否使用提示、作答用时、完成状态、时间窗等）在阶段 1 由两个主 Agent 依据仓库真实事件载荷审计后，经 **CP-001** 确定。**任何一方不得假设载荷键名。**
- 事件读取门面是对 `attempts` 权威的**只读透传**：它不是记忆，不缓存为事实，不改写字段含义，必须保留 `payload_hash` 供完整性核对。若断言引用了用户主动陈述（`source_kind=user_utterance`），认知侧通过 MR-2/MR-3 获取其脱敏结构化摘要与 `utterance_refs` 元数据，默认不暴露原始对话全文。

**`AssertionView`**：`assertion_id`、`subject_type`、`subject_id`、`predicate`、`object_value`、`object_type`、`assertion_type`、`origin_type`、`source_kinds[]`、`authority_level`、`confidence`、`confidence_calibrated`、`status`、`valid_from`、`valid_to`、`recorded_at`、`updated_at`、`version`、`supersedes_id?`、`conflict_group_id?`、`content`、`evidence_summary{count, roles, source_kinds}`、`review_required`（布尔，与 `status` 正交：引用的事件或消息被更正/删除后置真，等待复核，**不改变 status**）、`derivation_run_id?`、`schema_version`。
**`SummaryView`**：`summary_id`、`tier`、`scope`、`content`、`source_assertion_ids[]`、`source_event_count`、`generated_at`、`generator_version`、`status`（`active/stale/superseded`）。摘要永远是**派生物**，不得成为唯一存储。
**`ChangeRecord`**：`change_seq`、`change_id`、`user_id`、`kind`、`target_type`、`target_id`、`target_version?`、`effective_at`、`recorded_at`、`detail{}`（如更正事件的 `corrects_event_id` 或 `message_id`）。条目不可变、至少一次投递。

### A.6 认知 → 上层：数据契约（认知模块为提供方）

**推断记录 `InferenceRecord`（共享基础字段 + 按 `task_type` 分型的 `value` 结构）**

1. **共享基础字段（所有 `task_type` 必填，缺一拒绝写入）**：
   - `inference_id`：UUID
   - `user_id`：归属（仓储层强制）
   - `is_inference`：恒为 `true`；序列化输出中不可省略
   - `task_type`：推断对象类型。V1 授权范围：`task_completion_probability`、`behavior_pattern`；受限收窄：`change_signal`；预留不实现：`preference`、`strategy_effect_readout`、`memory_value_hint`、`priority_hint`
   - `subject`：`{type, id}`（如任务、知识点、时段桶）
   - `scope`（适用范围）：`{time_window?, knowledge_point_ids?, task_kind?, space_id?, population_prior_used: bool, valid_until?}`
   - `output_mode` / `evidence_stage` / `abstain_reason?`：见 A.4
   - `uncertainty`：`{calibration{status, method?, ece?, evaluated_on_version?}, coverage_note?, method_note?}`（区间随具体数值/概率型 `value` 结构携带，不再强制所有任务共用单一 `[lower, upper]` 顶层结构）
   - `evidence_sufficiency`：`{n, effective_n, min_required, sufficient: bool}`
   - `evidence_ref`：见 A.3 `EvidenceRef`（可含 `memory_refs[]` 与 `planning_refs[]`）
   - `model`：`{model_name, model_version, feature_version, algorithm_version, schema_version}`（缺任何一项拒绝写入）
   - `as_of` / `computed_at`：见 A.3
   - `status` / `status_reason` / `supersedes_id?`：见 A.4
   - `recompute_state` / `recompute_reason?` / `last_recomputed_at?`：见 A.4
   - `caveats[]`：强制免责标签，如 `descriptive_not_causal`、`population_prior_dominant`、`not_authoritative_mastery`、`cause_unknown`（不满足不得输出）
   - `deleted_at?` / `deleted_by?` / `delete_reason?`：软删（D-002）
   - `inference_key`：幂等键 = `sha256(user_id｜task_type｜subject｜scope_hash｜evidence_scope_hash｜model_name｜model_version｜feature_version)`
   - `series_key`：`(user_id, task_type, subject, scope)`；同一 `series_key` 同时至多 1 条 `active` 且未软删（部分唯一索引或等价保证）

2. **按 `task_type` 分型的 `value` 结构（应用层 Pydantic 判别联合校验）**：

| `task_type` | `result_kind` | `value` 结构化载荷 | 区间/不确定性约束 |
|---|---|---|---|
| `task_completion_probability`（概率部分） | `probability_prediction` | `{p_done: float, interval: {level: float, lower: float, upper: float}}` | 必填 `[0, 1]` 置信/预测区间 |
| `task_completion_probability`（耗时部分，或独立 `task_duration_prediction`） | `duration_prediction` | `{expected_minutes: float, interval: {level: float, lower_minutes: float, upper_minutes: float}, unit: "minutes"}` | 必填非负时间预测区间 |
| `behavior_pattern` | `pattern_finding` | `{dimension: str, stratum: str, metric_name: str, observed_rate: float, baseline_rate: float, interval: {level: float, lower: float, upper: float}, support_n: int, pattern_state: str}` | 必填比例区间与 `support_n` |
| `change_signal` | `change_detection` | `{detected: bool, change_point_at?: datetime, change_point_event_id?: UUID, metric_before?: float, metric_after?: float, statistic?: float, threshold?: float, detector_name: str}` | **不强制数值区间**；`uncertainty` 必须说明误报基线与 `cause_unknown` |
| 预留类型（`preference` / `strategy_effect_readout` / `memory_value_hint` / `priority_hint`） | 按各自预留 Schema | V1 不实现；启用前须通过 A.11 定义 `value` 结构 | 按任务性质定义 |

**认知模块对上层提供的读接口（语义）**：`InferenceReadService.list_inferences`（按 `task_type`/`subject`/时间范围/`status` 过滤，默认只返回 `active` 且未软删；空结果不是错误；无权限不泄露存在性）、`get_inference`（含证据引用）、`find_inferences_by_events`（反查）。撤销、重算请求为受权限控制的管理接口（用户申诉可触发撤销请求）。

**上层使用规则**：展示推断必须同时展示不确定性与 `evidence_stage`；`abstained` 必须如实呈现为「还不能判断」，不得用默认值替代；推断只能影响**建议**，不得绕过用户选择直接执行高影响操作（用户选择优先，AI 辅助决策）。

### A.7 事件协作机制

**传输与投递**：**拉模式（pull）**，不引入消息队列/事件总线（D-002，且仓库当前无事件总线）。变更流是记忆模块自有表（outbox 式）+ 只读接口 MR-5。投递语义为**至少一次**，消费者必须幂等。

**触发矩阵**

| 事件 | 触发谁 | 动作 |
|---|---|---|
| `attempt_events` 新增 / 用户主动陈述提交 | 记忆：按游标/入口增量摄取；认知：按事件游标增量读取 | 记忆：归一化、候选形成、必要时更新断言；认知：标记受影响序列为「脏」，防抖后增量更新或重算 |
| 事件被更正（反向事件 / `corrects_attempt_id`） | 记忆：产生 `event_corrected` 变更，并将引用它的断言置 `review_required=true`；认知：消费该变更 | 认知：反查引用 → 受影响推断置 `stale` → 重算 |
| 事件/原始消息删除 / 账号擦除 | 记忆：`event_deleted` / `message_deleted` / `events_erased` / `memory_erased` | 记忆：删除传播（无剩余有效 `supports` 证据的断言撤销/失效）；认知：受影响推断 `revoked`（证据不可恢复）或 `stale` 后重算，并软删相关中间状态 |
| Planning 数据更正 / 删除 | 认知（经 Planning 公开契约变更水位） | 认知：受影响任务/容量推断置 `stale` 重算，或源记录删除时置 `revoked` |
| 用户对断言：确认 / 纠正 / 拒绝 / 撤回 | 记忆：状态迁移并写 `assertion_*` 变更 | 认知：若该断言曾作为输入（`memory_refs`）→ 受影响推断 `stale` |
| 断言被取代/冲突/过期 | 记忆 | 同上 |
| 模型 / 特征 / 算法版本变更 | 认知内部 | 按 `scope_hash` + 版本找出受影响推断，批量重算，旧记录 `superseded`，**不物理删** |
| 记忆侧抽取器 / embedding / 摘要版本变更 | 记忆内部 | 仅重算记忆派生物，**不产生**面向认知的语义变更（除非断言内容变化） |
| 定时 | 双方各自作业 | 记忆：衰减/过期/清理（DP-4 确认前仅 `dry_run`）；认知：过期扫描、漂移检查、软删保留期清理（DP-4 确认前仅 `dry_run`） |

**重复事件**：事件以 `event_id` 去重；用户主动陈述以 `(session_id, message_id)` 去重；变更以 `change_id` 去重；推断以 `inference_key` 去重。消费者保存处理高水位 + 近期已处理 id 窗口。重复处理结果必须与首次逐字段一致（除 `request_id` 等运行元数据）。
**乱序事件**：`occurred_at` 与 `recorded_at` 不保证同序；游标按写入顺序。凡「迟到事件」（`occurred_at` 早于已纳入的最大发生时间）：对**可交换的累加型统计**允许增量合并；对依赖顺序的特征（连续序号、窗口规律、趋势）**必须回算受影响窗口**，不得原地增量。
**游标与可见性空洞**：变更序号/游标可能因事务提交顺序出现「后提交、先编号」。消费者读取时必须使用**安全回看窗口**（从 `cursor − safe_lag` 重读并去重）；`safe_lag` 为可配置项，默认值须在 PostgreSQL 下实测后确定，不得写死未经验证的数字。
**失败与重试**：每条待处理项有独立状态（`pending/running/succeeded/failed/dead`）；有界指数退避 + 抖动；超过上限进入 `dead` 并暴露在监控与运维查询里；**单条毒数据不得阻塞游标前进**；可手动重放。所有失败可观测（计数、年龄、最后错误）。
**幂等性**：写入接口接受客户端 `idempotency_key`，服务端同时做内容哈希去重；并发下依赖**数据库唯一约束**（`ON CONFLICT`），不得只靠应用层内存比较（报告已记录现有实现依赖 Python 比较、无唯一索引，属缺陷）。
**最终一致性**：两个模块通过变更流**最终一致**，不要求跨模块事务。每个推断带 `as_of`，读取方可得知其依据的数据截止点。契约保证：证据被确认失效后，相关推断最迟在认知消费者**下一个拉取周期**内转为 `stale` 或 `revoked`；在该窗口内，默认读取仍可能返回 `active`（窗口长度 = 拉取周期，必须在契约文件中给出实测值）。为需要更强保证的读取方提供 `consistency=strict` 选项：读取时同步核对其引用证据是否已出现在变更流中，命中则按 `stale` 处理。拉取周期与 `strict` 的代价在阶段 5 实测后写入契约，实测前不得宣称具体数值。

### A.8 版本、撤销与删除语义

| 主题 | 规则 |
|---|---|
| 版本 | 记忆断言有 `version`（乐观锁，纠正需带 `expected_version`）+ 只追加的 `memory_revision`；推断有版本三件套 + `schema_version`；不同 `estimator_version`/`algorithm_version` 的状态**不可比、不可合并** |
| 撤销与删除（四分法，D-002） | 严格区分四类操作，不得混用：<br>1. **记忆/推断撤销**（记忆 `retract` / 认知 `revoked`）：业务状态终态，保留审计与修订记录（谁、何时、为何），检索不可见，不可恢复为 `active`/`accepted`；<br>2. **记忆/推断删除**（软删 + 保留期后物理清理）：置 `deleted_at/deleted_by/delete_reason`，读取立即过滤；保留期内可恢复；保留期**默认建议值为 30 天（【待确认 DP-4】）**，清理任务每日一次；**在项目负责人明确确认保留期前，禁止对生产数据执行物理清理（仅允许 `dry_run`）**，且任何情况下不允许跳过软删直接物理删除；<br>3. **源事件/源消息删除传播**（`event_deleted` / `message_deleted`）：源数据删除后，仅依赖该源的记忆断言失效/撤销，关联认知推断置 `revoked` 或 `stale` 重算；<br>4. **账号级擦除**（`events_erased` / `memory_erased`）：经二次确认，走独立擦除流水线立即清除全部记忆、推断台账、中间状态及模型个体参数残留，写入删除日志与 `residual_risk`。 |
| 重算 | 重算是对**同一输入范围、新版本**产生**新记录**，旧记录 `superseded`；不得原地覆盖。`dry_run` 必须支持 |
| 溯源 | 任何派生物可回答：依据哪些事件/原话/断言/计划引用、哪个版本、何时、由谁/哪个作业产生；派生物可删除、可重算，**事实永不被派生物覆盖** |
| 擦除传播 | 事件/消息/账号擦除后：记忆断言、证据链接、索引、摘要、缓存；认知推断、台账、重算中间状态、**模型状态中可能残留的个体信息**，均须有失效/删除路径并留日志；备份残留在日志 `residual_risk` 中如实记录 |

### A.9 一致性、错误与可观测性

**统一错误码（跨模块共用的最小集合，模块可扩展，不得改变含义）**

`401 user_required`、`404 *_not_found`（含无权限，防枚举）、`409 version_mismatch`、`409 idempotency_conflict`、`422 validation_failed`、`422 evidence_required`、`422 invalid_cursor`、`422 capability_unsupported`、`429 rate_limited`、`503 dependency_unavailable`（附 `degraded` 说明）。
**降级原则**：记忆不可用 → 认知对依赖它的任务返回 `abstained` + `source_unavailable`，不得用缓存冒充实时；认知不可用 → 对记忆模块**零影响**（P-2）。
**最小可观测集**：每个跨模块接口的调用量、错误率、p95 延迟；变更流积压（最老未消费年龄）；`dead` 项数；重算队列深度；软删待清理量。

### A.10 契约测试包（Contract Test Kit）

两个主 Agent 必须共同维护一套**可独立运行**的契约测试，位置遵循仓库测试目录惯例（建议 `backend/tests/contract/memory_cognitive/`），**按文件分属，不共写同一文件**：

| 文件归属 | 内容 |
|---|---|
| 记忆主 Agent | 提供方测试：对真实记忆实现与「内存假实现」验证 MR-0…MR-6 的形状、过滤、归属隔离、`capability_unsupported` 语义、游标重放与去重、三源证据区分 |
| 认知主 Agent | 消费方测试：以「内存假记忆」驱动认知管线，验证对 MR-* 的使用、对 `capability_unsupported` 的降级、幂等与乱序处理 |
| 共同引用（只读） | `contract_fixtures/`：规范化与 `scope_hash` 的测试向量、示例 `EventView`/`AssertionView`/`InferenceRecord`（含各 `task_type` 分型）JSON；**修改必须走 A.11** |

每个模块必须提供**内存假实现**（in-memory fake）与 Pydantic 模型，使对方在**对方模块尚未完成**时也能独立开发与测试。禁止在测试中假装对方已确认契约。

### A.11 接口变更机制

**文件**：流程模板与规则写入 `docs/architecture/module-interface-change-proposal.md`；每个提案一个文件，置于 `docs/architecture/interface-proposals/CP-<序号>-<slug>.md`。

**提案必须包含**：1 提出方；2 需求背景与使用场景；3 对应任务；4 当前契约缺口（引用仓库真实代码位置）；5 字段、接口与语义（含请求/响应/错误）；6 数据权威与来源；7 隐私与权限；8 删除、更正与版本影响；9 兼容性影响（API、前端、既有数据）；10 数据库迁移方案、回滚与历史数据处理；11 测试要求；12 对对方模块的影响；13 待协调问题；14 审核记录。

**状态机**：`draft → submitted → in_review → (accepted | changes_requested | rejected) → merged_into_contract → implemented`。

**规则**

1. 只有**对方模块的主 Agent**（或项目负责人）能将提案置为 `accepted`。**提出方不得自审，不得代对方签认，不得在文档、代码注释、测试或报告中声称对方已确认——除非存在对方主 Agent 实际写下的审核记录（审核者标识、时间、结论）。**
2. 对方无响应时：提案保持 `submitted`；提出方可在**特性开关之后**基于「已确认契约」继续，并在阶段报告中如实标注「等待对方确认」；超过一个阶段仍无响应则升级给项目负责人仲裁。
3. 契约版本语义：加字段/加接口 = MINOR（须评审）；删改语义/破坏兼容 = MAJOR（须评审 + 过渡期 + 迁移计划）；仅修订说明 = PATCH。
4. `accepted` 之后，由**提出方**更新 `memory-cognitive-contract.md` 并附变更日志；更新前先 `git pull`/核对当前版本，避免覆盖对方改动。
5. 紧急且仅影响自身内部的改动不需要提案；**只要改动了 A.3–A.8 中任何跨模块可见的字段、枚举、状态、接口或语义，就必须走提案。**

**预登记的待提案项（调研已识别，首批需处理）**

| 编号 | 主题 | 提出方（建议） | 摘要 |
|---|---|---|---|
| CP-001 | 事件读取门面与载荷白名单 | 认知 | 现有记忆侧对 `attempt_events` 的只读镜像仅 8 列；认知需要更多字段与载荷键。须先审计真实载荷再定白名单（对应调研 A3 / C1–C4） |
| CP-002 | 推断台账边界声明 | 认知 | D-001 已允许新增独立推断承载；提案用于让记忆方确认「台账不属记忆、记忆无需实现」、软删语义与反查接口（对应接口提案 1） |
| CP-003 | 源数据变更传播（变更流 MR-5 / MR-6） | 认知提出需求，记忆实现 | 对应接口提案 2；拉模式；`capability_unsupported` 语义 |
| CP-004 | 状态词表与遗留别名 | 记忆 | 固化 A.4 与遗留 `active/archived` 映射 |
| CP-005 | 契约测试包与假实现位置 | 双方 | A.10 的目录与命名 |

### A.12 共享资源协调协议

**共享资源**：① `docs/architecture/memory-cognitive-contract.md`；② Alembic 迁移链（报告记录：唯一 head 为 `011_merge_calibration_tutor`，**须以仓库实际为准**）；③ 模块注册/路由装配入口（如 `main.py`/`create_app()`）；④ `settings`/配置；⑤ `docs/architecture/` 下共享文档；⑥ 公共测试夹具与 `conftest`；⑦ 依赖锁文件（`pyproject.toml`/锁文件）。

| 规则 | 内容 |
|---|---|
| 契约文件 | **单写者**：基线 v0.2 由**记忆主 Agent** 在阶段 1 首次落盘（内容取自本附录，不得改写含义）；认知主 Agent 在其不存在时**不得自行创建**，只以本附录为只读参考并在阶段 1 报告中注明；此后任何改动按 A.11，由提出方在对方 `accepted` 后修改 |
| 迁移链 | 任何时刻仓库只允许**一个 head**。新增迁移前先拉取并核对 `alembic heads`；两个模块的迁移**串行**合入：先登记再写（见下），后合入者负责 rebase，如产生分叉由后合入者新增 merge 迁移。迁移文件名与 revision 不得复用；每个迁移必须有可执行 `downgrade` 与历史数据兼容说明 |
| 登记簿 | 在 `docs/architecture/shared-resource-ledger.md` **只追加**记录（每个主 Agent 只写自己的行）：资源、操作意图、涉及文件、状态（`claimed/in_progress/merged/abandoned`）、时间。操作共享资源前先查登记簿 |
| 共享文件修改 | ③④⑥⑦只做**最小、可回退的加法**（注册自己的路由/配置项/夹具/依赖），不重排、不格式化他人内容；依赖新增需说明许可证与锁定版本 |
| 子 Agent | 子 Agent **不得**直接修改共享资源；其产出由所属模块主 Agent 复核后统一提交 |

### A.13 契约相关的待确认项（项目负责人拍板前按「基线默认」执行）

| 编号 | 问题 | 基线默认 | 影响 |
|---|---|---|---|
| DP-1 | 记忆读取：账号级 / space 级 | 账号级；`space_id` 仅来源与可选过滤 | 隔离实现、检索过滤 |
| DP-2 | 用户主动陈述作为独立证据来源的规则 | **允许作为独立证据来源**（`source_kind=user_utterance`）：用户明确表达的目标、偏好、习惯、纠正，须绑定原始 `message_id`、`session_id` 与 `utterance_hash`，先进入 `proposed` 候选，经用户显式确认后转 `accepted`；严格区分用户原话（`L2 self_report`）、系统观测（`L0/L1`）与 AI 推断（`L3 model_inference`），AI 推测禁止冒充用户原话或跳过确认转正 | 证据模型、MR-1/2/3、`EvidenceRef` |
| DP-3 | 权威等级优先级与用户覆盖权 | 按 A.4 | 冲突裁决 |
| DP-4 | 保留期与擦除范围（含备份） | 软删保留期**默认建议值为 30 天（待确认）**；**确认前严禁对生产数据执行物理清理（仅允许 `dry_run`）**；明确区分记忆撤销、记忆删除、源事件删除与账号级擦除；备份残留如实记录 | 删除闭包、合规 |
| DP-5 | 是否允许云端 LLM / embedding | **不允许**；仅自建网关，且网关默认不可用时必须可降级 | 记忆形成、检索 |
| DP-6 | 掌握度归属（调研 B1） | 掌握度/能力等级属 `attempts`；认知模块**不产出**权威掌握度数值 | 认知任务范围 |
| DP-7 | 事件读取门面所在模块与暴露字段（调研 A3） | 在记忆模块提供只读透传门面，字段经 CP-001 | 数据读取 |
| DP-8 | 认知模块代码位置（调研 A6） | `modules/cognitive/`（只读依赖业务表） | 工程结构 |
| DP-9 | 删失标记由谁派生（调研 A4） | 认知侧派生并版本化 | 完成概率数据正确性 |
| DP-10 | 记忆状态词表两套命名的统一 | 采用 A.4 规范名 + 遗留别名 | 迁移与 API |
| DP-11 | 记忆日成本上限、延迟预算、成功指标阈值 | 无默认数值；调研中的数字均为「待实测的建议值」，实测前不得写成验收事实 | 验收门槛 |

### A.14 契约生效与签认

契约视为**已生效**，当且仅当：`docs/architecture/memory-cognitive-contract.md` 存在，且其「签认记录」小节中，**记忆主 Agent 与认知主 Agent 各自**写有：审阅的契约版本/提交号、日期、结论（`approved` / `approved_with_conditions` / `rejected`）及条件。
- 任一方缺失 → 契约状态为 `proposed-baseline`：双方可按本基线开发，但所有报告必须标注「契约未经对方确认」。
- 任何 Agent 不得为对方填写签认。若只有一方在线，如实标注，等待或升级。
- 签认记录模板：`| 角色 | Agent 标识 | 审阅版本 | 日期 | 结论 | 条件/备注 |`。
