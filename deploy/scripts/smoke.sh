#!/usr/bin/env bash
# =============================================================================
# smoke.sh —— 部署后的最小冒烟（4 项，逐项 PASS/FAIL，任一 FAIL 退出 1）
#
# 前提（不满足就先修前提，不要改脚本）：
#   * 在树莓派（<PI_HOST>）上、以 <DEPLOY_USER> 用户执行；sudo 为 NOPASSWD，仅供
#     deploy.sh / rollback.sh 调 systemctl 用，本脚本本身不需要 sudo；
#   * <DEPLOY_DIR>/backend/.venv 已装好，backend 已在
#     127.0.0.1:8000 监听（systemd unit personal-ai-backend）；
#   * nginx 在 8084 上托管 frontend/dist（deploy/nginx/personal-ai.conf）。
#   * 本脚本只读：不改文件、不重启服务、不写数据库。
#
# 检查项（与「版本与交付」治理口径一致）：
#   1. GET /api/v1/health                → 200 且 body.status == "ok"
#   2. GET /api/v1/_meta/modules         → 200，模块数 == EXPECTED_MODULES（默认 17），loaded 全为 true
#   3. GET /                            → 200（nginx 静态站可达，SPA 入口）
#   4. GET /api/v1/tutor/llm/models      → 200（带 token 时严格 200）
#
# ⚠️ 关于第 4 项：该路由挂了 space_guard（见 backend/app/modules/tutor/api.py），
#    不带 Authorization 时线上真实返回 **401**，这是鉴权中间件在正常工作，
#    不是服务坏。所以：
#      * 提供 token（--token-file 或环境变量 SMOKE_TOKEN）→ 必须 200，否则 FAIL；
#      * 不提供 token → 200 或 401 都算 PASS，但会打印一行 note 说明「已鉴权，
#        未验证内容」。想让烟雾测试严格到 200，就在部署环境里放一个只读 token
#        （**不要**把 token 写进本文件或 git）。
#
# 用法：
#   bash deploy/scripts/smoke.sh
#   bash deploy/scripts/smoke.sh --api-base http://127.0.0.1:8000 \
#                                --web-base http://127.0.0.1:8084 \
#                                --token-file /etc/personal-ai/smoke.token
#   SMOKE_TOKEN=... bash deploy/scripts/smoke.sh
#
# 退出码：0 = 全 PASS；1 = 至少一项 FAIL（看最后一行汇总）。
# =============================================================================
set -euo pipefail

API_BASE="${API_BASE:-http://127.0.0.1:8000}"
WEB_BASE="${WEB_BASE:-http://127.0.0.1:8084}"
# 模块数随功能增长；发布前若新增了模块，请同步这里（或临时 EXPECTED_MODULES=…）。
EXPECTED_MODULES="${EXPECTED_MODULES:-17}"
CURL_TIMEOUT="${CURL_TIMEOUT:-10}"
TOKEN_FILE="${TOKEN_FILE:-}"

usage() {
    sed -n '2,40p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --api-base) API_BASE="${2:?--api-base 需要值}"; shift 2 ;;
        --web-base) WEB_BASE="${2:?--web-base 需要值}"; shift 2 ;;
        --token-file) TOKEN_FILE="${2:?--token-file 需要值}"; shift 2 ;;
        --expected-modules) EXPECTED_MODULES="${2:?--expected-modules 需要值}"; shift 2 ;;
        --timeout) CURL_TIMEOUT="${2:?--timeout 需要值}"; shift 2 ;;
        -h|--help) usage 0 ;;
        *) echo "未知参数：$1（-h 看用法）" >&2; exit 2 ;;
    esac
done

PASS_COUNT=0
FAIL_COUNT=0
declare -a FAILED_NAMES=()

pass() { PASS_COUNT=$((PASS_COUNT + 1)); printf 'PASS  %s\n' "$*"; }
fail() { FAIL_COUNT=$((FAIL_COUNT + 1)); FAILED_NAMES+=("$1"); printf 'FAIL  %s\n' "$*"; }
note() { printf '      note: %s\n' "$*"; }

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/pa-smoke.XXXXXX")"
cleanup() { rm -rf -- "$TMP_DIR"; }
trap cleanup EXIT

# 取出 body 里的一个顶层字符串字段；没有 python3 时退回 grep（值里不含引号即可）。
json_str() {
    local file="$1" key="$2"
    if command -v python3 >/dev/null 2>&1; then
        python3 -c 'import json,sys
try:
    print(json.load(open(sys.argv[1], encoding="utf-8")).get(sys.argv[2], ""))
except Exception:
    print("")' "$file" "$key" 2>/dev/null || true
    else
        grep -o "\"$key\"[[:space:]]*:[[:space:]]*\"[^\"]*\"" "$file" 2>/dev/null \
            | head -n1 | sed 's/.*:[[:space:]]*"\(.*\)"$/\1/' || true
    fi
}

# http_get <url> <out-file> [extra curl args...] → 打印状态码；连接失败打印 000。
http_get() {
    local url="$1" out="$2"
    shift 2
    local code
    code="$(curl -sS --max-time "$CURL_TIMEOUT" -o "$out" -w '%{http_code}' "$@" "$url" 2>"$TMP_DIR/curl.err" || true)"
    [ -n "$code" ] || code="000"
    printf '%s' "$code"
}

# ---- token（可选；绝不打印内容） --------------------------------------------
TOKEN="${SMOKE_TOKEN:-}"
if [ -z "$TOKEN" ] && [ -n "$TOKEN_FILE" ]; then
    if [ -r "$TOKEN_FILE" ]; then
        TOKEN="$(tr -d '\r\n' < "$TOKEN_FILE")"
    else
        echo "WARN  --token-file 不可读（$TOKEN_FILE），按无 token 模式继续" >&2
    fi
fi
CURL_AUTH=()
if [ -n "$TOKEN" ]; then
    CURL_AUTH=(-H "Authorization: Bearer ${TOKEN}")
fi

echo "== smoke =="
echo "api_base=${API_BASE}  web_base=${WEB_BASE}  expected_modules=${EXPECTED_MODULES}"
echo "token=$( [ -n "$TOKEN" ] && echo 'set(已隐藏)' || echo 'none(第4项放宽到 200/401)' )"
echo

# ---- 1. /api/v1/health ------------------------------------------------------
echo "[1/4] GET ${API_BASE}/api/v1/health"
code="$(http_get "${API_BASE}/api/v1/health" "$TMP_DIR/health.json")"
if [ "$code" = "200" ]; then
    status="$(json_str "$TMP_DIR/health.json" status)"
    if [ "$status" = "ok" ]; then
        pass "/api/v1/health 200 status=ok"
    else
        fail "/api/v1/health 200 status=ok" "body.status=${status:-<空>}（期望 ok）"
    fi
else
    fail "/api/v1/health 200 status=ok" "HTTP ${code}$( [ -s "$TMP_DIR/curl.err" ] && echo "；$(tr '\n' ' ' < "$TMP_DIR/curl.err")" )"
fi
echo

# ---- 2. /api/v1/_meta/modules ----------------------------------------------
echo "[2/4] GET ${API_BASE}/api/v1/_meta/modules（${EXPECTED_MODULES} 个模块，loaded 全 true）"
code="$(http_get "${API_BASE}/api/v1/_meta/modules" "$TMP_DIR/mods.json")"
modules_ok=0
if [ "$code" = "200" ]; then
    if command -v python3 >/dev/null 2>&1; then
        parsed="$(python3 - "$TMP_DIR/mods.json" <<'PY' 2>/dev/null || true
import json, sys

rows = json.load(open(sys.argv[1], encoding="utf-8"))
if not isinstance(rows, list):
    rows = []
unloaded = [str(r.get("name", "?")) for r in rows if not r.get("loaded")]
not_started = [str(r.get("name", "?")) for r in rows if not r.get("started")]
print(len(rows))
print(",".join(unloaded))
print(",".join(not_started))
PY
)"
        count="$(printf '%s\n' "$parsed" | sed -n '1p')"
        unloaded="$(printf '%s\n' "$parsed" | sed -n '2p')"
        not_started="$(printf '%s\n' "$parsed" | sed -n '3p')"
    else
        count="$(grep -o '"name"[[:space:]]*:' "$TMP_DIR/mods.json" | wc -l | tr -d ' ')"
        if grep -q '"loaded"[[:space:]]*:[[:space:]]*false' "$TMP_DIR/mods.json"; then
            unloaded="(未用 python3，无法列名；见 $TMP_DIR/mods.json)"
        else
            unloaded=""
        fi
        not_started=""
    fi
    if [ "${count:-0}" = "$EXPECTED_MODULES" ] && [ -z "${unloaded:-}" ]; then
        pass "/api/v1/_meta/modules 200 count=${count} loaded=all-true"
        [ -n "${not_started:-}" ] && note "有模块 started=false（加载成功但未启动）：${not_started}"
        modules_ok=1
    else
        fail "/api/v1/_meta/modules 200 count=${EXPECTED_MODULES} loaded=all-true" \
            "count=${count:-0} unloaded=[${unloaded:-}]"
    fi
else
    fail "/api/v1/_meta/modules 200 count=${EXPECTED_MODULES} loaded=all-true" "HTTP ${code}"
fi
echo

# ---- 3. 前端入口 / ----------------------------------------------------------
echo "[3/4] GET ${WEB_BASE}/（nginx 静态站 + SPA 回退）"
code="$(http_get "${WEB_BASE}/" "$TMP_DIR/index.html")"
if [ "$code" = "200" ] && [ -s "$TMP_DIR/index.html" ]; then
    pass "/ 200（nginx 在 8084 提供 frontend/dist）"
else
    fail "/ 200" "HTTP ${code}，body_bytes=$(wc -c < "$TMP_DIR/index.html" 2>/dev/null || echo 0)；检查 nginx 是否 reload、dist 是否存在"
fi
echo

# ---- 4. /api/v1/tutor/llm/models -------------------------------------------
echo "[4/4] GET ${API_BASE}/api/v1/tutor/llm/models"
code="$(http_get "${API_BASE}/api/v1/tutor/llm/models" "$TMP_DIR/models.json" ${CURL_AUTH[@]+"${CURL_AUTH[@]}"})"
if [ -n "$TOKEN" ]; then
    if [ "$code" = "200" ]; then
        pass "/api/v1/tutor/llm/models 200（带 token）"
    else
        fail "/api/v1/tutor/llm/models 200（带 token）" "HTTP ${code}（token 无效/过期，或路由回归）"
    fi
else
    if [ "$code" = "200" ]; then
        pass "/api/v1/tutor/llm/models 200"
    elif [ "$code" = "401" ]; then
        pass "/api/v1/tutor/llm/models 401（auth-gated，无 token 时属预期）"
        note "未带 token，只证明路由存在且鉴权中间件在拦；严格 200 请用 --token-file"
    else
        fail "/api/v1/tutor/llm/models 200|401（无 token）" "HTTP ${code}"
    fi
fi
echo

# ---- 汇总 -------------------------------------------------------------------
total=$((PASS_COUNT + FAIL_COUNT))
if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "SMOKE OK: ${PASS_COUNT}/${total} PASS"
    exit 0
fi
echo "SMOKE FAILED: ${PASS_COUNT}/${total} PASS, ${FAIL_COUNT} FAIL -> ${FAILED_NAMES[*]}"
exit 1