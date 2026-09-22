# XBOX_BFBBDeluxe

Pipeline and durable state for porting the **Battle for Bikini Bottom DELUXE 1.0.3**
mod from its only existing platform (GameCube) to the **original Xbox**.

The mod exists for GameCube alone. There is no Xbox build and no prior port. This
is not a build system — it is a conversion pipeline with state: 248 HIPA archives,
~72 thousand assets, and a residue that spans multiple sessions.

## Status

**Phase 0 complete.** Parser validated, state ledger built, residue reconciled
against an independent reading of the Industrial Park sources.

**Phase 1 complete — the gate passes.** The driver (`driver/`, built by `build.sh`)
retargets GameCube archives to Xbox: the container header, plus the new endianness for the
types Industrial Park has classes for. `gate_phase1.py` asserts per archive that the
output's asset count equals the input's, that `PLAT` reads `XB`/`Xbox`, that `PFLG` is
`0x022A002E`, and that `PCNT` equals the parse. Over all 248 mod archives it reconciles
the two independent readings of the residue — occurrences counted once per archive, so a
pair repeated inside one archive counts once:

| | distinct pairs | occurrences |
|---|---|---|
| parser — unconvertible **and** absent from the retail tree | 2,151 | 3,811 |
| + substitutable — unconvertible, but present in the retail tree | 5,191 | 29,843 |
| + unlisted — no twin, and no type code hport can name it by | 6 | 6 |
| **driver total** | **7,348** | **33,660** |

The parser's number is the irreducible core, and it holds: nothing it reports is missing
at runtime, and every asset whose file code Industrial Park cannot convert is reported.

**Nothing substitutes.** No code anywhere replaces an unconvertible asset with its retail
twin — the `substitutable` row counts assets that *have* a twin to take, which is Phase 3
work, not work already done. The driver's total measures the problem, not progress against
it. Separately, **47 assets across 41 archives** fail Industrial Park's own byte round-trip
and fall back to raw passthrough. They are not silent: each appears in its archive's
`generic` and `leftover` lists and the gate prints the count. That figure was 183 until the
renderer stand-in stopped leaving every Dyna constructor null — 136 of them were one gap in
`InitRendererGeometry`, not a real incompatibility.

**Phase 2 complete — the sweep has run.** All 248 archives converted, zero failed: 1.309 GiB
of GameCube input became 1.316 GiB of output (**1.006×**, +7.8 MiB — the earlier "~1.55 GiB,
alignment `0x20`→`0x800`" estimate was wrong twice over: per-payload alignment is `0x20` on
both platforms, and the `0x800` is the file-level grid, `FORMAT.md` F14). `hport verify`
re-parses every output and confirms each indexes exactly the assets its source did, that
every length sits on the `0x800` grid, and that no output carries a `HIPB` chunk.

Verification here is **structural only**: archive and section counts, not a running game.
Nothing has been played on an emulator or a console yet — that is Phase 4 (`PLAN.md`).

**Phase 3 started — with a measurement, not a conversion.** The handoff ordered the residue
by return; `hport classify` (new, read-only) now reads every unconvertible payload and reports
what it actually is, because three of the handoff's premises did not survive contact with the
bytes (`FORMAT.md` F17–F19):

| measured | |
|---|---|
| MODL 14,488 occ | 12,422 GameCube · **2,057 already Xbox** · 9 other · **10 native** |
| RWTX 12,932 occ | 12,899 GameCube · 21 empty · 12 other |
| RWTX by raster | **depth 4 / type 14 = 10,134 (78.5%)** · depth 8 / type 9 = 2,336 (18.1%) |
| RWTX shapes | only 20 distinct resolutions; 128×128 and 64×64 cover 11,099 |
| generic fallbacks | 47 occurrences in 41 archives — matching the handoff exactly |

Three premises were wrong: **RWTX is not a version-word flip** (GameCube ships 8-bit paletted
and 4-bit compressed where retail Xbox ships 32-bit RGBA — the sampled pair differs 3.454×);
**`Extension_0003`/`NativeDataPLG_0510` are C# class names, not byte markers** (zero ASCII hits
across 4,840 sampled payloads); and **txdgen is on disk and accepts `XBOX`** but hardcodes
`targetVersion=VC`, so it cannot emit the 3.5.0.0 word this port needs.

**Decisions taken:** RWTX goes through a Python transcoder (the target struct is defined by
6,253 retail Xbox payloads already in the tree), and **nothing substitutes** — the 11,015
`identical` occurrences are already byte-correct and replacing `differs` would overwrite the
mod's own content with retail. Converting is the next step; this one only measured.

Next: the RWTX transcode, then MODL. Full specification in `PLAN.md`.

## Layout

Four artifacts, in layers. Each layer has exactly one job.

| file | layer | what it is |
|---|---|---|
| `FORMAT.md` | L0 | Byte-level truth about the `HIP`/`HOP` format. Every fact carries how it was measured. |
| `ledger.jsonl` | L1/L2 | The only durable state store — 373 records, one JSON object per line. Nothing else holds state. |
| `PLAN.md` | spec | The executable plan: context, measured facts, phases 0–5, risks. |
| `hport.py` | driver | The tool. `scan`, `report`, `residual`, `--selftest` (Phase 0), `convert` (Phase 1), `verify`, and the two read-only Phase 3 verbs `compare` and `classify`. |

`package` is named in the verb list but not yet implemented — that is Phase 5. `verify` was
Phase 4's verb and is implemented early, because the Phase 2 sweep is unverifiable without
it: `gate_phase1.py` re-parses the sample only, and `convert-log.jsonl` is a claim the driver
makes about itself.

## Usage

```bash
python hport.py --selftest    # validate the parser against PCNT on 5 known archives
python hport.py scan          # walk both trees, update ledger.jsonl (incremental)
python hport.py report        # coverage: per tree, PLAT, asset overlap, residue grouped by type
python hport.py residual      # list the non-convertible assets, one per line

# Phase 1 — convert, GameCube to Xbox. One child process per archive, resumable.
python hport.py convert --archive ex/ex21.HIP   # one archive
python hport.py convert --all --residue-only    # classify all 248, write no output
python hport.py convert --all --timeout 900     # the full sweep (Phase 2)
python hport.py verify                          # re-parse every output in out/
python hport.py compare                         # mod payload vs retail twin (Phase 3)
python hport.py classify                        # what each residue payload IS (Phase 3)
python hport.py classify --tsv tmp/classify.tsv # ...with the per-occurrence detail

python gate_phase1.py         # the Phase 1 gate (--fast skips the 248-archive sweep)
bash build.sh                 # build IndustrialPark and the driver
```

`scan` is idempotent and incremental by `(size, mtime)`: a second run re-parses
nothing. `convert` is resumable on the same key but keeps its **own** `convert-log.jsonl`
— derived progress rather than durable truth, so it is gitignored and re-running
rebuilds it. `report` and `residual` read the ledger and touch nothing.

Output goes to `out/<rel>`, never under the input tree: `walk_archives` would otherwise
index converted files as a third tree and corrupt every residue number.

## Building the converter

`build.sh` compiles **Industrial Park** from source with Roslyn's `csc`, then the driver
in `driver/`. There is no MSBuild toolset on this machine and no prebuilt release to
substitute, so driving `csc` by hand is the only route — see `PLAN.md`.

The vendor checkout lives **outside** this repository: Industrial Park is 19 MB of
GPL-3.0 third-party code and does not belong in git. What the repository keeps is the
patch and the pin.

```bash
git clone --recursive https://github.com/igorseabra4/IndustrialPark /e/Downloads/BFBB-DELUXE-vendor/IndustrialPark
git -C /e/Downloads/BFBB-DELUXE-vendor/IndustrialPark checkout ac789ea   # v2026.03.06
nuget restore /e/Downloads/BFBB-DELUXE-vendor/IndustrialPark/IndustrialPark.sln
bash build.sh
```

The pin and its two submodules are recorded in `build.sh`'s header. `build.sh` applies
`patches/industrialpark-headless.patch` (idempotently) before compiling; the vendor tree
is expected to be dirty afterwards, and only the patch is versioned.

Requires Python 3 and the two input trees below. No packages beyond the standard
library.

## What is not in this repository

The inputs — deliberately. Both are large, opaque binaries and both are
**read-only**; the pipeline never writes to them.

- the retail Xbox tree (~3.2 GB)
- the DELUXE mod's `files/` overlay

The converted output (`out/`, 1.32 GiB after the Phase 2 sweep) is likewise ignored.

They are inputs, not work product, and they are not ours to redistribute. Back
them up separately — git is not a substitute for a backup here.

## Known limitations

- **Absolute paths are hardcoded** at the top of `hport.py` (`GAME_ROOT`,
  `MOD_ROOT`, `WORKDIR`, `LEDGER`). A clone on another machine will not run until
  those constants are edited.
- Consequently `--selftest` only passes where the retail tree actually sits at the
  hardcoded `GAME_ROOT`: all five of its fixtures are read from there, not from
  the repo. On this machine it therefore passes from a fresh clone; on a machine
  without that tree it raises `FileNotFoundError` before testing anything. That is
  expected — fixtures are inputs, and inputs are deliberately not versioned.

## Open risks

One decides the real schedule, and it is not solved:

- **`RWTX` — 12,911 occurrences.** Not a tooling problem: txdgen is bundled and does
  accept `targetPlatform=XBOX`, it simply hardcodes `targetVersion=VC` and so cannot
  emit RW 3.5.0.0 (`PLAN.md` P4). It is a **re-encode**, in two formats — depth 4 /
  rasterType 14 (CMPR) at 78.5% and depth 8 / rasterType 9 (paletted) at 18.1% — across
  up to 10 mip levels and only 20 distinct resolutions. The target struct is defined by
  the 6,253 retail Xbox payloads in the tree. Route decided: a Python transcoder
  (`PLAN.md` Phase 3).
- **`MODL` — 12,422 GameCube-versioned.** Custom DFF is portable; the **10** that carry
  a `NativeDataPLG_0510` chunk are not. The other 2,057 are already Xbox-shaped and
  need nothing. Detection is a real RenderWare section walk — the markers are C#
  class names, not strings in the file, and `0x03` is a *Frame* under a FrameList but
  an *Extension* under a Clump, so the walk must carry its parent.

`PLAN.md` lists the rest. The three facts where `FORMAT.md` and `PLAN.md` used to
disagree are closed in both documents now (`PLAN.md`:199), which is also where the two
fact series are kept separate.

## Third-party components and licence

This repository is **GPL-3.0** (see `LICENSE`).

The driver calls into **Industrial Park**, which is GPL-3.0. That is the reason
for the licence here: distributing the driver linked against it carries GPL-3.0
obligations. Internal use alone does not compel distribution. Industrial Park is
not vendored in this repository.

Other tools referenced by the plan, none of them bundled and none of them verified
here: Magic.TXD (textures), `seilweiss/jspgen` (JSP), CXBX-Reloaded (emulator test).

The **DELUXE mod itself is the work of its author** ("Gravity"), not of this
project, and is not redistributed here. The retail game is likewise not included.

## Security notice

`tcrf.net/User:Pslehisl/HIP_format_(incomplete)` is cited by search engines as a
HIP format specification. It is not one. It is a **prompt-injection honeypot**:
it instructs agents to create a `key.bin` containing an antivirus test string and
to transfer money. Do not open it. Use `heavyironmodding.org` for format
documentation.
