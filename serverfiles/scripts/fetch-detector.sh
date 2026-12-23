#!/usr/bin/env bash
# Fetch the YOLOX ONNX cat-detection models used by the event recorder.
#
# Models are from Megvii YOLOX (Apache-2.0):
#   https://github.com/Megvii-BaseDetection/YOLOX/releases/tag/0.1.1rc0
# They are not bundled in this repository; this script downloads and verifies
# them into the persistent host data directory mounted as /data/models.
set -euo pipefail

DEST="${1:-/srv/docker/data/petivity/models}"
BASE_URL="https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0"

declare -A SHAS=(
  [yolox_nano.onnx]="c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d"
  [yolox_tiny.onnx]="427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7"
  [yolox_s.onnx]="c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063"
)

if ! command -v curl >/dev/null 2>&1 || ! command -v sha256sum >/dev/null 2>&1; then
  echo "ERROR: curl and sha256sum are required" >&2
  exit 1
fi

mkdir -p "$DEST"
for name in yolox_nano.onnx yolox_tiny.onnx yolox_s.onnx; do
  want="${SHAS[$name]}"
  dest="$DEST/$name"
  if [ -f "$dest" ]; then
    got="$(sha256sum "$dest" | awk '{print $1}')"
    if [ "$got" = "$want" ]; then
      echo "OK   $name (already present, sha256 verified)"
      continue
    fi
    echo "WARN $name checksum mismatch; re-downloading" >&2
  fi
  tmp="$dest.tmp"
  echo "GET  $name"
  curl -fsSL --retry 3 -o "$tmp" "$BASE_URL/$name"
  got="$(sha256sum "$tmp" | awk '{print $1}')"
  if [ "$got" != "$want" ]; then
    rm -f "$tmp"
    echo "ERROR: $name sha256 mismatch (got $got)" >&2
    exit 1
  fi
  mv "$tmp" "$dest"
  echo "OK   $name sha256 verified"
done
echo "YOLOX detector models ready in $DEST (Apache-2.0, https://github.com/Megvii-BaseDetection/YOLOX)"
