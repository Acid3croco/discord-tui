"""Application entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
from logging.handlers import RotatingFileHandler

import discord
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Static

from .paths import delete_token, load_token, log_file
from .screens.chat import ChatScreen
from .screens.onboarding import OnboardingScreen
from .service import AlreadyRunningError, DiscordService


class DsTuiApp(App):
    TITLE = "dstui"
    CSS_PATH = "dstui.tcss"
    BINDINGS = [Binding("ctrl+q", "quit", "Quit", priority=True)]

    def __init__(self) -> None:
        super().__init__()
        self.service = DiscordService()

    def compose(self) -> ComposeResult:
        yield Static("Connecting to Discord…", id="boot")

    def on_mount(self) -> None:
        # Textual installs asyncio's eager task factory (Python 3.12+) on real
        # terminal drivers. Eager tasks run inline at create_task, before the
        # creator has finished its own setup — an ordering assumption neither
        # aiohttp's connector nor the gateway keep-alive make. Reverting to the
        # standard (lazy) factory is the same fix tgtui needed for Telethon;
        # eager tasks are only a Textual performance optimization.
        asyncio.get_running_loop().set_task_factory(None)
        self.run_worker(self._startup(), exclusive=True)

    async def _startup(self) -> None:
        token = load_token()
        if token is None:
            self.push_screen(OnboardingScreen())
            return
        try:
            await self.service.connect(token)
        except AlreadyRunningError:
            self.exit(
                return_code=1,
                message="dstui is already running in another terminal.",
            )
            return
        except discord.LoginFailure:
            delete_token()  # revoked or rotated — start over rather than loop
            self.push_screen(
                OnboardingScreen(
                    start_at="token",
                    error="Your saved token is no longer valid — paste a new one.",
                )
            )
            return
        except Exception as exc:
            self.push_screen(
                OnboardingScreen(start_at="token", error=f"Could not connect: {exc}")
            )
            return
        self.push_screen(ChatScreen())

    async def action_quit(self) -> None:
        await self.service.disconnect()
        self.exit()


def _setup_logging(debug: bool) -> None:
    """File logging only — the terminal belongs to the TUI."""
    handler = RotatingFileHandler(log_file(), maxBytes=1_000_000, backupCount=1)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    )
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    # discord.py-self logs the Authorization header at DEBUG; the token is the
    # account, so its HTTP logger never goes below INFO whatever we're debugging.
    logging.getLogger("discord.http").setLevel(logging.INFO)
    logging.getLogger("discord.gateway").setLevel(logging.INFO)
    logging.getLogger(__package__).info(
        "dstui starting (debug=%s), log file: %s", debug, log_file()
    )


async def _amain() -> None:
    app = DsTuiApp()
    try:
        await app.run_async()
    finally:
        # Guaranteed teardown on every exit path (worker crash, SIGTERM, …),
        # not just the ctrl+q action.
        await app.service.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="dstui", description="Discord in your terminal, keyboard only."
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help=f"verbose logging to {log_file()}",
    )
    parser.add_argument(
        "--logout",
        action="store_true",
        help="forget the stored token and exit",
    )
    args = parser.parse_args()
    if args.logout:
        delete_token()
        print("Token deleted. Run dstui again to log in.")
        return
    _setup_logging(debug=args.debug)
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
