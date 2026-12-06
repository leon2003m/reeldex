#!/usr/bin/env bash
# Add a country to the local Photon geocoder (per-country GraphHopper DB dump, plain files on the bulk-data disk).
#
#   scripts/photon_country.sh de          # download + verify + unpack $REELDEX_PHOTON_DIR/de
#   scripts/photon_country.sh br --up     # ... and start its container on its own loopback port
#
# Photon DB dumps are complete Elasticsearch indexes and cannot be merged, so there is one Photon
# instance per country: deploy/dev/compose.yaml runs "photon" (Germany, port 18160); extra
# countries run as `reeldex-photon-<cc>` on 18161.. and are mapped in the app with
# REELDEX_PHOTON_URLS="br=http://127.0.0.1:18161,at=http://127.0.0.1:18162".
# Dumps: https://download1.graphhopper.com/public/extracts/by-country-code/<cc>/ (md5 published).
# The jar must match the dump's Photon version (0.7.x Elasticsearch build for the 2025-07-20 dumps).
set -euo pipefail

CC="${1:?usage: photon_country.sh <iso2-country-code> [--up]}"
CC="$(printf '%s' "$CC" | tr 'A-Z' 'a-z')"
[[ "$CC" =~ ^[a-z]{2}$ ]] || { echo "bad country code: $CC" >&2; exit 2; }
UP="${2:-}"

ROOT="${REELDEX_PHOTON_DIR:?set REELDEX_PHOTON_DIR (e.g. /srv/reeldex/photon)}"
DUMP="${PHOTON_DUMP:-250720}"
VERSION="0.7.2"
JAR_SHA256="d275306d7fd7413756c36d26c6d96b5436518d9eec79dd744f64766ce471f0a8"  # release asset digest
BASE="https://download1.graphhopper.com/public/extracts/by-country-code/$CC"
CAP_BYTES=$((15 * 1024 * 1024 * 1024))
JAR="$ROOT/photon-$VERSION.jar"
DATA="$ROOT/$CC"
IMAGE="eclipse-temurin:21.0.13_9-jre-noble"

mkdir -p "$ROOT" "$DATA"

if [[ ! -f "$JAR" ]]; then
  curl -fL -o "$JAR.part" \
    "https://github.com/komoot/photon/releases/download/$VERSION/photon-$VERSION.jar"
  echo "$JAR_SHA256  $JAR.part" | sha256sum -c -
  mv "$JAR.part" "$JAR"
fi

if [[ ! -d "$DATA/photon_data" ]]; then
  TAR="$ROOT/dl-$CC/photon-db-$CC-$DUMP.tar.bz2"
  mkdir -p "$ROOT/dl-$CC"
  size="$(curl -fsI "$BASE/photon-db-$CC-$DUMP.tar.bz2" | tr -d '\r' | awk 'tolower($1)=="content-length:"{print $2}')"
  used="$(du -sb "$ROOT" | cut -f1)"
  echo "dump: $size bytes; $ROOT already uses $used bytes (cap $CAP_BYTES)"
  if (( size + used > CAP_BYTES )); then
    echo "refusing: would exceed the 15 GB cap (edit CAP_BYTES deliberately if intended)" >&2
    exit 1
  fi
  curl -fL -C - -o "$TAR" "$BASE/photon-db-$CC-$DUMP.tar.bz2"
  want="$(curl -fs "$BASE/photon-db-$CC-$DUMP.tar.bz2.md5" | awk '{print $1}')"
  have="$(md5sum "$TAR" | awk '{print $1}')"
  [[ "$want" == "$have" ]] || { echo "md5 mismatch ($want vs $have)" >&2; exit 1; }
  if command -v pbzip2 >/dev/null; then dec=(pbzip2 -dc); else dec=(bzip2 -dc); fi
  "${dec[@]}" "$TAR" | tar -x -C "$DATA"
  rm -f "$TAR"; rmdir "$ROOT/dl-$CC"
fi
[[ -d "$DATA/photon_data" ]] || { echo "unexpected layout: no $DATA/photon_data" >&2; ls "$DATA" >&2; exit 1; }
echo "ok: $DATA ($(du -sh "$DATA" | cut -f1))"

if [[ "$UP" == "--up" && "$CC" != "de" ]]; then
  # 18160 is Germany (compose); extras count up from 18161.
  PORT="${PORT:-$((18161 + $(docker ps -a --filter name=reeldex-photon- --format '{{.Names}}' | wc -l)))}"
  docker run -d --name "reeldex-photon-$CC" --restart unless-stopped -p "127.0.0.1:$PORT:2322" \
    -v "$JAR:/photon/photon.jar:ro" -v "$DATA:/data" --memory 3g "$IMAGE" \
    java -Xmx2g -jar /photon/photon.jar -data-dir /data -listen-ip 0.0.0.0 -listen-port 2322
  echo "started reeldex-photon-$CC on http://127.0.0.1:$PORT; add it to REELDEX_PHOTON_URLS"
fi
