<p align="center">
  <a href="cover_art/cover_xbox.png"><img src="cover_art/cover_xbox.png" width="208" alt="SpongeBob SquarePants: Battle for Bikini Bottom DELUXE Xbox cover"></a>
</p>

<h1 align="center">Battle for Bikini Bottom DELUXE</h1>

<p align="center">
  Gravity's GameCube mod, ported to Xbox by <b>SalustLab</b>.<br>
  Play on <b>original Xbox</b>, <b>Xbox 360</b> or <b>xemu</b>.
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

**Battle for Bikini Bottom DELUXE** adds levels, bonus challenges and optional
gameplay changes to *SpongeBob SquarePants: Battle for Bikini Bottom*. Try
Doodle Dimension, take on Torment Dimension or customise SpongeBob’s moves
before starting a new game.

Gravity created the mod. SalustLab’s installer combines your US Xbox game
with the GameCube mod on your computer.
**You don’t need a GameCube disc or ISO.**

## Requirements

You need about **11 GB of free space** during installation. The finished game
takes **2.82 GB (2.63 GiB)**. Allow the same amount again if you keep the XISO.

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

1. Choose **Folder…** or **ISO / XISO…** for your Xbox game.
2. Select the DELUXE folder. If you can see `mod.json` inside it, you're at the right level.
3. Choose a **new output folder** outside the game, mod and patch folders. **Choose parent…**
   suggests a folder named `BFBB DELUXE Xbox`. You can edit the name.
4. For **xemu**, tick **Also create an XISO image for xbased/xemu**. For either console, leave it unticked.
5. Select **Build Xbox game**. Keep the installer open until it says **Done**.

The installer checks all **280 files**. For an XISO, it also reads back all 280 files
and checks the SHA256 of the entire image. If packing fails, [retry with the verified
folder](#command-line). You can keep using the verified folder on either console.

## Playing the game

| Platform | How to launch |
|---|---|
| Modded original Xbox | Transfer the complete output folder by FTP to `E:\Games\` or your dashboard's games directory. Launch `default.xbe` from the hard drive. |
| Modded Xbox 360 | Copy the entire output folder to your hard drive, for example `Hdd1:\xbox_classic\BFBB DELUXE\`. Launch `default.xbe` from your dashboard or file manager. |
| xemu | Load the generated `.xiso.iso` file as the game disc. |

**Xbox 360** uses the same game folder as the original Xbox. Your console must
already be set up to run original Xbox games. Keep all the files and
subfolders alongside `default.xbe`.

## New Game and saves

Use **A** to change an option and **Start** to confirm your choices.

- **Unlock Bubble Bowl** makes the move available from the start.
- **Free Bubble Bowl Aim** lets you turn faster while lining up a shot. Leave
  it off for the original turning speed.
- **Floaty Bubble Spin** keeps you in the air a little longer during a spin.
  You can use it independently of Free Bubble Bowl Aim.

Save your game to keep your choices after closing the game. Older Xbox builds
didn’t record Floaty Bubble Spin or Free Bubble Bowl Aim. To use those moves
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
requires **175 golden spatulas** to board the rocket. A full campaign
playthrough is still pending.

**Prologue audio** can stutter in xemu from Plankton’s scene onwards.

**xbased** freezes upon collecting the first Golden Spatula, use xemu instead.

When reporting an issue, include your platform, the level and the steps that
triggered it. For a save issue, mention which options you selected and whether
you restarted the game.

## Linux and macOS

Use **Python 3.10 or later**. The installer uses Tk for its window. Over SSH or without
Tk or a usable display it prompts in the terminal. Use `--cli` to choose prompts yourself.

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

**Video compatibility.** The reference build uses FFmpeg 7.1.1. A different encoder
build or CPU can change the video or audio bytes. The installer checks all ten converted
movies before assembling the game. If it reports a different movie, point
`BFBB_FFMPEG` at a 7.1.1 directory containing `bin/ffmpeg` and `bin/ffprobe`, or run
the bundled Windows installer. The Linux x86-64 test with 7.1.1 reproduced all ten
movies. The full game has yet to be verified on macOS.

## Command line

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

If packing fails after the game folder has been verified, keep the folder and run the following
command without either input. Move any existing image with the same name first.

```bat
start "" /wait SalustLab-BFBB-DELUXE-Xbox-Patcher.exe --out "D:\Games\BFBB DELUXE Xbox" --xiso-only
```

On Linux and macOS the same options work with the Python script.

```sh
python3 salustlab_patcher.py --xbox "$HOME/Games/BFBB.iso" \
    --deluxe "$HOME/Mods/Battle for Bikini Bottom DELUXE [1.2.3]" \
    --out "$HOME/Games/BFBB DELUXE Xbox" --xiso
```

## How the port works

The pipeline converts **246 HIP/HOP archives**. It adapts textures, native
GameCube geometry, collision data, cutscenes and text for Xbox. Audio uses PCM16 or Xbox
ADPCM to fit the console's memory budget. A custom XMV writer packages the videos.
Bloom is disabled to match the GameCube presentation.

The patcher runs the converters on your files, then applies the release deltas.
Hooks in `default.xbe` implement DELUXE gameplay options and handle Xbox-specific behaviour
such as sound bank unloading.

## Running the patcher from source

The ZIP includes `salustlab_patcher.py` and `hport.py`. The script finds `patch/` next to
them. From a repository checkout, run `python3 patcher/salustlab_patcher.py` instead.
It looks in `release/patch/` or accepts `--patch` with the path to the extracted patch.
Use the same command-line options as above.

On Windows the executable includes the tools. For a Python run on Windows, put the
matching `xdelta3.exe`, `xdvdfs.exe`, `ffmpeg.exe` and `ffprobe.exe` in a `bin/` folder
beside `salustlab_patcher.py` (`patcher/bin/` in a checkout). The patcher checks their hashes.
On Linux and macOS, use the [native tools](#linux-and-macos).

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
