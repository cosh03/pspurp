# Engines and compatibility

PSPURP runs games from several engines on a custom-firmware PSP. Each engine has its own PSP player (a homebrew
EBOOT); the desktop app bundles a tested build of each one in `pspurp/runtimes/` and installs it on the memory
stick at sync. This page lists what each player supports, what it can't do, and how well it is tested.

"Hardware" below means tested on a real PSP (a PSP Street E1000 with PRO CFW). "Emulator" means tested in
[PPSSPP](https://www.ppsspp.org/), which is roughly 1.5–2x faster than a real PSP and forgives things a real PSP
does not (for example unaligned memory reads), so emulator-only results are a best case.

**Memory:** the PSP-1000 has 32 MB of RAM, every later model (2000, 3000, Go, Street) 64 MB. RPG Maker, PICO-8,
TIC-80 and Bitsy run on all models. LÖVE and AGS use the extra memory of the 64 MB models and are much more
limited (or won't start) on a PSP-1000.

| Engine | Player | Status |
|---|---|---|
| [RPG Maker 2000/2003](#rpg-maker-20002003-easyrpg) | EasyRPG Player fork | Stable, hardware |
| [PICO-8](#pico-8-fake-08) | FAKE-08 fork | Good, hardware |
| [Bitsy](#bitsy) | own native player | Good, hardware |
| [GBA / GB / GBC / NES](#gba-gb-gbc-nes-retroarch) | RetroArch 1.21.0 + cores | Good, hardware |
| [TIC-80](#tic-80) | TIC-80 core + PSP front end | Experimental |
| [LÖVE (love2d)](#löve-love2d) | LOVE-WrapLua + native engine | Experimental |
| [Adventure Game Studio](#adventure-game-studio-ags) | AGS 3.6.3 fork | Experimental |
| [Ren'Py](#renpy) | own subset player + PC converter | Experimental, on by default |

All players share the PSPURP launch protocol: the launcher starts a player with the game folder and its own
EBOOT, and the player returns there on quit. **L + R + Start** quits any game; **HOME → Yes** goes to the XMB.
Each player writes `lastrun.log` into the game folder; the app reads it at the next sync and shows why a game
stopped.

## RPG Maker 2000/2003 (EasyRPG)

Player: [cosh03/pspurp-easyrpg, branch psp-pspurp](https://github.com/cosh03/pspurp-easyrpg/tree/psp-pspurp), based on
[EasyRPG Player](https://github.com/EasyRPG/Player) and xeonliu's PSP port (GPLv3).

- Runs RPG Maker 2000 and 2003 games, including Japanese games and games using EasyRPG extensions.
- PSP fixes: correct import table (the original port silently missed thread/mutex functions), fixed-point audio
  resampling at 22 kHz, a fast transition effect, a MIDI voice cap, Western button layout (Cross = confirm),
  analog stick movement, quick save (Select + R), autosave, out-of-memory handling.
- The app converts music to WAV (MP3/Ogg aren't decoded on the PSP build) and fills in missing RTP files.
- Tested on hardware with Yume Nikki, Reliquary, Space Funeral and others; sleep/resume works.
- Limits: images larger than 2048 px show a checkerboard; very large games may not fit in memory on a PSP-1000.
  RPG Maker XP/VX/VX Ace/MV/MZ games are not supported.

## PICO-8 (FAKE-08)

Player: [cosh03/pspurp-pico8, branch psp](https://github.com/cosh03/pspurp-pico8/tree/psp), based on
[FAKE-08](https://github.com/jtothebell/fake-08) by jtothebell (MIT). Not affiliated with Lexaloffle.

- Plays `.p8` and `.p8.png` carts and PICO-8 browser exports (the cart is extracted).
- PSP work: native sceGu video and audio, a much faster Lua VM build (upstream compiled the interpreter
  unoptimised), fixed-point synth, PICO-8-style draw skipping, Lua VM fast paths for bit ops and peek/poke.
- Hardware: Dank Tomb runs at 60 updates/s with about 26–33 drawn frames/s; Into Ruins, SUPER World of Goo,
  Feathered Escape fixed and running. Heavier carts run in slow motion.
- Limits: no PICO-8 editor or SPLORE, no online cart loading; the most CPU-hungry carts are too slow.

## Bitsy

Player: [cosh03/pspurp-bitsy](https://github.com/cosh03/pspurp-bitsy), an own native C player (MIT), modelled
on [Bitsy](https://github.com/le-doux/bitsy) by Adam Le Doux (6.1 and 8.7 engines as reference).

- Bitsy 6.x and 7.x/8.x data: rooms, items, exits, endings, dialog script (`{pg}`, `{exit}`, `{end}`, `{pal}`,
  `{ava}`, `{tune}`, `{blip}`, text effects), tunes and blips, optional `music.mp3`.
- Games are imported from their HTML file. Hardware: In the Pines and The Mountain play through.
- Limits: drawings inside text, locked exits/endings via properties, sprite paths, right-to-left text and
  custom fonts are missing or untested.

## GBA, GB, GBC, NES (RetroArch)

Player: [RetroArch](https://github.com/libretro/RetroArch) 1.21.0 for PSP (the official build, downloaded by the
app from libretro's buildbot) with our rebuilds of [gpSP](https://github.com/libretro/gpsp),
[Gambatte](https://github.com/libretro/gambatte-libretro) and [QuickNES](https://github.com/libretro/libretro-quicknes)
that return to the PSPURP launcher on quit. Patches and loader: [cosh03/pspurp-retro](https://github.com/cosh03/pspurp-retro) (GPL).

- RetroArch 1.21.0 is used because 1.22.x for PSP lacks `kernel_functions.prx` and can't load cores on hardware.
- Hardware: GBA, GB and NES games start and return to the launcher. GBA sound can stutter (also with stock
  RetroArch); full-speed GBA depends on the game.
- No BIOS or ROMs are included.

## TIC-80

Player: [cosh03/pspurp-tic80](https://github.com/cosh03/pspurp-tic80), the [TIC-80](https://github.com/nesbox/TIC-80)
core (MIT) with a native PSP front end.

- Lua carts only (`.tic` and TIC-80 browser exports). Carts in Python, JavaScript, Wren, Fennel etc. are refused.
- Lua runs with 32-bit floats (like TIC-80's 3DS build), about 3x faster than doubles on the PSP.
- Emulator bench of 99 popular carts: **69 work**, 20 run slowly, 9 need mouse/keyboard, 1 error.
- Hardware: carts load and run after an alignment fix; broad hardware testing is still to do.
- Limits: raycasters and per-pixel Lua effects run at a few frames per second; carts that need integers above
  32 bits (some save formats) can misbehave; no mouse/keyboard.

## LÖVE (love2d)

Player: [cosh03/pspurp-love](https://github.com/cosh03/pspurp-love), a fork of
[LOVE-WrapLua](https://github.com/LukeeGD/LOVE-WrapLua) (MIT) with a native C engine for the PSP; love.physics
is [LÖVE](https://love2d.org/) 11.5's module over [Box2D](https://box2d.org/) 2.3.2 (zlib).

- LÖVE 11.x API for 2D games, plus a LÖVE 0.10 compatibility mode. Images, quads, sprite batches, fonts (TTF,
  image fonts, BMFont), canvases (within video memory), audio sources, input (PSP buttons as gamepad/keyboard,
  analog stick as a virtual mouse), filesystem and saves. Games with love.physics start with a separate
  "physics player".
- Games made for big windows are drawn on a virtual screen scaled to 480x272 (Select + L switches view modes).
- The app checks each game at import and explains what won't work. It refuses games that need C libraries,
  LuaJIT bytecode, or 3D rendering.
- Emulator bench of 50 popular free itch.io games: about 15 run well and 8 run slowly; the rest stop with a
  game error, are too big for memory, need native libraries or ship LuaJIT bytecode. On hardware frame rates
  are lower than in the emulator (for example about 30 fps where PPSSPP shows 60).
- Limits: no shaders (effects are skipped), no pixel-by-pixel ImageData edits, no video, threads run one after
  another, memory is tight for games with large pictures (the app stores pictures smaller on the card).

## Adventure Game Studio (AGS)

Player: [cosh03/pspurp-ags, branch psp](https://github.com/cosh03/pspurp-ags/tree/psp), a port of
[AGS](https://github.com/adventuregamestudio/ags) 3.6.3 (Artistic License 2.0) with a PSP GE renderer.

- Games made with AGS 2.5 to 3.6. The app takes the game data out of the Windows `.exe`, drops PC-only files,
  and repacks the sprite file for the PSP (for example 885 MB to 67 MB for one game). 32-bit games run in 16-bit.
- Controls: a virtual mouse on the analog stick; L / R jump between clickable things; Select + L switches screen
  modes.
- Hardware: *I Only Answer When No-one Talks* (IOAWN4T) runs at 31–59 fps; several small itch.io games run at
  about 40 fps in the emulator.
- Limits: needs a 64 MB PSP; high-resolution games use a lot of memory; games with plugins (`ags*.dll`) usually
  don't work; Ogg music costs noticeable CPU.

## Reporting a game

If a game doesn't work, open an [issue](https://github.com/cosh03/pspurp/issues) with the game's name and link,
the engine, your PSP model, and the `lastrun.log` from the game's folder on the memory stick (the app also
shows it on the game's page). Fixes go into the engines, not into individual games.

## Ren'Py

Player: an own native C player (MIT) for visual novels converted on the PC; nothing of Ren'Py or Python runs on
the PSP. On by default; **Settings › Ren'Py visual novels** hides Ren'Py games from import and Discover.

- At import the app checks the game (scripts read without running any game code: RPA archives with a restricted
  unpickler, `.rpyc` files through [unrpyc](https://github.com/CensoredUsername/unrpyc)) and rates it
  **Full**, **Mostly** (some parts left out or simplified, listed in the game's details) or **No**.
  Games rated No are refused with the reason: gameplay built on custom interactive screens, a lot of own
  Python code, Live2D, drag and drop, custom displayables.
- The converter compiles the story to a small bytecode and stores pictures as 16-bit textures, music as MP3 and
  sounds as PCM in one `data.pak` (for example Syrup and the Ultimate Sweet: 58.6 MB → 8 MB, 2442 of 2443
  statements). Windows, Linux, Mac and Android builds all work.
- Player: dialogue with history and skip, choices, the standard menus (6 save slots, preferences), music, sound
  and voice, dissolve and fade transitions, layered character images. Emulator: four test games played to their
  end on PSP-2000 and PSP-1000 models at 60 fps transitions. Since 0.5.1, Slay the Princess – The Pristine Cut
  plays through fully, saves survive game updates and rebuilds, and simple Python (store variables, small
  minigames, the game's own classes and objects) runs in the player's own bytecode VM.
- Limits: games built around their own interactive screens, heavy Python, shaders and complex animation (it jumps to the final
  position); the text box is laid out for the PSP screen, so line breaks differ from the PC version. Movies are
  shown as still pictures for now.

