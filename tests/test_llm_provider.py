"""LLM provider switch: Russia-hosted models for 152-FZ deployments, keys never exposed."""
from safepay.llm import provider_config


def test_default_tokenrouter():
    pc = provider_config({"LLM_API_KEY": "k"})
    assert pc["provider"] == "tokenrouter" and pc["configured"] and not pc["ru_hosted"]


def test_gigachat_cloud_ru_preset():
    pc = provider_config({"LLM_PROVIDER": "gigachat", "GIGACHAT_API_KEY": "secret"})
    assert pc["base_url"] == "https://foundation-models.api.cloud.ru/v1"
    assert pc["model"].startswith("GigaChat/") and pc["ru_hosted"] and pc["configured"]
    assert "secret" not in str(pc)


def test_yandex_preset_and_overrides():
    pc = provider_config({"LLM_PROVIDER": "yandexgpt", "YANDEX_FOLDER_ID": "b1g", "LLM_API_KEY": "k"})
    assert pc["model"] == "gpt://b1g/yandexgpt/latest" and pc["key_env"] == "LLM_API_KEY"
    pc = provider_config({"LLM_PROVIDER": "gigachat", "GIGACHAT_MODEL": "ai-sage/GigaChat3-10B-A1.8B",
                          "LLM_BASE_URL": "https://api.tokenrouter.com/v1", "LLM_MODEL": "deepseek/x"})
    assert pc["model"] == "ai-sage/GigaChat3-10B-A1.8B" and not pc["configured"]
    assert pc["base_url"].startswith("https://foundation-models.api.cloud.ru")     # leftovers don't leak


def test_unknown_provider_falls_back():
    assert provider_config({"LLM_PROVIDER": "nope"})["provider"] == "tokenrouter"
