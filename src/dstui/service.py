"""discord.py-self service layer.

Owns the Discord client and translates between library objects and the plain
models the UI consumes. This is the ONLY file that touches discord.py-self.

Everything runs on the single shared asyncio loop that Textual owns — the
gateway runs as a background task on that loop (never `client.run()`), and
event handlers do nothing but hand a plain model to a callback.

Network budget is an invariant, not a style choice: dstui speaks to Discord
with a user token, which is already outside the ToS, so the traffic must look
like a human at a keyboard. Concretely:
  - no guild member chunking at startup, ever;
  - sidebar data (DMs, guilds, channels, unread state) is read from the
    gateway cache only — zero REST calls;
  - history is fetched once per channel open (50 messages) and only paginated
    on an explicit scroll to either end — one page per gesture, never a
    prefetch loop;
  - a quote is resolved from the payload or the client cache, never fetched;
  - read ACKs go out only for the channel the user is actually looking at.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import re
from collections.abc import Callable

import discord

from .models import (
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
from .paths import lock_file

# login() is a plain HTTPS call and wait_until_ready() covers the gateway
# handshake; neither has a timeout of its own and a wedged one would hang
# "Connecting…" forever with no feedback.
LOGIN_TIMEOUT = 30
READY_TIMEOUT = 60
RPC_TIMEOUT = 20

HISTORY_PAGE = 50
# Discord caps an `around` window at 101 and hands back limit+1 for an even
# limit, so an odd one keeps the answer the size we asked for. 51 leaves ~25
# messages of context on each side of the message being jumped to.
AROUND_PAGE = 51

# `<:Blush:1183405178980925521>` / `<a:party:123>` — Discord's wire form for a
# custom emote. Deliberately narrow: mentions (`<@123>`, `<#123>`) look similar
# and must survive untouched.
CUSTOM_EMOTE = re.compile(r"<a?:([A-Za-z0-9_]+):\d+>")

log = logging.getLogger(__name__)


def plain_emotes(text: str) -> str:
    """Turn custom emotes into their shortcode.

    A custom emote is a PNG on Discord's CDN, not a character — there is
    nothing a terminal can draw. The name is what the sender picked and what
    every other terminal client shows, so `<:Blush:118…>` becomes `:Blush:`.
    Standard Unicode emoji are real characters and pass through untouched.
    """
    return CUSTOM_EMOTE.sub(r":\1:", text)


class AlreadyRunningError(Exception):
    """Another dstui process holds the account lock."""


class DiscordService:
    def __init__(self) -> None:
        self.client: discord.Client | None = None
        self._gateway: asyncio.Task | None = None
        self._lock_fd = None  # open file object holding the flock
        self._closing = False  # our own shutdown, not a connection failure
        self._send_lock = asyncio.Lock()  # keeps sends in the order they were typed
        self.on_message: Callable[[MessageItem], None] | None = None
        self.on_edit: Callable[[MessageItem], None] | None = None
        self.on_delete: Callable[[int, int], None] | None = None  # channel, msg
        # channel_id, sender display name — Discord typing hints last ~10s
        self.on_typing: Callable[[int, str], None] | None = None
        # sidebar-shape change (guild joined/left, channel created/deleted)
        self.on_dirs_changed: Callable[[], None] | None = None
        # connection state (UP/DOWN/LOST) plus a reason for LOST
        self.on_connection: Callable[[str, str], None] | None = None

    @property
    def connected(self) -> bool:
        return self.client is not None and not self.client.is_closed()

    def _acquire_lock(self) -> None:
        if self._lock_fd is not None:
            return
        # Deliberately not a context manager: the flock must outlive this
        # function and is released in _release_lock at disconnect.
        fd = open(lock_file(), "w")  # noqa: SIM115
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fd.close()
            raise AlreadyRunningError(
                "another dstui instance is already using this account"
            ) from None
        self._lock_fd = fd

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            self._lock_fd.close()
            self._lock_fd = None

    async def connect(self, token: str) -> None:
        """Validate the token (login) and bring the gateway up.

        Raises discord.LoginFailure on a bad/revoked token — callers treat
        that as a state transition, not a crash.
        """
        if self.connected:
            return
        await self.disconnect()
        self._closing = False
        self._acquire_lock()
        client = discord.Client(
            # The library's default would CHUNK EVERY GUILD'S MEMBER LIST at
            # startup — the single most bot-like thing a client can do.
            chunk_guilds_at_startup=False,
            max_messages=2000,
        )
        self._wire_events(client)
        log.info("logging in to Discord")
        try:
            await asyncio.wait_for(client.login(token), timeout=LOGIN_TIMEOUT)
        except TimeoutError:
            await client.close()
            self._release_lock()
            raise ConnectionError(
                f"login timed out after {LOGIN_TIMEOUT}s — check your network and retry"
            ) from None
        except discord.LoginFailure:
            await client.close()
            self._release_lock()
            raise
        log.info("logged in, connecting gateway")
        self._gateway = asyncio.create_task(client.connect(reconnect=True))
        try:
            await asyncio.wait_for(client.wait_until_ready(), timeout=READY_TIMEOUT)
        except TimeoutError:
            await self._teardown(client)
            raise ConnectionError(
                f"Discord gateway not ready after {READY_TIMEOUT}s — retry"
            ) from None
        if self._gateway.done() and (exc := self._gateway.exception()) is not None:
            await self._teardown(client)
            raise ConnectionError(f"gateway connection failed: {exc}") from exc
        # Armed only now: every failure before this point is reported by
        # raising out of connect(), so the watcher covers the live phase only.
        self._gateway.add_done_callback(self._gateway_ended)
        self.client = client
        log.info("ready as %s", client.user and client.user.id)

    def _gateway_ended(self, task: asyncio.Task) -> None:
        """The gateway task finished while we were meant to be online.

        `connect(reconnect=True)` retries internally, so reaching here means
        the library gave up — a revoked token, a closed session, an endless
        outage. Retrieving the exception here also stops it from surfacing as
        an unobserved-task warning at garbage-collection time.
        """
        if self._closing or task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        reason = f"{type(exc).__name__}: {exc}" if exc else "the gateway closed"
        log.warning("gateway ended: %s", reason)
        self._emit_connection(LOST, reason)

    def _emit_connection(self, state: str, reason: str = "") -> None:
        if self._closing or self.on_connection is None:
            return
        self.on_connection(state, reason)

    async def _teardown(self, client: discord.Client) -> None:
        self._closing = True  # from here on, dropped sockets are our doing
        if self._gateway is not None:
            self._gateway.cancel()
            self._gateway = None
        try:
            await client.close()
        except Exception:
            log.warning("client close failed", exc_info=True)
        self._release_lock()

    async def disconnect(self) -> None:
        if self.client is not None:
            await self._teardown(self.client)
            self.client = None
        else:
            self._release_lock()

    # -- Sidebar data: gateway cache only, never a REST call ------------------

    def list_dms(self) -> list[ChannelItem]:
        """All DMs and group DMs, most recently active first."""
        items: list[ChannelItem] = []
        for channel in self.client.private_channels:
            if isinstance(channel, discord.DMChannel):
                name = _display_name(channel.recipient) or "Unknown"
                kind = DM
            elif isinstance(channel, discord.GroupChannel):
                name = channel.name or ", ".join(
                    _display_name(r) for r in channel.recipients[:3]
                )
                kind = GROUP
            else:
                continue
            item = ChannelItem(id=channel.id, kind=kind, name=name)
            _apply_read_state(item, channel)
            _apply_preview(item, channel)
            items.append(item)
        items.sort(key=lambda c: c.last_message_id, reverse=True)
        return items

    def list_guilds(self) -> list[GuildItem]:
        guilds = []
        for guild in self.client.guilds:
            item = GuildItem(id=guild.id, name=guild.name or "Unnamed server")
            for channel in self._visible_text_channels(guild):
                unread, mentions = _read_state_of(channel)
                item.unread = item.unread or unread
                item.mentions += mentions
            guilds.append(item)
        guilds.sort(key=lambda g: g.name.casefold())
        return guilds

    def list_guild_channels(self, guild_id: int) -> list[ChannelItem]:
        guild = self.client.get_guild(guild_id)
        if guild is None:
            return []
        items = []
        for channel in self._visible_text_channels(guild):
            item = ChannelItem(
                id=channel.id,
                kind=TEXT,
                name=channel.name,
                guild_id=guild.id,
                guild_name=guild.name or "",
                can_send=_can_send(channel),
                sort_key=(
                    channel.category.position if channel.category else -1,
                    channel.position,
                ),
            )
            _apply_read_state(item, channel)
            items.append(item)
        items.sort(key=lambda c: c.sort_key)
        return items

    def all_channels(self) -> list[ChannelItem]:
        """Every openable channel — the Ctrl+K search space."""
        items = self.list_dms()
        for guild in self.list_guilds():
            items.extend(self.list_guild_channels(guild.id))
        return items

    def _visible_text_channels(self, guild) -> list:
        me = guild.me
        visible = []
        for channel in guild.text_channels:
            if me is not None:
                try:
                    if not channel.permissions_for(me).view_channel:
                        continue
                except Exception:
                    pass  # permission math failed — err on showing the channel
            visible.append(channel)
        return visible

    # -- Messages --------------------------------------------------------------

    async def fetch_history(
        self,
        channel_id: int,
        limit: int = HISTORY_PAGE,
        before_id: int = 0,
        after_id: int = 0,
    ) -> list[MessageItem]:
        """One page of history, oldest-first, from one HTTP request.

        With neither anchor: the newest `limit` messages (opening a channel).
        With `before_id`: the page just older than it (scrolling up).
        With `after_id`: the page just newer than it (scrolling down after a
        jump landed the reader in the middle of the past).

        The library only reverses its own output when `after` is set, so the
        `before`/newest cases are reversed here instead. Passing
        `oldest_first=True` would look like the tidier way to say that and is
        a trap: with `before` it switches the library to the *after* strategy
        starting from the oldest object in the channel, i.e. paging forward
        from the day the channel was created.
        """
        channel = self._get_channel(channel_id)
        if channel is None:
            return []
        before = discord.Object(id=before_id) if before_id else None
        after = discord.Object(id=after_id) if after_id else None
        messages = [
            self._to_item(m)
            async for m in channel.history(limit=limit, before=before, after=after)
        ]
        if after is None:
            messages.reverse()  # without `after`, history yields newest first
        return messages

    async def fetch_around(
        self, channel_id: int, message_id: int, limit: int = AROUND_PAGE
    ) -> list[MessageItem]:
        """A window of history centred on one message, oldest-first.

        Exactly one request, by construction rather than by promise: the
        library's around-strategy returns no next cursor, so the pagination
        loop cannot come back for more. This is the only history call dstui
        makes that the reader did not scroll for — it costs a jump to a quoted
        message, which is an explicit keystroke, and nothing else triggers it.
        """
        channel = self._get_channel(channel_id)
        if channel is None:
            return []
        messages = [
            self._to_item(m)
            async for m in channel.history(
                limit=limit, around=discord.Object(id=message_id)
            )
        ]
        messages.reverse()  # `around` yields newest first, like `before`
        return messages

    async def send(
        self, channel_id: int, text: str, reply_to: int | None = None
    ) -> MessageItem:
        """Send at the speed the user types. Discord's own per-channel limit is
        the only brake: the library sleeps through a 429 transparently, so a
        burst slows itself without dstui inventing a delay of its own.

        `reply_to` is the id of the message this one answers, if any."""
        channel = self._get_channel(channel_id)
        if channel is None:
            raise RuntimeError("channel not in cache — refresh (r) and retry")
        reference = None
        if reply_to is not None:
            # Assembled from ids the UI already holds, so a reply costs exactly
            # what a plain send costs. `channel.get_partial_message()` would be
            # just as free, but group DMs don't have it.
            guild = getattr(channel, "guild", None)
            reference = discord.MessageReference(
                message_id=reply_to,
                channel_id=channel_id,
                guild_id=guild.id if guild is not None else None,
                # The same enum carries `forward`; say which one this is.
                type=discord.MessageReferenceType.reply,
            )
        # Serialised so two fast Enters can't land on the wire together and
        # arrive out of order.
        async with self._send_lock:
            message = await asyncio.wait_for(
                channel.send(text, reference=reference), timeout=RPC_TIMEOUT
            )
        return self._to_item(message)

    async def edit(self, channel_id: int, message_id: int, text: str) -> MessageItem:
        """Rewrite one of your own messages — one PATCH, nothing fetched first.

        The obvious route, `channel.get_partial_message()`, is missing on
        `GroupChannel` again. A partial messageable is the one construction
        every channel kind shares: `PartialMessage` type-checks the channel it
        is handed and skips that check entirely for one, so DMs, group DMs and
        guild channels all reach the same PATCH by the same free path.

        Only the account's own messages are editable; Discord rejects the rest.
        """
        if self._get_channel(channel_id) is None:
            raise RuntimeError("channel not in cache — refresh (r) and retry")
        partial = self.client.get_partial_messageable(channel_id).get_partial_message(
            message_id
        )
        # Same queue as sends: both are outbound writes from one keyboard, and
        # a rewrite must never overtake the message it rewrites.
        async with self._send_lock:
            message = await asyncio.wait_for(
                partial.edit(content=text), timeout=RPC_TIMEOUT
            )
        return self._to_item(message)

    async def mark_read(self, channel_id: int) -> None:
        """ACK the channel the user is looking at — never anything else, and
        never a bulk 'mark all read' (an instant automation tell)."""
        channel = self._get_channel(channel_id)
        if channel is None:
            return
        try:
            await channel.ack()
        except Exception:
            log.debug("ack failed for %s", channel_id, exc_info=True)
            # read receipts are cosmetic; never let them break the UI

    def _get_channel(self, channel_id: int):
        # Cache-only lookup: fetch_channel() is a REST call we never need —
        # anything the UI can name came out of this same cache.
        return self.client.get_channel(channel_id)

    # -- Internals ---------------------------------------------------------------

    def _to_item(self, message: discord.Message) -> MessageItem:
        """Convert a library message to a plain model. Pure cache/data access —
        this runs in the live event path, so it must never touch the network."""
        me = self.client.user if self.client else None
        text = message.content or ""
        try:
            # system_content covers joins, pins, calls, boosts, …
            if not text and message.type is not discord.MessageType.default:
                text = message.system_content or ""
        except Exception:
            pass
        reply_to_id, reply_sender, reply_text, reply_out = self._answered_by(message)
        return MessageItem(
            id=message.id,
            channel_id=message.channel.id,
            sender=_display_name(message.author) or "Unknown",
            text=plain_emotes(text),
            date=message.created_at,
            out=me is not None and message.author.id == me.id,
            edited=message.edited_at is not None,
            attachments=len(message.attachments) + len(message.stickers),
            reply_to_id=reply_to_id,
            reply_to_sender=reply_sender,
            reply_to_text=reply_text,
            reply_to_out=reply_out,
        )

    def _answered_by(self, message: discord.Message) -> tuple[int, str, str, bool]:
        """What a reply answers: (id, author, text, ours) — free, or not at all.

        Two sources, both local. Discord inlines the answered message in the
        payload of the reply itself (`referenced_message` on the wire), which
        the library hands over as `reference.resolved`; note that this release
        of discord.py-self has no `Message.referenced_message` property at all,
        unlike upstream discord.py, so `reference.resolved` is the only way to
        reach it. Failing that, `cached_message` reads the client's own message
        cache and touches nothing.

        There is deliberately no third source. This runs in the live event
        path, so a fetch here would be one REST call per arriving reply — the
        exact shape of traffic no human at a keyboard produces. When both
        sources come up empty the id is still returned: the UI can say the
        message is unavailable, and can still jump to it on request.
        """
        reference = message.reference
        if reference is None or not reference.message_id:
            return 0, "", "", False
        if reference.type is not discord.MessageReferenceType.reply:
            # The same field carries forwards, which quote a snapshot rather
            # than answer anything — a different feature, not this one.
            return 0, "", "", False
        original = reference.resolved
        if isinstance(original, discord.DeletedReferencedMessage):
            # Discord itself says the original is gone. The cache may still be
            # holding a copy, but drawing it would claim something exists.
            return reference.message_id, "", "", False
        if original is None:
            original = reference.cached_message  # client cache, no I/O
        if original is None:
            return reference.message_id, "", "", False
        text = original.content or ""
        if not text and original.attachments:
            text = "[attachment]"
        me = self.client.user if self.client else None
        return (
            reference.message_id,
            _display_name(original.author) or "Unknown",
            plain_emotes(text),
            me is not None and original.author.id == me.id,
        )

    def _wire_events(self, client: discord.Client) -> None:
        service = self

        @client.event
        async def on_message(message: discord.Message) -> None:
            if service.on_message is None:
                return
            try:
                item = service._to_item(message)
            except Exception:
                log.warning("dropped incoming message event", exc_info=True)
                return
            service.on_message(item)

        @client.event
        async def on_message_edit(_old, message: discord.Message) -> None:
            if service.on_edit is None:
                return
            try:
                item = service._to_item(message)
            except Exception:
                log.warning("dropped message-edit event", exc_info=True)
                return
            service.on_edit(item)

        @client.event
        async def on_raw_message_delete(payload) -> None:
            if service.on_delete is not None:
                service.on_delete(payload.channel_id, payload.message_id)

        @client.event
        async def on_typing(channel, user, _when) -> None:
            me = client.user
            if me is not None and user.id == me.id:
                return  # yourself typing in another client is not news
            if service.on_typing is not None:
                service.on_typing(channel.id, _display_name(user) or "Someone")

        # The socket dropping is routine — the library resumes on its own. The
        # UI is told anyway, because a silent reconnect and a dead client look
        # identical from the outside: messages simply stop arriving.
        @client.event
        async def on_disconnect() -> None:
            service._emit_connection(DOWN)

        @client.event
        async def on_resumed() -> None:
            service._emit_connection(UP)

        @client.event
        async def on_ready() -> None:
            service._emit_connection(UP)

        def _dirs_changed(*_args) -> None:
            if service.on_dirs_changed is not None:
                service.on_dirs_changed()

        # Discord's directory is far more mutable than Telegram's: servers get
        # joined and left, channels appear and disappear, DMs open themselves
        # the first time someone writes to you. Every one of those reshapes the
        # sidebar, so they all funnel into one cache-only repaint.
        for event_name in (
            "on_guild_join",
            "on_guild_remove",
            "on_guild_channel_create",
            "on_guild_channel_delete",
            "on_guild_channel_update",
            "on_private_channel_create",
            "on_private_channel_delete",
        ):

            async def handler(*args, **_kwargs) -> None:
                _dirs_changed(*args)

            handler.__name__ = event_name
            client.event(handler)


def _display_name(user) -> str:
    if user is None:
        return ""
    return (
        getattr(user, "global_name", None)
        or getattr(user, "display_name", None)
        or getattr(user, "name", None)
        or ""
    )


def _read_state_of(channel) -> tuple[bool, int]:
    """(unread?, mention badge) from the gateway read-state cache."""
    last = channel.last_message_id or 0
    try:
        state = channel.read_state
        acked = state.last_acked_id or 0
        badge = state.badge_count or 0
    except Exception:
        return False, 0
    return last > acked, badge


def _apply_read_state(item: ChannelItem, channel) -> None:
    item.unread, item.mentions = _read_state_of(channel)
    item.last_message_id = channel.last_message_id or 0


def _apply_preview(item: ChannelItem, channel) -> None:
    message = getattr(channel, "last_message", None)  # message cache, no I/O
    if message is not None:
        preview = message.content or ("[attachment]" if message.attachments else "")
        item.last_message = plain_emotes(preview).replace("\n", " ")


def _can_send(channel) -> bool:
    me = channel.guild.me if channel.guild else None
    if me is None:
        return True
    try:
        return channel.permissions_for(me).send_messages
    except Exception:
        return True
