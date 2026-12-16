"""Sequential, network-free playback of caller-owned fixtures and recorded wire requests."""

import hashlib
import json
from copy import deepcopy

from .models import GatewayError, ModelConfig, Reply, audit_digest, sensitive_data


def mismatch(detail):
    return GatewayError("replay_error", detail, True)


def native_outcome(event, messages, config):
    """Verify a completed native audit event and extract its saved, independent outcome."""
    expected = event.pop("record_sha256", None)  # peek() returned a private copy
    if expected != audit_digest(event):
        raise mismatch("Native gateway audit digest differs")
    if event.get("messages") != messages:
        raise mismatch("Messages differ from native audit event")
    original = ModelConfig.from_dict(event.get("config")).to_dict()
    actual_backend = event.get("backend")
    if (
        actual_backend not in ("api", "cli", "offline")
        or original["backend"] != actual_backend
        and not (original["backend"] == "auto" and actual_backend in ("api", "cli"))
    ):
        raise mismatch("Inconsistent recorded backend")
    original["backend"] = config.backend
    if original != config.to_dict():
        raise mismatch("Native audit configuration differs from replay configuration")
    if ("reply" in event) == ("error" in event) or sensitive_data(event):
        raise mismatch("Invalid native audit outcome")
    if "reply" in event:
        saved = event["reply"]
        if (
            not isinstance(saved, dict)
            or saved.keys() != Reply.__dataclass_fields__.keys()
            or saved["provider"] != config.provider
            or saved["requested_model"] != config.model
            or saved["backend"] != actual_backend
        ):
            raise mismatch("Inconsistent native completion identity")
        if config.provider == "deepseek" and actual_backend == "api" and saved["raw_response"] is None:
            raise mismatch("Missing original DeepSeek completion")
        return saved

    failure = event["error"]
    if (
        not isinstance(failure, dict)
        or set(failure) != {"kind", "detail", "fatal", "metadata"}
        or not isinstance(failure["metadata"], dict)
        or not isinstance(failure["kind"], str)
        or not isinstance(failure["detail"], str)
        or type(failure["fatal"]) is not bool
    ):
        raise mismatch("Invalid native error record")
    meta = failure["metadata"]
    if (
        config.provider == "deepseek"
        and actual_backend == "api"
        and meta.get("raw_response") is not None
    ):
        # Use the same decoder as the original request. No network, credential or new usage.
        from time import monotonic

        from .deepseek import _decode

        raw, status = meta["raw_response"], meta.get("http_status")
        if not isinstance(raw, str) or type(status) is not int:
            raise mismatch("Invalid archived DeepSeek error envelope")
        try:
            _decode(raw.encode("utf8"), status, config, None, monotonic())
        except GatewayError as decoded:
            expected_meta = {k: v for k, v in decoded.metadata.items() if k != "elapsed_s"}
            saved_meta = {k: v for k, v in meta.items() if k != "elapsed_s"}
            if (
                decoded.kind != failure["kind"]
                or decoded.fatal != failure["fatal"]
                or decoded.detail != failure["detail"]
                or expected_meta != saved_meta
            ):
                raise mismatch("Recorded failure differs from its raw provider response") from None
        else:
            raise mismatch("Recorded failure contains a successful provider completion")
    return GatewayError(failure["kind"], failure["detail"], failure["fatal"], metadata=meta)


class OfflineBackend:
    def __init__(self, records):
        self._records = deepcopy(list(records))
        self.position = 0

    def peek(self):
        if self.position == len(self._records):
            return None
        return deepcopy(self._records[self.position])

    def request(self, messages, config):
        if self.position >= len(self._records):
            raise GatewayError("budget_error", "Offline recording exhausted", True)
        item = self.peek()
        if isinstance(item, str):
            item = {"content": item}
        if not isinstance(item, dict):
            raise mismatch("Invalid offline entry")
        if "record_sha256" in item or "reply" in item or isinstance(item.get("error"), dict):
            item = native_outcome(item, messages, config)
            if isinstance(item, GatewayError):
                self.position += 1
                raise item
        if "state" in item and item["state"] != "complete":
            raise mismatch("Cannot replay an unfinished request")
        if "messages" in item and item["messages"] != messages:
            raise mismatch("Messages differ from recorded request")

        # A historical HTTP record binds the exact request bytes, including model settings.
        if "input_sha256" in item or ("config" in item and "messages" in item):
            if config.provider != "deepseek" or not all(
                k in item for k in ("messages", "config", "input_sha256")
            ):
                raise mismatch("Missing provider-specific wire identity")
            from .deepseek import request_options, wire_for

            if (
                request_options(config) != item["config"]
                or hashlib.sha256(wire_for(messages, config)).hexdigest() != item["input_sha256"]
            ):
                raise mismatch("Recorded configuration or wire digest differs")

        for k, expected in (("provider", config.provider), ("requested_model", config.model)):
            if k in item and item[k] != expected:
                raise mismatch("Model identity differs from the replay configuration")
        if sensitive_data(item):
            raise mismatch("Replay entry contains authentication material")
        raw = item.get("raw_response")
        if raw is not None and not isinstance(raw, str):
            raise mismatch("Invalid raw response record")
        actual = item.get("actual_model", item.get("response_model"))
        error = item.get("error")
        if not error and "input_sha256" in item and raw is None:
            raise mismatch("Recorded wire response is missing its original completion")
        if not error and raw is not None and config.provider == "deepseek":
            from .deepseek import model_matches

            if (
                not model_matches(config.model, actual)
                or item.get("finish_reason") != "stop"
                or not isinstance(item.get("content"), str)
                or not item["content"].strip()
                or type(item.get("http_status")) is not int
                or not 200 <= item["http_status"] < 300
            ):
                raise mismatch(
                    "Recorded successful response has invalid status, final content or identity"
                )
            try:
                packet = json.loads(raw)
                if not isinstance(packet, dict) or packet.get("error") or sensitive_data(packet):
                    raise mismatch("Recorded provider envelope is invalid")
                choice = packet["choices"][0]
                if (
                    choice["message"]["content"] != item.get("content")
                    or choice.get("finish_reason") != item.get("finish_reason")
                    or packet.get("id") != item.get("response_id")
                    or packet.get("model") != actual
                    or packet.get("usage") != item.get("usage")
                ):
                    raise mismatch("Recorded completion differs from its raw provider response")
            except (TypeError, ValueError, IndexError, KeyError):
                raise mismatch("Unreadable recorded provider completion") from None

        self.position += 1
        if error:
            fields = (
                "response_id",
                "usage",
                "elapsed_s",
                "finish_reason",
                "raw_response",
                "http_status",
            )
            meta = {key: item[key] for key in fields if key in item}
            if actual is not None:
                meta["actual_model"] = actual
            raise GatewayError(
                item.get("gateway_error_kind") or error,
                item.get("detail", "Recorded failure"),
                item.get("fatal", False),
                metadata=meta,
            )
        if not isinstance(item.get("content"), str):
            raise mismatch("Offline entry has no final content")
        return Reply(
            content=item["content"],
            provider=config.provider,
            backend="offline",
            requested_model=config.model,
            actual_model=actual,
            response_id=item.get("response_id"),
            usage=item.get("usage"),
            elapsed_s=item.get("elapsed_s"),
            finish_reason=item.get("finish_reason"),
            raw_response=raw,
            http_status=item.get("http_status"),
        )
