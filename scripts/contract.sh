#!/usr/bin/env bash
# The project contract. One entry point for humans, CI and agents.
#
# Usage: scripts/contract.sh <setup|test|e2e|up|down|reset|logs|lint|fmt|doctor>
#
# Override any verb by creating scripts/dev/<verb>.sh — it is executed instead
# of the detected default. Keep overrides small; keep the verb names identical
# across repos.
set -euo pipefail

verb="${1:-}"
cd "$(dirname "$0")/.."

fail() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
step() { printf '\033[36m==>\033[0m %s\n' "$*"; }

# ---------- per-repo override ----------
if [ -x "scripts/dev/${verb}.sh" ]; then
  step "override: scripts/dev/${verb}.sh"
  exec "scripts/dev/${verb}.sh"
fi

# ---------- stack detection ----------
has() { [ -f "$1" ]; }
services() { has compose.yml || has compose.yaml || has docker-compose.yml; }
compose() {
  if command -v podman >/dev/null 2>&1; then
    local f=compose.yml; [ -f "$f" ] || f=compose.yaml; [ -f "$f" ] || f=docker-compose.yml
    podman compose -f "$f" "$@" 2>/dev/null || podman-compose -f "$f" "$@"
  else
    docker compose "$@" 2>/dev/null || docker-compose "$@"
  fi
}

case "$verb" in
  setup)
    [ -f .env ] && [ -f .env.example ] && step ".env exists, leaving it alone"
    if [ -f .env.example ] && [ ! -f .env ]; then
      step "creating .env from .env.example"
      cp .env.example .env
    fi
    if has gradlew; then step "gradle wrapper"; ./gradlew --version >/dev/null
    elif has Cargo.toml; then step "cargo fetch"; cargo fetch
    elif has pyproject.toml; then
      step "uv sync"; command -v uv >/dev/null || fail "uv not installed"
      uv sync
    elif has package.json; then
      step "install js deps"
      if [ -f bun.lockb ] || [ -f bun.lock ]; then bun install; else bun install; fi
    elif has go.mod; then step "go mod download"; go mod download
    else step "no stack detected — add scripts/dev/setup.sh"; fi
    ;;

  test)
    if has gradlew; then ./gradlew test
    elif has Cargo.toml; then cargo test --quiet
    elif has pyproject.toml; then uv run pytest -q
    elif has package.json; then
      if grep -q '"test"' package.json; then bun run test; else fail "no test script in package.json"; fi
    elif has go.mod; then go test ./...
    else fail "no stack detected — add scripts/dev/test.sh"; fi
    ;;

  e2e)
    if has scripts/dev/e2e.sh; then exec scripts/dev/e2e.sh; fi
    if services; then
      step "starting services"
      compose up -d
      trap 'step "stopping services"; compose down >/dev/null 2>&1 || true' EXIT
      step "waiting for health"
      sleep 3
    fi
    exec "$0" test
    ;;

  up)    services && compose up -d || fail "no compose file" ;;
  down)  services && compose down || fail "no compose file" ;;
  reset) services && compose down -v || fail "no compose file" ;;

  logs)  services && compose logs -f --tail=100 || fail "no compose file" ;;

  lint)
    if has gradlew; then ./gradlew lint 2>/dev/null || step "no lint task"
    elif has Cargo.toml; then cargo clippy --quiet -- -D warnings && cargo fmt --check
    elif has pyproject.toml; then
      command -v ruff >/dev/null && ruff check . || true
      command -v pyrefly >/dev/null && pyrefly check || true
    elif has package.json; then
      grep -q '"lint"' package.json && bun run lint || true
      command -v tsc >/dev/null && tsc --noEmit || true
    elif has go.mod; then go vet ./...
    else step "no linter detected"; fi
    ;;

  fmt)
    if has gradlew; then ./gradlew spotlessApply 2>/dev/null || step "no format task"
    elif has Cargo.toml; then cargo fmt
    elif has pyproject.toml; then command -v ruff >/dev/null && ruff format . || true
    elif has package.json; then grep -q '"format"' package.json && bun run format || true
    elif has go.mod; then gofmt -w .
    else step "no formatter detected"; fi
    ;;

  doctor)
    step "repo: $(basename "$PWD")  branch: $(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo none)"
    for t in git just podman cargo uv bun go; do
      printf '  %-8s %s\n' "$t" "$(command -v "$t" >/dev/null && "$t" --version 2>/dev/null | head -1 || echo '-')"
    done
    printf '  %-8s %s\n' "env" "$([ -f .env ] && echo present || echo missing)"
    printf '  %-8s %s\n' "services" "$(services && echo compose || echo none)"
    ;;

  ""|help|-h|--help) sed -n '2,8p' "$0" ;;
  *) fail "unknown verb: $verb" ;;
esac
