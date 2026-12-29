"""LiteLLM provider wrapper."""

import asyncio
import base64
import mimetypes
from pathlib import Path
from typing import Optional, List, Dict, Any, AsyncIterator, Tuple

from litellm import acompletion, completion

from mini_claude.config.settings import settings, ModelProvider
from .cost import extract_usage_dict


IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB

_OPTIONAL_REQUEST_KEYS = ("stream_options", "extra_body", "reasoning_effort", "thinking")


def build_thinking_kwargs(
    provider: ModelProvider,
    thinking_level: Optional[str],
    *,
    has_custom_openai_base: bool = False,
) -> Dict[str, Any]:
    """根据 thinking_level（auto/off/low/high）生成厂商适配的思考深度参数。

    - auto：不注入额外参数，完全遵循模型/网关默认行为；
    - OpenAI 兼容自定义网关/本地推理（如 llama-server Spark-X2.6 / vLLM / SGLang）：
      透传 `extra_body={"chat_template_kwargs": ...}`（对齐本地 Spark chat.py）；
    - Ollama：透传 `extra_body={"think": True/False}`；
    - Claude：`off` 传 `thinking={"type": "disabled"}`，`low/high` 传 `reasoning_effort`；
    - 官方 OpenAI / DeepSeek / Gemini：`low/high` 传 `reasoning_effort`。
    """
    level = (thinking_level or "auto").strip().lower()
    if level in ("", "auto", "default"):
        return {}
    if level not in ("off", "low", "high"):
        return {}

    if provider in (ModelProvider.OPENAI, ModelProvider.DEEPSEEK) and has_custom_openai_base:
        if level == "off":
            return {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
        return {
            "extra_body": {
                "chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": level}
            }
        }
    if provider == ModelProvider.OLLAMA:
        return {"extra_body": {"think": level != "off"}}
    if provider == ModelProvider.CLAUDE:
        if level == "off":
            return {"thinking": {"type": "disabled"}}
        return {"reasoning_effort": level}
    if level in ("low", "high"):
        return {"reasoning_effort": level}
    return {}


def _is_unsupported_optional_param_error(err: Exception) -> bool:
    """判断异常是否由网关/模型不支持可选参数（stream_options/extra_body/thinking 等）触发。"""
    low = str(err).lower()
    if any(
        k in low
        for k in (
            "model_disabled",
            "model_not_found",
            "模型已关闭",
            "模型不存在",
            "invalid_api_key",
            "authenticationerror",
        )
    ):
        return False
    return any(
        k in low
        for k in (
            "stream_options",
            "chat_template_kwargs",
            "reasoning_effort",
            "extra_body",
            "thinking",
            "unsupported",
            "unknown parameter",
            "unrecognized request argument",
            "extra inputs are not permitted",
        )
    )


def apply_prompt_caching(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    provider: ModelProvider,
) -> Tuple[List[Dict[str, Any]], Optional[List[Dict[str, Any]]]]:
    """为支持显式缓存的提供商注入 Prompt Caching 断点（不修改入参原对象）。

    Claude / Anthropic 策略（对齐 Claude Code 最多 4 断点布局）：
    1. 最后一个稳定 system 消息打 ephemeral 断点；
    2. 最后一个 tool schema 打 ephemeral 断点；
    3. 非 system 对话消息达到 4 条及以上时，对倒数第二条打断点，实现多轮前缀复用。
    """
    if not getattr(settings, "prompt_caching_enabled", True):
        return messages, tools
    if provider != ModelProvider.CLAUDE:
        return messages, tools

    new_msgs = [dict(m) for m in messages]
    new_tools = [dict(t) for t in tools] if tools else tools

    def _tag_msg(msg: Dict[str, Any]) -> None:
        content = msg.get("content")
        if isinstance(content, str) and content:
            msg["content"] = [
                {"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}
            ]
        elif isinstance(content, list) and content:
            copied = [dict(part) if isinstance(part, dict) else part for part in content]
            for part in reversed(copied):
                if isinstance(part, dict):
                    part["cache_control"] = {"type": "ephemeral"}
                    break
            msg["content"] = copied

    # 1. System 尾断点
    sys_indices = [i for i, m in enumerate(new_msgs) if m.get("role") == "system"]
    if sys_indices:
        _tag_msg(new_msgs[sys_indices[-1]])

    # 2. Tools 尾断点
    if new_tools:
        new_tools[-1] = {**new_tools[-1], "cache_control": {"type": "ephemeral"}}

    # 3. 对话历史断点（倒数第 2 条非 system 消息，确保上一轮全部工具/问答进入缓存）
    non_sys_indices = [i for i, m in enumerate(new_msgs) if m.get("role") != "system"]
    if len(non_sys_indices) >= 4:
        _tag_msg(new_msgs[non_sys_indices[-2]])

    return new_msgs, new_tools


def build_multimodal_user_content(text: str, image_paths: List[str]) -> Any:
    """将文本与本地图片路径构造成 OpenAI/LiteLLM 标准多模态消息内容。

    若无合法图片，直接返回纯字符串以保持最大兼容性。
    """
    if not image_paths:
        return text

    parts: List[Dict[str, Any]] = []
    if text:
        parts.append({"type": "text", "text": text})

    attached = 0
    for raw_path in image_paths:
        p = Path(raw_path)
        if not p.is_file() or p.suffix.lower() not in IMAGE_EXTENSIONS:
            continue
        size = p.stat().st_size
        if size <= 0 or size > MAX_IMAGE_BYTES:
            continue
        mime = mimetypes.guess_type(str(p))[0] or "image/png"
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        attached += 1

    return parts if attached > 0 else text


class LLMProvider:
    """Unified LLM provider using LiteLLM."""

    def __init__(self, model: Optional[str] = None):
        self.model = model or settings.default_model
        self.provider = settings.get_model_provider(self.model)
        self._setup_api_keys()

    def _setup_api_keys(self):
        """Set up API keys based on provider."""
        # Already set in settings.py
        pass

    def get_model_name(self) -> str:
        """Get the full model name for LiteLLM."""
        model = self.model

        # LiteLLM format: provider/model
        if self.provider == ModelProvider.CLAUDE:
            if not model.startswith("anthropic/"):
                model = f"anthropic/{model}"
        elif self.provider == ModelProvider.DEEPSEEK:
            # DeepSeek uses OpenAI-compatible API
            if not model.startswith("openai/"):
                model = f"openai/{model}"
        elif self.provider == ModelProvider.OPENAI:
            if not model.startswith("openai/"):
                model = f"openai/{model}"
        elif self.provider == ModelProvider.GEMINI:
            if not model.startswith("gemini/"):
                model = f"gemini/{model}"
        elif self.provider == ModelProvider.OLLAMA:
            if not model.startswith("ollama/"):
                model = f"ollama/{model}"

        return model

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
    ) -> Dict[str, Any]:
        """Send a chat completion request with retry on transient errors."""
        model_name = self.get_model_name()

        cached_messages, cached_tools = apply_prompt_caching(messages, tools, self.provider)

        kwargs = {
            "model": model_name,
            "messages": cached_messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        if cached_tools:
            kwargs["tools"] = cached_tools
        if tool_choice:
            kwargs["tool_choice"] = tool_choice
        kwargs.update(
            build_thinking_kwargs(
                self.provider,
                getattr(settings, "thinking_level", "auto"),
                has_custom_openai_base=bool(getattr(settings, "openai_base_url", None)),
            )
        )

        max_retries = 3
        stripped_optional = False
        for attempt in range(max_retries):
            try:
                response = await acompletion(**kwargs)
                return response
            except Exception as e:
                if (
                    not stripped_optional
                    and any(k in kwargs for k in _OPTIONAL_REQUEST_KEYS)
                    and _is_unsupported_optional_param_error(e)
                ):
                    for k in _OPTIONAL_REQUEST_KEYS:
                        kwargs.pop(k, None)
                    stripped_optional = True
                    return await acompletion(**kwargs)
                if attempt == max_retries - 1:
                    raise
                error_str = str(e).lower()
                # Retry on transient errors: rate limits, timeouts, server errors
                if any(kw in error_str for kw in ("429", "rate", "timeout", "500", "502", "503")):
                    wait = 2**attempt
                    await asyncio.sleep(wait)
                else:
                    raise

    async def chat_stream(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
    ) -> AsyncIterator[str]:
        """Stream chat completion."""
        model_name = self.get_model_name()

        kwargs = {
            "model": model_name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }

        if tools:
            kwargs["tools"] = tools

        response = await acompletion(**kwargs)

        async for chunk in response:
            if chunk.choices and chunk.choices[0].delta:
                # Detect tool calls and raise error instead of silently dropping
                if (
                    hasattr(chunk.choices[0].delta, "tool_calls")
                    and chunk.choices[0].delta.tool_calls
                ):
                    raise ValueError(
                        "chat_stream() does not support tool calls. "
                        "Use chat_stream_with_tools() instead."
                    )
                if chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content

    async def chat_stream_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        stream_callback=None,
        tool_stream_callback=None,  # New: callback for tool arguments streaming
        reasoning_callback=None,  # Optional callback for reasoning/thinking tokens
    ) -> Dict[str, Any]:
        """
        Stream chat completion with tool support.
        Streams content & reasoning tokens, captures usage, and returns final tool_calls if any.
        """
        model_name = self.get_model_name()
        cached_messages, cached_tools = apply_prompt_caching(messages, tools, self.provider)

        kwargs: Dict[str, Any] = {
            "model": model_name,
            "messages": cached_messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }

        if cached_tools:
            kwargs["tools"] = cached_tools
        if tool_choice:
            kwargs["tool_choice"] = tool_choice
        if self.provider in (ModelProvider.OPENAI, ModelProvider.DEEPSEEK, ModelProvider.CLAUDE):
            kwargs["stream_options"] = {"include_usage": True}
        kwargs.update(
            build_thinking_kwargs(
                self.provider,
                getattr(settings, "thinking_level", "auto"),
                has_custom_openai_base=bool(getattr(settings, "openai_base_url", None)),
            )
        )

        try:
            response = await acompletion(**kwargs)
        except Exception as e:
            if any(k in kwargs for k in _OPTIONAL_REQUEST_KEYS) and (
                _is_unsupported_optional_param_error(e)
                or (
                    "stream_options" in kwargs
                    and "unknown" in str(e).lower()
                    and "model_disabled" not in str(e).lower()
                )
            ):
                for k in _OPTIONAL_REQUEST_KEYS:
                    kwargs.pop(k, None)
                response = await acompletion(**kwargs)
            else:
                raise

        # Collect streamed response
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_calls_data: Dict[int, Dict[str, Any]] = {}  # index -> {id, name, arguments}
        captured_usage: Optional[Dict[str, int]] = None

        async for chunk in response:
            # 捕获尾部 usage chunk（stream_options={"include_usage": True}）
            chunk_usage = getattr(chunk, "usage", None)
            if chunk_usage:
                parsed_u = extract_usage_dict(chunk_usage)
                if parsed_u:
                    captured_usage = parsed_u

            if not getattr(chunk, "choices", None) or not chunk.choices[0].delta:
                continue
            delta = chunk.choices[0].delta

            # Stream reasoning / thinking content (DeepSeek-R1, Spark-X2.6, Claude thinking, etc.)
            reasoning_chunk = getattr(delta, "reasoning_content", None) or getattr(
                delta, "reasoning", None
            )
            if reasoning_chunk:
                reasoning_parts.append(reasoning_chunk)
                if reasoning_callback:
                    reasoning_callback(reasoning_chunk)

            # Stream content
            if delta.content:
                content_parts.append(delta.content)
                if stream_callback:
                    stream_callback(delta.content)

            # Collect tool calls (streamed incrementally)
            # Use 'index' as key since subsequent chunks have id=None
            if hasattr(delta, "tool_calls") and delta.tool_calls:
                for tc in delta.tool_calls:
                    # Get index - this is the stable identifier for streaming tool calls
                    tc_index = tc.index if hasattr(tc, "index") and tc.index is not None else 0

                    # Initialize or update tool call data
                    if tc_index not in tool_calls_data:
                        tool_calls_data[tc_index] = {"id": None, "name": "", "arguments": ""}

                    # Update id if present (first chunk)
                    if hasattr(tc, "id") and tc.id:
                        tool_calls_data[tc_index]["id"] = tc.id

                    # Update function name and arguments
                    if hasattr(tc, "function") and tc.function:
                        if hasattr(tc.function, "name") and tc.function.name:
                            tool_calls_data[tc_index]["name"] = tc.function.name
                            # Announce tool call start
                            if tool_stream_callback:
                                tool_stream_callback("name", tc.function.name)

                        if hasattr(tc.function, "arguments") and tc.function.arguments:
                            tool_calls_data[tc_index]["arguments"] += tc.function.arguments
                            # Stream each argument chunk
                            if tool_stream_callback:
                                tool_stream_callback("args", tc.function.arguments)

        # Build final response
        final_content = "".join(content_parts)
        final_reasoning = "".join(reasoning_parts)

        # Convert tool_calls_data to list format
        final_tool_calls = None
        if tool_calls_data:
            final_tool_calls = []
            for index in sorted(tool_calls_data.keys()):
                tc = tool_calls_data[index]
                if tc["name"]:  # Only include if we have a function name
                    final_tool_calls.append(
                        {
                            "id": tc["id"] or f"call_{index}",
                            "name": tc["name"],
                            "arguments": tc["arguments"],
                        }
                    )

        # Return in same format as non-streaming (+ usage / reasoning_content metadata)
        out: Dict[str, Any] = {
            "content": final_content,
            "tool_calls": final_tool_calls,
        }
        if captured_usage is not None:
            out["usage"] = captured_usage
        if final_reasoning:
            out["reasoning_content"] = final_reasoning
        return out

    def sync_chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
    ) -> Dict[str, Any]:
        """Synchronous chat completion."""
        model_name = self.get_model_name()

        kwargs = {
            "model": model_name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        if tools:
            kwargs["tools"] = tools

        return completion(**kwargs)


# Tool conversion utilities
def convert_tools_to_litellm(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Convert tool definitions to LiteLLM format."""
    litellm_tools = []

    for tool in tools:
        litellm_tool = {
            "type": "function",
            "function": {
                "name": tool.get("name", ""),
                "description": tool.get("description", ""),
                "parameters": tool.get("parameters", {}),
            },
        }
        litellm_tools.append(litellm_tool)

    return litellm_tools
