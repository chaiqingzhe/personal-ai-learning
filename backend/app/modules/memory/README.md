# memory 模块（长期记忆）

账号级、只读优先的长期记忆：保留 Wave2 的 `user_memory_facts` 旧接口，
新增可治理断言模型与跨模块只读契约。**不依赖**图数据库、向量库、消息队列；
`depends_on = ()`，对 `attempt_events` 只走独立 MetaData 的只读 Core 镜像。

## 能力

- **旧接口（保持兼容）**：`POST /api/v1/memory/facts`（创建）、`GET /facts`（列表）、
  `POST /facts/{fact_id}/archive`（归档）、`GET /facts/{fact_id}/sources`（来源）。
  创建时证据必须是同账号 `attempt_events`，否则 422；同内容+同证据幂等，不产生第二行。
- **断言核心（迁移 012）**：11 张 `memory_*` 表承载断言、证据链、修订/审计、实体与关系
  （V1 预留）、冲突组（V1 预留）、派生运行台账、摘要、变更流/outbox、删除日志、作业台账。
- **跨模块只读契约（MR-0…MR-6）**：能力自述、事件读取、断言与证据读取、摘要读取、
  变更流、引用反查；实现见 `facade.py` / `events.py`，形状见 `cognitive_contracts.py`。
- **运维只读路由**：`GET /api/v1/memory/contract/{capabilities,changes,references}`，
  统一 `require_user`，响应带 `request_id`，游标为服务端不透明字符串。
- **检索层（阶段 3A，迁移 014）**：`retriever/` 提供账号级关键词 + PG FTS + 向量三路
  召回，RRF(k=60) 融合后按 token 预算（默认 1200 / 上限 4000）整条截断。PG 上走
  `embedding_vec halfvec(1024)` + HNSW，缺向量或非 PG 时回退 JSONB + Python 余弦；
  无 query embedding 时跳过向量路，绝不伪造相似度。`simple` 分词器不切中文，
  纯 CJK 查询的 FTS 路由显式跳过（靠 `content`/`subject_key` 的 trigram/LIKE 召回）。
- **形成与治理（阶段 3B）**：`extractor/rules.py` 是确定性的规则式候选抽取（中文/英文
  少量明确句式），只产出 `ai_extraction` 候选、**不落库、不接 LLM**，必须经用户确认；
  `governance/conflicts.py` 做同槽位字面近重复/冲突检测（rapidfuzz 只在
  `app/adapters/text_similarity.py` 封装），冲突只记录 `memory_conflict` 待裁决，
  **不自动改断言状态、不选 winner**（DP-3 未确认）。
- **生命周期与删除传播（阶段 4）**：`lifecycle/` 提供 A.4 状态机（乐观锁 + 非法迁移
  409）、软删/保留期恢复（默认 30 天，DP-4 待确认）、源事件/消息删除传播（证据墓碑、
  无剩余 supports 的断言置 `valid_to` + `review_required`）与删除日志；作业台账只支持
  `dry_run`，`run_cleanup(dry_run=False)` 直接 422，**不执行任何物理清理**。
  旧 `/facts*` 读接口与治理表可见性对齐：软删断言返回 404，`GET /facts`（active）
  不再返回已软删或源删除后 `valid_to` 非空的失效断言。
  路由：`POST /lifecycle/assertions/{id}/{transitions,delete,restore}`、
  `POST /lifecycle/source-deletions`、`GET /lifecycle/deletion-logs`、
  `POST /lifecycle/jobs/cleanup-dry-run`。
- **学科/知识点分层（阶段 5A，迁移 015）**：学科是归一化字符串，不是 `space_id`；
  `POST /assertions` 写入学科级/KP 级断言（`subject_type=subject|knowledge_point` +
  `academic_subject`），只写治理表、不写旧 `user_memory_facts`；`GET /assertions`
  支持 `subject/academic_subject/subject_type/knowledge_point_id` 过滤；
  `POST /search` 把三路召回暴露为 HTTP 并增加学科/KP 过滤。5A 不接模型、不做摘要。
- **总记忆与摘要（阶段 5B）**：`GET /profile` 纯 SQL 聚合账号级/学科级事实；
  `POST /summaries/rebuild` 生成/重建 `memory_summary(long, user|subject)`，
  有 `LLMClient` 时用 `TaskType.SUMMARIZE`，未注册/失败时规则摘要并标 `degraded`；
  `GET /summaries` 读 active 摘要。断言创建/归档/迁移/软删/恢复/源删除失效会把
  相关摘要标 `stale`，需重建后恢复 active。**模型只经 `LLMClient` 消费，不新建客户端。**
- **认知推断只读桥（5D）**：`GET /facts/{id}/sources` 增加 `inference_refs`，
  通过可选的 `CognitiveBridge` 反查 `InferenceReadService.list_inferences(
  subject_type="memory_fact", subject_id=<fact_id>)`。只读、不落库；认知模块缺席、
  未注册、`cognitive_inference_exposed=False`（或影子模式）时一律返回空，
  不影响记忆读写。当前仓库未包含 cognitive 模块，桥会在合并后自动生效。
- **明确的缺口**：运行时 embedder/分类器接线（5C，依赖外部模型与 DP-2）；
  无图数据库与队列；作业台账无 worker 领取/重试，物理清理按 DP-4 红线未实现；
  推断引用尚未持久化（不写 `memory_refs`，记忆更正也不会让推断失效）。

## 表

| 表 | 说明 |
|---|---|
| `user_memory_facts` | 旧事实表；迁移 013 增加 `content_hash` / `evidence_hash`、空证据 CHECK 与 active 部分唯一索引 |
| `memory_assertion` / `memory_evidence` / `memory_revision` | 断言、证据链、只追加修订 |
| `memory_entity` / `memory_relation` | V1 预留 |
| `memory_conflict` | 冲突组；阶段 3B 起可写 `detected` 待裁决记录（无 winner/resolution） |
| `memory_derivation_run` / `memory_summary` | 派生台账与摘要（可重建派生物） |
| `memory_change_feed` / `memory_deletion_log` / `memory_job` | 变更流；阶段 4 起删除日志记录软删/源删除/恢复，作业台账记录清理 dry-run |

迁移：`012_memory_assertion_core` → `013_legacy_fact_dedupe` →
`014_memory_retrieval_indexes` → `015_memory_subject_scope`（当前 head；
014 为 PG-only 检索索引，SQLite no-op；015 增加 `academic_subject` 与学科/摘要索引）。

## 契约状态

记忆–认知共同契约版本 `v0.2-baseline`，状态 **`proposed-baseline`**：
只完成了记忆侧形状与只读实现，**尚未经认知方签认**，不得表述为「已确认/已生效」。
契约正文见 `docs/architecture/memory-cognitive-contract.md`（只读参考；改动须走提案）。
不支持的能力必须返回 `capability_unsupported`，不能以空结果冒充。

## 边界

- 模块间只允许 import 本目录 `contracts.py` / `cognitive_contracts.py`；禁止 import
  `models` / `service` / `api` / `repository` 等内部实现。
- 写路径：`create_fact` / `archive_fact`（旧接口）、`create_assertion`（学科/知识点，
  只写治理表）、`lifecycle` 路由（迁移/软删/恢复/源删除传播/清理 dry-run）；
  证据校验失败即 422；不接受无证据写入。
- 账号级过滤：只按 `ctx.user_id`；`space_id` 仅作来源记录/可选过滤。

## 代码与测试

- 入口与装配：`module.py`；HTTP：`api.py`（旧接口）、`ops_api.py`（契约运维路由）、
  `assertions_api.py`（学科断言写读）、`search_api.py`（检索）、
  `insights_api.py`（摘要/总记忆）。
- 业务与数据：`service.py`、`repository.py`；契约门面：`facade.py`、`events.py`、
  `cognitive_contracts.py`、`cognitive_fakes.py`（内存假实现）；模型：`models.py`。
- 检索层：`retriever/retriever.py`（召回）、`fusion.py`（RRF）、`budget.py`（token 预算）。
- 形成与治理：`extractor/rules.py`（规则抽取）、`governance/conflicts.py`（冲突检测）；
  相似度薄封装：`backend/app/adapters/text_similarity.py`（唯一 import rapidfuzz 处）。
- 生命周期：`lifecycle/states.py`（状态机）、`service.py`（迁移/软删/恢复）、
  `propagation.py`（源删除传播）、`jobs.py`（台账 + dry-run）、`api.py`（路由）。
- 学科范围：`subject_scope.py`（归一化 + 受控谓词）、`read_service.py`（HTTP 读模型）。
- 总记忆：`profile.py`（账号/学科聚合）、`summary/`（候选查询、规则摘要、生成器、
  stale 联动）、`llm.py`（唯一模型边界，仅 `LLMClient`）。
- 认知桥：`cognitive_bridge.py`（只读 `InferenceReadService`，影子模式门控、
  可选依赖、失败降级）。
- 测试：`backend/tests/modules/test_memory*.py`（含 `test_memory_retriever*.py`、
  `test_memory_extractor.py`、`test_memory_governance.py`、`test_memory_lifecycle*.py`、
  `test_memory_jobs.py`、`test_memory_subject*.py`、`test_memory_summary*.py`、
  `test_memory_profile.py`、`test_memory_insights_api.py`）、
  `backend/tests/adapters/test_text_similarity.py`、
  `backend/tests/contract/memory_cognitive/`；PG 集成用例由 `PG_TEST_URL` 门控。
