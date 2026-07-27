"""Ctrl+K palette: jump to any conversation, level 1 → level 2 in one keystroke.

Matches on the whole path — the space name and the channel name together — so
"dev gen" finds "devs › #general" and "hel" finds "Héloïse". Everything comes
from the service cache; the palette never touches the network. Enter opens the
result, which moves both sidebar levels and loads the conversation.
"""

from __future__ import annotations

import unicodedata

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Label, ListItem, ListView

from ..models import ChannelItem

MAX_RESULTS = 40


def _fold(s: str) -> str:
    """Case- and accent-insensitive form — 'helo' must find 'Héloïse'."""
    decomposed = unicodedata.normalize("NFD", s.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def space_name(channel: ChannelItem) -> str:
    return channel.guild_name or "Perso"


def match_score(query: str, channel: ChannelItem) -> int | None:
    """Lower is better; None means no match. An empty query matches
    everything (the recent view, like Discord's own quick switcher)."""
    q = _fold(query).strip()
    if not q:
        return 0
    name = _fold(channel.name)
    space = _fold(space_name(channel))
    if name.startswith(q):
        return 0
    words = name.split()
    tokens = q.split()
    if tokens and all(any(w.startswith(t) for w in words) for t in tokens):
        return 1
    # Tokens may straddle the path: "srv gen" = space "srv" + channel "gen".
    path_words = space.split() + words
    if tokens and all(any(w.startswith(t) for w in path_words) for t in tokens):
        return 2
    if q in name:
        return 3
    if q in space:
        return 4
    return None


class SearchResult(ListItem):
    def __init__(self, label: Label, channel: ChannelItem) -> None:
        super().__init__(label)
        self.channel = channel


class ChannelSearchScreen(ModalScreen["ChannelItem | None"]):
    """Returns the chosen ChannelItem, or None if dismissed."""

    BINDINGS = [
        Binding("escape", "cancel", "Close", show=False),
        Binding("down", "move(1)", "Down", show=False),
        Binding("up", "move(-1)", "Up", show=False),
    ]

    def __init__(self, channels: list[ChannelItem]) -> None:
        super().__init__()
        self._channels = channels
        self._results: list[ChannelItem] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="search-box"):
            yield Input(
                placeholder="Jump to a DM, group or channel…", id="search-input"
            )
            yield ListView(id="search-results")

    def on_mount(self) -> None:
        self.query_one("#search-input", Input).focus()
        self._refresh_results("")

    def _ranked(self, query: str) -> list[ChannelItem]:
        scored: list[tuple[int, int, ChannelItem]] = []
        for order, channel in enumerate(self._channels):
            score = match_score(query, channel)
            if score is not None:
                scored.append((score, order, channel))
        scored.sort(key=lambda s: (s[0], s[1]))
        return [channel for _, _, channel in scored[:MAX_RESULTS]]

    def _refresh_results(self, query: str) -> None:
        self._results = self._ranked(query)
        results = self.query_one("#search-results", ListView)
        results.clear()
        for channel in self._results:
            text = Text.assemble(
                (space_name(channel), "dim"),
                ("  ›  ", "dim"),
                (channel.label, "bold"),
            )
            if channel.mentions:
                text.append(f"  ({channel.mentions})", style="bold red")
            elif channel.unread:
                text.append("  •", style="bold yellow")
            results.append(SearchResult(Label(text), channel))
        if self._results:
            results.index = 0

    def on_input_changed(self, event: Input.Changed) -> None:
        self._refresh_results(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        results = self.query_one("#search-results", ListView)
        index = results.index if results.index is not None else 0
        if 0 <= index < len(self._results):
            self.dismiss(self._results[index])
        else:
            self.dismiss(None)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, SearchResult):
            self.dismiss(event.item.channel)

    def action_move(self, delta: int) -> None:
        results = self.query_one("#search-results", ListView)
        if not self._results:
            return
        index = results.index if results.index is not None else 0
        results.index = max(0, min(len(self._results) - 1, index + delta))

    def action_cancel(self) -> None:
        # Two-stage Esc: clear the query first, close the palette on the second.
        box = self.query_one("#search-input", Input)
        if box.value:
            box.value = ""
        else:
            self.dismiss(None)
