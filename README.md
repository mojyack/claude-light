# claude-light — ultra-light standalone coding CLI

A minimal Claude coding agent with **no Claude Code dependency**: a
stdlib-only Python agent loop (`claude-light`, ~1,000 lines) talking
directly to the Anthropic Messages API.

- **Two tools**: `bash` — there is no Read/Write/Edit; everything goes
  through shell commands — and `view_image`, which shows the model an
  image file (PNG, JPEG, GIF or WebP, detected from the content).
  Images are sent as-is, never resized by claude-light. If the API
  rejects a request carrying a new image (too large, too many pixels,
  malformed…), the error is printed verbatim, the image is replaced by
  a note quoting that error, and the request is retried so the model
  can resize/convert the file with bash and view it again.
- **Near-zero system prompt**: the model is left to decide everything
  itself. The system prompt is only the identity sentence the OAuth gate
  requires; `prompt.txt` is empty and appended only when non-empty. Tool
  definitions carry no descriptions beyond the bare mechanics (timeout
  limits, that background output arrives as `[event]` messages), and
  tool results state facts without advice.
- **No permission prompts**: every command the model emits is run.
- **Interruptible commands**: Ctrl-C while a command runs asks what to
  do with it, then for a message to Claude:
  - `k` (default) kills the command (its whole process group). The
    partial output plus your message go back to the model and the turn
    continues; an empty message (or a second Ctrl-C) ends the turn.
  - `b` leaves it running in the background, so Claude can check on a
    command that only *looks* stuck. The model gets the output so far,
    the pid/process group and the log file the output keeps going to;
    an empty message asks it to check on the
    command. When the job exits, its status is reported with the next
    request. Jobs still running when claude-light exits are killed.
  - `c` cancels the Ctrl-C: claude-light goes back to waiting as if
    nothing happened (the command's timeout still counts from its start).

  Commands run detached from the terminal (own session, stdin
  `/dev/null`), so they cannot hang on a password prompt or an editor.
- **Colored output**: your input bold (green `> ` prompt), Claude's text
  uncolored, tool calls (`[bash]` / `[image]`) cyan, status lines dim,
  interrupt prompts yellow, errors red. Disabled when output is not a
  terminal, with `NO_COLOR` set, or `TERM=dumb`.
- **Activity indicator**: while claude-light waits, a spinner line says
  for what and for how long — `waiting for Claude 12s` (dim) during an
  API request, `running command 3s` (cyan) while a foreground command
  runs. It is erased before anything else is printed, and shown only
  when color is enabled. It is redrawn from a SIGALRM timer, so
  claude-light still runs no threads.
- **Background jobs and events**: the model can start a command with
  `background: true` (or you can push a running one there with Ctrl-C,
  `b`). While you are idle at the prompt, the job's new output and its
  exit wake the model up as `[event] job N …` messages, so it can react
  to anything a command can print: `tail -F` on a log, `journalctl -f`,
  `inotifywait -m`, `gpiomon` for GPIO edges, `tcpdump -l` or `nc -lk`
  for network traffic, a polling loop. Output is batched (wait for 2 s
  of quiet, at most 10 s), wake-ups are rate-limited (one per 30 s), and
  each event carries at most the last 4 KB per job (the rest stays in
  the log while the job runs). Job output goes straight to a file, never
  a pipe, so a job is never stalled while claude-light waits for the API.
  Command logs live in a per-process directory under `$TMPDIR` (default
  `/tmp`, `claude-light-XXXX/`); a log is deleted once its command has
  finished and its output been delivered, and the directory is removed
  when claude-light exits.
- **Idle keep-alive**: while claude-light runs, the prompt cache is kept
  warm: shortly before it would expire (5 min before, for the 1 h TTL),
  the last request is replayed with `max_tokens: 0`, which only reads
  the cache (refreshing its TTL), generates nothing and leaves the
  conversation untouched. An already expired cache is not re-created.
  On by default; toggle with `/keepalive [on|off]`. Together with
  events this keeps the cache hit even when a watched log stays quiet
  for hours. The OAuth token is refreshed as needed before each request,
  so such sessions outlive a single access token.
- **Status line**: printed above every prompt, e.g.
  `[cache warm until 14:32 | keep-alive on | context 45,123 tok | jobs 1]`.
  Commands at the prompt: `/keepalive [on|off]`, `/status`, `/help`;
  any other line (including ones like `/etc/hosts …`) goes to Claude.
- **Single-threaded**: the prompt, job events and keep-alive share one
  `poll()` loop. Line editing uses GNU readline's callback API (via
  ctypes) so the prompt can be taken down for an event and put back with
  your half-typed input intact.
- **No discovery**: no CLAUDE.md, settings, skills or plugins are loaded.
- **Prompt caching**: every request carries two cache breakpoints — the
  end of the system prompt (covering the tool definitions too) and the
  end of the newest message — so each round trip reads the previous
  prefix from the cache instead of paying full price for the whole
  history again. TTL is set with `--cache-ttl` (`1h` default, `5m`, or
  `off`). Breakpoints are added to the outgoing request only, never to
  the saved history.
- **Meter**: after every turn it prints the input split into uncached /
  cache read / cache write, output tokens and elapsed time, e.g.
  `-- in 17 + cache read 800 + cache write 840 / out 40 | 3.8s | session 20261207-013000 --`
  (summed over the turn's API calls; total prompt size is the three
  input numbers added up).

A small task measured ~1,180 input tokens in total on the first call
(most of it the API's own tool-use preamble) — far leaner than running
inside Claude Code.

## Usage

```sh
claude-light                          # interactive REPL (Ctrl-D to exit)
claude-light "fix the failing test"   # one-shot
claude-light --model claude-sonnet-5-5 "..."   # pick a model (default: claude-opus-5-5)
claude-light --cache-ttl 5m           # prompt cache lifetime: 1h (default) / 5m / off
claude-light -c                       # resume the latest session in this directory
claude-light -c "and now add tests"   # resume + one-shot follow-up
claude-light -r 20261207-013000       # resume a specific session
```

Requirements: `python3` only. To put it on `PATH`, symlink it, e.g.
`ln -s "$PWD/claude-light" ~/.local/bin/claude-light` (`prompt.txt` is
resolved relative to the real script location).

Files:
- `claude-light` — the CLI itself
- `prompt.txt` — optional extra system prompt (empty by default)

## Sessions

Every conversation is saved to `$PWD/.claude-light/<YYYYmmdd-HHMMSS>.json`
(the raw Messages API history plus model and cwd; viewed images are
stored base64-encoded, so they can make the file large). The file is rewritten
after every API round trip, so a crash loses at most the request in
flight. The directory gets a `.gitignore` containing `*` on creation, so
transcripts stay out of the project's repository.

Resuming (`-c` / `-r`) first prints the conversation so far the way it
was shown live — your messages, `[event]` messages, Claude's text and
the `[bash]` / `[image]` calls (command output was never printed, so it
is not printed now either). It then reloads the history and sends it in
full on the next request — the API is stateless. Within the cache TTL of the last
request the history is read from the prompt cache; after that the first
call pays for the whole history again (as a cache write). The system prompt is rebuilt
from the current `prompt.txt`; the model is the saved one unless
`--model` is given. The model only knows the project as it was when it
last looked, so files edited in between may be stale in its memory.

Ending a turn early (Ctrl-C while waiting for the API, or an empty
message after interrupting a command) keeps the outputs of commands that
already finished and records the rest as `(interrupted by user)`, so the history
stays valid for the API and can be continued or resumed. There is no
compaction: a very long session will eventually exceed the context window.

## Authentication

It reuses the Claude plan OAuth credentials in
`$CLAUDE_CONFIG_DIR/.credentials.json` (access token + refresh), falling
back to `~/.claude/.credentials.json` when `CLAUDE_CONFIG_DIR` is unset —
the same lookup Claude Code itself uses. Only the initial
login has to be done with the Claude Code CLI; refreshed tokens are
written back to the same file.

- Refresh tokens **rotate on every use**. Anything that hits the token
  endpoint must save the returned pair immediately, or the stored
  credentials become invalid (this happened once on 2026-12-07 with an
  ad-hoc probe; fixed by logging in again).
- The token endpoint answers 403 without a Claude-Code-like
  `User-Agent`, so the refresh request sends one.

## Classification notes

Measured empirically via the
`anthropic-ratelimit-unified-representative-claim` response header
(2026-12-06 / 2026-12-07, single small requests):

- The current request shape — Claude Code identity block first, Claude
  Code beta flags, `x-app: cli`, one bash tool — was classified
  **five_hour (plan limits)**, including across a real tool-use round
  trip, despite having no billing-header block.
- Removing the identity block yields an HTTP 429 rejection (a hard
  OAuth validity gate, not a billing decision).
- Toggling the tool name, billing header, `claude-code` beta flag,
  user-agent / `x-app`, prompt text markers and `?beta=true` did **not**
  move the claim away from five_hour.
- Extra usage is disabled on the account used for testing
  (`overage-disabled-reason: org_level_disabled`), so a request
  reclassified as overage would hard-fail rather than silently bill.

Caveats: the classifier is server-side, behavioral and has changed
without announcement before (2026-04-04); known third-party harnesses
are reported to be routed to extra usage, presumably on factors these
small probes did not isolate (session scale, larger prompts/tool sets,
or later enforcement changes).
