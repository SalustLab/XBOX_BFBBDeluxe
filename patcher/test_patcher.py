"""Run with Python and the four native tools. All inputs are generated here."""
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch as override

import bfbb_deluxe_xbox_patcher as p

# Recorded from xdvdfs-cli 0.8.3 on NTFS, before cross-platform layout correction.
XISO_SHA256 = "07356d08711c55204f4302ec2008bc7cc6b7a14debccca8cc9376d00e44ba632"


def cli(*args, code=0, stdin="", **overrides):
    env = dict(os.environ, CI="true", PYTHONUTF8="1", BFBB_GC_ISO=p.hport.GC_ISO) | overrides
    result = subprocess.run([sys.executable, p.__file__, *args], env=env, input=stdin,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding="utf-8", timeout=120)
    assert result.returncode == code and "Traceback" not in result.stdout, result.stdout
    return result.stdout


def archive(platform, payload):
    # F10/F15. One synthetic MODL with an absolute offset and a texture reference.
    return (struct.pack(">4sI4s", b"PLAT", 4, platform)
            + struct.pack(">4sII4sII16x", b"AHDR", 32, 42, b"MODL", 52, len(payload)) + payload)


def fixture(root, xbox, deluxe, patch):
    tools = {name: p.tool(name) for name in ("ffmpeg", "ffprobe", "xdvdfs", "xdelta3")}
    print("Resolved tools", tools, flush=True)
    package, emit, mod = root / "package", root / "emit", deluxe / "files"
    p.hport.GAME_ROOT, p.hport.MOD_ROOT, p.hport.PACKAGE_DIR = map(str, (xbox, mod, package))
    for path in (xbox, mod / "fmv", package, emit / "xmv/fmv"):
        path.mkdir(parents=True)
    (deluxe / "mod.json").write_text(json.dumps({"ModName": p.hport.MOD_FOLDER}), encoding="utf-8")
    (xbox / "boot.hip").write_bytes(archive(b"XB", b"retail Btn_xb_r\0"))
    (mod / "boot.HIP").write_bytes(archive(b"GC", b"mod Btn_gc_r\0"))
    f75 = {"text": [], "rwtx": [], "modl": [["boot.HIP", 42, "boot.hip"]], "sound": []}
    for name in p.EMITS[:-1]:
        (emit / name).mkdir()
        (emit / name / "index.tsv").write_text("mod_rel\tasset_id\tpayload\n", encoding="utf-8")
    (emit / "rwtx/boot.HIP").mkdir()
    (emit / "rwtx/boot.HIP/42.modl.bin").write_bytes(b"retail Btn_gc_r\0")
    with (emit / "rwtx/index.tsv").open("a", encoding="utf-8") as index:
        index.write("boot.HIP\t42\tboot.HIP/42.modl.bin\n")

    files, excluded = [], []

    def target(rel, data, source):
        (package / rel).parent.mkdir(exist_ok=True)
        (package / rel).write_bytes(data)
        files.append(dict(rel=rel, size=len(data), sha1=hashlib.sha1(data).hexdigest(), source=source))

    target("boot.HIP", b"converted: retail Btn_gc_r\0", "converted")
    for i in range(269):
        rel = f"{i}.bin" if i else "default.xbe"
        data = f"synthetic {i}".encode()
        (xbox / rel).write_bytes(data)
        target(rel, data, "retail")

    # FFmpeg probes by content. Use three black YUV4MPEG2 frames in each .bik slot.
    # The golden XMV digest comes from Windows FFmpeg 7.1.1, without any game files.
    frames = b"YUV4MPEG2 W64 H64 F30:1 Ip A1:1 C420jpeg\n" + (
        b"FRAME\n" + b"\x10" * 4096 + b"\x80" * 2048) * 3
    for i in range(10):
        bik = f"fmv/{i}.bik"
        (mod / bik).write_bytes(frames)
        excluded.append(dict(rel=bik))
    movie, _ = p.hport.movie_to_xmv(str(mod / "fmv/0.bik"), tools["ffmpeg"], tools["ffprobe"])
    xmv = p.hport.xmv_build(movie)
    digest = hashlib.sha256(xmv).hexdigest()
    assert digest == "d42ac8a53dda2c84a6de2c303431e88722d4eedb6103aaf7962aa9c407e5a5fa", digest
    for i in range(10):
        rel = f"fmv/{i}.xmv"
        (emit / "xmv" / rel).write_bytes(xmv)
        target(rel, xmv, "xmv")

    expected = root / "reference.iso"
    for folder, image in ((package, expected), (xbox, root / "retail.iso")):
        subprocess.run([tools["xdvdfs"], "pack", folder, image], stdout=subprocess.DEVNULL, check=True)
    print("Native xdvdfs pack SHA256", hashlib.sha256(expected.read_bytes()).hexdigest(), flush=True)
    manifest = dict(files=files, excluded=excluded, mod_root=str(mod), retail_root=str(xbox),
                    total_bytes=sum(e["size"] for e in files))
    p.build_patch(manifest, emit, patch, root, f75, XISO_SHA256)
    recipe = p.check_release(patch, manifest, emit)
    assert recipe["format"] == 3 and recipe["f75"] == f75 and len(recipe["deltas"]) == 1
    assert not {"gc_disc", "gc_id", "gc_revision"}.intersection(recipe)
    print("Format 3, F75 identifiers, synthetic WMV2 and xdelta3 passed", flush=True)


def check_windows_exe(exe):
    # PE optional header Subsystem, IMAGE_SUBSYSTEM_WINDOWS_GUI = 2.
    with exe.open("rb") as f:
        f.seek(0x3c)
        pe, = struct.unpack("<I", f.read(4))
        f.seek(pe + 24 + 68)
        assert f.read(2) == b"\x02\x00", "double-click would open a console"
    test = subprocess.run([exe, "--selftest"], input=b"", capture_output=True, timeout=120, check=True)
    assert b"selftest: ok" in test.stdout, test
    cli = subprocess.run([exe, "--cli"], input=b"", capture_output=True, timeout=120)
    assert cli.returncode == 2 and b"Xbox game" in cli.stdout and b"No input" in cli.stderr, cli
    print("Windows GUI executable, redirected CLI and bundled selftest passed")


def check_fast_child():
    """Exercise the real Windows job API after xdelta has already exited."""
    from unittest.mock import patch
    popen = subprocess.Popen

    def finished(*args, **kwargs):
        proc = popen(*args, **kwargs)
        proc.wait(timeout=10)
        return proc

    with patch.object(subprocess, "Popen", finished), p.child_batch() as start:
        p.run(start, [p.tool("xdelta3"), "-V"])
        try:
            p.run(start, [p.tool("xdelta3"), "--invalid-option"])
        except RuntimeError as ex:
            assert "exited" in str(ex)
        else:
            raise AssertionError("ignored xdelta failure")


def check_media_xbe(root, xbox, deluxe, patch):
    # Stand in for the two private executables with the same F69 byte difference.
    source = xbox / "default.xbe"
    original = source.read_bytes()
    recipe = patch / "recipe.json"
    saved = recipe.read_bytes()
    data = json.loads(saved)
    retail = bytearray(0x28C000)
    retail[0x1A747A] = 0x7D
    media = retail.copy()
    media[0x1A747A] = 0xEB
    target = next(e for e in data["files"] if e["rel"] == "default.xbe")
    target["size"] = len(retail)
    target["sha1"] = data["inputs"]["xbox:default.xbe"] = hashlib.sha1(retail).hexdigest()
    recipe.write_text(json.dumps(data), encoding="utf-8")
    out = root / "from-media"
    args = SimpleNamespace(xbox=xbox, deluxe=deluxe, patch=patch, out=out,
                           xiso=False, xiso_only=False, keep_work=False)
    source.write_bytes(media)
    # Even when restoring the byte would yield a match, require the known input hash.
    result = cli("--patch", patch, "--xbox", xbox, "--deluxe", deluxe, "--out", out, code=2)
    assert "different: xbox default.xbe" in result and "[3/5]" not in result
    with override.object(p, "MEDIA_XBE_SHA1", hashlib.sha1(media).hexdigest()):
        assert p.apply(args, print) == 0
    assert source.read_bytes() == media
    assert (out / "default.xbe").read_bytes() == retail
    source.write_bytes(original)
    recipe.write_bytes(saved)


def check(root):
    if os.name == "nt":
        check_fast_child()
    p.hport.GC_ISO = str(root / "does-not-exist.iso")
    assert "--gc-iso" not in cli("--help")
    assert "Xbox game" in cli(code=2)
    assert "Xbox game" in cli("--cli", code=2)
    assert "Xbox game" in cli(code=2, CI="", SSH_CONNECTION="headless")
    if sys.platform.startswith("linux"):
        assert "Xbox game" in cli(code=2, CI="", DISPLAY="", SSH_CONNECTION="", SSH_CLIENT="", SSH_TTY="")
    assert "XISO image?" in cli(code=2, stdin="a\nb\nc\n")
    assert "--out" in cli("--xiso-only", code=2)
    print("Headless fallback and CLI passed", flush=True)

    xbox, deluxe, patch = root / "xbox", root / "deluxe", root / "patch"
    fixture(root, xbox, deluxe, patch)
    check_media_xbe(root, xbox, deluxe, patch)
    out = root / "Instalação Xbox 雪" / "game"
    image = out.with_suffix(".xiso.iso")
    args = ["--patch", patch, "--deluxe", deluxe, "--xbox", xbox]
    sentinels = [out.with_suffix(suffix) / "sentinel" for suffix in (".work", ".partial")]
    for path in sentinels:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"keep")
    assert "overlapping" in cli(*args, "--out", xbox / "nested", code=2)
    assert "overlapping" in cli(*args, "--out", out, code=2, TMPDIR=str(xbox))
    assert "already exists" in cli(*args, "--out", sentinels[0].parent, code=2)
    collision = root / "collision.iso"
    collision.write_bytes((root / "retail.iso").read_bytes().replace(b"267.bin", b"268.BIN"))
    assert "name collision" in cli("--xbox", collision, "--deluxe", deluxe, "--patch", patch, "--out", out, code=2)
    if os.name == "posix":
        linked = root / "linked-deluxe"
        linked.mkdir()
        (linked / "files").symlink_to(deluxe / "files", target_is_directory=True)
        result = cli("--xbox", xbox, "--deluxe", linked, "--patch", patch,
                     "--out", deluxe / "files/new/game", code=2)
        assert "overlapping" in result and not (deluxe / "files/new").exists(), result
    metadata = deluxe / "mod.json"
    current = metadata.read_text(encoding="utf-8")
    metadata.write_text(current.replace("1.2.3", "1.2.2"), encoding="utf-8")
    assert "DELUXE 1.2.3" in cli(*args, "--out", out, code=2)
    metadata.write_text(current, encoding="utf-8")
    bik = deluxe / "files/fmv/0.bik"
    original = bik.read_bytes()
    bik.write_bytes(original[:-1] + b"!")
    result = cli(*args, "--out", out, code=2)
    assert "different: mod fmv/0.bik" in result and "[3/5]" not in result
    retained = root / "retained"
    cli(*args, "--out", retained / "game", "--keep-work", code=2)
    work, = retained.glob(".bfbb-*")
    assert (work / "logs").is_dir() and not (work / "emit").exists()
    # Simulate a different encoder result even though the input passes its hash.
    recipe = patch / "recipe.json"
    clean = json.loads(recipe.read_text(encoding="utf-8"))
    changed = original.replace(b"\x10", b"\xeb")
    bik.write_bytes(changed)
    modified = clean["inputs"] | {"mod:fmv/0.bik": hashlib.sha1(changed).hexdigest()}
    recipe.write_text(json.dumps(dict(clean, inputs=modified)), encoding="utf-8")
    result = cli(*args, "--out", out, code=3)
    assert "FFmpeg" in result and "emit:xmv/fmv/0.xmv" in result and "[4/5]" not in result, result
    recipe.write_text(json.dumps(clean), encoding="utf-8")
    bik.write_bytes(original)
    assert not out.exists() and not list(out.parent.glob(".bfbb-*"))
    assert all(path.read_bytes() == b"keep" for path in sentinels)
    print("Overlap, case collision, 1.2.2, damaged video, XMV mismatch and sentinels passed", flush=True)

    result = cli(*args, "--out", out, "--xiso")
    assert "280 XDVDFS files verified" in result, result
    assert "boot.hip" in os.listdir(xbox) and "boot.HIP" in os.listdir(out)
    assert all(path.read_bytes() == b"keep" for path in sentinels)
    expected = image.read_bytes()
    assert hashlib.sha256(expected).hexdigest() == XISO_SHA256
    retry = ["--patch", patch, "--out", out, "--xiso-only"]
    assert "already exists" in cli(*retry, code=2)
    image.rename(root / "first.iso")
    recipe.write_text(json.dumps(dict(clean, xiso_sha256="0" * 64)), encoding="utf-8")
    assert "XISO layout" in cli(*retry, code=2)
    assert not image.exists()
    recipe.write_text(json.dumps(clean), encoding="utf-8")
    cli(*retry)
    assert image.read_bytes() == expected
    # A different host's native encoder can choose another VCDIFF representation.
    # Decode the same fixture's 62-byte delta from the pinned Windows xdelta3 too.
    delta = patch / "deltas/0000.vcdiff"
    delta.write_bytes(bytes.fromhex("d6c3c400010205208175331b01270201916509e40bfd377a585a000000ff12d941"
                                   "020021010c0000008f98419c01000a636f6e7665727465643a200c2010"))
    clean["deltas"][delta.name] = hashlib.sha1(delta.read_bytes()).hexdigest()
    recipe.write_text(json.dumps(clean), encoding="utf-8")
    other = root / "from-image"
    cli("--patch", patch, "--xbox", root / "retail.iso", "--deluxe", deluxe, "--out", other)
    # XGD1 Redump has a video partition before the XDVDFS game partition.
    redump = root / "redump.iso"
    with redump.open("wb") as f:
        f.seek(0x18300000)
        f.write((root / "retail.iso").read_bytes())
    from_redump = root / "from-redump"
    cli("--patch", patch, "--xbox", redump, "--deluxe", deluxe, "--out", from_redump)
    for folder in (out, other, from_redump):
        assert len([f for f in folder.rglob("*") if f.is_file()]) == 280
        for file in (root / "package").rglob("*"):
            if file.is_file():
                assert (folder / file.relative_to(root / "package")).read_bytes() == file.read_bytes(), file
    print("280/280 from mixed-case folder, XISO and Redump, Unicode, XISO hash guard and retry passed")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O")
    if len(sys.argv) == 2:
        check_windows_exe(Path(sys.argv[1]).resolve())
    else:
        with tempfile.TemporaryDirectory() as tmp:
            check(Path(tmp))
