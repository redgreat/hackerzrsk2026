#!/usr/bin/env bash
set -euo pipefail
cd /root/hackerzrsk2026-wiki-test
exec 9>.sync-test.lock
flock -n 9 || exit 0

image=quay.io/zrsk/hackerzrsk2026:test-production
health=http://127.0.0.1:8001/api/health
base=(docker compose -p hackerzrsk-wiki-test -f compose.yml)
docker pull "$image"
candidate=$(docker image inspect "$image" --format '{{.Id}}')
current=$("${base[@]}" ps -q app)
if [[ -n "$current" ]] &&
    [[ "$(docker inspect "$current" --format '{{.Image}}')" == "$candidate" ]] &&
    curl -fsS --max-time 5 "$health" >/dev/null; then
  exit 0
fi

# 固定本次部署使用的镜像，迁移与应用启动使用同一版本。
ref=$(docker image inspect "$image" --format '{{index .RepoDigests 0}}')
printf 'services:\n  app:\n    image: %s\n' "$ref" > .sync-image.yml.tmp
mv .sync-image.yml.tmp .sync-image.yml
compose=("${base[@]}" -f .sync-image.yml)
"${compose[@]}" up -d --wait --wait-timeout 60 db
"${compose[@]}" run --rm --pull never app python -m app.cli init-db
"${compose[@]}" up -d --no-deps --pull never --wait --wait-timeout 90 app
curl -fsS --max-time 5 "$health"
