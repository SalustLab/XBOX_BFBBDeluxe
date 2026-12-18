#!/usr/bin/env bash
# Build the player release: the patcher .exe with its pinned tools, plus patch/.
#
#   python hport.py package --xmv tmp/xmv          # package/ must be current
#   python patcher/salustlab_patcher.py build      # release/patch/
#   bash release.sh                                # release/SalustLab-BFBB-DELUXE-Xbox-<ver>.zip
#
# The tools are pinned by sha1 because the player's emit must reproduce ours byte for byte:
# FFmpeg's encoder output (the XMV video) differs between builds.
#
#   BFBB_VENDOR   vendor root (default below): xdelta3/, xdvdfs/
#   BFBB_FFMPEG   FFmpeg 7.1.1 essentials (gyan.dev) dir holding bin/ and LICENSE
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd -W 2>/dev/null || pwd)"   # pyinstaller needs a native path on Windows

VER="${1:-$(python -c 'import hport; print(hport.DELUXE_VERSION)')}"
VENDOR="${BFBB_VENDOR:-../BFBB-DELUXE-vendor}"   # the repo's sibling
FFMPEG="${BFBB_FFMPEG:-/c/ProgramData/chocolatey/lib/ffmpeg/tools/ffmpeg}"
NAME="SalustLab-BFBB-DELUXE-Xbox-Patcher"
OUT="release/SalustLab-BFBB-DELUXE-Xbox-$VER"

pin() {  # pin <file> <sha1> <dest>
    [ "$(sha1sum "$1" | cut -d' ' -f1)" = "$2" ] || { echo "release: $1 is not the pinned build ($2)" >&2; exit 2; }
    cp "$1" "$3"
}

[ -f release/patch/recipe.json ] || { echo "release: run 'python patcher/salustlab_patcher.py build' first" >&2; exit 2; }

mkdir -p patcher/bin
pin "$VENDOR/xdelta3/xdelta3-3.1.0-x86_64.exe" 4875078a567a31a0686e4b128283a8e3847f996a patcher/bin/xdelta3.exe
pin "$VENDOR/xdvdfs/xdvdfs.exe"                f8e36ded0c3ec4a032ccdb511f6c749f42fe5613 patcher/bin/xdvdfs.exe
pin "$FFMPEG/bin/ffmpeg.exe"                   1c0a2361c01cb26f31781fcdecf2fd902c9c65db patcher/bin/ffmpeg.exe
pin "$FFMPEG/bin/ffprobe.exe"                  e5fd19bd510cf62a04fdb8886029bb8460531d38 patcher/bin/ffprobe.exe

python patcher/salustlab_patcher.py --selftest

pyinstaller --noconfirm --clean --onefile --console --name "$NAME" \
    --paths "$ROOT" --add-binary "$ROOT/patcher/bin/*.exe;bin" \
    --distpath release/dist --workpath release/build --specpath release/build \
    "$ROOT/patcher/salustlab_patcher.py"

rm -rf "$OUT" "$OUT.zip"
mkdir -p "$OUT/licenses"
cp "release/dist/$NAME.exe" "$OUT/"
cp -r release/patch "$OUT/patch"
cp README.md "$OUT/README.md"
cp LICENSE "$OUT/licenses/SalustLab-patcher-GPL-3.0.txt"
cp "$VENDOR/xdvdfs/LICENSE" "$OUT/licenses/xdvdfs-MIT.txt"
cp "$FFMPEG/LICENSE" "$OUT/licenses/FFmpeg.txt"
cat > "$OUT/licenses/xdelta3.txt" <<'EOF'
xdelta3 3.1.0 - Copyright (C) Joshua P. MacDonald. Licensed under the Apache License 2.0.
https://github.com/jmacd/xdelta  -  https://www.apache.org/licenses/LICENSE-2.0
EOF
(cd release && python -m zipfile -c "$(basename "$OUT").zip" "$(basename "$OUT")")
ls -la "$OUT.zip"
