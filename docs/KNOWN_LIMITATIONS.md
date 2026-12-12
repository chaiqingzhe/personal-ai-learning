# 已知限制与未就绪项

> 这份文档诚实列出当前代码中"看起来完成、实际空转或缺失"的能力，帮助新开发者避开陷阱、找到真正的入手点。
> 这是基于 2026-12-06 的只读代码审核 + 线上实测得出的结论。**它会过时**——发现某项已修好请更新本文。

---

## 一、安全相关（建议优先处理）

| # | 问题 | 证据 | 影响 | 建议 |
|---|---|---|---|---|
| S1 | ~~**JWT 弱密钥无强制校验**~~ **已修复（2026-12-12）** | 原：`.env.example:36` 注释声称 prod 会强制校验，但代码中没有 validator | 修复前：prod 沿用默认 `dev-insecure-...` 可被离线伪造任意身份 JWT | 现：`kernel/config/settings.py` 的 `model_validator` 在 `env=prod` 拒绝 `dev-insecure-*` 前缀、`change-me`/`secret`/`changeme` 与长度 <32 的密钥（dev/test 保持宽松）；`tests/kernel/test_config.py` 覆盖 |
| S2 | ~~**授权模型不统一**~~ **已修复（2026-12-12）** | 原：`evaluation`/`ingestion`/`knowledge`/`tutor` 用 JWT 里的 `role` 判断权限，正常签发流程永远签不出 `role="admin"` | 修复前：「合法管理员进不去、伪造 token 进得去」；测试因用开发头绕过而全绿 | 现：四个模块查 DB 的 `platform_role` + `space_memberships.role`，claim 只在 DB 无此用户时兜底；`tests/modules/test_authz_matrix.py` 覆盖 |
| S3 | ~~**前端判分可能写错证据**~~ **已修复（2026-12-12）** | 原：`practice/judge.ts` 不认 `expected` 键、不支持 `1/2` 分数、不做全半角归一 | 修复前：正确答案可能被判错并提交到 `POST /attempts`，污染认知状态 | 现：支持 `expected` 键、`1/2` 与小数互认、NFKC 全半角、空白/末尾标点归一、0 分母保护；`practice/judge.test.ts` + `JudgePanel` 用例覆盖（前端 21 文件 / 218 测试全绿） |
| S4 | 外发白名单 fail-open 且只校验通道名不校验目标地址 | `platform` 配置 + 网关路由 | 能改配置的管理员可把网关指向内网/元数据地址（SSRF 面） | 校验目标 URL 白名单 |
| S5 | prod 仍暴露 `/docs`、`/redoc`；登出只撤 refresh 不撤 access（15 分钟窗口） | `app/main.py`、identity 服务 | 信息暴露 + 令牌窗口 | prod 关闭文档；考虑 access 黑名单 |

---

## 二、开源算法库：接口在，但没通电

认知诊断八库（项目书大书特书）**没有一个真正"满血"运行**：

| 库 | 状态 | 证据 |
|---|---|---|
| pyBKT / py-irt / PyEdmine | adapter 注册了，但 `predict()` 加载后立即抛 `BackendNotReady(v1_interface_only)` | `evaluation/adapters.py:246-255`；全仓无第三方库 `fit()`/`predict()` 调用 |
| EduCDM / pyKT | `requirements-eval.txt:44` 明写 V2 再引，代码 0 命中 | 有意不引入 |
| csKT / StanBKT / KT² | 代码 0 命中，连 adapter 槽都没有 | 只活在文档里 |

真正跑出指标的只有项目**自研**的 `RuleBetaBaseline` / `MajorityBaseline`。而且 `evaluation` 是纯离线孤岛：不落库、无在线消费者。

**其他"有意不引入"**（是克制的设计决策，别误当成 bug）：FSRS（生产用固定间隔表）、ARQ（自研 DB 轮询 worker）、LangGraph V1、Docling/PaddleOCR、本地 embedding、Neo4j。

---

## 三、实现了但空转的能力

| # | 能力 | 现状 | 缺什么 |
|---|---|---|---|
| L1 | **pgvector 向量检索** | HNSW 列、`<=>` 查询代码都写了 | 没有任何代码回填 `embedding_vec` → 永远走 JSONB + Python 余弦；embedding 还依赖默认没配的网关 |
| L2 | **云文档解析** | 配置驱动路由、HTTP 适配器、`page_type` 分类都在 | 4 家通道全部 `enabled=false/live=false` → 一次真实外发都不会发生 |
| L3 | **cn-math-taxonomy 导入器** | 导入器代码完整（版本化幂等、溯源、别名映射） | 仓库里只有 12 节点手写 fixture，没有上游真实数据；线上 `knowledge_nodes` 10 行来自 seed |
| L4 | **从零学（curriculum）** | 主题→大纲→落图→学习顺序 全链路代码齐、5 个端点、已上线 | 线上只有 1 个主题停在"生成大纲"，`graph_version=0` 没 materialize；题库 0 条 → 没题可练 |

---

## 四、记忆与教学闭环的缺口

| # | 问题 | 证据 |
|---|---|---|
| M1 | **偏好记忆写不进去** | `memory/service.py:145-159`：`source_event_ids` 必须引用同账号 `attempt_events`，否则 422。主观偏好（喜欢视频/喜欢讲解）没有证据事件 → 永远写不进 |
| M2 | **导师是答疑不是授课** | `tutor/prompts.py:48-57`：只按 L0–L4 分级提示，提示词完全不知道用户在学什么科目/学段；不做"讲一段+问一题"的主动教学 |
| M3 | **线上所有学习数据表为空** | `attempt_events=0`、`user_knowledge_states=0`、`user_memory_facts=0`、`user_capability_states=0`、`user_prior_signals=0`、`questions=0`。系统跑着，但没有真实学习数据 |

> M3 是根本问题：**整套"记忆→诊断→选题→授课"闭环代码都通着，卡点不是技术，而是没有真实作答数据喂进去。** 没有作答，掌握度算不出、记忆写不进、判分正确性也无从验证。

---

## 五、部署与运维

| # | 问题 | 证据 / 影响 |
|---|---|---|
| D1 | 部署脚本三处硬错 | `smoke.sh` 期望 15 模块但实际 16（会误触发回滚）；`deploy.sh` 在加载 `.env` 前就备份（可能备份错库）；`rollback.sh` 找 `app.db.bak-*` 而实际库在 `data/app.db`（回滚无法恢复数据库） |
| D2 | 备份落后于生产 | 历史快照是 005/61 表，生产库已是 006/64 表——按旧备份恢复会丢掉 curriculum 全部结构 |
| D3 | SQLite 双进程写无 WAL；事件总线进程内跨进程丢失 | 生产多 worker 场景有风险 |
| D4 | 无版本控制锚点（服务器上无 git 仓库） | 靠手工 tar.gz 备份，无法审计"谁在何时改了什么" |
| D5 | `ADMIN_CREDENTIALS.txt` 存明文口令 | 作者环境遗留，公开仓库中不存在；部署时用密钥管理代替 |

---

## 六、文档可信度

`README.md`、`docs/FINAL_STATUS.md`、`docs/VERIFICATION.md`、`docs/DEPLOY_PI.md` 等历史文档大量宣称"15 模块 / 61 表 / head 005 / 前端产物 index-CaI1XORl.js"，而实际是 **16 模块 / 64 表 / head 006 / index-Ce7whPNS.js**。
CI 的绿灯覆盖不到这些（head 不校验、迁移只查 7 张表、compose 不查端口暴露）。

**原则**：这些文档是开发过程档案，不是当前状态证明。以代码和 `docs/QUICKSTART.md` 为准。

---

## 七、建议的入手顺序

1. **安全三件套**（S1 弱密钥校验 / S2 授权统一 / S3 判分逻辑）——真实可被利用的风险。
2. **部署脚本三处硬错**（D1）——影响上线可靠性。
3. **灌一批真实作答数据**——让记忆/诊断/选题闭环真正跑起来，否则一切效果指标都无意义。
4. **pgvector 回填**（L1）与 **偏好记忆证据模型重设计**（M1）——补齐两个"差最后一公里"的能力。
5. **统一文档口径**——把历史快照归档，以 QUICKSTART 为唯一入口。

---

## 八、2026-12-06 整改记录（本节覆盖上面过时的条目）

| 原来 | 现在 | 证据 |
|---|---|---|
| L1 pgvector「没有任何代码回填 `embedding_vec`」 | **写入路径已实现**：`pipeline.embed_chunk` 在 PG 上双写 `embedding_vec`，带模型/维度校验与幂等；SQLite 仍走 JSONB 余弦 | `docs/integrations/local_parse.md` §5；`tests/modules/test_local_parse.py` |
| L4「从零学线上停在生成大纲」 | 未变（本轮未碰 curriculum） | — |
| §二 八库全部空转 | 未变；本轮**没有**假装接通任何 KT 库 | — |
| 定价 `pricing: {}`（空，无法解释为什么未定价） | **显式未知**：每个别名写 `status:"unknown"`、`source:null`、`verified:false`；`pricing_configured()` 只在"有可用数字"时为真 | `defaults.json` / `platform/cost.py` |
| §四 M3「没有真实作答数据」 | 未变，且**仍是第一优先**：本地解析能进内容，但题库/作答仍空 | — |
| 二进制来源「一律 `binary_source_unsupported`」 | **默认可用**：`local_document` 先本地解析 PDF/DOCX；纯扫描件且无可用云通道时失败为 `needs_cloud_parse`；云通道**已配置但被禁用**也归到这一档，不再误报 `provider_disabled` | `adapters/parse/local_document.py`；`test_local_parse.py` 21 例 |
| taxonomy 线上 10 行 `source_ref` 冒充上游 | 改为 `internal-seed@v0`；新增 `importers/presets/cn_math_taxonomy.json`（含来源/许可/核对日期，许可仍标 `unverified`） | `knowledge/seed.py`；`knowledge/importers/presets/` |

**新增的已知限制（同样是真话）**：

1. **本地 PDF 解析没有坐标**（`bbox_available=false`），也没有单元格级表格与公式 LaTeX；需要这些能力只能走云通道。
2. **中文 PDF 未用真实教材回归**：测试用合成 ASCII PDF，真实扫描/双栏/公式样本会暴露更多 `needs_review`。
3. **云升级不是默认可用**：升级目标必须 `enabled=true`，二进制外发还需 `pii_policy.allow_unscrubbed_binary=true`（默认 false，属于隐私闸门的有意设计）。
4. **`embedding_vec` 从未在真实 PG 上执行过**：本机无 PG，`write_embedding_vec` 的 SQL 只有静态审查 + SQLite no-op 用例；`<=>` 读路径仍未被真实调用。
5. **`pricing` 仍是未知**：结构对了，但没有任何一条经过官方页面核对的价格；线上调用依旧 `unpriced`。
6. **图片型 DOCX / PDF 无正文**：已改为 `needs_cloud=true`（`no_text_layer`），不会以高置信入库；但没有 OCR，仍无法本地还原。
7. **本地解析有硬上限（2026-12-07 评审加）**：PDF ≤ 300 页、DOCX 解压后 ≤ 256 MB / ≤ 5000 条目；超限按 `ProviderDisabled` 交给云通道（没有云通道时任务失败，不会硬扛）。`.docm` 宏变体虽然能解析，但**上传白名单刻意不放行**。

---

## 九、2026-12-12 AB 合并整改记录（本节覆盖上面过时的条目）

本轮关闭的差距（代码 + 测试均已落地；详细命令与输出见 `gap_fix/release/REPORT.md`）：

| 原差距 | 现状 | 证据 |
|---|---|---|
| S1 prod JWT 弱密钥无校验 | 已修复：prod 拒绝默认/弱密钥，dev/test 不变 | `backend/app/kernel/config/settings.py`；`backend/tests/kernel/test_config.py`（25 passed） |
| S2 授权不统一、信任令牌 `role` | 已修复：evaluation/ingestion/knowledge/tutor 改查 DB；开发头仅保留 non-prod 兼容 | `backend/tests/modules/test_authz_matrix.py`（5 passed） |
| 登录/刷新/改密无审计 | 已实现：登录成功/失败、refresh、改密、邀请创建/接受、删号均写 `audit_logs`；审计失败不阻断主流程，另写一行 journal | `backend/app/modules/identity/audit.py`；`backend/tests/modules/test_identity.py`（40 passed） |
| 无数据导出/级联删除 | 已实现：`GET /api/v1/identity/me/export`（JSON 附件全量个人数据）、`DELETE /api/v1/identity/me`（级联清个人数据、账号匿名化停用、保留审计与空间成员行） | `backend/app/modules/identity/privacy.py`；`test_identity.py` 数据主权用例 |
| systemd 无 `OnFailure=`、无心跳/磁盘/备份告警 | 已实现：`alerts_check.sh`（心跳 5 分钟、磁盘 >85%、备份 >36h，`--dry-run`）、`notify_failure.sh`（恒退出 0）、三个 service 的 drop-in、`personal-ai-alerts.timer`、`personal-ai-notify@.service`；README 有安装与手工验证步骤 | `deploy/scripts/`、`deploy/systemd/`、`deploy/README.md` |
| `/metrics` N+1（约 13 SQL/次） | 已实现：单会话 + 1 条聚合 + 1 条 UNION ALL = 精确 3 SQL；指标族名不变 | `backend/app/modules/platform/metrics.py`；`backend/tests/modules/test_platform_ops.py::test_metrics_collection_merges_into_three_sql_statements` |
| `load_samples` 全历史无上限 | 已实现：默认 30 天窗口 + 上限 5000（可注入 `now` 便于测试）；超大样本 P95 有回归用例 | `backend/app/modules/attempts/service.py`；`backend/tests/modules/test_attempts.py` |
| 知识图谱只覆盖 3 学科、题-知识点关联仅 71 条 | 已补：`knowledge_nodes` 14,677（+4,978）、`knowledge_edges` 13,153（+9,670）、`knowledge_node_questions` 200,534、`questions.knowledge_point_ids` 非空 112,298（55.8%）；语文/英语/科学 100%、历史 97.7%、地理 96.4%、政治 92.5%；孤儿/重复/悬挂 0，新增链路 `review_status=pending` | `gap_fix/knowledge/REPORT.md`、`verify/knowledge_check.py` 输出 |
| 教材目录/课程大纲未入库 | 已入库 `curriculum_topics`/`curriculum_outlines` 各 53 条、`source_documents` 51 条（幂等）；大学物理（马文蔚第 7 版）、大学化学（大连理工《无机化学》第 6 版）按热门版本补全目录；57 册中 35 册同版本已在库，11 册新解析 306 行，**46 册仍缺**（22 册扫描无文本层、24 册字体编码/多栏，无 OCR 不硬造） | `gap_fix/material/REPORT.md`、`C:\Users\ASUS\Desktop\人工收集清单_20261212_补版.xlsx` |
| 题目图片不渲染 | 已实现：`question_assets`（Alembic 018）+ `/questions/{id}/assets`、`/assets/{id}/file`；前端 `QuestionAssets` 懒加载、缺失角标、点击放大、404 占位；实测 606×128 JPEG 12,106 B、sha256 一致 | `backend/app/modules/questions/assets.py`、`frontend/src/modules/questions/QuestionAssets.tsx`、`gap_fix/verify/assets_live.txt` |

**仍然存在的限制（不要误读成本轮已修）**：

1. ~~**邀请落地页 `/invite?token=` 仍未实现**~~ **已实现（2026-12-12）**：`frontend/src/modules/auth/InvitePage.tsx` + `/invite` 路由；覆盖成功/不存在/过期/邮箱不匹配/网络失败/未登录/无 token 七类状态，`InvitePage.render.test.tsx` 14 条单测；后端接受接口与审计沿用既有实现。
2. **导出文件「可被重新导入」未实现**：导出格式稳定，但没有 import API/CLI；验收项只到「可解析、字段完整」。
3. **告警通道需要线上配置**：脚本/单元已就绪，但 `HEARTBEAT_URL`、`NOTIFY_WEBHOOK_URL`、`APP_ALERTS_NOTIFY_COMMAND` 要在服务器 `.env` 里填真实值，否则告警只进 journal，不会真的发出去。
4. **N+1 指标测试锁的是 SQL 条数，不是真实 PG 延迟**：本机 SQLite 下断言 ≤3 条；线上 PG 仍需一次压测复核（本轮无 PG 环境）。
5. **S1 的 prod 校验只覆盖 `Settings` 构造路径**：若有代码绕过 `Settings` 直连 JWT 库，不受该校验约束（当前仓库无此路径）。
6. **别名映射只覆盖内置档位**（2026-12-12 第二轮已修主路径）：`SqlLLMClient` 现在会先解析模型名——探测到的真实模型（如 `qwen-plus`）原样使用；内置档位别名（`default`/`tutor_main`/`tutor_economy`/`tutor_quality`/`tutor_lite`）映射到 `APP_GATEWAY_DEFAULT_MODEL`。仍存在的限制：①非内置的自定义别名不会自动映射（需在空间配置里写真实模型名）；②`embed` 别名的向量模型仍无默认映射，直连第三方时需显式配置，否则嵌入调用 400。
7. **第三方模型未进 pricing 表**：`llm/cost` 会显示 `unpriced_calls > 0`、`cost_credits=null`；预算上限仍按调用次数/类目统计，不影响调用与熔断，但金额口径暂不可用。
8. **邀请邮件会在 dev 环境真发信（已加护栏）**：`APP_SMTP_*` 配齐后，任何调用邀请接口的真实请求都会真发信。2026-12-12 因测试夹具用 `*@example.com` 建邀请、pytest 又读到了 `.env` 的真实授权码，产生约 60 封退信。现三层护栏：①`env=test` 时 `build_email_sender` 直接返回 `NullEmailSender`；②`SmtpEmailSender` 对 RFC 2606 保留域名（`example.com/.org/.net`、`invalid`、`localhost`、`test`）在建立 SMTP 连接前就跳过；③`tests/conftest.py` 用 `_env_file=None` 让测试完全忽略 `.env`。仍保留的风险：dev 环境给真实但写错的邮箱发信仍会退信，演示前请确认收件地址。

