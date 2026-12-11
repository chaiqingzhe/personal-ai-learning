# 共享资源登记簿

> 依据：`docs/architecture/memory-cognitive-contract.md` 附录 A.12（第 335–345 行）
> 性质：**只追加**（append-only）协调记录，不是契约、不是审批记录。
> 本文件由记忆模块文档子代理创建，内容待记忆主 Agent 复核后统一提交（A.12 第 345 行：子 Agent 不得直接修改共享资源）。

---

## 1. 使用规则

1. **操作共享资源前先查本表**；确认无人持有冲突登记后再追加自己的一行（A.12 第 343 行）。
2. **只追加，不改不删**。任何更正都以「新行 + 引用被更正行号」表达；历史行永久保留。
3. **每个主 Agent 只写自己的行**；不得替他方登记，不得替他方填写状态或复核结论。
4. 状态取值以 A.12 第 343 行为准：`claimed` / `in_progress` / `merged` / `abandoned`。
   - 本表第 2 行使用 `planned`（任务指示用语），其语义等价于 `claimed`（已声明意图、尚未开工）；若后续严格统一，以追加新行方式改为 `claimed`，不原地改旧行。
5. 共享资源清单（A.12 第 337 行）：① 契约文件；② Alembic 迁移链；③ 模块注册/路由装配入口；④ `settings`/配置；⑤ `docs/architecture/` 下共享文档；⑥ 公共测试夹具与 `conftest`；⑦ 依赖锁文件。
6. 子 Agent 的产出由所属模块主 Agent 复核后统一提交；复核结论写在「复核」列，不得预填「已复核」。

---

## 2. 登记表

| 序号 | 登记时间 | 模块 | 资源 | 操作意图 | 涉及文件 | 状态 | 执行者 / 复核 | 依据与备注 |
|---|---|---|---|---|---|---|---|---|
| 1 | 2026-12-10 | memory | ① 契约文件 | 首次落盘（A.12 规定的单写者：记忆主 Agent） | `docs/architecture/memory-cognitive-contract.md` | `merged` | 记忆文档子代理 / 待记忆主 Agent 复核 | 内容取自任务书附录 A，未改写含义；文件头部版本 `v0.2-baseline`；签认记录中认知侧仍为「（待确认）」，整体状态仍为 `proposed-baseline`（该文件第 8–13 行） |
| 2 | 2026-12-10 | memory | ② Alembic 迁移链 | 计划在阶段 2 追加 `012+` 迁移（当前无任何新迁移文件落盘） | `backend/alembic/versions/`（未创建新文件） | `planned` | 记忆文档子代理 / 待记忆主 Agent 复核 | 用途见 CP-003 V1（`memory_change_log`，`docs/architecture/interface-proposals/CP-003-source-change-propagation.md` §5.3）。当前唯一 head 为 `011_merge_calibration_tutor`（`backend/alembic/versions/011_merge_calibration_tutor.py:23-27`）。合入前必须核对 `alembic heads`，只允许一个 head，且必须有可执行 `downgrade`（A.12 第 342 行）。`planned` 非 A.12 枚举，等价 `claimed` |
| 3 | 2026-12-10 | memory | ⑤ `docs/architecture/` 下共享文档 | 新增 7 份文档（流程文档 1 份、提案 5 份、本登记簿 1 份），不修改既有契约正文 | `docs/architecture/module-interface-change-proposal.md`；`docs/architecture/interface-proposals/CP-001…CP-005`；`docs/architecture/shared-resource-ledger.md` | `in_progress` | 记忆文档子代理 / 待记忆主 Agent 复核 | 全部为新增文件；`docs/architecture/memory-cognitive-contract.md` 未被修改。提案状态均为 `submitted`，审核记录只写「待……审核」，无任何真实审核结论 |
| 4 | 2026-12-10 | memory | ⑥ 公共测试夹具与 `conftest` | 新增契约测试包（工作区已存在未提交文件，由记忆侧另一子代理产出） | `backend/tests/contract/memory_cognitive/conftest.py`、`test_provider_contract.py`、`test_provider_fake.py`；`backend/app/modules/memory/cognitive_contracts.py`；`backend/app/modules/memory/cognitive_fakes.py` | `in_progress` | 记忆侧另一子代理（**非**本文档子代理）/ 待记忆主 Agent 复核 | 文件时间 2026-12-10 12:05–12:07，`git status` 显示均未跟踪。与 CP-005 的目标结构存在差异（文件命名、假实现位于生产包、缺 `README.md` 与 `contract_fixtures/`），待协调项见 `docs/architecture/interface-proposals/CP-005-contract-test-kit-location.md` §13 Q2/Q2b。本行只登记事实，不代表审核结论 |

---

## 3. 追加行模板

```markdown
| <序号> | <YYYY-MM-DD> | <memory|cognitive> | <①…⑦ 资源名> | <操作意图> | <涉及文件> | <claimed|in_progress|merged|abandoned> | <执行者> / <复核状态> | <依据 + 备注> |
```

追加时须：

1. 序号顺延，不复用；
2. 「涉及文件」写相对仓库根的路径；
3. 状态变化（如 `in_progress → merged`）以**新行**表达，引用旧行序号，不修改旧行；
4. 涉及迁移时写明目标 revision 与合入顺序（后合入者负责 rebase / 新增 merge 迁移）。

---

## 4. 当前未登记的已知共享资源改动

以下为本次操作**没有触碰**、但后续可能需要的项，提前列出以减少误登记：

| 资源 | 状态 | 说明 |
|---|---|---|
| ③ 模块注册/路由装配入口（`backend/app/main.py` / `create_app()`） | 未登记 | 本批文档不涉及 |
| ④ `settings`/配置 | 未登记 | 本批文档不涉及 |
| ⑥ 公共测试夹具与 `conftest`（`backend/tests/contract/memory_cognitive/conftest.py`） | 已登记（第 4 行） | 工作区已存在未提交文件；CP-005 建议由记忆侧独占维护 |
| ⑦ 依赖锁文件（`backend/pyproject.toml`） | 未登记 | CP-005 明确不新增 pytest marker，避免改此文件 |

---

## 5. 主 Agent 复核追加行（2026-12-10）

| 序号 | 登记时间 | 模块 | 资源 | 操作意图 | 涉及文件 | 状态 | 执行者 / 复核 | 依据与备注 |
|---|---|---|---|---|---|---|---|---|
| 5 | 2026-12-10 | memory | ① 契约文件 | 复核第 1 行：通过 | 同第 1 行 | `merged` | 记忆主 Agent / **已复核** | 正文自任务书附录 A 第 553 行起逐字复制，共 368 行，未改写字段/枚举；签认表认知侧仍为「（待确认）」，未代签；整体状态 `proposed-baseline` |
| 6 | 2026-12-10 | memory | ② Alembic 迁移链 | 复核第 2 行：维持「已声明未开工」，状态统一为 `claimed` | `backend/alembic/versions/`（仍无新文件） | `claimed` | 记忆主 Agent / **已复核** | 复核 `uv run alembic heads` = `011_merge_calibration_tutor`（唯一）；阶段 2 落 012 前需再次核对 head |
| 7 | 2026-12-10 | memory | ⑤ `docs/architecture/` 下共享文档 | 复核第 3 行：通过 | 同第 3 行 + `ADR-001-memory-architecture-route.md` | `merged` | 记忆主 Agent / **已复核** | 8 份文档均已复核；CP 状态全为 `submitted`、审核记录仅为「待认知主 Agent 审核」；ADR 状态 `proposed`，等待负责人拍板 |
| 8 | 2026-12-10 | memory | ⑥ 公共测试夹具与 `conftest` | 复核第 4 行：通过 | 同第 4 行 | `merged` | 记忆主 Agent / **已复核** | 复跑 `uv run pytest tests/contract/memory_cognitive -q` → 40 passed；`check_boundaries` → 0 violations（268 files）；枚举与 A.4 逐字一致；文件均未跟踪、未提交 |
| 9 | 2026-12-10 | memory | ③ 模块注册/路由装配入口 | 声明：阶段 2 将新增只读门面路由的注册（最小加法） | `backend/app/main.py`（未修改）与 `memory/module.py` | `claimed` | 记忆主 Agent / — | 依据 A.12：只做最小、可回退的加法，不重排他人内容；实现前再追加登记 |
| 10 | 2026-12-10 | memory | ⑦ 依赖锁文件（`backend/pyproject.toml` / `uv.lock`） | 计划在阶段 3B 增加 `rapidfuzz>=3.14,<4.0`（MIT，0 传递依赖，5.6MB），并同步登记 `docs/licenses/inventory.json` | `backend/pyproject.toml`（未修改）、`uv.lock`（未修改） | `claimed` | 记忆主 Agent / — | 依据 `docs/memory/reuse-evaluation.md` 第 9 节裁决 D1；阶段 3B 实施前再追加登记，届时须跑 `license_check` 与 `check_boundaries` |
| 11 | 2026-12-10 | memory | ② Alembic 迁移链 | 012 已落盘并验证（up→down→up，SQLite） | `backend/alembic/versions/012_memory_assertion_core.py` | `merged` | 记忆数据层子代理 / **主 Agent 已复核** | 复核：`alembic heads` = `012_memory_assertion_core`（唯一）；`pytest tests/modules/test_memory.py tests/modules/test_memory_schema.py -q` → 28 passed；边界 0 违规。PG 未实测（本机无 docker） |
| 12 | 2026-12-10 | memory | ② Alembic 迁移链 | 计划新增 013（`user_memory_facts` 加 `content_hash`/`evidence_hash` + 部分唯一索引，修 R4；带 backfill 与 downgrade） | `backend/alembic/versions/013_*.py`（未创建） | `claimed` | 记忆主 Agent / — | 依据任务书 8.6 精确去重与 R4；先核对 head 再落盘 |
| 13 | 2026-12-10 | memory | ② Alembic 迁移链 | 013 已落盘并验证（SQLite up→down→up） | `backend/alembic/versions/013_legacy_fact_dedupe.py` | `merged` | 记忆服务层子代理 / **主 Agent 已复核** | 复核：heads=013（唯一）；38 passed；边界 0 违规；PG 分支未实测 |
| 14 | 2026-12-10 | memory | ③ 模块注册入口 | 阶段 2 第二批将注册门面服务与 ops 只读路由（最小加法） | `app/modules/memory/module.py`（未修改，待主 Agent 执行） | `claimed` | 记忆主 Agent / — | 子代理不得改共享注册入口，由主 Agent 复核后追加 |
| 15 | 2026-12-10 | memory | ③ 模块注册入口 | 已注册 `ContractCapabilities`/`MemoryReadService`/`SourceChangeFeed`/`EvidenceEventReader` 与三条 ops 只读路由 | `app/modules/memory/module.py` | `merged` | 记忆主 Agent / **已复核** | 最小加法，未重排他人内容；全量 `1553 passed / 13 skipped`，边界 0 违规 |
| 16 | 2026-12-10 | memory | ⑦ 依赖锁文件（`backend/pyproject.toml` / `uv.lock`） | 提前落地第 10 行：新增 `rapidfuzz`（3.14.7，MIT，0 传递依赖），并登记 `docs/licenses/inventory.json` | `backend/pyproject.toml`、`uv.lock`、`docs/licenses/inventory.json`、`docs/licenses/inventory.md` | `merged` | 记忆主 Agent / **已复核** | 负责人拍板「现在引入」；`license_check` PASS、`--render-md` 已重渲染、边界 0 违规 |
| 17 | 2026-12-10 | memory | ② Alembic 迁移链 | 013 补离线 `--sql` 守卫（`MockConnection` 无结果集），与 009 同约定 | `backend/alembic/versions/013_legacy_fact_dedupe.py` | `merged` | 记忆主 Agent / **已复核** | 离线渲染测试由红转绿；**PG 走 `--sql` 部署必须在升级后另跑在线回填**，已写入迁移 docstring 与阶段 2 验收报告 |
| 18 | 2026-12-10 | memory | ② Alembic 迁移链 | 013 增加「重复 active 行」可读预检（同 009 手法），避免唯一索引以晦涩 IntegrityError 失败 | 同上 | `merged` | 记忆主 Agent / **已复核** | PG 实测：重复数据升级抛 `RuntimeError` 并回滚，清理后重试通过；012/013 在 PG 17 + pgvector 0.8.0 上 up/down/up 全通过 |
