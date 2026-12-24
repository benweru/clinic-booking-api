#!/usr/bin/env bash
# Fail unless GitHub signed build provenance saying that image.yml, in this repository, built
# this exact image from this commit on main.
#
#   ci/verify-attestation.sh IMAGE@DIGEST COMMIT_SHA
#
# Needs GITHUB_REPOSITORY and GH_TOKEN, plus registry credentials if the image is private.
set -euo pipefail

image=${1:-}
commit=${2:-}
: "${GITHUB_REPOSITORY:?}"

if ! [[ $image =~ ^[a-z0-9./:_-]+@sha256:[0-9a-f]{64}$ ]]; then
  echo "::error::Expected an image reference ending in @sha256:<digest>, got '${image}'. The image job did not publish an image, so there is nothing to deploy."
  exit 1
fi
if ! [[ $commit =~ ^[0-9a-f]{40}$ ]]; then
  echo "::error::Expected a full commit SHA, got '${commit}'"
  exit 1
fi

for attempt in 1 2 3; do
  if gh attestation verify "oci://${image}" \
    --repo "$GITHUB_REPOSITORY" \
    --signer-workflow "${GITHUB_REPOSITORY}/.github/workflows/image.yml" \
    --source-ref refs/heads/main \
    --source-digest "$commit" \
    --deny-self-hosted-runners; then
    exit 0
  fi
  [ "$attempt" = 3 ] || sleep "${RETRY_DELAY:-10}"
done

echo "::error::No valid build attestation for ${image} from commit ${commit}. Attestations are only created while the repository is PUBLIC, so if it was private when this image was built, make it public and re-run the whole workflow."
exit 1
