"""Translate the operator's local role settings into public configs and process-only keys."""

import json
from dataclasses import replace
from hashlib import sha256
from urllib.parse import urlsplit

from paperlens.gateway import ModelConfig
from paperlens.gateway.deepseek import BAILIAN_BASES
from paperlens.gateway.defaults import default_config
from paperlens.gateway.models import sensitive_data

ROLES = ("dispatch", "numeric", "review", "image")
BASES = {
    "deepseek": "https://api.deepseek.com",
    "openai": "https://api.openai.com/v1",
    **BAILIAN_BASES,
}
LEGACY_KEYS = {
    "deepseek": ("DEEPSEEK_API_KEY",),
    "openai": ("OPENAI_API_KEY", "CODEX_API_KEY"),
    "bailian-beijing": ("DASHSCOPE_API_KEY",),
    "bailian-singapore": ("DASHSCOPE_API_KEY",),
}


def unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("配置有重复字段，请每项只填写一次。")
        obj[key] = value
    return obj


def agent_env(path, env):
    # Whole comment lines only: preserve URLs, fragments in strings and JSON line numbers.
    lines = path.read_text("utf-8-sig").splitlines()
    doc = json.loads(
        "\n".join("" if line.lstrip().startswith("//") else line for line in lines),
        object_pairs_hook=unique_fields,
    )
    if (
        not isinstance(doc, dict)
        or set(doc) != {"agents"}
        or not isinstance(doc["agents"], dict)
        or set(doc["agents"]) != set(ROLES)
    ):
        raise ValueError("agents 需要包含 dispatch、numeric、review、image 四项。")
    updates = {}
    configs = {}
    for role in ROLES:
        item = doc["agents"][role]
        if not isinstance(item, dict) or set(item) - {
            "platform",
            "model",
            "api_key",
            "base_url",
            "reasoning_effort",
        }:
            raise ValueError(f"{role} 的配置字段无效。")
        platform, model = item.get("platform"), item.get("model")
        if not isinstance(platform, str) or platform not in (*BASES, "custom", "codex-cli"):
            raise ValueError(f"{role}.platform 不受支持。")
        if not isinstance(model, str) or not model.strip() or sensitive_data(model):
            raise ValueError(f"{role}.model 需要有效模型名。")
        model = model.strip()
        effort = item.get("reasoning_effort", "high")
        if "reasoning_effort" in item and (
            role == "image" or platform not in ("openai", "deepseek", "codex-cli")
        ):
            raise ValueError(f"{role} 的当前接口不支持 reasoning_effort。")
        if not isinstance(effort, str) or effort not in (
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
            "ultra",
        ):
            raise ValueError(f"{role}.reasoning_effort 无效。")
        if platform != "custom" and "base_url" in item:
            raise ValueError(f"{role} 使用官方地址；指定 base_url 时请选择 custom。")
        if platform == "codex-cli":
            if role == "image" or item.get("api_key"):
                raise ValueError(f"{role}：Codex CLI 用本机登录，仅支持文本角色。")
            configs[role] = ModelConfig(
                "openai", model, "cli", temporary_session=True, reasoning_effort=effort, timeout=300
            ).to_dict()
            continue
        base = BASES.get(platform) or item.get("base_url")
        if not isinstance(base, str) or not base or sensitive_data(base):
            raise ValueError(f"{role}.base_url 需要可信的 HTTPS 接口地址。")
        url = urlsplit(base)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError(f"{role}.base_url 需要无凭据的 HTTPS 地址。")
        base = base.rstrip("/")
        # A frozen analysis may outlive a platform change. Its key name must stay scoped to its destination.
        key_name = f"PAPERLENS_{role.upper()}_{sha256(base.encode()).hexdigest()[:16]}_KEY"
        key = item.get("api_key", "")
        if not isinstance(key, str) or (
            key and (not key.isascii() or not key.isprintable() or any(c.isspace() for c in key))
        ):
            raise ValueError(f"{role}.api_key 含有无效字符。")
        updates[key_name] = key or next(
            (env[k] for k in LEGACY_KEYS.get(platform, ()) if env.get(k)), ""
        )
        if role == "image":
            updates.update(
                PAPERLENS_VISION_PLATFORM=platform,
                PAPERLENS_VISION_KEY_ENV=key_name,
                PAPERLENS_MODEL=model,
                PAPERLENS_BASE_URL=base,
            )
        elif platform == "deepseek":
            configs[role] = replace(
                default_config("api"), model=model, api_key_env=key_name, reasoning_effort=effort
            ).to_dict()
        else:
            configs[role] = ModelConfig(
                platform,
                model,
                api_base=base,
                api_key_env=key_name,
                reasoning_effort=effort if platform == "openai" else None,
                timeout=300,
            ).to_dict()
    updates["PAPERLENS_AGENT_TEXT_JSON"] = json.dumps(configs)
    return {**env, **updates}
