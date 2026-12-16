"""Stage-specific configuration and crash-safe replay of completed logical requests."""

import json
import os
from pathlib import Path
from time import monotonic

from paperlens.gateway import Gateway, GatewayError, ModelConfig
from paperlens.gateway.defaults import default_config
from paperlens.gateway.models import Reply, sensitive_data

from .store import digest, now


def settings(path=None):
    local = os.environ.get("PAPERLENS_AGENT_TEXT_JSON")
    overrides = json.loads(local) if local else json.loads(Path(path).read_bytes()) if path else {}
    if set(overrides) - {"dispatch", "numeric", "review"}:
        raise ValueError("Unknown agent configuration")
    return {
        role: ModelConfig.from_dict(overrides[role]) if role in overrides else default_config("api")
        for role in ("dispatch", "numeric", "review")
    }


def bind(role, config):
    if config.backend == "cli" and config.provider == "openai":
        from paperlens.gateway.cli import CodexCLIBackend, cli_gateway

        return cli_gateway(codex=CodexCLIBackend.discover()).bind(config)
    return Gateway().bind(config)


class Journal:
    def __init__(self, service, analysis, role, task):
        self.store = service.store
        self.analysis, self.role, self.task = analysis, role, task
        self.config = ModelConfig.from_dict(service.meta(analysis)["configs"][role])
        self.locked = service.binder(role, self.config)
        self.backend = self.locked.backend
        self.stage = None

    def validate_input(self, messages):
        self.locked.validate_input(messages)

    def before(self, task, stage, index):
        if task != self.task:
            raise ValueError("Mismatched request owner")
        self.stage = (stage, index)

    def ask(self, stage, messages):
        self.stage = (stage, 1)
        return self.request(messages).content

    def request(self, messages):
        self.validate_input(messages)
        stage, index = self.stage
        key = digest([self.role, self.task, stage, index])
        signature = digest([messages, self.config.to_dict()])
        old = self.store.get(self.analysis, "calls", key)
        if old:
            if old["input_digest"] != signature:
                raise ValueError("Stage inputs differ from the frozen request")
            if old["state"] == "completed":
                return Reply(**old["reply"])
            if old["state"] == "pending":
                raise GatewayError(
                    "unknown_outcome",
                    "Interrupted request: delivery unknown; automatic resend blocked",
                    True,
                )
        event = dict(
            agent=self.role,
            task=self.task,
            stage=stage,
            index=index,
            input_digest=signature,
            messages=messages,
            started=now(),
            state="pending",
            backend=self.backend,
            provider=self.config.provider,
            requested_model=self.config.model,
            estimated_cost=None,
            previous_attempts=(
                old.get("previous_attempts", [])
                + [{k: v for k, v in old.items() if k not in ("messages", "previous_attempts")}]
            )
            if old
            else [],
        )
        if not self.store.reserve(self.analysis, key, old, event):
            raise GatewayError("request_in_progress", "A worker already claimed this stage", True)
        start = monotonic()
        try:
            reply = self.locked.request(messages)
            raw = reply.to_dict()
            if sensitive_data(raw):
                raise GatewayError("privacy_error", "Sensitive reply withheld", True)
        except Exception as exc:
            event.update(
                state="failed",
                error=getattr(exc, "kind", type(exc).__name__),
                elapsed_s=monotonic() - start,
                finished=now(),
            )
            self.store.put(self.analysis, "calls", key, event)
            raise
        event.update(state="completed", reply=raw, elapsed_s=monotonic() - start, finished=now())
        self.store.put(self.analysis, "calls", key, event)
        return reply
