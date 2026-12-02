"""GitHub release checks for app and engine updates. Never installs anything silently; offline-safe.

Conventions on the GitHub releases of version.GITHUB_REPO:
  * app releases are tagged ``vX.Y.Z`` (assets: ``*windows*.exe``, ``*.AppImage``)
  * engine releases are tagged ``engine-N`` (N = integer build) with an ``EBOOT.PBP`` asset
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import paths, pbp
from .errors import PSPURPError
from .jobs import CancelToken, ProgressFn, check
from .version import APP_VERSION, GITHUB_REPO, USER_AGENT

Fetch = Callable[[str], bytes]
API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=30"
# GitHub's release list can lag behind a new release for hours; "latest" is asked too and merged in
LATEST_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"


@dataclass
class Asset:
    name: str
    url: str
    size: int = 0


@dataclass
class Release:
    tag: str
    name: str
    notes: str
    page_url: str
    assets: list[Asset] = field(default_factory=list)
    prerelease: bool = False


@dataclass
class UpdateCheck:
    app: Optional[Release] = None        # newer app release, if any
    engine: Optional[Release] = None     # newer engine release, if any
    error: str = ""                      # plain message when the check couldn't run (offline etc.)

    @property
    def app_download(self) -> Optional[Asset]:
        if not self.app:
            return None
        want = ("windows", ".exe") if sys.platform == "win32" else ("linux", ".appimage")
        for a in self.app.assets:
            n = a.name.lower()
            if any(w in n for w in want):
                return a
        return None


def parse_version(tag: str) -> tuple[int, ...]:
    m = re.match(r"^v?(\d+(?:\.\d+)*)", tag.strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def engine_build(tag: str) -> int:
    m = re.match(r"^engine-v?(\d+)", tag.strip())
    return int(m.group(1)) if m else -1


def installed_engine_info() -> dict:
    for p in (paths.app_data_dir() / "engine" / "engine.json", paths.package_dir() / "engine" / "engine.json"):
        if p.exists() and (p.parent / "EBOOT.PBP").exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except ValueError:
                pass
    return {"build": 0, "tag": ""}


def _default_fetch(url: str, timeout: float = 6.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed https URL
        return r.read()


def parse_releases(data: bytes) -> list[Release]:
    out = []
    for r in json.loads(data.decode("utf-8")):
        if r.get("draft"):
            continue
        out.append(Release(
            tag=r.get("tag_name", ""), name=r.get("name") or r.get("tag_name", ""), notes=r.get("body") or "",
            page_url=r.get("html_url", ""), prerelease=bool(r.get("prerelease")),
            assets=[Asset(a.get("name", ""), a.get("browser_download_url", ""), a.get("size", 0))
                    for a in r.get("assets", [])]))
    return out


def check_for_updates(current_version: str = APP_VERSION, fetch: Optional[Fetch] = None,
                      engine_build_installed: Optional[int] = None) -> UpdateCheck:
    """Ask GitHub for newer releases. Never raises; on failure ``error`` holds a plain message."""
    fetch = fetch or _default_fetch
    try:
        releases = parse_releases(fetch(API_URL))
    except Exception:  # noqa: BLE001 - offline, rate limit, bad JSON: all just "couldn't check"
        releases = None
    try:
        latest = parse_releases(b"[" + fetch(LATEST_URL) + b"]")
    except Exception:  # noqa: BLE001 - the list alone is fine
        latest = []
    if releases is None and not latest:
        return UpdateCheck(error="Couldn't check for updates (no internet connection?).")
    releases = list(releases or [])
    releases += [r for r in latest if r.tag not in {x.tag for x in releases}]
    cur = parse_version(current_version)
    eb = installed_engine_info().get("build", 0) if engine_build_installed is None else engine_build_installed
    res = UpdateCheck()
    for r in releases:
        if r.prerelease:
            continue
        if r.tag.startswith("engine-"):
            b = engine_build(r.tag)
            if b > eb and any(a.name == "EBOOT.PBP" for a in r.assets):
                if res.engine is None or b > engine_build(res.engine.tag):
                    res.engine = r
        else:
            v = parse_version(r.tag)
            if v and v > cur and (res.app is None or v > parse_version(res.app.tag)):
                res.app = r
    return res


def download_engine_update(release: Release, fetch: Optional[Fetch] = None,
                           progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None) -> Path:
    """Download the engine EBOOT into the app data dir (used instead of the bundled one from then on)."""
    fetch = fetch or (lambda u: _default_fetch(u, timeout=60))
    asset = next((a for a in release.assets if a.name == "EBOOT.PBP"), None)
    if asset is None:
        raise PSPURPError("This engine update has no EBOOT.PBP file.")
    if progress:
        progress(-1, "Downloading the engine update…")
    check(cancel)
    try:
        data = fetch(asset.url)
    except Exception as e:  # noqa: BLE001
        raise PSPURPError("The engine update couldn't be downloaded. Check your internet connection.") from e
    check(cancel)
    try:
        p = pbp.Pbp.parse(data)
        if not p.sections["DATA.PSP"]:
            raise ValueError("no DATA.PSP")
    except ValueError as e:
        raise PSPURPError("The downloaded engine file is damaged. Please try again later.") from e
    d = paths.app_data_dir() / "engine"
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "EBOOT.PBP.part"
    tmp.write_bytes(data)
    os.replace(tmp, d / "EBOOT.PBP")
    (d / "engine.json").write_text(json.dumps({"build": engine_build(release.tag), "tag": release.tag}),
                                   encoding="utf-8")
    if progress:
        progress(1.0, "Engine updated.")
    return d / "EBOOT.PBP"
