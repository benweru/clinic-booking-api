#!/usr/bin/env bash
# Write an SPDX JSON software bill of materials for an OCI layout.
#
#   ci/generate-sbom.sh LAYOUT_DIR OUTPUT_FILE
set -euo pipefail

layout=$(cd "$1" && pwd)
output=$2
cd "$(dirname "$0")/.."
. ci/tools.env

docker run --rm --volume "$layout:/image:ro" \
  "$SYFT_IMAGE" scan oci-dir:/image --output spdx-json >"$output"
jq -e '.packages | length > 0' "$output" >/dev/null
