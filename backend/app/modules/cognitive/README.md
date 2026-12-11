# 新模块脚手架（`_template`）

`_template` 目录以 `_` 开头，**不会**被注册器自动发现。请用脚本从它复制出一个
真实模块，不要直接改 `_template`。

## 加模块三步走

### 第 1 步：生成目录

在 `backend/` 下执行：

```bash
uv run python -m scripts.new_module <module_name>
```

`<module_name>` 必须是 snake_case（例如 `question_bank`、`review`）。脚本会：

- 创建 `app/modules/<module_name>/`；
- 把模板中的 `cognitive` 替换成真实模块名；
- 打印后续检查命令；
- 不会覆盖已存在的目录。

复制出的模块会自动挂载到 `/api/v1/cognitive`。生成后确认
`app/modules/<module_name>/module.py` 里：

```python
name = "<module_name>"      # 必须与目录名一致
depends_on = ()             # 只能填已存在的模块名，禁止自依赖/环
router = api_router         # 自动挂到 /api/v1/<module_name>
module = TemplateModule()   # 必须导出名为 module 的对象
```

如果依赖其他模块，在 `depends_on` 中声明；启动顺序由注册器拓扑排序，关闭时逆序。

### 第 2 步：写契约与实现（遵守模块边界）

- 需要给其他模块调用的抽象接口/数据结构放 `contracts.py`；其他模块只能 import
  `app.modules.<module_name>.contracts`，**禁止** import 本模块的
  `models` / `service` / `api` / `schemas`。
- 需要全局共享的能力（LLM、检索、证据写入、调度等）依赖
  `app/kernel/contracts/*` 的 ABC，不要自己实现第二份。
- 模块内服务在 `startup(ctx)` 注册：

  ```python
  ctx.register_service(MyContract, MyImplementation())
  ```

  其他模块通过 `ctx.get_service(MyContract)` 获取；缺失时抛
  `ServiceNotFound`，错误信息带请求模块名。
- 路由只写相对路径（如 `@router.get("/items")`），注册器会加
  `/api/v1/<module_name>` 前缀；需要 space 的接口用
  `Depends(space_guard)`。
- 学段差异写入 `app/kernel/config/defaults.json` + space 覆盖，不要写
  `if stage == "college"`；供应商差异同理。

### 第 3 步：测试 + 两道门禁

在 `backend/` 下：

```bash
uv run pytest -q
uv run python -m scripts.check_boundaries
```

边界门禁必须 **0 违规、退出码 0**。测试放在
`tests/modules/test_<module_name>.py`（该目录留给模块工程师，不要改内核测试）。

## 最小可运行检查

```bash
uv run python -c "from app.main import create_app; app=create_app(); print([m['name'] for m in app.state.registry.summary()])"
```

期望输出包含你的模块名和 `example`，`_template` 不出现。

## 不要做

- 不要直接写 `attempt_events`；必须通过 `EvidenceEventStore` 契约。
- 不要 import `openai` / `anthropic` / 厂商 SDK；只允许 `app/adapters/`。
- 不要 import `pdfplumber` / `fitz` / 本地 OCR / 本地 embedding。
- 不要绕过 `ToolExecutor` 执行写操作。
- 不要在模块代码里硬编码 `"middle"` / `"college"` / 供应商名分支。

完整规则见 `backend/scripts/check_boundaries.py` 的 `DEFAULT_RULES`。