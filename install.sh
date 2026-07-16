#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if ! command -v docker >/dev/null 2>&1; then
  echo "Docker is not installed in this LXC." >&2
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "Docker Compose v2 is not installed." >&2
  exit 1
fi

if [[ ! -S /var/run/docker.sock ]]; then
  echo "/var/run/docker.sock was not found." >&2
  exit 1
fi

if [[ ! -f .env ]]; then
  cp .env.example .env
fi

socket_gid="$(stat -c '%g' /var/run/docker.sock)"
sed -i -E "s/^DOCKER_GID=.*/DOCKER_GID=${socket_gid}/" .env

echo "Docker socket GID set to ${socket_gid}."
echo "Edit .env and set TELEGRAM_BOT_TOKEN, then run:"
echo "  docker compose up -d --build"
