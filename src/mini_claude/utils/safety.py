"""Safety utilities for tool execution."""

import os
import re
import shlex
import time
import unicodedata
import threading
from pathlib import Path
from typing import Tuple, Set, Dict, List, Any, Optional, TypedDict
from collections import defaultdict
from dataclasses import dataclass, field

from mini_claude.config.settings import settings


# Approved paths cache (persists during session)
_approved_paths: Set[str] = set()

# Paths pending confirmation (for async confirmation flow)
_pending_confirmations: dict = {}


# Dangerous command patterns
DANGEROUS_PATTERNS = [
    r"rm\s+-rf",
    r"rm\s+-r\s+-f",
    r"rm\s+-f\s+-r",
    r"rm\s+/",
    r"dd\s+if=",
    r"chmod\s+777",
    r"chmod\s+-R\s+777",  # 全系统权限开放
    r"chown\s+-R",  # 批量修改所有权
    r">\s*/dev/sd",
    r">\s*/dev/hd",
    r">\s*/etc/",  # 系统配置覆盖
    r"mkfs",
    r":\(\)\{\s*:\|:&\s*\};:",  # Fork bomb
    r"curl.*\|\s*bash",
    r"curl.*\|\s*sh",
    r"wget.*\|\s*bash",
    r"wget.*\|\s*sh",
    r"eval[\s(]+",
    r"exec[\s(]+",
    r"sudo\s+",
    r"su\s+",
    r"shutdown",
    r"reboot",
    r"init\s+[06]",
    r"systemctl\s+stop",
    r"systemctl\s+disable",
    r"service\s+\w+\s+stop",
    r"kill\s+-9\s+1",
    r"killall",
    # Windows specific
    r"format\s+",
    r"diskpart",
    r"bcdedit",
    r"reg\s+delete",
    r"reg\s+add",
    r"powershell.*-enc",
    r"powershell.*-e\s",
    r"cmd\s+/c\s+del",
    r"cmd\s+/c\s+format",
]

# Python modules blocked from `python -m` execution
BLOCKED_PYTHON_MODULES = {
    "subprocess",  # can execute arbitrary system commands
    "os",  # system-level operations
    "sys",  # runtime manipulation
    "ctypes",  # FFI to native code
    "runpy",  # can execute arbitrary modules
    "http.server",  # serves files over HTTP, exposes workspace
    "webbrowser",  # opens browser, potential phishing
    "telnetlib",  # network connections
    "ftplib",  # FTP connections
}

# Commands that require user confirmation even if not dangerous
CONFIRMATION_REQUIRED_PATTERNS = [
    r"git\s+push",
    r"git\s+reset\s+--hard",
    r"git\s+clean\s+-fd",
    r"npm\s+publish",
    r"pip3?\s+uninstall",
    # ISSUE-019：pip install 是供应链敞口（任意包名），与 uninstall 同级处理；
    # -r/-e 是同等安装通道；python -m pip ... 同样命中（字符串含 "pip install"）。
    r"pip3?\s+install",
    r"pip3?\s+-[re]\b",
    r"conda\s+remove",
    r"docker\s+rm",
    r"docker\s+rmi",
    r"docker\s+system\s+prune",
]

# Protected paths that should never be accessed
PROTECTED_PATHS = [
    "/etc/passwd",
    "/etc/shadow",
    "/etc/ssh/",
    "~/.ssh",
    "~/.gnupg",
    "~/.aws",
    "~/.config/gcloud",
    "~/.bash_history",
    "~/.netrc",
    "~/.pgpass",
    # 容器与云凭证
    "~/.docker/config.json",  # Docker 凭证
    "~/.kube/config",  # Kubernetes 凭证
    "~/.npmrc",  # npm 凭证
    "~/.pypirc",  # PyPI 凭证
    # Windows 敏感目录
    "~/AppData/Roaming/Microsoft/Credentials",
    "~/AppData/Local/Microsoft/Credentials",
]

# NOTE(ISSUE-012 #7)：曾有 SHELL_CHAIN_CHARS 死常量（[";", "&&", ...]），
# 与 _check_shell_injection 实际扫描集（;, |, >, &, <, ^, (, ), 反引号+正则）
# 长期脱节且零引用，已删除。加新元字符只改扫描器本体的引号感知循环。


# =============================================================================
# COMMAND WHITELIST ARCHITECTURE
# =============================================================================


class CommandConfig(TypedDict):
    """Configuration for an allowed command."""

    allowed_flags: List[str]
    allowed_args: int  # -1 means unlimited
    flag_args: Dict[str, int]  # Maps flag to number of arguments it takes (default 0)
    risk_level: str  # "low", "medium", "high"
    description: str


# Whitelist of allowed commands with their configurations
ALLOWED_COMMANDS: Dict[str, CommandConfig] = {
    # Windows common read-only / lookup commands (matching <env> prompt guidance)
    "dir": {
        "allowed_flags": ["/b", "/s", "/a", "/o", "/w", "/p"],
        "allowed_args": -1,
        "risk_level": "low",
        "description": "List directory contents (Windows cmd)",
    },
    "findstr": {
        "allowed_flags": ["/s", "/i", "/n", "/m", "/r", "/l", "/c", "/v"],
        "allowed_args": -1,
        "risk_level": "low",
        "description": "Search text in files (Windows cmd)",
    },
    "type": {
        "allowed_flags": [],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "Display file contents (Windows cmd)",
    },
    "where": {
        "allowed_flags": ["/r", "/q", "/f", "/t"],
        "allowed_args": -1,
        "risk_level": "low",
        "description": "Locate executable (Windows cmd)",
    },
    # Low-risk file operations
    "ls": {
        "allowed_flags": ["-l", "-a", "-la", "-lh", "-R", "-S", "-t"],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "List directory contents",
    },
    "cat": {
        "allowed_flags": ["-n", "-b", "-s"],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "Display file contents",
    },
    "head": {
        "allowed_flags": ["-n", "-c"],
        "allowed_args": 1,
        "flag_args": {"-n": 1, "-c": 1},  # -n and -c take 1 argument
        "risk_level": "low",
        "description": "Display first lines of file",
    },
    "tail": {
        "allowed_flags": ["-n", "-c", "-f"],
        "allowed_args": 1,
        "flag_args": {"-n": 1, "-c": 1},  # -n and -c take 1 argument, -f takes 0
        "risk_level": "low",
        "description": "Display last lines of file",
    },
    "grep": {
        "allowed_flags": ["-i", "-r", "-n", "-l", "-v", "-c", "-w", "-E"],
        "allowed_args": 2,
        "risk_level": "low",
        "description": "Search text patterns",
    },
    "find": {
        "allowed_flags": ["-name", "-type", "-size", "-mtime"],
        "allowed_args": -1,  # Complex command, allow multiple args
        "risk_level": "low",
        "description": "Search for files",
    },
    "wc": {
        "allowed_flags": ["-l", "-w", "-c", "-m"],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "Count lines, words, bytes",
    },
    "sort": {
        "allowed_flags": ["-n", "-r", "-u", "-k", "-t"],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "Sort lines",
    },
    "uniq": {
        "allowed_flags": ["-c", "-d", "-u"],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "Filter duplicate lines",
    },
    "echo": {
        "allowed_flags": ["-n", "-e"],
        "allowed_args": -1,
        "risk_level": "low",
        "description": "Display text",
    },
    "export": {
        # 收敛批次④A：env 会话持久化的前提。export 本身无文件系统副作用；
        # 只有显式 export 的变量会被会话记住（脚本内的 export 不可见）
        "allowed_flags": [],
        "allowed_args": 16,
        "risk_level": "low",
        "description": "Persist environment variables for the session",
    },
    "set": {
        # Windows cmd 的 set X=Y（env 持久化）；与链式注入检查并存
        "allowed_flags": ["/a", "/p"],
        "allowed_args": 4,
        "risk_level": "low",
        "description": "Set environment variable (Windows cmd)",
    },
    "printenv": {
        # env 持久化的验证/读取路径（无 $ 语法——注入检查拦裸 $VAR，
        # 放宽与否见 PLAN 待议项；printenv 只读零副作用）
        "allowed_flags": [],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "Print an environment variable",
    },
    "pwd": {
        "allowed_flags": [],
        "allowed_args": 0,
        "risk_level": "low",
        "description": "Print working directory",
    },
    "cd": {
        # 收敛批次③D：cwd 会话持久化的前提。cd 本身无文件系统副作用；
        # 链式使用（cd x && y）仍被 shell 注入检查拦截——模型应单发
        # `cd <dir>`，后续调用经会话 cwd 前缀在新目录起跑。
        # allowed_args=2：cmd 的 `/d` 不以 "-" 开头会被 shlex 归入位置参数
        "allowed_flags": ["-L", "-P"],
        "allowed_args": 2,
        "risk_level": "low",
        "description": "Change session working directory (persists across calls)",
    },
    "which": {
        "allowed_flags": ["-a"],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "Locate command",
    },
    "tree": {
        "allowed_flags": ["-L", "-a", "-d", "-I"],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "Display directory tree",
    },
    # Medium-risk file operations
    "mkdir": {
        "allowed_flags": ["-p", "-v"],
        "allowed_args": 1,
        "risk_level": "medium",
        "description": "Create directory",
    },
    "touch": {
        "allowed_flags": ["-a", "-m", "-d"],
        "allowed_args": 1,
        "risk_level": "medium",
        "description": "Create or update file timestamp",
    },
    "cp": {
        "allowed_flags": ["-r", "-p", "-v", "-i"],
        "allowed_args": 2,
        "risk_level": "medium",
        "description": "Copy files",
    },
    "mv": {
        "allowed_flags": ["-v", "-i", "-n"],
        "allowed_args": 2,
        "risk_level": "medium",
        "description": "Move/rename files",
    },
    "rm": {
        "allowed_flags": ["-r", "-f", "-i", "-v"],  # -rf allowed but with path restrictions
        "allowed_args": 1,
        "risk_level": "high",
        "description": "Remove files (restricted paths)",
    },
    "chmod": {
        "allowed_flags": ["-R", "-v"],
        "allowed_args": 2,  # mode and file
        "risk_level": "medium",
        "description": "Change file permissions",
    },
    # Development tools
    "python": {
        "allowed_flags": ["-m", "-V", "--version", "-u"],
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Python interpreter",
    },
    "python3": {
        "allowed_flags": ["-m", "-V", "--version", "-u"],
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Python 3 interpreter",
    },
    "pip": {
        "allowed_flags": [
            "install",
            "uninstall",
            "list",
            "show",
            "freeze",
            "-r",
            "-e",
            "--upgrade",
        ],
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Python package manager",
    },
    "pip3": {
        "allowed_flags": [
            "install",
            "uninstall",
            "list",
            "show",
            "freeze",
            "-r",
            "-e",
            "--upgrade",
        ],
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Python 3 package manager",
    },
    "node": {
        "allowed_flags": ["-v", "--version"],
        "allowed_args": 1,
        "risk_level": "medium",
        "description": "Node.js runtime",
    },
    "npm": {
        "allowed_flags": ["install", "run", "build", "test", "start", "list", "-g", "--save-dev"],
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Node package manager",
    },
    "npx": {
        "allowed_flags": ["-y", "--yes"],
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Execute npm package binaries",
    },
    # Test / lint / build development tools
    "pytest": {
        "allowed_flags": [
            "-q",
            "-v",
            "-vv",
            "-s",
            "-x",
            "-k",
            "-m",
            "--tb",
            "--maxfail",
            "--collect-only",
            "--lf",
            "--ff",
            "--no-header",
            "-r",
            "--cov",
            "--cov-report",
            "--basetemp",
            "--version",
        ],
        "flag_args": {"-k": 1, "-m": 1, "--tb": 1, "--maxfail": 1, "-r": 1, "--basetemp": 1},
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Run Python pytest test suite",
    },
    "ruff": {
        "allowed_flags": [
            "check",
            "format",
            "--check",
            "--diff",
            "--fix",
            "--select",
            "--ignore",
            "--quiet",
            "-q",
            "--statistics",
            "--version",
        ],
        "flag_args": {"--select": 1, "--ignore": 1},
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Python linter and formatter",
    },
    "mypy": {
        "allowed_flags": ["--strict", "--ignore-missing-imports", "--version", "-p", "-m"],
        "flag_args": {"-p": 1, "-m": 1},
        "allowed_args": -1,
        "risk_level": "low",
        "description": "Python static type checker",
    },
    "black": {
        "allowed_flags": ["--check", "--diff", "--line-length", "-q", "--version"],
        "flag_args": {"--line-length": 1},
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Python code formatter",
    },
    "flake8": {
        "allowed_flags": ["--max-line-length", "--statistics", "--count", "--version"],
        "flag_args": {"--max-line-length": 1},
        "allowed_args": -1,
        "risk_level": "low",
        "description": "Python style linter",
    },
    "rg": {
        "allowed_flags": [
            "-i",
            "-n",
            "-l",
            "-c",
            "-w",
            "-v",
            "-F",
            "-g",
            "-t",
            "-A",
            "-B",
            "-C",
            "--files",
            "--hidden",
            "--version",
        ],
        "flag_args": {"-g": 1, "-t": 1, "-A": 1, "-B": 1, "-C": 1},
        "allowed_args": -1,
        "risk_level": "low",
        "description": "Ripgrep fast code search",
    },
    "uv": {
        "allowed_flags": ["--version", "-V", "pip", "run", "sync", "venv", "tree"],
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Python package & project tool",
    },
    "go": {
        "allowed_flags": ["test", "build", "vet", "fmt", "version", "env", "list", "-v", "-run"],
        "flag_args": {"-run": 1},
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Go toolchain",
    },
    "cargo": {
        "allowed_flags": ["test", "build", "check", "clippy", "fmt", "--version", "-V", "-q", "-v"],
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Rust Cargo toolchain",
    },
    # Version control
    "git": {
        "allowed_flags": [
            "status",
            "log",
            "diff",
            "branch",
            "checkout",
            "add",
            "commit",
            "push",
            "pull",
            "clone",
            "fetch",
            "merge",
            "rebase",
            "stash",
            "reset",
            "restore",
            "switch",
            "show",
            "tag",
            "rev-parse",
            "ls-files",
            "grep",
            "blame",
            "describe",
            "remote",
            "-m",
            "-a",
            "-d",
            "-n",
            "-C",
            "-s",
            "-b",
            "-v",
            "--short",
            "--stat",
            "--name-only",
            "--name-status",
            "--no-pager",
            "--cached",
            "--porcelain",
            "--abbrev-ref",
            "--oneline",
            "--graph",
            "--all",
            "-p",
            "--staged",
            "--version",
        ],
        "flag_args": {"-n": 1, "-C": 1, "-m": 1},
        "allowed_args": -1,
        "risk_level": "medium",
        "description": "Git version control",
    },
    # System utilities (read-only)
    "date": {
        "allowed_flags": ["-u", "+%Y-%m-%d"],
        "allowed_args": 0,
        "risk_level": "low",
        "description": "Display current date",
    },
    "whoami": {
        "allowed_flags": [],
        "allowed_args": 0,
        "risk_level": "low",
        "description": "Display current user",
    },
    "uname": {
        "allowed_flags": ["-a", "-r", "-m"],
        "allowed_args": 0,
        "risk_level": "low",
        "description": "System information",
    },
    "df": {
        "allowed_flags": ["-h", "-H", "-T"],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "Disk space usage",
    },
    "du": {
        "allowed_flags": ["-h", "-s", "-a", "-d"],
        "allowed_args": 1,
        "risk_level": "low",
        "description": "Directory space usage",
    },
}

# Forbidden path patterns for rm command
RM_FORBIDDEN_PATHS = [
    "/",  # Root (only root itself, not subdirectories)
    "/etc",  # System config
    "/usr",  # System programs
    "/var",  # Variable data
    "/root",  # Root home
]

# Shell injection patterns (for _check_shell_injection)
SHELL_INJECTION_PATTERNS = [
    r"\$\([^)]*\)",  # Command substitution $(...)
    r"`[^`]*`",  # Backtick command substitution
    r"\$\{[^}]*\}",  # Variable expansion ${...}
    r"\$[A-Za-z_][A-Za-z0-9_]*",  # Environment variable $VAR
    r"\\x[0-9a-fA-F]{2}",  # Hex escape \\xNN
    r"\\u[0-9a-fA-F]{4}",  # Unicode escape \\uNNNN
    r"\\[0-7]{1,3}",  # Octal escape \\NNN
    r"%[0-9a-fA-F]{2}",  # URL encoding %NN
]

# 敏感路径守卫（2026-10-02 拍板）：路径沙箱只约束文件工具，命令通道可读
# 沙箱外文件（实测模型改道命令通道读到了沙箱外源码）——按"硬拒核心资产"
# 收口：密钥/凭据类路径出现在命令文本中即拒绝。.env 的 example/sample/
# template/dist 模板变体放行（无密钥，属合法读写）。检查在白名单之前，
# RunCommandTool 与 RunBackgroundTool 共用 validate_command 单点生效。
SENSITIVE_PATH_PATTERNS = [
    r"\.env(?!\.(?:example|sample|template|dist))\b",  # .env 及 .env.local 等派生（模板变体除外）
    r"\.ssh\b",
    r"\bid_rsa\b",
    r"\bid_ed25519\b",
    r"mcp-auth",  # MCP OAuth token 落盘目录
    r"\.pem\b",
    r"\bcredentials\b",  # .git-credentials / aws credentials 等
]


def _normalize_command(command: str) -> str:
    """Normalize command string to prevent Unicode bypass.

    Applies NFC normalization and removes null bytes.

    Args:
        command: Raw command string

    Returns:
        Normalized command string
    """
    # Remove null bytes
    command = command.replace("\x00", "")

    # Apply Unicode NFC normalization (combines composed characters)
    command = unicodedata.normalize("NFC", command)

    # Strip leading/trailing whitespace
    command = command.strip()

    return command


def _check_shell_injection(command: str) -> Tuple[bool, str]:
    """Check for shell injection patterns.

    Detects various shell injection techniques:
    - Command substitution: $(cmd) or `cmd`
    - Variable expansion: $VAR or ${VAR}
    - Escape sequences: \\x00, \\u0000, \\000 (but not Windows paths)
    - URL encoding: %00

    Args:
        command: Command string to check

    Returns:
        Tuple of (is_safe, reason)
    """
    # Check for newlines (command injection via multiline)
    if "\n" in command or "\r" in command:
        return False, "Newline character detected - potential command injection"

    # Check for semicolon (command chaining)
    if ";" in command:
        return False, "Semicolon detected - potential command chaining"

    # Check each injection pattern
    for pattern in SHELL_INJECTION_PATTERNS:
        match = re.search(pattern, command)
        if match:
            matched_text = match.group()
            # Skip false positives for Windows paths
            # On Windows, backslashes are path separators, not escape sequences
            # A true escape sequence would be like \x00, , \177
            # Windows paths look like C:\Users\... or just \Users\...
            if "\\" in matched_text:
                # Check if this looks like an escape sequence (hex, unicode, or octal)
                # Real escape sequences: \xNN, \uNNNN, \NNN (where N is digit for octal)
                # Windows paths: \Users, \Windows, etc. (letters, not digits after \)
                if re.match(r"\\[xu][0-9a-fA-F]", matched_text):
                    # This is a hex or unicode escape - potential danger
                    return False, f"Shell injection pattern detected: {matched_text}"
                elif re.match(r"\\[0-7]{3}$", matched_text):
                    # This is a 3-digit octal escape like \177
                    return False, f"Shell injection pattern detected: {matched_text}"
                # Otherwise it's likely a Windows path, skip this match
                continue
            return False, f"Shell injection pattern detected: {matched_text}"

    # Check for backticks
    if "`" in command:
        return False, "Backtick detected - potential command substitution"

    # Check for shell metacharacters outside quotes
    # Walk through the command tracking quote state
    in_single_quote = False
    in_double_quote = False
    i = 0
    while i < len(command):
        ch = command[i]
        if ch == "'" and not in_double_quote:
            in_single_quote = not in_single_quote
        elif ch == '"' and not in_single_quote:
            in_double_quote = not in_double_quote
        elif not in_single_quote and not in_double_quote:
            if ch == "|":
                return False, "Pipe operator detected - potential command chaining"
            if ch == ">":
                if i + 1 < len(command) and command[i + 1] == ">":
                    return False, "Append redirection detected - potential file modification"
                return False, "Output redirection detected - potential file overwrite"
            if ch == "&":
                # 覆盖 &&、&| 与裸 &。裸 & 是 cmd.exe / POSIX 的命令分隔/后台符，
                # 放行即任意命令执行。
                return False, "Background/separator operator detected - potential command chaining"
            if ch == "<":
                return False, "Input redirection detected - potential file read"
            if ch == "^":
                return False, "Escape character detected - potential command obfuscation"
            if ch in ("(", ")"):
                return False, "Subshell/grouping detected - potential command injection"
        i += 1

    return True, "OK"


def _validate_rm_path(path: str) -> Tuple[bool, str]:
    """Validate path for rm command to prevent dangerous deletions.

    Blocks deletion of critical system paths.

    Args:
        path: Path argument for rm command

    Returns:
        Tuple of (is_safe, reason)
    """
    import os.path

    # Special check for ~ (home directory) - block exact ~ but allow subdirectories
    if path == "~" or path.rstrip("/") == "~":
        return False, "rm: Forbidden path detected: home directory"

    # Expand user home directory
    expanded_path = os.path.expanduser(path)
    abs_path = os.path.abspath(expanded_path)

    for forbidden in RM_FORBIDDEN_PATHS:
        forbidden_expanded = os.path.expanduser(forbidden)
        forbidden_abs = os.path.abspath(forbidden_expanded)

        # Check if path matches or is under forbidden path
        if abs_path == forbidden_abs or abs_path.startswith(forbidden_abs + os.sep):
            return False, f"rm: Forbidden path detected: {path}"

    return True, "OK"


_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _validate_python_script_arg(arg: str) -> Tuple[bool, str]:
    """校验 python/python3 的 .py 脚本路径是否在允许工作区内（跨平台一致）.

    - 纯文件名（如 `python script.py`）保持放行兼容既有契约；
    - 带目录成分（/、\\、~、盘符、绝对路径）的 .py 必须经工作区边界检查；
    - POSIX 上 `os.path.isabs("C:/...")` 为 False，若误拼进 workspace_root 会绕过校验，
      因此在非 Windows 平台遇到 Windows 盘符/UNC 路径直接按工作区外拦截。
    """
    if not arg.endswith(".py"):
        return True, "OK"

    is_win_drive_or_unc = bool(_WIN_DRIVE_PATH_RE.match(arg)) or arg.startswith("\\\\")
    has_dir_or_abs = (
        "/" in arg
        or "\\" in arg
        or arg.startswith("~")
        or os.path.isabs(arg)
        or is_win_drive_or_unc
    )
    if not has_dir_or_abs:
        return True, "OK"

    if is_win_drive_or_unc and os.name != "nt":
        return False, f"Python script outside workspace: {arg}"

    if os.path.isabs(arg) or arg.startswith("~") or is_win_drive_or_unc:
        check_target = arg
    else:
        from ..tools.bash import get_session_cwd

        base_dir = get_session_cwd() or settings.workspace_root or os.getcwd()
        check_target = os.path.join(base_dir, arg)

    path_ok, path_reason = validate_path(check_target, require_confirmation=False)
    if not path_ok:
        return False, f"Python script outside workspace: {path_reason}"
    return True, "OK"


def validate_command_whitelist(command: str) -> Tuple[bool, str]:
    """Validate command against whitelist (more secure than blacklist).

    This function provides defense-in-depth alongside validate_command().
    Uses whitelist approach to only allow known-safe commands.

    Args:
        command: Command string to validate

    Returns:
        Tuple of (is_safe, reason)
    """
    # Step 1: Normalize command
    normalized = _normalize_command(command)

    # Step 2: Check for shell injection
    is_safe, reason = _check_shell_injection(normalized)
    if not is_safe:
        return False, reason

    # Step 3: Parse command safely using shlex
    try:
        parts = shlex.split(normalized)
    except ValueError as e:
        return False, f"Command parsing error: {e}"

    if not parts:
        return False, "Empty command"

    # Step 4: Extract command name (handle Windows paths)
    cmd_name = os.path.basename(parts[0])

    # Step 5: Check if command is in whitelist
    if cmd_name not in ALLOWED_COMMANDS:
        return False, f"Command not in whitelist: {cmd_name}"

    config = ALLOWED_COMMANDS[cmd_name]

    # Step 6: Validate flags and arguments
    args = parts[1:]
    positional_args = []
    flag_args_config = config.get("flag_args", {})  # Default empty dict
    i = 0

    while i < len(args):
        arg = args[i]
        # python/python3 的 `-m <module> ...` 或 `<script.py> ...` 之后的参数归属
        # 被调用模块/脚本（如 `python -m pytest -q`），不再按 python 自身 flag 误拦；
        # 但仍计入位置参数供后续模块黑名单与工作区路径校验使用。
        if cmd_name in ("python", "python3") and arg == "-m":
            if "-m" not in config["allowed_flags"]:
                return False, f"Flag not allowed for {cmd_name}: -m"
            positional_args.extend(args[i + 1 :])
            break

        if arg.startswith("-"):
            # It's a flag
            flag = arg.split("=")[0]  # Handle --flag=value

            # Handle combined short flags (e.g., -rf -> -r, -f)
            if flag.startswith("--"):
                # Long option, check as-is
                flags_to_check = [flag]
            elif len(flag) > 2:
                # Combined short flags like -rf -> split into -r, -f
                flags_to_check = ["-" + c for c in flag[1:]]
            else:
                flags_to_check = [flag]

            # Check all flags
            for f in flags_to_check:
                if f not in config["allowed_flags"]:
                    return False, f"Flag not allowed for {cmd_name}: {f}"

                # Skip flag arguments if this flag takes arguments
                num_flag_args = flag_args_config.get(f, 0)
                if num_flag_args > 0:
                    # Skip the next num_flag_args arguments (they belong to this flag)
                    i += num_flag_args
        else:
            positional_args.append(arg)
            if cmd_name in ("python", "python3") and arg.endswith(".py"):
                # 脚本之后的 flags 属于脚本自身参数
                positional_args.extend(args[i + 1 :])
                break
        i += 1

    # Step 7: Check argument count
    max_args = config["allowed_args"]
    if max_args >= 0 and len(positional_args) > max_args:
        return (
            False,
            f"Too many arguments for {cmd_name}: expected max {max_args}, got {len(positional_args)}",
        )

    # Step 7.5: Block dangerous python modules for `python -m`.
    # 匹配模块本身及其任意父包路径（"http.server" 与 "http.server.simple" 都拦）。
    # 此前 `.split(".")[0]` 把带点条目截成顶级名，导致集合里唯一带点的
    # "http.server" 永不命中。
    if cmd_name in ("python", "python3") and "-m" in args:
        module_idx = args.index("-m") + 1
        if module_idx < len(args):
            module_full = args[module_idx]
            segments = module_full.split(".")
            for depth in range(len(segments), 0, -1):
                candidate = ".".join(segments[:depth])
                if candidate in BLOCKED_PYTHON_MODULES:
                    return False, f"Blocked dangerous Python module: {module_full}"

    # Step 7.6: Python 脚本路径必须在工作区内（ISSUE-019）。
    # `python evil.py`（纯文件名）放行——旧行为与官方示例能力；
    # 带目录成分（/、\、~、绝对路径、跨平台盘符路径）的 .py 一律工作区校验，区外拒绝。
    # bash 工具无交互确认通道，validate_path 用 require_confirmation=False
    # 拿 (False, reason)，与 CONFIRMATION_REQUIRED_PATTERNS 语义对齐。
    if cmd_name in ("python", "python3"):
        for arg in positional_args:
            script_ok, script_err = _validate_python_script_arg(arg)
            if not script_ok:
                return False, script_err

    # Step 8: Special handling for rm command
    if cmd_name == "rm" and positional_args:
        for path in positional_args:
            is_safe, reason = _validate_rm_path(path)
            if not is_safe:
                return False, reason

    # Step 9: Check risk level for logging purposes
    risk = config["risk_level"]
    if risk == "high":
        # High-risk commands pass but should be logged
        pass  # Logging handled by caller

    return True, f"OK (risk_level={config['risk_level']})"


def get_command_risk_level(command: str) -> str:
    """Get the risk level of a command.

    Args:
        command: Command string

    Returns:
        Risk level string: "low", "medium", "high", or "unknown"
    """
    try:
        normalized = _normalize_command(command)
        parts = shlex.split(normalized)
        if not parts:
            return "unknown"
        cmd_name = os.path.basename(parts[0])
        if cmd_name in ALLOWED_COMMANDS:
            return ALLOWED_COMMANDS[cmd_name]["risk_level"]
    except Exception:
        pass
    return "unknown"


# Sensitive information patterns for input filtering
# Each pattern is a tuple of (regex_pattern, category, severity)
SENSITIVE_PATTERNS = [
    # API Key patterns - High severity
    (r"\bsk-[a-zA-Z0-9]{10,}", "api_key", "high"),  # OpenAI API key (at least 10 chars after sk-)
    (r"\bsk-proj-[a-zA-Z0-9]{10,}", "api_key", "high"),  # OpenAI project key
    (
        r'\bapi[_-]?key\s*=\s*["\']?[^\s"\']{4,}["\']?',
        "api_key",
        "high",
    ),  # api_key=xxx or api-key=xxx
    (r'\bx-api-key\s*[:=]\s*["\']?[^\s"\']{4,}["\']?', "api_key", "high"),  # x-api-key: xxx
    (r"\bAKIA[A-Z0-9]{16}\b", "api_key", "high"),  # AWS access key
    # Password patterns - Medium/High severity
    (r'\bpassword\s*=\s*["\']?[^\s"\']{3,}["\']?', "password", "medium"),  # password=xxx
    (r'\bpasswd\s*=\s*["\']?[^\s"\']{3,}["\']?', "password", "medium"),  # passwd=xxx
    (r'\bpwd\s*=\s*["\']?[^\s"\']{3,}["\']?', "password", "medium"),  # pwd=xxx
    # Token patterns - High severity
    (r"\bbearer\s+[a-zA-Z0-9_\-\.]{4,}", "token", "high"),  # Bearer xxx
    (r'\btoken\s*=\s*["\']?[^\s"\']{4,}["\']?', "token", "high"),  # token=xxx
    (r"\bjwt\s+[a-zA-Z0-9_\-]{20,}", "token", "high"),  # jwt xxx (longer, real JWT format)
    (r"\bghp_[a-zA-Z0-9]{36}", "token", "high"),  # GitHub personal access token
    (r"\bgho_[a-zA-Z0-9]{36}", "token", "high"),  # GitHub OAuth token
    (r"\bghr_[a-zA-Z0-9]{36}", "token", "high"),  # GitHub refresh token
    (r"\bghu_[a-zA-Z0-9]{36}", "token", "high"),  # GitHub user-to-server token
    (r"\bghs_[a-zA-Z0-9]{36}", "token", "high"),  # GitHub server-to-server token
    # Connection strings with credentials - High severity
    (r"\bmysql://[^:]+:[^@]+@[^/\s]+", "connection_string", "high"),  # mysql://user:pass@host
    (
        r"\bpostgresql://[^:]+:[^@]+@[^/\s]+",
        "connection_string",
        "high",
    ),  # postgresql://user:pass@host
    (
        r"\bmongodb(\+srv)?://[^:]+:[^@]+@[^/\s]+",
        "connection_string",
        "high",
    ),  # mongodb://user:pass@host
    (r"\bredis://[^:]*:[^@]+@[^/\s]+", "connection_string", "high"),  # redis://:pass@host
    (r"\bpostgres://[^:]+:[^@]+@[^/\s]+", "connection_string", "high"),  # postgres://user:pass@host
]


def check_sensitive_input(text: str) -> Dict[str, Any]:
    """Check input text for sensitive information patterns.

    Args:
        text: The input text to check for sensitive patterns.

    Returns:
        Dictionary with keys:
        - detected: bool - True if sensitive patterns were found
        - patterns: List[str] - List of pattern categories detected
        - severity: str - "high", "medium", "low", or "none"
        - matches: List[Dict] - Detailed match information (for logging)
    """
    if not text or not text.strip():
        return {"detected": False, "patterns": [], "severity": "none", "matches": []}

    detected_patterns: Set[str] = set()
    matches: List[Dict[str, Any]] = []
    max_severity = "none"

    severity_order = {"none": 0, "low": 1, "medium": 2, "high": 3}

    for pattern, category, severity in SENSITIVE_PATTERNS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            detected_patterns.add(category)
            matches.append(
                {
                    "category": category,
                    "severity": severity,
                    "match_start": match.start(),
                    "match_end": match.end(),
                }
            )
            if severity_order.get(severity, 0) > severity_order.get(max_severity, 0):
                max_severity = severity

    return {
        "detected": bool(detected_patterns),
        "patterns": sorted(list(detected_patterns)),
        "severity": max_severity if detected_patterns else "none",
        "matches": matches,
    }


def validate_command_v2(command: str) -> Tuple[bool, str]:
    """New command validation function using whitelist mechanism.

    This function provides enhanced security through a whitelist-based approach.
    It validates commands in multiple steps:

    1. Unicode normalization (NFC) to prevent bypass attacks
    2. Shell injection detection (command substitution, variable expansion)
    3. Whitelist validation (only known-safe commands allowed)
    4. Argument constraint checking (flags, argument count, path restrictions)

    Args:
        command: Command string to validate

    Returns:
        Tuple of (is_safe, reason)
    """
    # Delegate to validate_command_whitelist which implements all these steps
    return validate_command_whitelist(command)


def validate_command(command: str) -> Tuple[bool, str]:
    """Validate a shell command for safety.

    This function provides backward compatibility while using the new
    whitelist-based validation internally. The whitelist approach is
    more secure than the previous blacklist-only approach.

    Args:
        command: Command string to validate

    Returns:
        Tuple of (is_safe, reason)
    """
    # Empty or whitespace-only commands are safe (no-op)
    if not command or not command.strip():
        return True, "OK (empty command)"

    # Check for dangerous patterns first (highest priority)
    for pattern in DANGEROUS_PATTERNS:
        if re.search(pattern, command, re.IGNORECASE):
            return False, f"Dangerous command pattern detected: {pattern}"

    # Check for confirmation-required patterns (these should still require confirmation)
    for pattern in CONFIRMATION_REQUIRED_PATTERNS:
        if re.search(pattern, command, re.IGNORECASE):
            return False, f"Command requires user confirmation: {pattern}"

    # 敏感路径守卫（2026-10-02 拍板，见 SENSITIVE_PATH_PATTERNS 注释）：
    # 密钥/凭据类路径禁止经命令通道访问，置于白名单之前优先生效
    for pattern in SENSITIVE_PATH_PATTERNS:
        if re.search(pattern, command, re.IGNORECASE):
            return (
                False,
                "命令涉及敏感路径（.env / .ssh / mcp-auth / id_rsa / *.pem / "
                "credentials 类），已拒绝：密钥与凭据文件禁止经命令通道访问。"
                "如需读写请使用文件工具（走路径确认通道）。",
            )

    # Try whitelist validation (more secure)
    is_safe, reason = validate_command_v2(command)
    if is_safe:
        return True, reason

    # Return the whitelist validation result
    return is_safe, reason


def _split_shell_segments(command: str) -> Optional[List[str]]:
    """按引号感知拆分简单组合命令（&&, ||, |, ;）。

    若包含输出/输入重定向、子 shell 括号、转义符 ^ 或未闭合引号，返回 None。
    """
    segments: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif not in_single and not in_double:
            if ch in (">", "<", "^", "(", ")"):
                return None
            if ch == "&":
                if i + 1 < n and command[i + 1] == "&":
                    seg = "".join(buf).strip()
                    if not seg:
                        return None
                    segments.append(seg)
                    buf = []
                    i += 2
                    continue
                # 裸 &（后台/cmd分隔）不视为安全组合
                return None
            if ch == "|":
                seg = "".join(buf).strip()
                if not seg:
                    return None
                segments.append(seg)
                buf = []
                if i + 1 < n and command[i + 1] == "|":
                    i += 2
                    continue
                i += 1
                continue
            if ch == ";":
                seg = "".join(buf).strip()
                if not seg:
                    return None
                segments.append(seg)
                buf = []
                i += 1
                continue
            buf.append(ch)
        else:
            buf.append(ch)
        i += 1

    if in_single or in_double:
        return None
    tail = "".join(buf).strip()
    if not tail:
        return None
    segments.append(tail)
    return segments


def _check_segment_hard_blocks(segment: str) -> Optional[str]:
    """检查单个命令段是否命中不可放行的硬禁令（即使 bypass 模式也禁止）。"""
    try:
        parts = shlex.split(segment)
    except ValueError:
        return None
    if not parts:
        return None

    cmd_name = os.path.basename(parts[0]).lower()
    args = parts[1:]

    if cmd_name in ("python", "python3"):
        if "-c" in args:
            return f"Flag not allowed for {cmd_name}: -c"
        if "-m" in args:
            module_idx = args.index("-m") + 1
            if module_idx < len(args):
                module_full = args[module_idx]
                segs = module_full.split(".")
                for depth in range(len(segs), 0, -1):
                    if ".".join(segs[:depth]) in BLOCKED_PYTHON_MODULES:
                        return f"Blocked dangerous Python module: {module_full}"
        for arg in args:
            if arg.startswith("-"):
                continue
            script_ok, script_err = _validate_python_script_arg(arg)
            if not script_ok:
                return script_err
            break

    if cmd_name == "node":
        for flag in ("-e", "--eval", "-p", "--print"):
            if flag in args:
                return f"Flag not allowed for node: {flag}"

    if cmd_name == "find":
        for flag in ("-exec", "-execdir", "-ok", "-okdir"):
            if flag in args:
                return f"Flag not allowed for find: {flag}"

    if cmd_name == "rm":
        for arg in args:
            if not arg.startswith("-"):
                ok, reason = _validate_rm_path(arg)
                if not ok:
                    return reason

    return None


def classify_command_safety(command: str) -> Tuple[str, str]:
    """将命令分级为安全直通 / 需用户确认 / 硬禁止，供工具层与权限体系协同裁决。

    Returns:
        Tuple of (level, reason):
        - "safe": 命中安全白名单（或由安全子命令组成的 && / || / | 管道），可直接执行
        - "confirm": 非高危但不在直通白名单（含 CONFIRMATION_REQUIRED_PATTERNS、
          未知命令、重定向等），经 PermissionManager 走 ask 确认（或 allow/bypass 放行）
        - "blocked": 命中硬安全红线（高危破坏、敏感凭据路径、命令替换/混淆注入、
          python -c / node -e / find -exec / 禁用模块 / 区外脚本 / rm 禁区），
          任何权限模式均硬拒
    """
    if not command or not command.strip():
        return "safe", "OK (empty command)"

    normalized = _normalize_command(command)

    # 1. 硬禁止：高危破坏模式
    for pattern in DANGEROUS_PATTERNS:
        if re.search(pattern, normalized, re.IGNORECASE):
            return "blocked", f"Dangerous command pattern detected: {pattern}"

    # 2. 硬禁止：敏感凭据路径（.env / .ssh / *.pem / credentials 等）
    for pattern in SENSITIVE_PATH_PATTERNS:
        if re.search(pattern, normalized, re.IGNORECASE):
            return (
                "blocked",
                "命令涉及敏感路径（.env / .ssh / mcp-auth / id_rsa / *.pem / "
                "credentials 类），已拒绝：密钥与凭据文件禁止经命令通道访问。"
                "如需读写请使用文件工具（走路径确认通道）。",
            )

    # 3. 硬禁止：多行、命令替换与转义混淆
    if "\n" in normalized or "\r" in normalized:
        return "blocked", "Newline character detected - potential command injection"
    if "`" in normalized:
        return "blocked", "Backtick detected - potential command substitution"
    hard_injection_patterns = (
        r"\$\([^)]*\)",
        r"\\x[0-9a-fA-F]{2}",
        r"\\u[0-9a-fA-F]{4}",
        r"\\[0-7]{3}",
        r"%[0-9a-fA-F]{2}",
    )
    for pattern in hard_injection_patterns:
        match = re.search(pattern, normalized)
        if match:
            return "blocked", f"Shell injection pattern detected: {match.group()}"

    # 4. 逐段检查硬禁令（python -c / node -e / find -exec / 禁用模块 / 区外脚本 / rm 禁区）
    segments = _split_shell_segments(normalized)
    if segments:
        for seg in segments:
            hard_err = _check_segment_hard_blocks(seg)
            if hard_err:
                return "blocked", hard_err
    else:
        hard_err = _check_segment_hard_blocks(normalized)
        if hard_err:
            return "blocked", hard_err

    # 5. 显式需确认模式（如 pip install / git push / git reset --hard）
    for pattern in CONFIRMATION_REQUIRED_PATTERNS:
        if re.search(pattern, normalized, re.IGNORECASE):
            return "confirm", f"Command requires user confirmation: {pattern}"

    # 6. 单条命令直接命中白名单 → safe
    is_safe, reason = validate_command_v2(normalized)
    if is_safe:
        return "safe", reason

    # 7. 安全组合命令（&& / || / | / ;）：若每一段都各自通过白名单且不含危险重定向 → safe
    if segments and len(segments) > 1:
        all_ok = True
        first_err = reason
        for seg in segments:
            seg_ok, seg_reason = validate_command_v2(seg)
            if not seg_ok:
                all_ok = False
                first_err = seg_reason
                break
        if all_ok:
            return "safe", "OK (validated compound command)"
        return "confirm", first_err

    # 8. 其余非常规命令 / 重定向 / 未收录参数 → 交由权限系统确认
    return "confirm", reason


def is_path_approved(path: str) -> bool:
    """Check if a path has been approved by user."""
    path_abs = os.path.abspath(path)
    # Check if path or any parent directory is approved
    for approved in _approved_paths:
        if path_abs.startswith(approved):
            return True
    return False


def approve_path(path: str) -> None:
    """Add a path to the approved list."""
    path_abs = os.path.abspath(path)
    _approved_paths.add(path_abs)


def clear_approved_paths() -> None:
    """Clear all approved paths."""
    _approved_paths.clear()


def get_approved_paths() -> Set[str]:
    """Get all approved paths."""
    return _approved_paths.copy()


class PathConfirmationRequired(Exception):
    """Exception raised when path requires user confirmation."""

    def __init__(self, path: str, reason: str):
        self.path = path
        self.reason = reason
        super().__init__(f"Path requires confirmation: {path} - {reason}")


# ---- 多工作目录注册表（/add-dir，会话级，对标 Claude Code） ----
# 只存 resolve() 后的真实路径：比较统一走真实形态（Windows 8.3 短路径
# 先例——RUNNER~1 与 runneradmin 必须判等）。
_additional_roots: List[str] = []


def _within_roots(path_real: str, roots: List[str]) -> bool:
    """带分隔符守卫的前缀比较：根 D:\\proj 不得放行 D:\\projects。"""
    for root in roots:
        if path_real == root or path_real.startswith(root + os.sep):
            return True
    return False


def add_workspace_root(path: str) -> Tuple[bool, str]:
    """注册额外工作目录（会话级，/add-dir 命令入口）。

    必须是已存在的目录；重复注册幂等。返回 (ok, reason)。
    """
    try:
        p = Path(path).expanduser()
    except (OSError, RuntimeError, ValueError) as e:
        return False, f"路径无效：{path}（{e}）"
    if not p.exists():
        return False, f"目录不存在：{path}"
    if not p.is_dir():
        return False, f"不是目录：{path}"
    resolved = str(p.resolve())
    if resolved in _additional_roots:
        return True, "already"
    _additional_roots.append(resolved)
    return True, "OK"


def get_workspace_roots() -> List[str]:
    """当前会话的全部工作根（主 workspace 在前，额外根按注册序）。"""
    primary = str(Path(os.path.abspath(settings.workspace_root)).resolve())
    return [primary] + list(_additional_roots)


def reset_workspace_roots() -> None:
    """清空额外工作根（测试与收口用）。"""
    _additional_roots.clear()


def validate_path(
    path: str, workspace: str = None, allow_outside: bool = False, require_confirmation: bool = True
) -> Tuple[bool, str]:
    """Validate a file path is within workspace.

    多工作目录（/add-dir）：除主 workspace 外，任何已注册的额外根同样放行；
    主 workspace 的既有比较逻辑逐字节保留，额外根以 OR 并入三处检查点。

    Args:
        path: The path to validate
        workspace: The workspace root directory
        allow_outside: If True, allow paths outside workspace (for read operations)
        require_confirmation: If True, raise exception for paths needing confirmation

    Returns:
        Tuple of (is_valid, reason)
    """
    import urllib.parse

    workspace = workspace or settings.workspace_root
    workspace_abs = os.path.abspath(workspace)

    # 1. Check for URL-encoded path traversal
    try:
        decoded_path = urllib.parse.unquote(path)
        if decoded_path != path:
            # Path was URL-encoded, check the decoded version
            if ".." in decoded_path:
                return False, "URL-encoded path traversal detected"
    except Exception:
        pass

    # 2. Check for various path traversal patterns
    traversal_patterns = [
        "..",  # Basic traversal
        "../",  # Unix traversal
        "..\\",  # Windows traversal
        "%2e%2e",  # URL-encoded ..
        "%2e%2e%2f",  # URL-encoded ../
        "%2e%2e%5c",  # URL-encoded ..\
        "..%2f",  # Partial encoding
        "..%5c",  # Partial encoding Windows
    ]
    path_lower = path.lower()
    for pattern in traversal_patterns:
        if pattern in path_lower:
            return False, f"Path traversal pattern detected: {pattern}"

    # 3. Resolve the path (handles ~ home expansion and symlinks)
    try:
        # 先展开 ~ 用户目录前缀（与下方 PROTECTED_PATHS 的 expanduser 对齐，
        # 防止 workspace_root == cwd 时 ~/.ssh/id_rsa 被当成工作区内相对路径误放行）
        path_abs = os.path.abspath(os.path.expanduser(path))

        # Use pathlib.resolve() which correctly handles both symlinks and
        # Windows 8.3 short names (e.g., RUNNER~1 -> runneradmin) without
        # the false positives that os.path.realpath() can cause on Windows.
        from pathlib import Path

        path_real = str(Path(path_abs).resolve())
        workspace_real = str(Path(workspace_abs).resolve())

        # If path resolves to a different location AND is outside workspace,
        # it's a symlink pointing outside — reject it.
        # Compare resolved forms to handle Windows 8.3 short names
        # (RUNNER~1 -> runneradmin) which are NOT actual symlinks.
        if path_real != path_abs:
            if not allow_outside and not (
                path_real.startswith(workspace_real) or _within_roots(path_real, _additional_roots)
            ):
                return False, f"Symlink points outside workspace: {path} -> {path_real}"
        # If path is outside workspace but NOT a symlink, fall through to
        # the drive letter check below which may raise PathConfirmationRequired.
    except Exception as e:
        return False, f"Path resolution error: {e}"

    # 4. Check for Windows drive letter bypass (e.g., C:\, D:\)
    if os.name == "nt" or "\\" in path:
        # Normalize path separators
        normalized = path.replace("\\", "/")
        # Check for absolute Windows paths
        if re.match(r"^[a-zA-Z]:", normalized):
            drive_path = os.path.abspath(path)
            if not allow_outside and not (
                drive_path.startswith(workspace_abs)
                or _within_roots(str(Path(drive_path).resolve()), _additional_roots)
            ):
                # Check if already approved
                if is_path_approved(drive_path):
                    return True, "OK"
                # Raise confirmation exception if enabled
                if require_confirmation:
                    raise PathConfirmationRequired(
                        drive_path, f"Path is outside workspace ({workspace})"
                    )
                return False, f"Absolute Windows path outside workspace: {path}"

    # 5. Check for protected paths
    for protected in PROTECTED_PATHS:
        protected_expanded = os.path.expanduser(protected)
        protected_abs = os.path.abspath(protected_expanded)
        if path_real.startswith(protected_abs) or path_abs.startswith(protected_abs):
            return False, f"Access to protected path denied: {protected}"

    # 6. Check path is within workspace (skip if allow_outside)
    if not allow_outside and not (
        path_real.startswith(workspace_abs) or _within_roots(path_real, _additional_roots)
    ):
        # Check if already approved
        if is_path_approved(path_real):
            return True, "OK"
        # Raise confirmation exception if enabled
        if require_confirmation:
            raise PathConfirmationRequired(path_real, f"Path is outside workspace ({workspace})")
        return False, f"Path outside workspace: {path}"

    return True, "OK"


def is_binary_file(path: str) -> bool:
    """Check if a file is binary."""
    try:
        with open(path, "rb") as f:
            chunk = f.read(8192)
            return b"\x00" in chunk
    except Exception:
        return True


def get_file_size(path: str) -> int:
    """Get file size in bytes."""
    try:
        return os.path.getsize(path)
    except Exception:
        return 0


def truncate_content(content: str, max_length: int = 10000) -> str:
    """Truncate content if too long, with helpful guidance for continuation."""
    if len(content) > max_length:
        # Count lines for helpful guidance
        total_lines = content.count("\n") + 1
        truncated_lines = content[:max_length].count("\n") + 1
        remaining_lines = total_lines - truncated_lines

        return content[:max_length] + (
            f"\n\n... [truncated, {len(content) - max_length} more chars, "
            f"{remaining_lines} more lines]\n"
            f"To read the rest, use: read_file(path, start_line={truncated_lines + 1})"
        )
    return content


class SafetyChecker:
    """Safety checker for tool operations."""

    def __init__(self, workspace: str = None):
        self.workspace = workspace or settings.workspace_root

    def check_command(self, command: str) -> Tuple[bool, str]:
        """Check if a command is safe to execute."""
        return validate_command(command)

    def check_path(
        self, path: str, allow_outside: bool = False, require_confirmation: bool = True
    ) -> Tuple[bool, str]:
        """Check if a path is safe to access."""
        return validate_path(path, self.workspace, allow_outside, require_confirmation)

    def check_file_read(self, path: str, require_confirmation: bool = True) -> Tuple[bool, str]:
        """Check if a file can be safely read."""
        # Allow reading files outside workspace for read operations
        is_valid, reason = self.check_path(
            path, allow_outside=True, require_confirmation=require_confirmation
        )
        if not is_valid:
            return is_valid, reason

        if not os.path.exists(path):
            return False, f"File not found: {path}"

        if is_binary_file(path):
            return False, f"Cannot read binary file: {path}"

        size = get_file_size(path)
        if size > 1_000_000:  # 1MB limit
            return False, f"File too large ({size} bytes): {path}"

        return True, "OK"

    def check_file_write(self, path: str, require_confirmation: bool = True) -> Tuple[bool, str]:
        """Check if a file can be safely written."""
        is_valid, reason = self.check_path(path, require_confirmation=require_confirmation)
        if not is_valid:
            return is_valid, reason

        # Note: Parent directory will be created automatically by write_file
        # So we don't need to check if it exists here
        return True, "OK"

    def check_sensitive(self, text: str) -> Dict[str, Any]:
        """Check input text for sensitive information patterns.

        Args:
            text: The input text to check.

        Returns:
            Dictionary with detected, patterns, severity, and matches keys.
        """
        return check_sensitive_input(text)


# =============================================================================
# RATE LIMITING
# =============================================================================


@dataclass
class RateLimitEntry:
    """Entry for rate limit tracking."""

    count: int = 0
    window_start: float = 0.0
    timestamps: List[float] = field(default_factory=list)  # For sliding window
    tokens: float = 0.0  # For token bucket
    last_update: float = 0.0


class RateLimiter:
    """Rate limiter with multiple strategies.

    Supports three strategies:
    - fixed_window: Simple counting within fixed time windows (per minute)
    - sliding_window: More accurate counting using sliding time window
    - token_bucket: Allows burst traffic up to burst_size

    All strategies use in-memory storage with thread-safe operations.
    """

    def __init__(
        self,
        requests_per_minute: int = 60,
        strategy: str = "sliding_window",
        burst_size: int = 10,
        enabled: bool = True,
    ):
        """Initialize rate limiter.

        Args:
            requests_per_minute: Maximum requests allowed per minute
            strategy: Rate limiting strategy (fixed_window, sliding_window, token_bucket)
            burst_size: Maximum burst size for token_bucket strategy
            enabled: Whether rate limiting is enabled
        """
        self.requests_per_minute = requests_per_minute
        self.strategy = strategy
        self.burst_size = burst_size
        self.enabled = enabled

        # Thread-safe storage
        self._lock = threading.RLock()
        self._entries: Dict[str, RateLimitEntry] = defaultdict(RateLimitEntry)

        # Token bucket: tokens refill rate (tokens per second)
        self._refill_rate = requests_per_minute / 60.0

    def check_limit(self, identifier: str) -> bool:
        """Check if the identifier is within rate limits.

        Args:
            identifier: Unique identifier (e.g., user_id, ip_address, session_id)

        Returns:
            True if within limits (request allowed), False if exceeded (request denied)
        """
        if not self.enabled:
            return True

        with self._lock:
            current_time = time.time()

            if self.strategy == "fixed_window":
                return self._check_fixed_window(identifier, current_time)
            elif self.strategy == "sliding_window":
                return self._check_sliding_window(identifier, current_time)
            elif self.strategy == "token_bucket":
                return self._check_token_bucket(identifier, current_time)
            else:
                # Unknown strategy, default to allowing
                return True

    def _check_fixed_window(self, identifier: str, current_time: float) -> bool:
        """Fixed window rate limiting.

        Divides time into fixed windows (1 minute each).
        Simple but can allow 2x rate at window boundaries.
        """
        entry = self._entries[identifier]
        window_start = int(current_time / 60) * 60  # Start of current minute

        if entry.window_start != window_start:
            # New window, reset count
            entry.count = 0
            entry.window_start = window_start

        if entry.count >= self.requests_per_minute:
            return False

        entry.count += 1
        entry.last_update = current_time
        return True

    def _check_sliding_window(self, identifier: str, current_time: float) -> bool:
        """Sliding window rate limiting.

        More accurate than fixed window by tracking individual timestamps.
        Counts requests in the last 60 seconds.
        """
        entry = self._entries[identifier]

        # Remove timestamps older than 60 seconds
        cutoff = current_time - 60.0
        entry.timestamps = [ts for ts in entry.timestamps if ts > cutoff]

        if len(entry.timestamps) >= self.requests_per_minute:
            return False

        entry.timestamps.append(current_time)
        entry.last_update = current_time
        return True

    def _check_token_bucket(self, identifier: str, current_time: float) -> bool:
        """Token bucket rate limiting.

        Allows burst traffic up to burst_size.
        Tokens refill at rate of requests_per_minute / 60 per second.
        """
        entry = self._entries[identifier]

        # Initialize bucket if needed
        if entry.last_update == 0.0:
            entry.tokens = float(self.burst_size)
            entry.last_update = current_time

        # Refill tokens based on time elapsed
        elapsed = current_time - entry.last_update
        entry.tokens = min(self.burst_size, entry.tokens + elapsed * self._refill_rate)

        if entry.tokens < 1.0:
            return False

        entry.tokens -= 1.0
        entry.last_update = current_time
        return True

    def get_remaining(self, identifier: str) -> int:
        """Get remaining requests for the identifier.

        Args:
            identifier: Unique identifier

        Returns:
            Number of remaining requests in current window/bucket
        """
        if not self.enabled:
            return self.requests_per_minute  # Unlimited when disabled

        with self._lock:
            current_time = time.time()
            entry = self._entries.get(identifier)

            if entry is None:
                if self.strategy == "token_bucket":
                    return self.burst_size
                return self.requests_per_minute

            if self.strategy == "fixed_window":
                window_start = int(current_time / 60) * 60
                if entry.window_start != window_start:
                    return self.requests_per_minute
                return max(0, self.requests_per_minute - entry.count)

            elif self.strategy == "sliding_window":
                cutoff = current_time - 60.0
                active_count = len([ts for ts in entry.timestamps if ts > cutoff])
                return max(0, self.requests_per_minute - active_count)

            elif self.strategy == "token_bucket":
                # Refill and get current tokens
                elapsed = current_time - entry.last_update
                tokens = min(self.burst_size, entry.tokens + elapsed * self._refill_rate)
                return int(tokens)

            return self.requests_per_minute

    def reset(self, identifier: str) -> None:
        """Reset rate limit for the identifier.

        Args:
            identifier: Unique identifier to reset
        """
        with self._lock:
            if identifier in self._entries:
                del self._entries[identifier]

    def reset_all(self) -> None:
        """Reset all rate limit entries."""
        with self._lock:
            self._entries.clear()

    def get_retry_after(self, identifier: str) -> float:
        """Get seconds until the identifier can make another request.

        Args:
            identifier: Unique identifier

        Returns:
            Seconds to wait (0 if not rate limited)
        """
        if not self.enabled:
            return 0.0

        with self._lock:
            current_time = time.time()
            entry = self._entries.get(identifier)

            if entry is None:
                return 0.0

            if self.strategy == "fixed_window":
                # Time until next window
                window_end = (int(current_time / 60) + 1) * 60
                return window_end - current_time

            elif self.strategy == "sliding_window":
                if not entry.timestamps:
                    return 0.0
                # Time until oldest request expires
                oldest = min(entry.timestamps)
                return max(0.0, 60.0 - (current_time - oldest))

            elif self.strategy == "token_bucket":
                if entry.tokens >= 1.0:
                    return 0.0
                # Time until one token is refilled
                return (1.0 - entry.tokens) / self._refill_rate

            return 0.0

    def get_stats(self, identifier: str) -> Dict[str, Any]:
        """Get statistics for the identifier.

        Args:
            identifier: Unique identifier

        Returns:
            Dictionary with rate limit statistics
        """
        return {
            "identifier": identifier,
            "strategy": self.strategy,
            "enabled": self.enabled,
            "limit": self.requests_per_minute,
            "remaining": self.get_remaining(identifier),
            "retry_after": self.get_retry_after(identifier),
        }


# Global rate limiter instance (lazy initialization)
_rate_limiter: Optional[RateLimiter] = None


def get_rate_limiter() -> RateLimiter:
    """Get or create the global rate limiter instance.

    This function provides backward compatibility with existing code.
    New code should prefer ApplicationContext.rate_limiter.
    """
    global _rate_limiter
    if _rate_limiter is None:
        # Try to use ApplicationContext first
        try:
            from mini_claude.context import get_context

            ctx = get_context()
            if ctx._rate_limiter.is_initialized():
                _rate_limiter = ctx.rate_limiter
            else:
                _rate_limiter = RateLimiter(
                    requests_per_minute=settings.rate_limit_requests_per_minute,
                    strategy=settings.rate_limit_strategy,
                    burst_size=settings.rate_limit_burst_size,
                    enabled=settings.rate_limit_enabled,
                )
                ctx.rate_limiter = _rate_limiter
        except ImportError:
            _rate_limiter = RateLimiter(
                requests_per_minute=settings.rate_limit_requests_per_minute,
                strategy=settings.rate_limit_strategy,
                burst_size=settings.rate_limit_burst_size,
                enabled=settings.rate_limit_enabled,
            )
    return _rate_limiter


def reset_rate_limiter() -> None:
    """Reset the global rate limiter (for testing)."""
    global _rate_limiter
    _rate_limiter = None
    # Also reset in context
    try:
        from mini_claude.context import get_context

        ctx = get_context()
        ctx._rate_limiter.reset()
    except ImportError:
        pass
