"""Codex Responses transport and translation to the shared block format."""
import json
import time
import urllib.error
import urllib.request

from .base import ApiError, combined, resolve as _resolve
from .responses import read_response
from .codex_auth import credentials
from ..messages import as_blocks
from ..terminal import Activity, META
from ..tools import APPLY_PATCH_TOOL, CODEX_WEB_SEARCH_TOOL, model_tools

MODELS = ("gpt-6.1-sol", "gpt-6.1-terra")
EFFORTS = ("low", "medium", "high", "xhigh")
DEFAULT_MODEL = "gpt-6.1-sol-medium"


def model_ids():
    return combined(MODELS, EFFORTS)


def resolve(model):
    """model+effort id -> (api model, effort)."""
    return _resolve(model, MODELS, EFFORTS)
IDENTITY = "You are a coding agent."
CHATGPT_URL = "https://chatgpt.com/backend-api/codex/responses"
API_URL = "https://api.openai.com/v1/responses"


def authenticate():
    return credentials()


def input_content(content):
    result = []
    for block in as_blocks(content):
        if block["type"] == "text":
            result.append({"type": "input_text", "text": block["text"]})
        elif block["type"] == "image":
            source = block["source"]
            result.append({"type": "input_image", "image_url":
                           f"data:{source['media_type']};base64,{source['data']}"})
    return result


def response_input(messages):
    """Replay complete output items, including encrypted reasoning, exactly once."""
    items = []
    custom = set()  # call ids of freeform tool calls: their output differs
    for message in messages:
        blocks = as_blocks(message["content"])
        raw = [b["item"] for b in blocks if b["type"] == "codex_item"]
        if raw:
            items.extend(raw)
            custom.update(i["call_id"] for i in raw if i.get("type") == "custom_tool_call")
            continue
        # User content can contain results followed by a new prompt or event.
        pending = []
        for block in blocks:
            if block["type"] == "tool_result":
                if pending:
                    items.append({"role": message["role"], "content": pending})
                    pending = []
                output = block["content"]
                kind = ("custom_tool_call_output" if block["tool_use_id"] in custom
                        else "function_call_output")
                items.append({"type": kind, "call_id": block["tool_use_id"],
                              "output": output if isinstance(output, str) else input_content(output)})
            elif block["type"] == "text":
                kind = "output_text" if message["role"] == "assistant" else "input_text"
                text = {"type": kind, "text": block["text"]}
                if kind == "output_text":
                    text["annotations"] = []
                pending.append(text)
        if pending:
            items.append({"role": message["role"], "content": pending})
    return items


def post(body):
    rejected = None
    for attempt in range(2):
        token, account, chatgpt = credentials(rejected=rejected)
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream",
                   "Authorization": f"Bearer {token}", "originator": "claude-light"}
        if account:
            headers["ChatGPT-Account-ID"] = account
        request = urllib.request.Request(CHATGPT_URL if chatgpt else API_URL,
                                         data=json.dumps(body).encode(), headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return read_response(response)
        except urllib.error.HTTPError as e:
            if e.code == 401 and chatgpt and attempt == 0:
                rejected = token
                continue
            raise ApiError(e.code, e.read().decode("utf-8", "replace")[:500]) from e


def web_search_block(item):
    """The display block of a web_search_call item: what it did."""
    action = item.get("action") or {}
    kind = action.get("type")
    if kind == "open_page":
        query = f"open {action.get('url', '')}"
    elif kind == "find_in_page":
        query = f"find {action.get('pattern', '')!r} in {action.get('url', '')}"
    else:
        query = action.get("query") or "; ".join(action.get("queries") or ()) or "(search)"
    block = {"type": "web_search", "query": query}
    if item.get("status") not in (None, "completed"):
        block["error"] = item["status"]
    return block


def normalize(response):
    blocks = []
    refused = False
    searches = 0
    for item in response.get("output", []):
        blocks.append({"type": "codex_item", "item": item})
        if item["type"] == "message":
            for content in item.get("content", []):
                refused = refused or content["type"] == "refusal"
                if content["type"] in ("output_text", "refusal"):
                    text = {"type": "text", "text": content.get("text", content.get("refusal", ""))}
                    cites = [{"url": a["url"], "title": a.get("title", "")}
                             for a in content.get("annotations") or ()
                             if a.get("type") == "url_citation" and a.get("url")]
                    if cites:
                        text["citations"] = cites
                    blocks.append(text)
        elif item["type"] == "web_search_call":  # run by the server
            blocks.append(web_search_block(item))
            searches += (item.get("action") or {}).get("type", "search") == "search"
        elif item["type"] == "custom_tool_call":  # freeform: apply_patch
            blocks.append({"type": "tool_use", "id": item["call_id"],
                           "name": item["name"], "input": {"patch": item.get("input", "")}})
        elif item["type"] == "function_call":
            try:
                arguments = json.loads(item["arguments"])
                if not isinstance(arguments, dict):
                    raise ValueError("arguments must be an object")
            except (ValueError, TypeError) as e:
                raise ApiError(502, f"invalid arguments for {item['name']}: {e}") from e
            blocks.append({"type": "tool_use", "id": item["call_id"],
                           "name": item["name"], "input": arguments})
    usage = response.get("usage") or {}
    cached = (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
    tool_use = any(b["type"] == "tool_use" for b in blocks)
    return {"content": blocks,
            "stop_reason": "refusal" if refused else "tool_use" if tool_use else "end_turn",
            "usage": {"input_tokens": max(0, usage.get("input_tokens", 0) - cached),
                      "cache_read_input_tokens": cached, "output_tokens": usage.get("output_tokens", 0),
                      "server_tool_use": {"web_search_requests": searches}}}


def call_api(model, system, messages, cache):
    model, effort = resolve(model)
    body = {"model": model, "reasoning": {"effort": effort},
            "instructions": "\n\n".join(b["text"] for b in system),
            "input": response_input(messages), "store": False, "stream": True,
            "include": ["reasoning.encrypted_content"],
            # Freeform (custom) and built-in tools go as they are.
            "tools": [tool if "input_schema" not in tool else
                      {"type": "function", "name": tool["name"],
                       "parameters": tool["input_schema"], "strict": False}
                      for tool in model_tools([APPLY_PATCH_TOOL], [CODEX_WEB_SEARCH_TOOL])]}
    started = time.monotonic()
    with Activity("waiting for Codex", META):
        response = normalize(post(body))
    cache.record(body, started, response["usage"])
    return response
