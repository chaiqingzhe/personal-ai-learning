# =============================================================================
# eval-worker 独立镜像 —— 与主 API 镜像完全分离
#
# 为什么必须独立：
#   * 项目书 1.2 / 7.6 硬约束：torch 不得进入 backend 生产镜像；
#   * 本镜像包含 torch / py-irt / edmine / fsrs-optimizer，只跑离线批量标定；
#   * 构建上下文仍是 backend/（能 import app.kernel.db 与 questions.models），
#     但依赖清单是 eval_worker/requirements.txt，不读 pyproject/uv.lock。
#
# 构建：
#   docker build -f eval_worker/Dockerfile -t pal-eval-worker ./backend
# 运行（默认不启动；compose 里用 profile "eval"）：
#   docker compose --profile eval run --rm eval-worker
#
# 降级：APP_CALIBRATION_ENABLED=false（默认）时容器只打印 disabled 并以 0
# 退出；依赖/样本/模型失败同样返回 skipped，不会阻断 main 服务。
# =============================================================================

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPYCACHEPREFIX=/tmp/pycache \
    MPLCONFIGDIR=/tmp/mpl \
    TQDM_DISABLE=1

WORKDIR /app

# CPU 版 torch：避免默认 CUDA wheel 把镜像撑到数 GB。
# 若目标机器确实需要 GPU，请在构建时覆盖 TORCH_INDEX_URL。
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
RUN pip install "torch>=2.4,<3" --index-url "${TORCH_INDEX_URL}"

# 独立依赖清单（先拷清单再拷源码，利用缓存）。
COPY eval_worker/requirements.txt /app/eval_worker/requirements.txt
RUN pip install -r /app/eval_worker/requirements.txt

# 只拷运行所需源码：app/ 提供 kernel db 与 questions/models；
# eval_worker/ 提供本服务。tests/、offline/、.venv 由 .dockerignore 排除。
COPY app /app/app
COPY eval_worker /app/eval_worker

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
    && chown -R app:app /app

USER app

# 默认只做一次批量标定；compose 会覆盖 command 传 --mode/--report 等。
CMD ["python", "-m", "eval_worker"]
