usbhostfs_pc: the PC side of pspurp-link (PSPLink's usbhostfs_pc + the pspurp-link transfer tunnel on TCP 10008).
Vendored from pspurp-link 5656414 (host/usbhostfs_pc/main.c with the plw_auth.h include made local, droplog.h, psp_fileio.h;
link/usbhostfs.h; wnet/plw_auth.h).
BSD licence (PSPLink: James F, Julian T, Rasmus B, John Kelley, pspdev), see LICENSE.psplink.
Built by packaging/build-relay.sh (Linux only) against a static libusb 1.0.27 -> pspurp/bin/usbhostfs_pc.
