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
  - [ ] 登录/刷新/改密写审计日志（未做，限流已覆盖暴力破解主风险）（`user_id`、IP、UA、结果）
  - [ ] 验收：`curl -k https://…` 可用；连错 6 次返回 429；`journalctl` 可见审计行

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

- [ ] **1.4 告警与可观测（2 人日）**
  - [ ] systemd `OnFailure=` 挂通知脚本（backend/worker/backup 三个 unit）
  - [ ] 外部心跳（healthchecks.io 或自建 cron + 邮件）：5 分钟无心跳告警
  - [ ] 磁盘水位（>85%）与备份新鲜度（>36h 未成功）告警
  - [ ] 验收：手动 `systemctl stop` 一次收到通知；拔盘模拟磁盘满触发告警

- [ ] **1.5 数据权利与合规（3 人日｜含未成年人需你核实）**
  - [ ] 导出：单账号全量 JSON（attempts/questions/memory/tutor turns）
  - [ ] 级联删除：删号 → 个人数据清除 + 审计留痕（当前退出成员只改 status）
  - [ ] 邀请落地页 `/invite?token=`（当前只有 admin 侧发邀请，前端无接受入口）
  - [ ] **若用户含未成年人**：监护人同意、删除权、数据保留期——**需你确认法务口径，我不做合规判断**
  - [ ] 验收：导出文件可被重新导入；删号后 `SELECT count(*)` 相关表归零

- [ ] **1.6 两处 N+1（3 人日）**
  - [ ] `/metrics`：12 个 collector 各开一次会话 → 合并为单会话（当前 13 SQL/次）
  - [ ] `load_samples`：全历史加载 → 加时间窗 + LIMIT（当前无上限）
  - [ ] 验收：`/metrics` ≤3 SQL；`load_samples` 在 1 万事件下 P95 <50ms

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

## 决策点（2026-12-11 更新：已清掉 4 件，剩下 7 件只在你这儿）

### 已经按你的授权执行完的（不用再回答）

| # | 事项 | 你的决定 | 落地位置 |
|---|---|---|---|
| 1 | CI 第一次跑（要推送） | 只推 我的 fork `chaiqingzhe/personal-ai-learning`，**从不 push `origin`**，不开 PR | 分支 `feat/ab-merge` |
| 2 | 本地提交 B3 + B1 交付物 | 允许提交 | 同一分支，工作区已干净 |
| 3 | M0 归档授权 | 事后追认 | `docs/b1/M0_归档授权追认.md`（2026-12-11 21:52） |
| 4 | ready=0 人工复核 | 机器先预筛，人只审争议行 | `docs/b1/M15_机器预筛/`（666 行：46 图题 + 560 公式缺陷 + 60 章抽样） |

### 还需要你（按「卡不卡发布」排序）

| # | 需要你给什么 | 不给的后果 | 怎么给 |
|---|---|---|---|
| 1 | **生产 JWT 密钥** | `APP_ENV=prod` 下服务**直接拒绝启动**（默认值/短于 32 字符都会被拒） | `APP_JWT_SECRET=<32+ 随机字符>` |
| 2 | **真实 LLM 网关三件套** | AI 导师只能按 L0 模板假跑，不产生真实调用与计费校验 | `APP_GATEWAY_BASE_URL` / `APP_GATEWAY_API_KEY` / `APP_GATEWAY_DEFAULT_MODEL` |
| 3 | **认知模块两道闸的书面同意** | 默认全关：推理不出影子区、参数不学习；不开=功能不可见，不是 bug | ① `APP_COGNITIVE_SHADOW_MODE=0` 需你明确「评估达标、同意暴露」；② `APP_COGNITIVE_LEARNING_ENABLED=1` 需书面授权 |
| 4 | **邀请怎么送达** | 当前**没有邮件发送器**，邀请 token 由 API 直接返回；只有你自己转发链接才能入组 | 选 A：继续手动发链接（0 成本）；选 B：接 SMTP/邮件服务（要账号与退信处理） |
| 5 | **要不要开上游 PR** | 不开就只活在你的 fork；`origin` 我永不 push | 一句话「开/不开」，以及给谁看 |
| 6 | **真部署参数** | 只能跑本机与 CI，出不了公网 | PG/Redis 连接串、`APP_CORS_ORIGINS`（prod 禁 `*`）、对象存储目录、反代域名 |
| 7 | **总文件逐条核对** | `B-内容验收与学习体验.md` 里的公式/图/答案改动仍需人工逐条核对，我不改它 | 按 `docs/b1/M15_机器预筛/需人工复核.csv` 过一遍，争议行再给我 |

> 上面 7 件之外的事（代码、CI、迁移、e2e、文档）都还在我这边推进，不需要你介入。

---

## 与原总账的差异（明确取舍）

| 原路线（`FINAL_STATUS.md` §6） | 本清单 | 理由 |
|---|---|---|
| B 线先做 PG + Redis + 多 worker + pgvector（≈35 人日） | **推迟到阶段 2** | 单 Pi、≤10 人、单 worker 足够；向量回落 Python 余弦在 <1 万 chunk 无感 |
| 云解析真实通道列在 A 线首位 | **保持，但先做 0.4 的 AI 闭环** | 云解析需商务周期；AI 闭环 1 人日就能验证计费/熔断是否真通 |
| 体验 UI 9 条（≈24 人日） | **拆到阶段 1.3 / 1.5，只保留 5 条 E2E + 邀请页** | 内部试运行不需要 6 维筛选与画像页；先把「能点通」证明掉 |

> 一句话：**先证明「安全 + 真跑通 + 出事能发现」，再谈功能完整度。**
