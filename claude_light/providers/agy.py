"""Antigravity (agy) Cloud Code Assist transport and translation to the shared block format.

Uses agy's Google login against the endpoint agy itself talks to
(v1internal:streamGenerateContent, a Gemini generateContent request wrapped
with the account's project).
"""
import itertools
import json
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlsplit

from .agy_auth import access_token
from .base import ApiError, combined, split_effort
from ..messages import as_blocks, merge_roles
from ..terminal import Activity, META
from ..tools import GEMINI_EDIT_TOOLS, GEMINI_WEB_SEARCH_TOOL, model_tools

# Same ids as `agy models`: a model and its thinking level.
DEFAULT_MODEL = "gemini-4-hydrogen-medium"
IDENTITY = "You are a coding agent."
API = "https://daily-cloudcode-pa.googleapis.com/v1internal:"
USER_AGENT = "antigravity"  # the endpoint answers 403 to other user agents
LEVELS = ("minimal", "low", "medium", "high", "xhigh")
EFFORTS = LEVELS
LOCAL_ID = "agy-local-"  # prefix of ids made up for calls that came without one
RETRY_WAIT = 5  # seconds before retrying a 503 (no capacity) once

_project = None
_models = None


def request(method, body, stream=False, timeout=30):
    """POST to the Cloud Code Assist API; refreshes the token once on 401."""
    rejected = None
    for attempt in range(2):
        token = access_token(rejected=rejected)
        req = urllib.request.Request(API + method, data=json.dumps(body).encode(), headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json", "User-Agent": USER_AGENT,
            **({"Accept": "text/event-stream"} if stream else {})})
        try:
            response = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            if e.code == 401 and not attempt:
                rejected = token
                continue
            try:
                detail = json.loads(detail)["error"]["message"]
            except (ValueError, KeyError, TypeError):
                detail = detail[:500]
            raise ApiError(e.code, detail) from e
        if stream:
            return response
        with response:
            try:
                return json.load(response)
            except (ValueError, UnicodeError) as e:
                raise ApiError(502, "Antigravity returned invalid JSON") from e


def project():
    global _project
    if _project is None:
        data = request("loadCodeAssist", {"metadata": {"ideType": "ANTIGRAVITY"}})
        _project = data.get("cloudaicompanionProject")
        if not _project:
            raise ApiError(502, "loadCodeAssist returned no project; log in with `agy` first")
    return _project


def authenticate():
    return project()


def available():
    """The API models of the account, fetched once."""
    global _models
    if _models is None:
        _models = request("fetchAvailableModels", {"project": project()}).get("models") or {}
    return _models


def bases():
    """User-facing model names, disabled models excluded. An API id with
    a displayName is one (gemini-2.5-flash); one without is an internal
    variant, named by the id minus its variant suffix
    (gemini-4-hydrogen-sonar -> gemini-4-hydrogen)."""
    names = set()
    for api_id, info in available().items():
        if not isinstance(info, dict):
            info = {}
        if api_id.endswith("-disabled") or info.get("disabled"):
            continue
        if not info.get("supportsThinking"):
            continue  # no effort to set: tab completion, image models, ...
        if info.get("displayName"):
            names.add(api_id)
        else:
            names.add(api_id.rpartition("-")[0] or api_id)
    return sorted(names)


def model_ids():
    return combined(bases(), LEVELS)


def resolve(model):
    """model+effort id -> (API model, thinking level).

    Only model+effort ids work (gemini-4-hydrogen-medium); a bare model
    or API id (gemini-4-hydrogen, gemini-4-hydrogen-sonar) does not.
    """
    base, level = split_effort(model, LEVELS)
    candidates = []
    if base is not None:
        candidates = [k for k in sorted(available())
                      if (k == base or k.startswith(base + "-"))
                      and not k.endswith("-disabled")]
    if not candidates:
        raise ApiError(404, f"unknown model {model}; available: {', '.join(model_ids())}")
    return candidates[0], level


def function_response(block, names):
    """A tool_result as a functionResponse part (images ride along as parts)."""
    output = block["content"]
    parts = []
    if not isinstance(output, str):
        text = "\n".join(b["text"] for b in output if b["type"] == "text")
        parts = [{"inlineData": {"mimeType": b["source"]["media_type"], "data": b["source"]["data"]}}
                 for b in output if b["type"] == "image"]
        output = text
    call_id = block["tool_use_id"]
    response = {"name": names.get(call_id, "unknown"),
                "response": {"error" if block.get("is_error") else "output": output}}
    if not call_id.startswith(LOCAL_ID):
        response["id"] = call_id
    if parts:
        response["parts"] = parts
    return {"functionResponse": response}


def contents(messages):
    """Gemini contents; model turns are replayed exactly as received
    (thought signatures included), everything else is translated."""
    names = {}  # tool_use id -> function name, for functionResponse
    result = []
    for message in merge_roles(messages):
        blocks = as_blocks(message["content"])
        parts = []
        if message["role"] == "assistant":
            for block in blocks:
                if block["type"] == "tool_use":
                    names[block["id"]] = block["name"]
            raw = [b["part"] for b in blocks if b["type"] == "agy_part"]
            if raw:
                parts = raw
            else:
                for block in blocks:
                    if block["type"] == "text" and block["text"]:
                        parts.append({"text": block["text"]})
                    elif block["type"] == "tool_use":
                        parts.append({"functionCall": {"name": block["name"], "args": block["input"],
                                                       "id": block["id"]}})
        else:
            for block in blocks:
                if block["type"] == "tool_result":
                    parts.append(function_response(block, names))
                elif block["type"] == "text" and block["text"]:
                    parts.append({"text": block["text"]})
                elif block["type"] == "image":
                    parts.append({"inlineData": {"mimeType": block["source"]["media_type"],
                                                 "data": block["source"]["data"]}})
        if parts:
            result.append({"role": "model" if message["role"] == "assistant" else "user",
                           "parts": parts})
    return result


def read_stream(response, grounding=None):
    """Collect the parts, usage and finish reason of an SSE stream; and
    the candidates' groundingMetadata into the list `grounding`, if given."""
    parts, usage, finish, frame = [], {}, None, []

    def consume():
        nonlocal usage, finish
        if not frame:
            return
        payload = "\n".join(frame)
        frame.clear()
        if payload == "[DONE]":
            return
        try:
            event = json.loads(payload)
        except ValueError as e:
            raise ApiError(502, "Antigravity returned invalid JSON") from e
        if not isinstance(event, dict):
            raise ApiError(502, "Antigravity returned an invalid SSE event")
        if event.get("error"):
            error = event["error"]
            raise ApiError(error.get("code", 502) if isinstance(error, dict) else 502,
                           error.get("message", error) if isinstance(error, dict) else error)
        data = event.get("response", event)
        usage = data.get("usageMetadata") or usage
        for candidate in data.get("candidates") or []:
            parts.extend((candidate.get("content") or {}).get("parts") or [])
            finish = candidate.get("finishReason") or finish
            if grounding is not None and candidate.get("groundingMetadata"):
                grounding.append(candidate["groundingMetadata"])

    with response:
        for line in response:
            try:
                line = line.decode("utf-8").rstrip("\r\n")
            except UnicodeError as e:
                raise ApiError(502, "Antigravity returned invalid UTF-8") from e
            if not line:
                consume()
            elif line.startswith("data:"):
                frame.append(line[5:].removeprefix(" "))
        consume()
    if finish is None:
        raise ApiError(502, "Antigravity stream ended before a finish reason")
    return parts, usage, finish


def compact(parts):
    """Join adjacent plain text chunks of the stream; anything carrying
    more (signatures, thoughts, calls) is kept as is."""
    out = []
    for part in parts:
        if set(part) == {"text"} and out and set(out[-1]) == {"text"}:
            out[-1] = {"text": out[-1]["text"] + part["text"]}
        else:
            out.append(dict(part))
    return out


def normalize(parts, usage, finish):
    parts = compact(parts)
    blocks = [{"type": "agy_part", "part": part} for part in parts]
    counter = itertools.count()
    for part in parts:
        if part.get("thought"):
            continue
        if part.get("text"):
            blocks.append({"type": "text", "text": part["text"]})
        elif "functionCall" in part:
            call = part["functionCall"]
            args = call.get("args") or {}
            if not isinstance(args, dict):
                raise ApiError(502, f"invalid arguments for {call.get('name')}")
            blocks.append({"type": "tool_use", "id": call.get("id") or f"{LOCAL_ID}{next(counter)}",
                           "name": call.get("name", ""), "input": args})
    if not any(b["type"] in ("text", "tool_use") for b in blocks) and finish != "STOP":
        raise ApiError(502, f"Antigravity finished with {finish} and no output")
    cached = usage.get("cachedContentTokenCount") or 0
    if finish == "MAX_TOKENS":
        stop = "max_tokens"
    elif finish != "STOP":  # SAFETY, RECITATION, ...: cut off by a filter
        stop = finish.lower()
    elif any(b["type"] == "tool_use" for b in blocks):
        stop = "tool_use"
    else:
        stop = "end_turn"
    return {"content": blocks,
            "stop_reason": stop,
            "usage": {"input_tokens": max(0, (usage.get("promptTokenCount") or 0) - cached),
                      "cache_read_input_tokens": cached,
                      "output_tokens": (usage.get("candidatesTokenCount") or 0)
                      + (usage.get("thoughtsTokenCount") or 0)}}


def call_api(model, system, messages, cache):
    with Activity("waiting for Antigravity", META):
        api_model, level = resolve(model)
        generation = {"thinkingConfig": {"thinkingLevel": level}} if level else {}
        inner = {"contents": contents(messages),
                 "systemInstruction": {"parts": [{"text": b["text"]} for b in system]},
                 # Only the search tool goes with its description (the
                 # others never have: the models know them by name).
                 "tools": [{"functionDeclarations": [
                     {"name": tool["name"], "parameters": tool["input_schema"],
                      **({"description": tool["description"]}
                         if tool is GEMINI_WEB_SEARCH_TOOL else {})}
                     for tool in model_tools(GEMINI_EDIT_TOOLS, [GEMINI_WEB_SEARCH_TOOL])]}],
                 "generationConfig": generation}
        started = time.monotonic()
        result = normalize(*generate(api_model, inner))
    cache.record({"model": api_model, "request": inner}, started, result["usage"])
    return result


def generate(api_model, inner, grounding=None):
    """Run a generateContent request (retrying a 503 once); returns
    read_stream's (parts, usage, finish)."""
    for attempt in range(2):
        body = {"project": project(), "model": api_model, "request": inner,
                "userAgent": USER_AGENT, "requestId": str(uuid.uuid4())}
        try:
            return read_stream(request("streamGenerateContent?alt=sse", body, stream=True,
                                       timeout=300), grounding)
        except ApiError as e:
            if e.code != 503 or attempt:
                raise
            # 503 "no capacity" comes and goes; one retry usually gets through.
            time.sleep(RETRY_WAIT)


def grounded_text(text, metadata):
    """The answer of a grounded request with [n] markers after the parts
    each source supports and a list of the sources, as the Gemini CLI's
    google_web_search returns it; and the sources' names."""
    chunks = [c.get("web") or {} for m in metadata for c in m.get("groundingChunks") or ()]
    data = text.encode()
    marks = {}  # byte offset -> markers (offsets are of the UTF-8 text)
    for m in metadata:
        for support in m.get("groundingSupports") or ():
            end = (support.get("segment") or {}).get("endIndex")
            indices = support.get("groundingChunkIndices") or ()
            if isinstance(end, int) and 0 <= end <= len(data) and indices:
                marks[end] = marks.get(end, "") + "".join(f"[{i + 1}]" for i in indices)
    for end in sorted(marks, reverse=True):
        data = data[:end] + marks[end].encode() + data[end:]
    text = data.decode("utf-8", "replace")
    names = [c.get("title") or urlsplit(c.get("uri", "")).hostname or "?" for c in chunks]
    if chunks:
        text += "\n\nSources:\n" + "\n".join(
            f"[{i}] {name} ({c.get('uri', '')})" for i, (name, c) in enumerate(zip(names, chunks), 1))
    return text, names


def web_search(model, query):
    """Run google_web_search: the query as a request of its own with
    Google Search grounding (a request cannot both search and call
    functions), on the session's model. Returns (text, is_error, names of
    the sources)."""
    if not query.strip():
        return "Error: the query is empty.", True, []
    grounding = []
    try:
        with Activity("searching the web", META):
            api_model, level = resolve(model)
            inner = {"contents": [{"role": "user", "parts": [{"text": query}]}],
                     "tools": [{"googleSearch": {}}],
                     "generationConfig": {"thinkingConfig": {"thinkingLevel": level}} if level else {}}
            parts, _, finish = generate(api_model, inner, grounding)
    except (ApiError, OSError) as e:
        return f"Error: web search failed: {e}", True, []
    answer = "".join(p.get("text", "") for p in compact(parts) if not p.get("thought")).strip()
    if not answer:
        return f'No search results or information found for query: "{query}" ({finish})', False, []
    text, names = grounded_text(answer, grounding)
    return f'Web search results for "{query}":\n\n{text}', False, names
