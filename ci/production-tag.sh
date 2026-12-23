#!/usr/bin/env bash
# Read or move the "production" tag, which marks the last image that passed its smoke tests
# in production. A failed deploy rolls back to it.
#
#   ci/production-tag.sh get REPOSITORY      print its digest, or nothing if there is no tag
#   ci/production-tag.sh move IMAGE@DIGEST   point it at this image and confirm it moved
#
# Credentials come from the Docker config directory ($DOCKER_CONFIG).
set -euo pipefail

action=$1
target=$2
cd "$(dirname "$0")/.."
. ci/tools.env

auth=${DOCKER_CONFIG:-$HOME/.docker}
mkdir -p "$auth"
crane() {
  docker run --rm --network host --user "$(id -u):$(id -g)" \
    --volume "$auth:/auth:ro" --env DOCKER_CONFIG=/auth "$CRANE_IMAGE" "$@"
}

case $action in
  get)
    errors=$(mktemp)
    trap 'rm -f "$errors"' EXIT
    if ! crane digest "${target}:production" 2>"$errors"; then
      # Only "this tag does not exist" means there is no previous release. Any other failure
      # must stop the deploy, or a registry outage would silently disable rollback.
      grep -q MANIFEST_UNKNOWN "$errors" || { cat "$errors" >&2; exit 1; }
    fi
    ;;
  move)
    crane tag "$target" production
    moved=$(crane digest "${target%@*}:production")
    if [ "$moved" != "${target#*@}" ]; then
      echo "The production tag is ${moved}, expected ${target#*@}" >&2
      exit 1
    fi
    echo "Moved ${target%@*}:production to ${moved}"
    ;;
  *)
    echo "Unknown action: ${action}" >&2
    exit 2
    ;;
esac
