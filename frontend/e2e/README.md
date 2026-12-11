# B4 端到端验收（Playwright）

跑在**真实 PostgreSQL + Redis**上，不 mock 数据库、不 mock 鉴权。

| 组 | 文件 | 验的是什么 |
| --- | --- | --- |
| 1 | `01-entry.spec.ts` | 入口 JS 冒烟：首页/关键路由能挂载、无未捕获异常、登录是真实表单交互 |
| 2 | `02-no-answer-leak.spec.ts` | 取题防泄题：学员视图擦掉 `answer`/`solution_steps`，教师视图仍有；详情页（已知缺陷，见下） |
| 3 | `03-stage-isolation.spec.ts` | 两学段隔离：初中看不到大学题（列表 + 按 ID 直取 + 直接输 URL 三条路） |
| 4 | `04-review-publish.spec.ts` | 审核发布：学生投稿 → 管理员通过 → 公共题库可查；非管理员审核被拒 |
| 5 | `05-observability.spec.ts` | 日志与告警：health 反映 DB 真实连通、错误带 `request_id` 且头体一致、认证失败不泄露账号是否存在 |
| 6 | `06-attachment-restore.spec.ts` | 带附件的备份恢复：附件落盘 + 恢复演练产出可核对的 RPO/RTO + 备份里真有附件归档 |

## 前置

```bash
# 1) PostgreSQL 16（含 pgvector）与 Redis 在跑；本机约定端口 55432 / 6380
#    连接串、端口都能用环境变量覆盖，见 frontend/playwright.config.ts

# 2) 迁移到 head（演练会校验 alembic_version）
cd backend && .venv/bin/python -m alembic upgrade head   # Windows: .venv\Scripts\python.exe

# 3) 种子数据（幂等；ID 是 uuid5 派生的固定值，用例直接断言）
cd backend && .venv/bin/python -m scripts.seed_b4_e2e --write-fixtures
```

`backend/scripts/seed_b4_e2e.py` 会重建两个空间（初中/大学）、教师（platform admin）与两名学生、
四道带 `B4-FIXTURE` 前缀的题（已发布/待审/跨学段/个人），并把 ID 写进 `frontend/e2e/.fixtures.json`（不入库）。

## 跑

```bash
cd frontend
pnpm e2e                 # 全量（Playwright 自己拉起后端 :8001 + 前端 :5174）
pnpm e2e 05-observability.spec.ts
pnpm e2e:report          # 打开上一次的 HTML 报告（CI 里才生成）
```

后端由 `backend/scripts/serve_e2e.py` 启动：和 `uvicorn app.main:app` 唯一区别是把登录失败限流阈值
放宽到 1000（限流代码照跑，只是不会在反复重跑时把替身账号锁死 15 分钟）。

## 已知缺陷（用 `test.fail()` 标成预期失败，修好后会变红提醒去掉标记）

* **B4-D1** 题目详情页对学员渲染「标准答案 / 解题步骤」。列表与 API 都擦干净了，只有详情页没有。
  修复点：详情页按角色隐藏答案区（与 `GET /questions?view=student` 同一套口径）。

## 注意

* 用例串行（`workers: 1`）：第 4 组会改题库状态，并行会让断言随机竞态。
* 端口被占时 `reuseExistingServer` 会复用已在跑的服务——如果你手动起过一个**未放宽限流**的后端，
  连跑多次可能遇到 429；重启那个后端即可。
* Windows 上默认用系统 Edge（`channel: 'msedge'`）；Linux/CI 用 `pnpm exec playwright install chromium`。