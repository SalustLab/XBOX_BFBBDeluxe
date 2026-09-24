#!/usr/bin/env python3
"""
hport - port pipeline for BFBB DELUXE (GameCube) -> Xbox.

Full system: PLAN.md.  Format facts and how they were measured: FORMAT.md.
Durable state: ledger.jsonl (L1/L2). No other file stores state; convert-log.jsonl
is a derived cache - losing it costs time, not truth.

Verbs: scan | convert | residual | verify | compare | classify | rwtx | sound
       | jsp | package | report
Implemented: scan | report | residual | convert | verify | compare | classify
             | rwtx | sound | jsp | --selftest
Phases: 0 = scan/report/selftest, 1 = convert, 3 = compare + classify + sound +
        jsp (all measure-only) and rwtx (measure-only unless --emit), 4 = verify
        (done early - the Phase 2 sweep is unverifiable without it), 5 = package
"""
import argparse
import array
import json
import os
import struct
import subprocess
import sys
import time
from collections import Counter, defaultdict

# ---------------------------------------------------------------- constants

GAME_ROOT = r"E:\Downloads\Nickelodeon SpongeBob SquarePants - Battle for Bikini Bottom (USA)"
MOD_ROOT = os.path.join(GAME_ROOT, "Battle for Bikini Bottom DELUXE [1.0.3]", "files")
WORKDIR = r"E:\Downloads\BFBB-DELUXE-Xbox-Port"
LEDGER = os.path.join(WORKDIR, "ledger.jsonl")

# Phase 1 (convert). Output and the driver live under WORKDIR, never under GAME_ROOT:
# walk_archives would otherwise index converted output as a third tree.
OUTDIR = os.path.join(WORKDIR, "out")
CONVERT_LOG = os.path.join(WORKDIR, "convert-log.jsonl")
DRIVER = os.path.join(WORKDIR, "build", "bfbbconvert.exe")

# Directories under GAME_ROOT that do not belong to the game (never scan/package).
NOT_GAME = {"Battle for Bikini Bottom DELUXE [1.0.3]", "BFBB-DELUXE-Xbox-Port"}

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
# (125 mod occurrences, 0 in retail). GeometryList holds the Geometry children.
RW_GEOMETRY_LIST = 0x1A
RW_WORLD = 0x0B
RW_PLATFORM_050E = 0x50E      # per-geometry descriptor; vertex count at +8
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


def walk_archives(root, skip=()):
    """Rel paths (using /) of the .HIP/.HOP files under root."""
    for dp, _, fs in os.walk(root):
        for f in fs:
            if not f.lower().endswith(ARCHIVE_EXT):
                continue
            p = os.path.join(dp, f)
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            if any(rel == s or rel.startswith(s + "/") for s in skip):
                continue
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

    False for the 4 zero-byte files left behind in the author's working folders
    (gl/New Folder/, gl/Working/) - they are not game assets and must be neither
    converted nor packaged. Derived, not stored: nothing to migrate.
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


def driver_sig(rwtx_dir=None):
    """The inputs a record was produced from, as "<size>:<mtime>[|rwtx:...]".

    Without the driver half, the resume check cannot see a rebuilt converter: the
    source archive is unchanged, so a record written by the *previous* binary still
    reads as fresh and every fix to the driver becomes a silent no-op on an
    incremental run. Same (size, mtime) idiom the ledger uses for sources.

    The --rwtx half is the same argument one step further out: re-emitting the
    payloads changes what the driver writes without touching the driver binary or
    the source, so without it a re-emit would be invisible and the tree would keep
    an older transcode forever.
    """
    try:
        st = os.stat(DRIVER)
        sig = f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        sig = ""
    if rwtx_dir is None:
        return sig
    try:
        st = os.stat(os.path.join(rwtx_dir, "index.tsv"))
    except OSError:
        return sig + "|rwtx:missing"
    return f"{sig}|rwtx:{st.st_size}:{int(st.st_mtime)}"


def convert_log_era(rec):
    """True when the driver actually received --rwtx for this record.

    Not the same as "rwtx_dir is set", and the difference is not academic:
    convert_archive records the requested directory but passes it to the driver
    only on a real conversion. So a `--residue-only --rwtx` record carries
    an *un-swept* `leftover` under a `driver_sig` byte-identical to a real swept
    run's. Reading the presence of rwtx_dir as "substitution was applied"
    mislabels exactly that record - which is also the one record that can make
    convert's resume treat a never-done conversion as fresh.
    """
    return bool(rec.get("rwtx_dir")) and not rec.get("residue_only")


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


def convert_archive(rel, timeout, residue_only, rwtx_dir=None, outdir=OUTDIR):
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
    rec = {"key": key, "rel": rel, "in_path": src,
           "out_path": None if residue_only else out, "residue_only": residue_only,
           "driver_sig": driver_sig(effective_rwtx)}
    if rwtx_dir is not None:
        rec["rwtx_dir"] = rwtx_dir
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
    if rwtx_dir is not None and not args.residue_only and not os.path.isfile(
            os.path.join(rwtx_dir, "index.tsv")):
        print(f"convert: --rwtx has no index.tsv: {rwtx_dir}\n"
              f"  emit it with: python hport.py rwtx --emit {rwtx_dir}",
              file=sys.stderr)
        return 2

    expected = (rwtx_index_counts(rwtx_dir)
                if rwtx_dir is not None and not args.residue_only else Counter())
    # The signature convert_archive records - it never hands a dry run --rwtx, so
    # neither may the comparison, or a `--residue-only --rwtx` run never resumes.
    sig = driver_sig(None if args.residue_only else rwtx_dir)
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

        entry = convert_archive(rel, args.timeout, args.residue_only, rwtx_dir)
        want = expected.get(rel, 0)
        if entry.get("status") != "failed" and entry.get("rwtx_overrides") != want:
            entry["status"] = "failed"
            entry["error"] = (f"rwtx: {entry.get('rwtx_overrides')} overrides applied, "
                              f"{want} emitted for this archive")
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
                              only the mod has (125 mod occurrences, 0 retail)
        World 0x0b            the `BSP ` family, which is not in UNCONVERTIBLE -
                              it reaches this function only from the `jsp` verb

    The per-geometry vertex count is the u32 at +8 of the 0x050e descriptor, and
    it is comparable across platforms: hb01_hub_all_ext0's first geometry is 23
    vertices in both trees. Retail's descriptor is 112 bytes where the mod's is
    20, but the count sits at the same offset in both and the extra bytes are not
    a count.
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
            if len(o_raw) == len(raw):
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
                back = xbox_rwtx_body(new)
                if back is None or any(gc_level_rgba(body, i) != xbox_level_rgba(back, i)
                                       for i in range(back["mips"])):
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
        print(f"round trip (output decoded == source decoded, every level): "
              f"{n_ok - sum(roundtrip_bad.values())} of {n_ok} exact"
              + "".join(f"; {k} {v} not" for k, v in roundtrip_bad.most_common()))
        rwtx_oracle(recs, made)

    if emit:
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
    return 0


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


# ------------------------------------------------------------------ selftest


def selftest():
    """PLAN Phase 0: reproduces facts F10/F11 of this session. Failure = parser broke."""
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

    print("\nSELFTEST " + ("OK" if not bad else f"FAILED ({bad})"))
    return 1 if bad else 0


# ------------------------------------------------------------------- verify
# Phase 4's verb, implemented early: the Phase 2 sweep is unverifiable without it.
# The gate's check_conversion covers the sample only, and convert-log is a claim
# the driver makes about itself - this reads the bytes instead.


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

        if problems:
            bad.append(rel)
            print(f"  ! {rel}: " + "; ".join(problems))
        else:
            n_ok += 1

    print(f"\nverify: {n_ok} ok, {len(bad)} failed, {n_missing} with no output yet")
    if unchanged:
        print(f"  declared: {sum(unchanged.values())} convertible-type assets left with their "
              f"GameCube bytes - " + ", ".join(f"{t.strip()} {c}" for t, c in unchanged.most_common()))
    if bad:
        return 1
    if n_missing:
        print("  (out/ holds a partial sweep - verify passes only over all of it)",
              file=sys.stderr)
        return 2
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


def main():
    safe_console()
    ap = argparse.ArgumentParser(prog="hport", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("verb", nargs="?", default="report",
                    choices=["scan", "convert", "report", "residual", "verify",
                             "compare", "classify", "rwtx", "sound", "jsp"])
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
                    help="compare | classify | sound | jsp: write the per-row detail "
                         "to PATH (nothing is written without it)")
    ap.add_argument("--emit", metavar="DIR",
                    help="rwtx: write the transcoded payloads and an index.tsv "
                         "to DIR for the driver's --rwtx (nothing is written "
                         "without it)")
    ap.add_argument("--converted", action="store_true",
                    help="compare: set every asset IP converted in out/ against its "
                         "retail twin (Phase 1/2's semantic check; read-only)")
    ap.add_argument("--oracle", action="store_true",
                    help="rwtx: decode every transcode and its retail twin and report "
                         "the pixel error per target (read-only, slow)")
    ap.add_argument("--rwtx", metavar="DIR",
                    help="convert: substitute the transcoded payloads emitted to "
                         "DIR (python hport.py rwtx --emit DIR). Its index.tsv is "
                         "part of the resume key, so re-emitting invalidates")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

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
        "sound": lambda: sound_verb(recs, args),
        "jsp": lambda: jsp_verb(recs, args),
        "report": lambda: view_report(recs) or 0,
        "residual": lambda: view_residual(recs) or 0,
    }
    return verbs[args.verb]()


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
