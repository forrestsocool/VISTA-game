#!/usr/bin/env bash
set -euo pipefail

ROOT="${VISTA_ROOT:-/opt/vista-game}"
SECRETS_DIR="${VISTA_SECRETS_DIR:-$ROOT/secrets}"
TOOLS_DIR="${VISTA_TOOLS_DIR:-$ROOT/tools}"
cd "$ROOT"

mkdir -p "$ROOT/runs" "$SECRETS_DIR" "$TOOLS_DIR" "$HOME/.codex" "$HOME/.dsh/profiles/headless"

# 1. Sync pinned Codex runtime into host-mounted tools/ so DooD `docker run -v` can bind-mount it
if [ -d /opt/vista-tools/codex/node_modules ]; then
    if [ ! -d "$TOOLS_DIR/codex/node_modules/@openai" ]; then
        echo "[entrypoint] syncing pinned Codex runtime to $TOOLS_DIR/codex ..."
        mkdir -p "$TOOLS_DIR/codex"
        cp -a /opt/vista-tools/codex/. "$TOOLS_DIR/codex/"
    fi
fi

ARCH="$(uname -m)"
if [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; then
    CODEX_PKG="codex-linux-arm64"
    CODEX_TRIPLE="aarch64-unknown-linux-musl"
else
    CODEX_PKG="codex-linux-x64"
    CODEX_TRIPLE="x86_64-unknown-linux-musl"
fi
export ARC3_CODEX_BIN="${ARC3_CODEX_BIN:-$TOOLS_DIR/codex/node_modules/@openai/$CODEX_PKG/vendor/$CODEX_TRIPLE/bin/codex}"
if [ ! -x "$ARC3_CODEX_BIN" ]; then
    echo "[entrypoint] WARNING: ARC3_CODEX_BIN not found at $ARC3_CODEX_BIN"
fi

# 2. Wire runtime secrets from mounted secrets/ directory (never baked into image or git)
if [ ! -f "$HOME/.dsh/profiles/headless/package.json" ]; then
    dsh --profile headless --help >/dev/null 2>&1 || true
fi
if [ -f "$SECRETS_DIR/vista-provider.env" ]; then
    cp -f "$SECRETS_DIR/vista-provider.env" "$HOME/.codex/vista-provider.env"
    chmod 600 "$HOME/.codex/vista-provider.env"
fi
if [ -f "$SECRETS_DIR/codex-auth.json" ]; then
    cp -f "$SECRETS_DIR/codex-auth.json" "$HOME/.codex/auth.json"
    chmod 600 "$HOME/.codex/auth.json"
elif [ ! -f "$HOME/.codex/auth.json" ]; then
    printf '{}\n' > "$HOME/.codex/auth.json"
    chmod 600 "$HOME/.codex/auth.json"
fi
if [ -f "$SECRETS_DIR/codex-config.toml" ]; then
    cp -f "$SECRETS_DIR/codex-config.toml" "$HOME/.codex/config.toml"
    chmod 600 "$HOME/.codex/config.toml"
fi
if [ -f "$SECRETS_DIR/dsh-cordis.patch.yml" ]; then
    cp -f "$SECRETS_DIR/dsh-cordis.patch.yml" "$HOME/.dsh/profiles/headless/cordis.patch.yml"
    chmod 600 "$HOME/.dsh/profiles/headless/cordis.patch.yml"
fi
if [ -f "$SECRETS_DIR/auth.env" ]; then
    mkdir -p "$ROOT/runs/vista-watchdog-tunnel"
    cp -f "$SECRETS_DIR/auth.env" "$ROOT/runs/vista-watchdog-tunnel/auth.env"
    chmod 600 "$ROOT/runs/vista-watchdog-tunnel/auth.env"
fi

# 3. Export runtime paths for vista_multi.sh
export VISTA_ROOT="$ROOT"
export VISTA_PYTHON="/opt/vista-venv/bin/python"
export VISTA_BIN="/opt/vista-venv/bin/vista"
export VISTA_CHROME_PROFILE_DIR="${VISTA_CHROME_PROFILE_DIR:-$SECRETS_DIR/chrome-profile}"
export VISTA_LIVE_HOST="${VISTA_LIVE_HOST:-0.0.0.0}"
export VISTA_AUDITOR_EFFORT="${VISTA_AUDITOR_EFFORT:-medium}"
export VISTA_AUDITOR_TIMEOUT_SEC="${VISTA_AUDITOR_TIMEOUT_SEC:-300}"
export VISTA_AUDITOR_INITIAL_DELAY_SEC="${VISTA_AUDITOR_INITIAL_DELAY_SEC:-60}"

# 4. Graceful shutdown handler
cleanup() {
    echo "[entrypoint] shutting down VISTA instances..."
    pkill -TERM -f "vista_auditor.py" 2>/dev/null || true
    pkill -TERM -f "live_view.py" 2>/dev/null || true
    pkill -TERM -f "vista --profile cloudphone" 2>/dev/null || true
    exit 0
}
trap cleanup SIGTERM SIGINT

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

echo "[entrypoint] launching VISTA cloudphone stack (backend=${VISTA_BACKEND:-codex}, target=${VISTA_TARGET:-all})..."
export VISTA_STACK_STATE=/run/vista
mkdir -p "$VISTA_STACK_STATE"
touch "$VISTA_STACK_STATE/boot"
# Only an explicit stack restart resets the shared auditor quota latch.
rm -f "$VISTA_STACK_STATE/audit-quota"
if ! VISTA_FRESH_CONTAINER=1 bash "$ROOT/scripts/vista_multi.sh" "${VISTA_BACKEND:-codex}" "${VISTA_TARGET:-all}"; then
    echo "[entrypoint] startup paused. Check player health before restarting."
fi

echo "[entrypoint] monitoring player health..."
touch "$ROOT/runs/vista-watchdog/chrome.log"
tail -n 0 -F "$ROOT"/runs/vista-watchdog*/auditor.log "$ROOT"/runs/vista-watchdog*/live.log "$ROOT"/runs/vista-watchdog/chrome.log 2>/dev/null &
"$VISTA_PYTHON" "$ROOT/src/vista/benchmarks/cloudphone/liveness.py" --watch &
wait "$!"
