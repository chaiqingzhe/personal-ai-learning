# 记忆模块 · 阶段 3A 报告（检索层：FTS + 向量召回 + RRF + 预算）

| 项 | 内容 |
|---|---|
| 阶段 | 3A（检索层，已完成） |
| 日期 | 2026-12-10 |
| 授权 | ADR-001 `accepted`；项目负责人批准按「子代理实现、主 Agent 验收」推进 |
| 契约状态 | `proposed-baseline`，认知方**尚未签认**，本报告不代签 |
| 迁移基线 | head `014_memory_retrieval_indexes`（SQLite 78 张表不变；014 为 PG-only） |
| 复用裁决 | 不引入新依赖；RRF/预算为本地小实现，未复制 AGPL 代码（OpenViking 仅思路） |

## ① 交付清单

| 交付 | 位置 | 状态 |
|---|---|---|
| 检索器：关键词 + PG FTS + 向量三路召回 | `backend/app/modules/memory/retriever/retriever.py` | 已验证 |
| RRF 融合（k=60，确定性平分） | `backend/app/modules/memory/retriever/fusion.py` | 已验证 |
| token 预算（默认 1200 / 上限 4000，整条截断） | `backend/app/modules/memory/retriever/budget.py` | 已验证 |
| 014 迁移：`embedding_vec halfvec(1024)` + HNSW + pg_trgm/tsvector GIN | `backend/alembic/versions/014_memory_retrieval_indexes.py` | SQLite no-op；PG up/down/up 已验证 |
| autogenerate 过滤登记 | `backend/alembic/env.py` 的 `PG_ONLY_COLUMNS` | 已验证 |
| SQLite 单测（RRF/预算/账号隔离/时点/融合） | `backend/tests/modules/test_memory_retriever.py` | 24 passed |
| PG 集成测试（真 halfvec/HNSW/FTS） | `backend/tests/modules/test_memory_retriever_pg.py` | 3 passed（PG 实跑） |

## ② 关键语义与裁决

| 事项 | 口径 |
|---|---|
| 权限过滤 | 只按 `ctx.user_id`；`space_id` 不参与（DP-1） |
| 默认过滤 | `status='accepted' AND valid_to IS NULL AND deleted_at IS NULL`；`valid_at` 非空时改用时间区间 |
| 关键词路 | `content` / `subject_key` 的 `icontains`，SQLite 与 PG 都跑；PG 用 `lower(col)` trigram GIN 加速 |
| FTS 路 | 仅 PG 且查询含 ASCII 字母/数字时执行；表达式与 014 索引逐字一致 |
| CJK 限制（D2） | `simple` 分词器不切中文，纯 CJK 查询跳过 FTS（`cjk_query_without_tokenizer`），靠关键词路召回；不引入 jieba/zhparser |
| 向量路 | 显式 `query_vector` → `query_embedder` → 跳过；PG 走 `embedding_vec <=> halfvec`，异常/缺向量回退 JSONB + Python 余弦；JSONB 扫描上限 5000 并显式标 `truncated` |
| 融合与预算 | 三路排名交 RRF(k=60，等权)，取 `top_k`（≤100）后按 token 预算整条装入/丢弃，不截断单条文本 |
| 只读 | 全部 SQL 为 SELECT；不写变更流、不写指标表 |

## ③ 验证证据（主 Agent 复跑 + 独立子代理复核）

```
# SQLite 记忆相关测试（含 3 条 PG 用例按 PG_TEST_URL 未设置跳过）
uv run pytest tests/modules/test_memory*.py tests/contract/memory_cognitive -q
→ 125 passed, 3 skipped

# 真 PG（树莓派 4B / Debian 13 / PG 17.11 / pgvector 0.8.0 / pg_trgm 1.6）
APP_DATABASE_URL=... uv run alembic upgrade head
→ 013 → 014 通过；downgrade 013 → upgrade head 通过
uv run alembic current
→ 014_memory_retrieval_indexes (head)
PG_TEST_URL=... uv run pytest tests/modules/test_memory_retriever.py tests/modules/test_memory_retriever_pg.py -q
→ 27 passed（engine=pgvector 与 FTS 路由真实命中）

uv run python -m scripts.check_boundaries
→ OK: 0 boundary violations (279 files checked)
```

独立子代理复核：4 个 `ix_pg_memory_assertion_*` 索引与 `embedding_vec halfvec(1024)`
在 PG 中真实存在且 `indisvalid/indisready=true`；测试后 `pg-%` 前缀数据 0 残留；
检索器仅 import `app.kernel.*` 与 `memory.models`，无跨模块内部依赖。

## ④ 本轮修掉的问题

| 问题 | 根因 | 修复 |
|---|---|---|
| `test_memory_schema` 的迁移对称性用例失败 | 用例按「head 后固定降 2 次」硬编码，新增 014 后步数漂移 | 改为按 revision 名降级：`013` → `011`，由 012 的 downgrade 真正删表 |
| PG 向量用例误判「最佳命中必须总排第一」 | RRF 同时融合了关键词路的近因排序 | 用例改用不命中关键词/FTS 的查询，只让向量路贡献排名，专测 pgvector 余弦序 |

## ⑤ 未完成与风险

1. **契约未签认**：检索层是记忆侧内部能力，未新增跨模块契约；MR-0 的能力自述不含检索，保持原状。
2. **未接运行时消费方**：`MemoryRetriever` 需要调用方注入 `query_embedder` 或 `query_vector`；
   尚未接入自建网关/HTTP 路由与真实数据（阶段 5）。
3. **CJK FTS 缺口**：中文只能靠 trigram/LIKE 召回；是否引入 `zhparser`/`pg_jieba`
   需用真实语料实测召回后再定（D2）。
4. **ANN 未压测**：HNSW 参数沿用项目口径（m=16, ef_construction=128），大数据量性能未测；
   JSONB 兜底路径存在 5000 行扫描上限。
5. **向量回填缺失**：`memory_assertion.embedding` / `embedding_vec` 目前无写入与回填路径，
   PG 上首次使用前需先产生向量；否则向量路自动回退 JSONB（可能无候选）。

## ⑥ 下一步

1. 阶段 3B：抽取与冲突检测（届时引入 `rapidfuzz` 做近重复；依赖登记已在共享资源台账 `claimed`）。
2. 视 3B 结果决定是否需要向量写入/回填脚本，以及检索层的 embedder 接线。
3. 阶段 5：把检索层接到真实只读消费方（先按 `proposed-baseline` 标注使用）。
