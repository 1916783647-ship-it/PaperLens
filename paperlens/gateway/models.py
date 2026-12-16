"""Provider-neutral configuration, final completions and audit metadata."""

import hashlib
import json
import math
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from typing import Protocol
from urllib.parse import urlsplit


class GatewayError(Exception):
    """A stable error kind plus a safe diagnostic and optional provider metadata."""

    def __init__(self, kind, detail, fatal=False, *, metadata=None):
        super().__init__(detail)
        self.kind = kind
        self.detail = detail
        self.fatal = fatal
        self.metadata = deepcopy(metadata) if metadata else {}


def configuration_error(message):
    return GatewayError("configuration_error", message, True)


# Credentials have a dedicated path through the environment, never through options.
SENSITIVE = {
    "authorization",
    "proxyauthorization",
    "apikey",
    "key",
    "token",
    "accesstoken",
    "refreshtoken",
    "cookie",
    "setcookie",
    "headers",
    "password",
    "passwd",
    "secret",
    "clientsecret",
    "credentials",
    "credential",
    "privatekey",
}
KEYLIKE = re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b|\bBearer\s+[A-Za-z0-9_./+=-]{8,}", re.I)


AUTH_TEXT = re.compile(
    r"""(?i)\b(?:authorization|proxy-authorization|set-cookie|cookie|password|passwd|api[_-]?(?:key|token)|access[_-]?token|refresh[_-]?token|client[_-]?secret)["']?\s*[:=]\s*[^\s,}]+"""
)


def sensitive_data(value, secret=None):
    """Blocks recognizable authentication fields or the current API secret before an audit."""
    if isinstance(value, str):
        return bool((secret and secret in value) or KEYLIKE.search(value) or AUTH_TEXT.search(value))
    if isinstance(value, dict):
        return any(
            isinstance(key, str)
            and (
                re.sub(r"[^a-z0-9]", "", key.casefold()) in SENSITIVE
                or sensitive_data(key, secret)
                or sensitive_data(item, secret)
            )
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(sensitive_data(item, secret) for item in value)
    return False


def safe_options(x, depth=0):
    # Beyond this small bound the structure (including cycles) is not a vendor setting.
    if depth > 32:
        raise configuration_error("Provider options contain a cycle or are too deeply nested")
    if isinstance(x, dict):
        for k, v in x.items():
            if (
                not isinstance(k, str)
                or re.sub(r"[^a-z0-9]", "", k.casefold()) in SENSITIVE
                or sensitive_data(k)
            ):
                raise configuration_error("Authentication material is not a provider option")
            safe_options(v, depth + 1)
    elif isinstance(x, list):
        for v in x:
            safe_options(v, depth + 1)
    elif isinstance(x, str) and sensitive_data(x):
        raise configuration_error("Credential-like provider option is not allowed")
    elif type(x) not in (str, bool, int, float, type(None)):
        raise configuration_error("Provider options must contain JSON data")


def audit_digest(record):
    """Detect accidental edits to both inputs and outputs (not an authentication signature)."""
    raw = json.dumps(
        record, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class ModelConfig:
    provider: str
    model: str
    backend: str = "api"
    api_base: str | None = None
    api_key_env: str | None = None
    timeout: float = 120
    max_output_tokens: int = 32768
    reasoning_effort: str | None = None
    temporary_session: bool = False
    provider_options: dict = field(default_factory=dict, repr=False)

    def __post_init__(self):
        for value in (self.provider, self.model):
            if not isinstance(value, str) or not value.strip() or sensitive_data(value):
                raise configuration_error("Expected nonempty provider and model identifiers")
        if self.backend not in ("api", "cli", "auto", "offline"):
            raise configuration_error("Unknown backend selection")
        if self.api_key_env is not None and (
            not isinstance(self.api_key_env, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.api_key_env)
        ):
            raise configuration_error("Expected an environment variable name for the credential")
        if self.api_base is not None:
            try:
                base = urlsplit(self.api_base)
                valid = (
                    base.scheme in ("http", "https")
                    and base.hostname
                    and not base.username
                    and not base.password
                    and not base.query
                    and not base.fragment
                    and not sensitive_data(self.api_base)
                )
            except (TypeError, ValueError, AttributeError):
                valid = False
            if not valid:
                raise configuration_error("Invalid API base URL or embedded authentication information")
        if (
            type(self.timeout) not in (int, float)
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
        ):
            raise configuration_error("Timeout must be a positive finite number")
        if type(self.max_output_tokens) is not int or self.max_output_tokens <= 0:
            raise configuration_error("Output token limit must be a positive integer")
        if self.reasoning_effort is not None and (
            not isinstance(self.reasoning_effort, str)
            or not self.reasoning_effort.strip()
            or sensitive_data(self.reasoning_effort)
        ):
            raise configuration_error("Invalid reasoning effort")
        if type(self.temporary_session) is not bool or not isinstance(self.provider_options, dict):
            raise configuration_error("Invalid session setting or provider options")
        safe_options(self.provider_options)
        try:
            options = json.loads(json.dumps(self.provider_options, allow_nan=False))
        except (TypeError, ValueError, RecursionError):
            raise configuration_error("Invalid JSON provider options") from None
        object.__setattr__(self, "provider_options", options)

    @classmethod
    def from_dict(cls, raw):
        if not isinstance(raw, dict) or raw.keys() - cls.__dataclass_fields__.keys():
            raise configuration_error("Unknown model configuration field")
        try:
            return cls(**raw)
        except TypeError:
            raise configuration_error("Incomplete model configuration") from None

    def to_dict(self):
        safe_options(self.provider_options)
        return asdict(self)


@dataclass
class Reply:
    content: str
    provider: str
    backend: str
    requested_model: str
    actual_model: str | None = None
    response_id: str | None = None
    usage: dict | None = None
    elapsed_s: float | None = None
    finish_reason: str | None = None
    raw_response: str | None = None
    http_status: int | None = None

    def to_dict(self):
        return asdict(self)


class Backend(Protocol):
    def request(self, messages: list[dict], config: ModelConfig) -> Reply: ...


def usage_summary(replies):
    """Include only reported usage. A partial sum is named explicitly."""
    replies = list(replies)
    by_backend = {}
    totals = []
    for backend in sorted({r.backend for r in replies}):
        group = [r for r in replies if r.backend == backend]
        known = [
            r.usage["total_tokens"]
            for r in group
            if isinstance(r.usage, dict) and type(r.usage.get("total_tokens")) is int
        ]
        totals.extend(known)
        by_backend[backend] = dict(
            replies=len(group),
            with_total_tokens=len(known),
            reported_tokens=sum(known) if known else None,
        )
    return dict(
        replies=len(replies),
        with_total_tokens=len(totals),
        reported_token_sum=sum(totals) if totals else None,
        total_tokens=sum(totals) if totals and len(totals) == len(replies) else None,
        by_backend=by_backend,
    )
