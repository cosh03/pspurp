"""The Godot converter's worker process: runs the pinned gdconvert (``third_party/godot_converter``) in-process.

    godot_worker.py <vendor dir> <gdconvert args…>        (python -I -X utf8, from source)
    PSPURP --godot-worker <vendor dir> <gdconvert args…>  (frozen build)

Started by :mod:`pspurp.core.godot_convert`; stdout carries gdconvert's JSON lines (``--json``).

For fix packs (:mod:`pspurp.core.godot_fix`):
  * ``<vendor dir> <export> <project dir> --recover yes --work <dir> [--gdre <binary>]``: only recover the project
  * ``… --fix-lua <parts.json>`` after gdconvert's arguments: {"a/b.gd": Lua file} put at the end of the converted
    scripts, before they are compiled
  * ``… --fix-engine <version>``: the Godot version of the export a project was recovered from (a project doesn't say)
"""
from __future__ import annotations

import json
import os
import sys
import traceback

SCRIPT_END = "return G.finalize(C)"      # what gd2lua ends every script with


def recover(src: str, dst: str, opts: dict) -> int:
    """An export recovered into the project folder ``dst`` as gdconvert does it, packs merged in. One that names a native
    library is let through: the pack may be there to replace it, and gdconvert looks at the project again afterwards."""
    from gdconvert import convert as gc, source
    work = opts["--work"]
    fd = os.dup(1)
    prog = gc.Progress(fd)
    look = source._check_pck

    def lenient(*a, **k):
        try:
            return look(*a, **k)
        except source.Refused as e:
            if e.reason != "unsupported:gdextension":
                raise
            return None
    source._check_pck = lenient
    log_path = os.path.join(work, "recover.log")
    try:
        with open(log_path, "w", buffering=1, encoding="utf-8") as log:
            try:
                prog.stage("recover", 5, "GDRE")
                got = source.resolve(src, work, gc.cs_toolchain())
                if got.project_dir is not None:
                    raise source.Refused("unsupported:not_godot", "a project, not an export")
                gdre = gc.find_tool(opts.get("--gdre"), "GDRE_TOOLS", ["gdre_tools", "gdre_tools.x86_64", "gdre_tools.exe"])
                if not gdre:
                    raise source.Refused("needs:gdre")
                gc.recover(gdre, got, dst, log)
                packs = gc.merge_packs(got, dst, gdre, work, False, log, prog)
            except source.Refused as e:
                prog.emit(event="error", reason=e.reason, message=e.message, detail=str(e.detail))
                return gc.EXIT_REFUSED
            except Exception as e:  # noqa: BLE001 - told to the app, as gdconvert does
                log.write(traceback.format_exc())
                prog.emit(event="error", reason="crash", message="", detail=f"{type(e).__name__}: {e}", log=log_path)
                return gc.EXIT_CRASH
        prog.emit(event="done", ok=True, kind=got.kind, engine=got.engine, packs=packs)
        return 0
    finally:
        source._check_pck = look
        os.close(fd)


def set_engine(version: str) -> None:
    """Have gdconvert take the project for one of this Godot version, as it does with the export itself."""
    from gdconvert import source
    resolve = source.resolve

    class Recovered(source.Source):
        engine = version

    def resolve_recovered(*a, **k):
        got = resolve(*a, **k)
        got.__class__ = Recovered
        return got
    source.resolve = resolve_recovered


def add_lua(parts_file: str) -> None:
    """Have gd2lua put the parts into the scripts it made, before it packs them (``driver.repack``)."""
    from gd2lua import driver
    with open(parts_file, encoding="utf-8") as f:
        parts = json.load(f)
    repack = driver.repack

    def repack_with_parts(outdir):
        for script, part in parts.items():
            p = os.path.join(outdir, "gd", *(script + ".lua").split("/"))
            if not os.path.isfile(p):
                raise RuntimeError(f"fix: {script} is not among the converted scripts")
            with open(p, encoding="utf-8", newline="") as f:
                text = f.read()
            if text.count(SCRIPT_END) != 1:
                raise RuntimeError(f"fix: {script} ends in a way the fix does not know")
            with open(part, encoding="utf-8", newline="") as f:
                text = text.replace(SCRIPT_END, f.read() + SCRIPT_END)
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(text)
        return repack(outdir)
    driver.repack = repack_with_parts


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: godot_worker.py <vendor dir> <gdconvert args…>", file=sys.stderr)
        return 64
    vendor = os.path.abspath(argv[0])
    for p in (vendor, os.path.join(vendor, "importer"), os.path.join(vendor, "transpiler")):
        if p not in sys.path:
            sys.path.insert(0, p)
    import multiprocessing
    multiprocessing.freeze_support()     # the importer uses a process pool: frozen children re-enter here
    rest = list(argv[1:])
    if "--recover" in rest[2:]:
        rc = recover(rest[0], rest[1], dict(zip(rest[2::2], rest[3::2])))
        sys.stdout.flush()
        return rc
    for flag, use in (("--fix-lua", add_lua), ("--fix-engine", set_engine)):
        if flag in rest:
            i = rest.index(flag)
            use(rest[i + 1])
            del rest[i:i + 2]
    from gdconvert.__main__ import main as gdconvert_main
    rc = gdconvert_main(rest)
    sys.stdout.flush()
    return int(rc or 0)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
