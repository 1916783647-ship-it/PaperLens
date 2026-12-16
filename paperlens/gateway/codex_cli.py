"""Fresh, read-only Codex exec subprocesses. No access to credential files or session content."""

import json
import os
import re
import shutil
import sqlite3
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from .cli_process import empty_workspace, run_cli, scrub_stream, serialize_messages
from .models import GatewayError, Reply, configuration_error, sensitive_data

DISABLE = (
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "hooks",
    "memories",
    "multi_agent",
    "multi_agent_v2",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "view_image",
    "skill_search",
    "skill_mcp_dependency_install",
    "code_mode",
    "code_mode_host",
    "unbounded_connection_retries",
)
ENABLE = ("skip_host_skill_discovery", "omit_skill_descriptions")
OVERRIDES = (
    'forced_login_method="chatgpt"',
    'web_search="disabled"',
    "mcp_servers={}",
    "project_doc_max_bytes=0",
    "skills.include_instructions=false",
    "skills.bundled.enabled=false",
    'shell_environment_policy.inherit="none"',
    "agents.enabled=false",
)
EXEC_FLAGS = (
    "--ephemeral",
    "--json",
    "--ignore-user-config",
    "--skip-git-repo-check",
    "--sandbox",
    "--output-last-message",
    "--model",
)
SOURCES = [
    "https://learn.chatgpt.com/docs/cli/reference",
    "https://learn.chatgpt.com/docs/non-interactive-mode",
    "https://learn.chatgpt.com/docs/config-file/config-reference",
]

# Non-interactive JSONL wraps some CLI startup warnings as item.completed(type=error).
# Only complete, recognized pre-turn messages may be accepted as startup notices.
MULTI_NOTICE = (
    "`[features].multi_agent` is deprecated. It still controls the V1 fallback. "
    "`[agents].enabled = false` disables subagent tools even when the model selects "
    "a subagent version, unless `[features].multi_agent_v2` is enabled."
)
UNSTABLE_NOTE = (
    ". Under-development features are incomplete and may behave unpredictably. "
    "To suppress this warning, set `suppress_unstable_features_warning = true` in "
)
CODE_MODE_CLOSED = (
    "Code Mode is unavailable because code-mode host is disabled. "
    "Code mode will fail closed; enable `features.code_mode_host` and install `codex-code-mode-host`."
)
TOOL_ITEMS = frozenset(
    (
        "command_execution",
        "file_change",
        "mcp_tool_call",
        "web_search",
        "collab_tool_call",
        "dynamic_tool_call",
        "image_view",
        "tool_call",
    )
)


def startup_notice(text, home, disabled_features=()):
    if text == CODE_MODE_CLOSED and {"code_mode", "code_mode_host"}.issubset(disabled_features):
        return "requested_code_mode_disabled"
    if text == MULTI_NOTICE:
        return "multi_agent_deprecation"
    prefix = "Under-development features enabled: "
    if isinstance(text, str) and text.startswith(prefix) and UNSTABLE_NOTE in text:
        names, path = text[len(prefix) :].split(UNSTABLE_NOTE, 1)
        if (
            names
            and set(names.split(", ")) <= set(ENABLE)
            and home
            and path.rstrip(".").strip() == str(Path(home) / "config.toml")
        ):
            return "g2_requested_experimental_features"
    return None


def canonical_id(text):
    if isinstance(text, str):
        try:
            return text if str(UUID(text)) == text else None
        except ValueError:
            pass
    return None


def session_observation(home, session_id):
    """Only check existence of this ID. Never select another thread, prompt or answer."""
    if canonical_id(session_id) is None:
        return {"status": "unknown_id"}
    found, checked = [], []
    try:
        groups = (
            (sorted(home.glob("state_[0-9]*.sqlite")), {"threads": "id"}),
            (
                sorted(home.glob("thread_history_[0-9]*.sqlite")),
                {
                    "thread_items": "thread_id",
                    "thread_turns": "thread_id",
                    "thread_realtime_items": "thread_id",
                    "thread_history_projection_state": "thread_id",
                },
            ),
        )
        if not groups[0][0]:
            return {"status": "unverified_index"}
        for files, allowed in groups:
            for db in files:
                cx = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
                try:
                    schema = {
                        t for (t,) in cx.execute("SELECT name FROM sqlite_schema WHERE type='table'")
                    }
                    tables = allowed.keys() & schema
                    if not tables:
                        return {"status": "unverified_index"}
                    for table in sorted(tables):
                        field = allowed[table]
                        hit = cx.execute(
                            f"SELECT 1 FROM {table} WHERE {field}=? LIMIT 1", (session_id,)
                        ).fetchone()
                        checked.append(db.name + "/" + table)
                        if hit:
                            found.append(checked[-1])
                finally:
                    cx.close()
        for folder in ("sessions", "archived_sessions"):
            root = home / folder
            if root.is_dir():

                def fail(exc):
                    raise exc

                # Match the unique filename suffix. No unrelated file contents are opened.
                for _, _, files in os.walk(root, onerror=fail, followlinks=False):
                    if any(
                        n.startswith("rollout-") and n.endswith(session_id + ".jsonl") for n in files
                    ):
                        found.append(folder)
                        break
                checked.append(folder)
    except (OSError, sqlite3.Error):
        return {"status": "unverified_index", "checked": checked}
    return {
        "status": "residue_present" if found else "verified_absent",
        "checked": checked,
        "hits": found,
    }


def fail_kind(text):
    value = text.lower()
    for words, kind in (
        (("not logged in", "not authenticated", "unauthorized", "401"), "authentication_error"),
        (("usage limit", "rate limit", "quota", "429"), "rate_limit_error"),
        (("insufficient balance", "payment required"), "payment_error"),
        (
            (
                "model is not available",
                "model not found",
                "unsupported model",
                "not supported when using codex",
                "does not exist",
            ),
            "model_unavailable",
        ),
        (("forbidden", "403"), "permission_error"),
    ):
        if any(word in value for word in words):
            return kind
    return "service_error"


def parse_events(stdout, home=None, disabled_features=()):
    """JSONL is ordered. Only a completed agent_message in the one completed turn is eligible."""
    audit, answers, tools, errors, diagnostics, unknown = [], [], [], [], [], []
    sid = model = effort = usage = None
    state = "new"
    problem = None
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            typ = event["type"]
            if not isinstance(typ, str):
                raise ValueError
            # Even escaped credentials must not survive parsing into the project ledger.
            sanitized = scrub_stream(json.dumps(event, ensure_ascii=False))
            if sensitive_data(event) or sanitized in (
                "[authentication material withheld]",
                "[private material withheld]",
            ):
                return dict(
                    problem="credential_in_output",
                    session_id=sid,
                    audit=audit,
                    tools=tools,
                    answers=[],
                    model=None,
                    effort=None,
                    usage=None,
                    errors=[],
                    diagnostics=diagnostics,
                    unknown=unknown,
                    completed=False,
                )
            safe = event
            if typ in ("thread.started", "turn.started", "turn.completed"):
                for key, previous in (("model", model), ("reasoning_effort", effort)):
                    if event.get(key) is not None:
                        val = event[key]
                        if not isinstance(val, str) or not re.fullmatch(r"[a-zA-Z0-9._:/-]{1,100}", val):
                            problem = "inconsistent_identity"
                            continue
                        if previous is not None and val != previous:
                            problem = "inconsistent_identity"
                        if key == "model":
                            model = val
                        else:
                            effort = val
            if typ == "thread.started":
                if state != "new" or not canonical_id(event.get("thread_id")):
                    problem = "invalid_thread"
                else:
                    sid = event["thread_id"]
                state = "thread"
            elif typ == "turn.started":
                if state != "thread":
                    problem = "invalid_turn"
                state = "turn"
            elif typ == "turn.completed":
                if state != "turn":
                    problem = "invalid_turn"
                state = "completed"
                usage = event.get("usage")
                if usage is not None and (
                    not isinstance(usage, dict)
                    or not all(v is None or (type(v) is int and v >= 0) for v in usage.values())
                ):
                    problem = "invalid_usage"
                    usage = None
            elif typ in ("item.started", "item.updated", "item.completed"):
                item = event.get("item")
                if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                    raise ValueError
                kind = item["type"]
                if kind == "error":
                    text = item.get("message")
                    notice = (
                        startup_notice(text, home, disabled_features)
                        if state == "thread" and typ == "item.completed"
                        else None
                    )
                    diag = {
                        "phase": state,
                        "known_notice": notice,
                        "message_sha256": None,
                        "isolation_concern": (
                            not isinstance(text, str)
                            or (
                                notice != "g2_requested_experimental_features"
                                and re.search(
                                    r"sandbox|permission|memory|history|session|rollback|persist|"
                                    r"subagent|tool|MCP|network|ignore|fallback|unsafe|unexpected path",
                                    text,
                                    re.I,
                                )
                                is not None
                            )
                        ),
                    }
                    if isinstance(text, str):
                        diag["message_sha256"] = sha256(text.encode("utf8")).hexdigest()
                    if notice:
                        diag["message"] = scrub_stream(text)
                    if not notice:
                        problem = "unclassified_cli_diagnostic"
                    diagnostics.append(diag)
                    safe = {"type": typ, "item": {"type": kind, "diagnostic": diag}}
                elif state != "turn":
                    problem = "out_of_turn_item"
                    unknown.append(kind)
                    safe = {"type": typ, "item": {"type": kind, "payload": "[withheld]"}}
                elif kind == "agent_message":
                    if typ == "item.completed" and item.get("phase") in (None, "final_answer"):
                        if isinstance(item.get("text"), str) and item["text"].strip():
                            answers.append(item["text"])
                else:
                    if kind in TOOL_ITEMS:
                        tools.append(kind)
                    elif kind not in ("reasoning", "todo_list", "plan_update"):
                        unknown.append(kind)
                        problem = "unrecognized_activity"
                    # Suppress reasoning, tool arguments/results and other generated payloads.
                    safe = {
                        "type": typ,
                        "item": {"type": kind, "id": item.get("id"), "payload": "[withheld]"},
                    }
            elif typ in ("error", "turn.failed"):
                errors.append(fail_kind(str(event.get("error", event.get("message", "")))))
                safe = {"type": typ, "category": errors[-1]}
            else:
                problem = "unrecognized_event"  # cannot certify tool-free operation
                unknown.append(typ)
                safe = {"type": typ, "payload": "[withheld]"}
            audit.append(safe)
        except (ValueError, KeyError, TypeError, RecursionError):
            problem = "malformed_jsonl"
    if state != "completed" or not answers:
        problem = problem or "incomplete_turn"
    return dict(
        problem=problem,
        session_id=sid,
        audit=audit,
        tools=tools,
        answers=answers,
        model=model,
        effort=effort,
        usage=usage,
        errors=errors,
        diagnostics=diagnostics,
        unknown=unknown,
        completed=state == "completed",
    )


def confirmed_final(last, result):
    if not result["completed"] or not result["answers"]:
        return None
    try:
        if last.is_symlink() or not last.is_file() or last.stat().st_size > 4 * 1024 * 1024:
            return None
        final = last.read_bytes().decode("utf8").replace("\r\n", "\n").rstrip("\n")
    except (OSError, UnicodeError):
        return None
    answer = result["answers"][-1]
    if (
        answer.replace("\r\n", "\n").rstrip("\n") != final
        or sensitive_data(answer)
        or scrub_stream(answer) != answer
    ):
        return None
    return answer


def public_echo(answer, messages):
    """A rejected startup-only diagnostic may expose only simple JSON drawn from this request."""
    if answer is None:
        return False
    try:
        fields = json.loads(answer)
    except (ValueError, RecursionError):
        return False
    corpus = "\n".join(m["content"] for m in messages)
    return (
        isinstance(fields, dict)
        and bool(fields)
        and all(
            isinstance(k, str)
            and k in corpus
            and (v is None or type(v) is bool or isinstance(v, str) and v in corpus)
            for k, v in fields.items()
        )
    )


class CodexCLIBackend:
    def __init__(
        self,
        executable,
        version,
        catalog,
        *,
        features,
        logged_in,
        home,
        runner=run_cli,
        observer=session_observation,
    ):
        self.executable = str(executable)
        self.version = version
        self.catalog = catalog
        self.features = frozenset(features)
        self.logged_in = logged_in
        self.home = Path(home)
        self.runner = runner
        self.observer = observer
        self.blocked = False
        self._thread_ids = set()

    @classmethod
    def discover(cls, executable=None):
        path = Path(executable or shutil.which("codex") or "")
        if (
            not path.is_absolute()
            or not path.is_file()
            or (os.name == "nt" and path.suffix.lower() != ".exe")
        ):
            raise configuration_error("Codex CLI executable unavailable")
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        if not home.is_absolute():
            raise configuration_error("Codex account directory is not absolute")
        with empty_workspace() as cwd:

            def probe(*args):
                return run_cli([str(path), *args], stdin_text="", cwd=cwd, timeout=20)

            version = probe("--version")
            login = probe("login", "status")
            usage = probe("exec", "--help")
            flags = probe("features", "list")
        if version.returncode or not re.fullmatch(r"codex-cli [\w.\-+]+", version.stdout.strip()):
            raise configuration_error("Unrecognized Codex CLI version")
        if usage.returncode or any(f not in usage.stdout for f in EXEC_FLAGS):
            raise configuration_error("Codex CLI lacks required non-interactive flags")
        if flags.returncode:
            raise configuration_error("Unable to inspect Codex feature controls")
        features = {s.split()[0] for s in flags.stdout.splitlines() if s.split()}
        if (
            not {"shell_tool", "unified_exec", "memories", "apps", "plugins", "multi_agent_v2"}
            <= features
        ):
            raise configuration_error("Codex CLI lacks the expected tool isolation controls")
        try:
            data = json.loads((home / "models_cache.json").read_bytes())
            catalog = {
                row["slug"]: [r["effort"] for r in row.get("supported_reasoning_levels", [])]
                for row in data["models"]
                if row.get("visibility") == "list"
            }
        except (ValueError, TypeError, OSError, KeyError):
            raise configuration_error("Account model catalog unavailable") from None
        logged_in = login.returncode == 0 and "Logged in using ChatGPT" in (login.stdout + login.stderr)
        if not logged_in:
            raise GatewayError("authentication_error", "Codex CLI does not report a ChatGPT login", True)
        return cls(path, version.stdout.strip(), catalog, features=features, logged_in=True, home=home)

    def available(self, config):
        return bool(
            not self.blocked
            and self.logged_in
            and config.provider == "openai"
            and config.model in self.catalog
            and (
                config.reasoning_effort is None or config.reasoning_effort in self.catalog[config.model]
            )
        )

    def validate_config(self, config):
        if not self.available(config) or config.provider_options:
            raise configuration_error("Unverified Codex model, effort or provider option")

    def command(self, config, final_path):
        args = [
            self.executable,
            "--no-daemon",
            "exec",
            "--json",
            "--ephemeral",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--model",
            config.model,
            "--output-last-message",
            str(final_path),
        ]
        for value in OVERRIDES:
            args.extend(("-c", value))
        for flag in DISABLE:
            if flag in self.features:
                args.extend(("--disable", flag))
        for flag in ENABLE:
            if flag in self.features:
                args.extend(("--enable", flag))
        if config.reasoning_effort:
            args.extend(("-c", "model_reasoning_effort=" + json.dumps(config.reasoning_effort)))
        return [*args, "-"]

    def request(self, messages, config):
        self.validate_config(config)
        if (
            self.observer(self.home, "00000000-0000-0000-0000-000000000000")["status"]
            != "verified_absent"
        ):
            raise configuration_error("Cannot verify Codex local session persistence before starting")
        meta = dict(
            cli_name="codex",
            cli_version=self.version,
            requested_effort=config.reasoning_effort,
            actual_effort=None,
            effort_override_applied=config.reasoning_effort is not None,
            session_id=None,
            cleanup_status="unverified",
            tool_calls=[],
            exit_code=None,
            generation_token_limit_supported=False,
            logical_requests=1,
            model_processes=1,
            internal_model_calls=None,
            local_session_mode="native_ephemeral",
        )

        def fail(kind, reason, elapsed, raw=None):
            details = {"cli_metadata": meta.copy(), "elapsed_s": elapsed}
            for field in ("actual_model", "usage", "finish_reason"):
                if field in meta:
                    details[field] = meta[field]
            if raw is not None:
                details["raw_response"] = raw
            raise GatewayError(kind, reason, True, metadata=details)

        with empty_workspace() as cwd, TemporaryDirectory(prefix="g2-final-") as tmp:
            last = Path(tmp) / "final.txt"
            try:
                args = self.command(config, last)
                out = self.runner(
                    args, stdin_text=serialize_messages(messages), cwd=cwd, timeout=config.timeout
                )
            except GatewayError as exc:
                # On abnormal termination no thread identity can be inferred from unrelated history.
                self.blocked = True
                meta.update(cleanup_status="unverified_after_process_error")
                fail(exc.kind, exc.detail, exc.metadata.get("elapsed_s"))
            disabled = {value for flag, value in zip(args, args[1:]) if flag == "--disable"}
            result = parse_events(out.stdout, self.home, disabled)
            meta.update(
                exit_code=out.returncode,
                session_id=result["session_id"],
                tool_calls=result["tools"],
                actual_effort=result["effort"],
                actual_model=result["model"],
                usage=result["usage"],
                finish_reason="turn.completed" if result["completed"] else None,
                diagnostics=result["diagnostics"],
                unknown_activity=result["unknown"],
            )
            observation = self.observer(self.home, result["session_id"])
            meta.update(cleanup_status=observation["status"], session_observation=observation)
            sid = result["session_id"]
            reused = sid is not None and sid in self._thread_ids
            if sid is not None:
                self._thread_ids.add(sid)
            if observation["status"] != "verified_absent":
                self.blocked = True
            # Keep event structure; never persist arbitrary stdout/stderr from tools or other threads.
            answer = confirmed_final(last, result)
            clean_observation = (
                not self.blocked
                and not reused
                and not result["tools"]
                and not result["unknown"]
                and not result["errors"]
                and out.returncode == 0
            )
            allow_echo = (
                clean_observation
                and result["problem"] == "unclassified_cli_diagnostic"
                and all(
                    d["phase"] == "thread" and not d["isolation_concern"] for d in result["diagnostics"]
                )
                and public_echo(answer, messages)
            )
            if allow_echo:
                meta["unadmitted_candidate"] = answer
            restricted = not clean_observation or bool(result["problem"]) or answer is None
            audit = []
            for event in result["audit"]:
                if restricted and event.get("item", {}).get("type") == "agent_message":
                    audit.append(
                        {
                            "type": event["type"],
                            "item": {"type": "agent_message", "payload": "[withheld]"},
                        }
                    )
                else:
                    audit.append(event)
            safe_out = scrub_stream("\n".join(json.dumps(e, ensure_ascii=False) for e in audit))
            safe_err = (
                scrub_stream(out.stderr)
                if not result["tools"] and not result["unknown"]
                else "[withheld after activity]"
            )
            # Other sessions may be mentioned by the CLI's diagnostics; never publish their IDs.
            safe_err = re.sub(
                r"(?i)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b",
                lambda m: m[0] if m[0] == meta["session_id"] else "<other-id>",
                safe_err,
            )
            raw = json.dumps(
                {"cli_metadata": meta, "stdout": safe_out, "stderr": safe_err}, ensure_ascii=False
            )
            if sensitive_data(raw):
                raw = json.dumps({"cli_metadata": meta, "stdout": "[withheld]", "stderr": "[withheld]"})
            if out.returncode or result["errors"]:
                kind = result["errors"][-1] if result["errors"] else fail_kind(out.stderr)
                fail(kind, "Codex CLI request failed", out.elapsed_s, raw)
            if self.blocked:
                fail(
                    "session_error",
                    "Codex temporary session could not be verified absent",
                    out.elapsed_s,
                    raw,
                )
            if reused:
                self.blocked = True
                fail(
                    "session_error",
                    "Codex CLI reused a previous request's thread identity",
                    out.elapsed_s,
                    raw,
                )
            if result["tools"]:
                fail("tool_activity", "Additional CLI tool activity observed", out.elapsed_s, raw)
            if result["problem"]:
                fail("protocol_error", result["problem"], out.elapsed_s, raw)
            if result["model"] is not None and result["model"] != config.model:
                fail("model_mismatch", "Codex emitted a different model identity", out.elapsed_s, raw)
            if (
                result["effort"]
                and config.reasoning_effort
                and result["effort"] != config.reasoning_effort
            ):
                fail(
                    "configuration_error",
                    "Codex emitted a different reasoning configuration",
                    out.elapsed_s,
                    raw,
                )
            if answer is None:
                fail("protocol_error", "Missing or invalid CLI final-answer file", out.elapsed_s, raw)
            return Reply(
                answer,
                "openai",
                "cli",
                config.model,
                actual_model=result["model"],
                usage=result["usage"],
                elapsed_s=out.elapsed_s,
                finish_reason="turn.completed",
                raw_response=raw,
            )
