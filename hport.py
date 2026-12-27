#!/usr/bin/env python3
"""
hport - port pipeline for BFBB DELUXE (GameCube) -> Xbox.

Full system: PLAN.md.  Format facts and how they were measured: FORMAT.md.
Durable state: ledger.jsonl (L1/L2). No other file stores state; convert-log.jsonl
is a derived cache - losing it costs time, not truth.

Verbs: scan | convert | residual | verify | compare | classify | rwtx | sound | csn
       | text | jsp | geom | package | xmv | report
Implemented: scan | report | residual | convert | verify | compare | classify
             | rwtx | sound | jsp | geom | csn | text | package | xmv | --selftest
Phases: 0 = scan/report/selftest, 1 = convert, 3 = compare + classify + jsp (all
        measure-only) and rwtx, sound, geom (measure-only unless --emit), 4 = verify
        (done early - the Phase 2 sweep is unverifiable without it), 5 = package
"""
import argparse
import array
import bisect
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

# ---------------------------------------------------------------- constants

WORKDIR = os.path.dirname(os.path.abspath(__file__))   # the repo: out/, tmp/, build/ live here
GAME_ROOT = os.getenv("BFBB_GAME_ROOT") or (
    r"E:\Downloads\Nickelodeon SpongeBob SquarePants - Battle for Bikini Bottom (USA)"
    if os.name == "nt" else os.path.expanduser("~/Games/BFBB Xbox"))
DELUXE_VERSION = "1.2.3"
MOD_FOLDER = f"Battle for Bikini Bottom DELUXE [{DELUXE_VERSION}]"
MOD_ROOT = os.getenv("BFBB_MOD_ROOT") or os.path.join(WORKDIR, "release", MOD_FOLDER, "files")
LEDGER = os.path.join(WORKDIR, "ledger.jsonl")
# F75: the retail GameCube disc the mod lies over (GQPE78 rev 0), read-only - the proof that
# a mod asset is still the GameCube original.
GC_ISO = os.getenv("BFBB_GC_ISO") or (
          r"E:\Downloads\GAMECUBE Nickelodeon SpongeBob SquarePants in - Battle for Bikini Bottom "
          r"(USA)\Nickelodeon SpongeBob SquarePants in - Battle for Bikini Bottom (USA).iso"
          if os.name == "nt" else os.path.expanduser("~/Games/GQPE78.iso"))
# Set by the patcher in each child, after checking the player's input hashes.
PLAYER_F75 = None

# Phase 1 (convert). Output and the driver live under WORKDIR, never under GAME_ROOT:
# walk_archives would otherwise index converted output as a third tree.
OUTDIR = os.path.join(WORKDIR, "out")
CONVERT_LOG = os.path.join(WORKDIR, "convert-log.jsonl")
DRIVER = os.path.join(WORKDIR, "build", "bfbbconvert.exe" if os.name == "nt" else "bfbbconvert")

# Directories under GAME_ROOT that do not belong to the game (never scan/package).
NOT_GAME = {MOD_FOLDER, "Battle for Bikini Bottom DELUXE [1.2.2]", "Battle for Bikini Bottom DELUXE [1.1.3]",
            "Battle for Bikini Bottom DELUXE [1.1]",
            "Battle for Bikini Bottom DELUXE [1.0.5]",
            "Battle for Bikini Bottom DELUXE [1.0.3]", "BFBB-DELUXE-Xbox-Port"}
# Files under GAME_ROOT that do not belong to the game either (package lists them as excluded).
NOT_GAME_FILES = {"CLAUDE.md"}

# Phase 5: the merged tree `hport package` writes, never under an input tree.
PACKAGE_DIR = os.path.join(WORKDIR, "package")

# FORMAT.md F9 - Industrial Park, ArchiveEditorFunctions.GetUnconvertableAssets().
# WARNING: several type codes carry a trailing space (FORMAT.md F11).
# SNDS maps to AssetSound (sound sample); part of the F9 list, alongside 'SND '.
UNCONVERTIBLE = {"MODL", "RWTX", "SND ", "SNDS", "SNDI", "JSP ", "JSPI", "GENR"}

ARCHIVE_EXT = (".hip", ".hop")


# ------------------------------------------------------------------- parser
# Layout derived in FORMAT.md F10 - validated against PCNT in both directions.


def parse_entries(data):
    """(type, name, fileOffset, fileSize) per AHDR entry - FORMAT.md F10/F15.

    fileOffset is absolute in the file, not relative to the payload region: the
    writer adds the stream's own start (HipFile.cs:329). fileSize excludes the
    plusValue padding that follows the payload. A tuple view of parse_ahdr, so
    there is one scanner and one sane-size rule to get right.
    """
    return [(e["type"], e["name"], e["off"], e["size"]) for e in parse_ahdr(data)]


def parse_ahdr(data):
    """Every AHDR entry with the fields parse_entries leaves out, as dicts.

    Keys: type, name, id (AHDR+8, unique within an archive - F15), off, size,
    flags (AHDR+28), align (ADBG+8, F16), checksum (the ADBG's last u32). The
    one AHDR scanner: parse_entries is a view of it. An `AHDR` whose fixed fields
    would run past the end of the file is not an entry (it is payload bytes).
    """
    out = []
    i = 0
    while True:
        i = data.find(b"AHDR", i)
        if i < 0:
            break
        sz = int.from_bytes(data[i + 4:i + 8], "big")
        if not (0x20 <= sz <= 0x800):
            i += 4
            continue
        if i + 32 > len(data):
            break
        aid, typ, off, size, _plus, flags = struct.unpack_from(">I4sIIII", data, i + 8)
        e = {"type": typ.decode("latin-1", "replace"), "name": "", "id": aid, "off": off,
             "size": size, "flags": flags, "align": None, "checksum": None}
        j = data.find(b"ADBG", i + 8, i + 8 + sz)
        if j > 0:
            asz = int.from_bytes(data[j + 4:j + 8], "big")
            nlen = asz - 8 if 8 < asz <= 0x400 else 24
            e["name"] = data[j + 12:j + 12 + nlen].split(b"\x00")[0].decode("latin-1", "replace")
            e["align"] = int.from_bytes(data[j + 8:j + 12], "big")
            if 12 <= asz <= 0x400:
                e["checksum"] = int.from_bytes(data[j + 4 + asz:j + 8 + asz], "big")
        out.append(e)
        i += 8
    return out


def parse_assets(data):
    """(type, name) of every asset indexed in the archive. Reads the AHDR+ADBG pair."""
    return [(t, n) for t, n, _, _ in parse_entries(data)]


def parse_chunks(data, limit=0x400):
    """PLAT / PVER / PFLG / PCNT from the header. PLAT is the discriminator (F6)."""
    head = data[:limit]

    def u32(tag):
        i = head.find(tag)
        return int.from_bytes(head[i + 8:i + 12], "big") if i >= 0 else None

    plat = []
    i = head.find(b"PLAT")
    if i >= 0:
        sz = int.from_bytes(head[i + 4:i + 8], "big")
        plat = [p.decode("latin-1") for p in head[i + 8:i + 8 + sz].split(b"\x00") if p]
    return {"plat": plat, "pflg": u32(b"PFLG"), "pver": u32(b"PVER"), "pcnt": u32(b"PCNT")}


# ------------------------------------------------------- RenderWare payloads
# The unconvertible families carry RenderWare data inside their AHDR payload:
# MODL is a Clump (0x10), RWTX a TextureDictionary (0x16). Section ids are the
# vendor's (RenderWareFile/Sections/Enums/Section.cs).

RW_STRUCT = 0x01
RW_EXTENSION = 0x03
RW_FRAME_LIST = 0x0E
RW_GEOMETRY = 0x0F
RW_CLUMP = 0x10
RW_TEXTURE_NATIVE = 0x15
RW_TEXTURE_DICT = 0x16
RW_NATIVE_DATA_PLG = 0x510
RW_LEAF = (RW_STRUCT, 0x02)   # Struct, String: data, never sections

# NativeDataStruct_0001's platformType. The vendor enum calls 5 PLATFORM_OPENGL
# and 8 PLATFORM_XBOX, but BFBB's retail Xbox textures measure 5 - the same
# shared read branch (TextureNativeStruct_0001.cs:62), so both are treated alike.
RW_PLAT_XBOX = (5, 8)
RW_PLAT_GC = 0x06000000

RW_VERSION_GC = 0x1003FFFF
RW_VERSION_XBOX = 0x1400FFFF

# rasterFormatFlags bits (vendor TextureRasterFormat.cs). Paletted-ness is the
# PAL8/PAL4 bits (0x2000/0x4000) - NOT bitDepth, which is <= 8 for both a 4-bit
# CMPR texture and an 8-bit paletted one; testing the bits is the difference
# between 10,134 CMPR occurrences and a mislabel. 0x0F00 is the colour model of
# the texels or palette entries (C565, RGB5A3, ...); CMPR's model is 0.
RW_COLOR_MODEL = 0x0F00
RW_PAL8 = 0x2000
RW_PAL4 = 0x4000
RW_MIPMAP = 0x8000

# The sound family is not RenderWare, so it gets its own block. SNDI is a flat
# table of fixed-size entries in two unrelated dialects - measured 2026-09-22 in
# both trees: GameCube is 16 + 100*entries big-endian (b1/b101.HOP is 9016 =
# 16+100*90) and Xbox is 12 + 44*entries little-endian (retail boot.HIP is 408 =
# 12+44*9). The field lists are the vendor's (AssetSNDI_GCN_V1.cs:39-62 reads 96
# bytes then the Sound id; AssetSNDI_XBOX.cs:39-55 reads 44) - the dialects share
# no field order and no entry size, so no offset is portable between them.
SNDI_GC_HEAD = 16
SNDI_GC_ENTRY = 100
SNDI_XBOX_HEAD = 12
SNDI_XBOX_ENTRY = 44

# The GC entry as the vendor reads it, in read order - (offset, width, name) per
# AssetSNDI_GCN_V1.Read(). Used to attribute a differing byte to the field it
# landed in, which is how the driver's SNDI rewrite is explained rather than
# guessed at (FORMAT.md F30).
SNDI_GC_FIELDS = (
    (0, 4, "num_samples"), (4, 4, "num_adpcm_nibbles"), (8, 4, "sample_rate"),
    (12, 2, "Loop"), (14, 2, "format"),
    (16, 4, "loop_start_offset"), (20, 4, "loop_end_offset"),
    (24, 4, "initial_offset_value"), (28, 32, "coefs[16]"),
    (60, 2, "gain_factor"), (62, 2, "pred_scale"), (64, 2, "yn1"), (66, 2, "yn2"),
    (68, 2, "loop_pred_scale"), (70, 2, "loop_yn1"), (72, 2, "loop_yn2"),
    (74, 22, "pad[22]"), (96, 4, "Sound"),
)
# The table header's four u32s: nSND, a slot the vendor's writer fills with the
# constant 0xCDCDCDCD, nSNDS, nCIN (BFBB only).
SNDI_GC_HEAD_FIELDS = ((0, "nSND"), (4, "discarded"), (8, "nSNDS"), (12, "nCIN"))
SNDI_GC_SENTINEL = 0xCDCDCDCD

# A JSP payload is one of two things: a whole level's display geometry as a Clump
# (0x10), or a collision mesh under [0xbeef01, 0xbeef02]. 0xbeef03 is mod-only
# (116 mod tables, 0 retail: `geom`'s collision census, F58 - the vertex expansion).
# GeometryList holds the Geometry children.
RW_GEOMETRY_LIST = 0x1A
RW_WORLD = 0x0B
RW_PLATFORM_050E = 0x50E      # BinMeshPLG: flags, numMeshes, totalIndices (+8)
JSP_TAG = 0xBEEF01
JSP_TAG2 = 0xBEEF02
JSP_TAG3 = 0xBEEF03


def payload(data, off, size):
    """Bounds-checked payload slice, or None when the extent runs past EOF.

    The extents are F15's: absolute fileOffset, fileSize excluding padding, so a
    slice at them is the payload itself. compare() slices its extents inline
    and is left alone - it is verified and passing.
    """
    if off < 0 or size < 0 or off + size > len(data):
        return None
    return data[off:off + size]


def rw_sections(buf, parent=None, depth=0, base=0):
    """(depth, type, length, offset, parent) for every RenderWare section in buf.

    Offsets are absolute within `buf` - the recursion carries `base` rather than
    reporting sub-buffer-relative ones, so a caller can slice with them directly.

    The header is little-endian `type|length|version` on BOTH platforms (F19), and
    length EXCLUDES the 12-byte header - measured on b1/b101.HOP::Particle_cloud,
    whose dictionary header reads 0x12ac for a 4,792-byte payload and whose retail
    twin reads 0x409c for 16,552.

    `parent` is load-bearing, not decoration: type 0x03 is a Frame under a
    FrameList (0x0E) and an Extension under a Clump or Geometry. A walker that
    reads it as Extension everywhere reports frames as extension chunks - which is
    how an earlier survey invented a non-empty-Extension distribution that does
    not exist.

    Struct (0x01) and String (0x02) are leaves: their content is data, and reading
    it as sections invents children out of vertex and raster bytes - measured on
    every one of the mod's 14,488 MODL payloads before this rule. None of those
    inventions was a type any classifier keys on, so no count moved; the rule
    keeps it that way.
    """
    out = []
    off = 0
    while off + 12 <= len(buf):
        typ, ln, _ver = struct.unpack("<III", buf[off:off + 12])
        end = off + 12 + ln
        if end > len(buf):      # a truncated tail is not a section
            break
        out.append((depth, typ, ln, base + off, parent))
        if ln and depth < 4 and typ not in RW_LEAF:
            out.extend(rw_sections(buf[off + 12:end], typ, depth + 1, base + off + 12))
        off = end
    return out


def rw_child(buf, typ, parent):
    """Content offset (past the 12-byte header) of the first `typ` under `parent`.

    Scoped by parent because the callers navigate a known nesting - dictionary ->
    texture -> struct - and a parent-blind search would return an unrelated Struct
    out of a different branch of the same clump.
    """
    for _d, t, _ln, off, par in rw_sections(buf):
        if t == typ and par == parent:
            return off + 12
    return None


# ------------------------------------------------------------------- ledger


def walk_files(root, skip=()):
    excluded = {d.lower() for d in skip}
    for dp, dn, fs in os.walk(root):
        if dp == root:
            dn[:] = [d for d in dn if d.lower() not in excluded]
        for f in fs:
            p = os.path.join(dp, f)
            yield os.path.relpath(p, root).replace(os.sep, "/"), p


def walk_archives(root, skip=()):
    """Rel paths (using /) of the .HIP/.HOP files under root."""
    for rel, p in walk_files(root, skip):
        if rel.lower().endswith(ARCHIVE_EXT):
            yield p, rel


def load_ledger():
    """The durable state. A line that does not parse is an error, not a skip: the
    next save_ledger would silently erase whatever record it held. (The convert log
    is a derived cache and may skip; this may not.)"""
    recs = {}
    if not os.path.exists(LEDGER):
        return recs
    with open(LEDGER, "r", encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                recs[r["key"]] = r
            except (json.JSONDecodeError, KeyError, TypeError) as ex:
                raise ValueError(f"{LEDGER}:{n}: unreadable record ({ex}) - restore "
                                 f"it with: git checkout -- ledger.jsonl") from None
    return recs


def save_ledger(recs):
    os.makedirs(WORKDIR, exist_ok=True)
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for key in sorted(recs):
            fh.write(json.dumps(recs[key], sort_keys=True) + "\n")
    os.replace(tmp, LEDGER)


def scan_tree(tree, root, recs, skip=(), force=False):
    """Fill/update records. Skips unchanged files by (size, mtime).

    Refuses a root that does not exist: os.walk yields nothing for one, and the
    drop-what-disappeared pass below would then delete every record of the tree.
    """
    if not os.path.isdir(root):
        raise FileNotFoundError(f"input tree missing: {root} - refusing to drop "
                                f"its {tree} records")
    seen = set()
    n_parsed = n_skipped = 0
    for path, rel in walk_archives(root, skip):
        st = os.stat(path)
        key = f"{tree}:{rel}"
        seen.add(key)
        old = recs.get(key)
        if not force and old and old["size"] == st.st_size and old["mtime"] == int(st.st_mtime):
            n_skipped += 1
            continue
        with open(path, "rb") as fh:
            data = fh.read()
        ch = parse_chunks(data)
        assets = parse_assets(data)
        recs[key] = {
            "key": key,
            "tree": tree,
            "rel": rel,
            "size": st.st_size,
            "mtime": int(st.st_mtime),
            "plat": next((p for p in ch["plat"] if p and p.isupper() and len(p) <= 3), ""),
            "plat_raw": ch["plat"],
            "pflg": "%08x" % ch["pflg"] if ch["pflg"] is not None else "",
            "pver": ch["pver"],
            "pcnt": ch["pcnt"],
            "n_assets": len(assets),
            "assets": sorted(f"{t}:{n}" for t, n in assets),
        }
        n_parsed += 1
        if n_parsed % 25 == 0:
            print(f"  ... {tree}: {n_parsed} parsed", file=sys.stderr)
    # drop records for files that disappeared
    for key in [k for k in recs if recs[k]["tree"] == tree and k not in seen]:
        del recs[key]
    return n_parsed, n_skipped


# --------------------------------------------------------------------- views


def is_valid(r):
    """A real archive: has content and a resolved PLAT.

    False for the 8 zero-byte files: 4 left behind in the author's working folders
    (gl/New Folder/, gl/Working/) and, since 1.0.5, mn-pal/'s 4 - they are not game
    assets and must be neither converted nor packaged. Derived, not stored: nothing to migrate.
    """
    return r["size"] > 0 and bool(r["plat"])


def view_report(recs):
    junk = [r for r in recs.values() if not is_valid(r)]
    if junk:
        print(f"ignored (empty / no PLAT): {len(junk)}")
        for r in sorted(junk, key=lambda x: x["key"]):
            print(f"   {r['tree']}:{r['rel']}  size={r['size']}")
        print()

    by_tree = defaultdict(list)
    for r in recs.values():
        if is_valid(r):
            by_tree[r["tree"]].append(r)

    for tree in sorted(by_tree):
        rs = by_tree[tree]
        plats = Counter(r["plat"] for r in rs)
        assets = set()
        for r in rs:
            assets.update(r["assets"])
        print(f"{tree:5s} files={len(rs):>4}  distinct assets={len(assets):>7}  PLAT={dict(plats)}")

    base = set()
    for r in recs.values():
        if r["tree"] == "base" and is_valid(r):
            base.update(r["assets"])
    mod = set()
    for r in recs.values():
        if r["tree"] == "mod" and is_valid(r):
            mod.update(r["assets"])
    if not (base and mod):
        return

    overlap = mod & base
    absent = mod - base
    hard = {a for a in absent if a.split(":", 1)[0] in UNCONVERTIBLE}
    print()
    print(f"mod distinct             = {len(mod)}")
    print(f"with exact twin in base  = {len(overlap)}  ({100*len(overlap)/len(mod):.1f}%)")
    print(f"absent from base         = {len(absent)}")
    print(f"  -> NON-CONVERTIBLE     = {len(hard)}")
    print(f"  -> convertible (IP)    = {len(absent) - len(hard)}")
    print()
    print("non-convertible absent by type:")
    for t, c in Counter(a.split(":", 1)[0] for a in hard).most_common():
        print(f"   {t:6s} {c:>6}")


def view_residual(recs):
    mod = set()
    for r in recs.values():
        if r["tree"] == "mod" and is_valid(r):
            mod.update(r["assets"])
    base = set()
    for r in recs.values():
        if r["tree"] == "base" and is_valid(r):
            base.update(r["assets"])
    hard = sorted(a for a in (mod - base) if a.split(":", 1)[0] in UNCONVERTIBLE)
    for a in hard:
        print(a)


# ------------------------------------------------------------------ convert
# Phase 1. One child process per archive: even with the MessageBox patch, a modal
# that escapes becomes one marked-failed archive instead of a hung sweep.


def driver_sig(rwtx_dir=None, sound_dir=None, geom_dir=None, csn_dir=None, text_dir=None):
    """The inputs a record was produced from, as
    "<size>:<mtime>[|rwtx:...][|sound:...][|geom:...][|csn:...][|text:...]".

    Without the driver half, the resume check cannot see a rebuilt converter: the
    source archive is unchanged, so a record written by the *previous* binary still
    reads as fresh and every fix to the driver becomes a silent no-op on an
    incremental run. Same (size, mtime) idiom the ledger uses for sources.

    The --rwtx half is the same argument one step further out: re-emitting the
    payloads changes what the driver writes without touching the driver binary or
    the source, so without it a re-emit would be invisible and the tree would keep
    an older transcode forever. --sound's, --geom's, --csn's and --text's indexes
    are the same argument again.
    """
    try:
        st = os.stat(DRIVER)
        sig = f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        sig = ""
    for tag, d in (("rwtx", rwtx_dir), ("sound", sound_dir), ("geom", geom_dir),
                   ("csn", csn_dir), ("text", text_dir)):
        if d is None:
            continue
        try:
            st = os.stat(os.path.join(d, "index.tsv"))
            sig += f"|{tag}:{st.st_size}:{int(st.st_mtime)}"
        except OSError:
            sig += f"|{tag}:missing"
    return sig


def convert_log_era(rec):
    """True when the driver actually received --rwtx, --sound, --geom, --csn or --text.

    Not the same as "rwtx_dir is set", and the difference is not academic:
    convert_archive records the requested directory but passes it to the driver
    only on a real conversion. So a `--residue-only --rwtx` record carries
    an *un-swept* `leftover` under a `driver_sig` byte-identical to a real swept
    run's. Reading the presence of rwtx_dir as "substitution was applied"
    mislabels exactly that record - which is also the one record that can make
    convert's resume treat a never-done conversion as fresh.
    """
    return (bool(rec.get("rwtx_dir") or rec.get("sound_dir") or rec.get("geom_dir")
                 or rec.get("csn_dir") or rec.get("text_dir"))
            and not rec.get("residue_only"))


def load_convert_log(rwtx=None, residue_only=None):
    """Last record per archive key, optionally narrowed to one configuration.

    The log is append-only, so the default is last-wins: "the configuration that
    ran last". That is what convert's resume needs, and it is **not** a statement
    about `out/`. driver_sig folds in the --rwtx index, so an un-swept run
    supersedes every swept record - and gate_phase1.py has to run un-swept, since
    its coverage check requires `leftover` to hold every unconvertible-coded asset
    and a substitution removes its pair. After any gate run, last-wins therefore
    reports the un-swept residue.

    rwtx=True  -> last-wins among records where substitution was applied
    rwtx=False -> last-wins among records where it was not

    Pass rwtx=True to read the swept state deliberately instead of by luck.

    residue_only narrows to dry runs (True) or real conversions (False). Only a
    real conversion writes out/, so it is the one a real run's resume must be
    judged against - a dry-run sweep in between (the gate does one) says nothing
    about what out/ holds, and must not force a 248-archive re-conversion.
    """
    out = {}
    if not os.path.exists(CONVERT_LOG):
        return out
    with open(CONVERT_LOG, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rwtx is not None and convert_log_era(r) != rwtx:
                continue
            if residue_only is not None and bool(r.get("residue_only")) != residue_only:
                continue
            out[r["key"]] = r
    return out


def append_convert_log(rec):
    os.makedirs(WORKDIR, exist_ok=True)
    with open(CONVERT_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")


def convert_targets(args, recs):
    """(rel, record) for this run. Unknown rels are reported, not guessed."""
    if args.all:
        rels = sorted(r["rel"] for r in recs.values()
                      if r["tree"] == "mod" and is_valid(r))
    else:
        rels = list(args.archive)
    picked = []
    for rel in rels:
        rec = recs.get("mod:" + rel)
        if rec is None:
            print(f"  ! not in ledger, skipping: {rel}", file=sys.stderr)
            continue
        picked.append((rel, rec))
    return picked


def rwtx_index_counts(rwtx_dir):
    """{mod_rel: rows} from an emit index.

    The driver reports how many overrides it applied; comparing that against what
    was emitted is the check that a substitution actually happened. It has no
    false positives - a .HIP carries no RWTX, and neither do the mod archives
    whose textures are already Xbox-shaped - and it still catches a stale index,
    a mis-targeted emit, or IP silently discarding the replacement.
    """
    counts = Counter()
    with open(os.path.join(rwtx_dir, "index.tsv"), encoding="utf-8") as fh:
        for line in fh:
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 3 and parts[0] != "mod_rel":
                counts[parts[0]] += 1
    return counts


def convert_archive(rel, timeout, residue_only, rwtx_dir=None, outdir=OUTDIR, sound_dir=None,
                    geom_dir=None, csn_dir=None, text_dir=None):
    """Run the driver on one archive. Returns a log record; never raises.

    `outdir` exists for the gate, which converts its sample into a scratch tree:
    a check must not overwrite the artifact it certifies.
    """
    key = "mod:" + rel
    src = os.path.join(MOD_ROOT, rel)
    out = os.path.join(outdir, rel)
    started = time.time()
    # A residue-only run measures, it does not substitute, so it must not claim the
    # swept signature: the driver never receives --rwtx on that path (see below), and
    # a sig that says otherwise is indistinguishable from a real swept run while
    # holding un-swept leftover. That single record is what convert_log_era() exists
    # to disbelieve, and what could make convert's resume treat an undone conversion
    # as fresh. Keep the two uses derived from one value so they cannot drift again.
    effective_rwtx = rwtx_dir if not residue_only else None
    effective_sound = sound_dir if not residue_only else None
    effective_geom = geom_dir if not residue_only else None
    effective_csn = csn_dir if not residue_only else None
    effective_text = text_dir if not residue_only else None
    rec = {"key": key, "rel": rel, "in_path": src,
           "out_path": None if residue_only else out, "residue_only": residue_only,
           "driver_sig": driver_sig(effective_rwtx, effective_sound, effective_geom,
                                    effective_csn, effective_text)}
    if rwtx_dir is not None:
        rec["rwtx_dir"] = rwtx_dir
    if sound_dir is not None:
        rec["sound_dir"] = sound_dir
    if geom_dir is not None:
        rec["geom_dir"] = geom_dir
    if csn_dir is not None:
        rec["csn_dir"] = csn_dir
    if text_dir is not None:
        rec["text_dir"] = text_dir
    try:
        st = os.stat(src)
        rec["src_size"] = st.st_size
        rec["src_mtime"] = int(st.st_mtime)
    except OSError as ex:
        rec.update(status="failed", error=f"stat: {ex}")
        rec["duration_ms"] = int((time.time() - started) * 1000)
        return rec

    if not residue_only:
        os.makedirs(os.path.dirname(out), exist_ok=True)
    cmd = [DRIVER, "--in", src, "--out", out] + (["--dry-run"] if residue_only else [])
    if effective_rwtx is not None:
        cmd += ["--rwtx", effective_rwtx]
    if effective_sound is not None:
        cmd += ["--sound", effective_sound]
    if effective_geom is not None:
        cmd += ["--geom", effective_geom]
    if effective_csn is not None:
        cmd += ["--csn", effective_csn]
    if effective_text is not None:
        cmd += ["--text", effective_text]
    try:
        # utf-8 + replace: the JSON line is ASCII by construction, but a crash can
        # put anything on stderr, and a decode error here would escape as a raise.
        p = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        rec.update(status="failed", error=f"timeout after {timeout}s (child killed)")
        rec["duration_ms"] = int((time.time() - started) * 1000)
        return rec
    except OSError as ex:
        rec.update(status="failed", error=f"spawn: {ex}")
        rec["duration_ms"] = int((time.time() - started) * 1000)
        return rec

    rec["exit_code"] = p.returncode
    line = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else ""
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        payload = None
    if payload is None:
        rec.update(status="failed",
                   error=f"driver produced no JSON (rc={p.returncode}): "
                         f"{(p.stderr or p.stdout).strip()[:300]}")
    else:
        rec.update(payload)
        if not rec.get("status"):
            rec["status"] = "ok" if p.returncode == 0 else "failed"
        # Guard against older drivers reporting build errors with status "ok".
        if rec.get("build_errors") and rec["status"] != "failed":
            rec.update(status="failed", error=f"build_errors: {rec['build_errors'][:3]}")
    if residue_only and rec.get("status") == "ok":
        rec["status"] = "residue"
    rec["duration_ms"] = int((time.time() - started) * 1000)
    return rec


def convert(args, recs):
    """Phase 1 verb. Resumable on (size, mtime), like scan - but its own log."""
    if not args.all and not args.archive:
        print("convert: select targets with --archive REL (repeatable) or --all",
              file=sys.stderr)
        return 2
    if not os.path.isdir(MOD_ROOT):
        print(f"convert: input tree missing: {MOD_ROOT}", file=sys.stderr)
        return 2
    if not os.path.exists(DRIVER):
        print(f"convert: driver not built: {DRIVER}\n  build it with: bash build.sh",
              file=sys.stderr)
        return 2

    log = load_convert_log(residue_only=args.residue_only)
    targets = convert_targets(args, recs)
    if not targets:
        print("convert: nothing to do", file=sys.stderr)
        return 2

    rwtx_dir = os.path.abspath(args.rwtx) if args.rwtx else None
    sound_dir = os.path.abspath(args.sound) if args.sound else None
    geom_dir = os.path.abspath(args.geom) if args.geom else None
    csn_dir = os.path.abspath(args.csn) if args.csn else None
    text_dir = os.path.abspath(args.text) if args.text else None
    expected = Counter()
    for flag, d in (("rwtx", rwtx_dir), ("sound", sound_dir), ("geom", geom_dir),
                    ("csn", csn_dir), ("text", text_dir)):
        if d is None or args.residue_only:
            continue
        if not os.path.isfile(os.path.join(d, "index.tsv")):
            print(f"convert: --{flag} has no index.tsv: {d}\n"
                  f"  emit it with: python hport.py {flag} --emit {d}",
                  file=sys.stderr)
            return 2
        expected.update(rwtx_index_counts(d))
    # The signature convert_archive records - it never hands a dry run --rwtx,
    # --sound, --geom, --csn or --text, so neither may the comparison, or a dry run never resumes.
    sig = driver_sig() if args.residue_only else driver_sig(rwtx_dir, sound_dir, geom_dir,
                                                            csn_dir, text_dir)
    n_ok = n_failed = n_skipped = leftover_occurrences = 0
    for rel, _rec in targets:
        try:
            st = os.stat(os.path.join(MOD_ROOT, rel))
        except OSError:
            st = None           # gone since the scan: convert_archive records why
        prev = log.get("mod:" + rel)
        fresh = (prev and st
                 and prev.get("src_size") == st.st_size
                 and prev.get("src_mtime") == int(st.st_mtime)
                 and prev.get("driver_sig") == sig
                 and (prev.get("status") == "ok"
                      or (args.residue_only and prev.get("status") == "residue")))
        if fresh and not args.force:
            n_skipped += 1
            print(f"  = {rel} (unchanged)")
            continue

        entry = convert_archive(rel, args.timeout, args.residue_only, rwtx_dir,
                                sound_dir=sound_dir, geom_dir=geom_dir, csn_dir=csn_dir,
                                text_dir=text_dir)
        want = expected.get(rel, 0)
        if entry.get("status") != "failed" and entry.get("rwtx_overrides") != want:
            entry["status"] = "failed"
            entry["error"] = (f"overrides: {entry.get('rwtx_overrides')} applied, "
                              f"{want} emitted for this archive (--rwtx + --sound + --geom + --csn + --text)")
        append_convert_log(entry)
        leftover_occurrences += entry.get("leftover_occurrences") or 0
        if entry.get("status") == "failed":
            n_failed += 1
            print(f"  ! {rel} FAILED: {entry.get('error')}")
        else:
            n_ok += 1
            print(f"  + {rel} {entry.get('status')} "
                  f"assets={entry.get('assets')} "
                  f"leftover={entry.get('leftover_occurrences')} {entry.get('duration_ms')}ms")

    print(f"\nconvert: {n_ok} ok, {n_failed} failed, {n_skipped} skipped; "
          f"{leftover_occurrences} leftover occurrences")
    print(f"log: {CONVERT_LOG}")
    if n_failed:
        return 3
    return 1 if leftover_occurrences else 0


# ------------------------------------------------------------------ compare
# Phase 3 item 1, measurement only: for every unconvertible asset that has a
# retail twin, compare the mod's payload against the twin's. Writes nothing
# unless --tsv is given, and touches neither the ledger nor the convert log.
#
#   identical  byte-equal payloads: the asset is platform-neutral and the current
#              output already carries the right bytes - there was never a defect.
#   sw16/sw32  the mod payload, byteswapped, reproduces the retail one: the same
#              content in the other dialect, so the mod did not change it.
#   differs    neither. AMBIGUOUS, and it must be read as a bound: a byteswap
#              match proves the mod did not change the asset, a non-match proves
#              nothing of the sort (FORMAT.md F7 - a byteswap does not convert
#              these payloads at all, so an untouched asset lands here too).
#   zero       an empty payload on either side. Nothing to compare, and the
#              writer's layer-tail rule keys on data.Length != 0 (HipFile.cs:389).


def swap16(data):
    """Byteswapped copy, or None when the length does not divide by two."""
    if len(data) % 2:
        return None
    a = array.array("H")
    a.frombytes(data)
    if a.itemsize != 2:      # pinned by a selftest case; never guessed
        return None
    a.byteswap()
    return a.tobytes()


def swap32(data):
    """Byteswapped copy, or None when the length does not divide by four."""
    if len(data) % 4:
        return None
    a = array.array("I")
    a.frombytes(data)
    if a.itemsize != 4:
        return None
    a.byteswap()
    return a.tobytes()


def classify(mod, ret):
    """Which of the four classes a (mod payload, retail payload) pair falls in."""
    if not mod or not ret:
        return "zero"
    if mod == ret:
        return "identical"
    if len(mod) == len(ret):
        if swap16(mod) == ret:
            return "sw16"
        if swap32(mod) == ret:
            return "sw32"
    return "differs"


def check_scan(data, rel, entries):
    """The precondition that retires the magic-scan risk, as an error string.

    A scan that found the wrong NUMBER of entries cannot be trusted to have found
    the right OFFSETS, and a comparison run against a mis-located payload would
    report a difference that is an artifact of the parser. Cheap, and it fails
    loudly instead of quietly biasing the measurement toward "differs".
    """
    pcnt = parse_chunks(data)["pcnt"]
    if pcnt is not None and len(entries) != pcnt:
        return f"{rel}: parsed {len(entries)} entries, PCNT says {pcnt} - extents unusable"
    return ""


def base_index(recs, keep=lambda pair: True):
    """{`type:name`: set of retail rels shipping it}, for the pairs `keep` accepts."""
    out = defaultdict(set)
    for r in recs.values():
        if r["tree"] == "base" and is_valid(r):
            for a in r["assets"]:
                if keep(a):
                    out[a].add(r["rel"])
    return out


def twin_rel(rel, cands):
    """The retail archive a mod asset's twin is read from: the same rel when retail
    ships the pair there, else the first rel that does, or None when none does.
    One rule for every verb that reads twins, so their numbers predict each other."""
    if not cands:
        return None
    return rel if rel in cands else sorted(cands)[0]


def substitutable(recs, log):
    """(targets, base_of, missing) - the set the gate reconciles, and twin homes.

    The set is the driver's runtime residue minus the parser's, intersected with
    the retail tree. The parser's is unconvertible-by-code AND absent from base
    (view_residual); what is left is unconvertible with a twin present -
    including the 8 pairs whose code is not in UNCONVERTIBLE but which Industrial
    Park refused as a class. Keying on UNCONVERTIBLE alone silently loses them.
    """
    base_of = base_index(recs)
    base_all = set(base_of)

    targets, missing = {}, []
    for r in recs.values():
        if r["tree"] != "mod" or not is_valid(r):
            continue
        entry = log.get(r["key"])
        if entry is None:
            missing.append(r["rel"])
            continue
        hard = {a for a in set(r["assets"])
                if a.split(":", 1)[0] in UNCONVERTIBLE and a not in base_all}
        pairs = sorted((set(entry.get("leftover") or []) - hard) & base_all)
        if pairs:
            targets[r["rel"]] = pairs
    return targets, base_of, missing


def compare(recs, args):
    """Phase 3 item 1, measure-only. Exit 2 when an extent cannot be trusted."""
    if not os.path.isdir(GAME_ROOT) or not os.path.isdir(MOD_ROOT):
        print("compare: an input tree is missing; see GAME_ROOT/MOD_ROOT",
              file=sys.stderr)
        return 2

    # rwtx=False: this verb asks what the MOD SOURCE contains that retail could
    # supply a twin for, and that is a property of the source tree - it does not
    # change with how much of it has been converted. Last-wins would make the answer
    # depend on which configuration ran last: measured 2026-09-22, the substitutable
    # set reads 29,843 from the source era but 18,269 from the swept era, because a
    # substitution removes its pair from `leftover`. Same tree, different number.
    log = load_convert_log(rwtx=False)
    targets, base_of, missing = substitutable(recs, log)
    if missing:
        print(f"compare: no convert-log record for {len(missing)} mod archives. "
              f"It is derived - rebuild it with:\n"
              f"  python hport.py convert --all --residue-only", file=sys.stderr)
        return 2
    if not targets:
        print("compare: no substitutable pairs in the ledger", file=sys.stderr)
        return 2

    # Twin resolution is twin_rel's - the rule a same-rel substitution would
    # follow, so the numbers predict it.
    plan = {}
    need = defaultdict(set)
    for rel, pairs in targets.items():
        rows = []
        for p in pairs:
            rr = twin_rel(rel, base_of.get(p))
            if rr is None:
                continue
            rows.append((p, rr))
            need[rr].add(p)
        plan[rel] = rows

    # Retail first, one read per archive, keeping only the payload bytes the plan
    # needs: the distinct set is ~5k payloads even though occurrences are ~30k.
    n_files = n_unlocated = 0
    retail = {}
    for rr in sorted(need):
        with open(os.path.join(GAME_ROOT, rr), "rb") as fh:
            data = fh.read()
        entries = parse_entries(data)
        err = check_scan(data, rr, entries)
        if err:
            print(f"compare: {err}", file=sys.stderr)
            return 2
        n_files += 1
        first = {}
        for t, n, off, size in entries:
            key = f"{t}:{n}"
            if key not in need[rr] or key in first:
                continue
            if off + size > len(data):
                print(f"compare: {rr}: {key} payload {off}+{size} runs past EOF",
                      file=sys.stderr)
                return 2
            first[key] = data[off:off + size]
        for p in need[rr]:
            if p in first:
                retail[(rr, p)] = first[p]
            else:
                n_unlocated += 1

    per_type = defaultdict(Counter)
    mod_bytes, retail_bytes = defaultdict(int), defaultdict(int)
    detail = []
    n_cmp = same_rel = dup = 0
    for rel in sorted(plan):
        if not plan[rel]:
            continue
        with open(os.path.join(MOD_ROOT, rel), "rb") as fh:
            data = fh.read()
        entries = parse_entries(data)
        err = check_scan(data, rel, entries)
        if err:
            print(f"compare: {err}", file=sys.stderr)
            return 2
        n_files += 1

        first, seen = {}, set()
        for t, n, off, size in entries:
            key = f"{t}:{n}"
            if key in seen:
                dup += 1        # a repeat is itself a finding, so count it
                continue
            seen.add(key)
            first[key] = (off, size)
        for p, rr in plan[rel]:
            if p not in first:
                continue
            off, size = first[p]
            mod = data[off:off + size]
            ret = retail.get((rr, p))
            if ret is None:
                n_unlocated += 1
                continue
            cls = classify(mod, ret)
            typ = p.split(":", 1)[0]
            per_type[typ][cls] += 1
            mod_bytes[typ] += len(mod)
            retail_bytes[typ] += len(ret)
            n_cmp += 1
            if rr == rel:
                same_rel += 1
            if args.tsv:
                detail.append(f"{rel}\t{p}\t{rr}\t{off}\t{size}\t{len(ret)}\t{cls}")

    print(f"compare: {n_cmp} occurrences, {len(plan)} mod archives, "
          f"{n_files} files read")
    if n_unlocated:
        print(f"  ! {n_unlocated} pairs had no twin payload locatable in the retail tree")
    print()
    print(f"{'type':6s} {'occ':>7} {'identical':>10} {'sw16':>7} {'sw32':>7} "
          f"{'differs':>8} {'zero':>5} {'mod MiB':>9} {'retail MiB':>11}")
    tot = Counter()
    for typ in sorted(per_type, key=lambda t: (-sum(per_type[t].values()), t)):
        c = per_type[typ]
        tot.update(c)
        print(f"{typ:6s} {sum(c.values()):>7} {c['identical']:>10} {c['sw16']:>7} "
              f"{c['sw32']:>7} {c['differs']:>8} {c['zero']:>5} "
              f"{mod_bytes[typ] / 1048576:>9.1f} {retail_bytes[typ] / 1048576:>11.1f}")
    print(f"{'TOTAL':6s} {sum(tot.values()):>7} {tot['identical']:>10} "
          f"{tot['sw16']:>7} {tot['sw32']:>7} {tot['differs']:>8} {tot['zero']:>5} "
          f"{sum(mod_bytes.values()) / 1048576:>9.1f} "
          f"{sum(retail_bytes.values()) / 1048576:>11.1f}")
    print()
    if sum(tot.values()) != n_cmp:
        print(f"compare: classification leak - {sum(tot.values())} classified, "
              f"{n_cmp} compared", file=sys.stderr)
        return 1
    if n_cmp:
        print(f"same-rel twins: {same_rel} of {n_cmp} ({100.0 * same_rel / n_cmp:.1f}%)")
    if dup:
        print(f"duplicate pairs dropped after their first occurrence: {dup}")
    print("NOTE: 'differs' is a bound, not a count of mod edits. A byteswap match proves")
    print("      the mod did not change the asset; a non-match proves nothing (F7).")
    print("      'identical' assets need no substitution at all - already correct.")

    if args.tsv:
        path = os.path.abspath(args.tsv)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tpair\tretail_rel\tmod_off\tmod_size\tretail_size\tclass\n")
            for row in detail:
                fh.write(row + "\n")
        print(f"tsv: {path} ({len(detail)} rows)")
    return 0


def swap_words(out, ret):
    """Differing aligned u32 words of two equal-size payloads, by kind.

    (Counter of 'bswap32' | 'bswap16x2' | 'other', Counter of (offset, kind)).
    A word whose output is the byte-reversal of retail's is a field the
    converter left in GameCube order - F7's rule read the other way round: a
    swap match is not proof the content is equal, but a field-level one, at the
    same offset across a type, is a serializer that forgot a field (F35).
    """
    kinds, offs = Counter(), Counter()
    for i in range(0, len(out) - 3, 4):
        a, b = out[i:i + 4], ret[i:i + 4]
        if a == b:
            continue
        if a == b[::-1]:
            k = "bswap32"
        elif a == b[1::-1] + b[3:1:-1]:
            k = "bswap16x2"
        else:
            k = "other"
        kinds[k] += 1
        offs[(i, k)] += 1
    return kinds, offs


def classify_converted(ob, sb, rb):
    """(class, Counter of swapped (offset, kind)) for one IP-converted payload `ob`,
    against its GameCube source `sb` and retail twin `rb` - compare --converted's
    rule, shared with the gate so the two cannot disagree."""
    if ob == rb:
        return "identical", Counter()
    if ob == sb:
        return "gc-passthrough", Counter()
    if len(ob) != len(rb):
        return "size", Counter()
    kinds, offs = swap_words(ob, rb)
    swapped = Counter({k: v for k, v in offs.items() if k[1] != "other"})
    if not swapped:
        return "other", swapped
    return ("swap-only" if not kinds["other"] else "swap+other"), swapped


def compare_converted(recs, args):
    """`compare --converted`: Phase 1/2's semantic check, read-only.

    Every asset Industrial Park converted (a code outside UNCONVERTIBLE) is read
    from out/ and set against its retail twin - same `type:name`, same rel when
    retail has it, else the first rel that does (compare()'s rule). Where the mod
    did not change an asset, IP's conversion of it must be byte-identical to
    what retail ships; that is the whole oracle, and 90% of a 6-archive sample
    meets it. Per pair:

      identical        out == retail
      gc-passthrough   out == the GameCube source and != retail: never converted
      swap-only        same size; every differing word is a byte-swap of retail's
      swap+other       same size; some are, some are not
      other            same size; none are - content (a mod edit) or a new field
      size             sizes differ - content, or a serializer that adds/drops

    assetID, AHDR flags, ADBG alignment and checksum are compared on the side.
    """
    if not os.path.isdir(GAME_ROOT) or not os.path.isdir(OUTDIR):
        print("compare --converted: an input tree or out/ is missing", file=sys.stderr)
        return 2
    base_of = base_index(recs, lambda a: a.split(":", 1)[0] not in UNCONVERTIBLE)

    # Plan from the ledger alone, then read each retail archive once - as compare().
    mods = sorted(r["rel"] for r in recs.values() if r["tree"] == "mod" and is_valid(r))
    plan, need = {}, defaultdict(set)
    for rel in mods:
        for a in set(recs["mod:" + rel]["assets"]):
            rr = twin_rel(rel, base_of.get(a))
            if rr is not None:
                plan[(rel, a)] = rr
                need[rr].add(a)
    retail = {}
    for rr in sorted(need):
        with open(os.path.join(GAME_ROOT, rr), "rb") as fh:
            data = fh.read()
        for e in parse_ahdr(data):
            key = f"{e['type']}:{e['name']}"
            if key in need[rr] and (rr, key) not in retail:
                retail[(rr, key)] = (e, data[e["off"]:e["off"] + e["size"]])

    per_type = defaultdict(Counter)
    swap_offs = defaultdict(Counter)
    meta = defaultdict(Counter)
    detail = []
    n_missing = 0
    for rel in mods:
        opath = os.path.join(OUTDIR, rel)
        if not os.path.exists(opath):
            n_missing += 1
            continue
        with open(opath, "rb") as fh:
            odata = fh.read()
        with open(os.path.join(MOD_ROOT, rel), "rb") as fh:
            sdata = fh.read()
        # The source by assetID, which the conversion keeps (verify asserts it). A name
        # is not an identity - 30 mod names repeat inside an archive with different
        # bytes - so every output asset is measured against its own source.
        src = {e["id"]: sdata[e["off"]:e["off"] + e["size"]] for e in parse_ahdr(sdata)}
        for e in parse_ahdr(odata):
            key = f"{e['type']}:{e['name']}"
            if (rel, key) not in plan:
                continue
            got = retail.get((plan[(rel, key)], key))
            if got is None:
                continue
            re_, rb = got
            ob = odata[e["off"]:e["off"] + e["size"]]
            t = e["type"]
            cls, swapped = classify_converted(ob, src.get(e["id"]), rb)
            swap_offs[t].update(swapped)
            per_type[t][cls] += 1
            for f in ("id", "flags", "align", "checksum"):
                if e[f] != re_[f]:
                    meta[t][f] += 1
            if args.tsv:
                detail.append(f"{rel}\t{key}\t{plan[(rel, key)]}\t{cls}\t{len(ob)}\t{len(rb)}")

    classes = ("identical", "gc-passthrough", "swap-only", "swap+other", "other", "size")
    print(f"compare --converted: {sum(sum(c.values()) for c in per_type.values())} "
          f"IP-converted assets with a retail twin, over {len(mods) - n_missing} outputs")
    print()
    print(f"{'type':6s} {'n':>6} " + " ".join(f"{c:>14s}" for c in classes) + "   swapped fields")
    tot = Counter()
    for t in sorted(per_type, key=lambda x: (-sum(per_type[x].values()), x)):
        c = per_type[t]
        tot.update(c)
        top = ", ".join(f"+{o} {k} x{v}" for (o, k), v in swap_offs[t].most_common(3))
        print(f"{t:6s} {sum(c.values()):>6} " + " ".join(f"{c[k]:>14}" for k in classes)
              + (f"   {top}" if top else ""))
    print(f"{'TOTAL':6s} {sum(tot.values()):>6} " + " ".join(f"{tot[k]:>14}" for k in classes))
    moved = {t: dict(m) for t, m in meta.items() if any(m[f] for f in ("id", "flags", "align"))}
    print()
    print(f"assetID / AHDR flags / ADBG align differing from the twin: {moved or 'none'}")
    print(f"ADBG checksum differing from the twin: "
          f"{sum(m['checksum'] for m in meta.values())} of {sum(tot.values())}")
    if n_missing:
        print(f"  ! {n_missing} mod archives have no output yet", file=sys.stderr)
    if args.tsv:
        path = os.path.abspath(args.tsv)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tpair\tretail_rel\tclass\tout_size\tretail_size\n")
            for row in detail:
                fh.write(row + "\n")
        print(f"tsv: {path} ({len(detail)} rows)")
    return 0


# ------------------------------------------------------------------ residue
# Phase 3, measurement only. The handoff ordered the residue by return; this reads
# each unconvertible payload and reports what it IS, so the work is sized from
# bytes rather than from the handoff's premises. Three of those did not survive
# contact with the data - see FORMAT.md F17/F18 and F24. Writes nothing, and
# touches neither the ledger nor the convert log.


def rw_texture_info(buf):
    """Raster facts of an RWTX payload, or None when it is not a readable TXD.

    Layout taken from the vendor's own definition (RenderWareFile,
    TextureNativeStruct_0001.cs - a Getter), then confirmed byte-for-byte against
    b1/b101.HOP::Particle_cloud in both trees:

        payload -> TextureDictionary(0x16)
                     -> TextureNative(0x15)
                          -> Struct(0x01) : platformType, then the raster fields

    The two branches read different fields, which is why the offsets differ:

        platformType 5 / 8 (Xbox, PC)  width, height as LE u16 at +80, +82
                                       bitDepth +84, mips +85, type +86, comp +87
                                       and only for type 5, a totalMipMapDataSize
                                       at +88 (16384 for the retail 64x64 sample)
        platformType 0x06000000 (GC)   width, height as BE u16 at +92, +94
                                       bitDepth +96, mips +97, type +98, comp +99

    The GC side is big-endian throughout: the vendor's Shared.Switch reverses every
    read there, so a GC field is simply the big-endian reading of the same bytes -
    and byteswapping is NOT a conversion (F7), it is how the source stores them.
    """
    if len(buf) < 12 or struct.unpack_from("<I", buf, 0)[0] != RW_TEXTURE_DICT:
        return None
    if rw_child(buf, RW_TEXTURE_NATIVE, RW_TEXTURE_DICT) is None:
        return None
    st = rw_child(buf, RW_STRUCT, RW_TEXTURE_NATIVE)
    if st is None or st + 4 > len(buf):
        return None

    plat = struct.unpack_from("<I", buf, st)[0]
    if plat in RW_PLAT_XBOX:
        if st + 88 > len(buf):
            return None
        w, h = struct.unpack_from("<HH", buf, st + 80)
        depth, mips, rt, comp = buf[st + 84], buf[st + 85], buf[st + 86], buf[st + 87]
    elif plat == RW_PLAT_GC:
        if st + 100 > len(buf):
            return None
        w, h = struct.unpack_from(">HH", buf, st + 92)
        depth, mips, rt, comp = buf[st + 96], buf[st + 97], buf[st + 98], buf[st + 99]
    else:
        return None

    raster = struct.unpack_from("<I" if plat in RW_PLAT_XBOX else ">I",
                                buf, st + (72 if plat in RW_PLAT_XBOX else 88))[0]
    return {"version": struct.unpack_from("<I", buf, 8)[0], "platform": plat,
            "w": w, "h": h, "bitDepth": depth, "mips": mips, "type": rt,
            "compression": comp, "raster": raster}


def pad32(n):
    """Round up to the 32-byte grid a GameCube sound payload sits on.

    Measured 2026-09-22: payload sizes are multiples of 32 while the declared
    num_adpcm_nibbles/2 generally is not, and ceil32 reproduces the size exactly
    (b1/b101.HOP: 2949->2976, 5459->5472, 5767->5792, 5851->5856, 6320->6336,
    7802->7808, and 5024->5024 already on the grid). Same 32-byte family as the
    RWTX mip tiles (F21), different rule.
    """
    return ((n + 31) // 32) * 32


def sndi_layout(buf):
    """(layout, nSND, nSNDS, nCIN, rows) for an SNDI table, or None.

    The two dialects cannot be confused: no integer n satisfies
    16 + 100n == 12 + 44n, so this is a partition rather than a first-match-wins
    guess. That is worth saying because this repo's recurring defect is a
    classifier that short-circuits - here there is no ordering to get wrong, and
    --selftest asserts the disjointness rather than trusting the reasoning.

    `rows` are the raw entry slices in table order: nSND of them, then nSNDS, then
    nCIN, which is the order the vendor reads (AssetSNDI_GCN_V1.cs:128-131).
    """
    if len(buf) < SNDI_XBOX_HEAD:
        return None
    for layout, head, size in (("gc-table", SNDI_GC_HEAD, SNDI_GC_ENTRY),
                               ("xbox-table", SNDI_XBOX_HEAD, SNDI_XBOX_ENTRY)):
        n = len(buf) - head
        if n < 0 or n % size:
            continue
        n //= size
        if layout == "gc-table":
            ns, _d, nss, ncin = struct.unpack_from(">IIII", buf, 0)
        else:
            ns, nss, ncin = struct.unpack_from("<iii", buf, 0)
        if min(ns, nss, ncin) < 0 or ns + nss + ncin != n:
            continue
        rows = [buf[head + size * i:head + size * (i + 1)] for i in range(n)]
        return layout, ns, nss, ncin, rows
    return None


def sndi_gc_bytes(row):
    """Payload byte length the GC entry declares: ceil(num_adpcm_nibbles / 2)."""
    return (struct.unpack_from(">I", row, 4)[0] + 1) // 2


# Phase 3.2. A sound payload is headerless on both platforms (F28); its SNDI row
# is its only description, and the row names its payload by assetID - the `Sound`
# field, GC +96 big-endian, Xbox +24 little-endian (F40). The Xbox row's first 20
# bytes are a WAVEFORMATEX; retail uses two of its tags.
SND_KINDS = ("SND ", "SNDS")
RB03_HOP = "rb/rb03.HOP"
RB03_STOCK_SND = (0x35AE9460, 0x2407BC86, 0xB837303F, 0x0A622090)
XBOX_PCM = 1
XBOX_ADPCM = 105            # 0x69: mono blocks of 36 bytes, 64 samples each (F42)
XADPCM_BLOCK = 36
XADPCM_SAMPLES = 64
DSP_HEADER = 0x60           # the standard .dsp file header, == the GC row's first 96 bytes


def sndi_rows_by_id(data):
    """{sound assetID: row} over an archive's SNDI tables.

    SND and SNDS rows first, then CIN rows for any id still unnamed: a CIN row is
    the only description of 51 SNDS payloads - cutscene audio - and fits every one
    of them; the other 5 CIN rows name no payload in their archive (F40).
    """
    out = {}
    for e in parse_ahdr(data):
        if e["type"] != "SNDI":
            continue
        parsed = sndi_layout(payload(data, e["off"], e["size"]) or b"")
        if parsed is None:
            continue
        layout, ns, nss, _ncin, rows = parsed
        fmt, at = (">I", 96) if layout == "gc-table" else ("<I", 24)
        for row in rows[:ns + nss]:
            out[struct.unpack_from(fmt, row, at)[0]] = row
        for row in rows[ns + nss:]:
            out.setdefault(struct.unpack_from(fmt, row, at)[0], row)
    return out


def dsp_body(row, raw):
    """(adpcm, headers_stripped, bytes_missing) for a GC payload and its row.

    74 of the mod's payloads are whole .dsp files: one to three copies of a 0x60
    header byte-identical to their own row come first, then the frames. A copy is
    stripped only when it equals the row - never on a guess - and after stripping
    every payload's first frame header equals the row's pred_scale (5,621/5,621).
    Some end 1-6 bytes short of their last frame; the missing nibbles decode as 0.

    None when the row does not describe the payload: the first frame header must be
    the row's pred_scale and no frame may name a coefficient pair past the eighth.
    A row borrowed from another archive can describe a different sound under the
    same id - Teeter_fruit's does, in 13 archives - and decoding through it would
    be noise, so it is refused rather than guessed.
    """
    n = 0
    while raw and raw[:DSP_HEADER] == row[:DSP_HEADER]:
        raw = raw[DSP_HEADER:]
        n += 1
    need = (struct.unpack_from(">I", row, 0)[0] + 13) // 14 * 8
    short = max(0, need - len(raw))
    body = raw + bytes(short)
    if need and (body[0] != struct.unpack_from(">H", row, 62)[0] & 0xFF
                 or any(body[f] >> 4 > 7 for f in range(0, need, 8))):
        return None
    return body, n, short


def dsp_decode(row, raw):
    """GameCube DSP-ADPCM -> exactly num_samples int16s, from the row's own state.

    8-byte frames: a header byte (coefficient pair << 4 | scale exponent), then 14
    signed nibbles, high nibble first. History starts at the row's yn1/yn2.
    None when the row does not describe the payload (dsp_body).
    """
    fit = dsp_body(row, raw)
    if fit is None:
        return None
    body = fit[0]
    nsamp = struct.unpack_from(">I", row, 0)[0]
    coefs = struct.unpack_from(">16h", row, 28)
    h1, h2 = struct.unpack_from(">hh", row, 64)
    out = [0] * nsamp
    k = 0
    for f in range(0, (nsamp + 13) // 14 * 8, 8):
        hdr = body[f]
        scale = 1 << (hdr & 0xF)
        c1 = coefs[2 * (hdr >> 4)]
        c2 = coefs[2 * (hdr >> 4) + 1]
        for b in body[f + 1:f + 8]:
            for nib in (b >> 4, b & 0xF):
                if k == nsamp:
                    break
                if nib >= 8:
                    nib -= 16
                s = (((nib * scale) << 11) + 1024 + c1 * h1 + c2 * h2) >> 11
                s = -32768 if s < -32768 else 32767 if s > 32767 else s
                out[k] = s
                k += 1
                h2, h1 = h1, s
    return out


IMA_STEP = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50,
    55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279,
    307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166, 1282,
    1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871,
    5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818,
    18500, 20350, 22385, 24623, 27086, 29794, 32767)
IMA_INDEX = (-1, -1, -1, -1, 2, 4, 6, 8)


def xadpcm_decode(buf, nsamp=None):
    """Xbox ADPCM (mono) -> int16s. Written from retail's bytes (F42).

    A 36-byte block is `<h` sample, `B` step index, a pad byte, then 32 bytes of
    nibbles, low nibble first. Its 64 samples are the header sample and the first
    63 nibbles - the 64th nibble is never played. That reading is the oracle's,
    not an assumption: against the mod's DSP decode of the same sounds it scores
    22-26 dB, and 64 nibbles per block scores 3-10 (sp/spsb.HOP, sp/spsc.HOP).
    """
    out = []
    for b0 in range(0, len(buf) - XADPCM_BLOCK + 1, XADPCM_BLOCK):
        pred, idx = struct.unpack_from("<hB", buf, b0)
        idx = min(idx, 88)
        out.append(pred)
        for i in range(63):
            byte = buf[b0 + 4 + (i >> 1)]
            n = byte >> 4 if i & 1 else byte & 0xF
            st = IMA_STEP[idx]
            d = st >> 3
            if n & 1:
                d += st >> 2
            if n & 2:
                d += st >> 1
            if n & 4:
                d += st
            pred = pred - d if n & 8 else pred + d
            pred = -32768 if pred < -32768 else 32767 if pred > 32767 else pred
            idx = min(88, max(0, idx + IMA_INDEX[n & 7]))
            out.append(pred)
    return out if nsamp is None else out[:nsamp]


def xadpcm_encode(pcm):
    """int16s -> Xbox ADPCM, the inverse of xadpcm_decode's reading (F43).

    Each block opens on the exact sample it starts at (the header sample is played
    as-is), carries the step index over from the previous block, and codes the
    next 63 greedily, tracking the decoder's own reconstruction so error does not
    accumulate. The unplayed 64th nibble is 0; a short last block pads with 0.
    """
    out = bytearray()
    idx = 0
    for b0 in range(0, len(pcm), XADPCM_SAMPLES):
        blk = pcm[b0:b0 + XADPCM_SAMPLES]
        blk = blk + [0] * (XADPCM_SAMPLES - len(blk))
        pred = blk[0]
        out += struct.pack("<hBx", pred, idx)
        nibs = []
        for x in blk[1:]:
            st = IMA_STEP[idx]
            diff = x - pred
            n = 8 if diff < 0 else 0
            diff = -diff if diff < 0 else diff
            d = st >> 3
            if diff >= st:
                n |= 4
                diff -= st
                d += st
            if diff >= st >> 1:
                n |= 2
                diff -= st >> 1
                d += st >> 1
            if diff >= st >> 2:
                n |= 1
                d += st >> 2
            pred = pred - d if n & 8 else pred + d
            pred = -32768 if pred < -32768 else 32767 if pred > 32767 else pred
            idx = min(88, max(0, idx + IMA_INDEX[n & 7]))
            nibs.append(n)
        nibs.append(0)
        out += bytes(nibs[i] | (nibs[i + 1] << 4) for i in range(0, 64, 2))
    return bytes(out)


def xbox_sound_samples(row, buf):
    """An Xbox row's payload as int16s: PCM16 read directly, 0x69 decoded; else None."""
    tag = struct.unpack_from("<h", row, 0)[0]
    if tag == XBOX_PCM:
        return list(struct.unpack(f"<{len(buf) // 2}h", buf[:len(buf) // 2 * 2]))
    if tag == XBOX_ADPCM:
        return xadpcm_decode(buf)
    return None


def sound_size(row, tag):
    """The Xbox payload length for a GC row's num_samples under `tag`."""
    nsamp = struct.unpack_from(">I", row, 0)[0]
    if tag == XBOX_PCM:
        return 2 * nsamp
    return (nsamp + XADPCM_SAMPLES - 1) // XADPCM_SAMPLES * XADPCM_BLOCK


def xbox_sndi_row(row, tag):
    """One 44-byte Xbox entry (vendor AssetSNDI_XBOX.cs:17-29) for a GC row.

    The WAVEFORMATEX half is retail's own values, the only two shapes it ships
    (F41): PCM `1,1,rate,2·rate,2,16,0,0`, ADPCM `105,1,rate,⌊36·rate/64⌋,36,4,2,64`.
    Flags bit 0 is the GC Loop flag. The Xbox row has no loop points - 561 of the
    mod's 562 loops start at the first sample and lose nothing; the other is flagged.
    """
    nsamp, _nib, rate, loop = struct.unpack_from(">IIIH", row, 0)
    sid = struct.unpack_from(">I", row, 96)[0]
    if tag == XBOX_PCM:
        fmt = (XBOX_PCM, 1, rate, 2 * rate, 2, 16, 0, 0)
    else:
        fmt = (XBOX_ADPCM, 1, rate, rate * XADPCM_BLOCK // XADPCM_SAMPLES, XADPCM_BLOCK, 4,
               2, XADPCM_SAMPLES)
    return struct.pack("<hhiihhhhiIIi8x", *fmt, sound_size(row, tag), sid,
                       1 if loop else 0, 0)


def rb03_stock_sounds(data):
    """RB03 originals missing even from the GameCube disc's SNDI (F40).

    Recover a retail (row, PCM) pair only for the same SND id and name and an
    unedited disc payload. No name-only fallback or substitution in other scenes.
    """
    def sounds(archive):
        return {e["id"]: (e["name"], payload(archive, e["off"], e["size"]))
                for e in parse_ahdr(archive) if e["type"] == "SND " and e["id"] in RB03_STOCK_SND}

    mod = sounds(data)
    if PLAYER_F75 is None:
        gc = gc_iso_read(RB03_HOP)
        if not gc:
            raise ValueError(f"missing GameCube original: {RB03_HOP}")
        original = sounds(gc)
        eligible = {sid for sid in mod if mod[sid] == original.get(sid)}
    else:
        eligible = {sid for rel, sid, src in PLAYER_F75["sound"]
                    if rel == RB03_HOP and src == RB03_HOP.lower()}
    with open(os.path.join(GAME_ROOT, RB03_HOP), "rb") as fh:
        xb = fh.read()
    retail = sounds(xb)
    rows = sndi_rows_by_id(xb)
    described = sndi_rows_by_id(data)
    restored = {}
    for sid in RB03_STOCK_SND:
        if sid in described or sid not in mod or not mod[sid][1] or sid not in eligible:
            continue
        name, pcm = retail.get(sid, (None, None))
        row = rows.get(sid)
        if (name != mod[sid][0] or not pcm or not row
                or struct.unpack_from("<hh", row) != (XBOX_PCM, 1)
                or struct.unpack_from("<I", row, 20)[0] != len(pcm)):
            raise ValueError(f"{RB03_HOP}: missing or invalid Xbox original for {sid:08X}")
        restored[sid] = row, pcm
    return restored


def build_xbox_sndi(gc_buf, tag_of, extra_snd=()):
    """A GC SNDI table rewritten as retail's dialect: `<iii` counts, then one 44-byte
    row per GC row in the same order (SND, SNDS, CIN). `tag_of(sound_id)` says how
    that sound's payload is encoded; the row's dataSize follows from it.

    The CIN rows - cutscene sound, a CSN's streamed SNDS - are counted as SNDS rows,
    as retail describes them: nCIN is 0 in all 63 of its tables, and b1/b101's 26 +
    60 + 4 is retail's 26 + 64 + 0 row for row (F65)."""
    _layout, ns, nss, ncin, rows = sndi_layout(gc_buf)
    encoded = [xbox_sndi_row(r, tag_of(struct.unpack_from(">I", r, 96)[0])) for r in rows]
    encoded[ns:ns] = extra_snd  # resident SND must precede all streamed SNDS
    return struct.pack("<iii", ns + len(extra_snd), nss + ncin, 0) + b"".join(encoded)


def snr_db(got, ref):
    """10·log10(|ref|² / |got − ref|²) over the common length; 99 when identical."""
    n = min(len(got), len(ref))
    sig = sum(x * x for x in ref[:n])
    err = sum((a - b) ** 2 for a, b in zip(got[:n], ref[:n]))
    return 99.0 if err == 0 else 10 * math.log10(max(sig, 1) / err)


def jsp_stem(name):
    """`hb01_hub_all_ext1` -> `hb01_hub_all_ext`.

    The digit suffix is the whole link: the mod ships a level's geometry as
    <level>0..N and retail ships it as <level>0, so the stem is what groups them.
    A name with no digit keeps its own name, so it groups with itself.
    """
    return name.rstrip("0123456789") or name


def jsp_shape(buf):
    """(class, detail, geom_vertex_counts) for a JSP payload.

    Two different assets share the `JSP ` code, and the top-level section says
    which (measured 2026-09-22 over both trees):

        Clump 0x10            a whole level's display geometry
        [0xbeef01, 0xbeef02]  a collision mesh - COLL under 0xbeef01, the JSP
                              marker under 0xbeef02; 0xbeef03 is a third section
                              only the mod has (116 tables, 0 retail; F58)
        World 0x0b            the `BSP ` family, which is not in UNCONVERTIBLE -
                              it reaches this function only from the `jsp` verb

    The per-geometry count is the u32 at +8 of the 0x050e section - BinMeshPLG's
    totalIndices, NOT a vertex count (b1/b101.HOP::newscaster_bind.dff: 13 indices
    over 12 vertices; FORMAT.md F32) - and it is comparable across platforms:
    hb01_hub_all_ext0's first geometry reads 23 in both trees. Retail's section is
    112 bytes where the mod's is 20 (retail carries the index lists, native data
    does not), but the count sits at the same offset in both.
    """
    if not buf or len(buf) < 12:
        return "empty", "", []
    secs = rw_sections(buf)
    roots = [t for d, t, _l, _o, _p in secs if d == 0]
    if not roots:
        return "unparsed", "", []
    if roots[0] == RW_CLUMP:
        geoms = [o for _d, t, _l, o, _p in secs if t == RW_GEOMETRY]
        verts = [struct.unpack_from("<I", buf, o + 12 + 8)[0]
                 for _d, t, _l, o, _p in secs
                 if t == RW_PLATFORM_050E and o + 24 <= len(buf)]
        native = any(t == RW_NATIVE_DATA_PLG for _d, t, _l, _o, _p in secs)
        return (("jsp-clump-native" if native else "jsp-clump"),
                f"{len(geoms)} geoms {sum(verts)} verts", verts)
    if roots[0] == JSP_TAG:
        third = any(t == JSP_TAG3 for _d, t, _l, _o, _p in secs)
        return (("jsp-collision-3sec" if third else "jsp-collision"),
                f"{len(secs)} sections", [])
    if roots[0] == RW_WORLD:
        return "jsp-world", f"{len(secs)} sections", []
    return "jsp-other", f"root=0x{roots[0]:x}", []


def rw_residue_class(typ, buf):
    """(class, detail) for one unconvertible payload, read from its own bytes.

    RWTX  xbox-direct   platformType 5/8 - already Xbox-shaped, nothing to do
          gc-paletted   index + palette; the re-encode Phase 3 has to write
          gc-cmpr       4-bit CMPR (GameCube's DXT1) - a 4bpp raster with no
                        palette region at all
          gc-direct     GC-versioned, anything else

    The RWTX split reads the PAL8/PAL4 bits of rasterFormatFlags, NOT
    bitDepth. `bitDepth <= 8` is true of a 4-bit CMPR texture AND of an 8-bit
    paletted one, so classifying on it reported all 10,134 CMPR occurrences as
    `gc-paletted` - a defect this used to have. Paletted-ness is exactly what
    the vendor tests for (TextureNativeStruct_0001.cs:107).
    MODL  gc-native     carries a NativeDataPLG (0x510) chunk: platform-native
                        geometry, which Industrial Park cannot rebuild at all.
                        Tested BEFORE the version word on purpose - 964 of the
                        mod's 974 native payloads are stamped 0x1400ffff, so a
                        word-first test calls them `xbox` and never looks. That
                        ordering is what made F18 report "only 10 native".
          xbox          residual: root version 0x1400ffff, no native chunk
          gc-custom     root version 0x1003ffff, no native chunk

    The MODL version word is NOT a platform marker (F24): retail ships both words
    across its 6,727 payloads, and both appear on both sides of the identical /
    differs divide. 11,012 of this mod's pairs are byte-identical to their retail
    twin precisely because the word tracks nothing.
    SNDI  gc-table / xbox-table by the measured 16+100n / 12+44n layouts
    SND   zero       every byte is 0 (a silent placeholder, e.g. patFootstepDummy)
          headerless no header of its own; the SNDI entry is its only description
    JSP   see jsp_shape - a Clump and a collision mesh share the code
    """
    if not buf:
        # Not a parse failure: compare() classes these as 'zero' too. The writer's
        # layer-tail rule keys on data.Length != 0 (HipFile.cs:389), so an empty
        # payload is a distinct finding and must not be folded into 'unparsed'.
        return "empty", ""
    if typ == "RWTX":
        info = rw_texture_info(buf)
        if info is None:
            return "unparsed", ""
        if info["platform"] in RW_PLAT_XBOX:
            cls = "xbox-direct"
        elif info["raster"] & (RW_PAL4 | RW_PAL8):
            cls = "gc-paletted"
        elif info["bitDepth"] == 4:
            cls = "gc-cmpr"
        else:
            cls = "gc-direct"
        return cls, (f"0x{info['version']:08x} {info['w']}x{info['h']} "
                     f"depth={info['bitDepth']} mips={info['mips']} "
                     f"type={info['type']} comp={info['compression']}")
    if typ == "MODL":
        if len(buf) < 12:
            return "unparsed", ""
        secs = rw_sections(buf)
        if not secs or secs[0][1] != RW_CLUMP:
            return "unparsed", ""
        ver = struct.unpack_from("<I", buf, 8)[0]
        # Order matters and is asserted in --selftest: native data is platform-native
        # geometry whatever word the clump carries, and 964 of this mod's payloads
        # carry both the chunk and the 0x1400ffff word (F24).
        if any(t == RW_NATIVE_DATA_PLG for _d, t, _l, _o, _p in secs):
            return "gc-native", f"0x{ver:08x} NativeDataPLG_0510"
        if ver == RW_VERSION_XBOX:
            return "xbox", f"0x{ver:08x}"
        return "gc-custom", f"0x{ver:08x}"
    if typ == "SNDI":
        parsed = sndi_layout(buf)
        if parsed is None:
            return "unparsed", ""
        layout, ns, nss, ncin, _rows = parsed
        return layout, f"{ns}+{nss}+{ncin} entries"
    if typ in ("SND ", "SNDS"):
        # The payload carries no header of its own. b1/b101.HOP::B101_Score_buzz_loop
        # starts straight into data (39 11 01 00 17 1e 04 70 ...) and no u32 at 0/4/8
        # reads as a sample count, a nibble count or a sample rate in either
        # endianness - so it is not self-describing, and what it IS can only be read
        # through its SNDI entry. That relation is measured by the `sound` verb,
        # which has the table in scope; here the only honest statement is that the
        # bytes are data with no structure this parser can name.
        if not any(buf):
            return "zero", f"{len(buf)}B"
        return "headerless", f"{len(buf)}B"
    if typ in ("JSP ", "JSPI"):
        cls, det, _verts = jsp_shape(buf)
        return cls, det
    return "n/a", ""


def classify_residue(recs, args):
    """Phase 3 verb, read-only. Exit 2 when an extent cannot be trusted."""
    if not os.path.isdir(MOD_ROOT):
        print(f"classify: input tree missing: {MOD_ROOT}", file=sys.stderr)
        return 2

    todo = sorted((r for r in recs.values() if r["tree"] == "mod" and is_valid(r)),
                  key=lambda r: r["rel"])
    per_type = defaultdict(Counter)
    pairs = defaultdict(set)
    blanks = Counter()
    detail = []
    n_files = n_occ = 0
    for rec in todo:
        rel = rec["rel"]
        with open(os.path.join(MOD_ROOT, rel), "rb") as fh:
            data = fh.read()
        entries = parse_entries(data)
        err = check_scan(data, rel, entries)
        if err:
            print(f"classify: {err}", file=sys.stderr)
            return 2
        n_files += 1
        seen = set()
        for t, n, off, size in entries:
            if t not in UNCONVERTIBLE:
                continue
            pair = f"{t}:{n}"
            if pair in seen:        # occurrences are counted once per archive
                continue
            seen.add(pair)
            raw = payload(data, off, size)
            if raw is None:
                print(f"classify: {rel}: {pair} payload {off}+{size} runs past EOF",
                      file=sys.stderr)
                return 2
            cls, det = rw_residue_class(t, raw)
            per_type[t][cls] += 1
            pairs[(t, cls)].add(pair)
            if cls == "unparsed":
                blanks[pair] = det or rel
            n_occ += 1
            if args.tsv:
                detail.append(f"{rel}\t{pair}\t{t}\t{cls}\t{len(raw)}\t{det}")

    print(f"classify: {n_occ} residue occurrences over {n_files} mod archives")
    print()
    print(f"{'type':6s} {'occ':>7} {'distinct':>9}   class")
    for t in sorted(per_type, key=lambda x: (-sum(per_type[x].values()), x)):
        for cls in sorted(per_type[t], key=lambda c: (-per_type[t][c], c)):
            print(f"{t:6s} {per_type[t][cls]:>7} {len(pairs[(t, cls)]):>9}   {cls}")
    print(f"{'TOTAL':6s} {sum(sum(c.values()) for c in per_type.values()):>7} "
          f"{len({p for s in pairs.values() for p in s}):>9}")
    if blanks:
        print(f"  ! {len(blanks)} pair(s) could not be walked, e.g. "
              f"{sorted(blanks)[0]} ({blanks[sorted(blanks)[0]]})")

    # The 47 silent round-trip fallbacks: AddAssetToDictionary re-serializes every
    # asset at load and byte-compares it, demoting a mismatch to AssetGeneric with
    # no dialog and no ParseErrors entry (ArchiveEditorFunctions.cs:712-747). The
    # log is append-only, so last-wins - summing every record ever written counts
    # each re-run again.
    log = load_convert_log()
    gen, arches = Counter(), set()
    for key, entry in log.items():
        items = set(entry.get("generic") or [])
        if not items:
            continue
        arches.add(entry.get("rel") or key)
        for item in items:
            gen[item.split(":", 1)[0]] += 1
    print()
    print(f"generic fallbacks: {sum(gen.values())} occurrences in {len(arches)} archives")
    for code, c in gen.most_common():
        print(f"   {code:6s} {c:>4}")

    if args.tsv:
        path = os.path.abspath(args.tsv)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tpair\ttype\tclass\tsize\tdetail\n")
            for row in detail:
                fh.write(row + "\n")
        print(f"\ntsv: {path} ({len(detail)} rows)")
    return 0


def _sndi_field_at(off, ns):
    """Name the GC SNDI field a byte offset lands in, for the driver diff.

    Header first (four u32), then the 100-byte entries - entry k is SND-kind while
    k < nSND and SNDS-kind after, which is the vendor's read order. Offsets past
    the last entry are named rather than dropped, so a length change cannot hide.
    """
    if off < SNDI_GC_HEAD:
        for start, name in SNDI_GC_HEAD_FIELDS:
            if start <= off < start + 4:
                return f"header:{name}"
        return "header:?"
    k, within = divmod(off - SNDI_GC_HEAD, SNDI_GC_ENTRY)
    kind = "SND" if k < ns else "SNDS"
    for start, width, name in SNDI_GC_FIELDS:
        if start <= within < start + width:
            return f"{kind}[{name}]"
    return f"{kind}[?]"


def sound_verb(recs, args):
    """Phase 3 verb, read-only: what the sound family is, and what the driver did to it.

    Three measurements, in the order that decides anything:

    1. The layout census, both trees. gc-table vs xbox-table is a partition
       (no integer n satisfies 16+100n == 12+44n), so this cannot be a near-miss.
    2. Whether the SNDI entry really describes its payload. A SND/SNDS payload is
       headerless, so its length is knowable only through the table: the test is
       whether ceil32(ceil(num_adpcm_nibbles/2)) reproduces the archive's payload
       sizes as a multiset, per kind. Exceptions are listed, never averaged away.
    3. What the driver rewrote, attributed to field. An earlier handoff recorded
       "16-bit values that wrap" and "Nothing here is endianness" from a sample;
       attributing every differing byte to the field it landed in either supports
       that or replaces it.
    """
    if not os.path.isdir(MOD_ROOT):
        print(f"sound: input tree missing: {MOD_ROOT}", file=sys.stderr)
        return 2
    roots = {"mod": MOD_ROOT, "base": GAME_ROOT, "out": OUTDIR}

    def read(tree, rel):
        p = os.path.join(roots[tree], rel)
        if not os.path.exists(p):
            return None
        with open(p, "rb") as fh:
            return fh.read()

    def sndi_of(data):
        for t, _n, off, size in parse_entries(data):
            if t == "SNDI":
                return payload(data, off, size)
        return None

    todo = sorted((r for r in recs.values() if r["tree"] == "mod" and is_valid(r)),
                  key=lambda r: r["rel"])
    census = defaultdict(Counter)
    rel_hits = defaultdict(Counter)
    exceptions = []
    cin = [0, 0]        # entries, archives
    fields = Counter()
    detail = []
    n_mod = n_out = n_base = 0
    bytes_diff = bytes_seen = 0
    out_swept = 0       # out/ tables already in retail's dialect (Phase 3.2's sweep)

    for rec in todo:
        rel = rec["rel"]
        data = read("mod", rel)
        if data is None:
            continue
        entries = parse_entries(data)
        raw = sndi_of(data)
        if raw is None:
            continue
        n_mod += 1
        parsed = sndi_layout(raw)
        if parsed is None:
            census["mod"]["unparsed"] += 1
            continue
        layout, ns, nss, ncin, rows = parsed
        census["mod"][layout] += 1
        if layout != "gc-table":
            continue

        # CIN entries are their own kind and have no payload of their own: b1/b103.HOP
        # declares 26 entries (19 SND + 3 SNDS + 4 CIN) against 22 payloads, so
        # folding them in with SNDS invents four payloads that do not exist. They are
        # counted and reported, never compared.
        for kind, sub in (("SND ", rows[:ns]), ("SNDS", rows[ns:ns + nss]),
                          ("CIN ", rows[ns + nss:])):
            if not sub:
                continue
            if kind == "CIN ":
                cin[0] += len(sub)
                cin[1] += 1
                continue
            declared = Counter(pad32(sndi_gc_bytes(r)) for r in sub)
            actual = Counter(s for t, _n, _o, s in entries if t == kind)
            h = rel_hits[kind]
            h["matched"] += sum((declared & actual).values())
            h["elems"] += max(sum(declared.values()), sum(actual.values()))
            if declared == actual:
                h["exact"] += 1
            else:
                h["differs"] += 1
                only_d = sorted((declared - actual).elements())
                only_a = sorted((actual - declared).elements())
                h["unmatched"] += len(only_d) + len(only_a)
                if len(exceptions) < 10 and kind == "SND ":
                    exceptions.append((rel, kind, len(only_d), len(only_a),
                                       only_d[:3], only_a[:3]))

        for i, r in enumerate(rows):
            if not args.tsv:
                continue
            samp, nib, rate = struct.unpack_from(">III", r, 0)
            loop, fmt = struct.unpack_from(">HH", r, 12)
            sid = struct.unpack_from(">I", r, 96)[0]
            kind = "SND " if i < ns else ("SNDS" if i < ns + nss else "CIN ")
            detail.append(f"{rel}\t{layout}\t{i}\t{kind}\t{samp}\t{nib}\t"
                          f"{sndi_gc_bytes(r)}\t{pad32(sndi_gc_bytes(r))}\t"
                          f"{rate}\t{loop}\t{fmt}\t0x{sid:08x}")

        out = read("out", rel)
        o_raw = sndi_of(out) if out else None
        if o_raw is not None:
            n_out += 1
            o_parsed = sndi_layout(o_raw)
            if o_parsed and o_parsed[0] == "xbox-table":
                out_swept += 1
            elif len(o_raw) == len(raw):
                bytes_seen += len(raw)
                for i in range(len(raw)):
                    if raw[i] != o_raw[i]:
                        bytes_diff += 1
                        fields[_sndi_field_at(i, ns)] += 1

    for r in recs.values():
        if r["tree"] != "base" or not is_valid(r):
            continue
        data = read("base", r["rel"])
        raw = sndi_of(data) if data else None
        if raw is None:
            continue
        n_base += 1
        parsed = sndi_layout(raw)
        census["base"][parsed[0] if parsed else "unparsed"] += 1

    print(f"sound: {n_mod} mod archives carry an SNDI, {n_base} retail, {n_out} read back from out/")
    print()
    print("SNDI layout")
    for tree in ("mod", "base"):
        for k, v in sorted(census[tree].items(), key=lambda x: (-x[1], x[0])):
            print(f"   {tree:5s} {k:12s} {v:>4} archives")
    print()
    print("payload length: ceil32(ceil(num_adpcm_nibbles/2)) vs the archive's own payload sizes")
    for kind in ("SND ", "SNDS"):
        h = rel_hits[kind]
        tot = h["exact"] + h["differs"]
        pct = 100.0 * h["matched"] / h["elems"] if h["elems"] else 0.0
        print(f"   {kind:5s} exact {h['exact']:>4}/{tot:<4} archives; "
              f"{h['matched']}/{h['elems']} elements match ({pct:.2f}%), "
              f"{h['unmatched']} do not")
    if cin[0]:
        print(f"   CIN   {cin[0]:>4} entries in {cin[1]} archives - a table row with "
              f"no payload of its own, counted not compared")
    for rel, kind, nd, na, only_d, only_a in exceptions[:4]:
        print(f"     ! {rel} {kind}: {nd} declared-only {only_d} / "
              f"{na} payload-only {only_a}")
    print()
    print("driver rewrite of the SNDI table (GC reader -> writer, attributed by field)")
    if bytes_seen:
        print(f"   {bytes_diff} differing bytes over {bytes_seen} compared "
              f"({100.0 * bytes_diff / bytes_seen:.3f}%)")
        for name, c in fields.most_common(8):
            print(f"     {name:26s} {c:>6} bytes")
    elif out_swept:
        print(f"   none to attribute: {out_swept} of {n_out} out/ tables are already xbox-table "
              f"(sound --emit + convert --sound); F30 describes an un-swept output")
    else:
        print("   no comparable out/ payload found")

    if args.tsv:
        path = os.path.abspath(args.tsv)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tlayout\tindex\tkind\tnum_samples\tnum_adpcm_nibbles\t"
                     "declared_bytes\tpadded\tsample_rate\tloop\tformat\tsound_id\n")
            for row in detail:
                fh.write(row + "\n")
        print(f"\ntsv: {path} ({len(detail)} rows)")
    return 0


def pcm16(samples):
    """int16s -> little-endian PCM16 bytes, whatever the host order."""
    a = array.array("h", samples)
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes()


def retail_snd_budget(recs):
    """(bytes, rel): the most in-RAM sound one retail archive carries (F44).

    A `SND ` payload is loaded with its archive; an `SNDS` one is streamed, so only
    SND counts. The budget is read from retail every run rather than written down:
    it is a property of the tree, and 4.07 MiB (rb/rb03.HOP) is what it reads today.
    """
    best = (0, "")
    for r in recs.values():
        if r["tree"] != "base" or not is_valid(r):
            continue
        with open(os.path.join(GAME_ROOT, r["rel"]), "rb") as fh:
            data = fh.read()
        best = max(best, (sum(e["size"] for e in parse_ahdr(data) if e["type"] == "SND "),
                          r["rel"]))
    return best


def snd_ram_bytes(data, row_for):
    """What an archive's `SND ` payloads would weigh in RAM as PCM16."""
    total = 0
    for e in parse_ahdr(data):
        row = row_for(e["id"]) if e["type"] == "SND " else None
        if row is not None:
            total += sound_size(row, XBOX_PCM)
    return total


def sound_transcode_verb(recs, args):
    """Phase 3.2 verb: `sound --emit DIR` writes the transcodes, `--oracle` checks them.

    Every sound leaves as retail's own vocabulary (F41): PCM16 - the exact decode of
    the DSP-ADPCM - except the `SND ` of an archive whose PCM would exceed the most
    in-RAM sound any retail archive carries, which leaves as Xbox ADPCM (0x69, the
    only other format retail ships). The decision is the user's (2026-09-23): lossy
    only where the budget forces it. Each archive's SNDI is rewritten as retail's
    dialect describing its new payloads, by assetID, so a table and its payloads
    cannot disagree.

    A payload's row is its own archive's when it has one, else the one distinct row
    any other mod archive gives that id; with none, or two that differ, it is
    refused and keeps its GameCube bytes (F40). Exception: RB03's four proven
    originals with no GC row recover their unmodified Xbox rows and PCM together.
    index.tsv is the driver's (`mod_rel, asset_id, payload`); flags.tsv lists what
    the run has to look at.
    """
    if not os.path.isdir(MOD_ROOT):
        print(f"sound: input tree missing: {MOD_ROOT}", file=sys.stderr)
        return 2
    emit = os.path.abspath(args.emit) if args.emit else None
    budget, budget_rel = retail_snd_budget(recs)
    mods = sorted(r["rel"] for r in recs.values() if r["tree"] == "mod" and is_valid(r))

    def read(root, rel):
        with open(os.path.join(root, rel), "rb") as fh:
            return fh.read()

    # Pass 1: every row and every payload by assetID, across the mod.
    rows_of = defaultdict(set)      # sound id -> the distinct GC rows naming it
    kind_at = {}                    # (rel, id) -> the payload's type code
    local = {}                      # rel -> {id: row}
    for rel in mods:
        data = read(MOD_ROOT, rel)
        err = check_scan(data, rel, parse_entries(data))
        if err:
            print(f"sound: {err}", file=sys.stderr)
            return 2
        local[rel] = sndi_rows_by_id(data)
        for sid, row in local[rel].items():
            rows_of[sid].add(row)
        for e in parse_ahdr(data):
            if e["type"] in SND_KINDS:
                kind_at[(rel, e["id"])] = e["type"]
    holders = defaultdict(set)
    for rel, sid in kind_at:
        holders[sid].add(rel)

    def row_for(rel, sid):
        if sid in local[rel]:
            return local[rel][sid]
        cands = rows_of.get(sid, ())
        return next(iter(cands)) if len(cands) == 1 else None

    over = {}
    for rel in mods:
        if any(k == "SND " for (r, _i), k in kind_at.items() if r == rel):
            over[rel] = snd_ram_bytes(read(MOD_ROOT, rel), lambda i: row_for(rel, i)) > budget

    def payload_tag(rel, sid):
        return XBOX_ADPCM if kind_at[(rel, sid)] == "SND " and over.get(rel) else XBOX_PCM

    # Pass 2: transcode, rebuild each SNDI. The same sound ships in many archives
    # (5,607 payloads, 1,964 distinct row+bytes), so each distinct one is decoded
    # and written once, under its content hash, and every index row names that file.
    twins = []                      # (content key, rel, pair, row, tag), for --oracle
    index, flags, checks = [], [], []
    targets, refused, notes = Counter(), Counter(), Counter()
    src_bytes = out_bytes = n_sndi = 0
    done = {}                       # content key -> (published path, bytes if kept)
    for rel in mods:
        data = read(MOD_ROOT, rel)
        ents = parse_ahdr(data)
        rows_here = []              # (asset id, published path)
        stock = rb03_stock_sounds(data) if rel == RB03_HOP else {}
        for e in ents:
            if e["type"] not in SND_KINDS:
                continue
            sid, pair = e["id"], f"{e['type']}:{e['name']}"
            if sid in stock:
                continue
            row = row_for(rel, sid)
            if row is None:
                refused["no row anywhere" if not rows_of.get(sid)
                        else "rows elsewhere disagree"] += 1
                continue
            raw = payload(data, e["off"], e["size"])
            fit = dsp_body(row, raw)
            if fit is None:
                refused["row does not fit payload"] += 1
                continue
            _body, n_hdr, short = fit
            notes["dsp header stripped"] += 1 if n_hdr else 0
            notes["tail short, decoded as 0"] += 1 if short else 0
            if sid not in local[rel]:
                notes["row from another archive"] += 1
            tag = payload_tag(rel, sid)
            key = hashlib.sha1(bytes([tag]) + row + raw).hexdigest()
            if key not in done:
                pcm = dsp_decode(row, raw)
                new = pcm16(pcm) if tag == XBOX_PCM else xadpcm_encode(pcm)
                assert len(new) == sound_size(row, tag), (rel, pair)
                path = os.path.join("by-content", key + ".bin")
                if emit:
                    os.makedirs(os.path.join(emit, "by-content"), exist_ok=True)
                    with open(os.path.join(emit, path), "wb") as fh:
                        fh.write(new)
                if args.oracle:
                    # Read back through its own Xbox row: PCM must be the decode to
                    # the sample, ADPCM as close as 4 bits allow.
                    back = xbox_sound_samples(xbox_sndi_row(row, tag), new)[:len(pcm)]
                    checks.append(("pcm", back == pcm) if tag == XBOX_PCM
                                  else ("adpcm", snr_db(back, pcm) if pcm else 99.0))
                done[key] = (path, new if args.oracle and not emit else None)
            targets[f"{e['type'].strip()}->{'pcm' if tag == XBOX_PCM else 'adpcm'}"] += 1
            src_bytes += len(raw)
            out_bytes += sound_size(row, tag)
            if tag == XBOX_ADPCM:
                flags.append((rel, str(sid), "adpcm-budget"))
            rows_here.append((sid, done[key][0]))
            twins.append((key, rel, pair, row, tag))

        sndi = next((e for e in ents if e["type"] == "SNDI"), None)
        graw = payload(data, sndi["off"], sndi["size"]) if sndi else None
        parsed = sndi_layout(graw) if graw else None
        if parsed and parsed[0] == "gc-table":
            def tag_of(sid, rel=rel):
                if (rel, sid) in kind_at:
                    return payload_tag(rel, sid)
                tags = {payload_tag(h, sid) for h in holders.get(sid, ())}
                if len(tags) != 1:
                    flags.append((rel, str(sid), "no-payload" if not tags else "mixed-tag"))
                return tags.pop() if len(tags) == 1 else XBOX_PCM
            new = build_xbox_sndi(graw, tag_of, [row for row, _ in stock.values()])
            writes = {sid: pcm for sid, (_, pcm) in stock.items()}
            writes[sndi["id"]] = new
            for sid, buf in writes.items():
                path = os.path.join(rel.replace("/", os.sep), f"{sid}.bin")
                if emit:
                    os.makedirs(os.path.dirname(os.path.join(emit, path)), exist_ok=True)
                    with open(os.path.join(emit, path), "wb") as fh:
                        fh.write(buf)
                rows_here.append((sid, path))
                if sid in stock:
                    notes["Xbox originals restored"] += 1
                    if args.oracle:
                        back = read(emit, path) if emit else buf
                        checks.append(("pcm", back == buf and any(xbox_sound_samples(stock[sid][0], back))))
            n_sndi += 1
            for r in parsed[4]:
                sid = struct.unpack_from(">I", r, 96)[0]
                loop, _fmt, lstart = struct.unpack_from(">HHI", r, 12)
                if loop and lstart != 2:
                    flags.append((rel, str(sid), "loop-start-lost"))
                if struct.unpack_from(">I", r, 8)[0] == 0:
                    flags.append((rel, str(sid), "rate-0"))
        index.extend((rel, str(sid), path) for sid, path in rows_here)

    n_made = sum(targets.values())
    print(f"sound: {n_made} payloads transcoded ({len(done)} distinct), "
          f"{sum(refused.values())} refused; {n_sndi} SNDI tables rewritten as xbox-table")
    print(f"  budget: {budget} B of in-RAM SND ({budget_rel}, retail's largest); "
          f"{sum(over.values())} mod archive(s) over it -> their SND as Xbox ADPCM: "
          + ", ".join(sorted(r for r, v in over.items() if v)))
    print()
    for k, v in sorted(targets.items()):
        print(f"  {k:14s} {v:>6}")
    for k, v in refused.most_common():
        print(f"  ! {k:24s} {v:>6}  (GameCube bytes kept)")
    for k, v in notes.most_common():
        if v:
            print(f"  - {k:26s} {v:>6}")
    print(f"\n  payload bytes {src_bytes / 1048576:.1f} MiB -> {out_bytes / 1048576:.1f} MiB")
    fl = Counter(reason for _r, _i, reason in set(flags))
    if fl:
        print("  flagged: " + ", ".join(f"{k} {v}" for k, v in fl.most_common()))

    if args.oracle:
        sound_oracle(recs, twins, checks, lambda key: (
            done[key][1] if done[key][1] is not None else read(emit, done[key][0])))

    if emit:
        with open(os.path.join(emit, "index.tsv"), "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tasset_id\tpayload\n")
            for row in index:
                fh.write("\t".join(row) + "\n")
        with open(os.path.join(emit, "flags.tsv"), "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tasset_id\treason\n")
            for row in sorted(set(flags)):
                fh.write("\t".join(row) + "\n")
        n_files = len(done) + n_sndi + notes["Xbox originals restored"]
        print(f"\nemit: {emit} ({len(index)} index rows over {n_files} files; "
              f"index.tsv, flags.tsv)")
    # PCM is the decode to the sample (F41), so one that does not read back fails the run;
    # ADPCM is lossy by design and only scored.
    return 1 if any(kind == "pcm" and not ok for kind, ok in checks) else 0


def sound_oracle(recs, twins, checks, output_of):
    """Every transcoded sound against its retail twin, decoded - the audio check.

    The twin is twin_rel's, as for textures. It is comparable only at the mod's
    own rate and length; anything else is counted, not scored - a resampled or
    re-cut sound cannot be judged sample by sample. The output side is the emitted
    bytes read back through their own Xbox row, not the decode that made them.
    Retail archives are read once each, grouped, and a score is cached per
    (content, twin): the same sound ships in dozens of archives.

    Read the split, not only the median: an unchanged sound scores 20-60 dB (codec
    noise), one the mod edited scores under 10, and nothing measured lands between.
    """
    pc = [ok for kind, ok in checks if kind == "pcm"]
    ad = sorted(db for kind, db in checks if kind == "adpcm")
    print()
    print(f"round trip, per distinct output: pcm {sum(pc)}/{len(pc)} exact"
          + (f"; adpcm median {ad[len(ad) // 2]:.1f} dB, min {ad[0]:.1f} dB over {len(ad)}"
             if ad else ""))

    base_of = base_index(recs, lambda a: a.startswith(SND_KINDS))
    by_rr = defaultdict(list)
    skip = Counter()
    for key, rel, pair, row, tag in twins:
        rr = twin_rel(rel, base_of.get(pair))
        if rr is None:
            skip["no retail twin"] += 1
        else:
            by_rr[rr].append((key, pair, row, tag))
    scores = defaultdict(list)
    cache = {}
    for rr in sorted(by_rr):
        with open(os.path.join(GAME_ROOT, rr), "rb") as fh:
            d = fh.read()
        rows = sndi_rows_by_id(d)
        got = {}
        for e in parse_ahdr(d):
            k = f"{e['type']}:{e['name']}"
            if e["type"] in SND_KINDS and k not in got and e["id"] in rows:
                got[k] = (rows[e["id"]], payload(d, e["off"], e["size"]))
        for key, pair, row, tag in by_rr[rr]:
            ck = (key, rr, pair)
            if ck not in cache:
                cache[ck] = _twin_score(got.get(pair), row, tag, output_of(key))
            v = cache[ck]
            if isinstance(v, str):
                skip[v] += 1
            else:
                scores["pcm" if tag == XBOX_PCM else "adpcm"].append(v)
    n = sum(len(v) for v in scores.values())
    print(f"oracle vs retail twin: {n} of {len(twins)} transcodes comparable")
    print(f"  {'target':8s} {'n':>6} {'median':>7} {'p10':>7} {'< 10 dB':>8} {'>= 20 dB':>9}")
    for k, v in sorted(scores.items()):
        v.sort()
        print(f"  {k:8s} {len(v):>6} {v[len(v) // 2]:>7.1f} {v[len(v) // 10]:>7.1f} "
              f"{sum(1 for x in v if x < 10):>8} {sum(1 for x in v if x >= 20):>9}")
    for k, c in skip.most_common():
        print(f"  - {k:18s} {c:>6}")


def _twin_score(twin, row, tag, new):
    """dB of an output against its retail twin, or the reason it cannot be scored."""
    if twin is None or twin[1] is None:
        return "twin unreadable"
    trow, traw = twin
    nsamp, _nib, rate = struct.unpack_from(">III", row, 0)
    if struct.unpack_from("<i", trow, 4)[0] != rate:
        return "rate differs"
    ts = xbox_sound_samples(trow, traw)
    if ts is None:
        return "twin format unknown"
    if len(ts) < nsamp or (struct.unpack_from("<h", trow, 0)[0] == XBOX_PCM
                           and len(ts) != nsamp):
        return "length differs"
    if not any(ts[:nsamp]):
        return "silent twin"
    mine = xbox_sound_samples(xbox_sndi_row(row, tag), new)[:nsamp]
    return snr_db(mine, ts[:nsamp])

def jsp_verb(recs, args):
    """Phase 3 verb, read-only: is the mod's level geometry retail's, re-split?

    The mod ships a level's display geometry as several clump JSPs named
    <level><digit>; retail ships one clump JSP per level, named <level>0. Grouping
    the mod's clumps by stem and concatenating their per-geometry vertex counts is
    compared here against the retail clump's list, element for element.

    That is a much stronger test than an equal total, and it is the one that
    decides 110 residue occurrences: if the lists agree, the retail Xbox JSP is the
    Xbox encoding of the same geometry, so substituting it supplies the encoding
    rather than overwriting the mod's content with retail's. If they do not agree,
    the routes are codec work or a substitution of changed content, and this verb's
    job is to say which - not to convert.
    """
    if not os.path.isdir(GAME_ROOT):
        print(f"jsp: input tree missing: {GAME_ROOT}", file=sys.stderr)
        return 2

    def clumps(root, rel):
        """{name: [per-geometry vertex counts]} for the clump JSPs of one archive."""
        p = os.path.join(root, rel)
        if not os.path.exists(p):
            return {}
        with open(p, "rb") as fh:
            data = fh.read()
        out = {}
        for t, n, off, size in parse_entries(data):
            if t != "JSP ":
                continue
            raw = payload(data, off, size)
            cls, _det, verts = jsp_shape(raw) if raw else ("empty", "", [])
            if cls in ("jsp-clump", "jsp-clump-native"):
                out.setdefault(n, []).extend(verts)
        return out

    todo = sorted((r for r in recs.values() if r["tree"] == "mod" and is_valid(r)),
                  key=lambda r: r["rel"])
    verdicts = Counter()
    detail = []
    odd = []
    for rec in todo:
        rel = rec["rel"]
        mod = clumps(MOD_ROOT, rel)
        if not mod:
            continue
        base = clumps(GAME_ROOT, rel)
        groups = defaultdict(list)
        for name, verts in mod.items():
            groups[jsp_stem(name)].extend(verts)
        for name, bverts in sorted(base.items()):
            mv = groups.get(jsp_stem(name))
            if mv is None:
                verdicts["no-mod-group"] += 1
                continue
            if mv == bverts:
                verdicts["exact"] += 1
            elif mv[:len(bverts)] == bverts:
                verdicts["prefix"] += 1
            elif mv[:len(bverts)] == bverts[:len(mv)]:
                verdicts["shorter"] += 1
            else:
                verdicts["differs"] += 1
                if len(odd) < 6:
                    odd.append((rel, name, bverts[:5], mv[:5]))
            detail.append(f"{rel}\t{jsp_stem(name)}\t{name}\t{len(bverts)}\t{sum(bverts)}\t"
                          f"{len(mv)}\t{sum(mv)}\t"
                          f"{'exact' if mv == bverts else 'differs'}")

    print(f"jsp: clump JSPs compared mod-group vs retail, over {len(detail)} level stems")
    for k in ("exact", "prefix", "shorter", "differs", "no-mod-group"):
        if verdicts[k]:
            print(f"   {k:14s} {verdicts[k]:>4}")
    for rel, name, bv, mv in odd:
        print(f"     ! {rel} {name}: retail {bv} vs mod {mv}")

    if args.tsv:
        path = os.path.abspath(args.tsv)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tstem\tretail_name\tretail_geoms\tretail_verts\t"
                     "mod_geoms\tmod_verts\tverdict\n")
            for row in detail:
                fh.write(row + "\n")
        print(f"\ntsv: {path} ({len(detail)} rows)")
    return 0


# ------------------------------------------- geometry values (Phase 3 item 1)
# Is the mod's native (GameCube) geometry retail's, value for value? F32 settled
# the partition at count level; this reads the vertices themselves.
#
# The GameCube native layout is the vendor's reader, not a guess
# (RenderWareFile/Other/NativeDataGC.cs, NativeDataStruct_0001.cs):
#
#   0x0510 > Struct: LE u32 nativeType (6) | LE headerLen | LE dataLen | then BE:
#     s16 unk, s16 meshIndex, s32 unk, s32 nDecl
#     nDecl x {s32 offset, u8 attr, u8 entrySize, u8 indexType (2 u8, 3 u16), u8}
#     one {s32 offset, s32 size} per BinMesh (0x050E) mesh      -> headerLen
#     data: per mesh a GX display list (0x98 strip, BE u16 count, one index per
#           attribute per vertex; 0x00 is a NOP), then the attribute pools
#
# headerLen is exactly 12 + 8*nDecl + 8*nMeshes - which checks the mesh count read
# from the BinMesh. The vendor retries a list that does not parse with one extra
# byte per vertex (its fixFlag, a matrix index on skinned models); so does this,
# but only on a list that fails to end exactly at its declared size.

GC_ATTR = {9: ("pos", 12), 10: ("nrm", 12), 11: ("col", 4), 13: ("uv", 8), 14: ("uv2", 8)}
GC_NATIVE = 6
GX_STRIP = 0x98
RW_NATIVE_GEOMETRY = 0x01000000   # geometry flags: the Struct is a stub


def geometry_list(buf):
    """Per Geometry of a clump, in order: {struct, binmesh, native} offsets.

    rw_sections is depth-first, so a Geometry's children follow it and precede the
    next Geometry; its parent tag alone cannot tell two Geometries apart.
    """
    out = []
    for _d, t, _ln, off, par in rw_sections(buf):
        if t == RW_GEOMETRY:
            out.append({"struct": None, "binmesh": None, "native": None})
        elif out and t == RW_STRUCT and par == RW_GEOMETRY:
            out[-1]["struct"] = off
        elif out and t == RW_PLATFORM_050E:
            out[-1]["binmesh"] = off
        elif out and t == RW_NATIVE_DATA_PLG:
            out[-1]["native"] = off
    return out


def _gc_lists(data, meshes, sizes, extra):
    """(every mesh's strips as lists of index tuples, the matrix byte of each vertex
    in the same order - empty without `extra`), or None if any list fails to end
    exactly at its declared size under this per-vertex layout."""
    stride = extra + sum(sizes)
    out, mtx = [], []
    for moff, msize in meshes:
        i, end, strips = moff, moff + msize, []
        if moff < 0 or end > len(data):
            return None
        while i < end:
            op = data[i]
            if op == 0:
                i += 1
                continue
            if op != GX_STRIP or i + 3 > end:
                return None
            n = struct.unpack_from(">H", data, i + 1)[0]
            i += 3
            if i + n * stride > end:
                return None
            strip = []
            for _ in range(n):
                if extra:
                    mtx.append(data[i])
                j, idx = i + extra, []
                for s in sizes:
                    idx.append(data[j] if s == 1 else struct.unpack_from(">H", data, j)[0])
                    j += s
                strip.append(tuple(idx))
                i += stride
            strips.append(strip)
        out.append(strips)
    return out, mtx


def solid_tris(tris):
    """The triangles with area: three distinct positions. A zero-area triangle is
    never rasterized, and the platforms keep different numbers of them - retail
    172 in bc/bc05.HOP::prawn_bind.dff's first geometry, the GC strips 80, which is
    the whole of that geometry's shortfall against its stub (1,735 vs 1,643)."""
    return [t for t in tris if len({v[0] for v in t}) == 3]


def _strip_tris(strips):
    """Non-degenerate triangles of GX triangle strips, as vertex triples."""
    tris = []
    for s in strips:
        for k in range(len(s) - 2):
            a, b, c = s[k], s[k + 1], s[k + 2]
            if a != b and b != c and a != c:
                tris.append((a, b, c))
    return tris


def gc_native_vertices(buf, g):
    """({verts, tris}, None) for a native Geometry, or (None, reason): refuse, never
    guess. A vertex is the tuple of its attribute values in ATTR_ORDER."""
    if g["binmesh"] is None:
        return None, "no binmesh"
    n_meshes = struct.unpack_from("<I", buf, g["binmesh"] + 16)[0]
    s = g["native"] + 12
    if s + 36 > len(buf):
        return None, "truncated"
    st = struct.unpack_from("<I", buf, s)[0]
    ntype, hlen, dlen = struct.unpack_from("<III", buf, s + 12)
    if st != RW_STRUCT or ntype != GC_NATIVE:
        return None, f"native type {ntype}"
    q = s + 24
    nd = struct.unpack_from(">i", buf, q + 8)[0]
    if hlen != 12 + 8 * nd + 8 * n_meshes:
        return None, f"header {hlen} != decls {nd} + meshes {n_meshes}"
    decls = []
    for k in range(nd):
        doff, attr, size, itype, _u = struct.unpack_from(">iBBBB", buf, q + 12 + 8 * k)
        if GC_ATTR.get(attr, (None, None))[1] != size:
            return None, f"attribute {attr} size {size}"
        if itype not in (2, 3):
            return None, f"index type {itype}"
        decls.append((doff, GC_ATTR[attr][0], size, itype - 1))
    mt = q + 12 + 8 * nd
    meshes = [struct.unpack_from(">ii", buf, mt + 8 * k) for k in range(n_meshes)]
    data = buf[mt + 8 * n_meshes:mt + 8 * n_meshes + dlen]
    if len(data) != dlen:
        return None, "data truncated"

    sizes = [d[3] for d in decls]
    extra = 0
    lists = _gc_lists(data, meshes, sizes, 0)
    if lists is None:
        extra = 1
        lists = _gc_lists(data, meshes, sizes, 1)
    if lists is None:
        return None, "display list does not parse"
    lists, mtx = lists

    bounds = sorted(d[0] for d in decls) + [dlen]
    pools = []
    for doff, name, size, _i in decls:
        end = bounds[bounds.index(doff) + 1]
        fmt = ">4B" if name == "col" else f">{size // 4}f"
        pools.append((name, [struct.unpack_from(fmt, data, o)
                             for o in range(doff, end - size + 1, size)]))
    have = {name: k for k, (name, _p) in enumerate(pools)}

    def value(idx):
        out = []
        for name in ATTR_ORDER:
            k = have.get(name)
            out.append(None if k is None else pools[k][1][idx[k]])
        return tuple(out)

    verts, tris, meshes_out = [], [], []
    try:
        for strips in lists:
            mesh = []
            for s in strips:
                mesh.append(list(range(len(verts), len(verts) + len(s))))
                verts.extend(value(i) for i in s)
            meshes_out.append(mesh)
            tris.extend(tuple(value(i) for i in t) for t in _strip_tris(strips))
    except IndexError:
        return None, "index past its pool"
    kp = have.get("pos")
    pidx = [i[kp] for strips in lists for s in strips for i in s] if kp is not None else None
    k2 = have.get("uv2")
    uv2 = [pools[k2][1][i[k2]] for strips in lists for s in strips for i in s] \
        if k2 is not None else None
    # pidx: each vertex's position-pool slot, where a weighted skin keeps its bones
    # (F49); mtx: its matrix byte, a rigid skin's bone (used[m // 3]), else None.
    # strips: per BinMesh mesh, its strips as indices into verts (the re-encoder's
    # input); uv2: a second UV set per vertex, which ATTR_ORDER leaves out.
    return {"verts": verts, "tris": tris, "extra": extra, "pidx": pidx,
            "mtx": mtx if extra else None, "strips": meshes_out, "uv2": uv2}, None


ATTR_ORDER = ("pos", "nrm", "col", "uv")


def rw_generic_vertices(buf, g):
    """({verts, tris}, None) for a generic (retail-style) Geometry Struct, or
    (None, reason) when its declared contents do not account for every byte."""
    off = g["struct"]
    ln, ver = struct.unpack_from("<II", buf, off + 4)
    p, end = off + 12, off + 12 + ln
    flags, ntri, nv, nmt = struct.unpack_from("<IIII", buf, p)
    if flags & RW_NATIVE_GEOMETRY:
        return None, "native"
    p += 16
    lib = (((ver >> 14) & 0x3FF00) + 0x30000) | ((ver >> 16) & 0x3F) if ver & 0xFFFF0000 else ver << 8
    if lib < 0x34000:
        p += 12                       # ambient/specular/diffuse
    col = uv = nrm = pos = None
    if flags & 0x08:
        col = [struct.unpack_from("4B", buf, p + 4 * i) for i in range(nv)]
        p += 4 * nv
    ntex = (flags >> 16) & 0xFF or (2 if flags & 0x80 else 1 if flags & 0x04 else 0)
    if ntex:
        uv = [struct.unpack_from("<2f", buf, p + 8 * i) for i in range(nv)]
        p += 8 * nv * ntex
    tri_idx = [struct.unpack_from("<4H", buf, p + 8 * i) for i in range(ntri)]
    p += 8 * ntri
    for m in range(nmt):
        has_v, has_n = struct.unpack_from("<II", buf, p + 16)
        p += 24
        if has_v:
            if m == 0:
                pos = [struct.unpack_from("<3f", buf, p + 12 * i) for i in range(nv)]
            p += 12 * nv
        if has_n:
            if m == 0:
                nrm = [struct.unpack_from("<3f", buf, p + 12 * i) for i in range(nv)]
            p += 12 * nv
    if p != end or pos is None:
        return None, f"struct {ln} B, contents account for {p - off - 12}"
    cols = {"pos": pos, "nrm": nrm, "col": col, "uv": uv}
    verts = [tuple(None if cols[a] is None else cols[a][i] for a in ATTR_ORDER)
             for i in range(nv)]
    tris = [(verts[v1], verts[v2], verts[v3]) for v2, v1, _m, v3 in tri_idx]
    return {"verts": verts, "tris": tris}, None


def _near(v):
    """A value with its floats rounded to 1e-3 - float noise vs a real edit."""
    if v is None or isinstance(v[0], int):
        return v
    return tuple(round(x, 3) for x in v)


def geometry_diff(m, r):
    """[] when two decoded geometries carry the same vertices and triangles bit for
    bit, else what differs: an attribute (`pos`, `nrm`, `col`, `uv`), with `~` when
    it is equal once floats are rounded to 1e-3; `pairing` when every attribute's
    values agree but not their combination into vertices; `tri` when the position
    sets of the triangles with area differ (winding ignored - strips alternate it;
    zero-area ones ignored - see solid_tris).

    Sets, not lists: GC indexes each attribute pool separately and retail repeats a
    vertex wherever a seam splits it, so order and multiplicity are encodings.
    """
    out = []
    for k, name in enumerate(ATTR_ORDER):
        a = {v[k] for v in m["verts"]}
        b = {v[k] for v in r["verts"]}
        if a != b:
            out.append(name + "~" if {_near(x) for x in a} == {_near(x) for x in b}
                       else name)
    if not out and set(m["verts"]) != set(r["verts"]):
        out.append("pairing")
    ta = {frozenset(v[0] for v in t) for t in solid_tris(m["tris"])}
    tb = {frozenset(v[0] for v in t) for t in solid_tris(r["tris"])}
    if ta != tb:
        out.append("tri")
    return out


def geometry_vertices(buf, g):
    """One entry point for either platform's Geometry."""
    if g["native"] is not None:
        return gc_native_vertices(buf, g)
    if g["struct"] is None:
        return None, "no struct"
    return rw_generic_vertices(buf, g)


# ------------------------------------ the MODL payload beyond geometry (F49-F52)
# Phase 3 item 1.1: what the re-encoder must transform besides the geometry. Section
# types the vendor enum names (RenderWareFile/Enums/Section.cs), plus Skin, which it
# does not know at all - IP carries it as raw bytes.

RW_MATERIAL = 0x07
RW_MATERIAL_LIST = 0x08
RW_TEXTURE = 0x06
RW_ATOMIC = 0x14
RW_RIGHT_TO_RENDER = 0x1F
RW_SKIN_PLG = 0x116
RW_HANIM_PLG = 0x11E
RW_USER_DATA_PLG = 0x11F
RW_MATFX_PLG = 0x120
RW_CONTAINERS = (RW_EXTENSION, RW_TEXTURE, RW_MATERIAL, RW_MATERIAL_LIST, RW_FRAME_LIST,
                 RW_GEOMETRY, RW_CLUMP, RW_ATOMIC, RW_GEOMETRY_LIST)
RW_NAMES = {RW_STRUCT: "Struct", 0x02: "String", RW_EXTENSION: "Ext", RW_TEXTURE: "Texture",
            RW_MATERIAL: "Material", RW_MATERIAL_LIST: "MatList", RW_FRAME_LIST: "FrameList",
            RW_GEOMETRY: "Geometry", RW_CLUMP: "Clump", RW_ATOMIC: "Atomic",
            RW_GEOMETRY_LIST: "GeomList", RW_RIGHT_TO_RENDER: "RightToRender", 0x105: "Morph",
            0x110: "SkyMipmap", RW_SKIN_PLG: "Skin", RW_HANIM_PLG: "HAnim",
            RW_USER_DATA_PLG: "UserData", RW_MATFX_PLG: "MatEffects",
            RW_PLATFORM_050E: "BinMesh", RW_NATIVE_DATA_PLG: "NativeData"}
SKIN_MATRIX_PAD = (3, 7, 11, 15)   # the w column: garbage on both sides (F49)


def rw_paths(buf, off=0, end=None, path=()):
    """[(path, body)] for every section of a clump; path is ((type, n), ...) from the
    top, n counting that type among its siblings. Only containers are recursed -
    unlike rw_sections, whose depth cap stops above a Texture's extensions, and
    which would read a GameCube skin as sections: it opens with a valid Struct
    header (F49)."""
    end = len(buf) if end is None else end
    out, n = [], Counter()
    while off + 12 <= end:
        t, ln = struct.unpack_from("<II", buf, off)
        e = off + 12 + ln
        if e > end:
            break
        p = path + ((t, n[t]),)
        n[t] += 1
        out.append((p, buf[off + 12:e]))
        if t in RW_CONTAINERS:
            out.extend(rw_paths(buf, off + 12, e, p))
        off = e
    return out


def path_label(p):
    return "/".join(RW_NAMES.get(t, hex(t)) for t, _n in p)


def _geometry_path(i):
    return ((RW_CLUMP, 0), (RW_GEOMETRY_LIST, 0), (RW_GEOMETRY, i))


def skin_body(buf, i):
    """Geometry i's Skin PLG body, or None."""
    return dict(rw_paths(buf)).get(_geometry_path(i) + ((RW_EXTENSION, 0), (RW_SKIN_PLG, 0)))


def stub_vertices(buf, i):
    """Geometry i's Struct numVertices: a native stub's is its position-pool size."""
    s = dict(rw_paths(buf)).get(_geometry_path(i) + ((RW_STRUCT, 0),))
    return struct.unpack_from("<I", s, 8)[0] if s and len(s) >= 12 else None


def gc_skin(body, npos):
    """(skin, None) for a GameCube native Skin PLG body, or (None, reason) - F49.

    LE Struct header {1, len - 12, version} and platform 6, then numBones, numUsed,
    maxWeights, pad, used[numUsed]; per position slot (npos, the stub's
    numVertices) maxWeights bone indices then maxWeights u8 weights of 1/128 (F50),
    both absent when maxWeights is 1 - a rigid skin's bone is the display list's
    matrix byte; numBones big-endian 4x4 inverse matrices; 12 bytes.
    """
    if body is None or npos is None:
        return None, "no skin"
    if len(body) < 20:
        return None, "short"
    t, ln, _ver, plat = struct.unpack_from("<IIII", body)
    if t != RW_STRUCT or ln + 12 != len(body) or plat != GC_NATIVE:
        return None, "not a native skin"
    nb, nu, mw = body[16:19]
    p = 20 + nu
    per = 2 * mw * npos if mw > 1 else 0
    if p + per + 64 * nb + 12 != len(body):
        return None, f"{len(body)} B != bones {nb} used {nu} weights {mw} positions {npos}"
    return {"nb": nb, "nu": nu, "mw": mw, "used": body[20:p],
            "idx": body[p:p + mw * npos] if per else None,
            "w": body[p + mw * npos:p + per] if per else None,
            "mats": struct.unpack_from(f">{16 * nb}f", body, p + per), "tail": body[-12:]}, None


def rw_skin(body, nv):
    """(skin, None) for a generic (retail) Skin PLG body over nv vertices, or
    (None, reason): numBones, numUsed, maxWeights, pad, used[numUsed], nv x 4 bone
    indices, nv x 4 LE float weights, numBones LE 4x4 matrices, 12 bytes."""
    if body is None or nv is None:
        return None, "no skin"
    if len(body) < 4:
        return None, "short"
    nb, nu, mw = body[0:3]
    q = 4 + nu
    if q + 20 * nv + 64 * nb + 12 != len(body):
        return None, f"{len(body)} B != bones {nb} used {nu} vertices {nv}"
    return {"nb": nb, "nu": nu, "mw": mw, "used": body[4:q], "idx": body[q:q + 4 * nv],
            "w": [struct.unpack_from("<4f", body, q + 4 * nv + 16 * v) for v in range(nv)],
            "mats": struct.unpack_from(f"<{16 * nb}f", body, q + 20 * nv),
            "tail": body[-12:]}, None


def skin_quant(ws):
    """The GameCube's u8 weights for four float ones (F50): floor(w * 128), then
    the remainder to 128 one unit each to the non-zero weights in order. Lossy -
    the floats cannot be recovered from the bytes."""
    f = [int(x * 128) for x in ws]
    rem = 128 - sum(f)
    for i, x in enumerate(ws):
        if rem and x > 0:
            f[i] += 1
            rem -= 1
    return bytes(f)


def skin_diff(gk, gv, rk, rv):
    """[] when a GameCube skin says what its retail twin says, else what differs:
    `header` (bone counts, used list), `matrices` (the pad column aside), `vertex`
    (some retail vertex's bones or quantized weights). Retail vertices are reached
    through the mod vertex of the same full value, so this is only meaningful for
    a geometry geometry_diff calls exact."""
    out = []
    if (gk["nb"], gk["nu"], gk["mw"], gk["used"]) != (rk["nb"], rk["nu"], rk["mw"], rk["used"]):
        out.append("header")
    if len(gk["mats"]) != len(rk["mats"]) or any(
            a != b for k, (a, b) in enumerate(zip(gk["mats"], rk["mats"]))
            if k % 16 not in SKIN_MATRIX_PAD):
        out.append("matrices")
    at = defaultdict(list)
    for k, v in enumerate(gv["verts"]):
        at[v].append(k)
    mw, used = gk["mw"], gk["used"]

    def bones(k):
        if mw > 1:
            p = gv["pidx"][k] * mw
            return gk["idx"][p:p + mw] + bytes(4 - mw), gk["w"][p:p + mw] + bytes(4 - mw)
        m = gv["mtx"][k] // 3 if gv["mtx"] else 0
        return (bytes([used[m], 0, 0, 0]) if m < len(used) else None), bytes([128, 0, 0, 0])

    for i, v in enumerate(rv["verts"]):
        want = (rk["idx"][4 * i:4 * i + 4], skin_quant(rk["w"][i]))
        if not any(bones(k) == want for k in at.get(v, ())):
            out.append("vertex")
            break
    return out


def rw_skin_diff(ak, av, bk, bv):
    """skin_diff for two generic skins - a re-encoded one against retail: every
    vertex of b must find a vertex of a of the same value with the same bones and
    the same quantized weights (F50: a u8/128 weight re-quantizes to its byte)."""
    out = []
    if (ak["nb"], ak["nu"], ak["mw"], ak["used"]) != (bk["nb"], bk["nu"], bk["mw"], bk["used"]):
        out.append("header")
    if len(ak["mats"]) != len(bk["mats"]) or any(
            a != b for k, (a, b) in enumerate(zip(ak["mats"], bk["mats"]))
            if k % 16 not in SKIN_MATRIX_PAD):
        out.append("matrices")
    at = defaultdict(list)
    for k, v in enumerate(av["verts"]):
        at[v].append(k)
    for i, v in enumerate(bv["verts"]):
        want = (bk["idx"][4 * i:4 * i + 4], skin_quant(bk["w"][i]))
        if not any((ak["idx"][4 * k:4 * k + 4], skin_quant(ak["w"][k])) == want
                   for k in at.get(v, ())):
            out.append("vertex")
            break
    return out


def rw_frames(buf):
    """[(rotation+position bytes, parent, HAnim body | None)] of a clump's FrameList,
    one per frame in list order; frame k's extension is the FrameList's k-th."""
    paths = dict(rw_paths(buf))
    fl = paths.get(((RW_CLUMP, 0), (RW_FRAME_LIST, 0), (RW_STRUCT, 0)))
    if not fl or len(fl) < 4:
        return []
    nf = struct.unpack_from("<I", fl)[0]
    if len(fl) != 4 + 56 * nf:
        return []
    return [(fl[4 + 56 * k:52 + 56 * k], struct.unpack_from("<i", fl, 52 + 56 * k)[0],
             paths.get(((RW_CLUMP, 0), (RW_FRAME_LIST, 0), (RW_EXTENSION, k),
                        (RW_HANIM_PLG, 0))))
            for k in range(nf)]


def frame_tree_verdict(fm, fr):
    """`same order`, `sibling order` (the same tree - every frame's matrix, HAnim id
    and children - listed in another order), or `differs`. A root HAnim id of -1
    reads as none: retail writes one, the native export does not (F51)."""
    def hid(h):
        v = struct.unpack_from("<i", h, 4)[0] if h and len(h) >= 8 else None
        return None if v == -1 else v

    def flat(fs):
        return [(m, par, hid(h)) for m, par, h in fs]

    def canon(fs):
        kids = defaultdict(list)
        for k, (_m, par, _h) in enumerate(fs):
            kids[par].append(k)

        def c(k):
            return (fs[k][0], fs[k][2], tuple(sorted(c(j) for j in kids[k])))
        return tuple(sorted(c(k) for k in kids[-1]))

    if not fm or len(fm) != len(fr):
        return "differs"
    a, b = flat(fm), flat(fr)
    if a == b:
        return "same order"
    try:
        return "sibling order" if canon(a) == canon(b) else "differs"
    except RecursionError:            # a parent cycle is not a tree
        return "differs"


def _matfx_parts(b):
    """A material MatEffects body as (before, embedded texture's name strings,
    after), or (b, None, b"") when it embeds no texture."""
    if len(b) >= 32 and struct.unpack_from("<I", b, 20)[0] == RW_TEXTURE:
        e = 32 + struct.unpack_from("<I", b, 24)[0]
        names = [x.split(b"\0")[0] for p, x in rw_paths(b[20:e]) if p[-1][0] == 0x02]
        return b[:20], names, b[e:]
    return b, None, b""


def modl_sections(buf, rbuf, mods, rets):
    """[(section, verdict)] for a native MODL against its retail twin, the geometry
    counts already equal; `mods`/`rets` are geom_verb's decodes. Noise is not
    reported as a difference: a material's +8 word and bytes after a string's NUL
    are uninitialised memory on both sides (F52)."""
    mp, rp = dict(rw_paths(buf)), dict(rw_paths(rbuf))
    out = only_in(mp, rp)
    for i, ((_s, m, _w), (_t, r, _x)) in enumerate(zip(mods, rets)):
        gk, why = gc_skin(skin_body(buf, i), stub_vertices(buf, i))
        diff = skin_diff
        if gk is None and why == "not a native skin":     # a re-encoded payload (1.3)
            gk, why = rw_skin(skin_body(buf, i), stub_vertices(buf, i))
            diff = rw_skin_diff
        rk, rwhy = rw_skin(skin_body(rbuf, i), stub_vertices(rbuf, i))
        if why == rwhy == "no skin":
            continue
        if gk is None or rk is None:
            out.append(("skin", f"refused: {'mod' if gk is None else 'retail'}: {why or rwhy}"))
        elif not m or not r or geometry_diff(m, r):
            out.append(("skin", "not judged: the geometry differs"))
        else:
            d = diff(gk, m, rk, r)
            out.append(("skin", "matches retail" if not d else "differs: " + ",".join(d)))
            out.append(("skin kind", f"max weights {gk['mw']}, "
                                     f"{'one bone' if gk['nu'] == 1 else 'several bones'}"))
    fm, fr = rw_frames(buf), rw_frames(rbuf)
    out.append(("frames", frame_tree_verdict(fm, fr)))
    hier = [[h for _m, _p, h in fs if h and len(h) > 12] for fs in (fm, fr)]
    out.append(("HAnim hierarchy", "equal" if hier[0] == hier[1] else "differs"))
    return out + section_verdicts(mp, rp)


def only_in(mp, rp):
    """The sections one side has and the other does not, by path."""
    out = [("only in mod", path_label(p)) for p in sorted(mp.keys() - rp.keys())]
    return out + [("only in retail", path_label(p)) for p in sorted(rp.keys() - mp.keys())]


def section_verdicts(mp, rp):
    """[(section, verdict)] for the sections both path dicts hold: materials,
    textures, MatEffects, Right-To-Render (F52). MODL and JSP share it."""
    out = []
    for p, b in mp.items():
        rb = rp.get(p)
        if rb is None:
            continue
        last = tuple(t for t, _n in p[-3:])
        if last[-2:] == (RW_MATERIAL, RW_STRUCT):
            out.append(("material struct", "equal (the +8 word aside)"
                        if b[:8] + b[12:] == rb[:8] + rb[12:] else "differs"))
        elif last[-2:] == (RW_TEXTURE, 0x02):
            out.append(("texture name", "equal" if b.split(b"\0")[0] == rb.split(b"\0")[0]
                        else "differs"))
        elif last[-2:] == (RW_TEXTURE, RW_STRUCT):
            out.append(("texture flags (mod vs retail)", f"{b.hex()} vs {rb.hex()}"))
        elif last == (RW_MATERIAL, RW_EXTENSION, RW_MATFX_PLG):
            a, z = _matfx_parts(b), _matfx_parts(rb)
            out.append(("material MatEffects", "equal" if b == rb else
                        "equal but its embedded texture (flags, extensions)"
                        if a[0] == z[0] and a[1] == z[1] and a[2] == z[2] else "differs"))
        elif last == (RW_ATOMIC, RW_EXTENSION, RW_RIGHT_TO_RENDER):
            fx = p[:-1] + ((RW_MATFX_PLG, 0),) in rp
            out.append(("atomic skin type (mod vs retail)",
                        f"{struct.unpack_from('<I', b, 4)[0]} vs "
                        f"{struct.unpack_from('<I', rb, 4)[0]}"
                        f"{' (MatEffects)' if fx else ''}"))
    return out


def _clump_atomics(paths):
    return sum(1 for p in paths if len(p) == 2 and p[1][0] == RW_ATOMIC)


def jsp_paths(parts):
    """The rw_paths of a stem's mod clumps as if they were retail's one clump (F32):
    part j's Geometry i and Atomic i become i plus the geometries and atomics of
    the parts before it. Clump-level sections (Clump Struct, FrameList, the GeomList
    Struct, Clump Ext) are part 0's; jsp_sections judges every part's frames."""
    out, g, a = {}, 0, 0
    for j, buf in enumerate(parts):
        paths = dict(rw_paths(buf))
        for p, b in paths.items():
            if len(p) > 1 and p[1][0] == RW_ATOMIC:
                p = p[:1] + ((RW_ATOMIC, p[1][1] + a),) + p[2:]
            elif len(p) > 2 and p[2][0] == RW_GEOMETRY:
                p = p[:2] + ((RW_GEOMETRY, p[2][1] + g),) + p[3:]
            elif j:
                continue
            out[p] = b
        g += len(geometry_list(buf))
        a += _clump_atomics(paths)
    return out


def jsp_sections(parts, rbuf):
    """[(section, verdict)] for a stem's native clump JSPs against retail's clump,
    the geometry counts already equal - Phase 3 item 1.2, modl_sections' question
    for levels. Paired by the concatenated geometry and atomic index (jsp_paths);
    `atomic struct` compares frameIndex, geometryIndex (rebased) and flags, then
    the last word; `frames` asks whether every part's frames are retail's."""
    mp, rp = jsp_paths(parts), dict(rw_paths(rbuf))
    out = only_in(mp, rp)
    g = a = 0
    for buf in parts:
        paths = dict(rw_paths(buf))
        na = _clump_atomics(paths)
        for i in range(na):
            b = paths.get(((RW_CLUMP, 0), (RW_ATOMIC, i), (RW_STRUCT, 0)))
            rb = rp.get(((RW_CLUMP, 0), (RW_ATOMIC, a + i), (RW_STRUCT, 0)))
            if not b or not rb or len(b) < 16 or len(b) != len(rb):
                out.append(("atomic struct", "differs"))
                continue
            f, gi = struct.unpack_from("<II", b)
            b = struct.pack("<II", f, gi + g) + b[8:]
            lit = b[:8] + struct.pack("<I", struct.unpack_from("<I", b, 8)[0] | RW_ATOMIC_RENDER) + b[12:]
            out.append(("atomic struct", "equal (geometry index rebased)" if b == rb else
                        "equal but rpATOMICRENDER cleared (F85)" if lit == rb else
                        "equal but the last word" if b[:12] == rb[:12] else "differs"))
        g += len(geometry_list(buf))
        a += na
    fm = [f[:2] for buf in parts for f in rw_frames(buf)]
    fr = [f[:2] for f in rw_frames(rbuf)]
    out.append(("frames", f"{len(fm)} in {len(parts)} parts vs {len(fr)}: " +
                ("every one retail's" if fr and all(f in fr for f in fm) else "differs")))
    return out + section_verdicts(mp, rp)


def modl_census(buf):
    """[(fact, value)] of one MODL payload, for the census over both trees: what
    retail itself ships decides which of the native payload's differences are
    platform rules and which are optional (F51, F52)."""
    paths = rw_paths(buf)
    pm = dict(paths)
    out = []
    for p, b in paths:
        last = tuple(t for t, _n in p[-3:])
        if last[-2:] == (RW_FRAME_LIST, RW_STRUCT) and len(b) >= 4:
            nf = struct.unpack_from("<I", b)[0]
            if len(b) == 4 + 56 * nf:
                out += [("frame flag word", b[56 + 56 * k:60 + 56 * k].hex()) for k in range(nf)]
        elif last[-2:] == (RW_TEXTURE, RW_STRUCT) and len(b) >= 4:
            out.append(("texture flag 0x10000",
                        "set" if struct.unpack_from("<I", b)[0] & 0x10000 else "clear"))
        elif last == (RW_ATOMIC, RW_EXTENSION, RW_RIGHT_TO_RENDER) and len(b) >= 8:
            fx = p[:-1] + ((RW_MATFX_PLG, 0),) in pm
            out.append(("atomic skin type", f"{struct.unpack_from('<I', b, 4)[0]}"
                                            f"{' with MatEffects' if fx else ' without'}"))
        elif last == (RW_GEOMETRY, RW_EXTENSION, RW_USER_DATA_PLG):
            name = b[8:8 + struct.unpack_from("<I", b, 4)[0]] if len(b) >= 8 else b""
            out.append(("geometry UserData", name.split(b"\0")[0].decode("latin-1")))
    types = Counter(p[-1][0] for p, _b in paths)
    geoms = types[RW_GEOMETRY]
    for t in (0x105, 0x110):
        out.append((f"{RW_NAMES[t]} sections", "none" if not types[t] else "some"))
    out.append(("root frame HAnim", "yes" if ((RW_CLUMP, 0), (RW_FRAME_LIST, 0), (RW_EXTENSION, 0),
                                              (RW_HANIM_PLG, 0)) in pm else "no"))
    if types[RW_SKIN_PLG] and RW_NATIVE_DATA_PLG in types:
        for i in range(geoms):
            if skin_body(buf, i) is not None:
                gk, why = gc_skin(skin_body(buf, i), stub_vertices(buf, i))
                out.append(("native skin", "parses" if gk else f"refused: {why}"))
    return out


def geom_verb(recs, args):
    """Phase 3 item 1, read-only: are the mod's native MODLs and clump JSPs retail's
    geometry, vertex value for vertex value?

    MODL: each native occurrence (once per archive) against its twin_rel twin,
    Geometry by Geometry in clump order. JSP: the mod's clumps grouped by stem and
    concatenated in archive order - F32's alignment, plain clumps included, since a
    stem mixes both - against retail's clump of that stem in the same archive, else
    the retail clump named as the group's first part wherever twin_rel finds it -
    `<level>0` on both sides, as F32 aligns them - for a mod-only archive reusing
    a level's geometry (b1/b102.HOP's b101_sandy_boss_stage_gc_10). Not `<stem>0`:
    jsp_stem strips every digit, and b101's collision mesh `..._gc_1` shares the
    stem. Only stems holding a native clump are judged; the rest are not residue.

    Every mod native Geometry is also checked against its own stub Struct (the
    oracle): the triangles decoded must number what the stub declares, which the
    decoder never reads - or fall short by zero-area ones only, which the twin
    shows by having exactly as many triangles with area.

    --tsv: one row per geometry (count = its distinct vertices), or per unit
    (geometry `-`, count = geometries, or `mod vs retail` when those differ).
    The stub's numVertices is NOT an oracle: it is not retail's vertex count
    (king_neptune_bind.dff: stub 1,233, retail 1,369, both decodes 1,367 distinct).

    Phase 3 item 1.1 (F49-F52): every twinned MODL whose geometry counts agree is
    also set against its twin section by section (modl_sections - skin, frames,
    materials, atomics, sections on one side only; `MODL-sec` rows in --tsv), and
    every MODL payload of both trees is censused (modl_census), which is what
    says whether retail itself ships a variant. Exit 1 also on a native skin that
    does not parse or a skin that disagrees with its twin over an exact geometry.

    Phase 3 item 1.2: every paired JSP stem whose geometry counts agree is set
    against its retail clump the same way (jsp_sections - its parts rebased onto
    the one clump; `JSP-sec` rows in --tsv, one per stem and verdict, count = how
    many), and every JSP clump entry of both trees joins the census.

    Phase 3 item 3 (F58): every collision table of both trees, read through its
    clump (jsp_coll_census; `JSP-coll` rows in --tsv).
    """
    if not os.path.isdir(GAME_ROOT) or not os.path.isdir(MOD_ROOT):
        print("geom: an input tree is missing; see GAME_ROOT/MOD_ROOT", file=sys.stderr)
        return 2

    def read(root, rel):
        with open(os.path.join(root, rel), "rb") as fh:
            data = fh.read()
        entries = parse_entries(data)
        err = check_scan(data, rel, entries)
        if err:
            raise ValueError(err)
        return data, entries

    retail_cache = {}

    def retail(rel):
        """[(pair, payload)] of one retail archive, every entry in table order: a
        truncated name can carry a collision mesh AND a clump (jf/jf04.HOP)."""
        if rel not in retail_cache:
            data, entries = read(GAME_ROOT, rel)
            retail_cache[rel] = [(f"{t}:{n}", payload(data, off, size))
                                 for t, n, off, size in entries if t in ("MODL", "JSP ")]
        return retail_cache[rel]

    def retail_clump(rel, pair):
        return next((b for p, b in retail(rel) if p == pair and b
                     and jsp_shape(b)[0] in ("jsp-clump", "jsp-clump-native")), None)

    oracle = Counter()

    def decode(buf, mod_side):
        """[(stub numTriangles | None, decoded | None, reason)] for one clump."""
        out = []
        for g in geometry_list(buf):
            v, why = geometry_vertices(buf, g)
            stub = (struct.unpack_from("<I", buf, g["struct"] + 16)[0]
                    if mod_side and g["native"] is not None and g["struct"] is not None
                    else None)
            out.append((stub, v, why))
        return out

    def tally(mod_geoms, rets=None):
        """The oracle, once per mod native geometry, with its twin when paired."""
        for i, (stub, m, _why) in enumerate(mod_geoms):
            if stub is None:
                continue
            if m is None:
                oracle["refused (not decoded)"] += 1
                continue
            if m.get("extra"):
                oracle["(parsed with the extra byte)"] += 1
            r = rets[i][1] if rets else None
            if len(m["tris"]) == stub:
                oracle["equal"] += 1
            elif len(m["tris"]) > stub:
                oracle["over"] += 1
            elif r is None:
                oracle["short, no twin to explain"] += 1
            elif len(solid_tris(m["tris"])) == len(solid_tris(r["tris"])):
                oracle["short by zero-area only"] += 1
            else:
                oracle["short, unexplained"] += 1

    geo = {"MODL": Counter(), "JSP ": Counter()}
    occ = {"MODL": Counter(), "JSP ": Counter()}
    secs = defaultdict(Counter)       # MODL payload sections, twinned (F49-F52)
    jsecs = defaultdict(Counter)      # JSP clump sections, by stem (item 1.2)
    census = defaultdict(Counter)     # (fact, class) -> value counts, every MODL
    detail = []

    def take_census(cls, buf):
        cls += " native" if any(s == RW_NATIVE_DATA_PLG
                                for _d, s, _l, _o, _p in rw_sections(buf)) else " generic"
        census[("payloads", cls)]["count"] += 1
        for fact, v in modl_census(buf):
            census[(fact, cls)][v] += 1

    def judge(fam, rel, name, mods, rets):
        """Per-geometry verdicts for one aligned pair; returns the unit's verdict."""
        if len(mods) != len(rets):
            tally(mods)
            geo[fam]["geom-count-differs"] += len(mods)
            detail.append(f"{fam.strip()}\t{rel}\t{name}\t-\t{len(mods)} vs {len(rets)}\t"
                          f"geom-count-differs")
            return "geom-count-differs"
        tally(mods, rets)
        worst = "exact"
        for i, ((_s, m, mwhy), (_t, r, rwhy)) in enumerate(zip(mods, rets)):
            if m is None or r is None:
                v = f"refused:{'mod' if m is None else 'retail'}:{mwhy or rwhy}"
                worst = "refused"
            else:
                d = geometry_diff(m, r)
                v = "exact" if not d else "differs:" + ",".join(d)
                if d and worst == "exact":
                    worst = "differs"
            geo[fam][v] += 1
            detail.append(f"{fam.strip()}\t{rel}\t{name}\t{i}\t"
                          f"{len(set(m['verts'])) if m else '-'}\t{v}")
        return worst

    base_of = base_index(recs)
    todo = sorted((r for r in recs.values() if r["tree"] == "mod" and is_valid(r)),
                  key=lambda r: r["rel"])
    try:
        for rec in todo:
            rel = rec["rel"]
            data, entries = read(MOD_ROOT, rel)
            seen = set()
            groups = defaultdict(list)       # JSP stem -> concatenated geometries
            parts = defaultdict(list)        # JSP stem -> its clump payloads, in order

            def stem_sections(name, stem, mods, rets, rbuf):
                if len(mods) != len(rets):
                    return
                for (sec, v), c in sorted(Counter(jsp_sections(parts[stem], rbuf)).items()):
                    jsecs[sec][v] += c
                    detail.append(f"JSP-sec\t{rel}\t{name}\t-\t{c}\t{sec}: {v}")
            native_stems, first_name = set(), {}
            for t, n, off, size in entries:
                pair = f"{t}:{n}"
                if t not in ("MODL", "JSP "):
                    continue
                first = pair not in seen
                seen.add(pair)
                buf = payload(data, off, size)
                if t == "JSP ":
                    # Every entry, not once per name: a level's parts can share one
                    # name truncated to 31 characters (db/db01.HOP ships 135
                    # geometries as `db01_dream_bubble_spongebobs_dr` entries), and
                    # jsp_verb's F32 alignment reads them all. The count stays
                    # once per archive, as classify's.
                    cls = jsp_shape(buf)[0] if buf else "empty"
                    if cls in ("jsp-clump", "jsp-clump-native"):
                        groups[jsp_stem(n)].extend(decode(buf, True))
                        parts[jsp_stem(n)].append(buf)
                        first_name.setdefault(jsp_stem(n), n)
                        take_census("jsp mod", buf)
                    if cls == "jsp-clump-native":
                        native_stems.add(jsp_stem(n))
                        occ["JSP "]["native"] += first
                    continue
                if not first:
                    continue
                if buf:
                    take_census("mod", buf)
                if not buf or not any(s == RW_NATIVE_DATA_PLG
                                      for _d, s, _l, _o, _p in rw_sections(buf)):
                    continue
                mods = decode(buf, True)
                rr = twin_rel(rel, base_of.get(pair))
                rbuf = next((b for p, b in retail(rr) if p == pair), None) if rr else None
                if rbuf is None:
                    tally(mods)
                    occ["MODL"]["no-twin"] += 1
                    detail.append(f"MODL\t{rel}\t{n}\t-\t{len(mods)}\tno-twin")
                    continue
                rets = decode(rbuf, False)
                occ["MODL"][judge("MODL", rel, n, mods, rets)] += 1
                if len(mods) == len(rets):
                    for sec, v in modl_sections(buf, rbuf, mods, rets):
                        secs[sec][v] += 1
                        detail.append(f"MODL-sec\t{rel}\t{n}\t-\t-\t{sec}: {v}")
            groups = {k: v for k, v in groups.items() if k in native_stems}
            if groups and os.path.exists(os.path.join(GAME_ROOT, rel)):
                for key, rbuf in retail(rel):
                    t, n = key.split(":", 1)
                    if t != "JSP " or not rbuf or jsp_shape(rbuf)[0] not in (
                            "jsp-clump", "jsp-clump-native"):
                        continue
                    mods = groups.pop(jsp_stem(n), None)
                    if mods is not None:
                        rets = decode(rbuf, False)
                        occ["JSP "]["stem:" + judge("JSP ", rel, n, mods, rets)] += 1
                        stem_sections(n, jsp_stem(n), mods, rets, rbuf)
            for stem, mods in sorted(groups.items()):
                pair = f"JSP :{first_name[stem]}"
                rr = twin_rel(rel, base_of.get(pair))
                rbuf = retail_clump(rr, pair) if rr else None
                if rbuf is None:
                    tally(mods)
                    occ["JSP "]["stem:no-twin"] += 1
                    detail.append(f"JSP\t{rel}\t{stem}\t-\t{len(mods)}\tno-twin")
                    continue
                rets = decode(rbuf, False)
                occ["JSP "]["stem:" + judge("JSP ", rel, f"{pair[5:]} @ {rr}", mods, rets)] += 1
                stem_sections(f"{pair[5:]} @ {rr}", stem, mods, rets, rbuf)
        for rec in sorted((r for r in recs.values() if r["tree"] == "base" and is_valid(r)),
                          key=lambda r: r["rel"]):
            data, entries = read(GAME_ROOT, rec["rel"])
            seen = set()
            for t, n, off, size in entries:
                if t == "JSP ":
                    buf = payload(data, off, size)
                    if buf and jsp_shape(buf)[0] in ("jsp-clump", "jsp-clump-native"):
                        take_census("jsp retail", buf)
                    continue
                if t != "MODL" or n in seen:
                    continue
                seen.add(n)
                buf = payload(data, off, size)
                if buf:
                    take_census("retail", buf)
    except ValueError as ex:
        print(f"geom: {ex}", file=sys.stderr)
        return 2

    for fam, label in (("MODL", "MODL native occurrences"),
                       ("JSP ", "JSP native clumps (stem = a retail clump)")):
        print(f"geom: {label}")
        for k, c in sorted(occ[fam].items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"   {k:28s} {c:>6}")
        print("   geometries:")
        for k, c in sorted(geo[fam].items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"     {k:40s} {c:>6}")
        print()
    print("oracle (mod triangles decoded vs its own stub's numTriangles):")
    for k, c in sorted(oracle.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"   {k:28s} {c:>6}")
    print("NOTE: sets, bit-exact; '~' = equal at 1e-3; triangles with area only, "
          "winding ignored.")

    print("\ngeom: MODL payload sections, native vs its twin (geometry counts equal)")
    for sec in sorted(secs):
        print(f"   {sec}")
        for k, c in sorted(secs[sec].items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"     {k:60s} {c:>6}")
    print("\ngeom: JSP clump sections, a stem's native parts vs retail's clump "
          "(geometry counts equal)")
    for sec in sorted(jsecs):
        print(f"   {sec}")
        for k, c in sorted(jsecs[sec].items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"     {k:60s} {c:>6}")
    print("\ncensus: every MODL payload once per archive, every JSP clump entry, "
          "by tree and kind")
    for fact in sorted({f for f, _c in census}):
        print(f"   {fact}")
        for cls in sorted(c for f, c in census if f == fact):
            vals = ", ".join(f"{v} {c}" for v, c in
                             sorted(census[(fact, cls)].items(), key=lambda kv: (-kv[1], kv[0])))
            print(f"     {cls:16s} {vals}")
    print("NOTE: pad bytes (a material's +8 word, after a string's NUL, the skin "
          "matrices' w column) are not differences.")
    try:
        ctab, ctri = jsp_coll_census(recs, detail)
    except (OSError, ValueError, struct.error) as ex:
        print(f"geom: collision census: {ex}", file=sys.stderr)
        return 2
    print("\ngeom: JSP collision tables (F58), each read through its clump")
    for k, c in sorted(ctab.items()):
        print(f"   {k:60s} {c:>7}")
    print("   triangles:")
    for k, c in sorted(ctri.items()):
        print(f"     {k:58s} {c:>7}")
    skin_bad =sum(c for k, c in secs["skin"].items() if k.startswith(("refused", "differs")))
    skin_bad += sum(c for (f, _c), vals in census.items() if f == "native skin"
                    for k, c in vals.items() if k != "parses")

    if args.tsv:
        path = os.path.abspath(args.tsv)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("family\tmod_rel\tname\tgeometry\tcount\tverdict\n")
            for row in detail:
                fh.write(row + "\n")
        print(f"\ntsv: {path} ({len(detail)} rows)")
    return 1 if (oracle["over"] or oracle["short, unexplained"]
                 or oracle["refused (not decoded)"] or skin_bad) else 0


# ------------------------------------ native geometry re-encode (Phase 3 item 1.3)
# GameCube native -> generic Geometry, from the mod's own bytes; retail's twin is the
# answer key, never the product (NEXT_PHASE §3 item 1, the user's decision).
#
# A payload is read as a section tree, the native Geometries are rebuilt, and the
# rest is written back as the mod has it. rw_tree recurses exactly where rw_paths
# does (RW_CONTAINERS), so a Skin or MatEffects body is one opaque leaf.

def rw_tree(buf, off=0, end=None):
    """[[type, version, body]] of the sections in buf[off:end]; body is the bytes of
    a leaf, the child list of a container. Bytes that do not form a whole section
    come back as [None, None, bytes], so rw_pack gives back every byte it read."""
    end = len(buf) if end is None else end
    out = []
    while off + 12 <= end:
        t, ln, ver = struct.unpack_from("<III", buf, off)
        e = off + 12 + ln
        if e > end:
            break
        out.append([t, ver, rw_tree(buf, off + 12, e) if t in RW_CONTAINERS
                    else buf[off + 12:e]])
        off = e
    if off < end:
        out.append([None, None, buf[off:end]])
    return out


def rw_pack(nodes):
    """The bytes of an rw_tree, every section length recomputed from its body."""
    out = []
    for t, ver, body in nodes:
        if t is None:
            out.append(body)
            continue
        b = rw_pack(body) if isinstance(body, list) else body
        out.append(struct.pack("<III", t, len(b), ver) + b)
    return b"".join(out)


def _child(nodes, t):
    return next((n for n in nodes if n[0] == t), None)


def rw_geometry_header(buf, g):
    """(flags, numTriangles, numMorphTargets, morph 0's sphere and hasVertices /
    hasNormals words) of a generic Geometry Struct - what the native stub carries of
    retail's own header (F55), numVertices aside: the stub's is the position pool."""
    o = g["struct"] + 12
    flags, nt, nv, nm = struct.unpack_from("<IIII", buf, o)
    ntex = (flags >> 16) & 0xFF or (2 if flags & 0x80 else 1 if flags & 0x04 else 0)
    p = o + 16 + (4 * nv if flags & 0x08 else 0) + 8 * nv * ntex + 8 * nt
    return flags, nt, nm, buf[p:p + 24]


def solid_windings(tris):
    """The triangles with area as oriented position triples, each rotated to start
    at its least position: equal sets mean the same faces facing the same way."""
    out = set()
    for t in solid_tris(tris):
        p = [v[0] for v in t]
        k = p.index(min(p))
        out.add(tuple(p[k:] + p[:k]))
    return out


def _join_strips(strips):
    """One strip from several: each joined by repeating the previous strip's last
    index and the next one's first - one more when needed, so every strip starts
    on an even position and keeps its winding. The joins are degenerate triangles."""
    out = []
    for s in strips:
        if out and s:
            out += [out[-1], s[0]]
            if len(out) % 2:
                out.append(s[0])
        out += s
    return out


def _generic_skin(body, npos, order):
    """(a generic Skin PLG body over the re-encoded vertices, None), or (None,
    reason). F49-F50: bones and u8 weights per position slot become four indices
    and four floats per vertex - weights u8/128, which skin_quant maps back to the
    same bytes; a rigid skin's bone is used[matrix byte // 3], weight 1. The
    matrices are byte-swapped word by word, never re-read as floats: their w
    column is uninitialised and may hold any bit pattern."""
    gk, why = gc_skin(body, npos)
    if gk is None:
        return None, why
    mw, used = gk["mw"], gk["used"]
    if mw > 4:
        return None, f"max weights {mw}"
    idx, ws = [], []
    for slot, m, _v in order:
        if mw > 1:
            p = slot * mw
            idx.append(gk["idx"][p:p + mw] + bytes(4 - mw))
            ws.append(struct.pack("<4f", *([x / 128 for x in gk["w"][p:p + mw]] + [0.0] * (4 - mw))))
        else:
            if m // 3 >= len(used):
                return None, f"matrix byte {m} past used[{len(used)}]"
            idx.append(bytes([used[m // 3], 0, 0, 0]))
            ws.append(struct.pack("<4f", 1.0, 0.0, 0.0, 0.0))
    nb, nu = gk["nb"], gk["nu"]
    start = 20 + nu + (2 * mw * npos if mw > 1 else 0)
    raw = body[start:start + 64 * nb]
    mats = b"".join(raw[k:k + 4][::-1] for k in range(0, len(raw), 4))
    return bytes([nb, nu, mw, body[19]]) + used + b"".join(idx) + b"".join(ws) \
        + mats + gk["tail"], None


def reencode_geometry(node, twin=None):
    """(the Geometry node rebuilt generic, None), or (None, reason) - refuse, never
    guess. The native stub keeps retail's header (F55): its flags less the native
    bit, numTriangles, numMorphTargets and sphere are written as they are.

    A stub with no display lists carries no vertex at all (db05 atomic 80, gl03 49),
    and written empty the Xbox refuses its whole clump. It takes the vertices and
    BinMesh of `twin`, retail's (buf, geometry) at its atomIndex, when that twin has
    the stub's numTriangles, vertex count and mesh count; else it is refused.

    Vertices: one per distinct (position slot, matrix byte, value), in slot order
    - retail's own order wherever a geometry has no seams (F55); the matrix byte
    and the slot are part of the key because a rigid skin's bone is the first and a
    weighted skin's the second (F49). Triangles and the BinMesh come from the GC
    strips, mesh by mesh; the BinMesh is a tristrip with indices, as retail's."""
    _t, _ver, kids = node
    gbuf = rw_pack([node])
    g = geometry_list(gbuf)[0]
    if g["native"] is None:
        return node, None
    gv, why = gc_native_vertices(gbuf, g)
    if gv is None:
        return None, why
    st, ext = _child(kids, RW_STRUCT), _child(kids, RW_EXTENSION)
    bm = _child(ext[2], RW_PLATFORM_050E) if ext else None
    if st is None or len(st[2]) != 40:
        return None, "stub struct not 40 bytes"
    flags, _nt, _npos, nm = struct.unpack_from("<IIII", st[2])
    flags &= ~RW_NATIVE_GEOMETRY
    ver = st[1]
    lib = (((ver >> 14) & 0x3FF00) + 0x30000) | ((ver >> 16) & 0x3F) if ver & 0xFFFF0000 else ver << 8
    ntex = (flags >> 16) & 0xFF or (2 if flags & 0x80 else 1 if flags & 0x04 else 0)
    if nm != 1:
        return None, f"{nm} morph targets"
    if lib < 0x34000:
        return None, f"library {lib:#x} carries surface properties"
    if ntex > 1 or gv["uv2"]:
        return None, "two UV sets"
    if gv["pidx"] is None:
        return None, "no positions"
    nmesh, = struct.unpack_from("<I", bm[2], 4)
    mats = [struct.unpack_from("<I", bm[2], 16 + 8 * k)[0] for k in range(nmesh)]
    if gv["verts"]:
        keys = [(p, gv["mtx"][k] if gv["mtx"] else 0, v)
                for k, (p, v) in enumerate(zip(gv["pidx"], gv["verts"]))]
        order = sorted(dict.fromkeys(keys), key=lambda key: key[0])   # stable: first seen
        at = {key: i for i, key in enumerate(order)}
        vi, gstrips = [at[key] for key in keys], gv["strips"]
    else:
        tv = rw_generic_vertices(*twin)[0] if twin else None
        tm = binmesh_meshes(*twin) if tv else None
        if tm is None or (ext and _child(ext[2], RW_SKIN_PLG)):
            return None, "no display lists and no retail twin"
        if (rw_geometry_header(*twin)[1], len(tv["verts"]), len(tm)) != (_nt, _npos, nmesh):
            return None, "no display lists and a retail twin of another shape"
        order = [(None, 0, v) for v in tv["verts"]]
        vi, gstrips = list(range(len(order))), [[ix] for ix in tm]
    if order:
        for k, (name, want) in enumerate((("nrm", flags & 0x10), ("col", flags & 0x08),
                                          ("uv", ntex)), 1):
            if bool(want) != (order[0][2][k] is not None):
                return None, f"flags {flags:#x} disagree with attribute {name}"
    if len(order) > 0xFFFF:
        return None, f"{len(order)} vertices"

    tris, meshes = [], []
    for strips, mat in zip(gstrips, mats):
        us = [[vi[i] for i in s] for s in strips]
        for u in us:
            for k in range(len(u) - 2):
                a, b, c = u[k:k + 3]
                if a == b or b == c or a == c:
                    continue
                tris.append((b, a, c, mat) if k % 2 else (a, b, c, mat))
        meshes.append((mat, _join_strips(us)))

    verts = [v for _p, _m, v in order]
    body = [struct.pack("<IIII", flags, len(tris), len(verts), 1)]
    if flags & 0x08:
        body += [struct.pack("4B", *v[2]) for v in verts]
    if ntex:
        body += [struct.pack("<2f", *v[3]) for v in verts]
    body += [struct.pack("<4H", b, a, mat, c) for a, b, c, mat in tris]
    body.append(st[2][16:32] + struct.pack("<II", 1, 1 if flags & 0x10 else 0))
    body += [struct.pack("<3f", *v[0]) for v in verts]
    if flags & 0x10:
        body += [struct.pack("<3f", *v[1]) for v in verts]
    binmesh = [struct.pack("<III", 1, len(meshes), sum(len(ix) for _m, ix in meshes))]
    binmesh += [struct.pack(f"<II{len(ix)}I", len(ix), mat, *ix) for mat, ix in meshes]

    new_ext = []
    for n in ext[2]:
        if n[0] == RW_NATIVE_DATA_PLG:
            continue
        if n[0] == RW_PLATFORM_050E:
            n = [n[0], n[1], b"".join(binmesh)]
        elif n[0] == RW_SKIN_PLG:
            skin, why = _generic_skin(n[2], _npos, order)
            if skin is None:
                return None, "skin: " + why
            n = [n[0], n[1], skin]
        new_ext.append(n)
    return [node[0], node[1], [[RW_STRUCT, st[1], b"".join(body)] if n is st
                               else [RW_EXTENSION, ext[1], new_ext] if n is ext else n
                               for n in kids]], None


def reencode_clump(buf, twins=None):
    """(the payload with every native Geometry rebuilt generic, None), or (None,
    reason) when any one of them is refused - an asset is converted whole or not
    at all. Everything else is written back as the mod has it, but for the one
    platform rule of F52: an atomic carrying MatEffects has Right-To-Render extra 2
    in retail (202 of 202) and in the mod's own generic models (69 of 69), where
    the native export wrote 1. `twins` is stub_twins' entry for this payload."""
    nodes = rw_tree(buf)
    why, gi = [], iter(range(1 << 30))

    def walk(ns):
        for n in ns:
            if n[0] == RW_GEOMETRY:
                new, w = reencode_geometry(n, (twins or {}).get(next(gi)))
                if w:
                    why.append(w)
                    return
                n[2] = new[2]
            elif isinstance(n[2], list):
                walk(n[2])
            if n[0] == RW_ATOMIC:
                ext = _child(n[2], RW_EXTENSION)
                rtr = _child(ext[2], RW_RIGHT_TO_RENDER) if ext else None
                if rtr and _child(ext[2], RW_MATFX_PLG) and len(rtr[2]) >= 8:
                    rtr[2] = rtr[2][:4] + struct.pack("<I", 2) + rtr[2][8:]

    walk(nodes)
    if why:
        return None, why[0]
    return rw_pack(nodes), None


def is_native_payload(buf):
    return bool(buf) and any(t == RW_NATIVE_DATA_PLG for _d, t, _l, _o, _p in rw_sections(buf))


# ------------------------------------------- JSP collision tables (Phase 3 item 3)
# The `JSP ` asset IP calls JSPInfo (F58). A triangle is `startVert[atomIndex] +
# meshVertIndex`, three positions read in a row - flag 0x2 swaps the last two - out of
# each atomic's BinMesh index list expanded to positions, atomics in stream order
# across the parts as they load (the BFBB decomp, src/SB/Core/x/xJSP.cpp,
# xJSP_MultiStreamRead). The GC table carries that expansion precomputed as 0xBEEF03,
# atomics reversed; without it (Xbox) the engine builds it from the clump itself.

def jsp_coll(buf):
    """A collision table decoded, or None: {be, nb, nodes (raw words), tris [(atomIndex,
    meshVertIndex, flags, platData, matIndex)], head (0xBEEF02's words past "JSP\\0"),
    strip (0xBEEF03's positions | None), vers}. Section headers are little-endian on
    both platforms; the bodies are big-endian on GameCube, whose magic reads LOCC."""
    secs, off = {}, 0
    while off + 12 <= len(buf):
        t, ln, ver = struct.unpack_from("<III", buf, off)
        if off + 12 + ln > len(buf) or t in secs:
            return None
        secs[t] = (ver, buf[off + 12:off + 12 + ln])
        off += 12 + ln
    if off != len(buf) or {JSP_TAG, JSP_TAG2} - set(secs) or set(secs) - {JSP_TAG, JSP_TAG2, JSP_TAG3}:
        return None
    b1, b2 = secs[JSP_TAG][1], secs[JSP_TAG2][1]
    if b1[:4] not in (b"LOCC", b"CCOL") or len(b1) < 12 or len(b2) < 24 or b2[:4] != b"JSP\0":
        return None
    e = ">" if b1[:4] == b"LOCC" else "<"
    nb, nt = struct.unpack_from(e + "II", b1, 4)
    head = struct.unpack_from(f"{e}{(len(b2) - 4) // 4}I", b2, 4)
    if len(b1) != 12 + 16 * nb + 8 * nt or len(b2) != 24 + 8 * head[1]:
        return None
    strip = None
    if JSP_TAG3 in secs:
        b3 = secs[JSP_TAG3][1]
        n = struct.unpack_from(e + "I", b3)[0] if len(b3) >= 4 else -1
        if len(b3) != 4 + 12 * n:
            return None
        strip = [struct.unpack_from(e + "3f", b3, 4 + 12 * i) for i in range(n)]
    return {"be": e == ">", "nb": nb, "nodes": struct.unpack_from(f"{e}{4 * nb}I", b1, 12),
            "tris": [struct.unpack_from(e + "HHBBH", b1, 12 + 16 * nb + 8 * i) for i in range(nt)],
            "head": head, "strip": strip, "vers": {t: v for t, (v, _b) in secs.items()}}


def clump_atomics(parts):
    """[(buf, geometry)] per atomic in the engine's atomIndex order: stream order, the
    parts concatenated as they load; the geometry is the one the atomic names."""
    out = []
    for buf in parts:
        gl, paths = geometry_list(buf), dict(rw_paths(buf))
        for i in range(_clump_atomics(paths)):
            st = paths.get(((RW_CLUMP, 0), (RW_ATOMIC, i), (RW_STRUCT, 0)))
            gi = struct.unpack_from("<I", st, 4)[0] if st and len(st) >= 8 else len(gl)
            out.append((buf, gl[gi] if gi < len(gl) else None))
    return out


def binmesh_total(buf, g):
    """BinMesh totalIndices: what an atomic takes of the expansion, native or not."""
    return struct.unpack_from("<I", buf, g["binmesh"] + 20)[0]


def binmesh_meshes(buf, g):
    """A generic Geometry's BinMesh index lists, one per mesh; None for a native one,
    whose BinMesh carries counts only (F46)."""
    if g["native"] is not None:
        return None
    o = g["binmesh"] + 12
    _f, nm, total = struct.unpack_from("<III", buf, o)
    o, out = o + 12, []
    for _ in range(nm):
        n = struct.unpack_from("<I", buf, o)[0]
        out.append(list(struct.unpack_from(f"<{n}I", buf, o + 8)))
        o += 8 + 4 * n
    return out if sum(map(len, out)) == total else None


def binmesh_indices(buf, g):
    """binmesh_meshes, every mesh concatenated."""
    m = binmesh_meshes(buf, g)
    return None if m is None else [i for ix in m for i in ix]


# F85. The mod lays a model over its level's own world triangles - db05's TEXTURE_FIX_SIMP places
# pat_fix.dff at the origin, 1,029 triangles each coinciding with a world triangle (557 of the 560
# straw_1 straws, 272 wipecream, 200 walfflecone) with other UVs, vertex colours and normals: the
# author's texture fix. The GameCube draws the fix after the world at equal depth and it wins; on the
# Xbox the two transform paths round apart and the straws flicker while the camera moves (the run,
# 2026-09-28; Dolphin at native resolution never). A world atomic whose every triangle the fix covers
# stops rendering (rpATOMICRENDER cleared; its collision is the JSP table's, unchanged): the fix
# alone draws there, as on the GameCube. A partly covered atomic draws both (the cream and cones,
# which do not flicker). (rel, overlay model)
JSP_OVERLAY = (("db/db05.HOP", "pat_fix.dff"),)
RW_ATOMIC_RENDER = 0x04


def _tri_keys(buf):
    """Per Geometry of a clump, the set of its solid triangles as position sets (to 1/100)."""
    out = []
    for g in geometry_list(buf):
        v, _why = geometry_vertices(buf, g)
        out.append({frozenset(tuple(round(c, 2) for c in q[0]) for q in t)
                    for t in solid_tris(v["tris"])} if v else set())
    return out


def overlaid_atomics(clump, overlay):
    """The atomics' offsets (of their flags word) in `clump` whose Geometry's every solid
    triangle is one of the `overlay` model's (F85)."""
    cover = set().union(*_tri_keys(overlay))
    full = {i for i, ks in enumerate(_tri_keys(clump)) if ks and ks <= cover}
    return [s[3] + 32 for s in rw_sections(clump) if s[1] == RW_ATOMIC
            and struct.unpack_from("<I", clump, s[3] + 28)[0] in full]


def hide_overlaid(clump, overlay):
    """(clump with rpATOMICRENDER cleared on each overlaid atomic, their count) - F85."""
    out, at = bytearray(clump), overlaid_atomics(clump, overlay)
    for a in at:
        struct.pack_into("<I", out, a, struct.unpack_from("<I", out, a)[0] & ~RW_ATOMIC_RENDER)
    return bytes(out), len(at)


def stub_twins(parts, rparts):
    """Per part of a stem, {geometry index: retail's (buf, geometry)} - the geometry of
    retail's atomic at the same atomIndex. A stem's parts load as one clump in stream
    order, and retail's one clump holds the same atomics in that order (F48, F58)."""
    ra, k, out = clump_atomics(rparts), 0, []
    for p in parts:
        at = {g["struct"]: i for i, g in enumerate(geometry_list(p))}
        d = {}
        for _b, g in clump_atomics([p]):
            if g is not None and k < len(ra) and ra[k][1] is not None:
                d.setdefault(at[g["struct"]], ra[k])
            k += 1
        out.append(d)
    return out


def clump_strips(parts):
    """Per atomic, its BinMesh index list expanded to positions - what the Xbox engine
    builds with no 0xBEEF03; None for an atomic it cannot be read from."""
    out = []
    for buf, g in clump_atomics(parts):
        ix = binmesh_indices(buf, g) if g and g["binmesh"] is not None else None
        v = rw_generic_vertices(buf, g)[0] if ix is not None else None
        out.append([v["verts"][i][0] for i in ix] if v else None)
    return out


def coll_gc_strips(c, parts):
    """0xBEEF03 cut per atomic by its parts' totalIndices, atomics reversed; None when
    they do not account for it exactly."""
    lens = [binmesh_total(b, g) if g and g["binmesh"] is not None else None
            for b, g in clump_atomics(parts)]
    if c["strip"] is None or None in lens or sum(lens) != len(c["strip"]):
        return None
    out, off = [None] * len(lens), 0
    for i in reversed(range(len(lens))):
        out[i] = c["strip"][off:off + lens[i]]
        off += lens[i]
    return out


def coll_resolve(tris, strips):
    """Each triangle's three positions as the engine reads them; None out of range."""
    out = []
    for a, m, f, _p, _x in tris:
        s = strips[a] if strips and a < len(strips) else None
        w = s[m:m + 3] if s else []
        out.append(None if len(w) < 3 else (w[0], w[2], w[1]) if f & 2 else tuple(w))
    return out


def jsp_coll_xbox(c, tris):
    """A decoded table written as retail's: little-endian bodies, CCOL, no 0xBEEF03 -
    the engine builds the expansion from the clump instead. Node values are raw words,
    swapped as words and never re-read as floats."""
    b1 = (b"CCOL" + struct.pack(f"<II{len(c['nodes'])}I", c["nb"], len(tris), *c["nodes"])
          + b"".join(struct.pack("<HHBBH", *t) for t in tris))
    b2 = b"JSP\0" + struct.pack(f"<{len(c['head'])}I", *c["head"])
    return b"".join(struct.pack("<III", t, len(b), c["vers"][t]) + b
                    for t, b in ((JSP_TAG, b1), (JSP_TAG2, b2)))


def coll_remap(tris, want, strips):
    """(the triangles re-pointed at `strips`, Counter of how) or (None, reason) - F59.

    `want` is each triangle as the source reads it. The window chosen reads the same
    three positions in the same winding, flag 0x2 set by its parity as on every GC and
    retail triangle; failing that a rotation of them (the same face, the same way
    round). A zero-area triangle, which has no face, takes the first zero-area window
    of its atomic - or, where its atomic's native geometry is empty and the output has
    no window there at all (17 triangles, db/db05.HOP and gl/gl03.HOP), the first
    zero-area window of any atomic: the user's decision, 2026-09-24. Its atomIndex
    then moves, and with it only the material the engine derives for a face it does
    not have. Anything else refuses the table - never a guess."""
    how, out, windows = Counter(), [], {}

    def of(a):
        if a not in windows:
            s = strips[a] if a < len(strips) else None
            seen, zero = {}, None
            for k in range(min(len(s) - 2, 0x10000) if s is not None else 0):
                t = (s[k], s[k + 2], s[k + 1]) if k & 1 else (s[k], s[k + 1], s[k + 2])
                seen.setdefault(t, k)
                if zero is None and len(set(t)) < 3:
                    zero = k
            windows[a] = s is not None, seen, zero
        return windows[a]

    for (a, _m, f, p, x), w in zip(tris, want):
        if w is None:
            return None, "a source triangle is out of range"
        readable, seen, zero = of(a)
        if not readable:
            return None, f"atomic {a} has no BinMesh to read"
        flat = len(set(w)) < 3
        k = seen.get(w)
        if k is not None:
            how["zero-area, same positions" if flat else "same positions, same winding"] += 1
        else:
            k = next((seen[r] for r in ((w[1], w[2], w[0]), (w[2], w[0], w[1])) if r in seen),
                     None)
            if k is not None and not flat:
                how["a rotation of them"] += 1
            elif flat and zero is not None:
                k = zero
                how["zero-area, another zero-area window"] += 1
            elif flat:
                a = next((b for b in range(len(strips)) if of(b)[2] is not None), None)
                if a is None:
                    return None, "a zero-area triangle and no zero-area window anywhere"
                k = of(a)[2]
                how["zero-area, empty atomic: another atomic's zero-area window"] += 1
            else:
                return None, f"atomic {a}: a triangle with area has no window in the output"
        out.append((a, k, (f & ~2) | (2 if k & 1 else 0), p, x))
    return out, how


def collision_to_xbox(cbuf, src_parts, out_parts):
    """(the Xbox table, {as-is, how}, None) or (None, None, reason) for one GC table:
    read through its source parts (0xBEEF03 when it has one), re-pointed at the output
    parts, written as retail's. `as-is` counts the source indices that still read right
    on the output - the measure of what the re-encode moved."""
    c = jsp_coll(cbuf)
    if c is None:
        return None, None, "does not parse"
    if c["strip"] is not None and c["tris"]:
        src = coll_gc_strips(c, src_parts)
        if src is None:
            return None, None, "0xBEEF03 != its parts' totalIndices"
    else:
        src = clump_strips(src_parts)
    want = coll_resolve(c["tris"], src)
    outs = clump_strips(out_parts)
    tris, how = coll_remap(c["tris"], want, outs)
    if tris is None:
        return None, None, how
    as_is = sum(a == b for a, b in zip(coll_resolve(c["tris"], outs), want))
    return jsp_coll_xbox(c, tris), {"as-is": as_is, "how": how}, None


def jsp_units(data, entries):
    """(collision tables [(name, payload)], clump parts {stem: [payload]}) of one
    archive, every `JSP ` entry in table order: a table's parts are its own archive's
    clumps of its stem, which is how the engine loads them."""
    colls, parts = [], defaultdict(list)
    for t, n, off, size in entries:
        buf = payload(data, off, size) if t == "JSP " else None
        cls = jsp_shape(buf)[0] if buf else ""
        if cls.startswith("jsp-coll"):
            colls.append((n, buf))
        elif cls in ("jsp-clump", "jsp-clump-native"):
            parts[jsp_stem(n)].append(buf)
    return colls, parts


def jsp_coll_census(recs, detail):
    """Phase 3 item 3, read-only (F58): every collision table of both trees, decoded
    and read through its clump. The mod's GC table is set against retail's twin - the
    tables themselves after the byte swap, 0xBEEF03 against retail's clump expanded,
    and every triangle read through 0xBEEF03 against retail's read through its clump.
    `JSP-coll` rows in --tsv. Returns the tallies, printed by geom_verb."""
    tab, tri = Counter(), Counter()
    base_of = base_index(recs)

    def read(root, rel):
        with open(os.path.join(root, rel), "rb") as fh:
            data = fh.read()
        return jsp_units(data, parse_entries(data))

    cache = {}

    def retail(rel):
        if rel not in cache:
            cache[rel] = read(GAME_ROOT, rel)
        return cache[rel]

    def tally(side, c, want):
        tri[f"{side}: triangles"] += len(want)
        tri[f"{side}: out of range"] += sum(w is None for w in want)
        tri[f"{side}: zero-area"] += sum(w is not None and len(set(w)) < 3 for w in want)
        tri[f"{side}: flag 0x2 = meshVertIndex parity"] += sum(
            bool(f & 2) == bool(m & 1) for _a, m, f, _p, _x in c["tris"])

    for rec in sorted((r for r in recs.values() if r["tree"] == "base" and is_valid(r)),
                      key=lambda r: r["rel"]):
        colls, parts = retail(rec["rel"])
        for n, buf in colls:
            c = jsp_coll(buf)
            for t, ver in (c["vers"].items() if c else ()):
                tab[f"retail: section {t:#x} version {ver:#010x}"] += 1
            tab["retail: " + ("does not parse" if c is None else
                              f"{'BE' if c['be'] else 'LE'}, "
                              f"{'0xBEEF03' if c['strip'] is not None else 'no 0xBEEF03'}")] += 1
            if c:
                tally("retail", c, coll_resolve(c["tris"], clump_strips(parts[jsp_stem(n)])))

    for rec in sorted((r for r in recs.values() if r["tree"] == "mod" and is_valid(r)),
                      key=lambda r: r["rel"]):
        rel = rec["rel"]
        colls, parts = read(MOD_ROOT, rel)
        for n, buf in colls:
            c = jsp_coll(buf)
            v = []
            if c is None:
                tab["mod: does not parse"] += 1
                detail.append(f"JSP-coll\t{rel}\t{n}\t-\t-\tdoes not parse")
                continue
            for t, ver in c["vers"].items():
                tab[f"mod: section {t:#x} version {ver:#010x}"] += 1
            mine = parts[jsp_stem(n)]
            kind = (f"{'BE' if c['be'] else 'LE'}, "
                    f"{'0xBEEF03' if c['strip'] is not None else 'no 0xBEEF03'}"
                    f"{', empty' if not c['tris'] else ''}")
            tab["mod: " + kind] += 1
            src = coll_gc_strips(c, mine) if c["strip"] is not None else clump_strips(mine)
            if c["strip"] is not None and c["tris"]:
                v.append("0xBEEF03 = parts' totalIndices" if src is not None
                         else "0XBEEF03 != PARTS' TOTALINDICES")
                tab["mod: " + v[-1]] += 1
            want = coll_resolve(c["tris"], src)
            tally("mod", c, want)
            pair = f"JSP :{n}"
            rr = rel if any(m == n for m, _b in (retail(rel)[0] if os.path.exists(
                os.path.join(GAME_ROOT, rel)) else [])) else twin_rel(rel, base_of.get(pair))
            rb = next((b for m, b in retail(rr)[0] if m == n), None) if rr else None
            r = jsp_coll(rb) if rb else None
            if r is None:
                v.append("no twin")
            else:
                rparts = retail(rr)[1][jsp_stem(n)]
                rs = clump_strips(rparts)
                v.append("table = retail's after the swap" if (c["nodes"], c["tris"], c["head"])
                         == (r["nodes"], r["tris"], r["head"]) else
                         "triangle count differs" if len(c["tris"]) != len(r["tris"])
                         else "table differs")
                if c["strip"] is not None and c["tris"]:
                    v.append("0xBEEF03 = retail clump expanded" if c["strip"] ==
                             [p for s in reversed(rs) if s for p in s] else
                             "0xBEEF03 != retail clump expanded")
                if len(c["tris"]) == len(r["tris"]):
                    rw = coll_resolve(r["tris"], rs)
                    same = sum(a is not None and a == b for a, b in zip(want, rw))
                    tri["mod vs retail twin: triangles compared"] += len(want)
                    tri["mod vs retail twin: same positions, same winding"] += same
            for k in v[1 if c["strip"] is not None and c["tris"] else 0:]:
                tab[f"mod vs twin: {k}"] += 1
            detail.append(f"JSP-coll\t{rel}\t{n}\t-\t{len(c['tris'])}\t{kind}; " + "; ".join(v))
    return tab, tri


# Section verdicts the re-encode is allowed to change (F52), and nothing else.
GEOM_GONE_OK = {("only in mod", "Clump/GeomList/Geometry/Ext/NativeData"),
                ("atomic skin type (mod vs retail)", "1 vs 2 (MatEffects)"),
                ("atomic struct", "equal (geometry index rebased)")}      # F85: -> render cleared
GEOM_NEW_OK = {("atomic skin type (mod vs retail)", "2 vs 2 (MatEffects)"),
               ("atomic struct", "equal but rpATOMICRENDER cleared (F85)")}


def geom_transcode_verb(recs, args):
    """Phase 3 item 1.3 verb: `geom --emit DIR` writes the re-encoded payloads,
    `--oracle` checks them; plain `geom` stays the read-only measurement.

    Every MODL and `JSP ` entry carrying NativeData is re-encoded by reencode_clump,
    keyed by assetID. The oracle has two answer keys, as the texture and sound
    transcodes did:
      - the source: every geometry decoded back must carry the source's values
        (geometry_diff == []), its skin the source's bones and weights (skin_diff),
        and the header the stub declares - flags less the native bit, one morph
        target, the sphere; numTriangles may fall short by zero-area triangles only
        (F46), which the retail check then accounts for.
      - the retail twin: every twinned geometry must read against retail exactly as
        its source did (an edit stays an edit, an exact one stays exact), with
        retail's header and winding; the sections may change only as F52 says.
    Byte equality with retail is reported, not required: retail's strips and vertex
    order are its own stripification (F55), not the GC display lists'.

    Phase 3 item 3 (F59): every collision table is re-pointed at its stem's output
    parts and written as retail's (collision_to_xbox), keyed by its own assetID in
    the same index; the oracle reads it back through the output parts against the
    source's reading and against retail's twin. coll-flags.tsv lists the tables whose
    zero-area triangles took another zero-area window, for the emulator run.

    index.tsv is the driver's (`mod_rel, asset_id, payload`); refused.tsv lists the
    assets that keep their GameCube bytes.
    """
    if not os.path.isdir(MOD_ROOT) or not os.path.isdir(GAME_ROOT):
        print("geom: an input tree is missing; see GAME_ROOT/MOD_ROOT", file=sys.stderr)
        return 2
    emit = os.path.abspath(args.emit) if args.emit else None

    def read(root, rel):
        with open(os.path.join(root, rel), "rb") as fh:
            data = fh.read()
        err = check_scan(data, rel, parse_entries(data))
        if err:
            raise ValueError(err)
        return data

    retail_cache = {}

    def retail(rel):
        if rel not in retail_cache:
            d = read(GAME_ROOT, rel)
            retail_cache[rel] = [(f"{e['type']}:{e['name']}", payload(d, e["off"], e["size"]))
                                 for e in parse_ahdr(d) if e["type"] in ("MODL", "JSP ")]
        return retail_cache[rel]

    def is_clump(buf):
        return bool(buf) and jsp_shape(buf)[0] in ("jsp-clump", "jsp-clump-native")

    def retail_parts(rel, stem, first):
        """Retail's clump parts of a stem: in its own rel, else in its twin_rel (F48)."""
        def of(r):
            return [b for p, b in retail(r) if p.startswith("JSP :") and is_clump(b)
                    and jsp_stem(p[5:]) == stem] if r else []
        here = of(rel) if os.path.exists(os.path.join(GAME_ROOT, rel)) else []
        return here or of(twin_rel(rel, base_of.get(f"JSP :{first}")))

    occ, refused, src, twin = Counter(), Counter(), Counter(), Counter()
    index, refusals, problems = [], [], []
    hidden = Counter()                                # F85: world atomics an overlay model covers
    ctab, coll, cflags = Counter(), Counter(), []     # item 3: collision tables (F59)

    def check_source(label, sbuf, nbuf):
        """The source answer key, geometry by geometry, for one re-encoded asset."""
        for i, (sg, ng) in enumerate(zip(geometry_list(sbuf), geometry_list(nbuf))):
            if sg["native"] is None:
                continue
            s, _w = gc_native_vertices(sbuf, sg)
            n, why = rw_generic_vertices(nbuf, ng)
            if n is None:
                src["output does not decode"] += 1
                problems.append(f"{label} geometry {i}: output does not decode: {why}")
                continue
            if not s["verts"]:                  # an empty stub: its values are retail's
                src["empty stub, retail's twin (judged against retail)"] += 1
                ok = True
            else:
                ok = not geometry_diff(n, s)
                src["values equal" if ok else "VALUES DIFFER"] += 1
            if not ok:
                problems.append(f"{label} geometry {i}: {geometry_diff(n, s)} vs its source")
            flags, nt, _nv, nm = struct.unpack_from("<IIII", sbuf, sg["struct"] + 12)
            h = rw_geometry_header(nbuf, ng)
            ok = (h[0], h[2], h[3][:16]) == (flags & ~RW_NATIVE_GEOMETRY, nm,
                                            sbuf[sg["struct"] + 28:sg["struct"] + 44])
            src["header = stub" if ok else "HEADER != STUB"] += 1
            if not ok:
                problems.append(f"{label} geometry {i}: header differs from its stub")
            src["numTriangles = stub" if h[1] == nt else
                "numTriangles short of stub" if h[1] < nt else "NUMTRIANGLES OVER STUB"] += 1
            gk, _x = gc_skin(skin_body(sbuf, i), stub_vertices(sbuf, i))
            if gk is not None:
                nk, why = rw_skin(skin_body(nbuf, i), stub_vertices(nbuf, i))
                d = skin_diff(gk, s, nk, n) if nk else [f"output skin: {why}"]
                src["skin equal" if not d else "SKIN DIFFERS"] += 1
                if d:
                    problems.append(f"{label} geometry {i}: skin {d} vs its source")
        if is_native_payload(nbuf):
            src["NATIVEDATA LEFT"] += 1
            problems.append(f"{label}: NativeData left")

    def check_twin(fam, label, spairs, rbuf, sections):
        """The retail answer key for one unit: spairs = [(source, output)] parts."""
        sg = [(b, g) for b, _n in spairs for g in geometry_list(b)]
        ng = [(b, g) for _s, b in spairs for g in geometry_list(b)]
        rg = geometry_list(rbuf)
        if len(ng) != len(rg):
            twin[f"{fam} geometry count differs (not judged)"] += 1
            return
        for i, ((sb, s1), (nb, n1), r1) in enumerate(zip(sg, ng, rg)):
            s, _w = geometry_vertices(sb, s1)
            n, _x = geometry_vertices(nb, n1)
            r, _y = geometry_vertices(rbuf, r1)
            if not (s and n and r):
                twin[f"{fam} geometry not decoded"] += 1
                continue
            ds, dn = geometry_diff(s, r), geometry_diff(n, r)
            if not s["verts"] and s1["native"] is not None and not dn:
                twin[f"{fam} geometry exact (an empty stub, retail's twin)"] += 1
                continue
            if ds != dn:
                twin[f"{fam} GEOMETRY VERDICT CHANGED"] += 1
                problems.append(f"{label} geometry {i}: vs retail {dn}, its source {ds}")
                continue
            twin[f"{fam} geometry {'exact' if not dn else 'differs as its source'}"] += 1
            if dn:
                continue
            hn, hr = rw_geometry_header(nb, n1), rw_geometry_header(rbuf, r1)
            what = [k for k, a, b in (("flags", hn[0], hr[0]), ("numTriangles", hn[1], hr[1]),
                                      ("morphs", hn[2], hr[2]), ("sphere", hn[3][:16], hr[3][:16]),
                                      ("has words", hn[3][16:], hr[3][16:])) if a != b]
            twin[f"{fam} header " + ("= retail" if not what else "!= retail: " + ",".join(what))] += 1
            if solid_windings(n["tris"]) == solid_windings(r["tris"]):
                twin[f"{fam} winding = retail"] += 1
            else:
                twin[f"{fam} WINDING != RETAIL"] += 1
                problems.append(f"{label} geometry {i}: winding differs from retail")
            ns, rs = nb[n1["struct"]:], rbuf[r1["struct"]:]
            nln, rln = struct.unpack_from("<I", ns, 4)[0], struct.unpack_from("<I", rs, 4)[0]
            twin[f"{fam} Struct byte-identical to retail"] += ns[12:12 + nln] == rs[12:12 + rln]
        before, after = sections([s for s, _n in spairs]), sections([n for _s, n in spairs])
        gone, came = set((before - after).elements()), set((after - before).elements())
        if gone <= GEOM_GONE_OK and came <= GEOM_NEW_OK:
            twin[f"{fam} sections: only the F52 changes"] += 1
        else:
            twin[f"{fam} SECTIONS CHANGED"] += 1
            problems.append(f"{label}: sections gone {sorted(gone - GEOM_GONE_OK)}, "
                            f"new {sorted(came - GEOM_NEW_OK)}")
        if len(spairs) == 1:
            twin[f"{fam} payload byte-identical to retail"] += spairs[0][1] == rbuf

    def check_coll(label, rel, n, sbuf, obuf, sp):
        """Both answer keys for one rewritten table (F59): re-read from its own bytes,
        through the output parts, it must read as the source does through its own
        (0xBEEF03 on GC) - and as retail's twin table reads through retail's clump."""
        c, x = jsp_coll(sbuf), jsp_coll(obuf)
        if x is None or x["be"] or x["strip"] is not None:
            coll["OUTPUT NOT AN XBOX TABLE"] += 1
            problems.append(f"{label}: output is not an Xbox table")
            return
        srcs = [a for a, _b in sp]
        want = coll_resolve(c["tris"], coll_gc_strips(c, srcs) if c["strip"] is not None
                            and c["tris"] else clump_strips(srcs))
        got = coll_resolve(x["tris"], clump_strips([b for _a, b in sp]))
        moved = [t[0] != u[0] for t, u in zip(x["tris"], c["tris"])]
        kept = (x["nodes"], x["head"], [(f & ~2, p, i) for _a, _m, f, p, i in x["tris"]]) == \
               (c["nodes"], c["head"], [(f & ~2, p, i) for _a, _m, f, p, i in c["tris"]]) \
            and len(x["tris"]) == len(c["tris"]) \
            and all(w and len(set(w)) < 3 for w, mv in zip(want, moved) if mv)
        coll["tables: tree, matIndex, flags kept; atoms but zero-area" if kept
             else "TABLES: TREE CHANGED"] += 1
        coll["triangles: atomIndex moved (zero-area only)"] += sum(moved)
        if not kept:
            problems.append(f"{label}: tree, matIndex, flags or a face's atomIndex changed")

        def verdict(w, g, prefix=""):
            if g == w:
                return prefix + ("reads as retail's twin" if prefix else "reads as its source")
            if g and w and len(set(w)) < 3 and len(set(g)) < 3:
                return prefix + "zero-area, reads another zero-area window"
            return prefix + "READS OTHER POSITIONS"
        vs = [verdict(w, g) for w, g in zip(want, got)]
        coll.update(vs)
        if "READS OTHER POSITIONS" in vs:
            problems.append(f"{label}: triangles read other positions than their source's")
        here = os.path.exists(os.path.join(GAME_ROOT, rel)) and any(
            p == f"JSP :{n}" for p, _b in retail(rel))
        rr = rel if here else twin_rel(rel, base_of.get(f"JSP :{n}"))
        rb = next((b for p, b in retail(rr) if p == f"JSP :{n}" and b
                   and jsp_shape(b)[0].startswith("jsp-coll")), None) if rr else None
        r = jsp_coll(rb) if rb else None
        if r is None:
            coll["retail: no twin"] += 1
            return
        if len(r["tris"]) != len(x["tris"]):
            coll["retail: triangle count differs (not judged)"] += 1
            return
        rw = coll_resolve(r["tris"], clump_strips(
            [b for p, b in retail(rr) if p.startswith("JSP :") and is_clump(b)
             and jsp_stem(p[5:]) == jsp_stem(n)]))
        coll.update(verdict(w, g, "retail: ") for w, g in zip(rw, got))

    def modl_secs(rbuf):
        def f(bufs):
            d = [(None, *geometry_vertices(bufs[0], g)) for g in geometry_list(bufs[0])]
            r = [(None, *geometry_vertices(rbuf, g)) for g in geometry_list(rbuf)]
            return Counter(modl_sections(bufs[0], rbuf, d, r))
        return f

    def jsp_secs(rbuf):
        return lambda bufs: Counter(jsp_sections(bufs, rbuf))

    base_of = base_index(recs)
    try:
        for rec in sorted((r for r in recs.values() if r["tree"] == "mod" and is_valid(r)),
                          key=lambda r: r["rel"]):
            rel = rec["rel"]
            data = read(MOD_ROOT, rel)
            groups, first_name, native_stems = defaultdict(list), {}, set()
            cparts, colls = defaultdict(list), []     # item 3: tables and their parts
            prior_first = {}                           # a stem's first clump part name
            for e in parse_ahdr(data):
                t, n = e["type"], e["name"]
                if t not in ("MODL", "JSP "):
                    continue
                buf = payload(data, e["off"], e["size"])
                native = is_native_payload(buf)
                new = None
                if native:
                    occ[t.strip()] += 1
                    new, why = reencode_clump(buf)
                    if new is None and t == "JSP " and why.startswith("no display lists"):
                        prior = cparts[jsp_stem(n)]    # the stem's parts before this one
                        new, why = reencode_clump(buf, stub_twins(
                            [a for a, _b in prior] + [buf],
                            retail_parts(rel, jsp_stem(n), prior_first.get(jsp_stem(n), n)))[-1])
                    label = f"{rel}::{t.strip()}:{n} ({e['id']})"
                    over = [m for r, m in JSP_OVERLAY if r == rel]
                    if new is not None and t == "JSP " and over and is_clump(buf):
                        fix = [b for f, b in _entries_of(MOD_ROOT, rel[:-4] + ".HIP", ("MODL",))[1]
                               + _entries_of(MOD_ROOT, rel, ("MODL",))[1] if f["name"] == over[0]]
                        new, k = hide_overlaid(new, fix[0])
                        hidden[rel] += k
                    if new is None:
                        refused[f"{t.strip()}: {why}"] += 1
                        refusals.append((rel, str(e["id"]), why))
                    else:
                        if args.oracle:
                            check_source(label, buf, new)
                        if emit:
                            sub = os.path.join(emit, rel.replace("/", os.sep))
                            os.makedirs(sub, exist_ok=True)
                            fn = f"{e['id']}.bin"
                            with open(os.path.join(sub, fn), "wb") as fh:
                                fh.write(new)
                            index.append((rel, str(e["id"]), sub[len(emit) + 1:] + os.sep + fn))
                if t == "JSP " and buf:
                    if jsp_shape(buf)[0].startswith("jsp-coll"):
                        colls.append((e, buf))
                    elif is_clump(buf):
                        cparts[jsp_stem(n)].append((buf, new if new is not None else buf))
                        prior_first.setdefault(jsp_stem(n), n)
                if not args.oracle:
                    continue
                if t == "JSP ":
                    if is_clump(buf):
                        stem = jsp_stem(n)
                        groups[stem].append((buf, new if new is not None else buf))
                        first_name.setdefault(stem, n)
                        if native:
                            native_stems.add(stem)
                    continue
                if new is None:
                    continue
                rr = twin_rel(rel, base_of.get(f"MODL:{n}"))
                rbuf = next((b for p, b in retail(rr) if p == f"MODL:{n}"), None) if rr else None
                if rbuf is None:
                    twin["MODL no twin"] += 1
                    continue
                check_twin("MODL", label, [(buf, new)], rbuf, modl_secs(rbuf))
            for e, buf in colls:
                n, label = e["name"], f"{rel}::JSP :{e['name']} ({e['id']})"
                sp = cparts[jsp_stem(n)]
                ctab["tables"] += 1
                out, info, why = collision_to_xbox(buf, [a for a, _b in sp], [b for _a, b in sp])
                if out is None:
                    refused[f"JSPInfo: {why}"] += 1
                    refusals.append((rel, str(e["id"]), why))
                    continue
                ctab["triangles"] += len(jsp_coll(buf)["tris"])
                ctab["GC indices still right on the output (as-is)"] += info["as-is"]
                for k, c in info["how"].items():
                    ctab[f"remapped: {k}"] += c
                odd = {k: c for k, c in info["how"].items()
                       if k.startswith(("a rotation", "zero-area, another", "zero-area, empty"))}
                if odd:
                    cflags.append((rel, str(e["id"]), n,
                                   ", ".join(f"{k} {c}" for k, c in sorted(odd.items()))))
                if emit:
                    sub = os.path.join(emit, rel.replace("/", os.sep))
                    os.makedirs(sub, exist_ok=True)
                    fn = f"{e['id']}.bin"
                    with open(os.path.join(sub, fn), "wb") as fh:
                        fh.write(out)
                    index.append((rel, str(e["id"]), sub[len(emit) + 1:] + os.sep + fn))
                if args.oracle:
                    check_coll(label, rel, n, buf, out, sp)
            if not args.oracle:
                continue
            groups = {k: v for k, v in groups.items() if k in native_stems
                      and all(n is not s or not is_native_payload(s) for s, n in v)}
            if groups and os.path.exists(os.path.join(GAME_ROOT, rel)):
                for key, rbuf in retail(rel):
                    t, n = key.split(":", 1)
                    if t == "JSP " and is_clump(rbuf) and jsp_stem(n) in groups:
                        check_twin("JSP", f"{rel}::{n}", groups.pop(jsp_stem(n)), rbuf,
                                   jsp_secs(rbuf))
            for stem, spairs in sorted(groups.items()):
                pair = f"JSP :{first_name[stem]}"
                rr = twin_rel(rel, base_of.get(pair))
                rbuf = next((b for p, b in retail(rr) if p == pair and is_clump(b)),
                            None) if rr else None
                if rbuf is None:
                    twin["JSP stem no twin"] += 1
                    continue
                check_twin("JSP", f"{rel}::{stem} @ {rr}", spairs, rbuf, jsp_secs(rbuf))
    except ValueError as ex:
        print(f"geom: {ex}", file=sys.stderr)
        return 2

    total = sum(occ.values())
    ngeom_bad = sum(c for k, c in refused.items() if not k.startswith("JSPInfo"))
    print(f"geom: {total} native occurrences (MODL {occ['MODL']}, JSP {occ['JSP']}), "
          f"{total - ngeom_bad} re-encoded, {ngeom_bad} refused")
    for k, c in refused.most_common():
        print(f"  ! {k:60s} {c:>6}")
    for rel, model in JSP_OVERLAY:
        print(f"geom: F85 {rel}: {hidden[rel]} world atomics {model} covers stop rendering")
    ncoll_bad = sum(c for k, c in refused.items() if k.startswith("JSPInfo"))
    print(f"geom: {ctab['tables']} collision tables (F59), {ctab['tables'] - ncoll_bad} "
          f"re-pointed at the output clump and written as retail's")
    for k, c in sorted(ctab.items()):
        if k != "tables":
            print(f"   {k:56s} {c:>7}")
    if args.oracle:
        for title, tally in (("source (output decoded vs the mod's own bytes)", src),
                             ("retail twin", twin)):
            print(f"\noracle, {title}:")
            for k, c in sorted(tally.items()):
                print(f"   {k:56s} {c:>6}")
        print("\noracle, collision tables (output read through the output clump):")
        for k, c in sorted(coll.items()):
            print(f"   {k:56s} {c:>7}")
        print("NOTE: numTriangles short of the stub = zero-area triangles the strips do "
              "not carry (F46); retail's strips are its own (F55).")
        for p in problems[:40]:
            print(f"  ! {p}")
        if len(problems) > 40:
            print(f"  ! ... {len(problems) - 40} more")
    if emit:
        os.makedirs(emit, exist_ok=True)
        with open(os.path.join(emit, "index.tsv"), "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tasset_id\tpayload\n")
            for row in index:
                fh.write("\t".join(row) + "\n")
        with open(os.path.join(emit, "refused.tsv"), "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tasset_id\treason\n")
            for row in refusals:
                fh.write("\t".join(row) + "\n")
        with open(os.path.join(emit, "coll-flags.tsv"), "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tasset_id\tname\tremapped_by\n")
            for row in cflags:
                fh.write("\t".join(row) + "\n")
        print(f"\nemit: {emit} ({len(index)} payloads + index.tsv, refused.tsv, "
              f"coll-flags.tsv)")
    return 1 if problems else 0


# ------------------------------------------------ cutscenes (Phase 3 item 2)
# A CSN (IP AssetCSN, the decomp's xCutsceneInfo, F60): a header area - 12 u32
# (magic, id, numData, numTime, maxModel, maxBufEven, maxBufOdd, headerSize,
# visCount, visSize, breakCount, pad), the audio track names, numData data entries
# (type, id, chunkSize, fileOffset), numTime time-chunk offsets, the total length,
# the visibility table and the break list - then each data entry's bytes and each
# time chunk, every one on the 0x800 grid. A time chunk is (start, end, numData,
# chunkIndex) and its items, each a data entry (fileOffset 0) and its bytes, on 16.

CSN_MODEL, CSN_ANIM, CSN_CAMERA, CSN_SOUND, CSN_JDMODEL, CSN_JDANIM = 1, 2, 3, 5, 6, 7


def _pad(n, a):
    return (n + a - 1) // a * a


def csn_parse(buf):
    """A CSN's parts, in its own endianness (the magic says which: `CTSN` is Xbox).

    Keys: e, h (the 12 header words), audio (the track names, raw), data ([type,
    id, chunkSize, fileOffset, bytes] - bytes empty for an entry the engine finds
    elsewhere), vis, brk (raw), chunks ([16-byte chunk header, [[type, id, gap,
    bytes]]] - gap is the fileOffset's bytes before the item's own, 0 in every
    measured chunk).
    """
    e = "<" if buf[:4] == b"CTSN" else ">"
    h = list(struct.unpack_from(e + "12I", buf, 0))
    nd, nt, hs, vs, bc = h[2], h[3], h[7], h[9], h[10]
    o = hs - (nd * 16 + nt * 4 + vs * 4 + bc * 8 + 4)
    data = []
    for i in range(nd):
        t, a, cs, fo = struct.unpack_from(e + "4I", buf, o + 16 * i)
        data.append([t, a, cs, fo, buf[fo:fo + cs] if cs else b""])
    to = o + 16 * nd
    v = to + 4 * nt + 4
    chunks = []
    for c in struct.unpack_from(e + f"{nt}I", buf, to):
        n = struct.unpack_from(e + "I", buf, c + 8)[0]
        p, items = c + 16, []
        for _ in range(n):
            t, a, cs, fo = struct.unpack_from(e + "4I", buf, p)
            items.append([t, a, buf[p + 16:p + 16 + fo], buf[p + 16 + fo:p + 16 + fo + cs]])
            p = _pad(p + 16 + fo + cs, 16)
        chunks.append([buf[c:c + 16], items])
    return {"e": e, "h": h, "audio": buf[48:o], "data": data, "vis": buf[v:v + vs * 4],
            "brk": buf[v + vs * 4:v + vs * 4 + bc * 8], "chunks": chunks}


def csn_build(c, e):
    """Lay parsed parts out in endianness `e`, as the exporter did (IP's
    AssetCSN.Serialize is the same rule): header area, the 0x800 grid, each data
    entry's bytes, each time chunk. maxModel is the largest padded model, maxBufEven
    and maxBufOdd the largest padded chunk of each parity, and the word after the
    time offsets is the total length - the engine sizes its buffers from them.
    The header words, the chunk headers, the visibility table and the break list are
    written as `c` holds them: converting their order is the caller's."""
    h = list(c["h"])
    nd, nt = len(c["data"]), len(c["chunks"])
    head = 48 + len(c["audio"]) + 16 * nd + 4 * nt + 4 + len(c["vis"]) + len(c["brk"])
    out = bytearray(_pad(head, 0x800))
    entries, maxm = [], 0
    for t, a, cs, fo, x in c["data"]:
        if not x:
            entries.append((t, a, cs, fo))
            continue
        entries.append((t, a, len(x), len(out)))
        out += x + bytes(_pad(len(x), 0x800) - len(x))
        if t == CSN_MODEL:
            maxm = max(maxm, _pad(len(x), 0x800))
    offs, bufs = [], [0, 0]
    for i, (raw, items) in enumerate(c["chunks"]):
        ch = bytearray(raw)
        for t, a, gap, x in items:
            ch += struct.pack(e + "4I", t, a, len(x), len(gap)) + gap + x
            ch += bytes(_pad(len(ch), 16) - len(ch))
        offs.append(len(out))
        out += ch + bytes(_pad(len(ch), 0x800) - len(ch))
        bufs[i % 2] = max(bufs[i % 2], _pad(len(ch), 0x800))
    h[2:8] = [nd, nt, maxm, bufs[0], bufs[1], head]
    area = (struct.pack(e + "12I", *h) + c["audio"]
            + b"".join(struct.pack(e + "4I", *x) for x in entries)
            + struct.pack(e + f"{nt}I", *offs) + struct.pack(e + "I", len(out))
            + c["vis"] + c["brk"])
    out[:len(area)] = area
    return bytes(out)


def _widths(buf, spans):
    """buf with each (length, width) span swapped unit by unit (width 0: kept as
    bytes), in order; the rest after the last span is kept. None when a span runs
    past the end - the field counts do not describe the bytes."""
    out, p = bytearray(), 0
    for n, w in spans:
        x = buf[p:p + n]
        y = swap16(x) if w == 2 else swap32(x) if w == 4 else x
        if n < 0 or len(x) != n or y is None:
            return None
        out += y
        p += n
    return bytes(out + buf[p:])


def csn_anim_xbox(x):
    """xCutsceneAnimHdr (RootIndex, Translate) then SKB1 (IP AssetANIM_V1): magic and
    flags u32, bone and time counts u16, key count u32, scale 3f, keyframes of eight
    u16, times f32, per-bone u16 offsets for every time but the last. What follows is
    the exporter's pad to 4 - garbage the engine does not read - and is kept, as IP
    keeps it (its UnknownBytes)."""
    if len(x) < 36:
        return None
    bones, times = struct.unpack_from(">HH", x, 24)
    keys = struct.unpack_from(">I", x, 28)[0]
    return _widths(x, ((24, 4), (4, 2), (16, 4), (16 * keys, 2), (4 * times, 4),
                       (2 * bones * max(times - 1, 0), 2)))


def csn_jdmodel_xbox(x):
    """A JDelta model (`JDTM`, F62): the magic as bytes, then every word up to the first
    target - five header u32 (the second is the first target's offset less 8), the
    runs and the base vertices - is 32-bit; each target is the decomp's JDeltaTarget
    (skipSize, numRuns, numVerts, scale; runs of two i32) and its s16 deltas, padded to
    skipSize with one more s16. Targets run to the end of the payload."""
    if len(x) < 24 or x[:4] != b"JDTM":
        return None
    spans, p = [(4, 0), (struct.unpack_from(">I", x, 8)[0] + 4, 4)], struct.unpack_from(">I", x, 8)[0] + 8
    while p < len(x):
        if p + 16 > len(x):
            return None
        skip, runs = struct.unpack_from(">II", x, p)
        if skip < 16 + 8 * runs or p + skip > len(x):
            return None
        spans += [(16 + 8 * runs, 4), (skip - 16 - 8 * runs, 2)]
        p += skip
    return _widths(x, spans)


def csn_jdanim_xbox(x):
    """A JDelta animation (`JDTA`): the magic as bytes, frame and weight counts u32,
    then f32 times and f32 weights per frame; the zero pad to 16 is kept."""
    if len(x) < 12 or x[:4] != b"JDTA":
        return None
    frames, weights = struct.unpack_from(">II", x, 4)
    return _widths(x, ((4, 0), (8 + 4 * frames * (1 + weights), 4)))


def csn_item_xbox(t, x):
    """One CSN data item in Xbox order, or None when its fields do not fit it. RW
    models are little-endian on both platforms and pass through (F61); a camera is a
    u32 count and 16-word FlyFrames, all 32-bit; Sound is the caller's (csn_to_xbox)."""
    if not x or t == CSN_MODEL:
        return x
    if t == CSN_ANIM:
        return csn_anim_xbox(x)
    if t == CSN_CAMERA:
        return swap32(x)
    if t == CSN_JDMODEL:
        return csn_jdmodel_xbox(x)
    if t == CSN_JDANIM:
        return csn_jdanim_xbox(x)
    return None


def csn_parts_xbox(c):
    """(parts, why): a parsed GC CSN's parts in Xbox order, Sound items untouched.

    The header words and chunk headers are all 32-bit and csn_build writes the words
    in its own order, so they need nothing here; the visibility table is u32 words
    the engine reads as such (`U32* Visibility`), which IP carries as raw bytes (F61);
    the break list is (f32, i32). Refused, never guessed, when an item's fields do not
    describe its bytes."""
    x = dict(c, e="<", vis=swap32(c["vis"]), brk=swap32(c["brk"]), data=[], chunks=[])
    if x["vis"] is None or x["brk"] is None:
        return None, "visibility or breaks not whole words; "
    if len(c["audio"]) != 32:
        return None, "audio tracks not the one-track (two names) block; "
    for t, a, cs, fo, b in c["data"]:
        n = csn_item_xbox(t, b)
        if n is None:
            return None, f"data {t}:{a:08x} does not fit its fields; "
        x["data"].append([t, a, cs, fo, n])
    for raw, items in c["chunks"]:
        conv = []
        for t, a, gap, b in items:
            n = b if t == CSN_SOUND else csn_item_xbox(t, b)
            if n is None:
                return None, f"chunk item {t}:{a:08x} does not fit its fields; "
            conv.append([t, a, gap, n])
        x["chunks"].append([swap32(raw) if c["e"] != "<" else raw, conv])
    return x, None


def csn_sound_stream(c):
    """(sound id, the Sound items' bytes in chunk order, every item 32-aligned in its
    chunk). The engine streams one or two channels (iCSSoundSetup); all 47 of the
    mod's sounding cutscenes and all 31 of retail's carry one - id None when none."""
    ids, parts, aligned = [], [], True
    for _raw, items in c["chunks"]:
        p = 16
        for t, a, gap, b in items:
            if t == CSN_SOUND:
                ids.append(a)
                parts.append(b)
                aligned &= (p + 16 + len(gap)) % 32 == 0
            p = _pad(p + 16 + len(gap) + len(b), 16)
    return (ids[0] if ids else None), b"".join(parts), aligned


def _cutscene_row(data, sid):
    """(row, payload) of the archive's own SNDS `sid` and the row naming it (a CIN
    row, F40), or None when either is missing or the row does not fit the payload."""
    row = sndi_rows_by_id(data).get(sid)
    ent = next((e for e in parse_ahdr(data) if e["id"] == sid), None)
    raw = payload(data, ent["off"], ent["size"]) if ent else None
    if row is None or not raw or dsp_body(row, raw) is None:
        return None
    return row, raw


def cutscene_sound_body(data, sid):
    """The DSP body of cutscene sound `sid` (its .dsp headers stripped), or None."""
    got = _cutscene_row(data, sid)
    return dsp_body(*got)[0] if got else None


def cutscene_sound(data, sid):
    """(DSP body, PCM16) of cutscene sound `sid`, decoded through its own row as
    `sound --emit` decodes the same SNDS; None when there is none."""
    got = _cutscene_row(data, sid)
    return (dsp_body(*got)[0], pcm16(dsp_decode(*got))) if got else None


def csn_sound_fits(body, dsp):
    """The GC Sound items `dsp` are the SNDS body cut from its first byte (F63): equal
    up to the body's last frame - the one its payload is short of (F40), which the
    items carry otherwise - and at most one frame longer than the body."""
    k = (min(len(body), len(dsp)) // 8 - 1) * 8
    return k > 0 and body[:k] == dsp[:k] and len(dsp) <= len(body) + 8


# F72: the Xbox streams a cutscene's sound in chunks of 36,864 samples (73,728 B of PCM16 at
# 44.1 kHz, 147,456 in the first, which pre-buffers one) - every retail chunk but the last is
# 0.8359 s. The mod's are the GameCube's 0.6502 s (16,384 B of DSP), and on Xbox that sound
# pauses at every chunk; with retail's chunks it plays clean. So each converted CSN is re-cut.
CSN_CHUNK = 36864 / 44100


def skb_parse(x):
    """An Xbox Anim item: (xCutsceneAnimHdr + SKB1 head bytes, scale, [per bone
    [(t, quat s16 x4, tran f32 x3)]], times[-1]) - each bone's keys in time order, the
    decomp's layout (iAnimSKB.cpp): keys, times, then per interval one key index per bone."""
    nb, nt, nk = struct.unpack_from("<HHI", x, 24)
    sc = struct.unpack_from("<3f", x, 32)
    keys = [struct.unpack_from("<H4h3h", x, 44 + 16 * i) for i in range(nk)]
    times = struct.unpack_from(f"<{nt}f", x, 44 + 16 * nk)
    off = struct.unpack_from(f"<{(nt - 1) * nb}H", x, 44 + 16 * nk + 4 * nt) if nt > 1 else ()
    bones = []
    for b in range(nb):
        ks = [off[i * nb + b] for i in range(nt - 1)] if nt > 1 else [b]
        lo, hi = min(ks), max(ks) + (1 if nt > 1 else 0)
        bones.append([(times[keys[k][0]], keys[k][1:5], tuple(keys[k][5 + a] * sc[a] for a in range(3)))
                      for k in range(lo, hi + 1)])
    return x[:24], sc, bones, times[-1]


def skb_build(head, bones):
    """An Xbox Anim item from skb_parse's parts, its times the union of the bones' keys and
    its scale, per axis, the largest |translation| over 32,766 - what fits, most precisely."""
    times = sorted({t for keys in bones for t, _q, _p in keys})
    ti = {t: i for i, t in enumerate(times)}
    sc = [max((abs(p[a]) for keys in bones for _t, _q, p in keys), default=0) / 32766 or 1.0
          for a in range(3)]
    keys, first = [], []
    for kb in bones:
        first.append(len(keys))
        keys += [(ti[t], *q, *(max(-32767, min(32767, round(p[a] / sc[a]))) for a in range(3)))
                 for t, q, p in kb]
    off, at = [], [0] * len(bones)
    for i in range(len(times) - 1):         # per interval, each bone's key at or before it
        for b, kb in enumerate(bones):
            while at[b] + 1 < len(kb) and kb[at[b] + 1][0] <= times[i]:
                at[b] += 1
            off.append(first[b] + min(at[b], len(kb) - 2) if len(kb) > 1 else first[b])
    out = (head[:24] + struct.pack("<HHI3f", len(bones), len(times), len(keys), *sc)
           + b"".join(struct.pack("<H4h3h", *k) for k in keys)
           + struct.pack(f"<{len(times)}f", *times) + struct.pack(f"<{len(off)}H", *off))
    return out + bytes(-len(out) % 4)


def quat_slerp(a, b, u):
    """RtQuatSlerp: the shorter arc from a to b, u in [0, 1]."""
    d = sum(x * y for x, y in zip(a, b))
    if d < 0:
        b, d = [-x for x in b], -d
    if d > 0.9995:
        wa, wb = 1 - u, u
    else:
        th = math.acos(min(1.0, d))
        wa, wb = math.sin((1 - u) * th) / math.sin(th), math.sin(u * th) / math.sin(th)
    return [wa * x + wb * y for x, y in zip(a, b)]


def skb_key_at(keys, t, tol=1e-4):
    """One bone's (quat s16 x4, tran) at time t - the key itself when one sits within tol
    (building a grid: a chunk edge's key), else iAnimEvalSKB's slerp / lerp between its
    neighbours, clamped at the ends. tol=0 evaluates as the engine does."""
    for kt, q, p in keys:
        if abs(kt - t) <= tol:
            return q, p
    before = [k for k in keys if k[0] < t]
    after = [k for k in keys if k[0] > t]
    if not before or not after:
        k = after[0] if not before else before[-1]
        return k[1], k[2]
    (ta, qa, pa), (tb, qb, pb) = before[-1], after[0]
    u = (t - ta) / (tb - ta)
    q = quat_slerp([v / 32767 for v in qa], [v / 32767 for v in qb], u)
    return (tuple(max(-32767, min(32767, round(v * 32767))) for v in q),
            tuple(x + (y - x) * u for x, y in zip(pa, pb)))


def csn_regrid(parts):
    """parts (Xbox byte order, Sound items already PCM) re-cut on retail's chunk grid (F72).

    Boundaries k * CSN_CHUNK up to the cutscene's end. Per new chunk: the sound stream cut
    147,456 B first then 73,728 B, first in the chunk (32-aligned, as iCSSoundGetData wants);
    camera frames floor(30*T0) .. floor(30*T1)+1 (xCutscene_SetCamera reads frames at 30 per
    second, absolute - the exporter's rule, byte-equal on every twin); JDelta frames from the
    one before the last at or before T0 to the first at or after T1 (absolute times; retail's
    windows are that or one frame earlier at both ends, from exporter state the file does not
    hold - this contains both and brackets every time in the chunk); each Anim instance's keys inside the chunk plus one on each
    edge - a source key when one sits there, else the engine's interpolation - its times made
    chunk-relative. Cameras and JDelta are moved, never re-sampled; only Anim edges are new."""
    chunks = parts["chunks"]
    end = struct.unpack_from("<f", chunks[-1][0], 4)[0]
    bounds = [0.0]
    while struct.unpack("<f", struct.pack("<f", len(bounds) * CSN_CHUNK))[0] < end - 1e-4:
        bounds.append(struct.unpack("<f", struct.pack("<f", len(bounds) * CSN_CHUNK))[0])
    bounds.append(end)
    stream, cams, jd, anims, order, present = b"", {}, {}, {}, [], {}
    for ci, (raw, items) in enumerate(chunks):
        t0, t1 = struct.unpack_from("<2f", raw, 0)
        seen = Counter()
        for t, a, _gap, x in items:
            key = (t, a, seen[(t, a)])
            seen[(t, a)] += 1
            if key not in present:
                order.append(key)
            present.setdefault(key, []).append((t0, t1))
            if t == CSN_SOUND:
                stream += x
            elif t == CSN_CAMERA:
                for i in range(struct.unpack_from("<I", x, 0)[0]):
                    f = x[4 + 64 * i:68 + 64 * i]
                    cams.setdefault(key, {}).setdefault(struct.unpack_from("<i", f, 0)[0], f)
            elif t == CSN_JDANIM:
                nf, nw = struct.unpack_from("<II", x, 4)
                d = jd.setdefault(key, [x[:4], nw, []])
                for i in range(nf):
                    tb = x[12 + 4 * i:16 + 4 * i]
                    fr = (tb, x[12 + 4 * nf + 4 * nw * i:12 + 4 * nf + 4 * nw * (i + 1)])
                    tt = struct.unpack("<f", tb)[0]
                    # A frame written by two chunks is kept once: same weights, time equal
                    # or a float's noise away. Different weights are different frames, even
                    # at one time - the exporter's leading pair (a denormal and 0.0) is two.
                    if not any(abs(struct.unpack("<f", t_)[0] - tt) < 1e-4 and w == fr[1]
                               for t_, w in d[2]):
                        d[2].append(fr)
            elif t == CSN_ANIM:
                head, _sc, bones, _dur = skb_parse(x)
                a_ = anims.setdefault(key, [head, [[] for _ in bones]])
                for b, kb in enumerate(bones):
                    # iAnimEvalSKB clamps to the item's first and last key, so a bone holds
                    # them to the chunk's edges - where the next chunk may start past a cut
                    kb = ([(0.0, kb[0][1], kb[0][2])] if kb[0][0] > 1e-4 else []) + kb
                    if kb[-1][0] < t1 - t0 - 1e-4:
                        kb = kb + [(t1 - t0, kb[-1][1], kb[-1][2])]
                    a_[1][b] += [(t0 + kt, q, p) for kt, q, p in kb]
            else:                    # Null (2 in the mod): carried as it is
                present.setdefault(("raw", key), x)
    out = []
    for i, (T0, T1) in enumerate(zip(bounds, bounds[1:])):
        items = []
        s0 = 0 if i == 0 else 147456 + 73728 * (i - 1)
        s1 = 147456 if i == 0 else s0 + 73728
        for key in order:
            t, a, _n = key
            if not any(p0 < T1 - 1e-6 and p1 > T0 + 1e-6 for p0, p1 in present[key]):
                continue
            if t == CSN_SOUND:
                if s0 < len(stream):
                    items.insert(0, [t, a, b"", stream[s0:s1]])
            elif t == CSN_CAMERA:
                fr = cams[key]
                sel = [fr[f] for f in sorted(fr) if math.floor(30 * T0) <= f <= math.floor(30 * T1) + 1]
                items.append([t, a, b"", struct.pack("<I", len(sel)) + b"".join(sel)])
            elif t == CSN_JDANIM:
                magic, nw, fr = jd[key]
                ts = [struct.unpack("<f", t_)[0] for t_, _w in fr]
                a_ = max([j for j, tt in enumerate(ts) if tt <= T0] or [0])
                b_ = min([j for j, tt in enumerate(ts) if tt >= T1] or [len(ts) - 1])
                sel = fr[max(a_ - 1, 0):b_ + 1]   # brackets every time in the chunk
                body = (magic + struct.pack("<II", len(sel), nw) + b"".join(t_ for t_, _w in sel)
                        + b"".join(w for _t, w in sel))
                items.append([t, a, b"", body + bytes(-len(body) % 16)])
            elif t == CSN_ANIM:
                head, samples = anims[key]
                bones = []
                for s in samples:
                    ks = []                 # time order; a chunk edge's key twice -> once,
                    for k in sorted(s, key=lambda k: k[0]):         # unless its two keys
                        if ks and k[0] - ks[-1][0] <= 1e-4:         # differ: a cut on the
                            if (k[1], k[2]) == (ks[-1][1], ks[-1][2]):   # mod's edge, kept
                                continue                            # as a step 0.2 ms long
                            ks[-1] = (k[0] - 2e-4, ks[-1][1], ks[-1][2])
                        ks.append(k)
                    inner = [(kt - T0, q, p) for kt, q, p in ks if T0 + 1e-4 < kt < T1 - 1e-4]
                    qa, pa = skb_key_at(ks, T0)
                    qb, pb = skb_key_at(ks, T1)
                    rel = lambda v: struct.unpack("<f", struct.pack("<f", v))[0]
                    bones.append([(0.0, qa, pa)] + [(rel(kt), q, p) for kt, q, p in inner]
                                 + [(rel(T1 - T0), qb, pb)])
                items.append([t, a, b"", skb_build(head, bones)])
            else:
                items.append([t, a, b"", present[("raw", key)]])
        out.append([struct.pack("<2f2I", T0, T1, len(items), i), items])
    return dict(parts, chunks=out), None


def csn_sample(c, T, cache=None):
    """Every track of a parsed Xbox-order CSN at time T, as the engine reads it: {(type, id,
    n): value} - Anim per bone (quat / 32767, translation), iAnimEvalSKB's reading; Camera
    the frames floor(30T) and the next (xCutscene_SetCamera's pair); JDAnim the weights lerped
    between the frames around T (JDeltaEval). The chunk is the one holding T;
    `cache`, a dict kept for one comparison, holds each Anim item's parse."""
    cache = {} if cache is None else cache
    for raw, items in c["chunks"]:
        t0, t1 = struct.unpack_from("<2f", raw, 0)
        if t0 - 1e-6 <= T <= t1 + 1e-6:
            break
    out, seen = {}, Counter()
    for t, a, _g, x in items:
        key = (t, a, seen[(t, a)])
        seen[(t, a)] += 1
        if t == CSN_ANIM:
            if id(x) not in cache:
                _h, _sc, bones, dur = skb_parse(x)
                cache[id(x)] = (x, dur, [(kb, [k[0] for k in kb]) for kb in bones], _sc)
            _x, dur, bones, sc = cache[id(x)]
            tt, vals = max(0.0, min(T - t0, dur)), []
            for kb, kts in bones:
                j = bisect.bisect_left(kts, tt)
                q, p = skb_key_at(kb[max(j - 1, 0):j + 1], tt, tol=0)   # its neighbours
                vals.append((tuple(v / 32767 for v in q), p, sc))
            out[key] = vals
        elif t == CSN_CAMERA:
            fr = {struct.unpack_from("<i", x, 4 + 64 * i)[0]: x[4 + 64 * i:68 + 64 * i]
                  for i in range(struct.unpack_from("<I", x, 0)[0])}
            f = math.floor(30 * T)
            out[key] = (fr.get(f), fr.get(f + 1))
        elif t == CSN_JDANIM:
            nf, nw = struct.unpack_from("<II", x, 4)
            ts = struct.unpack_from(f"<{nf}f", x, 12)
            ws = [struct.unpack_from(f"<{nw}f", x, 12 + 4 * nf + 4 * nw * i) for i in range(nf)]
            i = max([j for j, tt in enumerate(ts) if tt <= T] or [0])
            if i + 1 < nf and ts[i + 1] > ts[i]:
                u = min(max((T - ts[i]) / (ts[i + 1] - ts[i]), 0.0), 1.0)
                out[key] = (tuple(p + (q - p) * u for p, q in zip(ws[i], ws[i + 1])), False)
            else:                   # no frame after T in this chunk: the weights hold
                out[key] = (ws[i], True)
    return out


def csn_sample_diff(a, b, end, step=1 / 97):
    """Largest differences between two parsed Xbox-order CSNs sampled every `step` seconds:
    (quat, translation in quantization steps - the larger item's scale, JDelta weight,
    camera frame pairs that differ, samples, JDelta samples b holds - no frame after T in
    b's chunk, an exporter window; not compared)."""
    dq = dp = dw = 0.0
    dc = n = held = 0
    T, ca, cb = 0.0, {}, {}
    while T <= end:
        sa, sb = csn_sample(a, T, ca), csn_sample(b, T, cb)
        for k in sa.keys() & sb.keys():
            if k[0] == CSN_ANIM:
                for (qa, pa, sa_), (qb, pb, sb_) in zip(sa[k], sb[k]):
                    dq = max(dq, min(max(abs(x - y) for x, y in zip(qa, qb)),
                                     max(abs(x + y) for x, y in zip(qa, qb))))
                    dp = max(dp, max(abs(x - y) / max(u, v) for x, y, u, v in zip(pa, pb, sa_, sb_)))
            elif k[0] == CSN_CAMERA:
                dc += sa[k] != sb[k]
            elif k[0] == CSN_JDANIM:
                if sb[k][1]:
                    held += 1
                else:
                    dw = max(dw, max((abs(x - y) for x, y in zip(sa[k][0], sb[k][0])), default=0.0))
        n += 1
        T += step
    return dq, dp, dw, dc, n, held


def csn_to_xbox(buf, sound_of):
    """(Xbox CSN, why): csn_parts_xbox, then each Sound item replaced by its PCM.

    The GC Sound items are the SNDS body cut in order from its first byte (F63), the
    last item running into the final frame the payload is short of (F40) and at most
    one frame past it (csn_sound_fits). Each is replaced by the same span of the PCM: DSP byte o is sample o/8*14, PCM byte o*7/2, clipped at
    the sound's end. `sound_of(id)` is cutscene_sound's (body, pcm) or None; a
    cutscene whose items are not its SNDS is refused, never guessed."""
    c = csn_parse(buf)
    parts, why = csn_parts_xbox(c)
    if parts is None:
        return None, why
    sid, dsp, _aligned = csn_sound_stream(c)
    if sid is not None:
        if any(t == CSN_SOUND and a != sid for _r, its in c["chunks"] for t, a, _g, _b in its):
            return None, "two sound channels; "
        got = sound_of(sid)
        if got is None:
            return None, f"no SNDS {sid:08x} with a row that fits it; "
        body, pcm = got
        if not csn_sound_fits(body, dsp):
            return None, f"sound items are not SNDS {sid:08x}'s body; "
        o = 0
        for _raw, items in parts["chunks"]:
            for it in items:
                if it[0] == CSN_SOUND:
                    n = len(it[3])
                    it[3] = pcm[o * 7 // 2:min((o + n) * 7 // 2, len(pcm))]
                    o += n
        parts, why = csn_regrid(parts)       # F72: retail's chunk grid, or the sound pauses
        if parts is None:
            return None, why
    return csn_build(parts, "<"), None


def ctoc_to_xbox(buf, xbox_csn):
    """(Xbox CTOC, why) for a GC one: its count, then the header area of each cutscene
    it lists, in its order, taken from `xbox_csn[id]` - the converted CSN, which may
    live in another archive (b1/b103, b2/b203 and bb/bb05 list cutscenes they do not
    hold). A GC header area is the cutscene's own bytes, so the table is exactly the
    converted ones' (F64); refused when a listed cutscene has no conversion."""
    if len(buf) < 4:
        return None, "empty; "
    n, p, out = struct.unpack_from(">I", buf, 0)[0], 4, [struct.pack("<I", struct.unpack_from(">I", buf, 0)[0])]
    for _ in range(n):
        if p + 48 > len(buf) or buf[p:p + 4] != b"NSTC":
            return None, "not a GameCube table of CSN headers; "
        sid, hs = struct.unpack_from(">I", buf, p + 4)[0], struct.unpack_from(">I", buf, p + 28)[0]
        x = xbox_csn.get(sid)
        if x is None:
            return None, f"no converted CSN {sid:08x}; "
        out.append(x[:struct.unpack_from("<I", x, 28)[0]])
        p += hs
    return (b"".join(out), None) if p == len(buf) else (None, "trailing bytes; ")


def _entries_of(root, rel, types):
    """(archive bytes, [(entry, payload)]) of the entries of `types`, or (None, [])."""
    p = os.path.join(root, rel)
    if not os.path.exists(p):
        return None, []
    with open(p, "rb") as fh:
        d = fh.read()
    return d, [(e, payload(d, e["off"], e["size"])) for e in parse_ahdr(d) if e["type"] in types]


def csn_verb(recs, args):
    """Phase 3 item 2 verb. Plain `csn` is the read-only census of both input trees
    (F60-F65); `--emit DIR` writes every CSN and CTOC converted, with the driver's
    three-column index.tsv and refused.tsv; `--oracle` checks an emit.

    The census measures what the conversion rests on: the layout round trip, what
    each data type is and weighs, the Sound items as their SNDS cut in order (GC:
    the DSP body from byte 0; retail: a prefix of its PCM payload), CTOC as the
    listed cutscenes' header areas, and the twins - RW models identical, JDelta
    models and visibility tables as the width rule converts them, retail's nCIN.

    The oracle has three answer keys: the output itself (Xbox magic, re-laid out it
    is its own bytes, every Sound item 32-aligned), the source (same data entries; on
    retail's chunk grid when it streams sound, F72, the silent keeping the source's;
    every track sampled as the engine evaluates it - Anim within its quantization,
    JDelta and camera exact where the source's own chunk brackets the time; the sound
    stream a prefix of the SNDS's PCM - of out/'s SNDS too, once swept), and the retail
    twin (grid, items and camera frames identical, data entries, visibility, the
    stream's SNR against retail's, the tracks' distance from retail's).
    """
    if not os.path.isdir(MOD_ROOT) or not os.path.isdir(GAME_ROOT):
        print("csn: an input tree is missing; see GAME_ROOT/MOD_ROOT", file=sys.stderr)
        return 2
    rels = sorted(r["rel"] for r in recs.values() if r["tree"] == "mod" and is_valid(r))
    both = sorted({r["rel"] for r in recs.values() if is_valid(r)})
    names = {1: "Model", 2: "Anim", 3: "Camera", 4: "Morph", 5: "Sound", 6: "JDModel",
             7: "JDAnim", 0: "Null"}
    heads = lambda b: b[:struct.unpack_from("<I" if b[:4] == b"CTSN" else ">I", b, 28)[0]]
    detail = []

    if args.emit is None and not args.oracle:
        kinds, layout, sound, twin, ctoc = Counter(), Counter(), Counter(), Counter(), Counter()
        all_heads = {"mod": {}, "ret": {}}
        tables = []
        for rel in both:
            for side, root in (("mod", MOD_ROOT), ("ret", GAME_ROOT)):
                d, es = _entries_of(root, rel, ("CSN ", "CTOC", "SNDI"))
                for e, b in es:
                    if e["type"] == "SNDI":
                        lay = sndi_layout(b or b"")
                        if lay:
                            sound[(side, "SNDI tables", lay[0], "with CIN rows" if lay[3] else "nCIN 0")] += 1
                        continue
                    if e["type"] == "CTOC":
                        tables.append((side, rel, b))
                        continue
                    c = csn_parse(b)
                    all_heads[side][e["id"]] = heads(b)
                    layout[(side, "re-laid out = own bytes", csn_build(c, c["e"]) == b)] += 1
                    for t, _a, _cs, _fo, x in c["data"]:
                        if x:
                            kinds[(side, "data", names.get(t, t))] += 1
                            kinds[(side, "data bytes", names.get(t, t))] += len(x)
                    for _raw, items in c["chunks"]:
                        for t, _a, _g, x in items:
                            kinds[(side, "chunk", names.get(t, t))] += 1
                            kinds[(side, "chunk bytes", names.get(t, t))] += len(x)
                    sid, stream, aligned = csn_sound_stream(c)
                    sound[(side, "Sound items 32-aligned", aligned)] += 1
                    if sid is None:
                        sound[(side, "cutscenes without sound")] += 1
                        continue
                    own = next((y for f, y in _entries_of(root, rel, ("SNDS",))[1] if f["id"] == sid), None)
                    if side == "mod":
                        got = cutscene_sound_body(d, sid)
                        body = got if got is not None else b""
                        verdict = ("the SNDS body from byte 0" if body.startswith(stream) else
                                   "the SNDS body from byte 0 but its last frame"
                                   if csn_sound_fits(body, stream) else
                                   "no SNDS row that fits" if got is None else "not its SNDS")
                    else:
                        verdict = ("a prefix of its SNDS" if own and own.startswith(stream) else
                                   "its SNDS then more" if own and stream.startswith(own) else "not its SNDS")
                    sound[(side, "Sound items are", verdict)] += 1
                    detail.append((side, rel, e["name"], f"{sid:08x}", len(stream), verdict))
            # twins: RW models, JDelta models and visibility tables through the width rule
            _d, me = _entries_of(MOD_ROOT, rel, ("CSN ",))
            _d, re_ = _entries_of(GAME_ROOT, rel, ("CSN ",))
            rt = {e["name"]: b for e, b in re_}
            for e, b in me:
                if e["name"] not in rt:
                    continue
                c, r = csn_parse(b), csn_parse(rt[e["name"]])
                rd = {(t, a): x for t, a, _c, _f, x in r["data"]}
                for t, a, _c, _f, x in c["data"]:
                    y = rd.get((t, a))
                    if not x or y is None:
                        continue
                    n = csn_item_xbox(t, x)
                    words = sum(n[i:i + 4] != y[i:i + 4] for i in range(0, min(len(n), len(y)), 4)) if n else None
                    twin[(names[t], "= retail" if n == y else "len differs" if n and len(n) != len(y)
                          else "words differ")] += 1
                    if words:
                        twin[(names[t], "differing words")] += words
                if c["vis"] and len(c["vis"]) == len(r["vis"]):
                    v = swap32(c["vis"])
                    twin[("visibility", "= retail" if v == r["vis"] else "words differ")] += 1
                    twin[("visibility", "differing words")] += sum(
                        v[i:i + 4] != r["vis"][i:i + 4] for i in range(0, len(v), 4))
                    twin[("visibility raw", "= retail" if c["vis"] == r["vis"] else "differs")] += 1
                twin[("breaks", "= retail" if swap32(c["brk"]) == r["brk"] else "differs")] += 1
        for side, rel, b in tables:
            e = ">" if side == "mod" else "<"
            n, p, ok, foreign = struct.unpack_from(e + "I", b, 0)[0], 4, True, 0
            _d, own = _entries_of(MOD_ROOT if side == "mod" else GAME_ROOT, rel, ("CSN ",))
            here = {f["id"] for f, _y in own}
            for _ in range(n):
                sid, hs = struct.unpack_from(e + "I", b, p + 4)[0], struct.unpack_from(e + "I", b, p + 28)[0]
                ok &= all_heads[side].get(sid) == b[p:p + hs]
                foreign += sid not in here
                p += hs
            ctoc[(side, "count + listed header areas", ok and p == len(b))] += 1
            ctoc[(side, "listing a cutscene of another archive", foreign > 0)] += 1

        for title, cnt in (("layout", layout), ("data types", kinds), ("sound", sound),
                           ("twins (mod converted vs retail)", twin), ("CTOC", ctoc)):
            print(f"csn: {title}")
            for k, v in sorted(cnt.items(), key=str):
                print(f"   {' | '.join(map(str, k)):<72} {v:>12,}")
        if args.tsv:
            with open(args.tsv, "w", encoding="utf-8", newline="") as fh:
                fh.write("side\trel\tcsn\tsound_id\tstream_bytes\tverdict\n")
                for row in detail:
                    fh.write("\t".join(map(str, row)) + "\n")
            print(f"csn: detail -> {args.tsv}")
        return 0

    emit = os.path.abspath(args.emit) if args.emit else os.path.join(WORKDIR, "tmp", "csn")
    if args.emit:
        index, refused, conv, where = [], [], {}, {}
        for rel in rels:
            d, es = _entries_of(MOD_ROOT, rel, ("CSN ",))
            for e, b in es:
                out, why = csn_to_xbox(b, lambda sid, d=d: cutscene_sound(d, sid))
                if out is None:
                    refused.append((rel, e["id"], "CSN ", why))
                    continue
                if conv.setdefault(e["id"], out) != out:
                    refused.append((rel, e["id"], "CSN ", "another archive converts this id otherwise; "))
                    continue
                index.append((rel, e["id"], out))
                where[e["id"]] = rel
        for rel in rels:
            _d, es = _entries_of(MOD_ROOT, rel, ("CTOC",))
            for e, b in es:
                out, why = ctoc_to_xbox(b, conv)
                if out is None:
                    refused.append((rel, e["id"], "CTOC", why))
                else:
                    index.append((rel, e["id"], out))
        os.makedirs(emit, exist_ok=True)
        with open(os.path.join(emit, "index.tsv"), "w", encoding="utf-8", newline="") as fh:
            fh.write("mod_rel\tasset_id\tpayload\n")
            for rel, aid, out in index:
                name = f"{rel}/{aid:08x}.bin"
                os.makedirs(os.path.dirname(os.path.join(emit, name)), exist_ok=True)
                with open(os.path.join(emit, name), "wb") as bf:
                    bf.write(out)
                fh.write(f"{rel}\t{aid}\t{name}\n")
        with open(os.path.join(emit, "refused.tsv"), "w", encoding="utf-8", newline="") as fh:
            fh.write("mod_rel\tasset_id\ttype\twhy\n")
            for row in refused:
                fh.write("\t".join(map(str, row)) + "\n")
        n_csn = sum(1 for _r, _a, o in index if o[:4] == b"CTSN")
        print(f"csn --emit: {n_csn} CSN and {len(index) - n_csn} CTOC converted, "
              f"{len(refused)} refused; {sum(len(o) for _r, _a, o in index) / 2**20:.1f} MiB -> {emit}")
        for row in refused:
            print(f"   refused {row[0]} {row[1]:08x} {row[2]}: {row[3]}")
    if not args.oracle:
        return 0

    rows = []
    with open(os.path.join(emit, "index.tsv"), encoding="utf-8") as fh:
        for line in fh:
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 3 and parts[0] != "mod_rel":
                rows.append((parts[0], int(parts[1]), parts[2]))
    res, dbs, bufs, problems = Counter(), [], {"out": [0, 0, 0], "ret": [0, 0, 0]}, []
    worst = {"src": [0.0, 0.0, 0.0], "ret": [0.0, 0.0, 0.0], "held": 0}
    def load(name):
        with open(os.path.join(emit, name), "rb") as fh:
            return fh.read()
    # By id for the cutscenes a CTOC lists; never for the CTOCs themselves - every one
    # is named cutscene_toc, so all 33 share one assetID (unique per archive, F15).
    loaded = [(rel, aid, load(name)) for rel, aid, name in rows]
    made = {aid: out for _rel, aid, out in loaded if out[:4] == b"CTSN"}
    for rel, aid, out in loaded:
        d, es = _entries_of(MOD_ROOT, rel, ("CSN ", "CTOC"))
        src = next((b for e, b in es if e["id"] == aid), None)
        if src is None:
            problems.append(f"{rel} {aid:08x}: no source entry")
            continue
        if out[:4] != b"CTSN":            # a CTOC: count, then the converted headers
            n = struct.unpack_from("<I", out, 0)[0]
            ok, p = n == struct.unpack_from(">I", src, 0)[0], 4
            for _ in range(n):
                sid, hs = struct.unpack_from("<I", out, p + 4)[0], struct.unpack_from("<I", out, p + 28)[0]
                ok &= sid in made and heads(made[sid]) == out[p:p + hs]
                p += hs
            res[("CTOC = count + converted header areas", ok and p == len(out))] += 1
            continue
        c, s = csn_parse(out), csn_parse(src)
        res[("CSN Xbox magic, re-laid out = own bytes", c["e"] == "<" and csn_build(c, "<") == out)] += 1
        res[("CSN data entries = the source's", [(t, a) for t, a, _c, _f, _x in c["data"]]
             == [(t, a) for t, a, _c, _f, _x in s["data"]])] += 1
        sid, stream, aligned = csn_sound_stream(c)
        # F72: on retail's grid when it streams sound (the silent keep the source's), and
        # every track the source's as the engine evaluates it.
        heads_ = [struct.unpack_from("<2f", raw) for raw, _its in c["chunks"]]
        end = heads_[-1][1]
        if sid is not None:
            f32 = lambda v: struct.unpack("<f", struct.pack("<f", v))[0]
            grid = all(t0 == f32(i * CSN_CHUNK) and (t1 == f32((i + 1) * CSN_CHUNK) or i == len(heads_) - 1)
                       for i, (t0, t1) in enumerate(heads_))
            sizes = [len(x) for _r, its in c["chunks"] for t, _a, _g, x in its if t == CSN_SOUND]
            want = [147456] + [73728] * (len(sizes) - 1)
            res[("CSN on retail's grid, sound 147,456 then 73,728 a chunk",
                 grid and sizes[:-1] == want[:-1] and 0 < sizes[-1] <= want[-1])] += 1
        else:
            res[("CSN silent: the source's grid kept", heads_ == [struct.unpack_from(">2f", raw)
                                                             for raw, _its in s["chunks"]])] += 1
        dq, dp, dw, dc, n, held = csn_sample_diff(c, csn_parts_xbox(s)[0], end, 1 / 61)
        res[("CSN tracks = the source's, sampled (Anim quantization, JDelta and camera exact)",
             dq <= 3e-4 and dp <= 1.5 and dw <= 1e-6 and dc == 0)] += 1
        worst["src"] = [max(v, w) for v, w in zip(worst["src"], (dq, dp, dw))]
        worst["held"] += held
        res[("CSN Sound items 32-aligned", aligned)] += 1
        bufs["out"] = [max(v, w) for v, w in zip(bufs["out"], c["h"][4:7])]
        if sid is not None:
            got = cutscene_sound(d, sid)
            res[("CSN sound stream a prefix of the SNDS's PCM", bool(got) and got[1].startswith(stream))] += 1
            od, oe = _entries_of(OUTDIR, rel, ("SNDS",))
            ob = next((b for e, b in oe if e["id"] == sid), None)
            if ob is not None:
                res[("CSN sound stream a prefix of out/'s SNDS", ob.startswith(stream))] += 1
        sname = next(e["name"] for e, _b in es if e["id"] == aid)
        _rd, re_ = _entries_of(GAME_ROOT, rel, ("CSN ",))
        r = next((csn_parse(b) for e, b in re_ if e["name"] == sname), None)
        if r is None:
            res[("CSN with no retail twin",)] += 1
            continue
        bufs["ret"] = [max(v, w) for v, w in zip(bufs["ret"], r["h"][4:7])]
        if sid is not None:
            items = lambda k: [sorted(Counter((t, a) for t, a, _g, _x in its).items()) for _r, its in k["chunks"]]
            cams = lambda k: [[x for t, _a, _g, x in its if t == CSN_CAMERA] for _r, its in k["chunks"]]
            same = ([raw[:8] for raw, _i in c["chunks"]] == [raw[:8] for raw, _i in r["chunks"]]
                    and items(c) == items(r) and cams(c) == cams(r))
            # the mod's content decides the rest - pg12's game_win runs 16 chunks longer
            res[("twin grid, items, camera frames", "= retail" if same else "differs")] += 1
            dq, dp, dw, _dc, _n, _h = csn_sample_diff(c, r, end, 1 / 61)
            worst["ret"] = [max(v, w) for v, w in zip(worst["ret"], (dq, dp, dw))]
        rd = {(t, a): x for t, a, _c, _f, x in r["data"]}
        for t, a, _c, _f, x in c["data"]:
            if x and (t, a) in rd:
                res[(f"twin {names[t]}", "= retail" if rd[(t, a)] == x else "differs")] += 1
        if c["vis"] and len(c["vis"]) == len(r["vis"]):
            res[("twin visibility", "= retail" if c["vis"] == r["vis"] else "differs")] += 1
        _rid, rstream, _ra = csn_sound_stream(r)
        if stream and rstream:
            n = min(len(stream), len(rstream)) // 2
            dbs.append(snr_db(struct.unpack(f"<{n}h", stream[:2 * n]), struct.unpack(f"<{n}h", rstream[:2 * n])))
    print("csn --oracle:")
    for k, v in sorted(res.items(), key=str):
        print(f"   {' | '.join(map(str, k)):<72} {v:>6}")
    if dbs:
        dbs.sort()
        print(f"   sound stream vs retail's: {len(dbs)} twins, median {dbs[len(dbs) // 2]:.1f} dB, "
              f"min {dbs[0]:.1f}, {sum(x >= 20 for x in dbs)} >= 20 dB")
    print(f"   tracks sampled, worst (quat, translation in steps, JDelta weight): vs source "
          f"{[round(v, 6) for v in worst['src']]}, vs retail twins {[round(v, 6) for v in worst['ret']]}; "
          f"{worst['held']} JDelta samples the source holds (its exporter window) not compared")
    print(f"   buffers (maxModel, maxBufEven, maxBufOdd): largest emitted {bufs['out']}, "
          f"largest of their retail twins {bufs['ret']}")
    for p in problems:
        print(f"   ! {p}")
    failed = problems or any(k[-1] is False for k in res)
    return 1 if failed else 0


# --------------------------------------------------- RWTX transcode (Phase 3.1)
# GameCube -> Xbox. Measured, not assumed: FORMAT.md F20-F22 carry the commands.
#
# The GameCube raster body, exact on three families in the mod tree:
#
#     preamble 104 B | palette | BE u32 totalMipMapDataSize | levels
#     preamble: platformType(4) addr/filter(4) gcnUnknown(16) name(32)
#               alphaName(32) rasterFormat(4) w/h(4) depth/mips/type/comp(4) u32(4)
#     level i: rounded up to 32 B, or to 64 B when 32bpp
#
#     Particle_cloud  104 + 512 + 4 + 4096   = 4716    b1/b101.HOP  exact
#     chr_fish_C      104 +   0 + 4 + 2816   = 2924    b1/b101.HOP  exact
#     reel2           104 +   0 + 4 + 349632 = 349740  b1/b102.HOP  exact
#
# The depth-4 family (10,134 occurrences) carries no palette region and no
# PAL4/PAL8 bit, so it cannot be paletted CI4: it is CMPR, and PLAN.md's
# parenthetical was right while classify's `gc-paletted` label was not.
#
# The Xbox side is the vendor's own layout (TextureNativeStruct_0001,
# platformType 5), which retail measures at rasterFormat +72, width +80,
# bitDepth +84, totalMipMapDataSize +88, palette +92.

GC_PREAMBLE = 104
XBOX_PREAMBLE = 92
GC_PAL_ENTRIES = 256
GC_TILE = {4: (8, 8, 32), 8: (8, 4, 32), 16: (4, 4, 32), 32: (4, 4, 64)}
XBOX_DXT1 = 12        # dxtCompression of retail's 55 DXT1 textures (FORMAT.md F22)


def _dxt1_colours(c0, c1):
    """The four colours of a DXT1/CMPR block from its two RGB565 endpoints.
    CMPR and DXT1 share this rule, 3-colour + transparent mode included."""
    a, b = _c565(c0), _c565(c1)
    if c0 > c1:
        return [a, b,
                tuple((2 * x + y) // 3 for x, y in zip(a[:3], b[:3])) + (255,),
                tuple((x + 2 * y) // 3 for x, y in zip(a[:3], b[:3])) + (255,)]
    return [a, b, tuple((x + y) // 2 for x, y in zip(a[:3], b[:3])) + (255,), (0, 0, 0, 0)]


def level_sizes(w, h, mips, depth):
    """Byte size of each GameCube mip level, on the tile grid (F21).

    A level is a whole number of tiles, and the tile is 32 B for 4/8/16bpp and
    64 B for 32bpp. The pixel footprint of a 32-byte tile is what varies:
    8x8 at 4bpp, 8x4 at 8bpp, 4x4 at 16bpp. Measured exact on every family in
    the mod tree, including the non-square ones a per-level "round up to 32"
    rule gets wrong (32x8 at 4bpp: 4+2+1+1+1+1 tiles = 320 B, not 288).
    """
    tw, th, tile = GC_TILE[depth]
    out = []
    for i in range(mips):
        out.append(-(-max(1, w >> i) // tw) * -(-max(1, h >> i) // th) * tile)
    return out


def gc_rwtx_body(buf):
    """(fields, palette, level table, level bytes) of a GameCube RWTX, or None.

    Refuses on any family whose level table does not sum to the recorded
    totalMipMapDataSize - the padding rule is asserted against the file rather
    than trusted, so an unknown family fails loudly instead of decoding wrong.
    """
    if len(buf) < GC_PREAMBLE or struct.unpack_from("<I", buf, 0)[0] != RW_TEXTURE_DICT:
        return None
    st = rw_child(buf, RW_STRUCT, RW_TEXTURE_NATIVE)
    if st is None or st + GC_PREAMBLE > len(buf):
        return None
    if struct.unpack_from("<I", buf, st)[0] != RW_PLAT_GC:
        return None

    raster = struct.unpack_from(">I", buf, st + 88)[0]
    w, h = struct.unpack_from(">HH", buf, st + 92)
    depth, mips, rt, comp = buf[st + 96], buf[st + 97], buf[st + 98], buf[st + 99]
    if not w or not h or not mips or depth not in (4, 8, 16, 32):
        return None

    off = st + GC_PREAMBLE
    npal = GC_PAL_ENTRIES if (raster & (RW_PAL4 | RW_PAL8)) else 0
    if off + 2 * npal + 4 > len(buf):
        return None
    palette = [struct.unpack_from(">H", buf, off + 2 * i)[0] for i in range(npal)]
    off += 2 * npal

    total = struct.unpack_from(">I", buf, off)[0]
    off += 4
    sizes = level_sizes(w, h, mips, depth)
    if sum(sizes) != total or off + total > len(buf):
        return None

    return {"w": w, "h": h, "depth": depth, "mips": mips, "type": rt,
            "compression": comp, "raster": raster, "palette": palette,
            "sizes": sizes, "data": buf[off:off + total],
            "name": buf[st + 24:st + 56].split(b"\0")[0],
            "alpha": buf[st + 56:st + 88].split(b"\0")[0]}


def _scale(v, bits):
    return v * 255 // ((1 << bits) - 1)


def _c565(v):
    return (_scale((v >> 11) & 0x1F, 5), _scale((v >> 5) & 0x3F, 6),
            _scale(v & 0x1F, 5), 255)


def _rgb5a3(v):
    """GX RGB5A3: top bit set = opaque RGB555, clear = 3-bit alpha + RGB444.

    What RenderWare's GameCube driver stores for its C4444 model (0x0300), in
    textures and in palettes alike - measured (FORMAT.md F34): reading 0x0300 as
    ARGB4444 misses the retail twin by 33.5 on 16bpp and 6.2 on PAL8, reading it
    as RGB5A3 by 3.3 and 2.1. C1555 (0x0100) is the same GX format - RGB5A3's
    top-bit-set half *is* RGB555 - and the oracle agrees on its few pairs.
    """
    if v & 0x8000:
        return (_scale((v >> 10) & 0x1F, 5), _scale((v >> 5) & 0x1F, 5),
                _scale(v & 0x1F, 5), 255)
    return (((v >> 8) & 0xF) * 17, ((v >> 4) & 0xF) * 17, (v & 0xF) * 17,
            ((v >> 12) & 0x7) * 255 // 7)


def gc_colour(entry, raster):
    """A 16-bit GameCube texel or palette entry as RGBA, per the colour model."""
    model = raster & RW_COLOR_MODEL
    if model == 0x0200:                                   # C565
        return _c565(entry)
    if model in (0x0100, 0x0300):                         # C1555 / C4444 = GX RGB5A3
        return _rgb5a3(entry)
    return None


def gc_cmpr_blocks(data, w, h):
    """A CMPR level's 8-byte blocks, in linear DXT1 block order.

    GX CMPR stores 8x8 tiles, each holding four DXT1-shaped sub-blocks in the
    order top-left, top-right, bottom-left, bottom-right (FORMAT.md F23). This
    walks the linear 4x4 block grid and fetches each block out of its tile, so a
    caller never has to know the tiling. Reading the blocks linearly instead - the
    rule this used to follow - misses the retail twin by 26-55 mean error; this
    reading hits it at 4.1, and at 0.0 where retail shipped the texture as DXT1.
    """
    bw, bh = max(1, -(-w // 4)), max(1, -(-h // 4))
    tiles_w = max(1, -(-w // 8))
    out = []
    for byb in range(bh):
        for bxb in range(bw):
            src = (((byb // 2) * tiles_w + bxb // 2) * 4 + (byb % 2) * 2 + (bxb % 2)) * 8
            out.append(data[src:src + 8])
    return out


def cmpr_block_rgba(blk):
    """One CMPR block as 16 RGBA texels, row-major: BE endpoints, and each row
    byte holding its four 2-bit indices MSB-first."""
    c0, c1 = struct.unpack_from(">HH", blk, 0)
    cols = _dxt1_colours(c0, c1)
    return [cols[(blk[4 + j] >> (6 - 2 * i)) & 3] for j in range(4) for i in range(4)]


def cmpr_to_dxt1(blk):
    """A CMPR block as a DXT1 block: the same colours and indices, re-stated in
    DXT1's byte order - LE endpoints, LSB-first indices. Lossless by construction;
    retail's db/db05.HOP::tiki_wooden.RW3 is this transform to the byte."""
    c0, c1 = struct.unpack_from(">HH", blk, 0)
    rows = bytes(((b & 3) << 6) | (((b >> 2) & 3) << 4) | (((b >> 4) & 3) << 2) | (b >> 6)
                 for b in blk[4:8])
    return struct.pack("<HH", c0, c1) + rows


def gc_level_bytes(body, level):
    """One mip level's bytes, de-tiled into linear order where the format allows.

    The GameCube stores rasters **tiled** (F21): 8x4 texels per 32-byte tile at
    8bpp and 4x4 at 16bpp, and those two are de-tiled here into row-major order.
    The other two are returned as stored, because their tiles are not a plain
    permutation of texels: CMPR's hold four compressed sub-blocks (read them with
    gc_cmpr_blocks) and 32bpp's hold an AR half and a GB half (gc_level_rgba).
    Either way the level's *allocation* is F21's whole-tile size, with any
    surplus as trailing padding no decoder reads.
    """
    depth = body["depth"]
    w = max(1, body["w"] >> level)
    h = max(1, body["h"] >> level)
    off = sum(body["sizes"][:level])
    data = body["data"][off:off + body["sizes"][level]]
    if depth in (4, 32):
        return data
    bpp = depth // 8
    tw, th, _tile = GC_TILE[depth]
    tiles_w = -(-w // tw)
    out = bytearray(w * h * bpp)
    for y in range(h):
        for x in range(w):
            src = ((y // th) * tiles_w + (x // tw)) * tw * th + (y % th) * tw + (x % tw)
            if (src + 1) * bpp > len(data):
                return None
            out[(y * w + x) * bpp:(y * w + x + 1) * bpp] = data[src * bpp:(src + 1) * bpp]
    return bytes(out)


def gc_level_rgba(body, level):
    """One mip level as row-major RGBA, whatever the raster model. None if unsupported."""
    w = max(1, body["w"] >> level)
    h = max(1, body["h"] >> level)
    data = gc_level_bytes(body, level)
    if data is None:
        return None
    depth, raster = body["depth"], body["raster"]

    if depth == 4 and not raster & (RW_PAL4 | RW_PAL8):
        out = [(0, 0, 0, 0)] * (w * h)
        bw = max(1, -(-w // 4))
        for k, blk in enumerate(gc_cmpr_blocks(data, w, h)):
            if len(blk) < 8:
                return None
            bx, by = (k % bw) * 4, (k // bw) * 4
            for n, px in enumerate(cmpr_block_rgba(blk)):
                x, y = bx + n % 4, by + n // 4
                if x < w and y < h:
                    out[y * w + x] = px
        return out
    if depth == 8 and raster & RW_PAL8:
        pal = [gc_colour(p, raster) for p in body["palette"]]
        if any(p is None for p in pal):
            return None
        return [pal[i] for i in data[:w * h]]
    if depth == 32:
        # GX RGBA8 (F34): each 4x4 tile is 32 bytes of A,R pairs then 32 of G,B.
        # Read as packed pixels it misses the retail twin by 57-66; this way by 10-12.
        out = [(0, 0, 0, 0)] * (w * h)
        tiles_w = -(-w // 4)
        for y in range(h):
            for x in range(w):
                t = ((y // 4) * tiles_w + x // 4) * 64
                k = 2 * ((y % 4) * 4 + x % 4)
                if t + 32 + k + 1 >= len(data):
                    return None
                out[y * w + x] = (data[t + k + 1], data[t + 32 + k],
                                  data[t + 32 + k + 1], data[t + k])
        return out
    if depth == 16:
        if gc_colour(0, raster) is None:
            return None
        return [gc_colour(struct.unpack_from(">H", data, 2 * i)[0], raster)
                for i in range(w * h)]
    return None


def swizzle(texels, w, h, size):
    """Row-major texels (`size` bytes each) in NV2A swizzle order (F33)."""
    out = bytearray(len(texels))
    for y in range(h):
        for x in range(w):
            s, d = (y * w + x) * size, morton(x, y, w, h) * size
            out[d:d + size] = texels[s:s + size]
    return bytes(out)


def build_xbox_rwtx(body):
    """A complete platformType-5 RWTX payload in retail's own vocabulary.

    Returns (payload, note) or None. Every choice below is one retail makes -
    FORMAT.md F22/F33 census all 6,312 retail textures - because a format retail
    never ships is a format nothing has shown BFBB's Xbox build can load:

      CMPR   -> DXT1 (dxtCompression 12), every mip level. The blocks are re-stated,
                not re-encoded, so it is lossless and stays 4bpp; retail's own
                tiki_wooden.RW3 is this transform to the byte. A texture whose
                in-bounds texels use the transparent index is emitted as DXT1 too,
                under C1555 - RW's convention, but one retail never exercises (its
                55 DXT1 are all C888), so those are noted `cmpr->dxt1a` for the
                first emulator run.
      PAL8   -> PAL8, level 0: indices copied and swizzled, palette widened to
                32-bit B,G,R,A. C8888 palette when any entry has alpha, else C888.
      16/32  -> 32bpp B,G,R,A, swizzled, level 0. Retail ships no 16bpp raster.

    Level 0 only for the non-DXT formats because retail carries mips on none of
    its 6,257 non-DXT textures. rasterType is 4 and filter/address 0x1101 on all
    6,312 retail textures, the GameCube's 0x1102 included, so both are constants.
    """
    depth, raster = body["depth"], body["raster"]
    w, h = body["w"], body["h"]
    palette, mip_data = [], bytearray()
    mips, comp = 1, 0

    if depth == 4 and not raster & (RW_PAL4 | RW_PAL8):
        mips, comp = body["mips"], XBOX_DXT1
        alpha = False
        for i in range(mips):
            lw, lh = max(1, w >> i), max(1, h >> i)
            data = gc_level_bytes(body, i)
            blocks = gc_cmpr_blocks(data, lw, lh)
            if any(len(b) < 8 for b in blocks):
                return None
            bw = max(1, -(-lw // 4))
            for k, blk in enumerate(blocks):
                mip_data += cmpr_to_dxt1(blk)
                if alpha or i:
                    continue
                bx, by = (k % bw) * 4, (k // bw) * 4
                alpha = any(px[3] != 255 for n, px in enumerate(cmpr_block_rgba(blk))
                            if bx + n % 4 < lw and by + n // 4 < lh)
        model, bits, note = (0x0100, 16, "cmpr->dxt1a") if alpha else (0x0600, 32, "cmpr->dxt1")
        model |= RW_MIPMAP if mips > 1 else 0
    elif depth == 8 and raster & RW_PAL8:
        pal = [gc_colour(p, raster) for p in body["palette"]]
        lv = gc_level_bytes(body, 0)
        if lv is None or any(p is None for p in pal) or len(lv) < w * h:
            return None
        palette = pal + [(0, 0, 0, 0)] * (GC_PAL_ENTRIES - len(pal))
        alpha = any(p[3] != 255 for p in pal)
        model, bits, note = (0x2500 if alpha else 0x2600), 8, "pal8->pal8"
        mip_data += swizzle(lv[:w * h], w, h, 1)
    elif depth in (16, 32):
        rgba = gc_level_rgba(body, 0)
        if rgba is None:
            return None
        alpha = any(p[3] != 255 for p in rgba)
        model, bits, note = (0x0500 if alpha else 0x0600), 32, f"c{depth}->c8888"
        mip_data += swizzle(b"".join(bytes((b, g, r, a)) for r, g, b, a in rgba), w, h, 4)
    else:
        return None

    head = bytearray()
    head += struct.pack("<I", 5)                       # platformType 5 = BFBB Xbox
    head += bytes((0x01, 0x11, 0, 0))                  # filterMode, addressing: 6,312/6,312 retail
    for nm in (body["name"][:31], body["alpha"][:31]):
        head += nm + b"\0" * (32 - len(nm))
    head += struct.pack("<I", model)
    head += struct.pack("<I", 1 if (model & RW_COLOR_MODEL) in (0x0100, 0x0500) else 0)
    head += struct.pack("<hh", w, h)
    head += bytes((bits, mips, 4, comp))               # rasterType 4 on all of retail
    head += struct.pack("<I", len(mip_data))           # totalMipMapDataSize
    for r, g, b, a in palette:
        head += bytes((b, g, r, a))

    inner = head + bytes(mip_data)
    xver = RW_VERSION_XBOX
    payload = bytearray()
    payload += struct.pack("<III", RW_TEXTURE_DICT, 12 + 4 + 12 + 12 + len(inner) + 12 + 12, xver)
    payload += struct.pack("<III", RW_STRUCT, 4, xver)
    payload += struct.pack("<HH", 1, 0)                # textureCount, unknown
    payload += struct.pack("<III", RW_TEXTURE_NATIVE, 12 + len(inner) + 12, xver)
    payload += struct.pack("<III", RW_STRUCT, len(inner), xver)
    payload += inner
    payload += struct.pack("<III", RW_EXTENSION, 0, xver)
    payload += struct.pack("<III", RW_EXTENSION, 0, xver)
    return bytes(payload), note


def morton(x, y, w, h):
    """NV2A swizzle index of (x, y) in a w x h level: x and y bits interleaved,
    x first, until the shorter side runs out of bits (then the longer one's
    remaining bits follow in order). Measured against retail (FORMAT.md F33):
    reading retail's PAL8 and 32bpp rasters linearly misses its GameCube twin by
    32-84 mean error, reading them through this by 1-10."""
    idx = bit = xb = yb = 0
    while w > 1 or h > 1:
        if w > 1:
            idx |= ((x >> xb) & 1) << bit
            bit += 1
            xb += 1
            w >>= 1
        if h > 1:
            idx |= ((y >> yb) & 1) << bit
            bit += 1
            yb += 1
            h >>= 1
    return idx


def xbox_rwtx_body(buf):
    """(fields, palette, per-level bytes) of a platformType-5 RWTX, or None.

    The reader the encoder is checked against, written from retail's bytes and
    not from the encoder, so the two cannot share a mistake. Refuses when the
    level table does not sum to totalMipMapDataSize - the same rule
    gc_rwtx_body applies to the other side.
    """
    if not buf or len(buf) < 12 or struct.unpack_from("<I", buf, 0)[0] != RW_TEXTURE_DICT:
        return None
    st = rw_child(buf, RW_STRUCT, RW_TEXTURE_NATIVE)
    if st is None or st + XBOX_PREAMBLE > len(buf):
        return None
    if struct.unpack_from("<I", buf, st)[0] not in RW_PLAT_XBOX:
        return None
    raster = struct.unpack_from("<I", buf, st + 72)[0]
    w, h = struct.unpack_from("<HH", buf, st + 80)
    depth, mips, rt, comp = buf[st + 84], buf[st + 85], buf[st + 86], buf[st + 87]
    total = struct.unpack_from("<I", buf, st + 88)[0]
    if not w or not h or not mips:
        return None
    off = st + XBOX_PREAMBLE
    npal = 256 if raster & RW_PAL8 else (16 if raster & RW_PAL4 else 0)
    palette = [(buf[off + 4 * i + 2], buf[off + 4 * i + 1], buf[off + 4 * i],
                buf[off + 4 * i + 3]) for i in range(npal)]      # stored B, G, R, A
    off += 4 * npal
    sizes = []
    for i in range(mips):
        lw, lh = max(1, w >> i), max(1, h >> i)
        if comp == XBOX_DXT1:
            sizes.append(max(1, -(-lw // 4)) * max(1, -(-lh // 4)) * 8)
        elif comp:
            return None
        else:
            sizes.append(lw * lh * depth // 8)
    if sum(sizes) != total or off + total > len(buf):
        return None
    levels, pos = [], off
    for s in sizes:
        levels.append(buf[pos:pos + s])
        pos += s
    return {"w": w, "h": h, "depth": depth, "mips": mips, "type": rt,
            "compression": comp, "raster": raster, "palette": palette,
            "levels": levels, "fa": buf[st + 4:st + 8],
            "alpha": struct.unpack_from("<I", buf, st + 76)[0]}


def dxt1_rgba(data, w, h):
    """Standard (PC/Xbox) DXT1: linear 4x4 blocks, LE endpoints, LSB-first indices."""
    out = [(0, 0, 0, 0)] * (w * h)
    bw = max(1, -(-w // 4))
    for by in range(0, h, 4):
        for bx in range(0, w, 4):
            o = ((by // 4) * bw + bx // 4) * 8
            c0, c1, bits = struct.unpack_from("<HHI", data, o)
            cols = _dxt1_colours(c0, c1)
            for j in range(4):
                for i in range(4):
                    if bx + i < w and by + j < h:
                        out[(by + j) * w + bx + i] = cols[(bits >> (2 * (j * 4 + i))) & 3]
    return out


def xbox_level_rgba(body, level):
    """One level of a platformType-5 texture as RGBA, or None if unsupported."""
    w, h = max(1, body["w"] >> level), max(1, body["h"] >> level)
    data = body["levels"][level]
    if body["compression"] == XBOX_DXT1:
        return dxt1_rgba(data, w, h)
    if body["raster"] & RW_PAL8 and body["depth"] == 8:
        pal = body["palette"]
        return [pal[data[morton(x, y, w, h)]] for y in range(h) for x in range(w)]
    if body["depth"] == 32:
        out = []
        for y in range(h):
            for x in range(w):
                i = morton(x, y, w, h) * 4
                out.append((data[i + 2], data[i + 1], data[i], data[i + 3]))
        return out
    return None


def rgba_error(a, b):
    """Mean absolute RGB difference, 0-255, over the texels visible in `a`.

    A texel `a` makes fully transparent has no colour to judge: DXT1 stores
    black there, retail's 32bpp twin keeps whatever the artist left, and nobody
    ever sees either. Counting them scored bb/gl's cut-out textures at 65-90
    while their visible texels match retail (measured, gl/gl03.HOP
    tent_c_flaps.RW3). None when nothing is visible or the shapes differ.
    """
    if a is None or b is None or len(a) != len(b):
        return None
    vis = [(p, q) for p, q in zip(a, b) if p[3]]
    if not vis:
        return None
    return sum(abs(p[0] - q[0]) + abs(p[1] - q[1]) + abs(p[2] - q[2])
               for p, q in vis) / (3 * len(vis))


def rwtx_transcodes(data):
    """[(entry, raw, body, got)] for every RWTX asset of one archive, in file order.

    One row per asset - per assetID, unique within an archive (F15) - never per
    `RWTX:name`. The name is not an identity: hb/hb10.HOP holds two different
    textures under one name, and a name-keyed transcode gave both the first one's
    texels. `entry` is parse_ahdr's; `raw` is None when the extent runs past EOF,
    `body` None when the source is not a GameCube TXD, `got` None when it is one
    no target covers.
    """
    rows = []
    for e in parse_ahdr(data):
        if e["type"] != "RWTX":
            continue
        raw = payload(data, e["off"], e["size"])
        body = gc_rwtx_body(raw) if raw else None
        rows.append((e, raw, body, build_xbox_rwtx(body) if body else None))
    return rows


def rwtx_verb(recs, args):
    """Phase 3.1 verb. Read-only unless --emit DIR; mirrors compare/classify.

    Python does the byte-level work and hands the driver a replacement payload
    per asset; the driver re-lays-out offsets, padding and the AHDR. Python
    cannot write a HIP/HOP - it has no writer for the layout, ADBG.alignment
    included - and a re-encode changes payload size, so the payload cannot be
    patched in place either.

    index.tsv is `mod_rel, asset_id, payload`: the driver substitutes by assetID,
    and takes exactly three columns (it skips any other row shape).
    """
    if not os.path.isdir(MOD_ROOT):
        print(f"rwtx: input tree missing: {MOD_ROOT}", file=sys.stderr)
        return 2

    emit = os.path.abspath(args.emit) if args.emit else None
    index, flagged = [], []
    made = {}          # (rel, asset_id) -> (pair, note, payload), kept only for --oracle
    roundtrip_bad = Counter()
    n_occ = n_ok = n_empty = 0
    src_bytes = out_bytes = 0
    targets, refused = Counter(), Counter()
    # F75: platform art the mod left as the GameCube original leaves as the Xbox original.
    platform, pcensus, between = platform_textures()
    print("rwtx: F75 " + ", ".join(f"{k} {v}" for k, v in pcensus.most_common()))
    for rel, name, err in between:
        print(f"  ? {rel}: {name}: error {err:.1f}, between the same art and other art - kept")

    for r in sorted(recs.values(), key=lambda x: (x["rel"],)):
        if r["tree"] != "mod" or not is_valid(r):
            continue
        rel = r["rel"]
        with open(os.path.join(MOD_ROOT, rel), "rb") as fh:
            data = fh.read()
        err = check_scan(data, rel, parse_entries(data))
        if err:
            print(f"rwtx: {err}", file=sys.stderr)
            return 2

        for e, raw, body, got in rwtx_transcodes(data):
            pair = f"RWTX:{e['name']}"
            if raw is None:
                print(f"rwtx: {rel}: {pair} payload {e['off']}+{e['size']} runs past "
                      f"the end of the file", file=sys.stderr)
                return 2
            n_occ += 1
            if not raw:
                n_empty += 1
                continue
            if body is None:
                info = rw_texture_info(raw)
                refused["already-xbox" if info and info["platform"] in RW_PLAT_XBOX
                        else "unreadable"] += 1
                continue
            if got is None:
                refused[f"unencodable d{body['depth']}"] += 1
                continue

            new, note = got
            if (rel, e["id"]) in platform:
                new, note = platform[(rel, e["id"])], "xbox-original"
            n_ok += 1
            src_bytes += len(raw)
            out_bytes += len(new)
            targets[note] += 1
            if note == "cmpr->dxt1a":
                flagged.append((rel, str(e["id"]), pair))
            if args.oracle:
                made[(rel, e["id"])] = (pair, note, new)
                # The half of the oracle retail cannot confound: the output, decoded,
                # must be the source, decoded - texel for texel, on every level it
                # carries. Retail's twin can be another version; the source cannot.
                # (Not the Xbox originals: other art by construction, F75.)
                back = xbox_rwtx_body(new)
                if note != "xbox-original" and (
                        back is None or any(gc_level_rgba(body, i) != xbox_level_rgba(back, i)
                                            for i in range(back["mips"]))):
                    roundtrip_bad[note] += 1
            if emit:
                sub = os.path.join(emit, rel.replace("/", os.sep))
                os.makedirs(sub, exist_ok=True)
                fn = f"{e['id']}.bin"
                with open(os.path.join(sub, fn), "wb") as fh:
                    fh.write(new)
                index.append((rel, str(e["id"]), sub[len(emit) + 1:] + os.sep + fn))

    print(f"rwtx: {n_occ} occurrences, {n_ok} transcoded, {sum(refused.values())} refused")
    if n_empty:
        print(f"  {n_empty} zero-length payloads (the 'empty' class, left as-is)")
    print()
    print(f"  {'target':14s} {'occ':>6}")
    for k, v in targets.most_common():
        print(f"  {k:14s} {v:>6}")
    for k, v in refused.most_common():
        print(f"  ! {k:14s} {v:>6}")
    print()
    print(f"  payload bytes {src_bytes / 1048576:.1f} MiB -> {out_bytes / 1048576:.1f} MiB "
          f"({(out_bytes - src_bytes) / 1048576:+.1f} MiB)")
    print("  NOTE: retail's vocabulary only (F22/F33) - CMPR as DXT1 at its own 4bpp,")
    print("        PAL8 and 32bpp at level 0, as all 6,257 non-DXT retail textures are.")
    if flagged:
        print(f"  {len(flagged)} cmpr->dxt1a: DXT1 with transparency, which retail never "
              f"ships - the first thing to look at on the emulator")

    if args.oracle:
        print()
        n_rt = n_ok - targets["xbox-original"]
        print(f"round trip (output decoded == source decoded, every level): "
              f"{n_rt - sum(roundtrip_bad.values())} of {n_rt} exact"
              + "".join(f"; {k} {v} not" for k, v in roundtrip_bad.most_common())
              + f" ({targets['xbox-original']} Xbox originals, F75, not the source by design)")
        rwtx_oracle(recs, made)

    # F75: the talk glyph's model rides with its texture - one platform pair, one index (the
    # driver's per-flag type gate lets --rwtx carry MODL for exactly this, FlagTypes).
    models = platform_models()
    print(f"rwtx: F75 {len(models)} MODL as the Xbox original (the talk glyph)")
    if emit:
        for (rel, aid), new in sorted(models.items()):
            sub = os.path.join(emit, rel.replace("/", os.sep))
            os.makedirs(sub, exist_ok=True)
            with open(os.path.join(sub, f"{aid}.modl.bin"), "wb") as fh:
                fh.write(new)
            index.append((rel, str(aid), sub[len(emit) + 1:] + os.sep + f"{aid}.modl.bin"))
        with open(os.path.join(emit, "index.tsv"), "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tasset_id\tpayload\n")
            for row in index:
                fh.write("\t".join(row) + "\n")
        # Not a column of index.tsv: the driver requires exactly three.
        with open(os.path.join(emit, "dxt1a.tsv"), "w", encoding="utf-8") as fh:
            fh.write("mod_rel\tasset_id\tpair\n")
            for row in flagged:
                fh.write("\t".join(row) + "\n")
        print(f"\nemit: {emit} ({len(index)} payloads + index.tsv, dxt1a.tsv)")
    # The round trip is the oracle's verdict: a texture that does not decode back to its
    # source fails the run, or "done when --oracle passes" means reading the printout.
    return 1 if sum(roundtrip_bad.values()) else 0


def rwtx_oracle(recs, made):
    """Every transcoded texture against its retail twin, decoded - the pixel check.

    The twin is twin_rel's: the same `RWTX:name` in the same rel when retail has
    it, else the first rel that does. Output and twin are both decoded by
    xbox_level_rgba, which is written from retail's bytes and shares no layout
    code with the encoder. A twin of another size is counted, not compared: the
    mod resized it, and no transcode can be judged against that.

    Read the median, not the max: F7's "differs" applies here too, and a texture
    the mod recoloured scores high for a reason no encoder can fix.
    """
    base_of = base_index(recs, lambda a: a.startswith("RWTX:"))
    need = defaultdict(set)
    plan = {}
    for (rel, aid), (pair, _note, _new) in made.items():
        rr = twin_rel(rel, base_of.get(pair))
        if rr is not None:
            plan[(rel, aid)] = rr
            need[rr].add(pair)

    retail = {}
    for rr in sorted(need):
        with open(os.path.join(GAME_ROOT, rr), "rb") as fh:
            data = fh.read()
        for t, n, off, size in parse_entries(data):
            key = f"{t}:{n}"
            if key in need[rr] and (rr, key) not in retail:
                retail[(rr, key)] = payload(data, off, size)

    errs = defaultdict(list)
    skipped = Counter()
    cache = {}
    for (rel, aid), rr in sorted(plan.items()):
        pair, note, new = made[(rel, aid)]
        ck = (new, rr, pair)
        if ck not in cache:
            mine, twin = xbox_rwtx_body(new), xbox_rwtx_body(retail.get((rr, pair)))
            if twin is None:
                cache[ck] = "twin-unreadable"
            elif mine is None:
                cache[ck] = "output-unreadable"
            elif (mine["w"], mine["h"]) != (twin["w"], twin["h"]):
                cache[ck] = "resized-by-mod"
            else:
                a, b = xbox_level_rgba(mine, 0), xbox_level_rgba(twin, 0)
                e = rgba_error(a, b)
                if e is None:
                    e = "fully-transparent" if a and b else "undecodable"
                cache[ck] = e
        e = cache[ck]
        if isinstance(e, str):
            skipped[e] += 1
        else:
            errs[note].append(e)

    print()
    print(f"oracle: {len(plan)} of {len(made)} transcodes have a retail twin")
    print(f"  {'target':14s} {'n':>6} {'median':>7} {'p90':>7} {'> 8':>6}")
    for note in sorted(errs, key=lambda k: -len(errs[k])):
        v = sorted(errs[note])
        print(f"  {note:14s} {len(v):>6} {v[len(v) // 2]:>7.2f} {v[len(v) * 9 // 10]:>7.2f} "
              f"{sum(1 for x in v if x > 8):>6}")
    for k, c in skipped.most_common():
        print(f"  - {k:18s} {c:>6}")


# ------------------------------------------------ XMV video (Phase 3 item 4b)
# The Xbox's movie container (FORMAT.md F67). FFmpeg's libavformat/xmv.c is its only
# open description, and it only reads. Little-endian throughout, unlike HIP/HOP: a
# 36-byte header + 12 bytes per audio track, then a chain of packets, each ending on a
# 4 KiB file boundary. A packet: next packet's size, the video word (size | frames << 23
# | extradata << 31), its time in ms, one size word per audio track; then the video
# (extradata word, frames, zero pad) and each track's audio. The video size counts the
# audio size words - the "4 bytes short per track" xmv.c works around.

XMV_ALIGN = 0x1000


def xmv_parse(buf):
    """{max_packet, version, width, height, duration, flags, tracks, packets} - the
    parts only. A track is (codec, channels, rate, bits, flags); a packet is {time,
    extradata (None or the word), frames: [(stamp, payload)], audio: [bytes per track]}.
    Every size, count and pad is left out because xmv_build derives it; a byte neither
    kept nor derivable (a non-zero pad, a chain that misses the end) is a ValueError."""
    if len(buf) < 36 or buf[12:16] != b"xobX":
        raise ValueError("not an XMV: no xobX at 12")
    _next, first_end, max_packet = struct.unpack_from("<3I", buf, 0)
    version, width, height, duration = struct.unpack_from("<4I", buf, 16)
    na, flags = struct.unpack_from("<2H", buf, 32)
    tracks = [struct.unpack_from("<HHIHH", buf, 36 + 12 * i) for i in range(na)]
    off, size, packets = 36 + 12 * na, first_end - (36 + 12 * na), []
    while True:
        end = off + size
        if size < 12 + 4 * na or end > len(buf):
            raise ValueError(f"packet at 0x{off:x}: size {size} leaves the file")
        nxt, word, time_ = struct.unpack_from("<3I", buf, off)
        asizes = struct.unpack_from(f"<{na}I", buf, off + 12)
        if any(s >> 23 for s in asizes):
            raise ValueError(f"packet at 0x{off:x}: audio size word {asizes} has high bits")
        q = off + 12 + 4 * na
        extradata = None
        if word >> 31:
            extradata = struct.unpack_from("<I", buf, q)[0]
            q += 4
        frames = []
        for _ in range((word >> 23) & 0xFF):
            head = struct.unpack_from("<I", buf, q)[0]
            n = (head & 0x1FFFF) * 4 + 4
            frames.append((head >> 17, buf[q + 4:q + 4 + n]))
            q += 4 + n
        vend = off + 12 + (word & 0x7FFFFF)
        if q > vend or buf[q:vend].strip(b"\0") or vend + sum(asizes) != end:
            raise ValueError(f"packet at 0x{off:x}: video ends at 0x{q:x}, its field says "
                             f"0x{vend:x}, audio {sum(asizes)} B, packet end 0x{end:x}")
        audio, a = [], vend
        for s in asizes:
            audio.append(buf[a:a + s])
            a += s
        packets.append({"time": time_, "extradata": extradata, "frames": frames, "audio": audio})
        if not nxt:
            break
        off, size = end, nxt
    if end != len(buf):
        raise ValueError(f"packet chain ends at 0x{end:x}, the file at 0x{len(buf):x}")
    return {"max_packet": max_packet, "version": version, "width": width, "height": height,
            "duration": duration, "flags": flags, "tracks": tracks, "packets": packets}


def xmv_build(x):
    """The file xmv_parse(x) came from: each packet padded (zeros, after its video) to
    end on a 4 KiB boundary, every size and count derived. ValueError on a part the
    fields cannot hold (a frame not whole words, 256 frames, a stamp past 15 bits)."""
    na = len(x["tracks"])
    pos = 36 + 12 * na
    bodies = []
    for p in x["packets"]:
        video = [] if p["extradata"] is None else [struct.pack("<I", p["extradata"])]
        for stamp, f in p["frames"]:
            if len(f) < 4 or len(f) % 4 or len(f) > 0x80000 or stamp >> 15:
                raise ValueError(f"frame of {len(f)} B at stamp {stamp} does not fit its header")
            video += [struct.pack("<I", stamp << 17 | (len(f) - 4) // 4), f]
        video = b"".join(video)
        audio = b"".join(p["audio"])
        pad = -(pos + 12 + 4 * na + len(video) + len(audio)) % XMV_ALIGN
        vsize = 4 * na + len(video) + pad
        if len(p["frames"]) > 0xFF or vsize >> 23 or any(len(a) >> 23 for a in p["audio"]):
            raise ValueError(f"packet of {len(p['frames'])} frames, {vsize} B video "
                             f"does not fit its video word")
        word = vsize | len(p["frames"]) << 23 | (p["extradata"] is not None) << 31
        bodies.append(struct.pack(f"<II{na}I", word, p["time"], *map(len, p["audio"]))
                      + video + bytes(pad) + audio)
        pos += 4 + len(bodies[-1])
    sizes = [4 + len(b) for b in bodies]
    nxt = sizes[1:] + [0]
    out = [struct.pack("<3I4s4I2H", nxt[0], 36 + 12 * na + sizes[0], x["max_packet"], b"xobX",
                       x["version"], x["width"], x["height"], x["duration"], na, x["flags"])]
    out += [struct.pack("<HHIHH", *t) for t in x["tracks"]]
    for n, body in zip(nxt, bodies):
        out += [struct.pack("<I", n), body]
    return b"".join(out)


def xadpcm_interleave(chans):
    """Mono Xbox ADPCM streams -> one multichannel stream (F68): per block, every
    channel's 4-byte header, then its 32 nibble bytes in 4-byte runs, channel by channel."""
    out = bytearray()
    for b0 in range(0, len(chans[0]), XADPCM_BLOCK):
        for c in chans:
            out += c[b0:b0 + 4]
        for k in range(4, XADPCM_BLOCK, 4):
            for c in chans:
                out += c[b0 + k:b0 + k + 4]
    return bytes(out)


def xadpcm_deinterleave(buf, ch):
    """xadpcm_interleave's inverse: the `ch` mono streams, each for xadpcm_decode."""
    chans = [bytearray() for _ in range(ch)]
    for b0 in range(0, len(buf) - XADPCM_BLOCK * ch + 1, XADPCM_BLOCK * ch):
        for k in range(0, XADPCM_BLOCK, 4):
            for c in range(ch):
                chans[c] += buf[b0 + k * ch + 4 * c:b0 + k * ch + 4 * c + 4]
    return [bytes(c) for c in chans]


def xmv_audio_unit(track):
    """(bytes, samples per channel) of one unit of a track: an Xbox ADPCM block of 36 B
    per channel and 64 samples, or one PCM16 sample frame (F67)."""
    codec, ch, _rate, _bits, _fl = track
    return (XADPCM_BLOCK * ch, XADPCM_SAMPLES) if codec == XBOX_ADPCM else (2 * ch, 1)


def xmv_mux(width, height, frames, extradata, max_packet, flags=0, tracks=(), audio=()):
    """The xmv_parse-shaped movie of `frames` ([(stamp, payload)]; a stamp is the
    previous frame's duration in ms, the first 0) and each track's whole `audio`, cut
    as retail's muxer cuts (F68): a packet takes frames while it still fits max_packet
    (the first counting the file header) and 255 frames; its time is its frames' span,
    the last packet's short of the last frame; a track's units so far are
    floor(time so far * rate / 1000 / samples per unit), the stream's tail dropped.
    Duration: the sum of times, once per stream - retail's with audio is about twice
    its video's, but by no exact rule (F67); the run decides whether the player cares."""
    t = [0]
    for stamp, _ in frames[1:]:
        t.append(t[-1] + stamp)
    t.append(t[-1])
    units = [(xmv_audio_unit(tr), tr[2]) for tr in tracks]
    at = lambda ms: [ms * rate // (1000 * per) * size for (size, per), rate in units]
    na, pos, cuts, i = len(tracks), 36 + 12 * len(tracks), [], 0
    while i < len(frames):
        start, raw, j = (pos if cuts else 0), 12 + 4 * na + (0 if cuts else 4), i
        while j < len(frames) and j - i < 255:
            r = raw + 4 + len(frames[j][1])
            a = sum(e - s for s, e in zip(at(t[i]), at(t[j + 1])))
            if j > i and -(-(pos + r + a) // XMV_ALIGN) * XMV_ALIGN - start > max_packet:
                break
            raw, j = r, j + 1
        a = sum(e - s for s, e in zip(at(t[i]), at(t[j])))
        pos = -(-(pos + raw + a) // XMV_ALIGN) * XMV_ALIGN
        cuts.append((i, j))
        i = j
    packets = [{"time": (t[j] - t[i]) % 0x8000, "extradata": None if k else extradata,
                "frames": frames[i:j],
                "audio": [s[a:b] for s, a, b in zip(audio, at(t[i]), at(t[j]))]}
               for k, (i, j) in enumerate(cuts)]
    return {"max_packet": max_packet, "version": 4, "width": width, "height": height,
            "duration": sum(p["time"] for p in packets) * (1 + na), "flags": flags,
            "tracks": list(tracks), "packets": packets}


def xmv_time_rules(x):
    """(time words that follow the rule, packets) - F67's rule for a packet's time.

    Video only: the packet's frame stamps but its first, plus the next packet's first,
    mod 2^15 (a stamp is the previous frame's duration, 15 bits wide). With audio: the
    time schedules the audio instead - the track's blocks (Xbox ADPCM: 64 samples per
    channel) or samples (PCM) so far are floor(sum of times * rate / 1000 / per-unit)."""
    ps = x["packets"]
    if not x["tracks"]:
        return sum(p["time"] == (sum(s for s, _ in p["frames"][1:])
                                 + (ps[i + 1]["frames"][0][0] if i + 1 < len(ps) else 0)) % 0x8000
                   for i, p in enumerate(ps)), len(ps)
    codec, ch, rate, _bits, _fl = x["tracks"][0]
    unit, per = (36 * ch, 64) if codec == XBOX_ADPCM else (2 * ch, 1)
    ms = units = ok = 0
    for p in ps:
        ms += p["time"]
        units += len(p["audio"][0]) // unit
        ok += len(p["audio"][0]) % unit == 0 and units == ms * rate // (1000 * per)
    return ok, len(ps)


def xmv_keyframe(frame):
    """A WMV2 frame is intra when its first bit is 0. XMV stores the bit stream as
    little-endian words (xmv.c), so that bit is the top of the word's last byte."""
    return not frame[3] & 0x80


def xmv_verb(recs, args):
    """`xmv`: every retail XMV read, rebuilt and set against itself byte for byte - the
    gate a writer must pass before it writes the mod's video - with F67's time rules and
    the codecs each file carries. Read-only."""
    plan, excluded = package_plan()
    movies = sorted(rel for rel, (source, _) in plan.items()
                    if source == "retail" and rel.lower().endswith(".xmv"))
    codec_name = {XBOX_PCM: "PCM", XBOX_ADPCM: "XADPCM"}
    bad, rules = 0, Counter()
    print(f"{'file':34} {'bytes':>11} {'size':>8} {'audio':22} {'pk':>4} {'fr':>5} "
          f"{'key-open':>8} {'dur ms':>7} {'sum t':>7} {'time':>7}  rebuild")
    for rel in movies:
        with open(plan[rel][1], "rb") as fh:
            raw = fh.read()
        try:
            x = xmv_parse(raw)
            same = xmv_build(x) == raw
        except ValueError as ex:
            print(f"{rel:34} REFUSED: {ex}")
            bad += 1
            continue
        bad += not same
        ps = x["packets"]
        audio = ", ".join(f"{codec_name.get(c, c)} {ch}ch {r} Hz" for c, ch, r, _b, _f in x["tracks"]) or "-"
        ok, n = xmv_time_rules(x)
        rules[bool(x["tracks"])] += n - ok
        key = sum(xmv_keyframe(p["frames"][0][1]) for p in ps if p["frames"])
        print(f"{rel:34} {len(raw):>11,} {x['width']:>4}x{x['height']:<4}{audio:22} {len(ps):>4} "
              f"{sum(len(p['frames']) for p in ps):>5} {key:>4}/{len(ps):<3} {x['duration']:>7} "
              f"{sum(p['time'] for p in ps):>7} {ok:>3}/{n:<3}  {'exact' if same else 'DIFFERS'}")
    print(f"\n{len(movies)} retail XMVs, {len(movies) - bad} rebuilt byte-exact; time words "
          f"off F67's rule: {rules[False]} video-only, {rules[True]} with audio")
    bink = [rel for rel, _ in excluded if rel.lower().endswith(".bik")]
    print(f"the mod's video, excluded from the package until it is written as XMV: "
          f"{len(bink)} .bik ({', '.join(sorted(bink))})")
    return 1 if bad else 0


# The writer (F68). FFmpeg is an external program here, never a library: it decodes the
# Bink, encodes WMV2 (its encoder is the only open one) and checks the result; hport
# muxes, and encodes the audio with F42's Xbox ADPCM, the codec of 6 of retail's 8
# movies with sound. Python stays standard library.
XMV_QUALITY = 3             # ffmpeg -q:v for WMV2: demo1 4.2 Mbps at 44.9 dB; q 2 ran 6.3,
                            # past retail's fastest (F68) - the oracle holds every port under it
XMV_GOP = 300               # retail's longest keyframe gap (F67)
XMV_MAX_PACKET = 0x80000    # retail's commonest max packet, 14 of its 22 files
# What FFmpeg 7.1.1 says reading retail's own XMVs (F68): every one of the 22 ends on the
# first, past its last frame; 5 of the 8 with audio draw the second, from xmv.c's
# carving of a packet's audio across its frames. A port may draw these and nothing else.
XMV_FFMPEG_RETAIL = ("Error during demuxing: I/O error", "non monotonically increasing dts to muxer")


def xmv_kbps(x):
    """A movie's video rate in kbit/s over its time words, or None when they sum to 0."""
    ms = sum(p["time"] for p in x["packets"])
    return sum(len(f) for p in x["packets"] for _, f in p["frames"]) * 8 / ms if ms else None


# Compare the actual executable, never a launcher (e.g. a Chocolatey shim).
# release.sh, the patcher and the maintainer's XMV generation share these pins.
TOOL_SHA1 = {
    "ffmpeg": "1c0a2361c01cb26f31781fcdecf2fd902c9c65db",
    "ffprobe": "e5fd19bd510cf62a04fdb8886029bb8460531d38",
    "xdelta3": "4875078a567a31a0686e4b128283a8e3847f996a",
    "xdvdfs": "f8e36ded0c3ec4a032ccdb511f6c749f42fe5613",
}


def pinned_tool(name, path):
    if not path:
        raise FileNotFoundError(f"{name} not found")
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != TOOL_SHA1[name]:
        raise ValueError(f"{path} is not the pinned {name} build (expected SHA1 {TOOL_SHA1[name]})")
    return path


def native_tool(name, path):
    if os.name == "nt":
        return pinned_tool(name, path)
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise FileNotFoundError(f"Install {name} and add it to PATH")
    # A native executable cannot match a PE hash. Check every generated
    # source against the Windows recipe before using it, including all XMVs.
    return os.path.abspath(path)


def xmv_tool(name):
    """Use the bundled tools in a release. From source prefer a native binary over PATH shims."""
    exe = name + (".exe" if os.name == "nt" else "")
    if getattr(sys, "frozen", False):
        path = os.path.join(sys._MEIPASS, "bin", exe)
    elif os.environ.get("BFBB_FFMPEG"):
        path = os.path.join(os.environ["BFBB_FFMPEG"], "bin", exe)
    else:
        root = os.path.dirname(__file__)
        if not os.path.isfile(os.path.join(root, "salustlab_patcher.py")):
            root = os.path.join(root, "patcher")
        path = os.path.join(root, "bin", exe)
        if os.name == "nt" and not os.path.isfile(path):
            path = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"),
                                "chocolatey", "lib", "ffmpeg", "tools", "ffmpeg", "bin", exe)
        if not os.path.isfile(path):
            path = shutil.which(name)
    return native_tool(name, path)


def avi_video(buf):
    """(extradata, [frame]) of the first video stream of an AVI, as FFmpeg writes one
    (RIFF, little-endian): strf's bytes past the BITMAPINFOHEADER, and each 00dc chunk."""
    extra, frames = None, []
    def walk(off, end):
        nonlocal extra
        while off + 8 <= end:
            cid, n = buf[off:off + 4], struct.unpack_from("<I", buf, off + 4)[0]
            if cid in (b"RIFF", b"LIST"):
                walk(off + 12, off + 8 + n)
            elif cid == b"strf" and extra is None:
                extra = buf[off + 8 + 40:off + 8 + n]
            elif cid in (b"00dc", b"00db"):
                frames.append(buf[off + 8:off + 8 + n])
            off += 8 + n + (n & 1)
    walk(0, len(buf))
    return extra, frames


def wmv2_xmv_word(extra):
    """WMV2's 4-byte extradata -> XMV's extradata word, the inverse of xmv.c's
    xmv_read_extradata: bits 15..10 (mspel, loop filter, abt, j-type, top-left mv,
    per-MB RL) become 0..5, the 3-bit slice count at 9..7 becomes 8..6."""
    d = struct.unpack(">I", extra[:4])[0]
    return sum(((d >> (15 - i)) & 1) << i for i in range(6)) | ((d >> 7) & 7) << 6


def le_words(frame):
    """A WMV2 frame as XMV stores it: zero-padded to whole words, each little-endian."""
    frame += bytes(-len(frame) % 4)
    n = len(frame) // 4
    return struct.pack(f"<{n}I", *struct.unpack(f">{n}I", frame))


def movie_to_xmv(src, ffmpeg, ffprobe):
    """(the xmv_parse-shaped movie of `src`, facts) - FFmpeg's WMV2 at `src`'s own size and
    frame rate, its audio as stereo Xbox ADPCM at its own rate. A track that would carry
    no units (a 1-frame stub: F67's time rule gives it 0 ms) is left out, as retail's
    RWLogo carries none."""
    from fractions import Fraction
    import tempfile
    # A windowed installer has no console for its video tools to inherit.
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    streams = json.loads(subprocess.run([ffprobe, "-v", "error", "-show_streams", "-of", "json", src],
                                        creationflags=flags,
                                        capture_output=True, check=True).stdout)["streams"]
    v = next(s for s in streams if s["codec_type"] == "video")
    a = next((s for s in streams if s["codec_type"] == "audio"), None)
    fps = Fraction(v["r_frame_rate"])
    with tempfile.TemporaryDirectory(dir=WORKDIR if PLAYER_F75 is not None else None) as tmp:
        avi = os.path.join(tmp, "v.avi")
        subprocess.run([ffmpeg, "-v", "error", "-y", "-i", src, "-an", "-fps_mode", "passthrough",
                        "-c:v", "wmv2", "-q:v", str(XMV_QUALITY), "-g", str(XMV_GOP), "-f", "avi", avi],
                       creationflags=flags, check=True)
        with open(avi, "rb") as fh:
            extra, payloads = avi_video(fh.read())
    if not payloads or not all(payloads) or not extra:
        raise ValueError(f"{src}: FFmpeg's AVI has {len(payloads)} frames, "
                         f"{sum(not p for p in payloads)} empty, extradata {extra!r}")
    t = [round(i * 1000 / fps) for i in range(len(payloads))]
    frames = [(t[i] - t[i - 1] if i else 0, le_words(p)) for i, p in enumerate(payloads)]
    tracks, audio, facts = (), (), {"fps": str(fps), "frames": len(frames),
                                    "src_audio": a and f"{a['codec_name']} {a['channels']}ch {a['sample_rate']} Hz"}
    rate, ch = (int(a["sample_rate"]), 2) if a else (0, 0)
    blocks = t[-1] * rate // (1000 * XADPCM_SAMPLES)
    if blocks:
        pcm = array.array("h", subprocess.run([ffmpeg, "-v", "error", "-i", src, "-vn", "-ac", "2",
                                               "-f", "s16le", "-"], creationflags=flags,
                                               capture_output=True, check=True).stdout)
        need = blocks * XADPCM_SAMPLES
        chans = [list(pcm[c::2][:need]) for c in range(2)]
        facts["audio_samples"], facts["audio_used"] = len(pcm) // 2, need
        chans = [c + [0] * (need - len(c)) for c in chans]
        tracks = ((XBOX_ADPCM, ch, rate, 4, 0),)
        audio = (xadpcm_interleave([xadpcm_encode(c) for c in chans]),)
    x = xmv_mux(int(v["width"]), int(v["height"]), frames, wmv2_xmv_word(extra), XMV_MAX_PACKET,
                0, tracks, audio)
    return x, facts


def xmv_rel(bik_rel, plan):
    """Where the XMV port of `bik_rel` goes: retail's own spelling when retail ships that
    movie (FATX is case-insensitive, and package_plan refuses a second spelling), else
    the mod's name - `fmv/tak.xmv`, which the xbe names `FMV\\Tak`."""
    want = bik_rel[:-4].lower() + ".xmv"
    return next((rel for rel in plan if rel.lower() == want), bik_rel[:-4] + ".xmv")


def xmv_transcode_verb(recs, args):
    """`xmv --emit DIR [--oracle]`: every mod .bik written as DIR/<xmv_rel>; then (with
    --oracle, reading DIR) each checked by FFmpeg - it must demux every frame and decode
    with no error - and set against its Bink source (video PSNR, audio SNR through both
    FFmpeg's decoder and ours), and rebuilt byte-exact by xmv_build."""
    if not args.emit:
        print("xmv --oracle reads what --emit wrote: pass --emit DIR", file=sys.stderr)
        return 2
    try:
        ffmpeg, ffprobe = xmv_tool("ffmpeg"), xmv_tool("ffprobe")
    except (OSError, ValueError) as ex:
        print(f"xmv: {ex}. Set BFBB_FFMPEG to the FFmpeg 7.1.1 essentials directory containing bin/.",
              file=sys.stderr)
        return 2
    # Only movies participate here. A player's other files are never packaged
    # by this verb and must not go through the maintainer's overlay checks.
    plan = {rel: path for rel, path in walk_files(GAME_ROOT, NOT_GAME)
            if rel.lower().endswith(".xmv")}
    src_of = {rel: path for rel, path in walk_files(MOD_ROOT) if rel.lower().endswith(".bik")}
    bink = sorted(src_of)
    retail_kbps = 0
    if args.oracle:
        for path in plan.values():
            with open(path, "rb") as fh:
                retail_kbps = max(retail_kbps, xmv_kbps(xmv_parse(fh.read())) or 0)
    bad = 0
    for rel in bink:
        out = os.path.join(args.emit, *xmv_rel(rel, plan).split("/"))
        t0 = time.time()
        try:
            x, facts = movie_to_xmv(src_of[rel], ffmpeg, ffprobe)
        except (ValueError, subprocess.CalledProcessError) as ex:
            print(f"{rel:18} REFUSED: {ex}")
            bad += 1
            continue
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "wb") as fh:
            fh.write(xmv_build(x))
        print(f"{rel:18} -> {xmv_rel(rel, plan):16} {os.path.getsize(out):>11,} B  "
              f"{x['width']}x{x['height']} {facts['frames']} frames @ {facts['fps']}, "
              f"{len(x['packets'])} packets, audio {facts['src_audio'] or '-'}"
              f"{'' if x['tracks'] else ' (none written)'}  {time.time() - t0:.0f} s")
    if not args.oracle:
        return 1 if bad else 0

    print(f"\n{'xmv':16} {'demux':>9} {'ffmpeg':6} {'PSNR':>6} {'kbps':>6} "
          f"{'SNR ffm':>7} {'SNR ours':>8} rebuild")
    for rel in bink:
        name = xmv_rel(rel, plan)
        out = os.path.join(args.emit, *name.split("/"))
        with open(out, "rb") as fh:
            raw = fh.read()
        x = xmv_parse(raw)
        exact = xmv_build(x) == raw
        frames = [f for p in x["packets"] for f in p["frames"]]
        demux = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v", "-count_packets",
                                "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", out],
                               capture_output=True, text=True).stdout.strip()
        errs = "\n".join(l for l in subprocess.run([ffmpeg, "-v", "error", "-i", out, "-f", "null", "-"],
                                                    capture_output=True, text=True).stderr.splitlines()
                         if not any(m in l for m in XMV_FFMPEG_RETAIL))
        psnr = subprocess.run([ffmpeg, "-hide_banner", "-i", out, "-i", src_of[rel], "-lavfi",
                               "[0:v]setpts=N/TB[a];[1:v]setpts=N/TB[b];[a][b]psnr", "-f", "null", "-"],
                              capture_output=True, text=True).stderr
        avg = next((l.split("average:")[1].split()[0] for l in psnr.splitlines() if "average:" in l), "?")
        kbps = xmv_kbps(x)
        snr_f = snr_o = "-"
        if x["tracks"]:
            a = b"".join(p["audio"][0] for p in x["packets"])
            ours = [xadpcm_decode(c) for c in xadpcm_deinterleave(a, 2)]
            ref = array.array("h", subprocess.run([ffmpeg, "-v", "error", "-i", src_of[rel], "-vn", "-ac", "2",
                                                   "-f", "s16le", "-"], capture_output=True).stdout)
            ffm = array.array("h", subprocess.run([ffmpeg, "-v", "error", "-i", out, "-vn",
                                                   "-f", "s16le", "-"], capture_output=True).stdout)
            n = len(ours[0])
            refs = [list(ref[c::2][:n]) for c in range(2)]
            # FFmpeg plays 65 samples a block, the Xbox 64 (F42): keep its first 64.
            ffms = [[s for i, s in enumerate(ffm[c::2]) if i % 65 < 64][:n] for c in range(2)]
            snr_o = f"{snr_db(ours[0] + ours[1], refs[0] + refs[1]):.1f}"
            snr_f = f"{snr_db(ffms[0] + ffms[1], refs[0] + refs[1]):.1f}"
        ok = exact and demux == str(len(frames)) and not errs and (kbps or 0) <= retail_kbps
        bad += not ok
        rate = f"{kbps:.0f}" if kbps else "-"
        print(f"{name:16} {demux:>4}/{len(frames):<4} {'clean' if not errs else 'ERROR':6} {avg:>6} "
              f"{rate:>6} {snr_f:>7} {snr_o:>8} {'exact' if exact else 'DIFFERS'}"
              + (f"\n    {errs[:300]}" if errs else ""))
    print(f"\n{len(bink)} movies, {len(bink) - bad} pass: FFmpeg demuxes every frame and decodes "
          f"with no message it does not give retail's; rebuilt byte-exact; video "
          f"at most retail's fastest, {retail_kbps:.0f} kbps")
    return 1 if bad else 0


# ------------------------------------------------------------------ selftest


def selftest_driver_fallbacks(tmp):
    """Exercise both paths through the actual IP build test on F83's edited PLAT."""
    rows = plat_colour_rows()
    if not rows:
        print("  [FAIL] driver: no PLAT source edit to test")
        return 1
    rel, aid, edited = rows[0]
    # exit_os04_text is deliberately a TranscodedAsset in both attempts.
    with open(os.path.join(tmp, "index.tsv"), "w", encoding="utf-8") as fh:
        fh.write(f"{rel}\t{aid}\tmoon.bin\n{rel}\t{0x43B8647B}\ttext.bin\n")
    with open(os.path.join(tmp, "text.bin"), "wb") as fh:
        fh.write(b"\x04\0\0\0abc\0")

    def run(buf):
        with open(os.path.join(tmp, "moon.bin"), "wb") as fh:
            fh.write(buf)
        return convert_archive(rel, 30, False, outdir=tmp, text_dir=tmp)

    # One trailing byte is enough for IP to silently demote the source edit
    # after parsing. The driver must reject the save, even without a parse error.
    bad = run(edited + b"\0")
    refused = not os.path.exists(os.path.join(tmp, rel))
    good = run(edited)
    ok = (refused and bad.get("status") == "failed" and bad.get("rwtx_overrides") == 1
          and bad.get("fallbacks") == ["PLAT:584406D3"] and not bad.get("parse_errors")
          and good.get("status") == "ok" and good.get("rwtx_overrides") == 2
          and good.get("fallbacks") == [])
    print(f"  [{'ok' if ok else 'FAIL'}] driver: PLAT source demotion rejected, "
          f"valid edit and deliberate TEXT accepted ({bad.get('fallbacks')}, {good.get('fallbacks')})")
    # A different ID under the same type is still a new fallback.
    checks = [fallback_problem("boot.HIP", {"status": "ok", "fallbacks": rows})
              for rows in (["RAW :F18ABAEF"], ["RAW :F18ABAEE"], [], None)]
    matched = [bool(p) for p in checks] == [False, True, True, True]
    print(f"  [{'ok' if matched else 'FAIL'}] verify: only the known fallback ID passes")
    return int(not ok) + int(not matched)


def selftest_tool_failures():
    """The pipeline's own failure paths, each on a scratch copy with the module globals it
    reads swapped for the run: a dry run whose driver cannot build an asset, an output
    truncated on the 0x800 grid, an out/ archive from an older run, an interrupted package.
    Returns the number of failed checks."""
    import tempfile
    g, bad = globals(), 0

    def swapped(**names):
        saved = {k: g[k] for k in names}
        g.update(names)
        return saved

    def report(ok, text):
        print(f"  [{'ok' if ok else 'FAIL'}] {text}")
        return 0 if ok else 1

    with tempfile.TemporaryDirectory() as tmp:
        bad += selftest_driver_fallbacks(tmp)
        # A dry run never calls Save(), so a build error is all that says the archive will not save.
        def fake_run(errors):
            line = json.dumps({"status": "ok", "assets": 1, "rwtx_overrides": 0,
                               "leftover_occurrences": 0, "build_errors": errors})
            return lambda *a, **k: subprocess.CompletedProcess(a, 0, line + "\n", "")
        real_run = subprocess.run
        try:
            subprocess.run = fake_run(["MODL:x: boom"])
            failed = convert_archive("boot.HIP", 1, True)["status"]
            subprocess.run = fake_run([])
            clean = convert_archive("boot.HIP", 1, True)["status"]
        finally:
            subprocess.run = real_run
        bad += report((failed, clean) == ("failed", "residue"),
                      f"convert: a dry run with build errors fails ({failed}), without residue ({clean})")

        # A truncated output whose length is still on the grid: verify reports it, never raises.
        with open(os.path.join(OUTDIR, "boot.HIP"), "rb") as fh:
            d = fh.read()
        os.makedirs(os.path.join(tmp, "out"))
        with open(os.path.join(tmp, "out", "boot.HIP"), "wb") as fh:
            fh.write(d[:len(d) // 2 // 0x800 * 0x800])
        saved = swapped(OUTDIR=os.path.join(tmp, "out"))
        try:
            rc = verify({"mod:boot.HIP": dict(load_ledger()["mod:boot.HIP"])})
        except Exception as ex:
            rc = repr(ex)
        finally:
            g.update(saved)
        bad += report(rc == 1, f"verify: a truncated output on the 0x800 grid fails (rc {rc})")

        # out/ from an older run: the last real conversion failed, or the driver changed since.
        st = os.stat(os.path.join(MOD_ROOT, "boot.HIP"))
        rec = {"key": "mod:boot.HIP", "rel": "boot.HIP", "residue_only": False,
               "src_size": st.st_size, "src_mtime": int(st.st_mtime), "driver_sig": driver_sig()}
        log = os.path.join(tmp, "convert-log.jsonl")
        saved = swapped(CONVERT_LOG=log)
        try:
            verdicts = []
            for status, sig in (("ok", rec["driver_sig"]), ("failed", rec["driver_sig"]), ("ok", "0:0")):
                with open(log, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(dict(rec, status=status, driver_sig=sig)) + "\n")
                verdicts.append("boot.HIP" in stale_outputs(["boot.HIP"]))
        finally:
            g.update(saved)
        bad += report(verdicts == [False, True, True],
                      f"package: out/ is stale after a failed conversion or a changed driver {verdicts}")

        # An interrupted package leaves the previous one whole; a finished one replaces it.
        pkg = os.path.join(tmp, "package")
        os.makedirs(pkg)
        for name in ("manifest.json", "old.bin"):
            open(os.path.join(pkg, name), "wb").close()
        src = os.path.join(tmp, "a.bin")
        with open(src, "wb") as fh:
            fh.write(b"new")

        def refuse(_raw):
            raise ValueError("no room for the cave")
        saved = swapped(PACKAGE_DIR=pkg, verify=lambda _recs: 0, stale_outputs=lambda _rels: {},
                        package_plan=lambda _x=None: ({"default.xbe": ("patched", src)}, []),
                        xbe_patch=refuse)
        try:
            rc_bad = package({})
            kept = sorted(os.listdir(pkg)) == ["manifest.json", "old.bin"] and not os.path.exists(pkg + ".new")
            g["package_plan"] = lambda _x=None: ({"a.bin": ("retail", src)}, [])
            rc_ok = package({})
            swapped_in = sorted(os.listdir(pkg)) == ["a.bin", "manifest.json"]
        finally:
            g.update(saved)
        bad += report((rc_bad, kept, rc_ok, swapped_in) == (2, True, 0, True),
                      f"package: an xbe that refuses its patch leaves the old package ({rc_bad}, {kept}); "
                      f"a finished one replaces it ({rc_ok}, {swapped_in})")
    return bad


def historical_shapes(census, rel, data, ents):
    """Record the Xbox data shapes behind F78-F81, F85 and F87. Keep IDs local to each archive."""
    if any(e["type"] in SND_KINDS for e in ents):
        census["audio"].append(rel)
    for e in ents:
        typ, off, size, aid = e["type"], e["off"], e["size"], e["id"]
        if typ == "SNDI":
            table = sndi_layout(data[off:off + size])
            if table and not table[4]:
                census["empty_sndi"].append(rel)
        elif typ == "GRUP" and size >= 12:
            n, flags = struct.unpack_from("<HH", data, off + 8)
            if not n and flags & 1:
                census["empty_random"].append((rel, f"{aid:08X}"))
        elif typ == "RWTX":
            census["textures"].append(aid)
        elif typ == "DYNA" and size >= 0x64 and struct.unpack_from("<I", data, off + 8)[0] == 0x442E1337:
            census["boxes"].append((rel, aid, struct.unpack_from("<I", data, off + 0x60)[0]))
        elif typ in ("MODL", "JSP "):
            b = data[off:off + size]
            if len(b) < 12 or struct.unpack_from("<I", b)[0] != RW_CLUMP:
                continue
            geoms = geometry_list(b)
            census["geometries"].append(len(geoms))
            for i, g in enumerate(geoms):
                st = g["struct"]
                if st is None or st + 24 > len(b) or not struct.unpack_from("<I", b, st + 20)[0]:
                    census["zero_vertices"].append((rel, f"{aid:08X}", i))

    # F85: checking just the live matches passes vacuously if the overlay stops matching.
    for r, model in JSP_OVERLAY:
        if r != rel:
            continue
        fix = [b for path in (rel[:-4] + ".HIP", rel) for f, b in _entries_of(MOD_ROOT, path, ("MODL",))[1]
               if f["name"] == model]
        covered, hidden, total = set(), set(), 0
        for e in ents:
            if e["type"] != "JSP ":
                continue
            b = data[e["off"]:e["off"] + e["size"]]
            secs = rw_sections(b)
            if not secs or secs[0][1] != RW_CLUMP:
                continue
            if fix:
                covered.update((e["id"], a) for a in overlaid_atomics(b, fix[0]))
            for _, t, ln, off, _ in secs:
                if t == RW_ATOMIC and ln >= 24:
                    total += 1
                    if not struct.unpack_from("<I", b, off + 32)[0] & RW_ATOMIC_RENDER:
                        hidden.add((e["id"], off + 32))
        census["overlay"].append((rel, model, len(covered), len(covered & hidden), len(hidden), total))


def check_historical_shapes(census):
    """Compare the full sweep with the converted archives in the 1.2.3 XISO."""
    audio, textures = set(census["audio"]), set(census["textures"])
    pairs = sorted(r[:-4] for r in audio if r.endswith(".HIP") and r[:-4] + ".HOP" in audio)
    missing = sorted((r, f"{aid:08X}", f"{tex:08X}") for r, aid, tex in census["boxes"]
                     if tex and tex not in textures)
    checks = [
        ("F78/F87 HIP+HOP audio", pairs, ["db/dbc2", "db/dbc3", "db/dbc4", "db/dbc5", "ex/ex03", "ex/ex05"]),
        ("F78/F87 empty SNDI", sorted(census["empty_sndi"]),
         ["db/dbc1.HOP", "ex/ex01.HOP", "ex/ex02.HOP", "ex/ex04.HOP", "font.HIP", "gy/gy07.HIP"]),
        ("F81 empty random GRUP", sorted(census["empty_random"]),
         [("ex/exts.HIP", "1262E302"), ("gl/gl03.HIP", "1262E302")]),
        ("F79 ztextbox count, unresolved backdrops", (len(census["boxes"]), missing), (136, [])),
        ("F80 geometry count, zero vertices", (sum(census["geometries"]), census["zero_vertices"]), (34610, [])),
        ("F85 covered, covered hidden, all hidden, total atomics", census["overlay"],
         [("db/db05.HOP", "pat_fix.dff", 5, 5, 5, 93)]),
    ]
    for label, got, want in checks:
        print(f"  [{'ok' if got == want else 'FAIL'}] {label}: {got}" + (f" expected {want}" if got != want else ""))
    return sum(got != want for _, got, want in checks)


def selftest_powerup_links():
    """F73: an unknown GivePowerUp must reach verify even with PLYR's trailing LightKit."""
    ok = True
    for en in ("<", ">"):
        header = struct.pack(en + "IBBH", 0x11223344, 3, 1, 0) + bytes(76)
        link = struct.pack(en + "HHIf20x", 1, 0x101, 0x55667788, 99999.0)
        for typ, tail in (("PLYR", b"\xAA\xBB\xCC\xDD"), ("SIMP", b"")):
            raw = header + link + tail
            ent = {"off": 0, "size": len(raw), "id": 0x11223344, "type": typ}
            ok &= give_powerup_indices(raw, [ent], en) == [99999]
    print(f"  [{'ok' if ok else 'FAIL'}] GivePowerUp 99999 before PLYR LightKit and at SIMP end (Xbox/GC)")
    return int(not ok)


def selftest_deluxe_123():
    """F90: the six fixes in Gravity's 1.2.3 changelog, read back from the Xbox archives."""
    def assets(rel, *types):
        return {e["id"]: b for e, b in _entries_of(OUTDIR, rel, types)[1]}

    def links(b):
        # xBaseAsset links end the payload. Compare receive, send and destination in order.
        if not b or len(b) < 8 or b[5] * 32 > len(b) - 8:
            return []
        return [struct.unpack_from("<HHI", b, i) for i in range(len(b) - b[5] * 32, len(b), 32)]

    ice = assets("sm/sm05.HIP", "PKUP", "DPAT")
    pause = assets("mn/mnu4.HIP", "UIFT")
    port = assets("boot.HIP", "PORT").get(0xA7B146A2, b"")
    house = assets("hb/hb02.HIP", "UIFT", "SIMP")
    kiosk = house.get(0xF90CAC2D, b"")
    platforms = _entries_of(OUTDIR, "hb/hb12.HIP", ("PLAT",))[1]
    cars = [b for e, b in platforms if e["name"].startswith("ROBO_CAR_") or e["name"] == "EXIT_CAR_PLAT"]
    ads = {e["id"]: b for e, b in platforms if e["name"].startswith("AD_")}
    checks = [
        ("SM05 spatula and ice dispatcher",
         links(ice.get(0xE13AD617))[-1:] == [(0x55, 1, 0xB749874E)]
         and links(ice.get(0xB749874E)) == [(0x59, 0x56, 0x85D36BCD), (0x59, 0x56, 0x697CC93C),
                                            (0x59, 0x55, 0xE13AD617)]),
        ("Arcade return sets Play before teleporting to HB01",
         links(pause.get(0x73894D46)) == [(0x43, 0x3C, 0x223D9D7D), (0x43, 0x9F, 0x3104D9B3),
                                         (0x43, 0x10, 0xA7B146A2)]
         and port[12:24] == bytes.fromhex("68002315 0000a543") + b"hb01"),
        ("HB02 kiosk starts hidden and follows the UI",
         kiosk[8:9] == b"\0" and kiosk[92:96] == bytes(4)
         and links(house.get(0x9C06D261))[-2:] == [(3, 3, 0xF90CAC2D), (4, 4, 0xF90CAC2D)]),
        ("HB12 cars disable ROAD_OOB_TRIG on mount and enable it on dismount",
         len(cars) == 6 and all(links(b)[-2:] == [(0x20, 2, 0x6589B98C), (0x21, 1, 0x6589B98C)] for b in cars)),
        ("HB12 billboard slide time",
         len(ads) == 24 and all(b[0x9C:0xA0] == bytes.fromhex("6250c041") for b in ads.values())),
        ("HB12 AD_03 position", ads.get(0x7E30E0D7, b"")[32:44] == bytes.fromhex("d8cc3f44 cb443ec1 265ada41")),
    ]
    for label, ok in checks:
        print(f"  [{'ok' if ok else 'FAIL'}] DELUXE 1.2.3: {label}")
    return sum(not ok for _, ok in checks)


def selftest_xefu(raw):
    """Exercise the packaged XBE, including the section the Xbox loader sees."""
    image = xbe_patch(raw)
    def target(at):
        return 0x10000 + at + 5 + struct.unpack_from("<i", image, at + 1)[0]

    ok = (struct.unpack_from("<II", image, 0x11C) == (14, 0x10A30)
          and len(image) == 0x28D000
          and struct.unpack_from("<6I", image, 0xD08) == (7, 0x3C3000, 4096, 0x28C000, 4096, 0x10D40)
          and image[0xD2C:0xD40] == hashlib.sha1(struct.pack("<I", 4096) + image[-4096:]).digest()
          and target(0x2290) == 0x3C3DA0
          and target(0x505AC) == target(0x60CD8) == 0x3C3D80
          and image[0xF4670:0xF4678] == bytes.fromhex("83ec38538b5c2440")
          and image[0x28CD80:0x28CD8A] == bytes.fromhex("c705c029370000000000")
          and 0x3C3D8F + struct.unpack_from("<i", image, 0x28CD8B)[0] == 0x3C3180
          and image[0x28C180:0x28C19D] == bytes.fromhex(
              "817c240430304248 7513 66c705703e3c000000 c705a88e350001000000")
          and target(0xF8E58) == 0x3C3ED0
          and image[0x266990:0x266994] == bytes.fromhex("00313c00")
          and image[0x28C100:0x28C10F] == bytes.fromhex("60ff742424e8760d000083c40461c3"))
    print(f"  [{'ok' if ok else 'FAIL'}] XeFu: preloaded hooks, scene setup, SNDI and SM05")
    # F95. After the six task bits, use the existing PLYR serialiser in
    # both directions, before either path switches clients to CNTR.
    def page_target(at):
        return 0x3C3000 + at + 5 + struct.unpack_from("<i", image, 0x28C001 + at)[0]
    prefs = (image[0xF5FE7] == image[0xF68E1] == 0xE9
             and target(0xF5FE7) == 0x3C3120 and target(0xF68E1) == 0x3C3140
             and image[0x28C120:0x28C12C] == bytes.fromhex("0fb715703e3c00 52 8d442424")
             and page_target(0x12C) == 0x162E00 and page_target(0x136) == 0x105FEC
             and image[0x28C140:0x28C14F] == bytes.fromhex("68703e3c00 6a015a 6a0258 8d4c2418")
             and page_target(0x14F) == 0x162E80 and page_target(0x162) == 0x1068E6
             and page_target(0x19D) == 0x104670)
    print(f"  [{'ok' if prefs else 'FAIL'}] PLYR: Floaty Spin and Free Aim save/load")
    return int(not ok) + int(not prefs)


def selftest():
    """PLAN Phase 0: reproduces facts F10/F11 of this session. Failure = parser broke."""
    assert paths_overlap(OUTDIR, OUTDIR)
    assert paths_overlap(OUTDIR, os.path.join(OUTDIR, "files"))
    assert paths_overlap(os.path.join(OUTDIR, "boot.HIP"), OUTDIR)
    assert not paths_overlap(OUTDIR, OUTDIR + "-source")
    checks = [
        (os.path.join(GAME_ROOT, "hb", "hb00.HIP"), 21),
        (os.path.join(GAME_ROOT, "gl", "gl01.HIP"), 1873),
        (os.path.join(GAME_ROOT, "mn", "mnu4.HIP"), 1002),
        (os.path.join(GAME_ROOT, "boot.HIP"), 456),
        (os.path.join(GAME_ROOT, "font.HIP"), 132),
    ]
    bad = 0
    for path, want in checks:
        with open(path, "rb") as fh:
            data = fh.read()
        got = len(parse_assets(data))
        pcnt = parse_chunks(data)["pcnt"]
        ok = got == want == pcnt
        bad += 0 if ok else 1
        print(f"  [{'ok' if ok else 'FAIL'}] {os.path.basename(path):12s} "
              f"parse={got:>5} pcnt={pcnt:>5} expected={want}")

    # F11: type codes with a trailing space really do exist
    with open(os.path.join(MOD_ROOT, "mn", "mnu4.HIP"), "rb") as fh:
        types = {t for t, _ in parse_assets(fh.read())}
    spaced = sorted(t for t in types if t.endswith(" "))
    print(f"  [{'ok' if spaced else 'FAIL'}] F11 type codes with trailing space: {spaced}")
    bad += 0 if spaced else 1

    # The byteswap compare() classifies with: a wrong itemsize or a reversed pair
    # would turn every comparison into "differs" and read as a finding.
    probe = bytes([1, 2, 3, 4])
    sw16, sw32 = swap16(probe), swap32(probe)
    ok = sw16 == bytes([2, 1, 4, 3]) and sw32 == bytes([4, 3, 2, 1])
    print(f"  [{'ok' if ok else 'FAIL'}] byteswap: "
          f"sw16={sw16.hex() if sw16 else None} sw32={sw32.hex() if sw32 else None}")
    bad += 0 if ok else 1

    # Phase 3 classifier. Both fixtures are measured facts (F17/F18): a failure
    # here means the classifier is reading the wrong field, not a different game.
    with open(os.path.join(MOD_ROOT, "b1", "b101.HOP"), "rb") as fh:
        data = fh.read()
    entries = parse_entries(data)

    want = {"w": 64, "h": 64, "bitDepth": 8, "mips": 1, "type": 9, "compression": 2}
    got = next((rw_texture_info(payload(data, off, size))
                for t, n, off, size in entries
                if t == "RWTX" and n == "Particle_cloud"), None)
    ok = got is not None and all(got[k] == v for k, v in want.items())
    print(f"  [{'ok' if ok else 'FAIL'}] RWTX raster: "
          f"{'no payload' if got is None else ' '.join(f'{k}={got[k]}' for k in want)}")
    bad += 0 if ok else 1

    # F24. The MODL version word is not a platform marker: every native-carrying
    # payload in this mod is stamped 0x1400ffff, so a word-first classifier files
    # them under 'xbox' and never tests for the native chunk - which is exactly how
    # F18 came to report "only 10 native". This asserts the ordering, not the count,
    # so it stays honest if the tree changes.
    modl = Counter()
    native_word_xbox = 0     # native payloads stamped 0x1400ffff - the regression's shape
    native_misread = 0       # native payloads the classifier filed as something else
    for t, n, off, size in entries:
        if t != "MODL":
            continue
        buf = payload(data, off, size)
        cls = rw_residue_class("MODL", buf)[0]
        modl[cls] += 1
        if not buf or not any(s == RW_NATIVE_DATA_PLG
                              for _d, s, _l, _o, _p in rw_sections(buf)):
            continue
        if cls != "gc-native":
            native_misread += 1
        if struct.unpack_from("<I", buf, 8)[0] == RW_VERSION_XBOX:
            native_word_xbox += 1
    ok = ({"xbox", "gc-custom", "gc-native"} <= set(modl)
          and native_word_xbox and not native_misread)
    print(f"  [{'ok' if ok else 'FAIL'}] MODL classes in b1/b101.HOP: {dict(modl)}"
          f" - {native_word_xbox} native stamped 0x1400ffff, {native_misread} misread")
    bad += 0 if ok else 1

    # Phase 3.1. The tile-grid level table is asserted against three real families
    # - a square 8bpp paletted one, a multi-mip 4bpp CMPR one, and a multi-mip
    # 32bpp one - because a per-level "round up to 32" rule fits the square cases
    # and is wrong for the rest (32x8 at 4bpp is 320 B, not 288). gc_rwtx_body
    # refuses rather than guesses, so a regression reads as 'refused', not as a
    # wrongly-sized raster.
    raws = {n: payload(data, off, size) for t, n, off, size in entries if t == "RWTX"}
    for name, want in (("Particle_cloud", (64, 64, 8, 1)),
                       ("chr_fish_C.RW3", (64, 64, 4, 7)),
                       ("boss_sandy_brown.RW3", (256, 256, 4, 1))):
        body = gc_rwtx_body(raws.get(name))
        got = None if body is None else (body["w"], body["h"], body["depth"],
                                         body["mips"])
        ok = got == want
        print(f"  [{'ok' if ok else 'FAIL'}] RWTX body {name}: "
              f"{'refused' if got is None else got}")
        bad += 0 if ok else 1

    # De-tiling. The GameCube stores rasters tiled and the Xbox does not, so the
    # untiled reading must show a *lower* jump at tile boundaries than the raw one:
    # a wrong layout puts a discontinuity at every edge. This is the check that
    # fails if gc_level_bytes stops de-tiling, which would ship a raster scrambled
    # in 8x4 blocks and decode as a plausible-looking, wrong image.
    def _edge_ratio(data, w, h, tw, th, unswz):
        bpp = 1
        def at(x, y):
            i = (y * w + x) if not unswz else (
                ((y // th) * (w // tw) + (x // tw)) * tw * th + (y % th) * tw + (x % tw))
            return data[i]
        pts = [(x, y) for y in range(h) for x in range(2, w)]
        edge = [p for p in pts if p[0] % tw == 0]
        inner = [p for p in pts if p[0] % tw != 0][:len(edge)]
        g = lambda s: sum(abs(at(x, y) - at(x - 1, y)) for x, y in s) / max(1, len(s))
        return g(edge) / g(inner)

    body = gc_rwtx_body(raws.get("Particle_cloud"))
    raw_lv = body["data"][:body["w"] * body["h"]]
    lin_lv = gc_level_bytes(body, 0)
    r_raw = _edge_ratio(raw_lv, body["w"], body["h"], 8, 4, False)
    r_lin = _edge_ratio(lin_lv, body["w"], body["h"], 8, 4, False)
    ok = lin_lv is not None and len(lin_lv) == len(raw_lv) and r_lin < r_raw
    print(f"  [{'ok' if ok else 'FAIL'}] RWTX de-tile Particle_cloud: "
          f"edge/interior raw={r_raw:.2f} untiled={r_lin:.2f}")
    bad += 0 if ok else 1

    # 4bpp with no PAL4/PAL8 bit is CMPR, not paletted. Reading those bits of
    # rasterFormatFlags is the whole difference; classifying on bitDepth
    # <= 8 conflates them and mislabelled all 10,134 CMPR occurrences.
    ok = rw_residue_class("RWTX", raws.get("chr_fish_C.RW3"))[0] == "gc-cmpr"
    print(f"  [{'ok' if ok else 'FAIL'}] RWTX classifier: 4bpp reads as "
          f"{rw_residue_class('RWTX', raws.get('chr_fish_C.RW3'))[0]}, want gc-cmpr")
    bad += 0 if ok else 1

    # Encoder round trip: the payload must come back as a platformType-5 texture
    # with the Xbox version word and the source's own shape.
    got = build_xbox_rwtx(gc_rwtx_body(raws.get("Particle_cloud")))
    info = rw_texture_info(got[0]) if got else None
    ok = (info is not None and info["platform"] in RW_PLAT_XBOX
          and (info["w"], info["h"], info["mips"]) == (64, 64, 1)
          and struct.unpack_from("<I", got[0], 8)[0] == RW_VERSION_XBOX)
    if got is None:
        detail = "refused"
    else:
        detail = (f"{got[1]} -> {len(got[0])} B, platform "
                  f"{info['platform'] if info else None}")
    print(f"  [{'ok' if ok else 'FAIL'}] RWTX encode Particle_cloud: {detail}")
    bad += 0 if ok else 1

    # The pixel oracle (FORMAT.md F33/F34). Every check above is structural, and
    # all of them passed while every transcoded family was wrong - tiling, bit
    # order, swizzle, palette order and colour model. Retail ships the same
    # textures, so the retail twin decoded by an independent reader is the
    # answer key: transcode the GC fixture, decode the output, compare. One
    # fixture per GC family; the errors in the comments are the measured ones.
    def _rwtx_of(root, rel, name):
        with open(os.path.join(root, rel), "rb") as fh:
            d = fh.read()
        return next((payload(d, off, size) for t, n, off, size in parse_entries(d)
                     if t == "RWTX" and n == name), None)

    for mrel, name, rrel, fam in (
            ("db/db05.HOP", "tiki_wooden.RW3", "db/db05.HOP", "cmpr->dxt1"),       # 0.0
            ("boot.HIP", "crystals.RW3", "boot.HIP", "cmpr, 7 mips"),              # 2.4
            ("b1/b101.HOP", "par_spark", "b1/b101.HOP", "pal8|c565"),              # 1.0
            ("boot.HIP", "shadow_round", "boot.HIP", "pal8|rgb5a3"),               # 0.3
            ("boot.HIP", "fx_firework", "boot.HIP", "c565"),                       # 0.5
            ("boot.HIP", "bowling_lane", "boot.HIP", "rgb5a3"),                    # 0.4
            ("b3/b310.HOP", "fence_netted.RW3", "b2/b201.HOP", "rgba8")):          # 0.0
        body = gc_rwtx_body(_rwtx_of(MOD_ROOT, mrel, name))
        got = build_xbox_rwtx(body) if body else None
        mine = xbox_rwtx_body(got[0]) if got else None
        twin = xbox_rwtx_body(_rwtx_of(GAME_ROOT, rrel, name))
        err = (rgba_error(xbox_level_rgba(mine, 0), xbox_level_rgba(twin, 0))
               if mine and twin else None)
        ok = err is not None and err <= 8
        if fam == "cmpr->dxt1":
            # Retail shipped this one as DXT1 itself, so lossless is checkable to the byte.
            ok = ok and mine["levels"] == twin["levels"]
        print(f"  [{'ok' if ok else 'FAIL'}] RWTX oracle {fam:13s} {name}: "
              f"{'unreadable' if err is None else f'error {err:.2f}'} vs retail, want <= 8"
              + (", every level byte-equal" if fam == "cmpr->dxt1" else ""))
        bad += 0 if ok else 1

    # Identity is the assetID (F15), not the name. hb/hb10.HOP ships two different
    # textures as "hb10_Flying dutchman graveyard " (mean RGB 55 apart); keyed by
    # name, both left as the first one's transcode. Each must come from its own source.
    with open(os.path.join(MOD_ROOT, "hb", "hb10.HOP"), "rb") as fh:
        rows = [(e["id"], got[0]) for e, _raw, _body, got in rwtx_transcodes(fh.read())
                if e["name"] == "hb10_Flying dutchman graveyard " and got]
    ok = len(rows) == 2 and rows[0][0] != rows[1][0] and rows[0][1] != rows[1][1]
    print(f"  [{'ok' if ok else 'FAIL'}] RWTX identity by assetID: hb10's same-name pair "
          f"-> {len(rows)} transcodes, {len({p for _i, p in rows})} distinct")
    bad += 0 if ok else 1

    # Non-square swizzle, checked on alpha: bc/bc08.HOP's ui_prawn_icon (128x64) is
    # recoloured by the mod, so RGB cannot be the key, but its alpha mask is not -
    # 0.26 when the interleave runs x-first, 58.7 when it runs y-first.
    body = gc_rwtx_body(_rwtx_of(MOD_ROOT, "bc/bc08.HOP", "ui_prawn_icon"))
    got = build_xbox_rwtx(body) if body else None
    mine = xbox_rwtx_body(got[0]) if got else None
    twin = xbox_rwtx_body(_rwtx_of(GAME_ROOT, "bc/bc05.HOP", "ui_prawn_icon"))
    a, b = ((xbox_level_rgba(mine, 0), xbox_level_rgba(twin, 0)) if mine and twin
            else (None, None))
    err = (sum(abs(p[3] - q[3]) for p, q in zip(a, b)) / len(a)
           if a and b and len(a) == len(b) else None)
    ok = err is not None and err <= 2
    print(f"  [{'ok' if ok else 'FAIL'}] RWTX oracle non-square swizzle ui_prawn_icon: "
          f"{'unreadable' if err is None else f'alpha error {err:.2f}'}, want <= 2")
    bad += 0 if ok else 1

    # The convert-log era predicate, on synthetic records - no fixture, because the
    # log is derived state and --selftest must run without one. The trap this pins:
    # a `--residue-only --rwtx` run records the directory but never passes it to the
    # driver (see convert_archive), so its leftover is un-swept while its driver_sig
    # claims the swept configuration - byte-for-byte the sig a real swept run writes.
    # Reading "was rwtx_dir set" as "was substitution applied" therefore mislabels it,
    # and the last-wins reading of the log (CLAUDE.md, "Gotchas") becomes unfixable.
    era_cases = [
        ({}, False),                                       # pre-rwtx era
        ({"residue_only": True}, False),                   # un-swept measurement
        ({"rwtx_dir": "d"}, True),                         # substituted
        ({"rwtx_dir": "d", "residue_only": True}, False),  # records it, never passed it
        ({"sound_dir": "d"}, True),                        # sound substituted
        ({"sound_dir": "d", "residue_only": True}, False),
        ({"geom_dir": "d"}, True),                         # geometry substituted
        ({"geom_dir": "d", "residue_only": True}, False),
    ]
    wrong = [(r, want) for r, want in era_cases if convert_log_era(r) != want]
    print(f"  [{'ok' if not wrong else 'FAIL'}] convert-log era predicate: "
          f"{len(era_cases) - len(wrong)}/{len(era_cases)} records classified")
    bad += 0 if not wrong else 1

    # scan on a tree that is not there must refuse, not "drop the records of files
    # that disappeared": os.walk yields nothing for a missing root, which would read
    # as every archive deleted, and save_ledger would persist it. Synthetic, like the
    # era check - the ledger is the one file this must never touch.
    probe = {"base:x.HIP": {"key": "base:x.HIP", "tree": "base"}}
    try:
        scan_tree("base", os.path.join(WORKDIR, "no-such-tree"), probe)
        refused = False
    except FileNotFoundError:
        refused = True
    ok = refused and list(probe) == ["base:x.HIP"]
    print(f"  [{'ok' if ok else 'FAIL'}] scan refuses a missing root: "
          f"{'refused' if refused else 'scanned it'}, {len(probe)} record(s) kept")
    bad += 0 if ok else 1

    # Phase 3.2's branches. The defect this repo keeps repeating (F23, F24) is a
    # classifier that tests the general case first and returns, so what is asserted
    # for a new branch is the ORDERING property, not just the label. For SNDI there
    # is no ordering to get wrong - no integer n satisfies 16+100n == 12+44n - so
    # what is asserted is that disjointness itself, plus a real fixture label.
    raw = next((payload(data, off, size) for t, _n, off, size in entries if t == "SNDI"), None)
    got = sndi_layout(raw) if raw else None
    ok = (got is not None and got[0] == "gc-table"
          and got[1] + got[2] + got[3] == len(got[4])
          and all(16 + 100 * n != 12 + 44 * n for n in range(4096)))
    print(f"  [{'ok' if ok else 'FAIL'}] SNDI layout: "
          f"{got[0] + ' ' + str(len(got[4])) + ' entries' if got else 'unparsed'}"
          f", want gc-table; dialects disjoint")
    bad += 0 if ok else 1

    snd = [payload(data, off, size) for t, _n, off, size in entries if t == "SND "]
    cls = rw_residue_class("SND ", snd[0])[0] if snd else "none"
    ok = cls in ("headerless", "zero")
    print(f"  [{'ok' if ok else 'FAIL'}] SND classifier: first payload reads as "
          f"{cls}, want headerless or zero")
    bad += 0 if ok else 1

    # Phase 3.2, the sound oracle (FORMAT.md F40-F41). Retail ships this sound as
    # PCM16 at the mod's rate and length, so its samples are the answer key for the
    # DSP decode: 56.2 dB measured. Twins of an unchanged sound sit at 20-60 dB and
    # the mod's own edits below 10, with nothing between - 20 is the gap.
    def _sound_of(root, rel, name):
        with open(os.path.join(root, rel), "rb") as fh:
            d = fh.read()
        es = parse_ahdr(d)
        e = next((x for x in es if x["type"] in SND_KINDS and x["name"] == name), None)
        rows = sndi_rows_by_id(d)
        return (e and payload(d, e["off"], e["size"])), (rows.get(e["id"]) if e else None)

    raw, row = _sound_of(MOD_ROOT, "b1/b101.HOP", "B101_SC_feet_loop")
    tb, trow = _sound_of(GAME_ROOT, "b1/b101.HOP", "B101_SC_feet_loop")
    mine = dsp_decode(row, raw) if raw and row else None
    twin = xbox_sound_samples(trow, tb) if tb and trow else None
    db = snr_db(mine, twin) if mine and twin and len(mine) == len(twin) else None
    ok = db is not None and db >= 20
    print(f"  [{'ok' if ok else 'FAIL'}] SND oracle DSP decode B101_SC_feet_loop: "
          f"{'unreadable' if db is None else f'{db:.1f} dB'} vs retail PCM, want >= 20")
    bad += 0 if ok else 1

    # The Xbox ADPCM block layout (F42), pinned by retail's own 0x69 sounds against
    # the mod's DSP decode of the same sound: header + 63 nibbles scores 22.5 dB,
    # 64 nibbles 3.2 - a regression to the other reading fails here.
    raw, row = _sound_of(MOD_ROOT, "sp/spsb.HOP", "SB_death")
    tb, trow = _sound_of(GAME_ROOT, "sp/spsb.HOP", "SB_death")
    tag = struct.unpack_from("<h", trow, 0)[0] if trow else None
    mine = dsp_decode(row, raw) if raw and row else None
    twin = xbox_sound_samples(trow, tb) if tb and trow else None
    db = snr_db(twin, mine) if mine and twin else None
    ok = tag == XBOX_ADPCM and db is not None and db >= 20
    print(f"  [{'ok' if ok else 'FAIL'}] SND oracle Xbox ADPCM layout SB_death: retail tag {tag}, "
          f"{'unreadable' if db is None else f'{db:.1f} dB'} vs the mod's DSP decode, want >= 20")
    bad += 0 if ok else 1

    # The encoder the over-budget archives use (F43), round-tripped through the
    # decoder above: its output must decode back to the samples it was given, to
    # within what 4-bit ADPCM can hold, and be exactly the length the row declares.
    pcm = dsp_decode(row, raw) if raw and row else []
    enc = xadpcm_encode(pcm)
    db = snr_db(xadpcm_decode(enc, len(pcm)), pcm) if pcm else None
    ok = db is not None and db >= 20 and len(enc) == sound_size(row, XBOX_ADPCM)
    print(f"  [{'ok' if ok else 'FAIL'}] SND Xbox ADPCM encode SB_death: {len(enc)} B, "
          f"{'unreadable' if db is None else f'{db:.1f} dB'} round trip, want >= 20")
    bad += 0 if ok else 1

    # The budget branch (F44): the ADPCM fallback is for the archives whose in-RAM
    # SND, as PCM, would outweigh the heaviest retail archive - measured to be
    # rb/rb03.HOP. b1/b103.HOP (no retail twin, 16.5 MiB as PCM) is over it; the
    # mod's DSP transcodes stay PCM. The four separately restored Xbox originals
    # add 215,310 resident bytes without re-encoding the rest of the archive.
    def _ram(root, rel):
        with open(os.path.join(root, rel), "rb") as fh:
            d = fh.read()
        return d, sndi_rows_by_id(d)

    d, _r = _ram(GAME_ROOT, "rb/rb03.HOP")
    cap = sum(e["size"] for e in parse_ahdr(d) if e["type"] == "SND ")
    d, rows103 = _ram(MOD_ROOT, "b1/b103.HOP")
    heavy = snd_ram_bytes(d, rows103.get)
    d, rows_rb = _ram(MOD_ROOT, "rb/rb03.HOP")
    light = snd_ram_bytes(d, rows_rb.get)
    ok = light <= cap < heavy
    print(f"  [{'ok' if ok else 'FAIL'}] SND budget: b1/b103.HOP {heavy} B as PCM > retail "
          f"rb/rb03.HOP {cap} B >= mod rb/rb03.HOP transcodes {light} B")
    bad += 0 if ok else 1

    # The missing rows must be resident, before the 22 streams. A one-byte mod
    # edit must disqualify that sound alone from retail recovery.
    stock = rb03_stock_sounds(d)
    rb = next(e for e in parse_ahdr(d) if e["id"] == 0x35AE9460)
    edited = bytearray(d)
    edited[rb["off"]] ^= 1
    table = next(payload(d, off, size) for t, _n, off, size in parse_entries(d) if t == "SNDI")
    x = sndi_layout(build_xbox_sndi(table, lambda _sid: XBOX_PCM, [r for r, _ in stock.values()]))
    ok = (x and x[1:4] == (76, 22, 0)
          and [struct.unpack_from("<II", r, 20) for r in x[4][72:76]] == [
              (65258, 0x35AE9460), (45528, 0x2407BC86), (45824, 0xB837303F), (58700, 0x0A622090)]
          and set(rb03_stock_sounds(bytes(edited))) == {0x2407BC86, 0xB837303F, 0x0A622090})
    print(f"  [{'ok' if ok else 'FAIL'}] RB03 SNDI: 76 resident, 22 streams, edited sound protected")
    bad += 0 if ok else 1

    # The Xbox SNDI the transcode writes must read back as retail's dialect and say
    # what the GC row said: counts (the CIN rows counted as SNDS, F65), order, ids,
    # rate, loop - and a dataSize that is the PCM16 length of exactly num_samples.
    graw = next((payload(data, off, size) for t, _n, off, size in entries if t == "SNDI"), None)
    g = sndi_layout(graw) if graw else None
    x = sndi_layout(build_xbox_sndi(graw, lambda _sid: XBOX_PCM)) if graw else None
    ok = bool(g and x and x[0] == "xbox-table" and (g[1], g[2] + g[3], 0) == x[1:4])
    for gr, xr in zip(g[4] if ok else [], x[4] if ok else []):
        nsamp, _nib, rate, loop = struct.unpack_from(">IIIH", gr, 0)
        tag, _ch, xrate = struct.unpack_from("<hhi", xr, 0)
        size, sid, flags = struct.unpack_from("<iII", xr, 20)
        ok = ok and (tag, xrate, size, sid, flags & 1) == (
            XBOX_PCM, rate, 2 * nsamp, struct.unpack_from(">I", gr, 96)[0], int(bool(loop)))
    print(f"  [{'ok' if ok else 'FAIL'}] SNDI build b1/b101.HOP: "
          f"{x[0] + ' ' + '+'.join(map(str, x[1:4])) if x else 'unparsed'}, want xbox-table "
          f"{f'{g[1]}+{g[2] + g[3]}+0' if g else '?'} with every row's fields carried")
    bad += 0 if ok else 1

    # The split-link, asserted against the retail twin rather than argued: the mod's
    # clump JSPs of one level, concatenated by stem, reproduce retail's per-geometry
    # vertex counts element for element. If the mod ever stops being a re-split of
    # retail's geometry, this fails here rather than quietly moving a residue count.
    def _clump_verts(path):
        if not os.path.exists(path):
            return {}
        with open(path, "rb") as fh:
            d = fh.read()
        out = {}
        for t, n, off, size in parse_entries(d):
            if t != "JSP ":
                continue
            cls2, _det, v = jsp_shape(payload(d, off, size))
            if cls2.startswith("jsp-clump"):
                out.setdefault(n, []).extend(v)
        return out

    modc = _clump_verts(os.path.join(MOD_ROOT, "hb", "hb01.HOP"))
    basec = _clump_verts(os.path.join(GAME_ROOT, "hb", "hb01.HOP"))
    group = []
    for name in sorted(modc):
        if jsp_stem(name) == "hb01_hub_all_ext":
            group.extend(modc[name])
    want = basec.get("hb01_hub_all_ext0")
    ok = bool(want) and group == want
    print(f"  [{'ok' if ok else 'FAIL'}] JSP split-link: mod clumps give {len(group)} "
          f"geometries, retail {len(want) if want else 0} - "
          f"{'element-wise equal' if ok else 'MISMATCH'}")
    bad += 0 if ok else 1

    # Phase 3 item 1, the geometry decoders. The mod's native payload keeps a
    # 40-byte stub Struct the GC decoder never reads; on this model (no UV seams)
    # its numVertices / numTriangles equal retail's and both decodes land on them.
    # Only numTriangles is an oracle in general - see geom_verb.
    decoded = {}
    for side, root in (("mod", MOD_ROOT), ("retail", GAME_ROOT)):
        with open(os.path.join(root, "b1", "b101.HOP"), "rb") as fh:
            d = fh.read()
        buf = next((payload(d, off, size) for t, n, off, size in parse_entries(d)
                    if t == "MODL" and n == "newscaster_bind.dff"), None)
        got = []
        for g in geometry_list(buf or b""):
            v, why = geometry_vertices(buf, g)
            decoded.setdefault(side, []).append(v)
            got.append(why or (len(set(v["verts"])), len(v["tris"])))
        ok = got == [(12, 10), (29, 27)]
        print(f"  [{'ok' if ok else 'FAIL'}] geometry decode, {side} newscaster_bind: "
              f"(distinct verts, tris) {got} - want the stub's [(12, 10), (29, 27)]")
        bad += 0 if ok else 1

    # Measured 2026-09-24: this pair is the same geometry bit for bit. The nudged
    # copy proves the comparator can say otherwise - an always-[] one passes the first.
    pairs = list(zip(decoded.get("mod") or [], decoded.get("retail") or []))
    diffs = [geometry_diff(m, r) for m, r in pairs if m and r]
    nudged = None
    if pairs and pairs[0][0]:
        m = pairs[0][0]
        v0 = m["verts"][0]
        moved = ((v0[0][0] + 0.5,) + v0[0][1:],) + v0[1:]
        nudged = geometry_diff({"verts": [moved if v == v0 else v for v in m["verts"]],
                                "tris": m["tris"]}, pairs[0][1])
    ok = diffs == [[], []] and nudged == ["pos"]
    print(f"  [{'ok' if ok else 'FAIL'}] geometry values vs retail: {diffs} "
          f"(want [[], []]); one moved vertex reads {nudged} (want ['pos'])")
    bad += 0 if ok else 1

    # F32 at value level (measured 2026-09-24): the same stem's 296 geometries,
    # decoded from the mod's native clumps in archive order, are retail's bit for
    # bit. A decoder regression reads here as a count of differing geometries.
    def _clump_geoms(path, want):
        with open(path, "rb") as fh:
            d = fh.read()
        out = []
        for t, n, off, size in parse_entries(d):
            buf = payload(d, off, size)
            if t == "JSP " and want(n) and jsp_shape(buf)[0].startswith("jsp-clump"):
                out.extend(geometry_vertices(buf, g)[0] for g in geometry_list(buf))
        return out

    mg = _clump_geoms(os.path.join(MOD_ROOT, "hb", "hb01.HOP"),
                      lambda n: jsp_stem(n) == "hb01_hub_all_ext")
    rg = _clump_geoms(os.path.join(GAME_ROOT, "hb", "hb01.HOP"),
                      lambda n: n == "hb01_hub_all_ext0")
    off_ = sum(1 for m, r in zip(mg, rg) if not m or not r or geometry_diff(m, r))
    ok = len(mg) == len(rg) == 296 and not off_
    print(f"  [{'ok' if ok else 'FAIL'}] JSP split-link at value level: {len(mg)} vs "
          f"{len(rg)} geometries, {off_} differing")
    bad += 0 if ok else 1

    # Refuse, never guess: a primitive other than a strip is not decoded. One
    # position, one strip opcode swapped for 0x90 (GX triangles).
    body = struct.pack(">hhii", 0, 0, 0, 1) + struct.pack(">iBBBB", 32, 9, 12, 2, 0)
    body += struct.pack(">ii", 0, 32)
    dl = bytes([0x90, 0, 3, 0, 0, 0]).ljust(32, b"\0") + bytes(12).ljust(32, b"\0")
    nat = struct.pack("<III", GC_NATIVE, 12 + 8 + 8, len(dl)) + body + dl
    struct_sec = struct.pack("<III", RW_STRUCT, len(nat), RW_VERSION_GC) + nat
    fake = (struct.pack("<III", RW_PLATFORM_050E, 20, RW_VERSION_GC)
            + struct.pack("<IIIII", 1, 1, 3, 3, 0)
            + struct.pack("<III", RW_NATIVE_DATA_PLG, len(struct_sec), RW_VERSION_GC)
            + struct_sec)
    got = gc_native_vertices(fake, {"binmesh": 0, "native": 32, "struct": None})
    ok = got == (None, "display list does not parse")
    print(f"  [{'ok' if ok else 'FAIL'}] geometry refusal on a 0x90 list: {got}")
    bad += 0 if ok else 1

    # Phase 3 item 1.1 (F49-F51): the payload beyond geometry, on the same archive.
    # king_neptune is weighted (4 per vertex), newscaster rigid on one bone.
    def _b101_modl(root, name):
        with open(os.path.join(root, "b1", "b101.HOP"), "rb") as fh:
            d = fh.read()
        return next((payload(d, off, size) for t, n, off, size in parse_entries(d)
                     if t == "MODL" and n == name), None) or b""

    for name, want in (("king_neptune_bind.dff", [[]]), ("newscaster_bind.dff", [[], []])):
        mb, rb = _b101_modl(MOD_ROOT, name), _b101_modl(GAME_ROOT, name)
        got, shape = [], []
        for i, (mg, rg) in enumerate(zip(geometry_list(mb), geometry_list(rb))):
            gk, why = gc_skin(skin_body(mb, i), stub_vertices(mb, i))
            rk, rwhy = rw_skin(skin_body(rb, i), stub_vertices(rb, i))
            if gk is None or rk is None:
                got.append(why or rwhy)
                continue
            shape.append((gk["nb"], gk["nu"], gk["mw"]))
            got.append(skin_diff(gk, geometry_vertices(mb, mg)[0],
                                 rk, geometry_vertices(rb, rg)[0]))
        nudged = None
        if name.startswith("king") and got == want:
            gk = gc_skin(skin_body(mb, 0), stub_vertices(mb, 0))[0]
            gk["w"] = bytes([gk["w"][0] ^ 1]) + gk["w"][1:]
            nudged = skin_diff(gk, geometry_vertices(mb, geometry_list(mb)[0])[0],
                               rw_skin(skin_body(rb, 0), stub_vertices(rb, 0))[0],
                               geometry_vertices(rb, geometry_list(rb)[0])[0])
        ok = got == want and (nudged == ["vertex"] if name.startswith("king") else True)
        print(f"  [{'ok' if ok else 'FAIL'}] skin vs retail, {name}: {got} (want {want}); "
              f"bones/used/max {shape}" + (f"; one weight nudged reads {nudged}"
                                           if name.startswith("king") else ""))
        bad += 0 if ok else 1

    # Two weight rows read from retail's king_neptune, and the mod's bytes for them.
    got = [skin_quant(w).hex() for w in ((0.5013794302940369, 0.49862056970596313, 0.0, 0.0),
                                         (0.4556354284286499, 0.45562365651130676,
                                          0.08874089270830154, 0.0))]
    ok = got == ["413f0000", "3b3a0b00"]
    print(f"  [{'ok' if ok else 'FAIL'}] skin weight quantization: {got} "
          f"(want ['413f0000', '3b3a0b00'])")
    bad += 0 if ok else 1

    fm = rw_frames(_b101_modl(MOD_ROOT, "king_neptune_bind.dff"))
    fr = rw_frames(_b101_modl(GAME_ROOT, "king_neptune_bind.dff"))
    moved = None
    if len(fm) > 3:
        moved = list(fm)
        moved[3] = (moved[3][0], 0 if moved[3][1] != 0 else 1, moved[3][2])
        moved = frame_tree_verdict(moved, fr)
    got = frame_tree_verdict(fm, fr)
    ok = got == "sibling order" and moved == "differs"
    print(f"  [{'ok' if ok else 'FAIL'}] frame tree, king_neptune_bind: {got!r} "
          f"(want 'sibling order'); one frame reparented reads {moved!r} (want 'differs')")
    bad += 0 if ok else 1

    # Phase 3 item 1.2: the same stem's clump sections, the mod's three parts rebased
    # onto retail's one clump. The nudged name sits in part 1, so it reads alone only
    # if part 1's geometry 0 really pairs with retail's geometry 135.
    def _stem_clumps(root, want):
        with open(os.path.join(root, "hb", "hb01.HOP"), "rb") as fh:
            d = fh.read()
        out = []
        for t, n, off, size in parse_entries(d):
            buf = payload(d, off, size)
            if t == "JSP " and want(n) and jsp_shape(buf)[0].startswith("jsp-clump"):
                out.append(buf)
        return out

    parts = _stem_clumps(MOD_ROOT, lambda n: jsp_stem(n) == "hb01_hub_all_ext")
    rclump = (_stem_clumps(GAME_ROOT, lambda n: n == "hb01_hub_all_ext0") or [b""])[0]
    got = Counter(jsp_sections(parts, rclump)) if len(parts) == 3 else Counter()
    nudged = None
    if len(parts) == 3:
        nm = next(b for p, b in rw_paths(parts[1]) if p[-2:][0][0] == RW_TEXTURE
                  and p[-1][0] == 0x02).split(b"\0")[0]
        moved = parts[1].replace(nm + b"\0", nm[:-1] + bytes([nm[-1] ^ 1]) + b"\0", 1)
        nudged = Counter(jsp_sections([parts[0], moved, parts[2]], rclump))
        nudged = nudged[("texture name", "differs")]
    ok = (got[("texture name", "equal")] == 572 and not got[("texture name", "differs")]
          and got[("atomic struct", "equal (geometry index rebased)")] == 296
          and nudged == 1)
    print(f"  [{'ok' if ok else 'FAIL'}] JSP sections, hb01_hub_all_ext: texture names "
          f"{got[('texture name', 'equal')]} equal (want 572: name and mask of 286), atomics "
          f"{got[('atomic struct', 'equal (geometry index rebased)')]} (want 296); one name "
          f"nudged in part 1 reads {nudged} differing (want 1)")
    bad += 0 if ok else 1

    # Phase 3 item 1.3, the re-encoder. Its section tree must give back every byte
    # it reads before any change to it can be trusted: what it does not rebuild is
    # passed through by this path.
    trees = [_b101_modl(MOD_ROOT, "newscaster_bind.dff"),
             _b101_modl(MOD_ROOT, "king_neptune_bind.dff")] + parts
    got = [rw_pack(rw_tree(b)) == b for b in trees]
    ok = len(got) == 5 and all(got)
    print(f"  [{'ok' if ok else 'FAIL'}] RW section tree round trip: {sum(got)} of "
          f"{len(got)} payloads byte-identical (want 5 of 5: 2 MODL, 3 JSP parts)")
    bad += 0 if ok else 1

    # The re-encoded newscaster against both answer keys: its own source (the values
    # must survive) and retail (header, sphere and winding, which the set comparison
    # of geometry_diff cannot see - a flipped strip parity would pass it).
    mb, rb = _b101_modl(MOD_ROOT, "newscaster_bind.dff"), _b101_modl(GAME_ROOT, "newscaster_bind.dff")
    new, why = reencode_clump(mb)
    got = []
    if new is not None:
        for sg, ng, rg in zip(geometry_list(mb), geometry_list(new), geometry_list(rb)):
            s, _w = gc_native_vertices(mb, sg)
            n, nwhy = rw_generic_vertices(new, ng)
            r, _x = rw_generic_vertices(rb, rg)
            got.append(nwhy or (geometry_diff(n, s), geometry_diff(n, r),
                                rw_geometry_header(new, ng) == rw_geometry_header(rb, rg),
                                solid_windings(n["tris"]) == solid_windings(r["tris"])))
        native_left = any(t == RW_NATIVE_DATA_PLG for _d, t, _l, _o, _p in rw_sections(new))
    ok = new is not None and got == [([], [], True, True)] * 2 and not native_left
    print(f"  [{'ok' if ok else 'FAIL'}] re-encode, newscaster_bind: {why or got} - want per "
          f"geometry ([] vs source, [] vs retail, header == retail, winding == retail), "
          f"no NativeData left")
    bad += 0 if ok else 1

    # The skin, re-encoded per vertex (F49-F50), read back as a generic skin and set
    # against its own GameCube source through skin_diff - the same test that found
    # every twinned native skin equal to retail's, so passing it here is equality
    # with retail by the same measure.
    for name, want in (("king_neptune_bind.dff", [[]]), ("newscaster_bind.dff", [[], []])):
        mb = _b101_modl(MOD_ROOT, name)
        new, why = reencode_clump(mb)
        got, nudged = [], None
        for i, (sg, ng) in enumerate(zip(geometry_list(mb), geometry_list(new or b""))):
            gk, _w = gc_skin(skin_body(mb, i), stub_vertices(mb, i))
            s, _x = gc_native_vertices(mb, sg)
            nk, nwhy = rw_skin(skin_body(new, i), stub_vertices(new, i))
            n, _y = rw_generic_vertices(new, ng)
            got.append(nwhy or skin_diff(gk, s, nk, n))
            if nk and gk["mw"] > 1 and nudged is None:
                w = list(nk["w"])
                w[0] = (w[0][1], w[0][0]) + w[0][2:] if w[0][0] != w[0][1] else (1.0, 0, 0, 0)
                nudged = skin_diff(gk, s, dict(nk, w=w), n)
        ok = got == want and (nudged == ["vertex"] if name.startswith("king") else True)
        print(f"  [{'ok' if ok else 'FAIL'}] re-encoded skin, {name}: {why or got} vs its "
              f"source (want {want})" + (f"; one weight swapped reads {nudged} (want "
                                         f"['vertex'])" if name.startswith("king") else ""))
        bad += 0 if ok else 1

    # The whole payload, section by section, against retail: the re-encode may change
    # only what F52 says it must - NativeData gone, Right-To-Render 2 under MatEffects
    # - and every other verdict must read as it did for the source.
    def _modl(root, rel, name):
        with open(os.path.join(root, *rel.split("/")), "rb") as fh:
            d = fh.read()
        return next((payload(d, off, size) for t, n, off, size in parse_entries(d)
                     if t == "MODL" and n == name), None) or b""

    mb = _modl(MOD_ROOT, "b1/b103.HOP", "robot_chuck_bind.dff")
    rb = _modl(GAME_ROOT, "b2/b201.HOP", "robot_chuck_bind.dff")   # its twin_rel
    new, why = reencode_clump(mb)

    def _secs(buf):
        d = [(None, *geometry_vertices(buf, g)) for g in geometry_list(buf)]
        r = [(None, *geometry_vertices(rb, g)) for g in geometry_list(rb)]
        return Counter(modl_sections(buf, rb, d, r))

    before, after = _secs(mb), (_secs(new) if new else Counter())
    gone, came = sorted((before - after).elements()), sorted((after - before).elements())
    rtr = ("atomic skin type (mod vs retail)", "2 vs 2 (MatEffects)")
    ok = (new is not None and after[rtr] >= 1 and set(came) == {rtr}
          and set(gone) == {("atomic skin type (mod vs retail)", "1 vs 2 (MatEffects)"),
                            ("only in mod", "Clump/GeomList/Geometry/Ext/NativeData")}
          and after[("skin", "matches retail")] == before[("skin", "matches retail")] >= 1)
    print(f"  [{'ok' if ok else 'FAIL'}] re-encoded sections, robot_chuck_bind vs retail: "
          f"{why or ''}gone {sorted(set(gone))}, new {sorted(set(came))} - want only NativeData "
          f"gone and Right-To-Render 1 -> 2 under MatEffects; skin still matches retail")
    bad += 0 if ok else 1

    # A level: the stem's three clump parts, each its own asset, re-encoded and set
    # against retail's one clump - geometry by geometry (values, header, winding) and
    # section by section, where only NativeData may leave (F53-F54).
    news = [reencode_clump(p) for p in parts]
    whys = [w for _n, w in news if w]
    newp = [n for n, _w in news if n]
    geo = Counter()
    if len(newp) == 3:
        ng = [(b, g) for b in newp for g in geometry_list(b)]
        for (b, g), rg in zip(ng, geometry_list(rclump)):
            n, nwhy = rw_generic_vertices(b, g)
            r, _x = rw_generic_vertices(rclump, rg)
            geo[nwhy or (not geometry_diff(n, r)
                         and rw_geometry_header(b, g) == rw_geometry_header(rclump, rg)
                         and solid_windings(n["tris"]) == solid_windings(r["tris"]))] += 1
    before = Counter(jsp_sections(parts, rclump)) if len(parts) == 3 else Counter()
    after = Counter(jsp_sections(newp, rclump)) if len(newp) == 3 else Counter()
    gone, came = set((before - after).elements()), set((after - before).elements())
    ok = (not whys and geo == Counter({True: 296}) and not came
          and gone == {("only in mod", "Clump/GeomList/Geometry/Ext/NativeData")})
    print(f"  [{'ok' if ok else 'FAIL'}] re-encoded level, hb01_hub_all_ext: {whys or ''}"
          f"geometries equal to retail (values, header, winding) {dict(geo)} (want 296); "
          f"sections gone {sorted(gone)}, new {sorted(came)} - want only NativeData gone")
    bad += 0 if ok else 1

    # A native stub with no display lists carries nothing but retail's header; written
    # empty (0 vertices) the Xbox refuses its whole clump - gl03 lost pier0's 104
    # atomics and faulted in collision, db05 read a NULL clump (the run, 2026-09-26).
    # It leaves as its retail twin's geometry, found by atomIndex; with no twin, refused.
    def _gl03(root):
        with open(os.path.join(root, "gl", "gl03.HOP"), "rb") as fh:
            d = fh.read()
        return [b for t, _n, o, s in parse_entries(d)
                if t == "JSP " and jsp_shape(b := payload(d, o, s))[0].startswith("jsp-clump")]
    gparts, grparts = _gl03(MOD_ROOT), _gl03(GAME_ROOT)
    gnew, gwhy = reencode_clump(gparts[0], stub_twins(gparts, grparts)[0])
    bare, bwhy = reencode_clump(gparts[0])
    ok, geo = False, None
    if gnew:
        (nb, ng), (rb, rg) = clump_atomics([gnew])[49], clump_atomics(grparts)[49]
        n, r = rw_generic_vertices(nb, ng)[0], rw_generic_vertices(rb, rg)[0]
        geo = geometry_diff(n, r) if n and r else "does not decode"
        ok = (geo == [] and len(n["verts"]) == 3 and binmesh_indices(nb, ng) == [0, 1, 2]
              and rw_geometry_header(nb, ng) == rw_geometry_header(rb, rg)
              and bare is None and "display lists" in (bwhy or ""))
    print(f"  [{'ok' if ok else 'FAIL'}] empty native stub, gl03 pier0 atomic 49: {gwhy or ''}"
          f"vs retail's twin {geo} (want []), 3 vertices, strip [0, 1, 2]; without a twin: "
          f"{bwhy or 'written'} (want refused)")
    bad += 0 if ok else 1

    # Phase 3 item 3 (F58): a collision triangle is a window of its atomic's BinMesh
    # index list expanded to positions (the decomp's xJSP_MultiStreamRead); the GC
    # table ships that expansion as 0xBEEF03 - retail's clump's, atomics reversed.
    def _b101_jsp(root, cls):
        with open(os.path.join(root, "b1", "b101.HOP"), "rb") as fh:
            d = fh.read()
        return [payload(d, o, s) for t, _n, o, s in parse_entries(d)
                if t == "JSP " and jsp_shape(payload(d, o, s))[0].startswith(cls)]
    mcoll, rcoll = _b101_jsp(MOD_ROOT, "jsp-coll"), _b101_jsp(GAME_ROOT, "jsp-coll")
    bparts, rparts = _b101_jsp(MOD_ROOT, "jsp-clump"), _b101_jsp(GAME_ROOT, "jsp-clump")
    c = jsp_coll(mcoll[0]) if mcoll else None
    r = jsp_coll(rcoll[0]) if rcoll else None
    ok, got, near = False, 0, 0
    if c and r:
        rs = clump_strips(rparts)
        want = coll_resolve(r["tris"], rs)
        src = coll_gc_strips(c, bparts)
        got = sum(a == b for a, b in zip(coll_resolve(c["tris"], src), want))
        moved = [(a, m + (k == 0), f, p, x) for k, (a, m, f, p, x) in enumerate(c["tris"])]
        near = sum(a == b for a, b in zip(coll_resolve(moved, src), want))
        ok = (c["be"] and not r["be"] and len(want) == 8657 and got == 8657 and near == 8656
              and c["strip"] == [p for s in reversed(rs) for p in s])
    print(f"  [{'ok' if ok else 'FAIL'}] JSP collision semantics, b101: {got} of the GC "
          f"table's triangles, read through 0xBEEF03, are retail's read through retail's "
          f"clump (want 8657); one meshVertIndex nudged reads {near} (want 8656)")
    bad += 0 if ok else 1

    # F59: the table re-pointed at the re-encoded clump and written as retail's (LE,
    # CCOL, no 0xBEEF03). Its source indices unchanged and retail's section version
    # word in place of the mod's (F24's word, kept as the mod has it), it is retail's
    # table byte for byte - the writer is retail's format; remapped, every triangle
    # reads its source.
    ok, as_is, back, how = False, None, 0, {}
    if c and r:
        same = jsp_coll_xbox(dict(c, vers=r["vers"]), c["tris"]) == rcoll[0]
        news = [reencode_clump(p)[0] for p in bparts]
        out, info, why = collision_to_xbox(mcoll[0], bparts, news)
        x = jsp_coll(out) if out else None
        if x:
            src = coll_gc_strips(c, bparts)
            want = coll_resolve(c["tris"], src)
            as_is = info["as-is"]
            back = sum(a == b for a, b in zip(coll_resolve(x["tris"], clump_strips(news)), want))
            how = dict(info["how"])
            ok = (same and not x["be"] and x["strip"] is None and back == 8657
                  and as_is < 8657 and x["nodes"] == c["nodes"]
                  and [(a, f & ~2, p, i) for a, _m, f, p, i in x["tris"]]
                  == [(a, f & ~2, p, i) for a, _m, f, p, i in c["tris"]])
        print(f"  [{'ok' if ok else 'FAIL'}] collision to Xbox, b101: {why or ''}unremapped "
              f"(retail's version word) = retail's bytes {same}; the GC indices read {as_is} on the re-encoded clump, "
              f"remapped {back} (want 8657) {how}; tree, atoms, matIndex kept")
    else:
        print("  [FAIL] collision to Xbox, b101: no fixture")
    bad += 0 if ok else 1

    # Phase 3 item 2 (F60): a CSN is a header area, then its data and its time chunks
    # on the 0x800 grid; re-laid out from its own parts it is its own bytes, on either
    # platform - so the offsets, sizes and buffer maxima are a function of the parts.
    def _csns(root, rel):
        with open(os.path.join(root, rel), "rb") as fh:
            d = fh.read()
        return {e["name"]: payload(d, e["off"], e["size"]) for e in parse_ahdr(d)
                if e["type"] == "CSN "}
    mcsn, rcsn = _csns(MOD_ROOT, "b1/b101.HOP"), _csns(GAME_ROOT, "b1/b101.HOP")
    ms, rs_ = mcsn.get("b1_ending"), rcsn.get("b1_ending")
    ok = bool(ms and rs_) and all(csn_build(csn_parse(b), e) == b for b, e in ((ms, ">"), (rs_, "<")))
    print(f"  [{'ok' if ok else 'FAIL'}] CSN layout round trip, b101 b1_ending: GC and Xbox "
          f"re-laid out from their parts = their own bytes")
    bad += 0 if ok else 1

    # F61: every part converts by the width of its fields. On gy01's cin_slick the
    # data entries (17 RW models, LE on both, and a JDelta model) and the visibility
    # table are retail's bytes; each Anim item reads in its new order as the source
    # read in its own (xCutsceneAnimHdr + SKB1, IP's AssetANIM_V1).
    mcsn, rcsn = _csns(MOD_ROOT, "gy/gy01.HOP"), _csns(GAME_ROOT, "gy/gy01.HOP")
    ok, why, nd, na = False, "no fixture", 0, 0
    if "cin_slick" in mcsn and "cin_slick" in rcsn:
        src = csn_parse(mcsn["cin_slick"])
        parts, why = csn_parts_xbox(src)
        out = csn_build(parts, "<") if parts else None
        if out:
            x, r = csn_parse(out), csn_parse(rcsn["cin_slick"])
            rd = {(t, a): b for t, a, _c, _f, b in r["data"]}
            nd = sum(rd.get((t, a)) == b for t, a, _c, _f, b in x["data"] if b)
            fields = lambda b, e: (struct.unpack_from(e + "I3fI", b, 0), struct.unpack_from(e + "IHHI3f", b, 20))
            pairs = [(s[3], o[3]) for (_s, si), (_o, oi) in zip(src["chunks"], x["chunks"])
                     for s, o in zip(si, oi) if s[0] == CSN_ANIM]
            na = sum(fields(s, ">") == fields(o, "<") for s, o in pairs)
            ok = (x["e"] == "<" and nd == 18 == sum(1 for d in src["data"] if d[4])
                  and x["vis"] == r["vis"] and x["brk"] == r["brk"] and na == len(pairs) > 0)
    print(f"  [{'ok' if ok else 'FAIL'}] CSN parts to Xbox, gy01 cin_slick: {why or ''}"
          f"{nd} of 18 data entries = retail's bytes; visibility and breaks = retail's; "
          f"{na} Anim items read as the source")
    bad += 0 if ok else 1

    # F63: a cutscene's Sound items are its own SNDS payload, cut in order - DSP on
    # GC, PCM16 on Xbox, which is retail's rule (the chunk stream is a prefix of the
    # SNDS). So the Xbox stream is the SNDS's PCM cut at the DSP offsets x 7/2, each
    # item 32-aligned in its chunk as on both platforms, and it plays retail's audio.
    ok, why, db = False, "no fixture", None
    if "cin_slick" in mcsn and "cin_slick" in rcsn:
        with open(os.path.join(MOD_ROOT, "gy", "gy01.HOP"), "rb") as fh:
            gd = fh.read()
        out, why = csn_to_xbox(mcsn["cin_slick"], lambda sid: cutscene_sound(gd, sid))
        if out:
            sid, stream, aligned = csn_sound_stream(csn_parse(out))
            _body, pcm = cutscene_sound(gd, sid)
            _rid, rstream, _ra = csn_sound_stream(csn_parse(rcsn["cin_slick"]))
            n = min(len(stream), len(rstream)) // 2
            db = snr_db(struct.unpack(f"<{n}h", stream[:2 * n]), struct.unpack(f"<{n}h", rstream[:2 * n]))
            ok = (len(stream) > 0 and pcm.startswith(stream) and aligned
                  and len(stream) == min(len(pcm), csn_sound_stream(csn_parse(mcsn["cin_slick"]))[1].__len__() * 7 // 2)
                  and db >= 20)
    print(f"  [{'ok' if ok else 'FAIL'}] CSN sound to Xbox, gy01 cin_slick: {why or ''}the chunk "
          f"stream is a prefix of the SNDS's PCM, 32-aligned; vs retail's stream "
          f"{db if db is None else round(db, 1)} dB (want >= 20)")
    bad += 0 if ok else 1

    # F72: a converted cutscene is on retail's chunk grid (36,864 samples a chunk), or its
    # sound pauses at every chunk on Xbox. Against the retail twin: the grid to the bit, the
    # same items, the camera frames to the byte, the sound 147,456 then 73,728 a chunk; against
    # the source, every track evaluated as the engine does: Anim within its quantization,
    # JDelta and camera exact (where the source's own chunk brackets the time).
    ok, why, got = False, "no fixture", None
    if "cin_slick" in mcsn and "cin_slick" in rcsn:
        with open(os.path.join(MOD_ROOT, "gy", "gy01.HOP"), "rb") as fh:
            gd = fh.read()
        out, why = csn_to_xbox(mcsn["cin_slick"], lambda sid: cutscene_sound(gd, sid))
        if out:
            o, r = csn_parse(out), csn_parse(rcsn["cin_slick"])
            s = csn_parts_xbox(csn_parse(mcsn["cin_slick"]))[0]
            items = lambda c: [sorted(Counter((t, a) for t, a, _g, _x in its).items()) for _r, its in c["chunks"]]
            kind = lambda c, k: [[x for t, _a, _g, x in its if t == k] for _r, its in c["chunks"]]
            snd = [[len(x) for x in ch] for ch in kind(o, CSN_SOUND)]
            end = struct.unpack_from("<f", o["chunks"][-1][0], 4)[0]
            got = csn_sample_diff(o, s, end)
            ok = ([c[0][:8] for c in o["chunks"]] == [c[0][:8] for c in r["chunks"]] == [c[0][:8] for c in r["chunks"]]
                  and len(o["chunks"]) == 24 and items(o) == items(r)
                  and kind(o, CSN_CAMERA) == kind(r, CSN_CAMERA)
                  and snd[:-1] == [[147456]] + [[73728]] * 22 and snd[-1][0] <= 73728
                  and got[0] <= 3e-4 and got[1] <= 1.5 and got[2] <= 1e-6 and got[3] == 0)
    print(f"  [{'ok' if ok else 'FAIL'}] CSN on retail's grid, gy01 cin_slick: {why or ''}24 chunks, "
          f"bounds, items, cameras = retail's; vs source (quat, tran steps, JDelta, camera): "
          f"{got and tuple(round(v, 6) for v in got[:4])}")
    bad += 0 if ok else 1

    # F64: CTOC is a count, then each cutscene's header area (its first headerSize
    # bytes) - on GC and on Xbox alike; so the Xbox table is the converted CSN's.
    ok = False
    if "cin_slick" in mcsn and out:
        ctoc = [payload(gd, e["off"], e["size"]) for e in parse_ahdr(gd) if e["type"] == "CTOC"]
        heads = lambda b: b[:struct.unpack_from("<I" if b[:4] == b"CTSN" else ">I", b, 28)[0]]
        src_rule = ctoc and ctoc[0] == struct.pack(">I", 1) + heads(mcsn["cin_slick"])
        got, why = ctoc_to_xbox(ctoc[0], {struct.unpack_from("<I", out, 4)[0]: out}) if ctoc else (None, "")
        ok = bool(src_rule and got == struct.pack("<I", 1) + heads(out)
                  and ctoc_to_xbox(got, {})[0] is None)
    print(f"  [{'ok' if ok else 'FAIL'}] CTOC to Xbox, gy01: the GC table is its CSN's header "
          f"area; the Xbox one is the converted CSN's, little-endian")
    bad += 0 if ok else 1

    # F65: retail describes a cutscene's sound as an SNDS row - nCIN is 0 in all 63 of
    # its tables - after the other SNDS rows, in the GC CIN order. b1/b101: GC
    # 26 SND + 60 SNDS + 4 CIN is retail's 26 + 64 + 0, row id for row id.
    def _sndi(root):
        with open(os.path.join(root, "b1", "b101.HOP"), "rb") as fh:
            d = fh.read()
        return next(payload(d, e["off"], e["size"]) for e in parse_ahdr(d) if e["type"] == "SNDI")
    ids = lambda t: [struct.unpack_from("<I", r, 24)[0] for r in t[4]]
    got = sndi_layout(build_xbox_sndi(_sndi(MOD_ROOT), lambda _sid: XBOX_PCM))
    want = sndi_layout(_sndi(GAME_ROOT))
    ok = bool(got and want) and got[1:4] == want[1:4] == (26, 64, 0) and ids(got) == ids(want)
    print(f"  [{'ok' if ok else 'FAIL'}] SNDI cutscene rows as SNDS, b101: counts "
          f"{got[1:4] if got else None} (retail {want[1:4] if want else None}), row ids in retail's order")
    bad += 0 if ok else 1

    # Phase 5 (PLAN P7): the merged tree is retail with the mod laid over it, as the mod
    # lies over the GameCube disc - converted archives from out/, the mod's sb.ini, and
    # everything the mod does not ship left retail's; its Bink video and mn-pal/ are
    # excluded with a reason, never dropped silently. Read-only: paths, not bytes.
    plan, excluded = package_plan()
    src = lambda rel: plan.get(rel, (None,))[0]
    why = dict(excluded)
    ok = (src("plat.HIP") == src("b2/b201.HOP") == src("fmv/Intro.xmv") == "retail"
          and src("default.xbe") == "patched" and src("sb.ini") == "mod" and src("boot.HIP") == src("b1/b101.HOP") == "converted"
          and "fmv/tak.bik" in why and "mn-pal/mnu3.HIP" in why and "CLAUDE.md" in why
          and not any(r.startswith("mn-pal/") or r.endswith(".bik") for r in plan))
    print(f"  [{'ok' if ok else 'FAIL'}] package plan: {len(plan)} files "
          f"({dict(Counter(s for s, _ in plan.values()))}), {len(excluded)} excluded")
    bad += 0 if ok else 1
    # Item 4b: with --xmv DIR, each .bik's XMV port ships in its place, under retail's
    # spelling when retail has the movie; one port missing refuses the whole plan.
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        bink = [rel for rel, _ in excluded if rel.endswith(".bik")]
        for rel in bink:
            dst = os.path.join(tmp, *xmv_rel(rel, plan).split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            open(dst, "wb").close()
        xplan, xexcl = package_plan(tmp)
        xwhy = dict(xexcl)
        ok = (xplan["fmv/thqlogo.xmv"][0] == xplan["fmv/tak.xmv"][0] == "xmv"
              and xplan["fmv/Intro.xmv"][0] == "retail" and "fmv/THQLogo.xmv" not in xplan
              and sum(s == "xmv" for s, _ in xplan.values()) == len(bink) == 10
              and len(xplan) == len(plan) + 3 and "XMV port" in xwhy["fmv/THQLogo.bik"])
        os.remove(os.path.join(tmp, "fmv", "tak.xmv"))
        try:
            package_plan(tmp)
            ok = False
        except ValueError:
            pass
    print(f"  [{'ok' if ok else 'FAIL'}] package plan --xmv: {len(bink)} ports replace retail's "
          f"or join it ({len(xplan)} files); one missing refuses")
    bad += 0 if ok else 1
    bad += selftest_tool_failures()
    bad += selftest_powerup_links()
    bad += selftest_deluxe_123()
    # F92: only the existing gold card row changes in the packaged archive.
    with open(os.path.join(OUTDIR, "boot.HIP"), "rb") as fh:
        boot = fh.read()
    patched = boot_card_cull(boot)
    changes = [i for i, (a, b) in enumerate(zip(boot, patched)) if a != b]
    ok = (len(boot) == len(patched) and len(changes) == 1
          and boot[changes[0]] == 0x42 and patched[changes[0]] == 0x62
          and patched[changes[0]-8:changes[0]+4] == bytes.fromhex("16a9fbd2 ffffffff 62009900"))
    try:
        boot_card_cull(patched)
        ok = False
    except ValueError:
        pass
    print(f"  [{'ok' if ok else 'FAIL'}] F92 GL03 gold card: package changes only CullMode")
    bad += not ok
    # F69, F70: the package's xbe is retail's with XAPI's media check made a jmp (or it leaves
    # for the dashboard on any disc nothing authenticates) and zUIFont's SetText/Visible
    # reading its text id as the param's bits, as the GameCube does (or every SetText blanks).
    with open(os.path.join(GAME_ROOT, "default.xbe"), "rb") as fh:
        raw = fh.read()
    bad += selftest_xefu(raw)
    got = _xbe_f93(raw)
    # F93: use the executable read back from the physical Xbox as the reference.
    ok = hashlib.sha256(got).hexdigest() == "f41c611a0ff895ffcd8f6394f503b17f473c3dc21f17f364e1dbb1271a92d989"
    print(f"  [{'ok' if ok else 'FAIL'}] F93 input before relocation matches hardware-tested XBE")
    bad += not ok
    diff = [i for i in range(len(raw)) if raw[i] != got[i]] if len(got) == len(raw) else None
    cave = [i for i in range(0xA24, 0x1000) if got[i]]
    want = [0x108, 0x109, *cave, *range(0x8B47, 0x8B5F), *range(0x91A9, 0x91B0), *range(0x3744B, 0x37451),
            0x10674D, *range(0x10674F, 0x106754), 0x1067A6, *range(0x1067A8, 0x1067AD), 0x1A747A,
            *range(0xF4380, 0xF4387), *range(0xF4670, 0xF4678), *range(0x16359C, 0x1635A1), *range(0x100E35, 0x100E3A),
            *range(0x2291, 0x2295), 0x16325D, 0x16325E, *range(0x266990, 0x266993),
            *range(0x130057, 0x13005D), *range(0x130071, 0x130076), *range(0xB5C66, 0xB5C6E), *range(0x9B983, 0x9B98B),
            *range(0x1B5EF, 0x1B5F5), *range(0x3E230, 0x3E267), *range(0x1065F0, 0x1065F4),
            *range(0xF8E59, 0xF8E5D)]
    ok = (diff == sorted(want) and (raw[0x1A747A], got[0x1A747A]) == (0x7D, 0xEB)
          and got[0x10674D:0x106754] == got[0x1067A6:0x1067AD] == bytes.fromhex("8b009090909090"))
    try:
        xbe_patch(got)
        ok = False
    except ValueError:
        pass
    print(f"  [{'ok' if ok else 'FAIL'}] xbe patch: {len(diff or ())} bytes - media check 7D -> EB, "
          f"zUIFont SetText/Visible fld+_ftol2 -> mov, the GivePowerUp cave, the sound-mode set; a patched xbe "
          f"refuses a second patch")
    bad += 0 if ok else 1
    # F73: both GivePowerUp stores (the player's callback and 0x18D40's) call the cave, which
    # the loader maps (SizeOfHeaders covers it); its table is XBE_POKES, and every .text byte
    # it writes held what the GameCube counterpart was measured against.
    soh, = struct.unpack_from("<I", got, 0x108)
    calls = [(0x191A9, 2), (0x4744B, 1)]            # (VA of the store, nops after the call)
    table = [struct.unpack_from("<iII", got, a) for a in range(XBE_CAVE_TABLE - 0x10000, 0x1000, 12)]
    table = table[:[va for _i, va, _b in table].index(0)]
    ok = (all(got[va - 0x10000] == 0xE8 and got[va - 0x10000 + 5:va - 0x10000 + 5 + n] == b"\x90" * n
              and va + 5 + struct.unpack_from("<i", got, va - 0x10000 + 1)[0] == 0x10000 + XBE_CAVE_AT
              for va, n in calls)
          and soh >= XBE_CAVE_TABLE - 0x10000 + 12 * len(table) + 12
          and got[XBE_CAVE_AT:XBE_CAVE_AT + len(XBE_CAVE)] == XBE_CAVE
          and table == [(i, va, new) for i, va, _old, new, _w in XBE_POKES]
          and all(old is None or raw[va - 0x10000] == old for _i, va, old, _n, _w in XBE_POKES))
    print(f"  [{'ok' if ok else 'FAIL'}] xbe GivePowerUp cave: {len(table)} GameCube pokes as their "
          f"Xbox writes ({len({p[0] for p in XBE_POKES})} indices), the rest ignored; headers "
          f"{soh:#x} B")
    bad += 0 if ok else 1
    # F74: ZDSP_doCommand's jump table sends SNDMOD_SET (5) to the case patched and
    # SNDMOD_GET (4) to the case it ends in; the patched case stores *indata as the GameCube.
    ok = (struct.unpack_from("<2I", raw, 0x18C8C - 0x10000 + 16) == (0x18B37, 0x18B47)
          and got[0x8B47:0x8B53] == bytes.fromhex("8b0683f8017705a3a88e3500"))
    print(f"  [{'ok' if ok else 'FAIL'}] xbe sound mode: SNDMOD_SET stores gSnd.stereo (0 or 1), "
          f"as the GameCube's iSndStereo - the mod's Checkpoint Challenge state")
    bad += 0 if ok else 1
    # F76: the bloom's per-scene strength (0x104380) enters the hook, whose table gives every
    # scene the mod adds its retail world's value - and no other retail scene than DB05 a row.
    at = 0x104380 - 0x10000
    rows = [struct.unpack_from("<4sf", got, a) for a in range(XBE_BLOOM_AT + len(XBE_BLOOM_HOOK), 0x1000, 8)]
    rows = {s[::-1].decode(): round(f, 3) for s, f in rows[:[s for s, _f in rows].index(b"\0" * 4)]}
    new = mod_new_scenes()
    ok = (got[at] == 0xE9 and at + 5 + struct.unpack_from("<i", got, at + 1)[0] == XBE_BLOOM_AT
          and got[at + 5:at + 7] == b"\x90\x90" and raw[at:at + 7] == bytes.fromhex("a1005e2a008b00")
          and got[XBE_BLOOM_AT:XBE_BLOOM_AT + len(XBE_BLOOM_HOOK)] == XBE_BLOOM_HOOK
          and set(rows) == bloom_scenes() == new | {"DB05", "HB01"} and len(new) == 66
          and all(rows[s] == round(bloom_strength(s), 3) for s in rows)
          and (rows["DB07"], rows["DBC2"], rows["JFC1"], rows["EX21"], rows["DB05"], rows["HB01"]) == (0.0, 0.5, 0.3, 0.5, 0.2, 0.2))
    print(f"  [{'ok' if ok else 'FAIL'}] xbe bloom: {len(rows)} scenes (the mod's 66, DB05 and HB01, cut from "
          f"retail) take their world's retail strength (retail's table sends them to 1.0, its maximum)")
    bad += 0 if ok else 1
    # F77: every scene's setup (0x104670 - called by both loaders before setup_entrails and by
    # the menu's load, which never runs it) enters the hook, which empties the entrail table.
    call = lambda va: got[va - 0x10000] == 0xE8 and va + 5 + struct.unpack_from("<i", got, va - 0x10000 + 1)[0]
    at = 0x104670 - 0x10000
    ok = (got[at] == 0xE9 and at + 5 + struct.unpack_from("<i", got, at + 1)[0] == XBE_ENTRAIL_AT
          and got[at + 5:at + 8] == b"\x90\x90\x90" and raw[at:at + 8] == bytes.fromhex("83ec38538b5c2440")
          and got[XBE_ENTRAIL_AT:XBE_ENTRAIL_AT + len(XBE_ENTRAIL_HOOK)] == XBE_ENTRAIL_HOOK
          and call(0x605AC) == call(0x70CD8) == 0x104670
          and (call(0x620F4), call(0x62103), call(0x7017A), call(0x7017F)) == (0x60550, 0x60750) * 2)
    print(f"  [{'ok' if ok else 'FAIL'}] xbe entrails: every scene's setup empties the entrail table, "
          f"or the menu updates the last scene's freed platforms (the quit freeze)")
    bad += 0 if ok else 1
    # F78/F87: a shared sound is no proof of ownership. The SNDI is the bank pointer.
    # Check the load guard, the unload callback, the original free path and the NULL name guard.
    at = 0x17359C - 0x10000
    ok = (call(0x12290) == 0x10DA0
          and got[0xDA0:0xDB0] == bytes.fromhex("8b070b4704740e833d301c38000e7305")
          and got[0xDB0:0xDB8] == bytes.fromhex("e90b25160031c0c3")
          and got[0x16325D:0x16325F] == bytes.fromhex("eb5e")
          and got[0x1632BD:0x1632C0] == bytes.fromhex("5f5ec3")
          and struct.unpack_from("<I", got, 0x266990)[0] == 0x10000 + XBE_BANKDROP_AT
          and got[0xE80:0xE8D] == bytes.fromhex("56578b7c240ca1301c380089c1")
          and got[0xEB9:0xEC9] == bytes.fromhex("c704854805370000000000e9aa231600")
          and got[at] == 0xE9 and at + 5 + struct.unpack_from("<i", got, at + 1)[0] == 0xDB8
          and raw[at:at + 5] == bytes.fromhex("687cd32600")
          and got[XBE_SNDBANK_AT:XBE_SNDBANK_AT + len(XBE_SNDBANK_HOOK)] == XBE_SNDBANK_HOOK
          and got[XBE_BANKDROP_AT:XBE_BANKDROP_AT + len(XBE_BANKDROP)] == XBE_BANKDROP)
    changed = bytearray(raw)
    changed[0x266990] = 1
    try:
        xbe_patch(changed)
        ok = False
    except ValueError:
        pass
    print(f"  [{'ok' if ok else 'FAIL'}] xbe sound banks: no empty or 15th push, "
          "unload each SNDI by pointer and clear its slot")
    bad += 0 if ok else 1
    # F79: ztextbox::load's backdrop lookup (0x110e30 -> xSTFindAsset 0x163a10) enters the hook,
    # which leaves the backdrop texture 0 (zeroed at 0x110e21) when the asset is not there.
    at = 0x110E35 - 0x10000
    ok = (got[at] == 0xE9 and at + 5 + struct.unpack_from("<i", got, at + 1)[0] == XBE_TEXTBOX_AT
          and raw[at - 7:at + 11] == bytes.fromhex("5350e8db2b05008b1083c4088996cc000000")
          and raw[0x110E21 - 0x10000:0x110E27 - 0x10000] == bytes.fromhex("899ecc000000")
          and got[XBE_TEXTBOX_AT:XBE_TEXTBOX_AT + len(XBE_TEXTBOX_HOOK)] == XBE_TEXTBOX_HOOK)
    print(f"  [{'ok' if ok else 'FAIL'}] xbe text box: a missing backdrop stays 0 (F79, fixed in the mod since 1.0.5)")
    bad += 0 if ok else 1
    # F81: zGroupEventCB's pick (random: rand % itemCount at 0x140057; in order: (last + 1) %
    # itemCount at 0x140071) enters the hooks, which skip the divide for a group of 0 items -
    # every use of the pick returns on itemCount 0 first; PowerPC divwu by 0 does not trap.
    jmp_to = lambda va, to: got[va - 0x10000] == 0xE9 and va + 5 + struct.unpack_from(
        "<i", got, va - 0x10000 + 1)[0] == 0x10000 + to
    ok = (jmp_to(0x140057, XBE_GRUP_AT) and jmp_to(0x140071, XBE_GRUP_AT + 15)
          and raw[0x140052 - 0x10000:0x14005D - 0x10000] == bytes.fromhex("a3f41d3100f7f389542418")
          and raw[0x14006E - 0x10000:0x140076 - 0x10000] == bytes.fromhex("4033d2f7f3895718")
          and got[XBE_GRUP_AT:XBE_GRUP_AT + len(XBE_GRUP_HOOK)] == XBE_GRUP_HOOK)
    print(f"  [{'ok' if ok else 'FAIL'}] xbe group pick: a group of 0 items picks nothing instead of "
          f"dividing by 0 (CHEST_RAND_GROUP_R4, exts and gl03)")
    bad += 0 if ok else 1
    # F81: the bosses' hiddenByCutscene loops over the health pickups they looked up by name
    # (Sandy 3 at +0xd58, Patrick 2 at +0x1900) enter the hooks, which skip a slot left NULL.
    ok = (jmp_to(0xC5C66, XBE_BOSS_AT) and jmp_to(0xAB983, XBE_BOSS_AT + 32)
          and raw[0xC5C61 - 0x10000:0xC5C6E - 0x10000] == bytes.fromhex("bb010000008b078b886c010000")
          and raw[0xAB981 - 0x10000:0xAB98B - 0x10000] == bytes.fromhex("33ff8b068b886c010000")
          and got[XBE_BOSS_AT:XBE_BOSS_AT + len(XBE_BOSS_HOOK)] == XBE_BOSS_HOOK
          and struct.unpack_from("<I", got, 0x108)[0] == XBE_HEADERS == 0xF10)
    print(f"  [{'ok' if ok else 'FAIL'}] xbe boss pickups: a health pickup the scene does not have is "
          f"skipped (b102, b202 drop HEALTH_01-03; the GameCube writes near address 0)")
    bad += 0 if ok else 1
    # F86: DELUXE 1.1's main.dol patch, mirrored: the bowl's x0.1 (fmul at 0x2B5EF) enters the hook,
    # skipped while the Bowl flag is set; dampen_velocity's Y (0x4E230) zeroes iff the Floaty flag
    # is 1; both flags are the header bytes the GivePowerUp cave writes for 43487/43488, zero in the file.
    flags = 0x10000 + XBE_FLAGS_AT
    ok = (jmp_to(0x2B5EF, XBE_BOWL_AT) and raw[0x1B5EF:0x1B5F5] == bytes.fromhex("d80df8d52600")
          and got[XBE_BOWL_AT:XBE_BOWL_AT + len(XBE_BOWL_HOOK)] == XBE_BOWL_HOOK
          and got[0x3E230:0x3E238] == bytes.fromhex("803d") + struct.pack("<I", flags) + bytes.fromhex("0175")
          and 0x4E239 + got[0x3E238] == 0x4E26A and raw[0x3E267:0x3E26A] == got[0x3E267:0x3E26A] == bytes.fromhex("897104")
          and got[XBE_FLAGS_AT:XBE_FLAGS_AT + 2] == bytes(2)
          and {(i, va) for i, va, *_ in XBE_POKES} >= {(43487, flags), (43488, flags + 1)})
    print(f"  [{'ok' if ok else 'FAIL'}] xbe 1.1 flags: Free Bubble Bowl Aim and Floaty Bubble Spin read "
          f"the flags GivePowerUp 43488/43487 set, as 1.1's main.dol patch does")
    bad += 0 if ok else 1
    # F86: only Start's second call is filtered. Check the hook's selection criterion
    # against the actual Xbox UI: all eleven increment links come first in their toggle.
    toggles = {}
    for e, b in _entries_of(OUTDIR, "hb/hb00.HIP", ("UIFT", "UI  "))[1]:
        for i in range(b[5]):
            rx, tx, dest = struct.unpack_from("<HHI", b, len(b) - 32 * (b[5] - i))
            if (rx, tx) == (0x3F, 0x0B):
                toggles[e["id"]] = (i, dest)
    ok = (len(toggles) == 11 and all(i == 0 for i, _ in toggles.values())
          and toggles.get(0xFC979EFE) == (0, 0xA0C62D12) and toggles.get(0x88530383) == (0, 0x44E0A22B)
          and call(0x1165E2) == call(0x11669A) == 0x134280 and call(0x1165EF) == 0x10AB8
          and got[0xAB8:0xAE0] == bytes.fromhex("8b15005e2a00 85d2 741e 813a30304248 7516 "
                                               "80790500 7410 8b5108 85d2 7409 813a3f000b00 7501 c3")
          and jmp_to(0x10AE0, 0x134280 - 0x10000))
    print(f"  [{'ok' if ok else 'FAIL'}] xbe HB00: Start preserves {len(toggles)} toggles, A still selects")
    bad += 0 if ok else 1
    # F83: b106/b109's moon PIPT gains b108's IgnoreFog entry. The writer is IP's AssetPIPT: out/
    # holds either IP's table (un-swept) or this one, and the leading entries are IP's either way.
    rows = pipt_fog_rows()
    ok = [r for r, _a, _p in rows] == [r for r, _m, _s in PIPT_IGNORE_FOG]
    for rel, aid, buf in rows:
        ents = pipt_entries(buf, "<")
        _d, got = _entries_of(OUTDIR, rel, ("PIPT",))
        ip = pipt_entries(got[0][1], "<") if len(got) == 1 and got[0][0]["id"] == aid else None
        ok &= ents[-1] == (0x675CB4C0, 0xFFFFFFFF, 0x990002) and ip in (ents, ents[:-1])
    print(f"  [{'ok' if ok else 'FAIL'}] PIPT moon fog: b106/b109's bc04_ball1_01 gains b108's IgnoreFog "
          f"entry, the rest IP's table")
    bad += 0 if ok else 1
    # F84: db07's paper boxes gain a back-culling entry each, appended to IP's table the same way.
    rows = pipt_cull_rows()
    ok = [r for r, _a, _p in rows] == [r for r, _m in PIPT_CULL_BACK]
    for (rel, aid, buf), (_r, models) in zip(rows, PIPT_CULL_BACK):
        ents, k = pipt_entries(buf, "<"), len(models)
        _d, got = _entries_of(OUTDIR, rel, ("PIPT",))
        ip = pipt_entries(got[0][1], "<") if len(got) == 1 and got[0][0]["id"] == aid else None
        ok &= (k == 8 and all(s == 0xFFFFFFFF and f == 0x20 for _m, s, f in ents[-k:])
               and len({m for m, _s, _f in ents[-k:]}) == k and ip in (ents, ents[:-k]))
    print(f"  [{'ok' if ok else 'FAIL'}] PIPT paper cull: db07's 8 paper boxes gain a CullMode Back entry, "
          f"the rest IP's table")
    bad += 0 if ok else 1
    # Exercise the data guards independently of the xbe hook checks above.
    census = defaultdict(list)
    for path, rel in walk_archives(OUTDIR):
        with open(path, "rb") as fh:
            data = fh.read()
        historical_shapes(census, rel, data, parse_ahdr(data))
    bad += check_historical_shapes(census)
    # F83: keep the fogged look at one distance: the mod's own PLAT, only its three colour
    # multipliers changed (IP converts it - the driver's source edit).
    rows = plat_colour_rows()
    ok = [r for r, _a, _p in rows] == [r for r, _n, _k in PLAT_FOG_COLOUR]
    for (rel, aid, buf), (_r, name, k) in zip(rows, PLAT_FOG_COLOUR):
        _d, src = _entries_of(MOD_ROOT, rel, ("PLAT",))
        src = [b for e, b in src if e["id"] == aid and e["name"] == name]
        ok &= (len(src) == 1 and len(buf) == len(src[0]) and buf[:0x38] == src[0][:0x38]
               and buf[0x44:] == src[0][0x44:] and struct.unpack_from(">3f", buf, 0x38) == (f32(k),) * 3)
    print(f"  [{'ok' if ok else 'FAIL'}] PLAT moon colour: b106/b109's THE_MOON at the fog's fixed "
          f"factor ({', '.join(str(k) for _r, _n, k in PLAT_FOG_COLOUR)}), every other byte the mod's")
    bad += 0 if ok else 1
    # F71: the Xbox resolves no {i:name} include defined only in font.HIP, so `text --emit`
    # writes those includes out inline. Its writer is IP's AssetTEXT, byte for byte.
    rel = "mn/mnu3.HIP"
    with open(os.path.join(MOD_ROOT, rel), "rb") as fh:
        src = fh.read()
    with open(os.path.join(OUTDIR, rel), "rb") as fh:
        out = fh.read()
    # F90: catch a stale input or output even when both still agree with each other.
    version = texts_of(out, "<").get("VERSION_TEXT")
    ok = version == texts_of(src, ">").get("VERSION_TEXT") == b"V1.2.3"
    print(f"  [{'ok' if ok else 'FAIL'}] Xbox menu VERSION_TEXT: {version!r} (expected V1.2.3)")
    bad += 0 if ok else 1
    with open(os.path.join(MOD_ROOT, "font.HIP"), "rb") as fh:
        font = fh.read()
    defs = {e["name"]: text_body(payload(font, e["off"], e["size"]), ">")
            for e in parse_ahdr(font) if e["name"] == "location_color"}
    got = text_expand(b"{i:location_color}Original Socks{i:keyword}", defs)
    # out/ holds IP's TEXT where nothing changes and `text --emit`'s where something does:
    # one writer must reproduce both - the source's characters, or F75's Xbox original,
    # expanded or not.
    text_ids = []
    psubs, _pcensus, _prefused = platform_texts(ids=text_ids)
    oe = {e["id"]: e for e in parse_ahdr(out)}
    se = [e for e in parse_ahdr(src) if e["type"] == "TEXT"]
    same = inlined = xboxed = 0
    for e in se:
        s = text_body(payload(src, e["off"], e["size"]), ">")
        x = psubs.get((rel, e["id"]), s)
        t = text_expand(x, defs)
        same += text_to_xbox(t) == payload(out, oe[e["id"]]["off"], oe[e["id"]]["size"])
        inlined += t != x
        xboxed += x != s
    ok = (same == len(se) > 100 and inlined > 0 and xboxed > 0
          and got == b"{red=0}{blue=.5}{green=0}Original Socks{i:keyword}")
    print(f"  [{'ok' if ok else 'FAIL'}] TEXT to Xbox, {rel}: {same} of {len(se)} = out/'s bytes "
          f"({xboxed} Xbox originals, {inlined} inlined); {got[:40]!r}")
    bad += 0 if ok else 1

    # F75: the GameCube retail disc, read through its FST - the originals the mod lies over.
    gc = gc_iso_archives()
    font_gc = gc_iso_read("font.HIP")
    ok = (len(gc) == 132 and parse_chunks(font_gc)["pcnt"] == len(parse_ahdr(font_gc))
          and texts_of(font_gc, ">")["button_picture_02"] == texts_of(font, ">")["button_picture_02"])
    print(f"  [{'ok' if ok else 'FAIL'}] GameCube disc: {len(gc)} archives; font.HIP parses to its "
          f"PCNT; the mod's button_picture_02 is its GameCube original")
    bad += 0 if ok else 1
    # F75: a TEXT the mod ships as the GameCube original leaves as the Xbox original where
    # that differs - the button definitions, the Xbox wording; a mod-new one never.
    with open(os.path.join(GAME_ROOT, "font.HIP"), "rb") as fh:
        xfont = texts_of(fh.read(), "<")
    subs = {k: v for k, v in psubs.items() if k[0] == "font.HIP"}
    ids = {e["name"]: e["id"] for e in parse_ahdr(font)}
    want = ("button_picture_02", "ui_cancel", "text_mem_card_no_space")
    ok = (all(subs.get(("font.HIP", ids[n])) == xfont[n] != texts_of(font, ">")[n] for n in want)
          and ("font.HIP", ids["location_color"]) not in subs)
    print(f"  [{'ok' if ok else 'FAIL'}] platform TEXT, font.HIP: {len(subs)} as the Xbox original "
          f"(button_picture_02, ui_cancel, text_mem_card_no_space); location_color (the mod's) kept")
    bad += 0 if ok else 1
    # F75: a definition whose Xbox original adds words ("{i:button_picture_05} Trigger") stays
    # the GameCube form - the icon alone, which the mod's own widgets and texts were laid out
    # for (SWITCH_MODE_UIF_* show it by id); retail's sentences get the Xbox form written out.
    with open(os.path.join(MOD_ROOT, "mn/mnu4.HIP"), "rb") as fh:
        m4 = {e["name"]: e["id"] for e in parse_ahdr(fh.read())}
    with open(os.path.join(MOD_ROOT, "boot.HIP"), "rb") as fh:
        mb = {e["name"]: e["id"] for e in parse_ahdr(fh.read())}
    bus = psubs.get(("mn/mnu4.HIP", m4["MNU4 BUSSTOP TXT"]), b"")
    # The low-space warning must also work without a single TEXT lookup.
    warning = psubs.get(("mn/mnu4.HIP", 0x59A30053), b"")
    ok = (b"Autosave failed" in warning and b"Xbox" in warning and b"free blocks" in warning
          and not re.search(rb"\{(?:i|insert):", warning))
    print(f"  [{'ok' if ok else 'FAIL'}] MNU4 autosave: Xbox low-space warning, no includes")
    bad += 0 if ok else 1
    ok = (("boot.HIP", mb["button_exitlevel_text"]) not in psubs
          and ("mn/mnu4.HIP", m4["DISABLE_CC_TEXT"]) not in psubs
          and bus == b"Pull the {i:button_picture_05} Trigger to switch characters")
    print(f"  [{'ok' if ok else 'FAIL'}] platform TEXT, worded definitions: button_exitlevel_text keeps "
          f"the GameCube form (the icon); retail's MNU4 BUSSTOP TXT reads {bus[:42]!r}")
    bad += 0 if ok else 1
    # F75 for RWTX: the button art (same size, decoded far from the GameCube's) leaves as the
    # Xbox original; the same art (rope, error 9.6) keeps its transcode; the talk glyph's
    # Btn_gc_r leaves as retail's Btn_xb_r, byte for byte (its asset name is the model's).
    texture_ids = []
    tsubs, tcensus, _between = platform_textures(["font.HIP", "boot.HIP"], ids=texture_ids)
    with open(os.path.join(GAME_ROOT, "font.HIP"), "rb") as fh:
        xrw = rwtx_of(fh.read(), "<")
    with open(os.path.join(GAME_ROOT, "boot.HIP"), "rb") as fh:
        xboot = rwtx_of(fh.read(), "<")
    with open(os.path.join(MOD_ROOT, "boot.HIP"), "rb") as fh:
        mboot = {e["name"]: e["id"] for e in parse_ahdr(fh.read())}
    btn = tsubs.get(("boot.HIP", mboot["Btn_gc_r.RW3"]), b"")
    ok = (tsubs.get(("font.HIP", ids["pad_button2"])) == xrw["pad_button2"]
          and ("boot.HIP", mboot["rope"]) not in tsubs and btn == xboot["Btn_xb_r.RW3"])
    print(f"  [{'ok' if ok else 'FAIL'}] platform RWTX, font.HIP + boot.HIP: {len(tsubs)} as the Xbox "
          f"original (pad_button2; Btn_gc_r as retail's Btn_xb_r); rope's same art kept")
    bad += 0 if ok else 1
    # F75: the talk glyph's model is platform content too - the GameCube's shape is its art's
    # (a half disc) - so it leaves as retail's, naming the texture by the mod's asset name.
    model_ids = []
    msubs = platform_models(["boot.HIP"], ids=model_ids)
    with open(os.path.join(GAME_ROOT, "boot.HIP"), "rb") as fh:
        xd = fh.read()
    xm = {e["name"]: payload(xd, e["off"], e["size"]) for e in parse_ahdr(xd) if e["type"] == "MODL"}
    glyph = msubs.get(("boot.HIP", mboot["fx_glyph_talk"]), b"")
    ok = (glyph.replace(b"Btn_gc_r", b"Btn_xb_r") == xm["fx_glyph_talk"] and b"Btn_xb_r" not in glyph
          and ("boot.HIP", mboot["fx_glyph_talkother"]) in msubs and len(msubs) == 2)
    print(f"  [{'ok' if ok else 'FAIL'}] platform MODL, boot.HIP: fx_glyph_talk and talkother as retail's, "
          f"their texture named Btn_gc_r")
    bad += 0 if ok else 1

    # Replay the maintainer's decisions without the disc. Includes the worded
    # definitions, whose Xbox bytes feed other TEXTs but never leave on their own.
    global PLAYER_F75
    PLAYER_F75 = {"text": text_ids, "rwtx": texture_ids, "modl": model_ids,
                  "sound": [[RB03_HOP, sid, RB03_HOP.lower()] for sid in RB03_STOCK_SND]}
    try:
        ok = (platform_texts()[0] == psubs and platform_textures(["font.HIP", "boot.HIP"])[0] == tsubs
              and platform_models(["boot.HIP"]) == msubs
              and set(rb03_stock_sounds(_ram(MOD_ROOT, RB03_HOP)[0])) == set(RB03_STOCK_SND))
    finally:
        PLAYER_F75 = None
    print(f"  [{'ok' if ok else 'FAIL'}] Player F75: TEXT, RWTX, MODL and RB03 from identifiers alone")
    bad += 0 if ok else 1

    # Phase 3 item 4b: the XMV container, read and rebuilt from its parts alone - every
    # size, count, flag and pad derived, nothing copied. RWLogo is video-only, NickLogo
    # carries Xbox ADPCM: both byte-exact, or the writer is not retail's container.
    for rel in ("fmv/RWLogo.xmv", "fmv/NickLogo.xmv"):
        with open(os.path.join(GAME_ROOT, *rel.split("/")), "rb") as fh:
            raw = fh.read()
        x = xmv_parse(raw)
        ok = xmv_build(x) == raw
        print(f"  [{'ok' if ok else 'FAIL'}] XMV rebuild {rel}: {len(x['packets'])} packets, "
              f"{sum(len(p['frames']) for p in x['packets'])} frames, "
              f"{len(x['tracks'])} audio track(s), byte-exact")
        bad += 0 if ok else 1
    # The writer's muxer, given only a video-only retail file's frames, must cut its
    # packets, time words and duration as retail's muxer did (F68).
    for rel in ("fmv/RWLogo.xmv", "ThumbMovies/ThumbMovieB2.xmv"):
        with open(os.path.join(GAME_ROOT, *rel.split("/")), "rb") as fh:
            raw = fh.read()
        x = xmv_parse(raw)
        y = xmv_mux(x["width"], x["height"], [f for p in x["packets"] for f in p["frames"]],
                    x["packets"][0]["extradata"], x["max_packet"], x["flags"])
        ok = xmv_build(y) == raw
        print(f"  [{'ok' if ok else 'FAIL'}] XMV mux {rel} from its frames alone: "
              f"{[len(p['frames']) for p in y['packets']]} frames per packet, byte-exact")
        bad += 0 if ok else 1

    # A stereo XMV track is two Xbox ADPCM channels interleaved per block (F68): both
    # 4-byte headers, then 4-byte runs alternating - FFmpeg's reading, sample-exact.
    with open(os.path.join(GAME_ROOT, "fmv", "NickLogo.xmv"), "rb") as fh:
        a = b"".join(p["audio"][0] for p in xmv_parse(fh.read())["packets"])
    left, right = xadpcm_deinterleave(a, 2)
    ok = (xadpcm_interleave([left, right]) == a and left[:4] == a[:4] and right[:4] == a[4:8]
          and left[4:8] == a[8:12] and right[4:8] == a[12:16] and len(left) == len(a) // 2)
    print(f"  [{'ok' if ok else 'FAIL'}] XMV stereo ADPCM: NickLogo's {len(a) // 72} blocks "
          f"de-interleave and interleave back byte-exact")
    bad += 0 if ok else 1

    print("\nSELFTEST " + ("OK" if not bad else f"FAILED ({bad})"))
    return 1 if bad else 0


# ------------------------------------------------------------------- verify
# Phase 4's verb, implemented early: the Phase 2 sweep is unverifiable without it.
# The gate's check_conversion covers the sample only. Check the bytes themselves
# and, separately, the driver's record of how those bytes were produced.


# 1.2.3 after all five substitutions. Of the 37 generics measured without
# substitutions, --csn supplies 33 CTOCs and --geom both JSP collision tables.
GENERIC_FALLBACKS = {
    "boot.HIP": ["RAW :F18ABAEF"],        # Spongeicon (F66)
    "kf/kf02.HIP": ["LKIT:81C4D25D"],    # kf05_lightrig, zero bytes
}


def fallback_problem(rel, entry):
    """Check the exact TYPE:assetID list even where a source edit changed the bytes."""
    if entry.get("status") != "ok":
        return f"no successful driver record for fallback check ({entry.get('status')})"
    want = GENERIC_FALLBACKS.get(rel, [])
    got = entry.get("fallbacks")
    if got != want:
        return f"driver generic fallbacks {got!r}, expected {want!r}"


def verify(recs):
    """Check every converted output against its ledger record and against itself.

    The checks per archive, each one a way the sweep can be wrong while every
    driver message reads "ok":

      n_assets  the output indexes exactly the assets the source did. This is not
                a substitute for the driver's own count - assets absent from every
                LHDR list never enter the dictionary, so they are missing from the
                output AND from the driver's leftover, invisible to both numbers.
      % 0x800   every retail Xbox archive is a multiple of 0x800 and no GameCube
                source is one (measured: 121/121 and 0/248). A length off that grid
                is a truncated or partial write that no status line reports.
      HIPB      LegacySave suppresses the chunk. Retail has zero in 121/121.
      identity  the same (assetID, type, name) multiset as the source - a count
                survives one asset dropped and another duplicated.
      RWTX      no texture still GameCube-shaped (an un-swept output), and no two
                textures with different sources sharing one output payload.
      sound     every SNDI is retail's xbox-table dialect (a gc-table is an un-swept
                output), and every SND/SNDS payload the table describes is exactly
                the dataSize its row declares.
      geometry  no MODL or clump JSP still carries NativeDataPLG (0x0510), and no
                JSP collision table is still GameCube-shaped.
      cutscene  no CSN is still big-endian, each one's Sound items are a prefix of its
                own SNDS, and each CTOC is its count and the Xbox header areas of the
                cutscenes it lists (of those it holds - three list another archive's).
      text      no TEXT includes a TEXT only font.HIP defines - the Xbox resolves none
                (F71), so the string would draw empty (an output without --text).
      pokes     every GivePowerUp index is 0, 1, or one the xbe's cave translates or
                deliberately ignores (F73) - any other is a write to a GameCube address.

    It also declares, without failing, every convertible-type asset whose output
    bytes are still the GameCube source's: the driver's passthroughs and the
    endian-neutral payloads. Whether a converted asset is *right* is not this
    verb's question - `compare --converted` sets it against the retail twin.

    Missing output is reported but is not a failure on its own: before the sweep
    there is nothing to check. "verify passes" means every ledger archive has an
    output that survives all of them - so an incomplete sweep exits 2, not 0.
    """
    todo = [r for r in recs.values()
            if r["tree"] == "mod" and is_valid(r) and r.get("n_assets") is not None]

    n_ok = n_missing = 0
    bad = []
    unchanged = Counter()
    conversions = load_convert_log(residue_only=False)  # dry runs never write out/
    font_only = set(text_font_only(OUTDIR, "<", used_only=False)) if os.path.isdir(OUTDIR) else set()
    census = defaultdict(list)
    for rec in sorted(todo, key=lambda r: r["rel"]):
        rel = rec["rel"]
        path = os.path.join(OUTDIR, rel)
        if not os.path.exists(path):
            n_missing += 1
            continue
        with open(path, "rb") as fh:
            data = fh.read()

        problems = []
        if len(data) % 0x800:
            problems.append(f"length {len(data)} is not a multiple of 0x800")
        n_parsed = len(parse_assets(data))
        if n_parsed != rec["n_assets"]:
            problems.append(f"parsed {n_parsed} != ledger {rec['n_assets']}")
        pcnt = parse_chunks(data)["pcnt"]
        if pcnt != n_parsed:
            problems.append(f"PCNT {pcnt} != parsed {n_parsed}")
        if b"HIPB" in data:
            problems.append("HIPB chunk present")

        # Identity, not only count: the same (assetID, type, name) multiset as the
        # source. A count survives one asset dropped and another duplicated.
        with open(os.path.join(MOD_ROOT, rel), "rb") as fh:
            sdata = fh.read()
        oe, se = parse_ahdr(data), parse_ahdr(sdata)
        ident = lambda es: Counter((e["id"], e["type"], e["name"]) for e in es)
        if ident(oe) != ident(se):
            problems.append("asset identity (id, type, name) differs from the source")
        past = sum(payload(data, e["off"], e["size"]) is None for e in oe)
        if past:
            problems.append(f"{past} payloads run past the end of the file (truncated)")
        if problems:
            # A structurally broken output: the per-family checks below slice payloads
            # and would raise on it, hiding the reason. Report it as it is.
            bad.append(rel)
            print(f"  ! {rel}: " + "; ".join(problems))
            continue
        problem = fallback_problem(rel, conversions.get("mod:" + rel, {}))
        if problem:
            problems.append(problem)
        # Declared, not failed: an asset of a convertible type whose bytes came out
        # exactly as the GameCube wrote them was either passed through by the driver
        # (a class IP lacks or could not round-trip) or is endian-neutral. Nothing
        # leaves as GameCube bytes without being counted here.
        src_bytes = {e["id"]: sdata[e["off"]:e["off"] + e["size"]] for e in se}
        for e in oe:
            if e["type"] not in UNCONVERTIBLE and e["size"] and \
                    data[e["off"]:e["off"] + e["size"]] == src_bytes.get(e["id"]):
                unchanged[e["type"]] += 1

        # Textures, by content. A GameCube-shaped RWTX is an un-swept output - the
        # gate once reverted 8 archives to exactly that, and every other check here
        # passed. Two textures the source keeps apart must not leave as one payload:
        # hb/hb10.HOP's two "hb10_Flying dutchman graveyard " did, while substitution
        # was keyed by name rather than by assetID.
        gc_left = collapsed = 0
        first_id = {}
        for e in oe:
            if e["type"] != "RWTX" or not e["size"]:
                continue
            ob = data[e["off"]:e["off"] + e["size"]]
            info = rw_texture_info(ob)
            if info is not None and info["platform"] == RW_PLAT_GC:
                gc_left += 1
            other = first_id.setdefault(ob, e["id"])
            if other != e["id"] and src_bytes.get(other) != src_bytes.get(e["id"]):
                collapsed += 1
        if gc_left:
            problems.append(f"{gc_left} RWTX still GameCube-shaped (un-swept output)")
        if collapsed:
            problems.append(f"{collapsed} RWTX share another texture's payload "
                            f"although their sources differ")

        # Sound, by its table: the payloads are headerless (F28), so the SNDI is the
        # only thing that can say what they are. A GC table left is an un-swept output;
        # a payload of another length than its row declares is a table and payloads
        # from two different emits.
        gc_sndi = sum(1 for e in oe if e["type"] == "SNDI"
                      and (sndi_layout(data[e["off"]:e["off"] + e["size"]]) or ("",))[0]
                      != "xbox-table")
        xrows = {} if gc_sndi else sndi_rows_by_id(data)
        size_bad = sum(1 for e in oe if e["type"] in SND_KINDS and e["id"] in xrows
                       and struct.unpack_from("<i", xrows[e["id"]], 20)[0] != e["size"])
        if gc_sndi:
            problems.append(f"{gc_sndi} SNDI not xbox-table (un-swept sound)")
        if size_bad:
            problems.append(f"{size_bad} sound payloads differ from their row's dataSize")
        if rel == RB03_HOP:
            # A length check alone misses a sound with no row at all.
            emitted = {e["id"]: payload(data, e["off"], e["size"]) for e in oe if e["type"] == "SND "}
            for sid, (row, pcm) in rb03_stock_sounds(sdata).items():
                if xrows.get(sid) != row or emitted.get(sid) != pcm:
                    problems.append(f"RB03 {sid:08X} missing or mismatched Xbox sound/row")

        # Geometry: no MODL or clump JSP may still carry GameCube native geometry -
        # an output of an un-swept run, or a re-encode the driver silently dropped.
        native = sum(1 for e in oe if e["type"] in ("MODL", "JSP ")
                     and is_native_payload(data[e["off"]:e["off"] + e["size"]]))
        if native:
            problems.append(f"{native} MODL/JSP still carry native geometry (un-swept)")

        # Collision (F59): a table left as the GameCube wrote it - big-endian, LOCC,
        # 0xBEEF03 - points into strips the re-encoded clump no longer has.
        gc_coll = 0
        for e in oe:
            if e["type"] == "JSP ":
                b = data[e["off"]:e["off"] + e["size"]]
                if jsp_shape(b)[0].startswith("jsp-coll"):
                    c = jsp_coll(b)
                    gc_coll += c is None or c["be"] or c["strip"] is not None
        if gc_coll:
            problems.append(f"{gc_coll} JSP collision tables still GameCube-shaped (un-swept)")

        # Cutscenes (F60-F64): a CSN left big-endian, or one whose Sound items are not
        # a prefix of its own SNDS - retail's rule, and the proof that the stream and
        # the payload came from one transcode; a CTOC left GameCube's, or one that is
        # not its count and the header areas of the cutscenes it lists and holds.
        csn_heads, gc_csn, stream_bad, ctoc_bad = {}, 0, 0, 0
        snds = {e["id"]: data[e["off"]:e["off"] + e["size"]] for e in oe if e["type"] == "SNDS"}
        for e in oe:
            if e["type"] != "CSN ":
                continue
            b = data[e["off"]:e["off"] + e["size"]]
            if b[:4] != b"CTSN":
                gc_csn += 1
                continue
            csn_heads[e["id"]] = b[:struct.unpack_from("<I", b, 28)[0]]
            sid, stream, _aligned = csn_sound_stream(csn_parse(b))
            stream_bad += sid is not None and not snds.get(sid, b"").startswith(stream)
        for e in oe:
            if e["type"] != "CTOC":
                continue
            b = data[e["off"]:e["off"] + e["size"]]
            n, p = struct.unpack_from("<I", b, 0)[0] if len(b) >= 4 else 0, 4
            ok = len(b) >= 4
            for _ in range(n if ok and n < 256 else 0):
                ok &= b[p:p + 4] == b"CTSN" and p + 32 <= len(b)
                if not ok:
                    break
                sid, hs = struct.unpack_from("<I", b, p + 4)[0], struct.unpack_from("<I", b, p + 28)[0]
                ok &= csn_heads.get(sid, b[p:p + hs]) == b[p:p + hs]
                p += hs
            ctoc_bad += not (ok and n < 256 and p == len(b))
        if gc_csn:
            problems.append(f"{gc_csn} CSN still GameCube-shaped (un-swept)")
        if stream_bad:
            problems.append(f"{stream_bad} CSN sound streams not a prefix of their SNDS")
        if ctoc_bad:
            problems.append(f"{ctoc_bad} CTOC not the Xbox header areas of their cutscenes")
        unresolved = sum(bool(font_only & {m.decode("latin-1") for m in re.findall(
                             rb"\{i:([^}]*)\}", text_body(payload(data, e["off"], e["size"]), "<"))})
                         for e in oe if e["type"] == "TEXT")
        if unresolved:
            problems.append(f"{unresolved} TEXT include a TEXT only font.HIP defines (no --text)")
        if rel == AUTOSAVE_FAILED[0]:
            warnings = [text_body(payload(data, e["off"], e["size"]), "<")
                        for e in oe if e["type"] == "TEXT" and e["id"] == AUTOSAVE_FAILED[1]]
            if warnings != [AUTOSAVE_XBOX]:
                problems.append("MNU4 autosave: expected the self-contained Xbox low-space warning")
        backdrop = [n for r, n in UI_RETAIL_Z if r == rel]
        if backdrop:
            twin = {e["name"]: b for e, b in _entries_of(GAME_ROOT, rel, ("UI  ",))[1]}
            if any(payload(data, e["off"], e["size"]) != twin.get(e["name"])
                   for e in oe if e["type"] == "UI  " and e["name"] in backdrop):
                problems.append("pause backdrop not retail's (F82, no --text)")
        for _r, model, _sib in (row for row in PIPT_IGNORE_FOG if row[0] == rel):
            mid = next((e["id"] for e in oe if e["type"] == "MODL" and e["name"] == model), None)
            flags = [f for e in oe if e["type"] == "PIPT"
                     for m, _s, f in pipt_entries(payload(data, e["off"], e["size"]), "<") if m == mid]
            if not (flags and all(f & PIPT_IGNORE_FOG_BIT for f in flags)):
                problems.append(f"{model} PIPT without IgnoreFog (F83, no --text)")
        for _r, models in (row for row in PIPT_CULL_BACK if row[0] == rel):
            mids = {e["id"] for e in oe if e["type"] == "MODL" and e["name"] in models}
            culled = {m for e in oe if e["type"] == "PIPT"
                      for m, _s, f in pipt_entries(payload(data, e["off"], e["size"]), "<")
                      if m in mids and (f >> 4) & 3 == 2}
            if len(mids) != len(models) or culled != mids:
                problems.append(f"{len(mids - culled)} paper boxes without CullMode Back (F84, no --text)")
        historical_shapes(census, rel, data, oe)
        for _r, name, k in (row for row in PLAT_FOG_COLOUR if row[0] == rel):
            got = [struct.unpack_from("<3f", data, e["off"] + 0x38) for e in oe
                   if e["type"] == "PLAT" and e["name"] == name]
            if got != [(f32(k),) * 3]:
                problems.append(f"{name} colour not the fixed fog's {k} (F83, no --text)")
        known = {0, 1, *XBE_POKES_IGNORED, *(p[0] for p in XBE_POKES)}
        pokes = Counter(i for i in give_powerup_indices(data, oe) if i not in known)
        if pokes:
            problems.append(f"GivePowerUp indices the xbe does not translate: {dict(pokes)}")

        if problems:
            bad.append(rel)
            print(f"  ! {rel}: " + "; ".join(problems))
        else:
            n_ok += 1

    # Cross-archive checks require a complete sweep (paired sounds and shared textures).
    census_bad = check_historical_shapes(census) if not bad and not n_missing else 0
    print(f"\nverify: {n_ok} ok, {len(bad)} failed, {n_missing} with no output yet"
          + (f", {census_bad} failed census checks" if census_bad else ""))
    if unchanged:
        print(f"  declared: {sum(unchanged.values())} convertible-type assets left with their "
              f"GameCube bytes - " + ", ".join(f"{t.strip()} {c}" for t, c in unchanged.most_common()))
    if bad or census_bad:
        return 1
    if n_missing:
        print("  (out/ holds a partial sweep - verify passes only over all of it)",
              file=sys.stderr)
        return 2
    return 0


# ------------------------------------------------------------------ text
# F71. A TEXT is a u32 length and its characters; `{i:name}` includes the TEXT named name.
# The Xbox resolves no include defined only in font.HIP - retail relies on none, the mod on
# four - so `text --emit` writes each such include out inline, the one change to a string.

def text_body(buf, en):
    """A TEXT payload's characters; en is its byte order (">" GameCube, "<" Xbox)."""
    n, = struct.unpack_from(en + "I", buf, 0)
    return buf[4:4 + n]


def text_to_xbox(s):
    """s as IP's AssetTEXT.Serialize writes it little-endian: the length, the characters,
    then zeros to a 4-byte boundary - at least one, unless s ends on a NUL already there."""
    out = struct.pack("<I", len(s)) + s
    if not (s and len(out) % 4 == 0 and s.endswith(b"\0")):
        out += b"\0" * (4 - len(out) % 4)
    return out


def text_expand(s, defs):
    """s with every {i:name} whose name is in defs replaced by that TEXT's characters."""
    for _ in range(4):          # a definition could include another; none does
        t = re.sub(rb"\{i:([^}]*)\}", lambda m: defs.get(m.group(1).decode("latin-1"), m.group(0)), s)
        if t == s:
            break
        s = t
    return s


def text_font_only(root, en, used_only=True):
    """{name: characters} of each TEXT an include uses that only root's font.HIP defines
    (with used_only=False, every TEXT only font.HIP defines, used or not)."""
    where, used, defs = defaultdict(set), set(), {}
    for p, rel in walk_archives(root, NOT_GAME):
        with open(p, "rb") as fh:
            d = fh.read()
        for e in parse_ahdr(d):
            if e["type"] != "TEXT":
                continue
            b = payload(d, e["off"], e["size"])
            if b is None or len(b) < 4:
                continue        # a truncated archive: verify reports it per archive
            s = text_body(b, en)
            where[e["name"]].add(rel)
            if rel == "font.HIP":
                defs[e["name"]] = s.rstrip(b"\0")
            used.update(m.decode("latin-1") for m in re.findall(rb"\{i:([^}]*)\}", s))
    names = used if used_only else defs
    return {n: defs[n] for n in sorted(names) if where.get(n) == {"font.HIP"}}


# F82. The mod's NTSC pause backdrop sits at z 98.76 (retail and the mod's own mn-pal copy: 90),
# behind a boss's health segments (z 95), which then draw over the pause menu - on the GameCube
# too. Lower z draws in front. The two UIs differ from retail's twin only in that z, so each
# leaves as retail's payload, carried by `text --emit`'s index.
UI_RETAIL_Z = (("mn/mnu4.HIP", "BLUE ALPHA 1 UI"), ("mn/mnu4.HIP", "BLUE ALPHA 1 BAMBOO UI"))


# F83. b106/b109 turn on FOG1 (black, linear 100 -> 1000) and it darkens their moon by distance -
# the GameCube too. b108/b110 exempt the same model through its PIPT entry's IgnoreFog bit;
# b106/b109's PIPT has no entry for it, the author's omission. Each gets its sibling's entry
# appended (b109's SIMP:BLACK_HOLE_01 draws the same model, the user's decision), carried by
# `text --emit`'s index. (rel, model name, the sibling whose entry is copied)
PIPT_IGNORE_FOG = (("b1/b106.HOP", "bc04_ball1_01", "b1/b108.HOP"),
                   ("b1/b109.HOP", "bc04_ball1_01", "b1/b108.HOP"))
PIPT_IGNORE_FOG_BIT = 0x10000
# Exempt, the moon keeps the fogged look at one distance: under a black fog that is its colour
# times the fog's factor, set as the PLAT's red/green/blue multipliers (+0x38, 1.0 in the mod).
# b109 0.6 by eye (the start camera's factor; its cameras span 0.44-0.82), b106 0.8 (its start
# camera's). (rel, PLAT name, k)
PLAT_FOG_COLOUR = (("b1/b106.HIP", "THE_MOON", 0.8), ("b1/b109.HIP", "THE_MOON", 0.6))

# F84. db07's paper cards and backdrop sheets are one closed box 0.019 thick (paper3*, scaled to
# 0.04-0.08 for a card, 0.019 for a sheet), and no PIPT entry names them. On the Xbox their back
# faces draw and fight the front ones through 24-bit depth (near 0.05, far 400 on both platforms):
# the moire that flickers only while the camera moves; the GameCube (Dolphin) never shows it. Each
# gets an entry culling its back faces (CullMode Back, every other pipe flag the default 0), carried
# by `text --emit`'s index. (rel, model names)
PIPT_CULL_BACK = (("db/db07.HOP", ("paper3", "paper3_01", "paper3_02", "paper3_03", "paper3_04",
                                   "paper3_05", "paper3_06", "paper3_07")),)
PIPT_CULL_BACK_FLAGS = 0x20


def f32(x):
    """x rounded to the float32 a payload stores."""
    return struct.unpack("<f", struct.pack("<f", x))[0]


def pipt_entries(buf, en):
    """[(model, subObjectBits, pipeFlags)] of a BFBB PIPT payload: a u32 count, 12 B each."""
    n, = struct.unpack_from(en + "I", buf, 0)
    assert len(buf) == 4 + 12 * n, f"PIPT of {len(buf)} B for {n} entries"
    return [struct.unpack_from(en + "3I", buf, 4 + 12 * k) for k in range(n)]


def pipt_fog_rows():
    """[(rel, PIPT assetID, the Xbox payload)] of each PIPT_IGNORE_FOG row (F83): the mod's
    table as IP writes it little-endian, with the sibling's entry for the model appended. A row
    whose PIPT or model is not there once, already names the model, or whose sibling does not
    exempt it from fog is refused, printed."""
    rows = []
    for rel, model, sib in PIPT_IGNORE_FOG:
        _d, pipts = _entries_of(MOD_ROOT, rel, ("PIPT",))
        stem = rel[:-4]
        mids = [e["id"] for ext in (".HIP", ".HOP") for e, _b in _entries_of(MOD_ROOT, stem + ext, ("MODL",))[1]
                if e["name"] == model]
        _d, spipts = _entries_of(MOD_ROOT, sib, ("PIPT",))
        sids = [e["id"] for e, _b in _entries_of(MOD_ROOT, sib, ("MODL",))[1] if e["name"] == model]
        ents = pipt_entries(pipts[0][1], ">") if len(pipts) == 1 else []
        take = [x for x in pipt_entries(spipts[0][1], ">") if sids and x[0] == sids[0]] if len(spipts) == 1 else []
        why = ("PIPT not there once" if len(pipts) != 1 else "model not there once" if len(mids) != 1
               else "already in the PIPT" if any(m == mids[0] for m, _s, _f in ents)
               else "sibling has no IgnoreFog entry" if len(take) != 1 or not take[0][2] & PIPT_IGNORE_FOG_BIT
               else None)
        if why:
            print(f"  ! {rel}: {model}: {why}")
            continue
        ents.append((mids[0],) + take[0][1:])
        rows.append((rel, pipts[0][0]["id"], struct.pack("<I", len(ents)) +
                     b"".join(struct.pack("<3I", *x) for x in ents)))
    return rows


def pipt_cull_rows():
    """[(rel, PIPT assetID, the Xbox payload)] of each PIPT_CULL_BACK row (F84): the mod's table as
    IP writes it little-endian, with a back-culling entry appended per model. A row whose PIPT or
    a model is not there once, or which already names a model, is refused, printed."""
    rows = []
    for rel, models in PIPT_CULL_BACK:
        _d, pipts = _entries_of(MOD_ROOT, rel, ("PIPT",))
        modl = [e for e, _b in _entries_of(MOD_ROOT, rel, ("MODL",))[1]]
        ids, names = {e["name"]: e["id"] for e in modl}, Counter(e["name"] for e in modl)
        ents = pipt_entries(pipts[0][1], ">") if len(pipts) == 1 else []
        why = ("PIPT not there once" if len(pipts) != 1
               else "a model not there once" if any(names[m] != 1 for m in models)
               else "already in the PIPT" if any(m in {ids[n] for n in models} for m, _s, _f in ents)
               else None)
        if why:
            print(f"  ! {rel}: {why}")
            continue
        ents += [(ids[n], 0xFFFFFFFF, PIPT_CULL_BACK_FLAGS) for n in models]
        rows.append((rel, pipts[0][0]["id"], struct.pack("<I", len(ents)) +
                     b"".join(struct.pack("<3I", *x) for x in ents)))
    return rows


def plat_colour_rows():
    """[(rel, PLAT assetID, the mod's PLAT with its colour set)] of each PLAT_FOG_COLOUR row (F83),
    big-endian: the driver hands it to IP as the source (a source edit). A PLAT not there once,
    or whose multipliers are not the mod's 1.0, is refused, printed."""
    rows = []
    for rel, name, k in PLAT_FOG_COLOUR:
        got = [(e, b) for e, b in _entries_of(MOD_ROOT, rel, ("PLAT",))[1] if e["name"] == name]
        why = ("not there once" if len(got) != 1 else "colour not 1.0"
               if struct.unpack_from(">3f", got[0][1], 0x38) != (1.0, 1.0, 1.0) else None)
        if why:
            print(f"  ! {rel}: {name}: {why}")
            continue
        buf = bytearray(got[0][1])
        struct.pack_into(">3f", buf, 0x38, k, k, k)
        rows.append((rel, got[0][0]["id"], bytes(buf)))
    return rows


def ui_retail_rows():
    """[(rel, assetID, retail's payload)] of each UI_RETAIL_Z pair (F82); a pair whose twin
    is missing, differs in id or size, or whose z already is retail's is refused, printed."""
    rows = []
    for rel, name in UI_RETAIL_Z:
        mod = {e["name"]: (e, b) for e, b in _entries_of(MOD_ROOT, rel, ("UI  ",))[1]}.get(name)
        ret = {e["name"]: (e, b) for e, b in _entries_of(GAME_ROOT, rel, ("UI  ",))[1]}.get(name)
        why = ("missing" if not (mod and ret) else "assetID differs" if mod[0]["id"] != ret[0]["id"]
               else "size differs" if len(mod[1]) != len(ret[1])
               else "z already retail's" if struct.unpack_from(">f", mod[1], 0x28)
               == struct.unpack_from("<f", ret[1], 0x28) else None)
        if why:
            print(f"  ! {rel}: {name}: {why}")
        else:
            rows.append((rel, mod[0]["id"], ret[1]))
    return rows


def text_verb(recs, args):
    """`text [--emit DIR]`: the mod's TEXTs that use an include only font.HIP defines (F71).
    Read-only without --emit; with it, each such TEXT with its includes written inline, as
    the Xbox payload (`text_to_xbox`), plus the driver's three-column index.tsv (`--text`)."""
    defs = text_font_only(MOD_ROOT, ">")
    print(f"text: {len(defs)} includes only font.HIP defines: " +
          ", ".join(f"{n} = {s.decode('latin-1')!r}" for n, s in defs.items()))
    rels = sorted(r["rel"] for r in recs.values() if r["tree"] == "mod" and is_valid(r))
    # F75 first: a TEXT the mod left as the GameCube original becomes the Xbox original
    # where that differs; F71's inlining then runs on whichever characters leave.
    subs, census, refused = platform_texts()
    print("text: F75 " + ", ".join(f"{k} {v}" for k, v in census.most_common())
          + f"; refused {len(refused)}")
    for rel, name, why in refused:
        print(f"  ! {rel}: {name}: {why}")
    index = []
    for rel in rels:
        _d, es = _entries_of(MOD_ROOT, rel, ("TEXT",))
        for e, b in es:
            s = text_body(b, ">")
            t = text_expand(subs.get((rel, e["id"]), s), defs)
            if t != s:
                index.append((rel, e["id"], text_to_xbox(t)))
    by_rel = Counter(rel for rel, _a, _o in index)
    print(f"text: {len(index)} TEXTs in {len(by_rel)} archives use them: "
          + ", ".join(f"{r} {n}" for r, n in sorted(by_rel.items())))
    ui = ui_retail_rows()
    print(f"text: F82 {len(ui)} UIs -> retail's pause backdrop")
    index += ui
    fog = pipt_fog_rows()
    print(f"text: F83 {len(fog)} PIPTs -> the moon exempt from fog ({', '.join(r for r, _a, _p in fog)})")
    index += fog
    cull = pipt_cull_rows()
    print(f"text: F84 {len(cull)} PIPTs -> the paper boxes cull their back faces "
          f"({', '.join(r for r, _a, _p in cull)})")
    index += cull
    colour = plat_colour_rows()
    print(f"text: F83 {len(colour)} PLATs -> the moon at the fog's fixed factor "
          f"({', '.join(f'{r} {k}' for r, _n, k in PLAT_FOG_COLOUR)})")
    index += colour
    if args.emit:
        emit = os.path.abspath(args.emit)
        os.makedirs(emit, exist_ok=True)
        with open(os.path.join(emit, "index.tsv"), "w", encoding="utf-8", newline="") as fh:
            fh.write("mod_rel\tasset_id\tpayload\n")
            for rel, aid, out in index:
                name = f"{rel}/{aid:08x}.bin"
                os.makedirs(os.path.dirname(os.path.join(emit, name)), exist_ok=True)
                with open(os.path.join(emit, name), "wb") as bf:
                    bf.write(out)
                fh.write(f"{rel}\t{aid}\t{name}\n")
        print(f"text --emit: {len(index)} payloads -> {emit}")
    return 0


# -------------------------------------------------------------- platform
# F75. An asset the mod ships as the GameCube original, where the Xbox original differs, is
# platform content - button art and definitions, the talk glyph, Xbox wording - and leaves as
# the Xbox original. The GameCube disc is what proves the mod left it untouched.

_GC_ISO_FST = None


def gc_iso_archives():
    """{rel: (offset, size)} of every .HIP/.HOP on the GameCube disc, from its FST (the
    disc header's FST offset at 0x424; 12-byte entries, flag byte + name offset, a directory's
    third word its end index)."""
    global _GC_ISO_FST
    if PLAYER_F75 is not None:
        raise ValueError("GameCube disc access is disabled in the player patcher")
    if _GC_ISO_FST is None:
        with open(GC_ISO, "rb") as fh:
            fst_off, fst_size = struct.unpack_from(">II", fh.read(0x440), 0x424)
            disc_size = os.fstat(fh.fileno()).st_size
            if fst_size < 12 or fst_off + fst_size > disc_size:
                raise ValueError("invalid GameCube file table extent")
            fh.seek(fst_off)
            fst = fh.read(fst_size)
        n = struct.unpack_from(">I", fst, 8)[0]
        names, files = 12 * n, {}
        if n < 1 or names > len(fst):
            raise ValueError("invalid GameCube file table size")

        def walk(i, end, path):
            while i < end:
                w0, off, size = struct.unpack_from(">III", fst, 12 * i)
                start = names + (w0 & 0xFFFFFF)
                name = fst[start:fst.index(b"\0", start)].decode("latin-1")
                if w0 >> 24:
                    if not i < size <= end:
                        raise ValueError(f"invalid GameCube directory end at {path}{name}")
                    walk(i + 1, size, path + name + "/")
                    i = size
                else:
                    if name.upper().endswith((".HIP", ".HOP")) and size:
                        if off + size > disc_size:
                            raise ValueError(f"truncated GameCube archive: {path}{name}")
                        files[path + name] = (off, size)
                    i += 1
        walk(1, n, "")
        _GC_ISO_FST = files
    return _GC_ISO_FST


def gc_iso_read(rel):
    """The GameCube original of rel's bytes, or None when the disc has no such archive."""
    at = {r.lower(): v for r, v in gc_iso_archives().items()}.get(rel.lower())
    if at is None:
        return None
    with open(GC_ISO, "rb") as fh:
        fh.seek(at[0])
        return fh.read(at[1])


def texts_of(data, en):
    """{name: characters} of an archive's TEXTs (a name repeated keeps its last)."""
    return {e["name"]: text_body(payload(data, e["off"], e["size"]), en)
            for e in parse_ahdr(data) if e["type"] == "TEXT"}


def platform_original(gc, xb, rel, name, value, xname=None):
    """(Xbox original or None, class) of the mod's `value` under `name` in `rel`, over the
    original trees {rel: {name: value}}. The GameCube original is the same rel's; where the
    mod's archive is not on the disc, the archives whose original *is* `value` (a name can
    carry two versions across the disc - the mod's copy is one of them). The Xbox original
    is those archives' (the same rel's first), else the one every Xbox archive agrees on.
    Classes: xbox-original, same, mod-new, mod-edited, gc-only, xbox-ambiguous. `xname` is
    the Xbox original's name where the platforms name it apart (PLATFORM_PAIRS)."""
    xname = xname or name
    here = gc.get(rel.lower(), {})
    if name in here:
        if here[name] != value:
            return None, "mod-edited"
        from_rels = [rel.lower()]
    else:
        from_rels = [r for r, t in gc.items() if t.get(name) == value]
        if not from_rels:
            return None, "mod-edited" if any(name in t for t in gc.values()) else "mod-new"
    xs = Counter(xb[r][xname] for r in from_rels if xname in xb.get(r, {}))
    if not xs:
        xs = Counter(t[xname] for t in xb.values() if xname in t)
        if not xs:
            return None, "gc-only"
    # One stale copy against the rest is retail's noise (b3/b301.HIP keeps an old
    # button_picture_08 against 48 archives); anything less decisive is refused.
    x, n = xs.most_common(1)[0]
    if n < 0.9 * sum(xs.values()):
        return None, "xbox-ambiguous"
    return (None, "same") if x == value else (x, "xbox-original")


def _platform_lookup(group, rels, kind, ids):
    """Select originals from the discs, or replay the recipe against Xbox alone.
    Donors are keys in the Xbox index. No filename from the recipe is opened."""
    want = None if rels is None else {r.lower() for r in rels}
    gc = {}
    if PLAYER_F75 is None:
        for rel in gc_iso_archives():
            if want is None or rel.lower() in want:
                gc[rel.lower()] = kind(gc_iso_read(rel), ">")
    else:
        donors = {(rel, aid): src for rel, aid, src in PLAYER_F75[group]}
        want = set(donors.values())
    xb = {}
    for p, rel in walk_archives(GAME_ROOT, NOT_GAME):
        if want is None or rel.lower() in want:
            with open(p, "rb") as fh:
                xb[rel.lower()] = kind(fh.read(), "<")

    def lookup(rel, e, value, xname=None):
        if PLAYER_F75 is None:
            return platform_original(gc, xb, rel, e["name"], value, xname)
        src = donors.get((rel, e["id"]))
        if src is None:
            return None, "kept"
        return xb[src][xname or e["name"]], "xbox-original"

    def record(rel, e, x, xname=None):
        if ids is not None:
            # Multiple versions exist on Xbox. Record a deterministic archive
            # carrying the exact selected version, even for mod-only scenes.
            name = xname or e["name"]
            src = min(r for r in xb if xb[r].get(name) == x)
            ids.append([rel, e["id"], src])

    return lookup, record


# F75: retail Xbox's low-space message includes blacktext, absent from DELUXE.
# Use the game's keyword and Options colours inline. Apply only after matching
# the unchanged GameCube original, so a custom warning is never overwritten.
AUTOSAVE_FAILED = ("mn/mnu4.HIP", 0x59A30053)
AUTOSAVE_XBOX = (b"{red=.42}{blue=0}{green=.13}Autosave failed!{~:c}{n}"
                 b"Your Xbox does not have enough free blocks to create a new save game.{n}"
                 b"Autosave is disabled. Free up space, then save your game from "
                 b"{red=0}{blue=0}{green=0.2}Options{~:c} in the Pause Menu to enable autosave again.")


def platform_texts(rels=None, *, ids=None):
    """F75 for TEXT. ({(rel, assetID): the Xbox original's characters}, census Counter,
    [(rel, name, why) refused]) over the mod's rels (None: all). Selected: the mod's
    characters are its GameCube original's, and the Xbox original's differ. Refused: an
    original that is ambiguous by name, or an Xbox original including a TEXT the mod
    defines nowhere (it would draw empty, F71's class)."""
    lookup, record = _platform_lookup("text", rels, texts_of, ids)
    mod = {}
    for p, rel in walk_archives(MOD_ROOT):
        if rels is None or rel in rels:
            with open(p, "rb") as fh:
                d = fh.read()
            mod[rel] = [(e, text_body(payload(d, e["off"], e["size"]), ">"))
                        for e in parse_ahdr(d) if e["type"] == "TEXT"]
    defined = {e["name"] for es in mod.values() for e, _s in es}
    subs, census, refused, worded = {}, Counter(), [], defaultdict(set)
    include = re.compile(rb"\{(?:i|insert):([^}]*)\}")
    words = lambda t: re.sub(rb"\{[^}]*\}", b"", t).strip()
    included = set()
    for rel, es in sorted(mod.items()):
        for e, s in es:
            included.update(m.decode("latin-1") for m in include.findall(s))
            x, why = lookup(rel, e, s)
            if x is None:
                census[why] += 1
                continue
            original = x
            if (rel, e["id"]) == AUTOSAVE_FAILED:
                x = AUTOSAVE_XBOX
            missing = {m.decode("latin-1") for m in re.findall(rb"\{i:([^}]*)\}", x)} - defined
            if missing:
                refused.append((rel, e["name"], "includes " + ", ".join(sorted(missing))))
                continue
            record(rel, e, original)
            subs[(rel, e["id"], e["name"])] = x
            if words(x) != words(s):
                worded[e["name"]].add(x)
    # A definition - a TEXT other TEXTs include - whose Xbox original adds words
    # ("{i:button_picture_05} Trigger", "Start") stays the GameCube form, the icon alone: the
    # mod's own widgets and texts were laid out for it (SWITCH_MODE_UIF_* show one by id, the
    # pause menu's Checkpoint Challenge line opens with one). Retail's sentences, written
    # around the words ("Pull the ... to read"), get the Xbox form written out in place.
    worded = {n: v.pop() for n, v in worded.items() if n in included and len(v) == 1}
    expand = lambda t: include.sub(lambda m: worded.get(m.group(1).decode("latin-1"), m.group(0)), t)
    out = {}
    for (rel, aid, name), x in subs.items():
        if name in worded:
            census["worded definition, GameCube form"] += 1
            continue
        out[(rel, aid)] = expand(x)
        census["xbox-original"] += 1
    return out, census, refused


def rwtx_of(data, en):
    """{name: payload} of an archive's RWTX assets (a name repeated keeps its last)."""
    return {e["name"]: payload(data, e["off"], e["size"])
            for e in parse_ahdr(data) if e["type"] == "RWTX"}


# F75. Decoded GameCube original vs Xbox original, at level 0: the same art reads <= 13.1,
# the button art >= 59.8 (font.HIP, boot.HIP, the menus); between the two is reported.
PLATFORM_ART_ERR, PLATFORM_ART_SAME = 40, 20
# Textures the platforms name apart, mod name -> Xbox name: the talk glyph's model
# (fx_glyph_talk, fx_glyph_talkother) names Btn_gc_r on GameCube, Btn_xb_r on Xbox. A model
# finds its texture by the RWTX asset's name - retail's Btn_xb_r payload names nothing (an
# empty name field) - so retail's payload leaves as is under the mod's asset name.
PLATFORM_PAIRS = {"Btn_gc_r.RW3": "Btn_xb_r.RW3"}


def models_of(data, en):
    """{name: payload} of an archive's MODL assets (a name repeated keeps its last)."""
    return {e["name"]: payload(data, e["off"], e["size"])
            for e in parse_ahdr(data) if e["type"] == "MODL"}


def platform_models(rels=None, *, ids=None):
    """F75 for MODL: {(rel, assetID): the Xbox original's payload} for each model the mod
    ships as its GameCube original that names a PLATFORM_PAIRS texture - its shape is that
    art's (the talk glyph: a half disc on GameCube) - with the Xbox texture's name in it
    swapped for the mod's asset name (same length), which is how a model finds its texture."""
    refs = {g[:-4].encode(): x[:-4].encode() for g, x in PLATFORM_PAIRS.items()}
    lookup, record = _platform_lookup("modl", rels, models_of, ids)
    subs = {}
    for p, rel in walk_archives(MOD_ROOT):
        if rels is not None and rel not in rels:
            continue
        with open(p, "rb") as fh:
            d = fh.read()
        for e in parse_ahdr(d):
            if e["type"] != "MODL":
                continue
            raw = payload(d, e["off"], e["size"])
            pair = [(g, x) for g, x in refs.items() if g + b"\0" in raw]
            if len(pair) != 1:
                continue
            g, xname = pair[0]
            x, _why = lookup(rel, e, raw)
            if x is not None and x.count(xname) == 1 and len(g) == len(xname):
                record(rel, e, x)
                subs[(rel, e["id"])] = x.replace(xname, g)
    return subs


def platform_textures(rels=None, *, ids=None):
    """F75 for RWTX. ({(rel, assetID): the Xbox original's payload}, census Counter,
    [(rel, name, error) between the thresholds]) over the mod's rels (None: all). Selected:
    the mod's payload is its GameCube original's and the Xbox original is other art - the
    same size, decoded `rgba_error` above PLATFORM_ART_ERR - or a PLATFORM_PAIRS name."""
    lookup, record = _platform_lookup("rwtx", rels, rwtx_of, ids)
    subs, census, between, errs = {}, Counter(), [], {}
    for p, rel in walk_archives(MOD_ROOT):
        if rels is not None and rel not in rels:
            continue
        with open(p, "rb") as fh:
            d = fh.read()
        for e in parse_ahdr(d):
            if e["type"] != "RWTX" or not e["size"]:
                continue
            raw = payload(d, e["off"], e["size"])
            pair = PLATFORM_PAIRS.get(e["name"])
            x, why = lookup(rel, e, raw, pair)
            if x is None:
                census[why] += 1
                continue
            if pair:
                record(rel, e, x, pair)
                subs[(rel, e["id"])] = x
                census["xbox-original"] += 1
                continue
            key = (raw, x)
            if key not in errs:
                g, xx = gc_rwtx_body(raw), xbox_rwtx_body(x)
                errs[key] = ("undecodable" if g is None or xx is None else
                             "resized" if (g["w"], g["h"]) != (xx["w"], xx["h"]) else
                             rgba_error(gc_level_rgba(g, 0), xbox_level_rgba(xx, 0)))
            err = errs[key]
            if isinstance(err, str) or err is None:
                census[err or "invisible"] += 1
            elif err > PLATFORM_ART_ERR:
                record(rel, e, x)
                subs[(rel, e["id"])] = x
                census["xbox-original"] += 1
            elif err > PLATFORM_ART_SAME:
                between.append((rel, e["name"], err))
                census["between"] += 1
            else:
                census["same-art"] += 1
    return subs, census, between


def f75_ids():
    """Maintainer only. [mod archive, asset ID, Xbox archive] per proven choice."""
    if PLAYER_F75 is not None:
        raise ValueError("cannot derive F75 identifiers in the player patcher")
    ids = {"text": [], "rwtx": [], "modl": [], "sound": []}
    platform_texts(ids=ids["text"])
    platform_textures(ids=ids["rwtx"])
    platform_models(ids=ids["modl"])
    with open(os.path.join(MOD_ROOT, RB03_HOP), "rb") as fh:
        ids["sound"] = [[RB03_HOP, sid, RB03_HOP.lower()] for sid in rb03_stock_sounds(fh.read())]
    return {group: sorted(rows) for group, rows in ids.items()}


# ------------------------------------------------------------------ package
# Phase 5. The merged tree is retail Xbox with the mod laid over it, exactly as the mod
# lies over the GameCube disc (PLAN P7): a file the mod ships replaces retail's, and
# one it does not ship stays retail's (plat.HIP, b2/b201.HOP, the .xmv) - default.xbe too,
# media-patched (F69).

# The mod's files the package leaves out, each with the reason the manifest records.
NOT_PACKAGED = (
    (lambda rel: rel.startswith("mn-pal/"),
     "PAL-only menus: the USA xbe builds archive paths from a scene id and never names "
     "mn-pal (the user's decision, 2026-09-24)"),
    (lambda rel: rel.lower().endswith(".bik"),
     "GameCube Bink video: the Xbox plays .xmv - `package --xmv DIR` ships the port `xmv "
     "--emit DIR` wrote in its place; without it retail's .xmv stays (F68)"),
)

# The package's xbe patches, each (what, retail's bytes, the patched bytes) - a context
# found exactly once in .text. F69: XAPI's media check `call; test eax, eax; jge` is
# extract-xiso's pattern; its jge taken means an authenticated disc, the jmp keeps the game.
# F70: zUIFontEventCB reads the text id of Visible (3, 503) and SetText (334) as
# `(U32)toParam[0]` - fld + _ftol2, the float's *value* - where the GameCube reads its bits;
# `mov eax, [eax]` (+ 5 nops for the call) reads the bits, as the mod's 807 SetText expect.
# F73: GivePowerUp's store `PowerUp[(S32)param] = 1` (unbounded, as on the GameCube) calls
# the cave instead - in the player's event callback (0x47444, `bl` = its return value 1)
# and in 0x18D40's, the other handler of event 0x101.
XBE_START_AT = 0xAB8      # F86: just after the GivePowerUp table's sentinel
XBE_BLOOM_AT = 0xB00      # F76: its (scene, strength) rows follow it
XBE_ENTRAIL_AT = 0xD80    # F77: after the bloom rows
XBE_SNDBANK_AT = 0xDA0    # F78: after the entrail hook
XBE_TEXTBOX_AT = 0xDD0    # F79: after the sound-bank hook
XBE_GRUP_AT = 0xDF0       # F81: after the text-box hook; two entries, random and in order
XBE_BOSS_AT = 0xE10       # F81: after the group hooks; two entries, Sandy and Patrick
XBE_BOWL_AT = 0xE50       # F86: after the boss hooks
XBE_FLAGS_AT = 0xE70      # F86: DELUXE 1.1's two flag bytes (Floaty, then Bowl), zero at boot as its sbss
XBE_BANKDROP_AT = 0xE80   # F87: the sound-bank removal, after the flags
XBE_SM05_AT = 0xED0       # F93: camera fog setup immediately before particle rendering
XBE_SM05_HOOK = bytes.fromhex(
    "a1005e2a00 85c0 742c"             # no current scene: tail-call the original
    "813835304d53 7524"                # likewise outside SM05
    "56 8b35e09a2700 ffb66c060000"    # save esi and the camera fog colour
    "c7866c060000000000ff"             # black contributes nothing to additive sprites
    "e8f37e1000"                       # call 0x118df0 with the existing fog distances
    "8f866c060000 5e c3"               # restore the colour and esi
    "e9e67e1000")                      # jmp 0x118df0
XBE_SNDI_TYPE = 0x266970  # file offset of SNDI's 40-byte asset type descriptor (.data VA 0x275FB0)
XBE_PATCHES = (
    ("SM05 particle fog", "e898c00600e893ff00006a016a0c", "e898c00600e87380f0ff6a016a0c"),
    ("media check", "e8cafdffff85c07d", "e8cafdffff85c0eb"),
    ("zUIFont Visible text id", "85c08b7424147410d900e81c6f0a00", "85c08b74241474108b009090909090"),
    ("zUIFont SetText text id", "8b44241c85c07449d900e8c36e0a00", "8b44241c85c074498b009090909090"),
    ("GivePowerUp store", "d902e8c8441a005ec680fd472a0001", "d902e8c8441a005ee88278ffff9090"),
    ("player GivePowerUp store", "d906e8256217008898fd472a00", "d906e825621700e8e095fcff90"),
    # F74: ZDSP_doCommand's SNDMOD_SET (the MonoSound/StereoSound events) only reports
    # gSnd.stereo - the Xbox dropped iSndStereo, its sound mode being the dashboard's. The mod
    # keeps Checkpoint Challenge in it ("Sound mode" == 0), so store *indata when it is 0 or 1
    # as the GameCube does, then report it through SNDMOD_GET's case (0x18B37).
    ("sound mode set", "85ff0f84340100008b15a88e350089175fb8010000005ec3",
     "8b0683f8017705a3a88e350085ff74e8ebdecccccccccccc"),
    # F76: the bloom's strength is set per scene by a compare tree over retail's ids
    # (0x104380 -> 0x381c28; 0x172142 blends a 160x120 target at strength*255) whose default
    # is 1.0, its maximum - every scene the mod adds. Enter XBE_BLOOM_HOOK first.
    ("bloom by scene", "a1005e2a008b003d38304248",
     "e9" + struct.pack("<i", XBE_BLOOM_AT - (0x104380 - 0x10000 + 5)).hex() + "90903d38304248"),
    # F77: zFX's entrails - particles bound to hovering_platform_wheel_bind and
    # plat_support_double_bind - live in a table (0x297c68, count 0x3729c0) that only
    # setup_entrails (0x60020, in the loaders after this setup) writes; no scene exit empties
    # it, and the menu's load never rebuilds it. So MNU3 updates the last scene's freed
    # platforms and faults once their memory is reused (a quit from db07: `entity->model` read
    # 0x3F76E628, a float). Every scene's setup (0x104670) enters XBE_ENTRAIL_HOOK first.
    ("entrails at scene setup", "83ec38538b5c2440558b6c2448",
     "e9" + struct.pack("<i", XBE_ENTRAIL_AT - (0x104670 - 0x10000 + 5)).hex() + "909090558b6c2448"),
    # F78/F87: one scene may have two banks, or empty SNDIs. The first sound can be in
    # another archive (EX03 -> GL03, EX05 -> BC03). Only the asset unload knows ownership.
    ("guard SNDI load", "8bfbe82b10160085c05f5e750f",
     "8bfbe8" + struct.pack("<i", XBE_SNDBANK_AT - 0x2295).hex() + "85c05f5e750f"),
    # Stop voices as before, then return at 0x1732BD without blindly popping the top bank.
    ("stop voices without popping", "7ceaa1301c38008b3c8544053700", "7ceaeb5e1c38008b3c8544053700"),
    ("skip NULL bank name", "8be8687cd3260055e859910400",
     "8be8e9" + struct.pack("<i", XBE_SNDBANK_AT + 24 - (0x17359C - 0x10000 + 5)).hex() + "55e859910400"),
    # F79: ztextbox::load looks its backdrop texture up (xSTFindAsset) and reads the result with
    # no NULL check, as the GameCube does - where a read of address 0 does not fault. hbc1's two
    # text boxes (SHADYSHOALSTIMER_TXBX_01, TIMER_TEXTBOX0) name 0x8A67FA81, which no archive
    # defines (the load into hbc1 froze). XBE_TEXTBOX_HOOK leaves the texture 0 instead.
    ("text box backdrop not there", "5350e8db2b05008b1083c4088996cc000000",
     "5350e8db2b0500e9" + struct.pack("<i", XBE_TEXTBOX_AT - (0x110E35 - 0x10000 + 5)).hex() + "8996cc000000"),
    # F81: zGroupEventCB picks an item of a random group as rand % itemCount, of an in-order one
    # as (last + 1) % itemCount - a divide error for a group of 0 items, where PowerPC divwu by
    # 0 does not trap. The mod's CHEST_RAND_GROUP_R4 (ex/exts.HIP, gl/gl03.HIP) has 0 items -
    # retail has no empty random group. Every use of the pick returns on itemCount 0 first, so
    # XBE_GRUP_HOOK skips only the divide; the random state still advances, as on the GameCube.
    ("group pick, random", "a3f41d3100f7f389542418",
     "a3f41d3100e9" + struct.pack("<i", XBE_GRUP_AT - (0x140057 - 0x10000 + 5)).hex() + "90"),
    ("group pick, in order", "4033d2f7f3895718",
     "4033d2e9" + struct.pack("<i", XBE_GRUP_AT + 15 - (0x140071 - 0x10000 + 5)).hex()),
    # F81: the bosses' hiddenByCutscene sets flags and sends event 0x55 to each health pickup
    # their setup looked up by name (Sandy PKUP:HEALTH_01..03 at +0xd58, Patrick 01..02 at
    # +0x1900), with no NULL check on either platform. The mod's b102 and b202 have none of
    # them (the warps froze, CR2 0x16C). XBE_BOSS_HOOK skips a slot left NULL.
    ("boss pickups, Sandy", "bb010000008b078b886c010000",
     "bb01000000e9" + struct.pack("<i", XBE_BOSS_AT - (0xC5C66 - 0x10000 + 5)).hex() + "909090"),
    ("boss pickups, Patrick", "33ff8b068b886c010000",
     "33ffe9" + struct.pack("<i", XBE_BOSS_AT + 32 - (0xAB983 - 0x10000 + 5)).hex() + "909090"),
    # F86: DELUXE 1.1 patches main.dol (mod.json IpsPatchBase64) where 1.0.5 poked code through
    # GivePowerUp: PlayerAbsControl's x0.1 while bowling is skipped when the Bowl flag is set
    # (XBE_BOWL_HOOK), and dampen_velocity zeroes the Y velocity iff the Floaty flag is 1 - its
    # two sign tests replaced, as 1.1's `li r4, 1` / `lbz r0, flag` / `bne` does.
    ("Free Bubble Bowl Aim flag", "8b5548d80df8d52600d9542468",
     "8b5548e9" + struct.pack("<i", XBE_BOWL_AT - (0x2B5EF - 0x10000 + 5)).hex() + "90d9542468"),
    ("Floaty Bubble Spin flag",
     "d94104d81ddcd42600dfe0f6c4057a07ba01000000eb0233d2d9442408d81ddcd42600dfe0f6c4057a07b801000000eb0233c03bd07403897104",
     "803d" + struct.pack("<I", 0x10000 + XBE_FLAGS_AT).hex() + "01" "7531" + "90" * 46 + "897104"),
    # F86: Xbox Start sends 0x47 then synthesises 0x3F on the same UI. In HB00
    # that second event toggles the highlighted option just as the prompt opens.
    # Redirect only this second call. Explicit A uses 0x11669A.
    ("HB00 Start on a game option", "53b83f0000008bcbe88cdc0100",
     "53b83f0000008bcbe8" + struct.pack("<i", XBE_START_AT - (0x1165F4 - 0x10000)).hex()),
)

# F76: each world's retail bloom strength - the median (high) of its retail scenes' values in
# the xbe's tree (tmp/tools/bloom.py evaluates it) - for the scenes the mod adds to it. EX has
# no retail world: the median of all 54 retail levels (None). The user's decision, 2026-09-25.
XBE_BLOOM_WORLD = {"B1": 0.5, "B2": 0.15, "B3": 0.7, "BB": 0.3, "BC": 0.15, "DB": 0.5, "GL": 0.3,
                   "GY": 0.7, "HB": 0.5, "JF": 0.3, "KF": 0.8, "RB": 0.5, "SM": 0.15, None: 0.5}
# A white world blinds at its world's strength, as retail's snow would (SM02/SM03 get 0): set by
# eye in the run against Dolphin (the user, 2026-09-25 - DB07's paper blinding at 0.5, "way
# better" at 0.10, left at 0 like the snow). KF06 at Kelp Forest's 0.8 read "kinda bright", 0.2
# "much better", set at 0.4 (the user, 2026-09-26, the bloom tour); B306 and B309 at the B3 world's 0.7 too.
# HB15 at Bikini Bottom's 0.5 read "demais", set at 0.2; GL04 at Goo Lagoon's 0.3 set at 0 (the user,
# 2026-09-27, the added-scene tour). DB05 is a retail id, but retail cut the level (the user; a warp
# into retail's DB05 freezes) and its table sends it to the 1.0 default like an added scene: the
# mod's DB05 at 1.0 read "holy hell this is bright", 0.5 still bright, 0.2 set (the user, 2026-09-28), 0 looked better than 0.2, 0.1 tried, back at 0.2 (the user, 2026-09-29).
# HB01, the Bikini Bottom hub, keeps retail's tree value but the user set 0.1, then 0.2 there (2026-09-29).
XBE_BLOOM_SCENE = {"DB07": 0.0, "KF06": 0.4, "B306": 0.4, "B309": 0.4, "HB15": 0.2, "GL04": 0.0,
                   "DB05": 0.2, "HB01": 0.2}


def bloom_scenes():
    """F76: the scenes the bloom hook's table gives a row - every scene the mod adds, and each
    scene the run set by eye."""
    return mod_new_scenes() | set(XBE_BLOOM_SCENE)


def bloom_strength(scene):
    """F76: the bloom strength the package gives a scene of bloom_scenes()."""
    return XBE_BLOOM_SCENE.get(scene, XBE_BLOOM_WORLD.get(scene[:2], XBE_BLOOM_WORLD[None]))
# The user's decision: 0.2 everywhere the bloom is not 0 (2026-09-29), then no bloom at all (2026-10-08,
# "nao gostei" of 0.2) - 0 is retail's own value for its snow (SM02/SM03). The wrapper calls the table and
# retail's compare tree as a subroutine (the tree only compares, stores [0x381c28] and returns - no
# stack use, no other writer of the float) and then turns any non-zero result into XBE_BLOOM_ALL.
# The per-scene table stays: setting XBE_BLOOM_ALL back to a non-zero value restores the run's tuning.
XBE_BLOOM_ALL = 0.0
XBE_BLOOM_WRAP = 26
_B = XBE_BLOOM_AT + XBE_BLOOM_WRAP
XBE_BLOOM_HOOK = bytes.fromhex(
    "e8" + struct.pack("<i", _B - (XBE_BLOOM_AT + 5)).hex() +   # call the table + retail's tree
    "8b0d281c3800" "85c9" "740a"                # ecx = the bloom; 0 -> leave it
    "c705281c3800" + struct.pack("<f", XBE_BLOOM_ALL).hex() + "c3" +   # else [0x381c28] = XBE_BLOOM_ALL; ret
    "a1005e2a00" "8b00"                         # eax = the scene id (the two instructions replaced)
    "56" "be" + struct.pack("<I", 0x10000 + _B + 45).hex() +   # push esi; esi = rows
    "8b0e" "85c9" "7414" "39c1" "7405"          # next: ecx = id; jz 0 -> retail's; cmp; je found
    "83c608" "ebf1"                             # esi += 8; jmp next
    "8b4e04" "890d281c3800" "5e" "c3"           # found: [0x381c28] = strength; pop esi; ret
    "5e" "e9" + struct.pack("<i", 0x104387 - (0x10000 + _B + 45)).hex())  # retail's tree
XBE_TEXTBOX_HOOK = bytes.fromhex(
    "83c408" "85c0"                             # pop the lookup's arguments; the asset found?
    "0f84" + struct.pack("<i", 0x110E40 - (0x10000 + XBE_TEXTBOX_AT + 11)).hex() +   # no: texture stays 0
    "8b10" "e9" + struct.pack("<i", 0x110E3A - (0x10000 + XBE_TEXTBOX_AT + 18)).hex())   # yes: as retail
# F78/F87: 0x12260 allocates one copy of SNDI and returns that same pointer to the packer.
# Returning 0 to 0x12295 frees it before registration. No empty slots or write to 0x370580.
XBE_SNDBANK_HOOK = bytes.fromhex(
    "8b070b4704" "740e"                         # sounds | streams == 0 -> reject
    "833d301c38000e" "7305"                     # unsigned count >= 14 -> reject
    "e9" + struct.pack("<i", 0x1732C0 - (0x10000 + XBE_SNDBANK_AT + 21)).hex() +
    "31c0c3"                                    # reject: xor eax, eax; ret
    "85ed740a" "687cd32600"                     # +24: setup sweep, name present -> push "MNU5"
    "e9" + struct.pack("<i", 0x1735A1 - (0x10000 + XBE_SNDBANK_AT + 38)).hex() +
    "83c408"                                    # absent: pop lookup args and skip strstr
    "e9" + struct.pack("<i", 0x173647 - (0x10000 + XBE_SNDBANK_AT + 46)).hex())
# The SNDI unload callback receives the actual bank. Remove that pointer, compact even
# on out-of-order unload, then use retail's complete sample and buffer cleanup. Its
# epilogue restores edi and esi from the two pushes here (as in 0x173240).
XBE_BANKDROP = bytes.fromhex(
    "56578b7c240c" "a1301c380089c1"             # edi = bank, eax = ecx = count
    "49780b" "393c8d48053700" "75f4"            # --ecx; negative -> missing; loop until match
    "eb03" "5f5ec3"                             # found -> compact; missing -> return
    "48a3301c3800" "39c17d11"                   # count = --eax; ecx >= eax -> clear tail
    "8b148d4c05370089148d4805370041ebeb"        # banks[i] = banks[i+1]; i++; loop
    "c704854805370000000000"                    # banks[count] = NULL
    "e9" + struct.pack("<i", 0x173273 - (0x10000 + XBE_BANKDROP_AT + 73)).hex())
assert len(XBE_SNDBANK_HOOK) == 46 and len(XBE_BANKDROP) == 73
XBE_GRUP_HOOK = bytes.fromhex(
    "85db" "7406" "f7f3" "89542418"             # random: itemCount 0 -> no divide; else as retail
    "e9" + struct.pack("<i", 0x140076 - (0x10000 + XBE_GRUP_AT + 15)).hex() +
    "85db" "7405" "f7f3" "895718"               # in order: the same
    "e9" + struct.pack("<i", 0x140076 - (0x10000 + XBE_GRUP_AT + 29)).hex())
XBE_BOSS_HOOK = bytes.fromhex(
    "8b07" "85c0" "740b" "8b886c010000"         # Sandy: the pickup there? as retail
    "e9" + struct.pack("<i", 0xC5C6E - (0x10000 + XBE_BOSS_AT + 17)).hex() +
    "83c704" "4d"                               # none: the next slot
    "0f85" + struct.pack("<i", 0xC5C66 - (0x10000 + XBE_BOSS_AT + 27)).hex() +
    "e9" + struct.pack("<i", 0xC5CA2 - (0x10000 + XBE_BOSS_AT + 32)).hex() +   # or the loop's end
    "8b06" "85c0" "740b" "8b886c010000"         # Patrick: the same
    "e9" + struct.pack("<i", 0xAB98B - (0x10000 + XBE_BOSS_AT + 49)).hex() +
    "83c604" "4d"
    "0f85" + struct.pack("<i", 0xAB983 - (0x10000 + XBE_BOSS_AT + 59)).hex() +
    "e9" + struct.pack("<i", 0xAB9B7 - (0x10000 + XBE_BOSS_AT + 64)).hex())
# EAX = 0x3F, ECX = UI. Retail's dispatcher immediately overwrites EDX.
# Only the eleven HB00 toggles start with a Select -> Increment link.
XBE_START_HOOK = bytes.fromhex(
    "8b15005e2a00 85d2 741e"                   # no current scene -> dispatch
    "813a30304248 7516"                        # scene id != HB00 -> dispatch
    "80790500 7410 8b5108 85d2 7409"           # no links -> dispatch
    "813a3f000b00 7501 c3"                     # 0x3F -> 0x0B: return to caller's stack cleanup
    "e9" + struct.pack("<i", 0x134280 - (0x10000 + XBE_START_AT + 45)).hex())
XBE_BOWL_HOOK = bytes.fromhex(
    "803d" + struct.pack("<I", 0x10000 + XBE_FLAGS_AT + 1).hex() + "00" "7506"   # the Bowl flag set? skip
    "d80df8d52600"                              # else fmul [0.1], as retail
    "e9" + struct.pack("<i", 0x2B5F5 - (0x10000 + XBE_BOWL_AT + 20)).hex())
XBE_ENTRAIL_HOOK = bytes.fromhex(
    "c705c029370000000000"                      # the entrail count = 0
    "83ec38" "53" "8b5c2440"                    # the setup's first 8 bytes, as they were
    "e9" + struct.pack("<i", 0x104678 - (0x10000 + XBE_ENTRAIL_AT + 23)).hex())   # and on


def mod_new_scenes():
    """The scene ids (HIP stems) of the mod's tree that retail's does not have."""
    stems = lambda root, skip=(): {os.path.basename(rel)[:-4].upper()
                                   for _p, rel in walk_archives(root, skip)
                                   if rel.upper().endswith(".HIP") and len(os.path.basename(rel)) == 8}
    return stems(MOD_ROOT) - stems(GAME_ROOT, NOT_GAME)

# F73: the mod pokes memory through GivePowerUp - an index past PowerUp[2] lands at a fixed
# GameCube address: MaxHealth, cheat_mode and (F86, DELUXE 1.1) the two flag bytes its main.dol
# patch reads; up to 1.0.5 also three PowerPC instructions, which 1.1 no longer sends. The same
# index on the Xbox lands elsewhere (unmapped, or .text read-only under CR0.WP) - the freeze on
# Start Game. The cave writes each index's Xbox counterpart instead: (GameCube index, Xbox VA,
# retail byte there - None in .bss or the header, the byte written, what). A big-endian field's
# byte k is the Xbox's byte 3-k.
XBE_POKES = (
    (3454, 0x2A5578, None, 0x01, "MaxHealth, low byte"),
    (3451, 0x2A557B, None, 0x01, "MaxHealth, high byte"),
    (4415, 0x2A593F, None, 0x01, "cheat_mode, high byte"),
    (43487, 0x10000 + XBE_FLAGS_AT, None, 0x01, "Floaty Bubble Spin flag (GameCube r13-0x700c)"),
    (43488, 0x10000 + XBE_FLAGS_AT + 1, None, 0x01, "Free Bubble Bowl Aim flag (GameCube r13-0x700b)"),
)
def give_powerup_indices(data, ents, en="<"):
    """The (S32) index of every link that sends GivePowerUp (0x101). An xBaseAsset - a payload
    opening with its own assetID - keeps linkCount at +5 and its 32-byte links at the end
    (before LightKit on PLYR): receive u16, send u16, target, four params, argument, source check."""
    out = []
    for e in ents:
        p = data[e["off"]:e["off"] + e["size"]]
        if e["type"] == "PLYR":
            p = p[:-4]  # AssetPLYR.Serialize writes LightKit after SerializeLinks.
        if len(p) < 8 or struct.unpack_from(en + "I", p)[0] != e["id"] or p[5] * 32 > len(p) - 8:
            continue
        for at in range(len(p) - 32 * p[5], len(p), 32):
            if struct.unpack_from(en + "H", p, at + 2)[0] == 0x101:
                f, = struct.unpack_from(en + "f", p, at + 8)
                out.append(int(f) if math.isfinite(f) else f)
    return out


# Sent by the mod, measured to land nowhere the port can name: the cave ignores it.
XBE_POKES_IGNORED = {972356: "boot.HIP ScenePrepare x254 - GameCube 0x804AE559: Alpha of a free xModelInstance in a stale pool"}
# The cave, in the header's zero tail (the loader maps SizeOfHeaders bytes at the base, and
# this CPU has no NX): 0 and 1 stored as retail; else each table row (index, VA, byte) whose
# index matches is written with CR0.WP lifted, as the GameCube's own write patches its code.
XBE_CAVE_AT, XBE_CAVE_TABLE, XBE_HEADERS = 0xA30, 0x10A70, 0xF10
XBE_CAVE = bytes.fromhex(
    "83f801" "7708" "c680fd472a0001" "c3"       # cmp eax, 1; ja +8; PowerUp[eax] = 1; ret
    "56" "be700a0100"                           # push esi; mov esi, XBE_CAVE_TABLE
    "8b5604" "85d2" "7423" "3906" "751a"        # next: edx = va; jz done; cmp [esi], eax; jne skip
    "8a4e08" "50" "9c" "fa" "0f20c0" "50"       # cl = byte; push eax; pushfd; cli; push cr0
    "25fffffeff" "0f22c0" "880a"                # cr0 &= ~WP; [edx] = cl
    "58" "0f22c0" "9d" "58"                     # cr0 back; popfd; pop eax
    "83c60c" "ebd6" "5e" "c3")                  # skip: esi += 12; jmp next; done: pop esi; ret


def _xbe_f93(raw):
    """Patch retail's .text, header hooks and SNDI unload callback. Require each
    instruction pattern exactly once and the original SNDI type descriptor."""
    base, = struct.unpack_from("<I", raw, 0x104)
    nsec, table = struct.unpack_from("<II", raw, 0x11C)
    for i in range(nsec):
        o = table - base + i * 0x38
        text_va, _vsize, text_at, text_size, name_at = struct.unpack_from("<IIIII", raw, o + 4)
        if raw[name_at - base:raw.index(b"\0", name_at - base)] == b".text":
            break
    else:
        raise ValueError("xbe: no .text section")
    out = bytearray(raw)
    # F73's cave: retail's header ends at 0xA24 and its file is zeros up to .text.
    rows = b"".join(struct.pack("<iII", i, va, new) for i, va, _o, new, _w in XBE_POKES)
    cave_end = XBE_CAVE_TABLE - base + len(rows) + 12
    # F76: the bloom hook and its rows, 0-terminated; the id is the u32 the engine compares.
    bloom = XBE_BLOOM_HOOK + b"".join(
        struct.pack("<If", int.from_bytes(s.encode(), "big"), bloom_strength(s))
        for s in sorted(bloom_scenes())) + bytes(8)
    if struct.unpack_from("<I", raw, 0x108)[0] != 0xA24 or any(raw[0xA24:text_at]) \
            or XBE_CAVE_AT + len(XBE_CAVE) > XBE_CAVE_TABLE - base or cave_end > XBE_START_AT \
            or XBE_START_AT + len(XBE_START_HOOK) > XBE_BLOOM_AT \
            or XBE_BLOOM_AT + len(bloom) > XBE_ENTRAIL_AT \
            or XBE_ENTRAIL_AT + len(XBE_ENTRAIL_HOOK) > XBE_SNDBANK_AT \
            or XBE_SNDBANK_AT + len(XBE_SNDBANK_HOOK) > XBE_TEXTBOX_AT \
            or XBE_TEXTBOX_AT + len(XBE_TEXTBOX_HOOK) > XBE_GRUP_AT \
            or XBE_GRUP_AT + len(XBE_GRUP_HOOK) > XBE_BOSS_AT \
            or XBE_BOSS_AT + len(XBE_BOSS_HOOK) > XBE_BOWL_AT \
            or XBE_BOWL_AT + len(XBE_BOWL_HOOK) > XBE_FLAGS_AT \
            or XBE_FLAGS_AT + 2 > XBE_BANKDROP_AT \
            or XBE_BANKDROP_AT + len(XBE_BANKDROP) > XBE_SM05_AT \
            or XBE_SM05_AT + len(XBE_SM05_HOOK) > XBE_HEADERS \
            or XBE_HEADERS > text_at:
        raise ValueError("xbe: the header's tail is not retail's zeros - no room for the cave")
    for _i, va, old, _new, what in XBE_POKES:
        if old is not None and raw[va - text_va + text_at] != old:
            raise ValueError(f"xbe: '{what}' at {va:#x} is not the instruction it was measured on")
    struct.pack_into("<I", out, 0x108, XBE_HEADERS)
    out[XBE_CAVE_AT:XBE_CAVE_AT + len(XBE_CAVE)] = XBE_CAVE
    out[XBE_CAVE_TABLE - base:cave_end - 12] = rows
    out[XBE_START_AT:XBE_START_AT + len(XBE_START_HOOK)] = XBE_START_HOOK
    out[XBE_BLOOM_AT:XBE_BLOOM_AT + len(bloom)] = bloom
    out[XBE_ENTRAIL_AT:XBE_ENTRAIL_AT + len(XBE_ENTRAIL_HOOK)] = XBE_ENTRAIL_HOOK
    out[XBE_SNDBANK_AT:XBE_SNDBANK_AT + len(XBE_SNDBANK_HOOK)] = XBE_SNDBANK_HOOK
    out[XBE_BANKDROP_AT:XBE_BANKDROP_AT + len(XBE_BANKDROP)] = XBE_BANKDROP
    out[XBE_SM05_AT:XBE_SM05_AT + len(XBE_SM05_HOOK)] = XBE_SM05_HOOK
    if raw[XBE_SNDI_TYPE:XBE_SNDI_TYPE + 40] != struct.pack("<4s8xI24x", b"IDNS", 0x12260):
        raise ValueError("xbe: expected retail SNDI descriptor with no unload callback")
    struct.pack_into("<I", out, XBE_SNDI_TYPE + 0x20, base + XBE_BANKDROP_AT)
    out[XBE_TEXTBOX_AT:XBE_TEXTBOX_AT + len(XBE_TEXTBOX_HOOK)] = XBE_TEXTBOX_HOOK
    out[XBE_GRUP_AT:XBE_GRUP_AT + len(XBE_GRUP_HOOK)] = XBE_GRUP_HOOK
    out[XBE_BOSS_AT:XBE_BOSS_AT + len(XBE_BOSS_HOOK)] = XBE_BOSS_HOOK
    out[XBE_BOWL_AT:XBE_BOWL_AT + len(XBE_BOWL_HOOK)] = XBE_BOWL_HOOK
    for what, old, new in XBE_PATCHES:
        old, new = bytes.fromhex(old), bytes.fromhex(new)
        hits = []
        at = raw.find(old, text_at, text_at + text_size)
        while at >= 0:
            hits.append(at)
            at = raw.find(old, at + 1, text_at + text_size)
        if len(hits) != 1:
            raise ValueError(f"xbe: {len(hits)} unpatched '{what}' in .text, want exactly 1")
        out[hits[0]:hits[0] + len(new)] = new
    return bytes(out)


def xbe_patch(raw):
    """Link the hardware-tested F93 hooks into a preloaded section for XeFu."""
    if (len(raw) != 0x28C000 or hashlib.sha1(raw).hexdigest() != "983ffc6d84427996ce35d0d204930ae713113370"
            or struct.unpack_from("<III", raw, 0x104) != (0x10000, 0xA24, 0x3B2500)
            or struct.unpack_from("<II", raw, 0x11C) != (13, 0x10370)):
        raise ValueError("xbe: unexpected US image layout")
    out = bytearray(_xbe_f93(raw))
    if hashlib.sha256(out).hexdigest() != "f41c611a0ff895ffcd8f6394f503b17f473c3dc21f17f364e1dbb1271a92d989":
        raise ValueError("xbe: F93 hooks changed, check the XeFu relocation offsets")
    # Preserve the low twelve bits of every address. Only references crossing
    # the page boundary change. The hook page follows the last retail section.
    page_va = 0x3C3000
    delta = page_va - 0x10000

    def relocate(at, change):
        value, = struct.unpack_from("<I", out, at)
        struct.pack_into("<I", out, at, (value + change) & 0xFFFFFFFF)

    # rel32 operands in retail code, followed by absolute pointers in the
    # Floaty, GivePowerUp, bloom, Bowl and the two flag rows.
    for at in (0x91AA, 0x3744C, 0xF4381, 0x2291, 0x16359D, 0x100E36, 0x130058,
               0x130072, 0xB5C67, 0x9B984, 0x1B5F0, 0x1065F0, 0xF8E59):
        relocate(at, delta)
    for at in (0x3E232, 0xA3F, 0xB23, 0xE52, 0xA98, 0xAA4):
        relocate(at, delta)
    # Calls and branches from the hooks back into retail code.
    for start, ends in ((XBE_START_AT, (45,)), (XBE_BLOOM_AT, (71,)),
                        (XBE_SNDBANK_AT, (21, 38, 46)), (XBE_TEXTBOX_AT, (11, 18)),
                        (XBE_GRUP_AT, (15, 29)), (XBE_BOSS_AT, (17, 27, 32, 49, 59, 64)),
                        (XBE_BOWL_AT, (20,)), (XBE_BANKDROP_AT, (73,)), (XBE_SM05_AT, (45, 58))):
        for end in ends:
            relocate(start + end - 4, -delta)

    # Preserve the scene setup prologue. Both loaders clear the count before
    # tail-calling the original entry, including when returning to the menu.
    out[0xF4670:0xF4678] = raw[0xF4670:0xF4678]
    setup = page_va + XBE_ENTRAIL_AT
    for caller in (0x605AC, 0x70CD8):
        at = caller - 0x10000
        if raw[at:at+5] != struct.pack("<Bi", 0xE8, 0x104670 - caller - 5):
            raise ValueError("xbe: unexpected scene setup call")
        struct.pack_into("<i", out, at+1, setup - caller - 5)
    out[0xD8A:0xD97] = struct.pack("<Bi8x", 0xE9, page_va + 0x180 - setup - 15)

    # The old section table abuts shared page counters. Copy it intact into
    # the vacated header space and give .dlx its own name and counters.
    page = bytearray(0xA30) + out[0xA30:0x1000]
    # Keep the packer's register state across the complete SNDI unload. The
    # first argument is at ESP+36 after PUSHAD. Forward it to F87, then
    # discard that copy only. The packer still owns both original arguments.
    struct.pack_into("<I", out, XBE_SNDI_TYPE + 32, page_va + 0x100)
    page[0x100:0x10F] = (bytes.fromhex("60 ff742424 e8") + struct.pack("<i", XBE_BANKDROP_AT - 0x10A)
                         + bytes.fromhex("83c404 61 c3"))
    # F95. Append two bytes to PLYR's used bits, inside its fixed allocation.
    # Jump (not call) so the retail xSerial locals keep their stack offsets.
    flags = struct.pack("<I", page_va + XBE_FLAGS_AT)

    def branch(offset, destination, opcode=0xE9):
        return struct.pack("<Bi", opcode, destination - (page_va + offset + 5))

    for site, offset, args, routine, after in (
            (0x105FE7, 0x120, b"\x0f\xb7\x15" + flags + bytes.fromhex("52 8d442424"),
             0x162E00, b""),  # write u16, EAX = &serial
            (0x1068E1, 0x140, b"\x68" + flags + bytes.fromhex("6a015a 6a0258 8d4c2418"),
             0x162E80, bytes.fromhex("668125") + flags + b"\x01\x01")):  # read 1 x 2 bytes, mask
        at = site - 0x10000
        displaced = out[at:at+5]
        if displaced != bytes.fromhex("6860f81500"):
            raise ValueError("xbe: unexpected PLYR to CNTR transition")
        code = args + branch(offset + len(args), routine, 0xE8) + after + displaced
        code += branch(offset + len(code), site + 5)
        page[offset:offset+len(code)] = code
        out[at:at+5] = struct.pack("<Bi", 0xE9, page_va + offset - site - 5)
    # HB00 only. The unchecked Checkpoint Challenge event sets a counter
    # but never undoes MonoSound (F74) from the previous slot.
    page[0x180:0x1A2] = (bytes.fromhex("817c240430304248 7513 66c705") + flags
                         + bytes.fromhex("0000 c705a88e350001000000") + branch(0x19D, 0x104670))
    out[0xA30:0x1000] = bytes(0x1000 - 0xA30)
    out[0xA30:0xD08] = raw[0x370:0x648]
    struct.pack_into("<II", out, 0x108, 0xD50, delta + len(page))
    struct.pack_into("<II", out, 0x11C, 14, 0x10A30)
    digest = hashlib.sha1(struct.pack("<I", len(page)) + page).digest()
    struct.pack_into("<9I20s", out, 0xD08, 7, page_va, len(page), len(out), len(page),
                     0x10D40, 0, 0x10D48, 0x10D4A, digest)
    out[0xD40:0xD44] = b".dlx"
    return bytes(out) + page


# FATX, the Xbox HDD's file system: a name is at most 42 characters from this set.
FATX_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
                 "!#$%&'()-.@[]^_`{}~ ")


def boot_card_cull(raw):
    """F92: preserve the converted boot.HIP and change only the card's existing PIPT flags."""
    tables = [e for e in parse_ahdr(raw) if e["type"] == "PIPT"]
    if len(tables) != 1:
        raise ValueError("boot.HIP: expected one PIPT")
    table = tables[0]
    off = table["off"]
    rows = pipt_entries(raw[off:off + table["size"]], "<")
    cards = [(i, mask, flags) for i, (model, mask, flags) in enumerate(rows) if model == 0xD2FBA916]
    if len(cards) != 1 or cards[0][1:] != (0xFFFFFFFF, 0x00990042):
        raise ValueError("boot.HIP: missing, duplicate or unexpected gold_card_fixed.dff PIPT row")
    index, _, flags = cards[0]
    result = bytearray(raw)
    struct.pack_into("<I", result, off + 4 + 12 * index + 8, flags | PIPT_CULL_BACK_FLAGS)
    return bytes(result)


def package_plan(xmv_dir=None):
    """({rel: (source, path)}, [(rel, reason)]) - what `package` would copy, read-only.

    source is `retail` (GAME_ROOT), `patched` (GAME_ROOT's default.xbe, which `package`
    writes through xbe_patch - F69, F70), `mod` (MOD_ROOT, copied as is: sb.ini is retail's
    plus the mod's one Menu12 line), `converted` (OUTDIR - every archive the mod
    ships) or, given xmv_dir, `xmv` (xmv_dir/<xmv_rel> - each .bik's port, replacing
    retail's movie or joining it). Nothing is dropped silently: every file of either
    tree is in the plan or in the excluded list with its reason. Raises ValueError on
    a name the Xbox cannot hold - FATX is case-insensitive and 42 characters long -
    and on an xmv_dir that lacks a port: a package has all of the mod's video or none."""
    plan, excluded = {}, []
    for rel, p in walk_files(GAME_ROOT, NOT_GAME):
        if rel in NOT_GAME_FILES:
            excluded.append((rel, "not game data"))
        else:
            plan[rel] = ("patched" if rel == "default.xbe" else "retail", p)
    spelled = {rel.lower(): rel for rel in plan}
    for rel, p in walk_files(MOD_ROOT):
        reason = next((why for match, why in NOT_PACKAGED if match(rel)), None)
        if reason is None and os.path.getsize(p) == 0:
            reason = "zero-byte junk from the author's working folders (is_valid)"
        if reason:
            excluded.append((rel, reason))
            continue
        if spelled.get(rel.lower(), rel) != rel:
            raise ValueError(f"{rel}: retail spells it {spelled[rel.lower()]}, and FATX "
                             f"is case-insensitive")
        plan[rel] = (("converted", os.path.join(OUTDIR, rel)) if rel.lower().endswith(ARCHIVE_EXT)
                     else ("mod", p))
    if xmv_dir:
        for k, (rel, why) in enumerate(excluded):
            if rel.lower().endswith(".bik"):
                port = xmv_rel(rel, plan)
                path = os.path.join(xmv_dir, *port.split("/"))
                if not os.path.isfile(path):
                    raise ValueError(f"{rel}: no XMV port at {path} - run xmv --emit {xmv_dir}")
                plan[port] = ("xmv", path)
                excluded[k] = (rel, "GameCube Bink video: ships as its XMV port, fmv/<name>.xmv "
                                    "under retail's spelling (xmv --emit, F68)")
    for rel in plan:
        for part in rel.split("/"):
            if len(part) > 42 or not set(part) <= FATX_CHARS:
                raise ValueError(f"{rel}: '{part}' is not a FATX name (42 characters of "
                                 f"letters, digits and !#$%&'()-.@[]^_`{{}}~ space)")
    return plan, sorted(excluded)


def stale_outputs(rels):
    """{rel: why} for each converted archive out/ may hold from an older run: verify
    reads the bytes, not which run wrote them, so a conversion that failed (a timeout
    before Save) leaves the previous driver's output passing it. Judged by the last real
    conversion's record - the one that wrote out/ - against today's source and driver."""
    log = load_convert_log(residue_only=False)
    stale = {}
    for rel in rels:
        prev = log.get("mod:" + rel)
        try:
            st = os.stat(os.path.join(MOD_ROOT, rel))
        except OSError:
            st = None
        if prev is None:
            stale[rel] = "no conversion record"
        elif prev.get("status") != "ok":
            stale[rel] = f"last conversion {prev.get('status')}: {prev.get('error')}"
        elif st is None or (prev.get("src_size"), prev.get("src_mtime")) != (st.st_size, int(st.st_mtime)):
            stale[rel] = "source changed since its conversion"
        elif prev.get("driver_sig") != driver_sig(*(prev.get(k) for k in (
                "rwtx_dir", "sound_dir", "geom_dir", "csn_dir", "text_dir"))):
            stale[rel] = "driver or an emit index changed since its conversion"
    return stale


def package(recs, xmv_dir=None):
    """`package [--xmv DIR]`: write the merged tree to PACKAGE_DIR, and manifest.json beside it.

    Refuses unless `verify` passes - a package is the sweep's artifact, and verify is
    what says the sweep is whole - and unless the converted archives are exactly the
    ledger's valid mod archives the plan keeps; with --xmv, unless every port is there
    and rebuilds byte-exact (`xmv --oracle` is the full check); and unless out/ is the last
    good conversion of today's source and driver (stale_outputs). Rebuilt from scratch each
    run into PACKAGE_DIR.new and swapped in whole; a PACKAGE_DIR without our manifest.json
    is not ours to delete, so it refuses."""
    try:
        plan, excluded = package_plan(xmv_dir)
        for rel, (source, path) in plan.items():
            if source == "xmv":
                with open(path, "rb") as fh:
                    raw = fh.read()
                if xmv_build(xmv_parse(raw)) != raw:
                    raise ValueError(f"{path}: does not rebuild byte-exact - re-run xmv --emit")
    except ValueError as ex:
        print(f"package: {ex}", file=sys.stderr)
        return 2
    dropped = {rel for rel, _ in excluded}
    want = {r["rel"] for r in recs.values()
            if r["tree"] == "mod" and is_valid(r) and r["rel"] not in dropped}
    got = {rel for rel, (source, _) in plan.items() if source == "converted"}
    if want != got:
        print(f"package: converted archives differ from the ledger - only in the plan "
              f"{sorted(got - want)[:5]}, only in the ledger {sorted(want - got)[:5]}",
              file=sys.stderr)
        return 2
    rc = verify(recs)
    if rc:
        print(f"package: verify exited {rc} - nothing packaged", file=sys.stderr)
        return rc
    stale = stale_outputs(sorted(got))
    if stale:
        for rel, why in sorted(stale.items())[:10]:
            print(f"  ! {rel}: {why}", file=sys.stderr)
        print(f"package: {len(stale)} archives in out/ are not the last good conversion of "
              f"today's source and driver - re-run convert", file=sys.stderr)
        return 2

    # Built beside the old package and swapped in whole: an interrupted run (a full disk,
    # an xbe that refuses its patch, Ctrl-C) leaves the previous package as it was. The
    # marker makes a leftover .new ours to delete - nothing else is.
    manifest_path = os.path.join(PACKAGE_DIR, "manifest.json")
    if os.path.exists(PACKAGE_DIR) and not os.path.exists(manifest_path):
        print(f"package: {PACKAGE_DIR} exists without a manifest.json - not ours, "
              f"refusing to replace it", file=sys.stderr)
        return 2
    staging = PACKAGE_DIR + ".new"
    marker = os.path.join(staging, ".hport-partial")
    if os.path.exists(staging):
        if not os.path.exists(marker):
            print(f"package: {staging} exists without our marker - not ours, refusing",
                  file=sys.stderr)
            return 2
        shutil.rmtree(staging)
    os.makedirs(staging)
    open(marker, "wb").close()

    files, by_source = [], Counter()
    t0 = time.time()
    try:
        for rel in sorted(plan):
            source, src = plan[rel]
            dst = os.path.join(staging, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            h, size = hashlib.sha1(), 0
            with open(src, "rb") as fi:
                if source == "patched":
                    chunks = [xbe_patch(fi.read())]
                elif rel == "boot.HIP":
                    chunks = [boot_card_cull(fi.read())]
                else:
                    chunks = iter(lambda: fi.read(1 << 20), b"")
                with open(dst, "wb") as fo:
                    for chunk in chunks:
                        h.update(chunk)
                        fo.write(chunk)
                        size += len(chunk)
            files.append({"rel": rel, "source": source, "size": size, "sha1": h.hexdigest()})
            by_source[source] += size
    except (ValueError, OSError) as ex:
        shutil.rmtree(staging, ignore_errors=True)
        print(f"package: {ex} - nothing packaged, {PACKAGE_DIR} left as it was", file=sys.stderr)
        return 2
    total = sum(by_source.values())
    # Every retail game file is in the plan under its own rel - as itself or replaced.
    retail_bytes = sum(os.path.getsize(os.path.join(GAME_ROOT, rel)) for rel in plan
                       if os.path.exists(os.path.join(GAME_ROOT, rel)))
    with open(os.path.join(staging, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump({"version": DELUXE_VERSION, "retail_root": GAME_ROOT, "mod_root": MOD_ROOT, "total_bytes": total,
                   "bytes_by_source": dict(by_source),
                   "files": files,
                   "excluded": [{"rel": rel, "reason": why} for rel, why in excluded]},
                  fh, indent=1)
    os.remove(marker)
    if os.path.exists(PACKAGE_DIR):
        shutil.rmtree(PACKAGE_DIR)
    os.replace(staging, PACKAGE_DIR)

    gib = lambda n: f"{n / 2**30:.3f} GiB"
    print(f"\npackage: {len(files)} files, {gib(total)} ({total:,} B) in {time.time() - t0:.0f} s "
          f"-> {PACKAGE_DIR}")
    for source, n in by_source.most_common():
        print(f"  {source:10} {sum(f['source'] == source for f in files):>4} files  {gib(n)}")
    print(f"  retail's own tree (the same files): {gib(retail_bytes)}")
    print(f"  excluded {len(excluded)}:")
    for why, n in Counter(why for _, why in excluded).most_common():
        print(f"    {n:>3}  {why}")
    return 0


# --------------------------------------------------------------------- main


def safe_console():
    """Make stdout/stderr lossless on a console that cannot encode the text.

    Driver messages carry whatever the archive contained: a fault inside a
    corrupted header yields U+FFFD, and a type code or asset name read out of the
    file can hold any byte. Under a cp1252 console an unencodable character is
    not cosmetic - print() raises UnicodeEncodeError and takes the sweep with it.
    Escapes keep every character, on any codepage, so nothing has to be guessed.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, OSError):
            pass


def paths_overlap(a, b):
    a, b = Path(a).resolve(), Path(b).resolve()
    return a == b or a in b.parents or b in a.parents


def main():
    safe_console()
    ap = argparse.ArgumentParser(prog="hport", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("verb", nargs="?", default="report",
                    choices=["scan", "convert", "report", "residual", "verify",
                             "compare", "classify", "rwtx", "sound", "jsp", "geom", "csn",
                             "text", "package", "xmv"])
    ap.add_argument("--selftest", action="store_true", help="validate the parser (Phase 0)")
    ap.add_argument("--force", action="store_true", help="redo even when unchanged")
    ap.add_argument("--archive", action="append", default=[], metavar="REL",
                    help="convert: mod-relative archive path (repeatable)")
    ap.add_argument("--all", action="store_true", help="convert: every valid mod archive")
    ap.add_argument("--residue-only", action="store_true",
                    help="convert: open and classify only, never write output")
    ap.add_argument("--timeout", type=int, default=1800,
                    help="convert: seconds allowed per archive (default 1800)")
    ap.add_argument("--tsv", metavar="PATH",
                    help="compare | classify | sound | jsp | geom | csn: write the per-row detail "
                         "to PATH (nothing is written without it)")
    ap.add_argument("--emit", metavar="DIR",
                    help="rwtx | sound | geom | csn | text: write the transcoded payloads and an "
                         "index.tsv to DIR for the driver's --rwtx / --sound / --geom / --csn / --text; "
                         "xmv: write the mod's video as XMV to DIR for package --xmv "
                         "(nothing is written without it)")
    ap.add_argument("--converted", action="store_true",
                    help="compare: set every asset IP converted in out/ against its "
                         "retail twin (Phase 1/2's semantic check; read-only)")
    ap.add_argument("--oracle", action="store_true",
                    help="rwtx | sound | geom | csn: decode every transcode and its retail "
                         "twin and report the error per target (read-only, slow); xmv: FFmpeg "
                         "reads every port, set against its Bink source")
    ap.add_argument("--rwtx", metavar="DIR",
                    help="convert: substitute the transcoded payloads emitted to "
                         "DIR (python hport.py rwtx --emit DIR). Its index.tsv is "
                         "part of the resume key, so re-emitting invalidates")
    ap.add_argument("--sound", metavar="DIR",
                    help="convert: substitute the sound transcodes emitted to DIR "
                         "(python hport.py sound --emit DIR); resume-keyed like --rwtx")
    ap.add_argument("--geom", metavar="DIR",
                    help="convert: substitute the re-encoded geometry emitted to DIR "
                         "(python hport.py geom --emit DIR); resume-keyed like --rwtx")
    ap.add_argument("--xmv", metavar="DIR",
                    help="package: ship the mod's video as the XMV ports emitted to DIR "
                         "(python hport.py xmv --emit DIR) instead of retail's")
    ap.add_argument("--csn", metavar="DIR",
                    help="convert: substitute the converted cutscenes emitted to DIR "
                         "(python hport.py csn --emit DIR); resume-keyed like --rwtx")
    ap.add_argument("--text", metavar="DIR",
                    help="convert: substitute the TEXTs emitted to DIR, their font.HIP-only "
                         "includes inline (python hport.py text --emit DIR, F71)")
    args = ap.parse_args()

    # A flag the verb never reads is a silent no-op (`verify --tsv x` writes nothing): say so.
    takes = {"scan": "force", "convert": "all archive csn force geom residue_only rwtx sound text timeout",
             "compare": "tsv converted", "classify": "tsv", "jsp": "tsv", "rwtx": "emit oracle",
             "sound": "tsv emit oracle", "geom": "tsv emit oracle", "csn": "tsv emit oracle",
             "text": "emit", "package": "xmv", "xmv": "emit oracle"}
    ignored = [f"--{k.replace('_', '-')}" for k, v in vars(args).items()
               if k not in ("verb", "selftest") and v != ap.get_default(k)
               and (args.selftest or k not in takes.get(args.verb, "").split())]
    if ignored:
        print(f"{'--selftest' if args.selftest else args.verb}: ignoring {' '.join(ignored)}",
              file=sys.stderr)

    if args.selftest:
        return selftest()

    # A relocated input may now be inside a directory we replace, or contain it.
    outputs = {"scan": (LEDGER, LEDGER + ".tmp"), "convert": (OUTDIR, CONVERT_LOG),
               "package": (PACKAGE_DIR, PACKAGE_DIR + ".new")}
    extra = [getattr(args, flag) for flag in takes.get(args.verb, "").split()
             if flag in ("emit", "tsv") and getattr(args, flag)]
    inputs = (GAME_ROOT, MOD_ROOT) if PLAYER_F75 is not None else (GAME_ROOT, MOD_ROOT, GC_ISO)
    for dest in (*outputs.get(args.verb, ()), *extra):
        for src in inputs:
            if paths_overlap(dest, src):
                ap.error(f"output {dest} overlaps input {src}")

    try:
        recs = load_ledger()
        if args.verb == "scan":
            return scan(recs, args)
    except (ValueError, FileNotFoundError) as ex:
        print(f"{args.verb}: {ex}", file=sys.stderr)
        return 2
    if not recs:
        print("ledger empty - run: hport scan", file=sys.stderr)
        return 2

    verbs = {
        "convert": lambda: convert(args, recs),
        "verify": lambda: verify(recs),
        "compare": lambda: (compare_converted if args.converted else compare)(recs, args),
        "classify": lambda: classify_residue(recs, args),
        "rwtx": lambda: rwtx_verb(recs, args),
        "sound": lambda: (sound_transcode_verb if args.emit or args.oracle
                          else sound_verb)(recs, args),
        "jsp": lambda: jsp_verb(recs, args),
        "geom": lambda: (geom_transcode_verb if args.emit or args.oracle
                         else geom_verb)(recs, args),
        "csn": lambda: csn_verb(recs, args),
        "text": lambda: text_verb(recs, args),
        "report": lambda: view_report(recs) or 0,
        "residual": lambda: view_residual(recs) or 0,
        "package": lambda: package(recs, args.xmv),
        "xmv": lambda: (xmv_transcode_verb if args.emit or args.oracle else xmv_verb)(recs, args),
    }
    try:
        return verbs[args.verb]()
    except Exception:
        # Uncaught, Python exits 1 - convert's "leftover", verify's "failed". A crash is neither.
        import traceback
        traceback.print_exc()
        print(f"{args.verb}: internal error (exit 2)", file=sys.stderr)
        return 2


def scan(recs, args):
    """Both trees, then one save - so a tree that is missing stops the run before
    anything is written (scan_tree raises; main turns that into exit 2)."""
    print(f"ledger: {len(recs)} existing records")
    p, s = scan_tree("base", GAME_ROOT, recs, skip=NOT_GAME, force=args.force)
    print(f"base: {p} parsed, {s} unchanged")
    p, s = scan_tree("mod", MOD_ROOT, recs, force=args.force)
    print(f"mod : {p} parsed, {s} unchanged")
    save_ledger(recs)
    print(f"ledger saved: {LEDGER} ({len(recs)} records)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
