#!/usr/bin/env bash
#
# remote-deploy.sh - runs ON the target server, called over ssh by CI.
#
# WHY A SCRIPT ON THE SERVER, AND NOT A LIST OF ssh COMMANDS IN THE WORKFLOW
#   Deployment logic written as workflow steps can only be tested by pushing.
#   As a script it can be run by hand on the server when something is wrong at
#   01:00, it is identical for staging and production, and - the reason that
#   matters for this course - it is reusable from GitLab in section 4 without
#   being rewritten. The CI definition becomes a thin caller: authenticate,
#   copy, run.
#
# CONTRACT
#   Inputs, all via environment:
#     IMAGE               ghcr.io/owner/resmon
#     IMAGE_TAG           main | 1.2.3 | sha-abc1234
#     ENVIRONMENT         staging | production
#     HOST_PORT           8081 | 8080
#     POSTGRES_PASSWORD   secret
#   Expects compose.yaml next to itself.
#   Exit code 0 only if the new version answers /healthz AND reports the
#   version we asked for.
#
# IDEMPOTENT
#   Running it twice with the same inputs converges. Running it with a new tag
#   is the deployment.

set -euo pipefail

: "${IMAGE:?IMAGE not set}"
: "${IMAGE_TAG:?IMAGE_TAG not set}"
: "${ENVIRONMENT:?ENVIRONMENT not set}"
: "${HOST_PORT:?HOST_PORT not set}"
: "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD not set}"

HERE=$(cd "$(dirname "$0")" && pwd)
cd "$HERE"

export COMPOSE_PROJECT_NAME="resmon-${ENVIRONMENT}"
export IMAGE IMAGE_TAG ENVIRONMENT HOST_PORT POSTGRES_PASSWORD

echo "== deploying ${IMAGE}:${IMAGE_TAG} to ${ENVIRONMENT} on port ${HOST_PORT}"

# What is running now, so the log says what changed and a rollback has a target.
PREVIOUS=$(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.version"}}' \
            "${COMPOSE_PROJECT_NAME}-app-1" 2>/dev/null || true)
echo "   currently running: ${PREVIOUS:-nothing}"

# Pull before stopping anything. A failed pull - wrong tag, expired
# credentials, registry down - then costs nothing, instead of leaving the
# environment down while you debug.
echo "== pulling"
docker compose pull --quiet app

echo "== starting"
docker compose up -d --remove-orphans

# Wait for health rather than sleeping. `sleep 30` is a bet that the service
# starts in under thirty seconds and a waste of thirty seconds when it starts
# in two.
echo "== waiting for /healthz"
deadline=$((SECONDS + 120))
while :; do
    body=$(curl -fsS --max-time 3 "http://127.0.0.1:${HOST_PORT}/healthz" 2>/dev/null || true)
    if [ -n "$body" ]; then
        echo "   $body"
        break
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
        echo "FAILED: no healthy response within 120s" >&2
        echo "--- app logs ---" >&2
        docker compose logs --tail 40 app >&2 || true
        exit 1
    fi
    sleep 3
done

# Health alone is not proof of deployment: the OLD container is also healthy.
# Checking the reported version is what distinguishes "it works" from "the new
# one works", and catches a silently cached image tag.
echo "== verifying the running version"
reported=$(curl -fsS "http://127.0.0.1:${HOST_PORT}/healthz" \
           | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')
echo "   reported: ${reported}   expected: ${IMAGE_TAG}"
if [ "$reported" != "$IMAGE_TAG" ]; then
    echo "FAILED: the service is healthy but running '${reported}', not '${IMAGE_TAG}'" >&2
    exit 1
fi

# Old images accumulate fast - a few hundred MB per build. Prune only images,
# never volumes: the database lives in one.
echo "== pruning old images"
docker image prune -f --filter 'until=168h' >/dev/null 2>&1 || true

echo "== ${ENVIRONMENT} is running ${IMAGE}:${IMAGE_TAG}"
