# GameMaker on the PSP — research (2026-12-05)

Read-only web research. Nobody was contacted.

## 1. SergoPSP / SergoDevs and "GM Re-Engineered" (GM:RE)

**Who:** Game Jolt user **SergoDevs** (https://gamejolt.com/@SergoDevs). The account was created on 2026-05-09. The bio says "19yo developer", web and C/C++ work, and claims "Ren'Py Engine for PSP" and "Undertale for PSP". The bio lists no website, GitHub, YouTube or Telegram link. No public GitHub account named SergoDevs or SergoPSP turned up, and no repo with his PSP code. Russian donation card on the page, so he is probably in Russia or another CIS country.

**Undertale PSP (Butterscotch)**, https://gamejolt.com/games/undertale_psp/1069252
- Published 2026-05-10. The page was last modified **2026-12-01**. 143 followers.
- What it is: Butterscotch, the open-source GameMaker: Studio runner (see section 2), ported to the PSP. His posts say it is "rewritten ~90%, optimized exclusively for PSP". The download is only the runner EBOOT.PBP plus a PC **preprocessor**. The preprocessor turns a Steam Undertale **1.08** data.win into a PSP format (about 7 minutes, 11 output files). The game can be finished start to end. RU/JP/ES fan translations work. Mods are not guaranteed to work.
- Models: **64 MB PSPs only** at release (PSP-2000 and later). This comes from a YouTube video, "UNDERTALE just got a full PSP port !", https://www.youtube.com/watch?v=OMofWZCvWxc.
- Devlog posts on Game Jolt (fetched from `site-api/web/posts/fetch/game/1069252`):
  - 2026-07-10: Undertale PSP **1.1 due 2026-08-23**. It promised a new audio system, Vita-style analog controls, bug fixes and "**FAT consoles support**" (PSP-1000).
  - 2026-07-10: "**I will open the source code of the Butterscotch runner after the release of Deltarune**". He says it is not compatible with upstream Butterscotch.
  - 2026-07-10: he is also porting Geometry Dash, the AleFunky 3DS reimplementation, to the PSP.
  - 2026-07-10: donation post (RU card, USDT, BTC).
  - **2026-08-31: "Some news about GM:RE (Which includes Deltarune/Undertale 1.1 releases)"**. The post is a single image I could not read. Going by the date and the owner's chat log, this is the **delay announcement**. **GM:RE = "GameMaker Re-Engineered"** is his name for the generalised runner.
- **No posts after 2026-08-31.** Undertale 1.1, Deltarune and the GM:RE runtime are **unreleased** as of 2026-12-05. **No source has been released**, and he has given **no licence**. The 12-01 page edit is unexplained; it might be a re-upload or a text change. The Discord #gamemaker channel was archived in Nov 2026, per the owner.
- **Licence problem:** Butterscotch is **AGPL-3.0**; GPL-3.0 in older forks. Sergo's EBOOT is a derivative work, so distributing binaries without source already breaches the AGPL. His "after Deltarune" promise is the only route to the code, and it has no date.
- Others build on his binary. "Deltarune PSP 1-2 Chapter [FULL]" by TheNoname3221 (https://gamejolt.com/games/deltarunepsp/1110218, published 2026-10-22, updated 2026-11-28) says it "uses the PSP Butterscotch runner released by @SergoDevs". Chapter 1 was tested on a PSP-2000 and a PSP Street E1004. Chapter 2 is playable to the credits in PPSSPP but stutters. PSP-1000 support is "experimental". This means **his runner already handles at least some WAD 17 (GMS2/2022) data.win**, not only Undertale.
- Which versions GM:RE targets: nothing public. If it follows Butterscotch, that is WAD 8–17 (GMS 1.0.198 through GMS2/2022+), **VM only**: no YYC, no GMRT, no GM8.x. No performance numbers have been published beyond "full Undertale playable".

## 2. What else exists (GameMaker → PSP and related)

| Project | What it is | GM versions | PSP status | Licence | Usable by us? |
|---|---|---|---|---|---|
| **Butterscotch** https://github.com/ButterscotchRunner/Butterscotch (MrPowerGamerBR, the Droidtale author) | Portable **C** re-implementation of the YoYo VM runner, run against a data.win. Repo created 2026-03-06, pushed 2026-12-03, 442 stars, 163 forks, 2,232 commits. Targets: desktop, Web, PS2, PS3, Vita, Switch; community Xbox 360, 3DS/Wii/Wii U (Cinnamon). Has `--lazy-rooms` and `--lazy-textures`. Compatibility list: https://github.com/ButterscotchRunner/CompatibilityList | WAD 8–17. WAD 17 = GMS 2.2+ incl. 2.3/2022/2024 (Deltarune ch1–5, Pizza Tower, Undertale Yellow, AM2R WAD14). Only FMOD among extensions. | No upstream PSP port. PS2 (32 MB, 300 MHz) works but is "very slow" with many instances or tight loops. WAD-specific PS2 builds are faster. | **AGPL-3.0** | **Yes.** A separate player EBOOT bundled with a GPL-3.0 app is fine. We must publish our PSP fork's source. |
| **mofazz/UndertalePSP1000** https://github.com/mofazz/UndertalePSP1000 (created 2026-10-30) | Butterscotch commit fec280f + a patch with a PSP backend + a PC converter kit. Moves art and audio out of data.win. **4/8-bit palettised texture pages ≤512², loaded on demand, 4 MB cache.** Audio is mono 22 kHz 8-bit mu-law streamed from the Memory Stick. Undertale fits in **~22 MB → runs on PSP-1000**. | Undertale only (WAD 15/16 PC) | Full game. Frame drops in heavy scenes. No surfaces. | AGPL-3.0, source = commit + patch | **Best technical starting point** (open PSP backend). |
| **meetox80/undertale** https://github.com/meetox80/undertale ("kotwicha", created 2026-11-23, active 12-02, Telegram t.me/kotwisia) | From-scratch C++ GameMaker runner. Loads data.win and runs Undertale (GMS 1.4) and Deltarune (GM 2022) bytecode, plus a CPU GLSL interpreter. GU renderer on PSP; also Vita/3DS/Wii/Wii U/PS3/PS2/360. Browser builder at undertale.ox80.cc. PSP draws at 320×240, Deltarune art stored at half size. | UT + DR only, per-console memory profiles | Works. **PSP-2000+ only.** Full build is ~1 GB with both games. | **All rights reserved** (source-visible) | **No.** Reference reading only. |
| **chovy-gm** (Li/SilicaAndPina, archived 2024; fork **TeamCS1/chovy-gm** 2026-09) | Decompiled and patched GM asset compiler that targets the **Karoshi PSP mini runner** (YoYo, 2011, ~1,185 functions). The fork adds GMS 1.4 `.gmx` *project* import and 4 patched functions. | GM8.1 exe / GMS1.4 source projects, **not data.win** | Works but buggy, and the runner cannot be fixed. | Tool LGPL-2.1, **runner = YoYo proprietary EBOOT from a commercial PSP mini** | **No** (proprietary runner, needs source projects). |
| **antim0118/bunnyMark-psp** | Uses chovy-gm (GM8.1 / Karoshi runner). 100 bunnies 60 fps, 500 → 15, 1000 → 8–9 on real PSP. Ranked 7th of 9 engines. | GM8.1 | benchmark only | runner proprietary | Useful only as a perf reference. |
| OpenGMK / GM8Emulator https://github.com/OpenGM8/GM8Emulator | Rust emulator for **GM8.x .exe** games (pre-bytecode) | GM 8.0/8.1 | none, and too heavy (Rust, desktop) | GPL | No. Wrong era. |
| UndertaleModTool (UnderminersTeam) | C# data.win reader, writer and decompiler. The reference for the chunk format of every GMS1/GMS2 version (2.3, 2022.x, 2023.x, 2024.x chunk quirks). It flags YYC games. | all WAD 13–17 | PC tool | GPL-3.0 | **Yes, as a reference** for a converter (or a port of its parser to Python). |
| Other ports: Cinnamon (Butterscotch for 3DS/Wii/Wii U, AGPL), WolffsRoom Pizza Tower Vita (Butterscotch), Droidtale (official Android runner + data.win), PortMaster (official Linux ARM runner + data.win, uses gmloader). | — | — | — | Show that "re-host data.win on a new runner" is the standard path. The official Undertale Vita/Switch/PS4 releases used YoYo's own console runners (8-4), which are not reusable. |
| "DELTARUNE: PSP Edition" (SupCupKind, 2026-11-13) | Hand-made recreation, not a runner | — | demo soon, 64 MB only | — | No |

## 3. Feasibility for PSPURP

**What our converter would accept.** We already detect `data.win` (`pspurp/core/detect.py`) and `html5game/`.
- **VM Windows builds (data.win with bytecode):** possible.
- **YYC builds:** impossible. There is no bytecode; the code is compiled into the exe and data.win holds only assets. Detection: the CODE chunk is empty or missing and UTMT shows its "This game uses YYC" warning. We should refuse these with a clear message.
- **GMRT (new runtime, 2024+ beta):** impossible, same reason.
- **HTML5 exports (`html5game/`):** GML is transpiled to JS. A JS→GML recovery is impractical, so impossible. Often the same itch page also has a Windows zip, so we should prefer that download.
- **GX.games / Opera wasm:** impossible.
- **GM8.x .exe:** out of scope.
- **Share of each type:** I found no published statistic. Qualitatively, VM is GameMaker's default Windows export target, while YYC needs extra setup (a VS toolchain) and is used mainly by commercial and performance-sensitive games. Jam and small itch games are overwhelmingly VM (Windows zip) or HTML5. My estimate for the ~30k "made-with-gamemaker" itch titles: **most Windows downloads are VM data.win**, YYC is a minority (perhaps 10–25%), and a large share are browser-only HTML5. **Action:** have the itch index crawler sample ~500 GameMaker Windows zips. Check WAD version from GEN8 byte 1, YYC (empty CODE chunk), data.win size and TXTR page count/size. That gives real numbers cheaply.

**GMS2.3+ differences (all WAD 17):** functions are first-class (method/struct/constructor), with new opcodes and `@@NewGMLObject@@`-style calls, structs, try/catch, and the "GML 2.3 scripts as global functions" layout. Later versions add chunk changes: FEAT/PSEM/ACRV/SEQN/TAGS/EMBI/FEDS, 2022.x string/TXTR format tweaks, QOI/BZ2-compressed texture pages (2022.3+), and 2023.x/2024.x sprite/font field changes. Butterscotch already runs Pizza Tower (2.3) and Deltarune ch5 (2024-ish), so this is handled upstream.

**Memory and VRAM.**
- PSP limits: 24 MB user RAM on the PSP-1000 (~52 MB on 64 MB models), and 2 MB VRAM, enough for one 480×272 32-bit framebuffer pair + depth and almost no texture space. Textures therefore have to come from main RAM, which the GE handles fine.
- Typical GM data.win: small itch games run 2–30 MB. TXTR pages are usually 1024²–2048² RGBA (4–16 MB each decoded). Undertale's data.win is ~70 MB raw, Deltarune chapters 100–200 MB each.
- **The mofazz recipe is the one to copy:** offline repack to ≤512² palettised 4/8-bit pages, on-demand page cache, and audio streamed from the Memory Stick. It brings Undertale to ~22 MB, which is PSP-1000 safe.
- For generic itch games, most small titles should fit. Large-art games need downscaling (meetox80 halves Deltarune art and renders at 320×240).

**CPU.** A 333 MHz MIPS without fast floats; GML is all doubles. The PS2 Butterscotch note and bunnyMark (GM8.1 runner, 500 objects → 15 fps) set expectations: **simple jam games (≤ ~100–200 active instances) are fine, while bullet-hell, particle-heavy or loop-heavy games are not.** WAD-specialised builds help, as Butterscotch does on PS2. So does float32 for non-critical maths, the trick that already worked in our TIC-80 port. Surfaces, shaders and blend-heavy effects will be partial at best.

**Recommended path**
1. **Do not wait for Sergo.** His runtime has no date, no source and no licence, and the AGPL was already breached by binary-only releases. We could only bundle it *after* he publishes source under the AGPL. When he does, merge the best parts.
2. **Build our own PSP player on upstream Butterscotch (AGPL-3.0)**, starting from mofazz's open PSP backend patch (commit fec280f + patch) rebased onto current upstream.
   - Keep it a separate player EBOOT ("gamemaker" system) like the other players. Ship its source publicly. AGPL is compatible with GPL-3.0 PSPURP when the two are bundled as separate programs.
   - Add the converter step in PSPURP (Python, PC side): parse data.win (port UTMT/Butterscotch chunk knowledge), refuse YYC/GMRT/HTML5 with clear messages, and repack TXTR to palettised ≤512² pages. Also convert audio (AUDO/external .ogg → our usual streamed format), write an atlas/sound index and cap memory per model.
   - Follow our engine-not-game-patches rule. Compatibility comes from the runner; no per-game patches.
3. **Start with a VM-only, WAD 14–17 subset**, tested on 5–10 small itch VM games plus Undertale and Deltarune ch1 as stress tests. Target 64 MB models first and the PSP-1000 where the game fits. Build and emulate on moonfall/server as with fake-08 and AGS.
4. **Measure first.** Run the itch index sample (WAD/YYC/size) before committing. If <40% of GameMaker Windows downloads are VM with modest texture pages, the feature's reach is smaller than "~30k games" suggests.

Effort guess: comparable to the AGS port (weeks). The VM and loader already exist and run on PS2/3DS/Vita. The work is the GU renderer, memory diet, audio and converter, most of which mofazz has already sketched.

## 4. Questions for Sergo (if the owner decides to contact him)
1. When and under what licence will the PSP runner (GM:RE) source be published? Will it be AGPL-3.0 like Butterscotch, and would he publish it now since binaries are already distributed?
2. Is GM:RE a general runner for any VM data.win, and which WAD/bytecode versions does it support (14–17? GMS 2.3 structs/methods? 2022+ chunk formats)?
3. How does the preprocessor work (texture format/palettisation, page size, audio format)? Is it open, scriptable and headless so a third-party app could call it?
4. Does it run on the PSP-1000 (32 MB) yet, what is the RAM/VRAM budget, and what fps does he see on real hardware in heavy scenes?
5. What is not supported (surfaces, shaders, blend modes, particles, physics, extensions, ds_* edge cases, file/ini I/O, savedata path)?
6. Would he accept PSPURP bundling or calling his runner (credited, unmodified) and converting itch games with it, or would he prefer we co-develop on upstream Butterscotch?
7. What did the 2026-08-31 GM:RE post (image) announce, and what is the new release target?

## Sources
- SergoDevs Undertale PSP: https://gamejolt.com/games/undertale_psp/1069252 · profile https://gamejolt.com/@SergoDevs · posts API `https://gamejolt.com/site-api/web/posts/fetch/game/1069252`
- YouTube "UNDERTALE just got a full PSP port !": https://www.youtube.com/watch?v=OMofWZCvWxc
- Deltarune PSP 1-2 (uses Sergo's runner): https://gamejolt.com/games/deltarunepsp/1110218
- DELTARUNE: PSP Edition: https://gamejolt.com/games/deltarune-psp-edition/1118414
- Butterscotch: https://github.com/ButterscotchRunner/Butterscotch · efimandreev0 fork (GPL-3.0, 3DS): https://github.com/efimandreev0/butterscotch · Cinnamon: https://github.com/Project-Sunshine-Native/cinnamon · MrPowerGamerBR on X: https://x.com/MrPowerGamerBR/status/2053332486378099008
- mofazz kit: https://github.com/mofazz/UndertalePSP1000
- meetox80 engine: https://github.com/meetox80/undertale
- chovy-gm: https://github.com/KuromeSan/chovy-gm (→ silica.codes) · https://github.com/TeamCS1/chovy-gm · bunnyMark: https://github.com/antim0118/bunnyMark-psp
- OpenGMK: https://github.com/OpenGM8/GM8Emulator · UndertaleModTool: https://github.com/UnderminersTeam/UndertaleModTool · YYC/decompilation notes: https://yal.cc/on-gamemaker-studio-game-decompilation/

## 5. itch sample: VM vs YYC (2026-12-05, worker f0a2cf63)

**Method:** I listed free Windows "made with GameMaker" itch games (823 candidates, popularity pages 1–120,
paid ones skipped) and drew 500 at random. For each game the sampler took the smallest Windows upload, downloaded
it on the server, streamed `data.win` out of the zip/7z/rar, parsed FORM/GEN8 and the chunk sizes, then deleted
the download. YYC = `CODE` chunk empty. Scripts: `research/gm-sample/sample.py` and `analyze.py` (branch
`research-item5`). Raw data: `~/psp-easyrpg/research/gm-sample/results-2026-12-05.jsonl`, summary in `summary.md`.
467/500 were analysed (28 dead links, 4 over 600 MB, 1 failed download). All downloads are deleted.

| Kind (467 analysed) | Games |
|---|---|
| **VM bytecode (data.win with CODE)** | **315 (67 %)** |
| exe-only (GM8.x, an NSIS installer or a packed exe; not inspected) | 121 (26 %) |
| YYC (native) | 29 (6 %) |
| other | 2 |

- Of the games that ship a data.win: **VM 92 %, YYC 8 %.**
- WAD/bytecode: 17 → 260 VM, 16 → 42, 15 → 11, 13/14 → 2. **All within Butterscotch's WAD 8–17.**
- Runtime era of the VM games (chunk heuristic): GMS1.x 40, 2.3.x 111, 2022–2023 115, 2024+ 49. So ~87 % use
  GMS 2.3+ GML (structs, methods), and the runner must handle 2.3+ fully.
- Size (VM): data.win median 14 MB / p75 41 / p90 92. Audio is the bulk (AUDO median 9.7 MB, p90 71). Textures
  are small (TXTR median 0.2 MB, p90 8.8; stored compressed, so they're bigger in RAM).
  52 % have data.win < 16 MB; **61 % have textures < 8 MB and data.win < 24 MB** (the realistic PSP set).
- Window size (VM): ≤ 480×272: 62 (20 %), ≤ 960×544: 66, ≤ 1280×720: 77, larger: 110. Most need downscaling,
  so small text legibility is the main UX risk.
- Shaders (SHDR non-empty) 48 %. The PSP has no programmable shaders, so these need a skip/fallback (usually
  cosmetic). Extensions (EXTN) 8 %. These need stubs.

## 6. Go / no-go

**GO (conditional), for VM games only.** About 2/3 of free downloadable itch GameMaker games ship VM bytecode in
Butterscotch's supported range. With the size filter, ~40 % of all sampled games (61 % of VM) fit a PSP-2000+
(64 MB). The PSP-1000 (32 MB) gets the smaller part of that set. Not covered: YYC (6 %), GM8.x/packed exes (26 %),
GMRT.
Conditions:
1. Butterscotch's 2.3+ GML coverage must hold up (87 % of the target).
2. Audio is streamed, never loaded whole.
3. Shaders are ignored without crashing.
4. The AGPL is fine for a separate player binary (as with our other players).

## 7. Build plan (lean, agent hours)
1. **Runner port** (~6–10 h): Butterscotch core on pspdev (C), with a GU sprite batcher in place of the GL
   backend, the PSPURP player shell (HOME menu, card lock, lastrun.log `frames=`). Use mofazz/UndertalePSP1000 as a
   GU/audio reference. Exit test: 3 small WAD-17 2.3+ sample games boot in PPSSPP **on moonfall/the server**.
2. **Converter** (~4–6 h) in the app: detect data.win; reject YYC/GM8 with a clear message; re-encode audio
   (OGG → the player's streaming format at 22/44 kHz); pre-scale texture pages for ≥ 2× downscale; write a
   compatibility report (shaders, extensions, memory estimate vs. PSP model).
3. **Compatibility pass** (~4 h): run the sample's 20 smallest VM games headless in PPSSPP, fix engine gaps (no
   per-game patches), then a short HW check under psp-lock (frame time, RAM).
4. **Release**: add it to the library and itch as "GameMaker (VM) — experimental", with a coverage number from this sample.
