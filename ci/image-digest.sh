#!/usr/bin/env bash
# Print the digest of the single image in an OCI layout, after checking its manifest's bytes.
# With a second argument, also fail unless the digest is the expected one.
#
#   ci/image-digest.sh LAYOUT_DIR [EXPECTED_DIGEST]
set -euo pipefail

layout=$1
expected=${2:-}

digest=$(jq -er 'if (.manifests | length) == 1 then .manifests[0].digest
                 else error("expected exactly one image in the layout") end' "$layout/index.json")
hex=${digest#sha256:}
echo "${hex}  ${layout}/blobs/sha256/${hex}" | shasum -a 256 --check --status

if [ -n "$expected" ] && [ "$digest" != "$expected" ]; then
  echo "Image digest is ${digest}, expected ${expected}" >&2
  exit 1
fi
echo "$digest"
