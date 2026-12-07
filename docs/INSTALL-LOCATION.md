# Install location: PSPURP in an XMB category folder

PSPURP is one XMB icon. By default it lives in `PSP/GAME/PSPURP/`. Owners who sort their XMB with Game Categories
Lite or ARK's categories keep games in `PSP/GAME/CAT_<name>/`; PSPURP can live there too:
`PSP/GAME/CAT_Ports/PSPURP/`. Everything inside the folder (launcher, players, `games/`, `library/`, state) is the
same. `PSP/PSPURP/` (journal, controls, pending, `home.txt`) and `PSP/GAME/PSPURPLINK/` never move.

## Where is it? (app, `core/pspurp.py`)

`install_rel(card)` answers, in this order:

1. an existing install: `PSP/GAME/PSPURP` if that folder exists (as before), else the first
   `PSP/GAME/CAT_*/PSPURP` holding the launcher EBOOT or our `pspurp.json` (so an install moved by hand is found);
2. the owner's choice for this memory stick: `"install_dir"` in `PSP/PSPURP.JSON` (the per-stick prefs);
3. `PSPURP` (the default).

`card_dir(card)` resolves it (case-insensitively) and makes it the install the `ms0:/` paths name
(`ms0_base()`, `ms0_game()`, `launch_entry()`, `saves_hint()`), so `library/index.json` points the launcher at the
right players and game folders. Every sync step reaches the card through `card_dir`/`games_dir`. Path tests that
only see card-relative strings (pending item keys, transfer labels, the shadow's real-copy rule) use
`split_install(rel)`, which accepts both places. An export always uses the default place (`installed_at`).

## Moving (`move_install`, PSP page)

*Install location on the PSP: PSP/GAME/ [ (top level) / CAT_… / New category… ]*. Changing it moves the folder:

- **USB drive mode** (XMB USB connection or the launcher's Connect to PC): one rename on the mounted stick, then
  `library/index.json`'s `ms0:/` paths are rebased, the choice is saved in `PSP/PSPURP.JSON` and
  `PSP/PSPURP/home.txt` is rewritten; an emptied category folder is removed; the card is read again.
- **Link**: the PSP's FAT driver cannot rename into another folder, and a copy of every game over the link would be
  slow, so the app asks the launcher for USB drive mode ("Connect as USB drive") and runs the same move once the
  stick is mounted (a request older than 5 minutes is dropped).

## PSP Go: internal storage or Memory Stick (`move_install_storage`, PSP page)

*Storage: [ Internal storage (ef0:) / Memory Stick (ms0:) ]* beside the install location, shown only for a PSP Go
(`PendingChanges.install_storage()`: the launcher's `device.json` model; the device from its `storage` hint, else
the USB LUN, as for the HOME-menu plugin).

- The link and our USB drive mode only reach the device the launcher runs from, so this move needs the **PSP
  Go's own USB connection** (XMB: Settings → USB Connection, Memory Stick in): both drives show on the PC. The app
  finds the other drive (`_other_go_drive`: the one other mounted PSP drive on USB) or says what to do.
- The PC copies the install folder (same place under PSP/GAME), `PSP/PSPURP` and `PSP/GAME/PSPURPLINK` to the
  other drive (`.moving` names first, sizes checked, free space checked before), writes the prefs and `home.txt`
  with the new device, sets `device.json`'s `storage` hint, then removes the install and the link from the old
  drive (the Go's XMB lists both drives: no double icons). The old drive's `home.txt` names the new place. A failed
  copy removes nothing from the old drive. The app then uses the new drive (`ctx.set_card`).
- HOME-menu plugin files (`SEPLUGINS`) are left where they are; the next sync writes them for the new device.

## PSP side: `PSP/PSPURP/home.txt`

One line, the launcher's folder: `ms0:/PSP/GAME/CAT_Ports/PSPURP` (ef0 on a PSP Go's internal storage).

- The launcher takes its folder from `argv[0]` and writes `home.txt` at every start when it differs. It already
  passes its own EBOOT as the players' last argument, so players return to wherever it is. When it restarts
  itself after USB drive mode / "pending apply" and its EBOOT is gone (the PC moved the folder), it starts
  `<home.txt>/EBOOT.PBP` instead.
- The HOME-menu plugin, pspurp-link and the developer-mode flag (`dev.txt`) read `home.txt`, and fall back to
  `PSP/GAME/PSPURP` when it is missing (old launchers), so old and new parts keep working together.
