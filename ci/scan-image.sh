#!/usr/bin/env bash
# Scan an OCI layout with Grype. Fails on high or critical vulnerabilities that have a fix,
# unless ci/grype-exceptions.toml lists them with a reason and an expiry date.
#
#   ci/scan-image.sh LAYOUT_DIR REPORT_DIR
set -euo pipefail

layout=$(cd "$1" && pwd)
mkdir -p "$2"
report=$(cd "$2" && pwd)
cd "$(dirname "$0")/.."
. ci/tools.env

python3 ci/grype_exceptions.py ci/grype-exceptions.toml >"$report/grype-config.json"

# The vulnerability database is over 1 GB unpacked, so it goes on disk rather than in a tmpfs.
work=$(mktemp -d "$report/.grype.XXXXXX")
trap 'rm -rf "$work"' EXIT

docker run --rm --user "$(id -u):$(id -g)" \
  --env HOME=/work --env TMPDIR=/work --env GRYPE_DB_CACHE_DIR=/work/db \
  --volume "$layout:/image:ro" --volume "$report:/report" --volume "$work:/work" \
  "$GRYPE_IMAGE" oci-dir:/image --config /report/grype-config.json \
  --only-fixed --fail-on high --output table --output json=/report/grype.json
