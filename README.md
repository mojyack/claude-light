# claude-light

A minimal Claude coding agent: a single stdlib-only Python script that
runs its own agent loop directly against the Anthropic Messages API,
with no Claude Code dependency.

- Two tools: `bash` (foreground or background) and `view_image`
- Near-empty system prompt, no permission prompts, no CLAUDE.md/skills/plugins
- Prompt caching with idle keep-alive; background job output wakes the model as `[event]` messages
- Sessions saved to `./.claude-light/` and resumable, as a tree you can rewind and branch

## Usage

```sh
claude-light                          # interactive REPL (Ctrl-D to exit)
claude-light "fix the failing test"   # one-shot
claude-light --model claude-sonnet-5-5 "..."   # pick a model (default: claude-opus-5-5)
claude-light --cache-ttl 5m           # prompt cache lifetime: 1h (default) / 5m / off
claude-light --append-system-prompt "Answer in Japanese."   # extra system prompt
claude-light -c                       # resume the latest session in this directory
claude-light -r 20261207-013000       # resume a specific session
```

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
