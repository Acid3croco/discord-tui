# dstui

Discord in your terminal — keyboard only.

A two-level sidebar (your personal space, then your servers), a message pane,
and a composer. DMs, group DMs and server text channels, read and write.

Built with [Textual](https://textual.textualize.io/) and
[discord.py-self](https://github.com/dolfies/discord.py-self), the sibling of
`discord.py` that speaks to Discord as a *user account* rather than a bot —
bots cannot see your DMs or the servers you are in.

```
┌─────────┬──────────────┬──────────────────────────────┐
│ ★ Perso │ #general     │ Alice  14:02                 │
│ ▸ Devs  │ #announce    │ hey, did you see the PR?     │
│ ▸ Zoo   │ #random      │                              │
│         │              │ Alice                        │
│         │              │ hey, did you see the PR?     │
│         │              │ You  14:03                   │
│         │              │ on it                        │
│         │              ├──────────────────────────────┤
│         │              │ Type a message…              │
└─────────┴──────────────┴──────────────────────────────┘
```

## ⚠️ Read this before installing

Discord has no official API for user accounts. dstui logs in with your
personal account token, like every other terminal Discord client
(discordo, endcord, the late cordless).

- **Using a third-party client violates Discord's Terms of Service.**
- **Discord can disable your account for it.** It has happened to users of
  other terminal clients — cordless's own author was banned.
- dstui keeps its traffic deliberately quiet (no member scraping, no polling,
  no automation, history only when you open a channel). That lowers the
  exposure. It does not remove it.
- **Never use dstui on an account you cannot afford to lose.**

The first screen makes you type `yes` before it will even ask for a token.

## Install

Requires Python 3.11+.

```bash
uv tool install git+https://github.com/Acid3croco/discord-tui
# or from a local checkout:
uv tool install /path/to/discord-tui
# or with pipx:
pipx install git+https://github.com/Acid3croco/discord-tui
```

Then run:

```bash
dstui
```

## First run

1. Read the risk screen, type `yes`.
2. Paste your user token. To find it in the official desktop or web client:
   press `Ctrl+Shift+I` → **Network** tab → send a message (or reload) → click
   any request to `discord.com/api` → **Request Headers** → copy the value of
   the `authorization` header.
3. That's it — no captcha, no email/password flow.

The token is stored at `~/.local/share/dstui/token`, owner-readable only
(`0600`). It grants full access to your account with no password or 2FA
prompt: never share it, never commit it. `dstui --logout` deletes it.

**Tokens never refresh.** A Discord user token is a static session
credential, not an OAuth token — there is nothing to renew. It stays valid
until something kills it: a password change, enabling or disabling 2FA,
"log out all devices", or logging out of the session it came from. That last
one is the trap: the token you copy belongs to *that* browser tab or desktop
client, so take it from one you won't sign out of.

When a token dies, dstui says so rather than sitting there looking connected:
at startup it drops the dead token and sends you back to the paste screen; if
it dies mid-session, a banner appears across the top.

## Keys

| Key | Where | Action |
| --- | --- | --- |
| `↑`/`↓` or `j`/`k` | either sidebar level | move |
| `Enter` or `→`/`l` | level 1 (Perso / servers) | jump to that space's channels |
| `Enter` or `→`/`l` | level 2 (channels) | open the conversation |
| `←`/`h` | level 2 | back to level 1 |
| `Enter` | composer | send |
| `Esc` | anywhere | walk outward: composer → channels → servers |
| `←` | empty composer | back to the channel list |
| `↑` | empty composer | pick a message to answer or rewrite — the last one on screen |
| `↑`/`↓` | picking a message | move through the conversation, quotes included |
| `→` | picking a message | reply to it, back to the composer |
| `←` | picking one of yours | edit it: the text lands in the composer |
| `Enter` | picking a quote | jump to the message it answers |
| `→`/`←` | picking a quote | reply to / edit the message it answers |
| `Esc` | picking a message | back to the composer, nothing armed |
| `Esc` | composer, reply armed | cancel the reply |
| `Esc` | composer, editing | cancel the edit and clear the composer |
| `Enter` | composer, editing | replace that message instead of sending |
| `PgUp`/`PgDn` | composer | scroll the conversation a page (focus stays in the composer) |
| `PgUp`/`PgDn` | picking a message | move the cursor a page; the pane follows it |
| `Home`/`End` | empty composer | top (loads older) / bottom (back to now) |
| `Ctrl+K` | anywhere | palette: jump to any DM, group or channel |
| `Ctrl+R` | anywhere | refresh the sidebar and the open conversation |
| `Ctrl+Q` | anywhere | quit |

Moving the cursor through level 1 repaints level 2 as you go, so you can
browse every server without opening anything — no network, no read receipts.

`Ctrl+K` matches across both levels: typing `devs gen` finds `Devs › #general`,
`hel` finds `Héloïse`.

## What works

- Direct messages, group DMs, and server text channels — read and write
- Replies: `↑` from an empty composer picks the message, `→` arms it, and the
  one you are answering keeps a border until you send or press `Esc`
- The cursor and the view stay together: `PgUp`/`PgDn` move the selection a
  page at a time rather than sliding the pane out from under it, and `↑` picks
  up wherever you have paged to instead of snapping back to the newest message
- Editing your own messages: `←` on one of yours loads its text into the
  composer, marks it in a second colour, and the next `Enter` rewrites it
- Quoted replies: a message that answers another shows who it answers and
  what they said, dimmed and tight above itself, so a conversation reads
  without scrolling back
- Jump to the original: `↑` onto a quote, `Enter`, and the message it answers
  is centred in the pane and flashes once — loading a window of history around
  it first if it had scrolled out of reach
- Live messages, edits and deletions
- Unread markers and mention badges on both sidebar levels
- Typing indicators
- History backfill in both directions: up for older, down for newer after a
  jump has left you in the middle of the past. One page per scroll gesture,
  never a prefetch loop
- Read-only channels: the composer disables itself instead of failing on send
- Connection banner: a lingering reconnect or a dead gateway is visible in the
  UI, never just in the log file
- Unicode emoji render as themselves; custom server emotes become their
  shortcode (`:Blush:`), tinted so they read as emotes
- Messages go out as fast as you type them. Discord's own per-channel limit is
  the only brake, and the library waits it out transparently

## Not there yet

- Attachments show as `[N attachment(s)]` — no upload, no inline media
- Custom emotes are CDN images, so only their name is shown. Drawing them
  would mean per-emote downloads and terminal graphics protocols that fight
  Textual's renderer
- No threads, no forum channels, no voice
- No reactions, no message deletion
- A quote of a message Discord neither inlined nor kept in cache reads
  "message unavailable" until a page of history brings the original back
- Edits to messages that fell out of the client cache are missed

## License

MIT
