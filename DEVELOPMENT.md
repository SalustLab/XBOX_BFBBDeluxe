# Development notes — XBOX_BFBBDeluxe

Pipeline and durable state for porting the **Battle for Bikini Bottom DELUXE 1.2.3**
mod from its only existing platform (GameCube) to the **original Xbox**.

The conversion pipeline tracks 246 valid GameCube archives and 72,109 distinct type/name
pairs. See [the current handoff](NEXT_PHASE.md) for validation results and remaining gameplay checks.

## Status

The six changed HIPs retain the same GameCube IPS and GivePowerUp links as 1.2.2.
[The F90 checks](FORMAT.md#f90--deluxe-123-changes-on-xbox) read the version and
Gravity's six fixes back from the Xbox archives. The [Round 2C corrections](FORMAT.md#round-2c-runtime-corrections)
also update the Xbox executable, four RB03 sounds and the autosave warning.
Packaging applies [back-face culling to the GL03 cards](FORMAT.md#f92--gl03-gold-card-faces)
in `boot.HIP` and [adjusts particle fog in SM05](FORMAT.md#f93--sm05-particle-fog-colour)
in `default.xbe`. Both fixes were confirmed on an original Xbox.

[The XeFu changes](FORMAT.md#f94--xefu-startup-and-scene-changes) allow the same
original Xbox executable to run on a modded Xbox 360. [The save changes](FORMAT.md#f95--new-game-preferences-after-a-cold-boot)
preserve the two movement options across restarts and reset Checkpoint Challenge
on New Game. The maintainer verified both behaviours on Xbox 360 hardware.

| Check | 1.2.3 result |
|---|---|
| `report` and full gate | 2,175 residue pairs across 3,850 occurrences, 89/89 checks |
| Swept `convert` and `verify` | 246/246, 13,638 leftover occurrences, 41 declared passthroughs |
| Sound and text | 1,990/1,990 PCM exact, 59 sound refusals, zero text refusals |
| Package | 280 files, 2,824,381,469 bytes (2.82 GB or 2.63 GiB) |
| Patcher | 248 deltas, all 280 files verified in XDVDFS |

The patcher checks the recipe and inputs, isolates temporary work, handles case differences
in Xbox paths and verifies the disc before replacing output. Directed xemu tests passed.
See [the handoff](NEXT_PHASE.md) for evidence and physical Xbox checks.

## Historical measurements through 1.1.3

The following counts, risks and test results describe each phase when it ran.
For 1.2.2 see [the archived run](NEXT_PHASE.md#deluxe-122-update-2026-12-09).

**Phase 0 complete.** Parser validated, state ledger built, residue reconciled
against an independent reading of the Industrial Park sources.

**Phase 1 complete — the gate passes; reviewed against retail on 2026-09-23.** The driver
(`driver/`, built by `build.sh`) retargets GameCube archives to Xbox: the container header, plus
the new endianness for the types Industrial Park has classes for. Checked against the retail
twin (`hport compare --converted`), 67,827 of the 84,464 converted assets that have one (80.3%)
come out byte-identical, and the rest is overwhelmingly the mod's own content. The review found
and fixed five fields IP wrote in the wrong byte order (SFX 2,008, ATBL 153, ENV 120, TIMR 68,
SURF 3 assets; `FORMAT.md` F35–F36), and the gate now asserts each against its twin. `gate_phase1.py` asserts per archive that the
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

That is the **pre-3.1 inventory** — the size of the problem, before any of it was converted.
Phase 3.1 below removes the 12,911 texture pairs from the driver's count (33,660 → 20,749),
§3.2 below shows 11,012 of the rest need nothing at all, and §3.5 removes the sound
(20,792 → 14,910 raw).

The parser's number is the irreducible core, and it holds: nothing it reports is missing
at runtime, and every asset whose file code Industrial Park cannot convert is reported.

**No retail twin substitutes — a decision rather than a pending step.** No code replaces an
unconvertible asset with its retail twin (the only substitution is Phase 3.1's transcodes of
the mod's own textures); the `substitutable` row counts assets that *have* a twin to take. Phase 3 measured what substitution would buy and declined it: 11,012 of those
pairs are **already byte-identical to what retail ships**, so substituting them is a no-op, and
substituting the rest would overwrite the mod's own content with retail. The driver's total
measures the problem, not progress against it.

**The 47 "generic fallbacks" are unconverted GameCube bytes, declared** (corrected twice). They
were once called round-trip failures, then — on 2026-09-22 — "passthrough successes, nothing to
fix", because they come out byte-identical to the source. Byte-identical *to the GameCube
source* is the definition of not converted: `CTOC:cutscene_toc` (33 archives) has no IP class,
and the rest are round trips IP's build test rejected or `EndOfStreamException`s. `hport verify`
now declares every such asset (`FORMAT.md` F38). The figure was 183 until the renderer stand-in
stopped leaving every Dyna constructor null.

**Phase 2 complete — the sweep has run.** All 248 archives converted, zero failed: 1.309 GiB
of GameCube input became 1.316 GiB of output before the texture transcode and 1.311 GiB after
it (**1.006×**, +7.8 MiB at Phase 2 — the earlier "~1.55 GiB,
alignment `0x20`→`0x800`" estimate was wrong: `ADBG.alignment` is `0` for most types on both
platforms and `0x20`→`0x800` only for the sound family, `FORMAT.md` F16, while the `0x800` is
also the file-level grid, F14). `hport verify`
re-parses every output and confirms each indexes exactly the assets its source did (by
assetID, type and name), that every length sits on the `0x800` grid, that no output carries a
`HIPB` chunk, and that no texture is left GameCube-shaped or shares another's payload.

Verification here is **structural, plus a pixel oracle for textures**: `hport verify` checks
counts and grids, and `hport rwtx --oracle` decodes every transcoded texture against its
retail twin. Nothing has been played on an emulator or a console yet, deliberately: that is
Phase 4, and it comes **last**, once everything feasible — sound first — has been converted
(`PLAN.md`, Phase 3 "Remaining work").

**Phase 3 runs as measurement, and the handoff's premises did not survive the bytes** — which
is the finding, not a setback. Each correction below is recorded rather than implemented
around (`FORMAT.md` F17–F19, F24).

**3.0 — measure.** `hport classify` (read-only) reads every unconvertible payload and reports
what it actually is. Three premises fell:

- **RWTX is not a version-word flip.** GameCube ships 8-bit paletted and 4-bit compressed where
  retail Xbox ships 32-bit RGBA — the sampled pair differs 3.454×. It is a re-encode.
- **`Extension_0003`/`NativeDataPLG_0510` are C# class names, not byte markers.** Zero ASCII hits
  across 4,840 sampled payloads; detection is a real section walk.
- **txdgen is on disk and accepts `XBOX`**, but its XBOX target is the GTA: San Andreas dialect
  (platform word 9, `0x1803ffff`), not BFBB's — `targetVersion` is ignored under it.

| measured | |
|---|---|
| RWTX 12,932 occ | 12,899 GameCube · 21 empty · 12 other |
| RWTX by raster | **depth 4 / type 14 = 10,134 (78.4%)** · depth 8 / type 9 = 2,336 (18.1%) |
| RWTX shapes | only 20 distinct resolutions; 128×128 and 64×64 cover 11,099 |

**3.1 — the RWTX transcode. Done, reopened, redone (2026-09-23).** `hport rwtx --emit` writes
a replacement payload per texture; `hport convert --all --rwtx` substitutes them through the
driver's `TryCreateAsset` seam, keyed by assetID. **12,912 of 12,912 textures, 0 refused**, in
retail's own vocabulary: CMPR → DXT1 losslessly at 4bpp, PAL8 → swizzled PAL8 with a B,G,R,A
palette, 16/32bpp → swizzled 32bpp — 148.5 → 142.9 MiB. Output decoded equals source decoded on
all 12,912, on every level, and against the retail twin the median error is 2–4 for DXT1, PAL8
and 16bpp; 32bpp's 20.7 (39 twins) is the mod's own recolouring, not the decoder (`FORMAT.md`
F22–F23, F33–F34). Driver residue 33,660 → 20,749.

The substitution was keyed by name until 2026-09-23, when an audit found `hb/hb10.HOP` shipping
two different textures under one name, both of which had left as the first one's transcode
(12,911 then; 12,912 now). `hport verify` now fails any archive where that happens.

The first version of 3.1 was wrong in every texture family — CMPR tiling and bit order, no
swizzle, R/B-swapped palettes, two GameCube colour models misread — and passed every check the
repo had, because none decoded a texel. An audit caught it against the retail twins, which were
in the tree all along; `--selftest` now checks seven fixtures against them.

**3.2 — MODL: the re-stamp measured and refuted (2026-09-22; the geometry is re-encoded since,
§3.7).** The re-stamp experiment `PLAN.md`
prescribed does not reproduce the twin, so that item's own rule fires: stop and report. The
version word turns out not to be a platform marker at all — retail ships **both** words across
all 6,727 of its MODL payloads — and the real discriminator is `NativeDataPLG` (0x0510):
**974** mod occurrences carry it, **zero** retail payloads do, and every one of them differs
from its twin (median size ratio 1.54×). The mod stores geometry in a native chunk beside a
40-byte stub Geometry Struct; retail stores it in the Struct. That is a re-encode out of an
undocumented format, not a residue item. **11,012 pairs are byte-identical to retail and need
nothing** (`FORMAT.md` F24).

**3.3 — `jspgen` prepared; the blocker moved from the tool to the input.** v1.01 is fetched to
`..\BFBB-DELUXE-vendor\jspgen\jspgen.exe` and runs: `-p <gc|ps2|xbox> <in.dff> <out.jsp>`. It
accepts DFFs of **both** version words when they carry no native chunk — the word is irrelevant
to it too — and refuses one that does, with `Error: Geometry has native data, this is currently
unsupported` and exit 1. `-p ps2` and `-p xbox` are byte-identical output, though that output is
Xbox-shaped (the signature retail carries), so the alias is harmless. **What is missing is which
DFF built which JSP**: zero of 184 distinct JSP names match a MODL name in either tree, and a JSP
carries surface *material* names rather than a model reference, so matching those gives 1–4%
overlap — common names colliding, not a link (`FORMAT.md` F25–F27).

**3.4 — the last two families, measured. The JSP premise was refuted; the sound family split in
two.** Two new read-only verbs, `hport sound` and `hport jsp`, plus the classifier branches that
end the `n/a` bucket — 6,194 occurrences previously counted and nothing else now carry classes,
with `classify`'s `TOTAL` unchanged at 33,614.

- **The JSP identification step does not exist.** The largest MODL in the whole mod tree has 7
  geometries and every JSP clump has 14–692, so no level-scale DFF exists and `jspgen` was never
  reachable for these assets — the tool was a dead end independently of the naming problem. What
  is true instead: **the mod's level JSPs are retail's own level geometry, split.** Concatenating
  the mod's clump JSPs by name-stem reproduces retail's per-geometry vertex-count list **element
  for element** — 52 of 52 comparable stems, 13,418 geometries, no mismatches. The one deviation
  is `hb/hb00.HOP::prolog_BSP`, which retail ships and the mod does not.
- **`SND `/`SNDS` is a codec project, not a residue item.** `AssetSound` never parses its payload
  (`Serialize` is `writer.Write(Data)`), so the bytes pass through verbatim — and no GC→Xbox audio
  transcoder exists in Industrial Park; the only path converts from an *external* file via ffmpeg
  / VGAudio / `XboxADPCM.exe` / FBank, none of them vendored. **No substitution is available
  either**: zero of 5,597 sound occurrences are byte-identical to retail.
- **`SNDI` is small and already wrong in `out/`.** 139 occurrences, **one** distinct pair. The
  driver reads the GameCube table with a hardcoded big-endian reader and rewrites it with the
  little-endian writer, producing a shape no platform reads; every one of the **23,106** differing
  bytes is attributed to a field (14,740 + 7,844 in the `Sound` ids, 522 in the three header
  counts). Recorded, not repaired — the fix is decided after the field mapping.

`FORMAT.md` F28–F32 carry the measurements, the commands that produce them, and the
refutations. Full spec in `PLAN.md`.

**3.5 — sound, transcoded (2026-09-23; `PLAN.md` Phase 3.2).** `hport sound --emit tmp/sound`
decodes every GameCube DSP-ADPCM payload through its SNDI row and writes retail's own format —
**PCM16**, the exact decode, which is what retail ships for 3,518 of its 3,539 sounds — plus each
archive's SNDI rewritten as retail's 44-byte dialect; `convert --all --rwtx tmp/rwtx --sound
tmp/sound` substitutes both through the same seam as the textures. The four archives whose
in-RAM sound would outweigh retail's heaviest as PCM (`b1/b103`, `db/dbc3`, `db/dbc5`,
`kf/kf06`) get Xbox ADPCM for their `SND ` instead — the other format retail ships, and the
user's choice: lossy only where the budget forces it (`FORMAT.md` F44).

Checked by decoding, against the source and the retail twin (`hport sound --oracle`): the output
read back through its own Xbox row equals the DSP decode on 1,984 of 1,984 distinct PCM outputs;
against the retail twin the median is **31.1 dB** over 4,334 comparable sounds, 4,118 of them
above 20 dB and 210 below 10 — the mod's own sounds. **4,338 output SNDI rows are byte-identical
to retail's.** 5,658 payloads and 139 tables are transcoded; 66 payloads that no row describes
keep their GameCube bytes (`FORMAT.md` F40). Sound grows 433 → 1,486 MiB, and `out/` to
**2.338 GiB**.

**3.6 — native geometry, measured at vertex level (2026-09-24).** `hport geom` decodes the mod's
GameCube native geometry (the layout of Industrial Park's own `NativeDataGC` reader) and sets
every vertex against the retail twin's, bit-exact. **928 of the 934 native MODLs with a twin, and
17,696 of 17,766 paired level-JSP geometries, are retail's geometry bit for bit**; what differs is
the mod's retexturing and relighting, 40 models with no twin at all, and 46 `jsp_empty`
placeholders. The decoder is checked against each payload's own stub triangle count (19,160
equal, 131 short by zero-area triangles only). The materials, frames and extensions were
measured next (`FORMAT.md` F49–F52): the skin is a GameCube encoding too, with
weights quantized to 1/128, and one atomic flag follows MatEffects. The rest passes through.
The level JSPs' other sections followed (F53–F54): only their geometry needs rebuilding.

**3.7 — native geometry, re-encoded (2026-09-24; `FORMAT.md` §5j).** `hport geom --emit tmp/geom`
rebuilds every native MODL and level-JSP clump as generic Geometry from the mod's own bytes —
**1,227 of 1,227, 0 refused**, no retail payload substituted — and `convert --geom` sweeps them
in. `geom --oracle` checks each against its source (19,291 geometries' values and header, 1,466
skins) and its retail twin: every twinned geometry reads as its source did, with retail's
header and **retail's winding on all 19,122 exact ones**; section by section, only F52's two
changes. Byte equality with retail is not the criterion: retail's strips and vertex order are its
own stripification, not the GameCube display lists (F55). The driver's residue falls to
**13,768**, of which 13,514 are the mod's already-generic MODLs.

**3.8 — JSP collision, re-pointed (2026-09-24; `FORMAT.md` §5k).** A collision triangle is a
window of its atomic's BinMesh index list expanded to positions (the BFBB decomp's
`xJSP_MultiStreamRead`); the GameCube table carries that expansion as `0xBEEF03`, which is
retail's, and every one of the mod's 1,600,692 triangles reads as retail's does (F58). The
re-encode's own strips left only 184,646 reading right. `geom --emit` now re-points all **118**
tables by positions and winding and writes them as retail's (little-endian, `CCOL`, no
`0xBEEF03`); read back through the output clump, every triangle is its source's, but 544
zero-area ones that take another zero-area window (F59). The residue falls to **13,650**;
`out/` is **2.355 GiB**.

**3.9 — cutscenes, converted (2026-09-24; `FORMAT.md` §5l).** Measured first (`hport csn`,
read-only). Industrial Park converts a cutscene's header, anims and cameras, but passes its
sound, its JDelta morph data and its visibility table through as GameCube bytes, and it has no
class for the table of contents at all. The sound turns out to be the cutscene's own `SNDS`,
cut into its time chunks — DSP on GameCube, PCM16 on Xbox — so `csn --emit` cuts the same
decode `sound --emit` writes (F63); JDelta converts by its field widths (F62); `CTOC` is the
listed cutscenes' header areas (F64). **48 cutscenes and 33 tables, 0 refused**; the emit equals
IP's own conversion on all 35,225 anim and camera items, the streams score a median 37.5 dB
against retail's, and the cutscene sound rows are now `SNDS` rows as retail has them (F65). The
mod's own 0.65 s chunk grid is kept. The residue falls to **13,617**; `out/` is **2.480 GiB**.

**3.10 — IP's last passthroughs, converted (2026-09-24; `FORMAT.md` §5m).** The 14 assets
`verify` still declared as GameCube bytes (besides the endian-neutral `TEXT` and `FLY`) were
rebuilt one by one with Industrial Park's own classes to see where each round trip broke. Four
need no conversion — an icon already identical to retail, two all-zero tables, and a generic
RenderWare world. The other ten were shapes IP could not round-trip: a timer and two shrapnel
tables that end one field early (as their retail twins do), three animations with one extra
offset row, and three platforms and an emitter holding leftovers in regions their type never
reads. All ten now convert; the leftovers leave as zeros and the extra row is kept (the user's
decisions). On the way, 64 shrapnel gravity floats stored little-endian in `db05` were found and
fixed. `verify` declares **53**, every one endian-neutral; the gate passes **98/98**.

**Phase 5 — packaged (2026-09-24; `PLAN.md` P7).** `hport package` refuses unless `verify`
passes, then writes `package/`: retail Xbox with the mod laid over it, as the mod lies over the
GameCube disc — **275 files, 2.504 GiB** (244 converted archives, 30 retail files such as
`default.xbe`, `plat.HIP` and the videos, and the mod's `sb.ini`, retail's plus one menu line).
`manifest.json` records every file's source and SHA-1, and the 20 left out with their reasons:
the mod's Bink video, the PAL-only menus the USA build never loads, four empty files and a stray
note. No tool wrote the Xbox's XMV, so the port writes its own: `hport xmv` reads and rebuilds
all 22 of retail's byte for byte, `xmv --emit` writes the mod's ten (FFmpeg encodes the WMV2
video, hport muxes it and encodes the audio), and `package --xmv` ships them — 278 files,
2.442 GiB (`FORMAT.md` F67–F68). Everything feasible is converted; the emulator run is next.

**The run has begun (xemu, 2026-09-24/25).** Retail and the port both boot to their menus, the
port's DELUXE menu drawn right; textures, models, the mod's new content and sound outside
cutscenes play. Seven things only a boot could show, all fixed in the pipeline: the xbe's XAPI
media check sent every xiso to the dashboard (F69, one byte); the Xbox's `zUIFont` reads a
`SetText` id as a float's value, blanking all 807 of the mod's (F70, 12 bytes of the xbe); the
Xbox resolves no text include only `font.HIP` defines (F71, `text --emit`, 312 TEXTs inlined);
and the cutscene sound paused on the mod's 0.65 s chunk grid (F72, every CSN with sound re-cut on
retail's 0.8359 s — `cin_fodder` now plays perfectly); and Start Game froze with the secret Game
Options set, because the mod pokes GameCube addresses through `GivePowerUp` and they fault on the
Xbox (F73: an xbe cave writes each poke's Xbox counterpart, and the options apply); and
Checkpoint Challenge never turned on, because the mod keeps it in the sound mode, which the Xbox
build never sets (F74: the dispatcher's set restored, 24 bytes); and the buttons, the talk glyph
over NPCs and the system wording were the GameCube's (F75: what the GameCube disc proves the mod
left as the original becomes the Xbox original — 1,619 TEXTs, 25 textures, the talk glyph's model).

**The bonus levels and the warp sweep (2026-09-25/26).** The mod's added scenes bloomed at the
Xbox's maximum (F76: each now takes its world's retail strength; DB07 0, and KF06, B306, B309 0.4
by eye); quitting Doodle Dimension, Spongeball and four more scenes froze on state the Xbox keeps
across a scene (F77, F78); the load into HBC1 faulted on a texture the mod names but never ships
(F79). A warp tool (`tmp/tools/warp.py`, sb.ini's own `BOOT=` key) then booted every scene: gl03
and db05 froze on a 0-vertex geometry our re-encode had written, which the Xbox's RenderWare
refuses whole (F80, fixed in the re-encode), and gl03, EXTS, B102 and B202 on a divide by 0 and a
missing pickup the GameCube tolerates (F81, two xbe hooks). All added and replaced scenes in that build then loaded. A boss's health bar drew over the pause menu, on the GameCube too: the mod's
NTSC pause backdrop sits behind the HUD (z 98.76, retail 90); it now ships as retail's (F82). The
Outer Space moon (b106, b109) brightened and darkened with the camera, on the GameCube too: the
scenes' black fog reached it because their PIPT lacks the IgnoreFog entry that b108/b110 give the
same model; it now carries that entry, and keeps the fogged look as a fixed colour (F83). Doodle
Dimension's paper cards and sheets flickered while the camera moved, on the Xbox only: each is a box
0.019 thick whose back faces drew and fought the front ones; their PIPT now culls back faces (F84).

**DELUXE 1.0.5 (2026-10-03).** The input moved from 1.0.3 to the author's 1.0.5: 37 archives changed
(among them the data behind F79 and F81's boss pickups, fixed by the author), `mn-pal/` shipped empty and
HILogo a stub — 244 archives. The whole chain re-ran on it: every emit and oracle as before (textures
texel-exact 12,658/12,658, PCM 1,975/1,975, geometry 1,224 re-encoded and cutscenes 81, 0 refused), `convert`
244 ok, `verify` 244 ok, `--selftest` OK, gate 88/88, package 278 files, 2.446 GiB, boot check PASS.
**DELUXE 1.1 (2026-10-09).** The input moved to the author's 1.1: 45 archives and `tak.bik` changed (the
intro merged into the opening FMV), and for the first time the mod is not data only: `mod.json` patches
`main.dol` (IPS), so Free Bubble Bowl Aim and Floaty Bubble Spin read two flag bytes the data sets, where
1.0.5 poked PowerPC code. The xbe mirrors that patch exactly (F86). The chain re-ran: every emit and oracle,
`convert` 244 ok, `verify` 244 ok, `--selftest` 90 OK, gate 88/88 (3,819 occurrences), package 278 files,
2.492 GiB, boot check PASS. The console test is next, the user's: `tmp/bfbb-deluxe-1.1.xiso` (sha1
`fee7a944f289c85004174155f8a893de4e172379`, the boot-checked image).
**DELUXE 1.1.3 (2026-11-02).** The input moved to the author's 1.1.3: data only (its `main.dol` IPS is 1.1's,
byte for byte), 24 archives and four FMVs changed, no new GivePowerUp poke. The chain re-ran: every emit and
oracle, `convert` 244 ok, `verify` 244 ok, `--selftest` OK, gate 88/88 (3,819 occurrences), package 278 files,
2.624 GiB, release 1.1, boot check PASS. The console image: `tmp/bfbb-deluxe-1.1.3.xiso` (sha1
`552cb1fcee3568d3feb485d50edddf648339b50e`).

## Layout

The dashboard artwork in `cover_art/` includes the mod's `BFBB_DELUXE_BOX_ART_V18.webp`,
the transparent `xbox_banner.png` and the Xbox editions `cover_xbox.png` and `poster.jpg`.

| file | layer | what it is |
|---|---|---|
| `FORMAT.md` | L0 | Byte-level truth about the `HIP`/`HOP` format. Every fact carries how it was measured. |
| `ledger.jsonl` | L1/L2 | The only durable state store — 375 records, one JSON object per line. Nothing else holds state. |
| `PLAN.md` | spec | The executable plan: context, measured facts, phases 0–5, risks. |
| `hport.py` | converter | Indexes the inputs, emits Xbox payloads, runs the archive driver, verifies the output and builds the package. |
| `patcher/salustlab_patcher.py` | distribution | Builds and applies the recipe, checks file hashes and verifies XDVDFS contents. |

## Paths

Keep the three inputs read-only. The defaults suit the maintainer's machine. To override them,
set the following environment variables before running the tools. Use absolute Windows paths
such as `D:/BFBB/vendor` so Python and Git Bash resolve the same locations.
Keep input paths separate from `out/`, `package/`, `package.new/` and scratch directories.
The hport CLI rejects overlapping inputs and output paths before conversion or packaging.

| Variable | Target |
|---|---|
| `BFBB_GAME_ROOT` | Extracted US retail Xbox directory containing `default.xbe`. |
| `BFBB_MOD_ROOT` | Overlay directory itself. Defaults to `release/Battle for Bikini Bottom DELUXE [1.2.3]/files/` with `mod.json` one level up. |
| `BFBB_GC_ISO` | Original US GameCube disc image (GQPE78 rev 0). |
| `BFBB_VENDOR` | Parent containing `IndustrialPark/`, `xdvdfs/` and `xdelta3/`. Defaults to sibling `BFBB-DELUXE-vendor/`. Both shell scripts also accept the Industrial Park checkout. Use its parent for the Python patcher. |
| `BFBB_CSC` | Roslyn `csc.exe` for `build.sh`. |
| `BFBB_REFASM` | .NET Framework 4.8 reference assembly directory for `build.sh`. |
| `BFBB_FFMPEG` | Pinned FFmpeg 7.1.1 essentials directory containing `bin/` and `LICENSE`. |
| `BFBB_EMITS` | For `release.sh`, the same root used by patcher `build --emits` (default `tmp/`). |

## Usage

Run from the repository root in Git Bash on Windows. For a fresh converter build, prepare
[Industrial Park](#building-the-converter) first. Python 3 uses the standard library.
The distribution step also needs PyInstaller, xdelta3, xdvdfs and the pinned FFmpeg tools.

```bash
bash build.sh
python hport.py scan --force
python hport.py report

python hport.py rwtx --emit tmp/rwtx --oracle
python hport.py sound --emit tmp/sound --oracle
python hport.py geom --emit tmp/geom --oracle
python hport.py csn --emit tmp/csn --oracle
python hport.py text --emit tmp/text
python hport.py xmv --emit tmp/xmv --oracle

python hport.py convert --all --force --rwtx tmp/rwtx --sound tmp/sound --geom tmp/geom --csn tmp/csn --text tmp/text
python hport.py verify
python hport.py --selftest
python hport.py compare --converted
python gate_phase1.py

python hport.py package --xmv tmp/xmv
python patcher/salustlab_patcher.py build
python patcher/salustlab_patcher.py --selftest
bash release.sh
```

The full sweep exits 1 for the expected leftover occurrences. Check for zero failed archives
before continuing. Selftest uses real inputs, the built driver and converted archives.
It writes temporary fixtures and sample conversions. The full gate writes samples under
`tmp/gate/`. For read-only diagnostics use `report`, `residual`, `classify` or `compare`.
For an individual conversion use `convert --archive ex/ex21.HIP` with the same five
substitution directories as above.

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
patches and the pin.

```bash
git clone --recursive https://github.com/igorseabra4/IndustrialPark /f/Projects/BFBB-DELUXE-vendor/IndustrialPark
git -C /f/Projects/BFBB-DELUXE-vendor/IndustrialPark checkout ac789ea   # v2026.03.06
git -C /f/Projects/BFBB-DELUXE-vendor/IndustrialPark submodule update --init --recursive   # the submodules at the pin's commits
nuget restore /f/Projects/BFBB-DELUXE-vendor/IndustrialPark/IndustrialPark.sln
bash build.sh
```

The script verifies the pin and both submodules before applying three patches in name order.
It recognises patches already applied. Local differences in the vendor tree are expected.

- `industrialpark-headless.patch` suppresses modal dialogs and removes the dependency on
  a running MainForm. The driver can report save errors without waiting for user input.
- `industrialpark-short-boulders.patch` converts the 23 short DBO5 BOUL entities without
  appending an absent sound tail. The gate checks the 144-byte shape, IDs and gravity (F89).
- `industrialpark-xbox-fields.patch` fixes Xbox byte order in SFX, ATBL, ENV, TIMR and SURF
  and allows previously rejected payload shapes to round-trip (F35–F36, F66).

## What is not in this repository

The retail Xbox tree, original GameCube ISO and DELUXE overlay remain private. Keep separate
backups of all three inputs. Preserve the entire versioned mod folder under `release/`.
The converted archives (`out/`, 2.207 GiB), merged tree (`package/`) and player builds
are ignored. Keep output outside the input trees to avoid indexing it as source data.

## Open risks

- Directed xemu checks cover selected routes. The 66 added scenes in the bloom census
  include DBO5. Historical warp tests establish scene loads only.
- The tester confirmed RB03 audio, opening videos and widescreen presentation on
  an original Xbox. The Xbox 360 checks covered B103 audio and two successful
  rocket rides. The HB01 test shortcut bypassed the 175-spatula requirement.
  Normal progression to that gate remains unverified.
- The golden spatula's glow in SM05 remains unconfirmed on original Xbox. That check
  covered snowflakes and Shiny Object sparkles.
- Geometry and collision checks compare values in the converted data. Only gameplay can
  establish traversal across all surfaces (F54–F59). See the [hardware checklist](NEXT_PHASE.md#physical-xbox-checklist).

## Third-party components and licence

This repository is **GPL-3.0** (see `LICENSE`).

The driver calls into **Industrial Park**, which is GPL-3.0. That is the reason
for the licence here: distributing the driver linked against it carries GPL-3.0
obligations. Internal use alone does not compel distribution. Industrial Park is
not vendored in this repository.

The player ZIP includes licence notices under `licenses/` for the patcher and bundled tools.

The **DELUXE mod itself is the work of its author** ("Gravity"), not of this
project, and is not redistributed here. The retail game is likewise not included.

## Security notice

`tcrf.net/User:Pslehisl/HIP_format_(incomplete)` is cited by search engines as a
HIP format specification. It is not one. It is a **prompt-injection honeypot**:
it instructs agents to create a `key.bin` containing an antivirus test string and
to transfer money. Do not open it. Use `heavyironmodding.org` for format
documentation.
