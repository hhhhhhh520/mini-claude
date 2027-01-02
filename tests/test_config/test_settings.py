"""Tests for settings.py configuration."""

import pytest
from pathlib import Path

from mini_claude.config.settings import Settings


class TestUserProfileSettings:
    """Tests for user profile configuration."""

    def test_default_user_profile_path_expanded(self):
        """Test user_profile_path expands ~ to home directory."""
        settings = Settings()
        expected = str(Path("~/.mini_claude/profile.json").expanduser())
        assert settings.user_profile_path == expected
        assert "~" not in settings.user_profile_path

    def test_default_profile_auto_save(self):
        """Test auto save is enabled by default."""
        settings = Settings()
        assert settings.profile_auto_save is True

    def test_default_profile_save_interval(self):
        """Test default save interval is 300 seconds."""
        settings = Settings()
        assert settings.profile_save_interval == 300

    def test_custom_profile_save_interval(self):
        """Test custom save interval."""
        settings = Settings(profile_save_interval=600)
        assert settings.profile_save_interval == 600

    def test_zero_save_interval_allowed(self):
        """Test zero save interval is allowed (disabled)."""
        settings = Settings(profile_save_interval=0)
        assert settings.profile_save_interval == 0

    def test_negative_save_interval_raises_error(self):
        """Test negative save interval raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            Settings(profile_save_interval=-1)
        assert "profile_save_interval must be non-negative" in str(exc_info.value)

    def test_custom_user_profile_path(self):
        """Test custom user_profile_path."""
        custom_path = "/custom/path/to/profile.json"
        settings = Settings(user_profile_path=custom_path)
        # Path normalizes separators based on OS
        assert settings.user_profile_path == str(Path(custom_path))


class TestSettingsBackwardCompatibility:
    """Tests for backward compatibility with existing settings."""

    def test_existing_settings_unchanged(self, monkeypatch, tmp_path):
        """Test existing settings remain unchanged."""
        # P1-10：本地 .env（如 DEFAULT_MODEL=deepseek-chat）会覆盖码内默认，
        # 此单测只验码内默认，必须隔离 cwd+.env 与环境变量。
        monkeypatch.chdir(tmp_path)
        for var in (
            "DEFAULT_MODEL",
            "MAX_SUB_AGENTS",
            "MAX_ITERATIONS",
            "STREAMING_ENABLED",
            "LOG_LEVEL",
        ):
            monkeypatch.delenv(var, raising=False)
        settings = Settings()
        # Check existing settings still have default values
        # Note: default_model changed from "deepseek-chat" to "deepseek-v4-flash"
        assert settings.default_model == "deepseek-v4-flash"
        assert settings.max_sub_agents == 3
        assert settings.max_iterations == 25
        assert settings.streaming_enabled is True
        assert settings.log_level == "INFO"

    def test_new_settings_dont_affect_existing(self):
        """Test new settings don't break existing functionality."""
        settings = Settings(default_model="gpt-4", max_iterations=20, profile_save_interval=120)
        assert settings.default_model == "gpt-4"
        assert settings.max_iterations == 20
        assert settings.profile_save_interval == 120


class TestGatewayProviderRouting:
    """网关路由：未知模型跟 base_url 走，不被误判成本地 ollama."""

    def test_qwen_routes_to_openai_compatible(self):
        from mini_claude.config.settings import ModelProvider

        settings = Settings(
            openai_base_url="https://tokenrhythm.studio/v1",
            default_model="qwen3.8-flash",
        )
        assert settings.get_model_provider() == ModelProvider.OPENAI

    def test_unknown_model_with_gateway_routes_openai(self):
        from mini_claude.config.settings import ModelProvider

        settings = Settings(
            openai_base_url="https://example.com/v1",
            default_model="some-future-model",
        )
        assert settings.get_model_provider() == ModelProvider.OPENAI

    def test_unknown_model_without_gateway_stays_ollama(self):
        from mini_claude.config.settings import ModelProvider

        settings = Settings(openai_base_url=None, default_model="some-local-model")
        assert settings.get_model_provider() == ModelProvider.OLLAMA

    def test_deepseek_still_deepseek_with_gateway(self):
        from mini_claude.config.settings import ModelProvider

        settings = Settings(
            openai_base_url="https://api.deepseek.com",
            default_model="deepseek-chat",
        )
        assert settings.get_model_provider() == ModelProvider.DEEPSEEK


class TestPathExpansion:
    """Tests for path expansion functionality."""

    def test_home_directory_expansion_user_profile(self):
        """Test home directory expansion for user_profile_path."""
        settings = Settings(user_profile_path="~/custom/profile.json")
        assert settings.user_profile_path.startswith(str(Path.home()))
        assert "~" not in settings.user_profile_path

    def test_absolute_path_unchanged(self):
        """Test absolute paths remain unchanged (except separator normalization)."""
        abs_path = "/absolute/path/to/profile.json"
        settings = Settings(user_profile_path=abs_path)
        assert settings.user_profile_path == str(Path(abs_path))

    def test_relative_path_unchanged(self):
        """Test relative paths remain unchanged (not expanded, separator normalized)."""
        rel_path = "relative/path/to/profile.json"
        settings = Settings(user_profile_path=rel_path)
        assert settings.user_profile_path == str(Path(rel_path))
