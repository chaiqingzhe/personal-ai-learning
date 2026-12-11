#!/usr/bin/env bash
# =============================================================================
# deploy.sh —— 一次可回滚的发布：备份 → 迁移 → 重启 → 冒烟（失败自动回滚）
#
# 前提（不满足就先修前提，不要改脚本）：
#   * 在树莓派（<PI_HOST>）上、以 **<DEPLOY_USER>** 用户执行：
#       bash deploy/scripts/deploy.sh [--dry-run] [--keep N]
#   * sudo 为 **NOPASSWD**（本脚本用 sudo 重启 systemd 服务、写 /etc/systemd/system）；
#   * <DEPLOY_DIR>/backend/.venv 已装好（uv sync 或 pip install -e .），
#     `$APP_ROOT/backend/.venv/bin/python -m alembic upgrade head` 可直接跑通；
#   * 生产配置在 <DEPLOY_DIR>/.env（本脚本只读取并导出，
#     **不打印、不入库、不硬编码任何密码/Key**）；
#   * systemd units：personal-ai-backend.service / personal-ai-worker.service
#     已 enable；nginx 在 8084 提供 frontend/dist（deploy/nginx/personal-ai.conf）。
#
# 顺序（任何一步失败 → 自动调 rollback.sh --stamp <本次 stamp>）：
#   1) 备份
#        a. backend/scripts.backup run        → backups/learning-<UTC>.db（VACUUM INTO + integrity_check + 轮转）
#        b. data/app.db.bak-<stamp>           → VACUUM INTO 的一致快照（rollback.sh 按它恢复）
#        c. backend.bak-<stamp>.tar.gz        → 代码快照（排除 .venv / __pycache__ / backups）
#        d. frontend/dist.old-<stamp>         → 前端产物快照（存在 dist 时）
#        e. /etc/systemd/system/*.service.bak-<stamp>、*.timer.bak-<stamp> → unit 快照
#   2) 迁移：alembic upgrade head（先 current 打印旧 revision，便于审计）
#   3) 重启：systemctl restart personal-ai-backend personal-ai-worker，等 active + /health 200
#   4) 冒烟：deploy/scripts/smoke.sh（4 项，任一 FAIL 即视为发布失败）
#
# 为什么先备份再迁移：alembic 的 upgrade 可能不可逆（或 downgrade 丢列），
# 「迁移前的一致性快照」是唯一诚实的回滚面；只存代码不存库，回滚后仍是新库。
#
# --dry-run：只打印将要执行的动作，不写文件、不停服务、不迁移。
#
# 用法：
#   bash deploy/scripts/deploy.sh --dry-run      # 演练：看会做什么
#   bash deploy/scripts/deploy.sh                # 真发布（默认保留 14 份日备）
#   bash deploy/scripts/deploy.sh --keep 21      # 临时改备份保留份数
#   APP_ROOT=/srv/pal bash deploy/scripts/deploy.sh   # 目录不同时用环境变量覆盖
# =============================================================================
set -euo pipefail

APP_ROOT="${APP_ROOT:-<DEPLOY_DIR>}"
BACKEND_DIR="$APP_ROOT/backend"
DATA_DIR="$APP_ROOT/data"
BACKUPS_DIR="${APP_BACKUP_DIR:-$APP_ROOT/backups}"
FRONTEND_DIR="$APP_ROOT/frontend"
VENV_PY="${VENV_PY:-$BACKEND_DIR/.venv/bin/python}"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"
SERVICES="${SERVICES:-personal-ai-backend personal-ai-worker}"
KEEP="${KEEP:-14}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/api/v1/health}"
HEALTH_RETRIES="${HEALTH_RETRIES:-30}"
HEALTH_INTERVAL="${HEALTH_INTERVAL:-2}"
DEPLOY_KEEP_ARTIFACTS="${DEPLOY_KEEP_ARTIFACTS:-5}"

SELF_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

DRY_RUN=0
STAMP=""
BACKUP_DONE=0
ROLLED_BACK=0

usage() {
    sed -n '2,48p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --keep) KEEP="${2:?--keep 需要值}"; shift 2 ;;
        -h|--help) usage 0 ;;
        *) echo "未知参数：$1（-h 看用法）" >&2; exit 2 ;;
    esac
done

log()  { printf '[deploy] %s\n' "$*"; }
step() { printf '\n[deploy] ==== %s ====\n' "$*"; }
warn() { printf '[deploy] WARN: %s\n' "$*" >&2; }
die()  { printf '[deploy] ERROR: %s\n' "$*" >&2; exit 1; }

# 打印并（非 dry-run 时）执行；命令本身不带密码，口令只存在于 .env / systemd 环境。
run() {
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] %s\n' "$*"
        return 0
    fi
    printf '[deploy] $ %s\n' "$*"
    "$@"
}

# ---- 失败自动回滚 -----------------------------------------------------------
on_error() {
    local code=$?
    if [ "$DRY_RUN" -eq 1 ] || [ "$ROLLED_BACK" -eq 1 ] || [ "$BACKUP_DONE" -eq 0 ]; then
        printf '[deploy] 失败（exit=%s），未开始回滚（dry-run/未完成备份）\n' "$code" >&2
        exit "$code"
    fi
    ROLLED_BACK=1
    trap - ERR
    printf '\n[deploy] !!! 发布失败（exit=%s），自动回滚到 stamp=%s !!!\n' "$code" "$STAMP" >&2
    if sudo bash "$SELF_DIR/rollback.sh" --stamp "$STAMP" --yes; then
        printf '[deploy] 已回滚；请复核 journalctl -u personal-ai-backend -n 100\n' >&2
    else
        printf '[deploy] 回滚也失败了 —— 立即人工介入：\n' >&2
        printf '  systemctl status personal-ai-backend personal-ai-worker\n' >&2
        printf '  ls -l %s/data %s/frontend %s\n' "$APP_ROOT" "$APP_ROOT" "$APP_ROOT" >&2
    fi
    exit "$code"
}
trap on_error ERR

# ---- 0. 前置检查 ------------------------------------------------------------
step "0/4 前置检查"
[ -d "$APP_ROOT" ] || die "APP_ROOT 不存在：$APP_ROOT"
[ -d "$BACKEND_DIR" ] || die "backend 目录不存在：$BACKEND_DIR"
[ -x "$VENV_PY" ] || die "venv python 不存在或不可执行：$VENV_PY（先按 runbook 装好 .venv）"
command -v systemctl >/dev/null 2>&1 || die "没有 systemctl（本脚本只支持 systemd 主机）"
if [ -f "$APP_ROOT/.env" ]; then
    log "env: $APP_ROOT/.env（只读取，不打印内容）"
else
    warn "未找到 $APP_ROOT/.env —— 迁移可能拿不到 APP_DATABASE_URL，请确认环境由别处提供"
fi
if [ "$DRY_RUN" -eq 0 ]; then
    sudo -n true 2>/dev/null || die "sudo 需要密码/不可用（前提是 NOPASSWD）；请先配置或手工执行"
else
    log "dry-run：不校验 sudo（不会真执行）"
fi
[ -f "$SELF_DIR/smoke.sh" ] || die "缺少冒烟脚本：$SELF_DIR/smoke.sh"
STAMP="$(date -u +%Y%m%d%H%M%S)"
log "stamp=$STAMP  keep=$KEEP  services=[$SERVICES]"

# 安全加载 .env：不 source（避免执行任意 shell），只导出 KEY=VALUE。
load_env() {
    local file="$APP_ROOT/.env" line key value
    [ -f "$file" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        case "$line" in ''|\#*) continue ;; esac
        case "$line" in *=*) ;; *) continue ;; esac
        key="${line%%=*}"
        key="${key#export }"
        value="${line#*=}"
        case "$key" in ''|*[!A-Za-z0-9_]*) continue ;; esac
        case "$value" in
            \"*\") value="${value:1:${#value}-2}" ;;
            \'*\') value="${value:1:${#value}-2}" ;;
        esac
        export "$key=$value"
    done < "$file"
}

# 先加载 .env：备份脚本要用 APP_DATABASE_URL 指向真实生产库，
# 否则会回退到默认的 dev.db，备份出一个空库却以为成功（D1-b）。
load_env

# ---- 1. 备份 ----------------------------------------------------------------
step "1/4 备份（DB / 代码 / 前端 / units）"
run mkdir -p "$BACKUPS_DIR"
run env APP_ROOT="$APP_ROOT" APP_BACKUP_DIR="$BACKUPS_DIR" \
    bash -c "cd '$BACKEND_DIR' && '$VENV_PY' -m scripts.backup run --keep '$KEEP'"

# 1b. data/app.db 的一致快照（rollback.sh 按 data/app.db.bak-* 恢复）。
DB_FILE="$DATA_DIR/app.db"
DB_BAK="$DATA_DIR/app.db.bak-$STAMP"
if [ -f "$DB_FILE" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] VACUUM INTO %s（SQLite 一致性快照）\n' "$DB_BAK"
    else
        log "VACUUM INTO $DB_BAK"
        "$VENV_PY" - "$DB_FILE" "$DB_BAK" <<'PY'
import sqlite3
import sys

source, target = sys.argv[1], sys.argv[2]
connection = sqlite3.connect(source)
try:
    connection.execute("VACUUM INTO ?", (target,))
finally:
    connection.close()
PY
    fi
else
    warn "$DB_FILE 不存在（PostgreSQL 部署？）—— 跳过 data/app.db.bak，回滚将依赖 $BACKUPS_DIR/*.dump"
fi

# 1c. 代码快照：排除 .venv / __pycache__ / backups，避免几百 MB 与重复备份。
run tar -czf "$APP_ROOT/backend.bak-$STAMP.tar.gz" -C "$APP_ROOT" \
    --exclude='backend/.venv' --exclude='backend/.venv/*' \
    --exclude='backend/backups' --exclude='backend/backups/*' \
    --exclude='__pycache__' --exclude='*.pyc' \
    backend

# 1d. 前端快照（存在 dist 时）。dist 是构建产物，回滚靠这一份旧目录。
if [ -d "$FRONTEND_DIR/dist" ]; then
    run cp -a "$FRONTEND_DIR/dist" "$FRONTEND_DIR/dist.old-$STAMP"
else
    warn "没有 $FRONTEND_DIR/dist —— 跳过前端快照（此时 / 的冒烟会失败，先确认前端已投放）"
fi

# 1e. 已安装 units 的快照（改 unit 后可原样退回）。
for unit in "$SYSTEMD_DIR"/personal-ai-*.service "$SYSTEMD_DIR"/personal-ai-*.timer; do
    [ -f "$unit" ] || continue
    run sudo cp -p "$unit" "$unit.bak-$STAMP"
done

# 1f. 附件（对象存储）快照。
# 二进制原文不进数据库（只记 storage_uri），所以只备份 DB 会得到「库里说附件在、
# 磁盘上没有」的假恢复。对象目录按 space/sha 分片，原地 tar 即可，不必停服。
OBJECTS_DIR="${APP_OBJECTS_DIR:-$DATA_DIR/objects}"
OBJECTS_BAK="$APP_ROOT/objects.bak-$STAMP.tar.gz"
if [ -d "$OBJECTS_DIR" ] && [ -n "$(ls -A "$OBJECTS_DIR" 2>/dev/null)" ]; then
    run tar -czf "$OBJECTS_BAK" -C "$(dirname "$OBJECTS_DIR")" "$(basename "$OBJECTS_DIR")"
    log "附件快照：$OBJECTS_BAK（$(find "$OBJECTS_DIR" -type f | wc -l) 个对象）"
else
    warn "没有 $OBJECTS_DIR 或目录为空 —— 附件未纳入本次备份（rollback 会跳过附件恢复）"
fi

BACKUP_DONE=1
log "备份完成：$BACKUPS_DIR/learning-*.db、$DB_BAK、$APP_ROOT/backend.bak-$STAMP.tar.gz"

# ---- 2. 迁移 ----------------------------------------------------------------
step "2/4 数据库迁移"
if [ -n "${APP_DATABASE_URL:-}" ]; then
    log "APP_DATABASE_URL 已设置（值隐藏）"
else
    warn "APP_DATABASE_URL 未设置，alembic 将用 alembic.ini 的默认 sqlite（通常就是 dev.db，注意别连错库）"
fi
run bash -c "cd '$BACKEND_DIR' && '$VENV_PY' -m alembic current"
run bash -c "cd '$BACKEND_DIR' && '$VENV_PY' -m alembic upgrade head"

# ---- 3. 重启 ----------------------------------------------------------------
step "3/4 重启服务并等健康"
run sudo systemctl restart $SERVICES
if [ "$DRY_RUN" -eq 0 ]; then
    for attempt in $(seq 1 "$HEALTH_RETRIES"); do
        code="$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "$HEALTH_URL" 2>/dev/null || true)"
        [ -n "$code" ] || code="000"
        if [ "$code" = "200" ]; then
            log "健康检查通过（第 ${attempt} 次尝试）：$HEALTH_URL"
            break
        fi
        if [ "$attempt" -eq "$HEALTH_RETRIES" ]; then
            printf '[deploy] ERROR: %s 在 %s 次重试后仍非 200（最后 HTTP %s）\n' \
                "$HEALTH_URL" "$HEALTH_RETRIES" "$code" >&2
            false
        fi
        sleep "$HEALTH_INTERVAL"
    done
    run sudo systemctl is-active $SERVICES
else
    printf '[dry-run] 等待 %s 返回 200（最多 %s 次 × %ss）\n' "$HEALTH_URL" "$HEALTH_RETRIES" "$HEALTH_INTERVAL"
    printf '[dry-run] sudo systemctl is-active %s\n' "$SERVICES"
fi

# ---- 4. 冒烟 ----------------------------------------------------------------
step "4/4 冒烟（4 项）"
if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] bash %s\n' "$SELF_DIR/smoke.sh"
else
    bash "$SELF_DIR/smoke.sh"
fi

# ---- 收尾：只保留最近 N 份部署产物（可关：DEPLOY_KEEP_ARTIFACTS=0） ----------
if [ "$DRY_RUN" -eq 0 ] && [ "$DEPLOY_KEEP_ARTIFACTS" -gt 0 ]; then
    prune() {
        local pattern="$1" keep="$2" dir="$3"
        # 按 mtime 新→旧；只删本脚本自己命名的产物，删除前逐个校验前缀。
        find "$dir" -maxdepth 1 -name "$pattern" -printf '%T@ %p\n' 2>/dev/null \
            | sort -rn | tail -n "+$((keep + 1))" | cut -d' ' -f2- \
            | while IFS= read -r path; do
                [ -n "$path" ] || continue
                case "$path" in
                    "$APP_ROOT"/backend.bak-*) rm -f -- "$path" && log "prune 删除 $path" ;;
                    "$DATA_DIR"/app.db.bak-*) rm -f -- "$path" && log "prune 删除 $path" ;;
                    "$FRONTEND_DIR"/dist.old-*) rm -rf -- "$path" && log "prune 删除 $path" ;;
                    *) warn "prune 跳过非本脚本产物：$path" ;;
                esac
            done
    }
    prune 'backend.bak-*.tar.gz' "$DEPLOY_KEEP_ARTIFACTS" "$APP_ROOT" || true
    prune 'app.db.bak-*' "$DEPLOY_KEEP_ARTIFACTS" "$DATA_DIR" || true
    prune 'dist.old-*' "$DEPLOY_KEEP_ARTIFACTS" "$FRONTEND_DIR" || true
fi

printf '\n[deploy] 发布完成 stamp=%s\n' "$STAMP"
printf '[deploy] 回滚：sudo bash %s/rollback.sh --stamp %s\n' "$SELF_DIR" "$STAMP"
if [ "$DRY_RUN" -eq 1 ]; then
    printf '[deploy] （dry-run：以上均为计划，未改动任何文件/服务）\n'
fi
exit 0