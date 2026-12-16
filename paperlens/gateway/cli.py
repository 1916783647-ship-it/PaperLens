"""Opt-in registration of local CLI accounts. Importing this module runs no commands."""

from .antigravity_cli import AntigravityCLIBackend
from .codex_cli import CodexCLIBackend
from .routing import Gateway


def cli_gateway(*, codex=None, antigravity=None, record=None, offline=None):
    """Pass only the preflighted adapters the host authorizes for this experiment."""
    adapters = {}
    if codex is not None:
        adapters["openai"] = codex
    if antigravity is not None:
        adapters["google"] = adapters["anthropic"] = antigravity
    return Gateway(cli_backends=adapters, record=record, offline=offline)


__all__ = ["CodexCLIBackend", "AntigravityCLIBackend", "cli_gateway"]
