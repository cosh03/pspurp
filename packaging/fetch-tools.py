"""Download the helper programs bundled with PSPURP into pspurp/bin/ (pinned versions, sha256-checked).

    python packaging/fetch-tools.py            # for the current OS
    python packaging/fetch-tools.py --os windows

Linux:   ffmpeg 7.0.2 static (John Van Sickle builds)  +  7-Zip 26.06 7zz (official, 7-zip.org / ip7z)
Windows: ffmpeg 9.1 essentials (gyan.dev builds)       +  7-Zip 26.06 7z.exe/7z.dll (official installer,
         unpacked with the official 7zr.exe; nothing is installed or run besides 7zr)
7-Zip reads RAR too, so no separate unrar is shipped.
Both:    gmxtool with its licences and source (GameMaker 6 to 8.1; our own build, made by pspurp-gamemaker's
         psp/tools/gmx-compiler/build_gmxtool.sh, both systems at once; new zips: new sha256 here)
gdlua and midisynth are not fetched but built: packaging/build-gdlua.py, packaging/build-midi.py.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))    # Windows' embeddable Python leaves the script's folder out
import setup_gmxtool   # noqa: E402 - beside this file

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "pspurp" / "bin"
CACHE = Path(os.environ.get("PSPURP_TOOLS_CACHE", Path.home() / ".cache" / "pspurp-tools"))

SEVENZIP = "https://github.com/ip7z/7zip/releases/download/26.06/"
TOOLS = "https://github.com/cosh03/pspurp/releases/download/tools-1/"
DOWNLOADS = {
    # johnvansickle.com blocks CI runners, so the identical file is mirrored on our own "tools-1" release first
    "ffmpeg-linux": (["https://github.com/cosh03/pspurp/releases/download/tools-1/ffmpeg-7.0.2-amd64-static.tar.xz",
                      "https://johnvansickle.com/ffmpeg/releases/ffmpeg-7.0.2-amd64-static.tar.xz",
                      "https://johnvansickle.com/ffmpeg/old-releases/ffmpeg-7.0.2-amd64-static.tar.xz"],
                     "abda8d77ce8309141f83ab8edf0596834087c52467f6badf376a6a2a4c87cf67"),
    "7z-linux": ([SEVENZIP + "7z2606-linux-x64.tar.xz"],
                 "2b539cf067b2ad48e1baa5093dbaa8818b73542d1222a0ffde9dc5f2922ea62e"),
    "ffmpeg-windows": (["https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip"],
                       "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd"),
    "gmxtool-linux": ([TOOLS + "gmxtool-linux-x64.zip"], "ddd262ede59cf99258e5beec3e318d56589feaea5ed8cdefb7808b84e9b05137"),
    "gmxtool-windows": ([TOOLS + "gmxtool-win-x64.zip"], "3a613e662712964d2574daefc9b4f589bcaed5f7c0a535c7bd4b14e6e92e4d46"),
    "7zr-windows": ([SEVENZIP + "7zr.exe"], "e80db2dad715a6c5adabe292d31ed54e11f4e9b99ca349827b50573b175891bc"),
    "7z-windows": ([SEVENZIP + "7z2606-x64.exe"], "9b697f65ecc2d9b0152f5ee96d72dde522a7827690349d9307935dacf40f42ec"),
}


def fetch(key: str) -> Path:
    urls, sha = DOWNLOADS[key]
    CACHE.mkdir(parents=True, exist_ok=True)
    dest = CACHE / urls[0].rsplit("/", 1)[1]
    if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() == sha:
        return dest
    last: Exception | None = None
    for url in urls:
        try:
            print("downloading", url, flush=True)
            req = urllib.request.Request(url, headers={"User-Agent": "pspurp-build"})
            with urllib.request.urlopen(req, timeout=60) as r, open(dest.with_suffix(".part"), "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            got = hashlib.sha256(dest.with_suffix(".part").read_bytes()).hexdigest()
            if got != sha:
                raise RuntimeError(f"sha256 mismatch for {url}: {got}")
            os.replace(dest.with_suffix(".part"), dest)
            return dest
        except Exception as e:  # noqa: BLE001 - try the next mirror
            last = e
            print("  failed:", e, flush=True)
    raise SystemExit(f"could not download {key}: {last}")


def tar_member(archive: Path, suffix: str, out: Path) -> None:
    with tarfile.open(archive) as t:
        m = next(m for m in t.getmembers() if m.name.endswith(suffix) and m.isfile())
        with t.extractfile(m) as s, open(out, "wb") as d:
            shutil.copyfileobj(s, d)
    out.chmod(0o755)


def linux() -> None:
    tar_member(fetch("ffmpeg-linux"), "/ffmpeg", BIN / "ffmpeg")
    tar_member(fetch("7z-linux"), "7zzs", BIN / "7zz")     # the static one: needs nothing of the system or of ours
    tar_member(fetch("7z-linux"), "License.txt", BIN / "7-Zip-License.txt")
    tar_member(fetch("ffmpeg-linux"), "/GPLv3.txt", BIN / "FFmpeg-License.txt")
    setup_gmxtool.main(str(fetch("gmxtool-linux")), BIN)


def windows() -> None:
    setup_gmxtool.main(str(fetch("gmxtool-windows")), BIN)
    with zipfile.ZipFile(fetch("ffmpeg-windows")) as z:
        for name, out in (("bin/ffmpeg.exe", "ffmpeg.exe"), ("LICENSE", "FFmpeg-License.txt")):
            member = next(n for n in z.namelist() if n.endswith(name))
            (BIN / out).write_bytes(z.read(member))
    seven_r = fetch("7zr-windows")
    if sys.platform != "win32":
        raise SystemExit("the Windows 7-Zip installer is unpacked with 7zr.exe, run this on Windows")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([str(seven_r), "x", "-y", "-o" + tmp, str(fetch("7z-windows")), "7z.exe", "7z.dll", "License.txt"],
                       check=True, stdout=subprocess.DEVNULL)
        shutil.copy2(Path(tmp) / "7z.exe", BIN / "7z.exe")
        shutil.copy2(Path(tmp) / "7z.dll", BIN / "7z.dll")
        shutil.copy2(Path(tmp) / "License.txt", BIN / "7-Zip-License.txt")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--os", choices=("linux", "windows"), default="windows" if sys.platform == "win32" else "linux")
    ap.add_argument("--ffmpeg-to", metavar="DIR", help="only the Linux ffmpeg, into DIR (the tests of the release build)")
    args = ap.parse_args()
    if args.ffmpeg_to:
        Path(args.ffmpeg_to).mkdir(parents=True, exist_ok=True)
        tar_member(fetch("ffmpeg-linux"), "/ffmpeg", Path(args.ffmpeg_to) / "ffmpeg")
        return
    BIN.mkdir(parents=True, exist_ok=True)
    (linux if args.os == "linux" else windows)()
    for p in sorted(BIN.iterdir()):
        print(f"  {p.name:24} {p.stat().st_size / 1e6:7.1f} MB")


if __name__ == "__main__":
    main()
