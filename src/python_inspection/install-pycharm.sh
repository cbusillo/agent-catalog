#!/bin/bash
set -euo pipefail

build=${1:?Expected a PyCharm build number}
work=${2:?Expected the staging folder the inspector made for this install}
if [[ ! $build =~ ^[0-9]+(\.[0-9]+)+$ || $work != /* ]]; then
    echo "Expected a numeric build number and an absolute staging folder." >&2
    exit 1
fi

case "$(uname -sm)" in
    'Darwin arm64') platform=macM1 ;;
    'Darwin x86_64') platform=mac ;;
    *) echo "The pinned PyCharm installer requires macOS." >&2; exit 1 ;;
esac

cd "$work"
detach_own_image() {
    if [[ -d mount && $(stat -f %d mount) != "$(stat -f %d .)" ]]; then
        hdiutil detach mount >&2
    fi
}
trap 'detach_own_image || exit 1' EXIT
trap 'exit 1' HUP INT TERM

download=(curl --fail --silent --show-error --location --retry 2 --connect-timeout 30 --speed-limit 1024 --speed-time 60
    --proto '=https' --proto-redir '=https')
"${download[@]}" "https://data.services.jetbrains.com/products/releases?code=PCP&type=release,rc&build=$build" -o release.json
artifact=$(jq -ce --arg build "$build" --arg platform "$platform" '.PCP[] | select(.build == $build) | .downloads[$platform] // empty' release.json) ||
    { echo "JetBrains did not list PyCharm $build for $platform." >&2; exit 1; }
url=$(jq -er '.link' <<<"$artifact")
checksum_url=$(jq -er '.checksumLink' <<<"$artifact")
"${download[@]}" "$checksum_url" -o vendor.sha256
"${download[@]}" "$url" -o PyCharm.dmg
read -r checksum _ <vendor.sha256
printf '%s  PyCharm.dmg\n' "$checksum" | shasum -a 256 -c - >&2

mkdir mount
hdiutil attach -readonly -nobrowse -mountpoint "$work/mount" PyCharm.dmg >&2
ditto mount/PyCharm.app PyCharm.app
