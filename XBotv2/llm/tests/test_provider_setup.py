from XBotv2.llm.api.protocol import ProviderSetupRequest
from XBotv2.llm.impl.provider_setup import provider_setup


def test_provider_setup_keeps_other_yaml_and_accepts_new_aliases() -> None:
    original = (
        "# Keep this comment\nplugins:\n  - id: llm\n    config:\n"
        "      default_provider: old # selection\n"
        "      providers:\n        future-provider:\n          api_key_env: OLD_KEY # reference\n"
        "  - id: jobs\n    config: {keep: true}\n"
    )
    request = ProviderSetupRequest(
        content=original, provider="future-provider", api_key_env="XBOT_TEST_KEY"
    )
    expected = original.replace("old #", '"future-provider" #').replace(
        "OLD_KEY #", '"XBOT_TEST_KEY" #'
    )
    assert provider_setup(request).content == expected
    assert provider_setup(request.model_copy(update={"content": expected})).content == expected
    invalid = provider_setup(request.model_copy(update={"api_key_env": "not a variable"}))
    assert invalid.error.code == "provider_setup_failed"
