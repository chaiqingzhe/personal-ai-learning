# =============================================================================
# backend 镜像 —— 多阶段 + 非 root
#
# 构建上下文是 backend/（见 docker-compose.yml 的 context: ./backend）。
# 阶段 1 用官方 uv 镜像装依赖（利用 uv.lock 做可复现安装），阶段 2 只带
# 运行时产物 + 源码，不含 uv、编译器缓存。
#
# 为什么不装 torch / OCR：项目书 1.2 硬约束「torch 不得进生产镜像」。
# 依赖清单里本来就没有本地模型，这里再加一条注释防止有人「顺手装一个」。
#
# 交付说明：本机不部署、不构建、不常驻运行任何服务（用户要求）。
# 本文件只作为交付物，需在用户自己的环境 `docker compose up --build` 验证。
# =============================================================================

# ---------- stage 1: 依赖层 ----------
FROM ghcr.io/astral-sh/uv:0.9-python3.12-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# 先只拷依赖清单：pyproject/uv.lock 不变时这一层直接命中缓存。
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# 再拷源码。pyproject 里 package = false，所以没有「安装本项目」这一步。
COPY . .

# ---------- stage 2: 运行时 ----------
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/app/.venv/bin:$PATH"

# 非 root 运行；uid 固定便于挂载卷时排查权限。
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app

WORKDIR /app

COPY --from=builder --chown=app:app /app /app

# 备份目录：容器内的 `python -m scripts.backup run` 写这里。生产更推荐把宿主机
# 目录 bind mount 进来（见 docker-compose.yml 的 backup 服务与 backups 卷），
# 这样快照不在容器生命周期里。目录预先建好并归 app 用户，省掉首次运行的权限坑。
RUN mkdir -p /app/backups && chown app:app /app/backups

# 解析对象存储：parse_storage.local_root 默认 ./data/objects（WORKDIR=/app）。
# backend 与 worker 通过命名卷共享这一目录；首次创建卷会继承镜像里的属主，
# 所以必须在 USER app 之前建好并 chown，否则新卷会以 root 拥有导致写入失败。
RUN mkdir -p /app/data/objects && chown app:app /app/data/objects

# 运行期不写源码目录（__pycache__/临时文件），只允许写 /tmp。
ENV PYTHONPYCACHEPREFIX=/tmp/pycache

USER app

EXPOSE 8000

# 备份/恢复入口（P0-14）：
#   docker run --rm pal-backend python -m scripts.backup run
#   docker run --rm pal-backend python -m scripts.backup restore --from ... --to ... --dry-run
# 脚本已随 `COPY . .` 进入镜像；它用 VACUUM INTO（SQLite）或 pg_dump -Fc（PG）。

# 迁移先行：失败则容器退出，避免「服务在跑、表是空的」。
# 单 worker 是默认值；多 worker 时把 --workers 提到环境变量里，迁移只在
# 一次的 init 容器里跑（compose 场景可直接用同一镜像 + `alembic upgrade head`）。
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips='*'"]