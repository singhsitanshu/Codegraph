#!/bin/bash
# Copy the current source of some folders, never any .env file or ignored file.
# Usage: snapshot-source.sh DESTINATION FOLDER...
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
destination="$1"
shift

mkdir -p "$destination"
cd "$root"
git ls-files -co --exclude-standard -z -- "$@" ':!**/.env*' |
    while IFS= read -r -d '' path; do
        # Git still lists tracked files that were deleted from the working tree.
        if [ -e "$path" ]; then printf '%s\0' "$path"; fi
    done |
    COPYFILE_DISABLE=1 tar -cf - --null -T - | tar -xf - -C "$destination"

if [ -n "$(find "$destination" -name '.env*' -print -quit)" ]; then
    echo "The source snapshot contains an .env file" >&2
    exit 1
fi
