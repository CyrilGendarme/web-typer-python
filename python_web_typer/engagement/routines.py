"""
Routines: named lists of steps run one after the other with a single click
(GUI "Routines" tab) or command (python main.py routine NAME).

config.ROUTINES = {name: [step, ...]}, a step being
    {"action": "like", "platforms": ["instagram", "youtube"], "login": "artist"}
"login" is optional: the step's platforms use that login (python_web_typer.accounts)
for this step only, the selection is put back afterwards.

Each platform of a step is its own task (CAPTCHA limits, errors and leftover holds
stay per platform, as for the other commands); chat runs its platforms together.
"""

import logging
from typing import Callable, Dict, List, Optional, Tuple

from .. import accounts
from .platforms import PLATFORMS

__all__ = ["ACTIONS", "action_platforms", "describe_step", "validate_routine", "routine_tasks"]

logger = logging.getLogger(__name__)

# Action names, in the order offered
ACTIONS = ("follow", "unfollow", "like", "like-comments", "review-comments", "own-posts", "chat")


def action_platforms(action: str) -> List[str]:
    """Platforms where `action` is supported (and configured, for chat)."""
    from . import (
        chat_platforms,
        comment_like_platforms,
        like_platforms,
        own_posts_platforms,
        review_comment_platforms,
    )

    return {
        "follow": lambda: list(PLATFORMS),
        "unfollow": lambda: [n for n, s in PLATFORMS.items() if s.unfollow],
        "like": like_platforms,
        "like-comments": comment_like_platforms,
        "review-comments": review_comment_platforms,
        "own-posts": own_posts_platforms,
        "chat": chat_platforms,
    }[action]()


def describe_step(step: dict) -> str:
    login = f"  [login: {step['login']}]" if step.get("login") else ""
    return f"{step.get('action', '?')}: {', '.join(step.get('platforms') or ['(no platform)'])}{login}"


def validate_routine(steps: List[dict]) -> List[str]:
    """Problems that would stop steps (unknown action, unsupported platform, unknown login)."""
    problems = []
    for number, step in enumerate(steps, 1):
        action = step.get("action")
        if action not in ACTIONS:
            problems.append(f"step {number}: unknown action {action!r}")
            continue
        if not step.get("platforms"):
            problems.append(f"step {number} ({action}): no platform")
        supported = action_platforms(action)
        for platform in step.get("platforms") or ():
            if platform not in supported:
                problems.append(f"step {number}: {action} isn't available on {platform}")
            elif step.get("login") and step["login"] not in accounts.labels(platform):
                problems.append(f"step {number}: {platform} has no login named {step['login']!r}")
    return problems


def _with_login(platforms: List[str], login: Optional[str], run: Callable[[], object]) -> object:
    """Runs with `login` selected on `platforms`, then puts the previous selection back."""
    if not login:
        return run()
    previous = {p: accounts.active(p) for p in platforms}
    for platform in platforms:
        accounts.select(platform, login)
    try:
        return run()
    finally:
        for platform, label in previous.items():
            if label:
                accounts.select(platform, label)


def _step_task(action: str, platforms: List[str], login: Optional[str], driver, dry_run: bool, approve) -> object:
    from . import (
        auto_chat,
        auto_follow,
        auto_like,
        auto_like_comments,
        auto_own_posts,
        auto_review_comments,
        auto_unfollow,
    )

    def run():
        if action == "chat":
            return auto_chat(driver, platforms, dry_run)
        (platform,) = platforms
        logger.info("Routine step: %s on %s%s", action, platform, f" (login {login})" if login else "")
        if action == "follow":
            return auto_follow(driver, platform, dry_run)
        if action == "unfollow":
            return auto_unfollow(driver, platform, dry_run)
        if action == "like":
            return auto_like(driver, platform, dry_run)
        if action == "like-comments":
            return auto_like_comments(driver, platform, dry_run)
        if action == "own-posts":
            return auto_own_posts(driver, platform, dry_run)
        if action == "review-comments":
            if approve is None:
                logger.warning("[%s] review-comments skipped: nobody to approve the comments", platform)
                return 0
            return auto_review_comments(driver, platform, approve, dry_run)
        raise ValueError(f"Unknown action {action!r}")

    return _with_login(platforms, login, run)


def routine_tasks(steps: List[dict], driver, dry_run: bool, approve=None) -> List[Tuple]:
    """
    (callable, *args) tasks for runner.run_all_tasks: one per platform of each step,
    one for a chat step. `approve` serves review-comments (None: those steps skip).
    """
    tasks = []
    for step in steps:
        action, platforms, login = step.get("action"), list(step.get("platforms") or ()), step.get("login") or None
        if action == "chat":
            tasks.append((_step_task, action, platforms, login, driver, dry_run, approve))
        else:
            tasks += [(_step_task, action, [p], login, driver, dry_run, approve) for p in platforms]
    return tasks


class ListQueue:
    """The queue interface of runner.run_all_tasks over a plain list of tasks."""

    def __init__(self, tasks: List[Tuple]):
        self._tasks = list(tasks)

    def get_next_task(self, remove: bool = True):
        if not self._tasks:
            return None
        return self._tasks.pop(0) if remove else self._tasks[0]


__all__ += ["ListQueue"]


def run_routine(steps: List[dict], driver, dry_run: bool, approve=None, pause_between_tasks=0) -> Dict[str, int]:
    """Runs the steps in this thread (the GUI worker's); returns nothing useful but a summary."""
    from ..task_engine_extension.runner import run_all_tasks

    tasks = routine_tasks(steps, driver, dry_run, approve)
    logger.info("Routine: %d steps, %d tasks", len(steps), len(tasks))
    run_all_tasks(ListQueue(tasks), pause_between_tasks=pause_between_tasks)
    return {"steps": len(steps), "tasks": len(tasks)}


__all__ += ["run_routine"]
