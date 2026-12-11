# 记忆模块 · 阶段 2 验收报告（核心数据层 + 契约门面）

| 项 | 内容 |
|---|---|
| 阶段 | 2（数据层、门面层、回填与证据写入，已完成） |
| 日期 | 2026-12-10 |
| 授权 | ADR-001 `accepted`；M-A1（加表/加列/加索引、规则式处理、状态机、变更流）由项目负责人「快搞一下」授权 |
| 契约状态 | `proposed-baseline`，认知方**尚未签认**，本报告不代签 |
| 迁移基线 | head `013_legacy_fact_dedupe`（012 建 11 张 `memory_*` 表，013 改旧表去重） |

## ① 交付清单

| 交付 | 位置 | 状态 |
|---|---|---|
| 012 迁移：11 张 `memory_*` 表 + 部分唯一索引 + 枚举 CHECK | `backend/alembic/versions/012_memory_assertion_core.py` | SQLite 已验证 |
| 013 迁移：`content_hash`/`evidence_hash` + 空证据 CHECK + 部分唯一去重索引 | `backend/alembic/versions/013_legacy_fact_dedupe.py` | SQLite 已验证；离线 `--sql` 安全 |
| fail-closed 仓储 | `backend/app/modules/memory/repository.py` | 已验证 |
| 写路径：旧表 + 断言镜像 + 证据 + 修订 + 变更流同事务 | `backend/app/modules/memory/service.py` | 已验证 |
| 事件读取门面 MR-1（账号级、游标、`pp-v1` 投影） | `backend/app/modules/memory/events.py` | 已验证 |
| 契约门面 MR-0/2/3/4/5/6 | `backend/app/modules/memory/facade.py` | 已验证 |
| 运维只读路由 `/api/v1/memory/contract/{capabilities,changes,references}` | `backend/app/modules/memory/ops_api.py`、`module.py` | 已验证 |
| 历史回填脚本（两遍扫描、幂等、dry-run） | `backend/scripts/backfill_memory_assertions.py` | 已验证 |
| 契约类型与假实现（认知方联调用） | `cognitive_contracts.py`、`cognitive_fakes.py`、`tests/contract/memory_cognitive/` | 40 passed |

## ② 关键裁决

| 事项 | 裁决 |
|---|---|
| MR-3（证据读取）/ MR-6（证据变更） | 由 `degraded` 升为 `supported`：`memory_evidence` 已有创建路径 + 回填路径 |
| MR-4（摘要） | 维持 `degraded`：读路径可用，但系统尚未接入摘要生成 |
| 旧接口 `/api/v1/memory/facts*` 读路径 | **不切换**，继续读 `user_memory_facts`；契约侧读 `memory_*`。切读要等 PG 全链路验证后再做 |
| 回填范围 | 两遍：无镜像的补镜像 + 证据；有镜像缺证据的补证据（修「第二批之前写入的镜像没有证据」盲区） |
| 回填是否写修订/变更流 | 不写：历史事实的「创建」不是治理事件，避免变更流回灌噪声 |
| 回填是否校验 `attempt_events` 存在性 | 不校验：历史事实可能引用已清理事件；跨模块无外键，保持 as-recorded |
| `get_events` 不存在/他人事件 | 静默跳过（以契约 A.5 为准，CP-001 §5.6 的 422 表述作废） |
| `target_id IS NULL` 的变更行 | 不投递 |
| `AssertionView.subject_id` 缺失 | 回退 `subject_key`，登记为已知限制 |
| `SummaryView.scope` | 只映射 `scope_key`，登记为已知限制 |
| 013 离线 `--sql` | 跳过数据回填（与 009 同约定）；**PG 若走 `--sql` 部署，必须升级后另跑一次在线回填**，否则历史行哈希为空、唯一索引语义不成立 |

## ③ 本轮修掉的回归

| 问题 | 根因 | 修复 |
|---|---|---|
| `test_memory_schema.py` 让后续全量测试的 `caplog` 全空（tutor/variant/redis/pii 共 5 例） | 进程内 `alembic.command.upgrade` 触发 `env.py` 的 `fileConfig(disable_existing_loggers=True)`，禁用 `app.*` logger | 改为子进程执行 alembic（与 `test_calibration_contract` 同法） |
| `test_calibration_contract` 断言 head = `011` | 硬编码旧 head | 改为动态解析 `ScriptDirectory.get_heads()` |
| 离线 SQL 渲染报 `NoneType.all` | 013 的 `_backfill_hashes` 在 `MockConnection` 上取结果 | `op.get_context().as_sql` 时跳过数据回填 |

## ④ 验证证据（主 Agent 复跑）

```
uv run pytest -q
→ 1553 passed, 13 skipped in 2100.57s（0 failed；基线 1470 passed，本轮净增 83 个测试）

uv run python -m scripts.check_boundaries
→ OK: 0 boundary violations (274 files checked)

uv run alembic heads
→ 013_legacy_fact_dedupe (head)
```

## ⑤ 未完成与风险

1. **PG 已实测（补记见 ⑦）**：012/013 的 PG 分支在树莓派 PG 17 + pgvector 0.8.0 上通过；pgvector/HNSW 的**大数据量性能**仍未压测。
2. **旧接口读路径未切换**：`user_memory_facts` 仍是唯一事实来源，双写期间若两条路径不一致只能靠回填脚本对齐。
3. **契约未签认**：MR-0 公布的 `supported/degraded` 是对认知方的自述，未经对方确认。
4. **文档漂移**：本轮已修正与本模块相关的 5 处（根 `README.md`、memory `README.md`、`docs/VERIFICATION.md`、`docs/DEPLOY_PI.md`、`docs/DOMAIN_MAP.md`）。
5. **013 离线 `--sql` 不带数据回填**：PG 若用 `--sql` 部署，需在升级后另跑一次在线回填（脚本/迁移均已在 docstring 注明）。

## ⑥ 下一步

1. 阶段 3A：FTS + 向量召回 + RRF + 预算（复用决策：`rapidfuzz` 已引入并登记，MIT）。
2. 阶段 3B：抽取/冲突检测（用 `rapidfuzz` 做近重复比较）。
3. 阶段 4：生命周期与删除传播；阶段 5：接真实只读消费方；阶段 6：验收。

## ⑦ PG 实测补记（2026-12-10，树莓派 4B 4G / Debian 13 / PG 17 / pgvector 0.8.0）

| 项 | 结果 |
|---|---|
| 迁移全链路 `alembic upgrade head` | 通过：`001 → 013`，含 012 的 11 张表与 013 的哈希列/CHECK/唯一索引 |
| 013 降级 → 升级、012 降级到 011 → 升级 | 通过（`downgrade 013→012`、`downgrade 012→011`、`upgrade head`） |
| 013 历史行哈希回填（PG） | 通过：3 条历史 fact 升级后 `content_hash`/`evidence_hash` 均为 64 位十六进制，唯一索引真实存在 |
| 重复 active 行预检 | 通过：插入「同内容（尾随空格）+ 同证据」两条后升级，抛可读 `RuntimeError` 并整体回滚；清理后重试成功 |
| `test_pg_negative.py` + `test_pgvector_backfill.py` + `test_shadow_predictions.py`（`PG_TEST_URL`） | 24 passed |
| 环境改动 | 仅新增：`listen_addresses='*'`、`pg_hba.conf` 一行 `memory_test@192.168.4.0/24`、角色 `memory_test`（CREATEDB，非超级用户）、独立库 `memory_module_test`（含 `vector` 扩展）；两份配置文件已备份为 `*.bak-20261210`；未触碰 `llm_gateway` / `pal_pgtest` |
| 数据状态 | 测试库数据已清空，版本停在 `013` |
