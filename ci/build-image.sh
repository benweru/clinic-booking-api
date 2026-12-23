#!/usr/bin/env bash
# Build the runtime image once, as an OCI layout directory, and print its digest.
#
#   ci/build-image.sh LAYOUT_DIR COMMIT_SHA
#
# Nothing is pushed or loaded into Docker. Later steps push or scan this exact layout, so the
# digest printed here is the one that gets tested, published and deployed.
set -euo pipefail

layout=$1
commit=$2
cd "$(dirname "$0")/.."

# BuildKit's own provenance is off because it would wrap the image in an index and give it a
# second digest. Provenance comes from actions/attest instead.
docker buildx build \
  --platform linux/amd64 \
  --target runtime \
  --build-arg "GIT_SHA=${commit}" \
  --provenance=false \
  --sbom=false \
  --output "type=oci,tar=false,dest=${layout}" \
  . >&2

ci/image-digest.sh "$layout"
