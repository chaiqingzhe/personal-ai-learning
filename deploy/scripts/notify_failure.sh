#!/usr/bin/env bash
# =============================================================================
# notify_failure.sh — systemd OnFailure= 通知钩子（backend / worker / backup）
#
# 背景：RELEASE_CHECKLIST 1.4「systemd OnFailure= 挂通知脚本（backend/worker/backup
# 三个 unit）」。模板 unit 见 deploy/systemd/personal-ai-notify@.service，
# drop-in 见 deploy/systemd/*.service.d/onfailure.conf。
#
# 约定：
#   * 由 systemd 以 `notify_failure.sh <unit-name> [exit-status]` 调用；
#     也可手工 `bash deploy/scripts/notify_failure.sh personal-ai-backend.service --dry-run`。
#   * 通知通道（任选，可同时配）：$NOTIFY_WEBHOOK_URL（POST JSON）、
#     $NOTIFY_COMMAND（自定义命令，参数为一行摘要）；都没配则写 logger/journald。
#   * **本脚本永远退出 0**：通知失败不能反过来把 systemd 状态搞乱，也不能让
#     OnFailure 递归触发。
#
# 用法：
#   bash deploy/scripts/notify_failure.sh personal-ai-backend.service 1 --dry-run
#   NOTIFY_WEBHOOK_URL=https://example.invalid/hook \
#       bash deploy/scripts/notify_failure.sh personal-ai-backup.service 1
#
# 退出码：恒为 0（除非参数解析失败时也是 0，保持钩子绝不失败）。
# =============================================================================
set -uo pipefail

UNIT="${NOTIFY_UNIT:-unknown.service}"
EXIT_STATUS="${EXIT_STATUS:-unknown}"
WEBHOOK_URL="${NOTIFY_WEBHOOK_URL:-}"
NOTIFY_COMMAND="${NOTIFY_COMMAND:-}"
JOURNAL_LINES="${NOTIFY_JOURNAL_LINES:-40}"
DRY_RUN=0
CURL_TIMEOUT="${CURL_TIMEOUT:-10}"
POSITIONAL=()

usage() {
    sed -n '2,28p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --unit) UNIT="${2:?--unit 需要值}"; shift 2 ;;
        --exit-status) EXIT_STATUS="${2:?--exit-status 需要值}"; shift 2 ;;
        --webhook-url) WEBHOOK_URL="${2:?--webhook-url 需要值}"; shift 2 ;;
        --journal-lines) JOURNAL_LINES="${2:?--journal-lines 需要值}"; shift 2 ;;
        -h|--help) usage ;;
        *) POSITIONAL+=("$1"); shift ;;
    esac
done

if [ "${#POSITIONAL[@]}" -ge 1 ]; then
    UNIT="${POSITIONAL[0]}"
fi
if [ "${#POSITIONAL[@]}" -ge 2 ]; then
    EXIT_STATUS="${POSITIONAL[1]}"
fi

HOSTNAME_VALUE="$(hostname 2>/dev/null || echo unknown-host)"
TIMESTAMP="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
ACTIVE_STATE="$(systemctl is-active "$UNIT" 2>/dev/null || true)"
FAILED_UNITS="$(systemctl --failed --no-legend --no-pager 2>/dev/null | head -n 20 || true)"
JOURNAL_TAIL="$(journalctl -u "$UNIT" -n "$JOURNAL_LINES" --no-pager 2>/dev/null || true)"

SUMMARY="[ALERT] $HOSTNAME_VALUE: systemd unit $UNIT failed (exit=$EXIT_STATUS)"
BODY="time: $TIMESTAMP
host: $HOSTNAME_VALUE
unit: $UNIT
exit_status: $EXIT_STATUS
active_state: ${ACTIVE_STATE:-unknown}
--- failed units ---
${FAILED_UNITS:-（无）}
--- journalctl -u $UNIT -n $JOURNAL_LINES ---
${JOURNAL_TAIL:-（无日志或没有 journalctl 权限）}"

json_escape() {
    # 转义为 JSON 字符串内容：反斜杠、双引号、控制字符；保留换行为 \n。
    sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | awk 'BEGIN { ORS = "\\n" } { print }'
}

json_flat() {
    # 单行字段：换行折叠成空格，避免把 "host\n" 这类尾部换行塞进 JSON。
    sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr '\n' ' ' | sed 's/[[:space:]]*$//'
}

build_payload() {
    printf '{"text":"%s","host":"%s","unit":"%s","exit_status":"%s","state":"%s","detail":"%s"}\n' \
        "$(printf '%s' "$SUMMARY" | json_flat)" \
        "$(printf '%s' "$HOSTNAME_VALUE" | json_flat)" \
        "$(printf '%s' "$UNIT" | json_flat)" \
        "$(printf '%s' "$EXIT_STATUS" | json_flat)" \
        "$(printf '%s' "$ACTIVE_STATE" | json_flat)" \
        "$(printf '%s' "$BODY" | json_escape)"
}

PAYLOAD="$(build_payload)"

if [ "$DRY_RUN" = "1" ]; then
    echo "[notify_failure] dry-run：不发通知。将发送 / 记录的内容："
    echo "$PAYLOAD"
    exit 0
fi

echo "$SUMMARY" >&2

if [ -n "$WEBHOOK_URL" ]; then
    if curl -fsS -m "$CURL_TIMEOUT" -X POST \
        -H 'Content-Type: application/json' \
        --data "$PAYLOAD" "$WEBHOOK_URL" >/dev/null; then
        echo "[notify_failure] webhook 已发送" >&2
    else
        echo "[notify_failure] webhook 发送失败（$WEBHOOK_URL），继续尝试其它通道" >&2
    fi
fi

if [ -n "$NOTIFY_COMMAND" ]; then
    "$NOTIFY_COMMAND" "$SUMMARY" || echo "[notify_failure] NOTIFY_COMMAND 执行失败" >&2
fi

if [ -z "$WEBHOOK_URL" ] && [ -z "$NOTIFY_COMMAND" ]; then
    if command -v logger >/dev/null 2>&1; then
        logger -t personal-ai-notify "$SUMMARY" 2>/dev/null || true
        echo "[notify_failure] 未配置通知通道，已写 logger（journalctl -t personal-ai-notify 可见）" >&2
    else
        echo "[notify_failure] 未配置通知通道，且没有 logger；仅 stderr 一条摘要" >&2
    fi
fi

# 永远成功：通知钩子不允许影响 systemd 的失败判定。
exit 0