"""Agent state definition - Refactored version."""

from typing import TypedDict, List, Optional, Dict, Any, Annotated
from langchain_core.messages import BaseMessage
from enum import Enum
from operator import add
from dataclasses import dataclass, field, asdict
from datetime import datetime

# Forward reference for ExecutionPlan (imported from cli.plan_display)
ExecutionPlanType = Dict[str, Any]  # Serialized form for TypedDict compatibility


class StopReason(Enum):
    """停止原因枚举 - 统一控制流判断"""

    CONTINUE = "continue"  # 继续执行
    TASK_COMPLETE = "task_complete"  # 任务完成
    MAX_ITERATIONS = "max_iterations"  # 达到迭代上限
    ERROR = "error"  # 发生错误
    IDLE_LOOP = "idle_loop"  # 空转循环（无工具调用）
    USER_CANCEL = "user_cancel"  # 用户取消
    WAITING_CONFIRMATION = "waiting_confirmation"  # 等待用户确认（路径/命令等）


@dataclass
class ExecutionState:
    """执行状态 - 用于断点续跑

    Attributes:
        current_node: 当前执行的节点名
        iteration_count: 迭代次数
        last_error: 最后一个错误信息
        pending_tools: 待执行的工具列表
        checkpoint_data: 检查点数据（LangGraph checkpoint config）
        created_at: 创建时间
        updated_at: 更新时间
    """

    current_node: str = ""
    iteration_count: int = 0
    last_error: Optional[str] = None
    pending_tools: List[str] = field(default_factory=list)
    checkpoint_data: Dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典用于 JSON 序列化"""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ExecutionState":
        """从字典创建实例"""
        return cls(
            current_node=data.get("current_node", ""),
            iteration_count=data.get("iteration_count", 0),
            last_error=data.get("last_error"),
            pending_tools=data.get("pending_tools", []),
            checkpoint_data=data.get("checkpoint_data", {}),
            created_at=data.get("created_at", datetime.now().isoformat()),
            updated_at=data.get("updated_at", datetime.now().isoformat()),
        )

    def is_valid(self) -> bool:
        """验证状态完整性

        Returns:
            True 如果状态有效可恢复
        """
        # 必须有当前节点或检查点数据
        has_node = bool(self.current_node)
        has_checkpoint = bool(self.checkpoint_data)
        # 迭代次数不能为负
        valid_iteration = self.iteration_count >= 0
        return (has_node or has_checkpoint) and valid_iteration

    def update_timestamp(self) -> "ExecutionState":
        """更新时间戳并返回自身"""
        self.updated_at = datetime.now().isoformat()
        return self


class AgentState(TypedDict):
    """精简后的状态定义 - 从18个字段精简到11个

    重要：TypedDict 没有默认值，必须使用 create_initial_state() 创建状态实例。
    直接使用 AgentState() 会导致 KeyError，因为必需字段未初始化。

    核心字段：
    - messages: 对话历史，使用 Annotated 自动累加
    - current_task: 当前任务描述
    - iteration: 当前迭代次数
    - stop_reason: 停止原因（替代 should_continue）

    子代理字段：
    - sub_agents: 子代理状态映射
    - sub_agent_results: 子代理结果
    - is_subagent: 是否为子代理模式
    - allowed_tools: 允许的工具列表

    错误处理字段：
    - errors: 错误列表
    - retry_count: 重试次数
    """

    # 核心字段（必须）
    messages: Annotated[List[BaseMessage], add]  # 对话历史，自动累加

    # 任务追踪
    current_task: str  # 当前任务
    iteration: int  # 当前迭代次数

    # 控制流 - 使用枚举替代布尔值
    stop_reason: StopReason  # 停止原因
    thread_id: str  # 会话ID

    # 子代理（可选）
    sub_agents: Dict[str, str]  # agent_id -> status
    sub_agent_results: Dict[str, Any]  # agent_id -> result
    is_subagent: bool  # 是否为子代理
    allowed_tools: Optional[List[str]]  # 允许的工具

    # 错误处理（可选）
    errors: List[str]  # 错误列表
    retry_count: int  # 重试次数

    # 用户确认（可选）
    pending_confirmation_path: Optional[str]  # 待确认的路径

    # 反思节点（可选）
    reflection_notes: List[str]  # 反思笔记
    lessons_learned: List[str]  # 经验教训
    improvement_suggestions: List[str]  # 改进建议

    # 执行计划（可选）
    execution_plan: Optional[ExecutionPlanType]  # 当前执行计划（序列化形式）
    current_step_index: int  # 当前执行的步骤索引

    # 会话任务清单（可选，P1-1）
    # 注意：**全量替换语义**（todo_write 每次提交完整清单），
    # 不能挂 add reducer——act 节点返回的 todos 直接覆盖旧值。
    todos: List[Dict[str, Any]]

    # Task 系统 v2（对标 Claude Code TaskCreate/Update/List/Get）：多任务 +
    # 依赖边 + 委派（owner=agent_id）。与 todos 同纪律：**全量替换语义**、
    # 不进 create_turn_increment（跨回合由 checkpoint 携带，rewind 分叉时
    # 保留快照当时的清单）。act 每轮派发前经 tools.tasks.set_session_tasks
    # 同步给模块级 store（ask 模式用）。
    tasks: List[Dict[str, Any]]

    # UserPromptSubmit hook 注入的回合级上下文（P5 对齐 Claude Code）。
    # 全量替换语义：act 经 build_system_messages() 前置给 LLM（不进持久化
    # 历史），每轮增量必须带值（空串=清空），否则 checkpoint 会沿用旧值。
    hook_context: str


def create_initial_state(
    user_input: str,
    history: Optional[List[BaseMessage]] = None,
    thread_id: str = "default",
    is_subagent: bool = False,
    allowed_tools: Optional[List[str]] = None,
    message_content: Any = None,
) -> AgentState:
    """创建初始状态

    Args:
        user_input: 用户输入文本
        history: 历史消息（可选）
        thread_id: 会话ID
        is_subagent: 是否为子代理模式
        allowed_tools: 允许的工具列表
        message_content: 可选多模态内容块（存在时用作 HumanMessage.content，current_task 仍存纯文本）

    Returns:
        初始化的 AgentState
    """
    from langchain_core.messages import HumanMessage

    # 构建消息列表
    messages = list(history) if history else []
    messages.append(
        HumanMessage(content=message_content if message_content is not None else user_input)
    )

    return AgentState(
        messages=messages,
        current_task=user_input,
        iteration=0,
        stop_reason=StopReason.CONTINUE,
        thread_id=thread_id,
        sub_agents={},
        sub_agent_results={},
        is_subagent=is_subagent,
        allowed_tools=allowed_tools,
        errors=[],
        retry_count=0,
        pending_confirmation_path=None,
        reflection_notes=[],
        lessons_learned=[],
        improvement_suggestions=[],
        hook_context="",
        execution_plan=None,
        current_step_index=0,
        todos=[],
        tasks=[],
    )


def create_turn_increment(
    user_input: str,
    thread_id: str = "default",
    hook_context: str = "",
    message_content: Any = None,
) -> AgentState:
    """创建**单回合增量**状态（P4-1）。

    REPL 每轮只传新消息 + 本回合初始字段，历史由 checkpointer 携带。
    实测（2026-09-27）：带 checkpointer 时传全量历史会把旧消息整段复制
    （ISSUE-014 的多轮版），增量是唯一正确姿势。

    刻意**不包含 todos**：todo 清单是跨回合状态，增量里带空列表会把
    上回合的进度清掉；fork 回旧快照时也应保留快照当时的 todos。

    hook_context 刻意**每轮都带**（默认空串）：它是回合级状态，空串即
    显式清空上一轮的注入；act 经 build_system_messages 前置，不进持久化历史。

    与 checkpoint_id 配合即 /rewind 的分叉重跑。
    """
    from langchain_core.messages import HumanMessage

    return AgentState(
        messages=[
            HumanMessage(content=message_content if message_content is not None else user_input)
        ],
        current_task=user_input,
        iteration=0,
        stop_reason=StopReason.CONTINUE,
        thread_id=thread_id,
        sub_agents={},
        sub_agent_results={},
        is_subagent=False,
        allowed_tools=None,
        errors=[],
        retry_count=0,
        pending_confirmation_path=None,
        reflection_notes=[],
        lessons_learned=[],
        improvement_suggestions=[],
        hook_context=hook_context,
        execution_plan=None,
        current_step_index=0,
    )


def get_max_iterations(state: AgentState) -> int:
    """获取最大迭代次数（子代理使用更小的限制）"""
    from mini_claude.config.settings import settings

    if state.get("is_subagent", False):
        return settings.max_subagent_iterations
    return settings.max_iterations
