# XBOX_BFBBDeluxe

Pipeline and durable state for porting the **Battle for Bikini Bottom DELUXE 1.0.3**
mod from its only existing platform (GameCube) to the **original Xbox**.

The mod exists for GameCube alone. There is no Xbox build and no prior port. This
is not a build system — it is a conversion pipeline with state: 248 HIPA archives,
~72 thousand assets, and a residue that spans multiple sessions.

## Status

**Phase 0 complete.** Parser validated, state ledger built, residue reconciled
against an independent reading of the Industrial Park sources.

Next: **Phase 1**, the driver — the go/no-go gate. Full specification in `PLAN.md`.

## Layout

Four artifacts, in layers. Each layer has exactly one job.

| file | layer | what it is |
|---|---|---|
| `FORMAT.md` | L0 | Byte-level truth about the `HIP`/`HOP` format. Every fact carries how it was measured. |
| `ledger.jsonl` | L1/L2 | The only durable state store — 373 records, one JSON object per line. Nothing else holds state. |
| `PLAN.md` | spec | The executable plan: context, measured facts, phases 0–5, risks. |
| `hport.py` | driver | The tool. Phase 0 wires up `scan`, `report`, `residual`, `--selftest`. |

`convert`, `verify` and `package` are named in the verb list but not yet
implemented — they are Phases 1, 4 and 5.

## Usage

```bash
python hport.py --selftest    # validate the parser against PCNT on 5 known archives
python hport.py scan          # walk both trees, update ledger.jsonl (incremental)
python hport.py report        # coverage: per tree, PLAT, asset overlap, residue grouped by type
python hport.py residual      # list the non-convertible assets, one per line
```

`scan` is idempotent and incremental by `(size, mtime)`: a second run re-parses
nothing. `report` and `residual` read the ledger and touch nothing.

Requires Python 3 and the two input trees below. No packages beyond the standard
library.

## What is not in this repository

The inputs — deliberately. Both are large, opaque binaries and both are
**read-only**; the pipeline never writes to them.

- the retail Xbox tree (~3.2 GB)
- the DELUXE mod's `files/` overlay

The converted output (~1.55 GiB, Phase 2) is likewise ignored.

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

Two of these decide the real schedule, and neither is solved:

- **706 `RWTX` textures.** Magic.TXD has no documented CLI, so the obvious tool is
  not scriptable. Substituting from the retail tree covers 67.6% of them; the rest
  is manual GUI work, or an unverified experiment (rewrite the RW version word
  `0x1003FFFF`→`0x1400FFFF` after running txdgen with `targetPlatform=XBOX`).
- **1178 `MODL` models.** Custom DFF is portable; native GameCube DFF is not.
  Detection must go through `Extension_0003`/`NativeDataPLG_0510`, not through
  Industrial Park's `isNativeData`, which is always false in headless mode.

`PLAN.md` lists the rest, plus three facts where `FORMAT.md` and `PLAN.md`
currently disagree. Those are recorded unresolved on purpose — Phase 1 decides.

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
