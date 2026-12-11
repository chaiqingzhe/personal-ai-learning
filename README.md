# 个人 AI 学习与成长系统

> 一句话：**给单个学习者用的、可私有部署的 AI 学习闭环**——题库与错题 → 作答证据 →
> 认知状态画像 → 复习排期与目标计划 → AI 导师分级干预；AI 调用全部走自建网关，
> 数据与成本可控。

## 🚀 新开发者从这里开始

| 想做什么 | 看哪份文档 |
|---|---|
| **克隆后 5 分钟跑起来** | **[docs/QUICKSTART.md](docs/QUICKSTART.md)** ← 先读这个 |
| 查某个 API 怎么用 | [docs/API_REFERENCE.md](docs/API_REFERENCE.md) |
| **建库 / 题库 / 资料库怎么搭** | [docs/BUILD_DB_QUESTIONBANK_LIBRARY.md](docs/BUILD_DB_QUESTIONBANK_LIBRARY.md)（含示例题库与一键脚本） |
| 了解哪些功能还没真正通电 | [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md) |
| 部署到自己的服务器 | [deploy/README.md](deploy/README.md)（占位符替换说明） |
| 全部文档导航 | [docs/README.md](docs/README.md) |

> 📌 **公开版本已脱敏**：原仓库中的个人服务器内网地址、SSH 用户名/密钥名、部署路径已全部替换为 `<PI_HOST>` / `<DEPLOY_USER>` / `<SSH_KEY_NAME>` / `<DEPLOY_DIR>` 占位符，映射见 [deploy/README.md](deploy/README.md)。

> ⚠️ **本文及 `docs/` 下大量"已上线/已验收"文档是历史快照**，部分数字（15 模块/61 表/head 005 等）与当前代码不符。当前状态以 [QUICKSTART](docs/QUICKSTART.md) 和 [KNOWN_LIMITATIONS](docs/KNOWN_LIMITATIONS.md) 为准。

当前仓库是**工程底座 + 后端全部模块 + 已构建前端 + 树莓派部署版本**：FastAPI + SQLAlchemy 2 async + Alembic，
SQLite 可跑测试，生产目标 PostgreSQL 16 + pgvector + Redis；后端 **15 个业务模块**、SQLite **61 张表**
（head `005_wave2_modules`）；前端 `frontend/` 已落地 **13 个页面域模块**
（`pnpm typecheck` / `build` 通过：**176 modules**，JS 621.50 kB / gzip 184.96 kB）。

> ⚠️ **本机不部署、不常驻运行任何服务**。本文的启动命令是给**你自己的服务器 /
> 容器 / 另一台开发机**用的；在本机只做「装依赖 + 跑测试 + 临时迁移冒烟」，
> 跑完即结束进程、删除临时库。

---

## 架构

```
┌──────────────────────────────┐
│ 前端 SPA（Vite + React）      │  frontend/（另一个 agent）
│ 工作台 / 导师 / 题库 / 计划    │
└──────────────┬───────────────┘
               │  HTTPS + JWT（access/refresh，space 在 token claim 里）
┌──────────────▼───────────────┐
│ FastAPI 应用层                │  app/main.py：create_app()
│  /api/v1/{module}/...         │  中间件：RequestContext / 错误信封 / CORS
└──────────────┬───────────────┘
               │  只经 contracts / ctx.get_service()，不跨模块 import 内部
┌──────────────▼───────────────┐
│ 业务模块（15 个）             │
│ identity  spaces/users/members│
│ questions 题库/错题本/变式题  │
│ knowledge 图谱 + 能力维度     │
│ attempts  证据 → Beta 后验    │
│ diagnosis 先验链 + 诊断会话   │
│ planning  目标/计划/排程/负荷 │
│ tutor     导师阶梯 + LLM 账单 │
│ ingestion 解析/检索/待确认    │
│ platform  配置/指标/编排闸门  │
│ evaluation 离线评估 + 基线    │
│ assessment 测评套卷 + 报告    │
│ projects  项目实践 + 里程碑   │
│ memory    记忆断言 + 证据     │
│ experiments 干预对照实验      │
│ example   脚手架示例          │
└──────────────┬───────────────┘
               │  七个共享内核，单一实现
┌──────────────▼───────────────┐
│ 共享内核 kernel/              │
│ LLMClient · DocumentPipeline  │
│ RetrievalService · Evidence   │
│ SchedulerKernel · Config      │
│ Registry · ToolExecutor       │
└──────────────┬───────────────┘
               │
     ┌─────────┴──────────┐
┌────▼─────────┐   ┌───────▼────────┐
│ PostgreSQL 16│   │ Redis 7        │
│ + pgvector   │   │ AOF（缓存/镜像）│
│ 账号/space/  │   │ 真源仍在 PG     │
│ 学段三类数据 │   └────────────────┘
└──────────────┘
```

关键不变量（改代码前先读 `docs/MODULE_GUIDE.md`）：

- **数据归属三分**：账号级（`user_id`）、space 级（`space_id`）、学段公共（`stage_tag`）。
- **写入口唯一**：`attempt_events` 只经 `EvidenceEventStore`；Agent 写操作只经 `ToolExecutor`。
- **配置外置**：学段/供应商/阈值来自 `ConfigRegistry`，代码里不写 `if stage == "..."`。
- **依赖单向**：模块只依赖 kernel 契约或别人的 `contracts.py`，边界门禁静态拦截。

---

## 目录结构

```
.
├── backend/
│   ├── app/
│   │   ├── main.py                 # create_app() + ASGI 入口
│   │   ├── kernel/                 # 内核：注册器/配置/DB/事件/HTTP/契约
│   │   ├── adapters/               # 供应商 SDK 的唯一合法落点（LLM、解析）
│   │   └── modules/                # 15 个业务模块 + _template 脚手架
│   ├── alembic/                    # env.py（async）+ versions/
│   │   └── versions/
│   │       ├── 6551151e80a5_initial_schema.py     # 44 张表，SQLite/PG 双跑
│   │       ├── 002_postgres_hardening.py          # PG 专属，SQLite no-op
│   │       ├── 003_pgvector_embedding_vec.py      # halfvec(1024)+HNSW，SQLite no-op
│   │       ├── 004（诊断与排程）                  # 诊断四表 + exam_dates + 时间账本列
│   │       └── 005_wave2_modules.py               # assessment/projects/memory/experiments 等 11 张新表（head）
│   ├── migrations/sql/             # PG 专属 SQL：扩展/复合外键/触发器/索引
│   │   └── down/900_rollback.sql
│   ├── scripts/                    # check_boundaries / new_module / verify / backup / license_check
│   ├── offline/                    # 离线算法（FSRS PoC；torch 只在这里，不进生产镜像）
│   ├── requirements-eval.txt       # 离线评估可选依赖（生产不装）
│   ├── requirements-offline.txt    # FSRS 可选依赖（生产不装）
│   ├── tests/                      # kernel/** + modules/** + offline/** + adapters/**（1101 通过 / 7 skip）
│   ├── Dockerfile                  # 多阶段 + 非 root（交付物，未本机构建）
│   └── pyproject.toml / uv.lock
├── docs/
│   ├── DOMAIN_MAP.md               # 数据归属与领域模型（已有）
│   ├── CONTRACTS.md                # 跨模块接口（已有）
│   ├── SPEC_INDEX.md               # 项目书章节 → 代码（已有）
│   ├── MODULE_GUIDE.md             # 加后端模块的完整指南（本轮）
│   ├── VERIFICATION.md             # 第 16 章验收指标 → 可执行清单（本轮）
│   ├── INTEGRATIONS.md             # 6 项离线/外部集成总表：已接入什么/还差什么（本轮）
│   ├── BUILD_DB_QUESTIONBANK_LIBRARY.md  # 建库 / 题库 / 资料库 / 检索 的搭建与验收指南
│   ├── examples/                   # 可直接导入的示例题库、示例资料、一键装内容脚本
│   ├── DEPLOY_PI.md                # 树莓派单机部署 / 升级 / 备份 timer / 回滚锚点
│   ├── runbooks/                   # 备份恢复 / 可观测性两份运维 runbook
│   └── integrations/               # 6 份集成细节：评估/导入/FSRS/Redis+pgvector/云解析/AI 配置
├── 项目书/                          # 需求原文（只读，不改）
├── docker-compose.yml              # postgres + redis + backend + backup（交付物）
├── Makefile                        # make / Git Bash 一键命令
├── .env.example                    # 环境变量模板（不要提交真实 .env）
└── .github/workflows/ci.yml        # 5 个 job：backend/frontend/migration/pg-smoke/compose
```

---

## 5 分钟跑通（在**你自己的机器**上，前台运行、用完即停）

> 这里不描述本机常驻部署。所有命令结束处都给了「怎么停」。

### 0. 前置

| 依赖 | 版本 | 检查 |
|---|---|---|
| Python | ≥ 3.12 | `python --version` |
| uv | ≥ 0.9 | `uv --version`（`pipx install uv` 或官方脚本） |
| Node + pnpm | Node ≥ 20、pnpm ≥ 9 | `node -v && pnpm -v`（仅前端需要） |
| Docker | 可选 | `docker --version`（只有容器部署需要） |

### 1. 后端依赖 + 配置

```bash
git clone <repo> && cd <repo>
cp .env.example .env          # 本地开发；生产用密钥管理注入，不要提交
cd backend
uv sync                       # 按 uv.lock 装依赖（含 dev 组）
```

默认 `APP_DATABASE_URL=sqlite+aiosqlite:///./dev.db`，**不需要** PostgreSQL 就能跑通
测试与接口。

### 2. 建表 + 种子

```bash
# backend/ 下
uv run alembic upgrade head                    # 61 张表（head: 005_wave2_modules）
uv run python -m app.modules.knowledge.seed    # 初中数学图谱：10 节点 / 10 边 / 5 能力
```

### 3. 起 API（前台，Ctrl+C 结束；不要在共享机器上常驻）

```bash
# backend/ 下
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
# 打开 http://127.0.0.1:8000/docs
# 结束：Ctrl+C
```

健康检查与模块清单（另开一个终端）：

```bash
curl http://127.0.0.1:8000/api/v1/health
curl http://127.0.0.1:8000/api/v1/_meta/modules
```

### 4. 前端（`frontend/` 落地后）

```bash
cd frontend
pnpm install
pnpm run dev        # Vite 默认 http://localhost:5173
```

`.env` 里 `VITE_API_BASE_URL=http://127.0.0.1:8000/api/v1`。前端由另一个 agent 维护，
加页面/模块见 `docs/MODULE_GUIDE_FRONTEND.md`（该文件由前端 agent 交付；若尚未出现，
先看 `frontend/README.md` 与其 `package.json` 脚本）。

### 5. 一条命令验收

```bash
cd backend
uv run python -m scripts.verify          # pytest + 边界 + 模块加载 + 迁移 + seed
```

---

## 加后端模块

完整指南：**[docs/MODULE_GUIDE.md](docs/MODULE_GUIDE.md)**（目录职责、契约放置、服务注册、
迁移、配置与学段差异、事件总线、接 LLM/解析/调度、门禁、常见错误）。

最短路径：

```bash
cd backend
uv run python -m scripts.new_module <snake_case_name>
# 编辑 module.py / contracts.py / models.py / api.py
uv run alembic revision --autogenerate -m "add <name>"
uv run pytest -q && uv run python -m scripts.check_boundaries
```

三个硬门槛：`name` 必须等于目录名、跨模块只能 import `.contracts`、不得硬编码学段/供应商。

## 加前端模块

见 `docs/MODULE_GUIDE_FRONTEND.md`（前端 agent 交付）。本仓库的 CI 在
`frontend/package.json` 不存在时**整体跳过**前端 job，存在后自动启用
`pnpm install --frozen-lockfile` + `typecheck` + `build`。

---

## 测试与门禁

| 命令（在 `backend/` 下） | 作用 | 通过标准 |
|---|---|---|
| `uv run pytest -q` | 1171 passed / 7 skipped（内核 + 15 模块 + 离线/适配器；7 条为 PG-only，无 `PG_TEST_URL` 时跳过） | 全绿 |
| `uv run python -m scripts.check_boundaries` | 架构边界 AST 扫描 | `0 boundary violations`，退出码 0 |
| `uv run python -m compileall -q app scripts alembic migrations` | 语法编译 | 退出码 0 |
| `uv run python -m scripts.verify` | 5 步一条龙 | 末尾 `结果：PASS` |
| `uv run alembic check` | 模型 vs 迁移漂移 | `No new upgrade operations detected.` |
| `uv run alembic upgrade head && uv run alembic downgrade base` | 迁移双向 | 均退出码 0（用临时库，见下） |

本机（Windows / Git Bash）用 `make`：

```bash
make install     # 后端 uv sync + 前端 pnpm（若存在）
make test        # pytest
make verify      # 一条龙
make boundaries  # 边界门禁
make lint        # compileall + 前端 typecheck（若存在）
```

没装 make 就直接抄 `Makefile` 里每个目标上方注释的命令；PowerShell 用
`$env:APP_DATABASE_URL="..."` 代替 `export`。

**迁移冒烟不要用 `dev.db`**：

```bash
cd backend
APP_DATABASE_URL="sqlite+aiosqlite:///./_mig.db" uv run alembic upgrade head
APP_DATABASE_URL="sqlite+aiosqlite:///./_mig.db" uv run alembic downgrade base
rm -f _mig.db
```

---

## 已接入的离线 / 外部能力（本轮）

> **口径**：这里的「已接入」指代码与配置入口已在仓库落地、可用下面的命令离线验证；
> **不等于**已连真实供应商、已部署、或已通过项目书第 16 章的效果指标。
> 六项集成 + 本轮 4 项扩展（二进制解析 / pgvector 读路径 / 可观测性与备份 / 许可证门禁）的
> 「已接入什么 / 依赖什么 / 默认是否启用 / 怎么用 / 还差什么」与逐项验证命令
> 见 **[docs/INTEGRATIONS.md](docs/INTEGRATIONS.md)**。

| 能力 | 入口 | 默认 | 状态 |
|---|---|---|---|
| 离线评估 | `app/modules/evaluation/`：CLI + `POST /api/v1/evaluation/run` | 模块启用；pyBKT / py-irt / PyEdmine 未装 → `skipped` | ✅ 已实现（缺真实数据） |
| cn-math-taxonomy 导入 | `knowledge/importers/` CLI（`--dry-run` / `--mapping`） | CLI 显式调用，不在服务启动路径 | ✅ 导入器已实现；⏳ 未接真实数据 |
| FSRS 离线 PoC | `backend/offline/fsrs/`（V1 生产调度仍固定间隔） | 不参与生产 | ✅ dry-run / builtin 可跑；🟡 真实拟合未实测 |
| Redis + pgvector | `build_kv` 降级语义 + `003` 迁移 + `ingestion/retrieval.py` 混合检索（RRF） | URL 为空 → 进程内 KV；SQLite / 未回填库回落 JSONB + Python 余弦 | 🟡 已接线 / 读路径已消费 / CI pg-smoke 已配置，未在真实服务实测 |
| 云解析适配器 | `app/adapters/parse/`（配置驱动，Key 只从 env）+ 二进制上传（PDF/PNG/JPEG，≤20 MB、对象存储）+ `page_type` 分类 | `enabled=false` + `live=false` → 默认零请求；`provider_disabled` 进待确认队列 | ✅ 适配器/上传/分类/待确认已实现；⏳ 未接真实供应商 |
| 可观测性 / 备份 | `GET /api/v1/platform/metrics`；`scripts.backup run/list/verify/restore`；`personal-ai-backup.timer`（每日 03:00，保留 14 份） | 无外部依赖；SQLite `VACUUM INTO` / PG `pg_dump` | ✅ 离线可验；🟡 线上 timer 随本版上线后核对 |
| 许可证门禁 | `scripts/license_check`（deny-by-default，读 `docs/licenses/inventory.json` + `allowlist.json`）；CI 内置 gate + `pip-audit` advisory | 纯离线；可选依赖需 `--include-optional`（预期仍红） | ✅ 默认门禁通过（22 个直接依赖：后端 14 + 前端 8）；⏳ 可选 8 个与许可证原文待归档 |
| AI 配置与模型发现 | `GET/PUT /api/v1/tutor/llm/*` + 前端 `/settings` | 未配网关 → `available=false`，不影响启动 | 🟡 已实现，未接真实网关实测 |

三条硬边界（写在代码路径上，不只是约定）：

1. **离线依赖不进生产**：`requirements-eval.txt` / `requirements-offline.txt` 不被
   `pyproject.toml` 引用，`uv sync --frozen --no-dev` 与生产镜像都读不到 `torch`；
   `uv run python -m offline.fsrs.cli --check-isolation` 可复验。
2. **默认零外发**：云解析 `live=false` 时连适配器都不构建；未配
   `APP_GATEWAY_BASE_URL` 时模型发现只返回 `available=false`；`APP_REDIS_URL`
   为空时用进程内 KV，不发网络请求。
3. **Key 只在环境变量**：`APP_GATEWAY_API_KEY` 与 `api_key_env` 指向的解析 Key
   都不落库、不进镜像、不经 API 或前端回传（只给 `has_api_key` 布尔值）。

---

## 部署（在你自己的服务器 / 容器里，不在本机常驻）

> 两种形态：**容器**（本节，本机未实测）与 **单机 systemd**——后者已实际部署在树莓派
> `<PI_HOST>`（前端 8084 / 后端 8000 / worker active）；**本轮 Wave2 版本（176 modules /
> head `005_wave2_modules` / 备份 timer）已构建就绪、将按 [docs/DEPLOY_PI.md](docs/DEPLOY_PI.md)
> 升级上线**，步骤与回滚锚点以该文为准。

`docker-compose.yml` 定义四个服务：

| 服务 | 镜像 | 端口 | 说明 |
|---|---|---|---|
| `postgres` | `pgvector/pgvector:pg16` | 5432 | 已内置 `vector` 扩展；healthcheck `pg_isready` |
| `redis` | `redis:7-alpine` | 6379 | AOF（`appendonly yes`，`everysec`） |
| `backend` | 由 `backend/Dockerfile` 构建 | 8000 | 多阶段构建、非 root；启动先 `alembic upgrade head` 再 uvicorn；`/metrics` 读备份状态文件 |
| `backup` | 复用 backend 镜像 | — | `profiles: ["tools"]` 一次性备份（`docker compose --profile tools run --rm backup`），每日定时仍用宿主机 systemd timer |

```bash
cp .env.example .env      # 改 APP_JWT_SECRET / 数据库口令 / 网关 key
docker compose --env-file .env up -d --build
docker compose ps         # 三个容器 healthy 才算起来
docker compose logs -f backend
```

> ⚠️ **未在本机实测**：开发机没有 Docker，`docker-compose.yml` 与 `backend/Dockerfile`
> 只做了 YAML 解析与静态字段校验（CI `compose-lint`）。首次在你自己的环境部署时，
> 请先 `docker compose config` 检查插值，再 `up`；如果 `CREATE EXTENSION vector` 失败，
> 说明镜像不是 pgvector 版本。
>
> 生产必改：`APP_ENV=prod`、`APP_JWT_SECRET`（≥32 字节随机）、
> `APP_DEV_AUTH_ENABLED=false`、数据库口令、`APP_GATEWAY_API_KEY`。
> 多 worker 时把迁移拆成独立 init 步骤（`docker compose run --rm backend alembic upgrade head`），
> 不要让每个 worker 都跑迁移。

回滚：

```bash
docker compose run --rm backend alembic downgrade -1   # 回一个 revision
# 002 的回滚会删除触发器/函数/复合外键/ix_pg_* 索引，但**不删** vector/pg_trgm 扩展
```

---

## 常见问题（FAQ）

### SQLite 与 PostgreSQL 到底差在哪？

| 能力 | SQLite（测试/本地） | PostgreSQL（生产） |
|---|---|---|
| 类型 | `JSON`、`CHAR(32)` 存 UUID | `JSONB`、原生 `uuid`、`timestamptz` |
| 复合外键 | ❌ 不支持 | ✅ `(space_id,user_id) → space_memberships` |
| 触发器 | ❌ 不支持 | ✅ 成员校验、题目作用域、公共题写保护 |
| 向量索引 | ❌ | 🟡 `003` 迁移已提供 `halfvec(1024)` 真列 + HNSW 索引（V2 启用），但**未在真实 PG 实测**；V1 读路径仍是 JSONB |
| 部分索引 | ✅（`sqlite_where`） | ✅（`postgresql_where`） |
| 布尔默认 | `0`/`1` | `false`/`true`（迁移里统一用 `sa.false()`） |
| 时区 | 不保存偏移，需应用层归一 | 原生 `timestamptz` |

所以：**本地全绿 ≠ 生产等价**。`002_postgres_hardening` 在 SQLite 下是 no-op，
生产的数据完整性兜底在 PG 才生效；应用层的校验（`ensure_member`、
`get_question_for_attempt`）在两种环境都跑。

### 没有 Docker 怎么跑？

- 开发/测试：默认 SQLite，`uv sync` + `alembic upgrade head` 就能跑，不需要 Docker。
- 生产：在**有 Docker 的机器**上用 compose；或自备 PostgreSQL 16 + `CREATE EXTENSION vector`，
  手动 `uv run alembic upgrade head`。
- CI：`migration-smoke` job 用临时 SQLite 验证迁移双向可跑，不依赖任何容器。

### Windows / Git Bash 注意事项

- `Makefile` 用 `/bin/sh` 语法，**在 Git Bash / WSL 里跑**；PowerShell 直接抄注释里的命令。
- 环境变量：bash 用 `export APP_DATABASE_URL=...`，PowerShell 用
  `$env:APP_DATABASE_URL="..."`（只对当前会话生效）。
- 控制台默认 GBK 时中文日志可能乱码：`chcp 65001` 或设置 `PYTHONUTF8=1`。

### 端口被占用怎么办？

改 `.env` 里的 `BACKEND_PORT` / `POSTGRES_PORT` / `REDIS_PORT`（compose 插值），
本地 uvicorn 用 `--port 8001`。

### 为什么 `dev.db` 不该提交？

`.gitignore` 已忽略 `*.db`。`dev.db` 是本地开发库，随迁移/种子变化，提交会造成
「别人拉下来 schema 不对」的假故障。测试与迁移冒烟请用 `tmp_path` / `_mig.db`。

### 迁移报 "unable to open database file"？

`APP_DATABASE_URL` 的相对路径以**执行目录**为基准。请在 `backend/` 下执行 alembic，
或用绝对路径（容器里是 `/app`）。

### 为什么 Pytest 要 20 分钟？

1101 个用例里包含大量真实 HTTP 往返与 BCrypt 哈希（密码相关用例刻意用真实算法），
其中 `test_pg_negative.py` 的 7 条在无 `PG_TEST_URL` 时跳过。CI 里可以接受；
本地改单测时用 `--skip-pytest` 只跑其余验收步骤：

```bash
uv run python -m scripts.verify --skip-pytest
```

---

## 当前状态（诚实版）

| 部分 | 状态 |
|---|---|
| 后端 15 个模块 + 内核 | ✅ **1171 passed / 7 skipped**（2026-12-05 Wave2 实测；1178 collected，7 条 PG-only 无 `PG_TEST_URL` 时跳过），边界门禁 0 违规（**234 文件**，含 `migration-write-scope` 与 6 条附录 D 规则）；新增 `assessment`/`projects`/`memory`/`experiments` 四模块；OpenAPI **162 条路径 / 192 个操作** |
| 初始迁移（44 张表） | ✅ SQLite 双向可跑、无漂移；PG 方言可离线渲染 |
| 迁移 004/005（head：`005_wave2_modules`） | ✅ `004` 诊断四表 + `exam_dates` + 时间账本列；`005` 新增 assessment 三表 / projects 两表 / memory / experiments / 变式题 / 检索指标 / 问责事件 / 图谱链接等 **11 张表 + 6 个新列**（另扩 `strategy_experiments` 4 列）；当前 **61 张表** = 60 业务表 + `alembic_version` = 唯一 head，SQLite 双向可跑 |
| Wave2 能力（2026-12-05） | ✅ 二进制解析（PDF/PNG/JPEG + 对象存储 + `page_type`，provider 关闭时进待确认）；错题自动收录 / E4–E5 销号 / 统计；练习页接 `/due` + `/selection/next`；AQSE 8 维 + 6 类任务 profile + 冷却；负荷保护 / 再协商 / 督促；`Workflow resume` + `Auditor` + token 预算；`/metrics` + 备份恢复 + 成本对账；PG compose + CI pg-smoke；许可证门禁 + 6 条附录 D 规则；变式/相似题 + pgvector 读路径 + `retrieval_metrics`；assessment 三表 30 用例；题型验证器 / UQFP / 图谱树 / 搜索 |
| PG 专属加固（触发器/复合外键/扩展） | 🟡 SQL 已交付，CI `pg-smoke` 已配置（真 pgvector/pg16 + 3 条负例）；**本机无 Docker 未执行**，线上树莓派仍用 SQLite |
| pgvector（`003` 物理结构 + 读路径） | 🟡 `halfvec(1024)` + HNSW 迁移已提供；`ingestion/retrieval.py` 在 PG 且已回填时走 `embedding_vec <=>`，否则回落 JSONB + Python 余弦；**未在真实 PG 上执行** |
| 离线 / 外部能力（6 项 + 4 项 Wave2 扩展） | ✅ 代码与配置入口已落地、可离线验证；🟡 离线评估真实数据、Redis/PG、真实网关、云解析供应商均未实测；新增二进制解析 / pgvector 读路径 / metrics+backup / 许可证门禁，见 `docs/INTEGRATIONS.md` |
| compose / Dockerfile | 🟡 交付物已完成（含 `backup` 服务），**未构建、未启动** |
| CI 五 job | ✅ YAML 校验通过（backend + license gate / frontend / migration-smoke / pg-smoke / compose-lint），尚未在 GitHub 上真实跑过 |
| 前端 | ✅ `pnpm typecheck` 通过、`pnpm build` 通过（2026-12-05 Wave2 实测：**176 modules**，产物 `index-CaI1XORl.js` 621.50 kB / gzip 184.96 kB、`index-d70WSNKH.css` 87.73 kB）；新增 assessment / graph / projects 页面、`/settings` 空间策略、PWA 离线队列与拍题；🟡 **未做浏览器端 E2E 联调** |
| 树莓派部署 | ✅ 本版（176 modules / head `005_wave2_modules` / 61 表 / 备份 timer）已在 `<PI_HOST>:8084`（前端）/ `127.0.0.1:8000`（后端）/ `personal-ai-worker --with-services` active；11 页面与关键 API 验收 200/201，备份 `kept=5`，回滚锚点见 [docs/DEPLOY_PI.md](docs/DEPLOY_PI.md) |
| 性能 / 模型效果 / 学习体验指标 | ❌ 无真实数据；`/metrics` 与成本对账已提供观测手段，见 `docs/VERIFICATION.md` 的 ❌ 项 |

验收细节与缺口清单：**[docs/VERIFICATION.md](docs/VERIFICATION.md)**。

差距总账：**[docs/GAP_ANALYSIS.md](docs/GAP_ANALYSIS.md)**（合并 `docs/gap/` 8 份分报告：V1 缺口 ≈345 条、≈630 人日、P0 15 条；
其中 **Wave1 已落地（2026-12-05）并关闭约 45–55 条 / 55–70 人日**、**Wave2 再关闭/部分关闭约 60–80 条 / 60–85 人日**，
原 345 口径保留以便与分报告对照，双轨口径见该文 §五 / §六）。

合规与效率总账：**[docs/CONFORMANCE.md](docs/CONFORMANCE.md)**（合并 `docs/conformance/` 7 份只读核查：V1 690 条 / 功能+指标 510 条，✅ 212（41.6%）· 🟡 223 · ❌ 64；V1 缺口 298（功能口径）· 310（主口径）；「宣称已实现但生产不可用」Top 20 + N+1 Top 10）。
最终状态总账（已完成/实现方式/未完成/验证/部署/下一步）：**[docs/FINAL_STATUS.md](docs/FINAL_STATUS.md)**
