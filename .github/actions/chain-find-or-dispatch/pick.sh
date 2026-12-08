#!/usr/bin/env bash
# Take the last PR lookup that ran and decide what find-or-dispatch does next:
#   merged -> result=merged with its merge commit
#   open   -> gate-and-merge it (result=merged once merged)
#   none   -> no dispatch configured: fail with the missing reason;
#             otherwise the dispatched run succeeded without a PR: result=no-pr
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../chain-token/lib.sh"

: "${STEP:?}" "${REPO:?}" "${BRANCH:?}" "${LOOKUP:?}"
: "${WORKFLOW:=}" "${MISSING_REASON:=no PR found}" "${MISSING_URL:=}" "${RUN_URL:=}"

state=$(jq -r '.state' <<<"$LOOKUP")
number=$(jq -r '.number' <<<"$LOOKUP")
sha=$(jq -r '.sha' <<<"$LOOKUP")
url=$(jq -r '.url' <<<"$LOOKUP")

case $state in
  merged)
    chain_expect "$sha" "$RE_COMMIT" "merge commit"
    chain_output result merged
    chain_output sha "$sha"
    chain_output url "$url"
    ;;
  open)
    chain_expect "$number" "$RE_PR_NUMBER" "PR number"
    chain_output result merged
    chain_output number "$number"
    ;;
  none)
    if [[ -z $WORKFLOW ]]; then
      chain_fail "$MISSING_REASON ($BRANCH)" "$MISSING_URL"
    fi
    echo "::notice::$WORKFLOW succeeded in $CHAIN_OWNER/$REPO without a PR on $BRANCH; the postcondition decides"
    chain_output result no-pr
    chain_output url "$RUN_URL"
    ;;
  *)
    chain_fail "unexpected PR lookup state '$state'"
    ;;
esac
chain_output state "$state"
