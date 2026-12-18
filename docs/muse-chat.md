# Muse chat: how its context and caching work

Notes from investigating muse.ai (Meta's Muse, the chat product, not a code
API) for the `muse-chat` provider. Observed in 2026-12 against the web client
(`hatch-web`) protocol that muse-proxy reverse-engineered; everything here is
undocumented and may change.

## Transport

- Login (`tools/login-muse.py`): `POST /api/auth/native/restart` (gives
  `csrf_token`), `send-otp {contact_point, region}` (with headers
  `X-Hatch-CSRF-Token`, `x-hatch-caa-reg-entry-point: login_home`,
  `x-hatch-waterfall-id`), `confirm-otp {otp_code, remember_device, ...}`
  (answers `redirect_to`), then `GET /` sets the `hatch_sess` session cookie.
  Cookies from earlier steps (`hatch_native_auth_*`) must be kept. The page `https://muse.ai/` embeds
  `window.__HATCH_GATEWAY_INIT__` (`vmName`, `authToken`, `noiseNotaryToken`;
  the notary token carries its expiry as `timeout:<epoch>`).
- Gateway: `wss://hatch.metaaivm.com/v1/noise?vm_id=..&auth_token=..&notary_token=..`,
  Noise_XX_25519_AESGCM_SHA256, then HTTP-like requests framed in protobuf,
  multiplexed by stream id. Bodies may be zstd-compressed.
- The server is the user's own VM ("jarvis" daemon). The full method table
  is in the web bundle (`{method:"chat.stream",httpMethod:"POST",path:"/chat/stream",...}`).

## Chat API

| Request | Use |
|---|---|
| `POST /chat/stream` | Send a message. Body: `items` (`{type:"text",text}`, `{type:"image",mime_type,data_base64,filename}`) or `message`, `session_id`, `node_id`, `capabilities`, `timezone`. Returns only an ack (`message_id`, `session_id`). A new `session_id` creates a side chat. |
| `POST /chat/subscribe` | NDJSON event stream. `{session_id}` for one side chat; `{}` (global) does **not** carry side-chat deltas, only `sessions.updated`. A not-yet-existing side chat cannot be subscribed to: take a seq from a global subscription, send, then subscribe with `after_stream_seq`, `after_chat_event_seq`. Subscribing takes ~0.15 s and the stream can be kept for many turns. |
| `GET /chat/history?session_id=&limit=&after_seq=&before_seq=` | Transcript events (`message.user` / `message.assistant`, `seq`, `payload.metadata`). `limit` alone gives the newest ones. |
| `POST /chat/cancel {session_id}` | Stop the running turn (the reply is kept with status `interrupted`). |
| `POST /session/rename {session_id,title}` | Rename. Muse auto-titles after the first turn and overwrites earlier renames. |
| `POST /session/delete {session_id, method: "/api/session/delete"}` | Delete a side chat (answers `deleted: true`, `session_id`, `root_agent_id`). The body must repeat the route as `method`: without it the answer is 400 "`method` must be `/api/session/delete`"; `DELETE /session/delete` is 403 ("matched route missing from endpoint ACL"). `/session/rename` needs no such field. |
| `GET /model`, `POST /model` | Account-wide model setting. Only `auto/auto` ("Muse Spark" in turn metadata), `context_window_tokens: 350000`. |
| `GET /config` | `llm.reasoning.{root_agent,subagent}.effort` (`high`). |

Turn events on a session subscription: `task.status` (`running` →
`completed`/`failed`/`cancelled`, root when `task_id == root_agent_id`; a
subscription first replays the last status, so wait for `running` first),
`agent.status` (`activity_code`: `working`, `responding`, `compacting`,
`online`), `delta.message_start` / `delta.text_append` /
`delta.message_done` (`message_seq`; `done` has the final `transcript`),
`message.user`, `model_lock.updated` (`locked` when model access is blocked),
`approvals.snapshot`, `sessions.updated`. `delta.message_done` (the final
text, with the `[usage]` line) can arrive after the root `completed`, so a
client should wait briefly for it. Seqs are global per account and
match the history's `seq`.

## Context

- The conversation lives on the server, per side chat. A client sends only
  the new message; there is no way to send a full message list.
- Muse builds the prompt itself. As Muse described it (asked to report what
  it sees, not verified otherwise):
  1. A long system prompt (persona, memory, side chats, filesystem, security, ...).
  2. JSON schemas of ~100 tools (`muse.exec`, `muse.read/write/edit`,
     `muse.memory_*`, `browser.*`, `chat.*`, `process.*`, `subagent.*`,
     `widget.*`, ...), plus namespaces loaded on demand.
  3. A developer message: goals, skills, connectors, saved logins, policies.
  4. Injected files: `~/AGENTS.md`, `~/SOUL.md`, `~/TOOLS.md`, `~/IDENTITY.md`,
     `~/USER.md`, `~/MEMORY.md`, memory indexes.
  5. Per user turn, a developer preamble: timestamp, timezone, device id,
     "Sent from: web", reminders (check memory, follow-through, ...). The
     first turn of a side chat also gets browser status and a "Recent Chats"
     summary of other chats.
- Measured: a side chat with one trivial turn already uses
  `context_used_tokens ≈ 71,400` of 350,000. Each trivial exchange adds
  ~470 tokens (preamble and message).
- Muse's own tool calls stay in the context (a memory search showed up as a
  `[BEGIN USER CONTEXT ... source=memory]` block).
- Compaction: when the conversation grows, older messages are summarized
  (`agent.status` shows `compacting`; also `/compact`). Instructions given
  only in early messages may be lost, so the provider resends its protocol
  after a compaction.
- Memory is shared across chats: Muse may save facts from a side chat and
  search them in others.

### Things that do not work

- `hidden_prompt` in `/chat/stream` (present in the web code) had no effect,
  neither in the same turn nor later. There is no system-prompt slot.
- `client.register_capabilities` / `client.invoke` only cover fixed UI
  commands (navigation, voice); no client-side tools.
- Rewinding: `POST /api/chat/delete-message` (pop turns) answers
  `403 chat.delete_message is disabled`. `POST /api/chat/delete-turn
  {message_id,session_id}` accepts only a user message, blanks it and starts
  a "context rebuild", but the assistant reply stays and its content was
  still visible to the model afterwards. Treat side chats as append-only.

## Caching and usage

- No cache figures are exposed. Usage display (`/usage on|off`, a per-account
  chat command) appends to every reply:
  `[usage] context_tokens=71875 response_tokens=16 source=provider cost=unavailable`.
  `context_tokens` is summed over all model calls of the turn: a turn where
  Muse ran one tool of its own showed ~149k with a ~74k context.
- `/status` (also a chat command, kept out of the context) gives
  `context_used_tokens`, `context_window_tokens`, session and account totals.
  It adds visible messages to the side chat, so the provider does not use it.
- Replies over a ~73k-token context arrive in ~1.2 s, so the provider side
  evidently caches the prompt prefix; it cannot be controlled. Keeping a side
  chat append-only (no rewrites, no `/clear`) is all a client can do.
- Chat commands (`/status`, `/usage`, `/compact`, `/clear`) are sent as
  ordinary messages; their request and response carry
  `metadata.exclude_from_context_window: true` and no `task.status` events.

## Consequences for the provider

- One side chat per claude-light session; each request sends only the
  messages after the last Muse reply. Replies store a `muse_ref` block
  (side chat id, newest message seq, raw text).
- If the side chat has user messages after that seq that we did not send
  (another branch after `/goto`, the web UI, a resumed older branch), the
  conversation is replayed into a new side chat. A turn interrupted with
  Ctrl-C is cancelled and remembered, so the next request continues there.
- Tools are a text protocol (`<bash>`, `<view_image/>`, `<result>`),
  explained in the first message; Muse follows it. Muse is told its own
  tools run on its VM, not on the user's computer.
- Muse sometimes ends a `<bash>` tag with a wrong closing tag (seen:
  `</atem>` after a 17 KB heredoc), which left the reply as plain text and
  ended the turn. A reply with an unclosed `<bash>` (one at the start of a
  line that no `</bash>` closes, or that appears inside another command)
  runs none of its tool calls and comes back as `pause_turn`; the next
  request tells Muse to write the calls again. After `MAX_RESENDS` such
  replies in a row the turn ends.
- Images go inline as `items`; the meter shows Muse's `[usage]` tokens.
