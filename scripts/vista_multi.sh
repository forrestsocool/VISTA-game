#!/usr/bin/env bash
set -u

ROOT="${VISTA_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$ROOT" || exit 1

VISTA_PYTHON="${VISTA_PYTHON:-$([ -x "$ROOT/.venv/bin/python" ] && echo "$ROOT/.venv/bin/python" || command -v python3)}"
VISTA_BIN="${VISTA_BIN:-$([ -x "$ROOT/.venv/bin/vista" ] && echo "$ROOT/.venv/bin/vista" || command -v vista)}"
VISTA_CHROME_PROFILE_DIR="${VISTA_CHROME_PROFILE_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/vista-cloudphone-profile}"
VISTA_LIVE_HOST="${VISTA_LIVE_HOST:-127.0.0.1}"

BACKEND="${1:-}"
TARGET="${2:-all}"
LIVENESS="$ROOT/src/vista/benchmarks/cloudphone/liveness.py"
# Share the private credential file across instances, with explicit environment overrides.
vista_live_user="vista"
vista_live_password=""
auth_file="$ROOT/runs/vista-watchdog-tunnel/auth.env"
if [ -O "$auth_file" ] && [ "$(stat -Lc %a "$auth_file")" = 600 ]; then
    while IFS='=' read -r key value || [ -n "$key" ]; do
        case "$key" in
            VISTA_LIVE_AUTH_USER) vista_live_user="$value" ;;
            VISTA_LIVE_AUTH_PASSWORD) vista_live_password="$value" ;;
        esac
    done < "$auth_file"
fi
# Scope the credentials to live_view.
vista_live_user="${VISTA_LIVE_AUTH_USER-$vista_live_user}"
vista_live_password="${VISTA_LIVE_AUTH_PASSWORD-$vista_live_password}"
unset VISTA_LIVE_AUTH_USER VISTA_LIVE_AUTH_PASSWORD

if [ -z "$BACKEND" ]; then
    HOUR=$(date +%H)
    if [ $((10#$HOUR % 2)) -eq 1 ]; then
        BACKEND="claude"
    else
        BACKEND="codex"
    fi
fi

GOAL="高效低成本搬砖与升级（通用手游策略）：【最高优先级——货币与资产分类经营】进入任何游戏首要弄清所有货币与核心资源类型，并在 GUIDE.md 建立分类表：1)「不可交易/绑定类成长货币与资源」（如绑定币、师贡/帮贡、技能/装备/宠物强化材料、升级礼包等）必须主动高效花费，持续提升战力、清怪速度与升级效率，绝不闲置囤积；2)「可交易或满足条件（如月卡/摆摊/拍卖行）后可交易的流通货币与高价值物品」是最终搬砖目标，必须优先选择高产出活动积极获取并严格保护、避免无谓消耗。其次原则：3) 优先高经验与高流通产出的日常/主线/挂机内容，顺手领完福利、邮件与活跃宝箱，遇解谜或卡点尝试≤3次即切换；挂机自动打怪时禁止连续长时间纯 wait 空等（最多连续 5 次 wait 后必须主动核对当前目标进度、收益变化和新增红点；同一未变化的邮件/活动/任务红点本轮只查一次，限时副本或组队中优先保住进度；安全时用已确认的绑定资源提升战力并推进主线或换到更高收益练级区）；4) 真人防投诉礼仪：优先单人、AI助战或自动跟随；若进真人队务必立即开自动战斗、不当拖慢节奏的队长（有人申请队长可同意或主动退队），若明显卡顿或跟不上立即礼貌退队切回单人；5) 常规操作简短低思考直接点击，减少无意义 inspect 与无效徘徊。"

resolve_chrome_bin() {
    if [ -n "${VISTA_CHROME_BIN:-}" ] && [ -x "$VISTA_CHROME_BIN" ]; then
        echo "$VISTA_CHROME_BIN"
        return 0
    fi
    for candidate in google-chrome-stable brave-browser chromium chromium-browser; do
        if command -v "$candidate" >/dev/null 2>&1; then
            command -v "$candidate"
            return 0
        fi
    done
    local pw_chrome
    pw_chrome=$(find "${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}" -maxdepth 4 -type f \( -name chrome -o -name headless_shell \) 2>/dev/null | grep -E '/chrome$' | head -n 1 || true)
    if [ -n "$pw_chrome" ] && [ -x "$pw_chrome" ]; then
        echo "$pw_chrome"
        return 0
    fi
    return 1
}

ensure_chrome() {
    if ! ss -ltn 2>/dev/null | grep -q ':9222 '; then
        local chrome_bin
        chrome_bin="$(resolve_chrome_bin)" || {
            echo "No Chrome, Brave, or Chromium binary found (set VISTA_CHROME_BIN)"
            exit 1
        }
        mkdir -p "$ROOT/runs/vista-watchdog" "$VISTA_CHROME_PROFILE_DIR"
        rm -f "$VISTA_CHROME_PROFILE_DIR/SingletonLock" \
              "$VISTA_CHROME_PROFILE_DIR/SingletonCookie" \
              "$VISTA_CHROME_PROFILE_DIR/SingletonSocket"
        setsid nohup "$chrome_bin" \
            --headless=new \
            --remote-debugging-port=9222 \
            --user-data-dir="$VISTA_CHROME_PROFILE_DIR" \
            --window-size=960,680 \
            --no-first-run \
            --no-default-browser-check \
            --disable-dev-shm-usage \
            --no-sandbox \
            --mute-audio \
            --disable-gpu \
            --disable-background-networking \
            --disable-background-timer-throttling \
            --disable-renderer-backgrounding \
            --new-window https://h5app.gc.com.cn/webapp/ \
            >"$ROOT/runs/vista-watchdog/chrome.log" 2>&1 < /dev/null &
        for _ in $(seq 1 30); do
            sleep 1
            ss -ltn 2>/dev/null | grep -q ':9222 ' && break
        done
    fi
}

cleanup_orphan_containers() {
    local name="$1"
    local run_dir=""
    if [ -f "$ROOT/runs/vista-watchdog-$name/current_run" ]; then
        run_dir=$(cat "$ROOT/runs/vista-watchdog-$name/current_run" 2>/dev/null || true)
    fi
    if [ -n "$run_dir" ]; then
        local cids
        cids=$(docker ps -aq --filter "name=arc3-" 2>/dev/null || true)
        for cid in $cids; do
            if docker inspect --format '{{range .Mounts}}{{.Source}} {{end}}' "$cid" 2>/dev/null | grep -q "$run_dir"; then
                docker rm -f "$cid" >/dev/null 2>&1 || true
            fi
        done
    fi
}

stop_instance() {
    local name="$1"
    local state="$ROOT/runs/vista-watchdog-$name"
    for pidf in "$state/vista.pid" "$state/live.pid" "$state/auditor.pid"; do
        if [ -f "$pidf" ]; then
            local pid
            pid=$(cat "$pidf" 2>/dev/null || true)
            [ -n "$pid" ] && kill -TERM "$pid" 2>/dev/null || true
        fi
    done
    # Also clean legacy single-instance pids when restarting m2
    if [ "$name" = "m2" ]; then
        for pidf in "$ROOT/runs/vista-watchdog/vista.pid" "$ROOT/runs/vista-watchdog/live.pid"; do
            if [ -f "$pidf" ]; then
                local pid
                pid=$(cat "$pidf" 2>/dev/null || true)
                [ -n "$pid" ] && kill -TERM "$pid" 2>/dev/null || true
            fi
        done
    fi
    sleep 1
    cleanup_orphan_containers "$name"
}

start_instance() {
    local name="$1"
    local pad_id="$2"
    local port="$3"
    local state="$ROOT/runs/vista-watchdog-$name"
    local -x VISTA_PLAYBOOK_PATH="$state/PLAYBOOK.md"
    mkdir -p "$state"

    if [ -n "${VISTA_FRESH_CONTAINER:-}" ]; then
        # Host-mounted pidfiles belong to the old container's PID namespace.
        cleanup_orphan_containers "$name"
    else
        stop_instance "$name"
    fi
    sleep 1
    # Clean any lingering vista/live processes for this specific game-id/port
    pkill -TERM -f "game-id redfinger-$name" 2>/dev/null || true
    pkill -TERM -f "live_view.py.*--port $port" 2>/dev/null || true
    pkill -TERM -f "vista_auditor.py.*--state-dir $state" 2>/dev/null || true
    sleep 1

    if ! "$VISTA_PYTHON" scripts/vista_open_pad.py --pad-name "$name" --pad-id "$pad_id" >>"$state/pad.log" 2>&1; then
        echo "[$name] failed to open pad $pad_id"
        return 1
    fi

    # Preserve durable per-game GUIDE.md across restarts (strictly isolated per instance)
    local scope previous_scope=""
    scope=$(PYTHONPATH="$ROOT/src" "$VISTA_PYTHON" -c 'from vista.core.game_memory import scope; from pathlib import Path; import sys; print(scope(Path(sys.argv[1])))' "$state") || return 1
    local -x VISTA_MEMORY_DIR="$state/memory/$scope"
    mkdir -p "$VISTA_MEMORY_DIR" || return 1
    local seed_guide="$VISTA_MEMORY_DIR/GUIDE.md"
    if [ -s "$state/memory/current" ]; then
        previous_scope=$(cat "$state/memory/current")
    else
        previous_scope="$scope"
        if [ ! -f "$seed_guide" ] && [ -f "$state/GUIDE.md" ]; then
            cp "$state/GUIDE.md" "$seed_guide" || return 1
        fi
    fi
    unset VISTA_PREVIOUS_RUN
    if [ "$scope" = "$previous_scope" ] && [ -f "$state/current_run" ]; then
        local prev_run
        prev_run=$(cat "$state/current_run" 2>/dev/null || true)
        if [[ "$prev_run" == runs/cloudphone-"$name"-* && "$prev_run" != *..* ]]; then
            export VISTA_PREVIOUS_RUN="$ROOT/$prev_run"
        fi
        local prev_guide="$ROOT/$prev_run/run/transport/visible/GUIDE.md"
        if [ -n "${VISTA_PREVIOUS_RUN:-}" ] && [ -f "$prev_guide" ]; then
            if ! grep -qxF "No reliable model yet." "$prev_guide" 2>/dev/null; then
                cp -f "$prev_guide" "$seed_guide" 2>/dev/null || true
            fi
        fi
    fi

    local ts
    ts=$(date +%Y%m%d-%H%M%S)
    local run_dir="runs/cloudphone-$name-$BACKEND-$ts"
    "$VISTA_PYTHON" "$LIVENESS" --switch "$state" "$run_dir" || return 1
    printf '%s\n' "$scope" > "$state/memory/current" || return 1
    if [ "$name" = "m2" ]; then
        mkdir -p "$ROOT/runs/vista-watchdog"
        echo "$run_dir" > "$ROOT/runs/vista-watchdog/current_run"
    fi

    echo "[$(date '+%F %T')] starting live_view ($name, host $VISTA_LIVE_HOST, port $port) for $run_dir"
    VISTA_LIVE_AUTH_USER="$vista_live_user" VISTA_LIVE_AUTH_PASSWORD="$vista_live_password" \
    setsid nohup "$VISTA_PYTHON" scripts/live_view.py \
        --run-dir "$run_dir" \
        --cdp-url http://127.0.0.1:9222 \
        --page-url-match "padId=$pad_id" \
        --pad-name "$name" \
        --capture-mode live \
        --capture-target element \
        --capture-selector video \
        --fps 15 \
        --host "$VISTA_LIVE_HOST" \
        --port "$port" \
        >"$state/live.log" 2>&1 < /dev/null &
    echo $! > "$state/live.pid"

    set -a
    . "$HOME/.codex/vista-provider.env"
    set +a
    export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
    export VISTA_AUTO_COMPACT_LIMIT=34000
    export VISTA_INSPECTION_COOLDOWN="${VISTA_INSPECTION_COOLDOWN:-1}"
    export VISTA_RECHECK_TARGET="${VISTA_RECHECK_TARGET:-1}"
    export VISTA_CAPTURE_JPEG_QUALITY=65
    export VISTA_CAPTURE_FORMAT=webp
    export VISTA_CAPTURE_MAX_PIXELS=921600
    export VISTA_CAPTURE_NATIVE_VIDEO=1
    export VISTA_PAGE_URL_MATCH="padId=$pad_id"
    export VISTA_REDFINGER_PAD_NAME="$name"
    # Preserve the existing installation's calibrated readers. An empty map
    # disables them. New devices use generic controls unless explicitly mapped.
    export VISTA_HUD_LAYOUT=""
    local pair
    local -a layouts
    IFS=',' read -ra layouts <<< "${VISTA_HUD_LAYOUTS-m2=legacy-m2,m3=legacy-m3}"
    for pair in "${layouts[@]}"; do
        if [[ "$pair" == "$name="* ]]; then
            VISTA_HUD_LAYOUT="${pair#*=}"
        fi
    done
    export VISTA_SEED_GUIDE_PATH="$seed_guide"
    export ARC3_CLAUDE_BASE_URL="${ARC3_CODEX_BASE_URL%/}"
    export ANTHROPIC_AUTH_TOKEN="$ARC3_CODEX_BEARER_TOKEN"

    local extra_args=()
    if [ "$BACKEND" = "claude" ]; then
        extra_args+=(--compact-window 100000)
    fi

    echo "[$(date '+%F %T')] starting vista ($name, backend=$BACKEND, padId=$pad_id) for $run_dir"
    setsid nohup "$VISTA_BIN" --profile cloudphone --backend "$BACKEND" run \
        --cdp-url http://127.0.0.1:9222 \
        --input-mode mouse \
        --capture-mode auto \
        --viewport-width 676 \
        --viewport-height 390 \
        --game-id "redfinger-$name" \
        --goal "$GOAL" \
        --model agent2api/deepseek-v4.1-flash \
        --effort low \
        --settle-ms "${VISTA_SETTLE_MS:-850}" \
        "${extra_args[@]}" \
        --max-decisions 0 \
        --output "$run_dir" \
        >"$state/vista.log" 2>&1 < /dev/null &
    echo $! > "$state/vista.pid"

    if [ "${VISTA_AUDITOR_ENABLED:-1}" = "1" ]; then
        echo "[$(date '+%F %T')] starting auditor ($name, padId=$pad_id) for $run_dir"
        setsid nohup "$VISTA_PYTHON" scripts/vista_auditor.py \
            --state-dir "$state" \
            --playbook-path "$VISTA_PLAYBOOK_PATH" \
            --workspace-root "$ROOT" \
            --cdp-url http://127.0.0.1:9222 \
            --page-url-match "padId=$pad_id" \
            --model "${VISTA_AUDITOR_MODEL:-deepseek-v4.1-flash-sg}" \
            --effort "${VISTA_AUDITOR_EFFORT:-medium}" \
            --timeout-sec "${VISTA_AUDITOR_TIMEOUT_SEC:-300}" \
            --interval-sec "${VISTA_AUDITOR_INTERVAL_SEC:-1800}" \
            --initial-delay-sec "${VISTA_AUDITOR_INITIAL_DELAY_SEC:-1800}" \
            >"$state/auditor.log" 2>&1 < /dev/null &
        echo $! > "$state/auditor.pid"
    fi
}

ensure_chrome

# One real player is the quota probe. Do not exit the container on failure:
# restart: unless-stopped would otherwise repeatedly submit the same request.
pilot=""
pilot_started=0
launch() {
    if [ -n "$pilot" ]; then
        "$VISTA_PYTHON" "$LIVENESS" --wait "$pilot" || return 1
        pilot=""
    fi
    start_instance "$@" || return 1
    if [ "$pilot_started" = 0 ]; then
        pilot="$1"
        pilot_started=1
    fi
}

# Configure instances via VISTA_INSTANCES="m2:<pad_id>:8765,m3:<pad_id>:8766"
# or per-instance VISTA_M2_PAD_ID / VISTA_M3_PAD_ID environment variables.
if [ -n "${VISTA_INSTANCES:-}" ]; then
    IFS=',' read -ra _instances <<< "$VISTA_INSTANCES"
    for spec in "${_instances[@]}"; do
        IFS=':' read -r _name _pad_id _port <<< "$spec"
        [ -z "$_name" ] || [ -z "$_pad_id" ] || [ -z "$_port" ] && continue
        if [ "$TARGET" = "all" ] || [ "$TARGET" = "$_name" ]; then
            launch "$_name" "$_pad_id" "$_port" || exit 1
        fi
    done
else
    if ([ "$TARGET" = "all" ] || [ "$TARGET" = "m2" ]) && [ -n "${VISTA_M2_PAD_ID:-}" ]; then
        launch "m2" "$VISTA_M2_PAD_ID" "${VISTA_M2_PORT:-8765}" || exit 1
    fi
    if ([ "$TARGET" = "all" ] || [ "$TARGET" = "m3" ]) && [ -n "${VISTA_M3_PAD_ID:-}" ]; then
        launch "m3" "$VISTA_M3_PAD_ID" "${VISTA_M3_PORT:-8766}" || exit 1
    fi
fi
