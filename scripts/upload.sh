#!/bin/bash
set -euo pipefail

VERSION_REGEX='^[0-9]+(\.[0-9]+)+$'

if [ "$#" -lt 3 ]; then
    echo "Usage: $0 <package> <version> <file>..." >&2
    exit 2
fi

package_name=$1
version=$2
shift 2

if [ -z "$package_name" ] || [[ "$package_name" == */* || "$package_name" == *[[:space:]]* || "$package_name" == "." || "$package_name" == ".." ]]; then
    sanitized="${package_name//$'\r'/ }"
    sanitized="${sanitized//$'\n'/ }"
    sanitized="${sanitized:0:200}"
    echo "::error title=Invalid Package::Invalid package name for upload: ${sanitized}" >&2
    exit 2
fi

if [[ ! "$version" =~ $VERSION_REGEX ]]; then
    sanitized="${version//$'\r'/ }"
    sanitized="${sanitized//$'\n'/ }"
    sanitized="${sanitized:0:200}"
    echo "::error title=Invalid Version::Invalid game version for upload: ${sanitized}" >&2
    exit 2
fi

for file in "$@"; do
    if [ -z "$file" ] || [ ! -f "$file" ]; then
        sanitized="${file//$'\r'/ }"
        sanitized="${sanitized//$'\n'/ }"
        sanitized="${sanitized:0:200}"
        echo "::error title=Missing File::Upload file not found: ${sanitized}" >&2
        exit 2
    fi
done

for file in "$@"; do
    name=$(basename -- "$file")
    aws s3 cp "$file" "s3://bluearchive/${package_name}/${version}/${name}"
done

printf '%s' "$version" > ./version.txt
aws s3 cp ./version.txt "s3://bluearchive/${package_name}/version.txt"
