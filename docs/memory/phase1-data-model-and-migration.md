# 记忆模块 · 阶段 1 数据模型与迁移设计

| 项 | 内容 |
|---|---|
| 文档 | `docs/memory/phase1-data-model-and-migration.md` |
| 阶段 | 1（设计，只产出本文件；不改模型、不写迁移、不改接口） |
| 主 Agent | 记忆模块主 Agent（子 Agent 起草，主 Agent 复核） |
| 日期 | 2026-12-10 |
| 枚举唯一口径 | `docs/architecture/memory-cognitive-contract.md` 附录 A.4 / A.5 / A.7 / A.8（下称「契约」） |
| 现有事实基线 | `backend/app/modules/memory/models.py`、`service.py`、`api.py`、`alembic/versions/005_wave2_modules.py`、`alembic/versions/003_pgvector_embedding_vec.py`、`app/kernel/db/types.py`、`app/kernel/db/base.py`、`alembic/env.py`（2026-12-10 实读） |
| 迁移基线 | `011_merge_calibration_tutor`（唯一 head，`alembic/versions/011_merge_calibration_tutor.py`） |
| 范围红线 | 不引入图库、向量库、消息队列或新服务；不为「认知推断」建表（推断台账属认知模块）；不实现抽取/摘要/检索算法（阶段 2–3）；`memory_entity/relation` 等预留表只建骨架 |

> **依据缺口说明（必须复核）**：《记忆模块实施任务书》正文（含 7.3 表级字段清单、I1–I11 原文）未随仓库落盘，仓库内仅有 `docs/memory/phase0-audit-report.md` 与契约 `docs/architecture/memory-cognitive-contract.md`。本文件的 11 张表名、不变式编号与语义，已按「任务书给定表名 + 契约 A.4/A.5 的 `AssertionView`/`EvidenceLink`/`SummaryView`/`ChangeRecord` 字段 + 调研 `analysis/长时记忆调研/08-候选架构与PoC计划.md` §5 逻辑模型」逐项对齐；凡任务书 7.3 独有的字段，均在文末「需主 Agent 复核的决策点」中点名，未臆造任务书原文。

---

## 1. 现状事实与设计前提（来自真实代码）

| 事实 | 证据位置 | 对本设计的影响 |
|---|---|---|
| 现有仅 1 张表 `user_memory_facts`：`id/user_id/space_id/fact_type(VARCHAR 48)/content(TEXT)/source_event_ids(JSONB NOT NULL)/confidence(Float 0.5)/status(VARCHAR 16 'active')/created_at/updated_at/schema_version` | `memory/models.py:78-120`、`005_wave2_modules.py:366-425` | 直拷为新断言主表；`fact_type` 必须保留兼容列 |
| 现有只有 2 条 CHECK：`status IN ('active','archived')`、`confidence 0..1`；无唯一约束，幂等靠 Python 全表比较 | `models.py:82-89`、`service.py:196-215` | I3 必须用 DB 唯一约束兜底，修 R4 |
| 证据只允许 `attempt_events`：非空 → 存在 → 归属同账号，否则 422 `evidence_required` | `service.py:133-166` | 新证据表 `source_kind` 先只落 `attempt_event`；其余三种来源为阶段 2 预留 |
| `attempt_events` 只读镜像仅 8 列，独立 `MetaData`，不建表不建外键 | `models.py:59-71` | `memory_evidence.event_id` **不建外键**，归属由 service 校验 |
| HTTP 只有 4 个接口：`POST /facts`（201/200）、`GET /facts`、`POST /facts/{id}/archive`、`GET /facts/{id}/sources` | `memory/api.py:74-147` | 兼容性设计以这 4 个接口为边界，见 §7 |
| `JSONB = JSON().with_variant(postgresql.JSONB(), "postgresql")` | `kernel/db/types.py:7` | SQLite 存 TEXT，PG 存 jsonb；V1 不在 SQL 内做 JSON 查询 |
| 迁移 `env.py`：`compare_type=True`、**未开** `compare_server_default`；`include_object` 过滤 `ix_pg_` 索引与 `embedding_vec` 列 | `alembic/env.py:50-105` | 新索引命名、autogenerate 校验方式需按此约束设计 |
| SQLite 连接串未设 `PRAGMA foreign_keys=ON` | `kernel/db/database.py:35-44`（仅 `check_same_thread`） | SQLite 下 FK 只是声明，**不产生级联**；级联必须由 service 显式完成 |
| 测试走 `Base.metadata.create_all`，不经过 Alembic | `kernel/db/database.py:62-70` | 模型声明必须与迁移 DDL 完全一致，否则测试库缺索引/约束 |
| `Base` 命名约定 `ck_%(table)s_%(constraint_name)s`、`uq_%(table)s_%(column_0_name)s`、`ix_%(column_0_label)s` | `kernel/db/base.py:11-23` | 约束名在迁移中统一用 `op.f("ck_...")` / 全名手写 |
| 时间列统一 `DateTime(timezone=True)`，服务端默认 `CURRENT_TIMESTAMP` | `base.py:26-39`、`005:374-390` | 新表沿用（SQLite 不存时区，UTC 由应用保证） |
| `Uuid(as_uuid=True)` 在 SQLite 编译为 `CHAR(32)` | SQLAlchemy 2.0 行为；`005` 全部使用 `sa.Uuid()` | 本文类型列写「PG `uuid` / SQLite `CHAR(32)`」 |

**设计原则**

1. **只加不删**：012 迁移只新建 11 张表与索引，**不 ALTER `user_memory_facts`**；旧表在切读完成前保持可读可写，downgrade 只 drop 新表。
2. **契约枚举逐字复用**：所有跨模块可见枚举（status/origin_type/authority_level/source_kind/assertion_type/evidence_role/tier/change.kind/conflict.kind/conflict.status）的 CHECK 值必须与契约 A.4 完全一致，不新增、不改名。
3. **内部枚举单独分组**：修订/任务/删除日志等模块内部枚举用 CHECK 固定，但明确标注「非跨模块口径」（§4 B 组）。
4. **受控词表不建表**：`fact_type`/`predicate` 等开放词表用代码常量（C 组），避免第 12 张表与迁移耦合。
5. **V1 只实现「断言 + 证据 + 修订 + 变更流」**，其余表建骨架不写逻辑（§3 每表标注 V1 状态）。

**V1 状态图例**：● 建表且 V1 读写 ｜ ◐ 建表，仅迁移作业写 ｜ ○ 建表预留，V1 不写不读。

---

## 2. 目标与不变式 I1–I11 的落库映射

### 2.1 目标

把现有「证据守门 + 账号级 KV 列表」升级为「可治理断言模型」的存储底座：一次 012 迁移建立 11 张 `memory_*` 表与全部约束，使阶段 2 的双写、回填、切读可以只改 service，不再改 DDL。

### 2.2 不变式映射表

> 编号与语义：I3 为任务书原文引用；其余按契约 A.4（状态/词表）、A.7（变更流幂等）、A.8（版本/撤销/删除）与本仓库现有证据门（`service.py:133-166`）复述，逐条对应到落库手段。

| 编号 | 不变式（本设计采用的口径） | 保证层 | 具体 SQL 约束写法 | SQLite 等价方案 |
|---|---|---|---|---|
| I1 | 每条 `accepted`/`conflicted` 断言至少有 1 条 `evidence_role='supports'` 且 `status='valid'` 的证据 | Service 写路径 + 校验作业（V1 只 `dry_run`） | 跨表约束无法用 CHECK 表达（DDL 只能兜底 `assertion_id NOT NULL`）；校验 SQL：`SELECT a.id FROM memory_assertion a WHERE a.status IN ('accepted','conflicted') AND a.deleted_at IS NULL AND NOT EXISTS (SELECT 1 FROM memory_evidence e WHERE e.assertion_id=a.id AND e.evidence_role='supports' AND e.status='valid')` | 同一 SQL 在 SQLite 可直接跑（相关子查询）；不引入触发器 |
| I2 | 账号隔离：`user_id` 只来自 `ctx`；任何按 id 读取他人资源表现为 404 | Service（仓储强制注入） | `user_id NOT NULL`；所有唯一索引与高频索引以 `user_id` 为第一列；按 id 查询必须同时带 `user_id` | 同左（SQLite 无 RLS，规则完全在 service） |
| I3 | 同一 `(user_id, subject, predicate)` 至多 1 条 `status='accepted' AND valid_to IS NULL` | **DB 部分唯一索引**（§2.3） | `CREATE UNIQUE INDEX uq_memory_assertion_active_slot ON memory_assertion (user_id, subject_key, predicate) WHERE status='accepted' AND valid_to IS NULL AND deleted_at IS NULL` | SQLite ≥3.8 原生支持部分索引，同一 DDL；见 §2.3 的方案 B 兜底 |
| I4 | 时间区间合法：`valid_from` 非空，`valid_to` 为空或 ≥ `valid_from` | DB CHECK | `CHECK (valid_to IS NULL OR valid_to >= valid_from)` | 同一 CHECK 语法，SQLite 支持 |
| I5 | 修订只追加：`(assertion_id, revision_no)` 唯一，断言 `version` 单调且等于最大 `revision_no` | DB 唯一 + Service（无 UPDATE/DELETE 路径） | `UNIQUE (assertion_id, revision_no)`；`CHECK (version >= 1)` | 同左；可选 SQLite `BEFORE UPDATE/DELETE ... RAISE(ABORT)` 触发器，V1 不启用（两端语法不同） |
| I6 | 状态机封闭：`status` ∈ 8 值，迁移只允许契约 A.4 的边，终态不回 `accepted`（`archived` 可恢复） | DB CHECK（值域）+ Service（边） | `CHECK (status IN ('proposed','accepted','conflicted','superseded','rejected','retracted','archived','deleted'))` | 同左；迁移边无法用 CHECK 表达，不建触发器 |
| I7 | 枚举封闭：契约枚举列不得出现自由文本 | DB CHECK（§4 A 组） | 每列一条 `CHECK (col IN (...))`，见 §4 | 同左 |
| I8 | 软删与状态正交：`deleted_at IS NOT NULL` 对一切读取不可见，且不得复活 | Service 过滤 + DB CHECK/索引 | `CHECK (deleted_at IS NULL OR (deleted_by IS NOT NULL AND delete_reason IS NOT NULL))`；所有读取条件带 `deleted_at IS NULL`；I3 索引含该条件 | 同左 |
| I9 | 证据来源可区分：`source_kind` 四值；仅 `ai_extraction` 不能单独支撑 `accepted` | DB CHECK（引用自洽）+ Service（转正规则） | `CHECK ((source_kind='attempt_event' AND event_id IS NOT NULL) OR (source_kind='user_utterance' AND message_id IS NOT NULL AND session_id IS NOT NULL AND utterance_hash IS NOT NULL) OR (source_kind IN ('system_observation','ai_extraction') AND (event_id IS NOT NULL OR message_id IS NOT NULL)))`；交付 SQL：`SELECT a.id FROM memory_assertion a WHERE a.status='accepted' AND NOT EXISTS (SELECT 1 FROM memory_evidence e WHERE e.assertion_id=a.id AND e.status='valid' AND e.source_kind<>'ai_extraction')` | 同左，两条 SQL 均可跑 |
| I10 | 变更流单调不可变：同一用户 `change_seq` 严格递增；条目只 INSERT | DB 唯一 + Service | `UNIQUE (user_id, change_seq)`；`CHECK (change_seq >= 1)` | 同左 |
| I11 | 派生物不覆盖事实：摘要必须记录来源与生成器版本；重算产生新行 | DB 非空/FK + Service | `derivation_run_id` 可空、`generator_version VARCHAR(64) NOT NULL`、`source_assertion_ids JSONB NOT NULL`；摘要唯一索引仅覆盖 `status='active' AND valid_to IS NULL` | 同左；JSON 数组非空无法可移植 CHECK（SQLite 需 JSON1），由 service 校验 |

### 2.3 I3 专题：部分唯一索引的两种落库方案

#### 方案 A（推荐）：PG 与 SQLite 共用「部分唯一索引」

```sql
CREATE UNIQUE INDEX uq_memory_assertion_active_slot
    ON memory_assertion (user_id, subject_key, predicate)
    WHERE status = 'accepted'
      AND valid_to IS NULL
      AND deleted_at IS NULL;
```

- **PG**：原生 partial unique index。
- **SQLite**：自 3.8.0（2013）起支持 `CREATE INDEX ... WHERE`，谓词只允许列比较/布尔组合，本谓词完全合法；无需触发器、无需额外列。
- Alembic 写法（两端一次声明）：

```python
op.create_index(
    "uq_memory_assertion_active_slot",
    "memory_assertion",
    ["user_id", "subject_key", "predicate"],
    unique=True,
    postgresql_where=sa.text(
        "status = 'accepted' AND valid_to IS NULL AND deleted_at IS NULL"
    ),
    sqlite_where=sa.text(
        "status = 'accepted' AND valid_to IS NULL AND deleted_at IS NULL"
    ),
)
```

- **语义**：比 I3 原文多一个 `deleted_at IS NULL`。这是严格超集：被软删的 `accepted` 行不再占槽，避免「删除后无法重建同名断言」。若主 Agent 要求逐字等于 I3，去掉该条件即可（§9 决策点 2）。
- **优点**：一条 DDL 两端一致；并发下由 DB 兜底，修 R4「多 worker 插重复行」；归档/取代只需在同一事务内先写 `valid_to`/`status`，冲突概率降到 0。
- **代价**：索引谓词是 DDL 的一部分，未来改语义要走迁移；SQLite 旧版本（<3.8）不支持（2026 年的目标环境不存在）。

#### 方案 B（兜底）：可空「槽位列」+ 普通唯一索引

增加一列 `active_slot VARCHAR(220) NULL`：

- `status='accepted' AND valid_to IS NULL AND deleted_at IS NULL` 时，service 写入 `active_slot = subject_key + '#' + predicate`；
- 其余状态一律置 `NULL`；
- 建 `UNIQUE (user_id, active_slot)`。

PG 与 SQLite 的唯一索引都**忽略 NULL**（多行 NULL 不冲突），因此归档/取代只要把槽位清空。

- **优点**：兼容任意旧 SQLite；不依赖部分索引。
- **缺点**：多一列冗余状态，service 必须与 `status/valid_to` 同步维护，任何漏写都会让 I3 静默失效；`VARCHAR(220)` 存在截断风险（subject_key 200 + predicate 120 超长）。
- **结论**：仅当目标 SQLite 实测 <3.8 时启用；V1 采用方案 A。

#### 不推荐：触发器

SQLite `BEFORE INSERT/UPDATE ... RAISE(ABORT)` 与 PG `plpgsql` 函数语义可以做到，但两端 SQL 完全不同、无法复用、迁移与 `create_all` 测试路径不一致，维护成本高于收益。故不采用。

**Alembic / autogenerate 注意**：部分索引必须在模型 `Index(..., postgresql_where=..., sqlite_where=...)` 中同样声明（`Base.metadata` 是 `create_all` 路径的唯一来源）；PG 侧 `alembic check` 可正确比较谓词，SQLite 侧 Alembic 对表达式/部分索引反射能力有限，若 `alembic check` 在 SQLite 反复提示重建，**只把 `uq_memory_assertion_active_slot` / `uq_memory_summary_active_slot` 加入 `env.py` 的 `include_object` 白名单并注明理由**，不得关闭整表比较。

---

## 3. 11 张表完整设计

通用约定（所有表，下文不再重复）：

| 约定 | 取值 |
|---|---|
| 主键 | `id`，`Uuid(as_uuid=True)`，应用侧 `uuid4`，无 DB 默认（与现有 `UserMemoryFact` 一致） |
| 时间类型 | PG `timestamptz` / SQLite `DATETIME`（`DateTime(timezone=True)`） |
| JSON 类型 | PG `jsonb` / SQLite `JSON`（`kernel.db.types.JSONB`） |
| 时间默认 | `server_default=sa.text("(CURRENT_TIMESTAMP)")`（与 005 一致，两端可执行） |
| 布尔默认 | 模型 `server_default=sa.false()`（PG 出 `false`、SQLite 出 `0`，不得写 `sa.text('0')`，见 005 头注释人工修正 1） |
| 外键 | **只允许模块内**（`memory_*` 互指）；**不得**指向 `attempt_events` 或其他模块表 |
| 软删 | 统一 `deleted_at / deleted_by / delete_reason` 三列，读取恒带 `deleted_at IS NULL` |
| 版本 | 统一 `schema_version INTEGER NOT NULL DEFAULT 1` |

### 3.1 `memory_assertion`（断言主表，● V1 读写）

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | 对外 `assertion_id` |
| `user_id` | uuid / CHAR(32) | N | — | idx | 唯一归属键，仓储强制注入 |
| `space_id` | uuid / CHAR(32) | Y | NULL | idx | 仅来源，不作权限边界（DP-1） |
| `assertion_type` | varchar(16) / VARCHAR(16) | N | — | CHECK A-2 | 契约五值 |
| `origin_type` | varchar(16) / VARCHAR(16) | N | — | CHECK A-3 | 契约三值 |
| `authority_level` | varchar(16) / VARCHAR(16) | N | `'self_report'` | CHECK A-4 | 契约四值；迁移默认 L2 |
| `source_trust` | varchar(24) / VARCHAR(24) | Y | NULL | 无 CHECK（C 组） | L4 需 `external_unverified` |
| `subject_type` | varchar(32) / VARCHAR(32) | N | `'user'` | 无 CHECK（C 组） | `user`/`knowledge_point`/`topic`/`task`… |
| `subject_id` | varchar(128) / VARCHAR(128) | Y | NULL | — | 主体 id 的字符串形式（UUID 转文本） |
| `subject_key` | varchar(200) / VARCHAR(200) | N | — | I3 索引列 | 归一化主体键；legacy 行为内容哈希（§5.2） |
| `predicate` | varchar(120) / VARCHAR(120) | N | — | I3 索引列 | 归一化谓词（C 组受控） |
| `object_value` | text / TEXT | Y | NULL | — | 结构化值（legacy 存 content） |
| `object_type` | varchar(24) / VARCHAR(24) | Y | NULL | 无 CHECK（C 组） | `text`/`number`/`bool`/`enum`/`json` |
| `content` | text / TEXT | N | — | — | 可读叙述（≤4000 由 Pydantic 校验） |
| `fact_type` | varchar(48) / VARCHAR(48) | Y | NULL | — | **旧接口兼容列**：原样保留旧 `fact_type`，V1 响应从这里回读 |
| `normalized_key` | varchar(64) / VARCHAR(64) | Y | NULL | idx | `sha256(subject_type,subject_id,predicate,object_value)`；新写入去重 |
| `confidence` | double precision / FLOAT | N | 0.5 | CHECK A-8 | 未校准的来源可靠度 |
| `confidence_calibrated` | boolean / BOOLEAN | N | false | — | V1 恒 false（契约 A.4） |
| `status` | varchar(16) / VARCHAR(16) | N | `'proposed'` | CHECK A-1 | 契约八值 |
| `valid_from` | timestamptz / DATETIME | N | now | — | 业务有效起点（迁移取近似值） |
| `valid_to` | timestamptz / DATETIME | Y | NULL | CHECK A-9 | NULL = 当前有效 |
| `recorded_at` | timestamptz / DATETIME | N | now | idx | 系统记录时间（= 旧 `created_at`） |
| `updated_at` | timestamptz / DATETIME | N | now | — | 与 `TimestampMixin` 对齐 |
| `version` | integer / INTEGER | N | 1 | CHECK A-10 | 乐观锁；= 最大 `revision_no` |
| `supersedes_id` | uuid / CHAR(32) | Y | NULL | idx | 取代的旧断言 |
| `superseded_by_id` | uuid / CHAR(32) | Y | NULL | idx | 被谁取代 |
| `conflict_group_id` | uuid / CHAR(32) | Y | NULL | idx | 指向 `memory_conflict.id` |
| `derivation_run_id` | uuid / CHAR(32) | Y | NULL | idx | 指向 `memory_derivation_run.id` |
| `review_required` | boolean / BOOLEAN | N | false | idx | 与 status 正交（契约 A.5） |
| `created_by` | varchar(16) / VARCHAR(16) | N | `'user'` | — | user/system/job/model（B 组） |
| `updated_by` | varchar(16) / VARCHAR(16) | Y | NULL | — | 同上 |
| `deleted_at` | timestamptz / DATETIME | Y | NULL | idx | 软删（D-002） |
| `deleted_by` | varchar(16) / VARCHAR(16) | Y | NULL | — | |
| `delete_reason` | varchar(32) / VARCHAR(32) | Y | NULL | — | |
| `legacy_fact_id` | uuid / CHAR(32) | Y | NULL | UNIQUE | 迁移幂等锚（= 旧 `user_memory_facts.id`；切读清理后可删） |
| `embedding` | jsonb / JSON | Y | NULL | — | **V1 预留不实现**（阶段 3A，PG 走 `ix_pg_` 另建） |
| `decay_score` | double precision / FLOAT | Y | NULL | — | **V1 预留不实现** |
| `retention_policy_id` | uuid / CHAR(32) | Y | NULL | — | **V1 预留不实现**（DP-4 确认前无清理） |
| `schema_version` | integer / INTEGER | N | 1 | — | |

**约束与索引**

```sql
-- I3：当前唯一接受槽（方案 A）
CREATE UNIQUE INDEX uq_memory_assertion_active_slot
    ON memory_assertion (user_id, subject_key, predicate)
    WHERE status = 'accepted' AND valid_to IS NULL AND deleted_at IS NULL;

CREATE UNIQUE INDEX uq_memory_assertion_legacy_fact
    ON memory_assertion (legacy_fact_id);                       -- 可空唯一，多 NULL 不冲突

CREATE INDEX ix_memory_assertion_user_status_valid
    ON memory_assertion (user_id, status, valid_to);
CREATE INDEX ix_memory_assertion_user_type_status
    ON memory_assertion (user_id, assertion_type, status);
CREATE INDEX ix_memory_assertion_user_fact_type
    ON memory_assertion (user_id, fact_type, status);   -- 旧接口 fact_type 过滤
CREATE INDEX ix_memory_assertion_user_recorded
    ON memory_assertion (user_id, recorded_at);
CREATE INDEX ix_memory_assertion_user_subject
    ON memory_assertion (user_id, subject_key, predicate);
CREATE INDEX ix_memory_assertion_conflict
    ON memory_assertion (conflict_group_id);
CREATE INDEX ix_memory_assertion_derivation_run
    ON memory_assertion (derivation_run_id);
CREATE INDEX ix_memory_assertion_deleted_at ON memory_assertion (deleted_at);
CREATE INDEX ix_memory_assertion_space_id ON memory_assertion (space_id);
```

> `uq_memory_assertion_legacy_fact` 在 PG/SQLite 都允许多行 NULL，正是「只对迁移行生效」所需。`legacy_fact_id` 不加 FK（旧表可能先被清理）。

### 3.2 `memory_evidence`（证据链，● V1 读写）

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | |
| `assertion_id` | uuid / CHAR(32) | N | — | FK→`memory_assertion.id` ON DELETE CASCADE；idx | 模块内外键 |
| `user_id` | uuid / CHAR(32) | N | — | idx | 冗余归属，防跨账号串读 |
| `source_kind` | varchar(24) / VARCHAR(24) | N | — | CHECK A-5 | 契约四值 |
| `event_id` | uuid / CHAR(32) | Y | NULL | idx（**不建 FK**） | = `attempt_events.attempt_id`；归属由 service 校验 |
| `message_id` | uuid / CHAR(32) | Y | NULL | idx（不建 FK） | `tutor_turns.id`（阶段 2 用户陈述） |
| `session_id` | uuid / CHAR(32) | Y | NULL | idx（不建 FK） | `tutor_sessions.id` |
| `utterance_hash` | varchar(64) / VARCHAR(64) | Y | NULL | — | 与 `message_id` 配对校验 |
| `evidence_role` | varchar(16) / VARCHAR(16) | N | `'supports'` | CHECK A-6 | 契约三值 |
| `relevance_score` | double precision / FLOAT | Y | NULL | CHECK A-11 | 0–1，可空 |
| `quote` | text / TEXT | Y | NULL | — | 原文片段（脱敏后） |
| `quote_start` | integer / INTEGER | Y | NULL | — | 字符区间 |
| `quote_end` | integer / INTEGER | Y | NULL | — | 字符区间 |
| `source_authority` | varchar(16) / VARCHAR(16) | Y | NULL | — | 证据侧权威等级（冗余，便于裁决） |
| `position` | integer / INTEGER | Y | NULL | — | **迁移保序**：旧 `source_event_ids` 数组下标；新写入可空 |
| `status` | varchar(16) / VARCHAR(16) | N | `'valid'` | CHECK B-1 | 内部枚举，不在 MR-3 暴露 |
| `created_at` | timestamptz / DATETIME | N | now | — | |
| `schema_version` | integer / INTEGER | N | 1 | — | |

**约束与索引**

```sql
-- I9：引用自洽（每种来源必须有对应锚点）
ALTER TABLE memory_evidence ADD CONSTRAINT ck_memory_evidence_ref CHECK (
  (source_kind = 'attempt_event' AND event_id IS NOT NULL)
  OR (source_kind = 'user_utterance' AND message_id IS NOT NULL
      AND session_id IS NOT NULL AND utterance_hash IS NOT NULL)
  OR (source_kind IN ('system_observation','ai_extraction')
      AND (event_id IS NOT NULL OR message_id IS NOT NULL))
);

CREATE UNIQUE INDEX uq_memory_evidence_event
    ON memory_evidence (assertion_id, event_id, evidence_role)
    WHERE event_id IS NOT NULL;
CREATE UNIQUE INDEX uq_memory_evidence_message
    ON memory_evidence (assertion_id, message_id, evidence_role)
    WHERE message_id IS NOT NULL;

CREATE INDEX ix_memory_evidence_assertion ON memory_evidence (assertion_id);
CREATE INDEX ix_memory_evidence_user ON memory_evidence (user_id);
CREATE INDEX ix_memory_evidence_event_id ON memory_evidence (event_id);
CREATE INDEX ix_memory_evidence_message_id ON memory_evidence (message_id);
```

> **SQLite 注意**：未开 `PRAGMA foreign_keys`，`ON DELETE CASCADE` 不生效。service 删除断言前必须显式 `DELETE FROM memory_evidence WHERE assertion_id=?`（或依赖软删，不物理删）。测试不得用「删断言后证据自动消失」断言 FK 能力。

### 3.3 `memory_revision`（修订/审计，● V1 双写）

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | |
| `assertion_id` | uuid / CHAR(32) | N | — | FK→`memory_assertion.id`；idx | |
| `revision_no` | integer / INTEGER | N | — | UNIQUE(assertion_id, revision_no)；CHECK ≥1 | 从 1 单调 |
| `change_type` | varchar(16) / VARCHAR(16) | N | — | CHECK B-2 | create/update/supersede/… |
| `snapshot` | jsonb / JSON | N | — | — | 变更后完整断言快照 |
| `change_reason` | text / TEXT | Y | NULL | — | 人/规则/作业必填（service 校验） |
| `changed_by` | varchar(32) / VARCHAR(32) | N | `'system'` | — | user/system/job/model |
| `actor_type` | varchar(16) / VARCHAR(16) | Y | NULL | — | `ctx.actor_type`：user/system/job |
| `request_id` | varchar(64) / VARCHAR(64) | Y | NULL | — | 追溯 |
| `prev_revision_id` | uuid / CHAR(32) | Y | NULL | — | 哈希链（可选） |
| `checksum` | varchar(64) / VARCHAR(64) | Y | NULL | — | sha256(snapshot) |
| `prev_checksum` | varchar(64) / VARCHAR(64) | Y | NULL | — | |
| `created_at` | timestamptz / DATETIME | N | now | idx | |
| `schema_version` | integer / INTEGER | N | 1 | — | |

```sql
CREATE UNIQUE INDEX uq_memory_revision_assertion_no
    ON memory_revision (assertion_id, revision_no);
CREATE INDEX ix_memory_revision_assertion_created
    ON memory_revision (assertion_id, created_at);
```

### 3.4 `memory_entity`（实体，○ V1 预留）

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | |
| `user_id` | uuid / CHAR(32) | N | — | idx | 账号级 |
| `entity_type` | varchar(32) / VARCHAR(32) | N | — | 无 CHECK（C 组） | `knowledge_point`/`topic`/`question`… |
| `canonical_name` | varchar(200) / VARCHAR(200) | N | — | — | 规范名 |
| `normalized_name` | varchar(200) / VARCHAR(200) | N | — | UNIQUE(user_id,entity_type,normalized_name) | 小写去空白/NFKC |
| `aliases` | jsonb / JSON | N | `'[]'` | — | 别名数组 |
| `ontology_version` | varchar(32) / VARCHAR(32) | Y | NULL | — | 本体版本（可重复性） |
| `status` | varchar(16) / VARCHAR(16) | N | `'active'` | CHECK B-3 | active/merged/tombstoned |
| `merged_into_id` | uuid / CHAR(32) | Y | NULL | — | 合并目标 |
| `valid_from` | timestamptz / DATETIME | N | now | — | |
| `valid_to` | timestamptz / DATETIME | Y | NULL | CHECK A-9 | |
| `created_at` | timestamptz / DATETIME | N | now | — | |
| `updated_at` | timestamptz / DATETIME | N | now | — | |
| `schema_version` | integer / INTEGER | N | 1 | — | |

```sql
CREATE UNIQUE INDEX uq_memory_entity_user_type_name
    ON memory_entity (user_id, entity_type, normalized_name);
CREATE INDEX ix_memory_entity_user_type_status
    ON memory_entity (user_id, entity_type, status);
```

### 3.5 `memory_relation`（关系，○ V1 预留）

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | |
| `user_id` | uuid / CHAR(32) | N | — | idx | |
| `from_entity_id` | uuid / CHAR(32) | N | — | FK→`memory_entity.id`；idx | |
| `to_entity_id` | uuid / CHAR(32) | N | — | FK→`memory_entity.id`；idx | |
| `relation_type` | varchar(48) / VARCHAR(48) | N | — | 无 CHECK（C 组） | `prerequisite_of`/`related_to`… |
| `assertion_id` | uuid / CHAR(32) | Y | NULL | FK→`memory_assertion.id`；idx | 关系来源断言（可空=纯派生） |
| `confidence` | double precision / FLOAT | Y | NULL | CHECK A-8 | |
| `source_event_id` | uuid / CHAR(32) | Y | NULL | 不建 FK | 单事件来源 |
| `valid_from` | timestamptz / DATETIME | N | now | — | |
| `valid_to` | timestamptz / DATETIME | Y | NULL | CHECK A-9 | 失效不物理删 |
| `created_at` | timestamptz / DATETIME | N | now | — | |
| `updated_at` | timestamptz / DATETIME | N | now | — | |
| `schema_version` | integer / INTEGER | N | 1 | — | |

```sql
ALTER TABLE memory_relation ADD CONSTRAINT ck_memory_relation_distinct CHECK (
  from_entity_id <> to_entity_id
);
CREATE INDEX ix_memory_relation_user_from ON memory_relation (user_id, from_entity_id);
CREATE INDEX ix_memory_relation_user_to ON memory_relation (user_id, to_entity_id);
CREATE INDEX ix_memory_relation_assertion ON memory_relation (assertion_id);
```

### 3.6 `memory_conflict`（冲突，○ V1 预留，表结构先定）

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | = 断言的 `conflict_group_id` |
| `user_id` | uuid / CHAR(32) | N | — | idx | |
| `kind` | varchar(16) / VARCHAR(16) | N | — | CHECK A-7 | time_varying/fixed |
| `status` | varchar(16) / VARCHAR(16) | N | `'detected'` | CHECK A-7 | detected/conflicting/resolved/superseded |
| `subject_key` | varchar(200) / VARCHAR(200) | N | — | idx | 冲突主体 |
| `predicate` | varchar(120) / VARCHAR(120) | N | — | idx | 冲突谓词 |
| `assertion_ids` | jsonb / JSON | N | `'[]'` | — | 冲突成员（避免第 12 张关联表） |
| `winner_assertion_id` | uuid / CHAR(32) | Y | NULL | — | 裁决胜者 |
| `resolution` | varchar(32) / VARCHAR(32) | Y | NULL | 无 CHECK（C 组） | `user_decision`/`authority`/`valid_from` |
| `resolved_by` | varchar(32) / VARCHAR(32) | Y | NULL | — | user/system |
| `resolution_reason` | text / TEXT | Y | NULL | — | 必填于 resolved（service） |
| `detected_at` | timestamptz / DATETIME | N | now | — | |
| `resolved_at` | timestamptz / DATETIME | Y | NULL | — | |
| `created_at` | timestamptz / DATETIME | N | now | — | |
| `updated_at` | timestamptz / DATETIME | N | now | — | |
| `schema_version` | integer / INTEGER | N | 1 | — | |

```sql
CREATE INDEX ix_memory_conflict_user_status ON memory_conflict (user_id, status);
CREATE INDEX ix_memory_conflict_user_subject
    ON memory_conflict (user_id, subject_key, predicate);
```

### 3.7 `memory_derivation_run`（派生运行台账，◐ 仅迁移作业写）

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | = 断言 `derivation_run_id` |
| `user_id` | uuid / CHAR(32) | N | — | idx | 单用户作业；账号擦除可按它清 |
| `run_type` | varchar(24) / VARCHAR(24) | N | — | CHECK B-4 | extraction/summary/…/legacy_import |
| `trigger_kind` | varchar(16) / VARCHAR(16) | N | `'job'` | CHECK B-5 | user/job/system/migration |
| `status` | varchar(16) / VARCHAR(16) | N | `'pending'` | CHECK B-6 | pending/running/succeeded/failed/dead/dry_run |
| `model_name` | varchar(64) / VARCHAR(64) | Y | NULL | — | 模型身份（可重复性） |
| `model_version` | varchar(32) / VARCHAR(32) | Y | NULL | — | |
| `prompt_version` | varchar(32) / VARCHAR(32) | Y | NULL | — | |
| `prompt_hash` | varchar(64) / VARCHAR(64) | Y | NULL | — | |
| `algorithm_version` | varchar(32) / VARCHAR(32) | Y | NULL | — | 规则/算法版本 |
| `input_scope` | jsonb / JSON | N | `'{}'` | — | 事件范围/知识点/时间窗 |
| `input_as_of` | timestamptz / DATETIME | Y | NULL | — | 契约 `as_of` |
| `input_hash` | varchar(64) / VARCHAR(64) | Y | NULL | — | 重放/幂等 |
| `output_refs` | jsonb / JSON | N | `'[]'` | — | 产出的 assertion/summary/conflict id |
| `produced_count` | integer / INTEGER | N | 0 | — | |
| `rejected_count` | integer / INTEGER | N | 0 | — | |
| `error_code` | varchar(64) / VARCHAR(64) | Y | NULL | — | |
| `error_detail` | text / TEXT | Y | NULL | — | 单条毒数据不阻断游标 |
| `started_at` | timestamptz / DATETIME | Y | NULL | — | |
| `finished_at` | timestamptz / DATETIME | Y | NULL | — | |
| `created_at` | timestamptz / DATETIME | N | now | idx | |
| `updated_at` | timestamptz / DATETIME | N | now | — | |
| `schema_version` | integer / INTEGER | N | 1 | — | |

```sql
CREATE INDEX ix_memory_derivation_run_user_type_created
    ON memory_derivation_run (user_id, run_type, created_at);
CREATE INDEX ix_memory_derivation_run_status ON memory_derivation_run (status);
```

### 3.8 `memory_summary`（摘要，○ V1 预留）

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | 对外 `summary_id` |
| `user_id` | uuid / CHAR(32) | N | — | idx | |
| `tier` | varchar(8) / VARCHAR(8) | N | — | CHECK A-12 | short/mid/long |
| `scope_type` | varchar(24) / VARCHAR(24) | N | — | 无 CHECK（C 组）/idx | user/knowledge_point/topic/period/space |
| `scope_key` | varchar(200) / VARCHAR(200) | N | — | idx | 规范化作用域 |
| `content` | text / TEXT | N | — | — | 摘要正文 |
| `source_assertion_ids` | jsonb / JSON | N | `'[]'` | — | 必非空（service 校验） |
| `source_event_count` | integer / INTEGER | N | 0 | — | |
| `status` | varchar(16) / VARCHAR(16) | N | `'active'` | CHECK A-13 | 契约三值（active/stale/superseded） |
| `generator_version` | varchar(64) / VARCHAR(64) | N | — | — | I11：必须可追溯 |
| `derivation_run_id` | uuid / CHAR(32) | Y | NULL | idx | |
| `token_count` | integer / INTEGER | Y | NULL | — | 预算用 |
| `valid_from` | timestamptz / DATETIME | N | now | — | |
| `valid_to` | timestamptz / DATETIME | Y | NULL | CHECK A-9 | |
| `generated_at` | timestamptz / DATETIME | N | now | — | |
| `recorded_at` | timestamptz / DATETIME | N | now | — | |
| `deleted_at` | timestamptz / DATETIME | Y | NULL | idx | |
| `deleted_by` | varchar(16) / VARCHAR(16) | Y | NULL | — | |
| `delete_reason` | varchar(32) / VARCHAR(32) | Y | NULL | — | |
| `created_at` | timestamptz / DATETIME | N | now | — | |
| `updated_at` | timestamptz / DATETIME | N | now | — | |
| `schema_version` | integer / INTEGER | N | 1 | — | |

```sql
CREATE UNIQUE INDEX uq_memory_summary_active_slot
    ON memory_summary (user_id, tier, scope_type, scope_key)
    WHERE status = 'active' AND valid_to IS NULL AND deleted_at IS NULL;
CREATE INDEX ix_memory_summary_user_tier_status
    ON memory_summary (user_id, tier, status);
CREATE INDEX ix_memory_summary_scope
    ON memory_summary (scope_type, scope_key);
```

> `status` 严格用契约 `active/stale/superseded` 三值，墓碑语义由 `deleted_at` 表达（I8 正交），不得把 `tombstoned` 塞进 status。

### 3.9 `memory_change_feed`（变更流 / outbox，● V1 双写）

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | = `change_id` |
| `user_id` | uuid / CHAR(32) | N | — | UNIQUE(user_id, change_seq) 首列 | |
| `change_seq` | bigint / INTEGER | N | — | CHECK ≥1 | 同一用户严格递增，允许空洞 |
| `kind` | varchar(32) / VARCHAR(32) | N | — | CHECK A-14 | 契约 14 值 |
| `target_type` | varchar(24) / VARCHAR(24) | N | — | CHECK B-7 | assertion/evidence/summary/… |
| `target_id` | uuid / CHAR(32) | Y | NULL | idx | 目标 id |
| `target_version` | integer / INTEGER | Y | NULL | — | 断言的 version |
| `effective_at` | timestamptz / DATETIME | N | now | — | 业务生效时间 |
| `recorded_at` | timestamptz / DATETIME | N | now | idx | 写入时间 |
| `detail` | jsonb / JSON | N | `'{}'` | — | `corrects_event_id` / `message_id` 等 |
| `schema_version` | integer / INTEGER | N | 1 | — | |

```sql
CREATE UNIQUE INDEX uq_memory_change_feed_user_seq
    ON memory_change_feed (user_id, change_seq);
CREATE INDEX ix_memory_change_feed_user_seq
    ON memory_change_feed (user_id, change_seq);
CREATE INDEX ix_memory_change_feed_kind_recorded
    ON memory_change_feed (kind, recorded_at);
CREATE INDEX ix_memory_change_feed_target
    ON memory_change_feed (target_type, target_id);
```

**并发分配 `change_seq`**：写事务内 `SELECT COALESCE(MAX(change_seq),0)+1 FROM memory_change_feed WHERE user_id=:uid`，随后 INSERT；并发由 `uq_memory_change_feed_user_seq` 兜底，撞唯一键则重读重试（与 R4 的修复原则一致，禁止只靠内存比较）。SQLite 写串行化，天然无竞争；PG 下靠唯一索引 + 有界重试。`ChangeCursor` 由 service 编码 `(user_id, change_seq)`，客户端不得解析。

### 3.10 `memory_deletion_log`（删除/擦除日志，○ V1 预留）

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | |
| `user_id` | uuid / CHAR(32) | N | — | idx | |
| `target_type` | varchar(24) / VARCHAR(24) | N | — | CHECK B-8 | event/message/assertion/…/user/space |
| `target_id` | uuid / CHAR(32) | Y | NULL | idx | 账号级擦除可空 |
| `request_kind` | varchar(24) / VARCHAR(24) | N | — | CHECK B-9 | retract/soft_delete/source_deleted/account_erase/retention/correction |
| `requested_by` | varchar(32) / VARCHAR(32) | N | — | — | user/system/admin/job |
| `reason` | varchar(32) / VARCHAR(32) | N | — | CHECK B-10 | user_request/gdpr/retention/error/legal/source_deleted |
| `requested_at` | timestamptz / DATETIME | N | now | idx | |
| `effective_at` | timestamptz / DATETIME | Y | NULL | — | |
| `propagation_status` | varchar(16) / VARCHAR(16) | N | `'pending'` | CHECK B-11 | pending/propagating/applied/verified/failed |
| `scope` | jsonb / JSON | N | `'{}'` | — | 影响范围 |
| `backup_purge_due` | timestamptz / DATETIME | Y | NULL | — | 备份残留（DP-4） |
| `verification_at` | timestamptz / DATETIME | Y | NULL | — | |
| `residual_risk` | text / TEXT | Y | NULL | — | 如实记录残留 |
| `detail` | jsonb / JSON | N | `'{}'` | — | 受影响 id 列表/计数 |
| `created_at` | timestamptz / DATETIME | N | now | — | |
| `schema_version` | integer / INTEGER | N | 1 | — | |

```sql
CREATE INDEX ix_memory_deletion_log_user_requested
    ON memory_deletion_log (user_id, requested_at);
CREATE INDEX ix_memory_deletion_log_status
    ON memory_deletion_log (propagation_status);
```

> **DP-4 红线**：V1 只允许写日志与 `dry_run`，**不实现物理清理**；`backup_purge_due`/`residual_risk` 先留字段。

### 3.11 `memory_job`（作业台账，○ V1 预留）

对齐现有 `curriculum_jobs`（`curriculum/models.py:61-77`）的字段习惯（`status/attempts/last_error/started_at/finished_at`），不引入新队列。

| 字段 | 类型（PG / SQLite） | 空 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|---|
| `id` | uuid / CHAR(32) | N | 应用 uuid4 | PK | |
| `user_id` | uuid / CHAR(32) | Y | NULL | idx | 全局作业可为空 |
| `job_type` | varchar(32) / VARCHAR(32) | N | — | CHECK B-12 | decay/expire/cleanup/rebuild_summary/reindex/backfill/verify_evidence |
| `status` | varchar(16) / VARCHAR(16) | N | `'pending'` | CHECK B-13 | pending/running/succeeded/failed/dead/cancelled/dry_run |
| `priority` | integer / INTEGER | N | 100 | — | 小值优先 |
| `payload` | jsonb / JSON | N | `'{}'` | — | 参数 |
| `dedupe_key` | varchar(128) / VARCHAR(128) | Y | NULL | idx | 去重键（如 user+job_type+day） |
| `attempts` | integer / INTEGER | N | 0 | — | |
| `max_attempts` | integer / INTEGER | N | 5 | — | 超限转 `dead` |
| `run_after` | timestamptz / DATETIME | N | now | idx | 退避/定时 |
| `locked_by` | varchar(64) / VARCHAR(64) | Y | NULL | — | worker 标识 |
| `locked_at` | timestamptz / DATETIME | Y | NULL | — | 防重复领取 |
| `last_error` | text / TEXT | Y | NULL | — | |
| `started_at` | timestamptz / DATETIME | Y | NULL | — | |
| `finished_at` | timestamptz / DATETIME | Y | NULL | — | |
| `created_at` | timestamptz / DATETIME | N | now | — | |
| `updated_at` | timestamptz / DATETIME | N | now | — | |
| `schema_version` | integer / INTEGER | N | 1 | — | |

```sql
CREATE INDEX ix_memory_job_status_run_after ON memory_job (status, run_after);
CREATE INDEX ix_memory_job_user_type ON memory_job (user_id, job_type);
CREATE INDEX ix_memory_job_dedupe ON memory_job (dedupe_key);
```

---

## 4. 枚举与 CHECK 约束清单

### 4.1 A 组：契约枚举（值必须与契约 A.4 逐字一致，**不得增删**）

| 编号 | 列 | 契约出处 | 逐字 SQL |
|---|---|---|---|
| A-1 | `memory_assertion.status` | A.4 断言状态 | `CHECK (status IN ('proposed','accepted','conflicted','superseded','rejected','retracted','archived','deleted'))` |
| A-2 | `memory_assertion.assertion_type` | A.4 其他记忆枚举 | `CHECK (assertion_type IN ('fact','preference','goal','observation','summary'))` |
| A-3 | `memory_assertion.origin_type` | A.4 | `CHECK (origin_type IN ('user_stated','system_observed','ai_inferred'))` |
| A-4 | `memory_assertion.authority_level` | A.4 权威等级（四值） | `CHECK (authority_level IN ('official','verified','self_report','model_inference'))` |
| A-5 | `memory_evidence.source_kind` | A.4 证据来源 | `CHECK (source_kind IN ('attempt_event','user_utterance','system_observation','ai_extraction'))` |
| A-6 | `memory_evidence.evidence_role` | A.4 | `CHECK (evidence_role IN ('supports','contradicts','context'))` |
| A-7 | `memory_conflict.kind` / `.status` | A.4 冲突 | `CHECK (kind IN ('time_varying','fixed'))`；`CHECK (status IN ('detected','conflicting','resolved','superseded'))` |
| A-8 | `confidence` 各列 | A.4（0–1） | `CHECK (confidence >= 0.0 AND confidence <= 1.0)`；可空列写 `CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0))` |
| A-9 | 各表 `valid_to` | A.3 时间字段 | `CHECK (valid_to IS NULL OR valid_to >= valid_from)` |
| A-10 | `memory_assertion.version` | A.8 版本 | `CHECK (version >= 1)` |
| A-11 | `memory_evidence.relevance_score` | MR-3 | `CHECK (relevance_score IS NULL OR (relevance_score >= 0.0 AND relevance_score <= 1.0))` |
| A-12 | `memory_summary.tier` | A.4 记忆层级 | `CHECK (tier IN ('short','mid','long'))` |
| A-13 | `memory_summary.status` | A.5 `SummaryView` | `CHECK (status IN ('active','stale','superseded'))` |
| A-14 | `memory_change_feed.kind` | A.4 `change.kind`（14 值） | `CHECK (kind IN ('event_corrected','event_deleted','message_deleted','events_erased','assertion_created','assertion_accepted','assertion_superseded','assertion_conflicted','assertion_rejected','assertion_retracted','assertion_archived','assertion_deleted','summary_rebuilt','memory_erased'))` |

> 约束命名：Alembic 中一律 `name=op.f("ck_<table>_<suffix>")`，例如 `ck_memory_assertion_status`。模型侧 `CheckConstraint(..., name="status")` 经 `Base` 命名约定同样生成该名，保证 `create_all` 与迁移一致。

### 4.2 B 组：模块内部枚举（本设计定义，**不跨模块**，改动不受契约约束但需迁移）

| 编号 | 列 | 取值 |
|---|---|---|
| B-1 | `memory_evidence.status` | `valid` / `retracted` / `tombstoned` |
| B-2 | `memory_revision.change_type` | `create` / `update` / `supersede` / `merge` / `split` / `retract` / `archive` / `restore` / `delete` / `conflict` |
| B-3 | `memory_entity.status` | `active` / `merged` / `tombstoned` |
| B-4 | `memory_derivation_run.run_type` | `extraction` / `consolidation` / `summary` / `conflict_judge` / `embedding` / `legacy_import` / `decay` / `cleanup` |
| B-5 | `memory_derivation_run.trigger_kind` | `user` / `job` / `system` / `migration` |
| B-6 | `memory_derivation_run.status` | `pending` / `running` / `succeeded` / `failed` / `dead` / `dry_run` |
| B-7 | `memory_change_feed.target_type` | `assertion` / `evidence` / `summary` / `entity` / `relation` / `conflict` / `memory` / `event` / `message` |
| B-8 | `memory_deletion_log.target_type` | `event` / `message` / `assertion` / `evidence` / `summary` / `entity` / `relation` / `memory` / `user` / `space` |
| B-9 | `memory_deletion_log.request_kind` | `retract` / `soft_delete` / `source_deleted` / `account_erase` / `retention` / `correction` |
| B-10 | `memory_deletion_log.reason` | `user_request` / `gdpr` / `retention` / `error` / `legal` / `source_deleted` |
| B-11 | `memory_deletion_log.propagation_status` | `pending` / `propagating` / `applied` / `verified` / `failed` |
| B-12 | `memory_job.job_type` | `decay` / `expire` / `cleanup` / `rebuild_summary` / `reindex` / `backfill` / `verify_evidence` |
| B-13 | `memory_job.status` | `pending` / `running` / `succeeded` / `failed` / `dead` / `cancelled` / `dry_run` |

SQL 形式统一为 `CHECK (<col> IN (...))`；`B-2` 的 `delete` 仅用于「软删事件」，与 `status='deleted'`（物理删除后无行）不是同一件事。

### 4.3 C 组：受控词表（**不建参考表、不加 CHECK**，落为代码常量）

| 词表 | 取值来源（代码常量） | 为什么不用 CHECK / 参考表 |
|---|---|---|
| `memory_assertion.fact_type` | 沿用 `memory/models.py:47-55` 的 `MEMORY_FACT_TYPES`（preference/goal/habit/constraint/difficulty/style/other） | 旧接口是**开放 slug**（`schemas.py:17` 正则），收紧为 CHECK 会破坏兼容；且 7 值本身就超出契约 `assertion_type` 的 5 值 |
| `memory_assertion.predicate` | 新增 `memory/vocabulary.py` 常量（如 `prefers`/`aims_for`/`has_habit`/`constrained_by`/`difficulty_in`/`learning_style`/`noted`） | 谓词会随业务扩展，CHECK 需要每次迁移；代码常量 + `normalized_key` 去重更稳。**不新增第 12 张 `memory_vocabulary` 参考表**（超出 11 表范围） |
| `memory_assertion.subject_type` | 常量 `user`/`knowledge_point`/`topic`/`task`/`conversation` | 契约未枚举 subject_type（A.5 只说 `{type,id}`），不擅自定义跨模块口径 |
| `memory_assertion.object_type` | 常量 `text`/`number`/`bool`/`enum`/`json` | 同上 |
| `memory_assertion.source_trust` | 常量 `internal_verified`/`internal_unverified`/`external_unverified`（仅 `external_unverified` 由契约 L4 明示） | 其余两值是本设计补充，需主 Agent 复核（§9 决策点 3） |
| `memory_entity.entity_type` / `memory_relation.relation_type` | 阶段 2 本体常量 | 实体/关系 V1 不写，先不锁死 |
| `memory_summary.scope_type` | 常量 `user`/`knowledge_point`/`topic`/`period`/`space` | 契约 `SummaryView.scope` 未枚举 |

**代码常量的落点**：`backend/app/modules/memory/vocabulary.py`（阶段 2 新建），只导出 `tuple[str, ...]` 与映射函数；**不得**在 `models.py` 里写业务规则。历史枚举（`MEMORY_FACT_STATUSES`）保留到切读完成，随后删除（阶段 2 代码任务，不在本文件范围）。

---

## 5. 历史数据迁移映射

### 5.1 列级映射（`user_memory_facts` → `memory_assertion`）

| 旧列 | 新列 | 规则 |
|---|---|---|
| `id` | `id` | **直拷**（对外 `assertion_id` 不变，前端/测试零改动） |
| `user_id` | `user_id` | 直拷 |
| `space_id` | `space_id` | 直拷（仅来源） |
| `fact_type` | `fact_type` | 直拷（旧接口兼容列，原样返回） |
| `content` | `content` 与 `object_value` | 两列同值；`object_type='text'` |
| `confidence` | `confidence` | 直拷；`confidence_calibrated=false` |
| `schema_version` | `schema_version` | 直拷 |
| `created_at` | `recorded_at` | **直拷** |
| `created_at` | `valid_from` | **近似值**：取该断言所有证据事件的最小 `created_at`；证据事件查不到（历史脏数据）时回退 `created_at` |
| `updated_at` | `updated_at` | 直拷；若 `status='archived'` 且 `valid_to IS NULL`，同时置 `valid_to = updated_at`（近似归档时刻） |
| `status='active'` | `status='accepted'` | 契约遗留别名（A.4） |
| `status='archived'` | `status='archived'` | 同名直映 |
| `source_event_ids`（JSONB 字符串数组） | `memory_evidence` 多行 | 每个 id 一行：`source_kind='attempt_event'`、`evidence_role='supports'`、`status='valid'`、`event_id=id`、**`position=数组下标`**（保序） |
| 空数组 `[]` | **不建证据行**；断言降级为 `status='proposed'`、`origin_type='ai_inferred'`、`authority_level='model_inference'`、`review_required=true` | 现有 service 已拦空数组（`service.py:141-147`），但 DDL 无兜底（R5），异常行只能这样处置；见 §5.3 |
| — | `assertion_type` | 见 §5.2 映射表 |
| — | `origin_type` | 默认 `system_observed`（证据来自作答事件） |
| — | `authority_level` | 默认 `self_report`（L2，任务书指定） |
| — | `subject_type` | `'user'` |
| — | `subject_id` | `str(user_id)` |
| — | `subject_key` | `'legacy:' + sha256(fact_type, content, sorted(source_event_ids))[:32]`（见 §5.2） |
| — | `predicate` | `'legacy:' + fact_type` |
| — | `created_by` | `'system'`（迁移作业） |
| — | `legacy_fact_id` | `= 旧 id`（幂等锚 + 回滚定位） |
| — | `derivation_run_id` | 指向本次 `legacy_import` 的 `memory_derivation_run.id` |
| — | `version` / `revision_no` | `1`；同时写 1 条 `memory_revision(change_type='create')` |
| — | `embedding`/`decay_score`/`retention_policy_id` | `NULL`（V1 预留） |

> **优先级**：空数组行（§5.1 第 14 行）优先于 `status` 映射——即便旧行是 `active`，只要证据为空就落 `proposed`，不得落 `accepted`（否则违反 I1、I9）。

### 5.2 `fact_type` → `assertion_type` + `predicate` 映射

| 旧 `fact_type` | 新 `assertion_type` | 新 `predicate`（新写入用） | 说明 |
|---|---|---|---|
| `preference` | `preference` | `prefers` | |
| `goal` | `goal` | `aims_for` | |
| `habit` | `observation` | `has_habit` | 契约无 habit 类型，归为观察 |
| `constraint` | `fact` | `constrained_by` | 客观约束 |
| `difficulty` | `observation` | `difficulty_in` | |
| `style` | `observation` | `learning_style` | |
| `other` | `fact` | `noted` | 兜底 |
| 未知 slug（旧库有自由 slug） | `fact` | `legacy:<原 slug>` | 不丢信息；`fact_type` 列仍原样保留 |

**`subject_key` 为什么必须带内容与证据哈希**：I3 的唯一键是 `(user_id, subject_key, predicate)`。旧模型允许「同账号 + 同 `fact_type` + 同 `content` + 不同证据集合」并存（`test_memory.py:289` 明确断言），若把 `subject_key` 固定为 `'user'`，回填时多条 `preference` 会互抢唯一槽。故迁移行统一用旧幂等身份（`fact_type + content + 证据集合`）做哈希：

```
subject_key = 'legacy:' + sha256(fact_type ‖ '\x00' ‖ content ‖ '\x00' ‖ ','.join(sorted(event_ids)))[:32]
predicate   = 'legacy:' + fact_type
```

这样回填**天然无冲突**（与旧 service 的幂等判定同构），且 I3 在未来新写入路径上仍是真实语义。代价：迁移行的 `subject_key` 不可读（`content` 仍可读），`predicate` 只保留粗分类；阶段 3B 若做语义归一，再产生新版本断言（`supersede`），不原地改。

### 5.3 四步迁移与回滚点

> 每一步都是**独立可停**的；任一步失败都能回到上一步的可运行状态。

| 步骤 | 动作 | 写路径 | 读路径 | 可回滚点 |
|---|---|---|---|---|
| 0 预检 | `alembic heads` 唯一；备份 DB；`SELECT count(*), count(*) FILTER (WHERE status='archived')`；空数组行计数 | — | 旧 | 无需回滚（只读） |
| 1 加列/新表 | 执行 `012`（只建 11 表 + 索引）；模型同步声明 | 旧（`MEMORY_WRITE_MODE=legacy`） | 旧 | `alembic downgrade -1` 直接删表；旧表未动，无损 |
| 2 双写 | 同一事务写旧表 + `memory_assertion/evidence/revision/change_feed`；`legacy_fact_id` 建立映射 | 双写（`dual`） | 旧 | 开关回 `legacy`；新表残留不影响旧路径（可留作后续回填，或按 `legacy_fact_id` 清理） |
| 3 回填 | 幂等批处理（`--batch 500 --dry-run`）：按 `legacy_fact_id` upsert，跳过已双写的行；写 1 条 `memory_derivation_run(run_type='legacy_import')`；**不发** `change_feed` | 双写继续 | 旧 | `DELETE FROM memory_assertion WHERE derivation_run_id=<import_run> AND legacy_fact_id IS NOT NULL`（级联证据/修订需 service 显式删），随后 `memory_derivation_run` 置 `failed`；双写行保留 |
| 4 切读 | `MEMORY_READ_FROM=assertion`：4 个接口改读新表；旧表只写不读 | 双写（或 `new_only` + 旧表镜像） | 新 | 开关回 `legacy`；因双写仍在，旧表数据不落后，切换零丢失 |
| 5 清理（阶段 2 后续迁移，不在 012） | 删除旧表/兼容列前先确认消费方为 0；`013` 才允许 drop | 新 | 新 | 保留 1 个发布周期的旧表快照备份 |

**双写事务纪律**：新表写入失败必须回滚整个请求（不得「旧成功、新失败」），否则 I3/I5 会漂移；`change_feed` 的 `assertion_created` 只在**新写入**产生，回填不产生（避免迁移期洪峰；且契约尚未生效、无消费方）。

**回填的 dry-run 输出**（必须进入阶段报告）：总行数、可映射数、空数组数、证据总数、预计新断言数、预计冲突数（应为 0）、耗时。

---

## 6. 迁移文件规划（只写计划，不创建文件）

### 6.1 文件与命名

| 项 | 方案 |
|---|---|
| 文件名 | `backend/alembic/versions/012_memory_assertion_core.py` |
| `revision` | `"012_memory_assertion_core"`（与文件名前缀一致，沿用 001–011 惯例） |
| `down_revision` | `"011_merge_calibration_tutor"`（当前唯一 head，实读 011 文件） |
| 冲突规避 | 认知模块若同时申请 012：以 `docs/architecture/shared-resource-ledger.md` 登记先后为准，后提交者改名为 `013_memory_assertion_core`（`revision` 同步改名），**不得复用 revision id**；若已分叉，由后合入者新增 `0xx_merge_memory_cognitive`（`down_revision` 为 tuple），不改他人迁移 |
| Head 唯一性 | 合入前 `uv run alembic heads` 必须恰好 1 行；合入后 CI 必须再断言一次 |
| 历史教训 | 仓库已有两条 `008_*`、两条 `009_*` 前缀（靠 011 merge 收束），本文件要求 slug 全局唯一、不复用数字前缀 |

> 迁移是共享资源：按契约 A.12，子 Agent 不得直接提交；由主 Agent 先登记 `shared-resource-ledger.md`，再落文件。

### 6.2 `upgrade()` 分段

```text
upgrade()  # 012_memory_assertion_core
├─ 1. _create_assertion()
│     create_table memory_assertion（全部列 + A 组 CHECK + A-9/A-10）
│     create_index（按 §3.1 全部索引，含 fact_type 兼容索引）
│     create_index uq_memory_assertion_active_slot（partial, pg_where + sqlite_where）
│     create_index uq_memory_assertion_legacy_fact（unique, 可空）
├─ 2. _create_evidence()
│     create_table memory_evidence（FK→memory_assertion, ON DELETE CASCADE）
│     ck_memory_evidence_ref / A-5 / A-6 / A-11 / B-1
│     create_index ×2 partial unique（event / message）+ 普通索引 ×4
├─ 3. _create_revision()   # UNIQUE(assertion_id, revision_no) + 2 索引
├─ 4. _create_entity()     # UNIQUE(user_id, entity_type, normalized_name) + 2 索引
├─ 5. _create_relation()   # 2 个 FK→memory_entity + ck_distinct + 3 索引
├─ 6. _create_conflict()   # A-7 + 2 索引
├─ 7. _create_summary()    # A-12/A-13 + uq_memory_summary_active_slot(partial) + 2 索引
├─ 8. _create_derivation_run()  # B-4/5/6 + 2 索引
├─ 9. _create_change_feed()     # A-14/B-7 + uq_memory_change_feed_user_seq + 3 索引
├─ 10. _create_deletion_log()   # B-8/9/10/11 + 2 索引
└─ 11. _create_job()            # B-12/B-13 + 3 索引
```

**执行顺序依赖**：`memory_assertion` 必须最先（证据/修订/关系/摘要引用它）；`memory_entity` 先于 `memory_relation`。不建跨模块 FK，因此不依赖 `attempt_events` / `tutor_turns` 的建表顺序。

**可移植性要点**（逐条对照现有迁移的人工修正约定）：

1. JSON 列统一用 `JSONB = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")`，不得写 `postgresql.JSONB(astext_type=Text())`（005 头注释人工修正 3）。
2. 布尔默认 `server_default=sa.false()`，禁止 `sa.text("0")`（005 人工修正 1）。
3. 时间默认 `sa.text("(CURRENT_TIMESTAMP)")`。
4. 部分索引用 `postgresql_where` + `sqlite_where` 双写，不用裸 `op.execute`（便于 autogenerate 对比 PG）。
5. 新表为空，索引直接 `CREATE INDEX` 即可，**不需要** `CONCURRENTLY`；不需要 `batch_alter_table`（本迁移不改旧表）。
6. 不在迁移里写业务 SQL / 回填（回填是步骤 3 的独立命令，见 §5.3）。
7. 所有 CHECK/FK/索引名显式命名，满足 `Base` 命名约定，避免 `create_all` 与迁移名不一致。

### 6.3 `downgrade()` 分段

```text
downgrade()  # 012 对称回滚，只删本迁移对象
├─ drop_index uq_memory_assertion_active_slot / uq_memory_summary_active_slot
│  / uq_memory_evidence_event / uq_memory_evidence_message（显式删，PG 更清晰）
├─ drop_table memory_job
├─ drop_table memory_deletion_log
├─ drop_table memory_change_feed
├─ drop_table memory_derivation_run
├─ drop_table memory_summary
├─ drop_table memory_conflict
├─ drop_table memory_relation      # 先于 memory_entity
├─ drop_table memory_entity
├─ drop_table memory_revision
├─ drop_table memory_evidence
└─ drop_table memory_assertion     # 最后
```

- 旧表 `user_memory_facts` **完全不碰**，downgrade 后系统回到 011 的可用状态；双写期间产生的新表数据随表删除（属于预期，切读前必须完成验证）。
- SQLite 下 `drop_table` 自动带走表内索引；显式 drop 仅对 PG 有意义，但两端执行均安全（用 `IF EXISTS` 语义由 Alembic 的 `op.drop_index(..., if_exists=True)` 提供，若版本不支持则按方言分支）。

### 6.4 SQLite 与 PG 双跑要求

| 检查 | 命令 / 判据 |
|---|---|
| SQLite 升级 | 临时库 `sqlite+aiosqlite:///./_mig012.db` → `uv run alembic upgrade head` 成功；`alembic downgrade -1` 成功；再 `upgrade head` 成功（对称性） |
| PG 升级 | `APP_DATABASE_URL=postgresql+asyncpg://...`（`env.py` 优先读它，其次 `ALEMBIC_DATABASE_URL`）同三步；额外用 `\d memory_assertion` 与 `SELECT indexdef FROM pg_indexes` 确认 partial unique 谓词存在 |
| 结构一致 | 两端 `uv run alembic check` 无 diff（SQLite 若因部分索引反射能力报差异，仅按 §2.3 的白名单处理，不关全局比较） |
| 测试路径 | `uv run pytest tests/modules/test_memory.py -q`（现有 18 条）在 `create_all` 路径下必须全过，证明模型声明与迁移 DDL 等价 |
| 证据不被外键误伤 | SQLite 下验证「删断言不级联」是已知行为，测试不得依赖 FK；service 显式清理路径需单测覆盖 |
| 并发 I3 | 新增测试：两个并发事务同时插入同 `(user_id, subject_key, predicate)` 的 accepted 行，必须恰好 1 行成功、另 1 行收到唯一键冲突并可重读为 200 |

---

## 7. 与现有 4 个接口的兼容性影响

### 7.1 枚举映射（契约 A.4 遗留别名）

| API 表面值（保持原样） | 存储规范值 | 方向 |
|---|---|---|
| `active` | `accepted` | 请求 → 存储；响应 ← 存储 |
| `archived` | `archived` | 同名 |
| 其他（`proposed` 等） | 不出现在旧接口 | 旧接口只接受 `active/archived`；非法值仍 422 `invalid_status`（`service.py:255-260`） |

### 7.2 逐接口影响

| 接口 | 行为变化 | 保持不变的兼容契约 |
|---|---|---|
| `POST /facts` | 写 `memory_assertion(status='accepted', fact_type=原值, assertion_type=映射值, predicate='legacy:'+fact_type, subject_key=哈希身份, legacy_fact_id=NULL)` + N 行证据 + 1 条 revision + 1 条 `assertion_created` | **201**（新建）/ **200**（幂等重放）；响应字段与类型完全不变；`evidence_required` 422 语义不变；归属 404 不变 |
| `GET /facts` | `status=active` 查询条件改为 `status='accepted' AND valid_to IS NULL AND deleted_at IS NULL`；`archived` 改为 `status='archived'`；排序 `recorded_at DESC, id DESC` | 响应 `status` 反向映射为 `active/archived`；`total/limit/offset` 语义不变；`fact_type` 过滤仍走兼容列 |
| `POST /facts/{id}/archive` | `accepted→archived`，同事务写 `valid_to=now()`（仅首次）、revision(`archive`)、change_feed(`assertion_archived`)；已归档直接返回 | 幂等（重复调用 200）；他人 404；响应 `status='archived'` |
| `GET /facts/{id}/sources` | 从 `memory_evidence` 取 `event_id`（`position` 升序，缺省按事件 `created_at`），再走既有 `ATTEMPT_EVENTS_READ` 投影 | 响应结构 `{fact_id, source_event_ids, events}` 不变；证据顺序与旧数组顺序一致（`position` 保序） |

### 7.3 幂等与并发（R4 修复）

- **幂等键**：`(user_id, subject_key, predicate)` 中的 `subject_key` 对旧接口写入 = `sha256(fact_type, content, sorted(event_ids))`，与旧 service 的「fact_type + content + 证据集合」判定同构。
- **重复提交**：先按 `subject_key` 查 accepted 行 → 命中即 200 返回旧行；未命中 INSERT，若并发撞 `uq_memory_assertion_active_slot`，捕获 `IntegrityError` 后重读 → 200。**不再依赖 Python 全表比较**。
- **归档后重提**：`archived` 不占 I3 槽位，重新 POST 会新建 accepted（与旧行为一致：旧逻辑只查 `status='active'`，归档后可重建）。

### 7.4 `source_event_ids` 响应字段的保留方式

- 不新建响应字段，**继续从证据表投影**：`ORDER BY position ASC, created_at ASC`，取 `event_id` 列表；旧数据 `position` 来自原数组下标（§5.1），保证顺序一致。
- 阶段 2 新增证据来源（`user_utterance` 等）时，旧接口仍只投影 `source_kind='attempt_event'` 的行，避免破坏 `list[UUID]` 类型。

### 7.5 响应模型不变

`MemoryFactOut` / `MemoryFactListOut` / `MemoryFactSourcesOut` / `MemorySourceEventOut`（`memory/schemas.py:47-83`）**零字段变更**；新增的 `version`/`authority_level` 等仅在新接口（阶段 2+）暴露，不在本次兼容面内。

---

## 8. 风险与未决问题

| # | 风险 | 等级 | 现状 / 缓解 |
|---|---|---|---|
| R-1 | **任务书 7.3 / I1–I11 原文未落盘**，字段集合与不变式表述可能与任务书有偏差 | 高 | 已在文档头声明依据；文末决策点 1 要求主 Agent 用任务书逐条校对后回填 |
| R-2 | **中文分词**：PG 未验证 `zhparser`/`pg_jieba`，SQLite 无 FTS 中文能力 | 中（阶段 3A） | 本阶段不设计任何依赖分词的列/索引；`predicate`/`subject_key` 是确定性归一化，不做中文切词；检索阶段再实测 |
| R-3 | **部分唯一索引在 SQLite**：需 ≥3.8；Alembic 反射能力弱，可能让 `alembic check` 误报 | 中 | 方案 A + 双 `where` 声明；SQLite 白名单只限两条索引；启动脚本记录 `sqlite_version()` |
| R-4 | **JSONB 兼容**：SQLite 存 TEXT，V1 不做 JSON 内查询；`source_assertion_ids` 非空、`aliases` 合法性无法在 SQLite CHECK | 中 | 全部 JSON 校验放 service；不在 SQL 里用 `json_each`/`json_array_length` |
| R-5 | **历史数据量未知**：回填时长与锁窗口不可预估 | 中高 | 先 `count` 预检；批处理 500/批、可 `--dry-run`；PG 回填避免长事务；阶段报告给出实测耗时 |
| R-6 | **旧脏数据**：空 `source_event_ids`、悬空 `event_id`、同一内容多证据并存 | 中 | 空数组降级 `proposed` 并 `review_required`；悬空 id 仍建证据行（不建 FK）但标记 `status='retracted'`？→ 见决策点 4；同内容多证据由 §5.2 哈希键天然区分 |
| R-7 | **I3 语义收紧**：`deleted_at IS NULL` 是 I3 原文的严格超集 | 低 | 决策点 2 确认；若需逐字一致则去掉该条件 |
| R-8 | **SQLite 外键不生效**：`ON DELETE CASCADE` 在测试/本地无效 | 中 | service 显式删除证据/修订；文档写明测试不得依赖 FK；PG 生产环境有 FK 兜底 |
| R-9 | **迁移编号抢占**（认知模块同期提交 012） | 中 | 先查 `alembic heads` + 共享资源登记簿；后合入者改名/加 merge revision |
| R-10 | **`change_seq` 并发分配**在 PG 高并发下可能重试 | 低 | 唯一索引 + 有界重试；SQLite 串行写；若成为热点再改全局序列（需改契约游标语义，属阶段 4） |
| R-11 | **`predicate` 开放词表**导致跨模块过滤质量差 | 中（阶段 3B） | 代码常量 + 语义归一化后续版本；不在本阶段建参考表 |
| R-12 | **V1 预留表长期空置**（entity/relation/conflict/summary/job） | 低 | 明确标注 ○；阶段 3B 若决定不做，由主 Agent 决策是否删表（新增迁移），不在 012 回滚 |

---

## 9. 需主 Agent 复核的决策点

1. **任务书 7.3 与 I1–I11 原文校对**：本文件的字段集合与不变式表述取自契约 + 调研 08 §5（任务书正文未落盘）。请用任务书 7.3/不变式章节逐条比对，若字段名/默认值/编号有出入，以任务书为准并在本文修订（不得静默改代码）。
2. **I3 唯一谓词是否包含 `deleted_at IS NULL`**：本设计采用「accepted + valid_to IS NULL + deleted_at IS NULL」的严格超集，避免软删行永久占槽；若要求逐字等于任务书，则去掉 `deleted_at` 条件，但需接受「删除后无法重建同名断言」。
3. **迁移默认权威/来源组合**：`authority_level='self_report'(L2)` 是任务书指定，但证据来自 `attempt_events`，本设计把 `origin_type` 默认设为 `system_observed`。是否应改为 `origin_type='user_stated'`（内容经用户提交）或 `authority_level='verified'`（证据可核验）？三者语义不同，需拍板。
4. **空数组/悬空证据的旧数据处置**：本设计把空证据旧行降级为 `proposed + review_required`；悬空 `event_id` 仍建证据行（不建 FK）。是否改为「证据行 `status='retracted'` + 断言 `review_required`」或「直接列入隔离清单不发断言」？
5. **变更流的两项口径**：① 回填是否写 `memory_change_feed`——本计划**不写**（避免迁移期洪峰，且契约尚未生效、认知侧无消费方），若认知侧要求「切读前变更流完整」则改为回填后统一补发 `assertion_created`；② `change_seq` 作用域——本设计采用「per-user 单调」+ `UNIQUE(user_id, change_seq)`、`ChangeCursor` 由 service 编码，若认知侧期望全局单调或 `feed_watermark` 跨用户可比，需在本阶段改为全局序列（会改变游标实现）。
6. **是否给 `user_memory_facts` 加反向指针**：本设计仅在新表 `memory_assertion.legacy_fact_id` 上做单边映射，012 不 ALTER 旧表（downgrade 最干净）。若运维希望在旧表直接看到 `assertion_id`，需增加一个可空列（SQLite 需 `batch_alter_table`）。

---

## 10. 主 Agent 复核裁决（2026-12-10）

| # | 决策 | 依据 |
|---|---|---|
| 1 | 接受本文字段集合；阶段 2 落模型时**以任务书 7.3 与 I1–I11 原文逐条对照**，字段名/默认值/编号有出入以任务书为准，修订记录写入阶段 2 报告 | 任务书 7.3 为设计蓝本 |
| 2 | 采用方案 A（部分唯一索引），**保留 `deleted_at IS NULL`** 作为 I3 的严格超集；理由：避免软删行永久占槽，且不违反「至多 1 条 accepted 且当前有效」 | I3 语义 + 删除可重建 |
| 3 | 迁移默认组合按任务书：`authority_level='self_report'(L2)`、`origin_type='system_observed'`、`confidence=0.5`；标注「待产品确认」，阶段 2 不擅自改写 | 任务书 7.3 原文 |
| 4 | 空 `source_event_ids` 旧行 → `proposed + review_required=true`，迁移报告输出计数；悬空 `event_id` → 建证据行、断言置 `review_required=true`，不静默丢弃、不伪造证据 | 任务书「禁止悄悄丢弃」 |
| 5 | 回填**不写** `memory_change_feed`；`change_seq` 改为**全局单调**（单序列、允许空洞），`UNIQUE(change_seq)`，便于 MR-5 跨用户拉取；per-user 过滤在查询侧实现 | A.3/A.5「同一变更流内严格递增」+ MR-5 跨用户 |
| 6 | 012 **不 ALTER** `user_memory_facts`，仅在 `memory_assertion.legacy_fact_id` 做单边映射；旧接口读路径切换在阶段 2 末尾完成 | 迁移可回滚、兼容性最小 |
