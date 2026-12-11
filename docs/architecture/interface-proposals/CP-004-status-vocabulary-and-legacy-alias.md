# CP-004 状态词表与遗留别名

| 项 | 内容 |
|---|---|
| 编号 | CP-004 |
| 状态 | `submitted` |
| 提出方 | 记忆模块主 Agent |
| 对方角色 | 受理方：专用认知模型主 Agent（只读消费方） |
| 创建日期 | 2026-12-10 |
| 版本级别 | MINOR（视图层映射；不改落库值、不改旧 HTTP 枚举）。若改为落库重命名则为 MAJOR（见 §5.3 方案 B） |
| 上位依据 | 契约 A.4（第 119–132 行）、A.5 `AssertionView`（第 212 行）、A.13 DP-10（第 360 行）、A.11 预登记表第 332 行 |

---

## 1. 提出方

记忆模块主 Agent。记忆侧是 `user_memory_facts.status` 的唯一写者与权威方（A.1 第 34 行），因此由记忆提出词表对齐方案；认知侧是只读消费方，需要确认「规范名 + 不支持状态的显式失败」。

---

## 2. 需求背景与使用场景

契约 A.4 定义了 8 个规范状态（`proposed/accepted/conflicted/superseded/rejected/retracted/archived/deleted`），同时承认现有数据库只有两个值（`active/archived`），并要求「现有 `/api/v1/memory/facts*` 四个接口的请求/响应枚举保持原样，内部映射到规范名；新接口使用规范名」（A.4 第 132 行、DP-10 第 360 行）。

**真实场景**：

- 场景 A：认知通过 MR-2 读取断言，需要判断「这条断言当前有效吗」。若读到 `active`，它必须知道这等价于 `accepted`，否则会误判为未知状态并丢弃全部证据。
- 场景 B：认知请求 `list_assertions(status="accepted")`。记忆内部按 `active` 查询，这是唯一可支持的规范名；若请求 `status="superseded"`，记忆无法表达，必须显式说「不支持」，而不是返回空列表（否则认知会误判为「没有已取代的断言」）。
- 场景 C：前端继续读取旧接口，期望拿到 `active`/`archived`，不能被规范名破坏（A.4 第 132 行）。

---

## 3. 对应任务

| 任务/条目 | 关系 |
|---|---|
| A.4「记忆断言状态（规范名）」第 121–130 行 | 规范名与允许迁移的唯一口径 |
| A.4「遗留别名」第 132 行 | 本提案的落地对象 |
| A.5 `AssertionView.status` 第 212 行 | 契约视图输出规范名 |
| A.5 MR-2 `list_assertions` 第 202 行 | `status` 过滤语义；默认仅 `accepted` 且 `valid_to IS NULL` |
| A.9 `capability_unsupported` 第 293 行 | 不支持状态时的错误语义 |
| A.13 DP-10 第 360 行 | 「规范名 + 遗留别名」的决策默认 |
| A.11 预登记表第 332 行 | 编号与主题来源 |

---

## 4. 当前契约缺口（引用真实代码位置）

### 4.1 现状

| 事实 | 真实代码位置 |
|---|---|
| ORM 状态枚举只有两值 | `backend/app/modules/memory/models.py:45`（`MEMORY_FACT_STATUSES = ("active", "archived")`） |
| DDL CHECK 只允许两值 | `backend/app/modules/memory/models.py:82-85`；迁移 `backend/alembic/versions/005_wave2_modules.py:394`（`status IN ('active', 'archived')`） |
| 列默认值为 `active` | `backend/app/modules/memory/models.py:115-120`（`default="active"`, `server_default=text("'active'")`） |
| 列表校验只接受两值 | `backend/app/modules/memory/service.py:255-260`（否则 `422 invalid_status`） |
| HTTP 查询参数默认 `active` | `backend/app/modules/memory/api.py:104`（`Query(default="active", alias="status")`） |
| 响应体直接回显落库值 | `backend/app/modules/memory/schemas.py:47-57`（`status: str`） |
| 归档写入 `archived` | `backend/app/modules/memory/service.py:231-242` |
| 既有测试断言字符串 `active`/`archived` | `backend/tests/modules/test_memory.py:267`、`307`、`310-311`、`314-315` |
| 跨模块只读契约**不含状态字段** | `backend/app/modules/memory/contracts.py:24-35`（`MemoryFactView` 无 `status`） |
| 无 `valid_to` / `deleted_at` / `version` | `backend/app/modules/memory/models.py:78-120`（未找到） |
| 工作区已有未提交的状态映射辅助函数 | `backend/app/modules/memory/cognitive_contracts.py:318`（`normalize_assertion_status`）、`186-196`（`AssertionStatus` 枚举），文件未提交 | 说明映射已开始实现；但缺少与服务层、旧 HTTP 接口的联动测试，且本提案不对其作审核 |

### 4.2 缺口

| 编号 | 缺口 | 影响 |
|---|---|---|
| G-01 | 契约要求的 `AssertionView.status` 用规范名，但唯一跨模块只读视图 `MemoryFactView` 根本没有状态字段（`contracts.py:24-35`） | 认知无法判断有效性；这是比命名更严重的缺口 |
| G-02 | 规范名 `accepted` 在库中不存在；`archived` 既是规范名又是遗留名 | 映射语义必须写死，否则实现者会各写一套 |
| G-03 | 6 个规范状态（`proposed/conflicted/superseded/rejected/retracted/deleted`）在库中不可表达 | 请求这些状态时必须显式失败，不能静默空返回 |
| G-04 | `list_facts` 默认 `status="active"`（`backend/app/modules/memory/service.py:250`），而契约 MR-2 默认「仅 `accepted` 且 `valid_to IS NULL`」（A.5 第 202 行） | 语义在「默认过滤」上不一致（`valid_to` 在库中不存在） |
| G-05 | `MemoryService` 抽象签名与实现不一致 | `contracts.py:41-49` 声明 `list_facts(...) -> list[MemoryFactView]`，实现是 `service.py:245-253`（返回 `tuple[list[UserMemoryFact], int]`）与 `service.py:293-309`（`list_fact_views`）。该抽象方法实际未被实现，契约测试一跑就会暴露（详见 CP-005） |

---

## 5. 字段、接口与语义

### 5.1 映射表（唯一口径，必须有测试）

| 规范名（契约视图） | 落库值（`user_memory_facts.status`） | 旧 HTTP 枚举 | 说明 |
|---|---|---|---|
| `accepted` | `active` | `active` | 当前有效；一一映射 |
| `archived` | `archived` | `archived` | 归档；字符串相同，无需转换 |
| `proposed` | — | — | 未实现 |
| `conflicted` | — | — | 未实现 |
| `superseded` | — | — | 未实现 |
| `rejected` | — | — | 未实现 |
| `retracted` | — | — | 未实现 |
| `deleted` | — | — | 未实现（且无 `deleted_at`，见 §4.1 第 10 行） |

**方向约定**：

- 读（落库 → 视图）：`active → accepted`，`archived → archived`；其他落库值视为数据异常，**不得**静默按 `accepted` 处理，应直接报 `422 validation_failed` 并暴露 `details.unknown_status`（fail-closed）。
- 写（视图/请求 → 落库）：`accepted → active`，`archived → archived`；其他规范名 → `422 capability_unsupported`，`details.reason="status_not_implemented"`。
- 旧 HTTP 接口：入参/出参**保持** `active`/`archived`，不做任何转换（A.4 第 132 行）。

### 5.2 接口语义

| 接口 | 变更 |
|---|---|
| MR-0 `ContractCapabilities.get` | 新增 `assertion_status: { canonical: [...8 项...], legacy_alias: {"active": "accepted", "archived": "archived"}, supported: ["accepted", "archived"] }` |
| MR-2 `list_assertions(status=...)` | 接受规范名与遗留别名；请求 `proposed/conflicted/superseded/rejected/retracted/deleted` → `422 capability_unsupported`；不传 → 等价 `accepted` |
| MR-2 `get_assertion` | 返回 `AssertionView`，`status` 恒为规范名 |
| `MemoryFactView`（跨模块只读） | 新增 `status: str`（规范名）字段；旧调用方读取 `fact_id/content/...` 不受影响（纯加字段） |
| 旧 HTTP `/api/v1/memory/facts*` | **不变**：仍收/发 `active`/`archived`（`backend/app/modules/memory/api.py:74-147`） |

错误体示例：

```json
{
  "code": "capability_unsupported",
  "message": "该断言状态尚未实现",
  "details": {"reason": "status_not_implemented", "status": "superseded", "supported": ["accepted", "archived"]},
  "request_id": "..."
}
```

### 5.3 落库改造的两个方案

| 方案 | 做法 | 级别 | 代价 | 建议 |
|---|---|---|---|---|
| **A（推荐）视图层映射** | 库与旧 API 不动；仅 `AssertionView` / `MemoryFactView` 输出规范名 | MINOR | 低：零 DDL、零数据迁移；需映射测试 + 文档 | V1 采用 |
| B 落库重命名 | 迁移把 `active` 全部改为 `accepted`，改 CHECK（`005_wave2_modules.py:394` 已固定旧约束），旧 API 增加反向映射 | **MAJOR** | 高：需双写窗口、`downgrade`、前端回归（`backend/tests/modules/test_memory.py:267` 等全部要改） | 暂不采用；若未来要支持完整 8 态再评估 |

方案 A 的关键约束：**不允许出现两个真相**。规范名只存在于契约视图层；任何写入仍以 `active`/`archived` 落库。禁止在库中混存 `accepted`。

---

## 6. 数据权威与来源

| 项 | 结论 |
|---|---|
| 权威方 | 记忆模块（唯一写入口 `SqlMemoryService`，`backend/app/modules/memory/service.py:69`） |
| 认知权限 | 只读，经 MR-2；不得写状态 |
| 状态来源 | 用户操作（归档/撤销）与治理规则；V1 仅实现归档 |
| 规范名来源 | 契约 A.4，不由任何一方自行扩展；新增状态必须走 A.11 |
| 转换发生位置 | 仅契约适配层（视图构造处），不进入领域模型 |

---

## 7. 隐私与权限

| 要求 | 落地 |
|---|---|
| 归属隔离 | 状态查询仍按 `ctx.user_id` 过滤；非本人 → 404 语义（`backend/app/modules/memory/service.py:168-178`） |
| 不泄露存在性 | 对不存在的断言请求任意状态，统一返回 `memory_fact_not_found` |
| 状态信息敏感性 | 低；但 `retracted`/`deleted` 属用户意愿表达，不得进入日志正文 |
| 审计 | 记录状态过滤参数（规范化后的规范名），不记录断言内容 |

---

## 8. 删除、更正与版本影响

| 场景 | 行为 |
|---|---|
| 归档 → `accepted` 恢复 | 契约允许 `archived → accepted`（A.4 第 129 行），但**当前无恢复接口**（`backend/app/modules/memory/api.py` 未找到 restore 路由）→ 请求恢复返回 `capability_unsupported` |
| `deleted` 状态 | 未实现；无 `deleted_at`，不得用 `archived` 冒充删除 |
| 状态词表扩展 | 新状态 = MINOR（加枚举值），但必须同时定义「旧消费者行为」；删状态 = MAJOR |
| 版本影响 | 本提案不改 `user_memory_facts` 的 `schema_version` 语义；方案 B 才涉及 |

---

## 9. 兼容性影响

| 面 | 影响 |
|---|---|
| 旧 HTTP API | 无（`active`/`archived` 原样保留，见 A.4 第 132 行） |
| 前端 | 无 |
| 既有数据 | 无（方案 A 不迁移） |
| 既有测试 | 无破坏（`backend/tests/modules/test_memory.py:267`、`307-315` 继续通过） |
| 认知模块 | 需按规范名消费；需实现不支持状态降级 |
| `MemoryFactView` 调用方 | 加字段，读旧字段不受影响；若调用方用 `==` 比较整个 dataclass 需注意 |

---

## 10. 迁移与回滚

- 方案 A：**无 DDL、无数据迁移**。回滚 = 移除视图层映射代码；旧行为立即恢复。
- 方案 B（若未来采用）：必须新增迁移（012+），步骤为「加宽 CHECK → 双写 → 数据回填 → 收紧 CHECK」，`downgrade` 反向；回填前必须核对 `alembic heads`（当前唯一 head：`backend/alembic/versions/011_merge_calibration_tutor.py:23-27`）并在登记簿登记。
- 历史数据：方案 A 无需处理；方案 B 需要把 `active` 全量改写，且必须在报告中披露改写行数。

---

## 11. 测试要求

| 归属 | 测试 |
|---|---|
| 记忆（提供方） | ① `active ↔ accepted`、`archived ↔ archived` 双向往返；② 请求 6 个未实现状态 → `capability_unsupported` 且带 `supported` 列表；③ 旧 HTTP 四接口仍只收发 `active`/`archived`；④ 未知落库值 → fail-closed 报错；⑤ MR-2 默认过滤 ≡ `accepted` |
| 认知（消费方） | ① 收到 `capability_unsupported` 时不得当成空结果；② 只按规范名分支，不出现 `active` 字面量 |
| 共同引用（只读） | `contract_fixtures/` 放 1 份状态映射表 JSON（`canonical`、`legacy_alias`、`supported`） |

---

## 12. 对对方模块的影响

**对认知模块**：只需按 A.4 规范名编码，并处理 `capability_unsupported`；无需感知 `active`。代价低。

**对记忆模块**：需在契约适配层增加映射与能力声明，并补 `MemoryFactView.status`；不改库。同时需修复 G-05 的抽象签名不一致（属实现缺陷，不属本提案字段语义，但会被 CP-005 契约测试暴露）。

---

## 13. 待协调问题

| # | 问题 | 记忆侧立场 | 认知侧立场 | 谁拍板 |
|---|---|---|---|---|
| Q1 | V1 是否只支持 `accepted`/`archived` | 是（库与接口现状决定） | 未表态 | 双方 |
| Q2 | `MemoryFactView` 是否加 `status` 字段 | 必须加（否则 G-01 无解） | 未表态 | 双方 |
| Q3 | 请求未实现状态用 422 还是 200+空列表 | 422（A.9 第 293 行） | 未表态 | 双方 |
| Q4 | 是否需要在 V1 支持 `archived → accepted` 恢复 | 建议不做，显式不支持 | 未表态 | 项目负责人 |
| Q5 | 方案 B 是否列入 V2 | 建议不列入，除非确定要支持完整 8 态 | 未表态 | 项目负责人 |
| Q6 | `valid_to` 缺失导致 MR-2 默认语义无法完全对齐 | 记忆侧需要新增字段（属另一提案） | 未表态 | 双方 |

---

## 14. 审核记录

| 审核方 | Agent 标识 | 审阅版本/提交号 | 日期 | 结论 | 条件 |
|---|---|---|---|---|---|
| 记忆主 Agent（提出方） | — | — | — | — | 待认知主 Agent 审核 |
| 认知主 Agent（受理方） | — | — | — | — | 受理结论尚未产生；按 A.11 第 319 行，仅受理方可置 `accepted` |

**当前无任何真实审核记录。** 本提案为 `submitted`；契约仍为 `proposed-baseline`（`docs/architecture/memory-cognitive-contract.md:8-13`）。
