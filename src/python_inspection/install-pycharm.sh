#!/bin/bash
set -euo pipefail

build=${1:?Expected a PyCharm build number}
app=${2:?Expected an absolute destination for the app}
if [[ ! $build =~ ^[0-9]+(\.[0-9]+)+$ || $app != /*.app ]]; then
    echo "Expected a numeric build number and an absolute .app path." >&2
    exit 1
fi

check_app() {
    if [[ ! -x $1/Contents/bin/inspect.sh ]] ||
        ! jq -e --arg build "$2" '.productCode == "PY" and .buildNumber == $build' "$1/Contents/Resources/product-info.json" >/dev/null; then
        echo "Expected an inspectable PyCharm build $2 at $1." >&2
        return 1
    fi
}

if [[ ${3:-} == --retire-others ]]; then
    if [[ ! $app -ef "$PWD/ides/$build/PyCharm.app" || -L $PWD/ides || -L ${app%/*} || -L $app || -L $PWD/runs ]]; then
        echo "Leaving earlier builds in place because the selected cache paths are not local to this inspection home."
        exit 0
    fi
    check_app "$app" "$build"
    for previous in "$PWD"/ides/*/PyCharm.app; do
        directory=${previous%/*}
        number=${directory##*/}
        [[ $number != "$build" && $number =~ ^[0-9]+(\.[0-9]+)+$ && ! -L $directory && ! -L $previous ]] || continue
        check_app "$previous" "$number" 2>/dev/null || continue
        # A later inspection removes unlocked folders in runs even if removal is interrupted after the rename.
        mkdir -p runs
        retired=$(mktemp -d "$PWD/runs/retired.XXXXXX")
        # The marker the inspector names lets a later sweep remove the folder if this removal is interrupted.
        touch "$retired/${4:?Expected the folder marker of the inspector}"
        mv "$previous" "$retired/"
        rm -r "$retired"
        # Finder leaves .DS_Store in a folder it has shown, which would keep the emptied build folder.
        if [[ -f $directory/.DS_Store && ! -L $directory/.DS_Store ]]; then rm "$directory/.DS_Store"; fi
        rmdir "$directory" 2>/dev/null || true
        echo "retired PyCharm build $number"
    done
    exit 0
fi

work="$PWD/.pycharm-install"
cleanup() (
    [[ -e $work || -L $work ]] || return 0
    [[ -d $work && ! -L $work && $(stat -f %d "$work") == "$(stat -f %d "${work%/*}")" ]] ||
        { echo "Unexpected staging path: $work" >&2; return 1; }
    shopt -s dotglob nullglob
    for part in "$work"/*; do
        case "${part##*/}" in
            release.json|vendor.sha256|PyCharm.dmg|.DS_Store) [[ -f $part && ! -L $part ]] && continue ;;
            PyCharm.app|mount) [[ -d $part && ! -L $part ]] && continue ;;
        esac
        echo "Unexpected item in PyCharm staging: $part" >&2; return 1
    done
    if [[ -e $work/mount || -L $work/mount ]]; then
        if ! rmdir "$work/mount" 2>/dev/null; then
            hdiutil info -plist | plutil -convert json -o - - | jq -e --arg work "$work" \
                'any(.images[]; ."image-path" == ($work + "/PyCharm.dmg") and any(."system-entities"[]; ."mount-point" == ($work + "/mount")))' >/dev/null ||
                { echo "Unrecognized mount or content at $work/mount." >&2; return 1; }
            hdiutil detach "$work/mount" >&2 || return 1
            if [[ -e $work/mount ]]; then rmdir "$work/mount" || return 1; fi
        fi
    fi
    rm -rx "$work"
)
cleanup
if [[ -e $app || -L $app ]]; then
    check_app "$app" "$build"
    exit 0
fi

case "$(uname -sm)" in
    'Darwin arm64') platform=macM1 ;;
    'Darwin x86_64') platform=mac ;;
    *) echo "The pinned PyCharm installer requires macOS." >&2; exit 1 ;;
esac

parent=$(dirname "$app")
mkdir -p "$parent"
mkdir -m 700 "$work"
trap 'cleanup || exit 1' EXIT
trap 'exit 1' HUP INT TERM
cd "$work"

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
check_app "$work/PyCharm.app" "$build"
mv PyCharm.app "$app"
