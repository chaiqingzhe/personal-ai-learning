# `docs/examples/` — 可直接导入的题库、资料与一键装内容脚本

配套文档：**[../BUILD_DB_QUESTIONBANK_LIBRARY.md](../BUILD_DB_QUESTIONBANK_LIBRARY.md)**（建库 / 题库 / 资料库 / 检索的完整搭建步骤）。

| 文件 | 用途 |
|---|---|
| `build_content.py` | 一键装内容（只用 Python 标准库）：登录 → 切 space → 导入题库 → 上传资料 → 提交解析 → 等终态 → 检索验证。**幂等，可重复跑**。 |
| `questions.college-math.sample.json` | 8 道大学数学示例题（选择 / 填空 / 简单计算），`{items:[...]}` 信封，可直接 `POST /api/v1/questions/import`。 |
| `questions.middle-math.sample.json` | 8 道初中数学示例题。**注意学段过滤**：目标 space 的 `stage_tag` 不是 `middle` 时，这批题导入后不会出现在默认列表（见下文）。 |
| `materials/*.md` | 两份文本资料（极限与连续 / 导数与微分），走本地 `text_passthrough` 解析通道。 |

## 快速使用

```bash
# 只看会做什么，不写库
python docs/examples/build_content.py --dry-run \
  --questions docs/examples/questions.college-math.sample.json \
  --materials docs/examples/materials --search 极限

# 真跑（密码可用环境变量 PAL_PASSWORD，避免进 shell history）
PAL_PASSWORD='***' python docs/examples/build_content.py \
  --base-url http://192.168.4.1:8084/api/v1 \
  --email admin@local.lan \
  --questions docs/examples/questions.college-math.sample.json \
  --materials docs/examples/materials \
  --search 极限
```

脚本在 2026-12-06 对树莓派 `192.168.4.1:8084` 实测通过：

```
题库导入：created=8 duplicate=0 failed=0
资料上传：导数与微分.md → document=9920c411 status=pending reused=False
   解析任务：status=succeeded channel=text_passthrough chunks=11 err=None
检索「导数」：命中 3 块，cached=False
   route keyword: ok
   route vector: skipped no_embeddings
```

再跑一次是**幂等**的：`created=0 duplicate=8`，资料 `reused=True` 且已解析则跳过。

## 学段（stage_tag）语义

后端把「当前 space 的学段」写进 token，题库可见性按它过滤：

- `public` 题：`stage_tag == 当前 space 学段` 且 `status=published`；
- `space` 题：`space_id == 当前 space` 且 `stage_tag == 当前 space 学段`；
- `personal` 题：只看 `owner_user_id`（与 space 无关）。

所以：

- 目标 space 是 `college` → 用 `questions.college-math.sample.json`；
- 想练初中数学 → 先 `PATCH /api/v1/identity/spaces/{space_id}` 把 `stage_tag` 改成 `middle`，或新建一个 middle 空间，再用 `questions.middle-math.sample.json`；
- 知识图谱的 seed（`python -m app.modules.knowledge.seed`）是 **middle 数学** 示例，导 college 题时不要硬关联这些节点。

## 字段约束（导入最常见 422 的原因）

后端 `ImportItemIn` 继承 `QuestionCreateIn`，`extra="forbid"`：**只允许**下列字段，多一个就整条失败。

```
scope, stage_tag, subject, question_type, stem, options, answer,
solution_steps, error_taxonomy, knowledge_point_ids, difficulty,
status, source, source_ref, quality_evidence, idempotency_key
```

- `scope` 只接受 `public | space | personal`；`public` 需要平台管理员；
- `status` 在导入里只接受 `draft | pending`（`public` 会被后端直接置 `published`）；
- `knowledge_point_ids` 必须是已存在且当前 space 可见的 `knowledge_nodes.id`（UUID）；
- `difficulty` 是 `0.0 ~ 1.0`；`answer` 至少给 `{"value": "..."}`；
- 每题带唯一 `idempotency_key` 最稳（示例文件已带），重复导入记为 `duplicate` 而不是重复建题。