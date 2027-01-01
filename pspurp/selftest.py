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
        players = {sid: systems.get(sid).engine_eboot().is_file() for sid in ("gba", "pico8", "tic80", "bitsy", "love", "ags", "renpy", "godot", "gamemaker")}
        print("players:", players)
        ok = ok and all(players.values())
        # the signature check of the game fixes' index (RFC 8032, test 1): its library loads compiled parts on demand
        try:
            from Cryptodome.Signature import eddsa
            eddsa.new(eddsa.import_public_key(bytes.fromhex(
                "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")), "rfc8032").verify(b"", bytes.fromhex(
                    "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"))
            signed = True
        except Exception as e:  # noqa: BLE001 - printed, fails the self-test
            print("signature check error:", e)
            signed = False
        print("signature check:", signed)
        ok = ok and signed
        from pspurp.core import link_relay
        rel = link_relay.status()
        print("relay:", rel)
        if link_relay.LINUX and getattr(sys, "frozen", False):
            ok = ok and bool(rel["binary"]) and rel["runs"]   # the AppImage must ship a working usbhostfs_pc
        from pspurp.core.systems import ags_midi
        print("midi:", ags_midi.available())
        if getattr(sys, "frozen", False):
            ok = ok and ags_midi.available()
        # the two programs that prepare Godot and GameMaker games: both must start here (a build without them refuses games)
        import subprocess
        from pspurp.core.child_env import with_our_libraries
        quiet = {"capture_output": True, "text": True, "timeout": 60, "stdin": subprocess.DEVNULL,
                 "creationflags": 0x08000000 if os.name == "nt" else 0}      # CREATE_NO_WINDOW
        lua = Path(tmp) / "t.lua"
        lua.write_text('io.write(#string.dump(loadstring("return 1")) > 0 and gdnoise and "ok" or "no")', encoding="utf-8")
        for name, args_, want in (("gdlua", [str(lua)], "ok"), ("gmxtool", [], "Usage: gmxtool")):
            tool = paths.bundled_tool(name)
            try:
                command = with_our_libraries(tool) if tool and name == "gmxtool" else [tool]
                r = subprocess.run([*command, *args_], **quiet) if tool else None
                runs = bool(r) and want in r.stdout + r.stderr
            except (OSError, subprocess.SubprocessError) as e:
                print(f"{name} error:", e)
                runs = False
            terms = [p.name for p in (paths.package_dir() / "bin").glob(f"{name}-*")]
            print(f"{name}:", tool, "runs" if runs else "DOES NOT RUN", f"{len(terms)} licence/source files")
            if getattr(sys, "frozen", False):
                ok = ok and runs and len(terms) >= (7 if name == "gmxtool" else 1)
        if sys.platform.startswith("linux") and getattr(sys, "frozen", False):
            # programs of the system must not load our libraries (core/child_env.py)
            r = subprocess.run(["sh", "-c", 'printf %s "$LD_LIBRARY_PATH $QT_PLUGIN_PATH $QML2_IMPORT_PATH"'], **quiet)
            clean = r.returncode == 0 and str(getattr(sys, "_MEIPASS", "?")) not in r.stdout
            print("system programs keep their libraries:", clean, r.stderr.strip()[:200])
            ok = ok and clean
            # https finds the certificates of this system (core/certificates.py)
            import ssl
            where = ssl.get_default_verify_paths()
            found = bool(where.cafile or where.capath)
            print("certificates:", where.cafile or where.capath or "NOT FOUND")
            ok = ok and found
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
