# CP-001 事件读取门面与载荷白名单

| 项 | 内容 |
|---|---|
| 编号 | CP-001 |
| 状态 | `submitted` |
| 提出方 | 专用认知模型主 Agent |
| 对方角色 | 受理方：记忆模块主 Agent（门面由记忆侧提供） |
| 创建日期 | 2026-12-10 |
| 版本级别 | MINOR（新增只读接口与投影字段；不改 `attempt_events` 结构、不改既有 HTTP 接口） |
| 上位依据 | 契约 A.5 MR-0 / MR-1（第 199–210 行）、A.3（第 80–115 行）、A.13 DP-1 / DP-7（第 351、357 行）；A.11 预登记表第 329 行 |

---

## 1. 提出方

专用认知模型主 Agent 提出需求；记忆模块主 Agent 为实现方与受理方。

认知侧只读依赖，不写 `attempt_events`、不写 `memory_*`（契约 A.2 P-3，第 62 行）。本提案所有内容均不改变 `attempts` 对事件的权威地位（A.1，第 33 行）。

---

## 2. 需求背景与使用场景

认知模块的 V1 任务（任务完成概率、行为规律）需要按账号增量读取学习事件。现有可用的读取面有两处，都不满足需要：

1. `memory` 模块内置的只读 Core 镜像只有 8 列（`backend/app/modules/memory/models.py:59-71`），且该镜像被 `SqlMemoryService._load_events` 固定用于证据校验（`backend/app/modules/memory/service.py:97-131`），没有面向外部的通用读取接口；
2. `attempts` 的 `GET /attempts` 是**前端接口**，按 `space_id` 强过滤、按 `created_at` 倒序分页（`backend/app/modules/attempts/service.py:1343-1345`、`1369-1374`），不能作为认知的增量数据源。

**真实场景（行为规律发现的 V1 最小链路）**：

- 场景 A：认知作业按账号拉取「过去 30 天某知识点的全部作答事件」，计算 `hour_of_day` 维度上的完成率与区间。需要 `occurred_at`、`knowledge_point_ids`、`is_correct`、`duration_ms`，并需要稳定游标避免重复与遗漏。
- 场景 B：任务完成概率需要区分「独立作答」与「看过解析/用了高等级提示」的样本（删失处理依赖此信息）。需要 `evidence_type`、`hint_level_used`、`viewed_solution_before_answer`、`is_retest`、`parent_attempt_id`。
- 场景 C：耗时估计需要 `duration_ms`，且在旧数据缺失时必须能区分「值为 0」与「没有记录」。

因此需要：**一个账号级、只读、带游标的事件门面**，以及**一个显式的载荷白名单**——认知不能假设任何 JSONB 键名（A.5 第 209 行「任何一方不得假设载荷键名」）。

---

## 3. 对应任务

| 任务/条目 | 关系 |
|---|---|
| 契约 A.5 MR-0 `ContractCapabilities.get` | 门面必须声明支持能力与载荷白名单版本 |
| 契约 A.5 MR-1 `EvidenceEventReader.list_events` / `get_events` | 本提案给出其字段与游标语义的可实现版本 |
| 契约 A.5 `EventView`（第 208–210 行） | 本提案补齐 `payload_projection`、`payload_hash` 的落地口径 |
| A.13 DP-7（第 357 行） | 明确门面在记忆模块、字段经 CP-001 确定 |
| A.13 DP-1（第 351 行） | 账号级读取；`space_id` 只作来源与可选过滤 |
| 调研接口 1「读取原始事件」（外部资料 `docs/cognitive-model-interface-requirements.md:21`） | 对应本提案 |

---

## 4. 当前契约缺口（引用真实代码位置）

### 4.1 缺口清单

| 编号 | 缺口 | 真实代码位置 | 说明 |
|---|---|---|---|
| G-01 | `EventView` 要求的 `occurred_at` 在源表不存在 | `backend/app/modules/attempts/models.py:152-154`（只有 `created_at`；全表列见第 109–154 行，未找到 `occurred_at`） | 契约 A.3 第 96 行要求 `occurred_at` 为业务发生时间。当前只能以 `created_at` 兜底，必须标注 provenance |
| G-02 | `EventView` 要求的 `payload_hash` 在源表不存在 | `backend/app/modules/attempts/models.py:109-154`（未找到 `payload_hash`） | 只能由门面计算投影哈希，且必须声明它是「投影哈希」而非「原始行哈希」 |
| G-03 | `event_schema_version` 无对应列 | `backend/app/modules/attempts/models.py:109-154`（未找到） | 只能由门面以常量声明 |
| G-04 | 无账号级（跨 space）事件读取通道 | `backend/app/modules/attempts/service.py:1343-1345`：`conditions = [space_id == ctx.space_id]`，随后才追加 `user_id` | 与 DP-1「账号级读取」冲突。同一用户在不同 space 的事件无法被认知一次性读取 |
| G-05 | 无游标分页，只有 `limit/offset` | `backend/app/modules/attempts/service.py:1322-1331`（参数）、`1369-1374`（`order_by(created_at.desc(), attempt_id.desc()).limit().offset()`） | MR-1 要求 `after: EventCursor` 与 `next_cursor`，且按写入顺序 `(created_at, attempt_id)` 升序（A.3 第 89 行） |
| G-06 | 无按时间范围读取 | `backend/app/modules/attempts/service.py:1326-1330`（过滤器只有 `question_id`、`knowledge_point_id`、`is_retest`） | MR-1 需要 `time_range` |
| G-07 | 记忆侧镜像列不足 | `backend/app/modules/memory/models.py:59-71`、`backend/app/modules/memory/service.py:107-116` | 只有 8 列，缺 `hint_level_used`、`duration_ms`、`corrects_attempt_id`、`question_version`、`is_retest` 等 |
| G-08 | 无通用「载荷」列，只有两个自由 JSONB | `backend/app/modules/attempts/models.py:128`（`step_records`）、`136`（`hint_detail`） | 白名单只能做「键级投影」，无法整块透传 |
| G-09 | 现有读接口返回估算器内部字段 | `backend/app/kernel/contracts/evidence.py:114-142`（`AttemptEventOut` 含 `evidence_weight`、`weight_source`、`soft_evidence_weight`、`parser_confidence`、`estimator_version`） | 直接复用会把 `attempts` 的估算器内部口径暴露给认知，违反「不产出并列权威数值」的边界（A.1 第 38 行） |
| G-10 | 无「归属不符视为不存在」的失败语义 | `backend/app/modules/attempts/service.py:1210-1216` 使用 `NotFound`，但异常码是 `attempt_not_found`，且校验的是 `space_id` | 契约 A.3 第 75 行要求 fail-closed；门面需统一为「不存在」语义，不泄露存在性 |

### 4.2 `attempt_events` 全列审计（共 27 列）

审计对象：`backend/app/modules/attempts/models.py:109-154` 的 ORM 列定义；约束见同文件 `78-107`。

| # | 列名 | 定义位置 | 类型/可空 | 分类 | 是否进白名单投影 | 理由 |
|---|---|---|---|---|---|---|
| 1 | `attempt_id` | `models.py:109-111` | UUID PK | 标识（最小必要） | 顶层字段（非 payload 键） | 事件的唯一跨模块标识（A.3 第 84 行） |
| 2 | `space_id` | `models.py:112-114` | UUID NOT NULL | 标识（最小必要） | 顶层字段 | 只作来源与可选过滤，不作权限边界（DP-1） |
| 3 | `user_id` | `models.py:115` | UUID NOT NULL | 标识（**敏感**） | **不进投影**，仅用于与 `ctx.user_id` 比对 | 契约 A.3 第 75 行：`user_id` 只来自认证上下文；投影里回显会制造越权面 |
| 4 | `question_id` | `models.py:116` | UUID NOT NULL | 最小必要 | 顶层字段 | 按题目聚合的必需键 |
| 5 | `question_version` | `models.py:117` | int NOT NULL | 最小必要（证据口径） | 是 | 题目改版后旧事件归属不变，认知需区分版本 |
| 6 | `stage_tag` | `models.py:118` | str(32) NULL | 最小必要（弱） | 是（absent 常见） | 阶段标记，可用于分段；历史数据多为空 |
| 7 | `evidence_type` | `models.py:120-121` | str(2) NOT NULL + CHECK E1–E6（`models.py:100-102`） | 最小必要 | 是 | 删失与独立样本判定的核心 |
| 8 | `hint_level_used` | `models.py:121` | str(2) NOT NULL + CHECK L0–L4（`models.py:103-105`） | 最小必要 | 是 | 提示强度是删失与证据折扣的解释变量 |
| 9 | `viewed_solution_before_answer` | `models.py:122-124` | bool NOT NULL default false | 最小必要 | 是 | 独立性判定必需；默认值明确，可判为 `parsed` |
| 10 | `is_correct` | `models.py:126` | bool NOT NULL | 最小必要 | 是 | 结果标签。注意 E6 主观自评路径也写 bool（`backend/app/modules/attempts/schemas.py:102-105`），语义需 caveat |
| 11 | `duration_ms` | `models.py:127` | int NULL | 最小必要（耗时任务） | 是（大量 absent） | 旧数据可能为空；0 与 NULL 必须可区分 |
| 12 | `step_records` | `models.py:128` | JSONB NULL | **敏感（自由载荷）** | **仅白名单键**（见 §5.3） | 自由 JSONB，可含作答原文、步骤过程、任务/会话引用 |
| 13 | `error_type` | `models.py:129` | str(64) NULL | **敏感（中）** | 否 | 错因可反推答案/解题路径；认知 V1 不需要 |
| 14 | `evidence_weight` | `models.py:131` | Numeric(4,3) NOT NULL | 估算器内部 | 否 | 若透出，认知可能直接复用 `attempts` 的证据折扣，形成并列权威 |
| 15 | `weight_source` | `models.py:132-134` | str(16) NOT NULL + CHECK（`models.py:106`） | 估算器内部 | 否 | 同上 |
| 16 | `soft_evidence_weight` | `models.py:135` | Numeric(4,3) NULL | 估算器内部 | 否 | 同上 |
| 17 | `hint_detail` | `models.py:136` | JSONB NULL | **敏感（高）** | 否 | 可含提示全文/教学内容，属 tutor 侧内容 |
| 18 | `parser_confidence` | `models.py:137` | Numeric(4,3) NULL | 估算器内部 | 否 | 解析器质量指标，非认知输入 |
| 19 | `external_task_id` | `models.py:139` | str(128) NULL | **敏感（中）** | 否（改用 `step_records.task_id`） | 外部系统标识，可关联第三方；`step_records.task_id` 已足够 |
| 20 | `is_retest` | `models.py:140-142` | bool NOT NULL default false | 最小必要 | 是 | 复测会污染独立样本 |
| 21 | `parent_attempt_id` | `models.py:143` | UUID NULL | 最小必要 | 是（absent 常见） | 复测/变式与母事件的关联，去重必需 |
| 22 | `client_attempt_id` | `models.py:145` | UUID NOT NULL | **敏感（中，端侧关联）** | 否 | 端侧幂等键；跨模块暴露会扩散端侧可关联标识 |
| 23 | `corrects_attempt_id` | `models.py:146` | UUID NULL | 最小必要（更正链） | 是 | 更正语义的锚点（与 CP-003 配套） |
| 24 | `knowledge_point_id` | `models.py:148` | UUID NULL | 最小必要 | 是 | 主考点 |
| 25 | `knowledge_point_ids` | `models.py:149` | JSONB（字符串数组）NULL | 最小必要 | 是（需 fallback 规则） | 多考点快照；与第 24 列可能不一致 |
| 26 | `estimator_version` | `models.py:151` | str(32) NULL | 估算器内部 | 否 | 掌握度估算器版本，与认知模型版本不可比（A.8 第 283 行） |
| 27 | `created_at` | `models.py:152-154` | DateTime(tz) NOT NULL，`server_default=now()` | 最小必要（时间） | 是，同时承担 `recorded_at` 与 `occurred_at` 兜底 | 无独立业务发生时间戳 |

### 4.3 审计结论

- **最小必要集合（投影可含）**：第 1、2、4、5、6、7、8、9、10、11、20、21、23、24、25、27 列，外加 `step_records` 的 5 个白名单键（§5.3）。
- **含敏感信息、默认不进投影**：`user_id`（3）、`step_records` 非白名单键（12）、`error_type`（13）、`hint_detail`（17）、`external_task_id`（19）、`client_attempt_id`（22）。
- **估算器内部、禁止进投影**：`evidence_weight`（14）、`weight_source`（15）、`soft_evidence_weight`（16）、`parser_confidence`（18）、`estimator_version`（26）。
- **源表缺失、必须以派生方式提供并标注**：`occurred_at`、`payload_hash`、`event_schema_version`（G-01/G-02/G-03）。

**工作区现状补充（不是审核结论）**：截至 2026-12-10 12:07，工作区存在**未提交**文件 `backend/app/modules/memory/cognitive_contracts.py`（其中已有 `EventView` 与 `PayloadProvenance`，见该文件第 376–394 行、第 264–270 行）与 `backend/app/modules/memory/cognitive_fakes.py`。本提案不对其内容作审核或背书；若与本提案冲突，以本提案经审核后的版本为准。上述 G-01～G-10 均基于**已跟踪代码**核对，结论不受未提交文件影响。

---

## 5. 字段、接口与语义

### 5.1 接口（Protocol 名称为建议，实现以仓库既有 `contracts.py` 惯例为准）

| 编号 | 方法 | 输入 | 输出 | 失败语义 |
|---|---|---|---|---|
| MR-0 | `ContractCapabilities.get(ctx)` | — | `contract_version`、`event_read.state`、`payload_projection_versions[]`、`available_filters[]`、`cursor_kind`、`max_limit` | 永不因能力缺失而失败 |
| MR-1a | `EvidenceEventReader.list_events(ctx, *, time_range, after, limit, filters, as_of)` | `time_range`（按 `occurred_at` 的有效区间，语义见 §5.4）、`after: EventCursor?`、`limit ≤ 500`、`filters{knowledge_point_ids?, question_ids?, evidence_type?, space_id?}`、`as_of?` | `items: EventView[]`、`next_cursor`、`watermark` | 游标非法 → `422 invalid_cursor`；能力不支持 → `422 capability_unsupported` |
| MR-1b | `EvidenceEventReader.get_events(ctx, event_ids)` | `event_ids`（上限 500） | `EventView[]`（不存在的 id 静默跳过，不报错） | 非本账号 id → 视为不存在 |

**统一约定**：均只读、均要求 `ctx`（`user_id` 来自认证上下文，绝不接受客户端传入）、均带 `contract_version`；`actor_type=job` 才允许 `user_id` 缺省为「授权范围内全部用户」（A.5 第 205 行），V1 不实现该形态，请求时返回 `422 capability_unsupported`。

### 5.2 `EventView`

```text
EventView {
  event_id: UUID
  user_id: UUID                 # 恒等于 ctx.user_id（回显用于自查，不作为入参）
  space_id: UUID
  question_id: UUID
  question_version: int
  knowledge_point_id: UUID?
  knowledge_point_ids: UUID[]   # 归一化后的列表，见 §5.3 fallback
  evidence_type: "E1".."E6"
  is_correct: bool
  occurred_at: datetime         # provenance 必须为 fallback（源表无该列）
  recorded_at: datetime         # = created_at
  payload_hash: str             # 见 §5.5，命名语义为「投影哈希」
  corrects_event_id: UUID?
  event_schema_version: str     # 常量 "attempt_events.v1"
  payload_projection: map<string, ProjectedValue>
  projection_version: "pp-v1"
}
ProjectedValue { value: any | null, provenance: "parsed" | "fallback" | "absent", note?: str }
```

### 5.3 载荷白名单 `pp-v1`（键级投影）

| 投影键 | 来源 | 规则 / provenance |
|---|---|---|
| `duration_ms` | `duration_ms` 列 | 有值 → `parsed`；NULL → `absent`（**不得写 0**） |
| `hint_level_used` | 列 | 恒 `parsed`（NOT NULL） |
| `viewed_solution_before_answer` | 列 | 恒 `parsed`（NOT NULL，默认 false） |
| `is_retest` | 列 | 恒 `parsed` |
| `parent_attempt_id` | 列 | 有值 `parsed`；NULL `absent` |
| `question_version` | 列 | 恒 `parsed` |
| `stage_tag` | 列 | 有值 `parsed`；NULL `absent` |
| `knowledge_point_ids` | 列（JSONB 字符串数组） | 有值且可解析 → `parsed`；NULL 但 `knowledge_point_id` 非空 → `fallback`（取单元素列表）；两者皆空 → `absent` |
| `corrects_event_id` | `corrects_attempt_id` 列 | 有值 `parsed`；NULL `absent` |
| `occurred_at` | `created_at` 列 | 恒 `fallback`（源表无业务时间列，G-01）。`note="source_has_no_occurred_at"` |
| `step_records.expected_duration_ms` | `step_records` JSONB 键（保留键见 `backend/app/modules/attempts/schemas.py:28-29`） | 键存在且为 int 且非 bool → `parsed`；键存在但类型非法 → `absent` 且 `note="invalid_type"`；键缺失 → `absent` |
| `step_records.task_id` | `step_records` JSONB 键（写入点见 `backend/app/modules/diagnosis/service.py:826`，合并逻辑见 `backend/app/modules/attempts/schemas.py:36-48`） | 同上 |
| `step_records.tutor_session_id` | `step_records` JSONB 键（写入点见 `backend/app/modules/diagnosis/service.py:828`） | 同上 |
| `step_records.variant_type` | `step_records` JSONB 键（读取点见 `backend/app/modules/attempts/service.py:1173`） | 同上 |
| `step_records.is_variant` | `step_records` JSONB 键（同 `service.py:1173`） | 同上 |
| `step_records.objective` | `step_records` JSONB 键（`backend/app/modules/attempts/evidence.py:34` 的 `OBJECTIVE_MARKERS`） | 布尔 → `parsed`；缺失 → `absent` |
| `step_records.auto_graded` | 同上 | 同上 |

**投影禁令**：

1. `step_records` 中**未列出的键一律不出现**在 `payload_projection` 中（不是 `absent`，是键完全不存在），避免通过「键是否存在」泄露自由载荷结构。
2. `hint_detail`、`error_type`、`external_task_id`、`client_attempt_id` 整列不投影。
3. 估算器内部五列（§4.3）整列不投影。
4. 不得以 `null`/`0`/`false` 冒充 `absent`；`absent` 的 `value` 固定为 `null` 且必须带 `provenance="absent"`。

### 5.4 时间与游标语义

- `recorded_at = created_at`（`models.py:152-154`）。
- `occurred_at` 恒为 `fallback`，取 `created_at`；门面**不得**声称它是业务发生时间。`time_range` 过滤器因此按 `created_at` 生效，并在响应 `watermark.applied_time_field="recorded_at"` 中声明。
- 游标：`EventCursor` 为服务端编码的不透明字符串，编码 `(created_at, attempt_id)`；升序稳定排序，`next_cursor` 由最后一项生成，列表为空时返回 `null`。
- `watermark`：本次查询可见的最大 `(created_at, attempt_id)`，供「脏序列」判定使用（A.7 第 262 行）。
- `limit` 超过上限 → `422 validation_failed`（`details.max_limit`）。

### 5.5 `payload_hash` 语义

源表无 `payload_hash`（G-02）。门面提供：

```text
payload_hash = "sha256:" + sha256(canonical_json({
  "projection_version": "pp-v1",
  "event_id": ..., "payload_projection": {...}, "source_columns": [...]
}))
```

规则：

- 规范化：键排序、UTF-8、无多余空白、时间统一 UTC ISO-8601（与 A.3 第 90 行的 `scope_hash` 规范化一致）。
- MR-0 必须声明 `payload_hash_mode = "derived_projection"`，**禁止**声明为源行哈希。原因：白名单外的列不可见，无法覆盖整行，若声称整行哈希即为失实。
- 用途限定：同一 `projection_version` 下的完整性/幂等核对；跨 `projection_version` 不可比。

### 5.6 错误

| 情况 | code | HTTP/语义 |
|---|---|---|
| 未认证 | `user_required` | 401 |
| `event_ids` 含他人事件 | `event_not_found` | 404（不泄露存在性，A.3 第 75 行） |
| 游标被篡改/版本不匹配 | `invalid_cursor` | 422 |
| `projection_version` 不被支持 | `capability_unsupported` | 422，`details.unsupported={"payload_projection_versions":[...]}` |
| `actor_type != job` 却请求全用户 | `capability_unsupported` | 422 |
| `limit` 越界 / `filter` 未知键 | `validation_failed` | 422 |

---

## 6. 数据权威与来源

| 项 | 结论 |
|---|---|
| 权威方 | `attempts` 模块；全系统唯一写入口是 `SqlEvidenceEventStore`（`backend/app/modules/attempts/models.py:3-7`） |
| 门面定位 | 只读透传，不是记忆、不落库、不缓存为事实（A.5 第 210 行） |
| 是否产生新事实 | 否。`payload_projection` 是**读取期派生视图**，不写入任何表 |
| 是否改变字段含义 | 否。除 `occurred_at` 明确标注 `fallback`、`payload_hash` 明确标注 `derived_projection` 外，全部字段语义与源列一致 |
| 与掌握度关系 | 门面不透出 `evidence_weight` 等估算器内部字段（G-09），避免认知形成并列权威（A.1 第 38 行、DP-6 第 356 行） |

---

## 7. 隐私与权限

| 要求 | 落地方式 |
|---|---|
| 账号隔离 | `user_id` 只来自 `ctx`；`get_events` 命中他人事件一律按不存在处理（`event_not_found`） |
| 不泄露存在性 | 未授权 id 与不存在 id 返回同一错误码与同一文案 |
| `space_id` 语义 | 仅来源与可选过滤（DP-1）；不得作为权限边界。**门面按 `user_id` 过滤，不带 `space_id ==` 强制条件**（这正是与 `backend/app/modules/attempts/service.py:1343-1345` 的差异点，见 §13-Q3） |
| 敏感字段 | `hint_detail`、`error_type`、`external_task_id`、`client_attempt_id`、`user_id` 不进投影；`step_records` 只出白名单键 |
| 原始对话 | 本提案不涉及对话原文；`user_utterance` 路径见 CP-003 的待协调项 |
| 审计 | 记录调用量、`ctx.purpose`、返回条数、`projection_version`；不记录事件内容 |

---

## 8. 删除、更正与版本影响

| 场景 | 门面行为 |
|---|---|
| 事件被更正（追加反向事件） | 原事件与更正事件都可读，`corrects_event_id` 指向原事件；门面不做「合并去重」，由认知按 A.7 触发矩阵处理（第 263 行） |
| 事件被删除 | **当前无删除接口、无软删列**（`backend/app/modules/attempts/api.py` 全文无 `delete` 路由；`backend/app/modules/attempts/models.py:109-154` 未找到 `deleted_at`）。门面不得返回「已删除」标志，也不得假装事件仍存在；删除可见性由 CP-003 单独处理 |
| 白名单变更 | `projection_version` 递增（`pp-v1` → `pp-v2`），旧版本至少保留一个阶段；MR-0 同时公布两个版本；删除键按 MAJOR 处理（A.11 第 321 行） |
| 源表加列 | 只影响 `pp-vN+1`；已有投影不变 |

---

## 9. 兼容性影响

| 面 | 影响 |
|---|---|
| 既有 HTTP API | 无。`/api/v1/attempts` 与 `/api/v1/memory/facts*` 均不改（`backend/app/modules/attempts/api.py:289-315`、`backend/app/modules/memory/api.py:74-147`） |
| 既有数据 | 无。只读查询 |
| 既有测试 | 无破坏。`backend/tests/modules/test_memory.py:267` 等断言 `status` 字符串，与本提案无关 |
| 记忆模块内部 | 可复用/扩宽只读 Core 镜像（`backend/app/modules/memory/models.py:59-71`）。镜像不参与建表（同文件第 17–18 行注释），扩列不触发 DDL |
| 认知模块 | 新增依赖：Pydantic 模型 + 内存假实现；必须处理 `absent` 与 `fallback` |

---

## 10. 迁移与回滚

- **数据库迁移：无。** 只读门面，不改表结构，不触碰 Alembic 链（当前唯一 head：`backend/alembic/versions/011_merge_calibration_tutor.py:23-27`）。
- **回滚**：删除门面代码与契约测试即可；无数据残留（投影为运行期计算，不落库）。
- **历史数据**：无需处理。旧事件的 `occurred_at` 走 `fallback`、`duration_ms` 可能 `absent`，均已在协议中表达。
- 若记忆侧选择扩宽只读镜像列（G-07），仍属代码层 `Table` 定义，不产生迁移。

---

## 11. 测试要求

目录与归属按 CP-005 执行：`backend/tests/contract/memory_cognitive/`。

| 归属 | 测试内容 |
|---|---|
| 记忆（提供方） | ① 27 列中「不投影列」确实不出现；② `absent` 与 `0/false` 可区分；③ `knowledge_point_ids` 的 fallback 规则；④ 游标重放不重不漏（同一 `(created_at, attempt_id)` 边界）；⑤ 他人事件返回 `event_not_found`；⑥ `projection_version` 不支持时 `capability_unsupported`；⑦ `payload_hash` 在同一投影下稳定、`projection_version` 变化后变化 |
| 认知（消费方） | 以内存假实现验证：遇到 `absent` 触发删失分支而非填默认值；遇到 `fallback` 在报告中标注；分页中断后从 `next_cursor` 续读幂等 |
| 共同引用（只读） | `contract_fixtures/` 中放 3 个 `EventView` 向量：完整事件、最小事件（多列 NULL）、更正事件 |

---

## 12. 对对方模块的影响

**对记忆模块（实现方）**：

| 影响项 | 程度 | 说明 |
|---|---|---|
| 新增只读 Protocol + Pydantic 模型 | 中 | 按仓库既有 `contracts.py` 惯例新增 |
| 扩宽只读 Core 镜像 | 低 | 仅代码层 `Table` 定义（`backend/app/modules/memory/models.py:59-71`） |
| 需要处理跨 space 账号级读取 | 中 | 与现有 `attempts` 读接口的 space 强过滤不同（§13-Q3） |
| 运维 | 低 | 无新表、无新作业 |

**对认知模块（提出方）**：需实现消费侧对 `absent/fallback` 的处理与幂等续读；不得假设任何 `step_records` 键。

---

## 13. 待协调问题

| # | 问题 | 认知侧立场 | 记忆侧立场 | 谁拍板 |
|---|---|---|---|---|
| Q1 | `occurred_at` 用 `created_at` 兜底是否可接受 | 可接受，但须 `fallback` 标注，且据此调整「迟到事件」判定（A.7 第 273 行） | 未表态；需确认是否值得在 `attempts` 增列（属对方表，不建议在本提案内做） | 双方 + 项目负责人 |
| Q2 | `payload_hash` 用「投影哈希」是否满足 A.5 的完整性核对意图 | 满足，前提是 MR-0 明确 `derived_projection` | 未表态 | 双方 |
| Q3 | 门面按账号级（跨 space）读取，与 `attempts` 现有 space 强过滤冲突 | 必须账号级（DP-1） | 未表态；需确认是否允许记忆侧绕开账号内 space 过滤直接查 `attempt_events` | 项目负责人 |
| Q4 | `step_records.task_id` / `tutor_session_id` 是否算跨模块内部 id 外泄 | 需要（用于按任务/会话聚合并去重） | 未表态；可能主张改为不透明引用 | 双方 |
| Q5 | 是否允许 `filters.space_id`（账号级前提下） | 需要，用于诊断跨 space 差异 | 未表态 | 双方 |
| Q6 | `get_events` 批量上限 500 是否够 | 够（V1） | 未表态 | 双方 |
| Q7 | `projection_version` 并存窗口长度 | 至少一个阶段 | 未表态 | 双方 |

---

## 14. 审核记录

| 审核方 | Agent 标识 | 审阅版本/提交号 | 日期 | 结论 | 条件 |
|---|---|---|---|---|---|
| 认知主 Agent（提出方） | — | — | — | — | 待认知主 Agent 审核 |
| 记忆主 Agent（受理方） | — | — | — | — | 受理结论尚未产生；按 A.11 第 319 行，仅受理方可置 `accepted`，提出方不得自行填写 |

**无任何真实审核记录。** 本提案状态为 `submitted`，契约整体仍为 `proposed-baseline`（`docs/architecture/memory-cognitive-contract.md:8-13`）。
