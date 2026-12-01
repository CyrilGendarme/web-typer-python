"""
Exception-safe queue execution.

The submodule's `process_queue` peeks the head task, runs it, then pops the head.
If the task raises, it is never removed (infinite retry), and if another thread
inserts a task at the top meanwhile, the wrong task gets popped. Popping first
avoids both.
"""

import logging
from typing import Optional

from ..cancellation import (
    Cancelled,
    HoldTimeout,
    cancellable_sleep,
    is_cancel_requested,
    count_task_holds,
    is_held,
    release_actions,
)
from ..humanize import Number, draw
from submodules.python_task_queue_scheduler.task_queue.tasks_queue import (
    TasksQueue,
)

__all__ = ["run_next_task", "run_all_tasks"]

logger = logging.getLogger(__name__)


def run_next_task(task_queue: TasksQueue, action: bool = True) -> bool:
    """
    Pops and runs the next task. Returns False when the queue was empty.

    An `action` (a platform's run) has its CAPTCHAs counted, and a hold it leaves
    behind is dropped. Not so for the UI prompts of the priority queue: waiting for
    a CAPTCHA to be solved is precisely what they are for.
    """
    task = task_queue.get_next_task(remove=True)
    if task is None:
        return False

    func, *args = task
    if not callable(func):
        logger.warning("Skipping non-callable task %r", func)
        return True

    count_task_holds(action)
    try:
        func(*args)
    except HoldTimeout as e:
        logger.warning("Task %s abandoned: %s", getattr(func, "__name__", func), e)
    except Exception:
        # Stop requested (e.g. browser closed): the failure is a consequence, not a bug
        if is_cancel_requested():
            raise Cancelled()
        logger.exception("Task %s failed", getattr(func, "__name__", func))
    finally:
        count_task_holds(False)
        # A check met by this task (often on its own platform's tab) mustn't hold the
        # next one: the DOM observer holds again if it still shows where that one goes
        if action and is_held() and not is_cancel_requested():
            logger.info("Dropping the hold left by the finished task")
            release_actions()
    return True


def _pause(seconds: Number) -> None:
    """
    Pause between tasks. Doesn't wait for a CAPTCHA hold: the browser still shows
    the last task's tab, the next task waits at its own steps if the check is on its.
    """
    cancellable_sleep(draw(seconds), held=False)


def run_all_tasks(
    task_queue: TasksQueue,
    priority_queue: Optional[TasksQueue] = None,
    pause_between_tasks: Number = 0,
) -> None:
    """
    Runs `task_queue` until empty. Before each task, `priority_queue` (e.g. UI
    prompts raised by the DOM observer) is fully drained.
    """
    while True:
        _pause(0)  # raises Cancelled once a stop was requested
        if priority_queue is not None:
            while run_next_task(priority_queue, action=False):
                pass
        if not run_next_task(task_queue):
            return
        if pause_between_tasks:
            _pause(pause_between_tasks)
