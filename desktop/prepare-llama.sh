#!/bin/bash
# Stage llama-server and the embedding model for CodeGraph.app (Apple Silicon).
#
#   desktop/prepare-llama.sh
#
# Writes desktop/build/resources/llama and desktop/build/resources/models from
# pinned downloads, which are kept in desktop/build/downloads and checked on
# every run. The result does not depend on where it is stored.
set -euo pipefail

# The build of the commit that llama.cpp released as v1.2.0.
LLAMA_BUILD=b13368
LLAMA_SHA256=615d610946ca893197d29d6fe4fced29db4a65aafc06c6883617902cdf8b066c
LLAMA_ARCHIVE="llama-$LLAMA_BUILD-bin-macos-arm64.tar.gz"
LLAMA_URL="https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_BUILD/$LLAMA_ARCHIVE"

MODEL_REVISION=370f27d7550e0def9b39c1f16d3fbaa13aa67728
MODEL_SHA256=06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439
MODEL_FILE=Qwen3-Embedding-0.6B-Q8_0.gguf
MODEL_REPO=https://huggingface.co/Qwen/Qwen3-Embedding-0.6B-GGUF

# The model's repository names its license but has no copy of it.
APACHE_SHA256=cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30
APACHE_URL=https://www.apache.org/licenses/LICENSE-2.0.txt

# llama-server and every library it links, under the names it loads them by.
LLAMA_FILES=(
  llama-server
  libllama-server-impl.dylib
  libllama-common.1.dylib
  libmtmd.1.dylib
  libllama.1.dylib
  libggml.1.dylib
  libggml-base.1.dylib
  libggml-cpu.1.dylib
  libggml-blas.1.dylib
  libggml-metal.1.dylib
  libggml-rpc.1.dylib
)

if [[ "$(uname -sm)" != "Darwin arm64" ]]; then
  echo "This needs macOS on Apple Silicon." >&2
  exit 1
fi

build="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/build"
downloads="$build/downloads"
resources="$build/resources"
mkdir -p "$downloads" "$resources"
staging="$(mktemp -d "$build/llama-staging.XXXXXX")"
trap 'rm -rf "${staging:?}"' EXIT

matches() {
  [[ -f "$1" ]] && echo "$2  $1" | shasum -a 256 --check --status
}

# fetch FILE URL SHA256: download FILE unless a verified copy is there.
fetch() {
  local file="$downloads/$1"
  matches "$file" "$3" && return
  echo "Downloading $1"
  curl --fail --location --show-error --silent --retry 3 \
    --proto '=https' --proto-redir '=https' --output "$staging/download" "$2"
  if ! matches "$staging/download" "$3"; then
    echo "The checksum of $2 is wrong; nothing was changed." >&2
    exit 1
  fi
  mv -f "$staging/download" "$file"
}

fetch "$LLAMA_ARCHIVE" "$LLAMA_URL" "$LLAMA_SHA256"
fetch "$MODEL_FILE" "$MODEL_REPO/resolve/$MODEL_REVISION/$MODEL_FILE" "$MODEL_SHA256"
fetch Apache-2.0.txt "$APACHE_URL" "$APACHE_SHA256"

mkdir "$staging/unpacked" "$staging/llama" "$staging/models"
tar -xzf "$downloads/$LLAMA_ARCHIVE" -C "$staging/unpacked" --strip-components 1
for file in "${LLAMA_FILES[@]}"; do
  # Follows the version symlinks, so that only plain files are staged.
  cp -L "$staging/unpacked/$file" "$staging/llama/$file"
done
# The licenses of llama.cpp and of everything built into it.
env -i HOME="$staging" "$staging/unpacked/llama" licenses > "$staging/llama/LICENSES.txt"
for name in llama.cpp BoringSSL; do
  grep -q "^License for $name" "$staging/llama/LICENSES.txt"
done
echo "llama.cpp $LLAMA_BUILD, $LLAMA_URL" > "$staging/llama/VERSION.txt"

# A copy-on-write clone, so the model takes its space on disk once.
cp -c "$downloads/$MODEL_FILE" "$staging/models/qwen.gguf"
cp "$downloads/Apache-2.0.txt" "$staging/models/LICENSE.txt"
cat > "$staging/models/NOTICE.txt" <<NOTICE
qwen.gguf is $MODEL_FILE by the Qwen team, unmodified,
under the Apache License 2.0 (see LICENSE.txt).
Source: $MODEL_REPO, revision $MODEL_REVISION
SHA-256: $MODEL_SHA256
NOTICE

# Fails here if a library is missing from LLAMA_FILES.
env -i HOME="$staging" "$staging/llama/llama-server" --version

for name in llama models; do
  rm -rf "${resources:?}/$name"
  mv "$staging/$name" "$resources/$name"
done
echo "Staged $resources/llama and $resources/models"
