#!/bin/bash
set -euo pipefail

package_name=${1:?package_name is required}
force_update=${2:-false}
BLACKLISTED_VERSIONS=${3:-""}
VERSION_BASE_URL=${VERSION_BASE_URL:-https://ba.pokeguy.dev}
VERSION_REGEX='^[0-9]+(\.[0-9]+)+$'

if [ ! -f output.json ]; then
    echo "APK version not found. Skipping..."
    echo "skip=true" >> "$GITHUB_OUTPUT"
    exit 0
fi

jq_rc=0
latest_version=$(jq -jr 'if type == "array" and (.[0] | type) == "object" then (.[0].version // "") else "" end' output.json) || jq_rc=$?
if [ "$jq_rc" -ne 0 ]; then
    echo "::error title=Missing APK Version::Crawler returned no version (failed to parse output.json, jq exit ${jq_rc})"
    exit 1
fi
if [ -z "$latest_version" ]; then
    echo "::error title=Missing APK Version::Crawler returned no version"
    exit 1
fi

if [[ ! "$latest_version" =~ $VERSION_REGEX ]]; then
    sanitized="${latest_version//$'\r'/ }"
    sanitized="${sanitized//$'\n'/ }"
    sanitized="${sanitized:0:200}"
    echo "::error title=Invalid APK Version::Crawler returned invalid version: ${sanitized}"
    exit 1
fi

echo "version=$latest_version" >> "$GITHUB_OUTPUT"
echo "::notice title=Latest APK Version::$latest_version"

if [ "$force_update" = "true" ]; then
    echo "Skipping version check. Force update"
    echo "skip=false" >> "$GITHUB_OUTPUT"
    exit 0
fi

tmp_body=$(mktemp)
trap 'rm -f "$tmp_body"' EXIT

version_url="${VERSION_BASE_URL%/}/${package_name}/version.txt"
curl_rc=0
http_code=$(curl -sS --fail --location --retry 3 --retry-all-errors \
    --connect-timeout 15 --max-time 60 \
    -o "$tmp_body" -w '%{http_code}' \
    "$version_url") || curl_rc=$?

if [ "$curl_rc" -eq 0 ] && [ "$http_code" = "200" ]; then
    current_version=$(cat "$tmp_body")
    while [[ "$current_version" == *$'\r' || "$current_version" == *$'\n' ]]; do
        current_version="${current_version%$'\r'}"
        current_version="${current_version%$'\n'}"
    done

    if [[ ! "$current_version" =~ $VERSION_REGEX ]]; then
        sanitized="${current_version//$'\r'/ }"
        sanitized="${sanitized//$'\n'/ }"
        sanitized="${sanitized:0:200}"
        echo "::error title=Invalid Published Version::Published version at ${version_url} is invalid: ${sanitized}"
        exit 1
    fi

    if [ "$current_version" = "$latest_version" ]; then
        echo "No update needed. Skipping..."
        echo "skip=true" >> "$GITHUB_OUTPUT"
        exit 0
    fi
elif [ "$http_code" = "404" ] && { [ "$curl_rc" -eq 0 ] || [ "$curl_rc" -eq 22 ]; }; then
    echo "No published version found (HTTP 404). Proceeding as new version..."
else
    echo "::error title=Version Check Failed::Failed to fetch ${version_url} (curl exit ${curl_rc}, HTTP ${http_code})"
    exit 1
fi

if [ -z "$BLACKLISTED_VERSIONS" ]; then
    echo "No blacklisted versions provided."
    echo "skip=false" >> "$GITHUB_OUTPUT"
    exit 0
fi

for version in ${BLACKLISTED_VERSIONS//,/ }
do
    if [ "$latest_version" = "$version" ]; then
        echo "Latest version $latest_version is blacklisted. Skipping..."
        echo "skip=true" >> "$GITHUB_OUTPUT"
        exit 0
    fi
done

echo "skip=false" >> "$GITHUB_OUTPUT"
