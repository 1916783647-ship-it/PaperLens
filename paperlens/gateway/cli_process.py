"""Stateless text transport for trusted, explicitly registered CLI adapters."""

import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .models import GatewayError, configuration_error, sensitive_data


@dataclass(frozen=True)
class ProcessOutput:
    stdout: str
    stderr: str
    returncode: int
    elapsed_s: float


def serialize_messages(messages):
    """One user-channel JSON envelope, preserving each original role, text and order."""
    if not isinstance(messages, list) or not messages:
        raise GatewayError("protocol_error", "Expected a nonempty list of text messages")
    ordered = []
    for item in messages:
        if (
            not isinstance(item, dict)
            or set(item) != {"role", "content"}
            or item["role"] not in ("system", "user", "assistant")
            or not isinstance(item["content"], str)
            or not item["content"].strip()
        ):
            raise GatewayError("protocol_error", "Invalid text message or role")
        ordered.append({"role": item["role"], "content": item["content"]})
    if sensitive_data(ordered):
        raise configuration_error("Authentication material is not an input message")
    return json.dumps({"messages": ordered}, ensure_ascii=False, separators=(",", ":"))


_OAUTH = re.compile(
    r"\b(?:ya29\.[\w.-]+|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+|"
    r"gh[pousr]_[a-zA-Z0-9]{16,}|AIza[\w-]{25,})\b"
)


def scrub_stream(text):
    """For diagnostic copies only. Callers parse originals and select allowed event fields."""
    if re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", text):
        return "[private material withheld]"
    home = str(Path.home())
    paths = {home, home.replace("\\", "/"), home.replace("\\", "\\\\")}
    lines = []
    for line in text.splitlines(keepends=True):
        try:
            decoded = json.loads(line)
        except (ValueError, RecursionError):
            decoded = None
        if sensitive_data(line) or sensitive_data(decoded) or _OAUTH.search(line):
            lines.append("[authentication material withheld]" + ("\n" if line.endswith("\n") else ""))
            continue
        for path in sorted(paths, key=len, reverse=True):
            if len(path) > 1:
                line = re.sub(re.escape(path), "<home>", line, flags=re.I if os.name == "nt" else 0)
        lines.append(line)
    return "".join(lines)


# Keep OS, existing login locations, and network policy inputs. Do not forward API
# keys, IDE/agent session identifiers, injected prompts, or the caller's Python hooks.
_ENV = set(
    """PATH PATHEXT SYSTEMROOT WINDIR COMSPEC TEMP TMP TMPDIR HOME USERPROFILE
HOMEDRIVE HOMEPATH APPDATA LOCALAPPDATA PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86)
PROGRAMW6432 SYSTEMDRIVE USERNAME USER LOGNAME LANG LC_ALL LC_CTYPE TZ
XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME XDG_RUNTIME_DIR
DBUS_SESSION_BUS_ADDRESS CODEX_HOME HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY
SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE NODE_EXTRA_CA_CERTS""".split()
)


def _child_env():
    result = {k: v for k, v in os.environ.items() if k.upper() in _ENV}
    result.update(NO_COLOR="1", TERM="dumb", PYTHONUTF8="1")
    return result


_workspaces = set()
_workspace_lock = threading.Lock()


@contextmanager
def empty_workspace():
    """A new empty work directory owned by this invocation, including its cleanup."""
    with tempfile.TemporaryDirectory(prefix="numeric-g2-") as directory:
        path = Path(directory).resolve()
        with _workspace_lock:
            _workspaces.add(path)
        try:
            yield path
        finally:
            with _workspace_lock:
                _workspaces.discard(path)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    # Windows Job Objects retain the entire child tree, including grandchildren that
    # outlive the CLI. No breakaway flags are enabled. EOF before the private gate
    # byte makes the helper exit without starting a CLI.
    _WIN_LAUNCH = (
        "import os,sys,subprocess,msvcrt\n"
        "msvcrt.setmode(0,os.O_BINARY)\n"
        "if os.read(0,1)!=b'G': sys.exit(125)\n"
        "p=subprocess.run(sys.argv[1:], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)\n"
        "sys.exit(p.returncode)\n"
    )

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("per_process_time", ctypes.c_int64),
            ("per_job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD),
            ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t),
            ("active_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD),
            ("scheduling_class", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", _BasicLimits),
            ("io_counters", ctypes.c_uint64 * 6),
            ("process_memory", ctypes.c_size_t),
            ("job_memory", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t),
            ("peak_job_memory", ctypes.c_size_t),
        ]

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    def _win_function(name, result_type, *arg_types):
        function = getattr(_kernel, name)
        function.argtypes, function.restype = arg_types, result_type
        return function

    _create_job = _win_function("CreateJobObjectW", wintypes.HANDLE, ctypes.c_void_p, wintypes.LPCWSTR)
    _set_job = _win_function(
        "SetInformationJobObject",
        wintypes.BOOL,
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    _attach_job = _win_function(
        "AssignProcessToJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE
    )
    _close = _win_function("CloseHandle", wintypes.BOOL, wintypes.HANDLE)

    def _new_job():
        job = _create_job(None, None)
        if job:
            limits = _ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if _set_job(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                return job
            _close(job)
        raise configuration_error("Windows could not create the per-invocation process job")


@contextmanager
def _owned_process(argv, cwd):
    # On Windows the stdlib cannot attach a job atomically at CreateProcess. Gate
    # an isolated interpreter before launch so the CLI cannot create an unowned child.
    windows = os.name == "nt"
    job = _new_job() if windows else None
    command = [sys.executable, "-I", "-S", "-c", _WIN_LAUNCH, *argv] if windows else argv
    process = None
    attached = False
    handed_off = False
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=_child_env(),
            shell=False,
            bufsize=0,
            start_new_session=not windows,
            creationflags=subprocess.CREATE_NO_WINDOW if windows else 0,
        )
        if windows:
            attached = _attach_job(job, int(process._handle))
            if not attached:
                raise configuration_error("Cannot contain the CLI child tree on this Windows host")
        handed_off = True
        yield process
    finally:
        if windows:
            _close(job)
            if process is not None and not attached:
                process.kill()  # only the unopened gate helper
        elif process is not None:
            # The unreaped leader reserves this group ID until cleanup.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process is not None:
            process.wait()
            if not handed_off:
                for pipe in (process.stdin, process.stdout, process.stderr):
                    pipe.close()


def _has_exited(process):
    if os.name == "nt":
        return process.poll() is not None
    return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def run_cli(argv, *, stdin_text, cwd, timeout, max_output_bytes=4 * 1024 * 1024):
    """One non-interactive process invocation; stdout and stderr share one hard byte budget."""
    with _workspace_lock:
        if Path(cwd).resolve() not in _workspaces:
            raise configuration_error("CLI invocation requires its own temporary workspace")
    if (
        not isinstance(argv, (list, tuple))
        or not argv
        or any(not isinstance(s, str) or "\0" in s for s in argv)
    ):
        raise configuration_error("Expected an explicit CLI executable and argument list")
    exe = Path(argv[0])
    if not exe.is_absolute() or not exe.is_file() or not os.access(exe, os.X_OK):
        raise configuration_error("CLI executable not installed or not an executable absolute path")
    if os.name == "nt" and exe.suffix.lower() != ".exe":
        raise configuration_error("A native Windows executable is required")
    if (
        type(timeout) not in (int, float)
        or not math.isfinite(timeout)
        or timeout <= 0
        or type(max_output_bytes) is not int
        or max_output_bytes < 1
    ):
        raise configuration_error("Invalid CLI time or output limit")
    try:
        payload = stdin_text.encode("utf-8") if isinstance(stdin_text, str) else None
    except UnicodeError:
        payload = None
    if payload is None:
        raise GatewayError("protocol_error", "CLI input must be UTF-8 text")
    if os.name == "nt":
        payload = b"G" + payload
    buffers = [bytearray(), bytearray()]
    lock = threading.Lock()
    overflow = threading.Event()
    write_failed = threading.Event()
    read_failed = threading.Event()
    threads = []

    def read_pipe(pipe, index):
        try:
            while chunk := pipe.read(32768):
                with lock:
                    if len(buffers[0]) + len(buffers[1]) + len(chunk) > max_output_bytes:
                        overflow.set()
                        return
                    buffers[index].extend(chunk)
        except (OSError, ValueError):
            read_failed.set()

    def write_pipe(pipe):
        try:
            view = memoryview(payload)
            while view:
                count = pipe.write(view)
                if not count:
                    raise BrokenPipeError()
                view = view[count:]
        except (OSError, ValueError):
            write_failed.set()
        finally:
            pipe.close()

    start = time.monotonic()
    process = None

    def execution_error(kind, detail):
        return GatewayError(
            kind,
            detail,
            metadata={
                "elapsed_s": round(time.monotonic() - start, 6),
                "process_exit_status": process.returncode if process is not None else None,
            },
        )

    timed_out = False
    try:
        with _owned_process(argv, cwd) as process:
            for target, args in (
                (read_pipe, (process.stdout, 0)),
                (read_pipe, (process.stderr, 1)),
                (write_pipe, (process.stdin,)),
            ):
                thread = threading.Thread(target=target, args=args, daemon=True)
                thread.start()
                threads.append(thread)
            while not _has_exited(process):
                if overflow.wait(0.01):
                    break
                if time.monotonic() - start >= timeout:
                    timed_out = True
                    break
            # A successful CLI may leave a child holding an inherited pipe. End any
            # such descendants before joining readers, while preserving unread bytes.
    except OSError:
        raise execution_error(
            "service_error", "CLI process could not be started or supervised"
        ) from None
    finally:
        for thread in threads:
            thread.join(1)
        if process is not None:
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()
    if timed_out:
        raise execution_error("timeout_error", "CLI time limit exceeded")
    if overflow.is_set():
        raise execution_error("output_limit_error", "Combined CLI output exceeded the byte limit")
    if read_failed.is_set() or any(thread.is_alive() for thread in threads):
        raise execution_error("service_error", "Could not obtain complete CLI output")
    if write_failed.is_set() and process.returncode == 0:
        raise execution_error("protocol_error", "CLI closed stdin before accepting its input")
    try:
        out, err = (bytes(b).decode("utf-8") for b in buffers)
    except UnicodeDecodeError:
        raise execution_error("protocol_error", "CLI output is not valid UTF-8") from None
    return ProcessOutput(out, err, process.returncode, round(time.monotonic() - start, 6))
