# sync-fix (2026-12-06, agent a15f80fd)
Cause 1 (109 of 114): Library/games/f78eff12b8fa (Swans At The Welkin)/game/Sound has 109 case twins
(Absorb1.wav 32 KB + absorb1.wav 64 KB). FAT is case-insensitive: the second is sent PF_NEW, the PSP skips the remove
before renaming .part → "already exists" (0x80010011) every sync; the card manifest lists both, the check flags the twin.
Fix: sync.fold_case (first in sorted order wins, logged) in staged_files + damaged_files; push_batch retries EEXIST
(next try re-looks, sends as replace). Tests: tests/test_sync_case_fold.py.
Cause 2 (5): non-ASCII names. MtF Picture/PiñaColada.png is 'Pi' on the card, ARR World '…f排…' is 'f�r'. The link
writes/reads UTF-8 names correctly (probed), so another writer did this (suspect USB drive mode / vfat). Still open:
probe USB-mode name encoding with /tmp/sf/probe.py (needs PSP + owner OK) before USB mode becomes the default.
Speed: link ~10 files/s (500×40 KB new: 47 s, XFER v4 steptest), FAT-bound on the PSP. USB measurement pending
(/tmp/sf/probe.py: link vs USB timing + name round trips; switches the PSP to USB and back).
Route: pending.sync() over the link with >= USB_SYNC_MIN_FILES (200) selected files → on_change("want-usb") → UI
connect_usb → sync on the mounted stick → "want-eject" → eject → PSP returns to the link. Fallback to the link after
120 s without a mount; cancel while waiting is clean. Estimate on the Sync button counts files. Tests: tests/test_usb_sync.py.

## Hardware probe (2026-12-06 20:10, /tmp/sf/probe.py, 300 files / 4.9 MB: 200×4 KB + 100×40 KB)
link 29.2 s = 10.3 files/s · USB drive mode: open 8.2 s, write 89.2 s (3.4 files/s), eject 0.3 s, back to link 9 s.
udisks mounts vfat with `flush` (+ iocharset=ascii, utf8): every file written through → USB mode 3× SLOWER.
Names: the PSP's FAT treats names as Shift-JIS bytes. Link-written UTF-8 'añb' shows on USB as 'aﾃｱb'; USB-written
'e排f' reads on the PSP as b'e\x94rf' (cp932); ñ/ö written over USB aren't UTF-8 on the PSP. This explains MtF 'Pi' /
ARR World 'f�r' (written in USB mode). → USB_SYNC_MIN_FILES = 0 (auto route off, code kept); estimate for a USB
connection 0.3 s/file. Open bug: syncs in USB drive mode write non-ASCII names the PSP/engine don't find (fix: name
on the mount = UTF-8 bytes decoded as cp932, or skip/repair such files over the link).
