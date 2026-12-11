# CP-002 推断台账边界声明

| 项 | 内容 |
|---|---|
| 编号 | CP-002 |
| 状态 | `submitted` |
| 提出方 | 专用认知模型主 Agent |
| 对方角色 | 受理方：记忆模块主 Agent（确认边界，不承担实现） |
| 创建日期 | 2026-12-10 |
| 版本级别 | PATCH（纯边界声明；不新增跨模块字段、不改任何既有语义） |
| 上位依据 | 契约 A.1（第 35 行）、A.6（第 218–252 行）、A.2 P-1/P-2/P-3（第 60–62 行）、A.8（第 283–287 行）、A.11 预登记表第 330 行；决策 D-001 / D-002（外部只读资料） |

---

## 1. 提出方

专用认知模型主 Agent。本提案**不要求记忆模块实现任何东西**，只要求记忆侧以书面形式确认边界，避免后续在代码评审中反复争论「这张表该谁建」。

---

## 2. 需求背景与使用场景

认知模块的七个候选任务中，至少五个会产出「推断结果」（完成概率、耗时、行为规律、变化信号、预留的偏好/策略效应/记忆价值/优先级）。这些产出现无处可放：

- `user_memory_facts` 只有 `active` / `archived` 两态（`backend/app/modules/memory/models.py:45`），且被定义成「用户可见、可归档」的断言；
- `attempt_events` 是只追加事实源，模型不得写入（契约 A.1 第 33 行、A.2 P-3 第 62 行）；
- `user_knowledge_states` 是掌握度业务权威，认知不得写入（契约 A.1 第 38 行、DP-6 第 356 行）。

项目负责人已在 D-001 明确「允许新增推断结果承载表」（外部资料 `docs/cognitive-model-open-questions.md:634-643`），并在 D-002 明确「软删 + 留痕 + 保留期后物理清理 + 拉模式通知」（同文件 `656-676`）。

**真实场景**：认知作业在 03:00 算出「用户 A 在任务 T 上的完成概率 0.62，区间 [0.48, 0.75]」，需要落库、可被上层查询、可在模型升级后追溯「0.62 是哪个版本算的」、可在源数据被更正后置为 `stale`。整条链路中**记忆模块完全不参与**。

因此本提案要解决的问题是：**把「台账不属于记忆」写成双方可引用的规则**，而不是每次都靠口头共识。

---

## 3. 对应任务

| 任务/条目 | 关系 |
|---|---|
| 契约 A.1 四类数据（第 35 行） | 推断（Inference）的载体是「认知模块自有推断台账」，记忆只读且 V1 不消费 |
| 契约 A.6（第 218–250 行） | `InferenceRecord` 字段与 `task_type` 分型由认知定义 |
| 契约 A.2 禁止流 P-1/P-2/P-3（第 60–62 行） | 推断不得写记忆；记忆不得调用认知；认知不得写记忆表 |
| 契约 A.5 MR-6（第 206 行） | 反查「引用某事件的记忆断言」由记忆提供；「引用某事件的推断」由认知自己提供 |
| A.11 预登记表（第 330 行） | 本提案主题与编号来源 |
| 外部接口提案 1（`docs/architecture/interface-proposals/cognitive-model-interface-proposals.md:1-354`） | 需求来源（只读参考） |

---

## 4. 当前契约缺口（引用真实代码位置）

### 4.1 记忆侧现状（事实）

| 事实 | 真实代码位置 | 说明 |
|---|---|---|
| 记忆模块只有一张表 `user_memory_facts` | `backend/app/modules/memory/models.py:3-19`、`78-120` | 没有 `inference_ledger`、没有 `memory_inference_*` |
| 状态枚举只有两值 | `backend/app/modules/memory/models.py:45`（`("active", "archived")`） | 无法表达 `superseded/revoked/expired/stale` |
| 无软删列 | `backend/app/modules/memory/models.py:78-120`（未找到 `deleted_at/deleted_by/delete_reason`） | D-002 要求的软删在记忆侧同样未落地，但与台账无关 |
| 无事件/推断外键 | `backend/app/modules/memory/models.py:104-108`（`source_event_ids` 为 JSONB 字符串数组） | 记忆断言只引用事件，不引用推断 |
| 记忆契约只暴露只读事实列表 | `backend/app/modules/memory/contracts.py:38-49` | 无任何推断相关方法 |
| 记忆不依赖其他业务模块 | `backend/app/modules/memory/module.py:4-6`、`23`（`depends_on=()`） | 结构上支持「台账独立」 |
| 未找到推断相关代码 | 检索 `backend/app/modules/memory/` 下 `inference` 关键词：未找到 | 说明记忆侧目前零耦合 |

### 4.2 缺口

| 编号 | 缺口 | 影响 |
|---|---|---|
| G-01 | 契约没有写明「谁拥有台账」，只有 A.1 的一行分类 | 评审时仍需反复解释；容易被误读为「记忆是新表归属方」 |
| G-02 | 契约没有写明「记忆 V1 不消费推断」的强制程度 | 若上层或记忆侧擅自读取，会形成「推断 → 记忆」的隐性依赖，最终演化为 P-1 违规 |
| G-03 | 契约没有写明台账的软删与反查归属 | D-002 的软删要求容易被错误地套到记忆的 `user_memory_facts` 上 |
| G-04 | 台账的迁移归属未明确 | 会被误认为要占用记忆侧的 012+ 迁移号（A.12 第 342 行要求串行合入） |

---

## 5. 字段、接口与语义

### 5.1 归属声明（本提案的核心内容）

| 声明 | 内容 | 依据 |
|---|---|---|
| S-1 所有权 | 推断台账（暂名 `inference_ledger`）由**认知模块**创建、迁移、写入、读取、清理 | A.1 第 35 行 |
| S-2 记忆不实现 | 记忆模块**不建表、不加列、不写迁移、不提供服务** | A.2 P-2/P-3（第 61–62 行） |
| S-3 记忆不消费 | 记忆模块 V1 **不读取**台账；不得把推断写入或升级为记忆断言（含 `proposed` 状态） | A.2 P-1（第 60 行） |
| S-4 记忆不依赖 | 记忆模块不得 import 认知代码、不得依赖认知表、不得因认知不可用而降级 | A.2 P-2（第 61 行）、A.9 第 294 行（认知不可用 → 记忆零影响） |
| S-5 反查分工 | 「哪些记忆断言引用了事件 E」由记忆提供（MR-6）；「哪些推断引用了事件 E」由认知自己提供 | A.5 第 206 行、A.6 第 250 行 |
| S-6 软删归属 | 台账的 `deleted_at/deleted_by/delete_reason`、保留期、清理任务均由认知实现并负责；**记忆不承担** | A.8 第 284 行（D-002） |
| S-7 迁移归属 | 台账迁移属于认知模块的迁移，按 A.12 第 342 行串行合入，占用自己的 revision，不占用记忆侧的 012+ 编号 | A.12 第 342 行 |
| S-8 变更流边界 | 台账的状态变化**不进入**记忆的变更流（MR-5）；变更流只承载源数据与记忆断言的变化 | A.4 第 189–192 行、A.5 第 205 行 |

### 5.2 记忆侧需要对外声明的能力（MR-0）

```text
ContractCapabilities.get() → {
  contract_version: "v0.2",
  inference_ledger: { supported: false, owner: "cognitive", reason: "not_memory_owned" },
  ...
}
```

语义：这不是「能力缺失」，而是「能力不在记忆」。因此：

- 若上层向记忆请求任何推断读取，返回 `422 capability_unsupported`（A.9 第 293 行），`details.reason="not_memory_owned"`，**不得返回空列表**（空列表会被误读为「没有推断」）。
- MR-6 只接受 `event_ids[]` / `message_ids[]` 并只返回记忆断言 id；不接受「返回推断 id」的请求。

### 5.3 台账字段的最小约束（只做边界引用，不重复定义）

字段语义以 A.6 第 220–248 行为唯一口径。本提案只声明三条与记忆边界相关的最小约束：

1. `inference_id` 由认知生成，与记忆的 `assertion_id` / `event_id` **命名空间不重叠、不得互相赋值**；
2. `evidence_ref` 中的 `memory_refs[]` 只能经 MR-2/MR-3 读取断言元数据（含 `version`），不得回写；
3. `status` 与 `deleted_at` 正交：`deleted_at IS NOT NULL` 对一切读取不可见（A.4 第 176 行）。

### 5.4 反查接口分工（不新增跨模块接口）

| 反查问题 | 提供方 | 接口 | 失败语义 |
|---|---|---|---|
| 事件 E 被哪些记忆断言引用 | 记忆 | MR-6 `find_references(event_ids)` | 不存在 → 空列表（不是错误） |
| 事件 E 被哪些推断引用 | 认知 | `find_inferences_by_events`（A.6 第 250 行） | 不存在 → 空列表 |
| 断言 A 被哪些推断引用 | 认知 | 认知内部按 `evidence_ref.memory_refs` 索引 | 不存在 → 空列表 |

**结论**：本提案不新增任何接口，只把分工写死。

---

## 6. 数据权威与来源

| 数据 | 类别（A.1） | 权威/写入方 | 记忆能否读 | 记忆能否写 |
|---|---|---|---|---|
| `attempt_events` | 事实 | `attempts`（`backend/app/modules/attempts/models.py:3-7`） | 只读 | 否 |
| `user_memory_facts` / `memory_*` | 记忆 | 记忆 | 是 | 是（唯一写入口） |
| `inference_ledger` | 推断 | **认知** | V1 不读 | 否 |
| `user_knowledge_states` | 业务决策 | `attempts` | 只读（经契约） | 否 |

记忆断言若需要「推断作为证据」：**禁止**。`evidence.source_kind` 的四个取值中不含推断（A.4 第 149–154 行），`EvidenceRef.source_of_truth` 也只允许 `{attempt_events, conversation_messages, planning_public_contract}`（A.3 第 115 行）。扩展来源必须另走提案。

---

## 7. 隐私与权限

| 要求 | 落地 |
|---|---|
| 记忆侧不持有推断数据 | 因此记忆侧的隐私面不扩大；台账的访问控制由认知负责 |
| 越权请求必须显式失败 | 上层向记忆请求推断 → `422 capability_unsupported`，不得静默返回空 |
| 不泄露台账存在性 | 记忆侧不查询台账，天然不泄露 |
| 用户删除权的跨模块一致性 | 用户请求删除时，记忆只负责「源数据/断言」的删除；台账的撤销与软删由认知响应变更流（CP-003）完成。记忆不得因为「认知没删」而阻塞自身删除 |
| 审计 | 记忆侧记录所有 `capability_unsupported` 的调用（调用方、`purpose`、请求摘要），用于发现越权依赖 |

---

## 8. 删除、更正与版本影响

| 场景 | 记忆侧 | 认知侧 |
|---|---|---|
| 推断过期/被取代 | 无感 | 旧记录 `superseded`，不物理删（A.8 第 285 行） |
| 推断撤销（`revoked`） | 无感 | 终态，不得回 `active`，需新建（A.4 第 173 行） |
| 台账软删 | 无感 | `deleted_at/deleted_by/delete_reason`；读取立即过滤；保留期内可恢复 |
| 保留期到期物理清理 | 无感 | **DP-4 未确认前仅 `dry_run`**（A.13 第 354 行、A.8 第 284 行） |
| 账号级擦除 | 记忆删除自己的断言与证据链接 | 认知擦除台账与中间状态，写删除日志与 `residual_risk`（A.8 第 288 行） |
| 模型/特征版本升级 | 无感 | 新记录 + 旧记录 `superseded` |

**版本影响**：本提案为 PATCH，不改变契约任何字段。若未来要让记忆消费推断（例如 `memory_value_hint`），必须先由任一方提 MAJOR/MINOR 新提案，并解决 P-1 的合规边界——本提案明确**不为此开任何口子**。

---

## 9. 兼容性影响

| 面 | 影响 |
|---|---|
| 记忆 HTTP API | 无（`backend/app/modules/memory/api.py:74-147` 不变） |
| 记忆数据 | 无（不建表、不加列） |
| 迁移链 | 无（记忆侧不新增 revision） |
| 既有测试 | 无破坏 |
| 认知侧 | 需在 MR-0 之外自行提供能力声明；不在本提案范围 |

---

## 10. 迁移与回滚

- 记忆侧：**无迁移、无回滚动作**。本提案只产生文档。
- 认知侧：台账迁移由认知模块自行创建，须在 `docs/architecture/shared-resource-ledger.md` 登记（A.12 第 343 行），并遵守「任何时刻只允许一个 head」（A.12 第 342 行；当前 head 为 `backend/alembic/versions/011_merge_calibration_tutor.py:23-27`）。
- 回滚约定：台账回滚 = `DROP` 新表；因记忆侧从未引用，回滚不影响记忆任何功能。这正是「零侵入」的可验证形式。

---

## 11. 测试要求

| 归属 | 测试 |
|---|---|
| 记忆（提供方） | ① 边界测试：`backend/app/modules/memory/` 下不得出现 `inference_ledger` 表名或认知模块 import（可复用 `backend/tests/kernel/test_boundaries.py` 的既有手法）；② 越权读取推断 → `422 capability_unsupported` 且 `details.reason="not_memory_owned"`；③ MR-6 仅返回断言 id，不返回推断 id |
| 认知（提出方） | 台账状态机（`active → superseded/revoked/expired`）、软删不可见、`revoked` 不可回 `active`、版本三件套缺失拒写 |
| 共同引用（只读） | `contract_fixtures/` 中放 1 份 `InferenceRecord` 示例与 1 份 `capability_unsupported` 错误体示例 |

---

## 12. 对对方模块的影响

**对记忆模块**：零代码改动。唯一新增义务是**在文档与 MR-0 中声明 `inference_ledger.owner="cognitive"`、`supported=false`**，以及拒绝越权请求时使用 `capability_unsupported`。

**对认知模块**：承担全部实现（表、迁移、状态机、软删、清理、反查、MR-0 声明）。这符合外部提案 §11.1 的「零侵入」结论（`docs/architecture/interface-proposals/cognitive-model-interface-proposals.md:307-318`）。

---

## 13. 待协调问题

| # | 问题 | 认知侧立场 | 记忆侧立场 | 谁拍板 |
|---|---|---|---|---|
| Q1 | 表名是否沿用 `inference_ledger` | 沿用（D-001 未决细节 1，建议名） | 未表态 | 认知自定（不影响记忆） |
| Q2 | 记忆 MR-0 是否必须声明台账归属 | 必须，否则上层会试探性调用 | 未表态 | 双方 |
| Q3 | 台账状态变化是否需要在某处「通知」记忆 | 不需要；记忆 V1 不消费 | 未表态 | 双方 |
| Q4 | 用户删除请求的入口归属（谁先收到） | 认知侧只响应源数据变更 | 未表态 | 项目负责人 |
| Q5 | 台账保留期是否沿用 30 天 | 建议长期保留（D-001 未决细节 4） | 未表态 | 项目负责人（DP-4） |
| Q6 | 是否为「记忆价值提示」预留接口 | V1 明确不实现（A.6 第 224 行） | 未表态 | 项目负责人 |

---

## 14. 审核记录

| 审核方 | Agent 标识 | 审阅版本/提交号 | 日期 | 结论 | 条件 |
|---|---|---|---|---|---|
| 认知主 Agent（提出方） | — | — | — | — | 待认知主 Agent 审核 |
| 记忆主 Agent（受理方） | — | — | — | — | 受理结论尚未产生；按 A.11 第 319 行，仅受理方可置 `accepted` |

**当前无任何真实审核记录。** 本提案为 `submitted`；契约仍为 `proposed-baseline`（`docs/architecture/memory-cognitive-contract.md:8-13`）。
