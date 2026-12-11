# CP-003 源数据变更传播（变更流 MR-5 / MR-6）

| 项 | 内容 |
|---|---|
| 编号 | CP-003 |
| 状态 | `submitted` |
| 提出方 | 专用认知模型主 Agent（提出需求） |
| 对方角色 | 受理方与实现方：记忆模块主 Agent |
| 创建日期 | 2026-12-10 |
| 版本级别 | MINOR（V1：新增只读拉取接口与记忆自有变更表）；V2 若要求 `attempt_events` 增加删除留痕列，需重新判级（可能 MAJOR） |
| 上位依据 | 契约 A.5 MR-5 / MR-6（第 205–206 行）、A.7（第 256–277 行）、A.9（第 293–294 行）、A.13 DP-4（第 354 行）、A.11 预登记表第 331 行；决策 D-002（外部只读资料 `docs/cognitive-model-open-questions.md:656-676`） |

---

## 1. 提出方

专用认知模型主 Agent 提出需求并承担消费方；记忆模块主 Agent 为提供方（变更流属于记忆自有表 + 只读接口，A.7 第 256 行）。

---

## 2. 需求背景与使用场景

认知模块的所有推断都建立在「事件/断言曾经是什么」之上。一旦源数据被更正或删除，已产出的推断就会「悬空」而系统毫无感知。这不是性能问题，而是合规问题：用户删除数据后，模型仍在基于该数据给出结论。

**真实场景**：

- 场景 A（更正）：用户把一次「答对」更正为「答错」（`POST /attempts/{id}/correct`，`backend/app/modules/attempts/api.py:269-286`）。认知此前基于「答对」算出的完成概率必须置 `stale` 并重算，否则会持续高估。
- 场景 B（删除/擦除）：用户行使删除权。认知必须能识别「哪些事件/断言已经不可见」，并把相关推断 `revoked` 或重算，而不是继续返回 `active`。
- 场景 C（断言撤销）：用户撤回一条记忆断言；曾把它作为 `memory_refs` 输入的推断必须失效。

**当前系统做不到**：记忆侧没有任何变更记录机制，也没有删除能力。因此需要一条**拉模式**的变更流，以及一个**显式「不支持」语义**——绝不能用空列表冒充「没有变更」（A.5 第 205 行）。

---

## 3. 对应任务

| 任务/条目 | 关系 |
|---|---|
| 契约 A.5 MR-5 `SourceChangeFeed.get_changes` | 本提案定义其可实现的 V1 形态 |
| 契约 A.5 MR-6 `SourceChangeFeed.find_references` | 本提案定义反查边界（只覆盖记忆断言） |
| 契约 A.7「传输与投递」（第 256 行） | 拉模式、至少一次、消费者幂等 |
| 契约 A.7 触发矩阵（第 262–270 行） | 事件更正/删除/断言变化各自的传播动作 |
| 契约 A.8（第 283–288 行） | 四分法删除语义与擦除传播 |
| A.13 DP-4（第 354 行） | 保留期与物理清理：确认前仅 `dry_run` |
| 外部接口提案 2（`docs/architecture/interface-proposals/cognitive-model-interface-proposals.md:359-645`） | 需求来源（只读参考） |
| 调研接口 9（`docs/cognitive-model-interface-requirements.md:29`） | 对应本提案 |

---

## 4. 当前契约缺口（引用真实代码位置）

### 4.1 记忆侧

| 编号 | 缺口 | 真实代码位置 | 说明 |
|---|---|---|---|
| G-01 | 无变更表/outbox | `backend/app/modules/memory/models.py:3-19`、`78-120`（模块只有 `user_memory_facts` 一张表；未找到 `change`/`outbox`/`log` 表） | MR-5 无数据源 |
| G-02 | 无 `change_id` / `change_seq` | `backend/app/modules/memory/models.py:78-120`（未找到） | A.3 第 88 行要求变更序号单调递增 |
| G-03 | 无删除能力 | `backend/app/modules/memory/service.py` 仅有 `create_fact`（第 181–229 行）、`archive_fact`（第 231–242 行）、`list_facts`（第 245–253 行）、`list_fact_views`（第 293–309 行）、`get_sources`（第 311–324 行）；未找到删除方法 | `archive` 后行仍在且可查询（`backend/app/modules/memory/api.py:100-121` 支持 `status=archived`） |
| G-04 | 无软删列 | `backend/app/modules/memory/models.py:78-120`（未找到 `deleted_at`） | D-002 的软删语义未落地 |
| G-05 | 证据校验只在写入时执行一次 | `backend/app/modules/memory/service.py:133-166`（`_validate_sources` 仅在 `create_fact` 第 195 行调用） | 事件事后消失/被更正不会复核 |
| G-06 | 断言与事件的关联是 JSONB 数组，无索引 | `backend/app/modules/memory/models.py:104-108`、`86-89`（索引只有 `user_id+status`、`user_id+fact_type`） | MR-6 反查只能扫 JSONB |
| G-07 | 无原始对话消息表 | 检索 `backend/app` 下 `conversation_messages`：未找到 | MR-6 的 `message_ids[]` 在 V1 无法支持 |

### 4.2 事件侧（`attempts`）

| 编号 | 事实 | 真实代码位置 | 对变更流的意义 |
|---|---|---|---|
| G-08 | 更正是「追加反向事件」，不改历史行 | `backend/app/modules/attempts/service.py:1198-1319`；`is_correct` 必须取反（第 1235–1244 行）；写入 `corrects_attempt_id=original.attempt_id`（第 1277 行） | 更正可被**推导**：`corrects_attempt_id IS NOT NULL` 即是变更信号，V1 成本低 |
| G-09 | 更正后会发布进程内事件 | `backend/app/modules/attempts/service.py:1313`（`Events.ATTEMPT_CORRECTED`），常量见 `backend/app/kernel/events.py:25` | 存在进程内通知，但**不可跨进程、不持久化**：`backend/app/kernel/events.py:1-6` 明确「Cross-process/durable delivery is intentionally out of scope」；`publish` 只在内存订阅者间分发（第 70–81 行） |
| G-10 | 没有删除接口 | `backend/app/modules/attempts/api.py` 全文无 `delete` 路由（检索未找到） | 删除留痕无来源 |
| G-11 | `attempt_events` 无软删列 | `backend/app/modules/attempts/models.py:109-154`（未找到 `deleted_at`） | V2 需要 `attempts` 侧变更，超出记忆权限 |
| G-12 | 更正后原事件仍在，仅在校准时被排除 | `backend/app/modules/attempts/service.py:407`（`voided = {row.corrects_attempt_id ...}`） | 读取侧必须能区分「被更正」而非「不存在」 |

### 4.3 外部资料与真实代码的差异（以代码为准）

外部需求文档称「无事件总线」（`docs/cognitive-model-interface-requirements.md:64`，N6）。真实代码中**存在**进程内 `EventBus` 与 `ATTEMPT_CORRECTED` 发布（`backend/app/kernel/events.py:38-81`、`backend/app/modules/attempts/service.py:1313`）。但该总线明确不保证跨进程与持久化（`backend/app/kernel/events.py:1-6`），因此**结论不变：必须使用拉模式**，不能依赖总线。本差异如实记录，不视为外部资料的结论错误，只校正事实表述。

**工作区现状补充（不是审核结论）**：截至 2026-12-10 12:07，工作区存在**未提交**文件 `backend/app/modules/memory/cognitive_contracts.py`，其中已声明 `SourceChangeFeed` Protocol（第 826–841 行）与 `ChangeKind` 枚举（第 245 行）；但**没有任何变更表或实现**（`backend/app/modules/memory/models.py` 仍只有 `user_memory_facts` 一张表）。因此 G-01～G-07 结论不变。

---

## 5. 字段、接口与语义

### 5.1 MR-5 `SourceChangeFeed.get_changes`

```text
get_changes(
  ctx,
  *,
  after: ChangeCursor | None,
  limit: int = 200,                 # 上限 500
  kinds: list[str] | None = None,   # A.4 第 189-192 行
  user_id: UUID | None = None       # 仅 actor_type=job 可省略/跨用户
) -> {
  items: ChangeRecord[],
  next_cursor: ChangeCursor | None,
  feed_watermark: str,
  supported_kinds: string[],
  unsupported_kinds: string[]       # 仅诊断用；正常请求不支持项时直接报错，见 5.4
}
```

`ChangeRecord` 字段沿用 A.5 第 214 行：`change_seq`、`change_id`、`user_id`、`kind`、`target_type`、`target_id`、`target_version?`、`effective_at`、`recorded_at`、`detail{}`。

**V1 支持的 kind（以及不支持的 kind）**：

| kind | V1 | 说明 |
|---|---|---|
| `event_corrected` | ✅ | 由 `corrects_attempt_id` 推导（G-08）；`detail={"corrects_event_id": ..., "original_event_id": ...}` |
| `assertion_created/accepted/superseded/conflicted/rejected/retracted/archived` | ⚠️ 部分 | 仅当记忆侧引入变更表后才有；V1 若只做事件侧，则这些 kind 声明为不支持 |
| `event_deleted` | ❌ | 无删除接口（G-10） |
| `message_deleted` | ❌ | 无原始消息表（G-07） |
| `events_erased` / `memory_erased` / `memory_deleted` | ❌ | 无擦除流水线 |
| `summary_rebuilt` | ❌ | 摘要未实现 |

**游标**：`ChangeCursor` 为不透明字符串，编码 `change_seq`。`change_seq` 在同一变更流内严格递增、允许空洞（A.3 第 88 行）。消费者必须使用安全回看窗口 `cursor − safe_lag` 重读并去重（A.7 第 274 行）；`safe_lag` 默认值须实测后写入契约，**不得写死未验证数字**。

**投递语义**：至少一次；消费者按 `change_id` 去重，保存处理高水位 + 近期 id 窗口（A.7 第 272 行）。

### 5.2 MR-6 `SourceChangeFeed.find_references`

```text
find_references(ctx, *, event_ids: UUID[] | None, message_ids: UUID[] | None)
  -> { assertion_ids: UUID[], unsupported: string[] }
```

- 只返回**记忆断言** id；不返回推断 id（推断反查由认知自己实现，A.5 第 206 行、A.6 第 250 行）。
- `event_ids` 命中方式：`user_memory_facts.source_event_ids`（JSONB 字符串数组，`backend/app/modules/memory/models.py:104-108`）包含任一 id，且 `user_id == ctx.user_id`。
- 不存在 → 空列表，不是错误（A.5 第 206 行）。
- `message_ids` 在 V1 → `422 capability_unsupported`（G-07）；**不得**返回空列表。

### 5.3 实现分期

#### V1（最小版：仅更正）

| 项 | 内容 |
|---|---|
| 变更来源 | 只读扫描 `attempt_events` 中 `corrects_attempt_id IS NOT NULL` 的行（`backend/app/modules/attempts/models.py:146`），按 `(created_at, attempt_id)` 增量推进 |
| 是否需要新表 | **推荐需要**：记忆自有表 `memory_change_log`（outbox 式），字段 `change_seq BIGSERIAL`、`change_id UUID unique`、`user_id`、`kind`、`target_type`、`target_id`、`target_version?`、`effective_at`、`recorded_at`、`detail JSONB`、`record_version` |
| 为什么需要表 | 没有表就只能把 `(created_at, attempt_id)` 当游标，无法提供 A.3 要求的单调 `change_seq`，也无法把「记忆断言变化」与「事件变化」放进同一条流 |
| 写入时机 | 定时扫描作业（拉模式的镜像：提供方也拉源表）+ 记忆写入路径内追加（断言状态变化时同事务写入） |
| 迁移 | 占用记忆侧 `012+` 编号，按 A.12 串行合入；登记见 `docs/architecture/shared-resource-ledger.md`（本批已登记为 `planned`） |
| 不做 | 删除、擦除、消息、摘要重建；`message_ids` 反查；跨用户读取 |

> 备选（不推荐）：V1 不建表，直接把 `corrects_attempt_id` 行当变更返回，游标用不透明 `(created_at, attempt_id)`。代价是 `ChangeRecord.change_seq` 缺失，需把契约字段改成可选——那是 MAJOR，成本高于建表。

#### V2（删除留痕）

| 项 | 内容 |
|---|---|
| 前置依赖 | `attempt_events` 必须有删除留痕（软删列 `deleted_at` 或独立删除台账）——**属 `attempts` 模块表结构，不在记忆权限内**（G-11） |
| 记忆侧动作 | 观测到删除留痕后追加 `event_deleted` / `events_erased` 变更；断言侧置 `review_required`（A.5 第 212 行）并在无有效 `supports` 证据时撤销 |
| 阻塞点 | 当前 `attempts` 无删除路径，也无 `deleted_at`；需另立提案（编号从 CP-006 起），本提案只登记依赖 |
| 物理清理 | DP-4 未确认前仅 `dry_run`；不得跳过软删直接物理删除（A.13 第 354 行、A.8 第 284 行） |

### 5.4 `capability_unsupported` 语义（本提案最容易出错的地方）

| 情况 | 返回 | 禁止 |
|---|---|---|
| 整个变更流未实现 | `422 capability_unsupported`，`details={"capability": "source_change_feed"}` | 返回 `items: []` |
| 请求了不支持的 kind | `422 capability_unsupported`，`details={"unsupported_kinds": [...]}` | 忽略该 kind 只返回其余 |
| 请求了不支持的 `message_ids` 反查 | `422 capability_unsupported`，`details={"capability": "message_reference_lookup"}` | 返回空列表 |
| 无变更（能力支持且请求合法） | `200` + `items: []` + `next_cursor: null` | 报错 |

判定原则：**「不支持」与「没有」是两种语义**（A.5 第 196 行、A.9 第 293 行）。凡是无法区分的情况，一律选择显式报错。

### 5.5 错误

| 情况 | code | HTTP |
|---|---|---|
| 未认证 | `user_required` | 401 |
| 非 `actor_type=job` 却请求跨用户 | `capability_unsupported` | 422 |
| 游标非法/版本不匹配 | `invalid_cursor` | 422 |
| `limit` 越界 | `validation_failed` | 422 |
| 源表不可用 | `dependency_unavailable` + `degraded` 说明 | 503 |

---

## 6. 数据权威与来源

| 数据 | 权威 | 变更流中的角色 |
|---|---|---|
| 事件更正 | `attempts`（`backend/app/modules/attempts/service.py:1198-1319`） | 记忆只读观测，追加 `event_corrected` |
| 事件删除 | `attempts`（当前无实现） | V2 依赖 |
| 断言状态 | 记忆 | 记忆自有的 `assertion_*` 变更 |
| 变更记录 | 记忆（outbox 表） | **不创造新权威**，只暴露已发生的事实（外部提案 §6 同结论） |
| 推断失效 | 认知 | 不进入记忆变更流（避免反馈回路） |

---

## 7. 隐私与权限

| 要求 | 落地 |
|---|---|
| 系统级只读 | 变更流供作业消费；`actor_type=job` 才能跨用户（A.5 第 205 行） |
| 不泄露内容 | `ChangeRecord.detail` 只含标识与枚举，不含事件内容、题干、答案（外部提案 §7 同要求） |
| 删除元数据本身敏感 | 「某用户删除了某事件」是敏感元数据：记录调用审计，不写日志正文 |
| 归属校验 | 非 `job` 时 `user_id` 强制等于 `ctx.user_id`；不匹配 → `404` 语义（不泄露存在性） |
| 反查隔离 | MR-6 只返回当前账号的断言 id |

---

## 8. 删除、更正与版本影响

| 场景 | 传播链路 | 记忆动作 | 认知动作 |
|---|---|---|---|
| 事件更正 | MR-5 `event_corrected` | 追加变更；引用它的断言置 `review_required=true`（**不改 `status`**） | 反查 → 受影响推断 `stale` → 重算 |
| 事件删除（V2） | MR-5 `event_deleted` | 追加变更；无剩余有效 `supports` 证据的断言撤销 | 受影响推断 `revoked` 或 `stale` |
| 断言撤销 | MR-5 `assertion_retracted` | 状态迁移并追加变更 | 若曾作为 `memory_refs` 输入 → `stale` |
| 账号擦除 | MR-5 `events_erased` / `memory_erased` | 独立擦除流水线 | 擦除台账、中间状态、模型个体参数残留 |
| 变更记录格式演进 | `record_version` 递增 | 旧记录保持原样（条目不可变，A.5 第 214 行） | 消费方按 `record_version` 分支 |

**版本影响**：新增 `memory_change_log` 表属 MINOR（纯加法）；若把 `ChangeRecord.change_seq` 改为可选则属 MAJOR，本提案明确不做。

---

## 9. 兼容性影响

| 面 | 影响 |
|---|---|
| 记忆 HTTP API | 无变化（`backend/app/modules/memory/api.py:74-147`） |
| 记忆数据 | 新增一张表；既有 `user_memory_facts` 不变 |
| 迁移链 | 新增 012+；必须保持单 head（当前 `backend/alembic/versions/011_merge_calibration_tutor.py:23-27`） |
| 既有测试 | 无破坏；新增变更流测试 |
| 事件侧 | V1 完全只读，不改 `attempts`；V2 需另立提案 |
| 认知侧 | 新增消费循环与幂等状态 |

---

## 10. 迁移与回滚

- **V1 迁移**：`create_table memory_change_log` + 索引 `(user_id, change_seq)`、唯一 `change_id`；`change_seq` 使用自增序列。`downgrade` = `drop_table`（变更记录是派生观测，可重建；但重建后的 `change_seq` 不保证与旧值一致，需在 `downgrade` 注释中写明）。
- **历史数据**：无需回填历史更正——V1 首次同步时以「当前时间点」为起点，或按配置回溯窗口扫描 `corrects_attempt_id`；回溯窗口必须可配置，并记录在部署说明中。
- **回滚**：删表 + 移除接口；认知消费者必须能处理 `capability_unsupported`（回滚后 MR-5 立刻转为不支持）。
- **登记**：迁移前在 `docs/architecture/shared-resource-ledger.md` 追加记忆侧行（本批已登记 `planned`）；合入前核对 `alembic heads`（A.12 第 342 行）。

---

## 11. 测试要求

| 归属 | 测试 |
|---|---|
| 记忆（提供方） | ① 未实现时返回 `capability_unsupported` 而非空列表；② 请求不支持的 kind 报错；③ 游标重放不重不漏（含 `safe_lag` 回看去重）；④ 更正事件产生恰好一条 `event_corrected`；⑤ MR-6 跨账号不泄露；⑥ `message_ids` 返回不支持；⑦ 高频重复扫描不产生重复 `change_id` |
| 认知（消费方） | ① 收到 `capability_unsupported` 时降级为「无法自动响应」并记录，不假装无变更；② 同一 `change_id` 处理两次结果一致；③ 中断后从 `next_cursor` 续读；④ 乱序（`change_seq` 空洞）不阻塞 |
| 共同引用（只读） | `contract_fixtures/` 放 `ChangeRecord`（`event_corrected`）示例与 `capability_unsupported` 错误体示例 |

---

## 12. 对对方模块的影响

**对记忆模块**：

| 影响项 | 程度 | 说明 |
|---|---|---|
| 新表 + 迁移 | 中 | `memory_change_log`；012+ 编号 |
| 新增扫描作业 | 中 | 需要调度与水位持久化；失败可观测（A.9 第 295 行） |
| 断言状态写变更 | 中 | 写入路径同事务追加 |
| 反查性能 | 低到中 | `source_event_ids` 是 JSONB 无索引（G-06），量大时需 GIN 或反向表；V1 可先按用户过滤 |

**对认知模块**：必须实现消费者（幂等、回看、不支持降级），并承担重算触发。

**对 `attempts` 模块**：V1 零影响；V2 需另立提案。

---

## 13. 待协调问题

| # | 问题 | 认知侧立场 | 记忆侧立场 | 谁拍板 |
|---|---|---|---|---|
| Q1 | V1 是否建 `memory_change_log` 表 | 建议建（否则 `change_seq` 无法满足） | 未表态 | 记忆（实现方）+ 双方评审 |
| Q2 | V1 是否包含 `assertion_*` 变更 | 希望包含（否则断言撤回无法传播） | 未表态 | 双方 |
| Q3 | V2 的删除留痕由谁提供 | `attempts` 侧提供，记忆只观测 | 未表态；记忆无权改 `attempt_events` | 项目负责人 |
| Q4 | `safe_lag` 默认值 | 须实测 | 未表态 | 双方（实测后写入契约） |
| Q5 | 回溯窗口默认值 | 建议 30 天 | 未表态 | 双方 |
| Q6 | 跨用户读取是否需要二次授权 | 建议仅 `actor_type=job` + 审计 | 未表态 | 项目负责人 |
| Q7 | `message_ids` 反查何时可用 | 依赖对话消息表落地（当前未找到） | 未表态 | 项目负责人 |

---

## 14. 审核记录

| 审核方 | Agent 标识 | 审阅版本/提交号 | 日期 | 结论 | 条件 |
|---|---|---|---|---|---|
| 认知主 Agent（提出方） | — | — | — | — | 待认知主 Agent 审核 |
| 记忆主 Agent（受理/实现方） | — | — | — | — | 受理结论尚未产生；V1 迁移需在受理后另登记共享资源 |

**当前无任何真实审核记录。** 本提案为 `submitted`；契约仍为 `proposed-baseline`（`docs/architecture/memory-cognitive-contract.md:8-13`）。
