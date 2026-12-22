#!/usr/bin/env bash
# Stage the portable Python installer and patch/. Windows also bundles the pinned .exe.
#
#   python hport.py package --xmv tmp/xmv          # package/ must be current
#   python patcher/salustlab_patcher.py build      # release/patch/
#   bash release.sh                                # release/SalustLab-BFBB-DELUXE-Xbox-<ver>.zip
#
# Windows verifies the four executables. All platforms check emitted bytes against the recipe.
#
#   BFBB_VENDOR   vendor root containing xdelta3/, xdvdfs/ or its IndustrialPark checkout
#   BFBB_FFMPEG   FFmpeg 7.1.1 essentials (gyan.dev) dir holding bin/ and LICENSE
#   BFBB_EMITS    same directory as patcher build --emits (default tmp)
set -euo pipefail
cd "$(dirname "$0")"
case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) WINDOWS=1; PYTHON=python ;;
    *) WINDOWS=0; PYTHON=python3 ;;
esac

VER="$("$PYTHON" -c 'import hport; print(hport.DELUXE_VERSION)' | tr -d '\r')"
if [[ $# -gt 1 || "${1-$VER}" != "$VER" ]]; then
    echo "release: expected DELUXE $VER" >&2
    exit 2
fi
NAME="SalustLab-BFBB-DELUXE-Xbox-Patcher"
BASE="SalustLab-BFBB-DELUXE-Xbox-$VER"
if (( ! WINDOWS )); then BASE="$BASE-portable"; fi

[ -f release/patch/recipe.json ] || { echo "release: run 'python patcher/salustlab_patcher.py build' first" >&2; exit 2; }

STAGE="$(mktemp -d release/.build-XXXXXXXX)"
trap 'rm -rf -- "$STAGE"' EXIT
OUT="$STAGE/$BASE"
mkdir -p "$OUT/licenses"
if (( WINDOWS )); then
    ROOT="$(pwd -W)"
    VENDOR="$(cygpath -am -- "${BFBB_VENDOR:-../BFBB-DELUXE-vendor}")"
    if [[ -f "$VENDOR/IndustrialPark.sln" ]]; then VENDOR="${VENDOR%/*}"; fi
    FFMPEG="$(cygpath -am -- "${BFBB_FFMPEG:-/c/ProgramData/chocolatey/lib/ffmpeg/tools/ffmpeg}")"
    export BFBB_VENDOR="$VENDOR" BFBB_FFMPEG="$FFMPEG"
    mkdir -p "$STAGE/bin"
    cp "$VENDOR/xdelta3/xdelta3-3.1.0-x86_64.exe" "$STAGE/bin/xdelta3.exe"
    cp "$VENDOR/xdvdfs/xdvdfs.exe" "$FFMPEG/bin/ffmpeg.exe" "$FFMPEG/bin/ffprobe.exe" "$STAGE/bin/"
fi

# Only the files named by the recipe can enter the distribution.
"$PYTHON" - "$STAGE" "$OUT" "${BFBB_EMITS:-tmp}" <<'PY'
import os, shutil, sys
from pathlib import Path
from patcher import salustlab_patcher as p
stage, out, emits = map(Path, sys.argv[1:])
try:
    if os.name == "nt":
        for tool in p.hport.TOOL_SHA1:
            p.hport.pinned_tool(tool, stage / "bin" / (tool + ".exe"))
    patch = Path(p.PATCH_DEFAULT)
    recipe = p.check_release(patch, p.read_package(), emits)
    if recipe["xiso_sha256"] != p.XISO_SHA256 or recipe["f75"] != p.hport.f75_ids():
        raise p.InputError("recipe selections or target image changed since build")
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

cp hport.py patcher/salustlab_patcher.py "$OUT/"
"$PYTHON" -B "$OUT/salustlab_patcher.py" --selftest
if (( WINDOWS )); then
    "$PYTHON" -m PyInstaller --onefile --windowed --noupx --name "$NAME" \
        --paths "$ROOT" --add-binary "$ROOT/$STAGE/bin/*.exe;bin" \
        --distpath "$OUT" --workpath "$STAGE/build" --specpath "$STAGE/build" \
        "$ROOT/patcher/salustlab_patcher.py"
    cp "$VENDOR/xdvdfs/LICENSE" "$OUT/licenses/xdvdfs-MIT.txt"
    cp "$FFMPEG/LICENSE" "$OUT/licenses/FFmpeg.txt"
    cat > "$OUT/licenses/xdelta3.txt" <<'EOF'
xdelta3 3.1.0 - Copyright (C) Joshua P. MacDonald. GNU GPL version 2 or later.
See SalustLab-patcher-GPL-3.0.txt and https://github.com/jmacd/xdelta-gpl/tree/v3.1.0/xdelta3
EOF
fi

# Keep the ZIP usable offline and when the source repository is private.
mkdir -p "$OUT/cover_art" "$OUT/docs/badges"
cp README.md CHANGELOG.md FORMAT.md "$OUT/"
cp cover_art/cover_xbox.png "$OUT/cover_art/"
cp docs/badges/{deluxe,platform,region,patcher,game-files,license}.svg "$OUT/docs/badges/"
sed -E 's/\[([^]]+)\]\(NEXT_PHASE\.md[^)]*\)/\1 in the source tree/g' DEVELOPMENT.md > "$OUT/DEVELOPMENT.md"
cp LICENSE "$OUT/licenses/SalustLab-patcher-GPL-3.0.txt"
"$PYTHON" - "$OUT" "$NAME" <<'PY'
import os, subprocess, sys, zipfile
from pathlib import Path
from patcher import salustlab_patcher as p
out = Path(sys.argv[1])
if os.name == "nt":
    subprocess.run([out / (sys.argv[2] + ".exe"), "--selftest"], check=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)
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
