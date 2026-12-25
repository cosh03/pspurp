"""`pspurp --selftest [GAME_PATH...]`: verify a packaged build (used by CI and the release smoke test)."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def main(args: list[str]) -> int:
    if sys.stdout is None:  # windowed Windows build: no console, write a log next to the cwd instead
        sys.stdout = sys.stderr = open("pspurp-selftest.log", "w", encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="pspurp-selftest-") as tmp:
        os.environ["PSPURP_HOME"] = tmp
        from pspurp.core import Library, audio, import_game, paths, report

        ff, sz = audio.find_ffmpeg(), paths.find_7z()
        print("ffmpeg:", ff)
        print("7z:", sz)
        print("engine:", paths.engine_eboot(), paths.engine_eboot().is_file())
        ok = bool(ff and sz and paths.engine_eboot().is_file())
        from pspurp.core import systems
        players = {sid: systems.get(sid).engine_eboot().is_file() for sid in ("gba", "pico8", "tic80", "bitsy", "love", "ags", "renpy")}
        print("players:", players)
        ok = ok and all(players.values())
        from pspurp.core import link_relay
        rel = link_relay.status()
        print("relay:", rel)
        if link_relay.LINUX and getattr(sys, "frozen", False):
            ok = ok and bool(rel["binary"]) and rel["runs"]   # the AppImage must ship a working usbhostfs_pc
        from PySide6.QtNetwork import QSslSocket
        from PySide6.QtWebSockets import QWebSocket  # noqa: F401  (community chat)
        print("tls:", QSslSocket.supportsSsl(), QSslSocket.activeBackend())
        ok = ok and QSslSocket.supportsSsl()
        if getattr(sys, "frozen", False):
            ok = ok and paths.bundled_tool("ffmpeg") == ff and sz.startswith(str(paths.package_dir() / "bin"))
        if sz:
            import subprocess
            r = subprocess.run([sz, "i"], capture_output=True,
                               creationflags=0x08000000 if os.name == "nt" else 0)  # CREATE_NO_WINDOW
            print("7z runs:", r.returncode == 0)
            ok = ok and r.returncode == 0
        # Ren'Py check in the real worker process: it loads the decompiler next to Qt, as adding a game does (0.6.0 failed here)
        from pspurp.core import renpy_convert
        vn, work, out = Path(tmp) / "vn", Path(tmp) / "vn-work", Path(tmp) / "vn.json"
        (vn / "game").mkdir(parents=True)
        (vn / "renpy").mkdir()
        work.mkdir()
        (vn / "game" / "script.rpy").write_text('label start:\n    "Hello."\n    return\n', encoding="utf-8")
        try:
            renpy_convert._run(["check", str(vn), str(work), str(out), str(vn / "game")], work, 180, None)
            renpy_ok = out.is_file()
        except Exception as e:  # noqa: BLE001 - printed, fails the self-test
            print("renpy worker error:", str(e)[-1500:])
            renpy_ok = False
        print("renpy worker:", renpy_ok)
        ok = ok and renpy_ok
        lib = Library(Path(tmp) / "Library")
        for g in args:
            rec = import_game(Path(g), lib)
            print(f"imported: {rec.title!r} status={rec.status.name} size={report.human_size(rec.size_bytes)} "
                  f"audio_failed={len(rec.audio_failed)}")
            ok = ok and not rec.audio_failed
        print("SELFTEST", "OK" if ok else "FAILED")
        return 0 if ok else 1
