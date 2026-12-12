# 第三方依赖许可证清单（inventory）

> 本文件由 [`backend/scripts/license_check.py`](../../backend/scripts/license_check.py)
> 的 `--render-md` 从 [`inventory.json`](inventory.json) 生成，**不要手改**。
> 改许可证信息请改 `inventory.json`，然后执行
> `cd backend && uv run python -m scripts.license_check --render-md`。
> 归档规则见 [`README.md`](README.md)，白名单见 [`allowlist.json`](allowlist.json)。

口径：

- 只登记 **直接依赖**（含 dev / 可选），不展开传递依赖；传递依赖由各自的直接依赖负责。
- 许可证只写 SPDX 名称与出处，**不复制上游 LICENSE 原文**；原文未归档的条目统一标 `TODO`。
- 默认门禁只检查 `backend/pyproject.toml` 与 `frontend/package.json`；
  `requirements-eval.txt` / `requirements-offline.txt` 里的可选依赖需要 `--include-optional`。
- `UNKNOWN` 会让门禁失败（`--include-optional` 模式下立即生效）；不要为了通过而猜许可证。

| 范围 | 数量 | 门禁口径 |
| --- | --- | --- |
| 后端 | 19 | 默认检查 |
| 前端 | 11 | 默认检查 |
| 可选离线/评估 | 8 | 仅 `--include-optional` |
| 合计 | 38 | — |

## 后端（backend/pyproject.toml）

| 包名 | 版本 | 许可证 | 来源 | 状态 | LICENSE 原文 / 获取方式 |
| --- | --- | --- | --- | --- | --- |
| `aiosqlite` | 0.22.1 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/aiosqlite-0.22.1.dist-info/licenses/ |
| `alembic` | 1.20.1 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/alembic-1.20.1.dist-info/licenses/ |
| `arq` | 0.28.0 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/arq-0.28.0.dist-info/ 或 sdist 内 LICENSE |
| `asyncpg` | 0.32.0 | Apache-2.0 | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/asyncpg-0.32.0.dist-info/licenses/ |
| `bcrypt` | 4.3.0 | Apache-2.0 | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/bcrypt-4.3.0.dist-info/licenses/ |
| `fastapi` | 0.165.1 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/fastapi-0.165.1.dist-info/licenses/ 或 sdist 内 LICENSE |
| `httpx` | 0.29.0 | BSD-3-Clause | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/httpx-0.29.0.dist-info/licenses/ |
| `pydantic` | 2.14.4 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/pydantic-2.14.4.dist-info/licenses/ |
| `pydantic-settings` | 2.16.4 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/pydantic_settings-2.16.4.dist-info/licenses/ |
| `pyjwt` | 2.15.1 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/pyjwt-2.15.1.dist-info/licenses/ |
| `pypdf` | 5.1.0 | BSD-3-Clause | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/pypdf-5.1.0.dist-info/licenses/ |
| `pytest` | 8.4.2 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/pytest-8.4.2.dist-info/licenses/ |
| `pytest-asyncio` | 0.26.0 | Apache-2.0 | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/pytest_asyncio-0.26.0.dist-info/licenses/ |
| `python-docx` | 1.1.2 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/python_docx-1.1.2.dist-info/licenses/ |
| `rapidfuzz` | 3.14.7 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/rapidfuzz-3.14.7.dist-info/licenses/ |
| `redis` | 6.4.0 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/redis-6.4.0.dist-info/licenses/ |
| `sqlalchemy` | 2.0.58 | MIT | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/sqlalchemy-2.0.58.dist-info/licenses/ |
| `sympy` | 1.14.0 | BSD-3-Clause | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/sympy-1.14.0.dist-info/licenses/ |
| `uvicorn` | 0.55.0 | BSD-3-Clause | backend/pyproject.toml | 已登记（原文待归档） | TODO：backend/.venv/Lib/site-packages/uvicorn-0.55.0.dist-info/licenses/ |

## 前端（frontend/package.json）

| 包名 | 版本 | 许可证 | 来源 | 状态 | LICENSE 原文 / 获取方式 |
| --- | --- | --- | --- | --- | --- |
| `@playwright/test` | 1.65.2 | Apache-2.0 | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/@playwright/test/LICENSE（Apache-2.0，已存在，未归档） |
| `@types/react` | 18.3.32 | MIT | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/@types/react/LICENSE（DefinitelyTyped，已存在，未归档） |
| `@types/react-dom` | 18.3.1 | MIT | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/@types/react-dom/LICENSE（已存在，未归档） |
| `@vitejs/plugin-react` | 4.3.4 | MIT | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/@vitejs/plugin-react/LICENSE（已存在，未归档） |
| `katex` | 0.19.1 | MIT | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/katex/LICENSE（已随包安装，未归档） |
| `react` | 18.3.1 | MIT | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/react/LICENSE（已存在，未归档） |
| `react-dom` | 18.3.1 | MIT | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/react-dom/LICENSE（已存在，未归档） |
| `react-router-dom` | 6.30.6 | MIT | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/react-router-dom/LICENSE.md（已存在，未归档） |
| `typescript` | 5.7.2 | Apache-2.0 | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/typescript/LICENSE.txt（已存在，未归档） |
| `vite` | 6.4.6 | MIT | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/vite/LICENSE.md（已存在，未归档） |
| `vitest` | 2.1.9 | MIT | frontend/package.json | 已登记（原文待归档） | TODO：frontend/node_modules/.pnpm/vitest@2.1.9/node_modules/vitest/LICENSE.md（已存在，未归档） |

## 可选离线/评估依赖（requirements-eval.txt / requirements-offline.txt）

| 包名 | 版本 | 许可证 | 来源 | 状态 | LICENSE 原文 / 获取方式 |
| --- | --- | --- | --- | --- | --- |
| `fsrs` | >=6.0,<7.0（uv.lock 未收录） | MIT | backend/requirements-offline.txt | 已登记（原文待归档） | TODO：离线 venv 内 fsrs-*.dist-info/licenses/，或 sdist 内 LICENSE |
| `fsrs-optimizer` | >=5.0,<6.0（uv.lock 未收录） | BSD-3-Clause | backend/requirements-offline.txt | 已登记（原文待归档） | TODO：离线 venv 内 fsrs_optimizer-*.dist-info/licenses/ |
| `numpy` | >=1.26,<3.0（uv.lock 未收录） | BSD-3-Clause | backend/requirements-offline.txt | 已登记（原文待归档） | TODO：离线 venv 内 numpy-*.dist-info/licenses/ |
| `pandas` | >=2.2,<3.0（uv.lock 未收录） | BSD-3-Clause | backend/requirements-offline.txt | 已登记（原文待归档） | TODO：离线 venv 内 pandas-*.dist-info/licenses/ |
| `py-irt` | >=0.4,<1（uv.lock 未收录） | MIT | backend/requirements-eval.txt | 已登记（原文待归档） | TODO：离线评估 venv 内 py_irt-*.dist-info/licenses/（首次 import 前） |
| `pybkt` | >=1.5,<2（uv.lock 未收录） | MIT | backend/requirements-eval.txt | 已登记（原文待归档） | TODO：离线评估 venv 内 pybkt-*.dist-info/licenses/，或 sdist 内 LICENSE（首次 import 前） |
| `pyedmine` | git+https://github.com/bigdata-ustc/EduKTM.git@v1.0.0（uv.lock 未收录） | UNKNOWN | backend/requirements-eval.txt | 未核实（阻断 --include-optional） | TODO：先归档 EduKTM@v1.0.0 仓库根 LICENSE 原文，再登记 SPDX 名称；务必 git 固定 tag 后核对 |
| `torch` | >=2.3,<3.0（uv.lock 未收录） | BSD-3-Clause | backend/requirements-offline.txt | 已登记（原文待归档） | TODO：离线 venv 内 torch-*.dist-info/licenses/（wheel 体积大，只归档 LICENSE 与 NOTICE） |

## 待人工核实（UNKNOWN）

这些包的许可证资料互相冲突或缺失，门禁按 UNKNOWN 处理；归档原文并核实前不要放行：

- `pyedmine`
  - 结论：资料冲突：项目书 v2.1 称仓库标注 Apache-2.0，但 docs/integrations/offline_evaluation.md §7.2 明确『未核实』。按 UNKNOWN 处理，归档前只允许离线研究，不得进生产。
  - 获取方式：TODO：先归档 EduKTM@v1.0.0 仓库根 LICENSE 原文，再登记 SPDX 名称；务必 git 固定 tag 后核对
