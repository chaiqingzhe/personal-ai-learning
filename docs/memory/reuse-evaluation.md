# 复用评估（任务书 10.3 落地）

> 只读评估，未改仓库文件/依赖。实测环境 `%TEMP%\mem-reuse-poc\venv312`（CPython 3.12.10，独立 venv，2026-12-10）。
> 下文「实测」全部为本轮真跑；未测项标「未测」，不引用作者 benchmark。

## 0 一页结论

| 分类 | 项目 | 说明 |
|---|---|---|
| 建议直接依赖 | **rapidfuzz 3.14.7 (MIT)** | 唯一建议新增 |
| 条件采纳（默认不装） | jieba 0.42.1 (MIT) | 取决于决策 D2 |
| 明确不装 | rank-bm25 / bm25s | 与 PG `pg_trgm` 重复，且拉 numpy |
| 仅借鉴 | memU、mem0、hindsight、graphiti、cognee、MemOS、tencentdb | 见 §3 |
| 禁用 | **OpenViking (AGPL-3.0)** | 禁止复制/引用代码 |

## 1 现有依赖盘点（`backend/pyproject.toml` + 实际 venv）

| 包 | 约束 | venv 实际 |
|---|---|---|
| sqlalchemy[asyncio] | `>=2.0.30,<2.1` | 2.0.58 |
| alembic | `>=1.13,<2.0` | 1.20.1 |
| pydantic | `>=2.7,<3.0` | 2.14.4 |
| **pgvector（Python 包）** | **未声明** | **未安装**（`import pgvector` → ModuleNotFoundError） |

- `uv.lock` 无 `pgvector` 条目、全仓 0 处 `import pgvector`；`retrieval.py:16/367` 的 `<=>` 是原生 SQL 文本 → **现状不需要该包**，只有将来要在 ORM 里绑 `Vector` 类型才加。
- `numpy` 当前**未安装**（重要：任何 bm25 方案都会把它拉进来）。

## 2 实测

| 包 | 版本 | 许可 | 安装体积 | 导入 | 需编译 | 3.12 | 实测数据 | 真跑过 |
|---|---|---|---|---|---|---|---|---|
| jieba | 0.42.1 | MIT | **37.67 MB** | 0.13 s（热）/0.67 s（冷） | 否（纯 Python） | 可用，报 3 条 SyntaxWarning | 词典加载：首建 0.99 s、**缓存命中仍 1.32 s/进程**；稳态 0.11 ms/句；244 字首切 0.99 s | 是 |
| rapidfuzz | 3.14.7 | MIT | **5.62 MB** | 0.30 s | 是（`.pyd`/`.so`） | 有 cp312 wheel，含 aarch64（实测可直接装，1.3 MiB） | 1 万对 token_set **43.7 ms**、ratio 18.7 ms、WRatio 29 ms；1 vs 1 万 extract 31.7 ms | 是 |
| bm25s | 0.3.17 | MIT | 0.40 MB + numpy 19.66 MB | **2.84 s** | 否 | 可 | 仅测体积/导入（未用于排序） | 是（仅导入） |
| rank-bm25 | 0.2.2 | Apache-2.0 | 单文件 9.2 KB + numpy | 0.24 s | 否 | 可 | 同上 | 是（仅导入） |
| numpy | 2.5.5 | BSD-3 | 19.66 MB | — | 是 | 可 | 传递依赖 | 是 |

关键实证：

- jieba 体积大头是词典（`word_emb` 10.2 MB、`idf.txt` 5.9 MB、`dict.txt` 4.8 MB），仅 `jieba.analyse` 用得到 `word_emb`。
- jieba 切词在数学语料上不准：`求/极限/时先/判断`（"时先" 粘连）、`隐/函数/求导`（应为一个词）。
- **rapidfuzz 只做字面比较**：同义改写「可导一定连续但不一定可微，导数与微分定义」vs「导数与微分的定义：可导必连续…」仅 **42.9 分**。→ 只能当「字面近重复」，不能当语义近重复。

## 3 代码级复用（逐项目结论）

| 项目 | 版本 / 许可 | 结论 | 证据 |
|---|---|---|---|
| memU | 3.0.0-beta.0 / Apache-2.0 | **不 vendor、不依赖** | 原子提交 `database/transaction.py`（76 行）绑 `sqlmodel.Session` + `DatabaseState`；`app/memorize/materialize.py`（67 行）只服务文件工作区；运行时依赖含 `openai`+`httpx`+`numpy`（openai 只许进 `app/adapters/`）。可取的是分工口径：其 `AGENTS.md` 写明「embedding-only，service 内无 LLM 调用」= 我们要的「抽取在宿主、核心只提交」。 |
| mem0 | 2.2.1 / Apache-2.0 | **只借命名** | `memory/main.py:2072-2074`（及异步分支 `:3792-3794`）把调用方 `metadata` 合并进 payload；`:1032` 起自由键写入 payload；`:1487` 把任意 filter key 当 metadata 条件 → **正是「payload 即 schema」**。变更由 LLM 产出 `ADD/UPDATE/DELETE/NONE`（`configs/prompts.py:176-185`）→ 另命中红线「LLM 必写」。 |
| hindsight | 1.3.1 / MIT | **可搬但不搬** | `engine/search/fusion.py`（163 行）纯 Python、仅依赖本地 `types.py`；但 `retrieval.py:717-764` 已有加权 RRF（k=60），复制=制造第二套实现。 |
| graphiti | 1.0.0rc1 / Apache-2.0 | **仅借鉴** | `neo4j>=5.26` 在 core `dependencies`（非 optional）→ 必须图库。 |
| cognee | 1.6.12 / Apache-2.0 | **仅借鉴** | core 依赖 lancedb + kuzu + fastapi。 |
| MemOS | 2.0.36 / Apache-2.0 | **仅借鉴** | core 依赖 neo4j + redis + torch。 |
| tencentdb | MIT（LICENSE 明文） | **仅借鉴** | 915 个 `.ts` / 22 个 `.py`；`IsolationContext` 在 `MemoryCore/src/core/store/isolation.ts`（TS），Python SDK 是 HTTP 客户端（需 TCVDB 服务）。且 `assertIsolation` 缺字段时**填 placeholder**（L93-101），与「fail-closed」口径不符；我们的 `_scope_query` + `_load_owned`(404) 已更严。 |
| OpenViking | **AGPL-3.0** | **禁用代码** | 2369 `.py` + 325 `.rs`；L0/L1/L2 是服务端 API（`/api/v1/content/abstract｜overview｜read`）。**只记录「分层摘要 + token 预算」思路，禁止复制、摘抄、import 其代码与注释。** |

## 4 bm25 是否需要：不需要

V1 关键词路径是 ILIKE + `pg_trgm` GIN（`migrations/sql/006_indexes.sql:32-45`），PG FTS 全仓 0 处 `tsvector`。在 Python 侧再算一遍 BM25 属于重复建设，还要背 numpy 19.66 MB 与 2.84 s 导入。仅当「pg_trgm 装不上且 ILIKE 召回确实不够」时重议。

## 5 建议直接依赖（仅 1 个）

| 项 | rapidfuzz |
|---|---|
| 省掉什么 | 新写「字面近重复」判定（规范化 → 切分 → 相似度 → 阈值）约 80–120 行；stdlib `difflib` 更慢（未测，不作结论） |
| 风险 | ①只解决字面级（中文改写实测 42.9 分），阈值 80 只能挡「重复提交/错别字」；②语义近重复仍要 embedding，两者不可混用；③需显式处理 None/空串 |
| 版本锁定 | `rapidfuzz>=3.14,<4.0`（锁 3.14.7）；须在 `docs/licenses/inventory.json` 登记，否则 `license_check` 退出码 1 |

## 6 最小集成方案

| 项 | 方案 |
|---|---|
| 依赖组 | `[project] dependencies`（请求路径要用；不是 dev / optional） |
| import 位置 | 新建 `backend/app/adapters/text_similarity.py` 薄封装，模块内不直接 import rapidfuzz；调用方为 `app/modules/memory/service.py::create_fact` 的重复判定支路（当前 `service.py:196-215` 仅 `content ==` 精确匹配） |
| 替代行数 | 现有 0 行；避免新增 ~100 行 |
| 测试 | `tests/adapters/test_text_similarity.py`：None/空串、相同=100、中文改写 <80 不误判、1 万对 <200 ms 冒烟；并跑 `check_boundaries` 确认不在 vendor/local_ai 名单 |

jieba 若采纳：同放 `app/adapters/text_tokenizer.py`，惰性单例（禁止 import 期初始化），测试分词快照 + 首次加载耗时上限。

## 7 与任务书红线逐条对照

| 红线 | 结论 |
|---|---|
| 不新增基础设施（图库/服务/队列） | 成立：rapidfuzz 是纯库，0 依赖、0 进程 |
| 不得 AGPL / ELv2 / 闭源 | 成立：仅 MIT；OpenViking 只读思路，0 复制 |
| 不得 payload 即 schema | 成立：不加自由键列，rapidfuzz 只吃 `content` 字符串 |
| 复制代码须留 NOTICE | 不触发：不复制任何代码 |
| 不新增重依赖 | 成立：无 numpy、无 torch |

## 8 三条必须拍板

1. **D1 只加 rapidfuzz 一个依赖？**（推荐：是。其余 7 个项目全部「仅借鉴/禁用」，一行不抄。）
2. **D2 中文切词走哪条路**：jieba（+37.67 MB、每进程 +1.3 s）／PG `zhparser` 扩展（需 apt 装扩展，未验证 Pi 可用）／都不做（继续 ILIKE + trigram）。推荐「都不做，3A 用真实语料量召回再议」——这条决定 `_keyword_route` 是否重写。
3. **D3 去重口径定字面级还是语义级**？推荐字面级（阈值 80）：语义级要给每次写入加一次 embed 调用成本，且与「LLM 必写」红线擦边。

**推荐组合**：现有依赖 + rapidfuzz = +1 个包、+5.6 MB、0 传递依赖、0 新服务、0 行复制代码。

---

## 9 主 Agent 裁决（2026-12-10）

| 编号 | 决策 | 理由 |
|---|---|---|
| D1 | **采纳 rapidfuzz，但推迟到阶段 3B 引入**（去重功能落地时再加 `pyproject.toml` 依赖与 license inventory 登记）；现在不改依赖 | 阶段 2 的 R4 修复只需精确哈希 + 唯一索引，不需要模糊匹配；避免为未用能力改共享依赖文件 |
| D2 | **不做中文分词**（不引 jieba）：3A 先实测召回，再决定 `zhparser`/`pg_trgm` | 36MB 词典 + 每进程 1.32s 启动，且数学语料切词质量已实测不佳 |
| D3 | **去重口径 = 字面级（阈值 80），且只产出“候选合并建议”**，不自动合并 | 任务书 8.6 要求合并需治理规则或用户确认；语义级要每次写入调 embedding，与 DP-5 及成本约束冲突 |
| D4 | memU / mem0 / hindsight / graphiti / cognee / MemOS / tencentdb 全部「仅借鉴」或「禁用」，**0 行复制**；OpenViking（AGPL）禁用 | 代码耦合（sqlmodel/openai、payload-as-schema、图库依赖）或 fail-open 与自称不符，复用成本高于重写 |
