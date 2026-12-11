# cognitive 模块内部接口约定（子代理必须遵守）

> 本文件是**内部**约定，不是跨模块契约。跨模块契约见 `contracts.py`。
> 所有子代理写代码前必须先读本文件 + `enums.py` + `contracts.py` + `models.py` + `ids.py`。

## 已存在且**不得修改**的文件（主 Agent 所有）

| 文件 | 内容 |
|---|---|
| `enums.py` | 全部枚举唯一口径（InferenceTaskType / ResultKind / InferenceStatus / OutputMode / EvidenceStage / AbstainReason / CalibrationStatus / RecomputeState / CaveatCode / allowed_transition / EVIDENCE_STAGE_BOUNDS） |
| `ids.py` | `canonical_json` / `scope_hash` / `inference_key` / `series_key` / `encode_event_cursor` / `decode_event_cursor` / `encode_change_cursor` / `decode_change_cursor` / `CursorError` / `CanonicalJSONError` |
| `contracts.py` | `ModelIdentity` / `InferenceSubject` / `ScopeSpec` / `EvidenceRefModel` / `EvidenceSufficiency` / `CalibrationInfo` / `InferenceUncertainty` / `NumericInterval` / `MinutesInterval` / `ProbabilityPrediction` / `DurationPrediction` / `PatternFinding` / `ChangeDetection` / `ValueUnion` / `InferenceRecordCreate` / `InferenceRecord` / `InferencePage` / `InferenceReadService` / `InferenceStatusService` |
| `models.py` | `InferenceLedger` / `InferenceStatusEvent` / `InferenceEvidenceLink` / `CognitiveConsumerState` |
| `alembic/versions/012_cognitive_ledger.py` | 四张表的迁移（已 `alembic heads` 验证唯一 head = 012） |

## 你要写的文件（按分配，**不要越界**）

### A. `repository.py`（主 Agent 写）

对外 API（其他文件只准用这些）：

```python
class InferenceLedgerRepository:
    def __init__(self, db: Database) -> None: ...

    async def insert(
        self, ctx: RequestContext, record: InferenceRecordCreate
    ) -> tuple[InferenceRecord, bool]:
        """幂等写入。返回 (record, created)。created=False 表示命中已有 inference_key。

        并发安全：用 SQLAlchemy 的 on_conflict_do_nothing（SQLite/PG 通用写法
        用 try/except IntegrityError 兜底），冲突后按 inference_key 重查。
        """

    async def get(
        self, ctx: RequestContext, inference_id: UUID
    ) -> InferenceRecord | None:
        """按 id 读；非本人或已软删返回 None（不泄露存在性）。"""

    async def list(
        self, ctx: RequestContext, *, task_type, subject_type, subject_id,
        status_in, computed_after, computed_before, cursor, limit
    ) -> InferencePage: ...

    async def find_by_events(
        self, ctx: RequestContext, event_ids: Sequence[UUID]
    ) -> tuple[InferenceRecord, ...]: ...

    async def transition(
        self, ctx: RequestContext, inference_id: UUID, *, to_status: InferenceStatus,
        reason: str | None, actor_type: str = "system"
    ) -> InferenceRecord:
        """状态迁移；非法迁移抛 Conflict；同时追加 InferenceStatusEvent。"""

    async def soft_delete(
        self, ctx: RequestContext, inference_id: UUID, *, deleted_by: str, reason: str
    ) -> InferenceRecord: ...

    async def set_recompute(
        self, ctx: RequestContext, inference_id: UUID, *, state: RecomputeState, reason: str | None
    ) -> InferenceRecord: ...
```

### B. `features.py`（子代理 features 写）

```python
def derive_evidence_stage(effective_n: float) -> EvidenceStage:
    """按 EVIDENCE_STAGE_BOUNDS 判定 S0-S4。"""

def count_effective_evidence(events: Sequence[EventView]) -> tuple[int, float]:
    """返回 (n 条数, effective_n 权重和)。只有 E1/E4/E5 计入。"""

@dataclass(frozen=True, slots=True)
class EventView:
    """事件只读投影（认知侧自建，不依赖 attempts 内部实现）。"""
    event_id: UUID
    question_id: UUID
    knowledge_point_id: UUID | None
    evidence_type: str
    is_correct: bool
    hint_level: str
    duration_ms: int | None
    is_retest: bool
    created_at: datetime
    corrects_attempt_id: UUID | None

def derive_task_features(...) -> TaskFeatureBundle: ...
```

### C. `censoring.py`（子代理 features 写）

```python
def derive_censoring(
    *, due_at: datetime | None, completed_at: datetime | None,
    status: str, created_at: datetime | None, as_of: datetime,
) -> CensoringResult:
    """DP-9 删失派生。规则见 docs/cognitive/audit/02-data-quality.md §6。

    返回 CensoringResult(censored: bool | None, observed_hours: float | None,
                        censoring_version: str = "censor-v1",
                        available: bool)
    当 due_at 或 created_at 为 None 时 available=False。
    """
```

### D. `algorithms/task_completion.py`（子代理 algorithms 写）

```python
ALGORITHM_VERSION = "task-completion-v1"
MODEL_NAME = "cognitive_task_completion"
FEATURE_VERSION = "tc-features-v1"

def predict(
    *, features: TaskFeatureBundle, prior_rate: float | None,
    as_of: datetime, min_required: int,
) -> InferenceRecordCreate:
    """纯 Python 逻辑回归（权重硬编码在 WEIGHTS 常量，附来源说明）。

    无 sklearn、无 numpy。区间用 Beta 后验或正态近似，必须给 level。
    证据不足时返回 output_mode=abstained + abstain_reason。
    """
```

### E. `algorithms/behavior_pattern.py`（子代理 algorithms 写）

```python
ALGORITHM_VERSION = "behavior-pattern-v1"
MODEL_NAME = "cognitive_behavior_pattern"
FEATURE_VERSION = "bp-features-v1"

def discover(
    *, events: Sequence[EventView], as_of: datetime,
    min_support: int = 5,
) -> tuple[InferenceRecordCreate, ...]:
    """按 (时段桶/星期/连续失败/提示依赖) 四维发现规律。

    每条必须带 descriptive_not_causal + not_authoritative_mastery。
    support_n < min_support 的维度不输出（或 pattern_state=candidate）。
    区间用 Wilson 或 Beta 区间，纯 Python。
    """
```

### F. `schemas.py` + `api.py` + `module.py`（子代理 api 写）

HTTP 路由（挂在 `/api/v1/cognitive`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/ping` | 保留 |
| GET | `/inferences` | 列表（task_type/subject/status/computed_after/computed_before/cursor/limit） |
| GET | `/inferences/{inference_id}` | 单条 |
| POST | `/inferences/{inference_id}/revoke` | 撤销请求（`InferenceStatusService`） |
| POST | `/inferences/{inference_id}/recompute` | 重算请求 |
| GET | `/capabilities` | 返回本模块支持能力（`capability_unsupported` 语义示范） |

要求：
- 所有路由用 `Depends(space_guard)` 拿 `RequestContext`
- 响应模型用 Pydantic（`InferenceRecord` 可直接用）
- 错误用 `app.kernel.errors` 的 `NotFound` / `Forbidden` / `Conflict` / `ValidationFailed`
- `module.py` 的 `startup` 注册 `InferenceReadService` 与 `InferenceStatusService`
- `depends_on` 保持 `()`（认知模块不依赖其他业务模块的启动）

### G. `tests/modules/test_cognitive_*.py`（子代理 tests 写）

至少覆盖（任务书 T1-T20 的子集，命名对齐）：

| 测试文件 | 覆盖 |
|---|---|
| `test_cognitive_contract.py` | T1 字段契约（缺版本拒绝、概率必带区间、abstained 必带原因）、T2 判别联合反序列化、is_inference 恒真 |
| `test_cognitive_ids.py` | 规范化 JSON 测试向量、scope_hash 稳定性、游标往返、非法游标抛 CursorError |
| `test_cognitive_repository.py` | T3 幂等（同 inference_key 只一条）、T4 同序列唯一 active、T5 软删与状态正交、T6 状态机非法迁移拒绝、T7 反查、T8 游标分页 |
| `test_cognitive_features.py` | 证据阶段边界、effective_n 计算、删失三态（含 due_at 缺失 → available=False） |
| `test_cognitive_algorithms.py` | T9 无前视（用历史事件预测，不含当前）、T11 证据不足必 abstain、T12 caveats 强制、区间包含点估计 |
| `test_cognitive_isolation.py` | T18 零侵入：删除 cognitive 表后既有业务测试仍绿（用一个最小子集断言） |

## 编码纪律（全员）

1. **纯 Python**：不得 import numpy / scipy / sklearn / pandas / torch。只用标准库 + 已有依赖。
2. **不写其他模块的表**：只写 `inference_ledger` / `inference_status_events` / `inference_evidence_links` / `cognitive_consumer_state`。
3. **不 import 其他模块内部**：只能 `from app.modules.X.contracts import ...`（目前 X = attempts / planning / memory 都没有认知需要的读接口，所以用 `ctx.get_service(...)` 并在缺失时降级）。
4. **所有字符串常量从 `enums.py` 取**，不得写字面量。
5. **时间一律 UTC**，用 `datetime.now(UTC)`。
6. **异步**：仓储与算法入口都是 `async def`；纯计算函数可以同步。
7. 写完后自己跑 `backend/.venv/Scripts/python.exe -c "import ast; ast.parse(open(FILE,encoding='utf-8').read())"` 验证语法。
8. 不要修改 `backend/pyproject.toml` / `uv.lock` / `requirements*.txt` / `Dockerfile`。
