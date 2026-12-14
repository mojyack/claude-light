"""Shared conversation blocks and interrupted tool-call repair."""
def as_blocks(content):
    """Message content as a list of blocks (a plain string is one text block)."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content


def usage_counts(usage):
    """(uncached input, cache read, cache write, output) tokens of a response."""
    usage = usage or {}
    return tuple(usage.get(k) or 0 for k in (
        "input_tokens", "cache_read_input_tokens",
        "cache_creation_input_tokens", "output_tokens"))


def merge_roles(messages):
    """Copies of `messages` with consecutive same-role messages combined.

    User input is stored as its own message (so a branch point never has
    to be modified in place), but the API wants roles to alternate and
    tool_result blocks first in a user message, which this keeps.
    """
    out = []
    for m in messages:
        if out and out[-1]["role"] == m["role"]:
            out[-1] = dict(out[-1], content=as_blocks(out[-1]["content"])
                           + as_blocks(m["content"]))
        else:
            out.append(m)
    return out


def repair(messages):
    """Make a history API-valid after an interruption or crash.

    Every assistant tool_use must be answered by a tool_result in the
    immediately following user message; missing ones are filled in as
    "(interrupted by user)" errors. A web search the API ran
    (server_tool_use) must have its result in the same reply: a paused
    reply (pause_turn) may end before it, and if the reply is not
    continued the search is dropped.
    """
    i = 0
    while i < len(messages):
        m = messages[i]
        if m["role"] == "assistant" and isinstance(m["content"], list):
            # The continuation of a paused reply is a message of its own,
            # merged with it for the API (merge_roles).
            answered, j = set(), i
            while j < len(messages) and messages[j]["role"] == "assistant":
                answered |= {b.get("tool_use_id") for b in as_blocks(messages[j]["content"])
                             if b.get("type") == "web_search_tool_result"}
                j += 1
            if any(b.get("type") == "server_tool_use" and b.get("id") not in answered
                   for b in m["content"]):
                m["content"] = [b for b in m["content"] if b.get("type") != "server_tool_use"
                                or b.get("id") in answered] \
                    or [{"type": "text", "text": "(interrupted by user)"}]
            ids = [b["id"] for b in m["content"] if b.get("type") == "tool_use"]
            if ids:
                nxt = messages[i + 1] if i + 1 < len(messages) else None
                if nxt is None or nxt["role"] != "user":
                    nxt = {"role": "user", "content": []}
                    messages.insert(i + 1, nxt)
                content = as_blocks(nxt["content"])
                results = [b for b in content if b.get("type") == "tool_result"]
                others = [b for b in content if b.get("type") != "tool_result"]
                have = {b["tool_use_id"] for b in results}
                results += [{
                    "type": "tool_result",
                    "tool_use_id": x,
                    "content": "(interrupted by user)",
                    "is_error": True,
                } for x in ids if x not in have]
                # tool_result blocks must precede any other content.
                nxt["content"] = results + others
        i += 1


def add_input(messages, text):
    """Append user input (or a job event) as a message of its own: the
    previous one may be a branch point shared with other branches, so it
    is never extended in place (merge_roles() joins them for the API)."""
    messages.append({"role": "user", "content": text})


def add_user_text(messages, text):
    """Append user input, merging into a trailing user message (e.g. the
    tool results of an interrupted turn) to keep roles alternating."""
    if messages and messages[-1]["role"] == "user":
        last = messages[-1]
        last["content"] = as_blocks(last["content"]) + [{"type": "text", "text": text}]
    else:
        messages.append({"role": "user", "content": text})


