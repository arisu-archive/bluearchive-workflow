#!/usr/bin/env bash
# The shared contract table of the release chain (design "## Tasks"), one case per
# step: target repository, dispatched workflow and inputs, PR branch, base, title,
# required checks, release workflow and postcondition. Every upstream value is
# validated here before it reaches a branch name, dispatch input, ref or path.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../chain-token/lib.sh"

: "${STEP:?}"
SPEC=$STEP
: "${CODENAME:=}" "${REGION:=}" "${GAME_VERSION:=}" "${FLATBUFFERS_VERSION:=}" "${PROTOS_VERSION:=}"
: "${KEY_TOOL_VERSION:=}" "${ASSETS_DUMPER_COMMIT:=}" "${RESULT_DIR:=}"
REPO=unknown
# Failures name the chain step (the data job runs three specs) and, once known, the repository.
case $SPEC in
  key-tool | data-run | data-result) STEP=data REPO=bluearchive-data ;;
  encoder) REPO=protocol-encoder-go ;;
  assets-dumper) REPO=assets-dumper ;;
esac

need_codename() {
  chain_expect "$CODENAME" '^(arona|plana)$' "codename"
}
need_region() {
  chain_expect "$REGION" '^(global|japan)$' "region"
  need_codename
  case $REGION/$CODENAME in
    global/arona | japan/plana) ;;
    *) chain_fail "region $REGION does not belong to codename $CODENAME" ;;
  esac
}
need_game_version() { chain_expect "$GAME_VERSION" "$RE_GAME_VERSION" "game version"; }
need_flatbuffers() { chain_expect "$FLATBUFFERS_VERSION" "$RE_TAG" "flatbuffers release tag"; }
need_protos() { chain_expect "$PROTOS_VERSION" "$RE_TAG" "protos release tag"; }
need_key_tool() { chain_expect "$KEY_TOOL_VERSION" "$RE_TAG" "key tool (go client) release tag"; }
need_assets_dumper() { chain_expect "$ASSETS_DUMPER_COMMIT" "$RE_COMMIT" "assets-dumper commit"; }

workflow='' inputs='{}' branch='' base=master title='' required='[]' release_workflow=''
check_path='' check_mode='' check_expected='[]'
resource_version='' skip='' version_branch='' version_base='' version_required='[]'

case $SPEC in
  flatbuffers)
    need_codename
    need_game_version
    REPO=$CODENAME-flatbuffers
    workflow=generate-schema.yml
    inputs=$(jq -cn --arg v "$GAME_VERSION" '{version: $v}')
    # arona-flatbuffers opens chore/..., plana-flatbuffers feat/... (contract table).
    if [[ $CODENAME == arona ]]; then
      branch=chore/generate-schema-$GAME_VERSION
    else
      branch=feat/generate-schema-$GAME_VERSION
    fi
    title="feat(apk): generate schema for $GAME_VERSION"
    required='["verify","test (3.10)","test (3.14)"]'
    release_workflow=release.yml
    check_path=version.txt
    check_mode=equal
    check_expected=$(jq -cn --arg v "$GAME_VERSION" '[$v]')
    ;;
  protos)
    need_codename
    need_flatbuffers
    REPO=$CODENAME-protos
    workflow=bump-flatbuffers.yml
    inputs=$(jq -cn --arg t "$FLATBUFFERS_VERSION" '{flatbuffers_version: $t}')
    branch=chore/bump-flatbuffers-$FLATBUFFERS_VERSION
    title="fix(deps): bump $CODENAME-flatbuffers to $FLATBUFFERS_VERSION"
    required='["verify"]'
    release_workflow=release-please.yml
    check_path=go.mod
    check_mode=line
    check_expected=$(jq -cn --arg l "github.com/arisu-archive/$CODENAME-flatbuffers $FLATBUFFERS_VERSION" '[$l]')
    ;;
  go-client)
    need_codename
    need_flatbuffers
    need_protos
    REPO=go-$CODENAME
    workflow=bump-deps.yml
    inputs=$(jq -cn --arg t "$FLATBUFFERS_VERSION" --arg p "$PROTOS_VERSION" \
      '{flatbuffers_version: $t, protos_version: $p}')
    branch=chore/bump-deps-$FLATBUFFERS_VERSION-$PROTOS_VERSION
    title="fix(deps): bump $CODENAME-flatbuffers to $FLATBUFFERS_VERSION and $CODENAME-protos to $PROTOS_VERSION"
    required='["verify"]'
    release_workflow=release-please.yml
    check_path=go.mod
    check_mode=line
    check_expected=$(jq -cn \
      --arg f "github.com/arisu-archive/$CODENAME-flatbuffers $FLATBUFFERS_VERSION" \
      --arg p "github.com/arisu-archive/$CODENAME-protos $PROTOS_VERSION" '[$f, $p]')
    ;;
  encoder)
    need_codename
    need_game_version
    REPO=protocol-encoder-go
    workflow=bump.yml
    inputs=$(jq -cn --arg c "$CODENAME" --arg v "$GAME_VERSION" '{go_package: $c, version: $v}')
    branch=feat/update-$CODENAME-table-$GAME_VERSION
    title="feat($CODENAME): update encoder table to $GAME_VERSION"
    required='["Runtime library","Generator tools"]'
    release_workflow=release-please.yml
    check_path=pkg/encoder/$CODENAME/table_gen.go
    check_mode=line
    check_expected=$(jq -cn --arg l "// tablegen-version: $GAME_VERSION" '[$l]')
    ;;
  assets-dumper)
    need_codename
    need_flatbuffers
    REPO=assets-dumper
    workflow=bump.yml
    inputs=$(jq -cn --arg c "$CODENAME" --arg t "$FLATBUFFERS_VERSION" '{region: $c, flatbuffers_version: $t}')
    branch=chore/bump-$CODENAME-flatbuffers-$FLATBUFFERS_VERSION
    title="chore(dep): bump $CODENAME-flatbuffers to $FLATBUFFERS_VERSION"
    required='["Run Tests","Code Quality"]'
    check_path=go.mod
    check_mode=line
    check_expected=$(jq -cn --arg l "github.com/arisu-archive/$CODENAME-flatbuffers $FLATBUFFERS_VERSION" '[$l]')
    ;;
  key-tool)
    need_codename
    need_key_tool
    REPO=bluearchive-data
    workflow=bump-key-tool.yml
    inputs=$(jq -cn --arg c "$CODENAME" --arg k "$KEY_TOOL_VERSION" '{key_tool: $c, version: $k}')
    branch=chore/bump-$CODENAME-key-tool-$KEY_TOOL_VERSION
    title="chore(deps): bump $CODENAME key tool to $KEY_TOOL_VERSION"
    required='["validate"]'
    check_path=key-tools/$CODENAME.txt
    check_mode=equal
    check_expected=$(jq -cn --arg k "$KEY_TOOL_VERSION" '[$k]')
    ;;
  data-run)
    need_region
    need_game_version
    need_assets_dumper
    REPO=bluearchive-data
    workflow=$REGION.yml
    inputs=$(jq -cn --arg v "$GAME_VERSION" --arg s "$ASSETS_DUMPER_COMMIT" \
      '{expected_client_version: $v, assets_dumper_version: $s}')
    ;;
  data-result)
    # Reads the data run's artifact release-chain-result: {"version": R, "skip": bool}.
    need_region
    need_game_version
    REPO=bluearchive-data
    [[ -n ${RESULT_DIR:-} && -d $RESULT_DIR ]] || chain_fail "no downloaded release-chain-result artifact"
    result_file=$(find "$RESULT_DIR" -type f -name release-chain-result.json | head -n 2)
    case $result_file in
      '' | *$'\n'*) chain_fail "artifact release-chain-result must hold exactly one release-chain-result.json" ;;
    esac
    resource_version=$(jq -r 'if (.version | type) == "string" then .version else "" end' "$result_file") ||
      chain_fail "release-chain-result.json is not JSON"
    skip=$(jq -r 'if (.skip | type) == "boolean" then (.skip | tostring) else "" end' "$result_file")
    chain_expect "$resource_version" "$RE_RESOURCE_VERSION" "resource version in release-chain-result.json"
    chain_expect "$skip" '^(true|false)$' "skip in release-chain-result.json"
    if [[ $resource_version != "$GAME_VERSION"-* ]]; then
      chain_fail "resource version $resource_version does not start with $GAME_VERSION-"
    fi
    # The data PR into the region branch has no CI (design H3); the version PR has validate-version.
    branch=chore/bump-$REGION-assets-$resource_version
    base=$REGION
    required='[]'
    version_branch=chore/bump-$REGION-version-$resource_version
    version_base=master
    version_required='["validate-version"]'
    check_path=$REGION.txt
    check_mode=equal
    check_expected=$(jq -cn --arg r "$resource_version" '[$r]')
    ;;
  *)
    chain_fail "unknown chain spec '$SPEC'"
    ;;
esac

chain_expect "$REPO" "$RE_REPO" "repository name"
[[ -z $workflow ]] || chain_expect "$workflow" "$RE_WORKFLOW" "workflow file"
[[ -z $branch ]] || chain_expect_branch "$branch" "PR branch"
[[ -z $version_branch ]] || chain_expect_branch "$version_branch" "version PR branch"
[[ -z $release_workflow ]] || chain_expect "$release_workflow" "$RE_WORKFLOW" "release workflow file"

chain_output repo "$REPO"
chain_output workflow "$workflow"
chain_output inputs "$inputs"
chain_output branch "$branch"
chain_output base "$base"
chain_output title "$title"
chain_output required-checks "$required"
chain_output release-workflow "$release_workflow"
chain_output check-path "$check_path"
chain_output check-mode "$check_mode"
chain_output check-expected "$check_expected"
chain_output resource-version "$resource_version"
chain_output skip "$skip"
chain_output version-branch "$version_branch"
chain_output version-base "$version_base"
chain_output version-required-checks "$version_required"
