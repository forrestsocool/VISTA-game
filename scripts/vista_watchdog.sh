#!/usr/bin/env bash
set -u

ROOT="${VISTA_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$ROOT" || exit 1
VISTA_CHROME_PROFILE_DIR="${VISTA_CHROME_PROFILE_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/vista-cloudphone-profile}"
VISTA_CHROME_BIN="${VISTA_CHROME_BIN:-$(command -v google-chrome-stable || command -v chromium || command -v chromium-browser || true)}"
STATE="$ROOT/runs/vista-watchdog"
mkdir -p "$STATE"
exec >>"$STATE/watchdog.log" 2>&1
echo "[$(date '+%F %T')] watchdog"

chrome_restarted=0
if ! ss -ltn 2>/dev/null | grep -q ':9222 '; then
    echo "starting headless chrome"
    setsid nohup "$VISTA_CHROME_BIN" \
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
        >"$STATE/chrome.log" 2>&1 < /dev/null &
    chrome_restarted=1
    for _ in $(seq 1 30); do
        sleep 1
        ss -ltn 2>/dev/null | grep -q ':9222 ' && break
    done
fi

if ! ss -ltn 2>/dev/null | grep -q ':9222 '; then
    echo "chrome failed to start"
    exit 1
fi

CURRENT_FILE="$STATE/current_run"
RUN_DIR=""
if [ -f "$CURRENT_FILE" ]; then
    RUN_DIR=$(cat "$CURRENT_FILE")
fi

vista_pid=""
if [ -f "$STATE/vista.pid" ]; then
    vista_pid=$(cat "$STATE/vista.pid")
fi
live_pid=""
if [ -f "$STATE/live.pid" ]; then
    live_pid=$(cat "$STATE/live.pid")
fi

vista_alive=0
if [ -n "$vista_pid" ] && kill -0 "$vista_pid" 2>/dev/null; then
    vista_alive=1
fi

if [ "$chrome_restarted" -eq 1 ]; then
    [ -n "$vista_pid" ] && kill "$vista_pid" 2>/dev/null || true
    [ -n "$live_pid" ] && kill "$live_pid" 2>/dev/null || true
    vista_alive=0
fi

# Only touch the Redfinger page via vista_open_m2.py when restarting or booting,
# avoiding per-minute CDP contention with an active VISTA run.
if [ "$chrome_restarted" -eq 1 ] || [ "$vista_alive" -eq 0 ]; then
    if ! .venv/bin/python scripts/vista_open_m2.py >>"$STATE/m2.log" 2>&1; then
        echo "M2 open failed"
        exit 1
    fi
fi

if [ "$vista_alive" -eq 0 ]; then
    RUN_DIR="runs/cloudphone-live-$(date +%Y%m%d-%H%M%S)"
    echo "$RUN_DIR" > "$CURRENT_FILE"
    [ -n "$live_pid" ] && kill "$live_pid" 2>/dev/null || true
    echo "starting live_view for $RUN_DIR"
    setsid nohup .venv/bin/python scripts/live_view.py \
        --run-dir "$RUN_DIR" \
        --cdp-url http://127.0.0.1:9222 \
        --capture-mode live \
        --capture-target element \
        --capture-selector video \
        --fps 15 \
        --port 8765 \
        >"$STATE/live.log" 2>&1 < /dev/null &
    echo $! > "$STATE/live.pid"

    set -a
    . "$HOME/.codex/vista-provider.env"
    set +a
    export VISTA_AUTO_COMPACT_LIMIT=34000
    export VISTA_CAPTURE_JPEG_QUALITY=80
    export ARC3_CLAUDE_BASE_URL="${ARC3_CODEX_BASE_URL%/}"
    export ANTHROPIC_AUTH_TOKEN="$ARC3_CODEX_BEARER_TOKEN"
    VISTA_BACKEND="${VISTA_BACKEND:-claude}"
    EXTRA_BACKEND_ARGS=()
    if [ "$VISTA_BACKEND" = "claude" ]; then
        EXTRA_BACKEND_ARGS+=(--compact-window 38000)
    fi
    echo "starting vista ($VISTA_BACKEND) for $RUN_DIR"
    setsid nohup .venv/bin/vista --profile cloudphone --backend "$VISTA_BACKEND" run \
        --cdp-url http://127.0.0.1:9222 \
        --input-mode mouse \
        --capture-mode auto \
        --viewport-width 676 \
        --viewport-height 390 \
        --game-id redfinger-m2 \
        --goal "高效低成本搬砖与升级（通用手游策略）：【最高优先级——货币与资产分类经营】进入任何游戏首要弄清所有货币与核心资源类型，并在 GUIDE.md 建立分类表：1)「不可交易/绑定类成长货币与资源」（如绑定币、师贡/帮贡、技能/装备/宠物强化材料、升级礼包等）必须主动高效花费，持续提升战力、清怪速度与升级效率，绝不闲置囤积；2)「可交易或满足条件（如月卡/摆摊/拍卖行）后可交易的流通货币与高价值物品」是最终搬砖目标，必须优先选择高产出活动积极获取并严格保护、避免无谓消耗。其次原则：3) 优先高经验与高流通产出的日常/主线/挂机内容，顺手领完福利、邮件与活跃宝箱，遇解谜或卡点尝试≤3次即切换；4) 真人防投诉礼仪：优先单人、AI助战或自动跟随；若进真人队务必立即开自动战斗、不当拖慢节奏的队长（有人申请队长可同意或主动退队），若明显卡顿或跟不上立即礼貌退队切回单人；5) 常规操作简短低思考直接点击，减少无意义 inspect 与无效徘徊。" \
        --model agent2api/deepseek-v4.1-flash \
        --effort low \
        --settle-ms 500 \
        "${EXTRA_BACKEND_ARGS[@]}" \
        --max-decisions 0 \
        --output "$RUN_DIR" \
        >"$STATE/vista.log" 2>&1 < /dev/null &
    echo $! > "$STATE/vista.pid"
else
    if ! ss -ltn 2>/dev/null | grep -q ':8765 '; then
        echo "starting live_view for existing run $RUN_DIR"
        setsid nohup .venv/bin/python scripts/live_view.py \
            --run-dir "$RUN_DIR" \
            --cdp-url http://127.0.0.1:9222 \
            --capture-mode live \
            --capture-target element \
            --capture-selector video \
            --fps 15 \
            --port 8765 \
            >"$STATE/live.log" 2>&1 < /dev/null &
        echo $! > "$STATE/live.pid"
    fi
fi

echo "watchdog complete"
