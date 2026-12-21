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
#   BFBB_VENDOR   vendor root containing xdelta3/, xdvdfs/ or its IndustrialPark checkout
#   BFBB_FFMPEG   FFmpeg 7.1.1 essentials (gyan.dev) dir holding bin/ and LICENSE
#   BFBB_EMITS    same directory as patcher build --emits (default tmp)
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd -W 2>/dev/null || pwd)"   # pyinstaller needs a native path on Windows

VER="$(python -c 'import hport; print(hport.DELUXE_VERSION)' | tr -d '\r')"
if [[ $# -gt 1 || "${1-$VER}" != "$VER" ]]; then
    echo "release: expected DELUXE $VER" >&2
    exit 2
fi
VENDOR="$(cygpath -am -- "${BFBB_VENDOR:-../BFBB-DELUXE-vendor}")"
if [[ -f "$VENDOR/IndustrialPark.sln" ]]; then
    VENDOR="${VENDOR%/*}"
fi
FFMPEG="$(cygpath -am -- "${BFBB_FFMPEG:-/c/ProgramData/chocolatey/lib/ffmpeg/tools/ffmpeg}")"
export BFBB_VENDOR="$VENDOR" BFBB_FFMPEG="$FFMPEG"
NAME="SalustLab-BFBB-DELUXE-Xbox-Patcher"
BASE="SalustLab-BFBB-DELUXE-Xbox-$VER"

[ -f release/patch/recipe.json ] || { echo "release: run 'python patcher/salustlab_patcher.py build' first" >&2; exit 2; }

STAGE="$(mktemp -d release/.build-XXXXXXXX)"
trap 'rm -rf -- "$STAGE"' EXIT
OUT="$STAGE/$BASE"
mkdir -p "$STAGE/bin" "$OUT/licenses"
cp "$VENDOR/xdelta3/xdelta3-3.1.0-x86_64.exe" "$STAGE/bin/xdelta3.exe"
cp "$VENDOR/xdvdfs/xdvdfs.exe" "$FFMPEG/bin/ffmpeg.exe" "$FFMPEG/bin/ffprobe.exe" "$STAGE/bin/"

# Only the files named by the recipe can enter the distribution.
python - "$STAGE" "$OUT" "${BFBB_EMITS:-tmp}" <<'PY'
import shutil, sys
from pathlib import Path
from patcher import salustlab_patcher as p
stage, out, emits = map(Path, sys.argv[1:])
try:
    for tool in p.hport.TOOL_SHA1:
        p.hport.pinned_tool(tool, stage / "bin" / (tool + ".exe"))
    patch = Path(p.PATCH_DEFAULT)
    recipe = p.check_release(patch, p.read_package(), emits)
    (out / "patch" / "deltas").mkdir(parents=True)
    shutil.copyfile(patch / "recipe.json", out / "patch" / "recipe.json")
    for name in recipe["deltas"]:
        shutil.copyfile(patch / "deltas" / name, out / "patch" / "deltas" / name)
    if p.read_recipe(out / "patch") != recipe:
        raise p.InputError("patch changed while staging")
except (p.InputError, OSError, KeyError, TypeError, ValueError) as ex:
    print(f"release: {ex}", file=sys.stderr)
    sys.exit(2)
print(f"release: {recipe['title']}, {len(recipe['files'])} files, {len(recipe['deltas'])} deltas verified")
PY

python patcher/salustlab_patcher.py --selftest

python -m PyInstaller --onefile --console --noupx --name "$NAME" \
    --paths "$ROOT" --add-binary "$ROOT/$STAGE/bin/*.exe;bin" \
    --distpath "$OUT" --workpath "$STAGE/build" --specpath "$STAGE/build" \
    "$ROOT/patcher/salustlab_patcher.py"

# Keep the ZIP usable offline and when the source repository is private.
cp FORMAT.md cover_art/cover_xbox.png "$OUT/"
sed -E 's/\[([^]]+)\]\(NEXT_PHASE\.md[^)]*\)/\1 in the source tree/g' DEVELOPMENT.md > "$OUT/DEVELOPMENT.md"
sed -E '
    s/\r$//
    /<img src="cover_art\/cover_xbox.png"/c\  Xbox dashboard cover included as <code>cover_xbox.png</code>
    /^## Source and cover art/a\
\
Open the three files beside this README. The addresses below require repository access.
    s/^- \[([^]]+)\]\((https:[^)]+)\)(.*)$/- `\1`\3  \n  `\2`/
' README.md > "$OUT/README.md"
for expected in '<h1' 'DEVELOPMENT.md' 'FORMAT.md' 'cover_xbox.png'; do
    grep -Fq "$expected" "$OUT/README.md" || { echo "release: README missing $expected" >&2; exit 2; }
done
cp LICENSE "$OUT/licenses/SalustLab-patcher-GPL-3.0.txt"
cp "$VENDOR/xdvdfs/LICENSE" "$OUT/licenses/xdvdfs-MIT.txt"
cp "$FFMPEG/LICENSE" "$OUT/licenses/FFmpeg.txt"
cat > "$OUT/licenses/xdelta3.txt" <<'EOF'
xdelta3 3.1.0 - Copyright (C) Joshua P. MacDonald. Licensed under the Apache License 2.0.
https://github.com/jmacd/xdelta  -  https://www.apache.org/licenses/LICENSE-2.0
EOF
python - "$OUT" "$NAME.exe" <<'PY'
import subprocess, sys, zipfile
from pathlib import Path
from patcher import salustlab_patcher as p
out = Path(sys.argv[1])
subprocess.run([out / sys.argv[2], "--selftest"], check=True,
               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
archive = str(out) + ".zip"
members = {f.relative_to(out.parent).as_posix(): f for f in sorted(out.rglob("*")) if f.is_file()}
with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as z:
    for name, path in members.items():
        z.write(path, name)
with zipfile.ZipFile(archive) as z:
    if z.namelist() != list(members) or any(z.read(name) != path.read_bytes() for name, path in members.items()):
        sys.exit("release: ZIP verification failed")
print(f"release: {len(members)} ZIP entries verified")
p.promote(str(out), str(Path("release") / out.name), archive)
PY
ls -la "release/$BASE.zip"
