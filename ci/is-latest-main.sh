#!/usr/bin/env bash
# Print "true" if GITHUB_SHA is still the newest commit on main, otherwise "false".
# Needs GITHUB_REPOSITORY, GITHUB_SHA and GH_TOKEN.
set -euo pipefail

latest=$(gh api "repos/${GITHUB_REPOSITORY}/commits/main" --jq .sha)
if [ "$latest" = "$GITHUB_SHA" ]; then
  echo true
else
  echo "::notice::Skipping deploy: ${GITHUB_SHA} is superseded by ${latest} on main" >&2
  echo false
fi
