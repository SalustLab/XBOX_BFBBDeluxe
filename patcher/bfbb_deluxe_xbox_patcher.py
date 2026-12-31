#!/usr/bin/env python3
"""SalustLab BFBB DELUXE -> Xbox patcher.

Player side (the default): rebuilds the Xbox port from the player's own copies of
  1. SpongeBob SquarePants: Battle for Bikini Bottom, Xbox (USA) - a folder, a Redump ISO or an XISO;
  2. Battle for Bikini Bottom DELUXE - its release folder (files/ + mod.json).
The patch carries no game or mod data: hport's transcoders run here, on the player's files,
and xdelta3 closes the rest. Every output file is checked against the sha1 the release
was built with.

Maintainer side: `build` writes patch/ from a finished package/ (python hport.py package).
"""
import argparse
import array
import concurrent.futures
import contextlib
import csv
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import PureWindowsPath

FROZEN = getattr(sys, "frozen", False)
HERE = sys._MEIPASS if FROZEN else os.path.dirname(os.path.abspath(__file__))
if not FROZEN and not os.path.isfile(os.path.join(HERE, "hport.py")):
    sys.path.insert(0, os.path.dirname(HERE))   # hport.py lives at the repo root
import hport  # noqa: E402

MOD_NAME = f"DELUXE {hport.DELUXE_VERSION}"
TITLE = f"SalustLab - BFBB {MOD_NAME} for Xbox - patcher"
PATCH_FORMAT = 3
if FROZEN:
    PATCH_DEFAULT = os.path.join(os.path.dirname(sys.executable), "patch")
elif HERE == hport.WORKDIR:
    PATCH_DEFAULT = os.path.join(HERE, "patch")
else:
    PATCH_DEFAULT = os.path.join(hport.WORKDIR, "release", "patch")
XISO_SHA256 = "85772daa4da28016304da75175b2c7eb97d04f59a991645b64a256a46c4324e1"
MEDIA_XBE_SHA1 = "cea76d1850fd5cd300b04afa12a90ff023139d72"  # USA with F69 already applied
GC_ID, GC_REVISION = "GQPE78", 0
GC_DISC = "360ea847befccf40c2f7fb1a741bd533ff34845a"  # retail archive fingerprint
RECIPE_HEADER = {"format": PATCH_FORMAT, "version": hport.DELUXE_VERSION, "title": TITLE,
                 "tools": {"windows_sha1": hport.TOOL_SHA1}}
EMITS = ("rwtx", "sound", "geom", "csn", "text", "xmv")
XDVDFS_MAGIC = b"MICROSOFT*XBOX*MEDIA"
# Where the XDVDFS partition starts: XISO, Redump XGD1, XGD2, XGD3.
XDVDFS_BASES = (0, 0x18300000, 0xFD90000, 0x2080000)
EXIT = {"ok": 0, "input": 2, "failed": 3}


class InputError(Exception):
    """A problem with what the player gave us - shown as is, no traceback."""


# ------------------------------------------------------------------ tools

def tool(name):
    """Windows ships pinned binaries. POSIX uses native tools and verifies their results."""
    exe = name + (".exe" if os.name == "nt" else "")
    p = os.path.join(HERE, "bin", exe)
    try:
        if name in ("ffmpeg", "ffprobe"):
            return hport.xmv_tool(name)
        vendor = os.environ.get("BFBB_VENDOR")
        if not vendor and os.name == "nt":
            vendor = os.path.join(HERE, "..", "..", "BFBB-DELUXE-vendor")
        if vendor and not FROZEN and not os.path.isfile(p):
            if os.name == "nt" and name == "xdelta3":
                exe = "xdelta3-3.1.0-x86_64.exe"
            p = os.path.join(vendor, name, exe)
        return hport.native_tool(name, p if FROZEN or os.path.isfile(p) else shutil.which(name))
    except (OSError, ValueError) as ex:
        raise InputError(str(ex)) from ex


def file_hash(path, algorithm):
    h = hashlib.new(algorithm)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha1_file(path):
    return file_hash(path, "sha1")


@contextlib.contextmanager
def child_batch():
    """Reap only this batch on interruption, including an emitter's FFmpeg children."""
    children = []
    lock = threading.Lock()
    closed = False
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = ctypes.c_void_p
        job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())

    def start(cmd, stdout=subprocess.PIPE, cwd=None):
        with lock:
            if closed:
                raise RuntimeError("conversion cancelled")
            p = subprocess.Popen(cmd, cwd=cwd, stdout=stdout, stderr=subprocess.STDOUT,
                                 start_new_session=os.name != "nt",
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            children.append(p)
            if os.name == "nt" and not kernel.AssignProcessToJobObject(job, ctypes.c_void_p(int(p._handle))):
                error = ctypes.get_last_error()
                # A short xdelta invocation can finish before assignment. Windows
                # reports access denied in that case. Keep its actual exit status.
                if error != 5:
                    raise ctypes.WinError(error)
                try:
                    p.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    raise ctypes.WinError(error) from None
            return p

    try:
        yield start
    finally:
        with lock:
            closed = True
        if os.name == "nt":
            kernel.TerminateJobObject(job, 1)
            kernel.CloseHandle(job)
        for p in children:
            if p.poll() is None:
                if os.name == "nt":
                    p.kill()  # also covers a failed job assignment
                else:
                    import signal
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(p.pid, signal.SIGKILL)
            p.wait()


def run(start, cmd, cwd=None):
    p = start(cmd, cwd=cwd)
    output = p.communicate()[0]
    if p.returncode:
        raise RuntimeError(f"{os.path.basename(cmd[0])} exited {p.returncode}: "
                           f"{output.decode('utf-8', 'replace')[-500:]}")


def wait_converter(proc):
    # Windows' infinite process wait can defer KeyboardInterrupt until the
    # last frame has been encoded. Return to Python periodically instead.
    while True:
        try:
            return proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass


def safe_rel(rel):
    for part in rel.split("/"):
        if (not part or part.endswith((" ", ".")) or not set(part) <= hport.FATX_CHARS
                or PureWindowsPath(part).is_reserved()):
            raise InputError(f"invalid relative path: {rel!r}")
    return rel


def check_paths(inputs, outputs, *, temporary_root=False):
    """No writes under a source, or through an alias of another destination."""
    def canonical(p):
        path = os.path.normcase(os.path.realpath(p))
        if sys.platform == "darwin":  # default APFS aliases case and Unicode normalisation
            import unicodedata
            return unicodedata.normalize("NFD", path).casefold()
        return path

    seen = [canonical(p) for p in inputs]
    for path in outputs:
        path = canonical(path)
        for other in seen:
            try:
                common = os.path.commonpath((path, other))
            except ValueError:  # different drives
                continue
            # A temp volume may contain the game, but an input cannot contain TEMP.
            if common == other or (common == path and not temporary_root):
                raise InputError(f"overlapping paths: {path} and {other}")
        seen.append(path)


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
    dirs, names = set(), set()
    end = fh.seek(0, os.SEEK_END)

    def walk(sec, size, prefix):
        if not size:
            return
        if sec in dirs or size > 16 << 20 or base + sec * 2048 + size > end:
            raise InputError(f"invalid XDVDFS directory: {prefix}")
        dirs.add(sec)
        fh.seek(base + sec * 2048)
        d = fh.read(size)
        stack = [0]
        seen = set()
        while stack:
            off = stack.pop()
            if off in seen or off + 14 > len(d):
                raise InputError(f"invalid XDVDFS entry: {prefix}")
            seen.add(off)
            left, right, s, sz, attr, nl = struct.unpack_from("<HHIIBB", d, off)
            if left == 0xFFFF and right == 0xFFFF:
                continue
            name = d[off + 14:off + 14 + nl].decode("latin-1")
            if "/" in safe_rel(name) or len(name) != nl or base + s * 2048 + sz > end:
                raise InputError(f"invalid XDVDFS entry: {prefix}{name}")
            key = (prefix + name).lower()
            if key in names:
                raise InputError(f"case-insensitive name collision: {prefix}{name}")
            names.add(key)
            for child in (left, right):
                if child:
                    stack.append(child * 4)
            if attr & 0x10:
                walk(s, sz, prefix + name + "/")
            else:
                out.append((prefix + name, base + s * 2048, sz))
    walk(root_sec, root_size, "")
    return out


def extract_xbox_image(path, dest, say, targets):
    with open(path, "rb") as fh:
        base = xdvdfs_base(fh)
        if base is None:
            raise InputError(f"{path}: not an Xbox disc image (no XDVDFS volume found)")
        spelling = {e["rel"].lower(): e["rel"] for e in targets}
        files = [(spelling[r.lower()], off, n) for r, off, n in xdvdfs_files(fh, base)
                 if r.lower() in spelling]
        if sum(n for _, _, n in files) > sum(e["size"] for e in targets):
            raise InputError("Xbox disc files exceed the space reserved for the retail game")
        say(f"  extracting {len(files)} files from the Xbox image ...")
        for rel, off, size in files:
            p = os.path.join(dest, *rel.split("/"))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            fh.seek(off)
            left = size
            with open(p, "xb") as o:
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
    for rel, p in hport.walk_files(root, skip):
        if rel.lower() in idx:
            raise InputError(f"case-insensitive name collision: {idx[rel.lower()]} and {p}")
        idx[rel.lower()] = p
    return idx


def canonical_tree(root, index, names, work, dest_name, *, reserve=0):
    """The scan keys and the retail twin lookups must see the same spelling as the recipe."""
    paths = [(rel, index[rel.lower()]) for rel in names if rel.lower() in index]
    if all(os.path.relpath(src, root).replace(os.sep, "/") == rel for rel, src in paths):
        return root
    if reserve:
        check_space(work, reserve, False, extra=sum(os.path.getsize(src) for _, src in paths))
    dest = os.path.join(work, dest_name)
    for rel, src in paths:
        path = os.path.join(dest, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        shutil.copyfile(src, path)
    return dest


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
    with open(hport.GC_ISO, "rb") as fh:
        check_gc_header(fh.read(32))
    h = hashlib.sha1()
    for rel in sorted(hport.gc_iso_archives(), key=str.lower):
        h.update(rel.lower().encode() + b"\0" + hashlib.sha1(hport.gc_iso_read(rel)).digest())
    return h.hexdigest()


def check_gc_header(header):
    if len(header) != 32 or header[28:32] != b"\xc2\x33\x9f\x3d":
        raise InputError("invalid GameCube disc header")
    if header[:6] != GC_ID.encode("ascii") or header[7] != GC_REVISION:
        raise InputError(f"expected {GC_ID}, revision {GC_REVISION}, "
                         f"got {header[:6]!r}, revision {header[7]}")


def check_emits(recipe, emit_root):
    """Report the first mismatch in recipe order, before xdelta3 sees a bad source."""
    for ref, expected in recipe["inputs"].items():
        if not ref.startswith("emit:"):
            continue
        try:
            actual = sha1_file(ref_path(ref, {}, emit_root))
        except FileNotFoundError:
            actual = None
        if actual != expected:
            if ref.startswith("emit:xmv/"):
                raise RuntimeError(f"FFmpeg produced a different movie ({ref}). Try FFmpeg and ffprobe "
                                   "7.1.1 via BFBB_FFMPEG or use the bundled Windows installer. "
                                   "No Xbox files were built.")
            raise RuntimeError(f"converted source does not match the release: {ref}")


def check_f75(groups, inputs):
    """Only references to checked archives, with one Xbox donor per mod asset."""
    if not isinstance(groups, dict) or set(groups) != {"text", "rwtx", "modl", "sound"}:
        raise InputError("invalid f75 groups")
    donors = {ref[5:].lower() for ref in inputs if ref.startswith("xbox:")}
    seen = set()
    for rows in groups.values():
        if not isinstance(rows, list):
            raise InputError("invalid f75 identifiers")
        for row in rows:
            if not isinstance(row, list) or len(row) != 3:
                raise InputError("invalid f75 entry")
            rel, aid, donor = row
            if (not isinstance(rel, str) or not isinstance(donor, str)
                    or not rel.lower().endswith(hport.ARCHIVE_EXT) or not donor.endswith(hport.ARCHIVE_EXT)
                    or "mod:" + rel not in inputs or donor not in donors
                    or type(aid) is not int or not 0 <= aid <= 0xffffffff or (rel, aid) in seen):
                raise InputError("invalid or duplicate f75 asset")
            seen.add((rel, aid))
        if rows != sorted(rows):
            raise InputError("unsorted f75 identifiers")


def read_recipe(patch):
    """Check identity and closure before invoking any converters or copying a release."""
    try:
        with open(os.path.join(patch, "recipe.json"), encoding="utf-8") as fh:
            recipe = json.load(fh)
        for key, want in RECIPE_HEADER.items():
            if recipe.get(key) != want:
                raise InputError(f"{patch}: incompatible {key} for {TITLE} (expected {want})")
        files, inputs, deltas = recipe["files"], recipe["inputs"], recipe["deltas"]
        if set(recipe) != {*RECIPE_HEADER, "inputs", "files", "deltas", "f75", "xiso_sha256"}:
            raise InputError("unexpected or missing recipe fields")
        if not re.fullmatch("[0-9a-f]{64}", recipe["xiso_sha256"]):
            raise InputError("invalid xiso_sha256")
        check_f75(recipe["f75"], inputs)
        if len(files) != 280 or len({safe_rel(e["rel"]).lower() for e in files}) != len(files):
            raise InputError("expected 280 distinct Xbox files in recipe")
        videos = set()
        needed = set()
        names = set()
        for i, e in enumerate(files):
            if (set(e) != {"rel", "size", "sha1", "refs", "delta"} or not isinstance(e["refs"], list)
                    or not re.fullmatch("[0-9a-f]{40}", e["sha1"]) or type(e["size"]) is not int or e["size"] < 0):
                raise InputError(f"invalid size or hash for {e['rel']}")
            refs = e["refs"]
            if e["delta"] is not None:
                if e["delta"] != f"{i:04d}.vcdiff" or not refs:
                    raise InputError(f"invalid delta entry for {e['rel']}")
                names.add(e["delta"])
            elif len(refs) != 1 or inputs[refs[0]] != e["sha1"]:
                raise InputError(f"invalid copy entry for {e['rel']}")
            for ref in refs:
                if ref.startswith(("swap16:mod:", "swap32:mod:")):
                    ref = ref.split(":", 1)[1]
                needed.add(ref)
                if ref.startswith("emit:xmv/"):
                    videos.add(ref[len("emit:xmv/"):-4].lower())
        biks = {r for r in inputs if r.startswith("mod:") and r.lower().endswith(".bik")}
        if len(biks) != 10 or len(videos) != 10 or {r[4:-4].lower() for r in biks} != videos:
            raise InputError("expected 10 matching Bink inputs and XMV outputs")
        if needed | biks != set(inputs):
            raise InputError("missing or unexpected recipe inputs")
        for ref, digest in inputs.items():
            tree, rel = ref.split(":", 1)
            safe_rel(rel)
            if tree not in ("emit", "xbox", "mod") or not re.fullmatch("[0-9a-f]{40}", digest):
                raise InputError(f"invalid input: {ref}")
        folder = os.path.join(patch, "deltas")
        if names != set(deltas) or names != set(os.listdir(folder)):
            raise InputError("missing or unexpected delta files")
        for name in sorted(names):
            if sha1_file(os.path.join(folder, name)) != deltas[name]:
                raise InputError(f"damaged delta: {name}")
        return recipe
    except (AttributeError, OSError, KeyError, ValueError, TypeError) as ex:
        raise InputError(f"{patch}: invalid patch: {ex}") from ex


# ------------------------------------------------------------------ maintainer: build

def read_package():
    with open(os.path.join(hport.PACKAGE_DIR, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    with open(os.path.join(hport.MOD_ROOT, "..", "mod.json"), encoding="utf-8-sig") as fh:
        mod = json.load(fh)
    if (mod.get("ModName") != hport.MOD_FOLDER or manifest.get("version") != hport.DELUXE_VERSION
            or not os.path.samefile(manifest["mod_root"], hport.MOD_ROOT)
            or not os.path.samefile(manifest["retail_root"], hport.GAME_ROOT)):
        raise InputError(f"package was not built for {hport.MOD_FOLDER} and the current Xbox tree")
    files = manifest["files"]
    if (len(files) != 280 or sum(e["size"] for e in files) != manifest["total_bytes"]
            or sum(e["source"] == "xmv" for e in files) != 10):
        raise InputError("incomplete 1.2.3 manifest, run hport.py package --xmv tmp/xmv")
    for e in files:
        path = os.path.join(hport.PACKAGE_DIR, safe_rel(e["rel"]))
        if os.path.getsize(path) != e["size"] or sha1_file(path) != e["sha1"]:
            raise InputError(f"{path} differs from package manifest")
    return manifest


def source_indexes(manifest, emit_root):
    trees = {"xbox": tree_index(manifest["retail_root"], hport.NOT_GAME),
             "mod": tree_index(manifest["mod_root"])}
    return trees, emit_index(emit_root)


def check_sources(recipe, manifest, emit_root):
    trees, emits = source_indexes(manifest, emit_root)
    for entry, target in zip(manifest["files"], recipe["files"]):
        if refs_for(entry, trees, emits) != target["refs"]:
            raise InputError(f"{entry['rel']}: recipe sources differ in content or order")
    for ref, want in recipe["inputs"].items():
        if sha1_file(ref_path(ref, trees, emit_root)) != want:
            raise InputError(f"recipe input hash mismatch: {ref}")


def check_release(patch, manifest, emit_root=None):
    recipe = read_recipe(patch)
    def targets(files):
        return [(e["rel"], e["size"], e["sha1"]) for e in files]
    if targets(recipe["files"]) != targets(manifest["files"]):
        raise InputError("recipe and package manifest differ")
    # build just derived the refs and hashes. A later release must recheck them.
    if emit_root is not None:
        check_sources(recipe, manifest, emit_root)
    return recipe


def promote(staged, dest, archive=None):
    """Keep any previous tree intact, even if the final atomic ZIP replacement fails."""
    old = None
    if os.path.lexists(dest):
        backup = tempfile.mkdtemp(prefix=".previous-", dir=os.path.dirname(dest))
        old = os.path.join(backup, os.path.basename(dest))
        os.rename(dest, old)
        print(f"Previous build saved to {old}")
    try:
        os.rename(staged, dest)
        if archive:
            try:
                os.replace(archive, dest + ".zip")
            except BaseException:
                os.rename(dest, staged)
                raise
    except BaseException:
        if old:
            os.rename(old, dest)
        raise


def build(args):
    out = os.path.abspath(args.out)
    check_paths([hport.PACKAGE_DIR, hport.GAME_ROOT, os.path.dirname(hport.MOD_ROOT),
                 hport.GC_ISO, args.emits], [out])
    if os.path.lexists(out) and not os.path.isfile(os.path.join(out, "recipe.json")):
        raise InputError(f"{out}: refusing to replace a folder without recipe.json")
    manifest = read_package()
    if gc_fingerprint() != GC_DISC:
        raise InputError("expected the unmodified GQPE78 rev 0 disc")
    parent = os.path.dirname(out)
    os.makedirs(parent, exist_ok=True)
    work = tempfile.mkdtemp(prefix=".patch-", dir=parent)
    try:
        staged = os.path.join(work, "patch")
        build_patch(manifest, args.emits, staged, work, hport.f75_ids(), XISO_SHA256)
        check_release(staged, manifest)
        promote(staged, out)
    finally:
        if args.keep_work:
            print(f"Work folder: {work}")
        else:
            shutil.rmtree(work)
    return 0


def build_patch(manifest, emit_root, out, work, f75, xiso_sha256):
    deltas = os.path.join(out, "deltas")
    os.makedirs(deltas)
    trees, emits = source_indexes(manifest, emit_root)
    xdelta = tool("xdelta3")
    inputs = {"mod:" + e["rel"]: sha1_file(os.path.join(hport.MOD_ROOT, safe_rel(e["rel"])))
              for e in manifest["excluded"] if e["rel"].lower().endswith(".bik")}

    def one(i, e):
        refs = refs_for(e, trees, emits)
        paths = [ref_path(r, trees, emit_root) for r in refs]
        for r, p in zip(refs, paths):
            if r not in inputs and not r.startswith("swap"):
                inputs[r] = sha1_file(p)
        target = os.path.join(hport.PACKAGE_DIR, *e["rel"].split("/"))
        rec = {"rel": e["rel"], "size": e["size"], "sha1": e["sha1"], "refs": refs}
        if len(refs) == 1 and inputs[refs[0]] == e["sha1"]:
            return rec | {"delta": None}
        src = os.path.join(work, f"{i}.src")
        concat(refs, trees, emit_root, src)
        name = f"{i:04d}.vcdiff"
        # -A omits the local build path and the random workspace name.
        run(start, [xdelta, "-e", "-A", "-9", "-f", "-B", str(max(os.path.getsize(src), 1 << 20)),
                    "-s", src, target, os.path.join(deltas, name)])
        os.remove(src)
        return rec | {"delta": name}

    t = time.time()
    # Encoding allocates a source window of up to 642 MB plus the match
    # tables per process. One encoder per logical CPU can exhaust memory.
    with concurrent.futures.ThreadPoolExecutor(min(os.cpu_count() or 4, 4)) as ex, child_batch() as start:
        files = list(ex.map(lambda ie: one(*ie), enumerate(manifest["files"])))
    recipe = {**RECIPE_HEADER, "f75": f75, "xiso_sha256": xiso_sha256,
              "inputs": dict(sorted(inputs.items())), "files": files,
              "deltas": {name: sha1_file(os.path.join(deltas, name)) for name in sorted(os.listdir(deltas))}}
    with open(os.path.join(out, "recipe.json"), "w", encoding="utf-8") as fh:
        json.dump(recipe, fh, indent=0)
    size = sum(os.path.getsize(os.path.join(deltas, f)) for f in os.listdir(deltas))
    print(f"build: {len(files)} files, {sum(1 for f in files if f['delta'])} deltas, "
          f"{size:,} B of deltas for {manifest['total_bytes']:,} B of package "
          f"({100 * size / manifest['total_bytes']:.2f}%) in {time.time() - t:.0f} s")


# ------------------------------------------------------------------ player: apply

def set_roots(xbox, mod, work):
    hport.GAME_ROOT, hport.MOD_ROOT, hport.WORKDIR = xbox, mod, work
    hport.LEDGER = os.path.join(work, "ledger.jsonl")
    hport.OUTDIR = os.path.join(work, "out")
    hport.CONVERT_LOG = os.path.join(work, "convert-log.jsonl")
    hport.PACKAGE_DIR = os.path.join(work, "package")
    hport.GC_ISO = None
    with open(os.path.join(work, "f75.json"), encoding="utf-8") as fh:
        hport.PLAYER_F75 = json.load(fh)


def hport_child(argv):
    """One emitter or scan, with a private copy of the validated selections."""
    set_roots(*argv[:3])
    sys.argv = ["hport"] + argv[3:]
    return hport.main()


def hport_cmd(roots, *verb):
    me = [sys.executable] if FROZEN else [sys.executable, os.path.abspath(__file__)]
    return me + ["_hport", *roots, *verb]


def check_space(parent, total, only, *, extra=0):
    # 1.2.3: 1.87 GB of emitters and 1.86 GB of retail files (image or
    # canonical copy). The eight largest concurrent delta sources total
    # 2.20 GB and are removed before packing. Reserve the larger XISO size.
    need = total + (64 << 20) + extra
    if only:
        if shutil.disk_usage(parent).free < need:
            raise InputError(f"not enough space in {parent}: need {need:,} bytes for the image")
        return
    need += total + (4 << 30)
    need += 512 << 20  # FFmpeg AVI in the private workspace
    free = shutil.disk_usage(parent).free
    if free < need:
        raise InputError(f"not enough space in {parent}: need {need:,} bytes, {free:,} free")


@contextlib.contextmanager
def workspace(out, inputs, keep, say):
    parent = os.path.dirname(out)
    os.makedirs(parent, exist_ok=True)
    work = tempfile.mkdtemp(prefix=".bfbb-", dir=parent)
    try:
        check_paths(inputs + [out], [work])
        yield work
    finally:
        if keep:
            say(f"Work folder: {work}")
        else:
            shutil.rmtree(work)


def verify_folder(out, files):
    found = tree_index(out)
    if len(found) != len(files):
        raise InputError(f"{out}: expected exactly {len(files)} files")
    for e in files:
        path = found.get(e["rel"].lower())
        if (not path or os.path.relpath(path, out).replace(os.sep, "/") != e["rel"]
                or os.path.getsize(path) != e["size"] or sha1_file(path) != e["sha1"]):
            raise InputError(f"{out}: missing or changed file: {e['rel']}")


def verify_xiso(fh, files):
    if xdvdfs_base(fh) != 0:
        raise InputError("packed image has no XDVDFS volume")
    entries = {rel: (off, size) for rel, off, size in xdvdfs_files(fh, 0)}
    if set(entries) != {e["rel"] for e in files}:
        raise InputError("packed image file list does not match the release")
    for e in files:
        off, size = entries[e["rel"]]
        fh.seek(off)
        if size != e["size"] or hashlib.sha1(fh.read(size)).hexdigest() != e["sha1"]:
            raise InputError(f"packed image differs: {e['rel']}")


def normalise_layout(image, folder, files):
    """Replay the directory order of xdvdfs 0.8.3 on NTFS in the private image.

    Native pack enumerates directories in host order. The reference inserted
    names in ascending order into its AVL tree, then allocated in pre-order.
    Keep the volume descriptor and use only files already checked on both sides.
    """
    sector = 2048
    dirs = {}
    sizes = {}
    for entry in files:
        path = tuple(entry["rel"].split("/"))
        sizes[path] = entry["size"]
        for i, name in enumerate(path):
            dirs.setdefault(path[:i], set()).add(name)

    tables = {}
    for parent in sorted(dirs, reverse=True):
        buf = bytearray()
        records = []

        def insert(names):
            if not names:
                return 0
            # With sorted insertions the root moves at 3, 6, 12, 24, ... nodes.
            n = len(names)
            pivot = (1 << (n // 3).bit_length()) - 1
            name = names[pivot]
            path = parent + (name,)
            length = (14 + len(name) + 3) & ~3
            if len(buf) % sector + length > sector:
                buf.extend(b"\xff" * (-len(buf) % sector))
            offset = len(buf)
            records.append((offset, path))
            buf.extend(b"\xff" * length)
            left = insert(names[:pivot])
            right = insert(names[pivot + 1:])
            struct.pack_into("<HHIIBB", buf, offset, left, right, 0, sizes[path],
                             0x10 if path in dirs else 0x20, len(name))
            buf[offset + 14:offset + 14 + len(name)] = name.encode("ascii")
            return offset // 4

        insert(sorted(dirs[parent], key=str.upper))
        sizes[parent] = len(buf)  # the root reports the exact length
        buf.extend(b"\xff" * (-len(buf) % sector))
        if parent:
            sizes[parent] = len(buf)
        tables[parent] = buf, records

    with open(image, "r+b") as fh:
        fh.truncate(33 * sector)
        fh.seek(32 * sector + len(XDVDFS_MAGIC))
        fh.write(struct.pack("<II", 33, sizes[()]))
        locations = {(): 33}
        cursor = 33 + len(tables[()][0]) // sector
        for parent in sorted(tables):
            buf, records = tables[parent]
            for offset, path in records:
                struct.pack_into("<I", buf, offset + 4, cursor)
                if path in dirs:
                    locations[path] = cursor
                else:
                    fh.seek(cursor * sector)
                    with open(os.path.join(folder, *path), "rb") as src:
                        shutil.copyfileobj(src, fh, 1 << 20)
                cursor += max(1, (sizes[path] + sector - 1) // sector)
            fh.seek(locations[parent] * sector)
            fh.write(buf)
        fh.truncate((cursor + 31) // 32 * 32 * sector)


def publish_image(temp, image):
    """Create the final name atomically. POSIX rename would replace a late arrival."""
    if os.name == "nt":
        os.rename(temp, image)
    else:
        os.link(temp, image)
        os.unlink(temp)


def apply(args, say):
    t0 = time.time()
    out = os.path.abspath(args.out)
    only = args.xiso_only
    inputs = [args.patch]
    if not only:
        # files/ may be a symlink or a junction outside the selected directory.
        inputs.extend([args.xbox, args.deluxe, os.path.join(args.deluxe, "files")])
    image = out + ".xiso.iso" if args.xiso or only else None
    destinations = [out] + ([image] if image else [])
    if os.name == "nt":
        for path in inputs + destinations:
            if len(os.path.abspath(path).encode("utf-16-le")) // 2 >= 260:
                raise InputError(f"choose a shorter path (Windows limit of 260 characters): {path}")
    check_paths(inputs, destinations)
    if not only:
        # A historical DELUXE subfolder under the retail root is explicitly
        # excluded from both the index and the scan. All other roots are disjoint.
        try:
            rel = os.path.relpath(os.path.realpath(args.deluxe), os.path.realpath(args.xbox))
        except ValueError:  # separate drives
            rel = ""
        if rel.split(os.sep)[0].lower() not in {s.lower() for s in hport.NOT_GAME}:
            check_paths([args.xbox], [args.deluxe])
        check_paths(inputs[1:], [args.patch])
        # tempfile probes a candidate by writing into it. Check configured
        # directories before that probe and the selected temp root after it.
        for var in ("TMPDIR", "TEMP", "TMP"):
            if os.environ.get(var):
                check_paths(inputs + destinations, [os.environ[var]], temporary_root=True)
        check_paths(inputs + destinations, [tempfile.gettempdir()], temporary_root=True)
    if not only and os.path.lexists(out):
        raise InputError(f"{out} already exists - pick a new output folder")
    if image and os.path.lexists(image):
        raise InputError(f"{image} already exists - move it before packing")
    recipe = read_recipe(args.patch)
    files = recipe["files"]
    if only:
        say("Rechecking the Xbox folder")
        verify_folder(out, files)
    with workspace(out, inputs, args.keep_work, say) as work:
        if os.name == "nt" and not only and len(work.encode("utf-16-le")) // 2 + len("/279.src") >= 260:
            raise InputError("choose a shorter output path (Windows limit of 260 characters)")
        check_space(work, sum(e["size"] for e in files), only)
        if not only:
            partial = os.path.join(work, "partial")
            os.mkdir(partial)
            os.mkdir(os.path.join(work, "logs"))
            apply_files(args, say, recipe, out, work, partial)
        if image:
            say("[5/5] Packing the XISO")
            temp = os.path.join(work, "packed.iso")
            with child_batch() as start:
                run(start, [tool("xdvdfs"), "pack", out, temp])
            with open(temp, "rb") as fh:
                verify_xiso(fh, files)
            if file_hash(temp, "sha256") != recipe["xiso_sha256"]:
                say("  Matching the release disc layout")
                normalise_layout(temp, out, files)
                with open(temp, "rb") as fh:
                    verify_xiso(fh, files)
                if file_hash(temp, "sha256") != recipe["xiso_sha256"]:
                    raise InputError("XISO layout differs from the release. Use xdvdfs 0.8.3 "
                                     "and retry the verified folder with --xiso-only.")
            publish_image(temp, image)
            say(f"  {image} ({len(files)} XDVDFS files verified)")
        else:
            say("[5/5] XISO skipped (folder only)")
    say(f"Done in {(time.time() - t0) / 60:.1f} min -> {out}")
    return 0


def prepare_retail_xbe(retail, work, say):
    """Undo F69 only for the known XISO variant. The recipe still checks the result."""
    path = retail["default.xbe"]
    with open(path, "rb") as src:
        raw = bytearray(src.read(0x28C000 + 1))
    if len(raw) != 0x28C000 or hashlib.sha1(raw).hexdigest() != MEDIA_XBE_SHA1:
        return retail
    raw[0x1A747A] = 0x7D  # retail JGE in place of JMP
    path = os.path.join(work, "base.xbe")
    with open(path, "xb") as dest:
        dest.write(raw)
    say("  Found the media check patch. Restored the original byte in a temporary copy.")
    # Keep the scan index unchanged: canonical_tree would otherwise copy the entire disc.
    return {**retail, "default.xbe": path}


def apply_files(args, say, recipe, out, work, partial):
    patch = args.patch

    # 1. inputs
    say("[1/5] Reading your inputs")
    xbox = os.path.abspath(args.xbox)
    if os.path.isfile(xbox):
        dest = os.path.join(work, "xbox")
        extract_xbox_image(xbox, dest, say, recipe["files"])
        xbox = dest
    retail = tree_index(xbox, hport.NOT_GAME)
    if "default.xbe" not in retail:
        raise InputError(f"{xbox}: no default.xbe here - point at the Xbox game folder or its ISO/XISO")
    say("[2/5] Checking your files")
    mod = os.path.abspath(os.path.join(args.deluxe, "files"))
    try:
        with open(os.path.join(args.deluxe, "mod.json"), encoding="utf-8-sig") as fh:
            name = json.load(fh).get("ModName")
    except (OSError, ValueError, AttributeError) as ex:
        raise InputError(f"Select the {MOD_NAME} folder containing files/ and mod.json.") from ex
    if name != hport.MOD_FOLDER or not os.path.isdir(mod):
        raise InputError(f"Expected {MOD_NAME} with its original files/ and mod.json.")
    trees = {"xbox": prepare_retail_xbe(retail, work, say), "mod": tree_index(mod)}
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
    with open(os.path.join(work, "f75.json"), "x", encoding="utf-8") as fh:
        json.dump(recipe["f75"], fh)
    mod_names = [r[4:] for r in recipe["inputs"] if r.startswith("mod:")]
    allowed = {r.lower() for r in mod_names}
    for rel, path in trees["mod"].items():
        if rel not in allowed and rel.endswith((".hip", ".hop", ".bik")) and os.path.getsize(path):
            raise InputError(f"Unexpected file in {MOD_NAME}: {rel}. Use a fresh extraction.")
    # The normal space budget includes one copy of the Xbox disc.
    mod = canonical_tree(mod, trees["mod"], mod_names, work, "mod",
                         reserve=sum(e["size"] for e in recipe["files"]))
    xbox = canonical_tree(xbox, retail, (e["rel"] for e in recipe["files"]), work, "canonical")
    roots = [xbox, mod, work]
    required = {ref.split("/", 1)[0] for ref in recipe["inputs"] if ref.startswith("emit:")}
    if "emit:xmv" in required:
        tool("ffmpeg")
        tool("ffprobe")
    xdelta = tool("xdelta3")
    say("[3/5] Converting textures, sound, models, cutscenes, text and video (a few minutes)")
    emit_root = os.path.join(work, "emit")
    with child_batch() as start:
        def launch(verb, *options):
            with open(os.path.join(work, "logs", verb + ".log"), "wb") as log:
                return start(hport_cmd(roots, verb, *options), stdout=log)

        logs = os.path.join(work, "logs") if args.keep_work else "retry with --keep-work for logs"
        if wait_converter(launch("scan")):
            raise RuntimeError(f"scan failed - {logs}")
        procs = {d: launch(d, "--emit", os.path.join(emit_root, d)) for d in EMITS if "emit:" + d in required}
        for d, proc in procs.items():
            rc = wait_converter(proc)
            if rc and d == "xmv":
                raise RuntimeError("Video conversion failed. Check that FFmpeg and ffprobe support Bink "
                                   f"and WMV2. Try FFmpeg 7.1.1 or the Windows installer. Logs: {logs}")
            if rc:
                raise RuntimeError(f"{d} failed (exit {rc}) - {logs}")
            say(f"  {d:6} done")

    check_emits(recipe, emit_root)

    # 3. rebuild every file
    say("[4/5] Building the Xbox files")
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
            # The pinned xdelta3 reads ANSI argv on Windows. Only pass ASCII
            # basenames, even when the patch and the output are on different drives.
            delta = os.path.join(work, e["delta"])
            shutil.copyfile(os.path.join(patch, "deltas", e["delta"]), delta)
            run(start, [xdelta, "-d", "-B", str(max(os.path.getsize(src), 1 << 20)), "-s",
                 f"{i}.src", e["delta"], f"{i}.dst"], cwd=work)
            os.rename(os.path.join(work, f"{i}.dst"), target)
            os.remove(delta)
            os.remove(src)
        if os.path.getsize(target) != e["size"] or sha1_file(target) != e["sha1"]:
            return f"{e['rel']}: result does not match the release"
        done[0] += 1
        if done[0] % 25 == 0:
            say(f"  {done[0]}/{len(files)}")
        return None

    with concurrent.futures.ThreadPoolExecutor(min(os.cpu_count() or 4, 8)) as ex, child_batch() as start:
        errs = [r for r in ex.map(lambda ie: one(*ie), enumerate(files)) if r]
    if errs:
        raise RuntimeError("Some files did not rebuild correctly:\n    " + "\n    ".join(errs[:10]))
    if os.path.lexists(out):
        raise InputError(f"{out} already exists - pick a new output folder")
    os.rename(partial, out)
    say(f"  {len(files)} files verified (sha1)")


# ------------------------------------------------------------------ selftest

def selftest_release():
    from pathlib import Path

    def rejected(error, message, call, *args):
        try:
            call(*args)
        except error as ex:
            assert message in str(ex), ex
        else:
            raise AssertionError(f"expected {message}")

    if FROZEN:
        for name in hport.TOOL_SHA1:
            tool(name)
    elif HERE == hport.WORKDIR:
        assert PATCH_DEFAULT == os.path.join(HERE, "patch")
    else:
        assert PATCH_DEFAULT == os.path.join(os.path.dirname(HERE), "release", "patch")
    header = b"GQPE78" + bytes(22) + b"\xc2\x33\x9f\x3d"
    check_gc_header(header)
    rejected(InputError, "header", check_gc_header, b"")
    rejected(InputError, "GQPE78", check_gc_header, b"GQPP78" + header[6:])
    rejected(InputError, "revision 0", check_gc_header, header[:7] + b"\x01" + header[8:])

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        sha = "a9993e364706816aba3e25717850c26c9cd0d89d"  # SHA1("abc")
        for folder in ("geom", "sound", "deltas"):
            (root / folder).mkdir()
        emits = {"inputs": {"emit:geom/a": sha, "emit:sound/b": sha}}
        (root / "geom/a").write_bytes(b"abc")
        (root / "sound/b").write_bytes(b"bad")
        rejected(RuntimeError, "emit:sound/b", check_emits, emits, tmp)
        (root / "sound/b").write_bytes(b"abc")
        check_emits(emits, tmp)
        (root / "xmv").mkdir()
        (root / "xmv/logo.xmv").write_bytes(b"other encoder")
        rejected(RuntimeError, "FFmpeg produced a different movie", check_emits,
                 {"inputs": {"emit:xmv/logo.xmv": sha}}, tmp)
        rejected(ValueError, "pinned ffmpeg", hport.pinned_tool, "ffmpeg", root / "geom/a")

        for name in EMITS[:-1]:
            (root / name).mkdir(exist_ok=True)
            (root / name / "index.tsv").write_text("mod_rel\tasset_id\tpayload\n", encoding="utf-8")
        (root / "retail").mkdir()
        (root / "mod").mkdir()
        (root / "mod/boot.HIP").write_bytes(b"abc")
        (root / "mod/logo.bik").write_bytes(b"abc")
        manifest = dict(retail_root=root / "retail", mod_root=root / "mod",
                        files=[{"rel": "boot.HIP", "source": "converted"}])
        refs = ["mod:boot.HIP", "swap32:mod:boot.HIP", "swap16:mod:boot.HIP"]
        source = {"files": [{"refs": refs}], "inputs": {"mod:boot.HIP": sha, "mod:logo.bik": sha}}
        check_sources(source, manifest, root)
        refs[1], refs[2] = refs[2], refs[1]
        rejected(InputError, "order", check_sources, source, manifest, root)
        refs[1], refs[2] = refs[2], refs[1]
        source["inputs"]["mod:logo.bik"] = "0" * 40
        rejected(InputError, "mod:logo.bik", check_sources, source, manifest, root)

        files, inputs = [], {}
        for i in range(280):
            if i < 10:
                rel = f"fmv/{i}.xmv"
                inputs[f"mod:fmv/{i}.bik"] = sha
                ref = "emit:xmv/" + rel
            else:
                rel = f"{i}.bin"
                ref = "xbox:" + rel
            inputs[ref] = sha
            files.append(dict(rel=rel, size=3, sha1=sha, refs=[ref], delta=None))
        files[-1]["delta"] = "0279.vcdiff"
        delta = root / "deltas/0279.vcdiff"
        delta.write_bytes(b"abc")
        f75 = dict(text=[], rwtx=[], modl=[], sound=[])
        sample = ["boot.HIP", 123, "font.hip"]
        archives = {"mod:boot.HIP": sha, "xbox:font.HIP": sha}
        check_f75(dict(f75, text=[sample]), archives)
        for rows in ([sample, sample], [sample + ["payload"]], [["boot.HIP", -1, "font.hip"]],
                     [["boot.HIP", True, "font.hip"]], [["boot.HIP", 123, "../font.hip"]]):
            rejected(InputError, "f75", check_f75, dict(f75, text=rows), archives)
        recipe = dict(RECIPE_HEADER, inputs=inputs, files=files, deltas={delta.name: sha},
                      f75=f75, xiso_sha256=XISO_SHA256)
        path = root / "recipe.json"
        assert PATCH_FORMAT == 3 and not any(key.startswith("gc_") for key in recipe)
        for key in ("format", "version", "title", "tools", "f75"):
            path.write_text(json.dumps(dict(recipe, **{key: None})), encoding="utf-8")
            rejected(InputError, key, read_recipe, tmp)
        del inputs["mod:fmv/0.bik"]
        path.write_text(json.dumps(recipe), encoding="utf-8")
        rejected(InputError, "10 matching Bink", read_recipe, tmp)
        inputs["mod:fmv/0.bik"] = sha
        path.write_text(json.dumps(recipe), encoding="utf-8")
        check_release(tmp, {"files": files})
        rejected(InputError, "manifest", check_release, tmp, {"files": files[:-1]})
        delta.write_bytes(b"bad")
        rejected(InputError, "damaged delta", read_recipe, tmp)
        delta.unlink()
        rejected(InputError, "missing or unexpected delta", read_recipe, tmp)
    print("selftest: maintainer disc, Binks, encoder mismatch, pins, v3 recipe, F75 and deltas passed")


def selftest_paths():
    from pathlib import Path
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        image = root / "game.iso"
        image.write_bytes(b"keep")
        packed = root / "packed.iso"
        packed.write_bytes(b"new")
        try:
            publish_image(packed, image)
        except FileExistsError:
            assert image.read_bytes() == b"keep" and packed.read_bytes() == b"new"
        else:
            raise AssertionError("replaced another image")
        out = str(root / "game")
        for suffix in (".work", ".partial"):
            folder = root / ("game" + suffix)
            folder.mkdir()
            (folder / "sentinel").write_bytes(b"keep")
        for keep in (False, True):
            for failed in (False, True):
                try:
                    with workspace(out, [], keep, lambda msg: None) as work:
                        Path(work, "marker").touch()
                        if failed:
                            raise InputError("cancel")
                except InputError as ex:
                    assert failed and str(ex) == "cancel"
                assert Path(work, "marker").exists() == keep
                for suffix in (".work", ".partial"):
                    assert (root / ("game" + suffix) / "sentinel").read_bytes() == b"keep"
        for a, b in ((out, out), (tmp, out), (out, tmp)):
            try:
                check_paths([a], [b])
            except InputError:
                continue
            raise AssertionError("accepted overlapping paths")
        for i, name in enumerate(("boot.HIP", "boot.hip")):
            src = root / str(i)
            (src / "HB").mkdir(parents=True)
            (src / name).write_bytes(b"abc")
            (src / "HB" / "HB01.hip").write_bytes(b"abc")
            files = [dict(rel=r, size=3, sha1="a9993e364706816aba3e25717850c26c9cd0d89d")
                     for r in ("boot.HIP", "hb/hb01.HIP")]
            with workspace(out, [src], False, print) as work:
                view = canonical_tree(str(src), tree_index(src), (e["rel"] for e in files), work, "canonical")
                verify_folder(view, files)
                assert name in os.listdir(src) and "HB" in os.listdir(src)
        try:
            check_space(tmp, 1 << 64, True)
        except InputError as ex:
            assert "not enough space" in str(ex)
        else:
            raise AssertionError("ignored full disk")
    print("selftest: work ownership, overlap, Xbox spelling and space passed")


def selftest():
    """The XDVDFS reader on a tiny image built here: two files at the root, one in a subdir."""
    import io
    selftest_release()
    selftest_paths()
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
    files = [dict(rel=r, size=n, sha1=hashlib.sha1(b"abc" if n == 3 else b"wxyz").hexdigest())
             for r, n in got]
    verify_xiso(fh, files)
    for altered in (img.replace(b"b.bin", b"A.TXT"), img.replace(b"a.txt", b"../ab"),
                    img.replace(b"wxyz", b"wxy!"), img[:-2048]):
        try:
            verify_xiso(io.BytesIO(altered), files)
        except InputError:
            continue
        raise AssertionError("invalid XISO accepted")
    e = {"rel": "b1/b101.HOP", "source": "converted"}
    trees = {"xbox": {"b1/b101.hop": "x"}, "mod": {"b1/b101.hop": "m"}}
    assert refs_for(e, trees, {"b1/b101.hop": ["emit:rwtx/p"]}) == \
        ["mod:b1/b101.HOP", "swap32:mod:b1/b101.HOP", "swap16:mod:b1/b101.HOP",
         "xbox:b1/b101.HOP", "emit:rwtx/p"]
    print("selftest: ok")
    return 0


# ------------------------------------------------------------------ entry

DEFAULT_OUT = os.path.join(os.path.dirname(sys.executable) if FROZEN else hport.WORKDIR,
                           "BFBB DELUXE Xbox")


def unquote(path):
    path = path.strip()
    if len(path) >= 2 and path[0] in "\"'" and path[-1] == path[0]:
        return path[1:-1]
    return path


def prompt_paths(args):
    print(f"{TITLE}\n\nType or paste each path and press Enter.\n")
    if not args.xiso_only:
        args.xbox = args.xbox or unquote(input("1) Xbox game (USA folder, ISO or XISO): "))
        args.deluxe = args.deluxe or unquote(input(f"2) {MOD_NAME} folder (files/ and mod.json): "))
    args.out = args.out or unquote(input(f"Output folder [{DEFAULT_OUT}]: ")) or DEFAULT_OUT
    if not (args.xiso or args.xiso_only):
        args.xiso = input("Also create an XISO image? [y/N]: ").strip().lower().startswith("y")
    print()


def run_gui(args):
    """Return None to use terminal prompts if no desktop or Tk is available."""
    if any(os.getenv(key) for key in ("CI", "SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT")):
        return None
    if sys.platform == "darwin":
        # Aqua Tk can abort before raising TclError outside a logged-in desktop.
        try:
            if not os.getuid() or os.stat("/dev/console").st_uid != os.getuid():
                return None
        except OSError:
            return None
    elif os.name != "nt" and not os.getenv("DISPLAY"):
        return None
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except ImportError:
        return None
    try:
        root = tk.Tk()
    except tk.TclError:
        return None

    import queue
    root.title(TITLE)
    frame = ttk.Frame(root, padding=20)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(0, weight=1)
    ttk.Label(frame, text=f"Battle for Bikini Bottom {MOD_NAME}", font="TkHeadingFont").grid(
        row=0, column=0, columnspan=3, sticky="w")
    ttk.Label(frame, text="Build a new Xbox game folder. Your originals stay untouched.").grid(
        row=1, column=0, columnspan=3, sticky="w", pady=(2, 8))
    xiso = tk.BooleanVar()
    entries = {}

    def browse(field, title, image=False):
        if image:
            path = filedialog.askopenfilename(parent=root, title=title,
                                              filetypes=[("Xbox images", "*.iso *.xiso *.ISO *.XISO"),
                                                         ("All files", "*")])
        else:
            path = filedialog.askdirectory(parent=root, title=title, mustexist=True)
        if path:
            if field == "out":
                path = os.path.join(path, os.path.basename(DEFAULT_OUT))
            entry = entries[field]
            entry.delete(0, "end")
            entry.insert(0, os.path.normpath(path))
            entry.xview_moveto(1)

    fields = (("xbox", "Xbox game (USA)"), ("deluxe", f"{MOD_NAME} folder with files/ and mod.json"),
              ("out", "New output folder"))
    for row, (field, title) in enumerate(fields, 1):
        ttk.Label(frame, text=title).grid(row=row * 2, column=0, columnspan=3, sticky="w", pady=(10, 3))
        entry = ttk.Entry(frame, width=46)
        entry.grid(row=row * 2 + 1, column=0, sticky="ew")
        entries[field] = entry
        button = "Choose parent…" if field == "out" else "Folder…"
        ttk.Button(frame, text=button, command=lambda f=field, t=title: browse(f, t)).grid(
            row=row * 2 + 1, column=1, columnspan=1 if field == "xbox" else 2, sticky="ew", padx=(6, 0))
        if field == "xbox":
            ttk.Button(frame, text="ISO / XISO…", command=lambda: browse("xbox", "Xbox disc image", True)).grid(
                row=3, column=2, padx=(6, 0))
    entries["out"].insert(0, DEFAULT_OUT)
    ttk.Checkbutton(frame, text="Also create an XISO image for xbased/xemu", variable=xiso).grid(
        row=8, column=0, columnspan=3, sticky="w", pady=12)

    # Only the main thread touches Tk. Keep the app alive until apply has
    # reaped its children and finished promoting or cleaning the workspace.
    events = queue.SimpleQueue()
    busy = False
    rc = EXIT["ok"]

    def worker():
        try:
            events.put((apply(args, events.put), None))
        except InputError as ex:
            events.put((EXIT["input"], str(ex)))
        except Exception as ex:
            events.put((EXIT["failed"], str(ex)))

    def poll():
        nonlocal busy, rc
        while not events.empty():
            message = events.get()
            if isinstance(message, str):
                if message.startswith("["):
                    stage.configure(text=message)
                    detail.configure(text="")
                else:
                    detail.configure(text=message.strip())
                continue
            rc, error = message
            busy = False
            progress.stop()
            for control in controls:
                control.state(["!disabled"])
            if rc:
                packing = args.xiso and stage.cget("text").startswith("[5/5]")
                title = "Xbox folder verified. Could not finish the XISO." if packing else "Could not finish"
                retry = "Keep this folder. See the README to retry with --out and --xiso-only." if packing else ""
                stage.configure(text=title)
                detail.configure(text=retry)
                if "overlapping paths" in error:
                    error = "Keep the game, mod, patch and output in separate folders.\n\n" + error
                messagebox.showerror(title, error + ("\n\n" + retry if retry else ""), parent=root)
            else:
                progress.configure(mode="determinate", value=100)
                stage.configure(text="Done. Xbox files verified." if not args.xiso
                                else "Done. Xbox files and XISO verified.")
            return
        root.after(100, poll)

    def start():
        nonlocal busy
        for field, title in fields:
            path = unquote(entries[field].get())
            if not path:
                messagebox.showwarning("Missing path", f"Choose a path for {title}.", parent=root)
                entries[field].focus_set()
                return
            setattr(args, field, path)
        args.xiso = xiso.get()
        busy = True
        for control in controls:
            control.state(["disabled"])
        stage.configure(text="Checking the patch…")
        detail.configure(text="")
        progress.configure(mode="indeterminate")
        progress.start()
        threading.Thread(target=worker).start()
        root.after(100, poll)

    def close():
        if busy:
            detail.configure(text="Please keep this window open until the current build finishes.")
        else:
            root.destroy()

    ttk.Button(frame, text="Build Xbox game", command=start).grid(row=9, column=0, columnspan=3, sticky="ew")
    controls = frame.winfo_children()
    progress = ttk.Progressbar(frame)
    progress.grid(row=10, column=0, columnspan=3, sticky="ew", pady=(16, 8))
    stage = ttk.Label(frame, text="Select your game and mod to begin.", wraplength=480)
    stage.grid(row=11, column=0, columnspan=3, sticky="w")
    detail = ttk.Label(frame, wraplength=480)
    detail.grid(row=12, column=0, columnspan=3, sticky="w")
    root.protocol("WM_DELETE_WINDOW", close)
    root.update_idletasks()
    entries["out"].xview_moveto(1)
    root.minsize(root.winfo_reqwidth(), root.winfo_reqheight())
    root.mainloop()
    return rc


def attach_cli_console():
    """Reuse the command shell for a windowed one-file EXE. Never create a console."""
    if os.name != "nt" or not FROZEN or None not in (sys.stdin, sys.stdout, sys.stderr):
        return
    import ctypes as ct
    from ctypes.wintypes import DWORD, HANDLE, LONG, WCHAR

    # The immediate parent is PyInstaller's windowed unpacker. Its parent
    # is the caller. Keep redirected streams intact for pipes and automation.
    class ProcessEntry(ct.Structure):
        _fields_ = [("size", DWORD), ("usage", DWORD), ("pid", DWORD), ("heap", ct.c_size_t),
                    ("module", DWORD), ("threads", DWORD), ("parent", DWORD),
                    ("priority", LONG), ("flags", DWORD), ("name", WCHAR * 260)]

    kernel = ct.WinDLL("kernel32")
    kernel.CreateToolhelp32Snapshot.restype = HANDLE
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == HANDLE(-1).value:
        return
    try:
        entry = ProcessEntry(ct.sizeof(ProcessEntry))
        parent = os.getppid()
        found = kernel.Process32FirstW(HANDLE(snapshot), ct.byref(entry))
        while found:
            if entry.pid == parent:
                if entry.parent and kernel.AttachConsole(entry.parent):
                    if sys.stdin is None:
                        sys.stdin = open("CONIN$", "r", encoding="utf-8")
                    if sys.stdout is None:
                        sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
                    if sys.stderr is None:
                        sys.stderr = open("CONOUT$", "w", encoding="utf-8", buffering=1)
                break
            found = kernel.Process32NextW(HANDLE(snapshot), ct.byref(entry))
    finally:
        kernel.CloseHandle(HANDLE(snapshot))


def main():
    argv = sys.argv[1:]
    if argv[:1] == ["_hport"]:
        return hport_child(argv[1:])
    if argv:
        attach_cli_console()
    hport.safe_console()
    ap = argparse.ArgumentParser(description=TITLE,
                                 epilog="Run without arguments for the installer, or use --cli for prompts.")
    ap.add_argument("command", nargs="?", default="apply", choices=["apply", "build"])
    ap.add_argument("--xbox", help="Xbox game: folder, Redump ISO or XISO")
    ap.add_argument("--deluxe", help=f"{MOD_NAME} release folder (files/ + mod.json)")
    ap.add_argument("--cli", action="store_true", help="use terminal prompts instead of the graphical installer")
    ap.add_argument("--out", help="output folder (apply) / patch folder (build)")
    ap.add_argument("--xiso", action="store_true", help="also pack an XISO image")
    ap.add_argument("--xiso-only", action="store_true",
                    help="verify the existing --out folder and retry just the XISO")
    ap.add_argument("--patch", default=PATCH_DEFAULT,
                    help="patch folder (default: patch/ in the release, release/patch/ in the repository)")
    ap.add_argument("--keep-work", action="store_true", help="keep the intermediate files")
    ap.add_argument("--emits", default=os.path.join(hport.WORKDIR, "tmp"),
                    help="build: the emit dirs the package was converted with")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.xiso_only and (args.command != "apply" or args.xbox or args.deluxe):
        ap.error("--xiso-only takes an existing --out folder without game inputs")
    if args.command == "build":
        args.out = args.out or PATCH_DEFAULT
        try:
            return build(args)
        except (InputError, OSError, ValueError, KeyError, TypeError) as ex:
            print(f"build: {ex}", file=sys.stderr)
            return EXIT["input"]
        except RuntimeError as ex:
            print(f"build: {ex}", file=sys.stderr)
            return EXIT["failed"]

    if not argv:
        gui_rc = run_gui(args)
        if gui_rc is not None:
            return gui_rc
        attach_cli_console()
    interactive = not argv or args.cli
    if interactive:
        if sys.stdin is None or sys.stdout is None or sys.stderr is None:
            return EXIT["input"]
        try:
            prompt_paths(args)
        except EOFError:
            print("\nNo input. Run with --help for command-line options.", file=sys.stderr)
            return EXIT["input"]
        except KeyboardInterrupt:
            return 130
    required = ("out",) if args.xiso_only else ("xbox", "deluxe", "out")
    missing = [f for f in required if not getattr(args, f)]
    rc = EXIT["input"]
    if missing:
        print("missing: " + ", ".join("--" + m.replace("_", "-") for m in missing), file=sys.stderr)
    else:
        try:
            rc = apply(args, lambda s: print(s, flush=True))
        except InputError as ex:
            print(f"\nCan't continue: {ex}", file=sys.stderr)
            rc = EXIT["input"]
        except KeyboardInterrupt:
            print("\nInterrupted.", file=sys.stderr)
            rc = 130
        except Exception as ex:
            print(f"\nFailed: {ex}", file=sys.stderr)
            rc = EXIT["failed"]
    if interactive and FROZEN and os.name == "nt" and sys.stdin.isatty():
        with contextlib.suppress(EOFError, KeyboardInterrupt):
            input("\nPress Enter to close.")
    return rc


if __name__ == "__main__":
    if os.name == "posix":
        # CLI termination should unwind the same process groups and private
        # workspace as Ctrl+C, including an active FFmpeg grandchild.
        import signal
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.default_int_handler)
    sys.exit(main())
