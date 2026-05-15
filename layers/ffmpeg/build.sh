#!/usr/bin/env bash
# Build the FFmpeg Lambda layer zip.
#
# Requires: curl, tar, zip (standard Linux tools)
# Run from the repo root:  bash layers/ffmpeg/build.sh
#
# Output: layers/ffmpeg/ffmpeg-layer.zip
# Layer mount point in Lambda: /opt/bin/ffmpeg

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK_DIR="$(mktemp -d)"
LAYER_DIR="${WORK_DIR}/layer"
BIN_DIR="${LAYER_DIR}/bin"
OUTPUT_ZIP="${SCRIPT_DIR}/ffmpeg-layer.zip"

cleanup() { rm -rf "${WORK_DIR}"; }
trap cleanup EXIT

echo "▸ Working directory: ${WORK_DIR}"
mkdir -p "${BIN_DIR}"

# ---------------------------------------------------------------------------
# Download static FFmpeg build for Linux x86_64
# Source: https://johnvansickle.com/ffmpeg/
# We pin to the 'release' build which tracks the latest stable FFmpeg release.
# ---------------------------------------------------------------------------
FFMPEG_URL="https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz"
ARCHIVE="${WORK_DIR}/ffmpeg.tar.xz"

echo "▸ Downloading FFmpeg static build..."
curl -L --progress-bar --retry 3 "${FFMPEG_URL}" -o "${ARCHIVE}"

echo "▸ Extracting..."
tar -xf "${ARCHIVE}" -C "${WORK_DIR}"

# The extracted directory name looks like ffmpeg-7.x.x-amd64-static
FFMPEG_EXTRACTED="$(find "${WORK_DIR}" -maxdepth 1 -type d -name 'ffmpeg-*-static' | head -1)"
if [[ -z "${FFMPEG_EXTRACTED}" ]]; then
  echo "ERROR: Could not find extracted FFmpeg directory" >&2
  exit 1
fi

echo "▸ Found: ${FFMPEG_EXTRACTED}"
FFMPEG_VERSION="$(basename "${FFMPEG_EXTRACTED}" | sed 's/ffmpeg-\([^-]*\)-.*/\1/')"
echo "▸ FFmpeg version: ${FFMPEG_VERSION}"

# Copy only the ffmpeg binary (not ffprobe or others) to keep layer small
cp "${FFMPEG_EXTRACTED}/ffmpeg" "${BIN_DIR}/ffmpeg"
chmod 755 "${BIN_DIR}/ffmpeg"

# Strip debug symbols to reduce size (optional, binary is already stripped in static build)
BINARY_SIZE="$(du -sh "${BIN_DIR}/ffmpeg" | cut -f1)"
echo "▸ Binary size: ${BINARY_SIZE}"

# ---------------------------------------------------------------------------
# Package as zip
# Layer zip structure:
#   bin/
#     ffmpeg          → mounted at /opt/bin/ffmpeg in Lambda
# ---------------------------------------------------------------------------
echo "▸ Creating layer zip..."
cd "${LAYER_DIR}"
zip -r "${OUTPUT_ZIP}" bin/

FINAL_SIZE="$(du -sh "${OUTPUT_ZIP}" | cut -f1)"
echo ""
echo "✓ Layer created: ${OUTPUT_ZIP}"
echo "  FFmpeg version : ${FFMPEG_VERSION}"
echo "  Archive size   : ${FINAL_SIZE}"
echo ""
echo "Next step: run  cdk deploy  from the cdk/ directory."
