# 记忆模块 · 阶段 4 报告（生命周期与删除传播）

| 项 | 内容 |
|---|---|
| 阶段 | 4（生命周期与删除传播，已完成） |
| 日期 | 2026-12-10 |
| 授权 | ADR-001 `accepted`；项目负责人批准按「子代理实现、主 Agent 验收」推进 |
| 契约状态 | `proposed-baseline`，认知方**尚未签认**，本报告不代签 |
| 迁移基线 | head `014_memory_retrieval_indexes`（**阶段 4 未新增迁移**；复用 012 的 `deleted_at` 列、`memory_deletion_log`、`memory_job`） |
| 复用裁决 | 不引入新依赖；状态机、删除传播与作业台账均为模块内小实现 |

## ① 交付清单

| 交付 | 位置 | 状态 |
|---|---|---|
| 状态机（逐字对齐契约 A.4）与终态/失效词表 | `backend/app/modules/memory/lifecycle/states.py` | 已验证 |
| 生命周期写服务（迁移 / 软删 / 恢复 / 删除日志） | `backend/app/modules/memory/lifecycle/service.py` | 已验证 |
| 源事件/消息删除传播（墓碑 + 失效 + 日志 + 变更流） | `backend/app/modules/memory/lifecycle/propagation.py` | 已验证 |
| 作业台账与清理 dry-run（DP-4 红线） | `backend/app/modules/memory/lifecycle/jobs.py` | 已验证 |
| HTTP 路由（6 条，主 Agent 已挂载） | `backend/app/modules/memory/lifecycle/api.py` + `module.py` | 已验证 |
| 生命周期/传播测试 | `backend/tests/modules/test_memory_lifecycle.py` | 13 passed |
| 作业台账测试 | `backend/tests/modules/test_memory_jobs.py` | 6 passed |
| 路由测试（最小 app + 依赖覆盖） | `backend/tests/modules/test_memory_lifecycle_api.py` | 5 passed |

路由（挂载前缀 `/api/v1/memory`，全部 `require_user`、响应带 `request_id`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/lifecycle/assertions/{id}/transitions` | 状态迁移，`expected_version` 乐观锁 |
| POST | `/lifecycle/assertions/{id}/delete` | 软删（保留期内可恢复） |
| POST | `/lifecycle/assertions/{id}/restore` | 恢复（默认 30 天窗口） |
| POST | `/lifecycle/source-deletions` | 源事件/消息删除传播，支持 `dry_run` |
| GET | `/lifecycle/deletion-logs` | 账号级删除日志 |
| POST | `/lifecycle/jobs/cleanup-dry-run` | 清理 dry-run（唯一清理入口） |

## ② 关键语义与裁决

| 事项 | 口径 |
|---|---|
| 状态迁移 | 严格按 A.4：`proposed→accepted/rejected`、`accepted→superseded/conflicted/retracted/archived`、`conflicted→accepted/superseded`、`superseded→conflicted`（仅 user）、`archived→accepted`；`rejected/retracted/deleted` 终态 |
| 幂等 | 目标状态与当前相同直接返回，不写修订/变更；重复软删返回既有 soft_delete 日志；重复传播无命中证据时全 0 且不写行 |
| 审计 | 每次成功变更恰好 +1 `memory_revision`、+1 `memory_change_feed`、`version += 1`；快照 `before/after`，软删快照额外含 `deleted_at/deleted_by/delete_reason` |
| 版本冲突 | `expected_version` 不符 → 409 `version_mismatch`；非法迁移 → 409 `invalid_transition` |
| 软删 | 只置 `deleted_at/deleted_by/delete_reason`（**不物理删**），读路径立即过滤；写 `assertion_deleted` 变更 + `soft_delete` 删除日志（`propagation_status=applied`）；同步旧表 `user_memory_facts.status=archived` |
| 恢复 | 仅限 30 天内（超出 → 409 `retention_expired`）；清空删除标记；若恢复为 `accepted` 先检查 I3 槽位（被他行占用 → 409 `slot_occupied`）；旧表回 `active` |
| 源删除传播 | 仅当前账号 `valid` 证据；命中证据置 `tombstoned`；剩余 `supports` 为 0 的 `accepted/conflicted` 当前有效断言置 `valid_to=now` + `review_required=true`（**不改 status**）；按输入 id 写 `event_deleted`/`message_deleted` 变更与 `source_deleted` 删除日志 |
| 作业台账 | `dedupe_key` 对非终态作业幂等；清理 dry-run 只统计 `deleted_at <= now - 30d` 并写 `status='dry_run'` 作业，**绝不 DELETE/UPDATE 业务行** |
| DP-4 红线 | `run_cleanup(dry_run=False)` 直接 422 `physical_cleanup_disabled`，不写任何行；30 天保留期仍是待确认建议值 |

## ③ 验证证据（主 Agent 复跑）

```
# 阶段 4 新增 + 关键回归
uv run pytest tests/modules/test_memory_lifecycle.py tests/modules/test_memory_jobs.py \
  tests/modules/test_memory_lifecycle_api.py tests/modules/test_memory_service_v2.py \
  tests/modules/test_memory_facade.py tests/modules/test_memory_contract_view.py \
  tests/modules/test_memory.py -q
→ 63 passed

# 完整记忆相关测试（含检索、抽取、治理、契约测试包）
uv run pytest tests/modules/test_memory*.py tests/adapters/test_text_similarity.py \
  tests/contract/memory_cognitive -q
→ 193 passed

uv run python -m scripts.check_boundaries
→ OK: 0 boundary violations (290 files checked)

uv run python -m scripts.license_check
→ PASS: all licenses within allowlist
```

## ④ 设计偏差与契约缺口

| 事项 | 处理 | 原因 |
|---|---|---|
| 恢复的变更种类 | 复用 `assertion_created` + `detail={"restore": true, "from_status": ...}` | 契约 A.4 没有 `assertion_restored`；未擅自新增枚举，建议阶段 5 走 A.11 提案 |
| 源删除不写断言级变更 | 只写 `event_deleted`/`message_deleted` | 契约 A.5 规定记忆侧对源删除发布这两类；断言通过 `valid_to` 失效，`review_required` 提示复核 |
| 传播只对有命中证据的输入 id 写日志/变更 | 无命中的 id 静默跳过 | 同时满足「每个命中源写一条」与「重复调用不新增行」 |
| 快照列 | 比旧 service 快照多 `deleted_at/deleted_by/delete_reason` | 否则软删/恢复的 `before/after` 只能看出 version 变化 |
| `requested_at` | 显式写 `now` | 同秒多条日志否则只能按随机 UUID 排序 |
| 删除日志 `effective_at` | 软删写 `now` | API 返回 `deleted_at` 取该值，避免依赖数据库默认时间 |
| 旧接口可见性（空白测试后修复） | `service._load_owned` 对软删断言返回 404；`list_facts` 用相关 `EXISTS` 排除软删行与 `valid_to` 非空的失效断言 | 空白测试发现软删/源删除失效后旧 `/facts*` 仍可见，违反契约 A.4「`deleted_at` 非空即对一切读取不可见」 |

## ⑤ 未完成与风险

1. **并发兜底**：迁移/恢复仅靠 `version` 乐观锁 + I3 部分唯一索引；极端并发撞唯一索引会以 `IntegrityError`（500）暴露，尚未映射为 409。
2. **恢复的旧表唯一键**：旧表从 `archived` 回 `active` 可能撞 `uq_user_memory_facts_active_dedupe`（同内容同证据已有另一条 active），当前未预检。
3. **契约缺口**：`assertion_created` 复用需消费方识别 `detail.restore`；认知方签认前不得视为稳定语义。
4. **作业只有台账**：未实现 worker 领取/退避/重试；`memory_job` 的 `locked_by/attempts` 仅预留。
5. **无物理清理**：DP-4 未确认，生产物理清理完全未实现；30 天窗口仅用于恢复与 dry-run 统计。
6. **未做 PG 专属验证**：阶段 4 全部为通用 SQL（无 PG-only 索引/类型），SQLite 实测覆盖；PG 复跑随阶段 5 全量回归。
7. **HTTP 读不到断言 `version`**：迁移/删除强制 `expected_version`，但当前无断言读接口、创建响应也不含 `version`（空白测试发现，本轮按选择未修）。
8. **API 文档路由缺口**：`docs/API_REFERENCE.md` 仍只列 4 条旧接口，未包含 6 条 lifecycle 与 3 条 contract 路由（空白测试发现，本轮未修）。

## ⑥ 下一步

1. **空白测试**：新开无上下文子代理，仅给仓库路径与「从零理解并使用记忆模块」任务，验证实际可用性与文档缺口。
2. 阶段 5：检索/抽取/治理/生命周期接入真实写路径与只读消费方；按需补充向量回填与 embedder。
3. 待项目负责人确认 DP-3（冲突裁决）与 DP-4（保留期/物理清理）后再扩展自动裁决与清理。
