from langchain_core.messages import AIMessage, ToolMessage

from app.services.context_manager import BitPoliteiaContextManager


def _make_manager() -> BitPoliteiaContextManager:
    # apply_micro_compaction is stateless; bypass __init__ to avoid constructing ChatOpenAI.
    return BitPoliteiaContextManager.__new__(BitPoliteiaContextManager)


def _make_tool_pairs(contents: list[str], tool_name: str = "execute_shell_command") -> list:
    messages = []
    for i, content in enumerate(contents):
        call_id = f"call_{i}"
        messages.append(
            AIMessage(content="", tool_calls=[{"id": call_id, "name": tool_name, "args": {}}])
        )
        messages.append(ToolMessage(content=content, tool_call_id=call_id))
    return messages


def _tool_contents(messages: list) -> list[str]:
    return [m.content for m in messages if isinstance(m, ToolMessage)]


def test_below_min_total_chars_leaves_all_untouched():
    cm = _make_manager()
    contents = [f"msg_{i}_" + ("x" * 4_500) for i in range(12)]
    assert sum(len(c) for c in contents) < 60_000
    messages = _make_tool_pairs(contents)

    cm.apply_micro_compaction(messages)

    assert _tool_contents(messages) == contents


def test_up_to_keep_recent_large_messages_preserved():
    cm = _make_manager()
    contents = [f"msg_{i}_" + ("a" * 6_500) for i in range(10)]
    assert sum(len(c) for c in contents) >= 60_000
    messages = _make_tool_pairs(contents)

    cm.apply_micro_compaction(messages)

    assert _tool_contents(messages) == contents


def test_older_short_preserved_and_older_large_truncated_with_preview():
    cm = _make_manager()
    short_old = "short grep output\nline 2"
    exact_limit_old = "e" * 4_000
    large_old = "HEAD_PREVIEW_" + ("Z" * 5_000)
    recent = [f"recent_{i}_" + ("r" * 6_000) for i in range(10)]
    contents = [short_old, exact_limit_old, large_old, *recent]
    assert sum(len(c) for c in contents) >= 60_000

    messages = _make_tool_pairs(contents)
    cm.apply_micro_compaction(messages)
    after = _tool_contents(messages)

    # Short (<= 4000) older messages untouched
    assert after[0] == short_old
    assert after[1] == exact_limit_old

    # Large (> 4000) older message truncated with head preview preserved
    expected_preview = large_old[:400]
    assert after[2].startswith(expected_preview)
    assert f"... [truncated old tool output: {len(large_old)} chars -> kept preview to save context]" in after[2]

    # Most recent 10 compactable messages untouched
    assert after[3:] == recent


def test_apply_micro_compaction_is_idempotent():
    cm = _make_manager()
    large_old = "HEADER_" + ("Q" * 5_500)
    legacy_cleared = "[Old tool result content cleared to save memory]"
    recent = [f"recent_{i}_" + ("m" * 6_500) for i in range(10)]
    contents = [large_old, legacy_cleared, *recent]
    assert sum(len(c) for c in contents) >= 60_000

    messages = _make_tool_pairs(contents)
    cm.apply_micro_compaction(messages)
    first_pass = _tool_contents(messages)

    # Even with total_chars still >= 60_000, a second call must be a no-op
    assert sum(len(str(getattr(m, "content", "") or "")) for m in messages) >= 60_000
    cm.apply_micro_compaction(messages)
    second_pass = _tool_contents(messages)

    assert second_pass == first_pass
    assert second_pass[1] == legacy_cleared
    assert second_pass[0].startswith(large_old[:400])
