"""Start PaperLens with its workspace and local Python environment."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent


def launch_env(path):
    env = os.environ.copy()
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key.isascii() or not key.isidentifier() or "\x00" in value:
            raise ValueError(f"Invalid KEY=VALUE entry on line {number}.")
        if value.startswith(('"', "'")):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(f"Unclosed quote on line {number}.")
            value = value[1:-1]
        if value:
            env[key] = value
    return env


def prepare_env(root, env_file=None, agents_file=None):
    from paperlens.agent_config import agent_env

    path = env_file or root / ".env"
    env = launch_env(path) if env_file or path.exists() else os.environ.copy()
    agents = agents_file or root / "agents.local.json"
    if agents_file or (not env_file and agents.exists()):
        return agent_env(agents, env)
    return env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=PROJECT / "workspace")
    parser.add_argument("--env-file", type=Path, help="Defaults to <workspace>/.env if present.")
    parser.add_argument("--agents-file", type=Path, help="Defaults to <workspace>/agents.local.json.")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    root = args.root.resolve()
    python = Path(sys.executable)
    local_python = PROJECT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if sys.prefix == sys.base_prefix and local_python.is_file():
        python = local_python
    cmd = [str(python), "-m", "paperlens.web", "--root", str(root), "--port", str(args.port)]
    for flag, path in (("--env-file", args.env_file), ("--agents-file", args.agents_file)):
        if path:
            cmd.extend([flag, str(path.resolve())])
    return subprocess.call(cmd, cwd=PROJECT)


if __name__ == "__main__":
    raise SystemExit(main())
