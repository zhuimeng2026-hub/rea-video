#!/usr/bin/env bash
# One-click full breakdown using the project-local virtualenv.
# Usage: bash scripts/run_decompose.sh /path/to/video.mp4 [extra decompose args...]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/Scripts/python.exe"
if [ ! -x "$PY" ]; then
  echo "[rea-video] Missing local venv: $PY" >&2
  exit 1
fi

if [ "$#" -gt 0 ]; then
  raw="$1"
  shift
else
  read -r -p "Drag a video file here (or paste full path), then press Enter: " raw
fi
if [ -z "$raw" ]; then
  echo "[rea-video] No video path given. Aborted." >&2
  exit 1
fi
if [ ! -f "$raw" ]; then
  echo "[rea-video] Video not found: $raw" >&2
  exit 1
fi

# Git Bash paths (/c/...) are not understood by Windows Python; convert when needed.
video="$raw"
case "$raw" in
  /*)
    if command -v cygpath >/dev/null 2>&1; then
      video="$(cygpath -w "$raw")"
    fi
    ;;
esac

cd "$ROOT"
echo "[rea-video] Video : $video"
echo "[rea-video] Output: $ROOT/out/"
exec "$PY" -m rea_video.cli decompose "$video" "$@"
