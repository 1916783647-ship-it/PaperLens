"""DeepSeek chat completions transport. It sends only the supplied messages, once."""

import json
import os
import re
from collections.abc import Mapping
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .models import GatewayError, Reply, sensitive_data

OFFICIAL_BASE = "https://api.deepseek.com"
BAILIAN_BASES = {
    "bailian-beijing": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "bailian-singapore": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
}
# Release-proven alias from the previous client's identity check.
MODEL_ALIASES = {"deepseek-flash": {"DeepSeek-V4.1-Flash-1017"}}


class NoRedirect(HTTPRedirectHandler):
    """A redirect never receives the authenticated request or its content."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def credential_env(config):
    return config.api_key_env or "DEEPSEEK_API_KEY"


def model_matches(requested_model, actual_model):
    """Only a returned exact ID or a documented ID for the requested alias is acceptable."""
    return (
        isinstance(actual_model, str)
        and bool(actual_model)
        and (actual_model == requested_model or actual_model in MODEL_ALIASES.get(requested_model, ()))
    )


def validate_config(config):
    base = OFFICIAL_BASE if config.api_base is None else config.api_base
    if config.provider != "deepseek":
        raise GatewayError(
            "configuration_error", "The DeepSeek transport requires provider=deepseek.", True
        )
    if base.rstrip("/") not in (OFFICIAL_BASE, OFFICIAL_BASE + "/v1"):
        raise GatewayError("configuration_error", "Expected the official DeepSeek HTTPS API base.", True)
    request_options(config)


def request_options(config):
    """Order and compact encoding preserve the frozen Flash/high historical request signatures."""
    options = config.provider_options or {}
    if set(options) - {"thinking", "response_format"}:
        raise GatewayError("configuration_error", "Unknown DeepSeek provider option.", True)
    result = {"model": config.model}
    thinking = options.get("thinking")
    if "thinking" in options:
        if (
            not isinstance(thinking, Mapping)
            or set(thinking) != {"type"}
            or thinking["type"] not in ("enabled", "disabled")
        ):
            raise GatewayError("configuration_error", "Invalid DeepSeek thinking option.", True)
        result["thinking"] = dict(thinking)
    elif config.reasoning_effort is not None:
        result["thinking"] = {"type": "enabled"}
    if config.reasoning_effort is not None:
        if result["thinking"]["type"] == "disabled":
            raise GatewayError(
                "configuration_error", "Reasoning effort conflicts with disabled thinking.", True
            )
        result["reasoning_effort"] = config.reasoning_effort
    result["max_tokens"] = config.max_output_tokens
    if "response_format" in options:
        output = options["response_format"]
        if (
            not isinstance(output, Mapping)
            or set(output) != {"type"}
            or output["type"] not in ("json_object", "text")
        ):
            raise GatewayError("configuration_error", "Invalid DeepSeek response_format option.", True)
        result["response_format"] = dict(output)
    return result


def wire_for(messages, config):
    if not isinstance(messages, list) or not messages:
        raise GatewayError("protocol_error", "Expected a nonempty messages list.")
    if any(
        not isinstance(m, dict)
        or set(m) != {"role", "content"}
        or m["role"] not in ("system", "user", "assistant")
        or not isinstance(m["content"], str)
        or not m["content"].strip()
        for m in messages
    ):
        raise GatewayError("protocol_error", "Expected text messages with a known role.")
    return json.dumps(
        dict(request_options(config), messages=messages),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf8")


def _payment_error(status, error):
    if status == 402:
        return True
    text = str(error or "").casefold().replace("_", " ").replace("-", " ")
    return any(
        x in text
        for x in (
            "insufficient balance",
            "insufficient funds",
            "insufficient quota",
            "insufficient credit",
            "payment required",
            "billing hard limit",
            "余额不足",
            "欠费",
        )
    )


def _status_error(status, error):
    if _payment_error(status, error):
        return "payment_error", "Insufficient credit or payment required.", True
    if status == 401:
        return "authentication_error", "Provider rejected authentication.", True
    if status == 403:
        return "permission_error", "Provider denied permission.", True
    if status == 429:
        return "rate_limit_error", "Provider rate limit reached.", False
    if status >= 300 or error:
        return (
            "service_error",
            f"Provider HTTP {status} or error envelope.",
            status in (301, 302, 303, 307, 308, 404, 405, 410, 503),
        )
    return None


def _decode(raw, status, config, key, start):
    elapsed = round(monotonic() - start, 3)
    text = raw.decode("utf8", errors="replace")
    try:
        packet = json.loads(text)
    except (ValueError, RecursionError):
        packet = None
    meta = dict(http_status=status, elapsed_s=elapsed)
    envelope = packet if isinstance(packet, dict) else {}
    failure = _status_error(status, envelope.get("error") or (text if status >= 400 else None))
    # Check both raw and decoded JSON: credentials may appear under escaped characters.
    if sensitive_data(text, key) or sensitive_data(packet, key):
        # No raw/completion/ID/usage fields from a credential-bearing response escape.
        kind = failure[0] if failure else "service_error"
        raise GatewayError(kind, "Credential-bearing provider response withheld.", True, metadata=meta)
    meta["raw_response"] = text
    for dest, src in (("actual_model", "model"), ("response_id", "id")):
        if isinstance(envelope.get(src), str) and envelope[src].strip():
            meta[dest] = envelope[src]
    if isinstance(envelope.get("usage"), dict):
        meta["usage"] = envelope["usage"]
    if failure:
        raise GatewayError(*failure, metadata=meta)
    if not isinstance(packet, dict):
        raise GatewayError("protocol_error", "Provider response was not a JSON object.", metadata=meta)
    actual = meta.get("actual_model")
    if not (
        model_matches(config.model, actual) if config.provider == "deepseek" else config.model == actual
    ):
        raise GatewayError(
            "model_mismatch", "Missing or unexpected returned model identity.", True, metadata=meta
        )
    choices = packet.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise GatewayError("protocol_error", "Missing completion choice.", metadata=meta)
    choice = choices[0]
    message = choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    meta["finish_reason"] = choice.get("finish_reason")
    if meta["finish_reason"] != "stop" or not isinstance(content, str) or not content.strip():
        raise GatewayError("protocol_error", "Incomplete or empty final content.", metadata=meta)
    return Reply(
        content=content, provider=config.provider, backend="api", requested_model=config.model, **meta
    )


class DeepSeekAPIBackend:
    """The optional contact callable has the same signature as urllib opener.open."""

    validate_config = staticmethod(validate_config)

    def __init__(self, contact=None):
        self._contact = contact

    def request(self, messages, config):
        validate_config(config)
        return self.send_wire(wire_for(messages, config), config)

    def send_wire(self, wire, config):
        key = os.environ.get(credential_env(config), "").strip()
        if not key:
            raise GatewayError("configuration_error", "API credential is unavailable.", True)
        if not key.isascii() or re.search(r"[\x00-\x20\x7f]", key):
            raise GatewayError("configuration_error", "Invalid credential format.", True)
        if sensitive_data(wire.decode("utf8"), key) or sensitive_data(json.loads(wire), key):
            raise GatewayError("configuration_error", "Credential found in request input.", True)
        url = (config.api_base or OFFICIAL_BASE).rstrip("/") + "/chat/completions"
        request = Request(url, wire, headers={"Content-Type": "application/json"})
        request.add_unredirected_header("Authorization", "Bearer " + key)
        start = monotonic()
        try:
            if self._contact is None:
                self._contact = build_opener(NoRedirect()).open
            try:
                with self._contact(request, timeout=config.timeout) as response:
                    status, body = response.status, response.read()
            except HTTPError as exc:
                status = exc.code
                try:
                    body = exc.read()
                except (OSError, HTTPException):
                    body = b""
                finally:
                    exc.close()
        except (OSError, HTTPException) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            timeout = isinstance(reason, TimeoutError)
            raise GatewayError(
                "timeout_error" if timeout else "service_error",
                "Request timed out." if timeout else "HTTP transport failed.",
                metadata={"elapsed_s": round(monotonic() - start, 3)},
            ) from None
        return _decode(body, status, config, key, start)


DeepSeekBackend = DeepSeekAPIBackend


class CompatibleChatBackend(DeepSeekAPIBackend):
    """JSON text chat for trusted custom endpoints and regional Bailian APIs."""

    @staticmethod
    def validate_config(config):
        if (
            config.provider not in (*BAILIAN_BASES, "custom")
            or (config.provider in BAILIAN_BASES and config.api_base != BAILIAN_BASES[config.provider])
            or not config.api_base
            or not config.api_base.startswith("https://")
            or not config.api_key_env
            or config.provider_options
            or config.reasoning_effort is not None
        ):
            raise GatewayError("configuration_error", "Invalid compatible chat configuration.", True)

    def request(self, messages, config):
        self.validate_config(config)
        payload = dict(
            model=config.model,
            messages=messages,
            response_format={"type": "json_object"},
            max_tokens=config.max_output_tokens,
        )
        if config.provider.startswith("bailian-"):
            payload["enable_thinking"] = False
        return self.send_wire(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), config)
