#!/usr/bin/env bash
# Print the firmware version a release of HEAD would publish, or nothing.
#
# semantic-release picks the version from the conventional commits since the
# last v* tag. A release also needs a firmware change since that tag, so a
# case, PCB or notebook `feat` does not publish an identical binary; those
# commits still count toward the next firmware release.
#
# The semantic-release log goes to stderr, the version (if any) to stdout.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

LOG="$(mktemp)"
trap 'rm -f "${LOG}"' EXIT

if ! npx --no-install semantic-release --dry-run --no-ci >"${LOG}" 2>&1; then
  cat "${LOG}" >&2
  exit 1
fi
cat "${LOG}" >&2

VERSION=$(grep -Eo 'The next release version is [0-9]+\.[0-9]+\.[0-9]+' "${LOG}" | tail -n 1 | awk '{print $6}' || true)
if [[ -z "${VERSION}" ]]; then
  exit 0
fi

LAST_TAG=$(git describe --tags --abbrev=0 --match 'v[0-9]*' HEAD 2>/dev/null || true)
if [[ -n "${LAST_TAG}" ]] && git diff --quiet "${LAST_TAG}" HEAD -- Firmware tools/build_release_assets.sh; then
  echo "Commits since ${LAST_TAG} would release v${VERSION}, but none changes Firmware/; no release." >&2
  exit 0
fi

echo "${VERSION}"
