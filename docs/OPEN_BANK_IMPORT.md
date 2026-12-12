# 开源题库扩容导入（open_bank 通道）

第一阶段题库扩容：把 [margrop/wrong-notebook-question-bank](https://github.com/margrop/wrong-notebook-question-bank)
的 33 个开源题库包导入 `questions` 表，补上原本为空的小学（`stage_tag=primary`）
和高中（`stage_tag=high`）两段，同时保留来源、许可、原题 id、知识点名等溯源信息。

## 数据来源与许可（合规记录）

| 上游数据集 | 学段 | 题量 | 许可 |
| --- | --- | --- | --- |
| `cmath/cmath-primary-math` | 小学 | 600 | CC-BY-4.0 |
| `ai-math-thinking/*`（4 包） | 小学 | 867 | CC-BY-NC-4.0 |
| `tal-scq5k/*`（3 包） | 小学/初中/高中 | 4,052 | MIT |
| `taxonomy/*`（10 包，初中部分为既有数据，未重复导入） | 小学/高中 | 9,188 | CC-BY-NC-4.0 |
| `gaokao/*`（8 包） | 高中 | 3,065 | Apache-2.0 |

说明：

* 单题许可写在 `questions.source_ref.license`，可逐题审计；`source_ref.dataset`
  指向上游题库包 id，`source_ref.bank_question_id` 是上游题目 id。
* CC-BY-NC-4.0 数据仅可用于非商业用途；若将来商业化，需替换这批数据。
* 上游仓库自身的索引/脚手架代码为 MIT，数据仍按上表各自许可分发。

## 导入结果（`feat/ab-merge`，2026-12-13）

* 导入前：201,214 题（仅 `middle` 138,100 + `college` 63,114）；
* 导入后：**217,727 题**，新增 16,513 题：
  * `primary` 9,188 / `high` 6,739 / `middle`（TAL 初中新增）586；
  * 年级覆盖：一～六年级 6,625 题、高一/高二/高三 5,836 题、未分年级 4,052 题；
  * 学科：math 8,619、english 2,421、chinese 2,200、science 1,036、physics 832、
    history 472、politics 433、biology 288、chemistry 143、geography 69；
* 图片：题库包内联 `figureSvg` 落盘为 `question_assets`（role=`stem`、
  status=`bound`、mime=`image/svg+xml`）共 171 张，刷题页可直接渲染；
* 标签：导入即写 `grade/semester/edition/domain/chapter/unit/subject_family/ability_level`，
  随后 `scripts.backfill_question_tags` 完成知识点映射——**217,727 题 100% 有年级、
  知识点、能力层级**（新增 22,601 条题目-知识点链接、16,513 条能力链接）。

## 复现步骤（在 `backend/` 下）

```bash
# 1) 把题库包 staging 到本地（GitHub API 下载，不动仓库）
uv run python -m scripts.import_open_question_bank \
    --path D:/deep工作区/gap_fix/qbank_staging --dry-run   # 先看统计
uv run python -m scripts.import_open_question_bank \
    --path D:/deep工作区/gap_fix/qbank_staging             # 真正写库

# 2) 知识点映射 + 能力链接（幂等，可重复跑）
uv run python -m scripts.backfill_question_tags
```

要点：

* 去重键 = 题干 NFKC + 小写 + 去空白/标点；已存在的题不会重复插入
  （本次 5,566 题因库里已有被跳过、382 题批内重复被跳过）。
* 学段映射：`primary → primary`、`junior_high → middle`、`senior_high → high`；
  小学段配置见 `defaults.json → stage_profiles.primary`（容量按低龄学生下调）。
* 题型映射：`single_choice/multiple_choice → choice`、`fill_blank → fill`、
  `solution → simple_calc`、`judgment → judge`。
* 脚本是运维脚本，直接 sqlite3 批量写 `dev.db`（16.5k 题 1.3 秒）；产品运行时
  导入仍走 ORM 链路，两边共用 `app.modules.questions.tagging` 同一套标签规则。
* `--skip-stages high,primary` 只补当前学段的新题；`--limit N` 可用于灰度。
