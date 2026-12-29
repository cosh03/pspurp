Bundled helper binaries go here (ffmpeg, 7z, unrar), fetched by packaging scripts. Not committed.
gdlua: the host Lua 5.1 of the Godot converter, made by `packaging/build-gdlua.py` (source: `packaging/gdlua`), or put here by
`packaging/sync_godot_converter.py --gdlua <it>`: without it Godot games keep their scripts as Lua source (slower
boot on the PSP) and converted C# misses its Lua syntax fix-ups.
gmxtool + gmxtool-*: put here by `packaging/fetch-tools.py`, or `packaging/setup_gmxtool.py <zip>`: without it games made with GameMaker 6 to 8.1 (a
Windows program that holds the game's source) are refused.
midisynth + FluidR3Mono_GM.sf3: made by `packaging/build-midi.py`: without them the MIDI music of AGS games stays
MIDI, which the PSP player cannot play.
