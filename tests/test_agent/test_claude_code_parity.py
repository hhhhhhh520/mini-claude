"""Claude Code 9 分级全维度对标测试套件.

覆盖 6 大核心升级支柱的真实行为与边界条件：
1. LLM 协议层：Prompt Caching 断点注入、思考流（reasoning_content）与流式 usage 统计、
   SessionCostTracker 计费与缓存命中率、多模态图片内容块；
2. 调度与上下文卫生：同批只读工具 asyncio.gather 真并发（耗时证明）与写工具串行保序、
   Micro-Compact 零成本折叠旧工具输出、超大结果头尾保留 + 落盘分段查看；
3. 代码编辑可靠性：Stale File Guard（外部修改防盲盖）、落盘后即时 AST/JSON 语法诊断、
   <git_context> 轻量注入与 repo_map 多语言符号地图；
4. 原地审批与视觉 Diff：allow_once（用后自动撤权）/ allow_session / deny（附原因回流 LLM）、
   AgentDisplay.show_diff 彩色输出与长工具参数截断；
5. REPL 交互与开发命令：`/` 与 `@文件` 模糊补全、`@文件/@图片` 安全展开（拦截 .env 密钥）、
   `!command` 直通共享 cwd、`/diff` `/undo` `/init` `/cost` `/map`；
6. Unix CLI 哲学：`stdin` 管道输入、`-p`、`-c`、`--max-turns`、`--permission-mode`、
   `--output-format stream-json` NDJSON 事件流。
"""

import asyncio
import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from prompt_toolkit.document import Document

from mini_claude.agent.nodes import act as act_mod
from mini_claude.agent.nodes._act_helpers import execute_single_tool, handle_token_budget
from mini_claude.cli.approval import (
    ApprovalDecision,
    parse_approval_input,
    reset_inline_approval_handler,
    set_inline_approval_handler,
)
from mini_claude.cli.commands.base import CommandContext
from mini_claude.cli.commands.dev_handler import DevCommandHandler
from mini_claude.cli.completer import (
    MiniClaudeCompleter,
    expand_file_mentions,
    run_shell_passthrough,
)
from mini_claude.cli.display import AgentDisplay
from mini_claude.cli.main import main
from mini_claude.config.settings import ModelProvider, settings
from mini_claude.llm.cost import extract_usage_dict, get_cost_tracker
from mini_claude.llm.provider import (
    LLMProvider,
    apply_prompt_caching,
    build_multimodal_user_content,
)
from mini_claude.permissions.manager import (
    get_permission_manager,
    reset_permission_manager,
)
from mini_claude.permissions.mode import PermissionMode
from mini_claude.tools.file_ops import EditFileTool, ReadFileTool, WriteFileTool
from mini_claude.tools.repo_map_tool import RepoMapTool
from mini_claude.utils import file_history
from mini_claude.utils.diagnostics import check_file_diagnostics
from mini_claude.utils.micro_compact import micro_compact_messages
from mini_claude.utils.repo_context import build_repo_map, get_git_context_block
from mini_claude.utils.result_clip import clip_tool_result
from mini_claude.utils.token_manager import TokenCounter, TokenLimitStrategy


# =============================================================================
# 1. Prompt Caching / Reasoning Stream / Streaming Usage / Cost / Multimodal
# =============================================================================


class TestLLMProtocolAndCost:
    def test_apply_prompt_caching_tags_claude_breakpoints_without_mutating_input(self):
        msgs = [
            {"role": "system", "content": "sys base"},
            {"role": "system", "content": "claude md"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
            {"role": "user", "content": "u3"},
        ]
        tools = [
            {"type": "function", "function": {"name": "read_file"}},
            {"type": "function", "function": {"name": "edit_file"}},
        ]
        cached_msgs, cached_tools = apply_prompt_caching(msgs, tools, ModelProvider.CLAUDE)

        # 不修改调用方原对象
        assert isinstance(msgs[1]["content"], str)
        assert "cache_control" not in tools[-1]

        # 最后一个 system、最后一个 tool、倒数第二条非 system 消息都打了 ephemeral 断点
        assert cached_msgs[1]["content"][0]["cache_control"] == {"type": "ephemeral"}
        assert cached_tools[-1]["cache_control"] == {"type": "ephemeral"}
        assert cached_msgs[-2]["content"][0]["cache_control"] == {"type": "ephemeral"}

        # 非 Claude 提供商透传原样
        passthrough_msgs, _ = apply_prompt_caching(msgs, tools, ModelProvider.OPENAI)
        assert passthrough_msgs == msgs

    @pytest.mark.asyncio
    async def test_streaming_captures_reasoning_content_and_usage(self, monkeypatch):
        async def fake_stream_chunks():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None, reasoning_content="先检查代码", tool_calls=None
                        )
                    )
                ],
                usage=None,
            )
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content="最终结论", reasoning_content=None, tool_calls=None
                        )
                    )
                ],
                usage=None,
            )
            yield SimpleNamespace(
                choices=[],
                usage=SimpleNamespace(
                    prompt_tokens=1000,
                    completion_tokens=200,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=800),
                ),
            )

        async def fake_acompletion(**kwargs):
            assert kwargs.get("stream_options") == {"include_usage": True}
            return fake_stream_chunks()

        monkeypatch.setattr("mini_claude.llm.provider.acompletion", fake_acompletion)
        provider = LLMProvider(model="gpt-4o")
        got_reasoning = []
        got_content = []
        res = await provider.chat_stream_with_tools(
            messages=[{"role": "user", "content": "hi"}],
            stream_callback=got_content.append,
            reasoning_callback=got_reasoning.append,
        )
        assert "".join(got_reasoning) == "先检查代码"
        assert "".join(got_content) == "最终结论"
        assert res["reasoning_content"] == "先检查代码"
        assert res["usage"]["prompt_tokens"] == 1000
        assert res["usage"]["cached_tokens"] == 800

        # 成本追踪器记录命中率与估算费用
        cost = get_cost_tracker().record("claude-sonnet-4-6", res["usage"])
        assert cost > 0
        snap = get_cost_tracker().snapshot()
        assert snap.cached_tokens == 800
        assert snap.cache_hit_rate == pytest.approx(0.8)
        assert "cache:80%" in get_cost_tracker().format_toolbar_segment()

    def test_build_multimodal_user_content_encodes_png_and_skips_invalid(self, tmp_path):
        img = tmp_path / "shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
        parts = build_multimodal_user_content("看看报错", [str(img), str(tmp_path / "missing.png")])
        assert isinstance(parts, list) and len(parts) == 2
        assert parts[0] == {"type": "text", "text": "看看报错"}
        assert parts[1]["type"] == "image_url"
        assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")

        # 无有效图片时回退纯文本
        assert build_multimodal_user_content("纯文本", [str(tmp_path / "nope.png")]) == "纯文本"

    def test_extract_usage_dict_handles_anthropic_and_deepseek_fields(self):
        anth = extract_usage_dict(
            {
                "input_tokens": 500,
                "output_tokens": 100,
                "cache_read_input_tokens": 400,
                "cache_creation_input_tokens": 50,
            }
        )
        assert anth == {
            "prompt_tokens": 500,
            "completion_tokens": 100,
            "cached_tokens": 400,
            "cache_write_tokens": 50,
            "reasoning_tokens": 0,
        }


# =============================================================================
# 2. Parallel Read-Only Tool Execution / Micro-Compact / Spill-to-Disk
# =============================================================================


class TestConcurrencyAndContextHygiene:
    @pytest.mark.asyncio
    async def test_read_only_tool_batch_runs_in_parallel_preserving_order(self, monkeypatch):
        """3 个并发安全只读工具必须经 asyncio.gather 真正并发执行（峰值并发=3）且消息顺序严格保持."""
        active = 0
        peak_active = 0
        all_entered = asyncio.Event()

        async def slow_execute_tool(name, args):
            nonlocal active, peak_active
            active += 1
            peak_active = max(peak_active, active)
            if peak_active >= 3:
                all_entered.set()
            try:
                # 串行执行时只会进入 1 个协程，无法触发 all_entered（wait_for 超时但仍能断言 peak_active）
                await asyncio.wait_for(all_entered.wait(), timeout=0.2)
            except asyncio.TimeoutError:
                pass
            finally:
                active -= 1
            return f"ok:{args.get('path')}"

        monkeypatch.setattr("mini_claude.tools.execute_tool", slow_execute_tool)

        degr = MagicMock()
        degr.tool.should_skip.return_value = False
        metrics = MagicMock()

        tool_calls = [
            {"id": "c1", "name": "read_file", "args": {"path": "a.py"}},
            {"id": "c2", "name": "read_file", "args": {"path": "b.py"}},
            {"id": "c3", "name": "read_file", "args": {"path": "c.py"}},
        ]
        msgs, early, ok, _ = await act_mod._execute_tools(tool_calls, degr, metrics, [], span=None)

        assert early is None and ok is True
        assert [m.tool_call_id for m in msgs] == ["c1", "c2", "c3"]
        assert [m.content for m in msgs] == ["ok:a.py", "ok:b.py", "ok:c.py"]
        assert peak_active == 3, f"并发只读工具退化为非满并发执行（峰值并发={peak_active}）"

    @pytest.mark.asyncio
    async def test_micro_compact_collapses_old_tool_outputs_before_llm_summary(self):
        big_old = "LINE1\nLINE2\n" + ("A" * 4000)
        recent = "RECENT\n" + ("B" * 3000)
        msgs = [
            {"role": "user", "content": "start"},
            {"role": "tool", "tool_call_id": "t1", "name": "read_file", "content": big_old},
            {"role": "tool", "tool_call_id": "t2", "name": "read_file", "content": big_old},
            {"role": "tool", "tool_call_id": "t3", "name": "read_file", "content": recent},
            {"role": "tool", "tool_call_id": "t4", "name": "read_file", "content": recent},
            {"role": "tool", "tool_call_id": "t5", "name": "read_file", "content": recent},
            {"role": "tool", "tool_call_id": "t6", "name": "read_file", "content": recent},
        ]
        compacted, saved = micro_compact_messages(msgs, keep_recent_tool_results=4)
        assert saved > 6000
        assert "[已微压缩旧工具输出：" in compacted[1]["content"]
        assert "[已微压缩旧工具输出：" in compacted[2]["content"]
        # 最近 4 条保持完整原文
        assert compacted[3]["content"] == recent
        assert compacted[6]["content"] == recent

        # 验证 handle_token_budget 在 micro-compact 释放到预算内后直接跳过昂贵 LLM 摘要
        counter = TokenCounter(model="gpt-4", strategy=TokenLimitStrategy.SUMMARIZE)
        counter.token_budget = 6000
        counter.warn_threshold = 4500
        summarize_called = {"n": 0}

        async def boom_summarize(*a, **k):
            summarize_called["n"] += 1
            raise AssertionError("micro-compact 已满足预算，不应触发 LLM 摘要")

        counter.summarize_messages = boom_summarize
        _, out_litellm = await handle_token_budget([], msgs, counter)
        assert summarize_called["n"] == 0
        assert "[已微压缩旧工具输出：" in out_litellm[1]["content"]

    def test_clip_tool_result_spills_raw_output_and_keeps_head_and_tail(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))
        raw = "HEAD_MARKER\n" + ("middle line\n" * 400) + "TAIL_TRACEBACK_MARKER\n"
        clipped = clip_tool_result(raw, max_chars=900, spill_to_file=True, tool_name="run_command")

        assert "HEAD_MARKER" in clipped
        assert "TAIL_TRACEBACK_MARKER" in clipped
        assert "完整输出已保存至" in clipped
        spill_dir = tmp_path / ".mini-claude" / "tool-outputs"
        spilled_files = list(spill_dir.glob("*run_command*.txt"))
        assert len(spilled_files) == 1
        assert spilled_files[0].read_text(encoding="utf-8") == raw


# =============================================================================
# 3. Stale File Guard / Instant Diagnostics / Git Context / Repo Map
# =============================================================================


class TestEditingReliabilityAndRepoAwareness:
    @pytest.mark.asyncio
    async def test_stale_file_guard_blocks_edit_after_external_change(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))
        f = tmp_path / "app.py"
        f.write_text("x = 1\n", encoding="utf-8")

        read_tool = ReadFileTool()
        edit_tool = EditFileTool()

        assert "x = 1" in await read_tool.execute(path=str(f))

        # 外部进程/用户改写了文件内容
        f.write_text("x = 1\ny = 2  # user edit\n", encoding="utf-8")
        err = await edit_tool.execute(path=str(f), old_text="x = 1", new_text="x = 99")
        assert err.startswith("Error:") and "modified externally" in err

        # 重读后刷新快照，编辑立刻恢复放行
        assert "y = 2" in await read_tool.execute(path=str(f))
        ok = await edit_tool.execute(path=str(f), old_text="x = 1", new_text="x = 99")
        assert ok.startswith("Successfully edited")
        assert "x = 99" in f.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_post_edit_syntax_diagnostics_reports_broken_python_and_json(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))
        write_tool = WriteFileTool()
        bad_py = tmp_path / "broken.py"
        res_py = await write_tool.execute(path=str(bad_py), content="def oops(:\n    pass\n")
        assert "Successfully wrote" in res_py
        assert "[Diagnostics]" in res_py and "SyntaxError" in res_py

        bad_json = tmp_path / "bad.json"
        res_json = await write_tool.execute(path=str(bad_json), content='{"a": 1, }')
        assert "[Diagnostics]" in res_json and "JSONDecodeError" in res_json

        assert check_file_diagnostics("good.py", "def ok():\n    return 1\n") == ""
        # Windows UTF-8 BOM Python 文件不得误报 SyntaxError
        assert check_file_diagnostics("bom_ok.py", "\ufeffdef ok():\n    return 1\n") == ""

    @pytest.mark.asyncio
    async def test_tool_cache_invalidated_immediately_after_edit_file_with_relative_path(
        self, tmp_path, monkeypatch
    ):
        """回归测试：--workspace 下用相对路径 read_file -> edit_file -> read_file 绝不能读到过期缓存."""
        from mini_claude.tools import execute_tool
        from mini_claude.tools.cache import get_tool_cache

        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))
        monkeypatch.setattr(settings, "tool_cache_enabled", True)
        get_tool_cache().clear()

        sub = tmp_path / "pkg"
        sub.mkdir()
        (sub / "calc.py").write_text("x = 1\n", encoding="utf-8")

        r1 = await execute_tool("read_file", {"path": "pkg/calc.py"})
        assert "x = 1" in r1
        e1 = await execute_tool(
            "edit_file", {"path": "pkg/calc.py", "old_text": "x = 1", "new_text": "x = 99"}
        )
        assert "Successfully edited" in e1
        r2 = await execute_tool("read_file", {"path": "pkg/calc.py"})
        assert "x = 99" in r2 and "x = 1" not in r2

    @pytest.mark.asyncio
    async def test_repo_map_tool_and_git_context_block(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "engine.py").write_text(
            "class Engine:\n    def run(self, x):\n        return x\n\ndef helper(a, b):\n    return a + b\n",
            encoding="utf-8",
        )
        (tmp_path / "pkg" / "client.ts").write_text(
            "export interface Config { url: string }\nexport async function fetchData(id: string) {\n  return id\n}\n",
            encoding="utf-8",
        )

        # RepoMapTool 返回类、方法、函数与 TS 符号行号
        out = await RepoMapTool().execute(path=".")
        assert "class Engine [run()]" in out
        assert "def helper(a, b)" in out
        assert "export interface Config" in out
        assert "export async function fetchData" in out
        assert build_repo_map(str(tmp_path / "pkg" / "engine.py"))

        # 初始化临时 git 仓库并验证 <git_context>
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True, check=False)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=str(tmp_path),
            capture_output=True,
            check=False,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=str(tmp_path),
            capture_output=True,
            check=False,
        )
        subprocess.run(["git", "add", "."], cwd=str(tmp_path), capture_output=True, check=False)
        subprocess.run(
            ["git", "commit", "-m", "initial commit"],
            cwd=str(tmp_path),
            capture_output=True,
            check=False,
        )
        git_block = get_git_context_block(str(tmp_path), use_cache=False)
        assert "<git_context>" in git_block
        assert "initial commit" in git_block


# =============================================================================
# 4. Inline Interactive Approval + Colored Diff Display
# =============================================================================


class TestInlineApprovalAndDisplay:
    @pytest.mark.asyncio
    async def test_inline_approval_allow_once_allow_session_and_deny(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))
        reset_permission_manager()
        pm = get_permission_manager()
        pm.set_mode(PermissionMode.DEFAULT)

        degr = MagicMock()
        degr.tool.should_skip.return_value = False
        metrics = MagicMock()

        def dummy_trace(*a, **kw):
            class _Ctx:
                def __enter__(self):
                    return None

                def __exit__(self, *args):
                    return False

            return _Ctx()

        # 用需要确认的命令 `echo hi > out.txt`（confirm 级）测试原地审批三路径
        seen_requests = []

        # 1) deny + 理由 → 返回 error ToolMessage，不挂起整个图
        async def deny_handler(req):
            seen_requests.append(req)
            return ApprovalDecision(action="deny", reason="改用 write_file 写文件")

        tok = set_inline_approval_handler(deny_handler)
        try:
            msgs, early = await execute_single_tool(
                "run_command",
                {"command": "echo hi > out.txt"},
                degr,
                metrics,
                dummy_trace,
                [],
                tool_call_id="tc_deny",
            )
            assert early is None
            assert msgs[-1].status == "error"
            assert "改用 write_file 写文件" in msgs[-1].content
        finally:
            reset_inline_approval_handler(tok)

        # 2) allow_once → 本次执行成功，但结束后自动撤权（再次调用仍需询问）
        once_calls = {"n": 0}

        async def once_handler(req):
            once_calls["n"] += 1
            return ApprovalDecision(action="allow_once")

        tok = set_inline_approval_handler(once_handler)
        try:
            msgs1, early1 = await execute_single_tool(
                "run_command",
                {"command": "echo once > out_once.txt"},
                degr,
                metrics,
                dummy_trace,
                [],
                tool_call_id="tc_once1",
            )
            assert early1 is None and msgs1[-1].status == "success"
            assert (tmp_path / "out_once.txt").is_file()
            # 再次执行同一命令仍会弹窗询问（因为是 allow_once 而非 allow_session）
            await execute_single_tool(
                "run_command",
                {"command": "echo once > out_once.txt"},
                degr,
                metrics,
                dummy_trace,
                [],
                tool_call_id="tc_once2",
            )
            assert once_calls["n"] == 2
        finally:
            reset_inline_approval_handler(tok)

        # 3) allow_session → 第一次询问，第二次直接放行不再询问
        sess_calls = {"n": 0}

        async def sess_handler(req):
            sess_calls["n"] += 1
            return ApprovalDecision(action="allow_session")

        tok = set_inline_approval_handler(sess_handler)
        try:
            await execute_single_tool(
                "run_command",
                {"command": "echo sess > out_sess.txt"},
                degr,
                metrics,
                dummy_trace,
                [],
                tool_call_id="tc_s1",
            )
            await execute_single_tool(
                "run_command",
                {"command": "echo sess > out_sess.txt"},
                degr,
                metrics,
                dummy_trace,
                [],
                tool_call_id="tc_s2",
            )
            assert sess_calls["n"] == 1
        finally:
            reset_inline_approval_handler(tok)
            reset_permission_manager()

    def test_parse_approval_input_and_display_diff_and_tool_cap(self, capsys):
        assert parse_approval_input("y").action == "allow_once"
        assert parse_approval_input("a").action == "allow_session"
        d = parse_approval_input("n 别动生产库")
        assert d.action == "deny" and d.reason == "别动生产库"

        disp = AgentDisplay()
        disp.show_diff("demo.py", "a = 1\n", "a = 2\nb = 3\n")
        diff_out = capsys.readouterr().out
        assert "Updated demo.py +2 -1" in diff_out

        # 长参数流式输出必须封顶并闭合括号，不刷屏
        disp.show_tool_call_start("write_file")
        disp.stream_tool_args("x" * 500)
        disp.end_stream()
        tool_out = capsys.readouterr().out
        assert "…)" in tool_out and len(tool_out) < 250

        # _quiet=True（--json / stream-json）下所有流式/diff 输出完全静默
        disp._quiet = True
        disp.stream_reasoning("thinking...")
        disp.show_tool_call_start("read_file")
        disp.stream_tool_args('{"path": "a.py"}')
        disp.stream_token("hello")
        disp.end_stream()
        disp.show_diff("demo.py", "a = 1\n", "a = 2\n")
        assert capsys.readouterr().out == ""


# =============================================================================
# 5. REPL Completer / @file Mentions / !shell Passthrough / Dev Slash Commands
# =============================================================================


class TestREPLErgonomicsAndDevCommands:
    def test_completer_slash_commands_and_at_file_fuzzy_match(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "billing.py").write_text("pass\n", encoding="utf-8")

        comp = MiniClaudeCompleter()
        slash_items = [c.text for c in comp.get_completions(Document("/di"), None)]
        assert "/diff" in slash_items

        file_items = [c.text for c in comp.get_completions(Document("看看 @bill"), None)]
        assert "@src/billing.py" in file_items

    def test_expand_file_mentions_attaches_workspace_file_and_blocks_env_secret(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))
        (tmp_path / "ok.py").write_text("print('safe')\n", encoding="utf-8")
        (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-top-secret\n", encoding="utf-8")
        (tmp_path / "ui.png").write_bytes(b"\x89PNG\r\n\x1a\ndata")

        expanded, files, imgs = expand_file_mentions(
            "请检查 @ok.py 和 @.env 以及 @ui.png （邮箱 test@ok.py 不误伤）",
            str(tmp_path),
        )
        assert files == ["ok.py"]
        assert "print('safe')" in expanded
        assert "sk-top-secret" not in expanded
        assert len(imgs) == 1 and imgs[0].endswith("ui.png")

    @pytest.mark.asyncio
    async def test_shell_passthrough_runs_and_persists_cwd(self, tmp_path, monkeypatch):
        from mini_claude.tools.bash import get_session_cwd, set_session_cwd

        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))
        set_session_cwd(None)
        sub = tmp_path / "sub_dir"
        sub.mkdir()
        try:
            cd_cmd = f'cd /d "{sub}"' if os.name == "nt" else f'cd "{sub}"'
            rc, _ = await run_shell_passthrough(cd_cmd)
            assert rc == 0
            assert get_session_cwd() and os.path.basename(get_session_cwd()) == "sub_dir"
        finally:
            set_session_cwd(None)

    @pytest.mark.asyncio
    async def test_dev_commands_init_diff_undo_cost_map(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))
        file_history.reset()
        (tmp_path / "pyproject.toml").write_text("[tool.ruff]\n", encoding="utf-8")
        target = tmp_path / "demo.py"
        target.write_text("v = 1\n", encoding="utf-8")

        handler = DevCommandHandler()
        disp = AgentDisplay()
        dummy_session = MagicMock()

        # /init 生成 CLAUDE.md
        r_init = await handler.handle(
            CommandContext(session=dummy_session, command="/init", args="", display=disp)
        )
        assert r_init.handled and (tmp_path / "CLAUDE.md").is_file()
        assert "ruff" in (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")

        # 编辑文件后，/diff 正常展示、/undo 准确回滚原内容且失效 ToolCache（防读到旧缓存）
        from mini_claude.tools import execute_tool
        from mini_claude.tools.cache import get_tool_cache

        get_tool_cache().invalidate()
        await EditFileTool().execute(path=str(target), old_text="v = 1", new_text="v = 2")
        assert target.read_text(encoding="utf-8") == "v = 2\n"
        cached_v2 = await execute_tool("read_file", {"path": "demo.py"})
        assert "v = 2" in cached_v2
        r_diff = await handler.handle(
            CommandContext(session=dummy_session, command="/diff", args="", display=disp)
        )
        assert r_diff.handled

        r_undo = await handler.handle(
            CommandContext(session=dummy_session, command="/undo", args="", display=disp)
        )
        assert r_undo.handled and target.read_text(encoding="utf-8") == "v = 1\n"
        after_undo = await execute_tool("read_file", {"path": "demo.py"})
        assert "v = 1" in after_undo and "v = 2" not in after_undo

        # /cost 与 /map 正常执行
        r_cost = await handler.handle(
            CommandContext(session=dummy_session, command="/cost", args="", display=disp)
        )
        assert r_cost.handled
        r_map = await handler.handle(
            CommandContext(session=dummy_session, command="/map", args="", display=disp)
        )
        assert r_map.handled


# =============================================================================
# 6. Unix CLI: stdin Pipe / -p / --permission-mode / --max-turns / stream-json
# =============================================================================


class TestUnixCLIEnhancements:
    def test_stdin_pipe_and_stream_json_and_max_turns(self, monkeypatch):
        monkeypatch.setattr(settings, "max_iterations", settings.max_iterations)
        monkeypatch.setattr(settings, "ask_max_tool_rounds", settings.ask_max_tool_rounds)
        captured = {}

        class _CaptureProvider:
            def __init__(self, *a, **k):
                pass

            async def chat(self, messages, **kwargs):
                captured["messages"] = messages
                msg = SimpleNamespace(content="已收到管道日志", tool_calls=None)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=msg)],
                    usage=SimpleNamespace(prompt_tokens=42, completion_tokens=10),
                )

        with (
            patch("mini_claude.cli.main.init_logging"),
            patch("mini_claude.cli.main.load_environment"),
            patch("mini_claude.llm.provider.LLMProvider", _CaptureProvider),
        ):
            res = CliRunner().invoke(
                main,
                ["ask", "--output-format", "stream-json", "--max-turns", "7", "分析报错"],
                input="Traceback: ZeroDivisionError on line 9\n",
            )

        assert res.exit_code == 0, res.output
        events = [json.loads(ln) for ln in res.output.strip().splitlines() if ln.strip()]
        assert events[0]["type"] == "init"
        assert events[-1]["type"] == "result"
        assert events[-1]["answer"] == "已收到管道日志"
        assert events[-1]["usage"]["prompt_tokens"] == 42

        user_msg = captured["messages"][-1]["content"]
        assert "分析报错" in user_msg and "ZeroDivisionError on line 9" in user_msg

    def test_top_level_print_flag_and_permission_mode(self):
        reset_permission_manager()
        called = {}

        class _FakeGraph:
            async def ainvoke(self, state, config=None):
                called["task"] = state["current_task"]
                called["mode"] = get_permission_manager().mode
                return {"messages": [SimpleNamespace(content="print-mode-ok")]}

        try:
            with (
                patch("mini_claude.cli.main.init_logging"),
                patch("mini_claude.cli.main.load_environment"),
                patch(
                    "mini_claude.agent.graph.build_agent_graph_no_checkpoint",
                    return_value=_FakeGraph(),
                ),
            ):
                res = CliRunner().invoke(
                    main,
                    ["-p", "--permission-mode", "plan", "--output-format", "json", "做个计划"],
                )
            assert res.exit_code == 0, res.output
            payload = json.loads(res.output)
            assert payload["answer"] == "print-mode-ok"
            assert called["task"] == "做个计划"
            assert called["mode"] == PermissionMode.PLAN
        finally:
            reset_permission_manager()

    @pytest.mark.asyncio
    async def test_gauntlet_fixes_single_file_search_wait_output_and_active_turn_truncation(
        self, tmp_path, monkeypatch
    ):
        """回归守卫：实测压测暴露的脚手架 Bug（单文件精搜、后台等待、截断保活跃指令）。"""
        from mini_claude.tools.bash import RunBackgroundTool, RunCommandTool, TaskOutputTool
        from mini_claude.tools.file_ops import SearchContentTool
        from mini_claude.utils.token_manager import TokenCounter

        monkeypatch.setattr(settings, "workspace_root", str(tmp_path))

        # 1) search_content 支持直接传入单个文件路径（不再误报 Directory not found）
        sub = tmp_path / "pkg"
        sub.mkdir()
        f = sub / "ops.py"
        f.write_text("def check_external_modification(p):\n    return None\n", encoding="utf-8")
        res_single = await SearchContentTool().execute(
            query="check_external_modification", path="pkg/ops.py"
        )
        assert "check_external_modification" in res_single and "Error" not in res_single

        # 2) run_command 默认超时 >= 120s；task_output(wait_seconds=5) 单次阻塞等完短后台任务
        import inspect

        from mini_claude.tools import bash as _bash_mod

        assert inspect.signature(RunCommandTool.execute).parameters["timeout"].default >= 120
        started = await RunBackgroundTool().execute("echo wait-ok")
        tid = next(
            ln.split(": ", 1)[1].strip()
            for ln in started.splitlines()
            if "Started background task:" in ln
        )
        try:
            out = await TaskOutputTool().execute(task_id=tid, wait_seconds=5)
            assert "status: finished" in out and "wait-ok" in out
        finally:
            _bash_mod._background_processes.pop(tid, None)
            _bash_mod._background_outputs.pop(tid, None)

        # 3) 紧预算截断/摘要绝不丢弃双 system 或当前最新回合 user 指令，也不留下孤儿 tool 消息
        tc = TokenCounter(model="deepseek-chat")
        tc.token_budget = 600
        tc.warn_threshold = 400
        tight_msgs = [
            {"role": "system", "content": "SYS_BASE"},
            {"role": "system", "content": "SYS_SKILLS"},
            {"role": "user", "content": "TURN1_OLD_TASK"},
            {"role": "assistant", "content": "turn1 done"},
            {"role": "user", "content": "TURN3_ACTIVE_TASK_MUST_SURVIVE"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    },
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "A" * 5000},
            {"role": "tool", "tool_call_id": "c2", "name": "read_file", "content": "B" * 5000},
        ]
        trunc = tc.truncate_messages(tight_msgs, keep_first=1, keep_last=4)
        roles = [m["role"] for m in trunc]
        assert roles[:2] == ["system", "system"]
        assert any(
            m["role"] == "user" and "TURN3_ACTIVE_TASK_MUST_SURVIVE" in m["content"] for m in trunc
        )
        # 紧跟在 system 后的第一条非 system 消息绝不是孤儿 tool
        assert roles[2] != "tool"

        # 3b) act_node 真实输入形态（无前置 system）：第 1 轮旧 user 绝不可被 keep_first=1 误钉在最前面
        no_sys_msgs = tight_msgs[2:]  # [user_T1, asst_T1, user_T3, asst_T3_tc, tool_c1, tool_c2]
        trunc_no_sys = tc.truncate_messages(no_sys_msgs, keep_first=1, keep_last=4)
        assert not any(
            m["role"] == "user" and "TURN1_OLD_TASK" in m["content"] for m in trunc_no_sys
        )
        assert trunc_no_sys[0]["role"] == "user"
        assert "TURN3_ACTIVE_TASK_MUST_SURVIVE" in trunc_no_sys[0]["content"]

        # 4) ReadFileTool 超大文件统一走 tool_result_max_chars 落盘体系（保留头尾 + 落盘全文 + 二次裁剪幂等）
        big_file = tmp_path / "huge.py"
        big_body = "HEAD_MARKER\n" + ("x = 1  # padding line\n" * 1500) + "TAIL_MARKER\n"
        big_file.write_text(big_body, encoding="utf-8")
        read_res = await ReadFileTool().execute(path=str(big_file))
        assert "HEAD_MARKER" in read_res and "TAIL_MARKER" in read_res
        assert "完整输出已保存至" in read_res
        assert len(read_res) <= settings.tool_result_max_chars
        spill_dir = tmp_path / ".mini-claude" / "tool-outputs"
        spills_after_read = list(spill_dir.glob("*read_file*.txt"))
        assert len(spills_after_read) == 1
        assert spills_after_read[0].read_text(encoding="utf-8") == big_body
        # 经过 act/ask 层的二次 clip_tool_result 必须幂等（不再重复落盘）
        assert clip_tool_result(read_res, spill_to_file=True, tool_name="read_file") == read_res
        assert len(list(spill_dir.glob("*read_file*.txt"))) == 1

    def test_run_full_max_iterations_does_not_leak_tool_message(self):
        """run_full() 耗尽轮次落在 ToolMessage 时，不把原始工具日志冒充 Assistant 回复。"""
        from langchain_core.messages import AIMessage as _AI, ToolMessage as _TM

        from mini_claude.agent.state import StopReason as _SR

        class _MaxIterGraph:
            async def ainvoke(self, state, config=None):
                return {
                    "messages": [
                        _AI(content="正在验证测试结果"),
                        _TM(
                            content="Task task_1 status: running",
                            tool_call_id="c1",
                            name="task_output",
                        ),
                    ],
                    "stop_reason": _SR.MAX_ITERATIONS,
                }

        with (
            patch("mini_claude.cli.main.init_logging"),
            patch("mini_claude.cli.main.load_environment"),
            patch(
                "mini_claude.agent.graph.build_agent_graph_no_checkpoint",
                return_value=_MaxIterGraph(),
            ),
        ):
            r_max = CliRunner().invoke(main, ["-p", "--output-format", "json", "验证"])
        assert r_max.exit_code == 0, r_max.output
        ans = json.loads(r_max.output)["answer"]
        assert "status: running" not in ans
        assert "最大轮数" in ans and "正在验证测试结果" in ans

    def test_load_environment_reads_user_global_dotenv_without_overriding_cwd_or_env(
        self, tmp_path, monkeypatch
    ):
        """~/.mini-claude/.env 作为用户级全局兜底生效，但不覆盖进程环境变量或项目级 .env。"""
        from pathlib import Path

        from mini_claude.cli.main import load_environment

        fake_home = tmp_path / "home"
        (fake_home / ".mini-claude").mkdir(parents=True)
        (fake_home / ".mini-claude" / ".env").write_text(
            "DEFAULT_MODEL=openai/spark2_5\n"
            "OPENAI_BASE_URL=http://127.0.0.1:8012/v1\n"
            "OPENAI_API_KEY=local-spark\n",
            encoding="utf-8",
        )
        proj = tmp_path / "proj"
        proj.mkdir()

        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        monkeypatch.chdir(proj)
        # 先 setenv 再 delenv：确保即便 CI 原环境未定义这些 key，teardown 时也会把 load_dotenv 写入的键清干净
        for k in ("DEFAULT_MODEL", "OPENAI_BASE_URL", "OPENAI_API_KEY"):
            monkeypatch.setenv(k, "__unset__")
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setattr(settings, "default_model", "deepseek-v4-flash")
        monkeypatch.setattr(settings, "openai_base_url", None)
        monkeypatch.setattr(settings, "openai_api_key", None)

        load_environment()
        assert settings.default_model == "openai/spark2_5"
        assert settings.openai_base_url == "http://127.0.0.1:8012/v1"
        assert os.environ.get("OPENAI_API_KEY") == "local-spark"

        # 若项目目录自身有 .env，则项目级优先覆盖用户全局兜底
        for k in ("DEFAULT_MODEL", "OPENAI_BASE_URL", "OPENAI_API_KEY"):
            monkeypatch.delenv(k, raising=False)
        (proj / ".env").write_text("DEFAULT_MODEL=deepseek-chat\n", encoding="utf-8")
        monkeypatch.setattr(settings, "default_model", "deepseek-v4-flash")
        load_environment()
        assert settings.default_model == "deepseek-chat"
        assert settings.openai_base_url == "http://127.0.0.1:8012/v1"


# =============================================================================
# 7. Windows GBK 解码 / 默认工作区回退 / Esc 急停 / /think 档位 / 会话恢复回显
# =============================================================================


class TestExperienceAndStabilityPolish:
    @pytest.mark.asyncio
    async def test_decode_subprocess_output_handles_utf8_gbk_midchar_and_chinese_path(
        self, tmp_path, monkeypatch
    ):
        """严格 UTF-8 优先，GBK 中文无乱码回退，mid-char 切片不误转，中文路径精准命中真实目录。"""
        from mini_claude.tools import bash as bash_mod
        from mini_claude.tools.bash import (
            RunCommandTool,
            TaskOutputTool,
            _decode_windows_path_bytes,
            decode_subprocess_output,
        )

        # 1) 纯 UTF-8 透传
        utf8_sample = "测试通过：共 12 个文件"
        assert decode_subprocess_output(utf8_sample.encode("utf-8")) == utf8_sample

        # 2) 纯 GBK（含之前在 Windows cmd.exe 真实触发 Ŀ¼/ 乱码的经典句子）
        gbk_sample = (
            " 驱动器 C 中的卷是 Windows-SSD\r\n"
            " C:\\Users\\demo 的目录\r\n"
            "2026/12/26  04:47    <DIR>          文件夹\r\n"
            "'pwd' 不是内部或外部命令，也不是可运行的程序\r\n"
        )
        decoded_gbk = decode_subprocess_output(gbk_sample.encode("gbk"))
        assert "\ufffd" not in decoded_gbk
        assert (
            "的目录" in decoded_gbk
            and "文件夹" in decoded_gbk
            and "不是内部或外部命令" in decoded_gbk
        )

        # 2b) 英文 Windows（locale preferred=cp1252）下同样正确解出 GBK 中文而非 Latin-1 乱码，
        #     同时保留合法 cp1252 西欧字符（如 café）
        import locale as _locale

        with monkeypatch.context() as mp:
            mp.setattr(_locale, "getpreferredencoding", lambda do_setlocale=True: "cp1252")
            decoded_on_en_win = decode_subprocess_output(gbk_sample.encode("gbk"))
            assert "的目录" in decoded_on_en_win and "文件夹" in decoded_on_en_win
            assert decode_subprocess_output("café".encode("cp1252")) == "café"

        # 3) tail_bytes 落在多字节 UTF-8 字符中间时，跳过前导续字节仍按 UTF-8 正确解码
        raw_utf8 = ("前面文字_" + "中文输出测试" * 20).encode("utf-8")
        # 故意从第二个中文字符的第 2 个续字节切入
        mid_slice = raw_utf8[raw_utf8.index("中".encode("utf-8")) + 1 :]
        decoded_mid = decode_subprocess_output(mid_slice, may_start_mid_char=True)
        assert "文输出测试" in decoded_mid and "\ufffd" not in decoded_mid

        # 4) Windows cmd `cd > file` 写出的含“目录”（GBK 字节恰好合法 UTF-8 Ŀ¼）路径命中真实目录
        cn_dir = tmp_path / "目录"
        cn_dir.mkdir()
        assert _decode_windows_path_bytes(str(cn_dir).encode("gbk")) == str(cn_dir)

        # 5) RunCommandTool & !shell 透传对 GBK 子进程输出零乱码（跨平台 mock 字节流）
        class _FakeGbkProc:
            returncode = 0

            async def communicate(self):
                return (
                    " C:\\Users\\demo 的目录\r\n文件夹\r\n".encode("gbk"),
                    "'pwd' 不是内部或外部命令\r\n".encode("gbk"),
                )

            def kill(self):
                pass

        async def _fake_shell(*args, **kwargs):
            return _FakeGbkProc()

        monkeypatch.setattr(asyncio, "create_subprocess_shell", _fake_shell)
        cmd_res = await RunCommandTool().execute("dir")
        assert "的目录" in cmd_res and "文件夹" in cmd_res and "不是内部或外部命令" in cmd_res
        assert "\ufffd" not in cmd_res

        rc, shell_out = await run_shell_passthrough("dir")
        assert rc == 0
        assert "的目录" in shell_out and "不是内部或外部命令" in shell_out
        assert "\ufffd" not in shell_out

        # 6) TaskOutputTool 读取 GBK 落盘日志零乱码
        out_file = tmp_path / "bg_gbk.out"
        out_file.write_bytes("后台任务输出：中文正常\r\n".encode("gbk"))

        class _DoneProc:
            returncode = 0

        monkeypatch.setattr(bash_mod, "_background_processes", {"task_gbk": _DoneProc()})
        monkeypatch.setattr(bash_mod, "_background_outputs", {"task_gbk": str(out_file)})
        bg_out = await TaskOutputTool().execute("task_gbk")
        assert "后台任务输出：中文正常" in bg_out and "\ufffd" not in bg_out

    @pytest.mark.asyncio
    async def test_run_command_kills_subprocess_on_cancel(self, monkeypatch):
        """按 Esc / Ctrl+C 取消回合时，run_command 必须立即 kill 子进程，不留孤儿进程。"""
        from mini_claude.tools.bash import RunCommandTool

        state = {"killed": False, "waited": False}
        started = asyncio.Event()

        class _SlowProc:
            returncode = None

            async def communicate(self):
                started.set()
                await asyncio.sleep(30)
                return b"", b""

            def kill(self):
                state["killed"] = True
                self.returncode = -9

            async def wait(self):
                state["waited"] = True
                return -9

        async def _fake_shell(*args, **kwargs):
            return _SlowProc()

        monkeypatch.setattr(asyncio, "create_subprocess_shell", _fake_shell)
        task = asyncio.create_task(RunCommandTool().execute("echo slow"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state["killed"] is True and state["waited"] is True

    def test_resolve_cli_workspace_fallback_to_cwd_when_default_missing(
        self, tmp_path, monkeypatch
    ):
        """未传 -w 且默认 ./workspace 不存在时回退 os.getcwd()；存在或显式指定时保持预期。"""
        from mini_claude.cli import main as main_mod
        from mini_claude.cli.main import _resolve_cli_workspace

        monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(settings, "workspace_root", str(tmp_path / "workspace"))
        monkeypatch.setattr(main_mod, "_INITIAL_DEFAULT_WORKSPACE", str(tmp_path / "workspace"))

        # 1) ./workspace 不存在 → 回退真实当前目录
        assert _resolve_cli_workspace(None) == str(tmp_path)

        # 2) ./workspace 存在 → 沿用 ./workspace
        ws_dir = tmp_path / "workspace"
        ws_dir.mkdir()
        assert _resolve_cli_workspace(None) == str(ws_dir)

        # 3) 显式 -w 永远优先（哪怕目录尚未创建）
        explicit = tmp_path / "custom_proj"
        assert _resolve_cli_workspace(str(explicit)) == str(explicit)

        # 4) 环境变量 WORKSPACE_ROOT 优先于默认回退
        env_dir = tmp_path / "env_proj"
        monkeypatch.setenv("WORKSPACE_ROOT", str(env_dir))
        assert _resolve_cli_workspace(None) == str(env_dir)

        # 5) 回归守卫：当 workspace_root == cwd 时，~/.ssh/id_rsa 等受保护路径仍必须展开 ~ 并硬拒
        from mini_claude.utils.safety import validate_path

        ok_ssh, reason_ssh = validate_path(
            "~/.ssh/id_rsa", workspace=os.getcwd(), require_confirmation=False
        )
        assert ok_ssh is False and "protected" in reason_ssh.lower()

    @pytest.mark.asyncio
    async def test_escape_monitor_cancels_turn_respects_pause_and_ignores_arrow_sequences(
        self, monkeypatch
    ):
        """Esc 急停能取消运行中回合、审批弹窗暂停时不抢键、Windows 方向键序列不误触。"""
        import sys
        import types

        from mini_claude.cli.interrupt import pause_escape_monitor, watch_task_for_escape

        # 1) 注入式读键：按下 \x1b 立即取消 task 并标记 triggered_by_esc
        keys = iter([None, "\x1b"])

        async def _slow_turn():
            await asyncio.sleep(10)

        t1 = asyncio.create_task(_slow_turn())
        async with watch_task_for_escape(
            t1, poll_interval=0.01, key_reader=lambda: next(keys, None)
        ) as mon:
            with pytest.raises(asyncio.CancelledError):
                await t1
        assert mon.triggered_by_esc is True

        # 2) pause_escape_monitor() 期间绝不触发取消
        pause_called = []

        async def _short_turn():
            with pause_escape_monitor():
                await asyncio.sleep(0.05)
            return "ok"

        t2 = asyncio.create_task(_short_turn())

        def _always_esc():
            pause_called.append(True)
            return "\x1b"

        async with watch_task_for_escape(t2, poll_interval=0.01, key_reader=_always_esc) as mon2:
            res = await t2
        assert res == "ok"
        assert mon2.triggered_by_esc is False
        assert pause_called == []

        # 3) Windows msvcrt 路径：跳过 \xe0H 扫描码和 \x1b[A 方向键，仅独立 \x1b 触发取消
        buf = list("\xe0H\x1b[A")
        fake_msvcrt = types.SimpleNamespace(
            kbhit=lambda: bool(buf),
            getwch=lambda: buf.pop(0),
        )
        monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
        monkeypatch.setattr(os, "name", "nt")
        monkeypatch.setattr("mini_claude.cli.interrupt._is_interactive_stdin", lambda: True)

        async def _turn_then_esc():
            await asyncio.sleep(0.08)
            buf.append("\x1b")
            await asyncio.sleep(10)

        t3 = asyncio.create_task(_turn_then_esc())
        async with watch_task_for_escape(t3, poll_interval=0.01) as mon3:
            with pytest.raises(asyncio.CancelledError):
                await t3
        assert mon3.triggered_by_esc is True

    @pytest.mark.asyncio
    async def test_think_command_toolbar_and_provider_kwargs(self, monkeypatch, tmp_path):
        """/think 命令、状态栏、.env 同步与 LLMProvider chat_template_kwargs 透传及降级回退。"""
        from pathlib import Path

        from mini_claude.cli.commands.help_handler import HelpCommandHandler
        from mini_claude.cli.main import load_environment
        from mini_claude.cli.repl import _render_bottom_toolbar
        from mini_claude.llm.provider import build_thinking_kwargs

        monkeypatch.setattr(settings, "thinking_level", "auto")
        monkeypatch.setattr(settings, "openai_base_url", "http://127.0.0.1:8012/v1")

        # 1) build_thinking_kwargs 厂商映射（与 D:\ai-tools\chat.py 一致）
        assert (
            build_thinking_kwargs(ModelProvider.OPENAI, "auto", has_custom_openai_base=True) == {}
        )
        assert build_thinking_kwargs(ModelProvider.OPENAI, "off", has_custom_openai_base=True) == {
            "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}
        }
        assert build_thinking_kwargs(ModelProvider.OPENAI, "low", has_custom_openai_base=True) == {
            "extra_body": {
                "chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "low"}
            }
        }
        assert build_thinking_kwargs(ModelProvider.CLAUDE, "off") == {
            "thinking": {"type": "disabled"}
        }
        assert build_thinking_kwargs(ModelProvider.CLAUDE, "high") == {"reasoning_effort": "high"}
        assert build_thinking_kwargs(ModelProvider.OLLAMA, "off") == {
            "extra_body": {"think": False}
        }

        # 2) /think 命令切换 + 无效参数校验 + Tab 补全 + 底部状态栏显示
        handler = HelpCommandHandler()
        disp = AgentDisplay()
        ctx_show = CommandContext(session=MagicMock(), command="/think", args="", display=disp)
        r_show = await handler.handle(ctx_show)
        assert r_show.handled and "auto" in (r_show.message or "")

        ctx_low = CommandContext(session=MagicMock(), command="/think", args="low", display=disp)
        r_low = await handler.handle(ctx_low)
        assert r_low.handled and settings.thinking_level == "low"
        toolbar = _render_bottom_toolbar()
        assert "think:low" in toolbar and "Esc中断" in toolbar

        ctx_bad = CommandContext(session=MagicMock(), command="/think", args="ultra", display=disp)
        r_bad = await handler.handle(ctx_bad)
        assert r_bad.handled and r_bad.error and settings.thinking_level == "low"

        comp = MiniClaudeCompleter()
        cands = [c.text for c in comp.get_completions(Document("/th"), None)]
        assert "/think" in cands

        # 3) LLMProvider.chat_stream_with_tools 透传 extra_body，遇不支持参数自动回退一次
        seen_kwargs = []

        async def _fake_stream():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None)
                    )
                ],
                usage=None,
            )

        async def _fake_acompletion(**kwargs):
            seen_kwargs.append(dict(kwargs))
            if len(seen_kwargs) == 1:
                raise RuntimeError("unknown parameter: chat_template_kwargs")
            return _fake_stream()

        monkeypatch.setattr("mini_claude.llm.provider.acompletion", _fake_acompletion)
        prov = LLMProvider(model="openai/spark2_5")
        out = await prov.chat_stream_with_tools(messages=[{"role": "user", "content": "hi"}])
        assert out["content"] == "ok"
        assert len(seen_kwargs) == 2
        assert seen_kwargs[0]["extra_body"] == {
            "chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "low"}
        }
        assert "extra_body" not in seen_kwargs[1]

        # 4) load_environment 支持从 .env 同步 THINKING_LEVEL
        fake_home = tmp_path / "home"
        (fake_home / ".mini-claude").mkdir(parents=True)
        (fake_home / ".mini-claude" / ".env").write_text("THINKING_LEVEL=off\n", encoding="utf-8")
        proj = tmp_path / "p"
        proj.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        monkeypatch.chdir(proj)
        monkeypatch.setenv("THINKING_LEVEL", "__unset__")
        monkeypatch.delenv("THINKING_LEVEL", raising=False)
        monkeypatch.setattr(settings, "thinking_level", "auto")
        load_environment()
        assert settings.thinking_level == "off"

    @pytest.mark.asyncio
    async def test_repl_resume_reports_recovered_message_count(self, monkeypatch):
        """REPL 恢复上次会话后必须回显实际恢复的历史消息条数并同步 session.messages。"""
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
        from rich.console import Console

        from mini_claude.cli.repl import REPLSession, display as repl_display

        captured_console = Console(record=True, width=120)
        monkeypatch.setattr(repl_display, "console", captured_console)

        class _FakeGraph:
            def __init__(self, msgs):
                self._msgs = msgs

            async def aget_state(self, config):
                return SimpleNamespace(values={"messages": self._msgs})

        session = REPLSession(initial_thread_id="default")
        graph_with_history = _FakeGraph(
            [
                HumanMessage(content="你好"),
                AIMessage(content="你好！"),
                ToolMessage(content="ok", tool_call_id="c1", name="list_dir"),
            ]
        )
        count = await session._sync_and_report_resumed_session(graph_with_history)
        assert count == 3
        assert len(session.messages) == 2
        text = captured_console.export_text()
        assert "已恢复会话" in text and "共 3 条历史消息" in text

        # 空历史线程给出诚实提示而非静默无回显
        empty_console = Console(record=True, width=120)
        monkeypatch.setattr(repl_display, "console", empty_console)
        count_empty = await session._sync_and_report_resumed_session(_FakeGraph([]))
        assert count_empty == 0
        assert "暂无历史消息" in empty_console.export_text()
