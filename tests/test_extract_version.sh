#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
SCRIPT_PATH=${EXTRACT_VERSION_SCRIPT:-"$REPO_ROOT/scripts/extract_version.sh"}

TMPDIR_ROOT=$(mktemp -d)
trap 'rm -rf "$TMPDIR_ROOT"' EXIT

BIN_DIR="$TMPDIR_ROOT/bin"
mkdir -p "$BIN_DIR"

cat > "$BIN_DIR/curl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

if [ -n "${STUB_CURL_LOG:-}" ]; then
    {
        printf 'CALL'
        for arg in "$@"; do
            printf '\t%s' "$arg"
        done
        printf '\t\n'
    } >> "$STUB_CURL_LOG"
fi

status="${STUB_CURL_STATUS:-200}"
body="${STUB_CURL_BODY:-}"
force_exit="${STUB_CURL_EXIT:-}"

out_path=""
write_out=""
has_write_out=0
fail_flag=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        -o|--output)
            out_path="${2:-}"
            shift 2
            ;;
        -w|--write-out)
            write_out="${2:-}"
            has_write_out=1
            shift 2
            ;;
        -f|--fail)
            fail_flag=1
            shift
            ;;
        *)
            shift
            ;;
    esac
done

emit_write_out() {
    local code=$1
    if [ "$has_write_out" -eq 1 ]; then
        if [ "$write_out" = '%{http_code}' ]; then
            printf '%s' "$code"
        else
            printf '%s' "$write_out"
        fi
    fi
}

if [ -n "$force_exit" ]; then
    emit_write_out "000"
    printf 'curl: (%s) simulated network failure\n' "$force_exit" >&2
    exit "$force_exit"
fi

if [ "$fail_flag" -eq 1 ] && [ "$status" -ge 400 ]; then
    if [ -n "$out_path" ]; then
        : > "$out_path"
    fi
    emit_write_out "$status"
    printf 'curl: (22) The requested URL returned error: %s\n' "$status" >&2
    exit 22
fi

if [ -n "$out_path" ]; then
    printf '%s' "$body" > "$out_path"
else
    printf '%s' "$body"
fi

emit_write_out "$status"
exit 0
EOF
chmod +x "$BIN_DIR/curl"

unset TEST_VERSION_BASE_URL TEST_CURL_STATUS TEST_CURL_BODY TEST_CURL_EXIT

PASS_COUNT=0
FAIL_COUNT=0
CASE_SEQ=0

LAST_RC=0
LAST_GH_OUTPUT=""
LAST_CURL_LOG=""
LAST_COMBINED=""

fail() {
    printf '%s\n' "$*" >&2
    return 1
}

run_extract() {
    local output_json=$1
    local package=$2
    local force_update=$3
    local blacklist=${4:-}

    CASE_SEQ=$((CASE_SEQ + 1))
    local case_dir="$TMPDIR_ROOT/case_${CASE_SEQ}"
    mkdir -p "$case_dir"

    if [ "$output_json" != "__MISSING__" ]; then
        printf '%s' "$output_json" > "$case_dir/output.json"
    fi

    LAST_GH_OUTPUT="$case_dir/github_output.txt"
    LAST_CURL_LOG="$case_dir/curl_calls.log"
    LAST_COMBINED="$case_dir/combined.log"
    : > "$LAST_GH_OUTPUT"
    : > "$LAST_COMBINED"

    local base_url="${TEST_VERSION_BASE_URL:-https://stub.invalid}"
    local curl_status="${TEST_CURL_STATUS:-200}"
    local curl_body="${TEST_CURL_BODY:-}"
    local curl_exit="${TEST_CURL_EXIT:-}"

    LAST_RC=0
    (
        cd "$case_dir"
        export PATH="$BIN_DIR:$PATH"
        export GITHUB_OUTPUT="$LAST_GH_OUTPUT"
        export STUB_CURL_LOG="$LAST_CURL_LOG"
        export STUB_CURL_STATUS="$curl_status"
        export STUB_CURL_BODY="$curl_body"
        export STUB_CURL_EXIT="$curl_exit"
        if [ "$base_url" = "__UNSET__" ]; then
            unset VERSION_BASE_URL
        else
            export VERSION_BASE_URL="$base_url"
        fi
        if [ -n "$blacklist" ]; then
            bash "$SCRIPT_PATH" "$package" "$force_update" "$blacklist"
        else
            bash "$SCRIPT_PATH" "$package" "$force_update"
        fi
    ) >"$LAST_COMBINED" 2>&1 || LAST_RC=$?
}

assert_rc_eq() {
    local expected=$1
    if [ "$LAST_RC" -ne "$expected" ]; then
        fail "expected exit $expected, got $LAST_RC (output: $(tr '\n' ' ' < "$LAST_COMBINED"))"
    fi
}

assert_rc_ne_zero() {
    if [ "$LAST_RC" -eq 0 ]; then
        fail "expected non-zero exit, got 0 (github_output: $(tr '\n' ' ' < "$LAST_GH_OUTPUT"))"
    fi
}

assert_gh_has_line() {
    local expected=$1
    if ! grep -Fxq -- "$expected" "$LAST_GH_OUTPUT"; then
        fail "expected GITHUB_OUTPUT line '$expected', got: $(tr '\n' ';' < "$LAST_GH_OUTPUT")"
    fi
}

assert_gh_no_line() {
    local forbidden=$1
    if grep -Fxq -- "$forbidden" "$LAST_GH_OUTPUT"; then
        fail "unexpected GITHUB_OUTPUT line '$forbidden'"
    fi
}

assert_gh_no_key() {
    local key=$1
    if grep -Eq -- "^${key}=" "$LAST_GH_OUTPUT"; then
        fail "unexpected GITHUB_OUTPUT key '${key}=' in: $(tr '\n' ';' < "$LAST_GH_OUTPUT")"
    fi
}

assert_output_contains() {
    local needle=$1
    if ! grep -Fq -- "$needle" "$LAST_COMBINED"; then
        fail "expected output containing '$needle', got: $(tr '\n' ' ' < "$LAST_COMBINED")"
    fi
}

assert_error_count() {
    local expected=$1
    local actual
    actual=$(grep -F -c -- '::error' "$LAST_COMBINED") || actual=0
    if [ "$actual" -ne "$expected" ]; then
        fail "expected $expected ::error annotation(s), got $actual (output: $(tr '\n' ' ' < "$LAST_COMBINED"))"
    fi
}

assert_curl_not_called() {
    if [ -s "$LAST_CURL_LOG" ]; then
        fail "expected curl not to be called, log: $(tr '\n' ';' < "$LAST_CURL_LOG")"
    fi
}

assert_curl_call_count() {
    local expected=$1
    local actual=0
    if [ -f "$LAST_CURL_LOG" ]; then
        actual=$(wc -l < "$LAST_CURL_LOG" | tr -d '[:space:]')
    fi
    if [ "$actual" -ne "$expected" ]; then
        fail "expected $expected curl call(s), got $actual"
    fi
}

assert_curl_arg_pair_or_flag() {
    local expected=$1
    if ! grep -Fq -- "$expected" "$LAST_CURL_LOG"; then
        fail "expected curl call to contain '$expected', log: $(cat "$LAST_CURL_LOG")"
    fi
}

run_case() {
    local name=$1
    shift
    local err_file="$TMPDIR_ROOT/case_err.txt"
    : > "$err_file"
    if "$@" 2>"$err_file" && [ ! -s "$err_file" ]; then
        printf 'ok - %s\n' "$name"
        PASS_COUNT=$((PASS_COUNT + 1))
    else
        local detail=""
        detail=$(tr '\n' ' ' < "$err_file")
        printf 'FAIL - %s%s\n' "$name" "${detail:+: $detail}"
        FAIL_COUNT=$((FAIL_COUNT + 1))
    fi
}

case_http_522_fails_without_skip_false() {
    TEST_CURL_STATUS=522 \
    TEST_CURL_BODY="error code: 522" \
    TEST_CURL_EXIT="" \
    TEST_VERSION_BASE_URL="https://stub.invalid" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_ne_zero || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_output_contains "::error" || return 1
    assert_curl_call_count 1 || return 1
    assert_curl_arg_pair_or_flag $'\t-sS\t' || return 1
    assert_curl_arg_pair_or_flag $'\t--fail\t' || return 1
    assert_curl_arg_pair_or_flag $'\t--location\t' || return 1
    assert_curl_arg_pair_or_flag $'\t--retry\t3\t' || return 1
    assert_curl_arg_pair_or_flag $'\t--retry-all-errors\t' || return 1
    assert_curl_arg_pair_or_flag $'\t--connect-timeout\t15\t' || return 1
    assert_curl_arg_pair_or_flag $'\t--max-time\t60\t' || return 1
    assert_curl_arg_pair_or_flag $'\thttps://stub.invalid/com.nexon.bluearchive/version.txt\t' || return 1
}

case_http_200_html_body_fails() {
    TEST_CURL_STATUS=200 \
    TEST_CURL_BODY="<html><body>502 Bad Gateway</body></html>" \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_ne_zero || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_output_contains "::error" || return 1
    assert_curl_call_count 1 || return 1
}

case_http_200_empty_body_fails() {
    TEST_CURL_STATUS=200 \
    TEST_CURL_BODY="" \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_ne_zero || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_output_contains "::error" || return 1
    assert_curl_call_count 1 || return 1
}

case_http_200_multiline_body_fails() {
    TEST_CURL_STATUS=200 \
    TEST_CURL_BODY=$'1.96.484093\n1.96.484094\n' \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_ne_zero || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_output_contains "::error" || return 1
    assert_curl_call_count 1 || return 1
}

case_http_404_proceeds() {
    TEST_CURL_STATUS=404 \
    TEST_CURL_BODY="Not Found" \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_eq 0 || return 1
    assert_gh_has_line "version=1.96.484093" || return 1
    assert_gh_has_line "skip=false" || return 1
    assert_curl_call_count 1 || return 1
}

case_http_200_same_version_trailing_lf_skips() {
    TEST_CURL_STATUS=200 \
    TEST_CURL_BODY=$'1.96.484093\n' \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_eq 0 || return 1
    assert_gh_has_line "version=1.96.484093" || return 1
    assert_gh_has_line "skip=true" || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_curl_call_count 1 || return 1
}

case_http_200_same_version_crlf_cr_or_none_skips() {
    local suffix
    for suffix in $'\r\n' $'\r' ""; do
        TEST_CURL_STATUS=200 \
        TEST_CURL_BODY="1.96.484093${suffix}" \
        TEST_CURL_EXIT="" \
        run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

        assert_rc_eq 0 || return 1
        assert_gh_has_line "version=1.96.484093" || return 1
        assert_gh_has_line "skip=true" || return 1
        assert_gh_no_line "skip=false" || return 1
        assert_curl_call_count 1 || return 1
    done
}

case_http_200_different_version_proceeds() {
    TEST_CURL_STATUS=200 \
    TEST_CURL_BODY="1.96.474931" \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_eq 0 || return 1
    assert_gh_has_line "version=1.96.484093" || return 1
    assert_gh_has_line "skip=false" || return 1
    assert_curl_call_count 1 || return 1
}

case_http_500_fails() {
    TEST_CURL_STATUS=500 \
    TEST_CURL_BODY="Internal Server Error" \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_ne_zero || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_output_contains "::error" || return 1
    assert_curl_call_count 1 || return 1
}

case_curl_network_error_fails() {
    TEST_CURL_STATUS=0 \
    TEST_CURL_BODY="" \
    TEST_CURL_EXIT=7 \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_ne_zero || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_output_contains "::error" || return 1
    assert_curl_call_count 1 || return 1
}

case_crawler_empty_array_fails() {
    local force
    for force in "false" "true"; do
        TEST_CURL_STATUS=200 \
        TEST_CURL_BODY="1.96.474931" \
        TEST_CURL_EXIT="" \
        run_extract '[]' "com.nexon.bluearchive" "$force"

        assert_rc_eq 1 || return 1
        assert_gh_no_key "skip" || return 1
        assert_gh_no_key "version" || return 1
        assert_error_count 1 || return 1
        assert_output_contains "no version" || return 1
        assert_curl_not_called || return 1
    done
}

case_crawler_empty_version_fails() {
    local payload force
    for payload in '[{}]' '[{"version":null}]' '[{"version":""}]' 'null'; do
        for force in "false" "true"; do
            TEST_CURL_STATUS=200 \
            TEST_CURL_BODY="1.96.474931" \
            TEST_CURL_EXIT="" \
            run_extract "$payload" "com.nexon.bluearchive" "$force"

            assert_rc_eq 1 || return 1
            assert_gh_no_key "skip" || return 1
            assert_gh_no_key "version" || return 1
            assert_error_count 1 || return 1
            assert_output_contains "no version" || return 1
            assert_curl_not_called || return 1
        done
    done
}

case_crawler_non_array_or_malformed_json_fails() {
    local payload force
    for payload in '{}' '""' '["1.96.484093"]' '{broken'; do
        for force in "false" "true"; do
            TEST_CURL_STATUS=200 \
            TEST_CURL_BODY="1.96.474931" \
            TEST_CURL_EXIT="" \
            run_extract "$payload" "com.nexon.bluearchive" "$force"

            assert_rc_eq 1 || return 1
            assert_gh_no_key "skip" || return 1
            assert_gh_no_key "version" || return 1
            assert_error_count 1 || return 1
            assert_output_contains "no version" || return 1
            assert_curl_not_called || return 1
        done
    done
}

case_missing_output_json_skips() {
    TEST_CURL_STATUS=200 \
    TEST_CURL_BODY="1.96.474931" \
    TEST_CURL_EXIT="" \
    run_extract "__MISSING__" "com.nexon.bluearchive" "false"

    assert_rc_eq 0 || return 1
    assert_gh_has_line "skip=true" || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_curl_not_called || return 1
}

case_crawler_invalid_version_fails() {
    local bad_version force
    for bad_version in "error code: 522" "196" "1.96.abc"; do
        for force in "false" "true"; do
            TEST_CURL_STATUS=200 \
            TEST_CURL_BODY="1.96.474931" \
            TEST_CURL_EXIT="" \
            run_extract "[{\"version\":\"${bad_version}\"}]" "com.nexon.bluearchive" "$force"

            assert_rc_ne_zero || return 1
            assert_gh_no_line "skip=false" || return 1
            assert_output_contains "::error" || return 1
            assert_curl_not_called || return 1
        done
    done
}

case_force_update_skips_version_check() {
    TEST_CURL_STATUS=522 \
    TEST_CURL_BODY="error code: 522" \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "true"

    assert_rc_eq 0 || return 1
    assert_gh_has_line "version=1.96.484093" || return 1
    assert_gh_has_line "skip=false" || return 1
    assert_curl_not_called || return 1
}

case_blacklist_matching_version_skips() {
    TEST_CURL_STATUS=200 \
    TEST_CURL_BODY="1.96.474931" \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false" "1.95.400000,1.96.484093"

    assert_rc_eq 0 || return 1
    assert_gh_has_line "skip=true" || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_curl_call_count 1 || return 1

    TEST_CURL_STATUS=404 \
    TEST_CURL_BODY="Not Found" \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false" "1.95.400000,1.96.484093"

    assert_rc_eq 0 || return 1
    assert_gh_has_line "skip=true" || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_curl_call_count 1 || return 1
}

case_blacklist_non_matching_proceeds() {
    TEST_CURL_STATUS=200 \
    TEST_CURL_BODY="1.96.474931" \
    TEST_CURL_EXIT="" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false" "1.95.400000,1.96.400000"

    assert_rc_eq 0 || return 1
    assert_gh_has_line "version=1.96.484093" || return 1
    assert_gh_has_line "skip=false" || return 1
    assert_curl_call_count 1 || return 1
}

case_version_base_url_trailing_slash_normalized() {
    TEST_CURL_STATUS=200 \
    TEST_CURL_BODY=$'1.96.484093\n' \
    TEST_CURL_EXIT="" \
    TEST_VERSION_BASE_URL="https://stub.invalid/prefix/" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_eq 0 || return 1
    assert_gh_has_line "skip=true" || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_curl_call_count 1 || return 1
    assert_curl_arg_pair_or_flag $'\thttps://stub.invalid/prefix/com.nexon.bluearchive/version.txt\t' || return 1
}

case_version_base_url_default_used_when_unset() {
    TEST_CURL_STATUS=200 \
    TEST_CURL_BODY=$'1.96.484093\n' \
    TEST_CURL_EXIT="" \
    TEST_VERSION_BASE_URL="__UNSET__" \
    run_extract '[{"version":"1.96.484093"}]' "com.nexon.bluearchive" "false"

    assert_rc_eq 0 || return 1
    assert_gh_has_line "skip=true" || return 1
    assert_gh_no_line "skip=false" || return 1
    assert_curl_call_count 1 || return 1
    assert_curl_arg_pair_or_flag $'\thttps://ba.pokeguy.dev/com.nexon.bluearchive/version.txt\t' || return 1
}

run_case "http_522_fails_without_skip_false" case_http_522_fails_without_skip_false
run_case "http_200_html_body_fails" case_http_200_html_body_fails
run_case "http_200_empty_body_fails" case_http_200_empty_body_fails
run_case "http_200_multiline_body_fails" case_http_200_multiline_body_fails
run_case "http_404_proceeds" case_http_404_proceeds
run_case "http_200_same_version_trailing_lf_skips" case_http_200_same_version_trailing_lf_skips
run_case "http_200_same_version_crlf_cr_or_none_skips" case_http_200_same_version_crlf_cr_or_none_skips
run_case "http_200_different_version_proceeds" case_http_200_different_version_proceeds
run_case "http_500_fails" case_http_500_fails
run_case "curl_network_error_fails" case_curl_network_error_fails
run_case "crawler_empty_array_fails" case_crawler_empty_array_fails
run_case "crawler_empty_version_fails" case_crawler_empty_version_fails
run_case "crawler_non_array_or_malformed_json_fails" case_crawler_non_array_or_malformed_json_fails
run_case "missing_output_json_skips" case_missing_output_json_skips
run_case "crawler_invalid_version_fails" case_crawler_invalid_version_fails
run_case "force_update_skips_version_check" case_force_update_skips_version_check
run_case "blacklist_matching_version_skips" case_blacklist_matching_version_skips
run_case "blacklist_non_matching_proceeds" case_blacklist_non_matching_proceeds
run_case "version_base_url_trailing_slash_normalized" case_version_base_url_trailing_slash_normalized
run_case "version_base_url_default_used_when_unset" case_version_base_url_default_used_when_unset

printf 'Summary: %d passed, %d failed\n' "$PASS_COUNT" "$FAIL_COUNT"
[ "$FAIL_COUNT" -eq 0 ]
