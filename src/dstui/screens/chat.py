"""Main screen: two-level sidebar, message pane, composer.

    ┌─────────┬────────────┬──────────────────────────┐
    │ Perso   │ #general   │  messages                │
    │ Server1 │ #dev       │                          │
    │ Server2 │ …          │  ────────────────────────│
    │         │            │  composer                │
    └─────────┴────────────┴──────────────────────────┘

Level 1 (spaces) is "Perso" — DMs and group DMs — followed by the servers.
Level 2 is whatever that space contains. Both stay visible at all times;
moving the cursor in level 1 repaints level 2 without opening anything, so
browsing servers costs nothing.

The screen keeps its own cache of the sidebar and of the visible messages.
Selection is resolved from each row's own id, never from a list index, so
concurrent updates can't open the wrong channel.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Offset
from textual.message import Message
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Footer, Header, Label, ListItem, ListView, Static, TextArea

from ..models import DM, DOWN, GROUP, LOST, UP, ChannelItem, GuildItem

SIDEBAR_PREVIEW_LEN = 24
PERSO_ID = 0  # the DM space's pseudo-guild id
SHORTCODE = re.compile(r":[A-Za-z0-9_]+:")

# A quote identifies the message it answers; it does not reproduce it. The
# character cap keeps a long original down to about two lines at a usual pane
# width, and `.msg-quote` caps the height for every other width.
QUOTE_PREVIEW_LEN = 120
QUOTE_UNAVAILABLE = "message unavailable"

# How long a jumped-to message stays lit, and how long it then takes to fade.
# The landing is instant and the fade is slow: the eye is drawn by the change,
# and then given time to find it.
FLASH_HOLD = 0.25
FLASH_FADE = 1.0


class Row(NamedTuple):
    """One stop of the ↑/↓ selection cursor.

    An ordinary message is one stop. A reply is two, because the quote it
    carries points at a different message than the reply itself does, and
    Enter has to be able to mean "the one being answered".
    """

    message_id: int
    quote: bool = False


class SpaceRow(ListItem):
    def __init__(self, label: Label, space_id: int) -> None:
        super().__init__(label)
        self.space_id = space_id
        self.space_label = label


class ChannelRow(ListItem):
    def __init__(self, label: Label, channel_id: int) -> None:
        super().__init__(label)
        self.channel_id = channel_id
        self.channel_label = label


class SpaceList(ListView):
    """Level 1. Highlighting a space repaints level 2; Enter/→ moves focus
    there."""

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("right", "select_cursor", "Channels", show=False),
        Binding("l", "select_cursor", "Channels", show=False),
    ]


class ChannelList(ListView):
    """Level 2. Enter/→ opens the channel; ← goes back to level 1."""

    class FocusSpaces(Message):
        pass

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("right", "select_cursor", "Open", show=False),
        Binding("l", "select_cursor", "Open", show=False),
        Binding("left", "back_to_spaces", "Servers", show=False),
        Binding("h", "back_to_spaces", "Servers", show=False),
    ]

    def action_back_to_spaces(self) -> None:
        self.post_message(self.FocusSpaces())


class MessageBlock(Vertical):
    """One message — and, when it answers another, the quote of the message it
    answers, drawn tight above it.

    The pieces are deliberately separate widgets. Textual's double-click
    selects the whole widget it lands on (`Widget._on_click`, `chain == 2`), so
    one widget holding everything would hand you the sender name and the
    timestamp every time you tried to grab the text. Split, a double-click on
    the body copies just the message, one on the header just the attribution,
    and one on the quote just what was answered.

    The quote lives *inside* the block rather than above it so the one-line gap
    between messages (`.msg { margin-top: 1 }`) falls above the pair: a quote
    and its reply read as a single unit, separate messages do not. That in turn
    is why the header and body need a wrapper of their own — the selection
    cursor has to light up the message without lighting up the quote, because
    they are two different stops.
    """

    def __init__(self, item, quote: Text | None = None) -> None:
        super().__init__(classes="msg out" if item.out else "msg")
        self.quote_row = (
            Static(quote, classes="msg-quote") if quote is not None else None
        )
        self._header = Static(_render_header(item), classes="msg-header")
        self._body = Static(_render_body(item), classes="msg-body")
        self.message_row = Vertical(self._header, self._body, classes="msg-main")
        self._flash_timer = None

    def compose(self) -> ComposeResult:
        if self.quote_row is not None:
            yield self.quote_row
        yield self.message_row

    def update(self, item) -> None:
        self._header.update(_render_header(item))
        self._body.update(_render_body(item))

    def update_quote(self, quote: Text) -> None:
        if self.quote_row is not None:
            self.quote_row.update(quote)

    def flash(self) -> None:
        """Light this message up, then let it fade — the tail of a jump.

        Two classes rather than one, because Textual reads `transition` from
        the styles that are in force *after* a change (`Stylesheet.replace_
        rules`): a single class carrying both the colour and the fade would
        fade in as well, and a landing that arrives gradually is exactly what
        a flash must not do. So the colour lands with no transition in scope,
        and leaves with one.
        """
        if self._flash_timer is not None:
            self._flash_timer.stop()  # a second jump here restarts the flash
        self.remove_class("flash-out", update=False)
        self.add_class("flash-in")
        self._flash_timer = self.set_timer(FLASH_HOLD, self._fade_flash)

    def _fade_flash(self) -> None:
        # One style update, not two: the fade only happens if the transition
        # is already in force at the moment the colour goes away.
        self.add_class("flash-out", update=False)
        self.remove_class("flash-in")
        self._flash_timer = self.set_timer(FLASH_FADE, self._end_flash)

    def _end_flash(self) -> None:
        self._flash_timer = None
        self.remove_class("flash-out")


class MessagePane(VerticalScroll):
    """Message scroller that announces when the user reaches either end, so
    history can be paged in the direction they are actually reading.

    Having focus IS message-selection mode: nothing else in the app ever
    focuses this pane, so ↑/↓ can walk the conversation stop by stop instead
    of scrolling it by lines. → answers the message under the cursor, ←
    rewrites it when it is one of yours, and Enter follows a quote back to the
    message it came from.
    """

    BINDINGS = [
        Binding("up", "move(-1)", "Older", show=False),
        Binding("down", "move(1)", "Newer", show=False),
        # ScrollableContainer, further up the MRO, binds these to page_up and
        # page_down: they move the viewport and leave the cursor exactly where
        # it was, so the next ↑ or ↓ yanks the pane back to it. Taking the keys
        # here is what keeps the two together — while this pane has focus the
        # screen's own PgUp binding never saw them.
        Binding("pageup", "page(-1)", "Page up", show=False),
        Binding("pagedown", "page(1)", "Page down", show=False),
        Binding("right", "reply", "Reply"),
        Binding("left", "edit", "Edit"),
        Binding("enter", "jump", "Original"),
        Binding("escape", "cancel", "Cancel"),
    ]

    class NearTop(Message):
        pass

    class NearBottom(Message):
        pass

    class AtBottom(Message):
        pass

    class SelectMove(Message):
        def __init__(self, delta: int) -> None:
            super().__init__()
            self.delta = delta

    class SelectPage(Message):
        def __init__(self, delta: int) -> None:
            super().__init__()
            self.delta = delta

    class SelectReply(Message):
        pass

    class SelectEdit(Message):
        pass

    class SelectJump(Message):
        pass

    class SelectCancel(Message):
        pass

    def action_move(self, delta: int) -> None:
        self.post_message(self.SelectMove(delta))

    def action_page(self, delta: int) -> None:
        self.post_message(self.SelectPage(delta))

    def action_reply(self) -> None:
        self.post_message(self.SelectReply())

    def action_edit(self) -> None:
        self.post_message(self.SelectEdit())

    def action_jump(self) -> None:
        self.post_message(self.SelectJump())

    def action_cancel(self) -> None:
        self.post_message(self.SelectCancel())

    @property
    def at_bottom(self) -> bool:
        return self.scroll_y >= self.max_scroll_y - 1

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if new_value < 3 and new_value < old_value:
            self.post_message(self.NearTop())
        if new_value > old_value and self.at_bottom:
            # Two announcements from one gesture, because reaching the bottom
            # means two unrelated things: there is nothing new left to point
            # at, and there may be more history to fetch.
            self.post_message(self.AtBottom())
            self.post_message(self.NearBottom())


class Composer(TextArea):
    """The message input. Enter sends, Ctrl+J breaks the line. The box grows
    with its text up to MAX_LINES rows and then scrolls, keeping the cursor
    CURSOR_ROW rows from the top so a few lines of context show on each side.

    When empty, navigation keys act on the conversation instead of the
    (nonexistent) text: Left returns to the channel list, Up starts picking a
    message to answer or rewrite, Home/End jump to the top/bottom of the
    conversation."""

    MAX_LINES = 7
    # Visual row the cursor rests on while scrolling through a long draft:
    # three lines above it, three below.
    CURSOR_ROW = 3

    BINDINGS = [
        # TextArea binds these to move the cursor a page; the draft is never
        # more than a few lines, so they keep scrolling the conversation.
        Binding("pageup", "screen.scroll_messages(-1)", "Scroll msgs", show=False),
        Binding("pagedown", "screen.scroll_messages(1)", "Scroll msgs", show=False),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(soft_wrap=True, tab_behavior="focus", **kwargs)
        # The message the next send answers, and the one the next send
        # rewrites instead of sending. They live here, not on the screen,
        # because _on_key has to decide synchronously whether Escape disarms
        # one of them or walks out to the sidebar. Never both at once.
        self.reply_to: int | None = None
        self.editing: int | None = None

    class Submitted(Message):
        def __init__(self, composer: Composer, value: str) -> None:
            super().__init__()
            self.composer = composer
            self.value = value

    class FocusChannels(Message):
        pass

    class SelectMessages(Message):
        pass

    class CancelReply(Message):
        pass

    class CancelEdit(Message):
        pass

    class ScrollRequest(Message):
        def __init__(self, to_end: bool) -> None:
            super().__init__()
            self.to_end = to_end

    def clear(self) -> None:
        self.text = ""

    def set_text(self, text: str) -> None:
        """Replace the draft and park the cursor after it."""
        self.text = text
        self.move_cursor(self.document.end)

    async def _on_key(self, event: events.Key) -> None:
        # TextArea inserts a newline on Enter before any binding can run, so
        # both keys are settled here: Enter sends, Ctrl+J (the terminal's
        # literal newline) breaks the line.
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self, self.text))
            return
        if event.key == "ctrl+j":
            event.stop()
            event.prevent_default()
            start, end = self.selection
            self.replace("\n", start, end, maintain_selection_offset=False)
            return
        if event.key == "escape" and (
            self.reply_to is not None or self.editing is not None
        ):
            # Swallowing the key here is what beats the screen's escape→sidebar
            # binding, and it only happens while one of the two is armed:
            # cancelling the thing you just aimed at is the nearer intent.
            event.stop()
            event.prevent_default()
            self.post_message(
                self.CancelEdit() if self.editing is not None else self.CancelReply()
            )
            return
        if not self.text and event.key in ("left", "up", "home", "end"):
            event.stop()
            event.prevent_default()
            if event.key == "left":
                self.post_message(self.FocusChannels())
            elif event.key == "up":
                self.post_message(self.SelectMessages())
            else:
                self.post_message(self.ScrollRequest(to_end=event.key == "end"))
            return
        await super()._on_key(event)

    # -- Growing with the draft ----------------------------------------------

    def on_text_area_changed(self) -> None:
        self._fit_height()

    def _on_resize(self) -> None:
        # After TextArea has re-wrapped: a narrower box puts the same text
        # on more rows.
        super()._on_resize()
        self._fit_height()

    def _fit_height(self) -> None:
        # wrapped_document counts visual rows, so a single long line that
        # wraps grows the box just like a real line break does.
        rows = max(1, self.wrapped_document.height)
        self.styles.height = min(rows, self.MAX_LINES)

    def scroll_cursor_visible(
        self, center: bool = False, animate: bool = False
    ) -> Offset:
        """Keep the cursor CURSOR_ROW rows below the top edge. Near the ends
        of the draft the scroll clamps, so the cursor simply sits wherever
        the first or last row puts it."""
        self._recompute_cursor_offset()
        _, row = self._cursor_offset
        self.scroll_to(y=row - self.CURSOR_ROW, animate=False, force=True)
        return self.scroll_offset


class ChatScreen(Screen):
    BINDINGS = [
        Binding("escape", "focus_sidebar", "Sidebar"),
        # priority=True: the composer's TextArea binds ctrl+k natively
        # (delete-to-end-of-line) and would otherwise swallow it.
        Binding("ctrl+k", "search", "Search", priority=True),
        Binding("ctrl+r", "refresh", "Refresh"),
        # The composer re-binds PgUp/PgDn to these, so they work while typing.
        Binding("pageup", "scroll_messages(-1)", "Scroll msgs", show=False),
        Binding("pagedown", "scroll_messages(1)", "Scroll msgs", show=False),
    ]

    class Incoming(Message):
        def __init__(self, item) -> None:
            super().__init__()
            self.item = item

    class Edited(Message):
        def __init__(self, item) -> None:
            super().__init__()
            self.item = item

    class Deleted(Message):
        def __init__(self, channel_id: int, message_id: int) -> None:
            super().__init__()
            self.channel_id = channel_id
            self.message_id = message_id

    class Typing(Message):
        def __init__(self, channel_id: int, name: str) -> None:
            super().__init__()
            self.channel_id = channel_id
            self.name = name

    class DirsChanged(Message):
        pass

    class Connection(Message):
        def __init__(self, state: str, reason: str) -> None:
            super().__init__()
            self.state = state
            self.reason = reason

    # A dropped socket usually resumes within a second; only a drop that
    # outlasts this is worth telling the reader about.
    RECONNECT_GRACE = 4

    def __init__(self) -> None:
        super().__init__()
        self.spaces: list[GuildItem] = []
        self.channels: list[ChannelItem] = []  # level 2, current space only
        self.current_space_id: int | None = None
        self.current_channel: ChannelItem | None = None
        self._space_labels: dict[int, Label] = {}
        self._channel_labels: dict[int, Label] = {}
        self._msg_widgets: dict[int, MessageBlock] = {}
        self._msg_items: dict[int, object] = {}
        # Message-selection cursor; None means the pane isn't in that mode.
        self._selected_row: Row | None = None
        self._loading_channel_id: int | None = None
        self._live_buffer: list = []
        # Transient typing hints: channel_id -> (names, timer).
        self._typing: dict[int, tuple[set[str], object]] = {}
        # One history page at a time, and only where there is more to get.
        self._paging = False
        self._history_exhausted: set[int] = set()
        # Whether the pane holds the newest messages. False after a jump into
        # the past, which is the whole reason live messages can't simply be
        # appended to whatever is on screen.
        self._at_live_edge = True
        self._reconnect_timer = None

    @property
    def _selected_id(self) -> int | None:
        """The message the cursor stands on, whichever of its rows that is."""
        return self._selected_row.message_id if self._selected_row else None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("", id="connection-banner", classes="hidden")
        with Horizontal(id="main"):
            yield SpaceList(id="spaces")
            yield ChannelList(id="channels")
            with Vertical(id="content"):
                yield Static("", id="channel-title")
                yield MessagePane(id="messages")
                yield Static("", id="activity")
                yield Static("↓ new messages ↓", id="new-msg-pill", classes="hidden")
                yield Composer(
                    placeholder=(
                        "Type a message — Enter to send, Ctrl+J for a new line, "
                        "Esc for the sidebar"
                    ),
                    id="composer",
                )
        yield Footer()

    def on_mount(self) -> None:
        service = self.app.service
        service.on_message = lambda item: self.post_message(self.Incoming(item))
        service.on_edit = lambda item: self.post_message(self.Edited(item))
        service.on_delete = lambda cid, mid: self.post_message(self.Deleted(cid, mid))
        service.on_typing = lambda cid, name: self.post_message(self.Typing(cid, name))
        service.on_dirs_changed = lambda: self.post_message(self.DirsChanged())
        service.on_connection = lambda state, reason: self.post_message(
            self.Connection(state, reason)
        )
        self.reload_sidebar()

    # -- Connection state ------------------------------------------------------

    def on_chat_screen_connection(self, event: Connection) -> None:
        self._cancel_reconnect_timer()
        if event.state == UP:
            self._set_banner(None)
        elif event.state == DOWN:
            # Don't flash the banner for a resume that takes a second.
            self._reconnect_timer = self.set_timer(
                self.RECONNECT_GRACE,
                lambda: self._set_banner(
                    "Reconnecting to Discord — messages may be missing…", "warning"
                ),
            )
        elif event.state == LOST:
            self._set_banner(
                "Disconnected from Discord. Restart dstui — if it keeps failing, "
                f"your token was revoked ({event.reason}).",
                "error",
            )

    def _cancel_reconnect_timer(self) -> None:
        if self._reconnect_timer is not None:
            self._reconnect_timer.stop()
            self._reconnect_timer = None

    def _set_banner(self, text: str | None, severity: str = "warning") -> None:
        banner = self.query_one("#connection-banner", Static)
        banner.set_class(text is None, "hidden")
        banner.set_class(severity == "error", "fatal")
        if text is not None:
            # Plain Text: the reason comes from an exception message.
            banner.update(Text(text))

    # -- Level 1: spaces -------------------------------------------------------

    def reload_sidebar(self) -> None:
        """Repaint level 1 from the service cache (no network)."""
        service = self.app.service
        try:
            guilds = service.list_guilds()
        except Exception as exc:
            self.notify(
                f"Could not list servers: {exc}", severity="error", markup=False
            )
            guilds = []
        self.spaces = [GuildItem(id=PERSO_ID, name="Perso")] + guilds
        self._refresh_perso_badge()
        target = PERSO_ID if self.current_space_id is None else self.current_space_id
        if not any(s.id == target for s in self.spaces):
            target = PERSO_ID  # the server we were in is gone
        self.run_worker(self._repaint_spaces(target), exclusive=True, group="spaces")
        self._show_space(target)
        if self.current_channel is None:
            self.query_one("#spaces", SpaceList).focus()

    async def _repaint_spaces(self, target: int) -> None:
        space_list = self.query_one("#spaces", SpaceList)
        self._space_labels = {}
        rows = []
        for space in self.spaces:
            label = Label(self._space_label(space))
            self._space_labels[space.id] = label
            rows.append(SpaceRow(label, space.id))
        await space_list.clear()
        if not rows:
            return
        await space_list.extend(rows)
        index = next(i for i, s in enumerate(self.spaces) if s.id == target)
        _highlight(space_list, index)

    def _refresh_perso_badge(self) -> None:
        perso = self.spaces[0]
        perso.unread = False
        perso.mentions = 0
        try:
            for dm in self.app.service.list_dms():
                perso.unread = perso.unread or dm.unread
                perso.mentions += dm.mentions
        except Exception:
            pass

    def _space_label(self, space: GuildItem) -> Text:
        icon = "★ " if space.id == PERSO_ID else "▸ "
        style = "bold" if space.unread else ""
        text = Text.assemble((icon, "dim"), (space.name, style))
        if space.mentions:
            text.append(f" ({space.mentions})", style="bold red")
        elif space.unread:
            text.append(" •", style="bold yellow")
        text.truncate(60)
        return text

    def _refresh_space_row(self, space: GuildItem) -> None:
        label = self._space_labels.get(space.id)
        if label is not None:
            label.update(self._space_label(space))

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        # Browsing level 1 repaints level 2 without opening anything.
        if isinstance(event.item, SpaceRow) and event.item.space_id != (
            self.current_space_id
        ):
            self._show_space(event.item.space_id)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        item = event.item
        if isinstance(item, SpaceRow):
            self._show_space(item.space_id)
            self.query_one("#channels", ChannelList).focus()
        elif isinstance(item, ChannelRow):
            channel = self._find_channel(item.channel_id)
            if channel is not None:
                self._open_channel(channel)

    # -- Level 2: channels -----------------------------------------------------

    def _show_space(self, space_id: int, select_id: int | None = None) -> None:
        """Point level 2 at a space. `self.channels` updates immediately; the
        rows are rebuilt in a worker because mounting them is asynchronous."""
        self.current_space_id = space_id
        service = self.app.service
        try:
            if space_id == PERSO_ID:
                self.channels = service.list_dms()
            else:
                self.channels = service.list_guild_channels(space_id)
        except Exception as exc:
            self.notify(
                f"Could not list channels: {exc}", severity="error", markup=False
            )
            self.channels = []
        self.run_worker(
            self._repaint_channels(select_id), exclusive=True, group="channels"
        )

    async def _repaint_channels(self, select_id: int | None = None) -> None:
        channel_list = self.query_one("#channels", ChannelList)
        self._channel_labels = {}
        rows = []
        for channel in self.channels:
            label = Label(self._channel_label(channel))
            self._channel_labels[channel.id] = label
            rows.append(ChannelRow(label, channel.id))
        await channel_list.clear()
        if not rows:
            return
        # One batched mount rather than N appends: each append is its own DOM
        # update, and the column visibly flickers through the intermediate
        # states.
        await channel_list.extend(rows)
        if select_id is None and self.current_channel is not None:
            select_id = self.current_channel.id
        _highlight(
            channel_list,
            next((i for i, c in enumerate(self.channels) if c.id == select_id), 0),
        )

    def _channel_label(self, channel: ChannelItem) -> Text:
        style = "bold" if channel.unread else ""
        text = Text(channel.label, style=style)
        if channel.mentions:
            text.append(f" ({channel.mentions})", style="bold red")
        elif channel.unread:
            text.append(" •", style="bold yellow")
        typing = self._typing.get(channel.id)
        if typing is not None:
            text.append("\n")
            text.append(
                _typing_text(typing[0])[:SIDEBAR_PREVIEW_LEN], style="italic cyan"
            )
        elif channel.last_message:
            text.append("\n")
            text.append(channel.last_message[:SIDEBAR_PREVIEW_LEN], style="dim")
        text.truncate(200)
        return text

    def _refresh_channel_row(self, channel: ChannelItem) -> None:
        label = self._channel_labels.get(channel.id)
        if label is not None:
            label.update(self._channel_label(channel))

    def _find_channel(self, channel_id: int) -> ChannelItem | None:
        for channel in self.channels:
            if channel.id == channel_id:
                return channel
        return None

    # -- Opening a conversation ------------------------------------------------

    def _open_channel(self, channel: ChannelItem) -> None:
        composer = self.query_one("#composer", Composer)
        if self.current_channel is not None and channel.id == self.current_channel.id:
            composer.focus()
            return
        self.current_channel = channel
        self._set_title(channel)
        composer.disabled = not channel.can_send
        composer.placeholder = (
            "Type a message — Enter to send, Esc for the sidebar"
            if channel.can_send
            else "You cannot send messages in this channel"
        )
        if channel.can_send:
            composer.focus()
        self._refresh_activity()
        self.run_worker(self._load_history(channel.id), exclusive=True, group="history")

    def _set_title(self, channel: ChannelItem | None) -> None:
        title = self.query_one("#channel-title", Static)
        if channel is None:
            title.update("")
            return
        text = Text(channel.label, style="bold")
        if channel.guild_name:
            text.append(f"  ({channel.guild_name})", style="dim")
        elif channel.kind == GROUP:
            text.append("  (group)", style="dim")
        elif channel.kind == DM:
            text.append("  (direct message)", style="dim")
        title.update(text)

    async def _load_history(self, channel_id: int, around_id: int = 0) -> None:
        """Fill the pane from nothing: the newest page, or — with `around_id` —
        a window of history centred on one message.

        A jump replaces the pane instead of splicing its window into what was
        already there. Splicing would leave a stretch of unloaded history
        between the two ranges and draw them as if they were adjacent; closing
        that gap means requests nobody asked for. A replaced pane is honest
        about what it holds, and scrolling either way fills it a page at a
        time.
        """
        container = self.query_one("#messages", MessagePane)
        # Every marker points at widgets this reload is about to destroy.
        self._select_row(None)
        self._set_reply_target(None)
        self._set_edit_target(None)
        await container.remove_children()
        self._msg_widgets.clear()
        self._msg_items.clear()
        self._set_pill(False)
        self._loading_channel_id = channel_id
        self._live_buffer = []
        # Whatever was known about the far end of this channel described the
        # old range, not the one about to be loaded.
        self._history_exhausted.discard(channel_id)
        try:
            if around_id:
                messages = await self.app.service.fetch_around(channel_id, around_id)
            else:
                messages = await self.app.service.fetch_history(channel_id)
        except Exception as exc:
            self.notify(
                f"Could not load messages: {exc}", severity="error", markup=False
            )
            return
        finally:
            self._loading_channel_id = None
        if self.current_channel is None or channel_id != self.current_channel.id:
            return  # user already moved on
        # A window from the past stops short of the newest message, so the
        # bottom of the pane is no longer where live messages belong.
        self._at_live_edge = not around_id
        # One batched mount rather than one per message: each mount is its own
        # DOM update, and a page of them means a page of layout passes before
        # anything is on screen. It is also what gives the widgets a size in
        # time for a jump to have something to centre on.
        widgets = self._new_blocks(messages)
        if widgets:
            await container.mount(*widgets)
        if around_id:
            # Anything live that arrived mid-fetch sits after history this
            # window doesn't hold; the pill says it's down there.
            if self._live_buffer:
                self._set_pill(True)
            self._live_buffer = []
            self._resolve_quotes()
            # After a refresh, so the widgets have been laid out and there is
            # a height to centre against.
            self.call_after_refresh(self._land_on, around_id)
            return
        # Live messages that arrived mid-fetch are newer than history; the
        # id-based dedup in _append_message absorbs any overlap.
        for item in sorted(self._live_buffer, key=lambda m: m.id):
            self._append_message(item)
        self._live_buffer = []
        self._resolve_quotes()
        container.scroll_end(animate=False)
        self._mark_channel_read(channel_id)

    def _mark_channel_read(self, channel_id: int) -> None:
        channel = self._find_channel(channel_id)
        if channel is not None and (channel.unread or channel.mentions):
            channel.unread = False
            channel.mentions = 0
            self._refresh_channel_row(channel)
            self._refresh_space_badges()
        self.run_worker(self.app.service.mark_read(channel_id), group="read")

    def _refresh_space_badges(self) -> None:
        if self.current_space_id is None:
            return
        space = next((s for s in self.spaces if s.id == self.current_space_id), None)
        if space is None:
            return
        if space.id == PERSO_ID:
            self._refresh_perso_badge()
        else:
            space.unread = any(c.unread for c in self.channels)
            space.mentions = sum(c.mentions for c in self.channels)
        self._refresh_space_row(space)

    # -- Messages --------------------------------------------------------------

    def _new_blocks(self, items) -> list[MessageBlock]:
        """Build the blocks for a page, skipping what the pane already holds."""
        widgets = []
        for item in items:
            if item.id in self._msg_widgets:
                continue
            widget = MessageBlock(item, self._quote_of(item))
            self._msg_widgets[item.id] = widget
            self._msg_items[item.id] = item
            widgets.append(widget)
        return widgets

    def _append_message(self, item) -> None:
        widgets = self._new_blocks([item])
        if widgets:
            self.query_one("#messages", MessagePane).mount(*widgets)

    def _quote_of(self, item) -> Text | None:
        """The quote a reply carries, or None when it answers nothing.

        Sources cheapest first: what the service already resolved out of the
        payload or the client's message cache, then the messages this screen
        happens to be holding. There is no fetch anywhere in this path — a
        quote is context, and context is not worth a request.
        """
        if not item.is_reply:
            return None
        sender, text = item.reply_to_sender, item.reply_to_text
        out = item.reply_to_out
        if not sender:
            original = self._msg_items.get(item.reply_to_id)
            if original is not None:
                sender, text, out = original.sender, original.text, original.out
        return _render_quote(sender, text, out)

    def _resolve_quotes(self) -> None:
        """Fill in quotes that had nothing to show when they were drawn.

        A page of history often carries the very message a quote above it
        couldn't name. A placeholder that stays wrong while the answer is on
        screen is worse than one that was never needed.
        """
        for message_id, item in self._msg_items.items():
            if not item.is_reply or item.reply_to_sender:
                continue
            original = self._msg_items.get(item.reply_to_id)
            block = self._msg_widgets.get(message_id)
            if original is not None and block is not None:
                block.update_quote(
                    _render_quote(original.sender, original.text, original.out)
                )

    def _set_pill(self, visible: bool) -> None:
        self.query_one("#new-msg-pill", Static).set_class(not visible, "hidden")

    def on_message_pane_at_bottom(self, event: MessagePane.AtBottom) -> None:
        self._set_pill(False)

    def on_message_pane_near_top(self, event: MessagePane.NearTop) -> None:
        self.run_worker(self._load_older(), exclusive=True, group="paging")

    def on_message_pane_near_bottom(self, event: MessagePane.NearBottom) -> None:
        self.run_worker(self._load_newer(), exclusive=True, group="paging")

    def _page_channel(self) -> ChannelItem | None:
        """The channel a history page may be fetched for, or None.

        One page per scroll gesture, in either direction: `_paging` is what
        keeps a scroll that sits on a boundary from asking again while the
        first request is still in the air, and an empty pane has no boundary
        to ask about yet.
        """
        channel = self.current_channel
        if (
            self._paging
            or channel is None
            or self._loading_channel_id is not None
            or not self._msg_items
        ):
            return None
        return channel

    async def _load_older(self) -> None:
        channel = self._page_channel()
        if channel is None or channel.id in self._history_exhausted:
            return
        self._paging = True
        channel_id = channel.id
        try:
            oldest = min(self._msg_items)
            older = await self.app.service.fetch_history(channel_id, before_id=oldest)
            if self.current_channel is None or channel_id != self.current_channel.id:
                return
            if not older:
                self._history_exhausted.add(channel_id)
                return
            container = self.query_one("#messages", MessagePane)
            widgets = self._new_blocks(older)
            if widgets:
                await container.mount(*widgets, before=0)
                self._resolve_quotes()
                # Keep the previously-oldest message in view so the reader
                # doesn't lose their place when content grows above. After a
                # refresh, because a widget mounted a moment ago still has no
                # height, and an anchor measured against nothing is no anchor.
                anchor = self._msg_widgets.get(oldest)
                if anchor is not None:
                    container.call_after_refresh(
                        container.scroll_to_widget, anchor, top=True, animate=False
                    )
        except Exception as exc:
            self.notify(
                f"Could not load older messages: {exc}",
                severity="error",
                markup=False,
            )
        finally:
            self._paging = False

    async def _load_newer(self) -> None:
        """The mirror of _load_older, for a reader who jumped into the past.

        Nothing is anchored here, deliberately: content mounted below the fold
        cannot move what is above it, so the view stays exactly where it was.
        Growth at the top is the only side that has to be compensated for.
        """
        channel = self._page_channel()
        if channel is None or self._at_live_edge:
            return
        self._paging = True
        channel_id = channel.id
        try:
            newest = max(self._msg_items)
            newer = await self.app.service.fetch_history(channel_id, after_id=newest)
            if self.current_channel is None or channel_id != self.current_channel.id:
                return
            if not newer:
                # Caught up with the present: live messages belong at the
                # bottom of this pane again.
                self._at_live_edge = True
                return
            container = self.query_one("#messages", MessagePane)
            widgets = self._new_blocks(newer)
            if widgets:
                await container.mount(*widgets)
                self._resolve_quotes()
        except Exception as exc:
            self.notify(
                f"Could not load newer messages: {exc}",
                severity="error",
                markup=False,
            )
        finally:
            self._paging = False

    def on_chat_screen_incoming(self, event: Incoming) -> None:
        item = event.item
        self._clear_typing_for(item.channel_id, item.sender)
        open_id = self.current_channel.id if self.current_channel else None
        channel = self._find_channel(item.channel_id)
        if channel is not None:
            channel.last_message = item.text.replace("\n", " ") or (
                "[attachment]" if item.attachments else ""
            )
            channel.last_message_id = item.id
            if not item.out and item.channel_id != open_id:
                channel.unread = True
            self._refresh_channel_row(channel)
            self._refresh_space_badges()
        elif not item.out:
            # A channel outside the visible space — repaint level 1 badges the
            # cheap way, from the service cache.
            self._refresh_hidden_space_badges()
        if item.channel_id != open_id:
            return
        if self._loading_channel_id == item.channel_id:
            self._live_buffer.append(item)
            return
        if not self._at_live_edge:
            # The pane is a window into the past. This message follows history
            # that isn't loaded, so putting it at the bottom would claim it
            # came right after the message above it.
            self._set_pill(True)
            if not item.out:
                self._mark_channel_read(item.channel_id)
            return
        pane = self.query_one("#messages", MessagePane)
        was_at_bottom = pane.at_bottom
        self._append_message(item)
        if was_at_bottom or item.out:
            pane.scroll_end(animate=False)
        else:
            self._set_pill(True)  # reading older messages — don't yank the view
        if not item.out:
            self._mark_channel_read(item.channel_id)

    def _refresh_hidden_space_badges(self) -> None:
        try:
            fresh = {g.id: g for g in self.app.service.list_guilds()}
        except Exception:
            return
        for space in self.spaces:
            if space.id == PERSO_ID:
                self._refresh_perso_badge()
            elif space.id in fresh:
                space.unread = fresh[space.id].unread
                space.mentions = fresh[space.id].mentions
            self._refresh_space_row(space)

    def on_chat_screen_edited(self, event: Edited) -> None:
        item = event.item
        widget = self._msg_widgets.get(item.id)
        open_id = self.current_channel.id if self.current_channel else None
        if widget is not None and item.channel_id == open_id:
            self._msg_items[item.id] = item
            widget.update(item)
        channel = self._find_channel(item.channel_id)
        if channel is not None and item.id == channel.last_message_id:
            channel.last_message = item.text.replace("\n", " ")
            self._refresh_channel_row(channel)

    def on_chat_screen_deleted(self, event: Deleted) -> None:
        widget = self._msg_widgets.pop(event.message_id, None)
        self._msg_items.pop(event.message_id, None)
        if widget is not None:
            widget.remove()
        # An armed reply or edit aimed at a message that no longer exists would
        # only fail at send time, long after the reader could tell why.
        composer = self.query_one("#composer", Composer)
        if composer.reply_to == event.message_id:
            self._set_reply_target(None)
        if composer.editing == event.message_id:
            self._set_edit_target(None)
        if self._selected_id == event.message_id:
            self._select_row(None)

    def on_chat_screen_dirs_changed(self, event: DirsChanged) -> None:
        self.reload_sidebar()

    # -- Typing hints ----------------------------------------------------------

    def on_chat_screen_typing(self, event: Typing) -> None:
        names, timer = self._typing.get(event.channel_id, (set(), None))
        if timer is not None:
            timer.stop()
        names = set(names) | {event.name}
        # Discord typing indicators expire after 10s unless renewed.
        new_timer = self.set_timer(
            10, lambda cid=event.channel_id: self._clear_typing(cid)
        )
        self._typing[event.channel_id] = (names, new_timer)
        self._after_typing_change(event.channel_id)

    def _clear_typing(self, channel_id: int) -> None:
        if self._typing.pop(channel_id, None) is None:
            return
        self._after_typing_change(channel_id)

    def _clear_typing_for(self, channel_id: int, sender: str) -> None:
        """A message from someone ends their typing hint."""
        entry = self._typing.get(channel_id)
        if entry is None or sender not in entry[0]:
            return
        names = entry[0] - {sender}
        if names:
            self._typing[channel_id] = (names, entry[1])
        else:
            entry[1].stop()
            del self._typing[channel_id]
        self._after_typing_change(channel_id)

    def _after_typing_change(self, channel_id: int) -> None:
        channel = self._find_channel(channel_id)
        if channel is not None:
            self._refresh_channel_row(channel)
        if self.current_channel is not None and channel_id == self.current_channel.id:
            self._refresh_activity()

    def _refresh_activity(self) -> None:
        entry = (
            self._typing.get(self.current_channel.id)
            if self.current_channel is not None
            else None
        )
        self.query_one("#activity", Static).update(
            Text(_typing_text(entry[0]), style="italic cyan") if entry else ""
        )

    # -- Selecting a message to answer, rewrite or follow ----------------------

    def _rows(self) -> list[Row]:
        """Every selection stop, oldest first.

        A reply contributes the quote it carries before itself, which is the
        order they are drawn in and therefore the order ↑/↓ has to walk them.
        """
        rows: list[Row] = []
        for message_id in sorted(self._msg_items):
            if self._msg_items[message_id].is_reply:
                rows.append(Row(message_id, quote=True))
            rows.append(Row(message_id))
        return rows

    def _row_widget(self, row: Row | None) -> Widget | None:
        """The widget a row lights up — the quote, or the message proper.

        Never the block that holds both: it holds both.
        """
        if row is None:
            return None
        block = self._msg_widgets.get(row.message_id)
        if block is None:
            return None
        return block.quote_row if row.quote else block.message_row

    def _target_of(self, row: Row | None) -> int | None:
        """The message a row's keys act on.

        On a quote row that is the message being *answered*, not the one doing
        the answering: the quote stands in for the original everywhere, so →
        replies to it and ← rewrites it, the same message Enter travels to.
        One row, one subject. A reply whose reference Discord couldn't even
        name has no subject, and every key on it does nothing.
        """
        if row is None:
            return None
        if not row.quote:
            return row.message_id
        item = self._msg_items.get(row.message_id)
        if item is None:
            return None
        return item.reply_to_id or None

    def _visible_rows(self, rows: list[Row]) -> list[Row]:
        """Of `rows`, the ones the reader can actually see.

        Screen regions, not line arithmetic: how tall a row draws depends on
        how its text wrapped, and only the layout knows that. Textual keeps a
        region for every laid-out widget whether or not it is on screen — one
        above the fold simply has a negative y — so the question is one
        intersection per row. A widget mounted a moment ago has no region at
        all and is correctly nowhere; every caller has a fallback for that.
        """
        window = self.query_one("#messages", MessagePane).scrollable_content_region
        visible = []
        for row in rows:
            widget = self._row_widget(row)
            if widget is not None and widget.region.overlaps(window):
                visible.append(row)
        return visible

    def _reading_row(self, rows: list[Row]) -> Row:
        """Where the cursor belongs when it is not anywhere useful yet.

        The last row on screen: a conversation is read from the bottom, so ↑
        from there walks back through what the reader is actually looking at.
        The newest message is only that row while the pane rests at the live
        edge — after paging it can be far below the fold, and starting there
        would answer Up by throwing the view back to the end.

        A pane with no measurable geometry (mounted a moment ago, nothing laid
        out) names no visible row; the newest message is the honest fallback,
        because that is where a fresh pane rests.
        """
        visible = self._visible_rows(rows)
        return visible[-1] if visible else rows[-1]

    def _select_row(self, row: Row | None, scroll: bool = True) -> None:
        """Move the selection cursor, keeping it inside the visible pane.

        `scroll=False` is for the one caller that has its own opinion about
        where the pane should come to rest: keeping a row visible and centring
        on it are different requests, and the deferred scroll this makes would
        otherwise land last and win.
        """
        previous = self._row_widget(self._selected_row)
        if previous is not None:
            previous.remove_class("selected")
        self._selected_row = row
        widget = self._row_widget(row)
        if widget is not None:
            widget.add_class("selected")
            if scroll:
                self.query_one("#messages", MessagePane).scroll_to_widget(
                    widget, animate=False
                )

    def _set_reply_target(self, message_id: int | None) -> None:
        """Arm (or clear) the reply, moving the border along with it."""
        composer = self.query_one("#composer", Composer)
        previous = self._msg_widgets.get(composer.reply_to)
        if previous is not None:
            previous.remove_class("replying")
        composer.reply_to = message_id
        widget = self._msg_widgets.get(message_id)
        if widget is not None:
            widget.add_class("replying")

    def _set_edit_target(self, message_id: int | None) -> None:
        """Arm (or clear) the edit, moving the mark along with it."""
        composer = self.query_one("#composer", Composer)
        previous = self._msg_widgets.get(composer.editing)
        if previous is not None:
            previous.remove_class("editing")
        composer.editing = message_id
        widget = self._msg_widgets.get(message_id)
        if widget is not None:
            widget.add_class("editing")

    def _leave_selection(self) -> None:
        self._select_row(None)
        self.query_one("#composer", Composer).focus()

    def on_composer_select_messages(self, event: Composer.SelectMessages) -> None:
        rows = self._rows()
        if not rows:
            return
        # scroll=False: the reader paged to what they are looking at on
        # purpose. Entering selection mode brings the cursor to them, never
        # the view to the cursor.
        self._select_row(self._reading_row(rows), scroll=False)
        self.query_one("#messages", MessagePane).focus()

    def on_message_pane_select_move(self, event: MessagePane.SelectMove) -> None:
        rows = self._rows()
        if not rows:
            return
        if self._selected_row not in rows:
            # Focus arrived some other way (Tab) — ↑/↓ still mean the same
            # thing, so start where Up from the composer starts.
            self._select_row(self._reading_row(rows))
            return
        index = rows.index(self._selected_row) + event.delta
        # Bounded, not wrapping: the ends of a conversation are places you can
        # bump into, and wrapping past them loses your bearings.
        self._select_row(rows[max(0, min(index, len(rows) - 1))])

    def on_message_pane_select_reply(self, event: MessagePane.SelectReply) -> None:
        target = self._target_of(self._selected_row)
        if target is not None:
            self._set_edit_target(None)  # answering and rewriting are exclusive
            self._set_reply_target(target)
        self._leave_selection()

    def on_message_pane_select_edit(self, event: MessagePane.SelectEdit) -> None:
        item = self._msg_items.get(self._target_of(self._selected_row))
        if item is None or not item.out:
            # Discord rejects an edit to anyone else's message, so ← is
            # simply not a key there — quieter than an error the reader
            # could do nothing about anyway. A quote of a message that isn't
            # loaded is the same non-answer: there is nothing to put in the
            # composer.
            return
        self._set_reply_target(None)
        self._set_edit_target(item.id)
        # Cursor at the end, not the start: rewriting a message usually means
        # adding to it or fixing the tail of it.
        self.query_one("#composer", Composer).set_text(item.text)
        self._leave_selection()

    def on_message_pane_select_jump(self, event: MessagePane.SelectJump) -> None:
        row = self._selected_row
        if row is None or not row.quote:
            return  # Enter is a jump only where there is somewhere to go
        original_id = self._target_of(row)
        if original_id is None:
            return
        if original_id in self._msg_widgets:
            self._land_on(original_id)
        elif self.current_channel is not None:
            # Out of the loaded range: one window of history around it, which
            # is one request, and only ever on this keystroke.
            self.run_worker(
                self._load_history(self.current_channel.id, around_id=original_id),
                exclusive=True,
                group="history",
            )

    def _land_on(self, message_id: int) -> None:
        """Arrive at a jumped-to message: selected, centred, and flashed.

        Centred rather than merely visible, because following a quote is about
        reading what surrounded it — a message pinned to the bottom edge
        answers half the question. Flashed because the jump itself is
        instantaneous: nothing moves, so without the flash the reader has to
        hunt for what changed.
        """
        block = self._msg_widgets.get(message_id)
        if block is None:
            return
        # Selected, but not scrolled to: the centring below is the whole point
        # of a jump, and it has to be the last word on where the pane rests.
        self._select_row(Row(message_id), scroll=False)
        self.query_one("#messages", MessagePane).scroll_to_widget(
            block, center=True, animate=False, immediate=True
        )
        block.flash()

    def on_message_pane_select_cancel(self, event: MessagePane.SelectCancel) -> None:
        self._leave_selection()

    def on_composer_cancel_reply(self, event: Composer.CancelReply) -> None:
        self._set_reply_target(None)

    def on_composer_cancel_edit(self, event: Composer.CancelEdit) -> None:
        # The composer holds a copy of the message, not something the user
        # typed — dropping the edit has to drop that with it.
        self._set_edit_target(None)
        self.query_one("#composer", Composer).clear()

    # -- Composer --------------------------------------------------------------

    def on_composer_submitted(self, event: Composer.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        if self.current_channel is None:
            self.notify("Open a channel first (Esc, then Enter on a channel).")
            return
        composer = event.composer
        composer.clear()
        if composer.editing is not None:
            message_id = composer.editing
            self._set_edit_target(None)
            self.run_worker(
                self._edit(self.current_channel.id, message_id, text), group="send"
            )
            return
        reply_to = composer.reply_to
        self._set_reply_target(None)
        self.run_worker(
            self._send(self.current_channel.id, text, reply_to), group="send"
        )

    async def _send(self, channel_id: int, text: str, reply_to: int | None) -> None:
        try:
            item = await self.app.service.send(channel_id, text, reply_to=reply_to)
        except Exception as exc:
            self.notify(f"Send failed: {exc}", severity="error", markup=False)
            self._restore_composer(channel_id, text, reply_to)
            return
        open_id = self.current_channel.id if self.current_channel else None
        if channel_id == open_id:
            if self._at_live_edge:
                self._append_message(item)
                self.query_one("#messages", MessagePane).scroll_end(animate=False)
            else:
                # Sent while reading the past: the message went to the live
                # edge, which isn't on screen. Going there is what Enter meant,
                # and it costs the one page opening any channel costs.
                self.run_worker(
                    self._load_history(channel_id), exclusive=True, group="history"
                )
        channel = self._find_channel(channel_id)
        if channel is not None:
            channel.last_message = item.text.replace("\n", " ")
            channel.last_message_id = item.id
            self._refresh_channel_row(channel)

    async def _edit(self, channel_id: int, message_id: int, text: str) -> None:
        try:
            item = await self.app.service.edit(channel_id, message_id, text)
        except Exception as exc:
            self.notify(f"Edit failed: {exc}", severity="error", markup=False)
            self._restore_composer(channel_id, text, editing=message_id)
            return
        # The gateway echoes the same edit back a moment later; taking the same
        # route here means the rewrite lands the instant Discord accepts it,
        # and the second pass is a no-op.
        self.post_message(self.Edited(item))

    def _restore_composer(
        self,
        channel_id: int,
        text: str,
        reply_to: int | None = None,
        editing: int | None = None,
    ) -> None:
        """Hand a failed send or edit back — but only to the conversation it
        came from.

        Either one is a worker, so the reader can have moved on while it was in
        flight. Dropping the text into whatever composer is open now would be
        bad enough; dropping a reply or an edit aimed at a message in the
        *other* channel arms a target Discord will reject on the next Enter.
        """
        open_id = self.current_channel.id if self.current_channel else None
        composer = self.query_one("#composer", Composer)
        if channel_id != open_id or composer.text:
            return  # moved on, or typed since the failure — clobber neither
        composer.set_text(text)
        # Comes back aimed where it was.
        self._set_reply_target(reply_to)
        self._set_edit_target(editing)

    # -- Actions ---------------------------------------------------------------

    def action_focus_sidebar(self) -> None:
        """Esc walks outward: composer → channels → spaces."""
        if self.query_one("#channels", ChannelList).has_focus:
            self.query_one("#spaces", SpaceList).focus()
        else:
            self.query_one("#channels", ChannelList).focus()

    def action_search(self) -> None:
        from .search import ChannelSearchScreen

        try:
            everything = self.app.service.all_channels()
        except Exception as exc:
            self.notify(f"Search unavailable: {exc}", severity="error", markup=False)
            return

        def handle(channel: ChannelItem | None) -> None:
            if channel is not None:
                self._jump_to(channel)

        self.app.push_screen(ChannelSearchScreen(everything), handle)

    def _jump_to(self, channel: ChannelItem) -> None:
        """Ctrl+K result: move level 1 to its space, level 2 to it, open it."""
        space_id = channel.guild_id or PERSO_ID
        index = next((i for i, s in enumerate(self.spaces) if s.id == space_id), None)
        if index is not None:
            _highlight(self.query_one("#spaces", SpaceList), index)
        if space_id != self.current_space_id:
            # The rows don't exist yet — the repaint places the cursor itself.
            self._show_space(space_id, select_id=channel.id)
        else:
            index = next(
                (i for i, c in enumerate(self.channels) if c.id == channel.id), None
            )
            if index is not None:
                _highlight(self.query_one("#channels", ChannelList), index)
        target = self._find_channel(channel.id)
        if target is not None:
            self._open_channel(target)

    def on_channel_list_focus_spaces(self, event: ChannelList.FocusSpaces) -> None:
        self.query_one("#spaces", SpaceList).focus()

    def on_composer_focus_channels(self, event: Composer.FocusChannels) -> None:
        self.query_one("#channels", ChannelList).focus()

    def on_composer_scroll_request(self, event: Composer.ScrollRequest) -> None:
        container = self.query_one("#messages", MessagePane)
        if not event.to_end:
            # scroll_home lands at y=0, which also triggers NearTop and
            # backfills older history — Home keeps digging into the past.
            container.scroll_home(animate=False)
            return
        if self._at_live_edge or self.current_channel is None:
            container.scroll_end(animate=False)
            return
        # The pane is a window into the past, so the end of it is not the end
        # of the conversation. End means "back to now" — the one gesture that
        # brings a stranded reader home without paging through everything in
        # between.
        self.run_worker(
            self._load_history(self.current_channel.id), exclusive=True, group="history"
        )

    def on_message_pane_select_page(self, event: MessagePane.SelectPage) -> None:
        self.action_scroll_messages(event.delta)

    def action_scroll_messages(self, direction: int) -> None:
        """PgUp/PgDn: move the reader a page through the conversation.

        With a selection cursor up, the cursor is what moves and the pane
        follows it. A viewport that travels alone strands the cursor off
        screen, and the next ↑ or ↓ then teleports the reader back to wherever
        it was left. With no cursor there is nothing but the pane to move.
        """
        if self._selected_row is not None:
            self._page_selection(direction)
            return
        container = self.query_one("#messages", MessagePane)
        if direction < 0 and container.scroll_y == 0:
            self.post_message(MessagePane.NearTop())
            return
        if direction > 0 and container.at_bottom:
            self.post_message(MessagePane.NearBottom())
            return
        container.scroll_relative(y=direction * _page_step(container), animate=False)

    def _page_selection(self, direction: int) -> None:
        """Walk the cursor about a page, and take the pane along with it.

        The ends are walls, exactly as they are for ↑/↓. A cursor already
        against one is a reader asking for what lies beyond it — the same
        request the end of the pane makes, and the same page of history
        answers it.
        """
        rows = self._rows()
        if not rows:
            return
        if self._selected_row not in self._visible_rows(rows):
            # The pane can move without the cursor — a mouse wheel, a backfill
            # anchoring itself. Page from what is on screen rather than from a
            # cursor the reader has lost sight of.
            self._select_row(self._reading_row(rows), scroll=False)
        index = rows.index(self._selected_row)
        target = self._page_target(rows, index, direction)
        if target == index:
            self.post_message(
                MessagePane.NearTop() if direction < 0 else MessagePane.NearBottom()
            )
            return
        self._select_row(rows[target])

    def _page_target(self, rows: list[Row], index: int, direction: int) -> int:
        """The row about a page away from `rows[index]`, bounded by the ends.

        Measured against where the rows were actually drawn rather than by
        counting stops: how tall a message is depends on how its text wrapped
        and on whether it carries a quote, and a page has to mean the same
        amount of reading either way.
        """
        pane = self.query_one("#messages", MessagePane)
        start = self._row_widget(rows[index])
        if start is None:
            return index
        goal = start.region.y + direction * _page_step(pane)
        target = index
        while 0 <= target + direction < len(rows):
            widget = self._row_widget(rows[target + direction])
            if widget is None or not widget.region.height:
                break  # not laid out yet: nothing measured to page past
            target += direction
            if direction * (widget.region.y - goal) >= 0:
                break
        return target

    def action_refresh(self) -> None:
        self.reload_sidebar()
        if self.current_channel is not None:
            self.run_worker(
                self._load_history(self.current_channel.id),
                exclusive=True,
                group="history",
            )


def _page_step(pane: MessagePane) -> int:
    """How far a page moves: 90% of the pane.

    Not the whole of it, so the row the reader stopped on is still on screen
    afterwards — the old top edge becomes the new bottom (or the other way
    round) and they keep their bearings.
    """
    return max(1, round(pane.scrollable_content_region.height * 0.9))


def _render_header(item) -> Text:
    when = item.date.astimezone().strftime("%H:%M") if item.date else ""
    style = "bold green" if item.out else "bold cyan"
    # Plain Text: a sender name containing [bold] must never become markup.
    text = Text.assemble((item.sender, style), (f"  {when}", "dim"))
    if item.edited:
        text.append("  (edited)", style="dim italic")
    return text


def _render_body(item) -> Text:
    text = Text()
    _append_body(text, item.text)
    if item.attachments:
        if item.text:
            text.append("\n")
        text.append(f"[{item.attachments} attachment(s)]", style="dim italic")
    return text


def _render_quote(sender: str, body: str, out: bool = False) -> Text:
    """The message a reply answers, drawn above it.

    Who wrote it, then what they wrote — flattened onto one line and cut short,
    because a quote is there to identify a message, not to reproduce it. The
    height cap in `.msg-quote` finishes the job at any pane width.

    The author keeps the colour it has everywhere else, so you can tell at a
    glance whose message is being answered; only the weight drops to italic,
    which is what holds the quote behind the reply it belongs to.
    """
    if not sender:
        # Not in the payload, not in the client cache, not on screen. Saying so
        # beats drawing a reply that appears to answer nothing at all.
        return Text(QUOTE_UNAVAILABLE, style="dim italic")
    # The author's colour is a span, not the Text's own style: a base style
    # combines with every span under it, which quietly tinted the quoted text
    # to match the author instead of leaving it neutral.
    text = Text()
    text.append(sender, style="green italic" if out else "cyan italic")
    preview = body.replace("\n", " ").strip()
    if preview:
        quoted = Text(preview, style="dim italic")
        quoted.truncate(QUOTE_PREVIEW_LEN, overflow="ellipsis")
        text.append("\n")
        text.append_text(quoted)
    return text


def _append_body(text: Text, body: str) -> None:
    """Append a message body, tinting emoji shortcodes.

    The service has already turned custom emotes into `:Blush:` — a CDN image
    can't be drawn in a terminal. Colouring the shortcode keeps it readable as
    an emote rather than as literal text. Anything else the sender typed
    between colons gets the same treatment, which is the right call: it reads
    as a shortcode either way.
    """
    position = 0
    for match in SHORTCODE.finditer(body):
        text.append(body[position : match.start()])
        text.append(match.group(0), style="cyan")
        position = match.end()
    text.append(body[position:])


def _highlight(list_view: ListView, index: int) -> None:
    """Move a list's cursor and make sure the row actually lights up.

    `ListView.index` is a reactive whose watcher applies the highlight class,
    and assigning the value it already holds is a no-op — so a freshly rebuilt
    list keeps an invisible cursor until the user presses a key. Bouncing
    through None guarantees the watcher runs.
    """
    if list_view.index == index and list_view.highlighted_child is not None:
        return
    list_view.index = None
    list_view.index = index


def _typing_text(names: set[str]) -> str:
    ordered = sorted(names)
    if not ordered:
        return ""
    if len(ordered) == 1:
        return f"{ordered[0]} is typing…"
    if len(ordered) == 2:
        return f"{ordered[0]} and {ordered[1]} are typing…"
    return "several people are typing…"
