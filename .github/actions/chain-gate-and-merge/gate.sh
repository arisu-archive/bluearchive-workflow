#!/usr/bin/env bash
# gate-and-merge (design D3/D4): poll the PR's current head commit until its
# checks allow a merge, then squash-merge pinned to that commit.
#   fail  - any check-run concluded failure, cancelled, timed_out, action_required,
#           startup_failure or stale; any commit status failure/error; a required
#           check skipped or neutral; mergeable == false (merge conflict); PR closed
#   wait  - a required check not reported yet; a check-run not completed;
#           mergeable == null; commit statuses pending (total_count > 0)
#   merge - every required check success, every other check-run success, neutral
#           or skipped, statuses success or none, mergeable == true
# The PR is left as it is on failure. Only a PR whose head is the expected branch
# (or, for release PRs, starts with the expected prefix and contains the merge
# commit waited for) in arisu-archive/<repo> and whose base is the expected base
# is merged.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../chain-token/lib.sh"

: "${STEP:?}" "${REPO:?}" "${PR:?}" "${BASE:?}" "${REQUIRED_CHECKS:?}"
: "${TITLE:=}" "${HEAD_REF:=}" "${HEAD_PREFIX:=}" "${CONTAINS_SHA:=}"

chain_expect "$REPO" "$RE_REPO" "repository name"
chain_expect "$PR" "$RE_PR_NUMBER" "PR number"
chain_expect_branch "$BASE" "PR base"
chain_expect_json "$REQUIRED_CHECKS" 'type == "array" and all(.[]; type == "string" and length > 0)' \
  "required checks"
if [[ -n $HEAD_REF && -z $HEAD_PREFIX ]]; then
  chain_expect_branch "$HEAD_REF" "PR head"
elif [[ -z $HEAD_REF && -n $HEAD_PREFIX ]]; then
  chain_expect_branch "$HEAD_PREFIX" "PR head prefix"
else
  chain_fail "gate-and-merge needs exactly one of head and head-prefix"
fi
[[ -z $CONTAINS_SHA ]] || chain_expect "$CONTAINS_SHA" "$RE_COMMIT" "commit the PR must contain"

pr_url="https://github.com/$CHAIN_OWNER/$REPO/pull/$PR"
FAILING_CONCLUSIONS='["failure","cancelled","timed_out","action_required","startup_failure","stale"]'

merged_result() { # <merge commit>
  chain_expect "$1" "$RE_COMMIT" "merge commit of PR #$PR"
  echo "PR #$PR is merged as $1"
  chain_output sha "$1"
  chain_output url "$pr_url"
  exit 0
}

# Read the PR and refuse any PR this step does not own.
read_pr() {
  chain_get "repos/$CHAIN_OWNER/$REPO/pulls/$PR"
  local pr=$CHAIN_BODY head_repo
  pr_state=$(jq -r '.state' <<<"$pr")
  pr_merged=$(jq -r '.merged' <<<"$pr")
  pr_merge_sha=$(jq -r '.merge_commit_sha // ""' <<<"$pr")
  pr_mergeable=$(jq -r '.mergeable | tostring' <<<"$pr")
  pr_title=$(jq -r '.title' <<<"$pr")
  pr_head_ref=$(jq -r '.head.ref' <<<"$pr")
  pr_head_sha=$(jq -r '.head.sha' <<<"$pr")
  head_repo=$(jq -r '.head.repo.full_name // ""' <<<"$pr")
  pr_base=$(jq -r '.base.ref' <<<"$pr")

  if [[ $head_repo != "$CHAIN_OWNER/$REPO" ]]; then
    chain_fail "PR #$PR comes from '$head_repo', not $CHAIN_OWNER/$REPO" "$pr_url"
  fi
  if [[ $pr_base != "$BASE" ]]; then
    chain_fail "PR #$PR targets '$pr_base', not $BASE" "$pr_url"
  fi
  if [[ -n $HEAD_REF && $pr_head_ref != "$HEAD_REF" ]]; then
    chain_fail "PR #$PR head is '$pr_head_ref', not $HEAD_REF" "$pr_url"
  fi
  if [[ -n $HEAD_PREFIX && $pr_head_ref != "$HEAD_PREFIX"* ]]; then
    chain_fail "PR #$PR head '$pr_head_ref' does not start with $HEAD_PREFIX" "$pr_url"
  fi
  chain_expect "$pr_head_sha" "$RE_COMMIT" "head commit of PR #$PR"
}

# Decide fail / wait / merge for the head commit (latest check-run attempts, all pages).
gate_verdict() {
  local runs statuses decision
  chain_get --paginate "repos/$CHAIN_OWNER/$REPO/commits/$pr_head_sha/check-runs?filter=latest&per_page=100" \
    --jq '.check_runs[] | {name, status, conclusion}'
  runs=$(jq -sc '.' <<<"$CHAIN_BODY")
  chain_get "repos/$CHAIN_OWNER/$REPO/commits/$pr_head_sha/status?per_page=100" \
    --jq '{state, total_count, failing: [.statuses[] | select(.state == "failure" or .state == "error") | .context]}'
  statuses=$CHAIN_BODY
  decision=$(jq -cn --argjson runs "$runs" --argjson status "$statuses" \
    --argjson required "$REQUIRED_CHECKS" --argjson failing "$FAILING_CONCLUSIONS" \
    --arg mergeable "$pr_mergeable" '
    def member($list; $x): $list | index([$x]) != null;
    def show: map("\(.name) (\(.status)/\(.conclusion // "none"))") | join(", ");
    ($runs | map(select(member($failing; .conclusion)))) as $bad
    | ($runs | map(select(member($required; .name)))) as $req
    | ($req | map(select(.status == "completed" and (.conclusion == "skipped" or .conclusion == "neutral")))) as $req_not_run
    | [$required[] | select(member($runs | map(.name); .) | not)] as $missing
    | ($runs | map(select(.status != "completed"))) as $running
    | ($runs | map(select(member($required; .name) | not)
        | select(member(["success", "neutral", "skipped"]; .conclusion) | not))) as $other_unsettled
    | if ($bad | length) > 0 then {verdict: "fail", reason: "checks failed: \($bad | show)"}
      elif $status.state == "failure" or $status.state == "error" then
        {verdict: "fail", reason: "commit status \($status.state): \($status.failing | join(", "))"}
      elif ($req_not_run | length) > 0 then {verdict: "fail", reason: "required checks did not run: \($req_not_run | show)"}
      elif $mergeable == "false" then {verdict: "fail", reason: "merge conflict"}
      elif ($missing | length) > 0 then {verdict: "wait", reason: "required checks not reported yet: \($missing | join(", "))"}
      elif ($running | length) > 0 then {verdict: "wait", reason: "checks still running: \($running | show)"}
      elif $mergeable != "true" then {verdict: "wait", reason: "GitHub is still computing mergeability"}
      elif $status.total_count > 0 and $status.state != "success" then
        {verdict: "wait", reason: "commit statuses are \($status.state)"}
      elif ($req | all(.conclusion == "success")) and ($other_unsettled | length) == 0 then
        {verdict: "merge", reason: "required checks passed: \($required | join(", "))"}
      else {verdict: "wait", reason: "checks not settled: \(($req + $other_unsettled) | show)"}
      end')
  verdict=$(jq -r '.verdict' <<<"$decision")
  reason=$(jq -r '.reason' <<<"$decision")
}

chain_deadline_start
while :; do
  read_pr
  if [[ $pr_merged == true ]]; then
    merged_result "$pr_merge_sha"
  fi
  if [[ $pr_state != open ]]; then
    chain_fail "PR #$PR was closed without merging" "$pr_url"
  fi
  if [[ -n $CONTAINS_SHA ]] && ! chain_contains "$CONTAINS_SHA" "$pr_head_sha"; then
    chain_fail "release PR #$PR head $pr_head_sha does not contain $CONTAINS_SHA" "$pr_url"
  fi

  gate_verdict
  case $verdict in
    fail)
      chain_fail "PR #$PR cannot be merged: $reason (head $pr_head_sha)" "$pr_url"
      ;;
    wait)
      echo "PR #$PR head $pr_head_sha: $reason"
      chain_wait "waiting for PR #$PR checks ($reason)" "$pr_url"
      continue
      ;;
  esac

  gated_sha=$pr_head_sha
  subject="${TITLE:-$pr_title} (#$PR)"
  echo "PR #$PR head $gated_sha: $reason; squash-merging as '$subject'"
  err=$(mktemp)
  merge_status=0
  gh pr merge "$PR" --repo "$CHAIN_OWNER/$REPO" --squash --match-head-commit "$gated_sha" \
    --subject "$subject" 2>"$err" || merge_status=$?
  merge_error=$(cat "$err")
  rm -f "$err"

  # Re-read: merged (by this call or someone else) -> its merge commit;
  # head moved -> gate the new head; anything else fails with the PR left open.
  for _ in 1 2 3 4 5 6; do
    read_pr
    if [[ $pr_merged == true ]]; then
      merged_result "$pr_merge_sha"
    fi
    ((merge_status == 0)) || break
    sleep 5
  done
  if [[ $pr_head_sha != "$gated_sha" ]]; then
    echo "PR #$PR head moved from $gated_sha to $pr_head_sha; gating the new head"
    continue
  fi
  if ((merge_status != 0)); then
    chain_fail "merging PR #$PR failed: $merge_error" "$pr_url"
  fi
  chain_fail "gh pr merge reported success but PR #$PR is not merged" "$pr_url"
done
