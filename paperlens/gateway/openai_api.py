"""Stateless text-only OpenAI Responses transport for JSON business stages."""

import json
import os
import re
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from .deepseek import NoRedirect
from .models import GatewayError, Reply, configuration_error, sensitive_data

BASE = "https://api.openai.com/v1"


def options(messages, config):
    if config.provider != "openai" or config.api_base not in (None, BASE) or config.provider_options:
        raise configuration_error("Unsupported OpenAI endpoint or options")
    return dict(
        model=config.model,
        input=messages,
        reasoning={"effort": config.reasoning_effort},
        text={"format": {"type": "json_object"}},
        max_output_tokens=config.max_output_tokens,
        service_tier="default",
        store=False,
    )


def decode(body, status, config, elapsed, secret):
    try:
        raw = body.decode("utf8")
        data = json.loads(raw)
    except (UnicodeError, ValueError):
        data = {}
        raw = ""
    meta = dict(http_status=status, elapsed_s=elapsed)
    if sensitive_data(raw, secret) or sensitive_data(data, secret):
        raise GatewayError("service_error", "Unsafe provider payload withheld", True, metadata=meta)
    meta["raw_response"] = raw
    if not isinstance(data, dict):
        data = {}
    if status >= 400:
        error = data.get("error") or {}
        code = error.get("code") if isinstance(error, dict) else None
        if code in ("insufficient_quota", "billing_hard_limit_reached") or status == 402:
            kind = "payment_error"
        elif status == 401:
            kind = "authentication_error"
        elif status == 403:
            kind = "permission_error"
        elif status == 404:
            kind = "model_unavailable"
        elif status == 429:
            kind = "rate_limit_error"
        elif status == 400:
            kind = "configuration_error"
        else:
            kind = "service_error"
        raise GatewayError(kind, f"OpenAI HTTP {status}, code {code}", True, metadata=meta)
    actual = data.get("model")
    if not isinstance(actual, str) or not re.fullmatch(
        re.escape(config.model) + r"(?:-\d{4}-\d{2}-\d{2})?", actual
    ):
        raise GatewayError(
            "model_mismatch", "Unexpected or missing OpenAI model identity", True, metadata=meta
        )
    usage = data.get("usage")
    meta.update(
        usage=usage, actual_model=actual, response_id=data.get("id"), finish_reason=data.get("status")
    )
    if data.get("status") != "completed":
        raise GatewayError("protocol_error", "No completed response", metadata=meta)
    pieces = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            raise GatewayError("protocol_error", "Invalid output item", metadata=meta)
        if item.get("type") == "reasoning":
            continue
        if (
            item.get("type") != "message"
            or item.get("role") != "assistant"
            or item.get("status", "completed") != "completed"
        ):
            raise GatewayError("protocol_error", "Unexpected response item", metadata=meta)
        for part in item.get("content", []):
            if (
                not isinstance(part, dict)
                or part.get("type") != "output_text"
                or not isinstance(part.get("text"), str)
            ):
                raise GatewayError("protocol_error", "No formal text answer", metadata=meta)
            pieces.append(part["text"])
    content = "".join(pieces)
    if not content.strip():
        raise GatewayError("protocol_error", "Empty formal answer", metadata=meta)
    return Reply(content=content, provider="openai", backend="api", requested_model=config.model, **meta)


class OpenAIBackend:
    def __init__(self, contact=None):
        self.contact = contact

    @staticmethod
    def validate_config(config):
        options([], config)
        if config.reasoning_effort not in ("low", "medium", "high", "xhigh"):
            raise configuration_error("Unsupported reasoning effort")

    def request(self, messages, config):
        payload = options(messages, config)
        secret = os.environ.get(config.api_key_env or "CODEX_API_KEY", "").strip()
        if not secret or not secret.isascii() or any(c.isspace() for c in secret):
            raise configuration_error("Missing or invalid OpenAI credential")
        if sensitive_data(payload, secret):
            raise configuration_error("Unsafe input")
        req = Request(
            BASE + "/responses",
            json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json"},
        )
        req.add_unredirected_header("Authorization", "Bearer " + secret)
        start = monotonic()
        try:
            with (self.contact or build_opener(NoRedirect()).open)(req, timeout=config.timeout) as resp:
                status, body = resp.status, resp.read()
        except HTTPError as exc:
            with exc:
                status, body = exc.code, exc.read()
        except (OSError, HTTPException) as exc:
            kind = (
                "timeout_error"
                if isinstance(getattr(exc, "reason", exc), TimeoutError)
                else "service_error"
            )
            raise GatewayError(
                kind, "OpenAI transport failed", True, metadata={"elapsed_s": monotonic() - start}
            ) from None
        return decode(body, status, config, monotonic() - start, secret)
