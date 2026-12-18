#!/usr/bin/env python3
"""SalustLab BFBB DELUXE -> Xbox patcher.

Player side (the default): rebuilds the Xbox port from the player's own copies of
  1. SpongeBob SquarePants: Battle for Bikini Bottom, Xbox (USA) - a folder, a Redump ISO or an XISO;
  2. Battle for Bikini Bottom DELUXE (GameCube) - its release folder (files/ + mod.json);
  3. the retail GameCube disc DELUXE is applied to (GQPE78 rev 0) - a plain .iso.
The patch carries no game or mod data: hport's transcoders run here, on the player's files,
and xdelta3 closes the rest. Every output file is checked against the sha1 the release
was built with.

Maintainer side: `build` writes patch/ from a finished package/ (python hport.py package).
"""
import argparse
import array
import concurrent.futures
import csv
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time

FROZEN = getattr(sys, "frozen", False)
HERE = sys._MEIPASS if FROZEN else os.path.dirname(os.path.abspath(__file__))
if not FROZEN:
    sys.path.insert(0, os.path.dirname(HERE))   # hport.py lives at the repo root
import hport  # noqa: E402

MOD_NAME = f"DELUXE {hport.DELUXE_VERSION}"
TITLE = f"SalustLab - BFBB {MOD_NAME} for Xbox - patcher"
PATCH_FORMAT = 1
EMITS = ("rwtx", "sound", "geom", "csn", "text", "xmv")
XDVDFS_MAGIC = b"MICROSOFT*XBOX*MEDIA"
# Where the XDVDFS partition starts: XISO, Redump XGD1, XGD2, XGD3.
XDVDFS_BASES = (0, 0x18300000, 0xFD90000, 0x2080000)
EXIT = {"ok": 0, "input": 2, "failed": 3}


class InputError(Exception):
    """A problem with what the player gave us - shown as is, no traceback."""


# ------------------------------------------------------------------ tools

def tool(name):
    """A bundled binary (bin/ next to this script, or inside the exe), else PATH."""
    exe = name + (".exe" if os.name == "nt" else "")
    p = os.path.join(HERE, "bin", exe)
    if os.path.exists(p):
        return p
    p = shutil.which(name)
    if not p:
        raise InputError(f"{name} not found (expected {os.path.join(HERE, 'bin', exe)})")
    return p


def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd, log=None):
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if log:
        with open(log, "ab") as fh:
            fh.write(r.stdout)
    if r.returncode:
        raise RuntimeError(f"{os.path.basename(cmd[0])} exited {r.returncode}: "
                           f"{r.stdout.decode('utf-8', 'replace')[-500:]}")


# ------------------------------------------------------------------ XDVDFS (Xbox disc)

def xdvdfs_base(fh):
    for base in XDVDFS_BASES:
        fh.seek(base + 0x10000)
        if fh.read(20) == XDVDFS_MAGIC:
            return base
    return None


def xdvdfs_files(fh, base):
    """[(rel, offset, size)] of every file on the disc. A directory is a binary tree of
    entries (left/right child in dwords, sector, size, attribute, name), 0xFF padded."""
    fh.seek(base + 0x10000 + 20)
    root_sec, root_size = struct.unpack("<II", fh.read(8))
    out = []

    def walk(sec, size, prefix):
        if not size:
            return
        fh.seek(base + sec * 2048)
        d = fh.read(size)
        stack = [0]
        while stack:
            off = stack.pop()
            if off + 14 > len(d):
                continue
            left, right, s, sz, attr, nl = struct.unpack_from("<HHIIBB", d, off)
            if left == 0xFFFF and right == 0xFFFF:
                continue
            name = d[off + 14:off + 14 + nl].decode("latin-1")
            for child in (left, right):
                if child:
                    stack.append(child * 4)
            if attr & 0x10:
                walk(s, sz, prefix + name + "/")
            else:
                out.append((prefix + name, base + s * 2048, sz))
    walk(root_sec, root_size, "")
    return out


def extract_xbox_image(path, dest, say):
    with open(path, "rb") as fh:
        base = xdvdfs_base(fh)
        if base is None:
            raise InputError(f"{path}: not an Xbox disc image (no XDVDFS volume found)")
        files = xdvdfs_files(fh, base)
        say(f"  extracting {len(files)} files from the Xbox image ...")
        for rel, off, size in files:
            p = os.path.join(dest, *rel.split("/"))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            fh.seek(off)
            left = size
            with open(p, "wb") as o:
                while left:
                    chunk = fh.read(min(left, 1 << 20))
                    if not chunk:
                        raise InputError(f"{path}: truncated image ({rel})")
                    o.write(chunk)
                    left -= len(chunk)


# ------------------------------------------------------------------ the shared source rule

def tree_index(root, skip=()):
    """{lower rel: real path} of every file under root (case-insensitive, like the console)."""
    idx = {}
    for dp, _, fs in os.walk(root):
        for f in fs:
            p = os.path.join(dp, f)
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            if not any(rel == s or rel.startswith(s + "/") for s in skip):
                idx[rel.lower()] = p
    return idx


def emit_index(emit_root):
    """{lower mod rel: sorted unique payload refs} over every emitter's index.tsv."""
    rows = {}
    for d in EMITS[:-1]:
        with open(os.path.join(emit_root, d, "index.tsv"), encoding="utf-8") as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                rows.setdefault(row["mod_rel"].lower(), set()).add(
                    f"emit:{d}/" + row["payload"].replace("\\", "/"))
    return {k: sorted(v) for k, v in rows.items()}


def refs_for(entry, trees, emits):
    """The ordered sources an output file is rebuilt from. Builder and patcher share this
    one rule, so a source the player has is never one the delta did not see."""
    rel, low, src = entry["rel"], entry["rel"].lower(), entry["source"]
    have = lambda tree: low in trees[tree]
    if src in ("retail", "patched"):
        return [f"xbox:{rel}"]
    if src == "mod":
        return [f"mod:{rel}"] + ([f"xbox:{rel}"] if have("xbox") else [])
    if src == "xmv":
        return [f"emit:xmv/{rel}"]
    if src == "converted":
        # IP's endian swap (ANIM and friends) is matched by the mod archive word-swapped.
        mod = [f"mod:{rel}", f"swap32:mod:{rel}", f"swap16:mod:{rel}"]
        return (mod if have("mod") else []) + \
               ([f"xbox:{rel}"] if have("xbox") else []) + emits.get(low, [])
    raise ValueError(f"{rel}: unknown source {src!r}")


def ref_path(ref, trees, emit_root):
    if ref.startswith("swap"):
        ref = ref.split(":", 1)[1]
    tree, rel = ref.split(":", 1)
    if tree == "emit":
        return os.path.join(emit_root, *rel.split("/"))
    p = trees[tree].get(rel.lower())
    if p is None:
        raise InputError(f"missing input file: {tree} {rel}")
    return p


def concat(refs, trees, emit_root, dest):
    with open(dest, "wb") as o:
        for r in refs:
            with open(ref_path(r, trees, emit_root), "rb") as fh:
                if r.startswith("swap"):
                    a = array.array("I" if r.startswith("swap32") else "H")
                    data = fh.read()
                    a.frombytes(data[:len(data) - len(data) % a.itemsize])
                    a.byteswap()
                    o.write(a.tobytes())
                else:
                    shutil.copyfileobj(fh, o, 1 << 20)


def gc_fingerprint():
    """One sha1 over the GameCube disc's archives (name + content): what the transcoders
    read from it, independent of how the image was dumped or padded."""
    h = hashlib.sha1()
    for rel in sorted(hport.gc_iso_archives(), key=str.lower):
        h.update(rel.lower().encode() + b"\0" + hashlib.sha1(hport.gc_iso_read(rel)).digest())
    return h.hexdigest()


# ------------------------------------------------------------------ maintainer: build

def build(args):
    pkg = os.path.join(hport.WORKDIR, "package")
    emit_root = args.emits
    with open(os.path.join(pkg, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    out = args.out
    deltas = os.path.join(out, "deltas")
    if os.path.exists(out):
        shutil.rmtree(out)
    os.makedirs(deltas)
    work = out + ".work"
    os.makedirs(work, exist_ok=True)
    trees = {"xbox": tree_index(hport.GAME_ROOT, hport.NOT_GAME),
             "mod": tree_index(hport.MOD_ROOT)}
    emits = emit_index(emit_root)
    xdelta = tool("xdelta3")
    inputs = {}

    def one(i, e):
        refs = refs_for(e, trees, emits)
        paths = [ref_path(r, trees, emit_root) for r in refs]
        for r, p in zip(refs, paths):
            if r not in inputs and not r.startswith("swap"):
                inputs[r] = sha1_file(p)
        target = os.path.join(pkg, *e["rel"].split("/"))
        rec = {"rel": e["rel"], "size": e["size"], "sha1": e["sha1"], "refs": refs}
        if len(refs) == 1 and inputs[refs[0]] == e["sha1"]:
            return rec | {"delta": None}
        src = os.path.join(work, f"{i}.src")
        concat(refs, trees, emit_root, src)
        name = f"{i:04d}.vcdiff"
        run([xdelta, "-e", "-9", "-f", "-B", str(max(os.path.getsize(src), 1 << 20)),
             "-s", src, target, os.path.join(deltas, name)])
        os.remove(src)
        return rec | {"delta": name}

    t = time.time()
    with concurrent.futures.ThreadPoolExecutor(os.cpu_count() or 4) as ex:
        files = list(ex.map(lambda ie: one(*ie), enumerate(manifest["files"])))
    shutil.rmtree(work)
    recipe = {"format": PATCH_FORMAT, "title": TITLE, "gc_disc": gc_fingerprint(),
              "inputs": dict(sorted(inputs.items())), "files": files}
    with open(os.path.join(out, "recipe.json"), "w", encoding="utf-8") as fh:
        json.dump(recipe, fh, indent=0)
    size = sum(os.path.getsize(os.path.join(deltas, f)) for f in os.listdir(deltas))
    print(f"build: {len(files)} files, {sum(1 for f in files if f['delta'])} deltas, "
          f"{size:,} B of deltas for {manifest['total_bytes']:,} B of package "
          f"({100 * size / manifest['total_bytes']:.2f}%) in {time.time() - t:.0f} s")
    return 0


# ------------------------------------------------------------------ player: apply

def set_roots(xbox, mod, gc_iso, work):
    hport.GAME_ROOT, hport.MOD_ROOT, hport.GC_ISO, hport.WORKDIR = xbox, mod, gc_iso, work
    hport.LEDGER = os.path.join(work, "ledger.jsonl")
    hport.OUTDIR = os.path.join(work, "out")
    hport.CONVERT_LOG = os.path.join(work, "convert-log.jsonl")
    hport.PACKAGE_DIR = os.path.join(work, "package")
    hport._GC_ISO_FST = None


def hport_child(argv):
    """`_hport XBOX MOD GC WORK verb ...`: one hport verb over the player's roots."""
    set_roots(*argv[:4])
    sys.argv = ["hport"] + argv[4:]
    return hport.main()


def hport_cmd(roots, *verb):
    me = [sys.executable] if FROZEN else [sys.executable, os.path.abspath(__file__)]
    return me + ["_hport", *roots, *verb]


def apply(args, say):
    patch = args.patch
    with open(os.path.join(patch, "recipe.json"), encoding="utf-8") as fh:
        recipe = json.load(fh)
    if recipe.get("format") != PATCH_FORMAT:
        raise InputError(f"{patch}: patch format {recipe.get('format')}, this patcher reads {PATCH_FORMAT}")
    out = os.path.abspath(args.out)
    if os.path.exists(out):
        raise InputError(f"{out} already exists - pick a new output folder")
    work = out + ".work"
    partial = out + ".partial"
    for p in (work, partial):
        if os.path.exists(p):
            shutil.rmtree(p)
    os.makedirs(work)
    os.makedirs(os.path.join(work, "logs"))
    os.environ["PATH"] = os.path.join(HERE, "bin") + os.pathsep + os.environ.get("PATH", "")
    t0 = time.time()

    # 1. inputs
    say("[1/5] Reading your inputs")
    xbox = os.path.abspath(args.xbox)
    if os.path.isfile(xbox):
        dest = os.path.join(work, "xbox")
        extract_xbox_image(xbox, dest, say)
        xbox = dest
    elif not os.path.exists(os.path.join(xbox, "default.xbe")):
        raise InputError(f"{xbox}: no default.xbe here - point at the Xbox game folder or its ISO/XISO")
    mod = os.path.abspath(args.deluxe)
    if os.path.isdir(os.path.join(mod, "files")):
        mod = os.path.join(mod, "files")
    if not os.path.exists(os.path.join(mod, "boot.HIP")):
        raise InputError(f"{args.deluxe}: not the DELUXE release folder (no files/boot.HIP)")
    gc = os.path.abspath(args.gc_iso)
    if not os.path.isfile(gc):
        raise InputError(f"{gc}: the GameCube disc must be a plain .iso file")
    set_roots(xbox, mod, gc, work)
    roots = [xbox, mod, gc, work]

    say("[2/5] Checking your files")
    try:
        disc = gc_fingerprint()
    except Exception as ex:
        raise InputError(f"{gc}: unreadable as a GameCube disc ({ex}). Use a plain .iso "
                         "(Dolphin can convert .rvz/.gcz back to .iso).")
    if disc != recipe["gc_disc"]:
        raise InputError("The GameCube disc is not the one DELUXE needs: SpongeBob "
                         "SquarePants: Battle for Bikini Bottom (USA), GQPE78, revision 0, "
                         "WITHOUT the mod applied.")
    trees = {"xbox": tree_index(xbox, hport.NOT_GAME), "mod": tree_index(mod)}
    bad = []
    for ref, want in recipe["inputs"].items():
        tree, rel = ref.split(":", 1)
        if tree == "emit":
            continue
        p = trees[tree].get(rel.lower())
        if p is None or sha1_file(p) != want:
            bad.append(f"{'missing' if p is None else 'different'}: {tree} {rel}")
    if bad:
        what = {"xbox": "the Xbox game (USA)", "mod": MOD_NAME}
        hit = sorted({b.split(": ")[1].split()[0] for b in bad})
        raise InputError("These files don't match " + " / ".join(what[h] for h in hit) + ":\n    "
                         + "\n    ".join(bad[:10]) + ("\n    ..." if len(bad) > 10 else ""))

    # 2. transcode on this machine (the slow part; the emitters run side by side)
    say("[3/5] Converting textures, sound, models, cutscenes, text and video (a few minutes)")
    if hport_child_rc(roots, work, "scan"):
        raise RuntimeError(f"scan failed - see {os.path.join(work, 'logs', 'scan.log')}")
    emit_root = os.path.join(work, "emit")
    procs = {}
    for d in EMITS:
        log = open(os.path.join(work, "logs", f"{d}.log"), "wb")
        procs[d] = (subprocess.Popen(hport_cmd(roots, d, "--emit", os.path.join(emit_root, d)),
                                     stdout=log, stderr=subprocess.STDOUT), log)
    failed = []
    for d, (p, log) in procs.items():
        rc = p.wait()
        log.close()
        say(f"  {d:6} {'done' if rc == 0 else f'FAILED (exit {rc})'}")
        if rc:
            failed.append(d)
    if failed:
        raise RuntimeError(f"converter failed: {', '.join(failed)} - logs in {os.path.join(work, 'logs')}")

    # 3. rebuild every file
    say("[4/5] Building the Xbox files")
    xdelta = tool("xdelta3")
    files = recipe["files"]
    done = [0]

    def one(i, e):
        paths = [ref_path(r, trees, emit_root) for r in e["refs"]]
        target = os.path.join(partial, *e["rel"].split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if e["delta"] is None:
            shutil.copyfile(paths[0], target)
        else:
            src = os.path.join(work, f"{i}.src")
            concat(e["refs"], trees, emit_root, src)
            run([xdelta, "-d", "-f", "-B", str(max(os.path.getsize(src), 1 << 20)), "-s", src,
                 os.path.join(patch, "deltas", e["delta"]), target])
            os.remove(src)
        if os.path.getsize(target) != e["size"] or sha1_file(target) != e["sha1"]:
            emitted = [r for r in e["refs"] if r.startswith("emit:")]
            hint = (f" (its converted sources differ: {emitted[0].split('/')[0][5:]})"
                    if any(sha1_file(ref_path(r, trees, emit_root)) != recipe["inputs"].get(r)
                           for r in emitted) else "")
            return f"{e['rel']}: result does not match the release{hint}"
        done[0] += 1
        if done[0] % 25 == 0:
            say(f"  {done[0]}/{len(files)}")
        return None

    with concurrent.futures.ThreadPoolExecutor(os.cpu_count() or 4) as ex:
        errs = [r for r in ex.map(lambda ie: one(*ie), enumerate(files)) if r]
    if errs:
        raise RuntimeError("Some files did not rebuild correctly:\n    " + "\n    ".join(errs[:10]))
    os.replace(partial, out)
    say(f"  {len(files)} files verified (sha1)")

    # 4. image
    if args.xiso:
        say("[5/5] Packing the XISO")
        image = out + ".xiso.iso"
        run([tool("xdvdfs"), "pack", out, image])
        say(f"  {image}")
    else:
        say("[5/5] XISO skipped (folder only)")
    if not args.keep_work:
        shutil.rmtree(work, ignore_errors=True)
    say(f"Done in {(time.time() - t0) / 60:.1f} min -> {out}")
    return 0


def hport_child_rc(roots, work, verb):
    with open(os.path.join(work, "logs", f"{verb}.log"), "wb") as log:
        return subprocess.run(hport_cmd(roots, verb), stdout=log, stderr=subprocess.STDOUT).returncode


# ------------------------------------------------------------------ selftest

def selftest():
    """The XDVDFS reader on a tiny image built here: two files at the root, one in a subdir."""
    import io
    def entry(left, right, sec, size, attr, name):
        e = struct.pack("<HHIIBB", left, right, sec, size, attr, len(name)) + name
        return e + b"\xff" * (-len(e) % 4)
    a = entry(0, 0, 40, 3, 0x20, b"a.txt")
    b = entry(0, 0, 41, 4, 0x20, b"b.bin")
    sub_e = entry(0, 0, 41, 4, 0x20, b"c.dat")
    # root tree: 'dir' at 0, its left child a.txt, its right child b.bin
    n = len(entry(0, 0, 0, 0, 0, b"dir"))
    root = entry(n // 4, (n + len(a)) // 4, 39, len(sub_e), 0x10, b"dir") + a + b
    img = bytearray(42 * 2048)
    img[0x10000:0x10000 + 28] = XDVDFS_MAGIC + struct.pack("<II", 38, len(root))
    img[38 * 2048:38 * 2048 + len(root)] = root
    img[39 * 2048:39 * 2048 + len(sub_e)] = sub_e
    img[40 * 2048:40 * 2048 + 3] = b"abc"
    img[41 * 2048:41 * 2048 + 4] = b"wxyz"
    fh = io.BytesIO(bytes(img))
    assert xdvdfs_base(fh) == 0
    got = sorted((r, s) for r, _, s in xdvdfs_files(fh, 0))
    assert got == [("a.txt", 3), ("b.bin", 4), ("dir/c.dat", 4)], got
    e = {"rel": "b1/b101.HOP", "source": "converted"}
    trees = {"xbox": {"b1/b101.hop": "x"}, "mod": {"b1/b101.hop": "m"}}
    assert refs_for(e, trees, {"b1/b101.hop": ["emit:rwtx/p"]}) == \
        ["mod:b1/b101.HOP", "swap32:mod:b1/b101.HOP", "swap16:mod:b1/b101.HOP",
         "xbox:b1/b101.HOP", "emit:rwtx/p"]
    print("selftest: ok")
    return 0


# ------------------------------------------------------------------ entry

def ask(prompt):
    return input(prompt).strip().strip('"').strip("'")


def main():
    argv = sys.argv[1:]
    if argv[:1] == ["_hport"]:
        return hport_child(argv[1:])
    hport.safe_console()
    patch_default = os.path.join(os.path.dirname(sys.executable if FROZEN else HERE), "patch")
    ap = argparse.ArgumentParser(description=TITLE)
    ap.add_argument("command", nargs="?", default="apply", choices=["apply", "build"])
    ap.add_argument("--xbox", help="Xbox game: folder, Redump ISO or XISO")
    ap.add_argument("--deluxe", help=f"{MOD_NAME} release folder (files/ + mod.json)")
    ap.add_argument("--gc-iso", help="GameCube disc, retail, GQPE78 rev 0, plain .iso")
    ap.add_argument("--out", help="output folder (apply) / patch folder (build)")
    ap.add_argument("--xiso", action="store_true", help="also pack an XISO image")
    ap.add_argument("--patch", default=patch_default, help="patch folder (default: next to the patcher)")
    ap.add_argument("--keep-work", action="store_true", help="keep the intermediate files")
    ap.add_argument("--emits", default=os.path.join(hport.WORKDIR, "tmp"),
                    help="build: the emit dirs the package was converted with")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.command == "build":
        args.out = args.out or os.path.join(hport.WORKDIR, "release", "patch")
        return build(args)

    interactive = not argv
    if interactive:
        print(f"{TITLE}\n\nDrag a file or folder into this window, then press Enter.\n")
        args.xbox = ask("1) Xbox game (folder, ISO or XISO): ")
        args.deluxe = ask(f"2) {MOD_NAME} folder (the one with files/ and mod.json): ")
        args.gc_iso = ask("3) Original GameCube .iso (GQPE78, without the mod): ")
        default_out = os.path.join(os.path.dirname(sys.executable if FROZEN else HERE),
                                   "BFBB DELUXE Xbox")
        args.out = ask(f"4) Output folder [{default_out}]: ") or default_out
        args.xiso = ask("5) Also create an XISO image? [y/N]: ").lower().startswith("y")
        print()
    missing = [f for f in ("xbox", "deluxe", "gc_iso", "out") if not getattr(args, f)]
    rc = EXIT["input"]
    if missing:
        print("missing: " + ", ".join("--" + m.replace("_", "-") for m in missing), file=sys.stderr)
    else:
        try:
            rc = apply(args, lambda s: print(s, flush=True))
        except InputError as ex:
            print(f"\nCan't continue: {ex}", file=sys.stderr)
            shutil.rmtree(os.path.abspath(args.out) + ".work", ignore_errors=True)
            rc = EXIT["input"]
        except Exception as ex:
            print(f"\nFailed: {ex}", file=sys.stderr)
            rc = EXIT["failed"]
    if interactive:
        input("\nPress Enter to close.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
