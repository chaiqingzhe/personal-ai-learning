# CP-005 契约测试包位置与文件归属

| 项 | 内容 |
|---|---|
| 编号 | CP-005 |
| 状态 | `submitted` |
| 提出方 | 记忆模块主 Agent（A.11 预登记为「双方」） |
| 对方角色 | 共同提案方：专用认知模型主 Agent（消费方测试与假实现归属方） |
| 创建日期 | 2026-12-10 |
| 版本级别 | PATCH（只固化目录、文件归属与只读夹具约定；不改字段语义） |
| 上位依据 | 契约 A.10（第 297–307 行）、A.12 共享资源 ⑥⑦（第 337、344 行）、A.11 预登记表第 333 行 |

---

## 1. 提出方

记忆模块主 Agent 起草，认知模块主 Agent 为共同提案方。A.11 预登记表把本项标为「双方」，因此文件归属必须按「谁写谁拥有」切分，而不是由一方包办。

---

## 2. 需求背景与使用场景

契约要求两个模块共同维护一套**可独立运行**的契约测试，并且每个模块都要提供**内存假实现**，使对方在自己的模块尚未完成时也能开发（A.10 第 307 行）。当前仓库**已跟踪代码中**没有任何契约测试目录（工作区存在未提交的同名目录，见下）：

- 已跟踪的测试分目录为 `backend/tests/{adapters,integration,kernel,modules,offline}`；`backend/tests/contract/` 在**工作区**已存在但**未被 git 跟踪**（截至 2026-12-10 12:07，见 §4.1 G-01）；
- `pytest` 配置为 `testpaths = ["tests"]`、`asyncio_mode = "auto"`、`pythonpath = ["."]`（`backend/pyproject.toml:45-50`），新增子目录会被自动收集，**无需改配置**（这对避免触碰共享资源 ⑦ 很关键）。

**真实场景**：

- 场景 A：认知侧要在记忆侧 MR-1 尚未实现时开发消费管线 → 用记忆侧提供的假实现（`FakeMemoryService`）驱动，验证 `absent/fallback` 处理。
- 场景 B：记忆侧重构 `MemoryFactView` 时，必须在合并前跑通契约测试，确保没有破坏认知的只读假设。
- 场景 C：双方并行修改同一批测试导致冲突 → 通过「按文件归属、不共写同一文件」避免。

---

## 3. 对应任务

| 任务/条目 | 关系 |
|---|---|
| A.10（第 297–307 行） | 目录建议、文件归属表、`contract_fixtures/` 只读、必须有假实现 |
| A.12 共享资源 ⑥⑦（第 337 行） | 「公共测试夹具与 conftest」「依赖锁文件」属共享资源，改动需登记 |
| A.11 第 305 行 | `contract_fixtures/` 修改必须走提案 |
| A.11 预登记表第 333 行 | 编号与主题来源 |
| CP-001 / CP-003 / CP-004 | 三个提案的测试要求均落在此目录 |

---

## 4. 当前契约缺口（引用真实代码位置）

| 编号 | 缺口 | 真实代码位置 | 说明 |
|---|---|---|---|
| G-01 | 契约测试目录**已存在于工作区但未提交**，命名与本提案草案不一致 | 目录 `backend/tests/contract/memory_cognitive/` 实际含 `conftest.py`、`test_provider_contract.py`、`test_provider_fake.py`（文件时间 2026-12-10 12:05–12:07；`git status` 显示该目录未跟踪） | 目录位置与 A.10 建议一致；但缺「按归属分文件」的命名约定、缺 README、且尚未提交 |
| G-02 | 假实现放在生产包内，不在测试目录 | `backend/app/modules/memory/cognitive_fakes.py`（未跟踪，2026-12-10 12:05） | 若保留在 `app/` 会被打包进生产代码，且违反「测试夹具不得成为生产依赖」的直觉；需明确归属 |
| G-03 | 无 `contract_fixtures/` 数据目录 | 检索 `backend/` 下 `contract_fixtures`：未找到（当前只有 Python 夹具 `conftest.py`） | 规范化/哈希测试向量仍无处存放 |
| G-04 | 记忆侧抽象契约与实际实现签名不一致 | 抽象：`backend/app/modules/memory/contracts.py:41-49`（`list_facts(...) -> list[MemoryFactView]`）；实现：`backend/app/modules/memory/service.py:245-253`（返回 `tuple[list[UserMemoryFact], int]`）与 `service.py:293-309`（`list_fact_views`） | 契约测试只要实例化假实现或断言接口形状就会失败；这说明「没有契约测试」已经导致契约漂移 |
| G-05 | `MemoryFactView` 缺 `status` | `backend/app/modules/memory/contracts.py:24-35` | CP-004 §12 已记录；契约测试需覆盖 |
| G-06 | 现有边界测试位置分散 | `backend/tests/kernel/test_boundaries.py`；记忆用例在 `backend/tests/modules/test_memory.py:262-315` | 新目录需与既有风格一致（pytest-asyncio auto，函数式测试；无 `__init__.py` 也可运行：仅 `backend/tests/adapters/__init__.py` 存在） |

---

## 5. 字段、接口与语义

### 5.1 目录结构（V1，目标）

> **现状校正**：截至 2026-12-10，工作区已存在 `backend/tests/contract/memory_cognitive/{conftest.py,test_provider_contract.py,test_provider_fake.py}` 与 `backend/app/modules/memory/{cognitive_contracts.py,cognitive_fakes.py}`（均未提交）。下表是**拟议目标结构**，与现状的差异（文件命名、假实现位置、`conftest` 是否共享、缺 README 与 `contract_fixtures/`）正是本提案待协调的内容，见 §13。

```text
backend/tests/contract/memory_cognitive/
├── README.md                              # 只写归属规则与运行方式（双方共同维护需走 A.11；V1 由记忆起草后冻结）
├── test_memory_mr0_capabilities.py        # 记忆
├── test_memory_mr1_event_reader.py        # 记忆
├── test_memory_mr2_mr3_assertion_read.py  # 记忆
├── test_memory_mr5_mr6_change_feed.py     # 记忆
├── test_memory_errors_and_boundaries.py   # 记忆
├── test_cognitive_event_read_consumer.py  # 认知
├── test_cognitive_capability_degrade.py   # 认知
├── test_cognitive_change_feed_consumer.py # 认知
├── fakes/
│   ├── fake_memory_service.py             # 记忆（实现 MR-0…MR-6 的内存版）
│   └── fake_cognitive_consumer.py         # 认知（消费侧夹具）
└── contract_fixtures/                     # 共同引用，只读
    ├── pp-v1_event_view_samples.json
    ├── assertion_view_samples.json
    ├── inference_record_samples.json
    ├── change_record_samples.json
    ├── status_mapping.json
    └── scope_hash_vectors.json
```

### 5.2 文件归属与写权

| 路径模式 | 所有者 | 对方能否改 |
|---|---|---|
| `test_memory_*.py` | 记忆主 Agent | 否（只读参考） |
| `test_cognitive_*.py` | 认知主 Agent | 否 |
| `fakes/fake_memory_service.py` | 记忆主 Agent | 否 |
| `fakes/fake_cognitive_consumer.py` | 认知主 Agent | 否 |
| `conftest.py`（**现状已存在**） | 双方共享夹具（A.12 资源 ⑥）；V1 由记忆侧维护，认知侧只读 | 改动须先登记（A.12 第 343 行） |
| `backend/app/modules/memory/cognitive_contracts.py`（现状已存在，生产包） | 记忆主 Agent（契约 Protocol 与 Pydantic 模型） | 否；认知只 import 只读 |
| `backend/app/modules/memory/cognitive_fakes.py`（现状已存在，生产包） | 记忆主 Agent（内存假实现） | 否 |
| `contract_fixtures/**` | 双方**共同引用、只读** | 修改必须走 A.11（A.10 第 305 行） |
| `README.md` | 记忆起草（V1）；此后改动按共享资源处理 | 需登记 |

**禁止**：两个 Agent 同时编辑同一个文件；一方在自己的测试文件里 `import` 对方的生产实现（只能 import 契约模块与对方提供的假实现）。理由：A.2 单向依赖（第 54 行）与「对方模块未完成也能测」（A.10 第 307 行）。

### 5.3 `contract_fixtures/` 只读约定

| 规则 | 内容 |
|---|---|
| 内容边界 | 只放**构造数据**：固定 UUID、固定 UTC 时间戳、枚举边界值；**禁止**真实用户数据、真实题干、真实答案、任何密钥 |
| 格式 | UTF-8 JSON，键排序，2 空格缩进；时间统一 `YYYY-MM-DDTHH:MM:SSZ` |
| 版本 | 文件名带投影/结构版本（如 `pp-v1_`）；结构变化 = 新文件，不原地改旧文件 |
| 修改流程 | 新增/删除/改语义 → 提案（A.11 第 305 行）；纯错别字 → PATCH 说明 |
| 哈希向量 | `scope_hash_vectors.json` 必须含「输入 JSON + 期望哈希」二元组，用于跨实现核对 A.3 第 90 行的规范化规则 |

### 5.4 运行方式

- 命令：在 `backend/` 下 `pytest tests/contract/memory_cognitive -q`。
- 不新增 pytest 配置、不注册自定义 marker（避免触碰共享资源 ⑦ `pyproject.toml` 与 ④ `settings`）。若未来确需 marker，须先在登记簿登记。
- 异步：沿用 `asyncio_mode = "auto"`（`backend/pyproject.toml:46`），无需 `@pytest.mark.asyncio`。
- 独立运行要求：任一方的测试文件在对方模块缺失时也应能跑（通过假实现与 fixtures），不得 `skipif` 掉「对方未实现」——那会让契约测试失去意义（A.10 第 307 行「禁止在测试中假装对方已确认契约」）。

### 5.5 假实现的最小要求

| 假实现 | 必须覆盖 | 不能做 |
|---|---|---|
| `FakeMemoryService`（记忆提供） | MR-0 能力声明（含 `capability_unsupported` 分支开关）；MR-1 游标分页 + `absent/fallback`；MR-2/3 断言与证据；MR-5/6 变更流与反查；账号隔离（他人数据视为不存在） | 不模拟真实 DB 事务；不实现超出 CP-001/003/004 的字段 |
| `FakeCognitiveConsumer`（认知提供） | 消费 MR-1/MR-5、幂等去重、`capability_unsupported` 降级、`absent` 删失分支 | 不依赖记忆生产实现 |

### 5.6 G-04 的前置修复

契约测试一旦落地，`backend/app/modules/memory/contracts.py:41-49` 与 `backend/app/modules/memory/service.py:245-253`/`293-309` 的不一致会立即失败。处理方式：

1. 由记忆侧先修复实现使其满足抽象方法（属实现缺陷修复，不改变跨模块语义 → 不需要另立提案）；
2. 若修复需要改变 `MemoryService` 抽象签名（跨模块可见），则在本提案批准后按 **MINOR** 记录到契约变更日志，并同步更新假实现。

---

## 6. 数据权威与来源

| 项 | 结论 |
|---|---|
| 测试数据权威 | `contract_fixtures/` 是唯一共享数据源；不得各自内联复制 |
| 生产数据 | 不进入契约测试；测试不得连真实数据库或真实 `attempt_events`（A.10 第 307 行要求内存假实现） |
| 断言基准 | 契约文件 `docs/architecture/memory-cognitive-contract.md` 是唯一期望值来源；测试期望不得超出契约 |
| 谁改期望 | 只能由提案驱动；测试不能成为「事实上的契约」而绕过 A.11 |

---

## 7. 隐私与权限

| 要求 | 落地 |
|---|---|
| 无真实个人数据 | fixtures 使用固定假 UUID；禁止导出生产数据 |
| 无密钥 | 不读取 `settings` 中的凭据；测试不加载 `.env` |
| 隔离测试 | 账号隔离与 `404` 语义必须被测试覆盖（`backend/app/modules/memory/service.py:168-178`） |
| 日志 | 测试失败信息不得打印完整 payload |

---

## 8. 删除、更正与版本影响

| 场景 | 行为 |
|---|---|
| 删除测试文件 | 需说明理由并在登记簿追加；不得静默删除对方的测试 |
| fixtures 结构演进 | 新文件名带版本；旧文件保留至少一个阶段 |
| 契约字段变更 | 先提案后改测试；禁止「改测试让实现通过」 |
| 版本影响 | 本提案 PATCH：不改任何字段语义；仅固定路径与归属 |

---

## 9. 兼容性影响

| 面 | 影响 |
|---|---|
| 生产代码 | 无 |
| pytest 配置 | 无（`testpaths = ["tests"]` 自动收集，`backend/pyproject.toml:49`） |
| 既有测试 | 无（新目录独立） |
| CI 时长 | 略增；契约测试应为纯内存，秒级 |
| 认知模块 | 新增测试文件与假实现；无生产依赖 |

---

## 10. 迁移与回滚

- **数据库迁移：无。** 不触碰 Alembic 链（当前 head `backend/alembic/versions/011_merge_calibration_tutor.py:23-27`）。
- **回滚**：删除 `backend/tests/contract/memory_cognitive/` 即可；无生产影响。
- **共享资源**：本提案本身新增目录，不算修改共享文件；但若后续要改 `backend/pyproject.toml`（marker / 覆盖率配置）或 `backend/tests/conftest.py`（`backend/tests/conftest.py` 为共享夹具 ⑥），必须先登记（A.12 第 343 行）。

---

## 11. 测试要求

本提案自身也需要验证：

| 验证点 | 方式 |
|---|---|
| 目录可被收集 | `pytest tests/contract/memory_cognitive --collect-only -q` 成功 |
| 假实现可独立运行 | 在只有 fixtures 的情况下，认知测试全绿 |
| 无真实依赖 | 测试内不得出现数据库 session、网络调用 |
| 夹具只读约束 | 测试对 fixtures 只做 `read`，不得写回 |
| 归属可检查 | 文件前缀唯一（`test_memory_*` / `test_cognitive_*`） |

---

## 12. 对对方模块的影响

**对认知模块**：新增 `test_cognitive_*.py` 与 `fakes/fake_cognitive_consumer.py`；需要遵守 fixtures 只读；无生产代码改动。

**对记忆模块**：新增 `test_memory_*.py` 与 `fakes/fake_memory_service.py`；需先修复 G-04 的签名不一致，并补 `MemoryFactView.status`（CP-004）才能让契约测试全绿。

**对双方**：README 与 fixtures 的修改要走 A.11，这会增加流程成本，但能避免「测试悄悄变成契约」。

---

## 13. 待协调问题

| # | 问题 | 记忆侧立场 | 认知侧立场 | 谁拍板 |
|---|---|---|---|---|
| Q1 | 目录是否严格用 `backend/tests/contract/memory_cognitive/` | 赞成（A.10 建议值，与现有 `testpaths` 兼容） | 未表态 | 双方 |
| Q2 | `conftest.py` 是否作为双方共享夹具 | 工作区已存在该文件（`backend/tests/contract/memory_cognitive/conftest.py`），建议 V1 由记忆侧独占维护、认知侧只读，避免同文件并发写；长期仍建议用 fixtures 数据文件替代共享 Python 夹具 | 未表态 | 双方 |
| Q2b | 假实现是否移出生产包 | 建议移入 `backend/tests/contract/memory_cognitive/fakes/`，避免进入生产打包；若保留在 `app/`，须在模块文档标注「仅测试使用」并禁止生产 import | 未表态 | 双方 |
| Q3 | `README.md` 归属 | 记忆起草、双方只读；改动走提案 | 未表态 | 双方 |
| Q4 | 是否需要 `contract` marker | 不需要（避免改 `pyproject.toml`） | 未表态 | 双方 |
| Q5 | G-04 修复是否需要在契约变更日志留痕 | 若改抽象签名则留痕（MINOR）；否则只在阶段报告记录 | 未表态 | 双方 |
| Q6 | fixtures 是否允许包含「故意非法」样例 | 建议允许（用于错误语义测试），但须标注 `expected_error` | 未表态 | 双方 |

---

## 14. 审核记录

| 审核方 | Agent 标识 | 审阅版本/提交号 | 日期 | 结论 | 条件 |
|---|---|---|---|---|---|
| 记忆主 Agent（提出方） | — | — | — | — | 待认知主 Agent 审核 |
| 认知主 Agent（共同提案方） | — | — | — | — | 共同提案≠确认；受理结论尚未产生 |

**当前无任何真实审核记录。** 本提案为 `submitted`；契约仍为 `proposed-baseline`（`docs/architecture/memory-cognitive-contract.md:8-13`）。
