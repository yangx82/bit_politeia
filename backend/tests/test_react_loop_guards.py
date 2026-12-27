# -*- coding: utf-8 -*-
"""Tests for ReAct loop guards in PlanStage, ExecuteStage, and run_pipeline."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.agent import pipeline as pipeline_mod
from app.agent.pipeline import ExecuteStage, PipelineContext, PlanStage
from app.bus.events import InboundMessage, OutboundMessage
from app.models.session import Session
from app.services import agent_service as agent_service_mod
from app.services.agent_service import AgentService


def _make_context(channel="resident", sender_id="resident", session_id="sess_guard", content="hello"):
    session = Session(session_id=session_id, entity_id=sender_id, channel=channel)
    msg = InboundMessage(channel=channel, sender_id=sender_id, session_id=session_id, content=content)
    ctx = PipelineContext(session=session, input_message=msg)
    ctx.metadata["messages"] = [SystemMessage(content="sys"), HumanMessage(content=content)]
    return ctx


def _make_fake_agent(llm=None, raw_llm=None, tools_map=None):
    agent = MagicMock()
    agent.llm = llm
    agent.raw_llm = raw_llm
    agent.tools_map = tools_map or {}
    agent.message_bus = MagicMock()
    agent.message_bus.publish_outbound = AsyncMock()
    agent.resident_memory = MagicMock()
    agent.resident_memory.log_interaction = MagicMock()
    return agent


@pytest.mark.asyncio
async def test_plan_stage_skips_reprompt_when_tool_results_exist():
    """Completed multi-tool reports with '接下来我' or trailing ':' must not reprompt."""
    llm = MagicMock()
    llm.ainvoke = AsyncMock(
        return_value=AIMessage(content="✅ **通报重发成功**，接下来我随时待命，详情如下：")
    )
    agent = _make_fake_agent(llm=llm)
    ctx = _make_context(channel="p2p", sender_id="peer_1")
    ctx.tool_results.append({"tool": "send_p2p_message", "id": "t1", "output": "ok"})

    await PlanStage().run(ctx, agent)

    assert llm.ainvoke.await_count == 1
    assert ctx.stop_execution is True
    assert ctx.final_answer == "✅ **通报重发成功**，接下来我随时待命，详情如下："
    assert ctx.metadata.get("missing_tool_retry_count", 0) == 0


@pytest.mark.asyncio
async def test_plan_stage_skips_reprompt_for_long_response():
    """Long replies (>= 400 chars) must not trigger missing-tool reprompt."""
    long_text = "已完成分析。" * 80 + "接下来我汇总要点："
    assert len(long_text) >= 400

    llm = MagicMock()
    llm.ainvoke = AsyncMock(return_value=AIMessage(content=long_text))
    agent = _make_fake_agent(llm=llm)
    ctx = _make_context(channel="p2p", sender_id="peer_1")

    await PlanStage().run(ctx, agent)

    assert llm.ainvoke.await_count == 1
    assert ctx.stop_execution is True
    assert ctx.final_answer == long_text
    assert ctx.metadata.get("missing_tool_retry_count", 0) == 0


@pytest.mark.asyncio
async def test_plan_stage_reprompts_short_unfulfilled_promise():
    """Short unfulfilled promise with no tool results must still reprompt for tool calls."""
    first_resp = AIMessage(content="现在我来查看文件：")
    second_resp = AIMessage(
        content="",
        tool_calls=[{"name": "read_file", "args": {"path": "a.txt"}, "id": "call_1"}],
    )
    llm = MagicMock()
    llm.ainvoke = AsyncMock(side_effect=[first_resp, second_resp])
    agent = _make_fake_agent(llm=llm)
    ctx = _make_context(channel="resident", sender_id="resident", content="看看状态")

    await PlanStage().run(ctx, agent)

    assert llm.ainvoke.await_count == 2
    assert ctx.metadata["missing_tool_retry_count"] == 1
    assert ctx.tool_calls == second_resp.tool_calls
    assert ctx.stop_execution is False


@pytest.mark.asyncio
async def test_execute_stage_loop_guard_normal_and_error_paths(monkeypatch):
    """Repeated identical tool calls trigger [System Loop Guard:] on the 3rd ToolMessage."""
    monkeypatch.setattr(
        "app.agent.checkpoint_manager.checkpoint_manager.save_checkpoint",
        lambda **kwargs: None,
    )

    ok_tool = MagicMock()
    ok_tool.ainvoke = AsyncMock(return_value="normal-ok")
    boom_tool = MagicMock()
    boom_tool.ainvoke = AsyncMock(side_effect=RuntimeError("boom"))

    agent = _make_fake_agent(tools_map={"ok_tool": ok_tool, "boom_tool": boom_tool})
    ctx = _make_context()

    for i in range(3):
        args = {"a": 1, "b": 2} if i != 1 else {"b": 2, "a": 1}
        ctx.tool_calls = [{"name": "ok_tool", "args": args, "id": f"ok_{i}"}]
        await ExecuteStage().run(ctx, agent)

    ok_msgs = [m for m in ctx.metadata["messages"] if isinstance(m, ToolMessage)]
    assert len(ok_msgs) == 3
    assert "[System Loop Guard:" not in ok_msgs[0].content
    assert "[System Loop Guard:" not in ok_msgs[1].content
    assert "[System Loop Guard:" in ok_msgs[2].content
    assert "ok_tool" in ok_msgs[2].content
    assert "3 times" in ok_msgs[2].content

    for i in range(3):
        ctx.tool_calls = [{"name": "boom_tool", "args": {"x": 9}, "id": f"err_{i}"}]
        await ExecuteStage().run(ctx, agent)

    err_msgs = [m for m in ctx.metadata["messages"] if isinstance(m, ToolMessage)][3:]
    assert len(err_msgs) == 3
    assert "[System Loop Guard:" not in err_msgs[0].content
    assert "[System Loop Guard:" not in err_msgs[1].content
    assert "[System Loop Guard:" in err_msgs[2].content
    assert "Execution Error: boom" in err_msgs[2].content


@pytest.mark.asyncio
async def test_execute_stage_loop_guard_policy_blocked_path(monkeypatch):
    """PolicyBlocked tool calls also trigger [System Loop Guard:] on the 3rd identical call."""
    monkeypatch.setattr(
        "app.agent.checkpoint_manager.checkpoint_manager.save_checkpoint",
        lambda **kwargs: None,
    )

    agent = _make_fake_agent(tools_map={})
    ctx = _make_context(channel="p2p", sender_id="peer_untrusted", session_id="grp_test")

    for i in range(3):
        ctx.tool_calls = [
            {"name": "execute_shell_command", "args": {"command": "whoami"}, "id": f"blk_{i}"}
        ]
        await ExecuteStage().run(ctx, agent)

    tool_msgs = [m for m in ctx.metadata["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 3
    assert "[System Loop Guard:" not in tool_msgs[0].content
    assert "[System Loop Guard:" not in tool_msgs[1].content
    assert "[System Loop Guard:" in tool_msgs[2].content
    assert "execute_shell_command" in tool_msgs[2].content
    assert "3 times" in tool_msgs[2].content


@pytest.mark.asyncio
async def test_run_pipeline_budget_notice_and_raw_llm_finalization(monkeypatch):
    """run_pipeline injects budget notice at iteration 47 and summarizes via _raw_llm at 50."""
    svc = object.__new__(AgentService)
    svc.active_pipelines = {}
    svc.context_manager = MagicMock()
    svc.context_manager.apply_micro_compaction = MagicMock()
    svc.llm = MagicMock()
    svc.llm.ainvoke = AsyncMock(return_value=AIMessage(content="SHOULD NOT BE CALLED FOR SUMMARY"))
    svc.raw_llm = MagicMock()
    svc.raw_llm.ainvoke = AsyncMock(return_value=AIMessage(content="Graceful summary of findings."))
    svc.message_bus = MagicMock()
    svc.message_bus.publish_outbound = AsyncMock()
    svc.task_manager = None
    svc.resident_memory = None

    monkeypatch.setattr(
        agent_service_mod.session_manager,
        "get_session",
        lambda sid, channel: Session(session_id=sid, entity_id=sid, channel=channel),
    )
    monkeypatch.setattr(agent_service_mod.session_manager, "save_session", lambda sess: None)
    monkeypatch.setattr(
        "app.agent.checkpoint_manager.checkpoint_manager.clear_checkpoint",
        lambda: None,
    )

    seen_budget_notice_at = []
    plan_calls = 0

    async def fake_sense(self, ctx, agent):
        ctx.metadata["messages"] = [SystemMessage(content="sys"), HumanMessage(content="investigate")]

    async def fake_plan(self, ctx, agent):
        nonlocal plan_calls
        plan_calls += 1
        if any(
            "[System Budget Notice:" in str(getattr(m, "content", ""))
            for m in ctx.metadata["messages"]
        ):
            seen_budget_notice_at.append(plan_calls)
        ctx.tool_calls = [{"name": "noop", "args": {"step": plan_calls}, "id": f"c_{plan_calls}"}]

    async def fake_execute(self, ctx, agent):
        ctx.tool_calls = []

    monkeypatch.setattr(pipeline_mod.SenseStage, "run", fake_sense)
    monkeypatch.setattr(pipeline_mod.PlanStage, "run", fake_plan)
    monkeypatch.setattr(pipeline_mod.ExecuteStage, "run", fake_execute)

    msg = InboundMessage(channel="resident", sender_id="resident", session_id="sess_50", content="investigate")
    answer, cont_req, cont_reason = await svc.run_pipeline(msg)

    assert plan_calls == 50
    assert seen_budget_notice_at[0] == 47
    assert svc.raw_llm.ainvoke.await_count == 1
    assert svc.llm.ainvoke.await_count == 0
    assert answer == "Graceful summary of findings."
    assert cont_req is True
    assert cont_reason == "MAX_ITERATIONS"
    # Verify NotifyStage published the finalized answer to gateway
    published = [call.args[0] for call in svc.message_bus.publish_outbound.await_args_list]
    assert any(
        isinstance(m, OutboundMessage)
        and m.channel == "gateway"
        and m.type == "agent_message"
        and m.content == "Graceful summary of findings."
        for m in published
    )
