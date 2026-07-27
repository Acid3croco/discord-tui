"""First-run onboarding: consent, then the token.

Two steps, one input. The first screen is not decoration — a user token in a
third-party client violates Discord's ToS and can get the account disabled, so
the user must read that and type "yes" before dstui will even ask for a token.

Discord errors are state transitions here, never crashes: a rejected token
re-prompts with the reason.
"""

from __future__ import annotations

import discord
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import Screen
from textual.widgets import Footer, Input, Static

from ..paths import save_token, token_file

CONSENT_TEXT = """\
dstui — Discord in your terminal, keyboard only.

READ THIS FIRST.

Discord has no official API for user accounts. dstui logs in with your
personal account token, exactly like the third-party clients discordo and
endcord do. That means:

  • Using a third-party client VIOLATES Discord's Terms of Service.
  • Discord can disable your account for it. This has happened to users
    of other terminal clients. The risk is real and it is yours.
  • dstui keeps its traffic deliberately quiet (no member scraping, no
    polling, no automation, history only when you open a channel) — that
    lowers the exposure, it does not remove it.
  • Never use dstui on an account you cannot afford to lose.

Your token is stored only on this machine, owner-readable only, at
{token_path}
It grants full access to your account with no password or 2FA prompt.
Never share it, never commit it, never paste it anywhere else.

Type  yes  and press Enter to accept the risk, or Ctrl+Q to quit."""

TOKEN_TEXT = """\
Paste your Discord user token.

To find it in the official desktop or web client:

  1. Press Ctrl+Shift+I to open DevTools, then open the Network tab
  2. Send a message anywhere (or press F5 to reload)
  3. Click any request to discord.com/api and look at Request Headers
  4. Copy the value of the "authorization" header — that's your token

The input is masked. Nothing is stored until Discord accepts the token."""


class OnboardingScreen(Screen):
    BINDINGS = [Binding("escape", "back", "Back")]

    def __init__(self, start_at: str = "consent", error: str = "") -> None:
        super().__init__()
        self._step = start_at
        self._initial_error = error
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="onboarding"):
            yield Static("dstui setup", id="ob-title")
            yield Static("", id="ob-body")
            yield Input(id="ob-input")
            yield Static("", id="ob-status")
        yield Footer()

    def on_mount(self) -> None:
        self._show_step(self._step, error=self._initial_error)

    def _show_step(self, step: str, error: str = "", status: str = "") -> None:
        self._step = step
        if step == "consent":
            body = CONSENT_TEXT.format(token_path=token_file())
            placeholder, password = "yes", False
        else:
            body = TOKEN_TEXT
            placeholder, password = "token", True
        self.query_one("#ob-body", Static).update(Text(body))
        box = self.query_one("#ob-input", Input)
        box.value = ""
        box.placeholder = placeholder
        box.password = password
        box.disabled = False
        box.focus()
        self._set_status(error or status, is_error=bool(error))

    def _set_status(self, text: str, is_error: bool = False) -> None:
        status = self.query_one("#ob-status", Static)
        # Plain Text: exception messages must never be parsed as markup.
        status.update(Text(text))
        status.set_class(is_error, "error")

    def _set_busy(self, busy: bool, status: str = "") -> None:
        self._busy = busy
        self.query_one("#ob-input", Input).disabled = busy
        if status:
            self._set_status(status)

    def action_back(self) -> None:
        if not self._busy and self._step == "token":
            self._show_step("consent")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self._busy:
            return
        self.run_worker(self._advance(event.value), exclusive=True)

    async def _advance(self, value: str) -> None:
        if self._step == "consent":
            if value.strip().casefold() not in ("yes", "y", "oui"):
                self._set_status(
                    'Type "yes" to confirm you accept the risk.', is_error=True
                )
                return
            self._show_step("token")
            return
        await self._try_login(value.strip().strip('"'))

    async def _try_login(self, token: str) -> None:
        if not token:
            self._set_status("Paste a token first.", is_error=True)
            return
        self._set_busy(True, "Connecting to Discord…")
        try:
            await self.app.service.connect(token)
        except discord.LoginFailure:
            self._set_busy(False)
            self._show_step(
                "token",
                error="Discord rejected that token. Copy it again — it changes "
                "whenever you log out or change your password.",
            )
            return
        except Exception as exc:
            self._set_busy(False)
            self._show_step("token", error=f"Could not connect: {exc}")
            return
        # Saved only now: Discord has actually accepted the token.
        save_token(token)
        self._set_busy(False)
        self._finish()

    def _finish(self) -> None:
        from .chat import ChatScreen

        self.app.switch_screen(ChatScreen())
