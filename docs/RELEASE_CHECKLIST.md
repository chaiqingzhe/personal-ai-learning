# 上线清单（带勾选项）· 个人 AI 学习与成长系统

> **用途**：把「够内测 ≠ 可对外服务」的差距变成可勾选的施工单。
> **判断依据**：2026-12-05 代码与线上实测复核（非文档转述），每条都给了核对命令。
> **原则**：这四块（版本与交付 / 数据安全 / 真实链路 / 可观测）**不需要新功能**，只补工程治理。
> **路线修正**：原总账把 PG、Redis、多 worker、pgvector 排在前面（≈35 人日）。若目标是**单台 Pi + ≤10 人**，建议**推迟到阶段 2**——单 worker + SQLite 足够，向量检索回落 Python 余弦在小库（<1 万 chunk）上无感。

---

## 阶段 0 执行结果（2026-12-05 夜）

| 项 | 状态 | 证据 |
|---|---|---|
| `.gitignore` 补漏（data/、backups/、*.db.bak-*、dist.old-*、*.tar.gz…） | ✅ | `git check-ignore` 逐条命中；`.env.example` 仍放行 |
| nginx 配置入库 | ✅ | `deploy/nginx/personal-ai.conf` 与线上逐字一致（70 行 body 比对） |
| 部署 / 回滚 / 冒烟脚本 | ✅ | `bash -n` 通过；Pi 上 `smoke.sh` **4/4 PASS**；deploy/rollback dry-run 用真实产物跑通 |
| 备份加密 + 异地目标 | ✅ | `--encrypt`（age/gpg）解密后 sha256 与明文一致；`--target-dir` 复制成功；无参数行为不变 |
| 备份可用性回归 | ✅（发现并修复一次真实故障） | 收紧 DB 权限后备份单元读不到库；已改 `User=<DEPLOY_USER>`、`backups/` 700、unit 加 `UMask=0077`，实测 `kept=7`、`integrity=ok` |
| 恢复演练 | ✅ | `--no-dry-run` 恢复到 `/tmp`：integrity=ok、61 表、**218ms** |
| 新用户 onboarding | ✅ | 无 space 时可在页内建空间+选学段；admin 新增「用户激活」页；空间设置可改学段（带覆盖警告） |
| 体验 P1 修复 | ✅ | 选择题显示选项文本、拍照后自动入队解析、登出吊销 refresh、429 显示等待秒数 |
| 学段一致性 | ✅ | 未知学段 422（不再静默回落）；换学段清旧配置 section；`/platform/config/stage_tag` 不再 500 |
| 生产依赖 | ✅ | `httpx` 从 dev 组移到主依赖（`llm_gateway` 模块级 import） |
| gitleaks 配置 + CI job | ✅（本机未装工具） | `.gitleaks.toml` + `secrets` job；等价正则扫描 581 文件 **0 密钥命中** |
| 数据库权限 600 + UMask=0077 | ✅ | Pi 上 `-rw-------`；两个 unit 均 `UMask=0077` |
| 后端只监听 127.0.0.1 | ✅ | `ss` 只看到 `127.0.0.1:8000`，局域网直连 8000 已不可达 |
| 登录失败限流 | ✅ | 线上实测：5 次 401 → 第 6 次 **429 + Retry-After: 900** |
| 注册闸门 / CORS 收紧 | ✅ | `auth.registration_enabled` / `require_admin_activation` 可配；prod 下 `cors=["*"]` 启动即失败 |
| PII 统一 + 补 4 类规则 | ✅ | 7 类实体两条链路一致；二进制默认拒绝外发；23 条规则测试 |
| 全量回归 | ✅ | **1207 passed / 7 skipped**（7 条为 PG-only） |
| 真实 AI 闭环 | ✅（单价为占位） | L1 `reply_source=llm`；`llm_call_logs` 466/141 tokens、`cost_credits=0.000748`；月度聚合同步；网关 `/v1/models` 200 |
| 首次 commit | ⏳ | 待推送（本地已可提交） |

**仍未做**：熔断的线上破坏性验证、预算边界拒绝、实际停机恢复演练（0.3 最后一步）、CI 首次跑绿。

---

## 0. 复核结论（对审查意见的逐条确认）

| # | 审查意见 | 复核结果 | 证据 |
|---:|---|---|---|
| 1 | 全仓 0 commit，nginx 不在库，部署靠 `.bak` | **成立** | `git log` → `does not have any commits yet`；`git status` 11 项 untracked；`deploy/` 只有 `systemd/` 四个 unit，无 nginx conf、无部署脚本 |
| 2 | 备份无异地，RTO 未演练 | **成立** | `scripts/backup.py` 只有本地 `VACUUM INTO` / `pg_dump`，全文无 `rsync`/`rclone`/加密/远端目标 |
| 3 | PII 闸门有洞 | **成立且比文档更严重** | `tutor/pii.py` 规则仅 `ID_CARD/PHONE/BANK_CARD/EMAIL` 四类；`platform/pii.py` 为 `EMAIL/ID_CARD/PHONE/NAME`——**两套规则不一致**，且都无学号/学校/准考证号；`restore()` 是 no-op |
| 4 | 「AI 已接通」自相矛盾 | **成立（我的文档问题）** | 已在 `FINAL_STATUS.md` §0 与 §1 前言修正为「链路就绪、真实调用待验证」 |
| 5 | 「11/11 页面 200」证据偏弱 | **成立** | SPA fallback 对任意路径都返回同一份 `index.html`（1256 B），页面 200 只证明 nginx 与静态资源在 |
| 6 | 传输未加密，登录无限流 | **成立** | 全仓无 `ssl_certificate`/`certfile`；`identity/service.py:214 login()` 只做 bcrypt 校验，**无失败计数、无锁定、无退避**；全仓无 rate-limit 依赖 |
| 7 | 完整性只靠应用层 | **成立（已知设计）** | SQLite 下触发器/复合外键 no-op；`check_boundaries` 有 `attempt-events-direct-sql` 等 12 条规则兜底 |
| 8 | E6 可自证 | **成立** | `projects/service.py:514` `objective: bool = True` 由**调用方**传入，`evidence_weight_for(E6, objective=...)` 直接采信 |
| 9 | 文档口径多套、† 无出处 | **成立** | 345/310/298 三轨并存已在 `CONFORMANCE.md` §7 说明；† 数字已在 `FINAL_STATUS.md` §4.3 加脚注 |

> **一处需要修正审查意见**：第 3 条不是「学号/学校/准考证号不被识别」这么简单——实际是**存在两套互不相同的 PII 规则**（tutor 与 platform 各一套），补规则时必须先统一到一处，否则补了也白补。

---

## 阶段 0 · 封闭试运行（≈5 人日｜只给自己 + 1–2 个信任的人）

**出口标准**：能安全地让 2 个人用；出任何问题能在 30 分钟内回到上一状态。

- [x] **0.1 首次提交与密钥扫描（2 人日）**
  - [x] 提交前跑 `gitleaks detect --no-git --source .`（本机无 gitleaks，已用等价正则扫描：581 文件 / 0 密钥命中）（当前 CI **没有** gitleaks，需新增）
  - [x] `.gitignore` 补 `data/`、`backups/`、`*.db.bak-*`、`dist.bak-*`（**当前未忽略**，`git status` 已确认）
  - [x] 确认 `.env`、`*.pem`、`*.key` 已在忽略列表
  - [x] `deploy/nginx/personal-ai.conf`、`deploy/scripts/{deploy,rollback,smoke}.sh` 入库（已与线上逐字比对 + `bash -n` + Pi 上 smoke 4/4）
  - [ ] 首次 `git push` 后让 CI 跑绿（待推送）（5 个 job；`pg-smoke` 需要 PG service）
  - [ ] 验收：`git log --oneline | head -1` 有输出；Actions 全绿截图存档

- [x] **0.2 数据库权限（0.2 人日）**
  - [x] 线上 `chmod 600 …/data/app.db`（实测 `-rw-------`）；**代价**：备份单元原以 `personal-ai` 运行，600 后读不到库 → 已改 `User=<DEPLOY_USER>` 并把 `backups/` 归 `<DEPLOY_USER>:<DEPLOY_USER> 700`
  - [x] backend / worker unit 加 `UMask=0077`（backup 为 oneshot，由脚本 chmod）
  - [x] `scripts/backup.py` 产出文件 0600
  - [ ] 验收：`ls -l data/app.db` → `-rw-------`

- [x] **0.3 异地备份 + 恢复演练（1 人日）**
  - [x] 备份加 `--encrypt`（age，回退 gpg；实测解密后 sha256 与明文一致）
  - [x] `--target-dir` 推另一介质（异地介质待接，对象存储后置）（NAS / 另一台机 / 对象存储），保留 ≥7 份
  - [x] **真做一次恢复**（`--no-dry-run` 落到 `/tmp`：integrity=ok、61 表、耗时 **218ms**；生产停机窗口仍未占用）：停服 → 取异地快照 → 解密 → 覆盖 → 起服务 → 冒烟
  - [x] 记录：恢复到临时路径 218ms；含停服/校验/启动估计 ≤2min，远低于 RTO 30min
  - [ ] 验收：`docs/runbooks/backup-restore.md` 写入实测 RTO 与日期；异地有一份可解密快照

- [x] **0.4 真实 AI 闭环（1 人日｜已用无 PII 测试文本跑通）**
  - [x] 真实 `chat`：L0 两次后 `hint/accept` 升级 L1，`reply_source=llm`；`llm_call_logs` 新增 input=466/output=141、`cost_credits=0.000748`；`space_cost_monthly` 累加同步
  - [x] 配单价：`/platform/config/pricing` 热更（`in=1.0`、`out=2.0` per 1M）——**占位值，须以供应商真实账单替换**（`unpriced_calls` 仍有 1 条历史调用）
  - [ ] 触发一次预算拒绝（当前限额 300 credits，未压测到边界）
  - [ ] 线上触发熔断（避免误伤线上 Key；熔断逻辑由单测覆盖，线上未做破坏性验证）
  - [x] 验收：`/tutor/llm/calls` total=2、`/tutor/llm/cost` used=0.000748、`/tutor/llm/health` gateway_reachable=true

- [x] **0.5 一键部署脚本（1 人日）**
  - [x] `deploy.sh`：备份 → 迁移 → 重启 backend/worker → 冒烟（`/health` + `_meta/modules` + 关键 API）→ 失败自动回滚
  - [x] `rollback.sh`：恢复 `app.db.bak-*` + `dist.bak-*` + backend 包 + unit
  - [x] 验收：`deploy.sh --dry-run` 与 `rollback.sh --stamp … --dry-run` 已在 Pi 用真实产物跑通

---

## 阶段 1 · 小范围上线（≈18–22 人日｜通过后才邀请他人）

**出口标准**：陌生人可用；数据外发可控；故障能被发现。

- [x] **1.1 登录防护（0.5 人日；TLS 按决策降级为内网穿透后置）**
  - [ ] TLS / 组网（用户决定先做完内网加固再谈穿透，故暂缓）
  - [x] 登录失败限流：邮箱 5 次/15min 锁 15min + IP 20 次/15min（线上实测第 6 次 429 + `Retry-After: 900`）
  - [x] 登录/刷新/改密写审计日志：`identity/audit.py` 写 `audit_logs`（含 `user_id`、IP、UA、结果），另外每行写一条 `identity audit:` journal；覆盖登录成功/失败、refresh、改密、邀请创建/接受、删号（审计写入失败不阻断主流程）
  - [ ] 验收：`curl -k https://…` 可用；连错 6 次返回 429；`journalctl` 可见审计行（审计行已可验证：`tests/modules/test_identity.py` 40 passed + `logger.info`；HTTPS 待 TLS/组网决策）

- [x] **1.2 PII 统一与补齐（3 人日）**
  - [x] **先统一**：新建 `app/adapters/pii/rules.py`，tutor/platform 改为薄封装（检测集合一致，7 实体类型对齐）：把 `tutor/pii.py` 与 `platform/pii.py` 合并为单一 `PiiScrubber` 实现（当前两套规则不一致）
  - [x] 补规则：学号（锚定 + `20\d{6,10}`）/ 学校（锚定 + 词典 + 误报过滤）/ 准考证号（14 位或锚定）/ 班级（8–12 位纯数字，需上下文锚定避免误伤）、学校名（词典 + 后缀匹配）、准考证号（14 位）、班级/姓名组合
  - [x] 二进制外发默认拒绝（`pii_binary_unscrubbed`），显式 `allow_unscrubbed_binary=true` 才放行且打 WARNING、要么先跑 OCR 侧脱敏，`scrubbed` 必须为 `True` 才放行（当前存在 `False` 放行路径）
  - [x] **先做「只脱敏不还原」**（tutor `restore()` 仍 no-op；platform 仅进程内可还原）（`restore()` 保持 no-op），跨进程还原（加密映射表 + 密钥托管）后置到阶段 2
  - [x] 验收：23 条规则测试覆盖正/反例，两入口一致性有断言，外发日志中原文零出现；`scrubbed=False` 一律拒绝

- [ ] **1.3 浏览器冒烟 E2E（5–8 人日｜可先做 5 条）**
  - 注：onboarding 断点已修（建空间/选学段/激活），E2E 可直接覆盖「注册→激活→建空间→首屏」全链
  - [ ] 登录 → 首页加载 → 今日任务非空
  - [ ] 题库列表 → 筛选 → 详情
  - [ ] 练习：取题 → 作答 → 提交 → 证据落库（查 `/attempts`）
  - [ ] 诊断：建会话 → 答题 → 停诊 → 结论
  - [ ] 测评：建卷 → 交卷 → 报告页有分数
  - [ ] （可选）AI 导师：L0 提示 → 升级 → 计费行
  - [ ] （可选）错题本：答错 → 收录 → 销号
  - [ ] 验收：`pnpm e2e` 全绿；失败时留截图与 trace

- [x] **1.4 告警与可观测（2 人日）**
  - [x] systemd `OnFailure=` 挂通知脚本（backend/worker/backup 三个 unit）：`deploy/systemd/*.service.d/onfailure.conf` → `personal-ai-notify@.service` → `notify_failure.sh`（webhook / 自定义命令 / logger；恒退出 0）
  - [x] 外部心跳（healthchecks.io 或自建 cron + 邮件）：5 分钟无心跳告警：`deploy/scripts/alerts_check.sh` + `personal-ai-alerts.timer`（`HEARTBEAT_URL` 或 `.heartbeat` 文件 mtime，阈值 300s）
  - [x] 磁盘水位（>85%）与备份新鲜度（>36h 未成功）告警：同一脚本另两项检查；`--dry-run` 演示输出见 `gap_fix/release/REPORT.md`
  - [ ] 验收：手动 `systemctl stop` 一次收到通知；拔盘模拟磁盘满触发告警（脚本/单元已就绪并 dry-run 验证；线上需按 `deploy/README.md` 真机执行一次，本轮不重启/不改线上服务）

- [x] **1.5 数据权利与合规（3 人日｜含未成年人需你核实）**
  - [x] 导出：单账号全量 JSON（`GET /api/v1/identity/me/export`，attachment；attempts/questions/memory/tutor turns/audit/logs 等按表分区）
  - [x] 级联删除：`DELETE /api/v1/identity/me` 清个人数据 + 账号匿名化停用 + 审计留痕（`account.delete`；空间成员行置 `left`）
  - [x] 邀请落地页 `/invite?token=`：前端 `frontend/src/modules/auth/InvitePage.tsx` 自动读令牌并调既有 `POST /api/v1/identity/invitations/accept`，覆盖成功 / token 不存在 / 过期 / 邮箱不匹配 / 网络失败 / 未登录 / 无 token 七类状态，`InvitePage.render.test.tsx` 14 条单测（2026-12-12 补）
  - [ ] **若用户含未成年人**：监护人同意、删除权、数据保留期——**需你确认法务口径，我不做合规判断**
  - [ ] 验收：导出文件可被重新导入；删号后 `SELECT count(*)` 相关表归零（删号归零已验证；「重新导入」未实现，只有可解析 JSON 导出）

- [x] **1.6 两处 N+1（3 人日）**
  - [x] `/metrics`：12 个 collector 合并为单会话（ping + 聚合标量子查询 + UNION ALL 分组计数 = 3 SQL/次，原约 13）
  - [x] `load_samples`：默认 30 天时间窗 + LIMIT 硬上限 5000（保留 `window_days=None` 全历史入口）
  - [x] 验收：`/metrics` ≤3 SQL（`test_metrics_collection_merges_into_three_sql_statements` 实测正好 3 条）；`load_samples` 大样本 P95 用例（6000 行、limit 500、30 次、P95 <50ms）

---

## 阶段 2 · 看数据再定（≥8 人 × ≥4 周后）

- [ ] 16.x 验收指标（需真实数据，当前 9 条「无数据」）
- [ ] E6 客观判分（沙箱或规则校验器，当前 `objective` 由调用方自报）
- [ ] AI 计划生成 + `plan_change` 生产者
- [ ] **PG 迁移**（触发器/复合外键/pgvector 生效）
- [ ] Redis + 多 worker（仅在确实需要并发时）
- [ ] pgvector 写入与回填（仅在 chunk >1 万时）
- [ ] PII 跨进程还原（加密映射表 + 密钥托管）

---

## 决策点（需要你先回答）

| 问题 | 为什么影响方案 |
|---|---|
| **只在局域网，还是走公网？** | 公网 → 1.1 的 HTTPS 与限流是**硬门槛**，且要考虑 WAF/证书续期；局域网 → 可用 WireGuard 降级处理 |
| **用户规模与是否含未成年人？** | 含未成年人 → 1.5 的监护人同意与删除权必须前置，可能改变阶段 1 顺序 |
| **能接受多长停机窗口做恢复演练？** | 决定 0.3 是「工作时段演练」还是「夜间窗口」 |
| **是否已有第二台机器/NAS/对象存储？** | 决定 0.3 异地备份是「加一块盘」还是「上云」 |

---

## 决策点（2026-12-11 深夜更新：全部拍完，只剩两把「钥匙」）

### 一、已经按你的决定执行完的（不用再回答）

| # | 事项 | 你的决定 | 落地位置 |
|---|---|---|---|
| 1 | CI 第一次跑（要推送） | 只推你的 fork `chaiqingzhe/personal-ai-learning`，**从不 push `origin`**，不开 PR | 分支 `feat/ab-merge`，run 48807976493 全绿（7/7 jobs） |
| 2 | 本地提交 B3 + B1 交付物 | 允许提交 | 同一分支，工作区已干净 |
| 3 | M0 归档授权 | 事后追认 | `docs/b1/M0_归档授权追认.md`（2026-12-11 21:52） |
| 4 | `ready=0` 人工复核 | 机器先预筛，人只审争议行 | `docs/b1/M15_机器预筛/`（666 行：46 图题 + 560 抽检 + 60 公式行） |
| 5 | **生产 JWT 密钥** | 「你直接生成一个」 | 已生成 64 字符随机串，写在 `backend/.env`（`.env` 被 gitignore 挡，不进仓库）；生产部署时同值或重新生成即可 |
| 6 | **AI 大模型** | 直连 DeepSeek，**API Key 先不接** | `backend/.env` 已设 `APP_GATEWAY_BASE_URL=https://api.deepseek.com` + `APP_GATEWAY_DEFAULT_MODEL=deepseek-chat`；`APP_GATEWAY_API_KEY` 留空 = 前端显示「未连接」，AI 走 L0 模板 |
| 7 | **邀请送达** | 接一个 QQ 邮箱（`1916715291@qq.com`） | 已实现可配置 SMTP 发信（`app/adapters/email_sender.py`）：填授权码即真发信；没填仍返回链接可手动转发，接口多回一个 `email_sent` 字段供前端提示 |
| 8 | **认知模块两道闸** | 先不开 | 保持默认：`APP_COGNITIVE_SHADOW_MODE=true`（影子模式）、`APP_COGNITIVE_LEARNING_ENABLED=false`；功能不可见是预期行为 |
| 9 | **真部署** | 不做；服务器后续由 leader 那边处理 | 本清单只保证本机 + CI 可跑；部署参数（PG/Redis DSN、`APP_CORS_ORIGINS`、域名）留给 leader 定 |
| 10 | **总文件公式核对** | 「A 线的先不用管，是我的才找出来」 | 已查证：公式/图缺陷的原始文件都在 `D:\资料库\学习资源库\资料库\**`（A 线资料，只读）；`B-内容验收与学习体验.md` 本身**不含**公式与图片内容 → 按你的规则清掉，不用你动手 |

### 二、两把「钥匙」（2026-12-12 均已交付并实测）

| # | 要什么 | 现状（2026-12-12） | 填到哪 |
|---|---|---|---|
| 1 | **QQ 邮箱授权码** | 已填，邀请邮件走 `smtp.qq.com:465/SSL` 真发信（`email_sent=true`） | `backend/.env` 的 `APP_SMTP_PASSWORD=` |
| 2 | **AI 大模型 API Key** | 用户提供的是**阿里云百炼 DashScope** Key（不是 DeepSeek 官方）：`APP_GATEWAY_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode`（网关代码固定拼 `/v1/...`，这里**不带** `/v1`）、`APP_GATEWAY_DEFAULT_MODEL=qwen-plus`；已实测 `/v1/models` 200、`/v1/chat/completions` 200、应用内 `reply_source=llm`（`llm_call_logs.status=ok`，含 token/latency） | `backend/.env` 的 `APP_GATEWAY_API_KEY=` |

> ⚠️ 直连第三方 OpenAI 兼容端点时，**空间级 LLM 配置（设置页 / `PUT /api/v1/tutor/llm/config`）里的 `model_alias` 必须填真实模型名**（如 `qwen-plus`），默认的 `tutor_quality/tutor_lite` 是自建网关别名，直连时会 400（`llm_bad_request`）；已在本机把空间配置改为 `qwen-plus` / 回退 `qwen-turbo` 并复测通过。第三方模型暂未进 pricing 表，因此 `llm/cost` 会显示 `unpriced_calls > 0`、`cost_credits=null`（不影响调用）。

### 三、还没决定、但不卡任何事的一件事

| 事项 | 现状 | 什么时候需要 |
|---|---|---|
| 要不要往上游 `XingFengGG/personal-ai-learning` 开 PR | 现在的代码只在你自己的 fork 上；`origin` 我永不 push | 你哪天想让别人看/合并时一句话即可 |

> 这 10 件之外的事（代码、CI、迁移、e2e、文档）都还在我这边推进，不需要你介入。

---

## 与原总账的差异（明确取舍）

| 原路线（`FINAL_STATUS.md` §6） | 本清单 | 理由 |
|---|---|---|
| B 线先做 PG + Redis + 多 worker + pgvector（≈35 人日） | **推迟到阶段 2** | 单 Pi、≤10 人、单 worker 足够；向量回落 Python 余弦在 <1 万 chunk 无感 |
| 云解析真实通道列在 A 线首位 | **保持，但先做 0.4 的 AI 闭环** | 云解析需商务周期；AI 闭环 1 人日就能验证计费/熔断是否真通 |
| 体验 UI 9 条（≈24 人日） | **拆到阶段 1.3 / 1.5，只保留 5 条 E2E + 邀请页** | 内部试运行不需要 6 维筛选与画像页；先把「能点通」证明掉 |

> 一句话：**先证明「安全 + 真跑通 + 出事能发现」，再谈功能完整度。**

---

## AB 合并整改结果（2026-12-12 收口）

本轮把 2026-12-12《全项目差距报告》里能靠代码/公开数据关闭的项全部落地，明细证据见 `gap_fix/`（`knowledge/REPORT.md`、`material/REPORT.md`、`frontend/REPORT.md`、`release/REPORT.md`、`verify/*.txt`）。

| 差距 | 状态 | 结果 / 证据 |
|---|---|---|
| 知识图谱只有 3 学科、题-知识点关联仅 71 条 | ✅ 关闭 | `knowledge_nodes` 9,699→**14,677**（语文 868、英语 2,542、历史 644、地理 412、政治 340、科学 172）；`knowledge_edges` 3,483→**13,153**；`knowledge_node_questions` 71→**200,534**；`questions.knowledge_point_ids` 非空 66→**112,298（55.8%）**；孤儿/重复/悬挂 0；新链路 `review_status=pending`、既有 71 条不动 |
| 教材目录/课程大纲未入库；57 册目录待补 | 🟡 尽力关闭 | 新增 `curriculum_topics/outlines` 各 53 条、`source_documents` 51 条（幂等）；大学物理（马文蔚第 7 版 8 章/57 节/123 条）、大学化学（大连理工《无机化学》第 6 版 3 篇/18 章/76 节/223 条）按热门版补全；57 册中 35 册同版本已有文件、11 册新解析出 306 行目录；**46 册仍缺**（22 册无文本层、24 册字体编码/多栏），无 OCR 且不买书 → 不硬造 |
| 题目图片不渲染（1,341 个 asset，关联 239 张图/444 题） | ✅ 关闭 | 后端 `question_assets` 表 + `/questions/{id}/assets`、`/assets/{id}/file`（Alembic 018）；前端 `QuestionAssets.tsx` 懒加载/缺失角标/点击放大/404 占位；实测 606×128 JPEG 12,106 B、sha256 一致 |
| 判分键名/分数/全半角导致误判 | ✅ 关闭 | `practice/judge.ts` 支持 `expected` 键、`1/2`、小数与分数互认、NFKC 全半角、空白/末尾标点归一、0 分母保护；单测覆盖 |
| 邀请落地页缺失 | ✅ 关闭 | `/invite?token=` 自动接受，七类状态 + 14 条单测 |
| S1 prod 弱密钥可伪造 JWT | ✅ 关闭 | `Settings` model_validator（prod 拒默认/短密钥），`test_config.py` 25 passed |
| S2 授权信任 JWT `role`（伪造即管理员） | ✅ 关闭 | knowledge/tutor 等改查 DB `platform_role` + 成员角色；伪造 `X-Role: admin` 一律 403（`test_authz_matrix.py` 5 passed） |
| 登录/刷新/改密/邀请/删号无审计 | ✅ 关闭 | `identity/audit.py` 写 `audit_logs` + journal；失败不阻断主流程；`test_identity.py` 40 passed |
| 无数据导出 / 级联删除 | ✅ 关闭 | `GET /api/v1/identity/me/export`（attachment 全量）、`DELETE /api/v1/identity/me`（清个人数据/账号匿名化/成员 left/审计保留） |
| systemd 无 OnFailure、无心跳/磁盘/备份告警 | 🟡 代码就绪 | `alerts_check.sh`（心跳 300s、磁盘 85%、备份 36h，`--dry-run`）、`notify_failure.sh`（恒 0）、3 个 drop-in、timer、notify@ 模板；`bash -n` + dry-run 通过；**真机 systemctl stop / 磁盘满演练按约束未做** |
| `/metrics` 13 SQL、`load_samples` 全历史 | ✅ 关闭 | 单会话精确 **3 SQL**（有断言）；样本默认 30 天 + LIMIT 5000，6000 行 P95 用例通过 |
| AI Key 未接 | ✅ 关闭 | 阿里云 DashScope qwen-plus 真实调用 200，应用内 `reply_source=llm`、`llm_call_logs.status=ok`（见上文「两把钥匙」及 `gap_fix/verify/app_smoke3.txt`） |
| CI 首推未绿 | ✅（历史） | 上一提交 `4148ea5` 已全绿（run 48928579551，7/7）；本轮改动待重新推一次 CI |

**仍不闭合、需外部条件或用户决策的（诚实清单）**：46 册教材目录无合法免费文字源（#11 人教《信息科技》/#19《数据结构题集》需购买）；导出 JSON 无重新导入 API；告警通道需线上填真实 webhook；`/metrics` 仅验证 SQL 条数未测 PG 延迟；S1 只覆盖 `Settings` 构造路径；题库仍有 868 条 pending / 776 条 rejected 待人工复核；pgvector 与 KT 库未接；未成年人合规口径待用户确认。

## AB 合并整改结果（2026-12-12 第二轮：AI 接线收口）

学生视角走查（`gap_fix/student_walk/学生视角差距清单_20261212.md`）暴露的「AI 看着配好了、实际不可用」问题，本轮修完并实测。

| 差距 | 状态 | 结果 / 证据 |
|---|---|---|
| 默认空间把档位别名 `tutor_economy`/`tutor_lite` 当模型名发给网关 | ✅ 关闭 | `SqlLLMClient._model_name()`：真实模型名（`/v1/models` 探测列表内）原样、内置档位别名→`APP_GATEWAY_DEFAULT_MODEL`、自定义名原样；`test_tutor.py` 新增 6 条（129 passed）；**实测初中空间「生成大纲」由 0.7s 422 `llm_bad_request` 变为 200 / 25 节点 / model=qwen-plus** |
| 大纲 JSON 被 800 tokens 截断 → `outline_unparseable` | ✅ 关闭 | `curriculum._ask_model` 显式 `max_tokens=OUTLINE_MAX_TOKENS(4096)`；`test_curriculum_path.py::test_generate_outline_asks_for_long_output_budget`；实测服务端 33.4s 成功 |
| 前端大纲请求 20s 主动 abort（服务端要 30–40s） | ✅ 关闭 | `generateOutline()` 传 `timeoutMs: 90_000`；`api.timeout.test.ts` 2 条；vitest 通过 |
| CI 因 CI 注入 `APP_JWT_SECRET` 导致 S1 两条用例误红 | ✅ 关闭 | `test_config.py` 先 `monkeypatch.delenv`；run **48971987741 7/7 绿**（backend 2022 passed、边界 0 违规） |

**本轮仍未闭合**：`embed` 别名的向量模型无默认映射（直连第三方需显式配）；大纲生成仍是同步长请求（33s），未做成异步任务；`qwen-turbo` 回退同映射到默认模型，降级不再换更便宜的模型（只换熔断键）。
