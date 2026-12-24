import pytest

from slipstream.config import Config


def test_load_reads_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    env = tmp_path / ".env"
    monkeypatch.delenv("SLIPSTREAM_MODEL", raising=False)
    env.write_text("OPENAI_API_KEY=abc\nSLIPSTREAM_MODEL=gpt-6.1-terra\nSLIPSTREAM_BUDGET_USD=0.25\n")
    cfg = Config.load(env)
    assert (cfg.api_key, cfg.model, cfg.budget_usd) == ("abc", "gpt-6.1-terra", 0.25)


def test_missing_key_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="GEMINI_API_KEY"):
        Config.load(tmp_path / "none")


def test_warm_needs_websocket():
    assert Config(api_key="x", model="gpt-6-luna", ws=False).warm is False


def test_unknown_model_price_is_rejected():
    with pytest.raises(ValueError, match="price"):
        Config(api_key="x", model="mystery")
