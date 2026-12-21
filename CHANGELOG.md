# Xbox port changelog

## 1.2.3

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
