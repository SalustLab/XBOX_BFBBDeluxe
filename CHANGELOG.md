# Xbox port changelog

## 1.2.3-r2

- Fixed the installer rejecting US Xbox copies with the media check patch already
  applied to `default.xbe`. The game files are identical to 1.2.3-r1. If you
  already installed DELUXE successfully, there's no need to reinstall.

## 1.2.3-r1

- Fixed startup and scene changes on Xbox 360.
- Fixed Floaty Bubble Spin and Free Bubble Bowl Aim being lost after closing
  the game and loading a save. Earlier saves lack those two settings.
- Fixed Checkpoint Challenge carrying over to a new game when left unchecked.
- Removed the squares around snowflakes and Shiny Object sparkles in the dense fog near Mermaid Man (SM05).
- Fixed stray pixels below GOLD on the four cards in Goo Lagoon (GL03) on original Xbox hardware.
- The installer now needs just the US Xbox game and DELUXE 1.2.3. The GameCube
  disc comparison runs when the maintainer builds the patch.
- Added a graphical installer and a portable Python script for Linux and macOS.
  Run without arguments for the window or use `--cli` for terminal prompts.
- The patcher checks all ten converted movies and the complete XISO against the
  reference build. It corrects differences in disc layout caused by directory order.
- Ported Gravity’s fixes for Spatula on Ice, returning from Arcade Style, movement in
  SpongeBob’s Pineapple, Hans in the passenger seat and two billboard issues in Heist Highway.
- Fixed sound banks staying in memory across level changes and restored four missing
  Rock Bottom sound effects.
- Corrected the low-space autosave warning. Pressing Start now leaves the highlighted
  option unchanged on the game setup screen.
- The patcher checks input paths and free space, isolates temporary files and accepts
  mixed-case Xbox filenames. It verifies every file in the XISO before saving it.
  Use `--xiso-only` to retry packing a verified game folder.

## 1.2.2

- Added the DBO5 archives and fixed a loading stall by converting all 23 short boulder
  records in the level.

## 1.1

- Updated the port to Gravity’s DELUXE 1.1.3, including 24 revised archives and four
  replacement videos.

## 1.0

- First Xbox port of Gravity’s DELUXE 1.1. The Windows patcher builds a verified game
  folder from the player’s Xbox game, GameCube disc and mod files, with optional XISO output.
