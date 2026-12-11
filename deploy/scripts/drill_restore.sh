#!/usr/bin/env bash
# =============================================================================
# drill_restore.sh —— 恢复演练：备份 → 模拟失败 → 恢复到演练库 → 校验 → 报 RPO/RTO
#
# 与 deploy/scripts/drill_restore.ps1 是同一套流程的两个平台实现：
#   * .ps1 给 Windows 开发机/CI 用（B4 浏览器验收里直接调用它）；
#   * .sh  给 Linux/树莓派发布机用（和 deploy.sh 的备份口径一致）。
#
# 为什么恢复进**独立演练库**而不是覆盖线上库：
#   演练的失败代价必须是零。真实故障时的覆盖式恢复由 rollback.sh 负责，
#   两者用的是同一份产物（pg_dump -Fc + data/objects 归档），所以演练结论对回滚同样成立。
#
# 用法：
#   bash deploy/scripts/drill_restore.sh
#   DATABASE_URL=postgresql://app:app@127.0.0.1:5432/learning \
#     OBJECTS_DIR=/var/lib/personal-ai/data/objects bash deploy/scripts/drill_restore.sh
#
# 依赖：pg_dump / pg_restore / psql（pg_dump 比目标服务端新时，脚本会剥掉恢复前
#       不认识的 session 级 SET，如 PG17 的 transaction_timeout）、tar、gzip。
# 输出：一行 JSON，含 ok / rpo_seconds / rto_seconds / revision / 各项校验。
# =============================================================================
set -euo pipefail

DATABASE_URL="${DATABASE_URL:-${APP_DATABASE_URL:-postgresql://app:app@127.0.0.1:5432/learning}}"
OBJECTS_DIR="${OBJECTS_DIR:-data/objects}"
FRONTEND_DIST="${FRONTEND_DIST:-frontend/dist}"
SCRATCH_DB="${SCRATCH_DB:-learning_drill}"
BACKUP_DIR="${BACKUP_DIR:-backups/drill}"
PYTHON_BIN="${PYTHON:-python3}"

log() { printf '[drill] %s\n' "$*" >&2; }
die() { printf '[drill] ERROR: %s\n' "$*" >&2; exit 1; }

# 当前迁移 head：从 alembic/versions/*.py 现算，**不写死**。
# 规则与 alembic 一致：出现在 revision、但没被任何 down_revision 引用的那一个。
# head 数不等于 1 直接退出——多 head 时 `upgrade head` 不可复现，演练结论无意义。
resolve_alembic_head() {
    "$PYTHON_BIN" - "$1" <<'PY'
import pathlib
import re
import sys

revisions: set[str] = set()
down_revisions: set[str] = set()
for path in sorted(pathlib.Path(sys.argv[1]).glob("*.py")):
    text = path.read_text(encoding="utf-8", errors="replace")
    match = re.search(r'(?m)^\s*revision(?::[^=\n]+)?\s*=\s*["\']([^"\']+)["\']', text)
    if match:
        revisions.add(match.group(1))
    down = re.search(r'(?m)^\s*down_revision(?::[^=\n]+)?\s*=\s*([\s\S]{0,200})', text)
    if down:
        down_revisions.update(re.findall(r'["\']([^"\']+)["\']', down.group(1)))
heads = sorted(revisions - down_revisions)
if len(heads) != 1:
    sys.exit(f"alembic 应只有一个 head，实际：{heads}")
print(heads[0])
PY
}

EXPECTED_REVISION="${EXPECTED_REVISION:-$(resolve_alembic_head "$(dirname "${BASH_SOURCE[0]}")/../../backend/alembic/versions")}"

# MSYS/Git-Bash 的 tar 会把 "D:/x" 当成远程主机 "D"，这里统一转成 /d/x。
# 在真正的 Linux 上这个函数是恒等变换。
posix_path() {
    case "$1" in
        [A-Za-z]:[\\/]*)
            local drive rest
            drive="$(printf '%s' "$1" | cut -c1 | tr 'A-Z' 'a-z')"
            rest="$(printf '%s' "$1" | cut -c4- | tr '\\' '/')"
            printf '/%s/%s' "$drive" "$rest"
            ;;
        *) printf '%s' "$1" ;;
    esac
}

BACKUP_DIR="$(posix_path "$BACKUP_DIR")"
OBJECTS_DIR="$(posix_path "$OBJECTS_DIR")"
FRONTEND_DIST="$(posix_path "$FRONTEND_DIST")"

# postgresql://user:pass@host:port/db → 拆给 psql/pg_dump 用（避免 URL 里特殊字符问题）。
py_parse() {
    "$PYTHON_BIN" - "$1" <<'PY'
import sys, urllib.parse
u = urllib.parse.urlparse(sys.argv[1])
if u.scheme not in ("postgresql", "postgres"):
    sys.exit("only postgresql:// URLs are supported")
q = urllib.parse.parse_qs(u.query)
print(u.hostname or "127.0.0.1")
print(u.port or 5432)
print(urllib.parse.unquote(u.username or ""))
print(urllib.parse.unquote(u.password or ""))
print((u.path or "/").lstrip("/"))
PY
}

mapfile -t PG < <(py_parse "$DATABASE_URL") || die "无法解析 DATABASE_URL"
# Windows 上的 python 用 \r\n 写 stdout；不剥掉 CR 会把 \r 带进库名/文件名（PG 直接报错）。
for i in "${!PG[@]}"; do PG[$i]="${PG[$i]%$'\r'}"; done
PG_HOST="${PG[0]}"; PG_PORT="${PG[1]}"; PG_USER="${PG[2]}"; PG_PASS="${PG[3]}"; PG_DB="${PG[4]:-learning}"
[ -n "$PG_USER" ] || die "DATABASE_URL 里没有用户名"
export PGPASSWORD="$PG_PASS"

command -v pg_dump >/dev/null || die "找不到 pg_dump（安装 postgresql-client）"
command -v pg_restore >/dev/null || die "找不到 pg_restore"

mkdir -p "$BACKUP_DIR"
DUMP_FILE="$BACKUP_DIR/drill-$PG_DB.dump"
OBJECTS_ARCHIVE="$BACKUP_DIR/drill-objects.tar.gz"
RESTORE_DIR="$BACKUP_DIR/restored-objects"
rm -rf "$RESTORE_DIR"; mkdir -p "$RESTORE_DIR"

psql_do() { psql -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d "$1" -qAt -v ON_ERROR_STOP=1 -c "$2"; }

started_at="$(date +%s.%N)"

# ---- 1. 备份 ----------------------------------------------------------------
log "1/5 pg_dump → $DUMP_FILE"
pg_dump -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -Fc -f "$DUMP_FILE" "$PG_DB" || die "pg_dump 失败"
[ -s "$DUMP_FILE" ] || die "dump 文件为空"

objects_present=0
if [ -d "$OBJECTS_DIR" ] && [ -n "$(ls -A "$OBJECTS_DIR" 2>/dev/null)" ]; then
    objects_present=1
    log "1/5 打包附件 → $OBJECTS_ARCHIVE"
    tar -czf "$OBJECTS_ARCHIVE" -C "$(dirname "$OBJECTS_DIR")" "$(basename "$OBJECTS_DIR")" || die "附件打包失败"
else
    log "1/5 没有附件目录（$OBJECTS_DIR），跳过附件归档"
fi

backup_at="$(date +%s.%N)"

# ---- 2. 模拟发布失败 --------------------------------------------------------
# 在**副本**上制造损坏：原件不许动，损坏必须真实发生，这样「恢复后校验和一致」
# 才证明数据来自备份。
victim_rel=""
victim_sum=""
if [ "$objects_present" -eq 1 ]; then
    failed_copy="$BACKUP_DIR/failed-copy"
    rm -rf "$failed_copy"; cp -a "$OBJECTS_DIR" "$failed_copy"
    victim="$(find "$failed_copy" -type f | head -n1 || true)"
    if [ -n "$victim" ]; then
        victim_rel="${victim#"$failed_copy"/}"
        victim_sum="$(sha256sum "$victim" | cut -d' ' -f1)"
        printf 'CORRUPTED BY DRILL\n' > "$victim"
    fi
fi
failure_at="$(date +%s.%N)"
log "2/5 已注入失败（模拟一次发不出去的发布）"

# ---- 3. 恢复到演练库 --------------------------------------------------------
log "3/5 建演练库 $SCRATCH_DB 并恢复"
psql_do postgres "DROP DATABASE IF EXISTS $SCRATCH_DB WITH (FORCE);" >/dev/null 2>&1 || true
psql_do postgres "CREATE DATABASE $SCRATCH_DB;" >/dev/null || die "创建演练库失败"
# 备份与目标服务端可能**版本不同**：pg_dump ≥17 会在文件头写
# ``SET transaction_timeout = 0;``（该 GUC 17 才引入）。往 16 服务端恢复时
# pg_restore 会报 ``unrecognized configuration parameter`` 并整体失败，而这一行
# 只是会话级默认值，剥掉不改变任何数据/结构。
# 所以恢复走「先转成 SQL 文本，剥掉目标服务端不认识的 SET，再用 psql
# ON_ERROR_STOP=1 执行」：真正的恢复错误仍然在第一步就硬失败，不会被动吞掉。
restore_sql="$BACKUP_DIR/drill-restore.sql"
pg_restore -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" --no-owner --no-privileges \
    --file="$restore_sql" "$DUMP_FILE" || die "pg_restore 解析备份失败（dump 与 pg_restore 版本不兼容？）"
if grep -q '^SET transaction_timeout' "$restore_sql"; then
    log "3/5 备份由更新版 pg_dump 生成，恢复前剥掉 session 级 SET transaction_timeout"
    sed '/^SET transaction_timeout/d' "$restore_sql" > "$restore_sql.tmp" \
        && mv "$restore_sql.tmp" "$restore_sql"
fi
# ``-q`` 只压掉命令标签，压不住 `SELECT set_config(...)` 这类查询结果行；把 stdout
# 丢掉，否则这些行会混进脚本最后那行 JSON（e2e 直接 JSON.parse 它）。
psql -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d "$SCRATCH_DB" \
    -q -v ON_ERROR_STOP=1 -f "$restore_sql" >/dev/null || die "恢复数据失败"

if [ "$objects_present" -eq 1 ]; then
    tar -xzf "$OBJECTS_ARCHIVE" -C "$RESTORE_DIR" || die "附件解包失败"
fi

# ---- 4. 校验 ----------------------------------------------------------------
revision="$(psql_do "$SCRATCH_DB" "SELECT version_num FROM alembic_version LIMIT 1;" | tr -d '[:space:]')"
questions="$(psql_do "$SCRATCH_DB" "SELECT count(*) FROM questions;" | tr -d '[:space:]')"
documents="$(psql_do "$SCRATCH_DB" "SELECT count(*) FROM source_documents;" | tr -d '[:space:]')"
spaces="$(psql_do "$SCRATCH_DB" "SELECT count(*) FROM spaces;" | tr -d '[:space:]')"

objects_restored=0
objects_match=0
if [ "$objects_present" -eq 1 ]; then
    restored_root="$RESTORE_DIR/$(basename "$OBJECTS_DIR")"
    [ -d "$restored_root" ] && objects_restored="$(find "$restored_root" -type f | wc -l | tr -d '[:space:]')"
    if [ -n "$victim_rel" ] && [ -f "$restored_root/$victim_rel" ]; then
        restored_sum="$(sha256sum "$restored_root/$victim_rel" | cut -d' ' -f1)"
        [ "$restored_sum" = "$victim_sum" ] && objects_match=1
    fi
fi

frontend_hash=""
if [ -f "$FRONTEND_DIST/index.html" ]; then
    frontend_hash="$(sha256sum "$FRONTEND_DIST/index.html" | cut -d' ' -f1)"
fi
git_sha="$(git rev-parse HEAD 2>/dev/null || true)"

ok=1
[ "$revision" = "$EXPECTED_REVISION" ] || ok=0
[ "${questions:-0}" -ge 1 ] || ok=0
[ "$objects_present" -eq 0 ] || [ "$objects_match" -eq 1 ] || ok=0

finished_at="$(date +%s.%N)"
rpo="$(awk -v a="$backup_at" -v b="$failure_at" 'BEGIN{printf "%.3f", b-a}')"
rto="$(awk -v a="$failure_at" -v b="$finished_at" 'BEGIN{printf "%.3f", b-a}')"

# ---- 5. 清理 ----------------------------------------------------------------
psql_do postgres "DROP DATABASE IF EXISTS $SCRATCH_DB WITH (FORCE);" >/dev/null 2>&1 || true

printf '{"ok":%s,"revision":"%s","expected_revision":"%s","rpo_seconds":%s,"rto_seconds":%s,' \
    "$([ "$ok" -eq 1 ] && echo true || echo false)" "$revision" "$EXPECTED_REVISION" "$rpo" "$rto"
printf '"checks":{"revision":"%s","questions":%s,"source_documents":%s,"spaces":%s,' \
    "$revision" "${questions:-0}" "${documents:-0}" "${spaces:-0}"
printf '"objects_restored":%s,"objects_checksum_match":%s,"frontend_artifact_sha256":%s,"git_sha":%s},' \
    "${objects_restored:-0}" "$objects_match" \
    "$([ -n "$frontend_hash" ] && printf '"%s"' "$frontend_hash" || echo null)" \
    "$([ -n "$git_sha" ] && printf '"%s"' "$git_sha" || echo null)"
printf '"dump_file":"%s","objects_archive":"%s","database":"%s"}\n' \
    "$DUMP_FILE" "$OBJECTS_ARCHIVE" "$PG_DB"

[ "$ok" -eq 1 ] || exit 1