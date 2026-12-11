# 记忆模块 · 阶段 3B 报告（规则式抽取 + 冲突/近重复治理）

| 项 | 内容 |
|---|---|
| 阶段 | 3B（形成与治理，已完成本阶段范围） |
| 日期 | 2026-12-10 |
| 授权 | ADR-001 `accepted`；项目负责人批准「子代理实现、主 Agent 验收」 |
| 契约状态 | `proposed-baseline`，认知方**尚未签认**，本报告不代签 |
| 迁移基线 | head `014_memory_retrieval_indexes`（3B 不新增迁移；复用 012 的 `memory_conflict`） |
| 依赖 | `rapidfuzz` 3.14.7（MIT）为既有依赖，本阶段只增加唯一薄封装与调用 |

## ① 交付清单

| 交付 | 位置 | 状态 |
|---|---|---|
| 字面相似度薄封装（唯一 import rapidfuzz 处） | `backend/app/adapters/text_similarity.py` | 已验证 |
| 三档分类 + 冲突检测（只读）/ 记录（`detected`） | `backend/app/modules/memory/governance/conflicts.py` | 已验证 |
| 规则式候选抽取（中/英，确定性、不落库） | `backend/app/modules/memory/extractor/rules.py` | 已验证 |
| 适配器测试 | `backend/tests/adapters/test_text_similarity.py` | 23 passed（与治理合计） |
| 治理测试 | `backend/tests/modules/test_memory_governance.py` | 见下 |
| 抽取测试 | `backend/tests/modules/test_memory_extractor.py` | 21 passed |

## ② 关键裁决

| 事项 | 口径 |
|---|---|
| rapidfuzz 使用边界 | 只在 `app/adapters/text_similarity.py` import；模块内只经 kernel/适配器间接使用 |
| 相似度口径 | `fuzz.WRatio`（NFKC + 空白折叠 + casefold），0–100；空串返回 0，不抛异常 |
| 三档阈值 | `>=95` 重复；`<85` 冲突；`85–95` 模糊地带判 `distinct` 且零动作（避免误判改写） |
| 冲突比较范围 | 同账号 + 同 `subject_key` + 同 `predicate` + `accepted` + `valid_to IS NULL` + 未软删；排除自身与被取代目标；不按 `space_id` |
| 冲突落库 | 只写一条 `memory_conflict(kind=fixed, status=detected, winner/resolution=NULL)`，成员 id 去重排序；**不改断言状态、不写变更流**（DP-3 未确认） |
| 冲突幂等 | 同槽位、成员集合相同的 `detected/conflicting` 冲突复用，不重复插行 |
| 抽取定位 | 只产出 `ai_extraction` **候选**；不落库、不接 LLM/网关、不做语义；必须经用户确认才可进入 `accepted` |
| 抽取规则 | preference/goal/constraint/difficulty/habit/style 的中英文明确句式；`confidence` 固定启发值（0.5/0.6，未校准） |

## ③ 验证证据（主 Agent 复跑）

```
uv run pytest tests/adapters/test_text_similarity.py \
  tests/modules/test_memory_extractor.py tests/modules/test_memory_governance.py -q
→ 44 passed in 15.62s

uv run python -m scripts.check_boundaries
→ OK: 0 boundary violations (284 files checked)

uv run python -m scripts.license_check
→ PASS: all licenses within allowlist（含 rapidfuzz MIT）
```

## ④ 已知限制与风险

1. **字面级而非语义级**：同义改写可能只有 ~43 分，会被判为冲突或无关；语义近重复仍需
   embedding（3A 检索层）而不能靠本层。
2. **模糊地带不动作**：85–95 分的改写会被忽略，可能漏检真实近重复；阈值需真实语料校准。
3. **冲突只累积不裁决**：DP-3 未确认，`winner/resolution` 留空；后续需用户裁决/治理服务。
4. **未接写路径与 HTTP**：`ConflictDetector` 与 `RuleBasedExtractor` 是库能力，尚未接入
   `service.create_fact` / 新治理写入口（阶段 5 再定），因此当前线上行为不变。
5. **I3 槽位约束**：同一 `(user_id, subject_key, predicate)` 至多一条 `accepted` 当前有效；
   检测面向 `proposed` 候选，已 `accepted` 的双方不能同时占槽。

## ⑤ 下一步

1. 阶段 3C/治理裁决（需项目负责人确认 DP-3）：冲突分级、用户确认流、胜者写回与变更流。
2. 阶段 4：生命周期与删除传播（软删保留期、引用反查、擦除作业仍只 dry-run）。
3. 阶段 5：把检索/抽取/治理接入真实只读消费方与写路径；契约保持 `proposed-baseline`。
