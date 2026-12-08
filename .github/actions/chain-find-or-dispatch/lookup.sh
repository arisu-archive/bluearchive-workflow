#!/usr/bin/env bash
# Look up the newest PR (any state) whose head is exactly <branch> in
# arisu-archive/<repo> itself (no fork) and whose base is <base> (design D1).
#   merged -> state=merged with its merge commit
#   open   -> state=open with its number
#   none, or the newest one closed without merge -> state=none
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../chain-token/lib.sh"

: "${STEP:?}" "${REPO:?}" "${BRANCH:?}" "${BASE:?}"

chain_expect "$REPO" "$RE_REPO" "repository name"
chain_expect_branch "$BRANCH" "PR branch"
chain_expect_branch "$BASE" "PR base"

chain_pr_list --repo "$CHAIN_OWNER/$REPO" --head "$BRANCH" --base "$BASE" --state all --limit 100 \
  --json number,state,headRefName,baseRefName,isCrossRepository,mergeCommit
newest=$(jq -c --arg head "$BRANCH" --arg base "$BASE" '
  [.[] | select(.headRefName == $head and .baseRefName == $base and (.isCrossRepository | not))]
  | max_by(.number) // empty' <<<"$CHAIN_BODY")

state=none number='' sha='' url=''
if [[ -n $newest ]]; then
  number=$(jq -r '.number' <<<"$newest")
  chain_expect "$number" "$RE_PR_NUMBER" "PR number"
  url="https://github.com/$CHAIN_OWNER/$REPO/pull/$number"
  case $(jq -r '.state' <<<"$newest") in
    MERGED)
      state=merged
      sha=$(jq -r '.mergeCommit.oid // ""' <<<"$newest")
      chain_expect "$sha" "$RE_COMMIT" "merge commit of PR #$number"
      echo "PR #$number ($BRANCH -> $BASE) is merged as $sha: $url"
      ;;
    OPEN)
      state=open
      echo "PR #$number ($BRANCH -> $BASE) is open: $url"
      ;;
    CLOSED)
      echo "The newest PR #$number ($BRANCH -> $BASE) was closed without merging: $url"
      number='' url=''
      ;;
    *)
      chain_fail "unexpected state of PR #$number" "$url"
      ;;
  esac
else
  echo "No PR $BRANCH -> $BASE in $CHAIN_OWNER/$REPO"
fi

chain_output state "$state"
chain_output pr "$(jq -cn --arg state "$state" --arg number "$number" --arg sha "$sha" --arg url "$url" \
  '{state: $state, number: $number, sha: $sha, url: $url}')"
