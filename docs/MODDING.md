# Modding a PSP: what the wizard recommends, and why

Researched 2026-11-29 from the projects' own repositories, release pages and source code. **[P]** marks a
primary source (the project itself, its source, or Sony). **UNCERTAIN** marks what no primary source
confirmed. When something is uncertain the app says "follow the tool's own instructions" and links them.

The app never runs anything on the PC, never downloads from anywhere except the projects' own GitHub
releases (pinned tag + SHA-256), never bundles Sony's firmware, and never writes to the PSP's system area.
Only the installers do that, on the PSP, after asking on the PSP.

## The short version (per model, on firmware 6.61)

| Model | Custom firmware today | Make it permanent | Notes |
|---|---|---|---|
| PSP-1000 (01g) | ARK-5 via FasterARK | CustomIPL (New cIPL) | 32 MB RAM |
| PSP-2000 (02g, incl. TA-088v3) | ARK-5 via FasterARK | CustomIPL (New cIPL) | TA-088v3 no longer blocks cIPL |
| PSP-3000 (03g/04g/07g/09g) | ARK-5 via FasterARK | CustomIPL (New cIPL) | |
| PSP Street E1000 (11g) | ARK-5 via FasterARK | CustomIPL (New cIPL, `cipl_11g.bin`) | no Wi-Fi: updates by copying files |
| PSP Go N1000 (05g) | ARK-5 via FasterARK | CustomIPL (New cIPL, `cipl_05g.bin`) | use an M2 card (see below) |
| any model already on PRO / ME (temporary) | keep it | Infinity 2 (supports PRO and ME) | or move to ARK-5, see below |

Sources: [ARK-4 cIPL wiki][ark4-cipl] [P] ("New cIPL … works on all PSP models"; "ARK_cIPL: Works on every
retail model (1K, 2K, 3K, Go and Street)"), the [CustomIPL installer source][cipl-flasher] [P] (New-cIPL
images for 01g, 02g, 03g, 04g, 05g, 07g, 09g, 11g), the [FasterARK README][fasterark] [P].
The older belief "cIPL only on the 1000 and early 2000" is about the *Classic* (Pandora-style) cIPL only.

## 1. ARK-4 has ended; ARK-5 (FasterARK) is current

- ARK-4's repository is archived ("We moved over to ARK-5"). Its last release, v4.20.69 r206 (2026-05-15),
  "is only here to serve as a bridge for … ARK-5". [P] [ARK-4 repo][ark4], [r206 release][ark4-r206]
- ARK-5's README sends users to **FasterARK** for download and installation. [P] [ARK-5][ark5], [FasterARK][fasterark]
- FasterARK on official firmware: "Make sure you are on official System Software 6.60 or 6.61 … Extract the
  package onto your Memory Stick. Run FasterARK and let it work. If all goes well, run CustomIPL and install
  it." [P] [FasterARK README][fasterark]
- On a PSP already running PRO or LME, the FasterARK README describes a different route (full package, DC10,
  New cIPL, hold L at power-on, "Install 6.61 ARK" in DC10). The wizard does **not** automate that route; it
  links the README. [P] [FasterARK README][fasterark]
- Infinity is "deprecated in favor of cIPL" in ARK's wiki. [P] [ARK-4 Infinity wiki][ark4-infinity]
  Upstream Infinity still supports PRO and ME, which is why the wizard offers it to PRO/ME users who only
  want persistence (the owner's case: PSP Street, 6.61, PRO via Fast Recovery).

## 2. Downloads (pinned; checked by SHA-256 before use)

| What | Release | File | SHA-256 |
|---|---|---|---|
| ARK-5 (FasterARK, ARK 5.2.3) | [TimeMachine-R1][fa-r1] (2026-11-20) | `FasterARK_psp_lite.zip` (22,656,061 B) | `3e51fae4e019613b0797b0e30bb55fd62596a299ae580a796a55801c65190854` |
| ARK-5 full package (adds DC10 recovery etc.) | same | `FasterARK_psp_full.zip` (30,559,296 B) | `79140051664f649263903b118591fb79a2ecd2ba0c4b5f35ac92e263741e9aee` |
| Infinity | [v2.0.3][inf-rel] (2021-05-04) | `infinity-2.0.3.zip` (1,498,634 B) | `c58e0dae966177337acdfe01a1f8ea85a4eb8c8f5f32c6cd6519bd2497dcf232` |
| ARK-4 (final, reference only) | [v42069r206][ark4-r206] | `ARK4.zip` (40,193,265 B) | `d38f3dda6f18b783bdb05a9c1bf6ed46bf4cbd7963a66db4eca9f6b2fd32c483` |

- GitHub's API publishes the digests for the FasterARK and ARK-4 assets. Infinity's old upload has none, so
  its hash was computed from the downloaded file on 2026-11-29.
- Do **not** use FasterARK's `releases/latest`: it is a rolling tag whose files CI re-uploads, so their
  checksums change. The app pins `TimeMachine-R1` (`pspurp/core/modding.py`).

What `FasterARK_psp_lite.zip` contains (it mirrors the memory stick root):

```
PSP/GAME/FasterARK/   EBOOT.PBP, idsregeneration.prx, usbdevice.prx
PSP/GAME/CustomIPL/   EBOOT.PBP, ipl_update.prx, kbooti_update.prx, kpspident.prx, CIPL.ARK, CIPL660.PRO, CIPL660.LME
PSP/SAVEDATA/ARK_01234/   FLASH0.ARK, SETTINGS.TXT, UPDATER.TXT, SAVEDATA.BIN, PARAM.SFO, ICON0.PNG, …
```

## 3. How the first install starts on an unmodified 6.61 PSP

- FasterARK is started like any game: **Game › Memory Stick › FasterARK**. It gains kernel access with an
  exploit, checks for 6.60/6.61 ("ERROR: requires Firmware 6.60 or 6.61"), **writes ARK's modules to
  flash0** (it extracts `FLASH0.ARK` there) and boots ARK in "Live" mode. [P] [FasterARK source][fasterark-src]
- "Live" means: after a full power-off or reboot, start FasterARK (or ARK's loader) again. Sleep is not a
  reboot (UNCERTAIN, but the usual behaviour).
- ARK-4 used `ARK_Loader` (a signed loader EBOOT with a kernel exploit) plus the `ARK_01234` data folder;
  no savedata or game exploit is needed. [P] [ARK-4 Development wiki][ark4-dev]
- "Fast Recovery" is PRO's name for the same re-launch step.

## 4. Making it permanent

**CustomIPL (ARK-5 New cIPL)** — `PSP/GAME/CustomIPL`, included in FasterARK. It rewrites the PSP's IPL
(the boot code). It refuses to run unless the PSP is on 6.60/6.61 and refuses over Infinity unless DC-ARK is
installed first. [P] [CustomIPL source][cipl-flasher] With New cIPL installed, holding **L** while turning
the PSP on boots DC-ARK (recovery) when DC10 from the full package is installed; holding Start disables
plugins, Select disables settings. [P] [ARK-5 Recovery wiki][ark5-recovery]

**Infinity 2** — copy `standard/EBOOT.PBP` (1000/2000/3000/Street) or `pspgo/EBOOT.PBP` (Go) to
`PSP/GAME/UPDATE/`, run it, then run it again to choose the custom firmware it should start. "You will need
to run the installer for the custom firmware before enabling it within the infinity app." Remove it with
Chronoswitch. Holding HOME at power-on starts without CFW. [P] [Infinity README][infinity]
It overwrites `flash0:/kd/usersystemlib.prx` (backup `usersystemlib.inf`) and writes its own files to
flash0 and `flash1:/config.inf`. [P] [installupdate.cpp][inf-install]

PSPURP shows both as **Start › System › Make CFW permanent** when the app has copied the installer and the
launcher's report says the CFW isn't permanent yet. The launcher starts the installer only with the charger
connected and the battery at 75 % or more; the installer then asks again on its own screens.

## 5. Firmware older than 6.60

Update with Sony's official 6.61 update first. Sony has taken the PSP update page down (the old URL now
redirects); the archived copy of Sony's own page: [Sony PSP system software update (archived)][sony].
The app links that page only and never downloads or bundles Sony's update file.
Check the version on the PSP in **Settings › System Settings › System Information**.

## 6. Risks and requirements

- Sony's own update rules (archived page): battery pack **and** AC adaptor connected; don't remove the AC
  adaptor, turn the system off or remove the memory stick during the update. [P] [Sony][sony]
- Battery level: no primary source names a number. The app asks for **75 % or more plus the charger**
  (UNCERTAIN as a threshold; FasterARK and CustomIPL don't check the battery themselves).
- FasterARK writes to flash0; CustomIPL rewrites the IPL; Infinity replaces a flash0 kernel library. A power
  cut or a wrong file during those writes can leave the PSP unable to start ("brick"). With New cIPL, DC-ARK
  (L at power-on) is the recovery path; otherwise a Pandora battery / Baryon Sweeper is needed. [P] [ARK-5 Recovery][ark5-recovery]
- PSP Go: internal storage is `ef0:`, the Memory Stick Micro is `ms0:`. FasterARK hard-codes
  `ms0:/PSP/SAVEDATA/ARK_01234/`, so the app tells Go owners to use an M2 card (UNCERTAIN whether ARK-5
  remaps it on a Go without M2). [P] [FasterARK source][fasterark-src]
- RAM: the PSP-1000 has 32 MB, every later model 64 MB. A homebrew EBOOT gets about 24 MB of user memory
  unless its PARAM.SFO asks for more (MEMSIZE) on a 64 MB model, or the CFW forces extra memory.

## 7. Telling the models apart

- 1000/2000/3000: the model number is on the label inside the battery compartment (e.g. PSP-1004, PSP-2004,
  PSP-3004). [P] [PSP-1001 manual][manual]
- Street (E1000): the wizard doesn't rely on a label (UNCERTAIN where/whether it is readable). It has matte
  plastic, no Wi-Fi switch, one speaker (mono), no brightness button and no microphone.
- Go: sliding screen, no UMD drive, battery not removable; its label is reportedly behind the sliding screen
  (UNCERTAIN).
- 1000: thickest, infrared window. 2000: thinner, no infrared. 3000: microphone, brighter screen.
- On the PSP, PSPURP's launcher reads the generation with `kuKernelGetModel()` (0 = 01g … 4 = Go, 10 = Street).

## 8. Connection detection (PC side)

- `linux-usb.org` usb.ids, Sony `054c`: `01c8` PSP Type A, `01c9` PSP Type B, `02d2` PSP Slim. [P] [usb.ids][usbids]
  Which model reports which id, the exact udev model strings, and whether the Go shows its internal storage
  and the M2 card as two drives are UNCERTAIN. The app therefore treats any Sony device with one of these
  ids, or a Sony device whose model name contains "PSP", as "PSP connected (USB)"; everything else holding a
  `PSP/` folder is "Memory stick (card reader)". A PSP Go is reported per drive (LUN).
- Linux: `findmnt` → block device → `udevadm info --query=property` (ID_VENDOR_ID / ID_MODEL_ID / ID_PATH),
  `lsblk -s -o VENDOR,MODEL,TRAN` as fallback. Windows: `Win32_PnPEntity` (USB\VID_054C&PID_…) and
  `Win32_DiskDrive` → partition → logical disk (USBSTOR\DISK&VEN_SONY&PROD_PSP…).

## 9. What the PSP reports (PSPURP launcher, `PSP/GAME/PSPURP/device.json`)

- Model: `kuKernelGetModel()` (KUBridge, exported by ARK's and PRO's SystemControl; PPSSPP emulates it).
- Firmware: `sceKernelDevkitVersion()` (0x06060110 = 6.61).
- CFW: `sctrlHENGetVersion()` (PRO-C 0x1003 — UNCERTAIN —, PRO-D 0x1004 [P] [PRO-D][prod]); on ARK
  `sctrlSEGetVersion/HENGetVersion/HENGetMinorVersion` = major/minor/micro and `sctrlArkGetConfig()` (magic
  0xB00B1E55) whose `exploit_id` is "Live", "cIPL", "DC" or "Infinity". [P] [ARK-4 sctrl_hen.c][ark4-sctrl],
  [ARK-5 sctrl_hen.c][ark5-sctrl], [Infinity arkcompat][ark4-arkcompat]
- Infinity: the `InfinityControl` module's `libinfinityUser.infGetVersion()`. [P] [infinityctrl][inf-ctrl]
- Permanent = ARK `cIPL`/`Infinity`, or Infinity loaded. PRO/ME without Infinity = not permanent (a PRO cIPL
  install can't be told apart from user mode).
- All CFW functions are weak imports, called only when linked. Hardware results are still to be confirmed on
  real PSPs (the emulator has no CFW).

[ark4]: https://github.com/PSP-Archive/ARK-4
[ark4-r206]: https://github.com/PSP-Archive/ARK-4/releases/tag/v42069r206
[ark4-cipl]: https://github.com/PSP-Archive/ARK-4/wiki/cIPL
[ark4-infinity]: https://github.com/PSP-Archive/ARK-4/wiki/Infinity
[ark4-dev]: https://github.com/PSP-Archive/ARK-4/wiki/Development
[ark4-sctrl]: https://github.com/PSP-Archive/ARK-4/blob/main/core/systemctrl/src/sctrl_hen.c
[ark4-arkcompat]: https://github.com/PSP-Archive/ARK-4/blob/main/loader/perma/infinity/arkcompat.c
[ark5]: https://github.com/PSP-Arkfive/ARK-5
[ark5-recovery]: https://github.com/PSP-Arkfive/ARK-5/wiki/Recovery
[ark5-sctrl]: https://github.com/PSP-Arkfive/ARK-5/blob/main/SystemControl/src/sctrl_hen.c
[fasterark]: https://github.com/PSP-Arkfive/FasterARK
[fasterark-src]: https://github.com/PSP-Arkfive/FasterARK/tree/master/PSP
[fa-r1]: https://github.com/PSP-Arkfive/FasterARK/releases/tag/TimeMachine-R1
[cipl-flasher]: https://github.com/PSP-Arkfive/CustomIPL/blob/main/Installer/flasher.c
[infinity]: https://github.com/DaveeFTW/Infinity/blob/master/README.md
[inf-rel]: https://github.com/DaveeFTW/Infinity/releases/tag/v2.0.3
[inf-install]: https://github.com/DaveeFTW/Infinity/blob/master/app/src/installupdate.cpp
[inf-ctrl]: https://github.com/DaveeFTW/Infinity/tree/master/firmware/infinityctrl
[prod]: https://github.com/PSP-Arkfive/PRO-D/blob/main/SystemControl/systemctrl.c
[sony]: https://web.archive.org/web/20201108125122/https://www.playstation.com/en-us/support/system-updates/psp/
[manual]: https://www.manualslib.com/manual/652206/Sony-Psp-1001.html
[usbids]: http://www.linux-usb.org/usb.ids
