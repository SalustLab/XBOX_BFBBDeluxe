#!/usr/bin/env python3
"""
Phase 1 gate - the go/no-go check for the GameCube -> Xbox conversion driver.

Encodes section 8 of the Phase 1 handoff, plus the parser/residue reconciliation
that PLAN.md and FORMAT.md both leave open. Reuses hport's parser rather than
re-implementing it: if this file and hport.py ever disagree about the format,
hport.py is right.

    python gate_phase1.py          # full gate (includes the full-tree residue sweep)
    python gate_phase1.py --fast   # sample only; skips the full sweep

Exit 0 = all checks pass. Exit 1 = at least one failed.
"""
import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hport  # noqa: E402

ROOT = os.path.dirname(os.path.abspath(__file__))
DRIVER = hport.DRIVER

# The sample is converted here, never into out/. A real conversion without --rwtx
# would otherwise overwrite the swept output of every sample archive with GameCube
# textures - the gate certifying an artifact by quietly reverting part of it.
GATE_OUT = os.path.join(hport.WORKDIR, "tmp", "gate")

# The sample, from the handoff doc section 8. Chosen to cover the real edge cases:
#   ex21      - one of the 17 archives without HIPB; small
#   b109.HOP  - heaviest residue: 203 of 347 assets
#   boot.HIP  - self-contained, no companion .HOP
#   spsc.HOP  - one of the 4 FORMAT.md section 6 wrongly called "split"
#   jf02, jf03, b101, rb02 - carry every type whose Xbox field order IP got wrong
#               (FORMAT.md F35-F36): SFX and TIMR, ATBL, ENV, SURF, each with a twin
#   db05, rb02.HOP, gyc1, hb01 - carry the shapes IP could not round-trip (F66): a TIMR
#               without RandomRange (twinned), SHRPs ending at a Sound location and 64
#               little-endian projectile Gravity floats (slick_oilspill twinned), ANIMs
#               with an extra offset row, a PLAT and a PARE with dead union bytes
#   plus one zero-residue archive, selected from the ledger below.
SAMPLE = [
    "ex/ex21.HIP",
    "ex/ex21.HOP",
    "b1/b109.HOP",
    "boot.HIP",
    "sp/spsc.HOP",
    "jf/jf02.HIP",
    "jf/jf03.HIP",
    "b1/b101.HIP",
    "rb/rb02.HIP",
    "db/db05.HIP",
    "rb/rb02.HOP",
    "gy/gyc1.HIP",
    "hb/hb01.HIP",
]

# Types whose conversion is checked against the retail twin field by field. Each was
# measured wrong before patches/industrialpark-xbox-fields.patch: a word of the output
# that is the byte-reversal of retail's is a field left in the wrong order.
TWIN_CHECKED = ("SFX ", "ATBL", "ENV ", "TIMR", "SURF", "SHRP")

XBOX_PFLG = 0x022A002E
XBOX_PLAT = ["XB", "Xbox"]

# Industrial Park's unconvertible *classes* reduce to these file codes. GENR is excluded
# because it has no counterpart in IP's AssetType at all and never occurs in the mod tree
# (0 of 160,748 assets) - see the "unlisted" category in check_residue.
IP_KNOWN_CODES = set(hport.UNCONVERTIBLE) - {"GENR"}

_results = []


def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))
    return bool(ok)


def residue_sets(recs):
    """(base assets, distinct pairs, per-archive {key: set}).

    Two different definitions are in play, and the gate must not confuse them:
      * Industrial Park's GetUnconvertableAssets is CLASS-based - every MODL/RWTX/JSP/
        SND/SNDS/SNDI/... asset, whatever else is true about it.
      * hport's residue is the same list INTERSECTED with "absent from the retail tree"
        - the part that cannot be substituted from base and must be rebuilt by hand.
    So the parser's number is a subset of the driver's, and everything in between has a
    base twin. That is the relation this function lets the checks assert.
    """
    base, mod = set(), set()
    per_archive = {}
    for r in recs.values():
        if not hport.is_valid(r):
            continue
        if r["tree"] == "base":
            base.update(r["assets"])
        else:
            mod.update(r["assets"])
            per_archive[r["key"]] = set(r["assets"])
    hard = {a for a in (mod - base) if a.split(":", 1)[0] in hport.UNCONVERTIBLE}
    per_archive = {k: (v & hard) for k, v in per_archive.items()}
    return base, hard, per_archive


def pick_zero_residue(recs, per_archive):
    """A mod archive the parser sees as pure passthrough - half the mod is."""
    for key in sorted(per_archive):
        if key.startswith("mod:") and not per_archive[key] and hport.is_valid(recs[key]):
            return recs[key]["rel"]
    return None


def run(cmd, timeout):
    """(returncode, stdout, stderr, timed_out) - never raises on timeout."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr, False
    except subprocess.TimeoutExpired:
        return None, "", "", True


def hport_convert(rels, extra=(), timeout=1800):
    cmd = [sys.executable, os.path.join(ROOT, "hport.py"), "convert"]
    for r in rels:
        cmd += ["--archive", r]
    cmd += list(extra)
    return run(cmd, timeout)


# --------------------------------------------------------------- sample checks


def convert_sample(rels):
    """{key: driver record} for the sample, converted into GATE_OUT.

    hport.convert_archive is the same call `hport convert` makes, so the records
    are the ones the log would hold - but they are not appended to it, and nothing
    under out/ is written.
    """
    log = {}
    for rel in rels:
        entry = hport.convert_archive(rel, 1800, False, outdir=GATE_OUT)
        log[entry["key"]] = entry
        print(f"  | {rel} {entry.get('status')} leftover={entry.get('leftover_occurrences')}"
              + (f" error={entry.get('error')}" if entry.get("status") == "failed" else ""))
    return log


def check_conversion(recs, rels, outdir):
    """Section 8 items 1-3: re-parse every output and compare against its input."""
    for rel in rels:
        rec = recs["mod:" + rel]
        out_path = os.path.join(outdir, rel)
        if not os.path.exists(out_path):
            check(f"{rel}: output exists", False, out_path)
            continue
        with open(out_path, "rb") as fh:
            data = fh.read()
        assets = hport.parse_assets(data)
        ch = hport.parse_chunks(data)
        tag = rel.replace("/", "_")

        check(f"{rel} [1] n_assets {rec['n_assets']} == {len(assets)}",
              rec["n_assets"] == len(assets))
        check(f"{rel} [2] PLAT {XBOX_PLAT}",
              ch["plat"][:2] == XBOX_PLAT, f"got {ch['plat']}")
        check(f"{rel} [2] PFLG {XBOX_PFLG:#010x}",
              ch["pflg"] == XBOX_PFLG,
              "" if ch["pflg"] == XBOX_PFLG else f"got {ch['pflg']!r}")
        check(f"{rel} [3] PCNT {ch['pcnt']} == parsed {len(assets)}",
              ch["pcnt"] == len(assets))


def check_residue(recs, rels, base, per_archive, log, label="sample"):
    """Section 8 items 4-5: confront the driver's runtime list with the parser's.

    The two readings come from opposite directions - hport works from the four-character
    codes in the file, Industrial Park from asset classes - so they need not agree, and
    where they differ the difference must be attributable. Per archive:

      expected    - every asset whose file code is one of IP's known-unconvertible codes.
                    The driver MUST report all of these: it is the one check with teeth
                    that compares IP's behaviour against the file contents.
      parser      - unconvertible AND absent from the retail tree (FORMAT.md F13).
      substitutable - unconvertible, present in the retail tree: Phase 3 takes the Xbox copy.
      unlisted    - unconvertible, absent from the retail tree, and not expressible in
                    hport's code model. Two kinds, both reported: parse-failure fallbacks
                    (driver 'generic') and class inheritance - a real class IP still
                    refuses, e.g. a BSP asset, which is constructed as AssetJSP
                    (ArchiveEditorFunctions.cs:814-816, the same case as AssetType.JSP).
    """
    runtime_distinct, parser_distinct = set(), set()
    substitutable, unlisted = set(), set()
    fallback_occ = 0
    subst_occ = runtime_occurrences = parser_occurrences = 0
    expected_missing = []
    missing_records = []

    for rel in rels:
        entry = log.get("mod:" + rel)
        rec = recs.get("mod:" + rel)
        if entry is None or rec is None:
            missing_records.append(rel)
            continue
        runtime = set(entry.get("leftover") or [])
        want = per_archive.get("mod:" + rel, set())
        fallbacks = set(entry.get("generic") or [])

        runtime_distinct |= runtime
        parser_distinct |= want
        runtime_occurrences += len(runtime)
        parser_occurrences += len(want)
        fallback_occ += len(fallbacks)

        expected = {a for a in rec["assets"] if a.split(":", 1)[0] in IP_KNOWN_CODES}
        if expected - runtime:
            expected_missing.append((rel, sorted(expected - runtime)[:3]))

        extra = runtime - want
        subst = extra & base
        un = extra - base
        substitutable |= subst
        unlisted |= un
        subst_occ += len(subst)

    for rel in missing_records:
        check(f"{rel} present in the ledger and the convert log", False, "no record")

    check(f"[{label}] driver reports every asset whose code IP cannot convert",
          not expected_missing, f"missing from driver: {expected_missing[:3]}")
    check(f"[{label}] parser residue is a subset of runtime residue",
          parser_distinct <= runtime_distinct)
    print(f"  [{label}] distinct pairs: driver {len(runtime_distinct)} = "
          f"parser {len(parser_distinct)} + substitutable {len(substitutable)} + "
          f"unlisted {len(unlisted)}")
    print(f"  [{label}] occurrences:    driver {runtime_occurrences} = "
          f"parser {parser_occurrences} + substitutable {subst_occ} + unlisted "
          f"{runtime_occurrences - parser_occurrences - subst_occ}")
    print(f"  [{label}] silent round-trip fallbacks: {fallback_occ} occurrences in "
          f"{sum(1 for r in rels if log.get('mod:' + r) and log['mod:' + r].get('generic'))} archives")
    return parser_distinct, parser_occurrences, runtime_distinct, unlisted


def check_twins(recs, rels, outdir):
    """Phase 1's semantic check on the sample: IP's output against the retail twin.

    For every converted asset of a TWIN_CHECKED type that retail also ships, no
    word may be a byte-swap of the twin's - that is a field IP wrote in the wrong
    order, and no asset may still be the GameCube bytes (hport.classify_converted, the
    rule `compare --converted` reports). Other
    differences are content: the mod moved objects and repriced toll booths.
    """
    base_of = hport.base_index(recs, lambda a: a.split(":", 1)[0] in TWIN_CHECKED)
    cache = {}

    def entries(root, rel):
        """(entry, payload) per asset, in file order - read once per archive."""
        if (root, rel) not in cache:
            with open(os.path.join(root, rel), "rb") as fh:
                d = fh.read()
            cache[(root, rel)] = [(e, d[e["off"]:e["off"] + e["size"]])
                                  for e in hport.parse_ahdr(d)]
        return cache[(root, rel)]

    def twin(rr, key):
        return next((b for e, b in entries(hport.GAME_ROOT, rr)
                     if f"{e['type']}:{e['name']}" == key), None)

    n, bad = {}, {}
    for rel in rels:
        # The source by assetID - a name repeats inside an archive with different
        # bytes (TIMR among them), and each output is judged against its own source.
        src = {e["id"]: b for e, b in entries(hport.MOD_ROOT, rel)}
        for e, ob in entries(outdir, rel):
            key = f"{e['type']}:{e['name']}"
            t = e["type"]
            rr = hport.twin_rel(rel, base_of.get(key))
            if rr is None:
                continue
            rb = twin(rr, key)
            if rb is None:
                continue
            n[t] = n.get(t, 0) + 1
            cls, swapped = hport.classify_converted(ob, src.get(e["id"]), rb)
            # A passthrough has no swapped word *relative to itself* - every multi-byte
            # field of these types is simply still GameCube-ordered. It counts: an early
            # version of the xbox-fields patch made IP's load-time build test demote 196
            # assets to exactly that, and a swap-only test passed them.
            if swapped or cls == "gc-passthrough":
                bad.setdefault(t, []).append(key)
    for t in TWIN_CHECKED:
        offenders = bad.get(t, [])
        check(f"[twin] {t.strip()}: no field left in the wrong byte order vs retail",
              n.get(t) and not offenders,
              f"{len(offenders)} of {n.get(t, 0)} twinned assets, e.g. {offenders[:2]}"
              if offenders or not n.get(t) else f"{n[t]} twinned assets")


def check_passthrough(recs, rels, outdir):
    """No asset of a convertible type may leave with its GameCube bytes unless those
    bytes are endian-neutral: all zeros, or equal to the retail twin (TEXT, FLY, RAW,
    PIPT, ALST - FORMAT.md F38). Anything else is one of IP's passthroughs - a class
    whose round trip its build test rejected or whose reader threw, demoted to raw
    GameCube bytes without a word (F66: the PLAT, PARE, ANIM, TIMR and SHRP were)."""
    base_of = hport.base_index(recs)
    left, n = [], 0
    for rel in rels:
        with open(os.path.join(hport.MOD_ROOT, rel), "rb") as fh:
            sd = fh.read()
        with open(os.path.join(outdir, rel), "rb") as fh:
            od = fh.read()
        src = {e["id"]: sd[e["off"]:e["off"] + e["size"]] for e in hport.parse_ahdr(sd)}
        for e in hport.parse_ahdr(od):
            ob = od[e["off"]:e["off"] + e["size"]]
            if e["type"] in hport.UNCONVERTIBLE or not ob or ob != src.get(e["id"]):
                continue
            n += 1
            key = f"{e['type']}:{e['name']}"
            if not ob.strip(b"\0"):
                continue
            rr = hport.twin_rel(rel, base_of.get(key))
            if rr:
                with open(os.path.join(hport.GAME_ROOT, rr), "rb") as fh:
                    rd = fh.read()
                if any(ob == rd[x["off"]:x["off"] + x["size"]] for x in hport.parse_ahdr(rd)
                       if f"{x['type']}:{x['name']}" == key):
                    continue
            left.append(f"{rel}::{key}")
    check("[passthrough] every asset left with GameCube bytes is endian-neutral (zeros or = retail)",
          not left, f"{len(left)} of {n}, e.g. {left[:3]}" if left else f"{n} unchanged, all neutral")


def check_corrupt():
    """Section 8 item 6: a deliberately corrupted archive fails with a reason, and
    does not hang. Runs the driver directly - a corrupt file has no place in the
    read-only input tree."""
    src = os.path.join(hport.MOD_ROOT, "ex", "ex21.HIP")
    if not os.path.exists(DRIVER):
        return check("corrupt archive fails with a reason", False, f"no driver at {DRIVER}")
    with open(src, "rb") as fh:
        good = fh.read()

    tmp = os.path.join(hport.WORKDIR, "tmp", "corrupt")
    os.makedirs(tmp, exist_ok=True)
    corrupt = os.path.join(tmp, "ex21.HIP")
    # Wreck the container: HIPA/PLAT/PFLG/PCNT all live in the header.
    with open(corrupt, "wb") as fh:
        fh.write(b"\xff" * 64 + good[64:])

    rc, out, err, timed_out = run(
        [DRIVER, "--in", corrupt, "--out", os.path.join(tmp, "ex21.out.HIP")], timeout=120)
    if timed_out:
        return check("corrupt archive fails with a reason", False,
                     "TIMED OUT - the process hung (this is the deadlock the patch exists to prevent)")
    payload = None
    if out.strip():
        try:
            payload = json.loads(out.strip().splitlines()[-1])
        except json.JSONDecodeError:
            payload = None
    ok = payload is not None and payload.get("status") != "ok" and bool(payload.get("error"))
    return check("corrupt archive fails with a reason",
                 ok, f"rc={rc} status={payload.get('status') if payload else None} "
                     f"error={payload.get('error') if payload else out.strip()[:120]!r}")


def check_undetected():
    """A header that parses but names no known game must fail, not hang.

    OpenFile loops on ChooseGame / ChoosePlatformDialog while detection comes back
    Unknown (ArchiveEditorFunctions.cs:180, :184) - real Form dialogs, which the
    MessageBox patch does not reach. The one parseable route to Game.Unknown
    (HipFile.cs:55-66): PFLG 0x2E keeps the game at Incredibles (Section_PFLG.cs:21),
    a PCRT date containing '/' skips the year rule, no HIPB (ex21 has none), and a
    PLAT in the Incredibles 4-string shape of the same byte length, so the parse
    stays aligned (Section_PLAT.cs:28-34). Anything cruder throws before the loop."""
    src = os.path.join(hport.MOD_ROOT, "ex", "ex21.HIP")
    if not os.path.exists(DRIVER):
        return check("undetectable game fails with a reason", False, f"no driver at {DRIVER}")
    with open(src, "rb") as fh:
        data = bytearray(fh.read())

    def vendor_string(s):   # HipHopFile Functions.ReadString: NUL, then pad to even
        return s.encode() + b"\0" + (b"\0" if len(s) % 2 == 0 else b"")

    i = data.find(b"PFLG")
    data[i + 8:i + 12] = (0x2E).to_bytes(4, "big")
    i = data.find(b" 2003", data.find(b"PCRT"))
    data[i] = ord("/")
    i = data.find(b"PLAT")
    n = int.from_bytes(data[i + 4:i + 8], "big")
    body = vendor_string("GC") + vendor_string("US Common") + vendor_string("NTSC")
    last = n - len(body) - 1
    last -= last % 2 == 0           # an odd length takes no pad byte
    body += vendor_string("S" * last)
    data[i + 8:i + 8 + n] = body + b"\0" * (n - len(body))

    tmp = os.path.join(hport.WORKDIR, "tmp", "corrupt")
    os.makedirs(tmp, exist_ok=True)
    bad = os.path.join(tmp, "ex21.nogame.HIP")
    with open(bad, "wb") as fh:
        fh.write(data)
    rc, out, err, timed_out = run(
        [DRIVER, "--in", bad, "--out", os.path.join(tmp, "ex21.nogame.out.HIP")], timeout=60)
    if timed_out:
        return check("undetectable game fails with a reason", False,
                     "TIMED OUT - OpenFile is looping on a hidden ChooseGame dialog")
    payload = None
    if out.strip():
        try:
            payload = json.loads(out.strip().splitlines()[-1])
        except json.JSONDecodeError:
            payload = None
    ok = payload is not None and payload.get("status") != "ok" and bool(payload.get("error"))
    return check("undetectable game fails with a reason", ok,
                 f"rc={rc} error={payload.get('error') if payload else out.strip()[:120]!r}")


def check_scan_idempotent():
    """Section 8 item 7: converting must not disturb the ledger."""
    rc, out, err, t = run([sys.executable, os.path.join(ROOT, "hport.py"), "scan"], timeout=3600)
    if t:
        return check("hport scan still idempotent", False, "scan timed out")
    ok = rc == 0 and "base: 0 parsed" in out and "mod : 0 parsed" in out
    return check("hport scan still idempotent", ok,
                 "" if ok else out.strip().replace("\n", " | ")[-200:])


def check_short_boulders():
    """DBO5's no-sound BOULs end after MinSoundVel (F89), not after OuterRadius."""
    rel = "db/dbo5.HIP"
    label = "DBO5: 23 short BOULs in Xbox byte order, no invented sound tail"
    entry = hport.convert_archive(rel, 1800, False, outdir=GATE_OUT)
    if entry.get("status") != "ok":
        return check(label, False, entry.get("error") or "conversion failed")
    src = hport._entries_of(hport.MOD_ROOT, rel, ("BOUL",))[1]
    out = hport._entries_of(GATE_OUT, rel, ("BOUL",))[1]
    by_id = {e["id"]: b for e, b in out}
    if len(src) != 23 or len(out) != 23 or len(by_id) != 23 or {e["id"] for e, _ in src} != by_id.keys():
        return check(label, False, f"expected 23 matching BOUL IDs, got {len(src)} source, {len(out)} output")
    # xBase id, two bytes, flags u16, entity flag bytes and padding, then 32-bit fields.
    wrong = [e["name"] for e, s in src if not s or len(s) != 144 or
             by_id[e["id"]] != s[:4][::-1] + s[4:6] + s[6:8][::-1] + s[8:16] + hport.swap32(s[16:])]
    b = by_id.get(0x1FB4F356)  # BLDR_PICKLE01
    return check(label, not wrong and b and len(b) == 144
                 and b[:4] == bytes.fromhex("56f3b41f")
                 and b[0x4C:0x50] == bytes.fromhex("66abcea3")
                 and b[0x54:0x58] == bytes.fromhex("0000003f")
                 and not any(x.startswith("BOUL:") for x in entry.get("generic", [])),
                 f"wrong size or byte order: {wrong}" if wrong else "")


def main():
    fast = "--fast" in sys.argv
    hport.safe_console()  # driver error text holds more than cp1252 can print

    print("=== sample ===")
    try:
        recs = hport.load_ledger()
    except ValueError as ex:
        print(f"gate: {ex}", file=sys.stderr)
        return 1
    if not recs:
        print("ledger empty - run: python hport.py scan", file=sys.stderr)
        return 1

    base, hard, per_archive = residue_sets(recs)
    zero = pick_zero_residue(recs, per_archive)
    sample = list(SAMPLE) + ([zero] if zero else [])
    print(f"  zero-residue archive: {zero}")

    print(f"=== convert (into {GATE_OUT}, not out/) ===")
    sample_log = convert_sample(sample)
    for rel in sample:
        entry = sample_log["mod:" + rel]
        check(f"{rel} converted", entry.get("status") == "ok", entry.get("error") or "")

    print("=== checks (section 8) ===")
    check_conversion(recs, sample, GATE_OUT)
    check_residue(recs, sample, base, per_archive, sample_log, label="sample")
    check_twins(recs, sample, GATE_OUT)
    check_passthrough(recs, sample, GATE_OUT)
    check_corrupt()
    check_undetected()
    check_scan_idempotent()
    check_short_boulders()

    if not fast:
        all_rels = sorted(r["rel"] for r in recs.values()
                          if r["tree"] == "mod" and hport.is_valid(r))
        print(f"=== full residue sweep ({len(all_rels)} archives, dry run) ===")
        rc, out, err, timed_out = hport_convert(all_rels, extra=["--residue-only"], timeout=None)
        for line in out.strip().splitlines()[-12:]:
            print(f"  | {line}")
        # 1 is "ran, and residue remains" - the expected answer of a dry sweep.
        # 3 is an archive that failed, 2 a precondition, None a hang.
        check("[all] dry sweep ran every archive", rc in (0, 1), f"rc={rc}")
        # The dry sweep's own records: residue_only, and so un-swept by construction.
        sweep_log = hport.load_convert_log(residue_only=True)
        distinct, occurrences, _runtime, unlisted = check_residue(
            recs, all_rels, base, per_archive, sweep_log, label="all")
        check(f"[all] parser distinct == {len(hard)} (FORMAT.md F13)", distinct == hard)
        # 1.2.3 adds a PORT and a DPAT. Both convert, so the 1.2.2 count holds (F88, F90).
        check("[all] parser occurrences == 3850 (FORMAT.md F90)", occurrences == 3850,
              f"got {occurrences}")
        # Derived, not observed: the one BSP, constructed as AssetJSP and so on IP's
        # unconvertible class list, with no retail twin (it needs no conversion: a generic
        # RW world, F66). It read 24 until the renderer stand-in stopped leaving every Dyna
        # constructor null - 18 DYNA were parse-failure fallbacks wearing the costume of
        # class refusals - and 6 until F66 made the ANIM 3 and PLAT 2 round-trip.
        check("[all] unlisted residue == {BSP :hb01_hub_all_ext0}",
              unlisted == {"BSP :hb01_hub_all_ext0"},
              f"got {len(unlisted)}: {sorted(unlisted)}")

    bad = [r for r in _results if not r[1]]
    print(f"\nGATE {'PASS' if not bad else 'FAILED'} - {len(_results) - len(bad)}/{len(_results)} checks")
    for name, _, detail in bad:
        print(f"   FAILED: {name} {detail}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
