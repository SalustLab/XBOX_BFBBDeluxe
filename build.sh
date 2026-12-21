#!/usr/bin/env bash
# Build the Phase 1 converter: IndustrialPark (+ its two submodules) and the
# headless driver that calls it.
#
# There is no MSBuild toolset on this machine, so Roslyn's csc is driven by hand
# against the net48 reference assemblies. Source lists are generated from the
# pinned vendor checkout - nothing here is hand-maintained, so nothing rots.
#
#   BFBB_VENDOR   vendor root containing IndustrialPark/ or the checkout itself
#   BFBB_CSC      csc.exe               (default below)
#   BFBB_REFASM   net48 reference asms  (default below)
#
# The vendor tree is third-party GPL-3.0 code and stays outside this repository.
# What the repository keeps is patches/*.patch (industrialpark-headless.patch,
# industrialpark-short-boulders.patch, industrialpark-xbox-fields.patch) and the pin:
#
#   repo       https://github.com/igorseabra4/IndustrialPark
#   commit     ac789ea84f6f403f22bb379e809d7292bd60ac65   (tag v2026.03.06)
#   submodules HipHopTool     640bdb9ffbcc880631bbfe7cb200a6a0525138c4
#              RenderWareFile 7df8dee1a27ede0cf9164245214d7c9c3afbf99a
#
# A checkout other than this one is not known to compile or to convert correctly,
# so the build refuses one (below).
set -euo pipefail

# Windows-style path (pwd -W): csc is a Windows program and would read /e/... as E:\e\...
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -W)"
# Native absolute paths also work inside csc response files and -lib: arguments.
VENDOR="$(cygpath -am -- "${BFBB_VENDOR:-${REPO%/*}/BFBB-DELUXE-vendor}")"
if [[ ! -f "$VENDOR/IndustrialPark.sln" ]]; then
    VENDOR="$VENDOR/IndustrialPark"
fi
CSC="$(cygpath -am -- "${BFBB_CSC:-C:/Program Files/dotnet/sdk/10.0.301/Roslyn/bincore/csc.exe}")"
REFASM="$(cygpath -am -- "${BFBB_REFASM:-C:/Program Files (x86)/Reference Assemblies/Microsoft/Framework/.NETFramework/v4.8}")"
OUT="$REPO/build"
OBJ="$OUT/obj"

die() { echo "build: $*" >&2; exit 1; }

[ -x "$CSC" ] || die "csc not found: $CSC"
[ -d "$REFASM" ] || die "net48 reference assemblies not found: $REFASM"
[ -d "$VENDOR" ] || die "vendor checkout not found: $VENDOR (set BFBB_VENDOR)"
[ -d "$VENDOR/packages" ] || die "packages not restored - run: nuget restore $VENDOR/IndustrialPark.sln"

# The pin, enforced: HEAD and both submodules.
pin() {
    local got
    got="$(git -C "$1" rev-parse HEAD 2>/dev/null)" || die "not a git checkout: $1"
    [ "$got" = "$2" ] || die "$1 is at $got, not the pin $2"
}
pin "$VENDOR" ac789ea84f6f403f22bb379e809d7292bd60ac65
pin "$VENDOR/HipHopTool" 640bdb9ffbcc880631bbfe7cb200a6a0525138c4
pin "$VENDOR/RenderWareFile" 7df8dee1a27ede0cf9164245214d7c9c3afbf99a

# --- patches ------------------------------------------------------------------
# Applied to the vendor tree, which is expected to be dirty afterwards, in name order:
#   industrialpark-headless.patch     - no dialogs (MessageBox, ChooseGame, ChoosePlatform),
#                                       no MainForm (Phase 1)
#   industrialpark-short-boulders.patch - round-trip short BOUL records without adding fields
#   industrialpark-xbox-fields.patch  - fields IP wrote in the wrong byte order for Xbox,
#                                       each measured against the retail twin (FORMAT.md F35-F36),
#                                       and payload shapes IP could not round-trip (F66)
for PATCH in "$REPO"/patches/*.patch; do
    name="$(basename "$PATCH")"
    if git -C "$VENDOR" apply --reverse --check "$PATCH" 2>/dev/null; then
        echo "patch: $name already applied"
    elif git -C "$VENDOR" apply --check "$PATCH" 2>/dev/null; then
        git -C "$VENDOR" apply "$PATCH"
        echo "patch: $name applied"
    else
        # An edited patch that is already applied lands here too: regenerate it from
        # the vendor tree (git -C $VENDOR diff -- <its files>) instead of editing it.
        die "cannot apply $PATCH - vendor tree modified? (git -C $VENDOR status)"
    fi
done

mkdir -p "$OUT" "$OBJ"

# TRACE only, never DEBUG: the vendor's #if DEBUG blocks write build-test dumps and
# an order log into the working directory of every conversion.
COMMON=(-nologo -noconfig -nostdlib+ -platform:anycpu -filealign:512
        -langversion:7.3 -define:TRACE -optimize+ -warn:4
        -lib:"$REFASM" -lib:"$REFASM/Facades")

# Framework references, from the bare <Reference> items in the csprojs. -nostdlib+
# is not optional: this csc runs on .NET 10, so nothing framework-side is implicit.
NET48=(mscorlib System System.Core System.Drawing System.Windows.Forms System.Web
       System.Xml System.Xml.Linq System.Data System.Data.DataSetExtensions
       System.Deployment System.Net.Http System.Design
       System.ComponentModel.DataAnnotations Microsoft.CSharp System.IO.Compression.FileSystem)

# Package references come from the csproj HintPaths (now that they are restored),
# minus two that must not be used: the System.Windows.Forms HintPath, which resolves
# to a drive root that does not exist, and System.ValueTuple, which net48 already
# has in mscorlib.
pkg_refs() {
    local proj="$1" hp p
    grep -o '<HintPath>[^<]*</HintPath>' "$proj" | sed 's/<[^>]*>//g' | while IFS= read -r hp; do
        p="${hp//\\//}"
        case "$p" in
            *Reference*Assemblies*) continue ;;
            *ValueTuple*) continue ;;
        esac
        p="${p#../}"
        printf -- '-r:%s\n' "$VENDOR/$p"
    done
}

srcs() {  # $1 source dir, $2 response file
    find "$1" -name '*.cs' | LC_ALL=C sort | sed 's/^/"/; s/$/"/' > "$2"
}

count_check() {  # $1 rsp, $2 expected, $3 label
    local n
    n=$(wc -l < "$1")
    [ "$n" -eq "$2" ] || echo "build: WARNING: $3: expected $2 sources, found $n" >&2
}

mapfile -t PKG_REFS < <(pkg_refs "$VENDOR/IndustrialPark/IndustrialPark.csproj")
[ "${#PKG_REFS[@]}" -ge 10 ] || die "package references did not resolve (found ${#PKG_REFS[@]})"
echo "packages: ${#PKG_REFS[@]} references"

netrefs=()
for r in "${NET48[@]}"; do netrefs+=("-r:$r.dll"); done

# --- HipHopFile ---------------------------------------------------------------
echo "=== HipHopFile.dll ==="
srcs "$VENDOR/HipHopTool/HipHopFile" "$OBJ/HipHopFile.rsp"
count_check "$OBJ/HipHopFile.rsp" 34 HipHopFile
"$CSC" "${COMMON[@]}" -target:library -out:"$OUT/HipHopFile.dll" \
    -r:mscorlib.dll -r:System.dll -r:System.Core.dll -r:Microsoft.CSharp.dll \
    @"$OBJ/HipHopFile.rsp"

# --- RenderWareFile -----------------------------------------------------------
echo "=== RenderWareFile.dll ==="
srcs "$VENDOR/RenderWareFile/RenderWareFile" "$OBJ/RenderWareFile.rsp"
count_check "$OBJ/RenderWareFile.rsp" 55 RenderWareFile
"$CSC" "${COMMON[@]}" -target:library -out:"$OUT/RenderWareFile.dll" \
    -r:mscorlib.dll -r:System.dll -r:System.Core.dll -r:System.Xml.dll \
    -r:System.Xml.Linq.dll -r:System.Data.dll -r:System.Data.DataSetExtensions.dll \
    -r:Microsoft.CSharp.dll \
    @"$OBJ/RenderWareFile.rsp"

# --- IndustrialPark -----------------------------------------------------------
# Compiled as a library on purpose: its Main (Program.cs:24) is WinForms-only and
# must never run. -target:library ignores it; no -main: is passed.
echo "=== IndustrialPark.dll ==="
srcs "$VENDOR/IndustrialPark" "$OBJ/IndustrialPark.rsp"
count_check "$OBJ/IndustrialPark.rsp" 430 IndustrialPark
"$CSC" "${COMMON[@]}" -target:library -out:"$OUT/IndustrialPark.dll" \
    "${netrefs[@]}" "${PKG_REFS[@]}" \
    -r:"$REFASM/Facades/netstandard.dll" \
    -r:"$OUT/HipHopFile.dll" -r:"$OUT/RenderWareFile.dll" \
    @"$OBJ/IndustrialPark.rsp"

# --- driver -------------------------------------------------------------------
echo "=== bfbbconvert.exe ==="
srcs "$REPO/driver" "$OBJ/driver.rsp"
sharpdx=()
for r in "${PKG_REFS[@]}"; do
    case "$r" in *SharpDX*) sharpdx+=("$r") ;; esac
done
"$CSC" "${COMMON[@]}" -target:exe -out:"$OUT/bfbbconvert.exe" \
    -r:mscorlib.dll -r:System.dll -r:System.Core.dll -r:System.Drawing.dll \
    -r:System.Windows.Forms.dll \
    -r:"$OUT/IndustrialPark.dll" -r:"$OUT/HipHopFile.dll" -r:"$OUT/RenderWareFile.dll" \
    "${sharpdx[@]}" \
    @"$OBJ/driver.rsp"

# Runtime dependencies: the asset model has SharpDX types in its fields, so parsing
# a DYNA asset loads SharpDX. MSBuild would copy these to the output dir; so do we.
for r in "${PKG_REFS[@]}"; do
    cp -f "${r#-r:}" "$OUT/"
done

echo
echo "built: $OUT/bfbbconvert.exe"
ls -1 "$OUT"/*.dll "$OUT"/*.exe | sed 's|.*/|  |'
