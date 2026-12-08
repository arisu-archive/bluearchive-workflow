#!/usr/bin/env bash
# Validate and publish a chain step's result: job outputs version and changed,
# and one row (step, repo, version, changed, link) in the job summary.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../chain-token/lib.sh"

: "${STEP:?}" "${REPO:?}" "${VERSION_KIND:?}" "${CHANGED:?}"
: "${VERSION:=}" "${LINK:=}"

chain_expect "$REPO" "$RE_REPO" "repository name"
case $VERSION_KIND in
  tag) chain_expect "$VERSION" "$RE_TAG" "release tag" ;;
  commit) chain_expect "$VERSION" "$RE_COMMIT" "commit" ;;
  resource) chain_expect "$VERSION" "$RE_RESOURCE_VERSION" "resource version" ;;
  *) chain_fail "invalid version kind '$VERSION_KIND'" ;;
esac
chain_expect "$CHANGED" '^(true|false)$' "changed flag"
if [[ -n $LINK ]]; then
  chain_expect "$LINK" "^https://github\.com/$CHAIN_OWNER/$REPO/[A-Za-z0-9._/?=#-]+$" "link"
fi

chain_output version "$VERSION"
chain_output changed "$CHANGED"
{
  echo "| Step | Repository | Version | Changed | Link |"
  echo "|---|---|---|---|---|"
  echo "| $STEP | $CHAIN_OWNER/$REPO | \`$VERSION\` | $CHANGED | ${LINK:-} |"
} >>"$GITHUB_STEP_SUMMARY"
echo "$STEP ($CHAIN_OWNER/$REPO): version $VERSION, changed $CHANGED ${LINK:-}"
