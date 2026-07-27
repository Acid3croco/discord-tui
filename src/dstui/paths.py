"""Token and state storage.

The Discord token is THE account credential: whoever holds it has full account
access, no 2FA re-prompt, ever. It lives in an XDG data dir with owner-only
permissions from the moment of creation, never in the working directory, and
is never logged or echoed.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

from platformdirs import user_data_dir, user_state_dir

APP_NAME = "dstui"


def _private_dir(path: str) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    p.chmod(0o700)
    return p


def token_file() -> Path:
    return _private_dir(user_data_dir(APP_NAME)) / "token"


def lock_file() -> Path:
    return _private_dir(user_data_dir(APP_NAME)) / "dstui.lock"


def log_file() -> Path:
    return _private_dir(user_state_dir(APP_NAME)) / "dstui.log"


def load_token() -> str | None:
    f = token_file()
    try:
        token = f.read_text().strip()
    except (FileNotFoundError, OSError):
        return None
    with contextlib.suppress(OSError):
        f.chmod(0o600)  # repair permissions on pre-existing files
    return token or None


def save_token(token: str) -> None:
    """0600 from birth and atomic: a crash mid-write must never leave a
    world-readable or truncated credential file."""
    f = token_file()
    tmp = f.with_name(f.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(token + "\n")
    os.replace(tmp, f)


def delete_token() -> None:
    with contextlib.suppress(OSError):
        token_file().unlink()
