#!/usr/bin/env bash
# Finish the GitHub release of a tag semantic-release already pushed: create it
# when absent, or complete and publish its draft. Never deletes or overwrites.
#
# Usage: tools/resume_release.sh <tag> <assets-dir>
# Env:   GH_TOKEN, REPO (owner/name)
set -euo pipefail

TAG="$1"
DIR="$2"
FILES=(manifest.json "minipar-fw-${TAG}.bin" bootloader.bin partitions.bin boot_app0.bin)
EXPECTED=$(printf '%s\n' "${FILES[@]}" | sort | paste -sd ' ')

digest() { echo "sha256:$(sha256sum "${DIR}/$1" | cut -d' ' -f1)"; }

RELEASES=$(gh api --paginate "repos/${REPO}/releases?per_page=100" \
  --jq ".[] | select(.tag_name == \"${TAG}\") | \"\(.id) \(.draft)\"")

if [[ -z "${RELEASES}" ]]; then
  gh release create "${TAG}" "${FILES[@]/#/${DIR}/}" --repo "${REPO}" --verify-tag \
    --title "MiniPAR firmware ${TAG}" --generate-notes
  exit 0
fi
if [[ "$(wc -l <<<"${RELEASES}")" -ne 1 ]]; then
  echo "::error::Several releases for ${TAG}: ${RELEASES}"
  exit 1
fi
ID="${RELEASES%% *}"
if [[ "${RELEASES#* }" == "false" ]]; then
  echo "${TAG} is already published."
  exit 0
fi

assets() {
  gh api --paginate "repos/${REPO}/releases/${ID}/assets?per_page=100" \
    --jq '.[] | "\(.name) \(.state) \(.digest)"'
}

WANT=$(for FILE in "${FILES[@]}"; do echo "${FILE} uploaded $(digest "${FILE}")"; done | sort)

# Check what the draft already holds before changing anything.
EXISTING=$(assets)
while read -r LINE; do
  if [[ -n "${LINE}" ]] && ! grep -qxF "${LINE}" <<<"${WANT}"; then
    echo "::error::Draft ${TAG} has '${LINE}', which is not this build's; fix the draft by hand"
    exit 1
  fi
done <<<"${EXISTING}"

for FILE in "${FILES[@]}"; do
  if ! awk -v n="${FILE}" '$1 == n { found = 1 } END { exit !found }' <<<"${EXISTING}"; then
    test "$(gh api "repos/${REPO}/releases/${ID}" --jq .draft)" = true
    gh api -X POST "https://uploads.github.com/repos/${REPO}/releases/${ID}/assets?name=${FILE}" \
      -H "Content-Type: application/octet-stream" --input "${DIR}/${FILE}" >/dev/null
  fi
done

# Every asset, finished or not, must be exactly this build's.
FINAL=$(assets)
if [[ "$(sort <<<"${FINAL}")" != "${WANT}" ]]; then
  echo "::error::Draft ${TAG} assets are not exactly ${EXPECTED}; fix the draft by hand"
  exit 1
fi
gh api -X PATCH "repos/${REPO}/releases/${ID}" -F draft=false >/dev/null
