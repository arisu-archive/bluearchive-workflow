#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
SCRIPT_PATH=${UPLOAD_SCRIPT:-"$REPO_ROOT/scripts/upload.sh"}

TMPDIR_ROOT=$(mktemp -d)
trap 'rm -rf "$TMPDIR_ROOT"' EXIT

BIN_DIR="$TMPDIR_ROOT/bin"
mkdir -p "$BIN_DIR"

cat > "$BIN_DIR/aws" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

log_path="${STUB_AWS_LOG:?STUB_AWS_LOG is required}"
fail_on="${STUB_AWS_FAIL_ON:-}"

{
    printf 'CALL'
    for arg in "$@"; do
        printf '\t%s' "$arg"
    done
    printf '\n'
} >> "$log_path"

if [ "$#" -ge 4 ] && [ "$1" = "s3" ] && [ "$2" = "cp" ] && [ -f "$3" ] && [[ "$4" == */version.txt ]]; then
    {
        printf 'VERSION_CONTENT:'
        cat -- "$3"
        printf '<END>\n'
    } >> "$log_path"
fi

if [ "$#" -ge 4 ] && [ "$1" = "s3" ] && [ "$2" = "cp" ] && [ ! -f "$3" ]; then
    printf 'fatal error: An error occurred (404) when calling s3 cp: %s not found\n' "$3" >&2
    exit 1
fi

if [ -n "$fail_on" ]; then
    for arg in "$@"; do
        if [[ "$arg" == *"$fail_on"* ]]; then
            printf 'simulated aws failure on %s\n' "$fail_on" >&2
            exit 1
        fi
    done
fi

exit 0
EOF
chmod +x "$BIN_DIR/aws"

unset TEST_AWS_FAIL_ON

PASS_COUNT=0
FAIL_COUNT=0
CASE_SEQ=0

LAST_RC=0
LAST_CASE_DIR=""
LAST_AWS_LOG=""
LAST_CALLS_FILE=""
LAST_COMBINED=""

fail() {
    printf '%s\n' "$*" >&2
    return 1
}

setup_case_dir() {
    CASE_SEQ=$((CASE_SEQ + 1))
    LAST_CASE_DIR="$TMPDIR_ROOT/case_${CASE_SEQ}"
    mkdir -p "$LAST_CASE_DIR"

    local name
    for name in \
        offset.txt \
        output.xapk \
        libil2cpp.so \
        global-metadata.dat \
        decompiled.zip \
        GameMainConfig.json \
        key.pem
    do
        printf 'payload:%s' "$name" > "$LAST_CASE_DIR/$name"
    done

    LAST_AWS_LOG="$LAST_CASE_DIR/aws.log"
    LAST_CALLS_FILE="$LAST_CASE_DIR/aws_calls.log"
    LAST_COMBINED="$LAST_CASE_DIR/combined.log"
    : > "$LAST_COMBINED"
}

run_upload() {
    local fail_on="${TEST_AWS_FAIL_ON:-}"

    LAST_RC=0
    (
        cd "$LAST_CASE_DIR"
        PATH="$BIN_DIR:$PATH" \
        STUB_AWS_LOG="$LAST_AWS_LOG" \
        STUB_AWS_FAIL_ON="$fail_on" \
        bash "$SCRIPT_PATH" "$@"
    ) >"$LAST_COMBINED" 2>&1 || LAST_RC=$?

    if [ -f "$LAST_AWS_LOG" ]; then
        grep '^CALL	' "$LAST_AWS_LOG" > "$LAST_CALLS_FILE" || true
    else
        : > "$LAST_CALLS_FILE"
    fi
}

assert_rc_eq() {
    local expected=$1
    if [ "$LAST_RC" -ne "$expected" ]; then
        fail "expected exit $expected, got $LAST_RC (output: $(tr '\n' ' ' < "$LAST_COMBINED"))"
    fi
}

assert_rc_ne_zero() {
    if [ "$LAST_RC" -eq 0 ]; then
        fail "expected non-zero exit, got 0"
    fi
}

assert_no_aws_calls() {
    if [ -s "$LAST_AWS_LOG" ]; then
        fail "expected no aws calls, got: $(tr '\n' ';' < "$LAST_AWS_LOG")"
    fi
}

assert_call_count() {
    local expected=$1
    local actual
    actual=$(wc -l < "$LAST_CALLS_FILE" | tr -d '[:space:]')
    if [ "$actual" -ne "$expected" ]; then
        fail "expected $expected aws call(s), got $actual"
    fi
}

assert_calls_match_expected() {
    local expected_file="$LAST_CASE_DIR/expected_calls.log"
    cat > "$expected_file"
    if ! diff -u "$expected_file" "$LAST_CALLS_FILE" >/dev/null 2>&1; then
        fail "aws call sequence mismatch: $(diff -u "$expected_file" "$LAST_CALLS_FILE" | tr '\n' ' ')"
    fi
}

assert_version_content_exact() {
    local expected_version=$1
    if ! grep -Fxq -- "VERSION_CONTENT:${expected_version}<END>" "$LAST_AWS_LOG"; then
        fail "uploaded version.txt content did not match exact '${expected_version}' without trailing newline" || return 1
    fi
    local expected_file="$LAST_CASE_DIR/expected_version.txt"
    printf '%s' "$expected_version" > "$expected_file"
    if ! cmp -s "$expected_file" "$LAST_CASE_DIR/version.txt"; then
        fail "local ./version.txt bytes did not match exact '${expected_version}' without trailing newline" || return 1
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

case_global_uploads_files_then_version_last_without_newline() {
    setup_case_dir
    TEST_AWS_FAIL_ON="" run_upload \
        "com.nexon.bluearchive" \
        "1.96.484093" \
        "./offset.txt" \
        "./output.xapk" \
        "./libil2cpp.so" \
        "./global-metadata.dat" \
        "./decompiled.zip" \
        "./key.pem"

    assert_rc_eq 0 || return 1
    assert_call_count 7 || return 1
    assert_calls_match_expected <<'EOF' || return 1
CALL	s3	cp	./offset.txt	s3://bluearchive/com.nexon.bluearchive/1.96.484093/offset.txt
CALL	s3	cp	./output.xapk	s3://bluearchive/com.nexon.bluearchive/1.96.484093/output.xapk
CALL	s3	cp	./libil2cpp.so	s3://bluearchive/com.nexon.bluearchive/1.96.484093/libil2cpp.so
CALL	s3	cp	./global-metadata.dat	s3://bluearchive/com.nexon.bluearchive/1.96.484093/global-metadata.dat
CALL	s3	cp	./decompiled.zip	s3://bluearchive/com.nexon.bluearchive/1.96.484093/decompiled.zip
CALL	s3	cp	./key.pem	s3://bluearchive/com.nexon.bluearchive/1.96.484093/key.pem
CALL	s3	cp	./version.txt	s3://bluearchive/com.nexon.bluearchive/version.txt
EOF
    assert_version_content_exact "1.96.484093" || return 1
}

case_japan_uploads_game_main_config_and_version_last() {
    setup_case_dir
    TEST_AWS_FAIL_ON="" run_upload \
        "com.YostarJP.BlueArchive" \
        "1.75.479435" \
        "./output.xapk" \
        "./libil2cpp.so" \
        "./global-metadata.dat" \
        "./offset.txt" \
        "./decompiled.zip" \
        "./GameMainConfig.json" \
        "./key.pem"

    assert_rc_eq 0 || return 1
    assert_call_count 8 || return 1
    assert_calls_match_expected <<'EOF' || return 1
CALL	s3	cp	./output.xapk	s3://bluearchive/com.YostarJP.BlueArchive/1.75.479435/output.xapk
CALL	s3	cp	./libil2cpp.so	s3://bluearchive/com.YostarJP.BlueArchive/1.75.479435/libil2cpp.so
CALL	s3	cp	./global-metadata.dat	s3://bluearchive/com.YostarJP.BlueArchive/1.75.479435/global-metadata.dat
CALL	s3	cp	./offset.txt	s3://bluearchive/com.YostarJP.BlueArchive/1.75.479435/offset.txt
CALL	s3	cp	./decompiled.zip	s3://bluearchive/com.YostarJP.BlueArchive/1.75.479435/decompiled.zip
CALL	s3	cp	./GameMainConfig.json	s3://bluearchive/com.YostarJP.BlueArchive/1.75.479435/GameMainConfig.json
CALL	s3	cp	./key.pem	s3://bluearchive/com.YostarJP.BlueArchive/1.75.479435/key.pem
CALL	s3	cp	./version.txt	s3://bluearchive/com.YostarJP.BlueArchive/version.txt
EOF
    assert_version_content_exact "1.75.479435" || return 1
}

case_failure_on_decompiled_zip_stops_before_version_txt() {
    setup_case_dir
    TEST_AWS_FAIL_ON="decompiled.zip" run_upload \
        "com.nexon.bluearchive" \
        "1.96.484093" \
        "./offset.txt" \
        "./output.xapk" \
        "./libil2cpp.so" \
        "./global-metadata.dat" \
        "./decompiled.zip" \
        "./key.pem"

    assert_rc_ne_zero || return 1
    assert_call_count 5 || return 1
    if grep -Fq -- "version.txt" "$LAST_AWS_LOG"; then
        fail "version.txt must not be uploaded after decompiled.zip failure" || return 1
    fi
    if grep -Fq -- "key.pem" "$LAST_AWS_LOG"; then
        fail "key.pem must not be uploaded after decompiled.zip failure" || return 1
    fi
    local last_call
    last_call=$(tail -n 1 "$LAST_CALLS_FILE")
    if [ "$last_call" != $'CALL\ts3\tcp\t./decompiled.zip\ts3://bluearchive/com.nexon.bluearchive/1.96.484093/decompiled.zip' ]; then
        fail "expected last aws call to be decompiled.zip, got: $last_call" || return 1
    fi
}

case_invalid_version_exits_2_without_aws_call() {
    local bad_version
    for bad_version in "error code: 522" "196" $'1.96.484093\n' "../bad" ""; do
        setup_case_dir
        TEST_AWS_FAIL_ON="" run_upload "com.nexon.bluearchive" "$bad_version" "./offset.txt"
        assert_rc_eq 2 || return 1
        assert_no_aws_calls || return 1
        if [ -e "$LAST_CASE_DIR/version.txt" ]; then
            fail "version.txt must not be created on invalid version" || return 1
        fi
    done
}

case_missing_files_exits_2() {
    setup_case_dir
    TEST_AWS_FAIL_ON="" run_upload "com.nexon.bluearchive" "1.96.484093"
    assert_rc_eq 2 || return 1
    assert_no_aws_calls || return 1
}

case_invalid_package_exits_2_without_aws_call() {
    local bad_pkg
    for bad_pkg in "" "../bad" "a/b" "com.nexon bluearchive" "." ".."; do
        setup_case_dir
        TEST_AWS_FAIL_ON="" run_upload "$bad_pkg" "1.96.484093" "./offset.txt"
        assert_rc_eq 2 || return 1
        assert_no_aws_calls || return 1
        if [ -e "$LAST_CASE_DIR/version.txt" ]; then
            fail "version.txt must not be created on invalid package" || return 1
        fi
    done
}

case_nonexistent_file_exits_2_without_aws_call() {
    setup_case_dir
    TEST_AWS_FAIL_ON="" run_upload "com.nexon.bluearchive" "1.96.484093" "./does-not-exist.zip"
    assert_rc_eq 2 || return 1
    assert_no_aws_calls || return 1
    if [ -e "$LAST_CASE_DIR/version.txt" ]; then
        fail "version.txt must not be created when file is missing" || return 1
    fi

    setup_case_dir
    TEST_AWS_FAIL_ON="" run_upload "com.nexon.bluearchive" "1.96.484093" "./offset.txt" "./does-not-exist.zip"
    assert_rc_eq 2 || return 1
    assert_no_aws_calls || return 1
    if [ -e "$LAST_CASE_DIR/version.txt" ]; then
        fail "version.txt must not be created when second file is missing" || return 1
    fi

    setup_case_dir
    TEST_AWS_FAIL_ON="" run_upload "com.nexon.bluearchive" "1.96.484093" "./offset.txt" ""
    assert_rc_eq 2 || return 1
    assert_no_aws_calls || return 1
    if [ -e "$LAST_CASE_DIR/version.txt" ]; then
        fail "version.txt must not be created when empty file argument is given" || return 1
    fi
}

case_files_with_spaces_upload_before_version_txt() {
    setup_case_dir
    mkdir -p "$LAST_CASE_DIR/sub dir"
    printf 'spaced payload' > "$LAST_CASE_DIR/sub dir/my asset file.txt"

    TEST_AWS_FAIL_ON="" run_upload \
        "com.nexon.bluearchive" \
        "1.96.484093" \
        "./offset.txt" \
        "./sub dir/my asset file.txt"

    assert_rc_eq 0 || return 1
    assert_call_count 3 || return 1
    assert_calls_match_expected <<'EOF' || return 1
CALL	s3	cp	./offset.txt	s3://bluearchive/com.nexon.bluearchive/1.96.484093/offset.txt
CALL	s3	cp	./sub dir/my asset file.txt	s3://bluearchive/com.nexon.bluearchive/1.96.484093/my asset file.txt
CALL	s3	cp	./version.txt	s3://bluearchive/com.nexon.bluearchive/version.txt
EOF
    assert_version_content_exact "1.96.484093" || return 1
}

run_case "global_uploads_files_then_version_last_without_newline" case_global_uploads_files_then_version_last_without_newline
run_case "japan_uploads_game_main_config_and_version_last" case_japan_uploads_game_main_config_and_version_last
run_case "failure_on_decompiled_zip_stops_before_version_txt" case_failure_on_decompiled_zip_stops_before_version_txt
run_case "invalid_version_exits_2_without_aws_call" case_invalid_version_exits_2_without_aws_call
run_case "missing_files_exits_2" case_missing_files_exits_2
run_case "invalid_package_exits_2_without_aws_call" case_invalid_package_exits_2_without_aws_call
run_case "nonexistent_file_exits_2_without_aws_call" case_nonexistent_file_exits_2_without_aws_call
run_case "files_with_spaces_upload_before_version_txt" case_files_with_spaces_upload_before_version_txt

printf 'Summary: %d passed, %d failed\n' "$PASS_COUNT" "$FAIL_COUNT"
[ "$FAIL_COUNT" -eq 0 ]
