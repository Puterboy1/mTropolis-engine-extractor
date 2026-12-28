# Notes

## Container format (mTropolis 1.x)
- Segment starts with `01 00` (Windows, little-endian) or `00 00` (Mac, big-endian); `08 00` = cross-platform 2.0. Magic `0xAA55A5A5`.
- Project catalog lists streams (name, segment, position, size). Streams sit end to end in the segment. Stream 0 is an empty assetStream.
- The asset catalog (type 0x0D, revisions 2/3/4) in the boot stream gives each asset's stream (1-based index into the stream list), absolute position in the segment, and name.
- Several segments: first file is the main one (`.MPL`/`.MFX`/...), the others are `NAMEn.MPX` where n is the segment number. A segment that is only data (no header, starts directly with a scene stream, e.g. `Forgotten2.mxw`) needs its main segment.
- Loose streams (`NNN.bootStream` / `NNN.sceneStream`): file numbers are 0-based stream-list indices (`001.bootStream` is catalog stream 2). The extractor finds the offset the streams belong at by test-parsing sampled assets, reads the catalog from the boot stream, and marks assets in streams you didn't give as `not_in_file`. A continuous run of numbers from the minimum is used.

## Asset records
Types: image 0x0E, mToon 0x0F, movie 0x10, audio 0x11, palette 0x1E, text 0x1F (rev 2, 3), AVI reference 0x24.
- Revision 0 (SDK sample project, `MEXAMPLS.MPL`): data is stored inline after the record. The u32 at +10 is record size + data size, so data starts at `start + total - size`. Image/mToon size is at +60; audio and movie use the normal size field. A set frame-range flag without a table is tolerated.
- Windows images may carry a 256-entry BGRA colour table after the pixels (data size == stride*h + 1024).
- mToon RLE: 8-bit mask 0x80, 16-bit mask 0x8000; version 0x01000001/2 with the high bit masked; key frame prefix 0x524C4520; an empty key frame clears to colour 0; the encoder quirk (zero-length run after a maximal run) is handled. 15 fps animated PNG preview (placeholder rate).
- Movies: QuickTime is relocated into a standalone .mov (moov may follow mdat); MACE audio is written as AIFF-C, PCM as WAV. Some projects (Free Willy, Hercules & Xena, Studio Guided Tour, MTI) reference separate movie files: use `-m`. Two games both use `1.MOV`...: when several different files match a name nothing is linked.
- Partial data cut off at the end of a file is saved with status `partial`.

## Plug-in modifiers (type 0xFFFFFFFF, revision 1001 or 2001)
Class name at +14, size word at +10, GUID at +30. Tagged values use u16 tags. Handled: MIDIModf (embedded Standard MIDI File -> `midi/`), AlphaMatic (rev 2001, 16-bit alpha + RGB555 -> `sprite/`), hlPainter (rev 2001, 16x16 one-bit brushes -> `brush/`).

## Palettes (the hard part)
Order of choice: `-p` forced; the stream's own palette; `--palette-for` rules (built in: FairyTale `^darkroom` -> `FairyTale FairyTheater.Clut`); a palette named in the asset name (parentheses or trailing CLUT); a chapter code (`C01_...` -> `C01.pal`, MTI); the nearest palette in an earlier scene stream ("earlier stream", guessed); first scene palette; boot palette; built-in default (6x6x6 cube plus ramps; 2.x swaps entries 0 and 255).
For images/mToons that still have no palette, the smoothest-palette heuristic compares the project's palettes (only when there are 8 or fewer, since near-alike palettes can't be told apart) by neighbour-pixel difference: strong rule when the current palette is noisy, mild rule (relative to brightness) otherwise. Guessed palettes are flagged `palette_guessed` in the manifest.

## Titles tried
Muppet Treasure Island (all 4 segments; 2,866 of 2,955 assets, 10 external clips and 79 unnamed placeholders not extracted), FairyTale (FT_1.MPL + FT_2.MPX), SPQR, Easy Bake Kitchen, Uncle Albert's Magical Album, Obsidian (demo and full), 24 Hours in Cyberspace, Star Trek: The Game Show (loose streams 000-1059; stream 1190 outstanding), Free Willy Activity Center (complete with its 40 .MOV files), SDK samples (`beep.mpl`, `drawbits.mpl`, `MEXAMPLS.MPL`), bvpelvis (Visible Human), Zygote, GENPC66, Magic School Bus Explores Bugs, Hercules & Xena (25 .MOV files via `-m`), How to Draw the Marvel Way, Dante's Peak (`data.mpl`), `fwa1041.mpl`, Studio Guided Tour. Babe and Friends and Machina were given only as first segments (rest missing). `EXPRMNTL.R31/.R95` are Headspace audio plug-in programs, not game data.

## Known gaps / not verified
- Guessed palettes are unverified for many titles (Trek, bvpelvis, Hercules & Xena photos, Free Willy). `--try-palettes` helps.
- Darkroom art in FairyTale: palette set at runtime; only the `^darkroom` images are confirmed red.
- `bad_stream` assets (stale catalog entries pointing at nonexistent streams) in `data.mpl` and `fwa1041.mpl` are not recoverable.
- No reader yet for `.ccd` closed-caption files (no sample). Sprite/brush output tested on synthetic data only. Embedded DIB palettes never triggered on any sample.
- Reference material consulted: ScummVM mtropolis engine, Sembiance/dexvert mTropolisArchive, HerbFargus msb-knowwonder-research, bartlomiejduda MTI MPL tool.

## Version snapshots
`versions/` holds the script as backed up before each round of changes (`orig`, `v2` ... `v23`, then the current file). They are also committed in order in the git history.
