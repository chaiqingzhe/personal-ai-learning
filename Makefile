# =============================================================================
# 个人 AI 学习与成长系统 —— 一键命令（make / Git Bash / WSL / macOS / Linux）
#
# Windows 用户：装 Git for Windows 后，在仓库根目录用 **Git Bash** 执行 make；
# 没有 make 就直接照抄注释里的「等价命令」（PowerShell 也给了）。
#
# 最常用：
#   make install     首次装依赖（后端 uv + 前端 pnpm 若存在）
#   make verify      一条龙验收（pytest + 边界 + 模块加载 + 迁移 + seed）
#   make run         起后端 http://127.0.0.1:8000/docs
#
# 约定：所有后端命令都在 backend/ 下执行（alembic.ini / pyproject.toml 在那里）。
# =============================================================================

SHELL := /bin/sh
.DEFAULT_GOAL := help

BACKEND := backend
FRONTEND := frontend
UV ?= uv
PNPM ?= pnpm
PY := $(UV) run python
HOST ?= 127.0.0.1
PORT ?= 8000

# 前端可能还没落地（由另一个 agent 并行开发）：所有前端命令都先判断存在性。
FRONTEND_READY := $(shell test -f $(FRONTEND)/package.json && echo 1 || echo 0)

.PHONY: help install install-backend install-frontend test boundaries lint typecheck \
        migrate migrate-down seed run verify worker worker-poll \
        docker-up docker-down docker-logs clean

help: ## 显示所有可用目标
	@echo "个人 AI 学习与成长系统 — make 目标"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'
	@echo ""
	@echo "前端就绪: $(FRONTEND_READY)（1=frontend/package.json 存在）"
	@echo "等价命令见各目标上方的注释。"

install: install-backend install-frontend ## 安装全部依赖（后端 uv + 前端 pnpm）

install-backend: ## 后端依赖：cd backend && uv sync
	cd $(BACKEND) && $(UV) sync

install-frontend: ## 前端依赖（frontend/ 不存在时跳过）
ifeq ($(FRONTEND_READY),1)
	cd $(FRONTEND) && $(PNPM) install
else
	@echo "[skip] frontend/package.json 不存在，跳过前端依赖安装"
endif

test: ## 后端测试：cd backend && uv run pytest -q
	cd $(BACKEND) && $(UV) run pytest -q

boundaries: ## 架构边界门禁（0 违规才通过）
	cd $(BACKEND) && $(UV) run python -m scripts.check_boundaries

lint: ## 语法编译检查 + 前端 typecheck（若存在）
	cd $(BACKEND) && $(PY) -m compileall -q app scripts alembic migrations
ifeq ($(FRONTEND_READY),1)
	cd $(FRONTEND) && $(PNPM) run typecheck
else
	@echo "[skip] frontend/package.json 不存在，跳过 pnpm typecheck"
endif

typecheck: ## 仅前端 typecheck（frontend/ 不存在时跳过）
ifeq ($(FRONTEND_READY),1)
	cd $(FRONTEND) && $(PNPM) run typecheck
else
	@echo "[skip] frontend/package.json 不存在，跳过 pnpm typecheck"
endif

migrate: ## 升级到最新 schema（默认 SQLite dev.db；生产用 APP_DATABASE_URL）
	cd $(BACKEND) && $(UV) run alembic upgrade head

migrate-down: ## 回滚一个 revision（谨慎：会丢该 revision 的表）
	cd $(BACKEND) && $(UV) run alembic downgrade -1

seed: ## 灌入初中数学公共图谱（幂等）
	cd $(BACKEND) && $(PY) -m app.modules.knowledge.seed

run: ## 起后端（热重载）：http://127.0.0.1:8000/docs
	cd $(BACKEND) && $(UV) run uvicorn app.main:app --reload --host $(HOST) --port $(PORT)

verify: ## 一条龙验收：pytest + 边界 + 模块加载 + 迁移 + seed
	cd $(BACKEND) && $(PY) -m scripts.verify

worker: ## 起 ARQ worker（需 APP_ARQ_ENABLED=true 且 Redis 可用）
	cd $(BACKEND) && $(UV) run arq app.modules.ingestion.arq_worker.WorkerSettings

worker-poll: ## 起 DB 轮询 worker（ARQ 关闭/降级时的默认通道）
	cd $(BACKEND) && $(PY) -m app.modules.ingestion.worker --with-services --interval 5

docker-up: ## 起 postgres + redis + backend（需要 Docker，本机未实测）
	docker compose --env-file .env up -d --build
	@echo "backend: http://127.0.0.1:$(PORT)/docs   postgres: localhost:5432   redis: localhost:6379"

docker-down: ## 停容器（保留卷）
	docker compose down

docker-logs: ## 跟踪 backend 日志
	docker compose logs -f backend

clean: ## 清本地缓存与临时库（不动 .venv 与 node_modules）
	find $(BACKEND) -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
	rm -rf $(BACKEND)/.pytest_cache
	rm -f $(BACKEND)/_mig.db $(BACKEND)/_autogen.db
	@echo "已清理缓存与临时 SQLite 文件（.venv/node_modules 保留）"