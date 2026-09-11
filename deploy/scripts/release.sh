#!/usr/bin/env bash
# Build the image from an exact commit and pin the deployment to its digest.
#
#   ./release.sh <git-sha>
#
# The tag is the commit; the digest is what `.env` gets, because `21` §1 asks for
# an immutable digest rather than a moving tag.
set -euo pipefail

COMMIT="${1:?usage: release.sh <git-sha>}"
cd "$(dirname "$0")/.."
REPO_ROOT="$(git -C .. rev-parse --show-toplevel)"

git -C "${REPO_ROOT}" fetch --all --quiet
git -C "${REPO_ROOT}" checkout --quiet "${COMMIT}"
echo "building from $(git -C "${REPO_ROOT}" rev-parse HEAD)"

docker build -t "pls:${COMMIT}" "${REPO_ROOT}"
DIGEST="$(docker image inspect "pls:${COMMIT}" --format '{{index .Id}}')"

sed -i.bak "s|^PLS_IMAGE=.*|PLS_IMAGE=${DIGEST}|" .env
echo "PLS_IMAGE=${DIGEST}  (tag pls:${COMMIT}; previous .env kept as .env.bak)"
