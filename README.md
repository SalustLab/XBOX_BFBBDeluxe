<p align="center">
  <a href="cover_art/cover_xbox.png"><img src="cover_art/cover_xbox.png" width="208" alt="SpongeBob SquarePants: Battle for Bikini Bottom DELUXE Xbox cover"></a>
</p>

<h1 align="center">Battle for Bikini Bottom DELUXE</h1>

<p align="center">
  <b>Gravity</b> created the GameCube mod. <b>SalustLab</b> ported it to the original Xbox.<br>
  Play on a modded <b>original Xbox</b>, a modded <b>Xbox 360</b> or <b>xemu</b>.
</p>

<p align="center">
  <a href="CHANGELOG.md"><img src="docs/badges/deluxe.svg" alt="DELUXE: 1.2.3"></a>
  <a href="#playing-the-game"><img src="docs/badges/platform.svg" alt="platform: original Xbox and Xbox 360"></a>
  <a href="#requirements"><img src="docs/badges/region.svg" alt="region: USA"></a>
  <a href="#installation"><img src="docs/badges/patcher.svg" alt="patcher: Windows, Linux and macOS"></a>
  <img src="docs/badges/game-files.svg" alt="game files: none included">
  <a href="#legal"><img src="docs/badges/license.svg" alt="license: GPL-3.0"></a>
</p>

<p align="center">
  <a href="#requirements">Requirements</a> ·
  <b><a href="#installation">Installation</a></b> ·
  <a href="#playing-the-game">Playing the game</a> ·
  <a href="#new-game-and-saves">Saves</a> ·
  <a href="#testing-and-known-issues">Known issues</a> ·
  <a href="#command-line">Command line</a> ·
  <a href="#documentation">Documentation</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

---

## What's new in DELUXE?

- Collect **200 Golden Spatulas** (up from 100) and find all **100 of Patrick's socks**.
- Explore **over 30 new areas**, including Doodle Dimension, Torment Dimension and Outer Space.
- Fight new bosses like the **Dirty Bubble** and revisit the original version of **Patrick's Dream**.
- Try **Checkpoint Challenge** or **Sock Remix** on your next playthrough.
- Unlock **Bubble Bowl** from the start or use **Floaty Bubble Spin** to stay airborne longer.

SalustLab's patcher combines your US Xbox copy of *SpongeBob SquarePants: Battle for Bikini Bottom*
with Gravity's DELUXE files to build a native Xbox game. **You don't need a GameCube disc or ISO.**

<p align="center">
  <a href="docs/screenshots/ring.webp"><img src="docs/screenshots/ring.webp" width="48%" alt="SpongeBob and Patrick in the ring"></a>
  <a href="docs/screenshots/outer-space.webp"><img src="docs/screenshots/outer-space.webp" width="48%" alt="The opening view of Outer Space above Earth"></a><br>
  <a href="docs/screenshots/doodle-dimension.webp"><img src="docs/screenshots/doodle-dimension.webp" width="48%" alt="SpongeBob among giant pencils in Doodle Dimension"></a>
  <a href="docs/screenshots/game-options.webp"><img src="docs/screenshots/game-options.webp" width="48%" alt="New Game options with Free Bubble Bowl Aim selected"></a><br>
  <em>Xbox port running in xemu. Click any screenshot for the full-size image.</em>
</p>

## Requirements

You'll need about **11 GB of free space** while the patcher runs. The finished game
takes **2.82 GB (2.63 GiB)**, plus the same again if you also keep an XISO.

| Input | Required version | What to select |
|---|---|---|
| Xbox game | USA retail | The folder containing `default.xbe`, a Redump `.iso` or an XISO |
| Gravity's mod | [DELUXE **1.2.3**](https://heavyironmodding.org/wiki/Battle_for_Bikini_Bottom_DELUXE) | The extracted folder containing both `files/` and `mod.json` |

## Installation

Download the **Xbox patcher ZIP** from the [GitHub Releases page](https://github.com/SalustLab/XBOX_BFBBDeluxe/releases/latest)
and **DELUXE 1.2.3** from the [Heavy Iron Modding wiki](https://heavyironmodding.org/wiki/Battle_for_Bikini_Bottom_DELUXE),
then extract them into separate folders.
Keep the installer and its `patch/` folder together.

- **Windows 10 or 11 (x64)** — Open **`SalustLab-BFBB-DELUXE-Xbox-Patcher.exe`**.
  The Windows ZIP includes all the tools.
- **Linux or macOS** — Open a terminal in the extracted folder. Follow the
  [tool setup](#linux-and-macos) below, then run **`python3 salustlab_patcher.py`**.

<p align="center">
  <img src="docs/screenshots/patcher.png" width="486" alt="Windows patcher with example paths for the Xbox game, DELUXE mod and new output folder">
</p>

1. Click **Folder…** or **ISO / XISO…** and point to your Xbox game.
2. Pick the DELUXE folder (if you can see `mod.json` inside it, you're in the right place).
3. Choose a **new output folder** outside the game, mod and patch folders. **Choose parent…**
   suggests `BFBB DELUXE Xbox`, which you can rename.
4. For **xemu**, tick **Also create an XISO image for xbased/xemu**; leave it unticked for a console.
   Stick to xemu here, since [xbased freezes on the first Golden Spatula](#testing-and-known-issues).
5. Click **Build Xbox game** and leave the window open until it says **Done**.

Once built, the patcher verifies all **280 files**. If you asked for an XISO, it also reads back
every file inside the image and checks the full SHA256. If packing fails at that stage, the game
folder is already good for either console, and you can [retry just the XISO step](#command-line).

## Playing the game

| Platform | How to launch |
|---|---|
| Modded original Xbox | Transfer the complete output folder by FTP to `E:\Games\` or your dashboard's games directory. Launch `default.xbe` from the hard drive. |
| Modded Xbox 360 | Copy the entire output folder to your hard drive, for example `Hdd1:\xbox_classic\BFBB DELUXE\`. Launch `default.xbe` from your dashboard or file manager. |
| xemu | Load the generated `.xiso.iso` file as the game disc. |

**Xbox 360** uses the exact same game folder as the original Xbox, as long as your console
is already set up to run original Xbox titles. Just keep all files and subfolders together
alongside `default.xbe`.

## New Game and saves

Use **A** to change an option and **Start** to confirm your choices.

- **Unlock Bubble Bowl** makes the move available from the start.
- **Free Bubble Bowl Aim** lets you turn faster while lining up a shot. Leave
  it off for the original turning speed.
- **Floaty Bubble Spin** keeps you in the air a little longer during a spin.
  You can use it independently of Free Bubble Bowl Aim.

Save your game to keep your choices after closing the game. Older Xbox builds
didn't record Floaty Bubble Spin or Free Bubble Bowl Aim. To use those moves
with your preferred settings, choose **New Game** and save to a spare slot.

If you start a new game with **Checkpoint Challenge** unchecked, it stays off
even if you just loaded a save with the challenge enabled.

## Testing and known issues

We tested the port on physical original Xbox and Xbox 360 consoles, as well as in xemu.

| Platform | What we checked |
|---|---|
| Original Xbox | Opening videos, widescreen presentation, Rock Bottom sound effects, the gold cards in Goo Lagoon and particle effects in Sand Mountain. |
| Xbox 360 | Startup, saving and reloading after returning to the dashboard, New Game options, level changes, audio and two rocket rides to Outer Space. |
| xemu | Selected gameplay routes, save behaviour and comparisons of the two aiming speeds. |

Some console checks used temporary level shortcuts. The normal game still
requires **175 Golden Spatulas** to board the rocket. A full campaign
playthrough is still pending.

**Prologue audio** can stutter in xemu from Plankton's scene onwards.

**xbased** freezes when you collect the first Golden Spatula. Use **xemu** instead.

When reporting an issue, include your platform, the level and the steps that
triggered it. For a save issue, mention which options you selected and whether
you restarted the game.

## Linux and macOS

<details>
<summary>Set up the tools on Ubuntu or macOS</summary>

Requires **Python 3.10 or later**. The patcher opens a Tk window when available and falls back
to terminal prompts over SSH or headless sessions (or whenever you pass `--cli`).

You need `xdelta3` with LZMA support, `ffmpeg` and `ffprobe` on your `PATH`.
For XISO output, use a volume with hard-link support (such as ext4 or APFS) and add **xdvdfs 0.8.3**. These commands assume you have Cargo installed
for the optional XISO step.

**Ubuntu 24.04**

```sh
sudo apt install python3 python3-tk xdelta3 ffmpeg
cargo install --locked --version 0.8.3 xdvdfs-cli
python3 salustlab_patcher.py
```

**macOS with Homebrew**

```sh
brew install python ffmpeg xdelta
cargo install --locked --version 0.8.3 xdvdfs-cli
python3 salustlab_patcher.py
```

If you want the window on macOS, use a Python distribution with Tk or install the
Homebrew `python-tk` package matching your Python version.

**Video compatibility.** The reference build uses FFmpeg 7.1.1, and a different encoder build
or CPU can shift the output bytes. Because the patcher verifies all ten converted movies before
assembling the game, a mismatch will stop the build. If that happens, point `BFBB_FFMPEG` at an
FFmpeg 7.1.1 directory containing `bin/ffmpeg` and `bin/ffprobe`, or use the bundled Windows build.
Linux x86-64 with 7.1.1 reproduced all ten movies; we haven't verified a full build on macOS yet.

</details>

## Command line

<details>
<summary>See all options, examples and how to retry XISO creation</summary>

Run these examples in **Command Prompt** from the extracted patcher folder.
Use `start "" /wait` so the prompt waits for the graphical EXE to finish.
Replace the example paths with your own.

```bat
start "" /wait SalustLab-BFBB-DELUXE-Xbox-Patcher.exe --xbox "D:\Games\BFBB Xbox" ^
    --deluxe "D:\Mods\Battle for Bikini Bottom DELUXE [1.2.3]" ^
    --out "D:\Games\BFBB DELUXE Xbox" --xiso
```

| Option | Purpose |
|---|---|
| `--xbox` | Path to the retail Xbox folder or disc image |
| `--deluxe` | Path to the DELUXE 1.2.3 folder containing `mod.json` |
| `--cli` | Ask for missing paths in the terminal |
| `--patch` | Use another matching `patch/` folder |
| `--keep-work` | Keep temporary files and conversion logs for troubleshooting |
| `--selftest` | Check the installer without game files |
| `--out` | Destination for the Xbox game folder |
| `--xiso` | Also pack an XISO beside the game folder. Omit this for a folder-only build. |
| `--xiso-only` | Recheck an existing output folder and retry just the XISO step |

If XISO packing fails after the game folder passes verification, you don't need to rebuild
from scratch. Move any partial image with the same name out of the way and run this without
`--xbox` or `--deluxe`:

```bat
start "" /wait SalustLab-BFBB-DELUXE-Xbox-Patcher.exe --out "D:\Games\BFBB DELUXE Xbox" --xiso-only
```

On Linux and macOS the same options work with the Python script.

```sh
python3 salustlab_patcher.py --xbox "$HOME/Games/BFBB.iso" \
    --deluxe "$HOME/Mods/Battle for Bikini Bottom DELUXE [1.2.3]" \
    --out "$HOME/Games/BFBB DELUXE Xbox" --xiso
```

</details>

## How the port works

The pipeline converts **246 HIP/HOP archives**: textures, native GameCube geometry, collision
data, cutscenes and text. Audio is encoded as PCM16 or Xbox ADPCM to stay within the console's
memory budget, videos are muxed with a custom XMV writer, and bloom is turned off to match the
GameCube look.

On your machine, the patcher runs these converters on your files and applies the release deltas.
Hooks in `default.xbe` add the DELUXE gameplay options and handle Xbox-specific behaviour like
sound bank unloading.

## Running the patcher from source

<details>
<summary>Run the Python script from the ZIP or a repository checkout</summary>

The release ZIP includes `salustlab_patcher.py` and `hport.py`, which look for `patch/` right
beside them. If you're running from a repository checkout, use `python3 patcher/salustlab_patcher.py`
instead; it looks in `release/patch/` by default, or you can point `--patch` at an extracted
patch folder. All the command-line options above work the same way.

On Windows, the EXE already bundles every external tool. To run from Python on Windows, place
the matching `xdelta3.exe`, `xdvdfs.exe`, `ffmpeg.exe` and `ffprobe.exe` in a `bin/` folder next
to `salustlab_patcher.py` (`patcher/bin/` in a checkout); the patcher verifies their hashes before
starting. On Linux and macOS, install the [native tools](#linux-and-macos).

</details>

## Documentation

| Resource | Contents |
|---|---|
| [Changelog](CHANGELOG.md) | Xbox port releases and the corresponding DELUXE versions |
| [Development notes](docs/DEVELOPMENT.md) | Build instructions, conversion tools and verification results |
| [Format reference](docs/FORMAT.md) | Archive layouts, Xbox runtime behaviour and evidence for each fix |
| [Xbox cover](cover_art/cover_xbox.png) | Full-size dashboard artwork |

## Credits

- **Gravity** created *Battle for Bikini Bottom DELUXE* and all its mod content.
- **Heavy Iron Studios** developed the original game, published by **THQ**.
- **igorseabra4** developed **Industrial Park**, whose library handles archive conversion.
- **Heavy Iron Modding** documented the game's file formats.
- [xdelta3 3.1.0](https://github.com/jmacd/xdelta-gpl/blob/v3.1.0/xdelta3/xdelta3.h) (GPL-2.0-or-later), **xdvdfs** (MIT) and **FFmpeg** (LGPL/GPL) provide delta patching,
  disc image packing and video encoding. Their licences are in `licenses/` in the Windows ZIP.

## Legal

This unofficial fan project has no affiliation with or endorsement from Nickelodeon, THQ Nordic,
Heavy Iron Studios, Microsoft, Nintendo or Gravity. The distribution contains no game or mod data.
You must supply legally obtained copies of the Xbox game and DELUXE.

The port and patcher code is licensed under **GPL-3.0**. See `LICENSE` in the repository
or `licenses/SalustLab-patcher-GPL-3.0.txt` in the Windows ZIP.

## Support

If you'd like to support my work on the Xbox port and its conversion tools, you can
[buy me a coffee on Ko-fi](https://ko-fi.com/salustlab).
