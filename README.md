# claude-light

A minimal Claude / Codex / Antigravity / Muse coding agent using only the
Python standard library (Muse also needs `cryptography` and `websockets`). It
runs its own agent loop directly against the Anthropic Messages API, OpenAI
Responses API, Antigravity's Gemini API or a muse.ai side chat, without
launching Claude Code, Codex or agy for inference.

- Two tools: `bash` (foreground or background) and `view_image`; a file
  edit tool in each model's trained format with the `enable-edit-tool` tweak,
  and a web search tool with `enable-web-search`
- Near-empty system prompt (the provider's identity line and the working directory),
  no permission prompts, no CLAUDE.md/skills/plugins
- Claude prompt caching with idle keep-alive; Codex / Antigravity automatic caching; Muse server-side context; background job output wakes the model as `[event]` messages
- Sessions saved outside the project and resumable, as a tree you can rewind and branch
- Optional sandbox (Linux Landlock) that keeps commands from writing outside the paths you allow
- In tmux, the window is named after the provider (`claude`, `codex`, ...)
  while claude-light runs; the old name comes back at exit

## Usage

```sh
claude-light                          # interactive REPL (Ctrl-D to exit)
claude-light "fix the failing test"   # one-shot
claude-light --model claude-sonnet-5-5-high "..."   # pick a model+effort (default: claude-opus-5-5-high)
claude-light --provider codex "fix the failing test"  # Codex (default: gpt-6.1-sol-medium)
claude-light --provider codex --model gpt-6.1-terra-high "..."
claude-light --models                         # list the provider's model+effort ids and exit
claude-light --provider codex --models        # same, for Codex
claude-light --provider agy "fix the failing test"    # Antigravity (default: gemini-4-hydrogen-medium)
claude-light --provider agy --model gemini-4-hydrogen-high "..."
claude-light --provider muse-chat "fix the failing test"  # Muse, in a muse.ai side chat
claude-light --cache-ttl 5m           # prompt cache lifetime: 1h (default) / 5m / off
claude-light --append-system-prompt "Answer in Japanese."   # extra system prompt
claude-light --sandbox                # commands cannot write anywhere
claude-light --allow-write . --allow-write /tmp --allow-write /dev/null   # ...except here
claude-light -c                       # resume the latest session in this directory
claude-light -r 20261207-013000       # resume a specific session
claude-light -T forbid-big-search     # find / grep -r refuse to search / , $HOME, ...
```

Every option has a one-letter form: `-p` `--provider`, `-m` `--model`,
`-l` `--models`, `-t` `--cache-ttl`, `-a` `--append-system-prompt`,
`-s` `--sandbox`, `-w` `--allow-write`, `-T` `--tweaks`, `-c` `--continue`,
`-r` `--resume`
(e.g. `claude-light -p codex -m gpt-6.1-terra-high -w . "..."`).

Sessions are saved per working directory under
`$XDG_STATE_HOME/claude-light/sessions/<percent-encoded cwd>/` (default
`~/.local/state/`), not in the project: the model would otherwise find its
own transcripts there, and reading one back can make the API refuse to
answer. The provider and model are saved with each session; `-c` / `-r`
reuse them. Older sessions load as Claude sessions. Start a new session to
change provider.
`--cache-ttl` and `/keepalive` apply to Claude; Codex, Antigravity and Muse
manage caching automatically and send no idle keep-alive requests.

`--sandbox` runs the model's commands (background jobs and everything they
start included) and edits with the whole filesystem read-only: no writing,
truncating, creating, deleting, renaming or linking. Each `--allow-write
PATH` (repeatable, implies `--sandbox`) opens a directory and everything
under it, or a single file such as `/dev/null`; nothing is open by default,
not even the working directory, `/tmp` or `/dev/null`. Paths must exist;
relative ones are taken from the working directory. The system prompt tells
the model what it may write to. Reading, the network and claude-light itself
(sessions, command logs) are not restricted. It uses Landlock (Linux 6.2+,
no root needed) and fails to start without it. It is a guard against
accidents, not a security boundary: a command can still ask a process
outside the sandbox (a `systemd --user` unit, a docker socket) to write for
it, and inside an allowed directory anything can still be deleted.

`--tweaks LIST` (or `$CLAUDE_LIGHT_TWEAKS`, which `--tweaks` replaces)
turns on optional changes that make some models do better, as
comma-separated names, some with `=VALUE`. All are off by default;
[docs/model-tune.md](docs/model-tune.md) says which to turn on for which
model, with the measurements.
- `forbid-big-search[=DIR:DIR...]`: `find` and `grep -r` refuse to search
  any of the directories themselves (subdirectories are fine), so that a
  search of the whole disk does not run until the timeout; `find` is let
  through with `-maxdepth`. Default: `/:/usr:/home:/var:/opt:/nix:~`; a
  value replaces it. Directories that do not exist are ignored. This works
  through shims put first in the commands' PATH; like the sandbox it
  guards against accidents (the real command can still be run by its full
  path), and the system prompt does not mention it: a refusal says what to
  do instead.
- `enable-edit-tool`: a file edit tool in the format the provider's models
  were trained on: Anthropic's text editor (Claude), `apply_patch`
  (Codex), the Gemini CLI's `replace` and `write_file` (Antigravity), an
  `edit` command with SEARCH/REPLACE blocks described in the tool protocol
  (Muse). An edit changes nothing unless its old text is found exactly
  (a text editor or `replace` edit: exactly once, or the expected number of
  times), and a miss says where something close is. Edits are shown as a
  diff. The system prompt does not push the tool, so the model still uses
  `sed -i` or a script where one command does more.
- `enable-web-search` (experimental): a web search tool in the form the
  provider's models were trained on. Each search is shown as
  `[web_search] QUERY`, and the summary line counts them.
  - Claude: Anthropic's server-side web search (`web_search_20250305`, at
    most 5 searches per request), run by the API within a reply. The
    hosts of its results are shown, and the pages cited in the reply as
    `[source] URL` lines. The results stay in the history (encrypted, for
    the model only).
  - Codex: the Responses API's built-in `web_search`, also run by the
    server (opening or searching a page is shown too); cited pages as
    with Claude.
  - Antigravity: the Gemini CLI's `google_web_search`. claude-light runs
    each call as a request of its own with Google Search grounding, on
    the session's model; the result is the grounded answer with `[n]`
    markers and its sources.
  - Muse: the protocol lets Muse use its own tools on its server to
    search and read the web (from the next time the protocol is sent: a
    new side chat or after compaction). Its searches are not shown.

A reply the API refuses (`refusal`, or a provider's safety filter) or cuts
off (`max_tokens`, context window) ends the turn with a `[stopped]`
line; its tool calls are not run, and a one-shot run exits with status 1.
A refusal usually repeats while what triggered it stays in the
conversation: `/goto` back to before it.

Muse (`muse-chat`) is not a completion API but Meta's Muse agent, which keeps
each conversation on its server, so it works differently:

- Each claude-light session talks to a side chat (named `claude-light: <dir>`).
  Requests send only what the side chat has not seen; Muse adds its own system
  prompt, tools and memory (about 70k tokens), caches and compacts the history.
  claude-light's system prompt and tool protocol go in the first message (and
  again after Muse compacts).
- Muse cannot call client tools, so it writes `<bash>` / `<view_image>` tags
  and gets `<result>` tags back. Its own tools run on its VM, not here.
  With `enable-edit-tool` it edits files with an `edit` command
  (SEARCH/REPLACE blocks on stdin) put first in the commands' PATH.
- Turns cannot be taken back on the server: after `/goto` (or resuming a
  branch the side chat has moved past) the conversation is replayed into a
  new side chat. Ctrl-C cancels Muse's reply and stays in the same side chat.
  `/delete` also deletes the side chats that only the deleted turns used.
- The meter's `in` adds up Muse's `[usage]` context tokens of every model
  call (Muse's own tool steps too); Muse reports no cache figures.
- The model is Muse's own setting (`auto/auto`), whose effort Muse fixes
  at high, so its only model id is `auto/auto-high`; `--model` must match it.

Every provider names its models the Antigravity way: a model and its effort
as one id (`<model>-<effort>`, e.g. `gpt-6.1-sol-medium`,
`gemini-4-hydrogen-high`). `--models` lists the ids of a provider;
`--model` accepts only those ids, and a bare model name is rejected with
the available list. The effort goes to the API as `output_config.effort`
(Claude, with adaptive thinking), `reasoning.effort` (Codex) or
`generationConfig.thinkingConfig.thinkingLevel` (Antigravity). Claude takes
`low` / `medium` / `high` / `xhigh` / `max`, Codex `low` / `medium` /
`high` / `xhigh`, Antigravity `minimal` / `low` / `medium` / `high` /
`xhigh` on the models its API lists for the account. Muse's effort is set
by Muse itself (high), so muse-chat has the single id `auto/auto-high`.

At the prompt: `/keepalive [on|off]`, `/status`, `/tree`, `/goto N`,
`/goto -N`, `/goto +N`, `/delete N`, `/help`.
`/tree` shows the turns of the session (every branch) numbered, `[0]`
being the start; `/goto N` jumps back or forward to just after turn N, and
what you type there grows a new branch (to redo turn N, `/goto` the turn
before it). `/goto -N` goes back N turns from where you are along the
way here: `/goto -1` to just before the current turn, to redo it.
`/goto +N` goes forward N turns, but not past a fork: there it stops
without moving and names the branches to `/goto` instead. The
prompt comes back with the input of the turn that followed there already
typed (the one you came from, else the newest), ready to edit
and send again. Only the conversation moves; files changed by commands stay as
they are. `/delete N` asks, then deletes turn N and every turn after it
(the rest of that branch and any branches off it) from the session file
for good; turns on the way to where you are cannot be deleted (`/goto`
elsewhere first). The turns are numbered again afterwards. Ctrl-G opens
the typed text in `$VISUAL`/`$EDITOR` (default `vi`) and puts what you
save back at the prompt (multi-line is fine); Enter sends it. Ctrl-C while a
command runs lets you kill it (`k`), move it to the background (`b`) or
keep waiting (`c`).

## Setup

Requires `python3` only. Symlink it onto `PATH`:

```sh
ln -s "$PWD/claude-light" ~/.local/bin/claude-light
```

It reuses the Claude plan OAuth credentials from
`$CLAUDE_CONFIG_DIR/.credentials.json` (default `~/.claude/`), so log in
once with the Claude Code CLI first. Refreshed tokens are written back.


For Codex, it reads the file credentials produced by `codex login` from
`$CODEX_HOME/auth.json` (default `~/.codex/auth.json`) and refreshes ChatGPT
OAuth tokens as needed. If Codex stores credentials in a system keyring,
configure `cli_auth_credentials_store = "file"` in its `config.toml` and log in
again. Alternatively, set `OPENAI_API_KEY` to use the OpenAI API; this takes
precedence over saved Codex credentials. A saved API key from `codex login
--with-api-key` also works. ChatGPT credentials use the Codex backend; API keys
use `https://api.openai.com/v1/responses`.
See [official OpenAI authentication documentation](https://learn.chatgpt.com/docs/auth)
and [Responses function calling](https://developers.openai.com/api/docs/guides/function-calling).

For Antigravity, it reads the Google login of the Antigravity CLI from
`~/.gemini/antigravity-cli/antigravity-oauth-token`, so run `agy` once and log
in first. Refreshed tokens are written back (agy keeps working with them).
Requests go to the Cloud Code Assist endpoint agy uses, on the account's
Antigravity quota.

For Muse, log in once with `tools/login-muse.py [EMAIL|PHONE]`: it has a
one-time code sent to you, asks for it and saves the session cookies to
`$XDG_CONFIG_HOME/claude-light/muse.json` (default `~/.config/`, mode 0600),
where the gateway tokens are cached too. Muse needs the `cryptography` and
`websockets` packages (the other providers do not).

The executable imports the sibling `claude_light/` package. Keep them together;
symlinking the executable onto `PATH` still works.

## Code layout

- `claude-light`: executable entry point
- `claude_light/cli.py`: CLI, REPL and slash commands
- `claude_light/agent.py`: shared agent loop and tool dispatch
- `claude_light/terminal.py`: terminal rendering, readline editing and tmux window name
- `claude_light/tools.py`: tool schemas, shell jobs and image tool
- `claude_light/tweaks.py`, `shim.py`: tweaks and the command shims enforcing some
- `claude_light/edit.py`: file edits of `enable-edit-tool` (trained formats, `edit` command)
- `claude_light/sandbox.py`: Landlock sandbox for commands (`--sandbox`)
- `claude_light/messages.py`, `sessions.py`: conversation blocks and session trees
- `claude_light/cache.py`: cache tracking and status
- `claude_light/providers/anthropic.py`: Claude authentication and Messages API
- `claude_light/providers/codex.py`: Responses streaming and history translation
- `claude_light/providers/codex_auth.py`: Codex credentials and OAuth refresh
- `claude_light/providers/agy.py`: Antigravity (Gemini) streaming and history translation
- `claude_light/providers/agy_auth.py`: agy credentials and Google OAuth refresh
- `claude_light/providers/muse_chat.py`: Muse side chats, tool tag protocol and sync
- `claude_light/providers/muse_gateway.py`: muse.ai login state and Noise gateway
- `tools/login-muse.py`: muse.ai OTP login for the muse-chat provider

Run offline integration tests (no credentials or network needed):

```sh
python3 -m unittest discover -s tests -v
```
