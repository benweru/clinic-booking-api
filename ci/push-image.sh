#!/usr/bin/env bash
# Push an OCI layout to a registry and confirm the registry serves the expected digest.
#
#   ci/push-image.sh LAYOUT_DIR IMAGE:TAG EXPECTED_DIGEST
#
# Credentials, if needed, come from the Docker config directory ($DOCKER_CONFIG).
set -euo pipefail

layout=$(cd "$1" && pwd)
target=$2
expected=$3
cd "$(dirname "$0")/.."
. ci/tools.env

ci/image-digest.sh "$layout" "$expected" >/dev/null

auth=${DOCKER_CONFIG:-$HOME/.docker}
mkdir -p "$auth"
crane() {
  docker run --rm --network host --user "$(id -u):$(id -g)" \
    --volume "$layout:/image:ro" --volume "$auth:/auth:ro" --env DOCKER_CONFIG=/auth \
    "$CRANE_IMAGE" "$@"
}

crane push /image "$target"
pushed=$(crane digest "$target")
if [ "$pushed" != "$expected" ]; then
  echo "Registry serves ${pushed} for ${target}, expected ${expected}" >&2
  exit 1
fi
echo "Pushed ${target} (${pushed})"
