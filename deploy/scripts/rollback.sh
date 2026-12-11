#!/usr/bin/env bash
# =============================================================================
# rollback.sh —— 把一次发布退回上一个「已知可用」状态（代码 + 前端 + 库 + units）
#
# 前提（不满足就先修前提，不要改脚本）：
#   * 在树莓派（<PI_HOST>）上、以 **<DEPLOY_USER>** 用户执行：
#       sudo bash deploy/scripts/rollback.sh --stamp 20261205162102
#       sudo bash deploy/scripts/rollback.sh --latest --dry-run
#   * sudo 为 **NOPASSWD**（要写 /etc/systemd/system、重启 systemd 服务）；
#   * <DEPLOY_DIR>/backend/.venv 已装好——**回滚不动 venv**：
#     代码 tar 里刻意排除了 .venv，回滚时把旧目录里的 .venv 原样搬回来；
#   * 备份产物来自 deploy.sh（命名口径一致，缺一不可）：
#       data/app.db.bak-<stamp>                 数据库（VACUUM INTO 一致快照）
#       frontend/dist.old-<stamp>               前端产物目录
#       backend.bak-<stamp>.tar.gz              代码
#       objects.bak-<stamp>.tar.gz              附件原文（data/objects，二进制不进库）
#       /etc/systemd/system/personal-ai-*.bak-<stamp>  unit
#     手工造的备份也可以用，只要时间戳能对上（12 位到分钟、14 位到秒都认）。
#
# 行为：
#   * --stamp S   恢复时间戳 <= S 的最新一组产物（S 允许带 T/Z/-，如 2026-12-05T16:21:02Z）；
#   * 不给 --stamp 即 --latest：取所有产物里最新的时间戳，再按「<= 该时间戳」逐类配齐
#     （四类备份未必同一秒：例如 unit 快照比 db 晚一分钟，逐类取「不晚于」是幂等的）；
#   * --dry-run   只解析 + 打印将执行的命令，不写文件、不 stop/start 服务；
#   * 不加 --yes  会二次确认（非交互环境请显式 --yes）；
#   * 恢复数据库前会 backup verify 一次，当前库/目录会留 .pre-rollback-<now> 或
#     *.broken-<now> 安全副本，回滚本身也可再退；
#   * 附件（data/objects）与数据库成对回滚：只退库会出现「记录在、文件没了」。
#
# 不硬编码任何密码/Key：数据库口令等来自 <DEPLOY_DIR>/.env。
#
# 用法：
#   sudo bash deploy/scripts/rollback.sh --dry-run                 # 看「最新」会恢复什么
#   sudo bash deploy/scripts/rollback.sh --latest --dry-run
#   sudo bash deploy/scripts/rollback.sh --stamp 20261205162102 --yes
#   sudo bash deploy/scripts/rollback.sh --latest --skip-frontend  # 只退后端+库
# =============================================================================
set -euo pipefail

APP_ROOT="${APP_ROOT:-<DEPLOY_DIR>}"
BACKEND_DIR="$APP_ROOT/backend"
DATA_DIR="$APP_ROOT/data"
FRONTEND_DIR="$APP_ROOT/frontend"
VENV_PY="${VENV_PY:-$BACKEND_DIR/.venv/bin/python}"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"
SERVICES="${SERVICES:-personal-ai-backend personal-ai-worker}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/api/v1/health}"

SELF_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

STAMP_RAW=""
DRY_RUN=0
ASSUME_YES=0
SKIP_DB=0
SKIP_FRONTEND=0
SKIP_BACKEND=0
SKIP_UNITS=0
SKIP_SMOKE=0
SKIP_OBJECTS=0

usage() {
    sed -n '2,42p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --stamp) STAMP_RAW="${2:?--stamp 需要值}"; shift 2 ;;
        --latest) STAMP_RAW=""; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        --yes|-y) ASSUME_YES=1; shift ;;
        --skip-db) SKIP_DB=1; shift ;;
        --skip-frontend) SKIP_FRONTEND=1; shift ;;
        --skip-backend) SKIP_BACKEND=1; shift ;;
        --skip-units) SKIP_UNITS=1; shift ;;
        --skip-objects) SKIP_OBJECTS=1; shift ;;
        --skip-smoke) SKIP_SMOKE=1; shift ;;
        -h|--help) usage 0 ;;
        *) echo "未知参数：$1（-h 看用法）" >&2; exit 2 ;;
    esac
done

log()  { printf '[rollback] %s\n' "$*"; }
step() { printf '\n[rollback] ==== %s ====\n' "$*"; }
warn() { printf '[rollback] WARN: %s\n' "$*" >&2; }
die()  { printf '[rollback] ERROR: %s\n' "$*" >&2; exit 1; }

# 打印并（非 dry-run 时）执行。
run() {
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] %s\n' "$*"
        return 0
    fi
    printf '[rollback] $ %s\n' "$*"
    "$@"
}

# 时间戳归一化成 14 位（YYYYmmddHHMMSS）；12 位（到分钟）补秒、8 位补时分秒。
normalize_stamp() {
    local raw="$1" digits
    digits="$(printf '%s' "$raw" | tr -cd '0-9')"
    case "${#digits}" in
        12) digits="${digits}00" ;;
        14) : ;;
        8)  digits="${digits}000000" ;;
        *)  return 1 ;;
    esac
    printf '%s' "$digits"
}

# 列出 <dir> 下匹配 <pattern> 的产物："14位时间戳<TAB>路径"。
# 时间戳从文件名里取最后一段 8~14 位数字（名字里带 2026 之类的年份不会误取）。
candidates() {
    local dir="$1" pattern="$2" path base digits
    [ -d "$dir" ] || return 0
    for path in "$dir"/$pattern; do
        [ -e "$path" ] || continue
        base="$(basename -- "$path")"
        digits="$(printf '%s' "$base" | grep -oE '[0-9]{8,14}' | tail -n1 || true)"
        [ -n "$digits" ] || continue
        digits="$(normalize_stamp "$digits" 2>/dev/null || true)"
        [ -n "$digits" ] || continue
        printf '%s\t%s\n' "$digits" "$path"
    done
}

# 在 <dir>/<pattern> 里挑「时间戳 <= target」的最新一个；没有则输出空。
resolve_artifact() {
    local target="$1" dir="$2" pattern="$3" digits path best="" best_digits=""
    while IFS=$'\t' read -r digits path; do
        [ -n "$digits" ] || continue
        # 等长数字串可直接按字典序比较时间先后
        if [[ "$digits" > "$target" ]]; then continue; fi
        if [ -z "$best_digits" ] || [[ "$digits" > "$best_digits" ]]; then
            best_digits="$digits"
            best="$path"
        fi
    done < <(candidates "$dir" "$pattern")
    printf '%s' "$best"
}

latest_digits() {
    {
        candidates "$DATA_DIR" 'app.db.bak-*'
        candidates "$APP_ROOT" 'backend.bak-*.tar.gz'
        candidates "$FRONTEND_DIR" 'dist.old-*'
        candidates "$SYSTEMD_DIR" 'personal-ai-*.bak-*'
        candidates "$APP_ROOT" 'objects.bak-*.tar.gz'
    } | sort -t$'\t' -k1,1r | head -n1 | cut -f1
}

# ---- 0. 解析时间戳 ----------------------------------------------------------
step "0/4 解析要回滚到的时间戳"
[ -d "$APP_ROOT" ] || die "APP_ROOT 不存在：$APP_ROOT"

if [ -n "$STAMP_RAW" ]; then
    TARGET="$(normalize_stamp "$STAMP_RAW")" || die "无法解析 --stamp '$STAMP_RAW'（要 8/12/14 位数字，或带 T/Z 的 UTC 串）"
else
    TARGET="$(latest_digits)"
    [ -n "$TARGET" ] || die "没有任何可回滚的产物（找过 $DATA_DIR/app.db.bak-*、$APP_ROOT/backend.bak-*.tar.gz、$FRONTEND_DIR/dist.old-*、$SYSTEMD_DIR/personal-ai-*.bak-*）"
fi
log "target_stamp=$TARGET（逐类取「不晚于」它的最新产物）"

DB_BAK=""
BACKEND_TAR=""
DIST_OLD=""
OBJECTS_BAK=""
[ "$SKIP_DB" -eq 0 ] && DB_BAK="$(resolve_artifact "$TARGET" "$DATA_DIR" 'app.db.bak-*')"
[ "$SKIP_BACKEND" -eq 0 ] && BACKEND_TAR="$(resolve_artifact "$TARGET" "$APP_ROOT" 'backend.bak-*.tar.gz')"
[ "$SKIP_FRONTEND" -eq 0 ] && DIST_OLD="$(resolve_artifact "$TARGET" "$FRONTEND_DIR" 'dist.old-*')"
[ "$SKIP_OBJECTS" -eq 0 ] && OBJECTS_BAK="$(resolve_artifact "$TARGET" "$APP_ROOT" 'objects.bak-*.tar.gz')"

UNIT_BAKS=()
if [ "$SKIP_UNITS" -eq 0 ]; then
    for unit in "$SYSTEMD_DIR"/personal-ai-*.service "$SYSTEMD_DIR"/personal-ai-*.timer; do
        [ -f "$unit" ] || continue
        bak="$(resolve_artifact "$TARGET" "$SYSTEMD_DIR" "$(basename -- "$unit").bak-*")"
        [ -n "$bak" ] && UNIT_BAKS+=("$bak")
    done
fi

log "db        : ${DB_BAK:-<无>}"
log "backend   : ${BACKEND_TAR:-<无>}"
log "frontend  : ${DIST_OLD:-<无>}"
log "objects   : ${OBJECTS_BAK:-<无>}"
log "units     : ${#UNIT_BAKS[@]} 份${UNIT_BAKS[*]:+（${UNIT_BAKS[*]:-}）}"

if [ -z "$DB_BAK" ] && [ -z "$BACKEND_TAR" ] && [ -z "$DIST_OLD" ] && [ -z "$OBJECTS_BAK" ] && [ "${#UNIT_BAKS[@]}" -eq 0 ]; then
    die "时间戳 $TARGET 下没有任何产物可恢复（检查命名是否为 *.bak-<stamp> / dist.old-<stamp>）"
fi
[ -x "$VENV_PY" ] || warn "venv python 不可执行：$VENV_PY（跳过库校验与 alembic current，仅做文件恢复）"

# ---- 1. 校验/确认 -----------------------------------------------------------
step "1/4 校验与确认"
if [ -n "$DB_BAK" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] cd %s && %s -m scripts.backup verify %s\n' "$BACKEND_DIR" "$VENV_PY" "$DB_BAK"
    else
        log "恢复前先校验快照（integrity_check 不 ok 就绝不覆盖现库）"
        ( cd "$BACKEND_DIR" && "$VENV_PY" -m scripts.backup verify "$DB_BAK" ) \
            || die "快照校验失败：$DB_BAK"
    fi
fi

if [ "$DRY_RUN" -eq 0 ] && [ "$ASSUME_YES" -eq 0 ]; then
    printf '\n[rollback] 将停 %s、恢复以上产物，当前库/目录会留安全副本。继续？[y/N] ' "$SERVICES"
    read -r answer || answer=""
    case "$answer" in y|Y|yes|YES) ;; *) die "已取消（未做任何改动）" ;; esac
fi

# ---- 2. 停写 ----------------------------------------------------------------
step "2/4 停写（backend + worker）"
run sudo systemctl stop $SERVICES
if [ "$DRY_RUN" -eq 0 ]; then
    run sudo systemctl is-active --quiet $SERVICES || true
fi

NOW="$(date -u +%Y%m%d%H%M%S)"

# ---- 3. 恢复文件 ------------------------------------------------------------
step "3/4 恢复 数据库 / 前端 / 代码 / units"

if [ -n "$DB_BAK" ]; then
    log "数据库：$DB_BAK → $DATA_DIR/app.db"
    if [ -f "$DATA_DIR/app.db" ]; then
        run cp -p "$DATA_DIR/app.db" "$DATA_DIR/app.db.pre-rollback-$NOW"
    fi
    run cp -p "$DB_BAK" "$DATA_DIR/app.db"
    # -wal/-shm 残留会让 SQLite 把旧事务重放回新文件，必须清掉。
    run rm -f "$DATA_DIR/app.db-wal" "$DATA_DIR/app.db-shm"
else
    warn "跳过数据库恢复（--skip-db 或没有 app.db.bak-*）"
fi

# 附件恢复：数据库只记 storage_uri，原文在 data/objects。只恢复 DB 会得到
# 「记录说附件在、磁盘上没有」的假恢复，所以两者必须成对回滚。
if [ -n "$OBJECTS_BAK" ]; then
    log "附件：$OBJECTS_BAK → $DATA_DIR/objects"
    if [ -d "$DATA_DIR/objects" ]; then
        run mv "$DATA_DIR/objects" "$DATA_DIR/objects.pre-rollback-$NOW"
    fi
    run tar -xzf "$OBJECTS_BAK" -C "$DATA_DIR"
else
    warn "跳过附件恢复（--skip-objects 或没有 objects.bak-*.tar.gz）"
fi

if [ -n "$DIST_OLD" ]; then
    log "前端：$DIST_OLD → $FRONTEND_DIR/dist"
    if [ -d "$FRONTEND_DIR/dist" ]; then
        run mv "$FRONTEND_DIR/dist" "$FRONTEND_DIR/dist.broken-$NOW"
    fi
    run cp -a "$DIST_OLD" "$FRONTEND_DIR/dist"
    if [ "$DRY_RUN" -eq 0 ]; then
        case "$DIST_OLD" in
            *dist.old-*) log "（dist.broken-$NOW 是回滚前的产物，确认无问题后可删）" ;;
        esac
    fi
else
    warn "跳过前端恢复（--skip-frontend 或没有 dist.old-*）"
fi

if [ -n "$BACKEND_TAR" ]; then
    log "代码：$BACKEND_TAR → $APP_ROOT/backend（.venv / backups 原样搬回）"
    run mv "$BACKEND_DIR" "$APP_ROOT/backend.broken-$NOW"
    run tar -xzf "$BACKEND_TAR" -C "$APP_ROOT"
    # tar 里排除了 .venv / backups，回滚后要把旧目录里的这两样搬回来，否则
    # 「代码退回去、依赖没了」——服务起不来且故障现象会被误判成代码问题。
    if [ "$DRY_RUN" -eq 0 ]; then
        [ -d "$APP_ROOT/backend.broken-$NOW/.venv" ] \
            && mv "$APP_ROOT/backend.broken-$NOW/.venv" "$BACKEND_DIR/.venv" \
            || warn "旧目录没有 .venv（可能从未装过）：回滚后需重新装依赖"
        [ -d "$APP_ROOT/backend.broken-$NOW/backups" ] \
            && mv "$APP_ROOT/backend.broken-$NOW/backups" "$BACKEND_DIR/backups" \
            || true
    else
        printf '[dry-run] mv %s/backend.broken-%s/.venv %s/.venv（如存在）\n' "$APP_ROOT" "$NOW" "$BACKEND_DIR"
        printf '[dry-run] mv %s/backend.broken-%s/backups %s/backups（如存在）\n' "$APP_ROOT" "$NOW" "$BACKEND_DIR"
    fi
else
    warn "跳过代码恢复（--skip-backend 或没有 backend.bak-*.tar.gz）"
fi

if [ "${#UNIT_BAKS[@]}" -gt 0 ]; then
    for bak in "${UNIT_BAKS[@]}"; do
        # .../personal-ai-backend.service.bak-20261205162102 → .../personal-ai-backend.service
        target="${bak%%.bak-*}"
        log "unit：$(basename -- "$bak") → $(basename -- "$target")"
        run sudo cp -p "$bak" "$target"
    done
    run sudo systemctl daemon-reload
else
    warn "跳过 unit 恢复（--skip-units 或没有 *.bak-<stamp>）"
fi

# ---- 4. 起服务 + 冒烟 -------------------------------------------------------
step "4/4 起服务并冒烟"
run sudo systemctl start $SERVICES

smoke_rc=0
if [ "$DRY_RUN" -eq 0 ] && [ "$SKIP_SMOKE" -eq 0 ] && [ -f "$SELF_DIR/smoke.sh" ]; then
    log "冒烟（bash $SELF_DIR/smoke.sh）"
    if ! bash "$SELF_DIR/smoke.sh"; then
        smoke_rc=1
    fi
elif [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] 等待 %s 200，然后 bash %s（--skip-smoke 可跳过）\n' "$HEALTH_URL" "$SELF_DIR/smoke.sh"
fi

if [ "$DRY_RUN" -eq 1 ]; then
    printf '\n[rollback] dry-run 结束：以上为计划，未改动任何文件/服务\n'
    exit 0
fi

if [ "$smoke_rc" -ne 0 ]; then
    printf '\n[rollback] 文件已恢复，但冒烟失败 —— 服务可能未起来，需要人工介入：\n' >&2
    printf '  journalctl -u personal-ai-backend -n 100 --no-pager\n' >&2
    printf '  systemctl status %s --no-pager\n' "$SERVICES" >&2
    printf '  现场：%s/backend.broken-%s、%s/data/app.db.pre-rollback-%s\n' \
        "$APP_ROOT" "$NOW" "$APP_ROOT" "$NOW" >&2
    exit 1
fi

printf '\n[rollback] 完成：已回滚到 stamp 不晚于 %s 的一组产物\n' "$TARGET"
printf '[rollback] 安全副本：data/app.db.pre-rollback-%s、backend.broken-%s、frontend/dist.broken-%s\n' \
    "$NOW" "$NOW" "$NOW"
printf '[rollback] 复核：systemctl status %s --no-pager；确认无误后再清理 .broken-* / .pre-rollback-*\n' "$SERVICES"
exit 0