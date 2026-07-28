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
  page), scrolling to the top (one more page), sending, and ACKing the channel
  being read. No polling, no prefetch, no bulk "mark all read".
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
