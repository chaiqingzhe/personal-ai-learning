#!/usr/bin/env bash
# =============================================================================
# alerts_check.sh — 部署健康巡检（心跳新鲜度 / 磁盘水位 / 备份新鲜度）
#
# 背景：RELEASE_CHECKLIST 1.4 要求「5 分钟无心跳告警、磁盘 >85% 告警、
# 备份 >36h 未成功告警」。本脚本只做「检查 + 触发通知」，不写库、不改文件、
# 不重启服务；适合 cron / systemd timer（见 personal-ai-alerts.timer）或手工执行。
#
# 检查项（任一项不通过 → 退出码 1；--dry-run 只打印、退出码 0）：
#   1. 心跳新鲜度：优先 GET $HEARTBEAT_URL（外部 dead-man 探针，如 healthchecks.io）；
#      未配置 URL 时回退检查 $HEARTBEAT_FILE 的 mtime，超过
#      $HEARTBEAT_MAX_AGE_SECONDS（默认 300s = 5 分钟）即告警。
#   2. 磁盘水位：对 $DISK_PATHS（空格/逗号分隔）逐个 df，使用率 > $DISK_MAX_PERCENT
#      （默认 85）告警。
#   3. 备份新鲜度：读 $BACKUP_STATE_FILE（backend/scripts/backup.py 写出的
#      .last_backup.json），last_success_at_epoch（缺失时回退文件 mtime）超过
#      $BACKUP_MAX_AGE_HOURS（默认 36h）告警；状态文件缺失同样告警。
#
# 通知：有告警且配置了 $APP_ALERTS_NOTIFY_COMMAND 时调用它（参数为一行摘要）；
# 否则只写 stderr + 退出码，交给 systemd/cron 邮件或上层 OnFailure 转通知。
#
# 用法：
#   bash deploy/scripts/alerts_check.sh --dry-run
#   bash deploy/scripts/alerts_check.sh \
#       --deploy-dir /srv/your-app \
#       --heartbeat-url https://hc-ping.com/<uuid> \
#       --disk-max-percent 85 --backup-max-age-hours 36
#   APP_ALERTS_NOTIFY_COMMAND=/usr/local/bin/notify-alert \
#       bash deploy/scripts/alerts_check.sh
#
# 退出码：0 = 全部通过（或 dry-run）；1 = 至少一项告警；2 = 参数/环境错误。
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="${DEPLOY_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
HEARTBEAT_URL="${HEARTBEAT_URL:-}"
HEARTBEAT_FILE="${HEARTBEAT_FILE:-}"
HEARTBEAT_MAX_AGE_SECONDS="${HEARTBEAT_MAX_AGE_SECONDS:-300}"
DISK_PATHS="${DISK_PATHS:-}"
DISK_MAX_PERCENT="${DISK_MAX_PERCENT:-85}"
BACKUP_STATE_FILE="${BACKUP_STATE_FILE:-}"
BACKUP_MAX_AGE_HOURS="${BACKUP_MAX_AGE_HOURS:-36}"
NOTIFY_COMMAND="${APP_ALERTS_NOTIFY_COMMAND:-}"
DRY_RUN=0
CURL_TIMEOUT="${CURL_TIMEOUT:-10}"

ALERTS=()
CHECKS=0

usage() {
    sed -n '2,36p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --deploy-dir) DEPLOY_DIR="${2:?--deploy-dir 需要值}"; shift 2 ;;
        --heartbeat-url) HEARTBEAT_URL="${2:?--heartbeat-url 需要值}"; shift 2 ;;
        --heartbeat-file) HEARTBEAT_FILE="${2:?--heartbeat-file 需要值}"; shift 2 ;;
        --heartbeat-max-age-seconds) HEARTBEAT_MAX_AGE_SECONDS="${2:?需要值}"; shift 2 ;;
        --disk-paths) DISK_PATHS="${2:?--disk-paths 需要值}"; shift 2 ;;
        --disk-max-percent) DISK_MAX_PERCENT="${2:?--disk-max-percent 需要值}"; shift 2 ;;
        --backup-state-file) BACKUP_STATE_FILE="${2:?--backup-state-file 需要值}"; shift 2 ;;
        --backup-max-age-hours) BACKUP_MAX_AGE_HOURS="${2:?--backup-max-age-hours 需要值}"; shift 2 ;;
        -h|--help) usage 0 ;;
        *) echo "未知参数: $1" >&2; usage 2 ;;
    esac
done

# 默认从部署目录推导，参数覆盖后同步派生默认值。
HEARTBEAT_FILE="${HEARTBEAT_FILE:-$DEPLOY_DIR/backups/.heartbeat}"
DISK_PATHS="${DISK_PATHS:-$DEPLOY_DIR}"
BACKUP_STATE_FILE="${BACKUP_STATE_FILE:-$DEPLOY_DIR/backups/.last_backup.json}"

[ "$DRY_RUN" = "1" ] && echo "[alerts_check] dry-run 模式：只检查、不发通知" 
echo "[alerts_check] deploy_dir=$DEPLOY_DIR"

add_alert() {
    ALERTS+=("$1")
    echo "[ALERT] $1"
}

add_ok() {
    CHECKS=$((CHECKS + 1))
    echo "[OK] $1"
}

now_epoch() {
    date +%s
}

file_mtime() {
    # GNU stat 与 BSD/macOS stat 都尽量兼容。
    stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null || echo ""
}

# ------------------------------------------------------------------ 1) 心跳
check_heartbeat() {
    if [ -n "$HEARTBEAT_URL" ]; then
        if curl -fsS -m "$CURL_TIMEOUT" -o /dev/null "$HEARTBEAT_URL"; then
            add_ok "heartbeat: 外部探针可达（$HEARTBEAT_URL）"
        else
            add_alert "heartbeat: 外部探针不可达（$HEARTBEAT_URL），服务可能已宕机"
        fi
        return
    fi
    if [ ! -f "$HEARTBEAT_FILE" ]; then
        add_alert "heartbeat: 心跳文件缺失（$HEARTBEAT_FILE），无法确认服务存活"
        return
    fi
    local mtime age
    mtime="$(file_mtime "$HEARTBEAT_FILE")"
    if [ -z "$mtime" ]; then
        add_alert "heartbeat: 无法读取心跳文件时间戳（$HEARTBEAT_FILE）"
        return
    fi
    age=$(( $(now_epoch) - mtime ))
    if [ "$age" -gt "$HEARTBEAT_MAX_AGE_SECONDS" ]; then
        add_alert "heartbeat: 心跳已 ${age}s 未更新（阈值 ${HEARTBEAT_MAX_AGE_SECONDS}s）"
    else
        add_ok "heartbeat: ${age}s 前更新（阈值 ${HEARTBEAT_MAX_AGE_SECONDS}s）"
    fi
}

# ------------------------------------------------------------------ 2) 磁盘
check_disk() {
    local paths path usage
    # 支持空格或逗号分隔多个路径。
    paths="$(echo "$DISK_PATHS" | tr ',' ' ')"
    for path in $paths; do
        if [ ! -e "$path" ]; then
            add_alert "disk: 路径不存在（$path），无法读取水位"
            continue
        fi
        # df -P 输出 POSIX 格式：Filesystem 1024-blocks Used Available Capacity Mounted-on
        usage="$(df -P "$path" 2>/dev/null | awk 'NR==2 {gsub(/%/, "", $5); print $5}')"
        if [ -z "$usage" ]; then
            add_alert "disk: df 读取失败（$path）"
        elif [ "$usage" -gt "$DISK_MAX_PERCENT" ]; then
            add_alert "disk: $path 使用率 ${usage}%（阈值 ${DISK_MAX_PERCENT}%）"
        else
            add_ok "disk: $path 使用率 ${usage}%（阈值 ${DISK_MAX_PERCENT}%）"
        fi
    done
}

# ------------------------------------------------------------------ 3) 备份
check_backup() {
    if [ ! -f "$BACKUP_STATE_FILE" ]; then
        add_alert "backup: 状态文件缺失（$BACKUP_STATE_FILE），最近 36h 可能从未成功备份"
        return
    fi
    local epoch age max_age
    # 优先用备份脚本写入的 epoch；缺失/损坏时回退文件 mtime。
    epoch="$(sed -n 's/.*"last_success_at_epoch"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p' \
        "$BACKUP_STATE_FILE" 2>/dev/null | head -n 1)"
    if [ -z "$epoch" ]; then
        epoch="$(file_mtime "$BACKUP_STATE_FILE")"
    fi
    if [ -z "$epoch" ]; then
        add_alert "backup: 无法解析最近成功时间（$BACKUP_STATE_FILE）"
        return
    fi
    max_age=$(( BACKUP_MAX_AGE_HOURS * 3600 ))
    age=$(( $(now_epoch) - epoch ))
    if [ "$age" -gt "$max_age" ]; then
        add_alert "backup: 最近成功备份已 $(( age / 3600 ))h 前（阈值 ${BACKUP_MAX_AGE_HOURS}h）"
    else
        add_ok "backup: 最近成功备份在 $(( age / 3600 ))h 内（阈值 ${BACKUP_MAX_AGE_HOURS}h）"
    fi
}

check_heartbeat
check_disk
check_backup

echo "[alerts_check] 完成：$CHECKS 项通过，${#ALERTS[@]} 项告警"

if [ "${#ALERTS[@]}" -eq 0 ]; then
    exit 0
fi

SUMMARY="[ALERT] personal-ai 部署巡检发现 ${#ALERTS[@]} 项异常：$(printf '%s; ' "${ALERTS[@]}")"
if [ "$DRY_RUN" = "1" ]; then
    echo "[notify] dry-run：不发送通知；将发送内容：$SUMMARY"
    exit 0
fi
if [ -n "$NOTIFY_COMMAND" ]; then
    # 通知失败不影响巡检退出码（告警已经在本进程 stderr 可见）。
    "$NOTIFY_COMMAND" "$SUMMARY" || echo "[notify] 通知命令失败：$NOTIFY_COMMAND" >&2
else
    echo "$SUMMARY" >&2
    echo "[notify] 未配置 APP_ALERTS_NOTIFY_COMMAND，仅输出到 stderr（请由 cron/systemd 告警兜底）" >&2
fi
exit 1