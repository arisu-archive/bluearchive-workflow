#!/usr/bin/env bash
# run: dispatch a workflow of arisu-archive/<repo> on master and wait up to 50
# minutes for that run to complete (design D2: the dispatch returns the run id).
#   success   -> conclusion=success
#   cancelled -> ON_CANCELLED=report: conclusion=cancelled (the caller decides on
#                one re-dispatch, design D16); ON_CANCELLED=fail: the step fails
#   other     -> the step fails naming the run URL
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../chain-token/lib.sh"

: "${STEP:?}" "${REPO:?}" "${WORKFLOW:?}" "${INPUTS:?}" "${ON_CANCELLED:?}"

chain_expect "$REPO" "$RE_REPO" "repository name"
chain_expect "$WORKFLOW" "$RE_WORKFLOW" "workflow file"
chain_expect "$ON_CANCELLED" '^(report|fail)$' "on-cancelled mode"
chain_expect_json "$INPUTS" 'type == "object" and all(.[]; type == "string")' "dispatch inputs"

workflow_url="https://github.com/$CHAIN_OWNER/$REPO/actions/workflows/$WORKFLOW"
body=$(jq -cn --argjson inputs "$INPUTS" '{ref: "master", inputs: $inputs, return_run_details: true}')

# A POST is never retried here: a repeated dispatch would start a second run.
err=$(mktemp)
if ! response=$(gh api -X POST "repos/$CHAIN_OWNER/$REPO/actions/workflows/$WORKFLOW/dispatches" \
  --input - <<<"$body" 2>"$err"); then
  chain_fail "could not dispatch $WORKFLOW: $(cat "$err")" "$workflow_url"
fi
rm -f "$err"

run_id=$(jq -r '.workflow_run_id // empty' <<<"$response")
chain_expect "$run_id" '^[1-9][0-9]*$' "workflow_run_id in the dispatch response"
run_url="https://github.com/$CHAIN_OWNER/$REPO/actions/runs/$run_id"
echo "Dispatched $WORKFLOW on master with inputs $INPUTS: $run_url"
chain_output run-id "$run_id"
chain_output url "$run_url"

chain_deadline_start
while :; do
  chain_get "repos/$CHAIN_OWNER/$REPO/actions/runs/$run_id" --jq '"\(.status) \(.conclusion // "none")"'
  read -r status conclusion <<<"$CHAIN_BODY"
  [[ $status == completed ]] && break
  echo "Run $run_id is $status"
  chain_wait "waiting for the $WORKFLOW run" "$run_url"
done

case $conclusion in
  success)
    echo "Run $run_id succeeded"
    ;;
  cancelled)
    if [[ $ON_CANCELLED == fail ]]; then
      chain_fail "the $WORKFLOW run was cancelled again after one re-dispatch" "$run_url"
    fi
    echo "::warning::$WORKFLOW run $run_id was cancelled; looking again before one re-dispatch"
    ;;
  *)
    chain_fail "the $WORKFLOW run concluded $conclusion" "$run_url"
    ;;
esac
chain_output conclusion "$conclusion"
