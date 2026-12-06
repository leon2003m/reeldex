#!/usr/bin/env bash
# Vendors the map frontend (MapLibre GL JS, pmtiles JS, Protomaps basemap style + glyphs + sprites)
# into src/reeldex/web/static/vendor/ from pinned npm tarballs / a pinned assets commit.
# No Node.js involved: curl + tar only. Verifies sha256 against
# src/reeldex/web/static/vendor/SHA256SUMS (written with GENERATE=1). See VENDOR.md there.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
V="$ROOT/src/reeldex/web/static/vendor"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
NPM=https://registry.npmjs.org
ASSETS=https://raw.githubusercontent.com/protomaps/basemaps-assets/028c18f713baecad011301ff7a69acc39bcc2ae7

mkdir -p "$V/fonts" "$V/sprites"
curl -fsSL -o "$T/ml.tgz" "$NPM/maplibre-gl/-/maplibre-gl-5.24.0.tgz"
curl -fsSL -o "$T/pm.tgz" "$NPM/pmtiles/-/pmtiles-4.5.0.tgz"
curl -fsSL -o "$T/bm.tgz" "$NPM/@protomaps/basemaps/-/basemaps-5.7.2.tgz"
curl -fsSL -o "$T/ec.tgz" "$NPM/fullcalendar/-/fullcalendar-7.1.4.tgz"
curl -fsSL -o "$T/geist.tgz" "$NPM/geist/-/geist-1.9.2.tgz"
mkdir "$T/ml" "$T/pm" "$T/bm" "$T/geist" "$T/ec"
tar -xzf "$T/ml.tgz" -C "$T/ml"
tar -xzf "$T/pm.tgz" -C "$T/pm"
tar -xzf "$T/bm.tgz" -C "$T/bm"
tar -xzf "$T/geist.tgz" -C "$T/geist"
tar -xzf "$T/ec.tgz" -C "$T/ec"
cp "$T/ml/package/dist/maplibre-gl-csp.js" "$T/ml/package/dist/maplibre-gl-csp-worker.js" \
   "$T/ml/package/dist/maplibre-gl.css" "$V/"
cp "$T/ml/package/LICENSE.txt" "$V/maplibre-gl.LICENSE.txt"
cp "$T/pm/package/dist/pmtiles.js" "$V/pmtiles.js"
cp "$T/bm/package/dist/basemaps.js" "$V/basemaps.js"
# the calendar on /dates (FullCalendar, MIT, unmodified)
mkdir -p "$V/fullcalendar/breezy"
cp "$T/ec/package/all/global.js" "$T/ec/package/skeleton.css" "$T/ec/package/LICENSE.md" "$V/fullcalendar/"
cp "$T/ec/package/themes/breezy/global.js" "$T/ec/package/themes/breezy/theme.css" "$V/fullcalendar/breezy/"
# UI typefaces (variable woff2, SIL OFL 1.1)
cp "$T/geist/package/dist/fonts/geist-sans/Geist-Variable.woff2" \
   "$T/geist/package/dist/fonts/geist-mono/GeistMono-Variable.woff2" "$V/fonts/"
cp "$T/geist/package/LICENSE.txt" "$V/fonts/OFL-Geist.txt"

for style in light dark; do
  for suffix in "" "@2x"; do
    for ext in json png; do
      curl -fsSL -o "$V/sprites/$style$suffix.$ext" "$ASSETS/sprites/v4/$style$suffix.$ext"
    done
  done
done
for font in "Noto Sans Regular" "Noto Sans Medium" "Noto Sans Italic"; do
  mkdir -p "$V/fonts/$font"
  for range in 0-255 256-511 512-767 7680-7935 8192-8447 8448-8703; do
    curl -fsSL -o "$V/fonts/$font/$range.pbf" "$ASSETS/fonts/${font// /%20}/$range.pbf"
  done
done
curl -fsSL -o "$V/fonts/OFL.txt" "$ASSETS/fonts/OFL.txt"

cd "$V"
if [ "${GENERATE:-0}" = 1 ]; then
  find . -type f ! -name SHA256SUMS ! -name VENDOR.md -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS
else
  sha256sum -c --quiet SHA256SUMS
fi
echo "vendor files OK"
