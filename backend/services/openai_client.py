"""Thin wrapper around the official ``openai`` SDK using Structured Outputs.

* ``client.chat.completions.parse(response_format=<PydanticModel>)`` gives
  strict JSON-schema outputs (``additionalProperties: false``).
* Refusals (``message.refusal``), timeouts, auth/rate-limit errors, length
  truncation and a missing ``OPENAI_API_KEY`` are mapped to
  :class:`AIError` codes the UI can render instead of crashing.
* :func:`get_client` is the single construction point, so tests monkeypatch it.
"""

import os
from dataclasses import dataclass, field
from typing import Any, Optional

DEFAULT_MODEL = "gpt-6-luna"


class AIError(Exception):
    """An AI failure the UI should render as a friendly state."""

    def __init__(self, code, message, status=502, retryable=False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable

    def to_dict(self):
        return {"error": self.message, "code": self.code, "retryable": self.retryable}


class AIRefusal(Exception):
    def __init__(self, refusal, usage=None):
        super().__init__(refusal)
        self.refusal = refusal or "Terra can't help with that request."
        self.usage = usage or {}


@dataclass
class ParsedResult:
    parsed: Any
    usage: dict = field(default_factory=dict)
    model: Optional[str] = None


def model_name():
    return os.environ.get("OPENAI_MODEL", "").strip() or DEFAULT_MODEL


def timeout_seconds():
    try:
        return max(3.0, float(os.environ.get("AI_REQUEST_TIMEOUT_SECONDS", "25")))
    except ValueError:
        return 25.0


def is_configured():
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    return bool(key) and not key.startswith("sk-proj-your_")


def get_client():
    """Return an ``OpenAI`` client or raise ``AIError('AI_NOT_CONFIGURED')``."""
    if not is_configured():
        raise AIError(
            "AI_NOT_CONFIGURED",
            "Terra AI isn't configured on this server yet (OPENAI_API_KEY is missing). "
            "Scheduling and planning still work without it.",
            status=503,
        )
    from openai import OpenAI

    return OpenAI(
        api_key=os.environ["OPENAI_API_KEY"].strip(),
        timeout=timeout_seconds(),
        max_retries=1,
    )


def usage_dict(usage):
    if usage is None:
        return {}
    get = (lambda k: usage.get(k)) if isinstance(usage, dict) else (lambda k: getattr(usage, k, None))
    return {
        "prompt_tokens": get("prompt_tokens"),
        "completion_tokens": get("completion_tokens"),
        "total_tokens": get("total_tokens"),
    }


def map_exception(exc):
    """Translate SDK exceptions into :class:`AIError`."""
    if isinstance(exc, AIError):
        return exc
    try:
        import openai
    except ImportError:  # pragma: no cover
        return AIError("AI_ERROR", "Terra could not process that request.", 502, True)

    if isinstance(exc, openai.APITimeoutError):
        return AIError("AI_TIMEOUT", "Terra took too long to respond. Please try again.", 504, True)
    if isinstance(exc, openai.AuthenticationError):
        return AIError("AI_AUTH", "The server's OpenAI API key was rejected. Ask the admin to update it.", 503)
    if isinstance(exc, openai.PermissionDeniedError):
        return AIError("AI_FORBIDDEN", "This server's OpenAI account can't use the configured model.", 503)
    if isinstance(exc, openai.NotFoundError):
        return AIError("AI_MODEL_NOT_FOUND", f"The configured model '{model_name()}' is unavailable.", 503)
    if isinstance(exc, openai.RateLimitError):
        return AIError("AI_RATE_LIMITED", "Terra is busy right now. Please try again in a minute.", 429, True)
    if isinstance(exc, openai.LengthFinishReasonError):
        return AIError("AI_TRUNCATED", "Terra's answer was too long. Try a shorter or more specific request.", 502, True)
    if isinstance(exc, openai.ContentFilterFinishReasonError):
        return AIError("AI_CONTENT_FILTERED", "That request was blocked by the content filter.", 400)
    if isinstance(exc, openai.APIConnectionError):
        return AIError("AI_UNREACHABLE", "Couldn't reach the AI service. Check the server's connection.", 502, True)
    if isinstance(exc, openai.BadRequestError):
        return AIError("AI_BAD_REQUEST", "The AI service rejected the request.", 502)
    if isinstance(exc, openai.APIError):
        return AIError("AI_ERROR", "The AI service returned an error. Please try again.", 502, True)
    return AIError("AI_ERROR", "Terra could not process that request. Please try again.", 502, True)


def parse_structured(messages, response_format, *, client=None, **kwargs):
    """Call ``chat.completions.parse`` and return :class:`ParsedResult`.

    Raises :class:`AIRefusal` for model refusals and :class:`AIError` otherwise.
    """
    client = client or get_client()
    try:
        completion = client.chat.completions.parse(
            model=model_name(),
            messages=messages,
            response_format=response_format,
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001 - mapped to a UI-safe error
        raise map_exception(exc) from exc

    usage = usage_dict(getattr(completion, "usage", None))
    choices = getattr(completion, "choices", None) or []
    if not choices:
        raise AIError("AI_EMPTY", "Terra returned an empty response. Please try again.", 502, True)
    message = choices[0].message
    refusal = getattr(message, "refusal", None)
    if refusal:
        raise AIRefusal(refusal, usage)
    parsed = getattr(message, "parsed", None)
    if parsed is None:
        raise AIError("AI_EMPTY", "Terra returned an empty response. Please try again.", 502, True)
    return ParsedResult(parsed=parsed, usage=usage, model=getattr(completion, "model", None) or model_name())
