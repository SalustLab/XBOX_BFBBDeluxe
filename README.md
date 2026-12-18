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

You'll also need **Windows 10/11 (64-bit)** and about **10 GB free** while it works. That space is
temporary; the final game is 2.5 GB.

## How to patch

1. Download the latest release and unzip it anywhere.
2. Double-click **`SalustLab-BFBB-DELUXE-Xbox-Patcher.exe`**.
3. It asks for the three inputs. Drag each file or folder into the window and press Enter.
4. Choose an output folder, and whether you also want an XISO image.
5. Wait. Your PC does the conversion itself, so this takes roughly 5–10 minutes depending on the CPU.

When it finishes, every single output file has been checked against the release's checksums. If it
says *Done*, you have exactly the same build I tested.

Prefer the command line?

```
SalustLab-BFBB-DELUXE-Xbox-Patcher.exe --xbox "BFBB Xbox.iso" --deluxe "Battle for Bikini Bottom DELUXE [1.2.3]" ^
    --gc-iso "BFBB GameCube.iso" --out "BFBB DELUXE Xbox" --xiso
```

If something doesn't match (a different region, a different DELUXE version, a modded disc), the
patcher stops and tells you exactly which file is the problem. It never touches your inputs.

## Playing it

- **Modded Xbox (HDD):** FTP the output folder to `E:\Games\` (or wherever your dashboard looks) and
  launch `default.xbe`. The build is larger than retail (2.5 GB against 1.7 GB, mostly because of the
  higher-quality sound), so a hard-drive install is the way to go.
- **xemu:** use the XISO (`--xiso`) and load it like any other disc.

## Known issues

- **Testing** covers the Xbox data behind all six 1.2.3 fixes. A full playthrough and testing on a
  physical Xbox are still pending for this version. If you find something broken, please open an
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

**Antivirus complains about the .exe.**
It's a Python program packed with PyInstaller, a combination that some antivirus engines flag by habit. The full
source is in this repository (`patcher/salustlab_patcher.py`), and you can run it with Python
instead of the .exe if you prefer.

## Credits

- **Gravity**, for *Battle for Bikini Bottom DELUXE*. This port exists only because DELUXE does.
- **Heavy Iron Studios** and **THQ**, for the original game.
- **Industrial Park** by igorseabra4, the editor whose library does a big part of the container
  conversion.
- **[Heavy Iron Modding](https://heavyironmodding.org)**, for years of documentation on the formats.
- Bundled tools: **xdelta3** (Apache-2.0), **xdvdfs** (MIT) and **FFmpeg** (LGPL/GPL). Their licences
  ship in the release zip.

## Legal

This project is not affiliated with or endorsed by Nickelodeon, THQ Nordic, Heavy Iron Studios,
Microsoft, Nintendo or Gravity. It contains no copyrighted game or mod data. You need legally owned
copies of both games and the mod to use it.

The code in this repository is **GPL-3.0** (see `LICENSE`).

## Building from source

Curious how it works, or want to rebuild the patch yourself? The whole conversion pipeline, every
format finding and the reasoning behind each fix is in **[DEVELOPMENT.md](DEVELOPMENT.md)**, with the
byte-level details in [FORMAT.md](FORMAT.md). To make a release:

```bash
python hport.py package --xmv tmp/xmv          # the finished build in package/
python patcher/salustlab_patcher.py build      # patch/ = recipe.json + deltas
bash release.sh                                # the .exe and the release zip
```

---

<p align="center">Made by <b>SalustLab</b>.</p>
