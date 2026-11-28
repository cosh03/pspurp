<p align="center"><img src="rpg_pocket/assets/icon-256.png" width="128" alt="RPG Pocket icon"></p>

# RPG Pocket

**Play RPG Maker 2000 and 2003 games on your PSP.**

RPG Pocket is a free app for Windows and Linux. You give it a game (a folder or a downloaded
archive), it makes the game ready for the PSP, and copies it to your memory stick. Each game shows up in the
PSP menu with its own picture and title. Your saves stay safe.

It works with games made in **RPG Maker 2000 and 2003** — that's thousands of free indie classics like
*Yume Nikki*, *Ib* (original), *Space Funeral* and many more. Games made with RPG Maker XP, VX, VX Ace, MV or MZ
are **not** supported (the PSP can't run them).

## What you need

- A **PSP with custom firmware** (any model: PSP-1000, 2000, 3000, Go, Street). Custom firmware is what
  lets a PSP run homebrew. If your PSP can already run homebrew games, you're set.
- A way to connect the memory stick to your computer: the PSP's USB cable (*Settings → USB Connection*
  on the PSP) or a card reader.
- A computer with **Windows 10/11** or **Linux** (64-bit).

## Download

Get the latest version from the [Releases page](https://github.com/cosh03/rpg-pocket/releases/latest):

- **Windows:** `RPG-Pocket-…-windows.exe` — just double-click it, nothing to install.
  Windows may show "Windows protected your PC" the first time because the app isn't signed:
  click *More info → Run anyway*.
- **Linux:** `RPG-Pocket-…-linux-x86_64.AppImage` — make it executable
  (right-click → Properties → "Allow executing", or `chmod +x RPG-Pocket-*.AppImage`) and double-click it.

## Quick start

1. **Add a game.** Click **Add game** and pick the game's folder or the file you downloaded (or drag it onto
   the window). RPG Pocket unpacks and converts it — this takes a minute for big games.
2. **Connect your PSP.** Plug it in (USB mode) or put the memory stick in a card reader. It appears on the
   **Memory Stick** page.
3. **Sync.** Tick the games you want and press **Sync**. When it's done, eject the memory stick safely, then
   find the games on your PSP under **Game → Memory Stick**.

No PSP at hand? Use **Export for PSP…** to save a folder or a .zip. Copy the `PSP` folder from it to the
root of the memory stick later.

## Discover: games from itch.io

The **Discover** page lists RPG Maker 2000/2003 games published on [itch.io](https://itch.io): three lists
(*Made with EasyRPG*, *RPG Maker 2003*, *RPG Maker 2000*), with covers, prices and a search box. The list
keeps loading as you scroll; filter it by order (popular, newest, top rated, top sellers), price, genre and
itch.io tags. Click a game to read about it and open its itch.io page. Browser versions made with EasyRPG
can be downloaded like any other game; tick **Windows downloads only** to hide games itch.io only has for
other systems (those are greyed out: they can't go on a PSP). Before a big download RPG Pocket peeks at the
zip's table of contents and says so when a game was made with another engine (Unreal, Unity, RPG Maker MV…).

Sign in with your itch.io account (**Sign in to itch.io** on the Discover page or in Settings — it opens
your browser, nothing is typed into RPG Pocket) and you also get:

- **Download & add** on free games and on games you own: the game is downloaded from itch.io and prepared
  for the PSP in one go, landing in your library.
- **Your itch games**: everything you bought or claimed on itch.io, with the ones already in your library marked.
- Paid games you don't own yet show **Buy on itch.io**; free games have a **Support the developer** link.

RPG Pocket only asks itch.io for permission to see your profile and your games, and uses itch.io's official
app interface and public game lists — it never reads the website itself. Your sign-in is stored only on this
computer; **Sign out** removes it and tells itch.io to forget it.

## Supported game formats

You can add a game as:

- a **folder** (the one containing `RPG_RT.ldb`, or any folder above it)
- a **.zip**, **.7z**, **.rar** or **.lzh** archive
- a **self-extracting .exe** game installer — RPG Pocket looks inside it and takes the files out;
  it **never runs** the .exe

Japanese games work too.

## What is the RTP?

Many RPG Maker 2000/2003 games don't include all their pictures and music. They rely on the **RTP**
("Run Time Package"), a free pack of shared graphics and sounds that players were expected to install once.

If a game needs it, RPG Pocket marks it **Needs RTP**. Then:

1. Download and install the free official RTP for RPG Maker 2000 and/or 2003 from
   [rpgmakerweb.com](https://www.rpgmakerweb.com/run-time-package).
2. In RPG Pocket open **Settings → RTP folder** and choose the folder where the RTP was installed.
3. Press **Add RTP files to games that need them**. Only the files each game actually uses are copied, so
   games stay small.

## FAQ and troubleshooting

**A game has no music or sound on the PSP.**
The PSP engine can only play WAV and MIDI, so RPG Pocket converts all other music when you add a game.
If music is missing, remove the game from the library and add it again (the converter may have been
interrupted). If the game's detail page lists files that couldn't be converted, those files are damaged or
in an unusual format.

**Some pictures show up as a checkerboard.**
The PSP has very little memory, and images wider or taller than 2048 pixels can't be shown. RPG Pocket warns
you about such images when you add a game. Most games are fine; a few with huge panoramas will show a
checkerboard in those spots.

**I want all games under one icon instead of one icon per game.**
Go to **Settings → How games appear on the PSP** and choose the single "RPG Pocket" icon. You then pick the
game from a list on the PSP. The change is applied at the next sync; saves move along.

**The game doesn't appear on the PSP.**
Make sure your PSP runs custom firmware and that the sync finished. Games are copied to `PSP/GAME/` on the
memory stick. If the memory stick was full, RPG Pocket tells you before copying.

**Where are my saves? Will syncing delete them?**
Saves (`Save01.lsd`, …) live inside each game's folder on the memory stick. RPG Pocket never deletes them, not
even when it updates or removes a game. On the **Saves** page you can back them up to your computer, restore
them, or export a backup as a .zip.

**The game says it's for RPG Maker XP / VX / VX Ace / MV / MZ.**
Those engines are different and can't run on the PSP. Sorry!

**A game runs slowly or crashes on my PSP.**
The PSP has very little memory (especially the PSP-1000). Very large games may not fit. Please open an
[issue](https://github.com/cosh03/rpg-pocket/issues) with the game's name.

## Credits

- **[EasyRPG Player](https://easyrpg.org/)** by the EasyRPG team — the open-source RPG Maker 2000/2003 engine
  that runs the games on the PSP (GPLv3).
- **xeonliu** for the PSP port of EasyRPG Player.
- The PSP engine shipped with RPG Pocket includes extra fixes for real PSP hardware. Its complete source code
  is at **[cosh03/Player, branch psp-rpgpocket](https://github.com/cosh03/Player/tree/psp-rpgpocket)**.
- Bundled helpers: [FFmpeg](https://ffmpeg.org/) (GPL; Linux build by John Van Sickle, Windows build by
  gyan.dev) and [7-Zip](https://www.7-zip.org/) by Igor Pavlov (LGPL).

RPG Maker is a trademark of its owners. RPG Pocket is not affiliated with them or with Sony.

## License

RPG Pocket is free software under the [GNU General Public License v3](LICENSE).

## For developers

```sh
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m rpg_pocket          # run from source (uses ffmpeg/7z from PATH)
.venv/bin/python -m pytest              # tests
python packaging/fetch-tools.py         # bundled ffmpeg + 7-Zip into rpg_pocket/bin (pinned, sha256-checked)
packaging/build-appimage.sh             # Linux AppImage; Windows: pyinstaller packaging/rpg-pocket.spec
```

Releases are built by GitHub Actions when a `vX.Y.Z` tag is pushed. Engine updates are published as
`engine-N` releases with an `EBOOT.PBP` asset; the app offers them to users.
