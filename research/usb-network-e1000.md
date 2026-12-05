# Network over USB for the PSP Street (E1000) — research

Date: 2026-12-05. Desk research only (no PSP access). Target: E1000, CFW PRO 6.60, 64 MB,
laptop running Linux, our own USB link (pspurp-link, PID 054c:01c9).

## Verdict (short)

**Feasible, and already done by someone else.** `chriopter/pspkit-usbnet` (MIT, v1.0.0
2026-10-15) is exactly the requested design: a kernel plugin that takes the place of the
WLAN driver beneath Sony's unchanged stack, carries raw Ethernet frames over USB bulk
endpoints, and a PC gateway (Rust, user-space NAT + DHCP + DNS) on the other side. Its
README reports a **real PSP Street** test: saved "Hi-Speed USB" profile, DHCP, 10 MiB download
with matching checksum, TCP/UDP/DNS, internet HTTP 200, the game-side infrastructure chooser
connecting (IP 10.77.0.2), and SOCOM FTB2 online on PSP-1000. Throughput ~4.8 MB/s (vs
0.47 MB/s on real Wi-Fi). It runs "beside PSPLink" on the same cable.

So the work for us is **adopt / adapt, not invent**: (a) infrastructure is weeks→days;
(b) native ad hoc is not implemented by anyone over USB and is the real project.

## 1. How the PSP driver layering works

Sources: pspkit-usbnet `psp/net.c` header comment (traced on 6.60); jpcsp
`src/jpcsp/HLE/modules/sceWlan.java` + `kernel/types/SceNetIfHandle.java`,
`SceNetIfMessage.java`, `SceNetWlanMessage.java` (jpcsp runs the *real* pspnet modules
LLE on top of an HLE'd wlan.prx — the most complete public description of the interface);
krystalgamer/psp-fws `src/ifhandle/ifhandle.c` + `ifhandle_tony.h` (matching decompilation
of ifhandle.prx, created 2026-11, C mostly for FW < 2.01, asm otherwise).
uOFW has **no** net/wlan/ifhandle modules (only `include/net/` headers dir); PSPSDK has no
ifhandle headers; mathieulh PSP-PRX-Libraries-Documentation-Project has NID lists only.

```
 game / browser / netconf utility
   sceNetInet (BSD sockets, pspnet_inet.prx: the TCP/IP stack, NetBSD-derived, mbufs)
   sceNetApctl (connection manager; reads the saved profile via sceUtilityGetNetParam)
   sceNetResolver, libhttp, libssl                 (pure consumers of inet)
   pspnet_adhoc* (PDP/PTP/matching/adhocctl)       (use the same interface, ethertype 0x88C8)
 ─────────────────────── ifhandle.prx (sceNetIfhandle_driver) ────────────────────────
   interface table (max 8), "SceNetIfhandleIf" mbuf pool, sceNetIfEnqueue/Dequeue,
   sceNetMGet/MFree/MFreem/MPrepend/MPullup/MCopydata..., sceNetFlagIfEvent
 ───────────────────────────────────────────────────────────────────────────────────────
 wlan.prx (sceWlan_Driver: libs sceWlanDrv, sceWlanDrv_lib)  → Marvell chip over SPI/MS bus
```

Driver contract (what a fake Ethernet driver must do):

1. Allocate a `SceNetIfHandle` (~44 bytes; jpcsp layout, offsets after +0 approximate): `+0 handleInternal*`,
   `+4 callbackArg4`, `+8 up`, `+12 down`, `+16 send`, `+20 ioctl` callbacks, `+24/+28/+32`
   send queue head/tail/len (ifqueue). Call `sceNetCreateIfhandleEther(h)` then
   `sceNetAttachIfhandleEther(h, mac[6], "wlan")` (NID 0xAE81C0CB). Name must be "wlan" —
   apctl and adhoc look the interface up by that name.
2. Callbacks are invoked by ifhandle on behalf of apctl/adhoc; each must finish by
   **signalling the handle's ioctl semaphore** (`sceNetIfhandle_driver` 0xF94BAF52 in usbnet,
   "signal" with result) — the stack waits **without timeout**, so a missed signal = hang.
   - up / down: power radio on/off.
   - ioctl(cmd, ifreq{name, in*, out*, len}): `0x34` scan (in[0x18]=SSID len, in+0x1C SSID;
     out = 96-byte BSS entries), `0x35` create (ad hoc IBSS), `0x36` join (stores scan
     entry), `0x37` "what am I joined to", `0x38` leave, `0x42` ?, `0x44` enter game mode,
     `0x47` set WEP key; WPA/multicast/power-save ioctls can just be acked.
   - send: stack enqueued mbufs on the handle; driver calls `sceNetIfDequeue(h)`
     (0xE2F4F1C9), walks the mbuf chain (or `sceNetMCopydata` 0x9A6261EC), transmits,
     `sceNetMFreem` (0xF56FAC82).
3. Receive: allocate an mbuf (`0x15CFE3C0` alloc), copy the frame in, set pkthdr len and
   type flags (0x100 broadcast / 0x200 multicast), `sceNetIfEnqueue(h, m)` (0xC28F6FF2).
4. Frames are **plain Ethernet II** (dst, src, ethertype). IP = 0x0800/ARP 0x0806 for
   infrastructure; ad hoc uses Sony ethertype **0x88C8** with subtype 0 game-mode / 1 control /
   2 data (jpcsp SceNetWlanMessage). No 802.11 headers cross this boundary.
5. Infrastructure connect sequence (apctl): up → 0x34 scan for the profile's SSID →
   0x36 join → 0x37 → then DHCP over the interface (inet's own DHCP client) → state 4 "got IP".

ifhandle NIDs used by usbnet on 6.60 (identical to 1.50 names — ifhandle NIDs were **not**
randomised): create 0x16042084, attach 0xAE81C0CB, detach 0x54D1AEA1, destroy 0xC9344A59,
lookup 0x9CBA24D4, signal 0xF94BAF52, dequeue 0xE2F4F1C9, enqueue 0xC28F6FF2,
alloc 0x15CFE3C0, copydata 0x9A6261EC, freem 0xF56FAC82, free 0xF8825DC4.
wlan NIDs *were* randomised in 6.xx for sceWlanDrv_lib (jpcsp: DevAttach 0x482CAE9A→0x1C18F5FE,
DevDetach 0xC9A8CAB7→0x8DF43D4C), so resolve with `sctrlHENFindFunction` /
NID resolver, not hard-coded 1.50 NIDs.

## 2. Prior art

| Project | Approach | E1000 | Ad hoc | Notes |
|---|---|---|---|---|
| **chriopter/pspkit-usbnet** (MIT, 19★, v1.0.0 2026-10-15) | Kernel plugin hooks wlan.prx's handle callbacks (2-instruction trampolines on ifhandle attach/destroy/signal) + replaces 5 wlan exports on E1000; USB class-0xFD bulk pair, frames length-prefixed (u16 LE, 0 = end, 16 KB batches); Rust gateway = DHCP 10.77.0.2/24, user-space TCP/UDP relay (NAT), DNS forward | **Hardware-tested** (ARK + PSPLink, Linux) | No (0x35/0x44 just acked) | Adds a scanned AP "Hi-Speed USB"; other SSIDs still go to the radio. Restores XMB Network Settings on Street by patching 6.61 vshmain in RAM. `sceIoDevctl("usbnet:")` probe API. Runs beside PSPLink as a composite device (PID 0x1C9). |
| pwoertnehsi/esp1000 (GPL-3, 2026-11) | ESP32-S3 as USB modem soldered to the E1000's USB+side pads; plugin "integrates into Sony's native WLAN infrastructure"; ESP does WPA2/TLS | Yes (ARK-5 6.61) | Yes via **aemu** (PRO Online ad hoc emulator) backend — GT tested PSP↔PPSSPP | Big `analysis/` dir: NATIVE_PACKET_ABI.md, ifhandle/wlan asm, apctl control surface, browser findings — useful reference. LLM-agent written, "highly experimental". |
| JustAWhiteBloodCell/psp-networking-over-usb (GPL-3, 2026-11-28) | Socket-level proxy: shim makes games think Wi-Fi is up, forwards sceNetInet calls over USB; PC makes real sockets (uses PPSSPP's NetInetConstants) | ? | ? | Higher-level, game-compat risk; README warns kernel code can freeze/boot-loop. |
| jpcsp sceWlan + AccessPoint | Emulator: HLE wlan driver under real pspnet LLE; AccessPoint.java = user-space ARP/DHCP/DNS/ICMP/TCP/UDP NAT; ad hoc frames relayed between jpcsp instances | n/a | Yes (incl. game mode) | Best spec for ioctl semantics and ad hoc frame format. |
| PRO Online / aemu (Adhocctl server), PPSSPP | Replace sceNetAdhoc*/adhocctl libraries in software, tunnel over infrastructure to an adhocctl server | Needs infrastructure first | Yes | This is how ad hoc on E1000 is realistically done (esp1000 does it). |
| Old "infrastructure over USB" guides (rentry sokxv) | USB+plugin infrastructure | "any model except E1000" | — | Superseded. |

## 3. E1000-specific blockers (and how usbnet solved them)

- **No WLAN hardware**: wlan.prx is present but `sceWlanDevAttach` returns `0x80410D0C`
  ("switch off / no WLAN hardware") and refuses to attach. usbnet answers 5 wlan exports
  itself: `sceWlanGetSwitchState` (0xD7763699) and `sceWlanDevIsPowerOn` (0x93440B11) → 1,
  `sceWlanGetEtherAddr` (0x0C622081) → locally administered MAC 02:50:53:50:00:01,
  `sceWlanDevAttach`/`Detach` (sceWlanDrv_lib 0x482CAE9A/0xC9A8CAB7 names) → creates and
  attaches its own "wlan" handle with no driver behind it.
- **XMB hides Network Settings on model 10 (Street)**: vshmain menu table has a model mask
  (0x3ff → needs bit 10, 0x7ff) protected by a SHA-1 of the table, plus a separate icon
  texture mask. usbnet patches both + the digest in RAM, **only for the exact 6.61 vshmain
  bytes**. On our **6.60** vshmain the layout check will (by design) fail → Settings stays
  hidden. Unknown whether the 6.60 table differs; must be checked.
- Without the XMB menu you can't make a profile there; the game-side utility chooser only
  lists existing profiles. Workarounds: patch 6.60 vshmain the same way, or write the profile
  from homebrew (`sceUtilitySetNetParam` / registry `CONFIG/NETWORK/INFRASTRUCTURE/n`), or
  update to 6.61 + ARK-5 (what usbnet's tested Street ran).
- usbnet hooks `sceUtility` get-param (0x434D4B3A, and checks 0x4FED24D8 resolution) —
  i.e. some utility-level model gating exists too; handled in their code.
- Games: no evidence that games themselves check the model; they go through apctl/netconf.
  SOCOM worked on a PSP-1000 via usbnet; Street game chooser connected (result 0).
- wlan.prx on E1000 vs 3000: no published hashes found; irrelevant in practice because
  usbnet never lets wlan.prx touch hardware on the Street.
- CFW: usbnet needs only `sctrlHENFindFunction` and `sctrlHENSetStartModuleHandler`, both
  in PRO's SystemControl as well as ARK → **should** load on PRO 6.60, but it is tested on
  ARK only. README note: one Street whose Network Settings wouldn't open was fixed by a clean
  6.61 + ARK-5 reinstall.
- 64 MB / memory: the plugin is kernel-only and small; the net stack's mbuf pool is Sony's.

## 4. Feasibility, architecture, effort

### Architecture (if we integrate rather than just install)

```
PSP: game/browser → Sony inet/apctl/resolver (unchanged) → ifhandle "wlan"
     → usbnet-style shim (callbacks + 5 wlan exports) → frames
     → pspurp-link channel "eth" (instead of a separate 0xFD interface)
PC:  usbhostfs_pc relay → frame channel → either
       (A) TAP device tap-psp + dnsmasq (DHCP/DNS) + nft masquerade  (kernel NAT, root once)
       (B) user-space NAT (pspkit-usbnetd, or slirp4netns/passt)    (no root)
```
Option A gives a real L2 link (PSP visible to the LAN tools, Wireshark on tap-psp, and the
foundation for bridging ad hoc 0x88C8 frames between several PSPs/PPSSPP).

### Effort

- **(a) Infrastructure (games' infra mode, browser):** effectively solved. Install
  usbnet.prx + gateway: hours. Fold into pspurp-link (frame channel, PRO 6.60 XMB patch or
  profile writer, TAP backend): **1–2 weeks**. Writing it from scratch with the jpcsp/usbnet
  knowledge would be ~3–5 weeks; no reason to.
- **(b) Ad hoc:**
  - Via aemu/PRO Online over the USB infrastructure link (to a public or own adhocctl server,
    PPSSPP-compatible): **days–1 week**, mostly compatibility testing (esp1000 shows it works
    on E1000).
  - Native ad hoc (handle 0x35 create/0x36 join with mode 2, beacon/"scan" emulation of other
    PSPs' IBSS, relay 0x88C8 frames, game-mode 0x44 sync state with timing): **1–3 months**,
    with game-mode timing as the top risk; jpcsp is the only spec.

### Unknowns / risks (ranked)

1. PRO 6.60 vs ARK 6.61: plugin load, hook addresses and the **XMB Network Settings patch
   (6.61-only)** — without it we need a profile-writer homebrew.
2. Coexistence with **pspurp-link** (our usbhostfs replacement, class 0xFF interface on the
   same PID 0x1C9): usbnet's "beside" mode re-activates the bus with both drivers; it assumes
   PSPLink's driver name/interface numbering. Our host relay must not claim the 0xFD
   interface. Untested.
3. Missed ioctl-semaphore signal = permanent hang of the net stack (no timeout). Any custom
   change must signal on every path.
4. Battery/USB power on Street during long sessions; USB taken while connected (USB-mass-storage
   and sync can't run at the same time unless multiplexed through pspurp-link).
5. TLS: PSP libssl is SSLv3/TLS1.0 — the browser/RSS fail on modern HTTPS regardless of link
   (esp1000 offloads TLS to the ESP; we could do a TLS-terminating proxy on the laptop).
6. Ad hoc game mode timing over USB/relay.

### Cheapest first experiment (de-risk in ~1 evening, zero code)

1. Build/download `usbnet.prx` v1.0.0 + `pspkit-usbnetd-linux-x86_64`; with pspurp-link
   **not** running, load the plugin via PRO `game.txt` (or ldstart over the link first).
2. Run `pspkit-usbnetd --ping` (ARP + 5 ICMP from 10.77.0.1 to 10.77.0.2) — this is exactly
   "fake ifhandle interface + answers apctl + ping the laptop", already written.
3. Check if XMB Network Settings appears on PRO 6.60. If not, create the profile from a
   tiny homebrew (sceUtilitySetNetParam) or a game's own setup, connect from a game's
   infrastructure chooser, then try the browser.
4. Second evening: repeat with pspurp-link running ("beside" mode) to learn whether the
   composite device works with our relay; that decides whether to fold usbnet's frame path
   into a pspurp-link channel.
5. Ad hoc: after (3), test aemu/PRO Online plugins over the USB link with one PPSSPP peer.

The gateway's 10.77.0.0/24 is internal to its user-space NAT, but note it overlaps our
router WireGuard wg0 subnet (10.77.0.0/24, moonfall = 10.77.0.2): the PSP could not reach
wg0 hosts through it. With a TAP backend pick another subnet.

## Sources

- https://github.com/chriopter/pspkit-usbnet (README, psp/net.c, psp/usbnet.c, tests/xmb-menu.md, gateway/src/main.rs)
- https://github.com/pwoertnehsi/esp1000 (README, analysis/*)
- https://github.com/JustAWhiteBloodCell/psp-networking-over-usb
- https://github.com/jpcsp/jpcsp — src/jpcsp/HLE/modules/sceWlan.java, sceNetIfhandle.java, kernel/types/SceNetIfHandle.java, SceNetIfMessage.java, SceNetWlanMessage.java, network/accesspoint/AccessPoint.java
- https://github.com/krystalgamer/psp-fws — src/ifhandle/ifhandle.c, ifhandle_tony.h
- https://github.com/mathieulh/PSP-PRX-Libraries-Documentation-Project (kd/ifhandle.xml NID lists)
- https://github.com/uofw/uofw (no net modules reversed)
- https://rentry.co/sokxv (older USB infrastructure method, excludes E1000)

## 5. Build + PRO 6.60 paper check (2026-12-05, worker f0a2cf63)

Built on the server (`~/usbnet/src`, upstream `38eb4f6`, our pspdev in `~/psp-easyrpg/tc/pspdev`):
`psp/usbnet.prx` builds clean (27 KB). The gateway `pspkit-usbnetd` (Rust) builds with `cargo build --release`.
No PSP install, no HW test.

**Imports vs PRO 6.60 SystemControl** (checked against `PSP-Archive/procfw` `SystemControl/exports.exp`):
| usbnet import (SystemCtrlForKernel) | NID | PRO 6.60 |
|---|---|---|
| sctrlHENFindFunction | 0x159AF5CC | exported |
| sctrlHENSetStartModuleHandler | 0x1C90BECB | exported |
| **sctrlHookImportByNID** | 0x72F47790 | **missing (ARK-only)** |

`sctrlHookImportByNID` is used once, in VSH mode only (`xmb_is_told_of_the_cable`, which mutes Sony's
USB-cable callback to the XMB so the XMB doesn't grab the port). On PRO the import stays unresolved: the module
probably still loads, but that call jumps into an unlinked stub (no-op at best, a crash in the XMB at worst).
**Fix:** a 26-line local stub patcher replaces the call (walks `mod->stub_top`, writes `j func; nop`, flushes
caches). The patched PRX builds clean and imports only the two exported functions. Patch:
`~/wt/research-item5/research/usbnet/pro660-hook-import.patch` (branch `research-item5`). It works on ARK too,
so it can go upstream.

Other PRO points (paper):
- Kernel imports use FW 2.71 NIDs and rely on the CFW NID resolver, like PSPLink, which already runs on the
  owner's PRO 6.60. Libraries: ThreadManForKernel, SysMemForKernel, SysclibForKernel, sceUsb_driver,
  sceUsbBus_driver. sceNetIfhandle_driver, sceWlanDrv and sceUtility functions are looked up at run time by 6.60
  NIDs through `sctrlHENFindFunction` (traced on 6.60), so they don't depend on the resolver.
- The Street's XMB has no Network Settings. usbnet's `xmb.c` adds the menu. Upstream notes one Street whose
  Network Settings wouldn't open until a clean 6.61 + ARK-5 reinstall. That's the main PRO risk.
- USB conflict: usbnet owns the USB port (its own PID, like pspurp-link). It can't run while the PSPURP link or
  USB storage mode is active, and its PROBE gives the port back. Folding it into pspurp-link is phase 4 above.
- The gateway subnet 10.77.0.0/24 is hard-coded (`gateway/src/gateway.rs:88`). It's user-space NAT, so this only means the PSP can't reach wg0 hosts (moonfall 10.77.0.2). Changing it is a 2-line patch. It's harmless for a first test.

**What a HW test needs** (owner present, `psp-lock acquire usbnet 20`, PSPURP app closed, no audio tests):
1. Stage `usbnet.prx` (patched) in `host0:` and load it **from PSPLink** (`ldstart host0:/usbnet.prx`), not as a
   seplugin, so a reboot undoes everything. Check `modlist` and that the XMB still reacts to cable plug/unplug.
2. Run `sudo pspkit-usbnetd` on the laptop (or a udev rule for its PID). Watch the gateway log for DHCP.
3. XMB → Network Settings → Infrastructure → the "USB" entry, then save and test the connection. Expect an IP in 10.x.
4. Internet browser or `tests/probe`: one HTTP GET. Then unload: `modstop`/`modun`, or reboot.
5. Only after 1–4 pass: an optional `seplugins/VSH.txt` line, which the owner approves (it's a permanent kernel plugin).
Rollback: reboot (nothing written to flash or registry, apart from the saved network profile in step 3).
