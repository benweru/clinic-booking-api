#!/usr/bin/env bash
# Rescan the image tagged "production" with a fresh Grype database.
#
#   ci/rescan-production.sh LAYOUT_DIR REPORT_DIR
#
# If that tag does not exist yet, print a notice and exit 0. Any other registry
# error fails. Credentials come from the Docker config directory ($DOCKER_CONFIG).
set -euo pipefail

layout=$1
report=$2
repository=${REPOSITORY:-ghcr.io/benweru/clinic-booking-api}
cd "$(dirname "$0")/.."
. ci/tools.env

auth=${DOCKER_CONFIG:-$HOME/.docker}
mkdir -p "$auth" "$layout" "$report"
layout=$(cd "$layout" && pwd)
report=$(cd "$report" && pwd)

workdir=$(mktemp -d)
errors=$(mktemp)
trap 'rm -rf "$workdir" "$errors"' EXIT

crane() {
  docker run --rm --network host --user "$(id -u):$(id -g)" \
    --volume "$workdir:/out" --volume "$auth:/auth:ro" --env DOCKER_CONFIG=/auth \
    "$CRANE_IMAGE" "$@"
}

if ! digest=$(crane digest "${repository}:production" 2>"$errors"); then
  # Only a missing tag is allowed to skip the scan. Auth failures, timeouts and
  # any other registry error must fail, or a broken login would look like "no image yet".
  if grep -Eq 'MANIFEST_UNKNOWN|NAME_UNKNOWN' "$errors"; then
    echo "::notice title=Production image not published yet::ghcr.io tag production does not exist, so there is nothing to rescan. The tag is moved only after a verified production deploy."
    echo "No production tag at ${repository}:production; skipping the rescan."
    cat "$errors"
    exit 0
  fi
  cat "$errors" >&2
  exit 1
fi

echo "Production image ${repository}@${digest}"
# --format=oci writes an OCI layout directory (index.json, oci-layout, blobs/), which is
# what ci/image-digest.sh and ci/scan-image.sh already consume. It is not a tar archive.
crane pull --format=oci "${repository}@${digest}" /out/image
cp -a "$workdir/image/." "$layout/"
ci/image-digest.sh "$layout" "$digest"
ci/scan-image.sh "$layout" "$report"
