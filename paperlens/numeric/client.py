"""Stage validation and request ledger for a bound backend."""

import hashlib
import json
from copy import deepcopy
from datetime import datetime, timezone
from time import monotonic

from paperlens.gateway import GatewayError
from paperlens.gateway.models import sensitive_data

from .messages import PROMPTS, messages
from .sources import Sources

MAX_REQUESTS = 7


class StageError(Exception):
    def __init__(self, kind, detail, fatal=False):
        super().__init__(detail)
        self.kind = kind
        self.fatal = fatal


def utc():
    return datetime.now(timezone.utc).isoformat()


def encoded(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf8")


def signature(raw):
    return hashlib.sha256(raw).hexdigest()


def _stage_error(error):
    if error.kind == "replay_error":
        return StageError("protocol_error", error.detail, fatal=True)
    if error.kind in {"configuration_error", "payment_error", "budget_error", "protocol_error"}:
        return StageError(error.kind, error.detail, fatal=error.fatal)
    return StageError("service_error", error.detail, fatal=error.fatal)


class Client:
    def __init__(self, task, locked, *, mode=None, checkpoint=None, before_request=None):
        self.paper = Sources(task).model_input()
        if sensitive_data(self.paper):
            raise StageError("configuration_error", "Authentication material in task input", True)
        self.task_id = task["task_id"]
        self.task = task
        self.locked = locked
        self.mode = mode or ("offline_mock" if locked.backend == "offline" else locked.config.provider)
        self.events = []
        self.expected_stages = None
        self.checkpoint = checkpoint or (lambda: None)
        self.before_request = before_request

    def _check_stage(self, stage, packet, n):
        if (
            stage not in PROMPTS
            or len(packet) != 2
            or packet[0] != {"role": "system", "content": PROMPTS[stage]}
        ):
            raise StageError("protocol_error", "Different V0.6.1 stage instructions", True)
        if stage in ("analysis", "fallback"):
            if packet != messages(stage, self.paper):
                raise StageError("protocol_error", "Fresh stage received non-original material", True)
        else:
            data = json.loads(packet[1]["content"])
            if packet[1].get("role") != "user" or data.get("paper") != self.paper:
                raise StageError("protocol_error", "Source materials differ from frozen task", True)

    @property
    def requests_sent(self):
        """Logical attempts, including replayed or failed stages."""
        return len(self.events)

    def assert_complete(self):
        """A shortened or divergent workflow must not silently pass as an exact replay."""
        if (
            self.expected_stages is not None
            and tuple(e["stage"] for e in self.events) != self.expected_stages
        ):
            raise ValueError("Replay did not consume the exact recorded stage sequence")
        if any(
            e["state"] != "complete" or e["gateway_error_kind"] == "replay_error" for e in self.events
        ):
            raise ValueError("Replay contains an incomplete or mismatched request")

    def _send(self, stage, messages):
        n = len(self.events) + 1
        if n > MAX_REQUESTS:
            raise StageError("budget_error", "Numeric task request budget exhausted", True)
        if any(e["state"] != "complete" or e["fatal"] for e in self.events):
            raise StageError(
                "service_error", "An incomplete or terminal request blocks further attempts", True
            )
        try:
            self.locked.validate_input(messages)
        except GatewayError as exc:
            raise _stage_error(exc) from None
        self._check_stage(stage, messages, n)
        config = self.locked.config
        wire_identity = {}
        if self.locked.backend == "api" and config.provider == "deepseek":
            from paperlens.gateway.deepseek import request_options, wire_for

            wire_identity = dict(
                model_config=config.to_dict(),
                config=request_options(config),
                input_sha256=signature(wire_for(messages, config)),
            )
        if self.before_request is not None:
            self.before_request(self.task_id, stage, n)
        event = dict(
            task_id=self.task_id,
            stage=stage,
            task_request=n,
            state="reserved",
            messages=deepcopy(messages),
            messages_sha256=signature(encoded(messages)),
            provider=config.provider,
            backend=self.locked.backend,
            requested_model=config.model,
            actual_model=None,
            response_id=None,
            content=None,
            usage=None,
            finish_reason=None,
            raw_response=None,
            http_status=None,
            elapsed_s=None,
            start=utc(),
            end=None,
            error=None,
            gateway_error_kind=None,
            fatal=False,
            **wire_identity,
        )
        self.events.append(event)
        self.checkpoint()
        start = monotonic()
        try:
            reply = self.locked.request(messages)
        except GatewayError as exc:
            failure = _stage_error(exc)
            if failure.kind == "service_error" and n > 1 and self.events[-2]["error"] == "service_error":
                failure.fatal = True
            # The backend supplies sanitized response information. A failed HTTP send
            # need not have a response model, usage, finish reason or raw body.
            for key in (
                "raw_response",
                "http_status",
                "elapsed_s",
                "actual_model",
                "response_id",
                "usage",
                "finish_reason",
            ):
                if key in exc.metadata:
                    event[key] = deepcopy(exc.metadata[key])
            event.update(
                error=failure.kind,
                gateway_error_kind=exc.kind,
                detail=failure.args[0],
                fatal=failure.fatal,
            )
            self._finish(event, start)
            raise failure from None
        for key in (
            "content",
            "provider",
            "backend",
            "requested_model",
            "actual_model",
            "response_id",
            "usage",
            "elapsed_s",
            "finish_reason",
            "raw_response",
            "http_status",
        ):
            event[key] = deepcopy(getattr(reply, key))
        self._finish(event, start)
        return reply.content

    def _finish(self, event, started):
        kind = event.get("gateway_error_kind")
        if kind in ("timeout_error", "rate_limit_error") or (
            kind == "service_error" and (event.get("http_status") is None or event["http_status"] >= 500)
        ):
            event["fatal"] = True
        event.update(state="complete", end=utc(), adapter_elapsed_s=round(monotonic() - started, 6))
        self.checkpoint()

    def request(self, stage, packet):
        try:
            return self._send(stage, packet)
        except StageError as error:
            if self.events and self.events[-1]["fatal"]:
                error.fatal = True
            raise
