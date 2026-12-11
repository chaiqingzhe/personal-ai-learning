# 记忆模块 · 阶段 2 进度报告（核心数据层与基础能力 · 第一批）

| 项 | 内容 |
|---|---|
| 阶段 | 2（进行中，第一批完成） |
| 日期 | 2026-12-10 |
| 授权 | ADR-001 已 `accepted`；M-A1（加表/加列/加索引、规则式处理、状态机、变更流）已由项目负责人「快搞一下」授权 |
| 本轮结论 | 数据层 + P0 缺陷修复完成并验证；事件门面/能力握手/变更流读接口尚未开工 |

## ① 本轮完成（14.1 分级）

| 项 | 状态 | 证据 |
|---|---|---|
| 012 迁移：11 张 `memory_*` 表 + 部分唯一索引 + 枚举 CHECK | 已验证（SQLite） | `012_memory_assertion_core.py`；up→down→up 通过 |
| 013 迁移：`user_memory_facts` 加 `content_hash`/`evidence_hash` + 部分唯一去重索引 + 空数组 CHECK | 已验证（SQLite） | `013_legacy_fact_dedupe.py`；方言分支：SQLite `<> '[]'`、PG `jsonb_array_length>0` |
| 仓储层 fail-closed | 已验证 | `memory/repository.py`：构造锁定 `user_id`，按 id 读取不匹配返回 None；只 flush 不 commit |
| R1 契约/实现签名不一致 | 已修复 | `contracts.py` 与 `service.py` 签名逐字一致；`contracts.py` 零 ORM 依赖（仅 kernel + 标准库） |
| R4 并发幂等 | 已修复 | 哈希身份 + 部分唯一索引 + `IntegrityError` 回读，删除 Python 全表比较 |
| R5 空证据 DDL 兜底 | 已修复 | `source_event_ids <> '[]'`（SQLite）/ `jsonb_array_length>0`（PG），插入 `[]` 抛 IntegrityError |
| 修订与变更流（写侧） | 已验证 | create/archive 同事务写 `memory_revision` + `memory_change_feed`；幂等路径不重复写 |
| 现有 4 接口兼容 | 已验证 | 响应字段零变化；18 个既有测试未改且全绿 |
| 事件读取门面（MR-1） | 未开始 | — |
| 能力握手（MR-0）/变更流读接口（MR-5/6） | 未开始 | — |
| 历史数据回填 + 读路径切换 | 未开始 | 当前仅新写入做镜像行 |

## ② 证据（主 Agent 复跑）

```
uv run pytest tests/modules/test_memory.py tests/modules/test_memory_schema.py \
  tests/modules/test_memory_service_v2.py tests/modules/test_memory_contract_view.py -q
→ 38 passed in 84.85s
uv run python -m scripts.check_boundaries
→ OK: 0 boundary violations (271 files checked)
uv run alembic heads
→ 013_legacy_fact_dedupe (head)
```

## ③ 决策与偏差裁决

| 偏差/决策 | 裁决 |
|---|---|
| `valid_to > valid_from`（严格） | 接受，符合 I4；相等区间由 DB 拒绝并有测试 |
| `change_seq` 全局单调 + `UNIQUE(change_seq)` | 接受；PG 序列未实测 |
| 受控词表不加 CHECK（仅代码常量） | 接受（设计 §4.3） |
| `MEMORY_CHANGE_SEQ` 挂 `Base.metadata` | 接受；PG `alembic check` 若有序列差异，走 env.py 白名单 |
| 服务层曾把契约改成返回 ORM 行 | **否决并已回退**：`list_facts` 返回 `tuple[list[MemoryFactView], int]`，`api.py` 做投影映射，契约零 ORM 依赖 |
| `list_fact_views` 保留为兼容薄别名 | 接受（既有 18 测试调用，行为同源单实现） |
| 子代理越界修改 `test_memory_schema.py` | 接受：因 013 成为新 head，断言改为「013 回滚后 012 表仍在，再降一次才消失」，比原断言更严格 |
| 镜像断言行 `legacy_fact_id=fact.id` | 接受：便于 archive 按 fact.id 定位；`subject_key` 含内容+证据哈希，保留「同内容不同证据=新断言」语义 |
| 内容归一化 NFKC + 折叠空白 | 接受；仅空白差异视为同一条，已在报告中标注 |
| `memory_revision.snapshot = {"before","after"}` | 接受（模型仅一个 snapshot 列） |

## ④ 风险与遗留

1. **PG 全链路未实测**（本机无 docker、无 `PG_TEST_URL`）：012/013 的 PG 分支、pgvector、`alembic check` 均未验证。阶段 3A 前必须解决，否则 HNSW/召回无法验收。
2. 历史 `user_memory_facts` **尚未回填**到 `memory_assertion`/`memory_evidence`；读路径仍走旧表，属计划内第二步。
3. `memory_evidence` 未写（本轮未要求），断言镜像行暂无证据行，MR-3 查询会为空——阶段 2 第二批补齐。
4. 事件门面需按 CP-001 `pp-v1` 白名单实现：`attempt_events` 缺 `payload_hash`/`occurred_at`/`deleted_at`，只能派生或标 `fallback`。
5. `attempts.list_events` 强制 `space_id == ctx.space_id`，与账号级门面冲突（CP-001 G-04），需记忆侧自建只读查询而非复用该服务。

## ⑤ 阶段 2 第二批（下一步）

1. 事件读取门面 `memory/events.py`（账号级、游标、`payload_projection` 白名单）。
2. 能力握手 `MR-0` + 断言/证据/摘要读 `MR-2/3/4` + 变更流 `MR-5/6`（`memory/facade.py`）。
3. 运维只读路由（capabilities / changes / references），由主 Agent 在 `module.py` 做最小注册。
4. 历史回填脚本 + 读路径切换（双写 → 回填 → 切读）。
5. 文档漂移修正（与本模块相关的 5 处）。

---

## ⑥ 第二批（门面层）完成记录 — 2026-12-10

| 项 | 状态 | 证据 |
|---|---|---|
| 事件读取门面 `memory/events.py`（MR-1，账号级、游标、`pp-v1` 投影、派生 `payload_hash`） | 已验证 | `tests/modules/test_memory_events.py` |
| 门面 `memory/facade.py`（MR-0/2/3/4/5/6） | 已验证 | `tests/modules/test_memory_facade.py` |
| 运维只读路由 `/api/v1/memory/contract/{capabilities,changes,references}` | 已验证 | 路由已挂载（`module.router` 内 `original_router` 三条路径） |
| 模块注册（主 Agent 执行） | 已完成 | `module.py`：注册 `ContractCapabilities`/`MemoryReadService`/`SourceChangeFeed`/`EvidenceEventReader` |

**回归（主 Agent 复跑）**：`97 passed`（57 模块 + 40 契约）、边界 `0 violations（274 files）`、head `013_legacy_fact_dedupe`。

**主 Agent 裁决**：
1. `get_events` 对不存在/他人事件**静默跳过**（以契约 A.5「视为不存在」为准，CP-001 §5.6 的 422 表述作废，需在 CP-001 修订）。
2. 能力矩阵：MR-3、MR-6 因 `memory_evidence` 尚无写入路径，由 `supported` 下调为 **`degraded`**；MR-4 维持 `degraded`；MR-1/2/5 `supported`。
3. `target_id IS NULL` 的变更行不投递，可接受。
4. `AssertionView.subject_id` 缺失回退 `subject_key`、`SummaryView.scope` 只映射 `scope_key`，接受并登记为已知限制。

**仍缺（阶段 2 收尾）**：历史回填 + 读路径切换、`memory_evidence` 写入、文档漂移修正（与本模块相关 5 处）。
