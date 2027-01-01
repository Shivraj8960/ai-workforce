#!/usr/bin/env bash
set -euo pipefail
backend=${1:?backend image required}
frontend=${2:?frontend image required}
suffix="$(date +%s)-$$-${RANDOM}"
network="nex-smoke-$suffix"
api="nex-api-$suffix"
web="nex-web-$suffix"
cleanup() {
  docker rm -f "$web" "$api" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker network create "$network" >/dev/null
docker run -d --name "$api" --network "$network" --network-alias backend \
  -e NEX_ENV=testing -e PYTHON_DOTENV_DISABLED=1 \
  -e NEX_JWT_SECRET=synthetic-ci-only-jwt-secret-not-for-deployment-000000 \
  -e NEX_API_KEY=synthetic-ci-only-api-key-not-for-deployment-000000 \
  -e NEX_RATE_LIMIT_SECRET=synthetic-ci-only-rate-secret-not-for-deployment-000000 \
  -e NEX_BILLING_PROVIDER=disabled -e NEX_BILLING_LIVE_ENABLED=false \
  "$backend" >/dev/null
docker run -d --name "$web" --network "$network" "$frontend" >/dev/null
for attempt in $(seq 1 60); do
  if docker exec "$web" wget -q -O /dev/null http://127.0.0.1:8080/health 2>/dev/null &&
     docker exec "$web" wget -q -O /dev/null http://127.0.0.1:8080/index.html 2>/dev/null; then
    echo "Container HTTP smoke passed"
    exit 0
  fi
  sleep 2
done
docker logs --tail 40 "$api" >&2 || true
docker logs --tail 40 "$web" >&2 || true
echo "Container smoke failed" >&2
exit 1
