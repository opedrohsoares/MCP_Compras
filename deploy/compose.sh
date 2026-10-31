#!/usr/bin/env bash
# docker compose do mcp-compras com o arquivo certo: compose.sh ps, compose.sh logs app...
set -euo pipefail
exec docker compose --project-name mcp-compras --project-directory /srv/mcp-compras/deploy \
  -f /srv/mcp-compras/deploy/docker-compose.yml "$@"
