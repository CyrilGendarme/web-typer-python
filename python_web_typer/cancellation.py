"""
Cooperative cancellation of running actions (the GUI "Stop" button).

Every pause of the actions goes through `cancellable_sleep`, which raises
`Cancelled` as soon as a cancel is requested, even in the middle of a long wait.

It is also where actions are held while the operator solves a CAPTCHA
(`hold_actions` / `release_actions`, driven by the DOM observer): the action
goes on with its next step once released.
"""

import logging
import threading
import time
from typing import Callable, Optional

__all__ = [
    "Cancelled",
    "HoldTimeout",
    "request_cancel",
    "reset_cancel",
    "is_cancel_requested",
    "hold_actions",
    "release_actions",
    "is_held",
    "count_task_holds",
    "set_location_probe",
    "wait_if_held",
    "cancellable_sleep",
]

logger = logging.getLogger(__name__)

_cancel = threading.Event()
_released = threading.Event()
_released.set()
# Set when what holds the actions can't be solved by anyone: they stop at once
_unsolvable: Optional[str] = None
# Holds met by the running task (count_task_holds), None outside tasks
_task_holds: Optional[int] = None
# Where the hold was met (a browser tab), and how to tell where the actions are now:
# a hold met on another tab than the one the action works in doesn't concern it
_hold_where: Optional[str] = None
_where_now: Optional[Callable[[], Optional[str]]] = None
# Reminder in the logs while an action stays held
_HOLD_REMINDER_EVERY = 60


class Cancelled(BaseException):
    """
    Raised inside an action after `request_cancel()`.

    A BaseException (like KeyboardInterrupt) so the `except Exception` safety
    nets of the task runner don't swallow it and carry on with the next task.
    """


class HoldTimeout(Exception):
    """
    A CAPTCHA / verification wasn't solved within config.HUMAN_CHECK_HOLD_TIMEOUT
    (or is an automatic check that never lets the browser through, or a block
    nobody can solve). Ends the current action; the next one (other platform) runs.
    """


def request_cancel() -> None:
    _cancel.set()


def reset_cancel() -> None:
    global _unsolvable
    _cancel.clear()
    _unsolvable = None
    _released.set()


def is_cancel_requested() -> bool:
    return _cancel.is_set()


def set_location_probe(probe: Optional[Callable[[], Optional[str]]]) -> None:
    """`probe()` tells where the actions work now (the driver's tab), None to forget it."""
    global _where_now
    _where_now = probe


def _elsewhere() -> bool:
    """True if the hold was met on another tab than the one the actions work in now."""
    if _hold_where is None or _where_now is None:
        return False
    try:
        return _where_now() not in (None, _hold_where)
    except Exception:  # browser gone: nothing to compare, the hold stands
        return False


def hold_actions(reason: str, unsolvable: bool = False, where: Optional[str] = None) -> None:
    """
    Running actions stop at their next pause until `release_actions()`. If what holds
    them is `unsolvable` (the browser itself is blocked), they end with HoldTimeout
    right away instead of waiting for the operator.
    """
    global _unsolvable, _task_holds, _hold_where
    if _released.is_set():
        _hold_where = where
        if _task_holds is not None:
            _task_holds += 1
        if unsolvable:
            logger.error("Blocked: %s. Nothing to solve in the browser, the action is abandoned", reason)
        else:
            logger.warning("Holding: %s. Solve it in the browser, the action goes on afterwards", reason)
    if unsolvable:
        _unsolvable = reason
    _released.clear()


def release_actions() -> None:
    global _unsolvable
    if not _released.is_set():
        logger.info("Released, resuming")
    _unsolvable = None
    _released.set()


def count_task_holds(counting: bool) -> None:
    """Starts (from 0) or stops counting the holds of a task, for HUMAN_CHECK_MAX_PER_TASK."""
    global _task_holds
    _task_holds = 0 if counting else None


def _too_many_holds() -> Optional[str]:
    from .config import HUMAN_CHECK_MAX_PER_TASK

    if _task_holds is not None and _task_holds >= HUMAN_CHECK_MAX_PER_TASK:
        return f"{_task_holds} CAPTCHAs / verifications in this action, the site keeps checking the browser"
    return None


def is_held() -> bool:
    return not _released.is_set()


def wait_if_held() -> float:
    """
    Blocks while actions are held. Returns the seconds spent held.

    Raises:
        Cancelled: stop requested meanwhile.
        HoldTimeout: still held after config.HUMAN_CHECK_HOLD_TIMEOUT, held by
            something unsolvable, or held for the HUMAN_CHECK_MAX_PER_TASK-th time
            in the running task. The hold is released, so the next action isn't
            caught by the same check.
    """
    global _unsolvable
    if _released.is_set():
        return 0.0
    if _elsewhere():
        # Met on the tab of the action before (a block left on SoundCloud's tab must
        # not stop Kick's): the observer holds again if it shows on this one
        logger.info("Hold met on another tab, not this action's: dropped")
        release_actions()
        return 0.0
    too_many = _too_many_holds()
    if too_many:
        _released.set()
        raise HoldTimeout(too_many)
    from .config import HUMAN_CHECK_HOLD_TIMEOUT  # config is heavier, only needed here

    start = time.monotonic()
    reminder = start + _HOLD_REMINDER_EVERY
    while not _released.wait(0.5):
        if _cancel.is_set():
            raise Cancelled()
        if _elsewhere():
            logger.info("Hold met on another tab, not this action's: dropped")
            release_actions()
            break
        if _unsolvable is not None:
            reason, _unsolvable = _unsolvable, None
            _released.set()
            raise HoldTimeout(f"blocked, nothing to solve: {reason}")
        now = time.monotonic()
        if now - start >= HUMAN_CHECK_HOLD_TIMEOUT:
            _released.set()
            raise HoldTimeout(f"CAPTCHA / verification not solved within {HUMAN_CHECK_HOLD_TIMEOUT}s")
        if now >= reminder:
            logger.info("Still waiting for the CAPTCHA / verification to be solved in the browser")
            reminder = now + _HOLD_REMINDER_EVERY
    return time.monotonic() - start


def cancellable_sleep(seconds: float, held: bool = True) -> None:
    """
    Sleeps `seconds`, then waits while actions are held (unless `held` is False:
    between two tasks, where the check may sit on a tab the next one won't use).
    """
    if _cancel.wait(max(0.0, seconds)):
        raise Cancelled()
    if held:
        wait_if_held()
