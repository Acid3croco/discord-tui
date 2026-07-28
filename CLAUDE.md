# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with
code in this repository.

## Commands

```bash
uv sync                                  # install deps (Python 3.13 pinned in .python-version)
uv run pytest -q                         # run all tests (fully offline)
uv run pytest tests/test_app.py::test_ctrl_k_jumps_across_levels_to_a_guild_channel
uv run ruff check src tests              # lint
uv run ruff format src tests             # format
uv run dstui --debug                     # run the app; logs to ~/.local/state/dstui/dstui.log
uv run dstui --logout                    # forget the stored token
uv tool install --force --reinstall --python 3.13 .   # install/update the real `dstui` command
```

**uv caches built wheels by version**, so bump `version` in `pyproject.toml`
before `uv tool install --force` or you silently reinstall the previous build.

## Architecture

Three layers, one asyncio loop — the same shape as its sibling project
`~/projects/telegram-tui` (tgtui):

- **`service.py` (DiscordService)** — owns the discord.py-self client. The ONLY
  file that touches library objects. Translates everything into the plain
  dataclasses in `models.py` (`ChannelItem`, `GuildItem`, `MessageItem`) and
  exposes callbacks (`on_message`, `on_edit`, `on_delete`, `on_typing`,
  `on_dirs_changed`) that the UI assigns.
- **`screens/`** — Textual UI. `onboarding.py` is a two-step gate (ToS-risk
  consent, then the token). `chat.py` is the main screen: two always-visible
  sidebar levels plus the client-side cache of what's on screen. `search.py`
  is the Ctrl+K palette, matching across both levels.
- **`app.py`** — entrypoint, wiring, logging, guaranteed `service.disconnect()`
  in a `finally`.

Event flow: library event (in service) → plain-model callback →
`screen.post_message(...)` → `on_chat_screen_*` handler.

Sidebar shape: level 1 is `Perso` (pseudo-guild id `0`, always first) followed
by the servers; level 2 is that space's DMs/groups or its text channels. Moving
the cursor in level 1 repaints level 2 without opening anything.

## Invariants (don't regress these)

- **No network in the sidebar path.** `list_dms`, `list_guilds`,
  `list_guild_channels` and `all_channels` read the gateway cache only. Never
  add a `fetch_*` REST call there — that's what makes browsing servers free.
- **`chunk_guilds_at_startup=False`, always.** The library default chunks every
  guild's member list at login: the single most bot-like thing a user client
  can do, and a direct route to an account flag.
- **REST calls only on explicit user action** — opening a channel (one 50-message
  page), scrolling to either end (one more page, `before_id` up and `after_id`
  down), following a quote to a message that isn't loaded (one `around` window),
  sending, and ACKing the channel being read. No polling, no prefetch, no bulk
  "mark all read". One page per gesture: `_paging` blocks a second request
  while the first is in flight, and `_history_exhausted` / `_at_live_edge` stop
  a boundary with nothing left behind it from ever asking again.
- **A reply reference is assembled, never fetched.** `send(reply_to=…)` builds
  a `discord.MessageReference` out of the ids the UI already holds, so
  answering a message costs the same single REST call any send costs.
  `channel.get_partial_message()` would be equally free, but `GroupChannel`
  doesn't have it and group DMs are a first-class channel kind here.
- **An edit is one PATCH, never a fetch-then-edit.** `edit()` goes through
  `client.get_partial_messageable(id).get_partial_message(id)`: `PartialMessage`
  type-checks the channel it is handed and skips that check entirely for a
  partial messageable, which is what makes it the one construction DMs, group
  DMs and guild channels share. Don't reach for a cached `Message.edit()`
  either — in this release its `suppress=False` default is always sent, which
  can unsuppress embeds the user never touched.
- **A quote is assembled, never fetched.** Discord inlines the answered
  message in the reply's own payload (`Message.reference.resolved` — note that
  discord.py-self has no `Message.referenced_message` property, unlike upstream
  discord.py), and `reference.cached_message` reads the client's message cache.
  `_answered_by` runs in the live event path, so those two are the only sources
  it may use; a lookup there would be one REST call per arriving reply. What
  neither could name stays unresolved and says so on screen, and gets filled in
  later from the messages the screen already holds (`_resolve_quotes`).
- **`history(around=…)` is one request, structurally.** The library's
  around-strategy returns no next cursor, so the pagination loop cannot come
  back for more; the cap is 101. And never pass `oldest_first=True` alongside
  `before` — the library switches to the *after* strategy from the oldest
  object in the channel and pages forward from the day it was created.
- **A jump replaces the pane, it does not splice into it.** Splicing a window
  into loaded history leaves an unloaded gap and draws the two ranges as if
  they were adjacent; closing it costs requests nobody asked for. While the
  pane is a window into the past (`_at_live_edge` False) live messages are NOT
  appended — they would claim to follow the message above them. The pill says
  they are down there, and End means "back to now".
- **The flash is two CSS classes on purpose.** Textual reads `transition` from
  the styles in force *after* a change, so one class carrying both the colour
  and the fade would fade in as well. `.msg.flash-in` paints with no transition
  in scope; `.msg.flash-out` carries only the transition, so removing the
  colour animates. Keeping both off `.msg` is what stops the selection cursor
  from smearing as ↑/↓ walk it.
- **Anything measured right after a mount is measured against nothing.** A
  freshly mounted widget has no size until the next layout pass, so the
  scroll-up anchor and the jump's centring both go through
  `call_after_refresh`, and a page is mounted in one batched `mount(*widgets)`.
- **Focus on the message pane IS message-selection mode.** No flow focuses it
  except Up from an empty composer, so ↑/↓ can walk the conversation message
  by message rather than scrolling it; Tab still reaches it, and lands on the
  newest message rather than on dead keys. The selection cursor and what it
  armed are different marks (`.msg.selected`, `.msg.replying`, `.msg.editing`)
  because the second outlives the first. All three colour the gutter reserved
  by `.msg { border-left: blank }` — a mark that grows the border shoves the
  whole conversation down.
- **A reply and an edit are mutually exclusive**, and arming either clears the
  other. `Composer` holds both ids for the same reason it holds `reply_to`
  alone: `_on_key` decides synchronously what Escape means.
- **`Composer._on_key` swallows Escape only while a reply is armed.** The
  screen binds Escape to the sidebar walk, and a widget that stops the key
  beats every non-priority binding above it — so disarming has to be
  conditional, or Escape would stop reaching the sidebar entirely.
- **Sends are never artificially delayed.** dstui is driven by a human at a
  keyboard, so typing fast IS human traffic; an invented delay only hurt the
  user. Sends stay serialised behind `_send_lock` for ordering, and Discord's
  own 429 handling in the library is the rate limit.
- **`DsTuiApp.on_mount` resets the loop's task factory to `None`.** Textual
  installs asyncio's eager task factory on real terminals; eager tasks run
  inline at `create_task`, an ordering assumption aiohttp's connector and the
  gateway keep-alive don't make. Headless `run_test()` does NOT reproduce this
  — test manually via tmux.
- **The gateway task is watched.** `connect(reconnect=True)` runs as a
  background task; if it ends while `_closing` is False the service emits
  `LOST` so the UI can say so. Without that callback the task's exception is
  never retrieved and a revoked token looks exactly like a quiet channel.
  Transient drops go out as `DOWN`/`UP`; the screen sits on them for
  `RECONNECT_GRACE` seconds so a normal resume doesn't flash a banner.
- **The token is the account.** XDG data dir, `0600`, atomic write, flock
  single-instance guard, written only after Discord accepts it, and
  `discord.http`/`discord.gateway` loggers are pinned at INFO because they log
  the Authorization header at DEBUG.
- **All Discord-controlled or exception-derived text renders as plain
  `rich.text.Text`** (or `markup=False` for `notify()`). Textual parses `[...]`
  as markup; a message containing `[/x]` crashes the app otherwise.
- **Selection resolves by `SpaceRow.space_id` / `ChannelRow.channel_id`, never
  by list index** — index↔list coupling desyncs under concurrent updates.
- **The message cursor walks ROWS, not messages.** A reply is two stops: the
  quote it carries, then the message itself (`Row(message_id, quote)`). Every
  key on a quote row acts on the message the quote *shows* — Enter travels to
  it, → answers it, ← rewrites it when it is yours and loaded. One row, one
  subject. The mark lands on `.msg-quote` or `.msg-main`, never on the block
  that holds both, or the two stops would look like one.
- **The selection cursor is never off screen.** PgUp/PgDn move the cursor
  when there is one and scroll to it, and Up from an empty composer enters on
  the last row actually visible, not on the newest message — a viewport that
  travels alone strands the cursor, and the next ↑ teleports the reader back
  to it. Which rows are visible is decided by intersecting each row widget's
  `region` with the pane's `scrollable_content_region`: Textual keeps a region
  for every laid-out widget whether or not it is on screen (above the fold it
  simply has a negative y), and only a never-laid-out one is null — hence the
  documented fallback to the newest message.
- **`MessagePane` must bind every scroll key it wants to mean something else.**
  `ScrollableContainer` sits in its MRO and binds up/down/left/right/home/end/
  pageup/pagedown; while the pane has focus those win over any screen-level
  binding of the same key. PgUp/PgDn were the screen's alone, so they silently
  did nothing but scroll the moment message-selection had focus.
- **Live messages arriving during a history fetch are buffered**
  (`_live_buffer`) and flushed after the batch, else they render above older
  history.

## Testing

`tests/test_app.py` runs everything offline: onboarding through the real
`DsTuiApp` with isolated XDG dirs (autouse fixture), chat behavior via a `Host`
app + `FakeService` stub. Extend `FakeService` when adding service methods —
`ChatScreen` calls them unconditionally. Keyboard flows use `pilot.press(...)`;
anything involving the real terminal driver (eager tasks, rendering) needs a
manual tmux run, not `run_test()`.
