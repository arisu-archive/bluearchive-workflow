# shellcheck shell=bash
# Shared shell helpers for the release-chain composite actions (.github/actions/chain-*).
# Sourced by each chain-* script, never run on its own. It sits beside chain-token
# because every chain operation mints its App token through that action.
#
# Callers set STEP (the chain step, e.g. "protos") and REPO (a repository name
# under arisu-archive) so that failures name them.

CHAIN_OWNER=arisu-archive
# Each waiting operation gives up after 50 minutes: its App token lives 60 minutes.
CHAIN_WAIT_SECONDS=3000
CHAIN_POLL_SECONDS=30

RE_GAME_VERSION='^[0-9]+(\.[0-9]+)+$'
RE_TAG='^v[0-9]+\.[0-9]+\.[0-9]+$'
RE_COMMIT='^[0-9a-f]{40}$'
RE_RESOURCE_VERSION='^[0-9]+(\.[0-9]+)+-[A-Za-z0-9._-]+$'
RE_REPO='^((arona|plana)-(flatbuffers|protos)|go-(arona|plana)|protocol-encoder-go|assets-dumper|bluearchive-data)$'
RE_WORKFLOW='^[A-Za-z0-9_-]+\.yml$'
RE_BRANCH='^[A-Za-z0-9][A-Za-z0-9._/-]*$'
RE_PR_NUMBER='^[1-9][0-9]*$'

# Escape a value for a workflow command: "data" for the message, "property" for title=.
_chain_escape() {
  jq -rn --arg kind "$1" --arg s "$2" '
    $s | gsub("%"; "%25") | gsub("\r"; "%0D") | gsub("\n"; "%0A")
    | if $kind == "property" then gsub(":"; "%3A") | gsub(","; "%2C") else . end'
}

# chain_fail <reason> [<url>]: print the step's ::error line and exit non-zero.
# Never call it inside $(...): exit would only leave the subshell.
chain_fail() {
  local title message
  title=$(_chain_escape property "${STEP:-release-chain} failed ($CHAIN_OWNER/${REPO:-unknown})")
  message=$(_chain_escape data "$1${2:+ $2}")
  printf '::error title=%s::%s\n' "$title" "$message"
  exit 1
}

# chain_timeout <what> [<url>]: the 50-minute limit of a waiting operation passed.
chain_timeout() {
  local title message
  title=$(_chain_escape property "${STEP:-release-chain} timed out ($CHAIN_OWNER/${REPO:-unknown})")
  message=$(_chain_escape data "$1: gave up after 50 minutes${2:+ $2}; re-run failed jobs to resume")
  printf '::error title=%s::%s\n' "$title" "$message"
  exit 1
}

# chain_expect <value> <regex> <what>: fail unless the value matches.
chain_expect() {
  [[ $1 =~ $2 ]] || chain_fail "invalid $3: '$1'"
}

# chain_expect_branch <value> <what>: a branch name the chain may look up or merge.
chain_expect_branch() {
  chain_expect "$1" "$RE_BRANCH" "$2"
  case $1 in
    *..* | */ | *.lock | *//*) chain_fail "invalid $2: '$1'" ;;
  esac
}

# chain_expect_json <json> <jq filter> <what>: fail unless the filter is true for the JSON.
chain_expect_json() {
  jq -e "$2" >/dev/null 2>&1 <<<"$1" || chain_fail "invalid $3: '$1'"
}

# chain_output <name> <value>: one single-line step output.
chain_output() {
  case $2 in
    *$'\n'* | *$'\r'*) chain_fail "output $1 holds a line break" ;;
  esac
  printf '%s=%s\n' "$1" "$2" >>"$GITHUB_OUTPUT"
}

chain_deadline_start() {
  CHAIN_DEADLINE=$(($(date +%s) + CHAIN_WAIT_SECONDS))
}

# chain_wait <what> [<url>]: sleep one poll interval, or time out when the next
# poll would pass the 50-minute limit set by chain_deadline_start.
chain_wait() {
  if (($(date +%s) + CHAIN_POLL_SECONDS > CHAIN_DEADLINE)); then
    chain_timeout "$@"
  fi
  sleep "$CHAIN_POLL_SECONDS"
}

# _chain_get <on404: fail|allow> <outfile> <gh api args...>
# Runs a read-only `gh api` request (GET), writing the body to <outfile>.
# HTTP 5xx answers are tried up to three times. Returns 0, or 4 on HTTP 404 when
# on404 is "allow"; any other failure fails the step.
_chain_get() {
  local on404=$1 out=$2 err attempt=1 message
  shift 2
  err=$(mktemp)
  while :; do
    if gh api "$@" >"$out" 2>"$err"; then
      rm -f "$err"
      return 0
    fi
    if [[ $on404 == allow ]] && grep -q '(HTTP 404)' "$err"; then
      rm -f "$err"
      return 4
    fi
    if ((attempt < 3)) && grep -Eq '\(HTTP 5[0-9]{2}\)' "$err"; then
      attempt=$((attempt + 1))
      sleep 5
      continue
    fi
    break
  done
  message=$(cat "$err")
  rm -f "$err"
  chain_fail "GitHub API request failed (gh api $*): $message"
}

# chain_get <gh api args...>: body in CHAIN_BODY; any error, 404 included, fails the step.
chain_get() {
  local out
  out=$(mktemp)
  _chain_get fail "$out" "$@"
  CHAIN_BODY=$(cat "$out")
  rm -f "$out"
}

# chain_get_or_404 <gh api args...>: as chain_get, but returns 4 on HTTP 404.
chain_get_or_404() {
  local out status=0
  out=$(mktemp)
  _chain_get allow "$out" "$@" || status=$?
  CHAIN_BODY=$(cat "$out")
  rm -f "$out"
  return "$status"
}

# chain_get_file_or_404 <outfile> <gh api args...>: exact body bytes in <outfile>; returns 4 on HTTP 404.
chain_get_file_or_404() {
  _chain_get allow "$@"
}

# chain_pr_list <gh pr list args...>: JSON in CHAIN_BODY; any error fails the step.
chain_pr_list() {
  local err message
  err=$(mktemp)
  if ! CHAIN_BODY=$(gh pr list "$@" 2>"$err"); then
    message=$(cat "$err")
    rm -f "$err"
    chain_fail "gh pr list failed: $message"
  fi
  rm -f "$err"
}

# chain_contains <commit> <ref>: true when <ref> (tag or commit) contains <commit>,
# i.e. compare/<commit>...<ref> is "ahead" or "identical" (design D5).
chain_contains() {
  chain_get_or_404 "repos/$CHAIN_OWNER/$REPO/compare/$1...$2?per_page=1" --jq '.status' || return 1
  [[ $CHAIN_BODY == ahead || $CHAIN_BODY == identical ]]
}
