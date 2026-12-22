"""Small shared helpers: atomic JSON files and flushed service logging."""
from __future__ import annotations

import json
import os
from pathlib import Path


def write_json_atomic(path: Path, data, indent: int | None = 1) -> None:
    """Write `data` as JSON through a temporary file + rename, so readers never see a partial file.

    `indent=None` is compact and much faster: any indent bypasses CPython's C encoder."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=indent))
    os.replace(tmp, path)


def is_success(status: int) -> bool:
    """True for a 2xx HTTP status."""
    return 200 <= status < 300


def say(msg: str) -> None:
    """print() that flushes at once: service logs on a Sprite are read while the process runs."""
    print(msg, flush=True)
