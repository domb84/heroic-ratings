"""Small helpers: JSON files, starting background processes."""
from __future__ import annotations

import json
import re
import os
import subprocess
from pathlib import Path

from .logs import log


def read_json(path: Path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json_atomic(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def spawn_detached(cmd: list[str]):
    log("running:", " ".join(cmd))
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


_SIZE_UNITS = {"": 1, "b": 1, "kb": 1000, "mb": 1000 ** 2, "gb": 1000 ** 3, "tb": 1000 ** 4,
               "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "tib": 1024 ** 4}


def parse_size(v) -> int | None:
    """Bytes from a number or from Heroic's text ("5.94 GiB", "774.01 MiB"); None if unknown or 0."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v) if v > 0 else None
    m = re.fullmatch(r"\s*([\d.]+)\s*([kmgt]?i?b)?\s*", str(v or ""), re.I)
    if not m:
        return None
    try:
        n = float(m.group(1)) * _SIZE_UNITS[(m.group(2) or "").lower()]
    except (ValueError, KeyError):
        return None
    return int(n) if n > 0 else None
