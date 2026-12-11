# 更新日志

## 2026-12-09

### 新增

- **标定结果契约**：新增 `calibration_params` 表与 `questions.statistical_difficulty` 可空列（迁移 `010_calibration_params`），新增默认关闭的 `APP_CALIBRATION_ENABLED` 开关；迁移支持可逆升降级，旧数据不受影响。
- **ARQ 可选异步通道**：新增 ARQ worker 与入队路径，`APP_ARQ_ENABLED` 默认关闭；Redis 缺失或入队失败时自动回退现有 BackgroundTasks / DB 轮询，导入流程不中断。
- **独立 eval-worker**：新增 `backend/eval_worker/`，接入 py-irt、edmine（PyEdmine）、fsrs-optimizer；独立依赖与镜像，torch 不进主 API 镜像。样本不足、依赖缺失或模型异常时只记录报告、不写库。
- **学习数据脊柱**：新增显式计划驱动的题↔知识点映射（幂等、可撤销、不跨空间），配套 CLI `scripts/map_question_knowledge.py`；课程「下一节点」在 A2 映射为空时可按知识点回退取题。
- **学习资源库入库**：提交题库 JSON 与 Markdown 等文本资源；114 个 PDF（约 2.86 GB）因 GitHub 单文件 100 MB 限制不入库，改为 `学习资源库/PDF清单.csv`（路径、字节数、SHA256），可据清单在本地恢复。

### 变更

- **标定结果参与选题**：`statistical_difficulty` 仅在 `APP_CALIBRATION_ENABLED=true` 时参与选题难度区间与排序；IRT logit 经 `sigmoid(b)` 映射为 0..1 难度代理，`|b|>6` 视为异常回退人工难度。开关关闭时行为与之前完全一致。
- **标定尺度隔离**：只有 `scale=irt_logit` 的模型允许写 `statistical_difficulty`；FSRS 等非 IRT 尺度只写 `calibration_params` 台账，不污染题目难度列。
- **课程回退收紧**：按知识点回退的候选限定为 `public/space + published`，排除个人题、空间草稿与未发布公共题。
- **迁移合并**：合并远程 `main` 后新增 `011_merge_calibration_tutor`，把 tutor 迁移线与标定迁移线合并为单头，避免 `alembic upgrade head` 多头失败。
- **许可证登记**：登记 `edmine`（PyEdmine 的真实发行名，MIT）、arq（MIT）、torch（BSD-3-Clause）、py-irt（MIT）、fsrs-optimizer（BSD-3-Clause）；`PyEdmine` 标注为同源别名。

### 测试与门禁

- 合并后全量后端：`1459 passed, 8 skipped`（8 项均为未设置 `PG_TEST_URL` 的 PG 专项），`check_boundaries` 0 违规。
- 许可证：`license_check` PASS（26 依赖），`--include-optional` PASS（35 依赖）。
- 新增覆盖：标定契约、ARQ 降级、eval-worker 尺度门禁、学习脊柱端到端、课程发布边界、标定驱动选题。

### 已知限制

- 约 19.3 万道已导入题目尚未写知识点映射；映射采用显式计划文件，不按关键词猜测，需要按学科提供真实映射计划后才能产生学习效果。
- `backend/app/modules/evaluation/adapters.py` 仍探测 `pyedmine`，与真实 import 名 `edmine` 不一致；该文件属于未提交的在建工作，本次未改动，合并时需一并对齐。
- 本机无 Docker，eval-worker / ARQ worker 镜像未实际构建；上线前需在有 Docker 的环境构建并验证。

### 回滚

- 关闭开关即可恢复原行为：`APP_ARQ_ENABLED=false`、`APP_CALIBRATION_ENABLED=false`。
- 数据库回滚：`alembic downgrade 009_shadow_predictions`（会删除 `calibration_params` 与 `statistical_difficulty` 列）。
- 代码回滚：revert 本次提交；`学习资源库/` 的 PDF 未入库，不受影响。
