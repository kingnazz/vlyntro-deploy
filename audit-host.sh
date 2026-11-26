#!/usr/bin/env bash
# Read-only inventory. Run locally as an authorized operator; review output before sharing.
set -u
printf '\n=== HOST ===\n'; hostname; uname -sr; uptime; df -hT; free -h 2>/dev/null || true
printf '\n=== LISTENERS ===\n'; ss -lntup 2>/dev/null || true
printf '\n=== RUNNING SERVICES ===\n'; systemctl list-units --type=service --state=running --no-pager 2>/dev/null || true
printf '\n=== CONTAINERS (no environment variables) ===\n'; if command -v docker >/dev/null; then docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}' 2>/dev/null || true; docker volume ls 2>/dev/null || true; docker compose ls 2>/dev/null || true; fi
printf '\n=== CADDY FILE NAMES ONLY ===\n'; if [ -d /etc/caddy ]; then find /etc/caddy -maxdepth 3 -type f -print; fi
printf '\n=== APPLICATION DIRECTORIES (names only) ===\n'; for d in /opt /srv /var/www; do [ ! -d "$d" ] || find "$d" -mindepth 1 -maxdepth 2 -type d -print; done
printf '\n=== FOLLOW-UP ===\nReview reverse proxy routes, database dependencies and backup jobs locally. Do not paste secrets, environment files or private keys into tickets or GitHub.\n'
