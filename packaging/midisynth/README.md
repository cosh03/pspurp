midisynth: plays a MIDI file with a sound font into raw sound, for the MIDI music of AGS games
(`pspurp/core/systems/ags_midi.py`). Built by `packaging/build-midi.py`.

- `midisynth.c`: ours (GPL-3.0, like PSPURP).
- `tsf.h`, `tml.h`: TinySoundFont a3621a19 (MIT, `LICENSE.tsf`; `tml.h`: zlib, text in the file). `tsf.h` has one change, marked "PSPURP": note loudness.
- `stb_vorbis.c`: stb 21866938 (public domain or MIT), unchanged; decodes the `.sf3` font.
- `LICENSE.FluidR3Mono.md`: licence and credits of the sound font `FluidR3Mono_GM.sf3` (MIT), which is downloaded.
