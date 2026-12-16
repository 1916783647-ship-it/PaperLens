import json
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from paperlens.images.model_gateway import ModelConfig, ModelError, VisionGateway


def test_config_environment_wins_and_secret_not_in_repr(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("DASHSCOPE_API_KEY=file-secret\n", encoding="utf-8")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "env-secret")
    config = ModelConfig.load(tmp_path)
    assert config.api_key == "env-secret"
    assert "env-secret" not in repr(config)


@pytest.mark.parametrize("value", ["", "key with space"])
def test_missing_or_invalid_key(tmp_path, monkeypatch, value):
    monkeypatch.setenv("DASHSCOPE_API_KEY", value)
    with pytest.raises(ModelError):
        ModelConfig.load(tmp_path)


def test_local_image_payload_limits_and_usage():
    gateway = VisionGateway(ModelConfig("secret"))
    with patch("paperlens.images.model_gateway.urlopen") as send:
        send.return_value.__enter__.return_value.read.return_value = json.dumps(
            {
                "choices": [{"message": {"content": "红色正方形"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 42},
            }
        ).encode()
        result = gateway.describe("描述", [b"\x89PNG\r\n\x1a\nsynthetic"])
        payload = json.loads(send.call_args.args[0].data)
        assert payload["max_tokens"] == 256
        assert payload["enable_thinking"] is False
        assert "base64," in payload["messages"][1]["content"][1]["image_url"]["url"]
        assert result["usage"]["total_tokens"] == 42
        with pytest.raises(ModelError):
            gateway.describe("描述", [b"invalid"])
        assert send.call_count == 1


@pytest.mark.parametrize(
    "error", [HTTPError("https://example.com", 403, "secret", {}, None), URLError("secret")]
)
def test_failure_never_retries_or_leaks(error):
    with patch("paperlens.images.model_gateway.urlopen", side_effect=error) as send:
        with pytest.raises(ModelError) as exc:
            VisionGateway(ModelConfig("secret")).describe("描述", [b"\xff\xd8\xfftest"])
        assert "secret" not in str(exc.value)
        assert send.call_count == 1


def test_malformed_response_is_not_a_conclusion():
    with patch("paperlens.images.model_gateway.urlopen") as send:
        send.return_value.__enter__.return_value.read.return_value = b'{"choices": []}'
        with pytest.raises(ModelError, match="格式异常"):
            VisionGateway(ModelConfig("secret")).describe("描述", [b"\xff\xd8\xfftest"])
