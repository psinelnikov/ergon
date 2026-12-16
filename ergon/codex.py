"""The OpenAI Responses transport for Codex calls that require zero tools."""
import json
import os
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


RESPONSES_URL = "https://api.openai.com/v1/responses"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class TextError(Exception):
    """A text-only call could not return a verified reply."""

    def __init__(self, message, *, transport=False, status=None, retry_at=None):
        super().__init__(message)
        self.transport, self.status, self.retry_at = transport, status, retry_at


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Keep the API credential and prompt at the configured service.
        return None


def _reply(data):
    if not isinstance(data, dict) or data.get("status") != "completed":
        raise TextError("the Responses API did not complete the reply")
    if data.get("tools", []) != [] or data.get("tool_choice", "none") != "none":
        raise TextError("the Responses API returned a tool configuration for a text-only call")
    output = data.get("output")
    if not isinstance(output, list):
        raise TextError("the Responses API reply has no output list")
    paragraphs = []
    for item in output:
        if not isinstance(item, dict):
            raise TextError("the Responses API returned a malformed output item")
        if item.get("type") == "reasoning":
            continue
        if item.get("type") != "message":
            raise TextError("the Responses API returned a tool call or unknown output for a text-only call")
        if item.get("role") != "assistant" or item.get("status") != "completed":
            raise TextError("the Responses API returned an incomplete assistant message")
        content = item.get("content")
        if not isinstance(content, list):
            raise TextError("the Responses API returned malformed message content")
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                raise TextError("the Responses API returned content other than assistant text")
            paragraphs.append(part["text"])
    text = "\n".join(paragraphs)
    if not text.strip():
        raise TextError("the Responses API returned no assistant text")
    return text


def text(prompt, model, timeout):
    """Send one request with an empty tool list. This path has no tool handlers or session."""
    if not model:
        raise TextError("set the tier's model for Codex text-only calls through the Responses API")
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise TextError("set OPENAI_API_KEY for Codex text-only calls through the Responses API")
    body = {"model": model, "input": prompt, "tools": [], "tool_choice": "none", "store": False}
    request = Request(RESPONSES_URL, data=json.dumps(body).encode(), method="POST",
                      headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
    try:
        with build_opener(_NoRedirect).open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as err:
        delay = (err.headers or {}).get("Retry-After", "")
        err.close()
        reset = time.time() + int(delay) if delay.isascii() and delay.isdecimal() and len(delay) < 8 else None
        raise TextError(f"the Responses API returned HTTP {err.code}", transport=True,
                        status=err.code, retry_at=reset) from None
    except (OSError, HTTPException):
        raise TextError("connection failed while contacting the Responses API", transport=True) from None
    except ValueError:
        raise TextError("the Responses API request failed") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise TextError("the Responses API reply exceeded the read limit")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise TextError("the Responses API reply was not valid JSON") from None
    return _reply(data)
