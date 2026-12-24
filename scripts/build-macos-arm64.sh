#!/bin/sh
# Rebuild dist/ffmpeg-proxygen-macos-arm64. Run on an Apple Silicon Mac with
# Python 3, Xcode Command Line Tools and Blackmagic RAW installed.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)
sdk=${BRAW_SDK_LIBRARIES:-/Applications/Blackmagic RAW/Blackmagic RAW SDK/Mac/Libraries}
include="$(dirname "$sdk")/Include"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

xcrun clang++ -std=c++17 -O3 -Wall -Wextra -Werror -arch arm64 -I "$include" \
    "$root/braw-sdk-bridge.cpp" "$include/BlackmagicRawAPIDispatch.cpp" \
    -framework CoreFoundation -o "$work/braw-sdk-bridge"

python3 -m venv "$work/venv"
"$work/venv/bin/pip" install --quiet pyinstaller
cp "$root/ffmpeg-proxygen" "$work/ffmpeg_proxygen.py"

# The bridge source is left out so the bundle never tries to rebuild it.
"$work/venv/bin/pyinstaller" --onefile --target-arch arm64 --name ffmpeg-proxygen-macos-arm64 \
    --add-binary "$work/braw-sdk-bridge:." \
    --distpath "$root/dist" --workpath "$work/build" --specpath "$work" \
    "$work/ffmpeg_proxygen.py"

"$root/dist/ffmpeg-proxygen-macos-arm64" --help >/dev/null
echo "Built $root/dist/ffmpeg-proxygen-macos-arm64"
