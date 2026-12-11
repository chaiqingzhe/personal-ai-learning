# API 参考（端点全清单）

> 所有端点前缀为 `/api/v1`，由 `app/kernel/registry.py` 根据模块 `module.name` 自动挂载。
> 最权威的实时清单始终是启动后的 `http://127.0.0.1:8000/docs` 与 `/openapi.json`——本文是速查快照。

## 鉴权图例

| 标记 | 含义 |
|---|---|
| `O` | 公开端点（认证入口、健康探测），无需 token |
| `S` | 需要 space 上下文（`Depends(space_guard)`），token 里要带 `space_id` |
| `U` | 需要用户 + space（写接口，`Depends(require_user)` 或等价） |
| `A` | 在 `S`/`U` 基础上额外要求 admin/owner/teacher 角色 |

请求头：`Authorization: Bearer <access_token>`。开发态可改用 `X-User-Id` / `X-Space-Id` / `X-Role`（仅 `APP_DEV_AUTH_ENABLED=true` 时有效）。
错误统一信封：`{"error":{"code":"...","message":"...","details":{...},"request_id":"..."}}`。

---

## 0. 内核（免鉴权）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 存活 + DB 连接 |
| GET | `/_meta/modules` | 已加载模块清单 |

---

## 1. identity — 认证、空间与成员

**认证（`O`）**

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/identity/auth/register` | 注册（默认 `is_active=false`，需激活） |
| POST | `/identity/auth/login` | 登录，发 access + refresh |
| POST | `/identity/auth/refresh` | 刷新令牌（轮换） |
| POST | `/identity/auth/logout` | 登出，吊销 refresh（幂等 204） |
| GET | `/identity/auth/me` | 当前用户 + 空间 |
| POST | `/identity/auth/switch-space` | 切换空间并重签 token |

**空间与成员**

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET / POST | `/identity/spaces` | 登录 | 我的空间列表 / 创建空间（创建者为 owner） |
| GET / PATCH | `/identity/spaces/{space_id}` | 登录 | 空间详情 / 修改 |
| GET | `/identity/spaces/{space_id}/members` | `A` | 成员列表 |
| POST | `/identity/spaces/{space_id}/invite` | `A` | 邀请成员 |
| POST | `/identity/invitations/accept` | 登录 | 接受邀请 |
| DELETE | `/identity/spaces/{space_id}/members/{user_id}` | 登录 | 移除成员 / 退出 |
| GET | `/identity/admin/users` | `A` | 平台用户列表 |
| POST | `/identity/admin/users/{id}/activate\|deactivate` | `A` | 激活 / 停用用户 |

---

## 2. questions — 题库

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET / POST | `/questions/` | `S` | 题目列表 / 建题 |
| GET / PATCH / DELETE | `/questions/{id}` | `S` | 详情 / 编辑（升版本）/ 软删归档 |
| POST | `/questions/import` | `S` | 批量导入（单行失败不中断） |
| GET | `/questions/wrongbook/stats` | `S` | 错题本统计（账号级） |
| GET / POST | `/questions/my/set` | `S` | 个人题集 |
| DELETE | `/questions/my/set/{item_id}` | `S` | 移出个人题集 |
| GET | `/questions/contributions` | `S` | 我的投稿 |
| POST | `/questions/contributions/{id}/review` | `A` | 审核投稿 |
| GET | `/questions/admin/review-queue` | `A` | 审核队列 |
| GET | `/questions/{id}/versions` | 作者/管理员 | 版本历史 |
| GET | `/questions/{id}/review-events` | `A` | 审核记录 |
| POST | `/questions/{id}/validate` | `A` | 题型验证器 |
| GET / PATCH | `/questions/{id}/profile` | `S` | UQFP 题目画像 |
| POST / GET | `/questions/{id}/variants` | `S` | 变式题链接 |
| GET | `/questions/{id}/similar` | `S` | 相似题 |
| POST | `/questions/{id}/variant-for-retest` | `S` | E3 复测变式钩子 |
| POST | `/questions/{id}/submit` | `S` | 投稿 |

---

## 3. attempts — 作答与认知状态

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST | `/attempts` | `U` | **记录作答**（`client_attempt_id` 幂等，返回状态快照） |
| POST | `/attempts/{attempt_id}/correct` | `U` | 反向更正（追加事件，不改历史） |
| GET | `/attempts` | `S` | 作答事件列表 |
| GET | `/attempts/states/knowledge` | `S` | 全部知识点状态（懒衰减） |
| GET | `/attempts/states/knowledge/{kp_id}` | `S` | 单个知识点状态 |
| POST | `/attempts/states/knowledge/{kp_id}/recompute` | `A` | 管理员重放重算 |
| GET | `/attempts/states/capability` | `S` | 能力状态（V1 占位） |
| GET | `/attempts/weights` | `S` | 六档证据权重依据 |

---

## 4. diagnosis — 自适应诊断

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST | `/diagnosis/prior-signals` | `U` | 写先验信号 |
| POST | `/diagnosis/sessions` | `U` | 建诊断会话 |
| GET | `/diagnosis/sessions/{id}` | `U` | 会话详情 |
| GET | `/diagnosis/sessions/{id}/next-question` | `U` | 下一题 |
| POST | `/diagnosis/sessions/{id}/answer` | `U` | 作答（写 E1/L0 证据） |
| POST | `/diagnosis/sessions/{id}/stop` | `U` | 停诊 |
| GET | `/diagnosis/sessions/{id}/verdict` | `U` | 诊断结论 |

---

## 5. tutor — AI 导师

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST | `/tutor/sessions` | `U` | 建会话 |
| GET | `/tutor/sessions/{id}` | `S` | 会话详情 |
| POST | `/tutor/sessions/{id}/turn` | `U` | 对话轮（L0–L4 分级提示） |
| POST | `/tutor/sessions/{id}/hint/accept\|decline` | `U` | 接受/拒绝提示 |
| POST | `/tutor/sessions/{id}/pause` | `U` | 暂停 |
| POST | `/tutor/sessions/{id}/solution` | `U` | 看解析（触发 E3 + 复测） |
| POST | `/tutor/sessions/{id}/rubric` | `U` | 自述理解评分 |
| GET | `/tutor/sessions/{id}/progress` | `S` | 无进展进度 |
| GET | `/tutor/llm/cost` | `S` | 月度成本 |
| GET | `/tutor/llm/calls` | `A` | 调用流水 |
| GET | `/tutor/llm/models` | `S` | 网关模型发现 |
| GET / PUT | `/tutor/llm/config` | `A` | 空间模型预设 |
| GET | `/tutor/llm/health` | `S` | 网关健康 |

> 导师的提示词**完全不知道用户在学什么科目**——它只按 L0–L4 分级，本质是答疑而非主动授课。详见 `KNOWN_LIMITATIONS.md`。

---

## 6. planning — 目标、计划与排程

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/planning/ping` | `S` | 探测 |
| GET / POST | `/planning/goals` | `S`/`U` | 目标列表 / 创建 |
| PATCH | `/planning/goals/{id}` | `U` | 改目标 |
| POST | `/planning/goals/{id}/archive` | `U` | 归档目标 |
| GET / POST | `/planning/plans` | `S`/`U` | 计划列表 / 创建 |
| PATCH / POST | `/planning/plans/{id}` / `/archive` | `U` | 改 / 归档计划 |
| GET | `/planning/tasks` | `S` | 任务列表 |
| GET | `/planning/tasks/today` | `S` | 今日任务 |
| POST | `/planning/tasks` | `U` | 建任务 |
| PATCH | `/planning/tasks/{id}` | `U` | 改任务 |
| POST | `/planning/tasks/{id}/complete\|postpone\|renegotiate` | `U` | 完成/延期/重协商 |
| GET | `/planning/load/status` | `S` | 负荷保护状态 |
| GET | `/planning/accountability` | `S` | 督促事件 |
| GET | `/planning/capacity/today` | `S` | 今日容量 |
| POST | `/planning/capacity/allocate` | `U` | 容量分配 |
| GET / POST / DELETE | `/planning/exams` / `/{id}` | `S`/`U` | 考试倒计时 CRUD |
| POST | `/planning/schedule/review` | `U` | 复习排程 |
| GET | `/planning/due` | `S` | 到期项 |
| POST | `/planning/schedule/from-state` | `U` | 定时入口 |
| POST | `/planning/selection/next` | `U` | AQSE 选题 |
| GET | `/planning/aqse/config` | `S` | 生效选题配置 |
| GET | `/planning/scheduler/config` | `S` | 生效排程配置 |

---

## 7. ingestion — 文档摄取与检索

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST / GET | `/ingestion/documents` | `U`/`S` | 建文档（文本 base64）/ 列表 |
| GET | `/ingestion/documents/{id}` | `S` | 文档详情 |
| POST | `/ingestion/documents/{id}/parse` | `U` | 入队解析（202，后台推进） |
| GET | `/ingestion/parse-tasks/{id}` | `S` | 解析任务状态 |
| GET | `/ingestion/parse-tasks` | `S` | 任务列表 |
| POST | `/ingestion/parse-tasks/{id}/retry` | `U` | 重试解析 |
| POST | `/ingestion/retrieval/search` | `S` | 混合检索 |
| GET | `/ingestion/retrieval/metrics` | `A` | 检索指标 |
| POST | `/ingestion/chunks/{id}/embed` | `U` | 生成嵌入 |
| GET | `/ingestion/pending` | `S` | 待确认项 |
| GET | `/ingestion/parse/config` | `S` | 解析路由表 |

---

## 8. knowledge — 知识图谱

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/knowledge/ping` | `S` | 探测 |
| GET / POST | `/knowledge/nodes` | `S`/`A` | 节点列表 / 建节点 |
| GET / PATCH / DELETE | `/knowledge/nodes/{id}` | `S`/`A` | 节点详情/改/删 |
| GET | `/knowledge/nodes/{id}/prerequisites` | `S` | 前置闭包（BFS 防环） |
| GET | `/knowledge/nodes/{id}/children` | `S` | 后继节点 |
| POST / DELETE | `/knowledge/edges` / `/{id}` | `A` | 建/删前置边 |
| POST | `/knowledge/graph/edges/{id}/weight` | `A` | 边权重 |
| GET | `/knowledge/graph/stats\|tree\|search` | `S` | 图谱统计/树/搜索 |
| POST | `/knowledge/graph/import` | `A` | 幂等导入 |
| POST | `/knowledge/graph/link-chunk` | `A` | 关联文档块 |
| GET / POST | `/knowledge/capabilities` | `S`/`A` | 能力维度 |
| POST / DELETE | `/knowledge/capabilities/links` | `A` | 能力关联 |
| GET | `/knowledge/questions/{id}/capabilities` | `S` | 题目能力标签 |

---

## 9. memory — 学习者记忆

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST | `/memory/facts` | `U` | 建记忆断言（**必须引用证据事件**） |
| GET | `/memory/facts` | `U` | 记忆列表 |
| POST | `/memory/facts/{id}/archive` | `U` | 归档 |
| GET | `/memory/facts/{id}/sources` | `U` | 证据溯源 |

> 硬约束：每条断言的 `source_event_ids` 必须非空、且指向同账号的 `attempt_events`，否则 422 `evidence_required`。这导致"用户偏好学习风格"这类无证据的断言写不进去——见 `KNOWN_LIMITATIONS.md`。

---

## 10. platform — 治理中枢

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/platform/config/versions` | `A` | 配置版本 |
| POST | `/platform/config/rollback/{version}` | `A` | 配置回滚 |
| GET / PUT | `/platform/config/{section}` | `S`/`A` | 读/热更新配置 |
| GET / POST | `/platform/confirmations` | `S`/`U` | 待确认事项 |
| POST | `/platform/confirmations/{id}/accept\|reject` | `U` | 确认/拒绝 |
| GET | `/platform/audit` | `A` | 审计日志 |
| GET | `/platform/agent-tasks` | `A` | Agent 任务 |
| GET / POST | `/platform/killswitch` | `S`/`A` | 熔断开关 |
| GET / POST | `/platform/tools` / `/tools/invoke` | `S`/`A` | 工具网关 |
| POST | `/platform/workflows/run` | `A` | 运行工作流 |
| POST | `/platform/workflows/{id}/resume` | `A` | 恢复工作流 |
| GET | `/platform/metrics` | `A` | Prometheus 指标 |
| GET | `/platform/cost/reconcile` | `A` | 成本对账 |
| GET / POST | `/platform/growth/snapshots` / `/rebuild` | `S`/`A` | 成长快照 |
| GET | `/platform/growth/overview\|report` | `U` | 成长概览/报告 |
| GET | `/platform/pii/stats` | `A` | PII 统计 |
| POST | `/platform/pii/scrub` | `U` | PII 擦除 |

---

## 11. assessment — 能力测评

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST / GET | `/assessment/` | `U` | 建测评（capability 10 题 / mock_exam 20 题）/ 列表 |
| GET | `/assessment/{id}` | `U` | 详情 |
| POST | `/assessment/{id}/start` | `U` | 开始（幂等） |
| POST | `/assessment/{id}/answer` | `U` | 逐题作答（交卷才判分） |
| POST | `/assessment/{id}/submit` | `U` | 交卷（判分 + 写证据 + 报告） |
| GET | `/assessment/{id}/report` | `U` | 报告 |

---

## 12. curriculum — 从零学

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST / GET | `/curriculum/topics` | `S` | 建主题 / 列表 |
| GET / DELETE | `/curriculum/topics/{id}` | `S` | 详情 / 删除 |
| POST | `/curriculum/topics/{id}/generate` | `S` | LLM 生成并校验大纲 |
| POST | `/curriculum/topics/{id}/materialize` | `S` | 把大纲写入知识图谱 |
| GET | `/curriculum/topics/{id}/path` | `S` | 学习顺序（按**本人**掌握度给起点） |

`path` 响应里除 `ordered_codes` / `nodes` / `total` 外还有三项，供前端决定「从哪一步开始」：

| 字段 | 含义 |
|---|---|
| `nodes[].knowledge_point_id` | 该步对应的知识节点 id；`null` = 这门课还没写入图谱 |
| `nodes[].mastered` | 服务端权威判定（`mastery_prob ≥ 0.35` 且独立样本 ≥ 2） |
| `nodes[].mastery_level` / `mastery_prob` | 只用于展示，不参与判定 |
| `start_code` | 第一个未掌握节点；`null` 仅当全部已掌握 |
| `mastery_source` | `states`＝读到本人状态；`unmapped`＝未写入图谱；`unavailable`＝掌握度服务缺失，此时**不假装**全部未掌握，前端需提示 |

### 12.1 从课程节点进入导师

`POST /tutor/sessions` 可带 `node_id`（可选，须在当前空间可见，否则 404 `knowledge_node_not_found`）；响应与 `GET /tutor/sessions/{id}` 均回显 `node_id`。课程页把 `{selection_reason, material:{title,locator}, node_id, initial_message}` 通过路由 `state` 交给 `/tutor`，由 tutor 页唯一负责创建会话——`selection_reason` 走真实的「为什么不选别的节点」文案，不伪造薄弱点。

---

## 13. experiments / projects / evaluation

**experiments**（A/B 实验）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/experiments/ping` | `S` | 探测 |
| GET / POST | `/experiments` | `U` | 列表 / 创建（仅 admin/owner） |
| GET | `/experiments/{id}` | `U` | 详情 |
| POST | `/experiments/{id}/start\|stop` | `U` | 启停 |
| POST | `/experiments/{id}/assignments` | `U` | 申请分臂（幂等） |
| GET | `/experiments/{id}/assignments/me` | `U` | 我的分臂 |

**projects**（项目实践）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET / POST | `/projects` | `S`/`U` | 列表 / 创建 |
| GET / PATCH / DELETE | `/projects/{id}` | `S`/`U` | 详情/改/删 |
| GET / POST | `/projects/{id}/milestones` | `S`/`U` | 里程碑 |
| PATCH / DELETE | `/projects/{id}/milestones/{mid}` | `U` | 改/删里程碑 |
| POST | `/projects/{id}/milestones/{mid}/complete` | `U` | 完成并落 E6 证据 |
| GET | `/projects/{id}/summary` | `S` | 汇总 |

**evaluation**（离线评估）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/evaluation/ping` | `S` | 探测 |
| GET | `/evaluation/baselines` | `S` | 基线列表 |
| POST | `/evaluation/run` | `A` | 运行离线评估 |
