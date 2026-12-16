"""Default generation settings for the three text roles."""

from .models import ModelConfig


def default_config(backend="offline"):
    """Default text generation settings; never reads authentication material."""
    return ModelConfig(
        provider="deepseek",
        model="deepseek-flash",
        backend=backend,
        api_base="https://api.deepseek.com",
        api_key_env="DEEPSEEK_API_KEY",
        timeout=300,
        max_output_tokens=32768,
        reasoning_effort="high",
        provider_options={"thinking": {"type": "enabled"}, "response_format": {"type": "json_object"}},
    )
