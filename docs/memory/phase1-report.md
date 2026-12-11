# 记忆模块 · 阶段 1 报告（领域模型与共同接口设计）

| 项 | 内容 |
|---|---|
| 阶段 | 1（设计 + 契约落盘 + 契约测试骨架；未改业务代码、未建迁移） |
| 主 Agent | 记忆模块主 Agent |
| 日期 | 2026-12-10 |
| 门禁状态 | **等待项目负责人确认 ADR-001（`proposed`）**；确认前不进入阶段 2 开发 |
| 契约状态 | `proposed-baseline`（认知侧无审核记录，未代签） |

## ① 目标与范围

- 起草 ADR（路线选择）并回应调研 18.3 的 O1–O8。
- 落盘契约基线三份文档 + 数据模型与迁移设计 + API 兼容性清单 + 契约测试骨架与内存假实现。
- 起草 CP-001…CP-005 提案（状态 `submitted`，不代签）。
- **不做**：不改业务代码、不建迁移文件、不实现抽取/检索逻辑。

## ② 已完成项（14.1 分级）

| 交付物 | 状态 | 位置 |
|---|---|---|
| ADR-001（B 目标 / C 先行） | 已实现（`proposed`，待拍板） | [ADR-001-memory-architecture-route.md](file:///e:/个人ai学习与成长系统项目/github/记忆模块/docs/architecture/ADR-001-memory-architecture-route.md) |
| 契约基线（附录 A 逐字复制 + 签认表） | 已实现 | [memory-cognitive-contract.md](file:///e:/个人ai学习与成长系统项目/github/记忆模块/docs/architecture/memory-cognitive-contract.md)（370 行） |
| 提案流程与模板（A.11 十四项） | 已实现 | [module-interface-change-proposal.md](file:///e:/个人ai学习与成长系统项目/github/记忆模块/docs/architecture/module-interface-change-proposal.md) |
| CP-001…CP-005 提案 | 已实现（均 `submitted`） | `docs/architecture/interface-proposals/` |
| 共享资源登记簿 | 已实现（只追加） | [shared-resource-ledger.md](file:///e:/个人ai学习与成长系统项目/github/记忆模块/docs/architecture/shared-resource-ledger.md) |
| 数据模型与迁移设计（11 表） | 已实现（设计，非代码） | [phase1-data-model-and-migration.md](file:///e:/个人ai学习与成长系统项目/github/记忆模块/docs/memory/phase1-data-model-and-migration.md) |
| 契约 Pydantic 模型 + 枚举 + 游标 + scope_hash | 已验证 | `backend/app/modules/memory/cognitive_contracts.py` |
| 内存假实现（MR-0…MR-6） | 已验证 | `backend/app/modules/memory/cognitive_fakes.py` |
| 提供方契约测试 | 已验证：40 passed | `backend/tests/contract/memory_cognitive/` |
| 抽取器/检索/治理实现 | 未开始（阶段 3A/3B） | — |

## ③ 变更清单

- **新增文档 8 份**：ADR、契约基线、流程文档、CP-001…005、登记簿、数据模型设计。
- **新增代码 5 个文件**（契约层，不影响现有路由/服务）：`memory/cognitive_contracts.py`、`memory/cognitive_fakes.py`、`tests/contract/memory_cognitive/{conftest.py,test_provider_contract.py,test_provider_fake.py}`。
- **未修改**：任何现有业务代码、迁移、`main.py`、配置、`pyproject.toml`、现有测试。
- **API 兼容性**：现有 4 接口请求/响应/错误码/枚举（`active/archived`）零改动；新增能力均为新文件，未挂路由。

## ④ 证据（真实命令输出）

| 命令 | 结果 |
|---|---|
| `uv run pytest tests/contract/memory_cognitive -q` | `40 passed in 0.23s`（主 Agent 复跑确认） |
| `uv run python -m scripts.check_boundaries` | `OK: 0 boundary violations (268 files checked)` |
| `uv run alembic heads` | `011_merge_calibration_tutor (head)`（未新增迁移） |
| 全量测试 | 未重跑（本次仅新增文件，未触碰既有代码；基线 1470 passed / 13 skipped 见阶段 0） |

## ⑤ 决策与假设

### 5.1 DP 项（按默认执行，显式标注）

DP-1 账号级读取；DP-2 `user_utterance` 需 `message_id+session_id+utterance_hash` 且经用户确认；DP-3 权威 L0>L1>L2>L3>L4；DP-4 保留期按 30 天、物理清理仅 dry-run；DP-5 禁止云端 LLM/embedding；DP-7 门面建在记忆侧；DP-11 阈值实测后再定。

### 5.2 主 Agent 对数据模型 6 个决策点的裁决

1. 字段集合以任务书 7.3/I1–I11 为准，阶段 2 落模型时逐条对照。
2. I3 采用部分唯一索引，保留 `deleted_at IS NULL`（严格超集，避免软删行占槽）。
3. 迁移默认 `authority_level=self_report(L2)`、`origin_type=system_observed`、`confidence=0.5`（任务书原文，标注待产品确认）。
4. 空证据旧行 → `proposed + review_required` 并计数；悬空 `event_id` → 保留证据行 + 断言 `review_required`，不静默丢弃。
5. 回填不写变更流；`change_seq` 改**全局单调**（便于 MR-5 跨用户拉取）。
6. 012 不 ALTER 旧表，用 `legacy_fact_id` 单边映射。

### 5.3 主 Agent 对契约代码 5 个决策点的裁决

1. 阶段 1 保留 `ContractContext` 桥接；阶段 2 加法式给内核 `RequestContext` 补 `actor_type/purpose`（可选、默认 `user`），登记共享资源。
2. `valid_at` 按业务时点过滤（不强制 `valid_to IS NULL`）；`as_of` 为 `recorded_at` 截止点。
3. `list_summaries` 默认 `status=active`；`SummaryView` 不含 `user_id`，隔离在实现内部。
4. 分页形状 `items/total/limit/offset`，写入 CP-005 fixtures 待双方确认。
5. `ContractError` 首参为 `message`（避免覆盖错误码），阶段 2 复核调用方兼容性。

## ⑥ 子代理分工与复核记录

| 子代理 | 产出 | 主 Agent 复核 |
|---|---|---|
| 数据模型设计 | 阶段 1 数据模型文档 | 抽查 I3 方案与风险表；写入 6 条裁决 |
| 契约文档 | 流程文档 + CP-001…005 + 登记簿 | 抽查 CP 状态均为 `submitted`、无代签；登记簿确认只追加 |
| 契约测试骨架 | 契约代码 + 假实现 + 40 个测试 | 复跑 40 passed + 边界 0 违规；枚举对照 A.4 逐字一致 |
| 认知资料提取 | 外部认知文档要点 | 主 Agent 直读提案原文校正（提案=提案，不是批准） |

**采纳与纠正**：子代理报告「外部文档称无事件总线」→ 复核发现仓库存在进程内 `EventBus` 且 `correct()` 会 `publish(ATTEMPT_CORRECTED)`（`kernel/events.py:38-81`、`attempts/service.py:1313`），但不持久化、不跨进程，故拉模式结论不变；已在 CP-003 如实记录该差异。

## ⑦ 与认知主 Agent 的协作状态

| 提案 | 主题 | 状态 | 对方审核 |
|---|---|---|---|
| CP-001 | 事件读取门面与载荷白名单（27 列审计 + `pp-v1` 白名单） | `submitted` | 无 |
| CP-002 | 推断台账边界声明 | `submitted` | 无 |
| CP-003 | 源数据变更传播（MR-5/MR-6） | `submitted` | 无 |
| CP-004 | 状态词表与遗留别名 | `submitted` | 无 |
| CP-005 | 契约测试包位置 | `submitted` | 无 |

**本阶段发现的真实契约缺口（均来自代码，不是文档）**：

1. `attempt_events` 实际 **27 列**，无 `payload_hash`、无 `occurred_at`、无 `deleted_at`——A.5 要求的三字段只能派生/常量标注（CP-001 已规定 `derived_projection` 与 `fallback`）。
2. `attempts.list_events` 强制 `space_id == ctx.space_id`（`attempts/service.py:1343`），与 DP-1「账号级」冲突；且只有 `limit/offset`、`created_at desc`，无游标 → CP-001 G-04/G-05。
3. 记忆侧 `MemoryService.list_facts` 契约与实现不一致（R1）→ CP-004/CP-005 已登记。

## ⑧ 风险与遗留问题

1. ADR 未拍板：路线未 `accepted` 前不得进入阶段 2。
2. 认知侧零审核记录：契约仍 `proposed-baseline`，所有对外表述须带此标注。
3. CP-001 白名单需认知方确认：`pp-v1` 为记忆侧建议值，未获对方回复。
4. 事件门面受 `space_id` 限制：需在 CP-001 中明确「账号级读取」的改造范围（涉及 attempts 模块，需跨模块协调）。
5. SQLite 部分唯一索引与 `alembic check` 反射风险（设计文档 R-3）。
6. 契约代码暂未被任何生产路径引用（仅测试），需在阶段 2 接入真实实现。

## ⑨ 下一阶段计划与需要你确认的事项

阶段 2（M-A1）计划：012 迁移（11 表，up/down + SQLite/PG 双跑）→ R1/R4/R5 修复 → 仓储 fail-closed → `memory_revision` / `memory_deletion_log` → 事件读取门面（按 CP-001 已确认部分）→ 变更流 → 能力握手 → 现有 4 接口兼容改造 → 相关文档漂移修正。

**需要你确认**：

1. **ADR-001 是否置为 `accepted`**（B 为目标、C 先行、不引入旁路服务/图库）。
2. 是否授权阶段 2 开工（M-A1：加表/加列/加索引、规则式处理、证据门、状态机、变更流）。
3. CP-001 涉及 attempts 模块的「账号级事件读取」改造：是否授权**由记忆侧只读门面实现**（不改 attempts 权威表语义，仅新增只读查询）。
4. DP-3/DP-4 口径是否维持默认（30 天保留期 + 物理清理 dry-run）。
