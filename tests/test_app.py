"""Smoke tests: onboarding gate, two-level sidebar, chat behavior, palette.

Everything runs offline: onboarding through the real DsTuiApp with isolated
XDG dirs, chat behavior against a FakeService stub. ChatScreen calls service
methods unconditionally, so FakeService must grow whenever the service does.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest
from rich.text import Text
from textual.app import App
from textual.widgets import Input, Static

from dstui.app import DsTuiApp
from dstui.models import (
    DM,
    DOWN,
    GROUP,
    LOST,
    TEXT,
    UP,
    ChannelItem,
    GuildItem,
    MessageItem,
)
from dstui.paths import load_token, save_token, token_file
from dstui.screens import chat as chat_module
from dstui.screens.chat import (
    QUOTE_UNAVAILABLE,
    ChannelList,
    ChatScreen,
    Composer,
    MessagePane,
    Row,
    SpaceList,
    _append_body,
)
from dstui.screens.onboarding import OnboardingScreen
from dstui.screens.search import ChannelSearchScreen, match_score
from dstui.service import DiscordService, plain_emotes


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


# -- Onboarding ---------------------------------------------------------------


async def test_fresh_start_shows_the_consent_gate():
    app = DsTuiApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, OnboardingScreen)
        body = str(app.screen.query_one("#ob-body", Static).render())
        assert "Terms of Service" in body


async def test_consent_requires_yes():
    app = DsTuiApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")  # empty answer
        await pilot.pause()
        assert app.screen._step == "consent"
        for ch in "nope":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen._step == "consent"


async def test_consent_yes_advances_to_masked_token_step():
    app = DsTuiApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        for ch in "yes":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen._step == "token"
        assert app.screen.query_one("#ob-input", Input).password is True
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen._step == "consent"


def test_token_is_stored_private_and_roundtrips():
    save_token("abc.def.ghi")
    assert load_token() == "abc.def.ghi"
    assert token_file().stat().st_mode & 0o777 == 0o600


# -- Chat screen harness ------------------------------------------------------


DMS = [
    ChannelItem(id=11, kind=DM, name="Alice", last_message="hi", last_message_id=100),
    ChannelItem(id=12, kind=GROUP, name="Weekend crew", last_message_id=90),
]
GUILD_CHANNELS = {
    1000: [
        ChannelItem(id=21, kind=TEXT, name="general", guild_id=1000, guild_name="Devs"),
        ChannelItem(
            id=22,
            kind=TEXT,
            name="announcements",
            guild_id=1000,
            guild_name="Devs",
            can_send=False,
        ),
    ],
    2000: [
        ChannelItem(id=31, kind=TEXT, name="lounge", guild_id=2000, guild_name="Zoo"),
    ],
}


class FakeService:
    """Stands in for DiscordService so ChatScreen is testable offline."""

    def __init__(self):
        self.on_message = None
        self.on_edit = None
        self.on_delete = None
        self.on_typing = None
        self.on_dirs_changed = None
        self.on_connection = None
        self.acked: list[int] = []
        self.sent: list[tuple[int, str, int | None]] = []
        self.edited: list[tuple[int, int, str]] = []
        # A conversation to page through, when a test wants one. None keeps
        # the two-message default the older tests are written against.
        self.history: list[MessageItem] | None = None
        # Every page this service was asked for, so a test can prove that one
        # scroll gesture cost exactly one request.
        self.pages: list[tuple] = []

    def list_dms(self):
        return [ChannelItem(**vars(c)) for c in DMS]

    def list_guilds(self):
        return [GuildItem(id=1000, name="Devs"), GuildItem(id=2000, name="Zoo")]

    def list_guild_channels(self, guild_id):
        return [ChannelItem(**vars(c)) for c in GUILD_CHANNELS.get(guild_id, [])]

    def all_channels(self):
        items = self.list_dms()
        for guild in self.list_guilds():
            items.extend(self.list_guild_channels(guild.id))
        return items

    async def fetch_history(self, channel_id, limit=50, before_id=0, after_id=0):
        self.pages.append(("history", before_id, after_id))
        if self.history is not None:
            ordered = sorted(self.history, key=lambda m: m.id)
            if before_id:
                return [m for m in ordered if m.id < before_id][-limit:]
            if after_id:
                return [m for m in ordered if m.id > after_id][:limit]
            return ordered[-limit:]
        if before_id == 0:
            return [
                MessageItem(
                    id=100,
                    channel_id=channel_id,
                    sender="Alice",
                    text="hello",
                    date=None,
                )
            ]
        if before_id == 100:
            return [
                MessageItem(
                    id=99,
                    channel_id=channel_id,
                    sender="Alice",
                    text="older",
                    date=None,
                )
            ]
        return []

    async def fetch_around(self, channel_id, message_id, limit=51):
        self.pages.append(("around", message_id))
        ordered = sorted(self.history or [], key=lambda m: m.id)
        index = next((i for i, m in enumerate(ordered) if m.id == message_id), None)
        if index is None:
            return []
        half = limit // 2
        return ordered[max(0, index - half) : index + half + 1]

    async def send(self, channel_id, text, reply_to=None):
        self.sent.append((channel_id, text, reply_to))
        return MessageItem(
            id=200, channel_id=channel_id, sender="You", text=text, date=None, out=True
        )

    async def edit(self, channel_id, message_id, text):
        self.edited.append((channel_id, message_id, text))
        return MessageItem(
            id=message_id,
            channel_id=channel_id,
            sender="You",
            text=text,
            date=None,
            out=True,
            edited=True,
        )

    async def mark_read(self, channel_id):
        self.acked.append(channel_id)


def _chat_host():
    class Host(App):
        CSS_PATH = "../src/dstui/dstui.tcss"

        def __init__(self):
            super().__init__()
            self.service = FakeService()

        def on_mount(self):
            self.push_screen(ChatScreen())

    return Host()


def _selected(screen, message_id: int) -> bool:
    """Is the selection cursor on that message's own row?

    Not on the block: a reply's block also holds the quote it carries, which
    is a stop of its own, so the mark lands on one row inside the block.
    """
    return screen._msg_widgets[message_id].message_row.has_class("selected")


async def _open_first_dm(pilot):
    await pilot.pause()
    await pilot.press("enter")  # spaces: Perso -> focus channels
    await pilot.pause()
    await pilot.press("enter")  # channels: open the highlighted DM
    await pilot.pause()


# -- Two-level sidebar --------------------------------------------------------


async def test_sidebar_shows_perso_first_then_servers():
    app = _chat_host()
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert [s.name for s in screen.spaces] == ["Perso", "Devs", "Zoo"]
        # Level 2 starts on the personal space: DMs and group DMs.
        assert [c.name for c in screen.channels] == ["Alice", "Weekend crew"]


async def test_moving_in_level_one_repaints_level_two_without_opening():
    app = _chat_host()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("j")  # Perso -> Devs
        await pilot.pause()
        screen = app.screen
        assert [c.name for c in screen.channels] == ["general", "announcements"]
        assert screen.current_channel is None  # browsing opens nothing
        await pilot.press("j")  # -> Zoo
        await pilot.pause()
        assert [c.name for c in screen.channels] == ["lounge"]


async def test_both_levels_stay_visible():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        assert app.screen.query_one("#spaces", SpaceList).display
        assert app.screen.query_one("#channels", ChannelList).display


async def test_enter_on_a_server_focuses_its_channels():
    app = _chat_host()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("j")  # Devs
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.query_one("#channels", ChannelList).has_focus


async def test_opening_a_guild_channel_loads_history_and_acks():
    app = _chat_host()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("j")  # Devs
        await pilot.press("enter")  # focus channels
        await pilot.pause()
        await pilot.press("enter")  # open #general
        await pilot.pause()
        screen = app.screen
        assert screen.current_channel.id == 21
        assert 100 in screen._msg_widgets
        assert 21 in app.service.acked


async def test_read_only_channel_disables_the_composer():
    app = _chat_host()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("j")  # Devs
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("j")  # #announcements (can_send=False)
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.query_one("#composer").disabled is True


# -- Cursor visibility ---------------------------------------------------------
#
# Rebuilding a ListView is asynchronous: rows set before the mount lands are
# validated against the OLD children, so the index silently resolves to None
# and no row ever gets the highlight class. The list then looks like it has no
# cursor until the user presses a key. These tests assert the DOM, not just
# `screen.channels` — the earlier tests passed while the bug was live.


async def test_level_one_has_a_visible_cursor_on_arrival():
    app = _chat_host()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.pause()
        highlighted = app.screen.query_one("#spaces", SpaceList).highlighted_child
        assert highlighted is not None
        assert highlighted.space_id == 0  # Perso
        assert highlighted.highlighted is True


async def test_picking_a_server_leaves_a_visible_cursor_in_level_two():
    app = _chat_host()
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("j")  # Devs
        await pilot.press("enter")  # focus the channel list
        await pilot.pause()
        await pilot.pause()
        highlighted = app.screen.query_one("#channels", ChannelList).highlighted_child
        assert highlighted is not None, "no cursor until the user presses a key"
        assert highlighted.channel_id == 21  # #general, the first channel
        assert highlighted.highlighted is True


async def test_browsing_level_one_keeps_level_two_cursor_visible():
    app = _chat_host()
    async with app.run_test() as pilot:
        await pilot.pause()
        channel_list = app.screen.query_one("#channels", ChannelList)
        for key, first_channel in (("j", 21), ("j", 31), ("k", 21)):
            await pilot.press(key)
            await pilot.pause()
            await pilot.pause()
            assert channel_list.highlighted_child is not None
            assert channel_list.highlighted_child.channel_id == first_channel
            assert channel_list.highlighted_child.highlighted is True


async def test_ctrl_k_leaves_the_cursor_on_the_channel_it_opened():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        await pilot.press("ctrl+k")
        await pilot.pause()
        for ch in "lounge":
            await pilot.press(ch)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()
        spaces = app.screen.query_one("#spaces", SpaceList)
        channels = app.screen.query_one("#channels", ChannelList)
        assert spaces.highlighted_child.space_id == 2000
        assert spaces.highlighted_child.highlighted is True
        assert channels.highlighted_child is not None
        assert channels.highlighted_child.channel_id == 31
        assert channels.highlighted_child.highlighted is True
        # Left-arrow out of the composer must land on a visibly selected row.
        await pilot.press("left")
        await pilot.pause()
        assert channels.has_focus
        assert channels.highlighted_child.channel_id == 31
        assert channels.highlighted_child.highlighted is True


async def test_ctrl_k_within_the_same_space_moves_the_cursor():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)  # Perso › Alice
        await pilot.press("ctrl+k")
        await pilot.pause()
        for ch in "weekend":
            await pilot.press(ch)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()
        channels = app.screen.query_one("#channels", ChannelList)
        assert app.screen.current_channel.id == 12
        assert channels.highlighted_child.channel_id == 12
        assert channels.highlighted_child.highlighted is True


# -- Conversation behavior ----------------------------------------------------


async def test_left_in_empty_composer_goes_back_to_channels():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        assert app.screen.query_one("#composer").has_focus
        await pilot.press("left")
        await pilot.pause()
        assert app.screen.query_one("#channels", ChannelList).has_focus


async def test_left_with_text_stays_in_the_composer():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        for ch in "hi":
            await pilot.press(ch)
        await pilot.press("left")
        await pilot.pause()
        assert app.screen.query_one("#composer").has_focus


async def test_escape_walks_outward_composer_channels_spaces():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen.query_one("#channels", ChannelList).has_focus
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen.query_one("#spaces", SpaceList).has_focus


async def test_sending_appends_the_message():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        for ch in "yo":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.service.sent == [(11, "yo", None)]
        assert 200 in app.screen._msg_widgets


async def test_pgup_at_the_top_backfills_older_messages():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        screen = app.screen
        assert set(screen._msg_items) == {100}
        await pilot.press("pageup")  # already at the top: asks for older
        await pilot.pause()
        await pilot.pause()
        assert set(screen._msg_items) == {99, 100}
        # A second request finds nothing older and marks the channel exhausted.
        await pilot.press("pageup")
        await pilot.pause()
        await pilot.pause()
        assert 11 in screen._history_exhausted


async def test_incoming_message_in_another_channel_marks_it_unread():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        screen = app.screen
        app.service.on_message(
            MessageItem(id=300, channel_id=12, sender="Zoe", text="ping", date=None)
        )
        await pilot.pause()
        assert screen._find_channel(12).unread is True
        assert 300 not in screen._msg_widgets  # not the open conversation


async def test_incoming_message_in_the_open_channel_renders_and_acks():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        app.service.on_message(
            MessageItem(id=301, channel_id=11, sender="Alice", text="yo", date=None)
        )
        await pilot.pause()
        assert 301 in app.screen._msg_widgets
        assert app.service.acked.count(11) >= 2


async def test_deleted_message_disappears():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        app.service.on_delete(11, 100)
        await pilot.pause()
        assert 100 not in app.screen._msg_widgets


async def test_typing_hint_shows_then_clears_on_message():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        app.service.on_typing(11, "Alice")
        await pilot.pause()
        activity = str(app.screen.query_one("#activity", Static).render())
        assert "Alice is typing" in activity
        app.service.on_message(
            MessageItem(id=302, channel_id=11, sender="Alice", text="hey", date=None)
        )
        await pilot.pause()
        assert str(app.screen.query_one("#activity", Static).render()) == ""


# -- Connection state ---------------------------------------------------------


async def test_brief_disconnect_does_not_flash_the_banner():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        app.screen.RECONNECT_GRACE = 0.2
        app.service.on_connection(DOWN, "")
        await pilot.pause()
        banner = app.screen.query_one("#connection-banner", Static)
        assert banner.has_class("hidden")  # still within the grace period
        app.service.on_connection(UP, "")
        await pilot.pause(0.3)
        assert banner.has_class("hidden")


async def test_lingering_disconnect_warns_then_clears_on_resume():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        app.screen.RECONNECT_GRACE = 0.05
        app.service.on_connection(DOWN, "")
        await pilot.pause(0.2)
        banner = app.screen.query_one("#connection-banner", Static)
        assert not banner.has_class("hidden")
        assert "Reconnecting" in str(banner.render())
        assert not banner.has_class("fatal")
        app.service.on_connection(UP, "")
        await pilot.pause()
        assert banner.has_class("hidden")


async def test_lost_gateway_shows_a_fatal_banner_with_the_reason():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        app.service.on_connection(LOST, "ConnectionClosed: 4004")
        await pilot.pause()
        banner = app.screen.query_one("#connection-banner", Static)
        assert not banner.has_class("hidden")
        assert banner.has_class("fatal")
        assert "4004" in str(banner.render())


async def test_dead_gateway_task_reports_lost_once():
    """The service watches its own gateway task, so a token revoked while
    dstui runs surfaces in the UI instead of only in the log file."""
    service = DiscordService()
    seen: list[tuple[str, str]] = []
    service.on_connection = lambda state, reason: seen.append((state, reason))

    async def dying_gateway():
        raise ConnectionResetError("session invalidated")

    task = asyncio.ensure_future(dying_gateway())
    task.add_done_callback(service._gateway_ended)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert len(seen) == 1
    state, reason = seen[0]
    assert state == LOST
    assert "session invalidated" in reason


async def test_our_own_shutdown_is_not_reported_as_a_failure():
    service = DiscordService()
    seen: list[tuple[str, str]] = []
    service.on_connection = lambda state, reason: seen.append((state, reason))
    service._closing = True

    async def dying_gateway():
        raise ConnectionResetError("closed by us")

    task = asyncio.ensure_future(dying_gateway())
    task.add_done_callback(service._gateway_ended)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.exception()  # mark retrieved

    assert seen == []


async def test_message_header_and_body_live_in_separate_widgets():
    """Textual's double-click selects the whole widget it lands on, so the
    sender line must not share a widget with the message text — otherwise
    grabbing the text always drags the pseudo and timestamp along."""
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        block = app.screen._msg_widgets[100]
        header = str(block.query_one(".msg-header", Static).render())
        body = str(block.query_one(".msg-body", Static).render())
        assert "Alice" in header
        assert body.strip() == "hello"
        assert "Alice" not in body


# -- Composer editing ----------------------------------------------------------


async def test_word_delete_keys_delete_the_word_behind_the_cursor():
    """Textual binds ctrl+backspace and alt+backspace to delete_right_word —
    forward, the opposite of every other editor. Most terminals never deliver
    these keys distinctly, but the ones that do must not eat the word ahead."""
    for key in ("ctrl+backspace", "alt+backspace", "ctrl+w"):
        app = _chat_host()
        async with app.run_test() as pilot:
            await _open_first_dm(pilot)
            composer = app.screen.query_one("#composer", Composer)
            composer.text = "alpha beta gamma"
            composer.move_cursor(composer.document.end)
            await pilot.press(key)
            await pilot.pause()
            assert composer.text == "alpha beta ", f"{key} deleted the wrong side"


async def test_a_half_typed_message_survives_a_trip_to_the_sidebar():
    """Textual selects the whole value on focus, so coming back to a composer
    holding text would arm the next keystroke to wipe it."""
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        for ch in "salut":
            await pilot.press(ch)
        composer = app.screen.query_one("#composer", Composer)
        assert composer.text == "salut"
        await pilot.press("escape")  # to the channel list
        await pilot.pause()
        assert app.screen.query_one("#channels", ChannelList).has_focus
        await pilot.press("enter")  # reopen the same conversation
        await pilot.pause()
        assert composer.has_focus
        await pilot.press("!")
        await pilot.pause()
        assert composer.text == "salut!", "focus wiped the half-typed message"


# -- Replying to a message -----------------------------------------------------


async def _open_dm_with_three_messages(app, pilot):
    """History yields one message; two live ones make a selection worth
    walking."""
    await _open_first_dm(pilot)
    for message_id, text in ((301, "two"), (302, "three")):
        app.service.on_message(
            MessageItem(
                id=message_id, channel_id=11, sender="Alice", text=text, date=None
            )
        )
    await pilot.pause()


async def _open_dm_with_a_message_of_ours(app, pilot):
    """Alice's message (100) from history, then one of ours (303) on top —
    the only kind Left can rewrite."""
    await _open_first_dm(pilot)
    app.service.on_message(
        MessageItem(
            id=303, channel_id=11, sender="You", text="my typo", date=None, out=True
        )
    )
    await pilot.pause()


async def test_up_in_an_empty_composer_selects_the_newest_message():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_three_messages(app, pilot)
        await pilot.press("up")
        await pilot.pause()
        screen = app.screen
        assert screen._selected_id == 302
        assert _selected(screen, 302)
        assert screen.query_one("#messages", MessagePane).has_focus


async def test_up_with_text_in_the_composer_still_belongs_to_the_input():
    """Selection mode is what an empty composer does with Up. With text in it,
    Up is the composer's business and must stay that way."""
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_three_messages(app, pilot)
        for ch in "hi":
            await pilot.press(ch)
        await pilot.press("up")
        await pilot.pause()
        assert app.screen._selected_id is None
        assert app.screen.query_one("#composer", Composer).has_focus


async def test_up_and_down_walk_the_selection_and_stop_at_the_ends():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_three_messages(app, pilot)
        screen = app.screen
        await pilot.press("up")  # into selection mode, on the newest
        await pilot.pause()
        for expected in (301, 100, 100):  # the oldest is a wall, not a wrap
            await pilot.press("up")
            await pilot.pause()
            assert screen._selected_id == expected
        for expected in (301, 302, 302):
            await pilot.press("down")
            await pilot.pause()
            assert screen._selected_id == expected
        assert _selected(screen, 302)
        assert not _selected(screen, 100)


async def test_the_pane_scrolls_to_keep_the_selection_visible():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        for message_id in range(400, 440):
            app.service.on_message(
                MessageItem(
                    id=message_id,
                    channel_id=11,
                    sender="Alice",
                    text=f"message {message_id}",
                    date=None,
                )
            )
        await pilot.pause()
        pane = app.screen.query_one("#messages", MessagePane)
        assert pane.scroll_y > 0, "the conversation must overflow the pane"
        at_newest = pane.scroll_y
        await pilot.press("up")
        await pilot.pause()
        for _ in range(20):
            await pilot.press("up")
        await pilot.pause()
        assert pane.scroll_y < at_newest, "the selection walked out of view"


async def test_right_arms_the_reply_and_hands_focus_back_to_the_composer():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_three_messages(app, pilot)
        screen = app.screen
        await pilot.press("up")
        await pilot.pause()
        await pilot.press("up")  # the middle message
        await pilot.pause()
        await pilot.press("right")
        await pilot.pause()
        composer = screen.query_one("#composer", Composer)
        assert composer.has_focus
        assert composer.reply_to == 301
        assert screen._msg_widgets[301].has_class("replying")
        # The selection cursor is gone; only the reply border is left.
        assert screen._selected_id is None
        assert not _selected(screen, 301)


async def test_enter_sends_against_the_armed_message_then_disarms():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_three_messages(app, pilot)
        screen = app.screen
        await pilot.press("up")
        await pilot.pause()
        await pilot.press("up")
        await pilot.pause()
        await pilot.press("right")
        await pilot.pause()
        for ch in "yo":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.service.sent == [(11, "yo", 301)]
        assert screen.query_one("#composer", Composer).reply_to is None
        assert not screen._msg_widgets[301].has_class("replying")


async def test_escape_in_selection_mode_arms_nothing():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_three_messages(app, pilot)
        screen = app.screen
        await pilot.press("up")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        composer = screen.query_one("#composer", Composer)
        assert composer.has_focus
        assert composer.reply_to is None
        assert screen._selected_id is None
        assert not any(_selected(screen, mid) for mid in screen._msg_items)


async def test_escape_disarms_the_reply_before_it_walks_out_to_the_sidebar():
    """The screen binds Escape to the sidebar walk. Disarming wins over it —
    but only while a reply is armed, so the second Escape behaves as always."""
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_three_messages(app, pilot)
        screen = app.screen
        await pilot.press("up")
        await pilot.pause()
        await pilot.press("right")  # arm the newest
        await pilot.pause()
        composer = screen.query_one("#composer", Composer)
        assert composer.reply_to == 302
        await pilot.press("escape")
        await pilot.pause()
        assert composer.has_focus, "disarming must not also leave the composer"
        assert composer.reply_to is None
        assert not screen._msg_widgets[302].has_class("replying")
        await pilot.press("escape")
        await pilot.pause()
        assert screen.query_one("#channels", ChannelList).has_focus


async def test_left_in_an_empty_composer_still_reaches_the_channel_list():
    """Left, Up, Home and End all share Composer._on_key — arming a reply must
    not swallow the way back to the sidebar."""
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_three_messages(app, pilot)
        await pilot.press("up")
        await pilot.pause()
        await pilot.press("right")
        await pilot.pause()
        await pilot.press("left")
        await pilot.pause()
        assert app.screen.query_one("#channels", ChannelList).has_focus


# -- Editing a message ---------------------------------------------------------


async def test_left_on_your_own_message_loads_it_into_the_composer():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_a_message_of_ours(app, pilot)
        screen = app.screen
        await pilot.press("up")  # selection mode, on our own message
        await pilot.pause()
        assert screen._selected_id == 303
        await pilot.press("left")
        await pilot.pause()
        composer = screen.query_one("#composer", Composer)
        assert composer.has_focus
        assert composer.editing == 303
        assert composer.text == "my typo"
        # At the end: rewriting usually means fixing the tail, not the head.
        assert composer.cursor_location == composer.document.end
        assert screen._msg_widgets[303].has_class("editing")
        # The selection cursor is gone; only the edit mark is left.
        assert screen._selected_id is None
        assert not _selected(screen, 303)


async def test_left_on_someone_elses_message_does_nothing_at_all():
    """Discord rejects editing another account's message, so the UI never
    offers it — and offering nothing means changing nothing."""
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_a_message_of_ours(app, pilot)
        screen = app.screen
        await pilot.press("up")
        await pilot.press("up")  # Alice's message
        await pilot.pause()
        assert screen._selected_id == 100
        await pilot.press("left")
        await pilot.pause()
        composer = screen.query_one("#composer", Composer)
        assert composer.editing is None
        assert composer.text == ""
        assert screen._selected_id == 100, "the selection moved"
        assert screen.query_one("#messages", MessagePane).has_focus
        assert not any(w.has_class("editing") for w in screen._msg_widgets.values())


async def test_enter_while_editing_rewrites_that_message_and_leaves_edit_mode():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_a_message_of_ours(app, pilot)
        screen = app.screen
        await pilot.press("up")
        await pilot.pause()
        await pilot.press("left")
        await pilot.pause()
        for ch in "!!":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.service.edited == [(11, 303, "my typo!!")]
        assert app.service.sent == [], "an edit must not send a new message"
        composer = screen.query_one("#composer", Composer)
        assert composer.editing is None
        assert composer.text == ""
        assert not screen._msg_widgets[303].has_class("editing")
        # The rewrite lands without waiting for the gateway to echo it back.
        assert screen._msg_items[303].text == "my typo!!"


async def test_escape_while_editing_clears_the_composer_and_stays_in_it():
    """The composer holds a copy of the message, not something the user typed,
    so dropping the edit drops that with it — without walking to the sidebar."""
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_a_message_of_ours(app, pilot)
        screen = app.screen
        await pilot.press("up")
        await pilot.pause()
        await pilot.press("left")
        await pilot.pause()
        composer = screen.query_one("#composer", Composer)
        assert composer.text == "my typo"
        await pilot.press("escape")
        await pilot.pause()
        assert composer.has_focus, "cancelling an edit must not also leave"
        assert composer.editing is None
        assert composer.text == ""
        assert not screen._msg_widgets[303].has_class("editing")
        # The second Escape behaves as it always has.
        await pilot.press("escape")
        await pilot.pause()
        assert screen.query_one("#channels", ChannelList).has_focus


async def test_arming_an_edit_disarms_the_reply_and_the_other_way_round():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_a_message_of_ours(app, pilot)
        screen = app.screen
        composer = screen.query_one("#composer", Composer)
        await pilot.press("up")
        await pilot.press("right")  # answering our own message
        await pilot.pause()
        assert composer.reply_to == 303
        await pilot.press("up")
        await pilot.press("left")  # …now rewriting it instead
        await pilot.pause()
        assert composer.editing == 303
        assert composer.reply_to is None
        assert not screen._msg_widgets[303].has_class("replying")
        composer.text = ""  # Up only reaches the conversation from an empty one
        await pilot.press("up")
        await pilot.press("right")  # …and back to answering
        await pilot.pause()
        assert composer.reply_to == 303
        assert composer.editing is None
        assert not screen._msg_widgets[303].has_class("editing")


async def test_left_in_an_empty_composer_still_reaches_the_channel_list_while_editing():
    """Left means two things a keystroke apart — rewrite the selected message,
    or leave the composer. Arming the first must not swallow the second."""
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_a_message_of_ours(app, pilot)
        await pilot.press("up")
        await pilot.press("left")  # into edit mode
        await pilot.pause()
        composer = app.screen.query_one("#composer", Composer)
        composer.text = ""
        await pilot.press("left")
        await pilot.pause()
        assert app.screen.query_one("#channels", ChannelList).has_focus


async def test_deleting_the_message_being_edited_disarms_the_edit():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_a_message_of_ours(app, pilot)
        await pilot.press("up")
        await pilot.press("left")
        await pilot.pause()
        composer = app.screen.query_one("#composer", Composer)
        assert composer.editing == 303
        app.service.on_delete(11, 303)
        await pilot.pause()
        assert composer.editing is None


async def test_a_failed_edit_hands_the_rewrite_back_still_armed():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_a_message_of_ours(app, pilot)
        screen = app.screen
        composer = screen.query_one("#composer", Composer)
        screen._restore_composer(12, "nope", editing=303)  # the other DM
        assert composer.text == ""
        assert composer.editing is None
        screen._restore_composer(11, "nope", editing=303)  # the open one
        assert composer.text == "nope"
        assert composer.editing == 303


# -- Custom emotes and send pacing ---------------------------------------------


def test_custom_emotes_become_shortcodes():
    assert plain_emotes("hi <:Blush:1183405178980925521>!") == "hi :Blush:!"
    assert plain_emotes("<a:party:12345> yay") == ":party: yay"
    assert plain_emotes("nothing to do here") == "nothing to do here"
    # Unicode emoji are real characters — they must pass through untouched.
    assert plain_emotes("crab 🦀") == "crab 🦀"
    # Mentions and channel links share the angle-bracket shape; leave them be.
    assert plain_emotes("<@225730255539798017> hey") == "<@225730255539798017> hey"
    assert plain_emotes("see <#123456>") == "see <#123456>"


def test_shortcodes_are_tinted_in_the_message_body():
    body = Text()
    _append_body(body, "look :Blush: at that")
    assert body.plain == "look :Blush: at that"
    tinted = [body.plain[s.start : s.end] for s in body.spans if s.style == "cyan"]
    assert tinted == [":Blush:"]


class _FakeUser:
    id = 1
    global_name = "You"


class _FakeClient:
    user = _FakeUser()


class _FakeMessage:
    def __init__(self, text, reference=None):
        self.id = 1
        self.channel = _FakeUser()  # any object carrying an `id`
        self.author = _FakeUser()
        self.content = text
        self.created_at = None
        self.edited_at = None
        self.attachments = []
        self.stickers = []
        # Every library message has one; None means "answers nothing".
        self.reference = reference


async def test_sends_are_serialised_so_they_keep_their_order():
    """No artificial pacing — dstui sends as fast as you type — but two fast
    Enters must not land on the wire together and arrive swapped."""
    service = DiscordService()
    order: list[int] = []

    class SlowChannel:
        guild = None

        async def send(self, text, reference=None):
            await asyncio.sleep(0.05 if text == "first" else 0)
            order.append(text)
            return _FakeMessage(text)

    service.client = _FakeClient()
    service._get_channel = lambda _id: SlowChannel()
    await asyncio.gather(
        service.send(1, "first"),
        service.send(1, "second"),
    )
    assert order == ["first", "second"]


async def test_a_reply_reference_is_assembled_never_fetched():
    """The network budget covers replies too: the reference is built from ids
    the UI already holds, so answering a message costs the same single REST
    call any other send costs."""
    service = DiscordService()
    seen = []

    class Channel:
        guild = None

        async def send(self, text, reference=None):
            seen.append(reference)
            return _FakeMessage(text)

    service.client = _FakeClient()
    service._get_channel = lambda _id: Channel()
    await service.send(11, "answer", reply_to=42)
    await service.send(11, "plain")
    referenced, plain = seen
    assert isinstance(referenced, discord.MessageReference)
    assert (referenced.message_id, referenced.channel_id) == (42, 11)
    # A `forward` reference would be a different message entirely.
    assert referenced.type is discord.MessageReferenceType.reply
    assert plain is None


async def test_a_failed_send_is_not_restored_into_another_conversation():
    """The send is a worker: by the time it fails the reader may have moved
    on, and an armed reply handed to the wrong channel points at a message
    Discord will reject."""
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_dm_with_three_messages(app, pilot)
        screen = app.screen
        composer = screen.query_one("#composer", Composer)
        composer.reply_to = 301
        screen._restore_composer(12, "yo", 301)  # a send from the other DM
        assert composer.text == ""
        screen._restore_composer(11, "yo", 301)  # the open one
        assert composer.text == "yo"
        assert composer.reply_to == 301


async def test_an_edit_patches_one_message_without_fetching_it_first():
    """The network budget covers edits too: a partial messageable is built from
    the channel id the UI already holds, so a rewrite costs a single PATCH —
    and it is the one construction group DMs share with every other kind."""
    service = DiscordService()
    seen = []

    class Partial:
        async def edit(self, content=None):
            seen.append(content)
            return _FakeMessage(content)

    class PartialChannel:
        def get_partial_message(self, message_id):
            seen.append(message_id)
            return Partial()

    client = _FakeClient()
    client.get_partial_messageable = lambda channel_id, **kw: (
        seen.append(channel_id) or PartialChannel()
    )
    service.client = client
    service._get_channel = lambda _id: object()  # in cache, never touched
    item = await service.edit(11, 42, "fixed")
    assert seen == [11, 42, "fixed"]
    assert item.text == "fixed"


def test_a_group_dm_is_exactly_why_the_edit_goes_through_a_partial_messageable():
    """`GroupChannel` has no get_partial_message, and PartialMessage refuses a
    group channel outright — the trap this design exists to avoid."""
    assert not hasattr(discord.GroupChannel, "get_partial_message")
    assert hasattr(discord.DMChannel, "get_partial_message")
    group = SimpleNamespace(type=discord.ChannelType.group, _state=None, id=1)
    with pytest.raises(TypeError):
        discord.PartialMessage(channel=group, id=2)


# -- Quoted replies -------------------------------------------------------------


QUOTED = [
    MessageItem(id=100, channel_id=11, sender="Alice", text="hello", date=None),
    MessageItem(
        id=101,
        channel_id=11,
        sender="Bob",
        text="answering that",
        date=None,
        reply_to_id=100,
        reply_to_sender="Alice",
        reply_to_text="hello",
    ),
]

# A reply whose original Discord could neither inline nor find in the cache,
# and which isn't on screen either — the placeholder case.
ORPHANED = [
    MessageItem(
        id=101,
        channel_id=11,
        sender="Bob",
        text="answering something",
        date=None,
        reply_to_id=7,
    ),
]


def _hundred_messages() -> list[MessageItem]:
    """A conversation deep enough that a jump is a jump.

    Opening a channel loads the newest 50, so the message the last one answers
    has to sit well below that line: reaching it costs a window of history,
    which is the path worth testing.
    """
    history = [
        MessageItem(id=i, channel_id=11, sender="Alice", text=f"message {i}", date=None)
        for i in range(100, 199)
    ]
    history.append(
        MessageItem(
            id=199,
            channel_id=11,
            sender="Bob",
            text="see above",
            date=None,
            reply_to_id=130,
            reply_to_sender="Alice",
            reply_to_text="message 130",
        )
    )
    return history


async def _open_dm_holding(app, pilot, history):
    """Open the first DM on a conversation of the test's own choosing."""
    app.service.history = history
    await _open_first_dm(pilot)
    return app.screen


def _centred(pane, widget) -> bool:
    """Is the widget in the middle of the pane, rather than merely visible?"""
    middle = widget.virtual_region_with_margin.center[1] - pane.scroll_y
    return abs(middle - pane.scrollable_content_region.height / 2) <= 3


def test_a_quote_names_the_author_and_cuts_the_text_short():
    quote = chat_module._render_quote("Alice", "x" * 400)
    author, body = quote.plain.split("\n")
    assert author == "Alice"
    assert len(body) <= chat_module.QUOTE_PREVIEW_LEN
    assert body.endswith("…"), "a quote identifies a message, it doesn't repeat it"
    # Flattened onto one line: the quote is a label, not a transcript.
    assert chat_module._render_quote("Alice", "a\nb").plain == "Alice\na b"


def test_a_quoted_author_keeps_the_colour_it_has_everywhere_else():
    """Only the weight drops. Stripping the colour too made every quote look
    like it came from the same anonymous person."""
    theirs = chat_module._render_quote("Alice", "hello")
    assert [span.style for span in theirs.spans] == ["cyan italic", "dim italic"]
    mine = chat_module._render_quote("You", "hello", out=True)
    assert mine.spans[0].style == "green italic"
    # The colour must be a span, never the Text's own style: a base style
    # combines with every span under it and tinted the quoted text too.
    assert not theirs.style, "the quoted text would inherit the author's colour"


def test_an_unresolvable_original_renders_a_placeholder_not_nothing():
    """Dropping the quote would draw a reply that appears to answer nothing."""
    placeholder = chat_module._render_quote("", "")
    assert placeholder.plain == QUOTE_UNAVAILABLE
    assert placeholder.style == "dim italic"


async def test_a_reply_renders_the_original_above_itself():
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, QUOTED)
        block = screen._msg_widgets[101]
        assert block.quote_row is not None
        quote = str(block.quote_row.render())
        assert "Alice" in quote, "the quote must name who is being answered"
        assert "hello" in quote, "…and show what they said"
        # Drawn above the reply's own header, and inside the same block: the
        # one-line gap between messages lives on the block, so a quote and its
        # reply have nothing between them and read as one unit.
        children = list(block.children)
        assert children.index(block.quote_row) < children.index(block.message_row)
        assert block.styles.margin.top == 1
        assert block.quote_row.styles.margin.top == 0


async def test_a_message_that_answers_nothing_carries_no_quote():
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, QUOTED)
        assert screen._msg_widgets[100].quote_row is None


async def test_a_reply_whose_original_is_gone_says_so():
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, ORPHANED)
        block = screen._msg_widgets[101]
        assert block.quote_row is not None
        assert QUOTE_UNAVAILABLE in str(block.quote_row.render())


async def test_a_quote_that_had_nothing_to_show_fills_in_when_the_page_arrives():
    """Backfill can carry the very message a placeholder above it couldn't
    name; leaving the placeholder up once the answer is on screen is worse
    than never having drawn it."""
    app = _chat_host()
    async with app.run_test() as pilot:
        history = [
            MessageItem(id=7, channel_id=11, sender="Alice", text="way back", date=None)
        ] + ORPHANED
        screen = await _open_dm_holding(app, pilot, history)
        # Only the reply is on screen: the original is a page further back.
        screen._msg_items.pop(7, None)
        screen._msg_widgets.pop(7).remove()
        screen._msg_widgets[101].update_quote(chat_module._render_quote("", ""))
        await pilot.pause()
        assert QUOTE_UNAVAILABLE in str(screen._msg_widgets[101].quote_row.render())
        await pilot.press("pageup")  # backfill brings the original in
        await pilot.pause()
        await pilot.pause()
        quote = str(screen._msg_widgets[101].quote_row.render())
        assert "Alice" in quote and "way back" in quote


# -- The quote as a selection stop ----------------------------------------------


async def test_a_quote_is_its_own_stop_and_up_down_walk_through_both():
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, QUOTED)
        await pilot.press("up")  # into selection mode, on the newest message
        await pilot.pause()
        assert screen._selected_row == Row(101)
        assert _selected(screen, 101)
        await pilot.press("up")  # the quote that message carries
        await pilot.pause()
        assert screen._selected_row == Row(101, quote=True)
        assert screen._msg_widgets[101].quote_row.has_class("selected")
        assert not _selected(screen, 101), "the quote and its reply light up apart"
        await pilot.press("up")  # and only then the message before it
        await pilot.pause()
        assert screen._selected_row == Row(100)
        await pilot.press("up")  # the oldest is a wall, not a wrap
        await pilot.pause()
        assert screen._selected_row == Row(100)
        for expected in (Row(101, quote=True), Row(101), Row(101)):
            await pilot.press("down")
            await pilot.pause()
            assert screen._selected_row == expected


async def test_right_on_a_quote_answers_the_message_the_quote_shows():
    """Every key on a quote row acts on the message it stands for — the same
    one Enter travels to. One row, one subject."""
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, QUOTED)
        await pilot.press("up")
        await pilot.press("up")  # the quote
        await pilot.pause()
        await pilot.press("right")
        await pilot.pause()
        composer = screen.query_one("#composer", Composer)
        assert composer.reply_to == 100, "answered the reply, not the original"
        assert screen._msg_widgets[100].has_class("replying")


async def test_left_on_a_quote_of_your_own_message_rewrites_that_message():
    app = _chat_host()
    async with app.run_test() as pilot:
        mine = MessageItem(
            id=100, channel_id=11, sender="You", text="my typo", date=None, out=True
        )
        reply = MessageItem(
            id=101,
            channel_id=11,
            sender="Bob",
            text="what?",
            date=None,
            reply_to_id=100,
            reply_to_sender="You",
            reply_to_text="my typo",
        )
        screen = await _open_dm_holding(app, pilot, [mine, reply])
        await pilot.press("up")
        await pilot.press("up")  # the quote of our own message
        await pilot.pause()
        await pilot.press("left")
        await pilot.pause()
        composer = screen.query_one("#composer", Composer)
        assert composer.editing == 100
        assert composer.text == "my typo"


async def test_a_quote_of_a_message_that_is_not_loaded_arms_nothing_with_left():
    """← needs the text of the message to put in the composer, and a quote of
    something off screen has none. Nothing to offer means nothing changes."""
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, ORPHANED)
        await pilot.press("up")
        await pilot.press("up")  # the placeholder quote
        await pilot.pause()
        assert screen._selected_row == Row(101, quote=True)
        await pilot.press("left")
        await pilot.pause()
        composer = screen.query_one("#composer", Composer)
        assert composer.editing is None
        assert composer.text == ""
        assert screen._selected_row == Row(101, quote=True), "the selection moved"


# -- Following a quote to the message it came from ------------------------------


async def test_enter_on_a_quote_centres_the_original_and_flashes_it(monkeypatch):
    """The hold is stretched and the fade shortened so the assertions aren't
    racing a wall clock: what is under test is the two-stage class change, not
    how many milliseconds each stage lasts."""
    monkeypatch.setattr(chat_module, "FLASH_HOLD", 30.0)
    monkeypatch.setattr(chat_module, "FLASH_FADE", 30.0)
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, _hundred_messages())
        assert 130 not in screen._msg_widgets, "the original must start out of reach"
        await pilot.press("up")
        await pilot.press("up")  # the quote on the newest message
        await pilot.pause()
        assert screen._selected_row == Row(199, quote=True)
        await pilot.press("enter")
        for _ in range(5):
            await pilot.pause()
        # One request, and only because a key was pressed.
        assert ("around", 130) in app.service.pages
        block = screen._msg_widgets[130]
        pane = screen.query_one("#messages", MessagePane)
        assert _centred(pane, block), "landed on the edge instead of the middle"
        assert screen._selected_row == Row(130)
        assert block.has_class("flash-in"), "an instant jump with nothing to see"
        assert block.styles.background.a > 0
        # Instant on the way in — a landing that arrives gradually is not a
        # flash, and the selection cursor shares this rule and must not smear.
        assert "background" not in block.styles.transitions
        block._fade_flash()
        await pilot.pause()
        assert not block.has_class("flash-in")
        # …and a fade of roughly a second on the way out.
        assert block.has_class("flash-out")
        assert 0.5 <= block.styles.transitions["background"].duration <= 2.0


async def test_a_flash_puts_itself_out(monkeypatch):
    """Both halves are on timers: a highlight nobody cleared would look like
    the selection cursor, sitting on a message the reader has left behind."""
    monkeypatch.setattr(chat_module, "FLASH_HOLD", 0.02)
    monkeypatch.setattr(chat_module, "FLASH_FADE", 0.02)
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, QUOTED)
        block = screen._msg_widgets[100]
        block.flash()
        assert block.has_class("flash-in")
        await pilot.pause(0.3)
        assert not block.has_class("flash-in")
        assert not block.has_class("flash-out")


async def test_enter_on_a_loaded_original_jumps_without_asking_for_anything():
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, QUOTED)
        await pilot.press("up")
        await pilot.press("up")
        await pilot.pause()
        pages = len(app.service.pages)
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.service.pages) == pages, "the original was already on screen"
        assert screen._selected_row == Row(100)
        assert screen._msg_widgets[100].has_class("flash-in")


async def test_enter_on_a_message_row_is_not_a_jump():
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, QUOTED)
        await pilot.press("up")  # the message itself, not its quote
        await pilot.pause()
        pages = len(app.service.pages)
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.service.pages) == pages
        assert screen._selected_row == Row(101), "Enter moved the cursor"


# -- Paging and the selection cursor ---------------------------------------------
#
# PgUp/PgDn used to move the viewport and nothing else, so a reader who paged
# up left the cursor a page or ten below — and the next ↑ or ↓ teleported the
# pane back down to it. The cursor and what the reader can see are the same
# thing; these tests hold them together. Note that while the message pane has
# focus these keys are ITS bindings: ScrollableContainer, further up the MRO,
# binds them to plain scrolling, and the screen-level binding never sees them.


def _visible_message_ids(screen) -> list[int]:
    """The messages whose own row is on screen right now.

    Textual keeps a region for every laid-out widget, on screen or not, so a
    row is visible exactly when its region meets the pane's.
    """
    window = screen.query_one("#messages", MessagePane).scrollable_content_region
    return [
        message_id
        for message_id in sorted(screen._msg_items)
        if screen._msg_widgets[message_id].message_row.region.overlaps(window)
    ]


async def test_pgup_moves_the_selection_cursor_and_not_only_the_view():
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, _hundred_messages())
        pane = screen.query_one("#messages", MessagePane)
        await pilot.press("up")  # selection mode, on the newest message
        await pilot.pause()
        started_on = screen._selected_id
        started_at = pane.scroll_y
        assert pane.max_scroll_y > 0, "the conversation must overflow the pane"
        await pilot.press("pageup")
        await pilot.pause()
        assert pane.scroll_y < started_at, "the pane did not move"
        assert screen._selected_id < started_on, "the cursor stayed behind"
        assert screen._selected_id in _visible_message_ids(screen)
        # A page, not a step: ↑ alone would have moved one row.
        assert started_on - screen._selected_id > 1


async def test_pgdn_moves_the_selection_cursor_back_down_with_the_view():
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, _hundred_messages())
        pane = screen.query_one("#messages", MessagePane)
        await pilot.press("up")
        await pilot.pause()
        for _ in range(3):
            await pilot.press("pageup")
            await pilot.pause()
        went_up_to = screen._selected_id
        came_to_rest_at = pane.scroll_y
        await pilot.press("pagedown")
        await pilot.pause()
        assert pane.scroll_y > came_to_rest_at, "the pane did not move"
        assert screen._selected_id > went_up_to, "the cursor stayed behind"
        assert screen._selected_id in _visible_message_ids(screen)


async def test_paging_the_selection_bumps_into_the_ends_instead_of_wrapping():
    """The ends of a conversation are places you bump into — the same rule ↑/↓
    follow, because wrapping past them loses your bearings entirely."""
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, _hundred_messages())
        await pilot.press("up")
        await pilot.pause()
        for _ in range(30):  # far more presses than there are pages
            await pilot.press("pageup")
            await pilot.pause()
        assert screen._selected_id == min(screen._msg_items)
        assert screen._selected_id == 100, "the whole channel should be loaded"
        for _ in range(30):
            await pilot.press("pagedown")
            await pilot.pause()
        assert screen._selected_id == max(screen._msg_items) == 199
        assert screen._selected_id in _visible_message_ids(screen)


async def test_pgup_on_the_oldest_message_still_asks_for_older_history():
    """A cursor against the first row is a reader asking for what is behind it
    — the same request the top of the pane makes.

    Nothing here scrolls: the conversation is one message and fits on screen,
    so the ask can only have come from the wall.
    """
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        screen = app.screen
        pane = screen.query_one("#messages", MessagePane)
        assert set(screen._msg_items) == {100}
        await pilot.press("up")  # selection mode, on the only message there is
        await pilot.pause()
        assert pane.max_scroll_y == 0, "this conversation must fit on screen"
        assert screen._selected_row == Row(100)
        await pilot.press("pageup")
        await pilot.pause()
        await pilot.pause()
        assert set(screen._msg_items) == {99, 100}


async def test_pgdn_on_the_newest_message_still_asks_for_newer_history():
    """The mirror, for a pane a jump has left in the past: a cursor against
    the last row asks for what comes after it."""
    app = _chat_host()
    async with app.run_test() as pilot:
        one = [
            MessageItem(id=100, channel_id=11, sender="Alice", text="only", date=None)
        ]
        screen = await _open_dm_holding(app, pilot, one)
        screen._at_live_edge = False  # as a jump into the past leaves it
        pane = screen.query_one("#messages", MessagePane)
        assert pane.max_scroll_y == 0, "this conversation must fit on screen"
        await pilot.press("up")
        await pilot.pause()
        assert screen._selected_row == Row(100)
        await pilot.press("pagedown")
        await pilot.pause()
        await pilot.pause()
        assert ("history", 0, 100) in app.service.pages
        # Nothing newer came back, so the pane holds the present again.
        assert screen._at_live_edge is True


async def test_up_after_paging_selects_a_message_that_is_on_screen():
    """PgUp works from the composer too — and after it, the newest message is
    nowhere near the reader. Entering selection mode there has to land on
    something they can see, and must not move the pane to do it."""
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, _hundred_messages())
        pane = screen.query_one("#messages", MessagePane)
        newest = max(screen._msg_items)
        for _ in range(2):
            await pilot.press("pageup")  # focus stays in the composer
            await pilot.pause()
        assert screen.query_one("#composer", Composer).has_focus
        assert screen._selected_row is None
        resting_at = pane.scroll_y
        on_screen = _visible_message_ids(screen)
        assert newest not in on_screen, "the newest must have left the view"
        await pilot.press("up")
        await pilot.pause()
        assert screen._selected_id != newest, "the cursor jumped back to the end"
        assert screen._selected_id in on_screen
        assert pane.scroll_y == resting_at, "entering selection moved the reader"


# -- History in both directions --------------------------------------------------


async def test_scrolling_down_loads_newer_and_scrolling_up_loads_older():
    """After a jump the reader is stranded mid-history: both ends have to
    page, and neither may yank the view while the content grows."""
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, _hundred_messages())
        await pilot.press("up")
        await pilot.press("up")
        await pilot.pause()
        await pilot.press("enter")  # jump into the past
        for _ in range(5):
            await pilot.pause()
        assert screen._at_live_edge is False
        window = sorted(screen._msg_items)
        assert window[0] > 100 and window[-1] < 199, "a window, not the whole channel"
        pane = screen.query_one("#messages", MessagePane)

        pane.scroll_end(animate=False)  # scrolled down to the end of the window
        for _ in range(3):
            await pilot.pause()
        assert ("history", 0, window[-1]) in app.service.pages
        assert max(screen._msg_items) > window[-1], "nothing newer was loaded"

        newest_before = max(screen._msg_items)
        pane.scroll_home(animate=False)  # and back up past the other end
        for _ in range(3):
            await pilot.pause()
        assert ("history", window[0], 0) in app.service.pages
        assert min(screen._msg_items) < window[0], "nothing older was loaded"
        assert max(screen._msg_items) == newest_before, "the pane lost the new end"
        # Growth above the fold is compensated for: the reader keeps the
        # message they were looking at instead of being thrown to the new top.
        assert pane.scroll_y > 0


async def test_a_boundary_does_not_fire_twice_for_the_same_page():
    """One page per gesture. A pane already holding the newest message, or one
    with a request still in the air, asks for nothing."""
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, _hundred_messages())
        pages = len(app.service.pages)

        assert screen._at_live_edge is True  # opening a channel lands on it
        await screen._load_newer()
        assert len(app.service.pages) == pages

        screen._at_live_edge = False
        screen._paging = True  # a page already in flight
        await screen._load_newer()
        await screen._load_older()
        assert len(app.service.pages) == pages

        screen._paging = False
        screen._history_exhausted.add(11)  # nothing older left to ask for
        await screen._load_older()
        assert len(app.service.pages) == pages


async def test_a_live_message_is_not_drawn_across_a_gap_in_history():
    """While the pane is a window into the past, a new message belongs after
    history that isn't loaded — drawing it at the bottom would claim it
    followed the message above it."""
    app = _chat_host()
    async with app.run_test() as pilot:
        screen = await _open_dm_holding(app, pilot, _hundred_messages())
        await pilot.press("up")
        await pilot.press("up")
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(5):
            await pilot.pause()
        assert screen._at_live_edge is False
        app.service.on_message(
            MessageItem(id=500, channel_id=11, sender="Alice", text="now", date=None)
        )
        await pilot.pause()
        assert 500 not in screen._msg_widgets
        assert not screen.query_one("#new-msg-pill", Static).has_class("hidden")


# -- What a quote costs ----------------------------------------------------------


def _reference(message_id, resolved=None, cached=None, kind=None):
    reference = discord.MessageReference(
        message_id=message_id,
        channel_id=11,
        type=kind or discord.MessageReferenceType.reply,
    )
    reference.resolved = resolved
    if cached is not None:
        reference._state = SimpleNamespace(_get_message=lambda _id: cached)
    return reference


def _original(name, text):
    message = _FakeMessage(text)
    message.author = SimpleNamespace(id=2, global_name=name)
    return message


def test_a_quote_is_read_from_the_payload_or_the_cache_and_never_fetched():
    """The network budget covers quotes: this runs in the live event path, so
    a lookup here would be one REST call per arriving reply — precisely the
    traffic no human at a keyboard produces."""
    service = DiscordService()
    service.client = _FakeClient()
    inlined = _original("Alice", "hello there")

    # Discord inlines the answered message in the reply's own payload.
    reply = _FakeMessage("answering", reference=_reference(42, resolved=inlined))
    assert service._answered_by(reply) == (42, "Alice", "hello there", False)

    # Not inlined: the client's own message cache, which is not the network.
    reply = _FakeMessage("answering", reference=_reference(42, cached=inlined))
    assert service._answered_by(reply) == (42, "Alice", "hello there", False)

    # Neither. The id still comes back, so the UI can name what is missing and
    # can still be asked to go and find it.
    assert service._answered_by(_FakeMessage("a", reference=_reference(42))) == (
        42,
        "",
        "",
        False,
    )

    # Discord says the original was deleted; the cache may still hold a copy,
    # but drawing it would claim something exists.
    deleted = _reference(42, cached=inlined)
    deleted.resolved = discord.DeletedReferencedMessage(deleted)
    assert service._answered_by(_FakeMessage("a", reference=deleted)) == (
        42,
        "",
        "",
        False,
    )

    # A forward reuses the same field to carry a snapshot, not an answer.
    forward = _reference(
        42, resolved=inlined, kind=discord.MessageReferenceType.forward
    )
    assert service._answered_by(_FakeMessage("a", reference=forward)) == (
        0,
        "",
        "",
        False,
    )

    # And an ordinary message answers nothing.
    assert service._answered_by(_FakeMessage("a")) == (0, "", "", False)


async def test_a_reply_carries_its_quote_onto_the_plain_model():
    service = DiscordService()
    service.client = _FakeClient()
    reply = _FakeMessage(
        "answering", reference=_reference(42, resolved=_original("Alice", "hello"))
    )
    item = service._to_item(reply)
    assert item.is_reply
    assert (item.reply_to_id, item.reply_to_sender, item.reply_to_text) == (
        42,
        "Alice",
        "hello",
    )


async def test_a_jump_window_is_a_single_request_around_the_message():
    """`around` has no cursor in the library, so the pagination loop cannot
    come back for a second page — the one call is structural, not a promise."""
    service = DiscordService()
    seen = []

    class Channel:
        def history(self, *, limit, before=None, after=None, around=None):
            seen.append((limit, before, after, around and around.id))

            async def newest_first():
                for index in (3, 2, 1):
                    message = _FakeMessage(f"m{index}")
                    message.id = index
                    yield message

            return newest_first()

    service.client = _FakeClient()
    service._get_channel = lambda _id: Channel()
    items = await service.fetch_around(11, 42)
    assert len(seen) == 1
    limit, before, after, around = seen[0]
    assert (before, after, around) == (None, None, 42)
    assert limit <= 101, "Discord rejects a wider window than this"
    assert [item.id for item in items] == [1, 2, 3], "a window must read oldest first"


async def test_paging_forward_asks_for_what_comes_after_and_keeps_that_order():
    service = DiscordService()
    seen = []

    class Channel:
        def history(self, *, limit, before=None, after=None, around=None):
            seen.append((before, after and after.id))

            async def oldest_first():
                for index in (1, 2, 3):  # what `after` yields, already in order
                    message = _FakeMessage(f"m{index}")
                    message.id = index
                    yield message

            return oldest_first()

    service.client = _FakeClient()
    service._get_channel = lambda _id: Channel()
    items = await service.fetch_history(11, after_id=42)
    assert seen == [(None, 42)]
    # Only the `before` cases need reversing: with `after` the library has
    # already handed them over oldest-first.
    assert [item.id for item in items] == [1, 2, 3]


# -- Ctrl+K palette -----------------------------------------------------------


def test_match_score_matches_name_and_path():
    general = GUILD_CHANNELS[1000][0]
    alice = DMS[0]
    assert match_score("gen", general) == 0
    assert match_score("devs gen", general) == 2  # space + channel
    assert match_score("zzz", general) is None
    assert match_score("alic", alice) == 0


async def test_ctrl_k_opens_from_the_composer():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        await pilot.press("ctrl+k")
        await pilot.pause()
        assert isinstance(app.screen, ChannelSearchScreen)


async def test_ctrl_k_jumps_across_levels_to_a_guild_channel():
    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        await pilot.press("ctrl+k")
        await pilot.pause()
        for ch in "lounge":
            await pilot.press(ch)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ChatScreen)
        assert screen.current_space_id == 2000  # level 1 followed
        assert screen.current_channel.id == 31  # level 2 opened


async def test_ctrl_j_breaks_the_line_and_enter_sends_it_all():
    from dstui.screens.chat import Composer

    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        composer = app.screen.query_one("#composer", Composer)
        await pilot.press("a", "ctrl+j", "b")
        await pilot.pause()
        assert composer.text == "a\nb"
        await pilot.press("enter")
        await pilot.pause()
        assert composer.text == "", "Enter did not send"
        assert app.service.sent[-1][1] == "a\nb"


async def test_composer_grows_with_its_lines_up_to_seven():
    from dstui.screens.chat import Composer

    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        composer = app.screen.query_one("#composer", Composer)
        assert composer.scrollable_content_region.height == 1
        for _ in range(3):
            await pilot.press("x", "ctrl+j")
        await pilot.pause()
        assert composer.scrollable_content_region.height == 4
        for _ in range(10):
            await pilot.press("x", "ctrl+j")
        await pilot.pause()
        assert composer.scrollable_content_region.height == 7
        # A single long line that wraps counts as the rows it occupies.
        composer.clear()
        await pilot.pause()
        assert composer.scrollable_content_region.height == 1
        composer.set_text("y" * (composer.wrap_width * 2 + 1))
        await pilot.pause()
        assert composer.scrollable_content_region.height == 3


async def test_cursor_rests_on_the_fourth_row_while_scrolling_a_long_draft():
    from dstui.screens.chat import Composer

    app = _chat_host()
    async with app.run_test() as pilot:
        await _open_first_dm(pilot)
        composer = app.screen.query_one("#composer", Composer)
        composer.set_text("\n".join(str(i) for i in range(20)))
        await pilot.pause()
        # At the bottom: the last rows stay put, the cursor is on the last one.
        assert composer.scroll_offset.y == 13
        composer.move_cursor((10, 0))
        await pilot.pause()
        assert composer.scroll_offset.y == 7, "cursor should sit 3 rows below the top"
        composer.move_cursor((9, 0))
        await pilot.pause()
        assert composer.scroll_offset.y == 6
        composer.move_cursor((1, 0))
        await pilot.pause()
        assert composer.scroll_offset.y == 0, "near the top the draft stops scrolling"


async def test_composer_refits_when_the_terminal_narrows():
    from dstui.screens.chat import Composer

    app = _chat_host()
    async with app.run_test(size=(100, 24)) as pilot:
        await _open_first_dm(pilot)
        composer = app.screen.query_one("#composer", Composer)
        composer.set_text("z" * 120)
        await pilot.pause()
        before = composer.scrollable_content_region.height
        await pilot.resize_terminal(55, 24)
        await pilot.pause()
        await pilot.pause()
        assert composer.scrollable_content_region.height > before
        assert (
            composer.scrollable_content_region.height
            == composer.wrapped_document.height
        )
