import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from paperlens.agent_config import agent_env
from paperlens.gateway import Gateway
from paperlens.gateway.deepseek import CompatibleChatBackend
from paperlens.images.model_gateway import ModelConfig as VisionConfig
from paperlens.images.model_gateway import VisionGateway
from paperlens.transport import settings
from start_paperlens import prepare_env

TEMPLATE = Path(__file__).resolve().parents[1] / "config/agents.example.json"


def write_config(root, **roles):
    agents = {
        r: dict(platform="deepseek", model="deepseek-flash", api_key="")
        for r in ("dispatch", "numeric", "review", "image")
    }
    agents.update(roles)
    path = root / "agents.local.json"
    path.write_text(json.dumps({"agents": agents}) + "\n// 操作示例", encoding="utf8")
    return path


def test_default_file_and_legacy_keys(tmp_path, monkeypatch):
    (tmp_path / "agents.local.json").write_bytes(TEMPLATE.read_bytes())
    (tmp_path / ".env").write_text(
        "DEEPSEEK_API_KEY=local-test-value\nDASHSCOPE_API_KEY=other-test-value"
    )
    env = prepare_env(tmp_path)
    with patch.dict("os.environ", env, clear=True):
        assert all(
            c.provider == "deepseek" and env[c.api_key_env] == "local-test-value"
            for c in settings().values()
        )
        cfg = VisionConfig.load(tmp_path)
        assert (cfg.platform, cfg.model, cfg.api_key) == (
            "deepseek",
            "deepseek-flash",
            "local-test-value",
        )
        with patch("paperlens.images.model_gateway.urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = (
                b'{"choices":[{"message":{"content":"OK"}}]}'
            )
            VisionGateway(cfg).describe("Sample", [b"\xff\xd8\xffsample"])
            req = send.call_args.args[0]
            assert req.full_url == "https://api.deepseek.com/chat/completions"
            payload = json.loads(req.data)
            assert "enable_thinking" not in payload and payload["thinking"]["type"] == "disabled"
            assert payload["messages"][1]["content"][1]["type"] == "image_url"
    assert "PAPERLENS_AGENT_TEXT_JSON" not in prepare_env(tmp_path, tmp_path / ".env")


def test_mixed_platforms_and_credential_isolation(tmp_path):
    path = write_config(
        tmp_path,
        dispatch=dict(platform="openai", model="text", api_key="private-dispatch"),
        numeric=dict(platform="bailian-beijing", model="qwen-plus", api_key="private-number"),
        review=dict(platform="codex-cli", model="gpt-6.2-astra", reasoning_effort="high"),
        image=dict(platform="bailian-singapore", model="qwen3-vl-plus", api_key="private-image"),
    )
    env = agent_env(path, {})
    assert "private-" not in env["PAPERLENS_AGENT_TEXT_JSON"]
    with patch.dict("os.environ", env, clear=True):
        configs = settings()
        Gateway().bind(configs["dispatch"])
        cfg = configs["numeric"]
        rep = MagicMock()
        rep.status = 200
        rep.read.return_value = (
            b'{"model":"qwen-plus","choices":[{"finish_reason":"stop","message":{"content":"{}"}}]}'
        )
        contact = MagicMock()
        contact.return_value.__enter__.return_value = rep
        gw = Gateway(api_backends={"bailian-beijing": CompatibleChatBackend(contact)})
        assert gw.request([{"role": "user", "content": "Return JSON"}], cfg).content == "{}"
        req = contact.call_args.args[0]
        assert (
            req.full_url == cfg.api_base + "/chat/completions"
            and req.get_header("Authorization") == "Bearer private-number"
        )
        assert json.loads(req.data)["enable_thinking"] is False
        assert configs["review"].backend == "cli" and configs["review"].temporary_session
        vision = VisionConfig.load(tmp_path)
        assert vision.api_key == "private-image" and "dashscope-intl" in vision.base_url


def test_custom_destination_does_not_inherit_other_keys(tmp_path):
    key_names = []
    for name in ("one", "two"):
        path = write_config(
            tmp_path, numeric=dict(platform="custom", model="m", base_url=f"https://{name}.example/v1")
        )
        env = agent_env(path, {"DEEPSEEK_API_KEY": "other"})
        cfg = json.loads(env["PAPERLENS_AGENT_TEXT_JSON"])["numeric"]
        key_names.append(cfg["api_key_env"])
        assert env[key_names[-1]] == ""
    assert len(set(key_names)) == 2


@pytest.mark.parametrize(
    "role,entry",
    [
        ("image", dict(platform="codex-cli", model="x")),
        ("review", dict(platform="custom", model="x", base_url="http://host.test")),
        ("numeric", dict(platform="deepseek", model="x", base_url="https://other.test")),
    ],
)
def test_reject_wrong_role_or_destination(tmp_path, role, entry):
    with pytest.raises(ValueError):
        agent_env(write_config(tmp_path, **{role: entry}), {})
