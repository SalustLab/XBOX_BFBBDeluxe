#!/usr/bin/env python3
"""
hport - port pipeline for BFBB DELUXE (GameCube) -> Xbox.

Full system: PLAN.md.  Format facts and how they were measured: FORMAT.md.
Durable state: ledger.jsonl (L1/L2). No other file stores state.

Verbs: scan | convert | residual | verify | package | report
Implemented: scan | report | residual | convert | --selftest
Phases: 0 = scan/report/selftest, 1 = convert, 4 = verify, 5 = package
"""
import argparse
import json
import os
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


def parse_assets(data):
    """(type, name) of every asset indexed in the archive. Reads the AHDR+ADBG pair."""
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
        name = ""
        j = data.find(b"ADBG", i + 8, i + 8 + sz)
        if j > 0:
            asz = int.from_bytes(data[j + 4:j + 8], "big")
            nlen = asz - 8 if 8 < asz <= 0x400 else 24
            name = data[j + 12:j + 12 + nlen].split(b"\x00")[0].decode("latin-1", "replace")
        out.append((typ, name))
        i += 8
    return out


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
           "out_path": None if residue_only else out, "residue_only": residue_only}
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

    n_ok = n_failed = n_skipped = substituted = 0
    for rel, _rec in targets:
        st = os.stat(os.path.join(MOD_ROOT, rel))
        prev = log.get("mod:" + rel)
        fresh = (prev
                 and prev.get("src_size") == st.st_size
                 and prev.get("src_mtime") == int(st.st_mtime)
                 and (prev.get("status") == "ok"
                      or (args.residue_only and prev.get("status") == "residue")))
        if fresh and not args.force:
            n_skipped += 1
            print(f"  = {rel} (unchanged)")
            continue

        entry = convert_archive(rel, args.timeout, args.residue_only)
        append_convert_log(entry)
        substituted += entry.get("substituted") or 0
        if entry.get("status") == "failed":
            n_failed += 1
            print(f"  ! {rel} FAILED: {entry.get('error')}")
        else:
            n_ok += 1
            print(f"  + {rel} {entry.get('status')} "
                  f"assets={entry.get('assets_in')}->{entry.get('assets_out')} "
                  f"substituted={entry.get('substituted')} {entry.get('duration_ms')}ms")

    print(f"\nconvert: {n_ok} ok, {n_failed} failed, {n_skipped} skipped; "
          f"{substituted} substitutions")
    print(f"log: {CONVERT_LOG}")
    if n_failed:
        return 3
    return 1 if substituted else 0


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

    print("\nSELFTEST " + ("OK" if not bad else f"FAILED ({bad})"))
    return 1 if bad else 0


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
                    choices=["scan", "convert", "report", "residual"])
    ap.add_argument("--selftest", action="store_true", help="validate the parser (Phase 0)")
    ap.add_argument("--force", action="store_true", help="redo even when unchanged")
    ap.add_argument("--archive", action="append", default=[], metavar="REL",
                    help="convert: mod-relative archive path (repeatable)")
    ap.add_argument("--all", action="store_true", help="convert: every valid mod archive")
    ap.add_argument("--residue-only", action="store_true",
                    help="convert: open and classify only, never write output")
    ap.add_argument("--timeout", type=int, default=1800,
                    help="convert: seconds allowed per archive (default 1800)")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    if args.verb == "convert":
        recs = load_ledger()
        if not recs:
            print("ledger empty - run: hport scan", file=sys.stderr)
            return 2
        return convert(args, recs)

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
