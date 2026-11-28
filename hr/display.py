"""Display settings the window reads at start-up (display.json, next to the other data).

GPU drawing can be turned off to draw the window on the CPU instead: a test for crashes
in the graphics driver. Electron only decides this when it starts, so a change applies
from the next launch."""
from __future__ import annotations

import os

from . import config as cfg
from . import util


def _file():
    return cfg.DATA_DIR / "display.json"


def gpu_wanted() -> bool:
    data = util.read_json(_file(), {})
    return not (isinstance(data, dict) and data.get("gpu") is False)


def gpu_running() -> bool | None:
    """What this window started with (None: not started by the app's window)."""
    v = os.environ.get("HEROIC_RATINGS_GPU")
    return None if v is None else v == "on"


def settings() -> dict:
    wanted, running = gpu_wanted(), gpu_running()
    return {"gpu": wanted, "gpu_running": running, "restart": running is not None and running != wanted}


def set_gpu(on: bool) -> dict:
    data = util.read_json(_file(), {})
    data = data if isinstance(data, dict) else {}
    data["gpu"] = bool(on)
    util.write_json_atomic(_file(), data)
    return settings()
