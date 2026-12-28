#!/bin/bash
# Freeze the backend into desktop/build/resources/{backend,tiktoken}.
#
#   resources/backend/codegraph-backend   executable (backend/desktop_main.py)
#   resources/backend/_internal/          its Python runtime and packages
#   resources/tiktoken/                   encodings, so nothing is fetched at run time
#
# Needs an Apple Silicon Python 3.13 that is not from conda; set
# CODEGRAPH_PYTHON to choose one. Everything it writes is in desktop/build.
set -euo pipefail

desktop="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
root="$(dirname "$desktop")"
build="$desktop/build"

if [ "${1-}" != --clean-env ]; then
    # Start again without the caller's variables, settings or credentials.
    mkdir -p "$build"
    scratch="$(mktemp -d "$build/backend.XXXXXX")"
    trap 'rm -rf "$scratch"' EXIT
    mkdir "$scratch/home" "$scratch/tmp"
    env -i HOME="$scratch/home" TMPDIR="$scratch/tmp" LANG=en_US.UTF-8 \
        PATH=/usr/bin:/bin:/usr/sbin:/sbin \
        CODEGRAPH_PYTHON="${CODEGRAPH_PYTHON:-/Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13}" \
        /bin/bash "$desktop/prepare-backend.sh" --clean-env "$scratch"
    exit
fi

scratch="$2"
source="$scratch/source"
venv="$scratch/venv"
stage="$scratch/dist"
resources="$build/resources"

"$CODEGRAPH_PYTHON" -I -c '
import platform, sys
from pathlib import Path
assert sys.version_info[:2] == (3, 13), "Python 3.13 is required"
assert platform.machine() == "arm64", "an Apple Silicon Python is required"
assert not (Path(sys.base_prefix) / "conda-meta").exists(), "conda Python is not supported"
'

/bin/bash "$desktop/snapshot-source.sh" "$source" backend
[ -f "$source/backend/desktop_main.py" ] || { echo "backend/desktop_main.py is missing" >&2; exit 1; }

echo "==> Installing build dependencies"
"$CODEGRAPH_PYTHON" -I -m venv "$venv"
python="$venv/bin/python"
# pip would pick packages for this Mac's macOS, which can be too new for others.
minimum="$(plutil -extract LSMinimumSystemVersion raw "$desktop/Info.plist")"
"$python" -I -m pip --isolated download --quiet --disable-pip-version-check --no-input \
    --only-binary :all: --platform "macosx_${minimum//./_}_arm64" --python-version 3.13 \
    --cache-dir "$build/cache/pip" --dest "$scratch/wheels" \
    -r "$source/backend/requirements.txt" \
    pyinstaller==6.22.3 pyinstaller-hooks-contrib==2026.11
"$python" -I -m pip --isolated install --quiet --disable-pip-version-check --no-input \
    --no-index --find-links "$scratch/wheels" \
    -r "$source/backend/requirements.txt" pyinstaller
"$python" -I -m pip --isolated freeze --disable-pip-version-check > "$build/backend-packages.txt"

echo "==> Caching token encodings"
# tiktoken checks each download against the hash it ships with.
mkdir "$scratch/tiktoken"
TIKTOKEN_CACHE_DIR="$scratch/tiktoken" "$python" -I -c '
import tiktoken
for name in ("o200k_base", "cl100k_base"):
    tiktoken.get_encoding(name)
'

echo "==> Freezing the backend"
CODEGRAPH_SOURCE="$source/backend" PYINSTALLER_CONFIG_DIR="$scratch/pyinstaller" \
    PYTHONPATH="$source/backend" PYTHONSAFEPATH=1 PYTHONDONTWRITEBYTECODE=1 \
    "$python" -m PyInstaller --noconfirm --clean --log-level WARN \
    --distpath "$stage" --workpath "$scratch/work" "$desktop/codegraph-backend.spec"

# PyInstaller leaves the framework around the Python library unsealed.
codesign --force --sign - "$stage/backend/_internal/Python.framework"

echo "==> Checking the frozen backend"
# The check program runs against a copy of the same frozen files, so it is
# never part of what ships.
mkdir "$scratch/check"
cp -Rc "$stage/backend" "$scratch/tiktoken" "$scratch/check/"
cp "$scratch/work/codegraph-backend/codegraph-check" "$scratch/check/backend/"
# No source tree, build Python, database, model server or internet access.
cat > "$scratch/check.sb" <<'SB'
(version 1)
(allow default)
(deny file-read-data (subpath (param "BACKEND")) (subpath (param "SOURCE"))
    (subpath (param "VENV")) (subpath "/Library/Frameworks/Python.framework"))
(deny network-outbound (remote ip))
(allow network-outbound (remote ip "localhost:*"))
(deny network-outbound (remote ip "localhost:7687") (remote ip "localhost:7474")
    (remote ip "localhost:8000") (remote ip "localhost:11434"))
SB
frozen() {
    (cd "$scratch/home" && /usr/bin/sandbox-exec -f "$scratch/check.sb" \
        -D BACKEND="$root/backend" -D SOURCE="$source" -D VENV="$venv" \
        "$scratch/check/backend/$1" "${@:2}")
}
frozen codegraph-check
frozen codegraph-backend pairing --help > /dev/null
# Without the app's secret the real program must stop before starting anything.
if refusal="$(frozen codegraph-backend serve --resources "$scratch/check" \
    --data "$scratch/check/data" --port 48999 2>&1 < /dev/null)" ||
    [[ "$refusal" != *"valid session secret"* ]]; then
    printf 'Unexpected backend start:\n%s\n' "$refusal" >&2
    exit 1
fi

find "$stage" -type f -print0 | while IFS= read -r -d '' file; do
    case "$(file -b "$file")" in Mach-O*) ;; *) continue ;; esac
    needs="$(vtool -show-build "$file" | awk '$1 == "minos" || $1 == "version" { print $2; exit }')"
    if [ "$(lipo -archs "$file")" != arm64 ] || [ -z "$needs" ] ||
        [ "$(printf '%s\n' "$needs" "$minimum" | sort -V | tail -1)" != "$minimum" ]; then
        echo "Not built for arm64 and macOS $minimum: $file (needs ${needs:-unknown})" >&2
        exit 1
    fi
    codesign --verify --strict "$file"
done

# Nothing personal or left over from development may ship.
unwanted="$(find "$stage" "$scratch/tiktoken" \( -name '.env*' -o -name '*.sqlite*' \
    -o -name '*.log' -o -name '*.token' -o -name codegraph-check \) -print)"
[ -z "$unwanted" ] || { printf 'Unexpected files:\n%s\n' "$unwanted" >&2; exit 1; }
if grep -rlF -e "$root" "$stage"; then
    echo "The files above contain this computer's source path" >&2
    exit 1
fi

mkdir -p "$resources"
rm -rf "$resources/backend" "$resources/tiktoken"
mv "$stage/backend" "$scratch/tiktoken" "$resources/"
echo "==> Backend ready: $resources/backend/codegraph-backend"
