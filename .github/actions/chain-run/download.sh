#!/usr/bin/env bash
# Download one named artifact of a completed run into a fresh directory.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../chain-token/lib.sh"

: "${STEP:?}" "${REPO:?}" "${RUN_ID:?}" "${ARTIFACT:?}" "${RUNNER_TEMP:?}"

chain_expect "$REPO" "$RE_REPO" "repository name"
chain_expect "$RUN_ID" '^[1-9][0-9]*$' "run id"
chain_expect "$ARTIFACT" '^[A-Za-z0-9][A-Za-z0-9._-]*$' "artifact name"

run_url="https://github.com/$CHAIN_OWNER/$REPO/actions/runs/$RUN_ID"
dir="$RUNNER_TEMP/chain-artifact-$RUN_ID"
rm -rf "$dir"
mkdir -p "$dir"

err=$(mktemp)
if ! gh run download "$RUN_ID" --repo "$CHAIN_OWNER/$REPO" --name "$ARTIFACT" --dir "$dir" 2>"$err"; then
  chain_fail "could not download artifact $ARTIFACT: $(cat "$err")" "$run_url"
fi
rm -f "$err"
chain_output artifact-dir "$dir"
