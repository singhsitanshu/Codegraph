#!/bin/bash
# Stage Neo4j Community, Graph Data Science and a Java runtime for the macOS app.
#
#     desktop/prepare-neo4j.sh
#
# Writes desktop/build/resources/neo4j and desktop/build/resources/jre. Only this
# script needs the network, and only until desktop/build/downloads holds both
# archives. Every archive is checked against a checksum pinned here:
#   - Neo4j:   dist.neo4j.org/neo4j-community-<version>-unix.tar.gz.sha256
#   - GDS:     the digest of the jar in the GitHub release neo4j/graph-data-science.
#              Neo4j ships that same jar in products/, so it is not downloaded.
#   - Temurin: api.adoptium.net/v3/assets/latest/25/hotspot (jre, mac, aarch64)
set -euo pipefail

NEO4J_VERSION=2026.07.1
NEO4J_URL="https://dist.neo4j.org/neo4j-community-$NEO4J_VERSION-unix.tar.gz"
NEO4J_SHA256=fbb3a11705cdbc87953242e3667dad37cd39f8d1e1168faa642c01a2fd1d144d

GDS_VERSION=2026.07.0
GDS_SHA256=fb21c5ddff545deda7ae3f3447834eebfa9e68f21790aea4fdff408710a48960

JRE_VERSION=25.0.5.1+2
JRE_URL="https://github.com/adoptium/temurin25-binaries/releases/download/jdk-25.0.5.1%2B2/OpenJDK25U-jre_aarch64_mac_hotspot_25.0.5.1_2.tar.gz"
JRE_SHA256=70adbb3ce5cf924c8b60dd84272fdd5fba6d021014aa0c1f5cf66a198bd270c5
JRE_TEAM=JCDTMS22B4 # Eclipse Foundation, Inc.

BUILD="$(cd "$(dirname "$0")" && pwd)/build"
DOWNLOADS="$BUILD/downloads"
RESOURCES="$BUILD/resources"

check() { # file sha256
    echo "$2  $1" | shasum -a 256 --check --status
}

fetch() { # url sha256: prints the path of the verified file
    local file="$DOWNLOADS/${1##*/}"
    if ! { [ -f "$file" ] && check "$file" "$2"; }; then
        curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
            --output "$file.part" "$1"
        check "$file.part" "$2" || {
            rm -f "$file.part"
            echo "Checksum mismatch: $1" >&2
            return 1
        }
        mv "$file.part" "$file"
    fi
    echo "$file"
}

if [ "$(uname -sm)" != "Darwin arm64" ]; then
    echo "This stages Apple Silicon binaries and must run on an Apple Silicon Mac." >&2
    exit 1
fi

mkdir -p "$DOWNLOADS" "$RESOURCES"
staging="$(mktemp -d "$BUILD/neo4j-staging.XXXXXX")"
trap 'chmod -R u+w "$staging"; rm -rf "$staging"' EXIT
mkdir "$staging/neo4j" "$staging/jdk"

neo4j_archive="$(fetch "$NEO4J_URL" "$NEO4J_SHA256")"
jre_archive="$(fetch "$JRE_URL" "$JRE_SHA256")"

tar -xzf "$neo4j_archive" -C "$staging/neo4j" --strip-components 1
gds_jar="neo4j-graph-data-science-$GDS_VERSION.jar"
check "$staging/neo4j/products/$gds_jar" "$GDS_SHA256" || {
    echo "Unexpected Graph Data Science jar in the Neo4j archive" >&2
    exit 1
}
mv "$staging/neo4j/products/$gds_jar" "$staging/neo4j/plugins/"
mkdir "$staging/neo4j/licenses/graph-data-science"
# The jar holds two files named LICENSE.txt; printing them keeps both.
for text in LICENSE.txt LICENSES.txt NOTICE.txt; do
    unzip -p "$staging/neo4j/plugins/$gds_jar" "$text" \
        > "$staging/neo4j/licenses/graph-data-science/$text"
done
# backend/desktop_neo4j.py starts Java itself and keeps everything writable in
# the user's data folder, so the scripts, settings and empty folders are not used.
(cd "$staging/neo4j" && rm -rf bin certificates conf data import labs logs products run)

tar -xzf "$jre_archive" -C "$staging/jdk" --strip-components 1
mv "$staging/jdk/Contents/Home" "$staging/jre"
codesign --verify --strict -R="anchor apple generic and certificate leaf[subject.OU] = \"$JRE_TEAM\"" \
    "$staging/jre/bin/java"

cat > "$staging/neo4j/BUNDLED_SOFTWARE.txt" <<NOTICE
This app contains these unmodified programs. Unused files were left out.

Neo4j Community Edition $NEO4J_VERSION
  License: GPL-3.0, see LICENSE.txt and ThirdPartyLicenses.txt
  Binary:  $NEO4J_URL
  SHA-256: $NEO4J_SHA256
  Source:  https://github.com/neo4j/neo4j (tag $NEO4J_VERSION)

Neo4j Graph Data Science $GDS_VERSION
  License: see licenses/graph-data-science. NOTICE.txt says GPL-3.0, but this
           prebuilt jar also contains a Neo4j agreement that forbids distribution.
           Settle this with Neo4j before giving this app to anyone else.
  Binary:  plugins/$gds_jar, as shipped with Neo4j
  SHA-256: $GDS_SHA256
  Source:  https://github.com/neo4j/graph-data-science (tag $GDS_VERSION)

Eclipse Temurin JRE $JRE_VERSION
  License: GPL-2.0 with the Classpath Exception, see NOTICE and legal/ in jre
  Binary:  $JRE_URL
  SHA-256: $JRE_SHA256
  Source:  https://github.com/adoptium/jdk25u (tag jdk-$JRE_VERSION)
NOTICE

for part in neo4j jre; do
    rm -rf "${RESOURCES:?}/$part"
    mv "$staging/$part" "$RESOURCES/$part"
done
"$RESOURCES/jre/bin/java" -version
du -sh "$RESOURCES/neo4j" "$RESOURCES/jre"
