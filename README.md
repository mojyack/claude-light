# claude-light

A minimal Claude / Codex coding agent using only the Python standard library.
It runs its own agent loop directly against the Anthropic Messages API or
OpenAI Responses API, without launching Claude Code or Codex for inference.

- Two tools: `bash` (foreground or background) and `view_image`
- Near-empty system prompt, no permission prompts, no CLAUDE.md/skills/plugins
- Claude prompt caching with idle keep-alive; Codex automatic caching; background job output wakes the model as `[event]` messages
- Sessions saved to `./.claude-light/` and resumable, as a tree you can rewind and branch

## Usage

```sh
claude-light                          # interactive REPL (Ctrl-D to exit)
claude-light "fix the failing test"   # one-shot
claude-light --model claude-sonnet-5-5 "..."   # pick a model (default: claude-opus-5-5)
claude-light --provider codex "fix the failing test"  # Codex (default: gpt-6.1-sol)
claude-light --provider codex --model gpt-6.1-terra "..."
claude-light --cache-ttl 5m           # prompt cache lifetime: 1h (default) / 5m / off
claude-light --append-system-prompt "Answer in Japanese."   # extra system prompt
claude-light -c                       # resume the latest session in this directory
claude-light -r 20261207-013000       # resume a specific session
```

The provider and model are saved with each session; `-c` / `-r` reuse them.
Older sessions load as Claude sessions. Start a new session to change provider.
`--cache-ttl` and `/keepalive` apply to Claude; Codex manages caching automatically
and sends no idle keep-alive requests.

At the prompt: `/keepalive [on|off]`, `/status`, `/tree`, `/goto N`, `/help`.
`/tree` shows the turns of the session (every branch) numbered, `[0]`
being the start; `/goto N` jumps back or forward to just after turn N, and
what you type there grows a new branch (to redo turn N, `/goto` the turn
before it). Only the conversation moves; files changed by commands stay as
they are. Ctrl-G opens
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

The executable imports the sibling `claude_light/` package. Keep them together;
symlinking the executable onto `PATH` still works.

## Code layout

- `claude-light`: executable entry point
- `claude_light/cli.py`: CLI, REPL and slash commands
- `claude_light/agent.py`: shared agent loop and tool dispatch
- `claude_light/terminal.py`: terminal rendering and readline editing
- `claude_light/tools.py`: shell jobs and image tool
- `claude_light/messages.py`, `sessions.py`: conversation blocks and session trees
- `claude_light/cache.py`: cache tracking and status
- `claude_light/providers/anthropic.py`: Claude authentication and Messages API
- `claude_light/providers/codex.py`: Responses streaming and history translation
- `claude_light/providers/codex_auth.py`: Codex credentials and OAuth refresh

Run offline integration tests (no credentials or network needed):

```sh
python3 -m unittest discover -s tests -v
```
