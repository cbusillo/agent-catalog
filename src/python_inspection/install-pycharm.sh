#!/bin/bash
set -euo pipefail

build=${1:?Expected a PyCharm build number}
work=${2:?Expected the staging folder the inspector made for this install}
record=${3:?Expected the file name to record the attached disk image in}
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
own_image_attached() {
    local listed
    listed=$(hdiutil info -plist | plutil -convert json -o - -) || return 2
    jq -e --arg image "$(pwd -P)/PyCharm.dmg" --arg device "$1" \
        'any(.images[]; ."image-path" == $image and any(."system-entities"[]; ."dev-entry" == $device))' <<<"$listed" >/dev/null
}
detach_own_image() {
    [[ -f $record ]] || return 0
    local device attached=0
    device=$(<"$record")
    [[ -n $device ]] || { echo "The disk image record names no device, so the image was not detached." >&2; return 1; }
    own_image_attached "$device" || attached=$?
    case $attached in
        0) hdiutil detach "$device" >&2 && rm "$record" ;;
        1) rm "$record" ;;
        *) echo "hdiutil info could not be read, so the disk image $device was not detached." >&2; return 1 ;;
    esac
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
hdiutil attach -readonly -nobrowse -mountpoint "$work/mount" -plist PyCharm.dmg |
    plutil -convert json -o - - | jq -er '[."system-entities"[]."dev-entry"] | min_by(length)' >"$record"
ditto mount/PyCharm.app PyCharm.app
