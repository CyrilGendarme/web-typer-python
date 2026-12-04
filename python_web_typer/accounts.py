"""
Several logins per platform ("account sets"), one of them selected.

config.ACCOUNTS[platform] = {label: {"login", "password", "own_account"}} and
config.ACTIVE_ACCOUNT[platform] = label. The selected entry is copied into
config.CREDENTIALS and config.OWN_ACCOUNTS, which every action reads, so the
actions don't need to know there are several. Records (followed accounts, likes,
24h caps) are kept per login: see store_key. The browser session of each login
is swapped in when its platform's tab opens (engagement.account_switch).

A platform without any entry gets one, DEFAULT, from its current credentials:
an existing setup keeps working unchanged.
"""

from typing import Dict, List, Optional

from . import config

__all__ = [
    "DEFAULT",
    "labels",
    "active",
    "entry",
    "ensure_defaults",
    "select",
    "add",
    "remove",
    "update",
    "store_key",
]

DEFAULT = "default"
_FIELDS = ("login", "password", "own_account")


def _platforms() -> List[str]:
    return list(config.CREDENTIALS)


def ensure_defaults() -> None:
    """Every platform has at least one entry and a selected one, copied to CREDENTIALS."""
    for platform in _platforms():
        entries: Dict[str, dict] = config.ACCOUNTS.setdefault(platform, {})
        if not entries:
            creds = config.CREDENTIALS.get(platform) or {}
            entries[DEFAULT] = {
                "login": creds.get("login", ""),
                "password": creds.get("password", ""),
                "own_account": config.OWN_ACCOUNTS.get(platform, ""),
            }
        if config.ACTIVE_ACCOUNT.get(platform) not in entries:
            config.ACTIVE_ACCOUNT[platform] = next(iter(entries))
        _apply(platform)


def _apply(platform: str) -> None:
    """Copies the selected entry where the actions read it."""
    current = entry(platform)
    config.CREDENTIALS[platform] = {"login": current.get("login", ""), "password": current.get("password", "")}
    config.OWN_ACCOUNTS[platform] = current.get("own_account", "")


def labels(platform: str) -> List[str]:
    return list(config.ACCOUNTS.get(platform) or {})


def active(platform: str) -> Optional[str]:
    """The selected label, None for a platform without logins (not in CREDENTIALS)."""
    return config.ACTIVE_ACCOUNT.get(platform)


def entry(platform: str) -> dict:
    return (config.ACCOUNTS.get(platform) or {}).get(active(platform) or "", {})


def select(platform: str, label: str) -> None:
    if label not in labels(platform):
        raise ValueError(f"[{platform}] no login named {label!r} (known: {', '.join(labels(platform))})")
    config.ACTIVE_ACCOUNT[platform] = label
    _apply(platform)


def add(platform: str, label: str) -> None:
    """A new, empty login, selected."""
    label = label.strip()
    if not label or "#" in label or ":" in label:
        raise ValueError("A login name can't be empty nor contain '#' or ':'")
    if label in labels(platform):
        raise ValueError(f"[{platform}] a login named {label!r} already exists")
    config.ACCOUNTS.setdefault(platform, {})[label] = {field: "" for field in _FIELDS}
    select(platform, label)


def remove(platform: str, label: str) -> None:
    """Removes a login (not the last one); the first remaining one is selected if it was."""
    entries = config.ACCOUNTS.get(platform) or {}
    if label not in entries:
        raise ValueError(f"[{platform}] no login named {label!r}")
    if len(entries) == 1:
        raise ValueError(f"[{platform}] the last login can't be removed (empty its fields instead)")
    del entries[label]
    if active(platform) == label:
        select(platform, next(iter(entries)))


def update(platform: str, field: str, value: str) -> None:
    """Edits a field of the selected login (and what the actions read)."""
    if field not in _FIELDS:
        raise ValueError(f"Unknown login field {field!r}")
    if active(platform) is None:
        ensure_defaults()
    config.ACCOUNTS[platform][active(platform)][field] = value
    _apply(platform)


def store_key(key: str) -> str:
    """
    Records key of the selected login: "instagram" or "instagram:likes" stay as
    they are for DEFAULT (existing records), become "instagram#artist" /
    "instagram#artist:likes" for another login.
    """
    platform, sep, rest = key.partition(":")
    label = active(platform)
    if label in (None, DEFAULT):
        return key
    return f"{platform}#{label}{sep}{rest}"
