"""Crash- and race-safe small file writes."""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any


def atomic_write_json(path, data: Any, *, indent=2, ensure_ascii: bool = False, sort_keys: bool = False) -> None:
    """Write ``data`` as JSON to ``path`` so readers see the old or the new file, never half of one.

    The text goes to a uniquely named temp file in the same folder (two writers can't share it), is fsynced,
    then ``os.replace``d over ``path`` (retried briefly: on Windows a virus scanner may hold the old file).
    The parent folder is made if needed. On any error the temp file is removed and the error raised."""
    text = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii, sort_keys=sort_keys)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
