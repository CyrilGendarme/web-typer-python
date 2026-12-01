"""
Keeps the computer from sleeping while actions run.

A sleep in the middle of a run ends the WebDriver session: the run stops at wake-up
with the browser unreachable. Windows only (SetThreadExecutionState); elsewhere a
no-op. The display may still turn off, only system sleep is prevented, and only
until the run ends.
"""

import logging
import sys
import threading
from contextlib import contextmanager
from typing import Iterator

__all__ = ["keep_awake"]

logger = logging.getLogger(__name__)

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001

# The request belongs to the thread making it (Windows keeps it per thread): nested
# blocks are counted per thread, the outermost one withdraws it
_depth = threading.local()


def _set_state(flags: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception as e:  # never worth failing a run over
        logger.debug("SetThreadExecutionState failed: %s", e)
        return False


@contextmanager
def keep_awake() -> Iterator[None]:
    """System sleep is prevented inside this block (Windows), for the calling thread's run."""
    depth = getattr(_depth, "value", 0)
    _depth.value = depth + 1
    if depth == 0 and _set_state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED):
        logger.debug("System sleep prevented while the run lasts")
    try:
        yield
    finally:
        _depth.value -= 1
        if _depth.value == 0:
            _set_state(_ES_CONTINUOUS)
