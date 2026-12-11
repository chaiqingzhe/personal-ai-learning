# 数据库、题库、资料库怎么搭

> 适用版本：本仓库 V1（Alembic head **`006_curriculum`**）。
> 实测基线：树莓派 `192.168.4.1` 单机部署（后端 `127.0.0.1:8000`，nginx `:8084` 反代 `/api/`），
> 数据库为 SQLite `/opt/personal-ai-learning/data/app.db`。
> 文中的数字都是 **2026-12-06 在该实例上实际跑出来的**，不是设计值。
> 首次接触项目先读 [QUICKSTART](./QUICKSTART.md)；哪些能力还没真正通电见
> [KNOWN_LIMITATIONS](./KNOWN_LIMITATIONS.md)（本文的「下一步」与它一致）。

---

## 0. 先分清三个「库」

| 说法 | 代码位置 | 存什么 | 谁负责写 |
|---|---|---|---|
| **数据库** | `backend/alembic/` + `backend/migrations/sql/` | 全部 63 张业务表（SQLite 里连 `alembic_version` 共 64 张） | Alembic 迁移唯一建表 |
| **题库** | `app/modules/questions/` | 题目内容、版本快照、UQFP 档案、错题/收藏、贡献审核、变式关系 | `POST/PATCH /api/v1/questions`、`POST /questions/import` |
| **资料库** | `app/modules/ingestion/` | 原始文档、解析任务、知识块（chunk）、检索指标 | `POST /api/v1/ingestion/documents` → `/parse` → 检索 |
| 知识图谱 | `app/modules/knowledge/` | 知识点节点、先修边、能力维度、chunk↔节点链接 | seed / taxonomy 导入 / `/knowledge/graph/link-chunk` |

三者的关系：

```
用户 ──登录──> token(user_id + space_id + role)
                    │
        ┌───────────┴────────────┐
        ▼                        ▼
   questions 题库            ingestion 资料库
   （题目内容 + 质量等级）     source_documents
        │                    parse_tasks ──> knowledge_chunks
        │ knowledge_point_ids        │
        └──────────┬─────────────────┘
                   ▼
            knowledge_nodes / knowledge_edges
            （题与资料共用的知识坐标系）
```

数据归属的三条硬规则（决定「为什么我看不到我刚导的题」）：

1. **账号级**（`user_id`）：错题本、收藏、个人题、LLM 记忆；
2. **space 级**（`space_id`）：space 题库、资料、解析任务、检索；
3. **学段公共**（`stage_tag`）：公共题库、知识图谱节点。

当前实例的两个 space（实测）：`默认空间`（college，owner=admin）与 `初中数学练习`（middle，本轮为演示创建）。

---

## 1. 数据库怎么搭

### 1.1 三种形态，选一种

| 形态 | 适用 | 命令入口 | 现状 |
|---|---|---|---|
| **SQLite** | 单用户、`pytest`、5 分钟跑通 | `APP_DATABASE_URL=sqlite+aiosqlite:///./dev.db` | **树莓派线上就是它** |
| **PostgreSQL 16 + pgvector** | 生产目标形态；触发器/复合外键/向量索引只在这里生效 | `docker compose up -d` 或原生安装 | 已在树莓派 `pal_pgtest` 验证：64 表 / vector 0.8.0 / HNSW 索引 |
| **Redis 7** | 可选：缓存 / kill-switch 镜像 | `APP_REDIS_URL=` 留空即进程内 KV | 线上未启用，不影响功能 |

> SQLite 不是「缩水版 PG」：迁移 `002`（触发器/复合外键/`pg_trgm`）与 `003`（`halfvec(1024)` + HNSW）
> 在 SQLite 下**整段 no-op**。V1 单用户可用；要上多用户/向量检索，切 PG。

### 1.2 SQLite：从空库到可登录（5 分钟）

```bash
cd backend
cp ../.env.example ../.env          # 只改 APP_JWT_SECRET；其余默认即可
uv sync                             # 按 uv.lock 装依赖（无 uv 用 pip install -e ".[dev]"）
uv run alembic upgrade head         # → 006_curriculum，63 张业务表
uv run python -m scripts.create_admin --email admin@local.lan
uv run python -m app.modules.knowledge.seed   # 可选：10 节点示例图谱（middle 数学）
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

验收：

```bash
curl -s http://127.0.0.1:8000/api/v1/health          # {"status":"ok",...}
curl -s http://127.0.0.1:8000/api/v1/_meta/modules   # 模块清单
```

**生产 / 树莓派上的写法**（`.env` 在仓库根，迁移必须显式指定库，否则会在 `backend/` 下新建一个空 `dev.db`）：

```bash
cd /opt/personal-ai-learning/backend
export APP_DATABASE_URL="sqlite+aiosqlite:////opt/personal-ai-learning/data/app.db"
.venv/bin/python -m alembic current      # 期望 006_curriculum (head)
.venv/bin/python -m alembic upgrade head # 升级
.venv/bin/python -m alembic heads        # 只能有一个 head
```

数据库文件权限应为 `600`（`chmod 600 data/app.db .env`），systemd 单元已设 `UMask=0077`。

> 仓库里的 `deploy/systemd/*.service` 与 `deploy/nginx/*.conf` 自 `4d6eaee` 起是**占位符版本**
> （`<DEPLOY_DIR>` / `<PI_HOST>` / `<DEPLOY_USER>`），直接 `cp` 到服务器不会生效；替换方法见
> [deploy/README.md](../deploy/README.md)。本机开发/测试不需要这些文件。

### 1.3 PostgreSQL 16 + pgvector

容器（仓库交付形态）：

```bash
cp .env.example .env
# 改 APP_JWT_SECRET / POSTGRES_PASSWORD / APP_GATEWAY_*
docker compose --env-file .env up -d --build
docker compose ps        # postgres / redis / backend 三个 healthy
```

原生安装（树莓派实测路径）：

```bash
sudo -u postgres psql -v ON_ERROR_STOP=1 <<'SQL'
CREATE ROLE pal LOGIN PASSWORD '换成强口令';
SQL
sudo -u postgres createdb -O pal learning
sudo -u postgres psql -d learning -c 'CREATE EXTENSION IF NOT EXISTS vector;'

cd /opt/personal-ai-learning/backend
.venv/bin/pip install asyncpg
APP_DATABASE_URL='postgresql+asyncpg://pal:口令@127.0.0.1:5432/learning' \
  .venv/bin/python -m alembic upgrade head
```

验收（实测 `pal_pgtest` 输出）：

```sql
select version_num from alembic_version;                 -- 006_curriculum
select count(*) from information_schema.tables
 where table_schema='public';                            -- 64
select extversion from pg_extension where extname='vector';  -- 0.8.0
select indexname from pg_indexes
 where tablename='knowledge_chunks' and indexname like '%hnsw%';
-- ix_pg_knowledge_chunks_embedding_vec_hnsw
```

**切 PG 的两条提醒**：

1. SQLite 里的数据**不会自动迁过去**。单用户场景最省事的是重建 + 用
   `docs/examples/build_content.py` 重灌题库/资料；
2. 若已用 SQLite 产生过向量（`embedding` JSONB），切 PG 后跑
   `python -m scripts.backfill_embedding_vec` 把 JSONB 复制进 `embedding_vec halfvec(1024)`，
   脚本不会调用 embedding 供应商、不动额度。

### 1.4 备份 / 恢复（每天 03:00 的 timer 已交付）

```bash
cd /opt/personal-ai-learning/backend
.venv/bin/python -m scripts.backup run --keep 14      # VACUUM INTO / pg_dump -Fc
.venv/bin/python -m scripts.backup list               # 最新 14 份
.venv/bin/python -m scripts.backup verify --latest
.venv/bin/python -m scripts.backup restore --from <file> --to /tmp/restore.db --no-dry-run
sudo systemctl start personal-ai-backup.service       # 立即做一次
systemctl list-timers personal-ai-backup.timer --no-pager
```

---

## 2. 题库怎么搭

### 2.1 表结构（`app/modules/questions/models.py`）

| 表 | 作用 | 关键约束 |
|---|---|---|
| `questions` | 唯一内容表：public / space / personal 三 scope | `public ⇒ space_id IS NULL`；`space ⇒ space_id NOT NULL`；`personal ⇒ owner_user_id NOT NULL` |
| `question_versions` | 每次 PATCH 的内容快照 | `UNIQUE(question_id, version)` |
| `question_profiles_uqfp` | 精简 UQFP 档案（基础/知识/测量/质量） | `UNIQUE(question_id)` |
| `question_variants` | 有向变式：source → variant | `variant_type ∈ (same_concept, new_numbers, transfer)` |
| `user_question_set_items` | 错题 / 收藏 / 笔记 | **无 `space_id`**，`UNIQUE(user_id, question_id, kind)` |
| `question_contributions` | 个人题 → 公共题贡献单 | `UNIQUE(contributor_user_id, source_question_id)` |
| `question_review_events` | 审核审计 | 每次 approve/reject/edit 必写 |

### 2.2 三种录入入口

| 入口 | 适合 | 说明 |
|---|---|---|
| 前端 `/questions/import` | 手工/一次性 | 单题表单或粘贴 JSON（对象数组 / `{items:[...]}` 信封），逐条回显失败原因 |
| `POST /api/v1/questions/import` | 脚本/批量 | 单条失败不中断整批；自动跑题型验证器 |
| `POST /api/v1/questions/` | 单题 API | 创建即 `version=1` 并写快照 |

字段契约（`ImportItemIn` 继承 `QuestionCreateIn`，`extra="forbid"`，**多一个字段就整条失败**）：

```json
{
  "idempotency_key": "batch-2026-12-06-001",
  "scope": "public",
  "stage_tag": "college",
  "subject": "math",
  "question_type": "choice",
  "stem": "lim(x→2) x² 的值是（ ）。",
  "options": [{"key": "A", "text": "2"}, {"key": "B", "text": "3"},
              {"key": "C", "text": "4"}, {"key": "D", "text": "不存在"}],
  "answer": {"value": "C"},
  "solution_steps": [{"step": 1, "text": "多项式在 x=2 处连续，直接代入得 4。"}],
  "difficulty": 0.2,
  "knowledge_point_ids": [],
  "source_ref": {"batch": "sample-college-math"}
}
```

- `scope`：`public`（需平台管理员）| `space`（本 space 成员）| `personal`（仅本人）；
- `status`：导入只接受 `draft | pending`；`public` 由后端直接置 `published`；
- `difficulty`：`0.0 ~ 1.0`；`answer` 至少 `{"value": "..."}`；
- `knowledge_point_ids`：必须是**当前 space 可见**的 `knowledge_nodes.id`（UUID），否则 422；
- `idempotency_key`：建议每题唯一，重复导入判 `duplicate` 而不是重复建题。

### 2.3 可见性（90% 的「导了但看不到」都在这）

`list_questions` 的默认可见范围：

```
public  : stage_tag == 当前 space 学段  AND  status == 'published'
space   : space_id == 当前 space        AND  stage_tag == 当前 space 学段
personal: owner_user_id == 当前用户
（archived 一律不可见；跨 space 的题一律 404 / 403）
```

学段来自 **token 里的 `space_id`** → `space.stage_tag`。也就是说：

- 空间是 `college`，导入 `stage_tag=middle` 的公共题 → 导入成功，但**列表里没有**；
- 改学段：`PATCH /api/v1/identity/spaces/{space_id}`，body `{"stage_tag": "middle"}`（owner/admin）；
- 或新建空间：`POST /api/v1/identity/spaces`，`{"name":"初中数学练习","stage_tag":"middle"}`，再 `switch-space`。

### 2.4 质量等级 A/B/C 不是手填的

导入/创建时按题型自动跑验证器（`validators.py`），证据决定 `quality_grade`：

| 验证器 | 适用 | 通过条件 | 等级效果 |
|---|---|---|---|
| `choice_single` / `choice_multiple` | 选择 | 选项标签/文本唯一、无等价选项、答案在选项内、单选用单答案 | 通过 → **B**；失败 → 封 **C** |
| `math_expression` | 计算/数值填空 | `answer.value` 与 `answer.expected`/`solution_steps[].result` 数值等价（`1/2 ≡ 0.5`） | 通过 → **B** |
| `text_exact` / `text_normalized` | 文本填空 | `answer.value` 与 `answer.expected` 完全一致（normalized 会做 NFKC + casefold） | 通过 → **B** |
| `rubric_manual` | essay / proof | **永远不自动通过**，转人工 | 最高 **C** |

只有管理员显式补 `independent_evidence` / `admin_verified` 才可能到 **A**。
判分/效果类结论不在这里，而在 `attempts`（作答证据）。

本次实测：8 道大学数学示例题全部拿到 **B**；没有给 `expected`/`solution_steps.result` 的
填空题、以及 `simple_calc` 缺参照的那道，落 **C**——这正是「验证器没证据就不给 B」的预期行为。

### 2.5 批量导入：一条命令

```bash
# 脚本（推荐；幂等，可重复跑）
PAL_PASSWORD='***' python docs/examples/build_content.py \
  --base-url http://192.168.4.1:8084/api/v1 \
  --email admin@local.lan \
  --questions docs/examples/questions.college-math.sample.json \
  --search 极限

# 纯 curl（先登录取 token → switch-space → import）
TOKEN=$(curl -s -X POST http://192.168.4.1:8084/api/v1/identity/auth/login \
  -H 'content-type: application/json' \
  -d '{"email":"admin@local.lan","password":"***"}' | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
SPACE=$(curl -s http://192.168.4.1:8084/api/v1/identity/auth/me -H "authorization: Bearer $TOKEN" \
  | python -c 'import sys,json;print(json.load(sys.stdin)["spaces"][0]["space"]["space_id"])')
TOKEN=$(curl -s -X POST http://192.168.4.1:8084/api/v1/identity/auth/switch-space \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d "{\"space_id\":\"$SPACE\"}" | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST http://192.168.4.1:8084/api/v1/questions/import \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  --data-binary @docs/examples/questions.college-math.sample.json
```

返回（HTTP **200**，逐条结果）：

```json
{"created": 8, "duplicate": 0, "failed": 0,
 "items": [{"index": 0, "status": "created", "question_id": "...", "error": null}, ...]}
```

再跑一次：`created=0 duplicate=8 failed=0`（幂等）。批次里坏一条不影响其余，
失败原因在 `items[i].error`。

### 2.6 题目的后续玩法

- **个人题集 / 错题本**：`POST /questions/my/set`、`GET /questions/my/set?kind=wrong`（账号级，不随 space）；
- **个人题转公共**：`POST /questions/{id}/submit` → 贡献单 pending → 管理员
  `POST /questions/contributions/{id}/review`（approve 会复制出一条新 public 题，原题保留）；
- **变式 / 相似题**：`POST /questions/{id}/variants`、`GET /questions/{id}/similar`（同知识点+同题型+难度差≤tolerance，冷却期内已作答题剔除）；
- **UQFP 档案**：`PATCH /questions/{id}/profile`，`knowledge_links / prereq_codes / difficulty_source / validated_by`；
- **校验单题**：`POST /questions/{id}/validate` 返回 `{passed, validator, details, evidence_grade_cap}`（只读）。

### 2.7 题库验收

```bash
# 列表（默认：当前学段 public + 本 space + 本人 personal）
curl -s "http://192.168.4.1:8084/api/v1/questions/?limit=5" -H "authorization: Bearer $TOKEN"
# 质量分布
curl -s "http://192.168.4.1:8084/api/v1/questions/?quality_grade=B&limit=200" -H "authorization: Bearer $TOKEN" | python -c 'import sys,json;print(json.load(sys.stdin)["total"])'
```

---

## 3. 资料库怎么搭

### 3.1 链路（四张表）

```
POST /ingestion/documents            → source_documents（按 space+sha256 去重）
POST /ingestion/documents/{id}/parse → parse_tasks（幂等键 document:<id>:<generation>）
worker / BackgroundTasks 推进         → knowledge_chunks（切块 + page/bbox 溯源）
POST /ingestion/retrieval/search     → 关键词 + 向量 + metadata 三路召回，RRF 融合
```

| 表 | 关键点 |
|---|---|
| `source_documents` | `UNIQUE(space_id, sha256)`；文本正文在 `metadata` JSONB 的 `text` 键（ORM 属性 `doc_metadata`），二进制原件进对象存储 |
| `parse_tasks` | `UNIQUE(idempotency_key)`；状态机 `queued→submitted→polling→succeeded`；低置信度换 fallback 一次；SLA 24h |
| `knowledge_chunks` | `UNIQUE(source_id, parse_generation, content_hash)`；`embedding` JSONB + PG 的 `embedding_vec halfvec(1024)` |
| `retrieval_metrics` | 每次检索的耗时/路数，供观测 |

### 3.2 文本 vs 二进制：默认只有文本能立刻解析

| 类型 | 判定 | 默认解析通道 | 现在能不能用 |
|---|---|---|---|
| 文本 | `text/*`、json/xml/yaml/markdown，`.txt .md .rst .csv .json .yaml .tex .log` | 本地 `text_passthrough`（进程内，零外发） | ✅ 开箱即用 |
| 二进制 | PDF / PNG / JPEG（≤20MB） | `cn_doc_parse` / `general_vl` 等云解析通道 | ⏳ 适配器在，但 `enabled=false` + `live=false`，**默认零请求** |

二进制上传**能成功**（进对象存储、建 `source_documents`），但 `/parse` 会因为没有启用通道而
失败并进「待确认队列」（`provider_disabled` 等 3 类终态），不会静默成功。

### 3.3 要解析 PDF / 扫描件，怎么开

三条路，按投入从低到高：

1. **接现成云解析**：在 space 的 `parse_providers` 里把某个通道改成 `enabled=true, live=true,
   base_url=...`，Key 只放环境变量（`api_key_env` 指向的变量名，**不落库、不回传前端**）：

   ```json
   {
     "cn_doc_parse": {
       "adapter": "adapters.parse.cn",
       "enabled": true,
       "live": true,
       "base_url": "https://your-parser.example.com",
       "api_key_env": "CN_DOC_PARSE_API_KEY",
       "submit_path": "/tasks",
       "poll_path": "/tasks/{external_task_id}",
       "submit_body_template": {"content": "{content}", "mime": "{mime}"},
       "response_map": {"external_id": "$.data.task_id", "status": "$.data.status",
                        "content": "$.data.result.markdown", "confidence": "$.data.result.confidence"},
       "status_map": {"queued": "queued", "running": "polling", "done": "succeeded", "error": "failed"}
     }
   }
   ```

   下发方式（管理员，当前 space 生效、热加载、有版本记录）：

   ```bash
   curl -s -X PUT http://192.168.4.1:8084/api/v1/platform/config/parse_providers \
     -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
     -d '{"value": { ...上面的 JSON 对象... }, "note": "enable cn_doc_parse"}'
   ```

   然后 `export CN_DOC_PARSE_API_KEY=...` 并重启后端（Key 只从环境变量读）。
   路由表 `parse_routing.college.primary` 指向哪个通道就走哪个；页面类型覆盖见
   `parse_routing.page_type_overrides`。

2. **自建解析服务**：仓库的 `HttpJsonParseProvider` 是「提交 JSON → 轮询 JSON」的通用适配器，
   只要你的 OCR/版面服务按同样形状暴露 `POST /tasks` + `GET /tasks/{id}`，就能直接接；
   **不要**在 `app/` 里 import `pdfplumber` / `fitz` / 本地 OCR——边界门禁会拦。

3. **只放文本**：把教材/讲义整理成 `.md`/`.txt` 上传（前端「粘贴文本」或文件），本地通道直接解析，
   零成本、零外发。这也是当前实例实际在用的路径。

### 3.4 上传与解析（实测）

```bash
# 文本资料 → base64
python - <<'PY'
import base64, json
text = open("docs/examples/materials/极限与连续.md", encoding="utf-8").read()
print(json.dumps({"name": "极限与连续.md", "mime": "text/markdown",
                  "content_base64": base64.b64encode(text.encode()).decode(),
                  "metadata": {"subject": "math"}}, ensure_ascii=False))
PY
```

```text
POST /ingestion/documents            → 201 {id, sha256, status:"pending", metadata.page_type:"text"}
POST /ingestion/documents/{id}/parse → 202 {task_id, channel:"cn_doc_parse", status:"queued"}
GET  /ingestion/parse-tasks/{task_id}→ status:"succeeded", channel:"text_passthrough",
                                       payload.result_summary.chunk_count: 11
```

注意 `channel` 的两次出现：`parse_tasks.channel` 是**实际使用**的通道
（文本源在首选通道禁用时自动回落 `text_passthrough`），`router_decision.selected` 是**路由决策**的通道。

上传限制：

- 后端 `parse_upload.max_bytes` = **20 MB**，MIME 白名单 `application/pdf, image/png, image/jpeg`；
  超限 `413 content_too_large`，不支持的类型 `422 unsupported_mime`；
- 前端（`/library` 页面）自己先拦到 **2 MB**，避免 base64 请求体过大；
- 同 space 同 `sha256` 复用已有文档（`reused=true`），不会重复解析；
- 文本源正文进 `source_documents.metadata`（JSONB）的 `text` 键；二进制原件进对象存储
  （`parse_storage.backend=local`；**默认根目录自 `4d6eaee` 起是相对路径 `./data/objects`**，
  即相对后端进程工作目录，可用 `APP_STORAGE_LOCAL_ROOT` 覆盖。树莓派上线时应显式设成
  `/opt/personal-ai-learning/data/objects`，否则重启后会换目录）。

解析由 `BackgroundTasks` 单步推进；常驻推进用 worker（线上已 active）：

```bash
python -m app.modules.ingestion.worker --interval 30 --with-services
systemctl is-active personal-ai-worker
```

失败排查：`GET /ingestion/parse-tasks/{id}` 看 `last_error` 与 `payload.router_decision`；
`provider_disabled` / `budget_exceeded` / `pii_scrubbed_required` 三类会进
`GET /api/v1/platform/confirmations` 待确认队列。

### 3.5 切块与检索

- 切块：`chunking.max_chars=800`、`overlap_chars=80`，优先段落/句号边界；保留 `source_page` / `source_bbox`；
- 检索：`POST /api/v1/ingestion/retrieval/search`，body `{query, top_k, filters}`；
- 三路召回：`keyword`（代码仍是 SQL ILIKE；PG 上另有 `pg_trgm` 索引，tsvector 只在注释里留了扩展点）、
  `vector`（有 embedding 才走）、`metadata`（source/page/chunk_type 过滤）；RRF `score=Σ w/(60+rank)`；
- 每条 SQL 都带 `space_id`；结果带 `routes` 说明哪几路真正命中、为什么跳过。

实测：

```json
{"chunks":[{"chunk_id":"...","score":0.0164,"route":"keyword","content":"极限与连续",...}],
 "routes":{"keyword":{"status":"ok","candidates":1},
           "vector":{"status":"skipped","reason":"no_embeddings"},
           "metadata":{"status":"skipped","reason":"no_metadata_filters"}},
 "cached":false}
```

### 3.6 为什么 vector 是 skipped（重要）

向量检索需要 embedding，而当前实例的 AI 网关（`http://192.168.4.1:8200`）只有 chat 模型、
**没有 `/v1/embeddings`**：

```text
GET  /v1/models      → deepseek-v4.1-flash
POST /v1/embeddings  → 403
POST /api/v1/ingestion/chunks/{id}/embed →
  503 {"error":{"code":"llm_unavailable","details":{"error":"[gateway] 返回 403"}}}
```

所以线上检索是「关键词 + metadata」的可用状态（够用，但不是全量能力），**不是坏了**，是依赖没到位。

要打开向量通道：

1. 在网关侧提供 OpenAI 兼容的 `POST /v1/embeddings`（模型别名默认 `embed`，配置在
   `llm.embedding.model_alias`；`llm.embedding.dim` 默认 1024，与 PG 的 `halfvec(1024)` 对齐）；
2. 对 chunk 生成向量：`POST /api/v1/ingestion/chunks/{chunk_id}/embed`（单块接口；当前没有批量接口，
   批量需要自己循环或写脚本）；
3. 若用 PG：`python -m scripts.backfill_embedding_vec` 把 JSONB 复刻进 `embedding_vec` 并走 HNSW；
   SQLite 没有该列，检索回落到 Python 余弦（数据量小可用）；
4. 重新检索，`routes.vector.status` 应变成 `ok`。

> 诚实结论：仓库里向量读路径（RRF + `<=>`）已实现并在单测覆盖，但**真实 embedding 供应商未接**，
> 这一条在本文状态下仍属 🟡。

### 3.7 资料 → 知识图谱

```bash
# 把某个 chunk 关联到知识点（同 space 才能关联；幂等）
curl -s -X POST http://192.168.4.1:8084/api/v1/knowledge/graph/link-chunk \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"chunk_id":"<uuid>","node_ids":["<node-uuid>"],"source":"manual"}'
# → 201 {"created":1,"existing":0,...}
```

题目这侧用 `knowledge_point_ids`（创建/导入时）或 `PATCH /questions/{id}/profile` 的
`knowledge_links`。两边都指向 `knowledge_nodes.id`，**一个 UUID 都不能跨 space**。

---

## 4. 知识图谱（题库/资料库的坐标系）

两条来源：

```bash
# 示例（10 节点 / 10 边 / 5 能力，middle 数学，license_ref=internal-seed；仅开发用）
uv run python -m app.modules.knowledge.seed

# 真实数据（cn-math-taxonomy 形状，JSON/JSONL/CSV，版本化幂等）
uv run python -m app.modules.knowledge.importers.cli \
  --path upstream.json --dry-run --stage-tag middle --subject math \
  --source-ref 'cn-math-taxonomy@v2025.01.01' --graph-version middle-math-2025.01 \
  --license-ref '许可证名称；归档见 docs/licenses/'
```

- 幂等键：节点 `(stage_tag, code, graph_version)`，边 `(from, to, relation, graph_version)`；旧版本保留；
- 校验：缺字段/重复 code/悬空边/跨 stage 边 → 退出码 2；环/缺许可证 → 警告但仍导入；
- API：`GET /knowledge/nodes|edges|graph/stats|graph/tree|graph/search`，
  `POST /knowledge/graph/import`（编辑器/管理员）。

当前实例：10 节点 / 10 边 / 5 能力，全部 `middle` 学段。**college 空间的题如果硬挂 middle 节点，
语义是错的**——校本题库建议先导对应学段图谱，再导题。

---

## 5. 一键装内容脚本

`docs/examples/build_content.py`（纯标准库，可在任何能访问后端的机器上跑）：

```bash
python docs/examples/build_content.py --dry-run \
  --questions docs/examples/questions.college-math.sample.json \
  --materials docs/examples/materials --search 极限

PAL_PASSWORD='***' python docs/examples/build_content.py \
  --base-url http://192.168.4.1:8084/api/v1 --email admin@local.lan \
  --questions docs/examples/questions.college-math.sample.json \
  --materials docs/examples/materials --search 极限
```

它做的正好是「登录 → 切 space → 导入题库 → 上传资料 → 提交解析 → 等终态 → 检索验证」，
输出即验收：

```text
题库导入：created=8 duplicate=0 failed=0
资料上传：导数与微分.md → document=9920c411 status=pending reused=False
   解析任务：status=succeeded channel=text_passthrough chunks=11 err=None
检索「导数」：命中 3 块，cached=False
   route keyword: ok
   route vector: skipped no_embeddings
```

---

## 6. 常见坑（按出现频率排序）

| 现象 | 原因 | 处理 |
|---|---|---|
| `401 space_required` | token 里没有 `space_id`（只登录没切空间） | `POST /identity/auth/switch-space` |
| `403 admin_required` | `scope=public` 但账号不是平台管理员 | 用 `scripts.create_admin` 建/提权，或改 `scope=space/personal` |
| 导入返回 `422`，`extra fields not permitted` | 多传了未声明字段（例如 `id`、`difficulty_level`、自定义键） | 只用 §2.2 的字段 |
| 导入成功但列表看不到 | 学段不匹配 / public 未发布 / 跨 space | 对齐 `stage_tag`，检查 `status` |
| `422 knowledge_point_not_found` | `knowledge_point_ids` 不存在或当前 space 不可见 | 先 seed/导入图谱，用真实 UUID |
| `413 content_too_large` | 超过 20 MB（前端先卡 2 MB） | 拆分或改 `parse_upload.max_bytes` |
| 解析 `failed: provider_disabled` | 二进制资料但所有云通道 `enabled=false` | 见 §3.3；或改传文本 |
| 解析 `failed: pii_scrubbed_required` | 外部通道外发前 PII 脱敏不通过/未注册 | 检查 platform 启动与 `pii_policy` |
| `503 llm_unavailable` on `/embed` | 网关没有 `/v1/embeddings` | 见 §3.6 |
| 检索结果 `cached=true` 但路数缺失 | 进程内 LRU 命中（`index_version` 未变） | 正常；重新解析会让 `index_version+1` |
| 迁移后多出一个空 `dev.db` | 在 `backend/` 下跑 alembic，没指定 `APP_DATABASE_URL` | 显式 `export APP_DATABASE_URL=...` |

---

## 7. 本轮实测记录（2026-12-06，树莓派 192.168.4.1）

| 项 | 值 |
|---|---|
| 数据库 | SQLite `data/app.db`，Alembic `006_curriculum`，连 `alembic_version` 共 64 张表 |
| space | 2 个：`默认空间`（college，admin/owner）、`初中数学练习`（middle） |
| 题库 | 19 题（college 11 + middle 8）；`quality_grade`：B 16 / C 3；`question_versions` 19 |
| 资料库 | 3 份文档（全部 `parsed`），26 个 chunk（heading 14 / text 12），1 条 chunk→节点链接 |
| 检索 | 6 次检索指标；`keyword=ok`，`vector=skipped(no_embeddings)` |
| 向量化 | 网关 `/v1/embeddings` → 403；`/chunks/{id}/embed` → 503 `llm_unavailable` |
| PG 测试库 | `pal_pgtest`：64 表、`vector 0.8.0`、HNSW 索引已建 |
| 备份 | timer active；`platform_backup_kept_files 8`，`last_success_timestamp_seconds 1796497270`（2026-12-05） |

复跑：

```bash
python docs/examples/build_content.py --password '<admin 密码>' \
  --questions docs/examples/questions.college-math.sample.json \
  --materials docs/examples/materials --search 极限
```

### 7.1 想清掉演示数据

- **题目**：`DELETE /api/v1/questions/{id}`（软删为 `archived`，版本与题集条目保留），
  演示题都带 `source_ref.batch` 或 `source_ref.import_key`，可在库里据此筛出（列表 API 不支持按 `source_ref` 过滤）；
- **资料**：`/ingestion` 目前**没有删除接口**，演示文档只能保留，或直接操作数据库
  （先停 backend/worker，再删 `knowledge_chunks` → `parse_tasks` → `source_documents`，注意外键顺序）；
- **空间**：没有删除接口；`初中数学练习` 空间可留着，也可以 `PATCH /identity/spaces/{id}`
  把 `status` 改成 `archived`（只允许 `active | archived`）。

---

## 8. 下一步（按优先级）

1. **把网关补上 `/v1/embeddings`**（dim=1024）→ 打开向量路；否则检索只靠关键词；
2. **决定学段**：如果主要练初中，把默认空间改成 `middle` 或长期用 `初中数学练习` 空间，
   并导入真实 taxonomy 图谱（现在只有 10 个手写示例节点）；
3. **PDF/扫描件**：接一个云解析通道或自建解析服务（`HttpJsonParseProvider` 形状），
   当前只能放文本；
4. **真实题库**：批量导入自己的题（保持 `idempotency_key` 唯一），给填空/计算题补
   `solution_steps[].result` 或 `answer.expected`，才能拿 B 而不是 C；
5. **观测**：`/api/v1/platform/metrics`、`retrieval_metrics`、LLM 账单 `/tutor/llm/calls`。