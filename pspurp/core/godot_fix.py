"""A Godot conversion with a fix pack (docs/GAME-FIXES.md): recover the project, change that copy, convert the copy.

The kept original (``games/<id>/source``) is only read. The converter stays as it is: the worker recovers an export into
a project folder (``--recover``), the pack's steps run here on that folder, and the folder is converted like any other
project, with the pack's Lua put into the converted scripts before they are compiled (``--fix-lua``).
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Optional

from . import fix_pack, godot_convert as GC
from .errors import Cancelled, PSPURPError
from .game_fixes import Choice, applied, is_off, pick, record
from .jobs import CancelToken, ProgressFn, Reporter, check

ENGINE_ID = "godot"
_SKIP = (".git", ".svn", ".hg", ".autoconverted", "gdre_export.log")


def _copy_project(src: Path, dst: Path, cancel: Optional[CancelToken]) -> None:
    def copy(s, d):
        check(cancel)
        return shutil.copyfile(s, d)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*_SKIP), copy_function=copy)


def _recover(src: Path, dst: Path, work: Path, gdre: Optional[Path], progress, cancel, cmd) -> dict:
    work.mkdir(parents=True, exist_ok=True)
    args = [str(src), str(dst), "--recover", "yes", "--work", str(work)] + (["--gdre", str(gdre)] if gdre else [])
    rc, final, other = GC.run_worker(args, work, progress, cancel, cmd=cmd)
    if rc or not final or final.get("event") != "done" or not (dst / "project.godot").is_file():
        raise GC.failure(final, other, {}, work / "recover.log", work)
    for n in _SKIP:
        p = dst / n
        shutil.rmtree(p) if p.is_dir() else p.unlink(missing_ok=True)
    return final


def convert_with(pack: fix_pack.Pack, src: Path, kind: str, tmp: Path, gdre: Optional[Path], progress: Optional[ProgressFn],
                 cancel: Optional[CancelToken], cmd: Optional[list[str]], opts: dict) -> dict:
    """:func:`godot_convert.convert` with the pack; output in ``tmp/out``."""
    if pack.game_files:
        raise fix_pack.PackError("it asks for something this kind of game doesn't take")
    rep = Reporter(progress)
    proj, got = tmp / "fixed", {}
    if kind == "project":
        _copy_project(src, proj, cancel)
    else:
        got = _recover(src, proj, tmp / "recover", gdre, rep.sub(0.0, 0.25), cancel, cmd)
    rep(0.25, "Applying the fix for this game…")
    pack.apply_project(proj, lambda: check(cancel))
    extra: list[str] = []
    if pack.lua:
        parts = {}
        for i, (script, text) in enumerate(pack.lua.items()):
            p = tmp / "lua" / f"{i}.lua"
            p.parent.mkdir(exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="")
            parts[script] = str(p)
        (tmp / "lua" / "parts.json").write_text(json.dumps(parts), encoding="utf-8")
        extra = ["--fix-lua", str(tmp / "lua" / "parts.json")]
    if got.get("engine"):
        extra += ["--fix-engine", str(got["engine"])]
    for k, v in pack.settings.items():
        k = {"budget_mb": "budget"}.get(k, k)
        if opts.get(k) in (None, 0, "", "auto"):        # not picked
            opts = {**opts, k: v}
    # GDRT=none: a player on this PC (a developer's) would draw the game's shaders, and with them the pack's
    info = GC.convert(proj, tmp / "out", tmp / "work", progress=rep.sub(0.25, 1.0), cancel=cancel, cmd=cmd, extra=extra,
                      env={"GDRT": "none"}, **opts)
    if info.get("verdict") == "fail":
        raise GC.refusal(str(info.get("reason") or "unsupported:not_godot"), str(info.get("message") or ""))
    if got:         # the converter saw a project; what was added is an export (reconverts need GDRE for it)
        info["source"] = {**(info.get("source") or {}), "kind": str(got.get("kind") or kind), "engine": got.get("engine")}
        if got.get("packs"):
            info["packs"] = got["packs"]
    info["fix"] = {"id": pack.head["id"], "version": pack.head["version"], "settings": pack.settings}
    return info


def _keep(why: str, later: bool = False) -> PSPURPError:
    text = (f"The fix for this game couldn't be used: {why}. The converted game you have stays as it is. To convert it "
            "without the fix, switch the fix off on the game's page.")
    return GC.InstallError(text) if later else PSPURPError(text)      # InstallError: tried again by itself


def convert(src: Path, kind: str, gdir: Path, tmp: Path, root: Optional[Path] = None, gdre: Optional[Path] = None,
            progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None, cmd: Optional[list[str]] = None,
            again: bool = False, **opts) -> tuple[dict, Path, Choice]:
    """Convert the game ``src`` of the entry of ``gdir``, with the fix that fits, or without one when that fails:
    (godot.json, the output folder, what was done: give it to :func:`note` once the output is in place).

    ``root``: the folder with the original files as they were added, where the fix is looked up; default
    games/<id>/source (an original kept in another folder is unpacked elsewhere, originals_store).

    ``again``: a build is there already. When a fix is in it and can't be used now, that build is worth more than a new
    one without the fix: an error, nothing is replaced."""
    entry = Path(gdir).parent
    choice = pick(entry, root or GC.source_dir(gdir), ENGINE_ID, cancel)
    had = applied(entry) if again and not is_off(entry) else {}
    if had and choice.pack is None:
        if choice.broken is not None or choice.blind:
            raise _keep(choice.why or "the list of fixes can't be read now", later=True)
        if had.get("needed") is True:
            raise _keep("it isn't in the list any more, and the game doesn't run without it")
    rep, start = Reporter(progress), 0.0
    if choice.pack is not None:
        with_fix = tmp / "with-fix"
        try:
            with_fix.mkdir(parents=True)
            return convert_with(choice.pack, src, kind, with_fix, gdre, rep.sub(0.0, 0.95), cancel, cmd, opts), with_fix / "out", choice
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 - whatever is wrong with a fix, the game is still converted
            log = getattr(e, "log", "")         # ConvertFailed: its text is about the game, and names the log
            choice.fail("the game couldn't be converted with it" if isinstance(e, GC.ConvertFailed) else
                        str(e).rstrip(".") if isinstance(e, (PSPURPError, OSError)) else f"{type(e).__name__}: {e}")
            if had:
                raise _keep(choice.why + (f" (details: {log})" if log else "")) from e
            shutil.rmtree(with_fix, ignore_errors=True)
            start = 0.5
            rep(start, "The fix couldn't be used: converting without it…")
    try:
        info = GC.convert(src, tmp / "out", tmp / "work", gdre=gdre, progress=rep.sub(start, 1.0), cancel=cancel, cmd=cmd, **opts)
        if info.get("verdict") == "fail":
            raise GC.refusal(str(info.get("reason") or "unsupported:not_godot"), str(info.get("message") or ""))
    except Cancelled:
        raise
    except PSPURPError as e:
        if choice.broken is not None:       # often the reason: the game needs its fix
            e.args = (f"{e} PSPURP knows a fix for this game, but couldn't use it: {choice.why}.",)
        elif choice.near is not None:       # there will be no page of this game to say it on
            e.args = (f"{e} A fix exists for version {choice.near['game_version']} of this game.",)
        raise
    return info, tmp / "out", choice


def note(gdir: Path, choice: Choice) -> None:
    try:
        record(Path(gdir).parent, choice.pack, choice.broken, choice.why)
    except OSError:
        pass            # the game itself is in place
