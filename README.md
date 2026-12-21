<p align="center">
  <img src="cover_art/cover_xbox.png" alt="Battle for Bikini Bottom DELUXE — Xbox" width="360">
</p>

<h1 align="center">Battle for Bikini Bottom DELUXE - Xbox Port</h1>

<p align="center">
  An unofficial port of <b>Gravity's DELUXE 1.2.3</b> mod from GameCube to the <b>original Xbox</b>.<br>
  By <b>SalustLab</b>.
</p>

---

DELUXE is one of the best things to happen to *SpongeBob SquarePants: Battle for Bikini Bottom*: new
levels, new challenges, quality-of-life fixes, and a lot of love. It was made for the GameCube, and only
for the GameCube. I wanted to play it on my Xbox, so I ended up dedicating a week of my free time to port it!

The port converts all 246 DELUXE 1.2.3 archives for Xbox, including textures, sound, models, collision, cutscenes, text and video.

> **All the content is Gravity's.** I only did the plumbing. If you enjoy this, the credit for the game you're playing goes to them.

## What's new in 1.2.3

Gravity's update fixes a possible softlock in **Spatula on Ice** and lets you return to Bikini Bottom
in **Arcade Style** without having to unpause first. It also fixes movement stutter when turning the
camera in SpongeBob's Pineapple.

In **Heist Highway**, Hans should leave you alone in the passenger seat of a robot's car. The billboards
now move in sync with the background, and one has moved slightly.

On Xbox, repeated level changes now release sound banks correctly, and four missing sound
effects are back in Rock Bottom. The autosave warning explains when the drive is full.
Pressing Start now leaves the highlighted game option as you set it.

## What you need

The patcher contains **no game data and no mod data**. You bring three things you already own:

| | what | format |
|---|---|---|
| 1 | *SpongeBob SquarePants: Battle for Bikini Bottom* — **Xbox, USA** | game folder, Redump `.iso`, or XISO |
| 2 | **DELUXE 1.2.3** — the release you downloaded from Gravity | the folder with `files/` and `mod.json` |
| 3 | *Battle for Bikini Bottom* — **GameCube, USA (GQPE78), revision 0**, *without* the mod applied | plain `.iso` |

Why the GameCube disc? Some of DELUXE's assets are the original GameCube ones, untouched. The patcher compares against the disc to find them and
swaps in the Xbox originals instead (button prompts, system text and so on). If yours is
`.rvz`/`.gcz`/`.ciso`, Dolphin can convert it back: right-click the game → *Convert File…* → ISO.

You'll also need **Windows 10/11 (64-bit)** and about **11 GB free** while the patcher runs.
The finished game takes up **2.82 GB (2.63 GiB)**. Allow the same again if you keep the XISO too.

## How to patch

1. Extract the entire 1.2.3 release ZIP. Keep the `patch` folder beside the executable.
2. Double-click **`SalustLab-BFBB-DELUXE-Xbox-Patcher.exe`**.
3. It asks for the three inputs. Drag each file or folder into the window and press Enter.
4. Choose an output folder, and whether you also want an XISO image.
5. Wait. Your PC does the conversion itself, so this takes roughly 5–10 minutes depending on the CPU.

When it finishes, every single output file has been checked against the release's checksums. If it
says *Done*, you have exactly the same build I tested.

From Command Prompt in the extracted folder, replace the example paths with your own.
Choose a new output folder outside all three inputs.

```bat
SalustLab-BFBB-DELUXE-Xbox-Patcher.exe --xbox "BFBB Xbox.iso" --deluxe "Battle for Bikini Bottom DELUXE [1.2.3]" ^
    --gc-iso "BFBB GameCube.iso" --out "BFBB DELUXE Xbox" --xiso
```

If something doesn't match (a different region, a different DELUXE version, a modded disc), the
patcher stops and tells you exactly which file is the problem. It never touches your inputs.

If only the XISO step failed, keep the finished folder. Run
`SalustLab-BFBB-DELUXE-Xbox-Patcher.exe --out "BFBB DELUXE Xbox" --xiso-only`
to check the folder and retry packing.

## Playing it

- **Modded Xbox (HDD):** FTP the output folder to `E:\Games\` (or wherever your dashboard looks) and
  launch `default.xbe`.
- **xemu:** use the XISO (`--xiso`) and load it like any other disc.

## Known issues

- **Testing on a physical Xbox and a full playthrough are still pending.** We checked all six
  1.2.3 fixes in targeted xemu tests. If you find something broken, please open an
  issue with the level and what you did.
- **Videos** are encoded by my own XMV writer. If one looks or sounds off on your setup, I want to know.
- **The prologue's sound stutters** on xemu from Plankton onwards. The retail Xbox game does the same
  thing there, so it's the emulator, not the port.

## FAQ

**Is this an official release of DELUXE?**
No. It's an unofficial fan port. Gravity isn't involved, so please don't send them bug reports about the Xbox
version. Send them to me.

**Can I get a ready-made ISO instead?**
No, and that's on purpose. Sharing the game or the mod isn't mine to do. The patcher lets you build
it from what you own.

**Does it work with the PAL Xbox game, or other DELUXE versions?**
Not right now. It needs the USA Xbox game and DELUXE **1.2.3** exactly. The checksums wouldn't match
anything else.

**Why is the bloom effect from the Xbox version missing?** Because it's terrible so I got rid of it.

**Can I run the patcher with Python?**
Yes. Use the matching 1.2.3 source tree and the extracted release ZIP. In the source tree,
put `xdelta3.exe`, `xdvdfs.exe`, `ffmpeg.exe` and `ffprobe.exe` in `patcher\bin\`.
The patcher checks all four binaries against the hashes in `patch\recipe.json`.
From the source root in Command Prompt, point `--patch` at the extracted folder containing
`recipe.json` and `deltas\`. For example, with Python 3 on your PATH, run

```bat
python patcher\salustlab_patcher.py --patch "C:\Downloads\SalustLab-BFBB-DELUXE-Xbox-1.2.3\patch" ^
    --xbox "C:\Games\BFBB Xbox" --deluxe "C:\Mods\Battle for Bikini Bottom DELUXE [1.2.3]" ^
    --gc-iso "C:\Games\BFBB GameCube.iso" --out "C:\Games\BFBB DELUXE Xbox" --xiso
```

## Credits

- **Gravity**, for *Battle for Bikini Bottom DELUXE*. This port exists only because DELUXE does.
- **Heavy Iron Studios** and **THQ**, for the original game.
- **Industrial Park** by igorseabra4, the editor whose library does a big part of the container
  conversion.
- **Heavy Iron Modding**, for years of documentation on the formats.
- Bundled tools: **xdelta3** (Apache-2.0), **xdvdfs** (MIT) and **FFmpeg** (LGPL/GPL). Their licences
  are in the release ZIP under `licenses/`.

## Legal

This project is not affiliated with or endorsed by Nickelodeon, THQ Nordic, Heavy Iron Studios,
Microsoft, Nintendo or Gravity. It contains no copyrighted game or mod data. You need legally owned
copies of both games and the mod to use it.

The port and patcher code is licensed under **GPL-3.0**. See `LICENSE` in the source tree
or `licenses/SalustLab-patcher-GPL-3.0.txt` in the release ZIP.

## Source and cover art

- [DEVELOPMENT.md](https://github.com/SalustLab/XBOX_BFBBDeluxe/blob/main/DEVELOPMENT.md) covers conversion and build instructions.
- [FORMAT.md](https://github.com/SalustLab/XBOX_BFBBDeluxe/blob/main/FORMAT.md) documents the Xbox formats and fixes.
- [cover_xbox.png](https://github.com/SalustLab/XBOX_BFBBDeluxe/blob/main/cover_art/cover_xbox.png) is the dashboard cover.

---

<p align="center">Made by <b>SalustLab</b>.</p>
