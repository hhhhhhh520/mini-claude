"""Structured logging system for Mini Claude Code.

Provides:
- StructuredLogger: JSON-formatted logging with level control
- AuditLogger: Tool call auditing
- Log rotation and file persistence
- Output sanitization for sensitive data
"""

import logging
import json
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Import sensitive patterns from safety module
from mini_claude.utils.safety import SENSITIVE_PATTERNS


class OutputSanitizer:
    """Sanitize sensitive data in log output."""

    def __init__(self):
        # Compile patterns from safety module for efficiency
        self._patterns: List[Tuple[re.Pattern, str, str]] = []
        for pattern, category, severity in SENSITIVE_PATTERNS:
            try:
                compiled = re.compile(pattern, re.IGNORECASE)
                self._patterns.append((compiled, category, severity))
            except re.error:
                pass  # Skip invalid patterns

    def sanitize(self, text: str) -> str:
        """Sanitize sensitive data in text.

        Args:
            text: The text to sanitize.

        Returns:
            Text with sensitive data replaced by **** markers.
        """
        if not text:
            return text

        result = text
        for pattern, category, _ in self._patterns:
            result = self._apply_sanitization(result, pattern, category)

        return result

    def _apply_sanitization(self, text: str, pattern: re.Pattern, category: str) -> str:
        """Apply sanitization for a specific pattern.

        Args:
            text: Text to sanitize.
            pattern: Compiled regex pattern.
            category: Category of sensitive data.

        Returns:
            Sanitized text.
        """

        def replace_match(match: re.Match) -> str:
            matched_text = match.group(0)

            if category == "api_key":
                # Preserve prefix like "sk-", "sk-proj-", "AKIA"
                return self._sanitize_api_key(matched_text)
            elif category == "token":
                # Preserve "Bearer ", "ghp_", etc.
                return self._sanitize_token(matched_text)
            elif category == "password":
                # Preserve key name, sanitize value
                return self._sanitize_key_value(matched_text)
            elif category == "connection_string":
                # Preserve protocol and host, sanitize password
                return self._sanitize_connection_string(matched_text)
            else:
                # Generic sanitization
                return "****"

        return pattern.sub(replace_match, text)

    def _sanitize_api_key(self, matched: str) -> str:
        """Sanitize API key while preserving prefix.

        Examples:
            sk-abc123 -> sk-****
            AKIAIOSFODNN7EXAMPLE -> AKIA****
        """
        # Find the prefix (sk-, sk-proj-, AKIA, etc.)
        prefix_match = re.match(
            r'^(sk-proj-|sk-|AKIA|x-api-key\s*[:=]\s*["\']?|api[_-]?key\s*=\s*["\']?)',
            matched,
            re.IGNORECASE,
        )
        if prefix_match:
            prefix = prefix_match.group(1)
            # Clean up trailing quotes/whitespace in prefix
            prefix_clean = re.sub(r'["\']$', "", prefix)
            return f"{prefix_clean}****"
        return "****"

    def _sanitize_token(self, matched: str) -> str:
        """Sanitize token while preserving type prefix.

        Examples:
            Bearer abc123 -> Bearer ****
            ghp_xxx -> ghp_****
            token=xxx -> token=****
        """
        # Handle Bearer/JWT prefix
        bearer_match = re.match(r"^(bearer\s+|jwt\s+)", matched, re.IGNORECASE)
        if bearer_match:
            return f"{bearer_match.group(1).rstrip()} ****"

        # Handle GitHub tokens (ghp_, gho_, ghr_, etc.)
        gh_match = re.match(r"^(gh[porsu]_)", matched, re.IGNORECASE)
        if gh_match:
            return f"{gh_match.group(1)}****"

        # Handle key=value format
        return self._sanitize_key_value(matched)

    def _sanitize_key_value(self, matched: str) -> str:
        """Sanitize key=value format.

        Examples:
            password=xxx -> password=****
            token: xxx -> token: ****
        """
        # Match key=value or key: value or key = value
        kv_match = re.match(r'^(\w+\s*[=:]\s*["\']?)', matched, re.IGNORECASE)
        if kv_match:
            prefix = kv_match.group(1)
            # Remove trailing quote if present
            prefix_clean = re.sub(r'["\']$', "", prefix)
            return f"{prefix_clean}****"
        return "****"

    def _sanitize_connection_string(self, matched: str) -> str:
        """Sanitize connection string password.

        Examples:
            mysql://user:pass@host -> mysql://user:****@host
            postgresql://user:pass@host/db -> postgresql://user:****@host/db
        """
        # Pattern: protocol://user:password@host
        conn_match = re.match(r"^([a-z]+://[^:]+:)([^@]+)(@.+)", matched, re.IGNORECASE)
        if conn_match:
            protocol_user = conn_match.group(1)
            host_rest = conn_match.group(3)
            return f"{protocol_user}****{host_rest}"
        return "****"

    def sanitize_json(self, text: str) -> str:
        """Sanitize sensitive data in JSON content.

        Handles both valid JSON and JSON-like strings embedded in text.

        Args:
            text: Text that may contain JSON.

        Returns:
            Text with sensitive data in JSON sanitized.
        """
        if not text:
            return text

        # First apply standard text sanitization
        result = self.sanitize(text)

        # Then try to find and sanitize JSON structures
        result = self._sanitize_json_structures(result)

        return result

    def _sanitize_json_structures(self, text: str) -> str:
        """Find and sanitize JSON structures in text.

        Args:
            text: Text potentially containing JSON.

        Returns:
            Text with JSON structures sanitized.
        """
        # Try to parse entire text as JSON
        try:
            data = json.loads(text)
            sanitized_data = self._sanitize_json_value(data)
            return json.dumps(sanitized_data, ensure_ascii=False)
        except (json.JSONDecodeError, TypeError):
            pass

        # Look for JSON objects embedded in text
        json_pattern = re.compile(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}")

        def sanitize_embedded(match: re.Match) -> str:
            try:
                data = json.loads(match.group(0))
                sanitized_data = self._sanitize_json_value(data)
                return json.dumps(sanitized_data, ensure_ascii=False)
            except (json.JSONDecodeError, TypeError):
                return match.group(0)

        return json_pattern.sub(sanitize_embedded, text)

    def _sanitize_json_value(self, value: Any) -> Any:
        """Recursively sanitize JSON values.

        Args:
            value: JSON value (dict, list, str, or primitive).

        Returns:
            Sanitized value.
        """
        if isinstance(value, dict):
            result = {}
            for k, v in value.items():
                # Check if key is sensitive
                if k.lower() in AuditLogger.SENSITIVE_KEYS:
                    result[k] = "****"
                else:
                    result[k] = self._sanitize_json_value(v)
            return result
        elif isinstance(value, list):
            return [self._sanitize_json_value(item) for item in value]
        elif isinstance(value, str):
            # Apply pattern-based sanitization to string values
            return self.sanitize(value)
        else:
            return value


# Global sanitizer instance
_sanitizer: Optional[OutputSanitizer] = None


def get_sanitizer() -> OutputSanitizer:
    """Get or create the global output sanitizer."""
    global _sanitizer
    if _sanitizer is None:
        _sanitizer = OutputSanitizer()
    return _sanitizer


def reset_sanitizer() -> None:
    """Reset the global sanitizer (for testing)."""
    global _sanitizer
    _sanitizer = None


class StructuredFormatter(logging.Formatter):
    """JSON formatter for structured logging with output sanitization."""

    def __init__(self, sanitize_output: bool = True):
        """Initialize formatter.

        Args:
            sanitize_output: Whether to sanitize sensitive data in output.
        """
        super().__init__()
        self._sanitize_output = sanitize_output
        self._sanitizer = get_sanitizer() if sanitize_output else None

    def format(self, record: logging.LogRecord) -> str:
        log_entry = {
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }

        # Add extra data if present
        if hasattr(record, "extra_data"):
            log_entry["data"] = record.extra_data

        # Add exception info if present
        if record.exc_info:
            log_entry["exception"] = self.formatException(record.exc_info)

        output = json.dumps(log_entry, ensure_ascii=False)

        # Sanitize output if enabled
        if self._sanitize_output and self._sanitizer:
            output = self._sanitizer.sanitize_json(output)

        return output


class ColoredFormatter(logging.Formatter):
    """Colored formatter for console output."""

    COLORS = {
        "DEBUG": "\033[36m",  # Cyan
        "INFO": "\033[32m",  # Green
        "WARNING": "\033[33m",  # Yellow
        "ERROR": "\033[31m",  # Red
        "CRITICAL": "\033[35m",  # Magenta
    }
    RESET = "\033[0m"

    def format(self, record: logging.LogRecord) -> str:
        color = self.COLORS.get(record.levelname, "")
        record.levelname = f"{color}{record.levelname}{self.RESET}"
        return super().format(record)


class StructuredLogger:
    """Structured logger wrapper with extra data support."""

    def __init__(self, name: str):
        self._logger = logging.getLogger(name)

    def debug(self, message: str, **kwargs) -> None:
        """Log debug message."""
        self._log(logging.DEBUG, message, **kwargs)

    def info(self, message: str, **kwargs) -> None:
        """Log info message."""
        self._log(logging.INFO, message, **kwargs)

    def warning(self, message: str, **kwargs) -> None:
        """Log warning message."""
        self._log(logging.WARNING, message, **kwargs)

    def error(self, message: str, exc_info: bool = False, **kwargs) -> None:
        """Log error message."""
        extra = {"extra_data": kwargs} if kwargs else None
        self._logger.error(message, exc_info=exc_info, extra=extra)

    def critical(self, message: str, **kwargs) -> None:
        """Log critical message."""
        self._log(logging.CRITICAL, message, **kwargs)

    def _log(self, level: int, message: str, **kwargs) -> None:
        extra = {"extra_data": kwargs} if kwargs else None
        self._logger.log(level, message, extra=extra)

    def is_debug_enabled(self) -> bool:
        """Check if debug level is enabled."""
        return self._logger.isEnabledFor(logging.DEBUG)


class AuditLogger:
    """Audit logger for tool call tracking with sensitive data sanitization."""

    # Extended sensitive keys for argument sanitization
    SENSITIVE_KEYS = {
        "password",
        "passwd",
        "pwd",
        "api_key",
        "apikey",
        "api_token",
        "token",
        "access_token",
        "refresh_token",
        "auth_token",
        "secret",
        "secret_key",
        "secret_token",
        "credential",
        "credentials",
        "private_key",
        "privatekey",
        "authorization",
        "auth",
        "session_key",
        "session_token",
        "api_secret",
        "apisecret",
        "access_key",
        "secret_access_key",
    }

    def __init__(
        self,
        log_path: str,
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 5,
        sanitize_output: bool = True,
    ):
        self._logger = logging.getLogger("audit")
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False  # Don't propagate to root logger

        # Create log directory
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)

        # Dedicated file handler with sanitized output
        handler = RotatingFileHandler(
            log_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        handler.setFormatter(StructuredFormatter(sanitize_output=sanitize_output))
        self._logger.addHandler(handler)

        # Use shared sanitizer for result sanitization
        self._sanitizer = get_sanitizer() if sanitize_output else None

    def log_tool_call(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        result: Optional[str],
        success: bool,
        duration_ms: float,
        agent_id: str = "main",
        session_id: str = "default",
    ) -> None:
        """Log a tool call for auditing."""
        # Sanitize result if sanitizer is available
        sanitized_result = result
        if self._sanitizer and result:
            sanitized_result = self._sanitizer.sanitize_json(result)

        self._logger.info(
            f"Tool call: {tool_name}",
            extra={
                "extra_data": {
                    "event": "tool_call",
                    "tool_name": tool_name,
                    "arguments": self._sanitize_args(arguments),
                    "result": self._truncate_result(sanitized_result),
                    "success": success,
                    "duration_ms": round(duration_ms, 2),
                    "agent_id": agent_id,
                    "session_id": session_id,
                }
            },
        )

    def log_agent_spawn(
        self,
        agent_id: str,
        task: str,
        model: str,
    ) -> None:
        """Log sub-agent spawn."""
        self._logger.info(
            f"Agent spawn: {agent_id}",
            extra={
                "extra_data": {
                    "event": "agent_spawn",
                    "agent_id": agent_id,
                    "task": task[:200],  # Truncate long tasks
                    "model": model,
                }
            },
        )

    def log_agent_complete(
        self,
        agent_id: str,
        success: bool,
        duration_ms: float,
        result_length: int,
    ) -> None:
        """Log sub-agent completion."""
        self._logger.info(
            f"Agent complete: {agent_id}",
            extra={
                "extra_data": {
                    "event": "agent_complete",
                    "agent_id": agent_id,
                    "success": success,
                    "duration_ms": round(duration_ms, 2),
                    "result_length": result_length,
                }
            },
        )

    def _sanitize_args(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Redact sensitive arguments recursively.

        Args:
            args: Dictionary of arguments to sanitize.

        Returns:
            Sanitized dictionary with sensitive values redacted.
        """
        return self._sanitize_dict(args)

    def _sanitize_dict(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Recursively sanitize dictionary values.

        Args:
            data: Dictionary to sanitize.

        Returns:
            Sanitized dictionary.
        """
        result = {}
        for k, v in data.items():
            # Check if key is sensitive
            if k.lower() in self.SENSITIVE_KEYS:
                result[k] = "****"
            elif isinstance(v, dict):
                # Recursively sanitize nested dictionaries
                result[k] = self._sanitize_dict(v)
            elif isinstance(v, list):
                # Sanitize list items
                result[k] = self._sanitize_list(v)
            elif isinstance(v, str):
                # Check for sensitive patterns in string values
                if self._sanitizer:
                    result[k] = self._sanitizer.sanitize(v)
                    # Truncate long strings
                    if len(result[k]) > 200:
                        result[k] = result[k][:200] + "...[truncated]"
                else:
                    # No sanitizer, just truncate
                    if len(v) > 200:
                        result[k] = v[:200] + "...[truncated]"
                    else:
                        result[k] = v
            else:
                result[k] = v
        return result

    def _sanitize_list(self, data: List[Any]) -> List[Any]:
        """Recursively sanitize list items.

        Args:
            data: List to sanitize.

        Returns:
            Sanitized list.
        """
        result = []
        for item in data:
            if isinstance(item, dict):
                result.append(self._sanitize_dict(item))
            elif isinstance(item, list):
                result.append(self._sanitize_list(item))
            elif isinstance(item, str) and self._sanitizer:
                result.append(self._sanitizer.sanitize(item))
            else:
                result.append(item)
        return result

    def _truncate_result(self, result: Optional[str]) -> Optional[str]:
        """Truncate result for logging."""
        if result is None:
            return None
        if len(result) > 500:
            return result[:500] + "...[truncated]"
        return result


# Global logger cache
_loggers: Dict[str, StructuredLogger] = {}
_audit_logger: Optional[AuditLogger] = None
_logging_initialized: bool = False


def get_logger(name: str) -> StructuredLogger:
    """Get or create a structured logger."""
    if name not in _loggers:
        _loggers[name] = StructuredLogger(name)
    return _loggers[name]


def get_audit_logger() -> Optional[AuditLogger]:
    """Get the audit logger (may be None if not initialized)."""
    return _audit_logger


def reset_logging():
    """Reset logging state for testing."""
    global _audit_logger, _logging_initialized, _loggers

    # Clear all handlers from mini_claude logger
    root_logger = logging.getLogger("mini_claude")
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    # Clear audit logger handlers
    if _audit_logger:
        audit_logger = logging.getLogger("audit")
        for handler in audit_logger.handlers[:]:
            audit_logger.removeHandler(handler)

    _audit_logger = None
    _logging_initialized = False
    _loggers.clear()


def init_logging(
    log_level: str = "INFO",
    log_to_console: bool = True,
    log_to_file: bool = True,
    log_to_json: bool = False,
    log_file_path: str = "logs/mini_claude.log",
    log_json_path: str = "logs/mini_claude.json",
    log_audit_path: str = "logs/audit.log",
    log_max_bytes: int = 10 * 1024 * 1024,
    log_backup_count: int = 5,
    audit_enabled: bool = True,
    log_format: str = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    log_date_format: str = "%H:%M:%S",
    force: bool = False,
) -> logging.Logger:
    """Initialize the logging system.

    Args:
        log_level: Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
        log_to_console: Enable console output
        log_to_file: Enable file output
        log_to_json: Enable JSON file output
        log_file_path: Path to log file
        log_json_path: Path to JSON log file
        log_audit_path: Path to audit log file
        log_max_bytes: Max size per log file
        log_backup_count: Number of backup files
        audit_enabled: Enable audit logging
        log_format: Log format string
        log_date_format: Date format string

    Returns:
        Root logger for mini_claude
    """
    global _audit_logger, _logging_initialized

    if _logging_initialized and not force:
        return logging.getLogger("mini_claude")

    # Reset if force is True
    if force:
        reset_logging()

    # Create log directory
    if log_to_file or log_to_json or audit_enabled:
        log_dir = Path(log_file_path).parent
        log_dir.mkdir(parents=True, exist_ok=True)

    # Root logger for mini_claude
    root_logger = logging.getLogger("mini_claude")
    root_logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    root_logger.propagate = False  # Don't propagate to root logger

    # Console handler
    if log_to_console:
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setLevel(logging.DEBUG)
        console_handler.setFormatter(
            ColoredFormatter(
                fmt=log_format,
                datefmt=log_date_format,
            )
        )
        root_logger.addHandler(console_handler)

    # File handler (human-readable)
    if log_to_file:
        file_handler = RotatingFileHandler(
            log_file_path,
            maxBytes=log_max_bytes,
            backupCount=log_backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            logging.Formatter(
                fmt=log_format,
                datefmt=log_date_format,
            )
        )
        root_logger.addHandler(file_handler)

    # JSON file handler (machine-readable)
    if log_to_json:
        json_handler = RotatingFileHandler(
            log_json_path,
            maxBytes=log_max_bytes,
            backupCount=log_backup_count,
            encoding="utf-8",
        )
        json_handler.setLevel(logging.DEBUG)
        json_handler.setFormatter(StructuredFormatter())
        root_logger.addHandler(json_handler)

    # Audit logger
    if audit_enabled:
        _audit_logger = AuditLogger(
            log_path=log_audit_path,
            max_bytes=log_max_bytes,
            backup_count=log_backup_count,
        )

    _logging_initialized = True
    return root_logger


def init_logging_from_settings() -> logging.Logger:
    """Initialize logging from settings."""
    try:
        from ..config.settings import settings

        return init_logging(
            log_level=getattr(settings, "log_level", "INFO"),
            log_to_console=getattr(settings, "log_to_console", True),
            log_to_file=getattr(settings, "log_to_file", True),
            log_to_json=getattr(settings, "log_to_json", False),
            log_file_path=getattr(settings, "log_file_path", "logs/mini_claude.log"),
            log_json_path=getattr(settings, "log_json_path", "logs/mini_claude.json"),
            log_audit_path=getattr(settings, "log_audit_path", "logs/audit.log"),
            log_max_bytes=getattr(settings, "log_max_bytes", 10 * 1024 * 1024),
            log_backup_count=getattr(settings, "log_backup_count", 5),
            audit_enabled=getattr(settings, "audit_enabled", True),
        )
    except ImportError:
        # Fallback if settings not available
        return init_logging()


# Convenience function for backward compatibility
def safe_print(msg: str) -> None:
    """Backward-compatible safe_print that uses logging.

    Parses old format: "[DEBUG] function: message"
    """
    logger = get_logger("mini_claude.legacy")

    if msg.startswith("[DEBUG]"):
        logger.debug(msg[7:].strip())
    elif msg.startswith("[WARN]"):
        logger.warning(msg[6:].strip())
    elif msg.startswith("[ERROR]"):
        logger.error(msg[7:].strip())
    elif msg.startswith("[INFO]"):
        logger.info(msg[6:].strip())
    else:
        logger.info(msg)
