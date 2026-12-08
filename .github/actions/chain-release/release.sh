#!/usr/bin/env bash
# release (design D5): poll up to 50 minutes for the release that contains <sha>.
#   (1) a non-draft release among the newest 10 whose tag contains <sha>
#       (compare/<sha>...<tag> is ahead or identical) -> tag; when several do,
#       the oldest of them (the release that shipped <sha>)
#   (2) MODE=find only: else open PRs into master from this repository whose head
#       starts with release-please--branches--master and contains <sha>:
#       exactly one -> pr (the caller gates and merges it, then runs MODE=tag);
#       more than one -> fail "ambiguous release PR"
#   (3) else when the release workflow has a completed run for master's HEAD,
#       read before (1) and (2) so that what the run created is visible -> fail
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../chain-token/lib.sh"

: "${STEP:?}" "${REPO:?}" "${SHA:?}" "${RELEASE_WORKFLOW:?}" "${MODE:?}"

chain_expect "$REPO" "$RE_REPO" "repository name"
chain_expect "$SHA" "$RE_COMMIT" "merge commit"
chain_expect "$RELEASE_WORKFLOW" "$RE_WORKFLOW" "release workflow file"
chain_expect "$MODE" '^(find|tag)$' "release mode"

RELEASE_PR_PREFIX=release-please--branches--master
releases_url="https://github.com/$CHAIN_OWNER/$REPO/releases"

chain_deadline_start
while :; do
  chain_get "repos/$CHAIN_OWNER/$REPO/commits/master" --jq '.sha'
  head=$CHAIN_BODY
  chain_expect "$head" "$RE_COMMIT" "master commit"
  chain_get "repos/$CHAIN_OWNER/$REPO/actions/workflows/$RELEASE_WORKFLOW/runs?head_sha=$head&per_page=100" \
    --jq '[.workflow_runs[] | select(.status == "completed")] | first // empty | "\(.conclusion) \(.html_url)"'
  release_run=$CHAIN_BODY

  # (1) Newest 10 releases, checked oldest first.
  chain_get "repos/$CHAIN_OWNER/$REPO/releases?per_page=10" --jq '[.[] | select(.draft | not) | .tag_name] | reverse | .[]'
  tags=$CHAIN_BODY
  while IFS= read -r tag; do
    [[ -n $tag ]] || continue
    if [[ ! $tag =~ $RE_TAG ]]; then
      echo "Ignoring release tag $tag (not vX.Y.Z)"
      continue
    fi
    if chain_contains "$SHA" "$tag"; then
      echo "Release $tag contains $SHA"
      chain_output tag "$tag"
      chain_output url "$releases_url/tag/$tag"
      exit 0
    fi
  done <<<"$tags"

  # (2) The release PR that contains the merge commit.
  if [[ $MODE == find ]]; then
    chain_pr_list --repo "$CHAIN_OWNER/$REPO" --state open --base master --limit 100 \
      --json number,headRefName,headRefOid,isCrossRepository
    candidates=$(jq -r --arg prefix "$RELEASE_PR_PREFIX" '
      .[] | select((.headRefName | startswith($prefix)) and (.isCrossRepository | not))
      | "\(.number) \(.headRefOid)"' <<<"$CHAIN_BODY")
    matches='' count=0
    while read -r number oid; do
      [[ -n $number ]] || continue
      chain_expect "$number" "$RE_PR_NUMBER" "release PR number"
      chain_expect "$oid" "$RE_COMMIT" "head commit of release PR #$number"
      if chain_contains "$SHA" "$oid"; then
        matches="$matches #$number"
        count=$((count + 1))
        release_pr=$number
      fi
    done <<<"$candidates"
    if ((count > 1)); then
      chain_fail "ambiguous release PR:$matches all contain $SHA" "https://github.com/$CHAIN_OWNER/$REPO/pulls"
    fi
    if ((count == 1)); then
      echo "Release PR #$release_pr contains $SHA"
      chain_output pr "$release_pr"
      exit 0
    fi
  fi

  # (3) release-please finished on master's HEAD and nothing contains the commit.
  if [[ -n $release_run ]]; then
    read -r conclusion run_url <<<"$release_run"
    if [[ $MODE == find ]]; then
      chain_fail "release-please produced no release PR for $SHA ($RELEASE_WORKFLOW on master $head concluded $conclusion)" "$run_url"
    fi
    chain_fail "release-please produced no release containing $SHA ($RELEASE_WORKFLOW on master $head concluded $conclusion)" "$run_url"
  fi

  echo "No release or release PR contains $SHA yet; $RELEASE_WORKFLOW has not completed on master $head"
  chain_wait "waiting for a release containing $SHA" "$releases_url"
done
