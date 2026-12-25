#!/bin/bash
set -euo pipefail

package_name=${1:?package_name required}
force_update=${2:-false}
BLACKLISTED_VERSIONS=${3:-}
version_re='^[0-9]+(\.[0-9]+)+$'
die() { echo "::error::$1"; exit 1; }
skip() { echo "$1"; echo "skip=true" >> "$GITHUB_OUTPUT"; exit 0; }

[[ -f output.json ]] || skip "APK version not found. Skipping..."

latest_version=$(jq -er '.[0].version | strings' output.json 2>/dev/null) || die "Failed to parse latest_version from output.json"
[[ "$latest_version" =~ $version_re ]] || die "Invalid latest_version: ${latest_version:-<empty>}"
echo "version=$latest_version" >> "$GITHUB_OUTPUT"
echo "::notice title=Latest APK Version::$latest_version"

if [[ "$force_update" = "true" ]]; then
    echo "skip=false" >> "$GITHUB_OUTPUT"
    exit 0
fi

IFS=', ' read -ra blacklisted <<< "$BLACKLISTED_VERSIONS"
for version in ${blacklisted[@]+"${blacklisted[@]}"}; do
    [[ "$latest_version" != "$version" ]] || skip "Latest version $latest_version is blacklisted. Skipping..."
done

tmp_file=$(mktemp)
trap 'rm -f "$tmp_file"' EXIT
http_code=$(curl -sS --retry 3 -o "$tmp_file" -w '%{http_code}' "https://ba.pokeguy.dev/$package_name/version.txt") || die "Failed to fetch current version for $package_name"
if [[ "$http_code" = "200" ]]; then
    current_version=$(<"$tmp_file")
    current_version=${current_version%$'\r'}
    [[ "$current_version" =~ $version_re ]] || die "Invalid current version: ${current_version:-<empty>}"
    if [[ "$current_version" = "$latest_version" ]]; then
        # The files are up, so the release chain can go on with what is not done yet.
        echo "published=true" >> "$GITHUB_OUTPUT"
        skip "No update needed. Skipping..."
    fi
elif [[ "$http_code" != "404" ]]; then
    die "Failed to fetch current version (HTTP $http_code)"
fi

echo "skip=false" >> "$GITHUB_OUTPUT"
