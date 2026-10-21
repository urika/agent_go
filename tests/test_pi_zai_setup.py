"""pi zai-global 配置守护工具测试（tools/pi_zai_setup.py）。

全 mock / 临时目录——不触真实 ~/.pi、不跑真实 pi CLI、不读真实 ~/.zshrc
（环境变量与 zshrc 均以注入值覆盖）。
"""

from __future__ import annotations

import json
from pathlib import Path


def _load():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "pi_zai_setup",
        Path(__file__).resolve().parent.parent / "tools" / "pi_zai_setup.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pzs = _load()


def _valid_models_json() -> dict:
    return {
        "providers": {
            "local-llama": {"api": "anthropic-messages", "baseUrl": "http://127.0.0.1:4000"},
            pzs.PROVIDER_ID: {
                "api": "anthropic-messages",
                "apiKey": "sk-test-123",
                "authHeader": True,
                "baseUrl": pzs.BASE_URL,
                "models": [{
                    "id": pzs.MODEL_ID,
                    "maxTokens": pzs.ZAI_MAX_TOKENS,
                    "contextWindow": pzs.CONTEXT_WINDOW,
                }],
            },
        }
    }


class TestCheck:
    def test_valid_entry_passes(self):
        assert pzs.check_provider(_valid_models_json()) == []

    def test_missing_provider(self):
        data = _valid_models_json()
        del data["providers"][pzs.PROVIDER_ID]
        problems = pzs.check_provider(data)
        assert any("缺 provider" in p for p in problems)

    def test_over_limit_max_tokens_flagged(self):
        data = _valid_models_json()
        data["providers"][pzs.PROVIDER_ID]["models"][0]["maxTokens"] = pzs.ZAI_MAX_TOKENS * 8
        problems = pzs.check_provider(data)
        assert any("超 z.ai 硬限" in p and "1210" in p for p in problems)

    def test_wrong_base_url_flagged(self):
        data = _valid_models_json()
        data["providers"][pzs.PROVIDER_ID]["baseUrl"] = "http://127.0.0.1:4000"
        assert any("baseUrl" in p for p in pzs.check_provider(data))

    def test_missing_model_flagged(self):
        data = _valid_models_json()
        data["providers"][pzs.PROVIDER_ID]["models"][0]["id"] = "glm-9"
        assert any(pzs.MODEL_ID in p for p in pzs.check_provider(data))

    def test_no_providers_object(self):
        assert pzs.check_provider({}) and "providers" in pzs.check_provider({})[0]


class TestRepair:
    def test_repair_creates_when_absent(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ZAI_API_KEY", "sk-from-env")
        target = tmp_path / "models.json"
        actions = pzs.repair(path=target)
        data = json.loads(target.read_text(encoding="utf-8"))
        assert pzs.PROVIDER_ID in data["providers"]
        assert data["providers"][pzs.PROVIDER_ID]["apiKey"] == "sk-from-env"
        assert pzs.check_provider(data) == []
        assert any("created" in a for a in actions)

    def test_repair_idempotent_and_backs_up(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ZAI_API_KEY", "sk-v2")
        target = tmp_path / "models.json"
        target.write_text(json.dumps(_valid_models_json()), encoding="utf-8")
        actions = pzs.repair(path=target, now="20260101-000000")
        data = json.loads(target.read_text(encoding="utf-8"))
        # 其他 provider 不被触碰
        assert "local-llama" in data["providers"]
        # 密钥被更新为最新来源值
        assert data["providers"][pzs.PROVIDER_ID]["apiKey"] == "sk-v2"
        assert any("backup" in a for a in actions)
        assert (tmp_path / "models.json.bak-workerT-20260101-000000").exists()
        assert pzs.check_provider(data) == []
        # 二次 repair 后仍通过（幂等）
        pzs.repair(path=target, now="20260101-000001")
        assert pzs.check_provider(json.loads(target.read_text(encoding="utf-8"))) == []

    def test_repair_aborts_without_key(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ZAI_API_KEY", raising=False)
        monkeypatch.setattr(pzs, "ZSHRC", tmp_path / "no-zshrc")
        actions = pzs.repair(path=tmp_path / "models.json")
        assert any("abort" in a for a in actions)
        assert not (tmp_path / "models.json").exists()

    def test_key_from_zshrc_fallback(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ZAI_API_KEY", raising=False)
        fake_zshrc = tmp_path / "zshrc"
        fake_zshrc.write_text('export ZAI_API_KEY="sk-from-zshrc"\n', encoding="utf-8")
        monkeypatch.setattr(pzs, "ZSHRC", fake_zshrc)
        key, src = pzs.resolve_api_key()
        assert key == "sk-from-zshrc" and src == "~/.zshrc"

    def test_build_entry_clamps_store_max_tokens(self, tmp_path):
        entry = pzs.build_entry("k", source_models=[
            {"id": pzs.MODEL_ID, "maxTokens": 1048576, "contextWindow": 1310720}])
        assert entry["models"][0]["maxTokens"] == pzs.ZAI_MAX_TOKENS


class TestCheckedInTournamentConfig:
    """检入的 workerT-zai.json 必须始终可通过锦标赛校验，且含 pi-zai 臂。"""

    def test_config_valid_and_has_pi_arm(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "worker_tournament",
            Path(__file__).resolve().parent.parent / "tools" / "worker_tournament.py")
        wt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wt)
        cfg = json.loads((Path(__file__).resolve().parent.parent /
                          "eval_suite" / "workerT-zai.json").read_text(encoding="utf-8"))
        assert wt.validate_config(cfg) == []
        arms = {a["name"]: a for a in cfg["arms"]}
        assert arms["pi-zai"]["backend"] == "pi"
        assert arms["pi-zai"]["model"] == "zai-global/glm-5.3-flash"
        assert len(cfg["arms"]) >= 3
