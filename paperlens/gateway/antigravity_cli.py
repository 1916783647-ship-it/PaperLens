"""Opt-in Google Antigravity transport for account-listed Gemini and Claude models."""

import hashlib
import json
import re
import shutil
from pathlib import Path
from threading import Lock

from .cli_process import empty_workspace, run_cli, scrub_stream, serialize_messages
from .models import GatewayError, Reply, configuration_error, sensitive_data

UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
HEADLESS_FLAGS = (
    "--input-format",
    "--output-format",
    "--model",
    "--effort",
    "--print-timeout",
    "--disable-slash-commands",
    "--settings",
    "--sandbox",
)
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
STRICT = '{"toolPermission":"strict","disableSlashCommands":true,"enableTerminalSandbox":true}'


def issue(kind, description):
    return GatewayError(kind, description, True)


def cli_failure(text):
    value = text.casefold()
    if any(s in value for s in ("sign in", "not logged", "authentication required", "unauthenticated")):
        return issue("authentication_error", "No usable signed-in Antigravity account in this process")
    if any(
        s in value
        for s in (
            "unrecognized model",
            "unknown model",
            "invalid model selection",
            "model is not recognized",
        )
    ):
        return issue("model_unavailable", "Antigravity did not accept the requested model")
    if any(s in value for s in ("quota", "resource_exhausted", "rate limit", "usage limit")):
        return issue("quota_error", "Antigravity reported quota exhaustion or a rate limit")
    if "timeout" in value or "timed out" in value:
        return issue("timeout_error", "Antigravity timed out")
    return issue("service_error", "Antigravity returned a failed process or model result")


def terminal_result(packet):
    """Also parse the documented single-JSON result. It alone cannot attest to tool use."""
    if not isinstance(packet, dict):
        raise issue("protocol_error", "Missing Antigravity result object")
    if packet.get("status") != "SUCCESS":
        if packet.get("status") in {"ERROR", "CANCELED", "INTERRUPTED"}:
            raise cli_failure(str(packet.get("error", "")))
        raise issue("protocol_error", "Missing successful terminal status")
    content = packet.get("response")
    if (
        type(packet.get("num_turns")) is not int
        or packet["num_turns"] != 1
        or not isinstance(content, str)
        or not content.strip()
    ):
        raise issue("protocol_error", "Expected one completed turn and a nonempty final response")
    if sensitive_data(content) or scrub_stream(content) != content:
        raise issue("privacy_error", "Completion containing private material was withheld")
    usage = packet.get("usage")
    if usage is not None and (
        not isinstance(usage, dict)
        or any(not isinstance(k, str) or type(v) is not int or v < 0 for k, v in usage.items())
    ):
        raise issue("protocol_error", "Invalid Antigravity usage")
    return content, usage


def list_ids(text):
    """Inspect only IDs in memory. Titles, age, status and other sessions never enter a ledger."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    match = (
        re.fullmatch(r"Saved conversations:\s*(\d+)(?: \(total [^()]+\))?", lines[0]) if lines else None
    )
    if not match:
        raise issue("session_cleanup_error", "Unrecognized or incomplete conversation inventory")
    lines = lines[1:]
    if lines and re.fullmatch(r"ID\s+SIZE\s+MODIFIED\s+STATUS\s+TITLE", lines[0]):
        lines = lines[1:]
    ids = set()
    for line in lines:
        row = re.fullmatch(rf"({UUID})\s+.+", line)
        if not row or row[1] in ids:
            raise issue("session_cleanup_error", "Inventory has unverified rows")
        ids.add(row[1])
    if len(ids) != int(match[1]):
        raise issue("session_cleanup_error", "Conversation inventory is incomplete")
    return ids


def exact_preview(text, sid):
    """Accept a single full, owned main ID with zero descendants. Unknown children are untouchable."""
    if not re.fullmatch(UUID, sid):
        return False
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return (
        len(lines) == 4
        and bool(
            re.fullmatch(
                r"Matched 1 main conversation\(s\) and 0 subagent\(s\) to delete \([^()]+\):", lines[0]
            )
        )
        and bool(re.fullmatch(r"ID\s+SIZE\s+MODIFIED\s+ROLE\s+TITLE", lines[1]))
        and bool(
            re.fullmatch(
                re.escape(sid) + r"\s+[\d.]+ [A-Za-z]+\s+\d{4}-\d{2}-\d{2}(?: [\d:]+)?\s+main\s+.*",
                lines[2],
            )
        )
        and lines[3] == "Dry run only; no changes made."
    )


def parse_stream(output, work, meta, config):
    lines = output.stdout.splitlines()
    if not lines and output.returncode:
        raise cli_failure(output.stderr)
    try:
        packets = [json.loads(s) for s in lines if s.strip()]
    except (ValueError, RecursionError):
        raise issue("protocol_error", "Incomplete Antigravity JSON stream") from None
    if not packets or not all(isinstance(p, dict) for p in packets):
        raise issue("protocol_error", "Empty or malformed event stream")
    if output.returncode and packets[0].get("event") != "init":
        error = packets[-1].get("result", packets[-1])
        raise cli_failure(str(error.get("error", "")) + "\n" + output.stderr)
    first = packets[0]
    info = first.get("init")
    sid = first.get("conversation_id")
    if (
        first.get("event") != "init"
        or not isinstance(info, dict)
        or not isinstance(sid, str)
        or not re.fullmatch(UUID, sid)
        or not isinstance(info.get("cwd"), str)
        or Path(info["cwd"]) != work
    ):
        raise issue("isolation_error", "Cannot link the CLI's initial session to this private workspace")
    meta["session_id"] = sid
    if info.get("permission_mode") != "strict":
        raise issue("isolation_error", "Strict tool permissions were not confirmed by the CLI")
    selected = info.get("model")
    if selected is not None and selected != config.model:
        raise issue("model_mismatch", "CLI selected a different model")
    last = packets[-1]
    if last.get("event") != "result" or not isinstance(last.get("result"), dict):
        raise issue("protocol_error", "Missing terminal result")
    packet = last["result"]
    if packet.get("conversation_id") != sid:
        raise issue("isolation_error", "Terminal result does not belong to the initial session")
    for step in packets[1:-1]:
        item = step.get("step_update")
        if (
            step.get("event") != "step_update"
            or not isinstance(item, dict)
            or item.get("conversation_id") != sid
        ):
            raise issue("isolation_error", "Unrecognized activity or conversation in stream")
        kind = item.get("step_type")
        if kind == "tool" or any(k in item for k in ("tool_name", "tool_info", "subagent_info")):
            meta["tool_calls"].append("external_tool_or_subagent")
            raise issue("tool_use_error", "CLI attempted a tool action or launched a subagent")
        if kind not in ("user_input", "agent_response", "checkpoint", "thinking", "reasoning"):
            raise issue("isolation_error", "Unclassified CLI activity")
    if output.returncode:
        raise cli_failure(str(packet.get("error", "")) + "\n" + output.stderr)
    content, usage = terminal_result(packet)
    # init.model echoes the CLI selector. Only an independent terminal provider identity counts.
    actual = packet.get("model")
    if actual is not None and actual != config.model:
        raise issue("model_mismatch", "Returned model differs from locked selection")
    if (
        packet.get("effort") is not None
        and config.reasoning_effort
        and packet["effort"] != config.reasoning_effort
    ):
        raise issue("configuration_error", "Returned effort differs from requested effort")
    meta.update(
        cli_selected_model=selected,
        actual_effort=packet.get("effort"),
        tool_observation="complete_stream_no_extra_tools",
    )
    return content, usage, actual


class AntigravityCLIBackend:
    """One authorized native agy binary. Share this object between both providers in a batch."""

    def __init__(self, executable=None, *, runner=run_cli):
        path = str(executable) if executable else shutil.which("agy")
        self.executable = str(Path(path).resolve()) if path and Path(path).is_absolute() else None
        self.runner = runner
        self.capabilities = None
        self.quarantined = False
        self._lock = Lock()
        self.process_attempts = 0

    def _call(self, args, work, timeout=20, text=""):
        self.process_attempts += 1
        return self.runner([self.executable, *args], stdin_text=text, cwd=work, timeout=timeout)

    def inspect(self):
        if self.capabilities is not None:
            return self.capabilities
        if not self.executable or not Path(self.executable).is_file():
            raise configuration_error("Antigravity CLI executable is unavailable")
        with empty_workspace() as work:
            version = self._call(["--version"], work)
            help_out = self._call(["--help"], work)
            if version.returncode or not re.fullmatch(
                r"\d+\.\d+\.\d+(?:[-+][\w.-]+)?", version.stdout.strip()
            ):
                raise configuration_error("Cannot identify the Antigravity CLI version")
            if help_out.returncode or not all(flag in help_out.stdout for flag in HEADLESS_FLAGS):
                raise configuration_error("This CLI lacks required headless and isolation flags")
            lst = self._call(["conversations", "list", "--help"], work)
            clean = self._call(["conversations", "clean", "--help"], work)
            exact = (
                lst.returncode == clean.returncode == 0
                and "--limit" in lst.stdout
                and "--yes" in clean.stdout
                and "--dry-run" in clean.stdout
                and bool(re.search(r"(?im)^\s*Usage:.*conversations\s+clean\b", clean.stdout))
            )
            models = self._call(["models"], work)
            if models.returncode:
                raise cli_failure(models.stdout + "\n" + models.stderr)
            ids = {
                line.split("\t", 1)[0]
                for line in models.stdout.splitlines()
                if re.fullmatch(r"[\w.-]+\t.+", line)
            }
            self.capabilities = dict(
                version=version.stdout.strip(), models=frozenset(ids), exact_cleanup=exact
            )
        return self.capabilities

    def validate_config(self, config):
        if self.quarantined:
            raise issue("session_cleanup_error", "A previous CLI session requires inspection")
        if config.provider_options:
            raise configuration_error(
                "Set the authorized executable on the adapter, not as custom flags"
            )
        cap = self.inspect()
        prefix = {"google": "gemini-", "anthropic": "claude-"}.get(config.provider)
        if not prefix or not config.model.startswith(prefix) or config.model not in cap["models"]:
            raise issue(
                "model_unavailable", "Requested provider/model not found in the signed-in agy catalog"
            )
        if config.reasoning_effort is not None and config.reasoning_effort not in EFFORTS:
            raise configuration_error("Unsupported Antigravity effort")
        if config.temporary_session and not cap["exact_cleanup"]:
            raise configuration_error(
                "No verified native ephemeral mode or exact-ID cleanup on this CLI"
            )

    def available(self, config):
        try:
            self.validate_config(config)
        except GatewayError:
            return False
        return True

    def _inventory(self, work):
        output = self._call(["conversations", "list", "--limit", "0"], work)
        if output.returncode:
            raise issue("session_cleanup_error", "Conversation inventory failed")
        return list_ids(output.stdout)

    def _clean(self, work, before, sid):
        if not sid or sid in before or sid not in self._inventory(work):
            raise issue("session_cleanup_error", "Cannot verify ownership of a new conversation")
        # Only the initial event emitted by this invocation can supply this ID.
        args = ["conversations", "clean", sid]
        preview = self._call([*args, "--dry-run"], work)
        if preview.returncode or not exact_preview(preview.stdout, sid):
            raise issue("session_cleanup_error", "Exact single-root dry-run could not be verified")
        cleaned = self._call([*args, "--yes"], work)
        if cleaned.returncode or sid in self._inventory(work):
            raise issue("session_cleanup_error", "CLI could not confirm removal of the owned session")

    def request(self, messages, config):
        payload = (
            json.dumps(
                {"event": "user", "message": {"content": serialize_messages(messages)}},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        )
        with self._lock, empty_workspace() as work:
            self.validate_config(config)
            attempts_before = self.process_attempts
            before = self._inventory(work) if config.temporary_session else set()
            args = [
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--model",
                config.model,
                "--sandbox",
                "--disable-slash-commands",
                "--settings",
                STRICT,
                "--print-timeout",
                f"{config.timeout}s",
            ]
            if config.reasoning_effort is not None:
                args.extend(["--effort", config.reasoning_effort])
            meta = dict(
                cli_name="agy",
                cli_version=self.capabilities["version"],
                requested_effort=config.reasoning_effort,
                actual_effort=None,
                session_id=None,
                temporary_session=config.temporary_session,
                cleanup_status="pending" if config.temporary_session else "persistent_explicit",
                generation_token_limit_supported=False,
                tool_calls=[],
                tool_observation="unknown",
                model_processes=None,
                logical_requests=1,
                internal_model_calls=None,
                exit_code=None,
            )
            problem = None
            output = None
            try:
                output = self._call(args, work, config.timeout, payload)
                meta["model_processes"] = 1
                meta["exit_code"] = output.returncode
                content, usage, actual = parse_stream(output, work, meta, config)
            except GatewayError as exc:
                problem = exc
                if exc.metadata.get("process_exit_status") is not None:
                    meta.update(model_processes=1, exit_code=exc.metadata["process_exit_status"])
            if config.temporary_session:
                try:
                    self._clean(work, before, meta["session_id"])
                    meta["cleanup_status"] = "absent_after_exact_cleanup"
                except GatewayError:
                    self.quarantined = True
                    meta["cleanup_status"] = "residue_or_absence_unverified"
                    if problem:
                        meta["prior_error_kind"] = problem.kind
                    problem = issue(
                        "session_cleanup_error", "Cannot confirm exact cleanup; further requests stopped"
                    )
            meta["helper_process_attempts"] = self.process_attempts - attempts_before - 1
            # Tools or malformed output can contain personal data. Save a fingerprint in place of its body.
            raw = dict(cli_metadata=meta, stdout=None, stderr=None)
            if output is not None:
                raw["stdout_sha256"] = hashlib.sha256(output.stdout.encode()).hexdigest()
                raw["stderr_sha256"] = hashlib.sha256(output.stderr.encode()).hexdigest()
                if problem is None:
                    raw["stdout"] = scrub_stream(output.stdout)
                if output.stderr:
                    raw["stderr"] = "[diagnostics withheld]"
            audit = json.dumps(raw, ensure_ascii=False)
            if problem:
                problem.metadata.update(cli_metadata=meta, raw_response=audit)
                if output is not None:
                    problem.metadata["elapsed_s"] = output.elapsed_s
                raise problem
            return Reply(
                content=content,
                provider=config.provider,
                backend="cli",
                requested_model=config.model,
                actual_model=actual,
                usage=usage,
                elapsed_s=output.elapsed_s,
                finish_reason="SUCCESS",
                raw_response=audit,
            )
