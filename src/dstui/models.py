"""Plain data models shared between the Discord service and the UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

# ChannelItem.kind values
DM = "dm"
GROUP = "group"
TEXT = "text"

# Connection states the service pushes to the UI.
UP = "up"  # gateway live, events flowing
DOWN = "down"  # socket dropped; the library is retrying on its own
LOST = "lost"  # gateway ended — nothing is coming back without a restart


@dataclass
class ChannelItem:
    """Anything you can open and read: a DM, a group DM, or a guild text
    channel. DMs have guild_id 0."""

    id: int
    kind: str
    name: str  # peer name, group name, or channel name (no leading #)
    guild_id: int = 0
    guild_name: str = ""
    unread: bool = False
    mentions: int = 0  # unread-mention badge (DM: unread message count)
    last_message: str = ""
    last_message_id: int = 0
    can_send: bool = True
    sort_key: tuple = field(default=())  # (category pos, channel pos) in guild

    @property
    def label(self) -> str:
        return f"#{self.name}" if self.kind == TEXT else self.name


@dataclass
class GuildItem:
    id: int
    name: str
    unread: bool = False
    mentions: int = 0


@dataclass
class MessageItem:
    id: int
    channel_id: int
    sender: str
    text: str
    date: datetime | None
    out: bool = False
    edited: bool = False
    attachments: int = 0
    # What this message answers, when it is a reply. `reply_to_id` is set as
    # soon as Discord sends a reply reference — even when the answered message
    # itself could not be resolved, because the id alone is enough to jump to
    # it. An empty `reply_to_sender` IS the "unresolved" marker: every real
    # message has an author, so nothing else can leave it blank.
    reply_to_id: int = 0
    reply_to_sender: str = ""
    reply_to_text: str = ""
    # Whether the quoted original is one of ours, so the quote can keep the
    # same green/cyan the message header uses for its author.
    reply_to_out: bool = False

    @property
    def is_reply(self) -> bool:
        return bool(self.reply_to_id)
