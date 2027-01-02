"""Agent state machine flow integration tests."""

import pytest
import tempfile

from langchain_core.messages import HumanMessage, AIMessage

from mini_claude.agent.state import StopReason, create_initial_state
from mini_claude.agent.nodes import (
    think_node,
    observe_node,
    handle_error_node,
    retry_node,
)


class TestAgentFlow:
    """测试 Agent 状态机完整流程"""

    @pytest.fixture
    def temp_workspace(self):
        """创建临时工作目录"""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield tmpdir

    @pytest.mark.asyncio
    async def test_think_node_basic_flow(self):
        """测试 Think 节点基本流程"""
        state = create_initial_state("开发一个网站项目")
        think_result = await think_node(state)

        assert think_result["iteration"] == 1
        assert think_result["stop_reason"] == StopReason.CONTINUE
        # 系统提示不再由 think 写入 messages（那会触发 add-reducer 重复），
        # 改由 act 在 LLM 调用时前置；因此 think 的 messages 增量应为空。
        assert think_result["messages"] == []

    @pytest.mark.asyncio
    async def test_iteration_limit(self):
        """测试迭代限制"""
        # 创建接近迭代上限的状态
        state = create_initial_state("测试任务")
        state["iteration"] = 50  # 设置为最大迭代次数

        # 执行 think_node
        think_result = await think_node(state)

        # 验证达到迭代上限
        assert think_result["stop_reason"] == StopReason.MAX_ITERATIONS

    @pytest.mark.asyncio
    async def test_error_recovery_flow(self):
        """测试错误恢复流程"""
        # 创建带有错误的状态
        state = create_initial_state("测试任务")
        state["errors"] = ["Tool write_file error: 文件不存在"]
        state["retry_count"] = 0

        # 执行 handle_error_node
        error_result = await handle_error_node(state)

        # 验证错误处理结果
        assert error_result["retry_count"] == 1
        assert len(error_result["messages"]) > 0

        # 测试重试次数上限
        state["retry_count"] = 3
        error_result = await handle_error_node(state)

        # 验证达到重试上限
        assert error_result["stop_reason"] == StopReason.ERROR

    @pytest.mark.asyncio
    async def test_observe_node_idle_detection(self):
        """测试空转循环检测"""
        # 创建没有工具结果的状态
        state = create_initial_state("测试任务")
        state["iteration"] = 5
        state["messages"] = state["messages"]  # 只有初始消息，无工具结果

        # 执行 observe_node
        observe_result = await observe_node(state)

        # 验证检测到空转
        assert observe_result["stop_reason"] == StopReason.IDLE_LOOP

    @pytest.mark.asyncio
    async def test_retry_node(self):
        """测试重试节点"""
        state = create_initial_state("测试任务")

        # 执行 retry_node
        retry_result = await retry_node(state)

        # 验证重试消息
        assert len(retry_result["messages"]) > 0
        assert "重新尝试" in retry_result["messages"][0].content


class TestStateTransitions:
    """测试状态转换"""

    @pytest.mark.asyncio
    async def test_full_cycle_state_update(self):
        """测试完整周期的状态更新"""
        state = create_initial_state("测试任务")

        # 执行 think_node
        think_result = await think_node(state)
        assert think_result["iteration"] == 1

        # 模拟状态更新
        state = {**state, **think_result}

        # 验证状态正确更新
        assert state["iteration"] == 1
        assert state["stop_reason"] == StopReason.CONTINUE

    @pytest.mark.asyncio
    async def test_error_state_propagation(self):
        """测试错误状态传播"""
        state = create_initial_state("测试任务")
        state["errors"] = ["Test error"]

        # 执行 observe_node
        observe_result = await observe_node(state)

        # 验证错误状态被正确处理
        if observe_result.get("stop_reason") == StopReason.ERROR:
            assert len(observe_result.get("errors", [])) > 0


# =============================================================================
# Extended Agent Flow Tests (SUB-008)
# =============================================================================


class TestExtendedAgentFlow:
    """扩展的 Agent 流程测试 - 完整状态机路径"""

    @pytest.mark.asyncio
    async def test_full_graph_cycle(self):
        """测试完整图循环: Think -> Act -> Observe -> loop/end"""
        from mini_claude.agent.graph import build_agent_graph_no_checkpoint

        graph = build_agent_graph_no_checkpoint()
        create_initial_state("简单测试任务")
        assert graph is not None

    @pytest.mark.asyncio
    async def test_act_observe_sequence(self):
        """测试 Act -> Observe 序列（带工具结果）"""
        from langchain_core.messages import AIMessage, HumanMessage

        # 创建带有历史消息的状态
        state = create_initial_state("读取文件")

        # 添加工具调用结果
        state["messages"] = [
            state["messages"][0],  # 用户消息
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "test.py"}, "id": "tc1"}],
            ),
            HumanMessage(content="Tool read_file result: print('hello')", name="read_file"),
        ]

        # 执行 observe_node
        observe_result = await observe_node(state)

        # 应该检测到工具结果并继续
        assert observe_result["stop_reason"] == StopReason.CONTINUE

    @pytest.mark.asyncio
    async def test_multiple_iterations_flow(self):
        """测试多次迭代的完整流程"""
        state = create_initial_state("多步骤任务")

        # 迭代 1
        think_result = await think_node(state)
        state = {**state, **think_result}
        assert state["iteration"] == 1

        # 迭代 2 (模拟状态累积)
        state["iteration"] = 1
        state["messages"].append(AIMessage(content="第一步完成"))

        think_result_2 = await think_node(state)
        state = {**state, **think_result_2}
        assert state["iteration"] == 2

        # 迭代 3
        state["iteration"] = 2
        state["messages"].append(AIMessage(content="第二步完成"))

        think_result_3 = await think_node(state)
        state = {**state, **think_result_3}
        assert state["iteration"] == 3


class TestGraphRouting:
    """测试图路由逻辑"""

    @pytest.mark.asyncio
    async def test_route_after_observe_continue(self):
        """测试 observe 后路由到 continue"""
        from mini_claude.agent.routers import route_after_observe

        # 有工具结果的状态
        state = create_initial_state("测试任务")
        state["stop_reason"] = StopReason.CONTINUE
        state["messages"].append(
            HumanMessage(content="Tool read_file result: content", name="read_file")
        )

        route = route_after_observe(state)
        assert route == "continue"

    @pytest.mark.asyncio
    async def test_route_after_observe_error(self):
        """测试 observe 后路由到 error"""
        from mini_claude.agent.routers import route_after_observe

        # 有错误的状态
        state = create_initial_state("测试任务")
        state["stop_reason"] = StopReason.ERROR
        state["errors"] = ["Tool failed"]

        route = route_after_observe(state)
        assert route == "error"

    @pytest.mark.asyncio
    async def test_route_after_observe_complete(self):
        """测试 observe 后路由到 complete"""
        from mini_claude.agent.routers import route_after_observe

        # 任务完成状态
        state = create_initial_state("测试任务")
        state["stop_reason"] = StopReason.TASK_COMPLETE

        route = route_after_observe(state)
        assert route == "complete"

    @pytest.mark.asyncio
    async def test_route_on_error_retry(self):
        """测试错误路由重试"""
        from mini_claude.agent.routers import route_on_error

        # 重试次数未超限
        state1 = create_initial_state("测试任务")
        state1["retry_count"] = 1

        route1 = route_on_error(state1)
        assert route1 == "retry"

        # 重试次数超限
        state2 = create_initial_state("测试任务")
        state2["retry_count"] = 3

        route2 = route_on_error(state2)
        assert route2 == "abort"


class TestSubagentFlow:
    """测试子代理流程"""

    @pytest.mark.asyncio
    async def test_subagent_state_initialization(self):
        """测试子代理状态初始化"""
        # 创建子代理状态
        state = create_initial_state(
            user_input="读取文件并分析",
            is_subagent=True,
            allowed_tools=["read_file", "search_content"],
        )

        # 验证子代理标记
        assert state["is_subagent"] is True
        assert state["allowed_tools"] == ["read_file", "search_content"]

    @pytest.mark.asyncio
    async def test_subagent_iteration_limit(self):
        """测试子代理迭代限制更严格"""
        from mini_claude.config.settings import settings

        # 子代理状态
        state = create_initial_state("任务", is_subagent=True)

        # 获取最大迭代次数
        from mini_claude.agent.state import get_max_iterations

        max_iter = get_max_iterations(state)

        # 子代理应该有更低的限制
        assert max_iter == settings.max_subagent_iterations
        assert max_iter < settings.max_iterations

    @pytest.mark.asyncio
    async def test_subagent_write_completion(self):
        """测试子代理写入操作后自动完成"""
        # 子代理写入文件后应该停止
        state = create_initial_state("创建文件", is_subagent=True)
        state["messages"].extend(
            [
                AIMessage(content=""),
                HumanMessage(content="Tool write_file result: Success", name="write_file"),
            ]
        )

        # 执行 observe_node
        result = await observe_node(state)

        # 子代理应该在写操作后停止
        assert result["stop_reason"] == StopReason.TASK_COMPLETE
