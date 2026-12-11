# 记忆模块 · 阶段 0 审计报告（现状审计与调研结论映射）

| 项 | 内容 |
|---|---|
| 阶段 | 0（只读审计，未修改任何业务代码） |
| 主 Agent | 记忆模块主 Agent（唯一） |
| 日期 | 2026-12-10 |
| 依据 | 《记忆模块实施任务书》第 3、8.1、11（阶段 0）、15 章；《长时记忆前沿开源项目深度调研与架构选型报告（完整版）》 |
| 结论 | 现有实现 = 「证据守门 + 账号级 KV 列表」；17 项能力中 ✅3 / 🟡5 / ❌9，与调研报告 9.6 一致（本轮复核无反转） |

---

## ① 目标与范围

- 核实仓库真实状态（代码 > 文档），逐项复核调研报告第 9 章「仓库事实快照」、9.6 的 17 项能力矩阵、9.9 的 15 条风险（R1–R15）、9.8 的 12 处文档漂移。
- 盘点可复用组件、迁移链、任务机制、LLM 网关、pgvector 现状，形成「调研结论 → 工程方案」映射表（任务书第 4 章）。
- 登记子 Agent 分工与写入范围（任务书 10.2），为阶段 1 契约落盘做准备。
- **不做**：不改代码、不改迁移、不做选型拍板（ADR 在阶段 1 以 `proposed` 提交）。

## ② 已完成项（按 14.1 五级口径）

| 项 | 状态 | 证据 |
|---|---|---|
| 仓库事实基线核验（HEAD/分支/工作区/迁移链） | 已验证 | 见 ③ 基线表 |
| 17 项能力矩阵复核 | 已验证 | 见 ④.1；逐项对照代码 |
| R1–R15 风险复核 | 已验证 | 见 ④.2（含 2 处与调研不一致的修正） |
| 12 处文档漂移复核 | 已验证（抽样 6 处逐字核对，其余引用报告行号） | 见 ④.3 |
| 迁移链与 DB 能力盘点 | 已验证 | 见 ④.4 |
| 任务机制/LLM 网关/pgvector 盘点 | 已验证 | 见 ④.5 |
| 复用组件许可证扫描（13 个本地克隆） | 已验证 | 见 ④.6 |
| 全量测试基线 | 已验证：`1470 passed, 13 skipped`，47 分 17 秒，退出码 0 | `uv run pytest -q`（2026-12-10 实测） |
| ADR / 契约基线落盘 | 未开始（阶段 1） | — |

## ③ 事实基线（2026-12-10 实测）

| 项 | 实测值 | 证据 |
|---|---|---|
| HEAD | `c171808b8a6e16c1dcc76c129b2f24a7c7b6dc37`（2026-12-09 16:56:19 +0800，`fix(tutor): 让显式提示请求真正升级并补充手动入口`） | `git log -1` |
| 分支 | `main` | `git branch --show-current` |
| 工作区 | 未跟踪：`.research/`、`analysis/`、两份《长时记忆…调研…报告》md（均为调研资产，未提交） | `git status --porcelain` |
| 迁移文件数 | 13（含两条 `008_*`、两条 `009_*` 分支，`011_merge_calibration_tutor` 收束） | `backend/alembic/versions/` |
| Alembic head | `011_merge_calibration_tutor`（唯一 head） | `uv run alembic heads` |
| 记忆表 | 仅 `user_memory_facts` 1 张；无 `content_hash`、无唯一约束（仅 4 个普通索引 + 2 个 CHECK） | `backend/app/modules/memory/models.py:78-124` |
| 记忆 HTTP 接口 | 仅 4 个（`POST /facts`、`GET /facts`、`POST /facts/{id}/archive`、`GET /facts/{id}/sources`） | `memory/api.py:74-147` |
| 记忆测试 | `tests/modules/test_memory.py` 共 **18** 个 `test_`（文件头注释自称 16 条，属内部漂移） | `test_memory.py:198-423` |
| 外部消费方 | **零**：全 `backend/` 仅 memory 自身与 `test_memory.py` import `MemoryService` | `grep "from app.modules.memory"` 共 13 命中，全部在模块内/测试 |
| 前端 | `frontend/src/modules/` 无 `memory` 目录（16 个模块目录） | 目录清单 |
| `docs/architecture/`、`docs/memory/` | 均**不存在**（本报告为 `docs/memory/` 首个文件） | `Test-Path` |
| 认知调研报告 | **已找到（仓库外）**：`E:\个人ai学习与成长系统项目\github\专用认知模型\docs\`，含 `cognitive-model-complete-report.md`(593KB)、`cognitive-model-research-report.md`、`interface-requirements`、`data-requirements`、`open-questions`、`architecture/interface-proposals/cognitive-model-interface-proposals.md`、`cognitive/认知模型模块实施任务书.md`(104KB)、`cognitive/audit/*` | 目录实测（2026-12-10 更新） |
| 记忆调研分册 | `analysis/长时记忆调研/00-08` 共 9 个文件（含 07 认知模型兼容性矩阵） | 目录清单 |
| 项目书 | `项目书/个人AI学习与成长系统_项目书_v2.4_账号级画像与学段公共题库修订版.md` | 目录清单 |

**测试与迁移基线（2026-12-10 实测）**：

| 项 | 结果 |
|---|---|
| 命令 | `cd backend && uv run pytest -q` |
| 结果 | **1470 passed, 13 skipped, 0 failed**，耗时 **2837.33s（47:17）**，退出码 0 |
| 跳过原因 | 13 条（报告未逐条展开；后续阶段需确认是否为 PG-only / 无 `PG_TEST_URL` 跳过——调研记录曾称 7 条 PG-only，本轮为 13 条，存量已变化） |
| 迁移 head | `011_merge_calibration_tutor (head)`，唯一 |
| 环境 | 首次运行由 `uv` 自动建 `.venv`；单进程、无 xdist；SQLite 默认库 |
| 与文档对比 | `README.md:405` 称 1171 passed / 7 skipped（2026-12-05），`KNOWN_LIMITATIONS.md` 另有 16 模块/64 表口径 → 存量已增长，文档数字均过期 |

## ④ 审计明细

### 4.1 能力矩阵（17 项，本轮复核）

| # | 能力 | 判定 | 复核证据 |
|---|---|---|---|
| 1 | 事件与事实分离 | ✅ 已实现 | `attempt_events` 与 `user_memory_facts` 分属模块；只读镜像 `memory/models.py:60-71`，service 只 SELECT |
| 2 | 证据链 | 🟡 部分 | 回查 `api.py:134-147`；只有 id 列表，无 `evidence_role`/权重/原文片段 |
| 3 | 时间有效性 | ❌ 未实现 | 无 `valid_from/valid_to/as_of`，仅 `created_at/updated_at` |
| 4 | 冲突处理 | ❌ 未实现 | 同内容不同证据并存为新行（`test_memory.py:289`） |
| 5 | 历史查询 | 🟡 部分 | 仅 `status` 过滤，无版本/时点回放 |
| 6 | 自动抽取 | ❌ 未实现 | 无 extractor，只有手工 POST |
| 7 | 向量检索（记忆域） | ❌ 未实现 | `user_memory_facts` 无 embedding 列；pgvector 仅服务 `knowledge_chunks` |
| 8 | 混合检索（记忆域） | ❌ 未实现 | RRF 在 `ingestion/retrieval.py`，memory 未接入 |
| 9 | 摘要压缩 | ❌ 未实现 | 无 summary/tier |
| 10 | 去重合并 | 🟡 部分 | 仅精确幂等（`service.py:196-215`），无语义去重/supersedes |
| 11 | 用户纠正 | 🟡 部分 | 只能归档+新建，无纠正指针/差异审计 |
| 12 | 归档删除 | 🟡 部分 | 归档幂等；无硬删/导出/擦除；`archived` 仍可列出 |
| 13 | 导出恢复 | ❌ 未实现 | 无接口/脚本 |
| 14 | 多用户隔离 | ✅ 已实现 | 全部查询带 `user_id`；他人资源 404（`service.py:168-178`） |
| 15 | 审计 | ❌ 未实现 | 无 `created_by/updated_by`、无 revision 表 |
| 16 | 跨模块读取 | ❌ 零消费方 | 见 ③ |
| 17 | 与 LLM 网关关系 | ❌ 无关系 | 记忆不进入 tutor prompt |

**与调研报告差异**：无。结论一致（✅3 / 🟡5 / ❌9）。

### 4.2 风险 R1–R15 复核

| # | 结论 | 复核 |
|---|---|---|
| R1 契约/实现签名与返回类型不一致 | **确认** | `contracts.py:41-49` 声明 `-> list[MemoryFactView]`；`service.py:245-253` 实际 `-> tuple[list[UserMemoryFact], int]`（多 `limit/offset`）。契约实现被挪到 `list_fact_views`（`service.py:293-309`），V2 按契约调用会拿到元组 → P0 必须修 |
| R2 证据只允许 `attempt_events`，主观偏好无法写入 | **确认** | `service.py:133-166` 仅查事件；无 `user_utterance` 通道 → 对应 DP-2 |
| R3 无时间有效性/取代/冲突 | **确认** | `models.py:91-120` |
| R4 幂等依赖 Python 全表比较、无唯一索引 | **确认** | `service.py:196-215` 先取全部候选行再比 `set()`；`models.py:82-89` 无 UniqueConstraint |
| R5 空数组可入库 | **部分确认（修正）** | **服务层已拦**（`service.py:141-147` → 422）；但 DDL 是 `JSONB NOT NULL default=list`，`[]` 满足 NOT NULL，任何绕过 service 的写入仍可落库。仓库文档亦承认「DDL 无 `cardinality>0`（靠服务层）」。⇒ 结论从「可入库」修正为「服务层唯一防线、DDL 无兜底」 |
| R6 不按 space 过滤 | **确认（设计取舍）** | `service.py:261-264` 只用 `user_id`；属 DP-1 待确认口径 |
| R7 无自动抽取/摘要/合并 | **确认** | 模块内无相关文件 |
| R8 零消费方 | **确认** | 见 ③ |
| R9 无向量/混合检索 | **确认** | 无 embedding 列 |
| R10 无审计/变更历史 | **确认** | 无 revision 表 |
| R11 无导出/擦除 | **确认** | 无相关路由 |
| R12 证据语义不相关也能过校验 | **确认** | 只校验存在+归属 |
| R13 前端无记忆页面 | **确认** | 目录清单 |
| R14 文档与代码不一致 | **确认** | 见 4.3 |
| R15 无模型版本/派生运行记录 | **确认** | 无 `*_run` 表、无模型字段 |

**修正记录**：R5 由「空数组可入库」修正为「服务层拦截、DDL 无兜底」；调研称 18 个测试，本轮实测亦为 18（文件头注释 16 属内部漂移，非功能缺陷）。

### 4.3 文档漂移（登记，不顺手改）

已逐字核对 6 处，其余引用调研报告 9.8 节行号（P1 阶段处理与本模块相关的部分）：

| # | 位置 | 文档说法 | 事实 |
|---|---|---|---|
| 1 | `README.md:107`、`:405` | head `005_wave2_modules`、61 表 | 迁移已到 `011_merge_calibration_tutor`（13 个文件） |
| 2 | `README.md:60` | 架构图列 memory「记忆断言 + 证据」 | 无时间有效性/冲突/检索，描述偏理想化 |
| 3 | `backend/app/modules/memory/README.md:1-31` | 全文是 `_template` 脚手架说明 | 模板残留，零记忆模块内容 |
| 4 | `docs/KNOWN_LIMITATIONS.md:73` | 16 模块 / 64 表 / head 006 | head 已到 011 |
| 5 | `docs/VERIFICATION.md:22-26` | 15 模块 / 61 表 / head 005 / 1171 passed | 已过期 |
| 6 | `docs/DEPLOY_PI.md:240-278` | `alembic heads`=005、回滚锚点 005→004 | 回滚锚点落后整条链 |
| 7 | `docs/DOMAIN_MAP.md:556` | `source_event_ids UUID[] NOT NULL` | 实际 JSONB 字符串数组 |
| 8 | `docs/KNOWN_LIMITATIONS.md:51` | 引用 `memory/service.py:145-159` | 实际 133-166（行号漂移，结论成立） |

> 全部 12 处见调研报告 9.8 节（L1792-1809）。本阶段只登记；与本模块改动相关的（1/3/5/6/7）在阶段 2 修正。

### 4.4 迁移链与数据库能力

- 13 个迁移，两条分支在 `011_merge_calibration_tutor` 合并（`down_revision` 为 tuple，`upgrade/downgrade` 均空实现）→ 结构与调研记录一致，head 唯一性见基线实测。
- `003_pgvector_embedding_vec`：仅 PG 生效，建 `halfvec(1024)` + HNSW；缺失扩展时 NOTICE 不阻断（`003:54-129`）。
- `005_wave2_modules`：建 `user_memory_facts`（`005:95-114` 的 NEW_TABLES 含该表）。
- `env.py`：URL 优先 `APP_DATABASE_URL` → `ALEMBIC_DATABASE_URL` → ini → SQLite；并过滤 PG 专属对象（`ix_pg_`、`embedding_vec`）避免 SQLite autogenerate 误报。
- **风险**：仍无任何在真实 PG 上跑过 pgvector 的证据；SQLite 下向量/部分唯一索引需等价兜底（I3 要在两端都有测试）。

### 4.5 任务机制 / LLM 网关 / 检索现状

| 项 | 现状 | 复用结论 |
|---|---|---|
| 异步任务 | 默认 `BackgroundTasks` + DB 轮询（`APP_ARQ_ENABLED=false`）；ARQ 为可选加速器，失败自动回退（`ingestion/arq_queue.py:63-102`） | 直接复用，不新增队列（红线 4） |
| LLM 出口 | `adapters/llm_gateway.py`（OpenAI 兼容）→ `tutor/llm_client.py` `SqlLLMClient` | 抽取器经该接口注入；禁止新 SDK |
| 检索 | `ingestion/retrieval.py` `HybridRetrievalService`：关键词+向量+元数据，`rrf_k` 默认 60，PG 走 `halfvec <=>`，非 PG 走 JSONB 余弦 + 候选上限 | 先抽取共用或明确差异，禁止第二套不一致实现 |
| 事件读取 | kernel 只有 `EvidenceEventStore.record/correct`（写侧，`kernel/contracts/evidence.py:145-163`），**没有读门面** | MR-1/DP-7 需新建只读门面（CP-001） |
| 事件载荷 | `attempt_events` 20+ 列（含 `hint_level_used`、`duration_ms`、`step_records`、`error_type`、`corrects_attempt_id`、`knowledge_point_ids`…）；现镜像只读 8 列 | CP-001 白名单的真实依据 |
| 对话源 | `tutor_sessions` / `tutor_turns`（`tutor/models.py:110-176`） | 用户主动陈述证据（DP-2）的锚点表 |

### 4.6 复用组件与许可（10.3 评估表，13 个本地克隆 + 2 个基础设施）

| 名称 | 许可 | 能否商用/自托管 | 形态/基础设施 | 结论 |
|---|---|---|---|---|
| cognee | Apache-2.0 | 是 | Python，多库后端 | 仅借鉴（冲突状态机） |
| graphiti | Apache-2.0 | 是 | 需图库/服务 | 仅借鉴（双时间字段） |
| hindsight | MIT | 是 | 旁路服务 | 仅借鉴（多通道，不引入服务） |
| langmem | MIT | 是 | Python 库 | 仅借鉴 |
| letta / letta-archive / letta-code | Apache-2.0 | 是 | 服务型（archive 已弃用） | 仅借鉴（块历史） |
| mem0 | Apache-2.0 | 是 | SDK + 托管 API | **只借接口命名**（红线：payload 即 schema 不得复用） |
| MemOS | Apache-2.0 | 是 | 库 + FastAPI 服务 | 仅借鉴（status/version/evolve） |
| memU | Apache-2.0 | 是 | Python 库 | 采用「抽取在宿主、核心原子提交」分工 |
| OpenViking | **AGPL-3.0** | 否（传染） | — | **禁用代码**；只读其 L0/L1/L2 预算设计思路 |
| supermemory | MIT | 是 | 服务 | 不用 |
| tencentdb | MIT | 是 | 库 | 借鉴 fail-closed 上下文强制 |
| pgvector（基础设施） | PostgreSQL License | 是 | PG 扩展 | 直接依赖（阶段 3A 真实验证） |
| PG 全文检索 + `zhparser`/`pg_jieba` | PostgreSQL License | 是 | PG 扩展 | 待验证可安装（阶段 3A） |

> 「性能与实测」「是否真实运行过」两列按任务书 10.3 要求必须在阶段 3A 用**自建最小实测**填写；本阶段一律为「未实测」，不得填作者自报指标。

## ④b 调研结论 → 工程方案映射（第 4 章落地）

| 调研结论 | 本模块落地 | 阶段 |
|---|---|---|
| 证据硬门槛是差异化能力，必须保留 | 保留并扩展为三源（`attempt_event`/`user_utterance`/`system_observation`），`ai_extraction` 不得单独支撑 `accepted` | 2–3B |
| 目标形态 B（PG 事实表 + pgvector + FTS + 可选图投影），C 先行 | 阶段 2 只做 B 的子集（事实表/状态机/审计/变更流）；pgvector 与 FTS 在 3A；图库不做 | 2–3A |
| 双时间（Graphiti） | `valid_from/valid_to/recorded_at`，默认只查当前；`as_of` 走历史 | 2 |
| 冲突状态机（Cognee `FactConflict`） | `memory_conflict` + `detected→conflicting→resolved/superseded`，用户裁决优先 | 2–3B |
| 生命周期（MemOS） | `status` + `version` + `supersedes_id` + `memory_revision` | 2 |
| 强制隔离（TencentDB fail-closed） | 仓储层强制注入 `user_id`，按 id 读取不存在即 404 | 2 |
| L0/L1/L2 预算组装（OpenViking，仅思路） | `budget_tokens` 组装，默认 1200/上限 4000（建议值，待 DP-11 确认） | 3A |
| RRF(k=60) | 复用 `ingestion/retrieval.py` 的融合思路，先抽共用再扩展记忆域 | 3A |
| Mem0 命名 / memU 分工 | 只借命名与「抽取在宿主」分工 | 3B |
| 必须避开的 C1–C10 | 设计评审逐条核对（payload 即 schema、推断混存、无模型版本、默认不过滤失效、LLM 必写、按 id 不校验归属、图库绑定、每 dataset 独立库、摘要唯一存储、AGPL 锁定） | 全程 |

## ⑤ 决策与假设（按默认执行，需用户确认）

| 编号 | 默认执行口径 | 状态 |
|---|---|---|
| DP-1 | 账号级读取，`space_id` 仅记录来源 | 按默认（现有代码已如此） |
| DP-2 | 允许 `user_utterance` 作独立证据，须 `message_id+session_id+utterance_hash`，先 `proposed` 后经用户确认 | 按默认 |
| DP-3 | 权威优先级 L0>L1>L2>L3>L4；用户可覆盖 L3/L4，L0 需 `override_reason` | 按默认 |
| DP-4 | 软删保留期按 30 天设计；**物理清理作业保持禁用（仅 dry-run）** | 按默认，红线 |
| DP-5 | 不允许云端 LLM/embedding；仅自建网关且必须可降级 | 按默认 |
| DP-7 | 事件读取门面建在记忆模块（只读透传），字段经 CP-001 | 按默认 |
| DP-11 | 性能/召回阈值实测后再定，不预填 | 按默认 |
| Q7 | 路线 B 为目标、C 先行，写入 ADR 待 `accepted` | 阶段 1 提交 ADR |

## ⑥ 子 Agent 分工登记（10.2）

| 子 Agent | 任务 | 写入范围（单所有者） | 本阶段产出 |
|---|---|---|---|
| 仓库与 DB 审计 | 阶段 0 审计、漂移核验 | 只读 | 已交付，本报告采纳并修正 1 处（R5） |
| 文档与调研资产审计 | 文档漂移、调研资产清点 | 只读 | 已交付，缺失项由主 Agent 复核确认 |
| 迁移与基础设施审计 | 迁移链、docker、任务机制 | 只读 | 已交付，关键行号已复核 |
| 调研报告提取 | 9/14/18 章要点 | 只读 | 已交付，由主 Agent 直读原文校正 |
| 许可评估 | 13 个克隆许可 | 只读 | 已交付，主 Agent 用 LICENSE 头复核全部 13 个 |
| 数据层（阶段 2 起） | 迁移、模型、仓储 | `memory/models.py`、`memory/repository.py`、迁移文件 | 未启动 |
| 检索与预算（阶段 3A） | retriever、索引、预算 | `memory/retriever/*` | 未启动 |
| 形成与治理（阶段 3B） | extractor、governance | `memory/extractor/*`、`memory/governance/*` | 未启动 |
| 测试与契约（阶段 2 起） | 单元/集成/契约/故障注入 | `tests/modules/memory/*`、`tests/contract/memory_cognitive/*` | 未启动 |
| 安全与性能（阶段 6） | STRIDE、压测、成本 | 只读 + 报告 | 未启动 |

**纪律**：子 Agent 不写共享资源（迁移链、`main.py`、配置、`docs/architecture/`、依赖锁）；共享资源由主 Agent 串行提交。

## ⑦ 与认知主 Agent 的协作状态

- `docs/architecture/memory-cognitive-contract.md` **尚不存在**（阶段 1 由记忆主 Agent 首次落盘，内容取自任务书附录 A，不改写含义）。
- 认知调研报告及其接口提案、待协调问题、决策日志**不在本仓库**，位于仓库外 `E:\个人ai学习与成长系统项目\github\专用认知模型\docs\`（2026-12-10 已定位），阶段 1 将据此核实 CP-001…CP-005 原文、D-001/D-002/D-003 决策与是否存在对方审核记录。
- 提案状态：CP-001（事件门面白名单，**记忆侧事实上也需要新建读门面**）、CP-002/003/005 待阶段 1 起草；CP-004（状态词表与遗留别名）由记忆侧提出。
- **诚信声明**：本报告不声称认知主 Agent 已确认任何接口；契约生效状态为 `proposed-baseline`。

## ⑧ 风险与遗留问题

1. **认知资料跨仓库**（中，已缓解）：认知调研报告与提案位于仓库外 `专用认知模型\docs\`，需在阶段 1 引用时记录路径与行号；契约签认仍需认知方真实审核记录，不得代签。
2. **零消费方**（高）：记忆改造后若无真实读取方，价值无法验证；阶段 5 需接入至少一个只读消费方（默认关闭开关）。
3. **pgvector 从未真测**（高）：HNSW 召回、中文分词、SQLite/PG 双路径差异均为待验证项，不得写成事实。
4. **文档系统性过期**（中）：head/表数/测试数多处漂移，阶段 2 只修与本模块相关的 5 处。
5. **并发幂等**（中高）：无唯一索引，多 worker 下可插重复行（R4，P0）。
6. **事件门面缺口**（中高）：kernel 只有写侧 `EvidenceEventStore`，MR-1 读门面需新建；`EventView` 白名单须先审计真实载荷（CP-001）。
7. **DP 口径未拍板**（中）：DP-1/2/3/4/5 均按默认执行，若用户另有口径将影响证据模型与删除闭包。

## ⑨ 下一阶段计划（阶段 1，需你确认后启动）

1. 起草 ADR（路线 B 目标 / C 先行），状态 `proposed`，逐条回应 O1–O8。
2. 落盘三份文档：`docs/architecture/memory-cognitive-contract.md`（附录 A 基线）、`module-interface-change-proposal.md`、`shared-resource-ledger.md`。
3. 起草 CP-001（事件门面与载荷白名单）、CP-004（状态词表与遗留别名）等提案，状态 `submitted`，不代签。
4. 数据模型与迁移设计文档（含 up/down、历史数据处理、SQLite/PG 等价约束方案）、API 兼容性清单。
5. 契约测试包骨架 + 内存假实现。
6. 阶段 1 报告 + 提交 ADR 等你 `accepted`。

**需要你确认的事项**：
- 是否接受本阶段 0 审计结论与 4 处修正（R5、测试数 18、认知调研报告缺失、迁移 head）。
- 是否授权按「阶段 0 → 阶段 1」继续；或书面授权连续执行到阶段 2（M-A1）。
- 认知调研报告缺失时，是否同意以任务书附录 A 为唯一契约基线继续推进。
