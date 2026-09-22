#!/usr/bin/env python3
"""
hport - port pipeline for BFBB DELUXE (GameCube) -> Xbox.

Full system: PLAN.md.  Format facts and how they were measured: FORMAT.md.
Durable state: ledger.jsonl (L1/L2). No other file stores state; convert-log.jsonl
is a derived cache - losing it costs time, not truth.

Verbs: scan | convert | residual | verify | compare | classify | package | report
Implemented: scan | report | residual | convert | verify | compare | classify
             | --selftest
Phases: 0 = scan/report/selftest, 1 = convert, 3 = compare + classify (both
        measure-only), 4 = verify (done early - the Phase 2 sweep is unverifiable
        without it), 5 = package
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
NOT_GAME = {"Battle for Bikini Bottom DELUXE [1.0.3]", "CLAUDE.md", "BFBB-DELUXE-Xbox-Port"}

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
    plusValue padding that follows the payload.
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
        typ = data[i + 12:i + 16].decode("latin-1", "replace")
        off = int.from_bytes(data[i + 16:i + 20], "big")
        size = int.from_bytes(data[i + 20:i + 24], "big")
        name = ""
        j = data.find(b"ADBG", i + 8, i + 8 + sz)
        if j > 0:
            asz = int.from_bytes(data[j + 4:j + 8], "big")
            nlen = asz - 8 if 8 < asz <= 0x400 else 24
            name = data[j + 12:j + 12 + nlen].split(b"\x00")[0].decode("latin-1", "replace")
        out.append((typ, name, off, size))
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

# NativeDataStruct_0001's platformType. The vendor enum calls 5 PLATFORM_OPENGL
# and 8 PLATFORM_XBOX, but BFBB's retail Xbox textures measure 5 - the same
# shared read branch (TextureNativeStruct_0001.cs:62), so both are treated alike.
RW_PLAT_XBOX = (5, 8)
RW_PLAT_GC = 0x06000000

RW_VERSION_GC = 0x1003FFFF
RW_VERSION_XBOX = 0x1400FFFF


def payload(data, off, size):
    """Bounds-checked payload slice, or None when the extent runs past EOF.

    The extents are F15's: absolute fileOffset, fileSize excluding padding, so a
    slice at them is the payload itself. compare() slices inline at :580 and :617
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
    """
    out = []
    off = 0
    while off + 12 <= len(buf):
        typ, ln, _ver = struct.unpack("<III", buf[off:off + 12])
        end = off + 12 + ln
        if end > len(buf):      # a truncated tail is not a section
            break
        out.append((depth, typ, ln, base + off, parent))
        if ln and depth < 4:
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
    recs = {}
    if not os.path.exists(LEDGER):
        return recs
    with open(LEDGER, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            recs[r["key"]] = r
    return recs


def save_ledger(recs):
    os.makedirs(WORKDIR, exist_ok=True)
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for key in sorted(recs):
            fh.write(json.dumps(recs[key], sort_keys=True) + "\n")
    os.replace(tmp, LEDGER)


def scan_tree(tree, root, recs, skip=(), force=False):
    """Fill/update records. Skips unchanged files by (size, mtime) - PLAN F3."""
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


def driver_sig():
    """The driver build a record was produced by, as "<size>:<mtime>".

    Without it the resume check cannot see a rebuilt converter: the source archive
    is unchanged, so a record written by the *previous* binary still reads as fresh
    and every fix to the driver becomes a silent no-op on an incremental run. Same
    (size, mtime) idiom the ledger uses for sources.
    """
    try:
        st = os.stat(DRIVER)
    except OSError:
        return ""
    return f"{st.st_size}:{int(st.st_mtime)}"


def load_convert_log():
    """Last record per archive key. The log is append-only (unlike the ledger)."""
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


def convert_archive(rel, timeout, residue_only):
    """Run the driver on one archive. Returns a log record; never raises."""
    key = "mod:" + rel
    src = os.path.join(MOD_ROOT, rel)
    out = os.path.join(OUTDIR, rel)
    started = time.time()
    rec = {"key": key, "rel": rel, "in_path": src,
           "out_path": None if residue_only else out, "residue_only": residue_only,
           "driver_sig": driver_sig()}
    try:
        st = os.stat(src)
        rec["src_size"] = st.st_size
        rec["src_mtime"] = int(st.st_mtime)
    except OSError as ex:
        rec.update(status="failed", error=f"stat: {ex}")
        rec["duration_ms"] = int((time.time() - started) * 1000)
        return rec

    os.makedirs(os.path.dirname(out), exist_ok=True)
    cmd = [DRIVER, "--in", src, "--out", out] + (["--dry-run"] if residue_only else [])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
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

    log = load_convert_log()
    targets = convert_targets(args, recs)
    if not targets:
        print("convert: nothing to do", file=sys.stderr)
        return 2

    sig = driver_sig()
    n_ok = n_failed = n_skipped = leftover_occurrences = 0
    for rel, _rec in targets:
        st = os.stat(os.path.join(MOD_ROOT, rel))
        prev = log.get("mod:" + rel)
        fresh = (prev
                 and prev.get("src_size") == st.st_size
                 and prev.get("src_mtime") == int(st.st_mtime)
                 and prev.get("driver_sig") == sig
                 and (prev.get("status") == "ok"
                      or (args.residue_only and prev.get("status") == "residue")))
        if fresh and not args.force:
            n_skipped += 1
            print(f"  = {rel} (unchanged)")
            continue

        entry = convert_archive(rel, args.timeout, args.residue_only)
        append_convert_log(entry)
        leftover_occurrences += entry.get("leftover_occurrences") or 0
        if entry.get("status") == "failed":
            n_failed += 1
            print(f"  ! {rel} FAILED: {entry.get('error')}")
        else:
            n_ok += 1
            print(f"  + {rel} {entry.get('status')} "
                  f"assets={entry.get('assets_in')}->{entry.get('assets_out')} "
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


def substitutable(recs, log):
    """(targets, base_of, missing) - the set the gate reconciles, and twin homes.

    The set is the driver's runtime residue minus the parser's, intersected with
    the retail tree. The parser's is unconvertible-by-code AND absent from base
    (view_residual:240); what is left is unconvertible with a twin present -
    including the 8 pairs whose code is not in UNCONVERTIBLE but which Industrial
    Park refused as a class. Keying on UNCONVERTIBLE alone silently loses them.
    """
    base_of = defaultdict(set)
    for r in recs.values():
        if r["tree"] == "base" and is_valid(r):
            for a in r["assets"]:
                base_of[a].add(r["rel"])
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

    log = load_convert_log()
    targets, base_of, missing = substitutable(recs, log)
    if missing:
        print(f"compare: no convert-log record for {len(missing)} mod archives. "
              f"It is derived - rebuild it with:\n"
              f"  python hport.py convert --all --residue-only", file=sys.stderr)
        return 2
    if not targets:
        print("compare: no substitutable pairs in the ledger", file=sys.stderr)
        return 2

    # Twin resolution: prefer the same rel, else the first that has it - the same
    # rule a same-rel substitution would follow, so the numbers predict it.
    plan = {}
    need = defaultdict(set)
    for rel, pairs in targets.items():
        rows = []
        for p in pairs:
            cands = base_of.get(p) or set()
            rr = rel if rel in cands else (sorted(cands)[0] if cands else None)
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


# ------------------------------------------------------------------ residue
# Phase 3, measurement only. The handoff ordered the residue by return; this reads
# each unconvertible payload and reports what it IS, so the work is sized from
# bytes rather than from the handoff's premises. Three of those did not survive
# contact with the data - see FORMAT.md F17/F18 and NEXT_PHASE.md's correction
# note. Writes nothing, and touches neither the ledger nor the convert log.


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

    return {"version": struct.unpack_from("<I", buf, 8)[0], "platform": plat,
            "w": w, "h": h, "bitDepth": depth, "mips": mips, "type": rt,
            "compression": comp}


def rw_residue_class(typ, buf):
    """(class, detail) for one unconvertible payload, read from its own bytes.

    RWTX  xbox-direct   platformType 5/8 - already Xbox-shaped, nothing to do
          gc-paletted   index + palette; the re-encode Phase 3 has to write
          gc-direct     GC-versioned but not paletted
    MODL  xbox          root version 0x1400ffff - already Xbox-shaped
          gc-native     carries a NativeDataPLG (0x510) chunk: platform-native
                        geometry, which Industrial Park cannot rebuild at all
          gc-custom     GC version, no native chunk - portable in principle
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
        cls = ("xbox-direct" if info["platform"] in RW_PLAT_XBOX
               else "gc-paletted" if info["bitDepth"] <= 8 else "gc-direct")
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
        if ver == RW_VERSION_XBOX:
            return "xbox", f"0x{ver:08x}"
        if any(t == RW_NATIVE_DATA_PLG for _d, t, _l, _o, _p in secs):
            return "gc-native", f"0x{ver:08x} NativeDataPLG_0510"
        return "gc-custom", f"0x{ver:08x}"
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

    # The mod tree carries both DFF dialects, so both classes must be reachable
    # from the walk - a version-word-only test would miss gc-custom entirely.
    modl = Counter()
    for t, n, off, size in entries:
        if t == "MODL":
            modl[rw_residue_class("MODL", payload(data, off, size))[0]] += 1
    ok = {"xbox", "gc-custom"} <= set(modl)
    print(f"  [{'ok' if ok else 'FAIL'}] MODL classes in b1/b101.HOP: {dict(modl)}")
    bad += 0 if ok else 1

    print("\nSELFTEST " + ("OK" if not bad else f"FAILED ({bad})"))
    return 1 if bad else 0


# ------------------------------------------------------------------- verify
# Phase 4's verb, implemented early: the Phase 2 sweep is unverifiable without it.
# The gate's check_conversion covers the sample only, and convert-log is a claim
# the driver makes about itself - this reads the bytes instead.


def verify(recs):
    """Check every converted output against its ledger record and against itself.

    Three checks per archive, each one a way the sweep can be wrong while every
    driver message reads "ok":

      n_assets  the output indexes exactly the assets the source did. This is not
                a substitute for the driver's own count - assets absent from every
                LHDR list never enter the dictionary, so they are missing from the
                output AND from the driver's leftover, invisible to both numbers.
      % 0x800   every retail Xbox archive is a multiple of 0x800 and no GameCube
                source is one (measured: 121/121 and 0/248). A length off that grid
                is a truncated or partial write that no status line reports.
      HIPB      LegacySave suppresses the chunk. Retail has zero in 121/121.

    Missing output is reported but is not a failure on its own: before the sweep
    there is nothing to check. "verify passes" means every ledger archive has an
    output that survives all three - so an incomplete sweep exits 2, not 0.
    """
    todo = [r for r in recs.values()
            if r["tree"] == "mod" and is_valid(r) and r.get("n_assets") is not None]

    n_ok = n_missing = 0
    bad = []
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

        if problems:
            bad.append(rel)
            print(f"  ! {rel}: " + "; ".join(problems))
        else:
            n_ok += 1

    print(f"\nverify: {n_ok} ok, {len(bad)} failed, {n_missing} with no output yet")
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
                             "compare", "classify"])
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
                    help="compare | classify: write the per-row detail to PATH "
                         "(nothing is written without it)")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    if args.verb == "convert":
        recs = load_ledger()
        if not recs:
            print("ledger empty - run: hport scan", file=sys.stderr)
            return 2
        return convert(args, recs)

    if args.verb == "verify":
        recs = load_ledger()
        if not recs:
            print("ledger empty - run: hport scan", file=sys.stderr)
            return 2
        return verify(recs)

    if args.verb == "compare":
        recs = load_ledger()
        if not recs:
            print("ledger empty - run: hport scan", file=sys.stderr)
            return 2
        return compare(recs, args)

    if args.verb == "classify":
        recs = load_ledger()
        if not recs:
            print("ledger empty - run: hport scan", file=sys.stderr)
            return 2
        return classify_residue(recs, args)

    if args.verb == "scan":
        recs = load_ledger()
        print(f"ledger: {len(recs)} existing records")
        p, s = scan_tree("base", GAME_ROOT, recs, skip=NOT_GAME, force=args.force)
        print(f"base: {p} parsed, {s} unchanged")
        p, s = scan_tree("mod", MOD_ROOT, recs, force=args.force)
        print(f"mod : {p} parsed, {s} unchanged")
        save_ledger(recs)
        print(f"ledger saved: {LEDGER} ({len(recs)} records)")
        return 0

    recs = load_ledger()
    if not recs:
        print("ledger empty - run: hport scan", file=sys.stderr)
        return 1
    if args.verb == "report":
        view_report(recs)
    elif args.verb == "residual":
        view_residual(recs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
