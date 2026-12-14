"""Decode Responses JSON and SSE, including streams without Content-Type."""
import itertools
import json

from .base import ApiError


def decode_json(payload):
    try:
        return json.loads(payload)
    except (ValueError, UnicodeError) as error:
        raise ApiError(502, "Codex returned invalid JSON") from error


def completed_response(data):
    if not isinstance(data, dict):
        raise ApiError(502, "Codex returned an invalid response object")
    if data.get("error") or data.get("status") in ("failed", "incomplete"):
        raise ApiError(502, str(data.get("error") or data.get("incomplete_details")
                                or data["status"]))
    if not isinstance(data.get("output"), list):
        raise ApiError(502, "Codex response is missing output")
    return data


def read_response(response):
    """Sniff the body: some Codex responses omit or mislabel Content-Type.

    Only a completed response is returned, so partial streams cannot run tools.
    SSE is consumed line by line rather than buffering the entire response.
    """
    first = response.readline().removeprefix(b'\xef\xbb\xbf')
    while first and not first.strip():
        first = response.readline()
    if not first:
        raise ApiError(502, "Codex returned an empty response")
    if not first.startswith((b'data:', b'event:', b':', b'id:', b'retry:')):
        return completed_response(decode_json(first + response.read()))

    frame = []
    # Items of response.output_item.done, by output_index: the ChatGPT
    # backend can leave the output of response.completed empty (it does
    # when the reply ran a web search).
    done = {}

    def consume():
        if not frame:
            return None
        payload = "\n".join(frame)
        frame.clear()
        if payload == "[DONE]":
            return None
        event = decode_json(payload)
        if not isinstance(event, dict):
            raise ApiError(502, "Codex returned an invalid SSE event")
        kind = event.get("type")
        if kind == "response.output_item.done" and isinstance(event.get("item"), dict):
            done[event.get("output_index", len(done))] = event["item"]
        if kind == "response.completed":
            data = event.get("response")
            if isinstance(data, dict) and not data.get("output") and done:
                data = dict(data, output=[done[i] for i in sorted(done)])
            return completed_response(data)
        if kind in ("error", "response.failed", "response.incomplete"):
            data = event.get("response") or {}
            raise ApiError(502, str(event.get("message") or data.get("error")
                                    or data.get("incomplete_details") or kind))
        return None

    for line in itertools.chain((first,), response):
        try:
            line = line.decode("utf-8").rstrip("\r\n")
        except UnicodeError as error:
            raise ApiError(502, "Codex returned invalid UTF-8 in SSE stream") from error
        if not line:
            result = consume()
            if result is not None:
                return result
        elif line.startswith("data:"):
            frame.append(line[5:].removeprefix(" "))
    result = consume()
    if result is not None:
        return result
    raise ApiError(502, "Codex stream ended before response.completed")
