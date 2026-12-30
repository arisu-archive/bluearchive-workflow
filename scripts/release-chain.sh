#!/usr/bin/env bash
set -euo pipefail
shopt -s inherit_errexit 2>/dev/null || true

export GOPRIVATE=github.com/arisu-archive
ORG=arisu-archive
: "${CHAIN_ROOT:=$PWD/repos}" "${GAME_DIR:=$PWD}" "${STATE_DIR:=${RUNNER_TEMP:-/tmp}/release-chain-state}"
: "${PUBLISH:=true}" "${RESUME:=false}" "${POLL_INTERVAL:=3}"
GAME_DIR="$(cd "$GAME_DIR" 2>/dev/null && pwd || printf '%s' "$GAME_DIR")"
mkdir -p "$STATE_DIR"
ERR_FILE="$STATE_DIR/err.$$"

die() { echo "::error::$*" >&2; exit 1; }
dep() { printf '%s@%s' "$(go -C "$CHAIN_ROOT/$1" list -m)" "$(<"$STATE_DIR/tag-$1")"; }
replaces() {
  local d
  for d in "$@"; do go mod edit -replace "$(go -C "$CHAIN_ROOT/$d" list -m)=$(cd "$CHAIN_ROOT/$d" && pwd)"; done
  go mod tidy
}

build_stage() {
  local stage="$1" cs="$STATE_DIR/cs/DiffableCs/BlueArchive"
  cd "$CHAIN_ROOT/${stage/unicorn/encoder}"
  case "$stage" in
    unicorn) task unicorn:build ;;
    flatbuffers)
      [ -d "$cs" ] || unzip -oq "$GAME_DIR/decompiled.zip" "DiffableCs/BlueArchive/**" -d "$STATE_DIR/cs"
      rm -rf ./.schema go/ python/
      go run github.com/arisu-archive/arona-unflatd@latest d -i "$cs" -o ./.schema/flatdata -n FlatData
      go run github.com/arisu-archive/arona-unflatd@latest d -i "$cs" -o ./.schema/excel -n "MX.Data.Excel"
      ./.scripts/compile.sh
      ./.scripts/process_flatbuffers.sh
      printf '%s' "$VER" > version.txt
      go build ./...
      go vet ./...
      python3 -m compileall -q ./python
      uv run python -B -m unittest discover -s tests/python ;;
    protos)
      [ -d "$cs" ] || unzip -oq "$GAME_DIR/decompiled.zip" "DiffableCs/BlueArchive/**" -d "$STATE_DIR/cs"
      go run github.com/arisu-archive/bluearchive-togo/cmd/ba-togo@latest convert -i "$cs" -o protos -n "MX.NetworkProtocol" -m "$(go list -m)" --map "FlatData=$(go -C "$CHAIN_ROOT/flatbuffers" list -m)/go/flatdata" --omit-empty --omit-zero
      printf '%s' "$VER" > version.txt
      replaces flatbuffers
      go run github.com/dmarkham/enumer@latest -type=Protocol -trimprefix=Protocol_ ./protos/Protocol.go
      go run github.com/dmarkham/enumer@latest -type=WebAPIErrorCode -trimprefix=WebAPIErrorCode_ ./protos/WebAPIErrorCode.go
      go mod tidy
      GOLANGCI_LINT_CACHE="$STATE_DIR/lint-protos" golangci-lint run --disable gomoddirectives --fix ./...
      go build ./...
      go vet ./... ;;
    dao)
      DECOMPILED_ZIP="$GAME_DIR/decompiled.zip" SKIP_LINT=1 ./scripts/generate.sh "$PACKAGE" "$VER"
      replaces flatbuffers
      GOLANGCI_LINT_CACHE="$STATE_DIR/lint-dao" golangci-lint run --disable gomoddirectives --fix ./...
      go build ./...
      go vet ./...
      go test -race ./... ;;
    encoder)
      mkdir -p "libraries/$PACKAGE"
      printf '%s\n' "$VER" > "libraries/$PACKAGE/version.txt"
      printf '%s\n' "$(tr -d '[:space:]' < "$GAME_DIR/offset.txt")" > "libraries/$PACKAGE/offset.txt"
      ln -sf "$GAME_DIR/libil2cpp.so" "libraries/$PACKAGE/libil2cpp.so"
      replaces flatbuffers protos
      (cd tools && replaces flatbuffers protos)
      task CMAKE=: "generate:${CLIENT}" test:tools
      GOTOOLCHAIN=local GOWORK=off GOFLAGS=-mod=readonly go test "./pkg/encoder/${CLIENT}" -count=1 ;;
    client)
      replaces flatbuffers protos encoder
      GOFLAGS=-mod=readonly go build ./...
      GOFLAGS=-mod=readonly go test -count=1 ./... ;;
    assets-dumper)
      replaces flatbuffers dao
      task build test ;;
    *) exit 1 ;;
  esac
}
api_or_404() {
  local rc=0
  API_OUT="$(gh api "$@" 2>"$ERR_FILE")" || rc=$?
  (( rc == 0 )) && return 0
  grep -q 'HTTP 404' "$ERR_FILE" && return 2
  cat "$ERR_FILE" >&2
  exit "$rc"
}
included() {
  local st
  st="$(gh api "repos/$1/compare/$2...$3" --jq .status)" || exit $?
  [[ "$st" == identical || "$st" == behind ]]
}
find_open_pr() { gh api --paginate "repos/$1/pulls?state=open&base=$3&head=$ORG:$2&per_page=100" | jq -rs 'add | .[0] // empty | "\(.number) \(.head.sha)"'; }
merge_open_pr() {
  local pr num sha
  pr="$(find_open_pr "$1" "$2" "$3")" || exit $?
  [ -n "$pr" ] || return 1
  read -r num sha <<< "$pr"
  gh api -X PUT "repos/$1/pulls/$num/merge" -f "sha=$sha" -f merge_method=squash >/dev/null || exit $?
}
fresh_wt() {
  git -C "$1" fetch origin master
  rm -rf "$2"
  git -C "$1" worktree prune
  git -C "$1" worktree add --detach "$2" FETCH_HEAD
}
merge_pr_405() {
  local i rc
  for (( i = 0; i <= 10; i++ )); do
    rc=0
    MERGE_SHA="$(gh api -X PUT "repos/$1/pulls/$2/merge" -f "sha=$3" -f merge_method=squash --jq .sha 2>"$ERR_FILE")" || rc=$?
    (( rc == 0 )) && return 0
    (( i < 10 )) && grep -q 'HTTP 405' "$ERR_FILE" && { sleep "$POLL_INTERVAL"; continue; }
    cat "$ERR_FILE" >&2
    exit "$rc"
  done
}
open_and_merge_pr() {
  local repo="$1" wt="$2" branch="$3" title="$4" body="$5" labels="$6" head_sha
  local -a gcfg=()
  git -C "$wt" -c user.name="github-actions[bot]" -c user.email="41898282+github-actions[bot]@users.noreply.github.com" commit -m "$title" >&2
  head_sha="$(git -C "$wt" rev-parse HEAD)"
  [ -z "${GH_TOKEN:-}" ] || gcfg=(-c "http.https://github.com/.extraheader=AUTHORIZATION: basic $(printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\r\n')")
  git -C "$wt" ${gcfg[@]+"${gcfg[@]}"} push --force origin "HEAD:refs/heads/$branch" >&2
  PR_NUM="$(find_open_pr "$repo" "$branch" master | awk '{print $1}')"
  [ -n "$PR_NUM" ] || PR_NUM="$(gh api -X POST "repos/$repo/pulls" -f "title=$title" -f "body=$body" -f "head=$branch" -f base=master --jq .number)"
  [ -z "$labels" ] || jq -Rn --arg s "$labels" '{labels: ($s | split(","))}' | gh api -X POST "repos/$repo/issues/$PR_NUM/labels" --input - >/dev/null
  merge_pr_405 "$repo" "$PR_NUM" "$head_sha"
}
wait_release_tag() {
  local repo="$1" sha="$2" tag candidates num head rc
  while true; do
    if api_or_404 "repos/$repo/releases/latest"; then
      tag="$(jq -r '.tag_name // empty' <<< "$API_OUT")"
      if [ -n "$tag" ] && included "$repo" "$tag" "$sha"; then res="$tag"; return 0; fi
    fi
    candidates="$(gh api --paginate "repos/$repo/pulls?state=open&base=master&per_page=100" | jq -rs 'add | .[] | select((.head.ref | startswith("release-please--")) and ([.labels[]?.name] | index("autorelease: pending")) != null and ([.labels[]?.name] | index("autorelease: tagged")) == null) | "\(.number) \(.head.sha)"')"
    while read -r num head; do
      [ -n "$num" ] || continue
      included "$repo" "$head" "$sha" || continue
      rc=0
      gh api -X PUT "repos/$repo/pulls/$num/merge" -f "sha=$head" -f merge_method=squash >/dev/null 2>"$ERR_FILE" || rc=$?
      (( rc == 0 )) || grep -qE 'HTTP (405|409|422)' "$ERR_FILE" || { cat "$ERR_FILE" >&2; exit "$rc"; }
      break
    done <<< "$candidates"
    sleep "$POLL_INTERVAL"
  done
}
publish_repo() {
  local stage="$1" repo="$2" branch="$3" title="$4" body="$5" labels="$6"
  shift 6
  local src="$CHAIN_ROOT/$stage" wt="$STATE_DIR/wt-$stage" patch="$STATE_DIR/$stage.patch" out="$STATE_DIR/tag-$stage"
  local head_sha merged_sha d res="" note="nothing to release"
  local -a dirs=("$wt")
  [ "$stage" = encoder ] && dirs+=("$wt/tools")
  [ "$stage" = assets-dumper ] && out="$STATE_DIR/sha-$stage"
  git -C "$src" add -A
  git -C "$src" diff --cached --binary HEAD -- . ':!*go.mod' ':!*go.sum' ':!uv.lock' ':!unicorn' > "$patch"
  fresh_wt "$src" "$wt"
  if [ -s "$patch" ]; then git -C "$wt" apply --index "$patch"; fi
  for d in "${dirs[@]}"; do
    (( $# == 0 )) || [[ "$*" == *dry-run* ]] || go -C "$d" get "$@"
    go -C "$d" mod tidy
  done
  git -C "$wt" add -A
  head_sha="$(git -C "$wt" rev-parse HEAD)"
  MERGE_SHA=""
  if ! git -C "$wt" diff --cached --quiet; then
    if [ "$PUBLISH" = true ]; then open_and_merge_pr "$repo" "$wt" "$branch" "$title" "$body" "$labels"; note="PR #$PR_NUM"; else note="dry-run"; fi
  fi
  if [ "$stage" = assets-dumper ]; then
    res="${MERGE_SHA:-$head_sha}"
  elif [ -n "$MERGE_SHA" ]; then
    wait_release_tag "$repo" "$MERGE_SHA"
  else
    if api_or_404 "repos/$repo/releases/latest"; then res="$(jq -r '.tag_name // empty' <<< "$API_OUT")"; fi
    if [ "$PUBLISH" = true ]; then
      merged_sha="$(gh api --paginate "repos/$repo/pulls?state=closed&base=master&head=$ORG:$branch&per_page=100" | jq -rs 'add | map(select(.merged_at != null)) | sort_by(.merged_at, .number) | last // empty | .merge_commit_sha')"
      if [ -n "$merged_sha" ] && ! { [ -n "$res" ] && included "$repo" "$res" "$merged_sha"; }; then
        wait_release_tag "$repo" "$merged_sha"
        note="resumed release"
      else
        [ -n "$res" ]
      fi
    else
      res="${res:-dry-run}"
    fi
  fi
  printf '%s\n' "$res" > "$out"
  echo "${repo#*/} $res ($note)"
}
publish_stage() {
  local pfx=chore lbls=needs-review fb pr enc dao
  [ "$CLIENT" = plana ] && pfx=feat && lbls=needs-review,auto-release
  case "$1" in
    flatbuffers)   publish_repo "$1" "$ORG/$CLIENT-flatbuffers" "$pfx/generate-schema-$VER" "feat(apk): generate schema for $VER" "* Version: $VER" "$([ "$CLIENT" = arona ] && echo needs-review || true)" ;;
    protos)        publish_repo "$1" "$ORG/$CLIENT-protos" "$pfx/generate-protos-$VER" "feat(protos): generate protos for $VER" "* Version: $VER" "$lbls" "$(dep flatbuffers)" ;;
    dao)           publish_repo "$1" "$ORG/$CLIENT-dao" "$pfx/generate-dao-$VER" "feat(dao): generate battle and stage DAO models for $VER" "* Version: $VER" "$lbls" "$(dep flatbuffers)" ;;
    encoder)       publish_repo "$1" "$ORG/protocol-encoder-go" "feat/update-$CLIENT-table-$VER" "feat($CLIENT): update encoder table to $VER" "Generated from $PACKAGE version $VER." "needs-review" "$(dep protos)" ;;
    client)
      fb="$(<"$STATE_DIR/tag-flatbuffers")" pr="$(<"$STATE_DIR/tag-protos")" enc="$(<"$STATE_DIR/tag-encoder")"
      publish_repo "$1" "$ORG/go-$CLIENT" "chore/bump-deps-$fb-$pr-$enc" "fix(deps): bump $CLIENT-flatbuffers to $fb, $CLIENT-protos to $pr, and protocol-encoder-go to $enc" "" "" "$(dep flatbuffers)" "$(dep protos)" "$(dep encoder)" ;;
    assets-dumper)
      fb="$(<"$STATE_DIR/tag-flatbuffers")" dao="$(<"$STATE_DIR/tag-dao")"
      publish_repo "$1" "$ORG/assets-dumper" "chore/bump-flatbuffers" "chore(dep): bump flatbuffers and dao dependencies to latest" "Bump $CLIENT-flatbuffers to $fb and $CLIENT-dao to $dao." "" "$(dep flatbuffers)" "$(dep dao)" ;;
    *) exit 1 ;;
  esac
}

run_data() {
  local repo="$ORG/bluearchive-data" wt="$STATE_DIR/wt-data" res_dir="$STATE_DIR/data-res.$$"
  local go_tag ad_sha wf_files wf_file run_id run_url st conc res_ver t rel_tree reg_sha reg_tree
  go_tag="$(<"$STATE_DIR/tag-client")"
  ad_sha="$(<"$STATE_DIR/sha-assets-dumper")"
  fresh_wt "$CHAIN_ROOT/data" "$wt"
  if [ "$PUBLISH" = true ] && { [ ! -f "$wt/key-tools/$CLIENT.txt" ] || [ "$(<"$wt/key-tools/$CLIENT.txt")" != "$go_tag" ]; }; then
    mkdir -p "$wt/key-tools"
    printf '%s\n' "$go_tag" > "$wt/key-tools/$CLIENT.txt"
    git -C "$wt" add -- "key-tools/$CLIENT.txt"
    open_and_merge_pr "$repo" "$wt" "chore/bump-${CLIENT}-key-tool-${go_tag}" "chore(deps): bump ${CLIENT} key tool to ${go_tag}" "" ""
  fi
  if [ "$RESUME" = true ] && [ -f "$wt/$REGION.txt" ] && [[ "$(<"$wt/$REGION.txt")" == "${VER}-"* ]]; then return 0; fi
  wf_files="$(grep -lE "^ +server: ${REGION}$" "$wt/.github/workflows/"*.yml)"
  [ "$(wc -l <<< "$wf_files")" -eq 1 ]
  wf_file="$(basename "$wf_files")"
  [ "$PUBLISH" = true ] || return 0
  run_id="$(gh api -X POST "repos/$repo/actions/workflows/$wf_file/dispatches" -f ref=master -F return_run_details=true -f "inputs[expected_client_version]=$VER" -f "inputs[assets_dumper_version]=$ad_sha" --jq .workflow_run_id)"
  run_url="https://github.com/$repo/actions/runs/$run_id"
  echo "bluearchive-data $run_url"
  while true; do
    if api_or_404 "repos/$repo/actions/runs/$run_id"; then
      read -r st conc <<< "$(jq -r '[.status, .conclusion] | join(" ")' <<< "$API_OUT")"
      if [ "$st" = completed ]; then [ "$conc" = success ] || die "Data run $run_url concluded $conc"; break; fi
    fi
    sleep "$POLL_INTERVAL"
  done
  rm -rf "$res_dir"
  gh run download "$run_id" --repo "$repo" -n release-chain-result -D "$res_dir"
  res_ver="$(<"$res_dir/version.txt")"
  [[ "$res_ver" == "${VER}-"* ]] || die "Unexpected resource version '$res_ver' for $VER"
  if ! merge_open_pr "$repo" "chore/bump-${REGION}-assets-${res_ver}" "$REGION"; then
    t="$(gh api "repos/$repo/releases/tags/${REGION}-${res_ver}" --jq .target_commitish)"
    [[ "$t" =~ ^[0-9a-f]{40}$ ]] || t="$(gh api "repos/$repo/commits/$t" --jq .sha)"
    rel_tree="$(gh api "repos/$repo/git/commits/$t" --jq .tree.sha)"
    reg_sha="$(gh api "repos/$repo/commits/$REGION" --jq .sha)"
    reg_tree="$(gh api "repos/$repo/git/commits/$reg_sha" --jq .tree.sha)"
    [ "$rel_tree" = "$reg_tree" ] || die "Branch $REGION tree ($reg_tree) != release ${REGION}-${res_ver} tree ($rel_tree)"
  fi
  merge_open_pr "$repo" "chore/bump-${REGION}-version-${res_ver}" master || true
}

case "${1:-}" in
  build)   shift; for s in "$@"; do (build_stage "$s"); done ;;
  publish) shift; for s in "$@"; do publish_stage "$s"; done ;;
  data)    run_data ;;
  *)       exit 1 ;;
esac
