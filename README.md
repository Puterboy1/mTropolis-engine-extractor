This is a Python script I made in Claude.ai that extracts games from the mTropolis game engine, including Muppet Treasure Island, FairyTale: A True Story Activity Center and of course SPQR to name a few. It may not produce perfect results, so feel free to revise to program for improvement.


## Usage

```
python3 mtropolis_extract.py GAME.MPL [GAME2.MPX GAME3.MPX ...] -o out/
python3 mtropolis_extract.py 001.bootStream 002.sceneStream ... -o out/     # loose stream dumps
```

Options: `-t TYPES` (image,mtoon,movie,audio,palette,text,midi,sprite,brush), `-p NAME` force a palette (`-p builtin` = the engine's default), `-k R,G,B` make a colour transparent, `-m FOLDER` folder of separate .MOV files a project refers to, `--palette-for "REGEX=PALETTE"`, `--try-palettes NAME` (render an image under every palette), `-l` list only. Run with `python3 -I` when reading files you don't trust.

Every run writes `manifest.json` (one entry per catalog asset: status, source position, palette used and whether it was guessed). See `docs/NOTES.md` for the format notes and the per-title notes, and `versions/` (and the git history) for earlier versions of the script.

Tested titles are listed in `docs/NOTES.md`.
