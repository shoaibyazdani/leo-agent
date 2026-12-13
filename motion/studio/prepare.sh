#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
dest=../docs/brand/cinema
mkdir -p out "$dest"
frames=$(mktemp -d out/felt.XXXXXXXX)
trap 'rm -rf "$frames"' EXIT
"${CXX:-c++}" -std=c++17 -O3 -pthread studio/felt.cpp -o out/fur
out/fur 0 299 "${SIZE:-2400}" "$frames" "${WORKERS:-4}"
# Keep only the two visible ranges. No black frames need to be encoded.
for range in '0 107' '247 53'; do
  read -r first count <<< "$range"
  ffmpeg -v error -y -start_number "$first" -i "$frames/%d.ppm" -frames:v "$count" \
    -vf scale=1440:1440:flags=lanczos -start_number "$first" -threads 4 "$dest/%d.png"
done
python3 studio/score.py "$dest/score.wav"
