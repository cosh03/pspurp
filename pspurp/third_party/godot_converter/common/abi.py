"""Converter <-> runtime ABI: one integer shared by gdconvert (godot.json "abi", gd/manifest.lua abi), the PSP/desktop
gdrt build (-DGDRT_ABI, read from this line by runtime/Makefile.*) and rt.pak's "ABI" entry (runtime/tools/mkrtpak.lua).
Bump it when converted games stop working on the new runtime or the other way round (gd2lua emits a G.* helper the old
runtime lacks, a manifest/pak/scene format change, a removed runtime API): gdrt then refuses games converted with
another ABI ("sync again") and PSPURP marks them for a reconvert. Keep the line format `ABI = <n>` (Makefiles sed it)."""
ABI = 3
