<p align="center">
  <a href="cover_art/cover_xbox.png"><img src="cover_art/cover_xbox.png" width="208" alt="SpongeBob SquarePants: Battle for Bikini Bottom DELUXE Xbox cover"></a>
</p>

<h1 align="center">Battle for Bikini Bottom DELUXE</h1>

<p align="center">
  An unofficial port of <b>Gravity's GameCube mod</b> to the <b>original Xbox</b> by <b>SalustLab</b>.<br>
  Build a game folder for your Xbox hard drive or an XISO for xemu.
</p>

<p align="center">
  <a href="CHANGELOG.md"><img src="docs/badges/deluxe.svg" alt="DELUXE: 1.2.3"></a>
  <a href="#playing-the-game"><img src="docs/badges/platform.svg" alt="platform: original Xbox"></a>
  <a href="#requirements"><img src="docs/badges/region.svg" alt="region: USA"></a>
  <a href="#installation"><img src="docs/badges/patcher.svg" alt="patcher: Windows x64"></a>
  <img src="docs/badges/game-files.svg" alt="game files: none included">
  <a href="#legal"><img src="docs/badges/license.svg" alt="license: GPL-3.0"></a>
</p>

<p align="center">
  <a href="#requirements">Requirements</a> ·
  <b><a href="#installation">Installation</a></b> ·
  <a href="#command-line">Command line</a> ·
  <a href="#release-highlights">What's new</a> ·
  <a href="#testing-and-known-issues">Known issues</a> ·
  <a href="#running-the-patcher-from-source">Python</a> ·
  <a href="#documentation">Documentation</a>
</p>

---

**Gravity created all DELUXE content**, including the new levels, challenges and gameplay changes.
SalustLab developed the Xbox conversion tools, runtime fixes and Windows patcher for
*SpongeBob SquarePants: Battle for Bikini Bottom*.

> **Testing status** — Targeted automated tests in xemu covered all six fixes in DELUXE 1.2.3
> and the Xbox runtime fixes. **Testing on a physical Xbox and a full playthrough are still pending.**

## Requirements

Use **Windows 10 or 11 (64-bit)** with about **11 GB free** during conversion.
The finished game folder occupies **2.82 GB (2.63 GiB)**. Allow the same amount again
if you keep the XISO.

The patcher builds the game locally from three inputs you supply. It leaves the originals untouched.

| Input | Required version | What to select |
|---|---|---|
| Xbox game | USA retail | The folder containing `default.xbe`, a Redump `.iso` or an XISO |
| Gravity's mod | DELUXE **1.2.3** | The extracted folder containing both `files/` and `mod.json` |
| GameCube game | USA, `GQPE78`, revision 0 | A plain `.iso` of the original disc, with no mod applied |

**Why the GameCube disc?** Some files in DELUXE still contain the original GameCube assets.
The patcher compares them with the disc to identify where it can use Xbox button prompts
and system text without replacing Gravity's changes.

For a GameCube dump in `.rvz`, `.gcz` or `.ciso` format, right-click the game in Dolphin,
choose **Convert File…** and select **ISO**.

## Installation

1. Extract the entire `SalustLab-BFBB-DELUXE-Xbox-1.2.3.zip` archive. Keep `patch/` beside the executable.
2. Open **`SalustLab-BFBB-DELUXE-Xbox-Patcher.exe`**.
3. Drag each input into the window when prompted and press **Enter**. Start with the Xbox game,
   then the DELUXE folder, then the GameCube ISO.
4. Choose a **new output folder** outside the input folders. Answer **Y** to create an XISO for xemu.
5. Wait for **Done**. Conversion usually takes 5–10 minutes, depending on your CPU.

The patcher checks all **280 output files** against the release checksums. If you request an XISO,
it also reads back and verifies every file in the image. If an input fails verification,
check the file named in the error against the required region, revision and mod version above.

### Playing the game

| Target | What to do |
|---|---|
| Modded original Xbox | Transfer the complete output folder by FTP to `E:\Games\` or your dashboard's games directory. Launch `default.xbe` from the hard drive. |
| xemu | Load the generated `.xiso.iso` file as the game disc. |

## Command line

Run these examples in **Command Prompt** from the extracted patcher folder.
Replace the example paths with your own.

```bat
SalustLab-BFBB-DELUXE-Xbox-Patcher.exe --xbox "D:\Games\BFBB Xbox" ^
    --deluxe "D:\Mods\Battle for Bikini Bottom DELUXE [1.2.3]" ^
    --gc-iso "D:\Discs\BFBB GameCube.iso" --out "D:\Games\BFBB DELUXE Xbox" --xiso
```

| Option | Purpose |
|---|---|
| `--xbox` | Path to the retail Xbox folder or disc image |
| `--deluxe` | Path to the DELUXE 1.2.3 folder containing `mod.json` |
| `--gc-iso` | Path to the unmodified GameCube ISO |
| `--out` | Destination for the Xbox game folder |
| `--xiso` | Also pack an XISO beside the game folder. Omit this for a folder-only build. |
| `--xiso-only` | Recheck an existing output folder and retry just the XISO step |

If packing fails after the game folder has been verified, keep the folder and run the following
command without the three input paths. Move any existing image with the same name first.

```bat
SalustLab-BFBB-DELUXE-Xbox-Patcher.exe --out "D:\Games\BFBB DELUXE Xbox" --xiso-only
```

## Release highlights

### Gravity's DELUXE 1.2.3

| Area | Change |
|---|---|
| Spatula on Ice | Fixes a possible softlock when collecting the spatula. |
| Arcade Style | Lets you return to Bikini Bottom directly from the pause menu. |
| SpongeBob's Pineapple | Fixes movement stutter when you turn the camera. |
| Heist Highway | Hans no longer grabs you while you ride in the passenger seat of a robot's car. The billboards now move in sync with the background, and one has been repositioned. |

### Xbox runtime fixes

- Changing levels releases the correct sound bank, even when two banks share their first sound ID.
- Rock Bottom has its four missing sound effects back, including the gate and clam sounds.
- If the drive is full, the autosave warning tells you to free up space and save from **Options** to re-enable autosave.
- Pressing **Start** to confirm your settings leaves the highlighted option unchanged.

## Testing and known issues

Audio quality and widescreen presentation still need checking on a physical Xbox.

- **Prologue audio** can stutter in xemu from Plankton's scene onwards. The retail Xbox game
  also stutters there.
- **Bloom** is disabled throughout the game to match the GameCube presentation.

Please report Xbox port issues to SalustLab. Include the level, the steps to reproduce the
problem and whether you used an original Xbox or xemu.

## How the port works

The pipeline converts **246 HIP/HOP archives**. It adapts textures, native
GameCube geometry, collision data, cutscenes and text for Xbox. Audio uses PCM16 or Xbox
ADPCM to fit the console's memory budget. A custom XMV writer packages the videos.

The patcher runs the converters on your files, then applies the release deltas.
Hooks in `default.xbe` implement DELUXE gameplay options and handle Xbox-specific behaviour
such as sound bank unloading.

### Running the patcher from source

Use Python 3, the matching 1.2.3 source tree and the extracted release ZIP.
Place the four pinned binaries in `patcher\bin\` in the source tree.

| Tool | Files |
|---|---|
| xdelta3 | `xdelta3.exe` |
| xdvdfs | `xdvdfs.exe` |
| FFmpeg | `ffmpeg.exe` and `ffprobe.exe` |

Run from the repository root. Set `--patch` to the extracted **patch** directory containing
`recipe.json` and `deltas\`. The patcher verifies the tool hashes against the release recipe.

```bat
python patcher\salustlab_patcher.py ^
    --patch "D:\Downloads\SalustLab-BFBB-DELUXE-Xbox-1.2.3\patch" ^
    --xbox "D:\Games\BFBB Xbox" --deluxe "D:\Mods\Battle for Bikini Bottom DELUXE [1.2.3]" ^
    --gc-iso "D:\Discs\BFBB GameCube.iso" --out "D:\Games\BFBB DELUXE Xbox" --xiso
```

## Documentation

| Resource | Contents |
|---|---|
| [Changelog](CHANGELOG.md) | Xbox port releases and the corresponding DELUXE versions |
| [Development notes](DEVELOPMENT.md) | Build instructions, conversion tools and verification results |
| [Format reference](FORMAT.md) | Archive layouts, Xbox runtime behaviour and evidence for each fix |
| [Xbox cover](cover_art/cover_xbox.png) | Full-size dashboard artwork |

## Credits

- **Gravity** created *Battle for Bikini Bottom DELUXE* and all its mod content.
- **Heavy Iron Studios** developed the original game, published by **THQ**.
- **igorseabra4** developed **Industrial Park**, whose library handles archive conversion.
- **Heavy Iron Modding** documented the game's file formats.
- **xdelta3** (Apache-2.0), **xdvdfs** (MIT) and **FFmpeg** (LGPL/GPL) provide delta patching,
  disc image packing and video encoding. Their licences are in `licenses/` in the release ZIP.

## Legal

This unofficial fan project has no affiliation with or endorsement from Nickelodeon, THQ Nordic,
Heavy Iron Studios, Microsoft, Nintendo or Gravity. The distribution contains no game or mod data.
You must supply legally obtained copies of both games and DELUXE.

The port and patcher code is licensed under **GPL-3.0**. See `LICENSE` in the repository
or `licenses/SalustLab-patcher-GPL-3.0.txt` in the release ZIP.

## Support

If you'd like to support my work on the Xbox port and its conversion tools, you can
[buy me a coffee on Ko-fi](https://ko-fi.com/salustlab).

All DELUXE content belongs to Gravity. This is an independent, unofficial port.

---

<p align="center"><sub>Original Xbox port and patcher by <b>SalustLab</b> · DELUXE by <b>Gravity</b></sub></p>
