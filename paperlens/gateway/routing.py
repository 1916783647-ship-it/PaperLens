"""Select a backend once per experiment. No messages, credentials or sessions are cached."""

import os
from copy import deepcopy

from .models import GatewayError, ModelConfig, audit_digest, configuration_error, sensitive_data


def credential_name(config):
    if config.api_key_env is not None:
        return config.api_key_env
    if config.provider == "deepseek":
        return "DEEPSEEK_API_KEY"
    if config.provider == "openai":
        return "CODEX_API_KEY"
    return None


class BoundGateway:
    def __init__(self, config, backend, implementation, record=None):
        self._config = ModelConfig.from_dict(config.to_dict())
        self._backend = backend
        self._implementation = implementation
        self._record = record

    @property
    def config(self):
        # The original options, returned config or a plugin cannot change the locked parameters.
        return ModelConfig.from_dict(self._config.to_dict())

    @property
    def backend(self):
        return self._backend

    def validate_input(self, messages):
        if not isinstance(messages, list) or not messages:
            raise GatewayError("protocol_error", "Expected a nonempty list of messages")
        for msg in messages:
            if (
                not isinstance(msg, dict)
                or set(msg) != {"role", "content"}
                or msg.get("role") not in ("system", "user", "assistant")
                or not isinstance(msg.get("content"), str)
                or not msg["content"].strip()
            ):
                raise GatewayError(
                    "protocol_error", "Expected messages with a role and nonempty text content"
                )
        key = None
        if self.backend == "api":
            name = credential_name(self._config)
            key = os.environ.get(name, "").strip() if name else ""
            if not key:
                raise configuration_error("No API credential available for the selected backend")
        if sensitive_data(messages, key) or sensitive_data(self.config.to_dict(), key):
            raise configuration_error(
                "Credential in input or configuration; transmission and logging blocked"
            )

    def request(self, messages):
        self.validate_input(messages)
        config = self.config
        try:
            reply = self._implementation.request(deepcopy(messages), config)
        except GatewayError as exc:
            if self._record is not None:
                self._log(
                    messages,
                    error=dict(kind=exc.kind, detail=exc.detail, fatal=exc.fatal, metadata=exc.metadata),
                )
            raise
        if self._record is not None:
            self._log(messages, reply=reply.to_dict())
        return reply

    def _log(self, messages, **outcome):
        # Only called for validated messages. Callback errors propagate, never cause a resend.
        data = dict(
            config=self.config.to_dict(), backend=self.backend, messages=deepcopy(messages), **outcome
        )
        name = credential_name(self._config) if self.backend == "api" else None
        key = os.environ.get(name, "").strip() if name else None
        if sensitive_data(data, key):
            raise configuration_error("Unsafe request or response withheld from audit")
        data["record_sha256"] = audit_digest(data)
        self._record(data)


class Gateway:
    """api_backends extends the registry. cli_backends contains only adapters authorized by the host."""

    def __init__(self, *, offline=None, api_backends=None, cli_backends=None, record=None):
        from .deepseek import CompatibleChatBackend, DeepSeekAPIBackend
        from .openai_api import OpenAIBackend

        self._api = {
            "openai": OpenAIBackend(),
            "deepseek": DeepSeekAPIBackend(),
            **{
                name: CompatibleChatBackend()
                for name in ("bailian-beijing", "bailian-singapore", "custom")
            },
            **(api_backends or {}),
        }
        self._cli = dict(cli_backends or {})
        self._offline = offline
        if record is not None and not callable(record):
            raise configuration_error("Audit callback must be callable")
        self._record = record

    def bind(self, config):
        if not isinstance(config, ModelConfig):
            raise configuration_error("Expected a ModelConfig")
        config = ModelConfig.from_dict(config.to_dict())
        selected = config.backend
        api = self._api.get(config.provider)
        cli = self._cli.get(config.provider)
        if selected == "auto":
            name = credential_name(config)
            # Only a presence decision is retained. Actual auth is read for each request.
            present = bool(name and os.environ.get(name, "").strip())
            available = getattr(api, "available", None)
            if api is not None and present and (not callable(available) or available(config)):
                selected = "api"
            else:
                selected = "cli"
        if selected == "offline":
            target = self._offline
            if target is None:
                raise configuration_error("Offline requests require an explicit offline backend")
        elif selected == "api":
            target = api
            if target is None:
                raise configuration_error("No API adapter is registered for this provider")
            available = getattr(target, "available", None)
            if config.backend == "api" and callable(available) and not available(config):
                raise configuration_error("Registered API adapter is unavailable")
        else:
            target = cli
            available = getattr(target, "available", None)
            if target is None or not callable(available) or not available(config):
                raise configuration_error("No authorized and available CLI adapter for this provider")
        validate = getattr(target, "validate_config", None)
        if callable(validate):
            validate(config)
        return BoundGateway(config, selected, target, self._record)

    def request(self, messages, config):
        return self.bind(config).request(messages)
