"""Lightweight local health check and model error classification."""

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

import psutil

from mini_claude.config.settings import settings
from mini_claude.tools import tool_registry


class HealthStatus(str, Enum):
    """Health status levels."""

    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    DEGRADED = "degraded"


@dataclass
class ServiceHealth:
    """Service health information."""

    status: HealthStatus
    uptime_seconds: float
    memory_usage_mb: float
    version: str = "1.0.0"
    cpu_percent: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "uptime_seconds": round(self.uptime_seconds, 2),
            "uptime_human": self._format_uptime(self.uptime_seconds),
            "memory_usage_mb": round(self.memory_usage_mb, 2),
            "version": self.version,
            "cpu_percent": round(self.cpu_percent, 1),
        }

    @staticmethod
    def _format_uptime(seconds: float) -> str:
        hours, remainder = divmod(int(seconds), 3600)
        minutes, secs = divmod(remainder, 60)
        if hours > 0:
            return f"{hours}h {minutes}m {secs}s"
        elif minutes > 0:
            return f"{minutes}m {secs}s"
        return f"{secs}s"


@dataclass
class ModelHealth:
    """Model (LLM) health information."""

    status: HealthStatus
    model_name: str
    provider: str
    last_check_time: float
    response_time_ms: Optional[float] = None
    error_message: Optional[str] = None

    def action_hint(self) -> str:
        """把模型失败翻译成中文下一步，区分'装坏了'与'钥匙/余额问题'。"""
        return classify_model_error(self.error_message)

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "status": self.status.value,
            "model_name": self.model_name,
            "provider": self.provider,
            "last_check_time": datetime.fromtimestamp(self.last_check_time).isoformat(),
        }
        if self.response_time_ms is not None:
            data["response_time_ms"] = round(self.response_time_ms, 2)
        if self.error_message:
            data["error_message"] = self.error_message
            hint = self.action_hint()
            if hint:
                data["action_hint"] = hint
        return data


def classify_model_error(error_message: Optional[str]) -> str:
    """模型错误分类器（纯函数，无网络，可单元测试）。"""
    if not error_message:
        return ""
    msg = error_message.lower()
    if "insufficient balance" in msg or "insufficient_quota" in msg or "billing" in msg:
        return "模型欠费/额度用尽：本地安装正常。去服务商后台充值或换 key，再跑 mini-claude doctor 验证。"
    if (
        "invalid api key" in msg
        or "incorrect api key" in msg
        or "unauthorized" in msg
        or "401" in msg
    ):
        return "Key 无效/未授权：检查 .env 里 OPENAI_API_KEY/ANTHROPIC_API_KEY 是否填对、是否多了空格换行。"
    if "rate limit" in msg or "429" in msg or "too many requests" in msg:
        return "被限流：等一分钟再试，或降低并发/换模型。"
    if "timeout" in msg or "timed out" in msg or "connection" in msg or "network" in msg:
        return "网络/连接问题：检查代理与 OPENAI_BASE_URL 能否直连，先 ping 通再跑。"
    if (
        "model_not_found" in msg
        or "model_disabled" in msg
        or "does not exist" in msg
        or "404" in msg
    ):
        return "模型名不存在或已关闭：检查 DEFAULT_MODEL 是否拼对，或用 /model 切换可用模型。"
    return "模型调用失败：跑 mini-claude doctor 看钥匙与网络，再用 --debug 看完整堆栈。"


@dataclass
class ToolHealth:
    """Tool registry health information."""

    status: HealthStatus
    total_tools: int
    available_tools: int
    tool_names: List[str] = field(default_factory=list)
    unavailable_tools: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "total_tools": self.total_tools,
            "available_tools": self.available_tools,
            "tool_names": self.tool_names,
            "unavailable_tools": self.unavailable_tools,
        }


@dataclass
class HealthReport:
    """Complete health report."""

    service: ServiceHealth
    model: ModelHealth
    tools: ToolHealth
    timestamp: float

    def overall_status(self) -> HealthStatus:
        """Priority: UNHEALTHY > DEGRADED > HEALTHY."""
        if any(
            h == HealthStatus.UNHEALTHY
            for h in [self.service.status, self.model.status, self.tools.status]
        ):
            return HealthStatus.UNHEALTHY
        if any(
            h == HealthStatus.DEGRADED
            for h in [self.service.status, self.model.status, self.tools.status]
        ):
            return HealthStatus.DEGRADED
        return HealthStatus.HEALTHY

    def to_dict(self) -> Dict[str, Any]:
        return {
            "overall_status": self.overall_status().value,
            "service": self.service.to_dict(),
            "model": self.model.to_dict(),
            "tools": self.tools.to_dict(),
            "timestamp": datetime.fromtimestamp(self.timestamp).isoformat(),
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


class HealthChecker:
    """Local CLI health checker (service, model connectivity, registered tools)."""

    def __init__(self, version: str = "1.0.0", model_name: Optional[str] = None):
        self.version = version
        self.model_name = model_name or settings.default_model
        self.start_time = time.time()
        self._model_health_cache: Optional[ModelHealth] = None
        self._model_health_cache_time: float = 0
        self._MODEL_HEALTH_CACHE_TTL: float = 60

    def get_uptime(self) -> float:
        return time.time() - self.start_time

    def get_memory_usage(self) -> float:
        process = psutil.Process(os.getpid())
        return process.memory_info().rss / (1024 * 1024)

    def get_cpu_percent(self) -> float:
        process = psutil.Process(os.getpid())
        return process.cpu_percent(interval=0.1)

    def check_service_health(self) -> ServiceHealth:
        memory_mb = self.get_memory_usage()
        cpu_percent = self.get_cpu_percent()
        uptime = self.get_uptime()
        status = (
            HealthStatus.DEGRADED
            if (memory_mb > 1024 or cpu_percent > 90)
            else HealthStatus.HEALTHY
        )
        return ServiceHealth(
            status=status,
            uptime_seconds=uptime,
            memory_usage_mb=memory_mb,
            version=self.version,
            cpu_percent=cpu_percent,
        )

    async def check_model_health(self) -> ModelHealth:
        now = time.time()
        if (
            self._model_health_cache
            and (now - self._model_health_cache_time) < self._MODEL_HEALTH_CACHE_TTL
        ):
            return self._model_health_cache

        from mini_claude.llm.provider import LLMProvider

        provider = settings.get_model_provider(self.model_name)
        try:
            llm = LLMProvider(self.model_name)
            start_time = time.time()
            response = await llm.chat(
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=10,
                temperature=0.1,
            )
            response_time_ms = (time.time() - start_time) * 1000
            if response and response.choices:
                result = ModelHealth(
                    status=HealthStatus.HEALTHY,
                    model_name=self.model_name,
                    provider=provider.value,
                    response_time_ms=response_time_ms,
                    last_check_time=time.time(),
                )
            else:
                result = ModelHealth(
                    status=HealthStatus.UNHEALTHY,
                    model_name=self.model_name,
                    provider=provider.value,
                    error_message="Empty response from model",
                    last_check_time=time.time(),
                )
        except Exception as e:
            error_msg = str(e)
            if len(error_msg) > 200:
                error_msg = error_msg[:200] + "..."
            result = ModelHealth(
                status=HealthStatus.UNHEALTHY,
                model_name=self.model_name,
                provider=provider.value,
                error_message=error_msg,
                last_check_time=time.time(),
            )

        self._model_health_cache = result
        self._model_health_cache_time = time.time()
        return result

    def check_tools_health(self) -> ToolHealth:
        tool_names = tool_registry.list_tools()
        total = len(tool_names)
        available = sum(
            1
            for name in tool_names
            if (tool := tool_registry.get(name))
            and hasattr(tool, "execute")
            and callable(getattr(tool, "execute", None))
        )
        if total == 0:
            status = HealthStatus.HEALTHY
        elif available < total:
            status = HealthStatus.DEGRADED
        else:
            status = HealthStatus.HEALTHY
        return ToolHealth(
            status=status,
            total_tools=total,
            available_tools=available,
            tool_names=tool_names,
            unavailable_tools=[],
        )

    async def check_liveness(self) -> HealthReport:
        """Fast local check without calling the LLM."""
        service_health, tools_health = await asyncio.gather(
            asyncio.to_thread(self.check_service_health),
            asyncio.to_thread(self.check_tools_health),
        )
        model_health = ModelHealth(
            status=HealthStatus.HEALTHY,
            model_name=self.model_name,
            provider="N/A",
            last_check_time=time.time(),
        )
        return HealthReport(
            service=service_health,
            model=model_health,
            tools=tools_health,
            timestamp=time.time(),
        )

    async def check_health(self) -> HealthReport:
        service_health, model_health, tools_health = await asyncio.gather(
            asyncio.to_thread(self.check_service_health),
            self.check_model_health(),
            asyncio.to_thread(self.check_tools_health),
        )
        return HealthReport(
            service=service_health,
            model=model_health,
            tools=tools_health,
            timestamp=time.time(),
        )


_health_checker: Optional[HealthChecker] = None


def get_health_checker() -> HealthChecker:
    global _health_checker
    if _health_checker is None:
        _health_checker = HealthChecker()
    return _health_checker


def reset_health_checker() -> None:
    global _health_checker
    _health_checker = None


async def check_health() -> HealthReport:
    return await get_health_checker().check_health()
