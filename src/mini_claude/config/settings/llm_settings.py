"""LLM settings: API keys, models, token budgets, and agent configuration.

This module provides LLM-related configuration:
- API keys for different providers
- Model settings and defaults
- Token budget management
- Agent iteration limits
- Sub-agent configuration
- Session settings
"""

from typing import Optional, List

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .base_settings import ModelProvider


class LLMSettings(BaseSettings):
    """LLM and agent configuration settings.

    This class handles:
    - API keys for Anthropic, OpenAI, Google
    - Model selection and provider detection
    - Token budget management
    - Agent iteration limits
    - Sub-agent tools and limits
    - Session persistence
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # API Keys
    anthropic_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None
    google_api_key: Optional[str] = None

    # OpenAI compatible (DeepSeek, etc.)
    openai_base_url: Optional[str] = None

    # Model settings
    default_model: str = Field(default="deepseek-v4-flash")
    ollama_base_url: str = Field(default="http://localhost:11434")

    # Agent settings
    max_sub_agents: int = Field(default=3)
    max_iterations: int = Field(default=25)

    # Sub-agent settings
    max_subagent_iterations: int = Field(default=8)
    subagent_allowed_tools: List[str] = Field(
        default=[
            "read_file",
            "write_file",
            "edit_file",
            "list_dir",
            "search_files",
            "search_content",
            "run_command",
            "web_search",
        ]
    )

    # Session settings
    auto_save_enabled: bool = Field(default=True)
    session_db_path: str = Field(default="sessions.db")

    # Streaming settings
    streaming_enabled: bool = Field(default=True)

    # Token budget settings
    # Note: budget_ratio lowered from 0.8 to 0.65 to trigger compression earlier
    # This leaves more headroom for summarization to succeed
    token_budget_ratio: float = Field(default=0.65)
    token_warn_ratio: float = Field(default=0.55)
    token_strategy: str = Field(default="summarize")
    token_reserved_output: int = Field(default=4096)
    # auto-compact（收敛批次②）：REPL 回合前预算超限即压缩并落盘（播种新线程）。
    # act 内的 handle_token_budget 摘要只作用于当次 prompt，不回写 checkpoint——
    # 真正缩减持久历史只有这条路（对齐 Claude Code auto-compact）。
    auto_compact_enabled: bool = Field(default=True)
    # 工具结果尺寸上限（收敛批次②C，对齐本体 maxResultSizeChars）：
    # act/ask 两条执行链统一截断超大输出，防止单次失控调用吃满 context
    tool_result_max_chars: int = Field(default=24000)
    # ask（无头）模式的工具调用轮数预算（2026-10-02：10 连正常的环境恢复
    # 循环都不够——真机实测 FizzBuzz 任务因路径试错耗尽 10 轮而失败，改 25）
    ask_max_tool_rounds: int = Field(default=25)

    # LLM output settings
    llm_max_tokens: int = Field(default=16384)  # Max output tokens for LLM calls
    # Prompt Caching（Anthropic 显式 cache_control + 静态前缀前置优化，显著降低长会话成本与首字延迟）
    prompt_caching_enabled: bool = Field(default=True)
    # 是否在终端折叠/淡显模型的 reasoning_content 思考流
    show_reasoning: bool = Field(default=True)
    # 思考深度控制：auto（跟随模型默认）/ off / low / high（对应 /think 命令）
    thinking_level: str = Field(default="auto")
    # 默认仅对主 Agent 暴露核心编程工具（+ MCP 动态工具）；
    # 设 EXPOSE_ALL_TOOLS=true 可暴露全部已注册工具（含 task_* / force_write / spawn_parallel 等）
    expose_all_tools: bool = Field(default=False)

    @field_validator("max_iterations")
    @classmethod
    def validate_max_iterations(cls, v: int) -> int:
        """Validate max_iterations is in valid range (1-100)."""
        if not 1 <= v <= 100:
            raise ValueError(f"max_iterations must be between 1 and 100, got {v}")
        return v

    @field_validator("max_sub_agents")
    @classmethod
    def validate_max_sub_agents(cls, v: int) -> int:
        """Validate max_sub_agents is in valid range (1-10)."""
        if not 1 <= v <= 10:
            raise ValueError(f"max_sub_agents must be between 1 and 10, got {v}")
        return v

    @field_validator("token_budget_ratio")
    @classmethod
    def validate_token_budget_ratio(cls, v: float) -> float:
        """Validate token_budget_ratio is in valid range (0.1-1.0)."""
        if not 0.1 <= v <= 1.0:
            raise ValueError(f"token_budget_ratio must be between 0.1 and 1.0, got {v}")
        return v

    @field_validator("token_warn_ratio")
    @classmethod
    def validate_token_warn_ratio(cls, v: float) -> float:
        """Validate token_warn_ratio is in valid range (0.1-1.0)."""
        if not 0.1 <= v <= 1.0:
            raise ValueError(f"token_warn_ratio must be between 0.1 and 1.0, got {v}")
        return v

    @field_validator("llm_max_tokens")
    @classmethod
    def validate_llm_max_tokens(cls, v: int) -> int:
        """Validate llm_max_tokens is in valid range (1024-128000)."""
        if not 1024 <= v <= 128000:
            raise ValueError(f"llm_max_tokens must be between 1024 and 128000, got {v}")
        return v

    @field_validator("thinking_level")
    @classmethod
    def validate_thinking_level(cls, v: str) -> str:
        """Validate thinking_level is one of auto/off/low/high."""
        norm = (v or "auto").strip().lower()
        if norm == "default":
            norm = "auto"
        valid = ("auto", "off", "low", "high")
        if norm not in valid:
            raise ValueError(f"thinking_level must be one of {valid}, got '{v}'")
        return norm

    def get_model_provider(self, model: Optional[str] = None) -> ModelProvider:
        """Detect model provider from model name."""
        model_name = model or self.default_model
        model_lower = model_name.lower()

        if "claude" in model_lower or model_lower.startswith("anthropic"):
            return ModelProvider.CLAUDE
        elif "deepseek" in model_lower:
            return ModelProvider.DEEPSEEK
        elif "gpt" in model_lower or "o1" in model_lower or model_lower.startswith("openai"):
            return ModelProvider.OPENAI
        elif "gemini" in model_lower:
            return ModelProvider.GEMINI
        elif "qwen" in model_lower or "tokenrhythm" in model_lower or "tr-" in model_lower:
            # TokenRhythm / Qwen 系走 OpenAI 兼容网关（OPENAI_BASE_URL）
            return ModelProvider.OPENAI
        elif self.openai_base_url:
            # 配了自定义 base_url = 网关模式：未知模型一律走 openai/ 兼容通道，
            # 否则会被当成 ollama/ 打到本地 11434。
            return ModelProvider.OPENAI
        else:
            return ModelProvider.OLLAMA


__all__ = ["LLMSettings"]
