#!/usr/bin/env bash
# Reproducible local basemap for the reeldex web UI (Protomaps PMTiles, vector, OSM data).
# Downloads the pinned go-pmtiles CLI (sha256-verified), extracts from a Protomaps daily build:
#   world z0-7 + Germany z8-14, then merges both into one archive: $TILES_DIR/basemap.pmtiles.
# Download is ~3.7 GB; the final file ~3.7 GB. Safe to re-run (skips when the output exists;
# FORCE=1 rebuilds). Only touches $TILES_DIR.
#   TILES_DIR   required (same directory as REELDEX_TILES_DIR in deploy/dev/.env)
#   BUILD       Protomaps build date, default 20261107 (https://build.protomaps.com/)
#   DE_MAXZOOM  default 14 (z15 would be ~7.4 GB)
set -euo pipefail

TILES_DIR="${TILES_DIR:?set TILES_DIR (e.g. /srv/reeldex/tiles)}"
BUILD="${BUILD:-20261107}"
DE_MAXZOOM="${DE_MAXZOOM:-14}"
DE_BBOX="${DE_BBOX:-5.8,47.2,15.1,55.1}"
PM_VERSION=1.31.2
PM_SHA256=3ed7dbf4ec2e6dfe5e25b6f70d1ffc932729f93c86db353bf514dd71010a312f
PM_URL="https://github.com/protomaps/go-pmtiles/releases/download/v${PM_VERSION}/go-pmtiles_${PM_VERSION}_Linux_x86_64.tar.gz"
SRC="https://build.protomaps.com/${BUILD}.pmtiles"
OUT="$TILES_DIR/basemap.pmtiles"

mkdir -p "$TILES_DIR/bin" "$TILES_DIR/tmp"
PM="$TILES_DIR/bin/pmtiles-$PM_VERSION"

if [ ! -x "$PM" ]; then
    curl -fsSL -o "$TILES_DIR/bin/pm.tgz" "$PM_URL"
    echo "$PM_SHA256  $TILES_DIR/bin/pm.tgz" | sha256sum -c -
    tar -xzf "$TILES_DIR/bin/pm.tgz" -C "$TILES_DIR/bin" pmtiles
    mv "$TILES_DIR/bin/pmtiles" "$PM"
    rm -f "$TILES_DIR/bin/pm.tgz"
fi

if [ -f "$OUT" ] && [ "${FORCE:-0}" != 1 ]; then
    echo "$OUT exists; FORCE=1 to rebuild"
    exit 0
fi

T="$TILES_DIR/tmp"
rm -f "$T"/*.pmtiles
"$PM" extract "$SRC" "$T/world.pmtiles" --maxzoom=7
"$PM" extract "$SRC" "$T/de.pmtiles" --bbox="$DE_BBOX" --minzoom=8 --maxzoom="$DE_MAXZOOM"
"$PM" merge "$T/world.pmtiles" "$T/de.pmtiles" "$T/merged.pmtiles"
mv "$T/merged.pmtiles" "$OUT"
rm -f "$T"/*.pmtiles
"$PM" show "$OUT"
echo "done: $OUT (Protomaps build $BUILD)"
