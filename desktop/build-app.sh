#!/bin/bash
# Build desktop/dist/CodeGraph.app for Apple Silicon, for use on this Mac.
#
# It is signed ad hoc, not notarized, and not meant for distribution. Needs the
# Xcode command line tools, Node with frontend/node_modules installed, and what
# the prepare-*.sh scripts name. Close CodeGraph before rebuilding it.
set -euo pipefail

desktop="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
root="$(dirname "$desktop")"
build="$desktop/build"
resources="$build/resources"
app="$desktop/dist/CodeGraph.app"

if [ "${1-}" != --clean-env ]; then
    # Start again without the caller's variables, settings or credentials.
    node="$(command -v node)" || { echo "Node is not installed" >&2; exit 1; }
    mkdir -p "$build"
    scratch="$(mktemp -d "$build/app.XXXXXX")"
    trap 'rm -rf "$scratch"' EXIT
    mkdir "$scratch/home" "$scratch/tmp"
    env -i HOME="$scratch/home" TMPDIR="$scratch/tmp" LANG=en_US.UTF-8 \
        PATH=/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin NODE="$node" \
        ${CODEGRAPH_PYTHON:+CODEGRAPH_PYTHON="$CODEGRAPH_PYTHON"} \
        /bin/bash "$desktop/build-app.sh" --clean-env "$scratch"
    exit
fi
scratch="$2"

/bin/bash "$desktop/prepare-backend.sh"
/bin/bash "$desktop/prepare-neo4j.sh"
/bin/bash "$desktop/prepare-llama.sh"

echo "==> Building the dashboard"
[ -d "$root/frontend/node_modules" ] || { echo "Install frontend/node_modules first" >&2; exit 1; }
/bin/bash "$desktop/snapshot-source.sh" "$scratch/source" frontend
ln -s "$root/frontend/node_modules" "$scratch/source/frontend/node_modules"
# The dashboard calls the address that the app serves it from.
port="$(sed -n 's/^let serverPort: UInt16 = \([0-9]*\)$/\1/p' "$desktop/CodeGraph.swift")"
[ -n "$port" ] || { echo "No serverPort in CodeGraph.swift" >&2; exit 1; }
(
    cd "$scratch/source/frontend"
    VITE_API_BASE="http://127.0.0.1:$port" "$NODE" node_modules/vite/bin/vite.js build \
        --configLoader runner --outDir "$scratch/web" --emptyOutDir
)
rm -rf "$resources/web"
mv "$scratch/web" "$resources/web"

echo "==> Assembling the app"
rm -rf "$app"
mkdir -p "$desktop/dist"
/bin/bash "$desktop/build-shell.sh" "$app"
mkdir -p "$app/Contents/Resources"
# Named one by one, so nothing else left in the build folder can ship.
for part in backend tiktoken neo4j jre llama models web; do
    [ -e "$resources/$part" ] || { echo "$part was not prepared" >&2; exit 1; }
    ditto --noextattr --norsrc --noqtn "$resources/$part" "$app/Contents/Resources/$part"
done

find "$app" -type l -print0 | while IFS= read -r -d '' link; do
    target="$(readlink "$link")"
    resolved="$(realpath "$link" 2>/dev/null)" || resolved=
    if [[ "$target" == /* || "$resolved" != "$app"/* ]]; then
        echo "This link leaves the app or is broken: $link -> $target" >&2
        exit 1
    fi
done
unwanted="$(find "$app" \( -name '.env*' -o -name .DS_Store -o -name '*.sqlite*' \) -print)"
[ -z "$unwanted" ] || { printf 'Unexpected files:\n%s\n' "$unwanted" >&2; exit 1; }

echo "==> Signing for this Mac"
# Programs in Resources are sealed as files, so each needs its own signature.
# Valid ones, such as the Java vendor's, are kept.
find "$app/Contents/Resources" -type f -print0 | while IFS= read -r -d '' file; do
    case "$(file -b "$file")" in Mach-O*) ;; *) continue ;; esac
    codesign --verify --strict "$file" 2>/dev/null || codesign --force --sign - "$file"
    codesign --verify --strict "$file"
done
codesign --force --sign - "$app"
codesign --verify --deep --strict --verbose=2 "$app"
du -sh "$app"
echo "==> Built $app"
