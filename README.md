<img src="assets/banner.png" alt="cctab">

# cctab

[![tests](https://github.com/Drasezv/cctab/actions/workflows/tests.yml/badge.svg)](https://github.com/Drasezv/cctab/actions/workflows/tests.yml) [![license](https://img.shields.io/github/license/Drasezv/cctab)](LICENSE)

Get a Telegram message when a long Claude Code task finishes. See its
estimated API cost alongside the reported five-hour and weekly limits.

<img src="docs/task-done.png" alt="Earlier cctab task notification" width="440">

## Reading the numbers

- **Tokens** counts input, cache writes and output across the main transcript
  and its subagents. Cache reads appear separately. A repeated request ID
  contributes its latest counters once. A partial update keeps the preceding
  values for omitted counters. In `/spend`, copies of a request in multiple
  sessions count toward the first transcript in sorted path order. Older transcripts without request
  IDs fall back to message ID, then row UUID. Anonymous rows count separately.
- **API ≈** uses standard [Anthropic token rates](https://platform.claude.com/docs/en/about-claude/pricing)
  per request. The model, cache lifetime and Haiku 5.5 input tier matter.
  Writes without a lifetime use the five-minute rate. Unknown models or
  conflicting cache totals leave the affected estimate blank. In that case
  `/spend` shows a subtotal only for fully priced tabs. Provider
  markups, fast mode, tool fees, discounts and custom rates are outside this estimate.
- **5 hours / Week** are reported account percentages. A task's share cannot be
  inferred from token prices. **Gateway** appears only if the
  [status line](https://code.claude.com/docs/en/statusline#spend-limit-fields)
  reports a spend limit. Its optional dollar figures may lag the percentage.
- For actual subscription usage credits, check
  [`/usage`](https://code.claude.com/docs/en/costs#check-your-usage-credits-spend)
  in Claude Code. cctab cannot see a personal credit balance from transcripts.

Screenshots show the earlier layout. The current version omits the inferred
share of the five-hour limit.

## Compared to other notifiers

Most of them just say "done". A few do more:
[claude-code-telegram](https://github.com/RichardAtCT/claude-code-telegram)
appends cost, [echook](https://github.com/ChanMeng666/echook) does rate limits
and a quiet threshold, [ccgram](https://github.com/jsayubi/ccgram) does limits
and approval buttons, [tg-claude-bot](https://github.com/xhyumiracle/tg-claude-bot)
does usage bars and settings from the phone,
[Lucarne](https://github.com/tuchg/Lucarne) and
[claude-ntfy-hook](https://github.com/nickknissen/claude-ntfy-hook) do
approvals. Anthropic's [Channels](https://code.claude.com/docs/en/channels)
relays permission prompts.

I wanted all of it in one hook, with no server and nothing to install but
Python.

| | cctab | Official Telegram channel |
|---|---|---|
| Says a long task finished | yes | no |
| Cost, unprompted | yes | no |
| Rate limit usage | yes | no |
| Cost per tab | yes | no |
| Silent on short tasks | yes | n/a |
| Settings from the phone | yes | no |
| Approve from the phone | two buttons | reply with a code |
| Needs | a hook | Bun, MCP server, `--channels` |

Hooks do not get the cost from Claude Code
([#11008](https://github.com/anthropics/claude-code/issues/11008)), so I parse
the session transcripts and price each request by its model.

## Settings, from the phone

Nothing until a task has run for thirty minutes. Failures always come through.

<img src="docs/settings.png" alt="Settings, over Telegram" width="440">
<img src="docs/settings-time.png" alt="The time tab" width="440">
<img src="docs/settings-messages.png" alt="The messages tab" width="440">

`/settings` in the bot: threshold, which messages reach you, and spend. One
message with three tabs, rewritten in place. No config file, no restart.

`/spend` reads the transcripts and prices every tab, using the names Claude Code
already put there.

<img src="docs/spend.png" alt="What every tab cost" width="440">

## Install

In the terminal version of Claude Code:

```
/plugin marketplace add drasezv/cctab
/plugin install cctab@cctab
```

The VS Code extension has no `/plugin`, so run the same thing from a terminal:

```
claude plugin marketplace add drasezv/cctab
claude plugin install cctab@cctab
```

Restart Claude Code once, since hooks are only read at startup. Then type:

```
cctab
```

That is the whole instruction. Claude walks you through the rest.

Connecting is a link, or a QR code if you would rather scan it with your phone.
Telegram opens a window with the bot's name and username filled in; confirm it.
That is the last thing you do. No @BotFather, no token to copy, no Start: cctab
picks the token up, sets the bot's name, description, commands and picture, and
the bot writes to you on its own.

After that it stays quiet until a task runs past thirty minutes, so silence is
normal; `/settings` in the bot lowers that. In the VS Code extension the rate
limit numbers need `use_usage_api`, see [Rate limits](#rate-limits). If the link ever fails,
Claude falls back to the old way through @BotFather.

The token goes to `~/.cctab/config.json` with private file permissions.
Use a dedicated bot. Setup stops if it finds an existing webhook. When
switching bots, clear any explicit plugin chat ID first. Plugin options
override settings saved by setup.

## The rest of the messages

<img src="docs/greeting.png" alt="The first message" width="440">

A failed task shows the error it died on, not the answer it never reached:

<img src="docs/task-failed.png" alt="A failed task" width="440">

A permission request, with the command:

<img src="docs/permission.png" alt="A permission request" width="440">

A question, which has to be answered in the terminal:

<img src="docs/question.png" alt="A question" width="440">

A window running out, said once:

<img src="docs/limit.png" alt="A limit warning" width="440">

## Rate limits

Claude Code passes limits to the statusline and nowhere else. cctab tries, in
order:

1. **Statusline wrapper.** Ask Claude to wire it, or run `scripts/setup.py
   --statusline`. It takes the statusline slot and calls your own statusline
   after itself.

2. **Usage endpoint**, off unless `use_usage_api` is on. Reads the local OAuth
   token and calls an endpoint Anthropic has not documented.

   Needed in the VS Code extension: no statusline there, so the wrapper never
   runs.

3. **Nothing.** Cost still works; it comes from the transcript either way.

Plugin settings, for the things you set once:

| Option | Default | |
|---|---|---|
| `bot_token` | none | Filled in by setup; from @BotFather only if the link fails |
| `chat_id` | auto | Use a private chat ID or pair through setup |
| `min_seconds` | 1800 | Starting threshold, changeable from the phone |
| `statusline_command` | none | Your statusline, run after ours |
| `use_usage_api` | off | Undocumented usage endpoint |
| `name_tasks` | off | Title each push with Haiku, one small call per session |

## Approvals

Off until you turn them on: `/settings`, Messages, `approvals`.

Once on, a permission request arrives with the command and two buttons. Tap one
and the session continues. While it waits, Claude Code waits too, up to a
minute, then the prompt goes to the terminal. That pause is why it ships off.

Menu changes and approvals require the paired private chat and its matching
sender. Keep control of your Telegram account. A group configured manually can
receive notifications but cannot approve requests. For an unpaired manual bot,
use the setup link before it expires or set a private chat ID explicitly.
An ordinary message cannot claim an unpaired bot. Only one request at a
time can wait for Telegram. Concurrent prompts stay in the terminal, as do
requests without a displayable command, file, URL or query, and commands
that would need truncation or redaction. File prompts show the path only.
Check the full diff in your terminal before approving an edit.

The bot checks for commands when hooks run. It does not run a background
server. A repeated notice for the same event in the same session is muted
for 60 seconds after Telegram confirms delivery.

Questions are different. A hook returns yes or no, so when Claude asks you to
pick an option, cctab can only say it is waiting.

## What leaves your machine

The managed setup uses the remote bot manager to provision a bot and deliver
its token. After setup, notifications go directly to the Telegram Bot API.
A message can carry
the tab name, the last ~700 characters of the answer, an error, the command
waiting for approval, and on `/spend` your tab names across projects. Common key and password
patterns are filtered. Redaction can miss secrets. Keep sensitive data out of
commands, titles and answers when forwarding notifications.

Telegram bot chats are not end-to-end encrypted.

Two settings reach out on their own: `name_tasks` sends the start of a session
to Haiku for a title, `use_usage_api` reads your OAuth token and asks Anthropic
for the limits.

## Uninstall

If you installed the statusline wrapper, run `python3 scripts/setup.py --unstatusline`
from the plugin directory before uninstalling. This restores the saved settings
only while the wrapper is still selected. Older versions saved just the command.

```
/plugin uninstall cctab
```

After checking the statusline, delete `~/.cctab` to remove the token, settings and caches.

Run the offline tests with `python3 -m unittest discover -s tests -v`.

Tested with Python 3.10, 3.12, 3.13 and 3.14. QR images require the optional `qrcode` package. Approvals need a Claude Code
with the `PermissionRequest` hook.

MIT. [Drasezv](https://github.com/drasezv)
