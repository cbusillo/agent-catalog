#!/bin/bash
set -euo pipefail

build=${1:?Expected a PyCharm build number}
work=${2:?Expected the staging folder the inspector made for this install}
if [[ ! $build =~ ^[0-9]+(\.[0-9]+)+$ || $work != /* ]]; then
    echo "Expected a numeric build number and an absolute staging folder." >&2
    exit 1
fi

case "$(uname -sm)" in
    'Darwin arm64') platform=macM1 archive=PyCharm.dmg check=(shasum -a 256 -c -) ;;
    'Darwin x86_64') platform=mac archive=PyCharm.dmg check=(shasum -a 256 -c -) ;;
    'Linux aarch64') platform=linuxARM64 archive=PyCharm.tar.gz check=(sha256sum -c -) ;;
    'Linux x86_64') platform=linux archive=PyCharm.tar.gz check=(sha256sum -c -) ;;
    *) echo "The pinned PyCharm installer knows macOS and Linux on arm64 and x86-64, not $(uname -sm)." >&2; exit 1 ;;
esac

cd "$work"

download=(curl --fail --silent --show-error --location --retry 2 --connect-timeout 30 --speed-limit 1024 --speed-time 60
    --proto '=https' --proto-redir '=https')
"${download[@]}" "https://data.services.jetbrains.com/products/releases?code=PCP&type=release,rc&build=$build" -o release.json
artifact=$(jq -ce --arg build "$build" --arg platform "$platform" '.PCP[] | select(.build == $build) | .downloads[$platform] // empty' release.json) ||
    { echo "JetBrains did not list PyCharm $build for $platform." >&2; exit 1; }
url=$(jq -er '.link' <<<"$artifact")
checksum_url=$(jq -er '.checksumLink' <<<"$artifact")
"${download[@]}" "$checksum_url" -o vendor.sha256
"${download[@]}" "$url" -o "$archive"
read -r checksum _ <vendor.sha256
printf '%s  %s\n' "$checksum" "$archive" | "${check[@]}" >&2

if [[ $archive == *.tar.gz ]]; then
    mkdir PyCharm
    tar -xzf "$archive" -C PyCharm --strip-components=1 --no-same-owner
    exit
fi

mkdir mount
trap 'hdiutil detach "$work/mount" >/dev/null || true' EXIT
hdiutil attach -readonly -nobrowse -mountpoint "$work/mount" "$archive" >/dev/null
ditto mount/PyCharm.app PyCharm.app
