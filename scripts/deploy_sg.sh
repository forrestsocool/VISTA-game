#!/usr/bin/env bash
set -euo pipefail

readonly APP_DIR="/opt/vista-game"
readonly CONTAINER_NAME="vista-game"
readonly PLAYER_IMAGE="arc3-codex-player:0.1"
readonly PLAYER_DOCKERFILE="Dockerfile.codex-player"
readonly WAIT_SECONDS=300

log() {
  printf '[deploy-sg] %s\n' "$*"
}

die() {
  printf '[deploy-sg] ERROR: %s\n' "$*" >&2
  exit 1
}

print_container_status() {
  local status health ports

  status="$(sudo docker inspect --format '{{.State.Status}}' "$CONTAINER_NAME" 2>/dev/null || printf 'unknown')"
  health="$(sudo docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}n/a{{end}}' "$CONTAINER_NAME" 2>/dev/null || printf 'n/a')"

  printf '[deploy-sg] Container: %s (health: %s)\n' "$status" "$health"

  ports="$(sudo docker port "$CONTAINER_NAME" 2>/dev/null || true)"
  if [[ -n "$ports" ]]; then
    printf '[deploy-sg] Ports:\n%s\n' "$ports"
  else
    printf '[deploy-sg] Ports: none published\n'
  fi
}

for command_name in git sudo docker; do
  command -v "$command_name" >/dev/null 2>&1 \
    || die "Required command not found: $command_name"
done

[[ -d "$APP_DIR/.git" ]] || die "Git checkout not found at $APP_DIR"
cd -- "$APP_DIR"

log "Fetching latest origin/main"
git fetch origin main
git reset --hard origin/main
log "Using revision $(git rev-parse --short HEAD)"

[[ -f docker-compose.yml ]] || die "docker-compose.yml is missing from $APP_DIR"
[[ -f "$PLAYER_DOCKERFILE" ]] || die "$PLAYER_DOCKERFILE is missing from $APP_DIR"

# CI runs without a TTY, so fail fast instead of hanging on a sudo prompt.
sudo -n docker version >/dev/null 2>&1 \
  || die "Passwordless sudo access to Docker is required for this deploy user"

if sudo docker image inspect "$PLAYER_IMAGE" >/dev/null 2>&1; then
  log "Player image $PLAYER_IMAGE already exists"
else
  log "Player image $PLAYER_IMAGE is missing; building it"
  sudo docker build \
    --tag "$PLAYER_IMAGE" \
    --file "$PLAYER_DOCKERFILE" \
    "$APP_DIR"
fi

log "Starting vista service"
sudo docker compose up -d --build vista

log "Waiting up to ${WAIT_SECONDS}s for every configured player to be ready"
status=""
for ((attempt = 1; attempt <= WAIT_SECONDS; attempt++)); do
  status="$(sudo docker inspect --format '{{.State.Health.Status}}' "$CONTAINER_NAME" 2>/dev/null || true)"
  if [[ "$status" == "healthy" ]]; then
    break
  fi
  if ((attempt < WAIT_SECONDS)); then
    sleep 1
  fi
done

if [[ "$status" != "healthy" ]]; then
  print_container_status
  sudo docker exec "$CONTAINER_NAME" python3 src/vista/benchmarks/cloudphone/liveness.py || true
  die "Not all players reached readiness within ${WAIT_SECONDS}s"
fi

print_container_status
log "Deployment complete"
