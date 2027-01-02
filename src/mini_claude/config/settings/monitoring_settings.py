"""Monitoring settings: local health check and tool cache configuration."""

from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class MonitoringSettings(BaseSettings):
    """Local health check and tool cache configuration settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Health Check settings
    health_check_enabled: bool = Field(default=True)

    # Tool Cache settings
    tool_cache_enabled: bool = Field(default=True)
    tool_cache_ttl_seconds: int = Field(default=300)
    tool_cache_max_size: int = Field(default=100)
    tool_cache_tools: List[str] = Field(
        default=[
            "read_file",
            "list_dir",
            "search_files",
            "search_content",
        ]
    )


__all__ = ["MonitoringSettings"]
