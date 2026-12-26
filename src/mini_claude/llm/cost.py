"""会话级 Token 用量与费用台账（支持 Prompt Caching 命中率与推理 Token 统计）。"""

from dataclasses import dataclass
import threading
from typing import Any, Dict, Optional, Tuple


# 主流云端模型参考价格（USD / 1M tokens）：(input, output, cache_read, cache_write)
# 本地模型 / Ollama / 未知网关模型返回 0.0，避免虚报费用。
MODEL_PRICING_PER_M: Dict[str, Tuple[float, float, float, float]] = {
    # Claude 4.x / 3.7 / 3.5
    "claude-opus-4": (15.0, 75.0, 1.5, 18.75),
    "claude-sonnet-4": (3.0, 15.0, 0.3, 3.75),
    "claude-haiku-4": (0.8, 4.0, 0.08, 1.0),
    "claude-3-7-sonnet": (3.0, 15.0, 0.3, 3.75),
    "claude-3-5-sonnet": (3.0, 15.0, 0.3, 3.75),
    "claude-3-5-haiku": (0.8, 4.0, 0.08, 1.0),
    "claude-3-opus": (15.0, 75.0, 1.5, 18.75),
    # OpenAI
    "gpt-4.1-mini": (0.4, 1.6, 0.1, 0.4),
    "gpt-4.1-nano": (0.1, 0.4, 0.025, 0.1),
    "gpt-4.1": (2.0, 8.0, 0.5, 2.0),
    "gpt-4o-mini": (0.15, 0.6, 0.075, 0.15),
    "gpt-4o": (2.5, 10.0, 1.25, 2.5),
    "o4-mini": (1.1, 4.4, 0.275, 1.1),
    "o3-mini": (1.1, 4.4, 0.55, 1.1),
    "o3": (10.0, 40.0, 2.5, 10.0),
    # DeepSeek
    "deepseek-reasoner": (0.55, 2.19, 0.14, 0.55),
    "deepseek-chat": (0.27, 1.10, 0.07, 0.27),
    "deepseek-v4": (0.27, 1.10, 0.07, 0.27),
    "deepseek-coder": (0.14, 0.28, 0.014, 0.14),
    # Gemini
    "gemini-2.5-pro": (1.25, 10.0, 0.31, 1.25),
    "gemini-2.5-flash": (0.15, 0.60, 0.0375, 0.15),
    "gemini-2.0-flash": (0.10, 0.40, 0.025, 0.10),
}


def lookup_model_pricing(model: str) -> Optional[Tuple[float, float, float, float]]:
    """按最长前缀匹配查找模型单价；本地/未知模型返回 None。"""
    if not model:
        return None
    low = model.lower()
    for prefix in ("anthropic/", "openai/", "gemini/", "deepseek/"):
        if low.startswith(prefix):
            low = low[len(prefix) :]
    if low.startswith("ollama/"):
        return None

    best_key = ""
    best_price: Optional[Tuple[float, float, float, float]] = None
    for key, price in MODEL_PRICING_PER_M.items():
        if key in low and len(key) > len(best_key):
            best_key = key
            best_price = price
    return best_price


def extract_usage_dict(usage_obj: Any) -> Optional[Dict[str, int]]:
    """统一提取 LiteLLM / OpenAI / Anthropic / DeepSeek 响应中的 usage 字段。"""
    if usage_obj is None:
        return None

    def _get(obj: Any, name: str, default: Any = 0) -> Any:
        if obj is None:
            return default
        if isinstance(obj, dict):
            return obj.get(name, default)
        return getattr(obj, name, default)

    prompt_tokens = int(
        _get(usage_obj, "prompt_tokens", 0) or _get(usage_obj, "input_tokens", 0) or 0
    )
    completion_tokens = int(
        _get(usage_obj, "completion_tokens", 0) or _get(usage_obj, "output_tokens", 0) or 0
    )

    # 兼容 OpenAI prompt_tokens_details.cached_tokens、Anthropic cache_read_input_tokens、DeepSeek prompt_cache_hit_tokens
    prompt_details = _get(usage_obj, "prompt_tokens_details", None)
    cached_tokens = int(
        _get(prompt_details, "cached_tokens", 0)
        or _get(usage_obj, "cache_read_input_tokens", 0)
        or _get(usage_obj, "prompt_cache_hit_tokens", 0)
        or 0
    )
    cache_write_tokens = int(_get(usage_obj, "cache_creation_input_tokens", 0) or 0)

    comp_details = _get(usage_obj, "completion_tokens_details", None)
    reasoning_tokens = int(_get(comp_details, "reasoning_tokens", 0) or 0)

    if prompt_tokens == 0 and completion_tokens == 0 and cached_tokens == 0:
        return None

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "cache_write_tokens": cache_write_tokens,
        "reasoning_tokens": reasoning_tokens,
    }


@dataclass
class SessionCostStats:
    """累计会话用量快照。"""

    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    last_context_tokens: int = 0
    total_cost_usd: float = 0.0
    last_model: str = ""

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def cache_hit_rate(self) -> float:
        denom = self.prompt_tokens
        if denom <= 0:
            return 0.0
        return min(1.0, self.cached_tokens / denom)


class SessionCostTracker:
    """线程安全的会话级 Token 与费用追踪器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stats = SessionCostStats()

    def record(self, model: str, usage: Optional[Dict[str, int]]) -> float:
        """记录单次 LLM 调用用量，返回本次估算费用（USD）。"""
        if not usage:
            return 0.0
        prompt = int(usage.get("prompt_tokens", 0) or 0)
        completion = int(usage.get("completion_tokens", 0) or 0)
        cached = int(usage.get("cached_tokens", 0) or 0)
        cache_write = int(usage.get("cache_write_tokens", 0) or 0)
        reasoning = int(usage.get("reasoning_tokens", 0) or 0)

        call_cost = 0.0
        pricing = lookup_model_pricing(model)
        if pricing is not None:
            in_p, out_p, cache_read_p, cache_write_p = pricing
            uncached_prompt = max(0, prompt - cached - cache_write)
            call_cost = (
                (uncached_prompt * in_p)
                + (cached * cache_read_p)
                + (cache_write * cache_write_p)
                + (completion * out_p)
            ) / 1_000_000.0

        with self._lock:
            self._stats.llm_calls += 1
            self._stats.prompt_tokens += prompt
            self._stats.completion_tokens += completion
            self._stats.cached_tokens += cached
            self._stats.cache_write_tokens += cache_write
            self._stats.reasoning_tokens += reasoning
            self._stats.last_context_tokens = prompt
            self._stats.total_cost_usd += call_cost
            self._stats.last_model = model or self._stats.last_model

        return call_cost

    def snapshot(self) -> SessionCostStats:
        with self._lock:
            return SessionCostStats(
                llm_calls=self._stats.llm_calls,
                prompt_tokens=self._stats.prompt_tokens,
                completion_tokens=self._stats.completion_tokens,
                cached_tokens=self._stats.cached_tokens,
                cache_write_tokens=self._stats.cache_write_tokens,
                reasoning_tokens=self._stats.reasoning_tokens,
                last_context_tokens=self._stats.last_context_tokens,
                total_cost_usd=self._stats.total_cost_usd,
                last_model=self._stats.last_model,
            )

    def reset(self) -> None:
        with self._lock:
            self._stats = SessionCostStats()

    def format_toolbar_segment(self, context_window: int = 128000) -> str:
        """生成底部状态栏精简 Token / 费用片段。"""
        s = self.snapshot()
        if s.llm_calls == 0:
            return "tokens: 0"
        ctx_pct = min(100, int(round((s.last_context_tokens / max(context_window, 1)) * 100)))
        tok_k = f"{s.total_tokens / 1000:.1f}k" if s.total_tokens >= 1000 else str(s.total_tokens)
        parts = [f"tok:{tok_k}", f"ctx:{ctx_pct}%"]
        if s.cached_tokens > 0:
            parts.append(f"cache:{int(round(s.cache_hit_rate * 100))}%")
        if s.total_cost_usd > 0:
            parts.append(f"${s.total_cost_usd:.4f}")
        return " ".join(parts)


_cost_tracker = SessionCostTracker()


def get_cost_tracker() -> SessionCostTracker:
    return _cost_tracker


def reset_cost_tracker() -> None:
    _cost_tracker.reset()
