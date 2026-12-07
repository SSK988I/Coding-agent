"""Drive the two user entry points against a real interrupted edit."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from agent_core import SessionManager
from agent_llm import AssistantMessage, TextContent

from coding_agent.desktop.runtime import DesktopRuntime
from coding_agent.modes.interactive.components.tool_execution import ToolExecutionComponent
from coding_agent.modes.interactive.interactive_mode import InteractiveMode
from test_desktop_transport import Wire
from test_edit_crash_recovery import CALL_ID, EDITED, ORIGINAL, edit_request, open_runtime, reply, run_until_crash
from test_interactive_events import _make_mode


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    monkeypatch.setenv("CODING_AGENT_HOME", str(tmp_path / "agent-home"))
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "example.py"
    target.write_bytes(ORIGINAL)
    path = run_until_crash(workspace, "before-replace")
    manager = SessionManager.open(path, sessions_dir=tmp_path / "sessions")
    return target, manager, manager.get_branch()[-1].id


def test_stdio_checks_then_retries_only_the_selected_edit(interrupted, monkeypatch):
    target, manager, entry_id = interrupted

    async def scenario():
        wire = Wire()
        runtime = DesktopRuntime(lambda _: None)
        runtime._workspace = target.parent
        runtime._session = open_runtime(target.parent, manager)
        serving = wire.start(monkeypatch, runtime)
        scope = {"sessionId": manager.header.id, "assistantEntryId": entry_id, "toolCallId": CALL_ID}
        try:
            wire.send("stale", "edit.retry", **{**scope, "sessionId": "other"})
            assert (await wire.response("stale"))["error"]["code"] == "STALE_SESSION"
            wire.send("check", "edit.check", **scope)
            checked = (await wire.response("check"))["result"]
            assert checked["turnChanges"] == []
            result, = [msg for msg in checked["messages"] if msg["role"] == "toolResult"]
            assert result["details"]["assistantEntryId"] == entry_id and result["details"]["retryable"] is True
            assert target.read_bytes() == ORIGINAL
            wire.send("retry", "edit.retry", **scope)
            reply = (await wire.response("retry"))["result"]
            assert reply["result"]["status"] == "completed"
            card, = [msg for msg in reply["snapshot"]["messages"] if msg["role"] == "toolResult"]
            assert card["details"]["patch"] == reply["result"]["details"]["patch"]
            assert target.read_bytes() == EDITED
        finally:
            await wire.close(serving)

    asyncio.run(scenario())


def test_tui_card_exposes_check_then_retry_and_replaces_its_result(interrupted):
    target, manager, entry_id = interrupted

    async def scenario():
        session = open_runtime(target.parent, manager)
        mode = _make_mode()
        mode._session = session
        mode._add_user_message = lambda _text: None
        mode._refresh_footer = mode._update_editor_border_color = mode._restore_editor = mode._render_plan_state_controls = Mock()

        def card_text():
            card, = [child for child in mode.chat_container.children if isinstance(child, ToolExecutionComponent)]
            return "\n".join(card.render(240))

        try:
            mode._rebuild_chat_from_messages()
            check = f"/check-edits {entry_id} {CALL_ID}"
            retry = f"/retry-edit {entry_id} {CALL_ID}"
            assert check in card_text() and retry not in card_text()
            parent_entry = manager.get_branch()[-1].parent_id
            InteractiveMode._on_tree_selected(mode, parent_entry)
            assert not any(isinstance(child, ToolExecutionComponent) for child in mode.chat_container.children)
            InteractiveMode._on_tree_selected(mode, entry_id)
            assert check in card_text() and target.read_bytes() == ORIGINAL
            assert await InteractiveMode._handle_command(mode, check)
            assert retry in card_text() and target.read_bytes() == ORIGINAL
            assert await InteractiveMode._handle_command(mode, retry)
            assert retry not in card_text() and target.read_bytes() == EDITED
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_stdio_resolves_sensitive_edit_check_approval_while_rpc_is_pending(tmp_path, monkeypatch):
    monkeypatch.setenv("CODING_AGENT_HOME", str(tmp_path / "agent-home"))
    target = tmp_path / ".env.test"
    target.write_bytes(ORIGINAL)

    async def scenario():
        manager = SessionManager.create(cwd=str(tmp_path), sessions_dir=tmp_path / "sessions")
        session = open_runtime(tmp_path, manager)
        call = edit_request()
        call.content[0].arguments["path"] = target.name
        answers = iter([call, AssistantMessage(content=[TextContent(text="Done")])])
        session.agent.stream_fn = lambda *_: reply(next(answers))
        replace = os.replace

        def interrupt_replace(source, destination):
            if Path(destination) == target:
                raise OSError("injected commit failure")
            replace(source, destination)

        with patch("os.replace", interrupt_replace):
            await session.prompt("Edit the test fixture.")
        source = next(entry for entry in manager.get_branch()
                      if getattr(entry, "message", None) == call)
        approvals = asyncio.Queue()
        runtime = DesktopRuntime(lambda event: approvals.put_nowait(event["event"]["payload"])
                                 if event["event"]["type"] == "approval.requested" else None)
        runtime._session, runtime._workspace = session, tmp_path
        runtime._permission_mode = "ask"
        session.set_permission_mode("ask", persist=False)
        session._config.before_tool_call = runtime._before_tool_call
        wire = Wire()
        serving = wire.start(monkeypatch, runtime)
        try:
            scope = {"sessionId": manager.header.id, "assistantEntryId": source.id, "toolCallId": CALL_ID}
            wire.send("check", "edit.check", **scope)
            approval = await asyncio.wait_for(approvals.get(), 2)
            assert approval["assistantEntryId"] == source.id and approval["toolCallId"] == CALL_ID
            assert "check" not in wire.responses
            from coding_agent.desktop.protocol import RpcError
            with pytest.raises(RpcError) as dup_err:
                await runtime.dispatch("edit.check", scope)
            assert dup_err.value.code == "RUN_IN_PROGRESS"
            with pytest.raises(RpcError) as run_err:
                await runtime.dispatch("run.start", {"text": "hi"})
            assert run_err.value.code == "RUN_IN_PROGRESS"
            assert runtime._recovery_edit_entry == source.id
            wire.send("allow", "approval.resolve", approvalId=approval["approvalId"], approved=True)
            assert (await wire.response("allow"))["result"]["resolved"]
            checked = (await wire.response("check"))["result"]
            result, = [message for message in checked["messages"] if message["role"] == "toolResult"]
            assert result["details"]["retryable"]
            assert target.read_bytes() == ORIGINAL

            # Verify out-of-band run.abort cleanly cancels a pending sensitive recovery approval.
            wire.send("retry", "edit.retry", **scope)
            retry_approval = await asyncio.wait_for(approvals.get(), 2)
            assert retry_approval["assistantEntryId"] == source.id
            wire.send("abort-retry", "run.abort")
            assert (await wire.response("abort-retry"))["result"]["aborted"] is True
            aborted = (await wire.response("retry"))["result"]
            assert aborted["result"]["status"] == "cancelled"
            assert target.read_bytes() == ORIGINAL
        finally:
            await wire.close(serving)

    asyncio.run(scenario())


def test_tui_submit_preserves_user_message_when_auto_recovery_updates_cards(interrupted):
    from types import SimpleNamespace
    from coding_agent.modes.interactive.components.user_message import UserMessageComponent

    target, manager, entry_id = interrupted

    async def scenario():
        session = open_runtime(target.parent, manager)
        session.agent.stream_fn = lambda *_: reply(AssistantMessage(content=[TextContent(text="已收到并继续")]))
        mode = _make_mode()
        mode._session = session
        mode._prompt_templates = []
        mode.editor = SimpleNamespace(disable_submit=False)
        mode._footer = Mock()
        mode._refresh_footer = Mock()
        mode._effective_api_key = lambda: "test-key"
        mode._add_user_message = InteractiveMode._add_user_message.__get__(mode, SimpleNamespace)
        mode._respond = InteractiveMode._respond.__get__(mode, SimpleNamespace)
        mode._on_submit = InteractiveMode._on_submit.__get__(mode, SimpleNamespace)

        try:
            # 1. Normal path: session opened with recoverable edit card rendered first.
            mode._rebuild_chat_from_messages()
            await mode._on_submit("请继续处理这个文件")
            rendered = ["\n".join(child.render(240)) for child in mode.chat_container.children]
            user_indices = [
                idx for idx, child in enumerate(mode.chat_container.children)
                if isinstance(child, UserMessageComponent) and "请继续处理这个文件" in rendered[idx]
            ]
            reply_indices = [idx for idx, text in enumerate(rendered) if "已收到并继续" in text]
            assert len(user_indices) == 1
            assert len(reply_indices) == 1
            assert user_indices[0] < reply_indices[0]
            card, = [child for child in mode.chat_container.children if isinstance(child, ToolExecutionComponent)]
            assert f"/retry-edit {entry_id} {CALL_ID}" in "\n".join(card.render(240))

            # 2. Fallback rebuild path: even if _recovery_cards is empty before submit,
            # the uncommitted user bubble must survive _rebuild_chat_from_messages().
            mode._recovery_cards.clear()
            mode._pending_user_message = "尚未落盘的消息"
            mode._rebuild_chat_from_messages()
            rebuilt_users = [
                "\n".join(child.render(240))
                for child in mode.chat_container.children
                if isinstance(child, UserMessageComponent)
            ]
            assert any("尚未落盘的消息" in text for text in rebuilt_users)
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_desktop_runtime_abort_during_auto_recovery_emits_cancelled_without_model_call(interrupted, monkeypatch):
    from agent_core.tools._mutation import file_mutation_lock

    target, manager, _entry_id = interrupted

    async def scenario():
        entered_gate = asyncio.Event()

        def gate(context, _signal):
            if context.tool_call.id == CALL_ID:
                entered_gate.set()

        session = open_runtime(target.parent, manager, before_tool_call=gate)
        model_calls = 0

        def provider(*_args):
            nonlocal model_calls
            model_calls += 1
            return reply(AssistantMessage(content=[TextContent(text="Unexpected")]))

        session.agent.stream_fn = provider
        events: list[dict] = []
        runtime = DesktopRuntime(events.append)
        runtime._workspace = target.parent
        runtime._session = session
        runtime._unsubscribe = session.on_event(runtime._on_session_event)
        wire = Wire()
        serving = wire.start(monkeypatch, runtime)
        try:
            async with file_mutation_lock(str(target)):
                wire.send("start", "run.start", text="继续")
                start_resp = await wire.response("start")
                assert start_resp["result"]["accepted"] is True
                run_task = runtime._run_task
                assert run_task is not None
                await asyncio.wait_for(entered_gate.wait(), 2)
                await asyncio.sleep(0.05)
                wire.send("abort", "run.abort")
                abort_resp = await wire.response("abort")
                assert abort_resp["result"]["aborted"] is True
                await asyncio.wait_for(run_task, 2)
            event_types = [ev["event"]["type"] for ev in events]
            assert "run.cancelled" in event_types
            assert "run.completed" not in event_types
            assert model_calls == 0
            assert session.agent.last_run_status == "cancelled"
        finally:
            await wire.close(serving)

    asyncio.run(scenario())


def test_desktop_runtime_tags_live_tool_events_with_new_assistant_entry_id_on_duplicate_call_id(interrupted):
    target, manager, old_entry_id = interrupted
    new_target = target.parent / "new.txt"
    new_target.write_bytes(ORIGINAL)

    async def scenario():
        session = open_runtime(target.parent, manager)
        responses = iter([
            edit_request(new_target.name),
            AssistantMessage(content=[TextContent(text="Edited new.txt")]),
        ])
        session.agent.stream_fn = lambda *_: reply(next(responses))
        events: list[dict] = []
        runtime = DesktopRuntime(events.append)
        runtime._workspace = target.parent
        runtime._session = session
        unsub = session.on_event(runtime._on_session_event)
        try:
            await session.prompt("Edit new.txt")
        finally:
            unsub()
            await session.aclose()

        tool_events = [
            ev["event"] for ev in events
            if ev["event"]["type"] in {"tool_execution_start", "tool_execution_running", "tool_execution_end"}
            and ev["event"]["payload"].get("tool_call_id") == CALL_ID
        ]
        assert [ev["type"] for ev in tool_events] == [
            "tool_execution_start", "tool_execution_running", "tool_execution_end",
        ]
        entry_ids = {ev["payload"].get("assistantEntryId") for ev in tool_events}
        assert len(entry_ids) == 1
        new_entry_id, = entry_ids
        assert isinstance(new_entry_id, str) and new_entry_id and new_entry_id != old_entry_id
        assert target.read_bytes() == ORIGINAL
        assert new_target.read_bytes() == EDITED

    asyncio.run(scenario())


def test_tui_reopen_after_compaction_preserves_verified_pre_compaction_edit_and_diff(tmp_path, monkeypatch):
    from agent_core.session.types import CompactionResult
    from agent_llm import UserMessage
    from coding_agent.modes.interactive.interactive_mode import _recovered_edit_results
    from test_edit_crash_recovery import PATCH

    monkeypatch.setenv("CODING_AGENT_HOME", str(tmp_path / "agent-home"))
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "example.py"
    target.write_bytes(ORIGINAL)
    session_path = run_until_crash(workspace, "after-replace")
    assert target.read_bytes() == EDITED

    async def scenario():
        # Step 1: reopen and verify the edit in the edit journal.
        manager = SessionManager.open(session_path, sessions_dir=tmp_path / "sessions")
        edit_entry_id = manager.get_branch()[-1].id
        session = open_runtime(workspace, manager)
        try:
            await session.refresh_edit_recovery()
        finally:
            await session.aclose()

        # Step 2: add a subsequent turn and compact with first_kept_entry_id after the edit.
        next_user = manager.append_message(UserMessage(content="Next turn after edit"))
        manager.append_message(AssistantMessage(content=[TextContent(text="Continued")]))
        manager.append_compaction(CompactionResult(
            summary="Summary of earlier edit",
            first_kept_entry_id=next_user.id,
            tokens_before=128,
        ))
        manager.flush()

        # Step 3: reopen from disk and verify TUI restores the pre-compaction card with ok + diff.
        reopened_manager = SessionManager.open(session_path, sessions_dir=tmp_path / "sessions")
        compacted_messages = reopened_manager.build_session_context().messages
        assert not any(
            isinstance(msg, AssistantMessage)
            and any(getattr(block, "id", None) == CALL_ID for block in msg.content)
            for msg in compacted_messages
        )
        reopened = open_runtime(workspace, reopened_manager)
        try:
            recovered = _recovered_edit_results(reopened)
            assert (edit_entry_id, CALL_ID) in recovered
            assert recovered[(edit_entry_id, CALL_ID)].status == "completed"
            assert recovered[(edit_entry_id, CALL_ID)].details["patch"] == PATCH

            mode = _make_mode()
            mode._session = reopened
            mode._add_user_message = lambda _text: None
            mode._rebuild_chat_from_messages()
            cards = [child for child in mode.chat_container.children if isinstance(child, ToolExecutionComponent)]
            assert len(cards) == 1
            rendered = "\n".join(cards[0].render(240))
            assert "结果未知" not in rendered
            assert "edit → ok" in rendered
            assert "-a = 1" in rendered
            assert "+a = 10" in rendered
        finally:
            await reopened.aclose()

    asyncio.run(scenario())


def test_stdio_abort_while_edit_retry_waits_for_file_lock_returns_cancelled_and_preserves_file(interrupted, monkeypatch):
    from agent_core.tools._mutation import file_mutation_lock

    target, manager, entry_id = interrupted

    async def scenario():
        entered_gate = asyncio.Event()

        def gate(context, _signal):
            if context.tool_call.name == "edit":
                entered_gate.set()

        wire = Wire()
        runtime = DesktopRuntime(lambda _: None)
        runtime._workspace = target.parent
        runtime._session = open_runtime(target.parent, manager, before_tool_call=gate)
        serving = wire.start(monkeypatch, runtime)
        scope = {"sessionId": manager.header.id, "assistantEntryId": entry_id, "toolCallId": CALL_ID}
        try:
            wire.send("check", "edit.check", **scope)
            checked = (await wire.response("check"))["result"]
            checked_result, = [msg for msg in checked["messages"] if msg["role"] == "toolResult"]
            assert checked_result["details"]["retryable"] is True

            entered_gate.clear()
            async with file_mutation_lock(str(target)):
                wire.send("retry", "edit.retry", **scope)
                await asyncio.wait_for(entered_gate.wait(), 2)
                await asyncio.sleep(0.05)
                assert "retry" not in wire.responses
                wire.send("abort", "run.abort")
                abort_resp = await wire.response("abort")
                assert abort_resp["result"]["aborted"] is True
                retry_resp = await asyncio.wait_for(wire.response("retry"), 2)
                assert retry_resp["result"]["result"]["status"] == "cancelled"
                retry_card, = [msg for msg in retry_resp["result"]["snapshot"]["messages"] if msg["role"] == "toolResult"]
                assert retry_card["details"]["code"] == "EDIT_RECOVERY_PENDING"
                assert retry_card["details"]["retryable"] is True
            assert target.read_bytes() == ORIGINAL
        finally:
            await wire.close(serving)

    asyncio.run(scenario())

