"""Security settings: rate limiting and user profile configuration."""

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class SecuritySettings(BaseSettings):
    """Rate limiting and user profile persistence settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Rate Limiting settings
    rate_limit_enabled: bool = Field(default=True)
    rate_limit_requests_per_minute: int = Field(default=60)
    rate_limit_strategy: str = Field(default="sliding_window")
    rate_limit_burst_size: int = Field(default=10)

    # User Profile settings
    user_profile_path: str = Field(default="~/.mini_claude/profile.json")
    profile_auto_save: bool = Field(default=True)
    profile_save_interval: int = Field(default=300)

    @field_validator("rate_limit_strategy")
    @classmethod
    def validate_rate_limit_strategy(cls, v: str) -> str:
        valid_strategies = ["fixed_window", "sliding_window", "token_bucket"]
        if v.lower() not in valid_strategies:
            raise ValueError(f"rate_limit_strategy must be one of {valid_strategies}, got '{v}'")
        return v.lower()

    @field_validator("rate_limit_requests_per_minute")
    @classmethod
    def validate_rate_limit_rpm(cls, v: int) -> int:
        if v < 1:
            raise ValueError(f"rate_limit_requests_per_minute must be positive, got {v}")
        return v

    @field_validator("rate_limit_burst_size")
    @classmethod
    def validate_rate_limit_burst(cls, v: int) -> int:
        if v < 1:
            raise ValueError(f"rate_limit_burst_size must be positive, got {v}")
        return v

    @field_validator("user_profile_path")
    @classmethod
    def expand_path(cls, v: str) -> str:
        return str(Path(v).expanduser())

    @field_validator("profile_save_interval")
    @classmethod
    def validate_save_interval(cls, v: int) -> int:
        if v < 0:
            raise ValueError(f"profile_save_interval must be non-negative, got {v}")
        return v


__all__ = ["SecuritySettings"]
