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

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import Screen
from textual.widgets import Footer, Header, Input, Label, ListItem, ListView, Static

from ..models import DM, DOWN, GROUP, LOST, UP, ChannelItem, GuildItem

SIDEBAR_PREVIEW_LEN = 24
PERSO_ID = 0  # the DM space's pseudo-guild id
SHORTCODE = re.compile(r":[A-Za-z0-9_]+:")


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
    """One message, rendered as two widgets: the `sender  14:02` header and
    the body.

    They are deliberately separate. Textual's double-click selects the whole
    widget it lands on (`Widget._on_click`, `chain == 2`), so a single widget
    holding both would hand you the sender name and the timestamp every time
    you tried to grab the text. Split, a double-click on the body copies just
    the message, and one on the header copies just the attribution.
    """

    def __init__(self, item) -> None:
        super().__init__(classes="msg out" if item.out else "msg")
        self._header = Static(_render_header(item), classes="msg-header")
        self._body = Static(_render_body(item), classes="msg-body")

    def compose(self) -> ComposeResult:
        yield self._header
        yield self._body

    def update(self, item) -> None:
        self._header.update(_render_header(item))
        self._body.update(_render_body(item))


class MessagePane(VerticalScroll):
    """Message scroller that announces when the user reaches the top
    (backfill older history) or the bottom (hide the new-message pill).

    Having focus IS message-selection mode: nothing else in the app ever
    focuses this pane, so ↑/↓ can walk the conversation message by message
    instead of scrolling it by lines. → answers the message under the cursor,
    ← rewrites it when it is one of yours.
    """

    BINDINGS = [
        Binding("up", "move(-1)", "Older", show=False),
        Binding("down", "move(1)", "Newer", show=False),
        Binding("right", "reply", "Reply"),
        Binding("left", "edit", "Edit"),
        Binding("escape", "cancel", "Cancel"),
    ]

    class NearTop(Message):
        pass

    class AtBottom(Message):
        pass

    class SelectMove(Message):
        def __init__(self, delta: int) -> None:
            super().__init__()
            self.delta = delta

    class SelectReply(Message):
        pass

    class SelectEdit(Message):
        pass

    class SelectCancel(Message):
        pass

    def action_move(self, delta: int) -> None:
        self.post_message(self.SelectMove(delta))

    def action_reply(self) -> None:
        self.post_message(self.SelectReply())

    def action_edit(self) -> None:
        self.post_message(self.SelectEdit())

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
            self.post_message(self.AtBottom())


class Composer(Input):
    """The message input. When empty, navigation keys act on the conversation
    instead of the (nonexistent) text: Left returns to the channel list, Up
    starts picking a message to answer or rewrite, Home/End jump to the
    top/bottom of the conversation."""

    BINDINGS = [
        # Textual binds both of these to delete_right_word — forward deletion,
        # the opposite of what readline, browsers and macOS all do with them.
        # Most terminals never deliver these distinctly (Ctrl+Backspace arrives
        # as a plain backspace, Option+Backspace as ctrl+w), but the ones that
        # do would otherwise eat the word AHEAD of the cursor.
        Binding("ctrl+backspace", "delete_left_word", "Delete word", show=False),
        Binding("alt+backspace", "delete_left_word", "Delete word", show=False),
    ]

    def __init__(self, **kwargs) -> None:
        # Textual selects the whole value on focus. Stepping out to the sidebar
        # and back would leave a half-typed message selected, and the next
        # keystroke would silently replace all of it.
        super().__init__(select_on_focus=False, **kwargs)
        # The message the next send answers, and the one the next send
        # rewrites instead of sending. They live here, not on the screen,
        # because _on_key has to decide synchronously whether Escape disarms
        # one of them or walks out to the sidebar. Never both at once.
        self.reply_to: int | None = None
        self.editing: int | None = None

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

    async def _on_key(self, event: events.Key) -> None:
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
        if not self.value and event.key in ("left", "up", "home", "end"):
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


class ChatScreen(Screen):
    BINDINGS = [
        Binding("escape", "focus_sidebar", "Sidebar"),
        # priority=True: the composer's Input binds ctrl+k natively
        # (delete-to-end-of-line) and would otherwise swallow it.
        Binding("ctrl+k", "search", "Search", priority=True),
        Binding("ctrl+r", "refresh", "Refresh"),
        # Input doesn't consume PgUp/PgDn, so these work while typing.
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
        self._msg_widgets: dict[int, Static] = {}
        self._msg_items: dict[int, object] = {}
        # Message-selection cursor; None means the pane isn't in that mode.
        self._selected_id: int | None = None
        self._loading_channel_id: int | None = None
        self._live_buffer: list = []
        # Transient typing hints: channel_id -> (names, timer).
        self._typing: dict[int, tuple[set[str], object]] = {}
        self._backfilling = False
        self._history_exhausted: set[int] = set()
        self._reconnect_timer = None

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
                    placeholder="Type a message — Enter to send, Esc for the sidebar",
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

    async def _load_history(self, channel_id: int) -> None:
        container = self.query_one("#messages", MessagePane)
        # Every marker points at widgets this reload is about to destroy.
        self._select_message(None)
        self._set_reply_target(None)
        self._set_edit_target(None)
        await container.remove_children()
        self._msg_widgets.clear()
        self._msg_items.clear()
        self._set_pill(False)
        self._loading_channel_id = channel_id
        self._live_buffer = []
        try:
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
        for item in messages:
            self._append_message(item)
        # Live messages that arrived mid-fetch are newer than history; the
        # id-based dedup in _append_message absorbs any overlap.
        for item in sorted(self._live_buffer, key=lambda m: m.id):
            self._append_message(item)
        self._live_buffer = []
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

    def _append_message(self, item) -> None:
        if item.id in self._msg_widgets:
            return
        widget = MessageBlock(item)
        self._msg_widgets[item.id] = widget
        self._msg_items[item.id] = item
        self.query_one("#messages", MessagePane).mount(widget)

    def _set_pill(self, visible: bool) -> None:
        self.query_one("#new-msg-pill", Static).set_class(not visible, "hidden")

    def on_message_pane_at_bottom(self, event: MessagePane.AtBottom) -> None:
        self._set_pill(False)

    def on_message_pane_near_top(self, event: MessagePane.NearTop) -> None:
        self.run_worker(self._load_older(), exclusive=True, group="backfill")

    async def _load_older(self) -> None:
        channel = self.current_channel
        if (
            self._backfilling
            or channel is None
            or channel.id in self._history_exhausted
            or self._loading_channel_id is not None
            or not self._msg_items
        ):
            return
        self._backfilling = True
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
            widgets = []
            for item in older:
                if item.id in self._msg_widgets:
                    continue
                widget = MessageBlock(item)
                self._msg_widgets[item.id] = widget
                self._msg_items[item.id] = item
                widgets.append(widget)
            if widgets:
                await container.mount(*widgets, before=0)
                # Keep the previously-oldest message in view so the reader
                # doesn't lose their place when content grows above.
                anchor = self._msg_widgets.get(oldest)
                if anchor is not None:
                    container.scroll_to_widget(anchor, top=True, animate=False)
        except Exception as exc:
            self.notify(
                f"Could not load older messages: {exc}",
                severity="error",
                markup=False,
            )
        finally:
            self._backfilling = False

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
            self._select_message(None)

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

    # -- Selecting a message to answer or rewrite ------------------------------

    def _select_message(self, message_id: int | None) -> None:
        """Move the selection cursor, keeping it inside the visible pane."""
        previous = self._msg_widgets.get(self._selected_id)
        if previous is not None:
            previous.remove_class("selected")
        self._selected_id = message_id
        widget = self._msg_widgets.get(message_id)
        if widget is not None:
            widget.add_class("selected")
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
        self._select_message(None)
        self.query_one("#composer", Composer).focus()

    def on_composer_select_messages(self, event: Composer.SelectMessages) -> None:
        if not self._msg_items:
            return
        self._select_message(max(self._msg_items))
        self.query_one("#messages", MessagePane).focus()

    def on_message_pane_select_move(self, event: MessagePane.SelectMove) -> None:
        order = sorted(self._msg_items)
        if not order:
            return
        if self._selected_id not in self._msg_items:
            # Focus arrived some other way (Tab) — ↑/↓ still mean the same
            # thing, so start where Up from the composer starts.
            self._select_message(order[-1])
            return
        index = order.index(self._selected_id) + event.delta
        # Bounded, not wrapping: the ends of a conversation are places you can
        # bump into, and wrapping past them loses your bearings.
        self._select_message(order[max(0, min(index, len(order) - 1))])

    def on_message_pane_select_reply(self, event: MessagePane.SelectReply) -> None:
        if self._selected_id is not None:
            self._set_edit_target(None)  # answering and rewriting are exclusive
            self._set_reply_target(self._selected_id)
        self._leave_selection()

    def on_message_pane_select_edit(self, event: MessagePane.SelectEdit) -> None:
        item = self._msg_items.get(self._selected_id)
        if item is None or not item.out:
            # Discord rejects an edit to anyone else's message, so ← is
            # simply not a key there — quieter than an error the reader
            # could do nothing about anyway.
            return
        self._set_reply_target(None)
        self._set_edit_target(self._selected_id)
        composer = self.query_one("#composer", Composer)
        composer.value = item.text
        # At the end, not the start: rewriting a message usually means adding
        # to it or fixing the tail of it.
        composer.cursor_position = len(item.text)
        self._leave_selection()

    def on_message_pane_select_cancel(self, event: MessagePane.SelectCancel) -> None:
        self._leave_selection()

    def on_composer_cancel_reply(self, event: Composer.CancelReply) -> None:
        self._set_reply_target(None)

    def on_composer_cancel_edit(self, event: Composer.CancelEdit) -> None:
        # The composer holds a copy of the message, not something the user
        # typed — dropping the edit has to drop that with it.
        self._set_edit_target(None)
        self.query_one("#composer", Composer).value = ""

    # -- Composer --------------------------------------------------------------

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        if self.current_channel is None:
            self.notify("Open a channel first (Esc, then Enter on a channel).")
            return
        composer = self.query_one("#composer", Composer)
        event.input.value = ""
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
            self._append_message(item)
            self.query_one("#messages", MessagePane).scroll_end(animate=False)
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
        if channel_id != open_id or composer.value:
            return  # moved on, or typed since the failure — clobber neither
        composer.value = text
        composer.cursor_position = len(text)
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
        if event.to_end:
            container.scroll_end(animate=False)
        else:
            # scroll_home lands at y=0, which also triggers NearTop and
            # backfills older history — Home keeps digging into the past.
            container.scroll_home(animate=False)

    def action_scroll_messages(self, direction: int) -> None:
        container = self.query_one("#messages", MessagePane)
        # 90% of a page, so the old top edge stays visible as the new bottom
        # (or vice versa) and the reader keeps their bearings.
        step = max(1, round(container.container_size.height * 0.9))
        if direction < 0 and container.scroll_y == 0:
            self.post_message(MessagePane.NearTop())
            return
        container.scroll_relative(y=direction * step, animate=False)

    def action_refresh(self) -> None:
        self.reload_sidebar()
        if self.current_channel is not None:
            self._history_exhausted.discard(self.current_channel.id)
            self.run_worker(
                self._load_history(self.current_channel.id),
                exclusive=True,
                group="history",
            )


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
