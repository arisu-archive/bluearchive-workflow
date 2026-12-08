#!/usr/bin/env bash
# check: read one file of arisu-archive/<repo> at a ref and compare it with the
# expected texts (design Task 11 "check").
#   ref:  latest-release (the latest release's tag), master (resolved to its
#         commit), a release tag, or a commit SHA. No release or a missing file
#         means "not satisfied"; any other API error fails.
#   mode: equal - the content minus one trailing newline equals the one expected text;
#         line  - every expected text equals some line after trimming leading
#                 whitespace and a trailing " // indirect".
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../chain-token/lib.sh"

: "${STEP:?}" "${REPO:?}" "${REF:?}" "${CHECK_PATH:?}" "${MODE:?}" "${EXPECTED:?}"
: "${REQUIRE:=false}" "${FAIL_REASON:=postcondition failed}"

chain_expect "$REPO" "$RE_REPO" "repository name"
chain_expect "$CHECK_PATH" '^[A-Za-z0-9_][A-Za-z0-9._/-]*$' "postcondition path"
case $CHECK_PATH in *..*) chain_fail "invalid postcondition path: '$CHECK_PATH'" ;; esac
chain_expect "$MODE" '^(equal|line)$' "postcondition mode"
chain_expect "$REQUIRE" '^(true|false)$' "require flag"
chain_expect_json "$EXPECTED" 'type == "array" and length > 0 and all(.[]; type == "string" and length > 0)' \
  "expected texts"
if [[ $MODE == equal ]]; then
  chain_expect_json "$EXPECTED" 'length == 1' "expected texts for mode equal"
fi

repo_url="https://github.com/$CHAIN_OWNER/$REPO"

result() { # <satisfied> <resolved ref> <url>
  chain_output satisfied "$1"
  chain_output ref "$2"
  chain_output url "$3"
}

not_satisfied() { # <why> <resolved ref> <url>
  if [[ $REQUIRE == true ]]; then
    chain_fail "$FAIL_REASON: $1" "$3"
  fi
  echo "Postcondition not satisfied: $1"
  result false "$2" "$3"
  exit 0
}

case $REF in
  latest-release)
    if ! chain_get_or_404 "repos/$CHAIN_OWNER/$REPO/releases/latest" --jq '.tag_name'; then
      not_satisfied "arisu-archive/$REPO has no release" '' "$repo_url/releases"
    fi
    resolved=$CHAIN_BODY
    chain_expect "$resolved" "$RE_TAG" "latest release tag"
    ;;
  master)
    chain_get "repos/$CHAIN_OWNER/$REPO/commits/master" --jq '.sha'
    resolved=$CHAIN_BODY
    chain_expect "$resolved" "$RE_COMMIT" "master commit"
    ;;
  *)
    [[ $REF =~ $RE_TAG || $REF =~ $RE_COMMIT ]] || chain_fail "invalid postcondition ref: '$REF'"
    resolved=$REF
    ;;
esac

file_url="$repo_url/blob/$resolved/$CHECK_PATH"
content_file=$(mktemp)
if ! chain_get_file_or_404 "$content_file" -H 'Accept: application/vnd.github.raw+json' \
  "repos/$CHAIN_OWNER/$REPO/contents/$CHECK_PATH?ref=$resolved"; then
  not_satisfied "$CHECK_PATH does not exist at $resolved" "$resolved" "$file_url"
fi

if [[ $MODE == equal ]]; then
  expected=$(jq -r '.[0]' <<<"$EXPECTED")
  # Keep every byte, then drop exactly one trailing newline.
  content=$(
    cat "$content_file"
    printf x
  )
  content=${content%x}
  content=${content%$'\n'}
  if [[ $content != "$expected" ]]; then
    not_satisfied "$CHECK_PATH at $resolved is not '$expected'" "$resolved" "$file_url"
  fi
else
  missing=$(jq -Rrn --argjson expected "$EXPECTED" '
    [inputs | sub("^\\s+"; "") | sub(" // indirect$"; "")] as $lines
    | [$expected[] | select(. as $e | $lines | index([$e]) == null)]
    | join("; ")' <"$content_file")
  if [[ -n $missing ]]; then
    not_satisfied "$CHECK_PATH at $resolved has no line '$missing'" "$resolved" "$file_url"
  fi
fi

echo "Postcondition holds: $CHECK_PATH at $resolved"
result true "$resolved" "$file_url"
