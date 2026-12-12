# 题目规范化标签标准（2026-12-12 起强制）

> 目标：**每一道题**（无论来自哪个题库、哪次扩容导入）都必须带齐同一套标签，
> 让配卷、检索、学情分析、能力画像都建立在同一套口径上。
>
> 规则实现：`backend/app/modules/questions/tagging.py`（纯函数，无 IO）。
> 存量回填：`backend/scripts/backfill_question_tags.py`。
> 数据库迁移：`backend/alembic/versions/019_question_tags.py`。

## 1. 每道题必须有的 8 个标签列

`questions` 表新增 8 列（均可空，但**新题不许为空**，由导入链路强制写入）：

| 列 | 含义 | 取值口径 | 示例 |
| --- | --- | --- | --- |
| `grade` | 年级 | 七年级/八年级/九年级/高一…/大学/未分年级 | `七年级` |
| `semester` | 学期 | 上册/下册/全一册 | `上册` |
| `edition` | 教材版本 | 人教版/苏教版/…；通用/无/未知 → 空 | `人教版` |
| `domain` | 内容领域 | 来源 `source_ref.domain`，如「数与代数」「物质科学」 | `数与代数` |
| `chapter` | 章节 | 来源 `source_ref.chapter` 原样保留（便于回查教材） | `不等式与不等式组` |
| `unit` | 单元 | 来源 `source_ref.unit` | `第一单元` |
| `subject_family` | 学科大类 | 见第 3 节，约 23 类 | `math` |
| `ability_level` | 能力层级（Bloom） | 识记/理解/应用/分析/评价/创造 | `应用` |

规范化动作（`build_question_tags`）：

- 年级：从 `source_ref.grade` 提取中文年级；`大学数学类`、`考研数学二`、`计算机408`
  等大学标签统一归为 `大学`；缺失时按 `stage_tag` 兜底（`college` → `大学`，
  其余 → `未分年级`）。
- 学期/版本：`通用`、`无`、`未知` 视为空。
- 学科大类：见第 3 节的精确表 → 前缀表（`prox_*`/`college_*`/`medical_*`）→
  关键词兜底；识别不出时归 `general`（**报表里会单列，便于补映射**）。
- 能力层级：`source_ref.bloom` 优先（`综合` 归 `创造`）→ 题干行为动词
  （证明/求证→分析，计算/化简→应用，设计→创造…）→ 题型兜底
  （选择/判断→理解，填空→识记，计算→应用，证明/解答→分析）。
  权威口径仍是 Bloom，行为动词只是无标注来源时的确定性近似。

## 2. 知识点（`knowledge_point_ids`）也必须 100% 覆盖

标签列之外，每题必须至少关联一个 `knowledge_nodes` 节点，写回
`questions.knowledge_point_ids`（JSON 数组）并落 `knowledge_node_questions`。

存量补齐顺序（由细到粗，命中即停）：

1. `existing`：已有映射，原样保留（不重复写，幂等）；
2. `kp_name`：`source_ref.knowledge_points` 的标签名匹配现有图谱节点；
3. `chapter`：章节名匹配现有节点；
4. `unit`：单元名匹配现有节点；
5. `stem`：题干里出现节点名/核心术语（如「不等式组的应用」→「不等式组」）；
6. `textbook`：按年级+学期匹配教材根节点（如「七年级下册」）；
7. `coarse`：用清洗后的章节/单元/领域**自动建粗粒度知识点节点**
   （如「多元函数微分学」「内科学」），挂在自动学科根节点下；
8. `subject`：连章节都没有时挂学科根节点（如「数据结构」「会计」）。

自动节点统一标记：`graph_version='auto-tagging-2026.12'`、
`source_ref='auto-tagging:<subject>'`、`license_ref` 注明「仅标签、不含教材正文」，
链接 `review_status='pending'`（机器生成，待人工抽检）。人工整理图谱不受影响，
后续可用同一套 code 规则逐步替换自动节点。

## 3. 学科大类一览（`subject_family`）

语文/数学/英语/物理/化学/生物/历史/地理/政治/科学/信息技术/计算机/工程技术/
医学/经济/管理/法学/教育/人文社科/农林/健康/艺术/综合。

300+ 个来源学科标签（含 C-Eval、MMLU-ProX、医学考试、大学课程等）通过
`_SUBJECT_FAMILY_EXACT` 精确表 + `prox_*`/`college_*`/`medical_*` 前缀表 +
关键词表折叠到上述大类；展示名走 `subject_display_name()`（如
`data_structures` → 数据结构、`medical_内科学` → 内科学、`professional_accounting` → 会计）。

## 4. 能力图谱（能力维度 + 能力链接）

回填脚本会幂等创建 6 个 Bloom 能力维度（`capability_dimensions`，
`layer='generic_cognitive'`，code `bloom.remember` … `bloom.create`），并按
`ability_level` 给每题写一行 `question_capability_links`
（`source='rule:bloom'`，唯一约束 `(question_id, capability_id)`）。
后续接入学科专项能力（计算能力、阅读能力…）时，在同一张表加
`layer='subject'/'skill'` 的维度即可，题目侧不用改。

## 5. 新资料 / 扩容导入的强制流程

1. **导入必须走 `SqlQuestionBankService._create_in_session`**（HTTP
   `POST /questions/`、`POST /questions/import` 都经过它）。它现在会在落库前调用
   `build_question_tags`，把 8 个标签列一起写入；**不允许**写裸 SQL、绕过 service
   直接插 `questions`。
2. 来源 JSON 里能提供的字段请尽量放进 `source_ref`：
   `grade / semester / edition / domain / chapter / unit / knowledge_points / bloom`。
   没有的字段由规则兜底，但**有原始值一定保留**（回填以 `source_ref` 为准）。
3. 导入后跑一次覆盖率报表（见第 6 节），要求：
   - 标签 8 列覆盖率 100%；
   - `knowledge_point_ids` 覆盖率 100%（未匹配的会落粗粒度节点）；
   - 新增 `subject_family='general'` 的题必须逐条确认或补映射。
4. 若来源是全新学科/版本，先在本文件第 3 节补映射，再导入；补完跑单测。

## 6. 回填与验收命令

```bash
cd backend
# 试跑（只统计，不写库）
uv run python -m scripts.backfill_question_tags --dry-run
# 正式回填（幂等，可重复执行）
uv run python -m scripts.backfill_question_tags \
  --report var/backfill_question_tags.json
# 只跑标签单测
uv run pytest tests/modules/test_question_tagging.py -q
```

报表字段：`knowledge_point_coverage.before/after`、`tiers`（各命中层级题数）、
`ability_levels`、`grades`、`subject_families`、`auto_nodes`、`unresolved_subjects`。

## 7. 配卷（组卷）读取方式

`GET /api/v1/questions` 新增筛选参数：

`subject_family`、`grade`、`ability_level`、`chapter`（与原有 `subject`、
`stage_tag`、`knowledge_point_id`、`quality_grade` 并列，可组合、参与分页计数）。

题目详情/列表响应新增同名 8 个字段，配卷前端可直接按
「学科大类 + 年级 + 能力层级 + 章节 + 难度」取题。

## 8. 已知边界（诚实声明）

- 能力层级在**没有 Bloom 标注**的来源上由题型/动词近似，不是人工标注；
  学术用途需人工抽检或接入标注数据。
- 粗粒度自动知识点是「章节/单元/领域」级，不等于教材细目；它保证 100% 有标签，
  但不保证粒度一致，后续应按学科逐步用人工图谱替换。
- 自动节点与链接的 `review_status='pending'`，未做人工审核，不应对外宣称「已审核」。
- 学科大类识别不出的题（当前只有 `prox_other`、`global_facts`）记为 `general`，
  属于已知可接受缺口，新增来源时优先补表。
