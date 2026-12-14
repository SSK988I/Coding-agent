"""Long-running application runtime exposed to the Electron desktop shell."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import os
from pathlib import Path
import time
from typing import Any, Awaitable, Callable, cast
import uuid

from agent_core import BeforeToolCallContext, BeforeToolCallResult, SessionManager
from agent_core.sandbox import (
    SandboxExecutionError,
    normalize_sandbox_backend,
    normalize_sandbox_filesystem_mode,
    normalize_sandbox_network_mode,
    resolve_canonical_workspace,
    validate_extra_paths,
)
from agent_core.session.ids import is_valid_session_id
from agent_core.session.types import SessionMessageEntry
from agent_llm import ImageContent, TextContent, ThinkingLevel, UserMessage, create_models
from agent_llm.image_utils import ImageInputError, validate_image_messages
from agent_llm.providers.deepseek_models import supports_native_web_search

from coding_agent.cli.main import _resolve_api_key_for
from coding_agent.core.agent_session import AgentSession, AgentSessionConfig
from coding_agent.core.config import get_agent_dir, get_auth_path, get_sessions_dir
from coding_agent.core.context_files import load_project_context_files
from coding_agent.core.credentials import CredentialStore
from coding_agent.core.providers import _all_providers, get_configured_models, normalize_model_id
from coding_agent.core.retry import RetryPolicy
from coding_agent.core.plan_mode import PlanModeError
from coding_agent.core.settings import SettingsManager, sandbox_policy_from_settings
from coding_agent.core.slash_commands import get_active_commands
from coding_agent.core.subagents import SubagentError
from coding_agent.desktop.protocol import PROTOCOL_VERSION, RpcError, to_jsonable
from coding_agent.desktop.attachments import (
    StoredAttachments, parse_file_attachments, parse_image_attachments,
    store_file_attachments, validate_attachment_budget,
)
from coding_agent.desktop.workbench import WorkspaceWorkbench
from coding_agent.desktop.side_conversations import SideConversations
from coding_agent.core.permissions import (
    PERMISSION_MODES, PermissionMode, requires_approval,
    is_approval_safe_shell_command as _is_default_approval_safe_shell_command,
)

EventEmitter = Callable[[dict[str, Any]], None]
_DESKTOP_COMMANDS = {
    "help": ("帮助", "查看桌面端可用命令"),
    "new": ("新会话", "创建一个新的会话"),
    "model": ("模型", "选择或切换当前模型"),
    "compact": ("压缩上下文", "压缩会话；/compact <下一阶段目标> 可定向整理"),
    "subagents": ("只读子代理", "查看、启动、审查或停止独立调查任务"),
    "clear": ("清空对话", "清空当前窗口和 Agent 上下文"),
    "session": ("会话状态", "查看当前会话统计信息"),
    "plan": ("计划模式", "进入 Plan Mode 或显示当前 Plan 操作"),
    "cancel-plan": ("取消规划", "退出 Plan Mode，不执行计划"),
    "execute-plan": ("执行计划", "执行最新的 Plan revision"),
    "memory": ("长期记忆", "查看和管理长期偏好、事实与项目经验"),
}


class _RunAttachmentPersistence:
    """Keep this run's attachment messages until their entries are durable."""

    def __init__(self, session: AgentSession, *, with_files: bool = False) -> None:
        self._session = session
        self._code = "ATTACHMENT_PERSISTENCE_FAILED" if with_files else "IMAGE_PERSISTENCE_FAILED"
        self._messages: dict[int, Any] = {}
        self._initial_messages = {id(message) for message in getattr(getattr(session, "state", None), "messages", [])}
        self._initial_entries = {
            entry.id for entry in getattr(getattr(session, "session_manager", None), "entries", [])
        }
        subscribe = getattr(session, "on_event", None)
        self._unsubscribe = cast(Callable[[], None], subscribe(self._on_event)) if callable(subscribe) else None

    def track(self, message: Any) -> None:
        content = getattr(message, "content", None)
        if (
            getattr(message, "role", None) in {"user", "toolResult"}
            and (getattr(message, "attachments", None)
                 or (isinstance(content, list) and any(isinstance(block, ImageContent) for block in content)))
        ):
            self._messages[id(message)] = message

    def _on_event(self, event: Any) -> None:
        if not isinstance(event, dict):
            return
        if event.get("type") == "message_end":
            self.track(event.get("message"))
        elif event.get("type") == "turn_end":
            for result in event.get("tool_results", []):
                self.track(result)

    def validate(self) -> None:
        for message in getattr(getattr(self._session, "state", None), "messages", []):
            if id(message) not in self._initial_messages:
                self.track(message)
        if not self._messages:
            return
        persisted_messages = {
            id(getattr(entry, "message", None))
            for entry in self._session.session_manager.entries if entry.id not in self._initial_entries
        }
        if not self._messages.keys() <= persisted_messages:
            raise RpcError(
                self._code,
                "本轮附件消息未成功保存到会话记录，请检查磁盘空间和写入权限后重试；未自动重新请求模型。",
            )
        # Subscribers can swallow append errors, and compaction can replace
        # live history. Check every retained message before forcing durability.
        try:
            self._session.session_manager.flush()
        except OSError as exc:
            raise RpcError(self._code, f"附件会话保存失败，请检查磁盘空间和写入权限后重试：{exc}") from exc

    def close(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()


class DesktopRuntime:
    """Own one live workspace/session and translate RPC commands to AgentSession."""

    def __init__(self, emit: EventEmitter, *, approval_timeout_seconds: float = 120.0) -> None:
        self._emit_raw = emit
        self._session: AgentSession | None = None
        self._workspace: Path | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._run_task: asyncio.Task[None] | None = None
        self._run_id: str | None = None
        self._seq = 0
        self._approvals: dict[str, asyncio.Future[bool]] = {}
        self._recovery_edit_entry: str | None = None
        self._approval_timeout_seconds = approval_timeout_seconds
        self._permission_mode: PermissionMode = cast(PermissionMode, SettingsManager().load().desktop_permission_mode)
        self._native_search_decision: tuple[str, bool] | None = None
        self._workbench: WorkspaceWorkbench | None = None
        self._side_conversations: SideConversations | None = None

    async def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method in {
            "run.start", "run.steer", "run.followUp", "mode.enterPlan", "plan.answer",
            "plan.cancel", "plan.execute", "plan.handoff", "session.clear", "session.compact",
            "model.select", "subagent.spawn", "workbench.chat.send", "edit.check", "edit.retry",
        } or (method == "workbench.chat.open" and not params.get("conversationId")) or (
            method == "workbench.chat.approve" and params.get("allowed") is True
        ):
            self._ensure_session_not_archived()
        if method.startswith("workbench."):
            return await self._workbench_request(method, params)
        if method in {"edit.check", "edit.retry"}:
            return await self._recover_edit(method, params)
        handlers: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
            "runtime.ping": self._ping,
            "workspace.open": self._workspace_open,
            "session.list": self._session_list,
            "session.new": self._session_new,
            "session.open": self._session_open,
            "session.archive": self._session_archive,
            "session.unarchive": self._session_unarchive,
            "session.snapshot": self._session_snapshot,
            "session.usage": self._session_usage,
            "session.clear": self._session_clear,
            "command.list": self._command_list,
            "model.list": self._model_list,
            "model.select": self._model_select,
            "run.start": self._run_start,
            "run.abort": self._run_abort,
            "run.steer": self._run_steer,
            "run.followUp": self._run_follow_up,
            "approval.resolve": self._approval_resolve,
            "permission.setMode": self._permission_set_mode,
            "mode.enterPlan": self._mode_enter_plan,
            "plan.answer": self._plan_answer,
            "plan.cancel": self._plan_cancel,
            "plan.execute": self._plan_execute,
            "plan.handoff": self._plan_handoff,
            "memory.status": self._memory_status,
            "memory.list": self._memory_list,
            "memory.conflicts": self._memory_conflicts,
            "memory.forget": self._memory_forget,
            "memory.remember": self._memory_remember,
            "memory.clear": self._memory_clear,
            "memory.setEnabled": self._memory_set_enabled,
            "memory.setAutoExtract": self._memory_set_auto_extract,
            "webSearch.status": self._web_search_status,
            "webSearch.setEnabled": self._web_search_set_enabled,
            "sandbox.status": self._sandbox_status,
            "sandbox.setConfig": self._sandbox_set_config,
            "session.compact": self._session_compact,
            "subagent.spawn": self._subagent_spawn,
            "subagent.list": self._subagent_list,
            "subagent.status": self._subagent_status,
            "subagent.wait": self._subagent_wait,
            "subagent.cancel": self._subagent_cancel,
            "runtime.dispose": self._dispose_command,
        }
        handler = handlers.get(method)
        if handler is None:
            raise RpcError("METHOD_NOT_FOUND", f"未知方法：{method}")
        try:
            return await handler(params)
        except SubagentError as exc:
            raise RpcError(exc.code, str(exc)) from exc

    async def _ping(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        return {
            "protocolVersion": PROTOCOL_VERSION, "status": "ready",
            "capabilities": ["plan_mode_v1", "memory_v1", "memory_v2", "web_search_v1", "context_pivot_v1", "readonly_subagents_v1", "desktop_permissions_v1", "shell_sandbox_v1"],
        }

    async def _workspace_open(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_path = params.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise RpcError("INVALID_PARAMS", "workspace.open 需要 path")
        workspace = Path(raw_path).expanduser().resolve()
        if not workspace.is_dir():
            raise RpcError("WORKSPACE_NOT_FOUND", f"目录不存在：{workspace}")
        session_id = params.get("sessionId")
        resume = bool(params.get("resume", True))
        await self._replace_session(workspace, session_id=session_id, resume=resume)
        return await self._workspace_payload_with_memory()

    async def _replace_session(
        self,
        workspace: Path,
        *,
        session_id: str | None = None,
        resume: bool = False,
    ) -> None:
        if self._session is not None and getattr(self._session, "is_compacting", False):
            raise RpcError("COMPACTION_IN_PROGRESS", "请先停止压缩，再切换会话")
        await self._stop_active_run()
        await self._dispose_session()

        settings_manager = SettingsManager()
        settings = settings_manager.load()
        self._permission_mode = cast(PermissionMode, settings.desktop_permission_mode)
        provider_id = settings.default_provider or "deepseek"
        providers = _all_providers()
        provider = next((item for item in providers if item.id == provider_id), None)
        if provider is None:
            provider = next((item for item in providers if item.id == "deepseek"), None)
        if provider is None and providers:
            provider = providers[0]
        if provider is None:
            raise RpcError("NO_PROVIDER", "没有可用的模型 Provider")

        available_models = provider.get_models()
        default_model_id = normalize_model_id(provider.id, settings.default_model)
        model = next((item for item in available_models if item.id == default_model_id), None)
        if model is None and available_models:
            model = available_models[0]
        if model is None:
            raise RpcError("NO_MODEL", f"Provider {provider.id} 没有可用模型")
        models = create_models()
        models.set_provider(provider)

        manager = self._select_session_manager(workspace, session_id=session_id, resume=resume)
        persisted = manager.build_session_context()
        if persisted.model:
            persisted_provider = persisted.model.get("provider")
            persisted_model_id = persisted.model.get("model_id")
            persisted_provider_obj = next((item for item in providers if item.id == persisted_provider), None)
            if persisted_provider_obj is not None:
                persisted_model_id = normalize_model_id(persisted_provider_obj.id, persisted_model_id)
                persisted_model = next(
                    (item for item in persisted_provider_obj.get_models() if item.id == persisted_model_id),
                    None,
                )
                if persisted_model is not None:
                    provider = persisted_provider_obj
                    model = persisted_model
                    models.set_provider(provider)

        reasoning_value = persisted.thinking_level or settings.thinking_level
        reasoning: ThinkingLevel | None = None
        if reasoning_value and reasoning_value != "off":
            reasoning = cast(ThinkingLevel, reasoning_value)

        agent_dir = get_agent_dir()
        try:
            context_files = load_project_context_files(str(workspace), agent_dir) or None
        except Exception:
            context_files = None

        config = AgentSessionConfig(
            model=model,
            cwd=str(workspace),
            session_manager=manager,
            get_api_key=lambda current_provider: _resolve_api_key_for(current_provider),
            reasoning=reasoning,
            context_files=context_files,
            before_tool_call=self._before_tool_call,
            permission_mode=self._permission_mode,
            before_native_web_search=self._before_native_web_search,
            retry_policy=RetryPolicy(
                enabled=settings.auto_retry,
                max_retries=settings.max_retries,
                initial_delay=settings.retry_initial_delay,
                max_delay=settings.retry_max_delay,
            ),
            settings_manager=settings_manager,
            theme_name=settings.theme,
            question_behavior="interactive",
            memory_configured=True,
            memory_enabled=settings.memory_enabled,
            memory_auto_extract=settings.memory_auto_extract,
            memory_user_id=settings.memory_user_id,
            memory_max_records=settings.memory_max_records,
            memory_token_budget=settings.memory_token_budget,
            web_search_enabled=settings.web_search_enabled,
            web_search_credential_resolver=lambda search_provider: _resolve_api_key_for(
                search_provider
            ),
            web_search_backend_name=settings.web_search_backend,
            web_search_max_results=settings.web_search_max_results,
            web_search_timeout_seconds=settings.web_search_timeout_seconds,
            sandbox_policy=sandbox_policy_from_settings(settings, workspace=str(workspace)),
        )
        self._workspace = workspace
        self._session = AgentSession(config)
        self._unsubscribe = self._session.on_event(self._on_session_event)
        self._workbench = WorkspaceWorkbench(workspace, self._session.session_manager.header.id, get_agent_dir() / "workbench")
        self._side_conversations = SideConversations(
            self._session, self._workbench.storage, self._publish, lambda: self._permission_mode,
        )

    async def _workbench_request(self, method: str, params: dict[str, Any]) -> Any:
        session = self._require_session()
        workbench = self._workbench
        if workbench is None or workbench.session_id != session.session_manager.header.id:
            raise RpcError("WORKBENCH_UNAVAILABLE", "请重新打开当前工作区")
        scope = {"workspacePath": str(workbench.workspace), "sessionId": workbench.session_id}
        if method == "workbench.scope":
            return scope
        if params.get("sessionId") != workbench.session_id or params.get("workspacePath") != str(workbench.workspace):
            raise RpcError("STALE_WORKSPACE", "工作区或会话已经切换，请重新打开工具")
        if method == "workbench.changes" and "runId" in params:
            if params.get("source") != "turn":
                raise RpcError("INVALID_PARAMS", "只有按轮次查看变更时可指定运行 ID")
            review = await asyncio.to_thread(workbench.turn_review, params["runId"])
            if review["entryId"] not in {entry.id for entry in session.session_manager.get_branch()}:
                raise RpcError("TURN_NOT_IN_BRANCH", "该轮变更不属于当前会话分支")
            return {**scope, **review}
        readers = {"workbench.files.list": workbench.list_files, "workbench.files.read": workbench.read_file, "workbench.changes": workbench.changes}
        if method in readers:
            result = await asyncio.to_thread(readers[method], params)
            return {**scope, **result}
        if method == "workbench.files.resolve":
            return {**scope, "absolutePath": str(workbench.path(params.get("path")))}
        side = self._side_conversations
        if side is None:
            raise RpcError("WORKBENCH_UNAVAILABLE", "侧边对话不可用")
        if method == "workbench.chat.list":
            return {**scope, "conversations": side.list()}
        if method == "workbench.chat.open":
            return {**scope, **side.open(params.get("conversationId"))}
        if method == "workbench.chat.send":
            return {**scope, **side.send(params.get("conversationId"), params.get("text"))}
        if method == "workbench.chat.stop":
            return {**scope, **await side.stop(params.get("conversationId"))}
        if method == "workbench.chat.approve":
            return side.resolve(params.get("conversationId"), params.get("approvalId"), params.get("allowed"))
        raise RpcError("METHOD_NOT_FOUND", f"未知工具栏方法：{method}")

    async def _capture_workbench(self, session: AgentSession, run_id: str) -> tuple[WorkspaceWorkbench, dict[str, Any], set[str]] | None:
        workbench = self._workbench
        if workbench is not None and workbench.session_id == session.session_manager.header.id:
            try:
                initial_entries = {entry.id for entry in session.session_manager.entries}
                return workbench, await workbench.capture(), initial_entries
            except Exception as exc:  # noqa: BLE001 - unavailable evidence must not stop the Agent
                self._publish("workbench.baselineFailed", {"message": str(exc)})
                self._publish("workbench.turnFailed", {"message": str(exc)}, run_id=run_id)
        return None

    @staticmethod
    def _turn_message_indices(session: AgentSession) -> dict[str, int]:
        branch = [entry for entry in session.session_manager.get_branch() if isinstance(entry, SessionMessageEntry)]
        cursor = len(branch) - 1
        result = {}
        # Match the effective transcript backwards. This handles compaction and
        # repeated equal messages/timestamps without assigning an old card to a
        # newer message or displaying a card whose message is no longer shown.
        for index in range(len(session.state.messages) - 1, -1, -1):
            message = session.state.messages[index]
            match = next((position for position in range(cursor, -1, -1) if branch[position].message is message), None)
            if match is None:
                match = next((position for position in range(cursor, -1, -1) if branch[position].message == message), None)
            if match is not None:
                result[branch[match].id] = index
                cursor = match - 1
        return result

    def _turn_changes_payload(self, session: AgentSession) -> dict[str, Any]:
        if self._workbench is None or self._workbench.session_id != session.session_manager.header.id:
            return {"turnChanges": []}
        try:
            indices = self._turn_message_indices(session)
            summaries = self._workbench.turn_summaries()
            return {"turnChanges": [{**summary, "afterMessageIndex": indices[summary["entryId"]]}
                                    for summary in summaries if summary.get("entryId") in indices]}
        except Exception as exc:  # noqa: BLE001 - a damaged review must not hide the conversation
            return {"turnChanges": [], "turnChangesError": str(exc)}

    async def _finish_workbench_turn(
        self, session: AgentSession, run_id: str,
        captured: tuple[WorkspaceWorkbench, dict[str, Any], set[str]] | None,
    ) -> None:
        if captured is None:
            return
        workbench, baseline, initial_entries = captured
        try:
            anchor = next((entry for entry in reversed(session.session_manager.get_branch())
                           if isinstance(entry, SessionMessageEntry) and entry.id not in initial_entries), None)
            if anchor is None:
                return
            session.session_manager.flush()
            summary = await workbench.finish_turn(run_id, baseline, anchor.id)
            if summary is not None:
                index = self._turn_message_indices(session).get(anchor.id)
                if index is not None:
                    summary = {**summary, "afterMessageIndex": index}
                self._publish("workbench.turnChanged", {"change": summary}, run_id=run_id)
        except Exception as exc:  # noqa: BLE001 - unavailable evidence must not change task outcome
            self._publish("workbench.turnFailed", {"message": str(exc)}, run_id=run_id)

    async def _finalize_run(
        self, session: AgentSession, run_id: str,
        captured: tuple[WorkspaceWorkbench, dict[str, Any], set[str]] | None,
        terminal: tuple[str, dict[str, Any]] | None,
    ) -> None:
        # Cancellation has already stopped the Agent. Finish its bounded review
        # before acknowledging shutdown or allowing navigation to another scope.
        finishing = asyncio.create_task(self._finish_workbench_turn(session, run_id, captured))
        try:
            while True:
                try:
                    await asyncio.shield(finishing)
                    break
                except asyncio.CancelledError:
                    if finishing.cancelled():
                        self._publish("workbench.turnFailed", {"message": "本轮变更记录已中断"}, run_id=run_id)
                        break
        finally:
            if terminal is not None:
                self._publish(terminal[0], terminal[1], run_id=run_id)
            if self._run_id == run_id:
                self._run_id = None
                self._run_task = None

    def _select_session_manager(
        self,
        workspace: Path,
        *,
        session_id: str | None,
        resume: bool,
    ) -> SessionManager:
        sessions_dir = get_sessions_dir()
        if session_id:
            available = SessionManager.list_sessions(
                cwd=str(workspace), sessions_dir=sessions_dir,
            )
            match = next((item for item in available if item.id == session_id), None)
            if match is None:
                raise RpcError("SESSION_NOT_FOUND", f"找不到会话：{session_id}")
            return SessionManager.open(match.path, sessions_dir=sessions_dir)
        if resume:
            recent = SessionManager.continue_recent(cwd=str(workspace), sessions_dir=sessions_dir)
            if recent is not None:
                return recent
        return SessionManager.create(cwd=str(workspace), sessions_dir=sessions_dir)

    async def _session_list(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        archived = params.get("archived", False)
        if not isinstance(archived, bool):
            raise RpcError("INVALID_PARAMS", "session.list 的 archived 必须是布尔值")
        workspace = self._require_workspace()
        infos = SessionManager.list_sessions(
            cwd=str(workspace), sessions_dir=get_sessions_dir(), archived=archived,
        )
        return [to_jsonable(item) for item in infos]

    async def _session_archive(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._set_session_archived(params, archived=True)

    async def _session_unarchive(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._set_session_archived(params, archived=False)

    def _set_session_archived(self, params: dict[str, Any], *, archived: bool) -> dict[str, Any]:
        session_id = params.get("sessionId")
        if (not isinstance(session_id, str) or session_id != session_id.strip()
                or not is_valid_session_id(session_id)):
            raise RpcError("INVALID_PARAMS", "归档操作需要有效的 sessionId")
        self._ensure_no_active_run("任务运行时不能更改会话归档状态")
        session = self._require_session()
        if session.subagents.has_active or (
            self._side_conversations is not None
            and any(record.task is not None and not record.task.done()
                    for record in self._side_conversations.records.values())
        ):
            raise RpcError("RUN_IN_PROGRESS", "请先停止子代理或侧边对话，再更改会话归档状态")
        workspace = self._require_workspace()
        sessions_dir = get_sessions_dir()
        match = next((item for item in SessionManager.list_sessions(
            cwd=str(workspace), sessions_dir=sessions_dir, archived=None,
        ) if item.id == session_id), None)
        if match is None:
            raise RpcError("SESSION_NOT_FOUND", f"找不到会话：{session_id}")
        try:
            manager = session.session_manager if session.session_manager.header.id == session_id else SessionManager.open(
                match.path, sessions_dir=sessions_dir,
            )
            manager.set_archived(archived)
        except (OSError, ValueError) as exc:
            raise RpcError("SESSION_ARCHIVE_FAILED", "无法保存会话归档状态，请重试") from exc
        payload = {"sessionId": session_id, "archived": archived}
        self._publish("session.archived" if archived else "session.unarchived", payload)
        return payload

    async def _session_new(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        workspace = self._require_workspace()
        await self._replace_session(workspace, resume=False)
        payload = await self._workspace_payload_with_memory()
        self._publish("session.changed", payload)
        return payload

    async def _session_open(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise RpcError("INVALID_PARAMS", "session.open 需要 sessionId")
        workspace = self._require_workspace()
        await self._replace_session(workspace, session_id=session_id)
        payload = await self._workspace_payload_with_memory()
        self._publish("session.changed", payload)
        return payload

    async def _session_snapshot(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        session = self._require_session()
        return {
            "sessionId": session.session_manager.header.id,
            "archived": self._current_session_archived(),
            "messages": to_jsonable(session.state.messages),
            "stats": to_jsonable(session.get_stats()),
            "collaborationMode": session.collaboration_mode,
            "planState": session.plan_state.to_payload(),
            "subagents": self._subagent_payload(session),
            "permissionMode": self._permission_mode,
            "webSearch": self._web_search_payload(session),
            "sandbox": await self._sandbox_payload_async(session),
            **self._turn_changes_payload(session),
        }

    async def _recover_edit(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_no_active_run("请先等待当前任务结束，再处理待恢复的编辑")
        session = self._require_session()
        if params.get("sessionId") != session.session_manager.header.id:
            raise RpcError("STALE_SESSION", "会话已经切换，请重新选择原编辑")
        entry_id, call_id = params.get("assistantEntryId"), params.get("toolCallId")
        if not isinstance(entry_id, str) or not entry_id.strip() or not isinstance(call_id, str) or not call_id.strip():
            raise RpcError("INVALID_PARAMS", "处理原编辑需要 assistantEntryId 和 toolCallId")
        self._recovery_edit_entry = entry_id
        try:
            if method == "edit.check":
                await session.refresh_edit_recovery(assistant_entry_id=entry_id, tool_call_id=call_id)
                return await self._session_snapshot({})
            result = await session.retry_edit(assistant_entry_id=entry_id, tool_call_id=call_id)
        finally:
            self._recovery_edit_entry = None
        return {"snapshot": await self._session_snapshot({}), "result": to_jsonable(result)}

    async def _session_usage(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not session_id.strip():
            raise RpcError("INVALID_PARAMS", "session.usage 需要非空 sessionId")
        session = self._require_session()
        current_id = session.session_manager.header.id
        if session_id != current_id:
            raise RpcError("STALE_SESSION", "会话已经切换，请重新打开用量分析")
        return {"sessionId": current_id, **to_jsonable(session.get_usage_analysis())}

    async def _session_clear(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        self._ensure_no_active_run("任务运行时不能清空会话")
        self._require_session().agent.reset()
        payload = await self._workspace_payload_with_memory()
        self._publish("session.changed", payload)
        return payload

    async def _command_list(self, params: dict[str, Any]) -> list[dict[str, str]]:
        del params
        return [
            {
                "name": command.name,
                "label": _DESKTOP_COMMANDS[command.name][0],
                "description": _DESKTOP_COMMANDS[command.name][1],
            }
            for command in get_active_commands()
            if command.name in _DESKTOP_COMMANDS
        ]

    def _available_models(self) -> list[Any]:
        credentials = CredentialStore(get_auth_path()).load()
        available = get_configured_models(stored_keys=credentials, env=dict(os.environ))
        session = self._require_session()
        if session.model and not any(
            model.id == session.model.id and model.provider == session.model.provider
            for model in available
        ):
            available.insert(0, session.model)
        return available

    async def _model_list(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        del params
        session = self._require_session()
        return [
            {
                "id": model.id,
                "name": model.name or model.id,
                "provider": model.provider,
                "input": list(model.input),
                "current": (
                    model.id == session.model.id
                    and model.provider == session.model.provider
                ),
            }
            for model in self._available_models()
        ]

    async def _model_select(self, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_no_active_run("任务运行时不能切换模型")
        model_id = params.get("modelId")
        provider_id = params.get("provider")
        if not isinstance(model_id, str) or not isinstance(provider_id, str):
            raise RpcError("INVALID_PARAMS", "model.select 需要 modelId 和 provider")
        model_id = normalize_model_id(provider_id, model_id)
        chosen = next(
            (
                model for model in self._available_models()
                if model.id == model_id and model.provider == provider_id
            ),
            None,
        )
        if chosen is None:
            raise RpcError("MODEL_NOT_FOUND", "模型不存在或 Provider 尚未配置凭据")
        self._require_session().set_model(chosen)
        payload = {
            "id": chosen.id,
            "name": chosen.name or chosen.id,
            "provider": chosen.provider,
            "input": list(chosen.input),
        }
        self._publish_stats()
        self._publish("webSearch.changed", self._web_search_payload(self._require_session()))
        self._publish("model.changed", payload)
        return payload

    async def _run_start(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._require_session()
        text = params.get("text")
        if not isinstance(text, str):
            raise RpcError("INVALID_PARAMS", "run.start 需要字符串 text")
        self._ensure_no_active_run("当前已有任务正在运行")
        images = parse_image_attachments(params.get("images", []))
        files = parse_file_attachments(params.get("files", []))
        validate_attachment_budget(files, images)
        if not text.strip() and not images and not files:
            raise RpcError("INVALID_PARAMS", "run.start 需要文字或文件附件")
        if images and "image" not in session.model.input:
            raise RpcError("IMAGE_INPUT_UNSUPPORTED", "当前模型不支持图片输入，请切换视觉模型")
        if text.lstrip().startswith("/"):
            raise RpcError("SLASH_COMMAND", "斜杠命令需要由桌面端处理，不能作为提示词发送给模型")
        # Reject invalid/oversized history synchronously so the renderer retains
        # the unsent draft. Core repeats this gate at each actual model request.
        history = getattr(getattr(session, "state", None), "messages", [])
        pending = UserMessage(content=[*([TextContent(text=text)] if text.strip() else []), *images])
        try:
            validate_image_messages([*history, pending], session.model)
        except ImageInputError as exc:
            raise RpcError(exc.code, str(exc)) from exc
        run_id = uuid.uuid4().hex
        stored = store_file_attachments(files, get_agent_dir() / "attachments", session.session_manager.header.id)
        self._run_id = run_id
        self._run_task = asyncio.create_task(self._drive_run(session, text, run_id, images=images, files=stored))
        if stored is not None:
            # A task cancelled before its coroutine first runs never enters its
            # finally block. Release unreferenced copies at the task boundary.
            self._run_task.add_done_callback(lambda _task: self._cleanup_unused_file_copies(session, stored))
        return {"accepted": True, "runId": run_id}

    @staticmethod
    def _cleanup_unused_file_copies(session: AgentSession, files: StoredAttachments) -> None:
        # An early Plan gate can reject before accepting a user message. A saved
        # or still-live message must retain its copies for restoration/recovery.
        references = [
            *getattr(getattr(session, "state", None), "messages", []),
            *(getattr(entry, "message", None) for entry in session.session_manager.entries),
        ]
        kept = any(
            any(item.get("path") == files.metadata[0]["path"] for item in getattr(message, "attachments", []))
            for message in references
        )
        if not kept:
            try:
                files.cleanup()
            except OSError:
                pass

    async def _mode_enter_plan(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        self._ensure_no_active_run("任务运行时不能切换协作模式")
        try:
            self._require_session().enter_plan_mode()
        except PlanModeError as exc:
            raise RpcError(exc.code, str(exc)) from exc
        return await self._workspace_payload_with_memory()

    async def _plan_answer(self, params: dict[str, Any]) -> dict[str, Any]:
        question_id = params.get("questionId")
        answer = params.get("answer")
        if not isinstance(question_id, str) or not isinstance(answer, str):
            raise RpcError("INVALID_PARAMS", "plan.answer 需要 questionId 和 answer")
        session = self._require_session()
        try:
            if self._run_task is not None and not self._run_task.done():
                await session.answer_plan_question(question_id, answer)
                return await self._workspace_payload_with_memory()
            run_id = uuid.uuid4().hex
            self._run_id = run_id
            self._run_task = asyncio.create_task(
                self._drive_plan_answer(session, question_id, answer, run_id)
            )
            return {"accepted": True, "runId": run_id}
        except PlanModeError as exc:
            raise RpcError(exc.code, str(exc)) from exc

    async def _drive_plan_answer(
        self, session: AgentSession, question_id: str, answer: str, run_id: str,
    ) -> None:
        self._publish("run.started", {"planAnswer": True}, run_id=run_id)
        attachments = _RunAttachmentPersistence(session)
        captured = None
        terminal = None
        try:
            captured = await self._capture_workbench(session, run_id)
            await session.answer_plan_question(question_id, answer)
            if session.agent.last_run_status != "cancelled":
                attachments.validate()
        except asyncio.CancelledError:
            terminal = ("run.cancelled", {})
        except (PlanModeError, RpcError) as exc:
            terminal = ("run.failed", {"code": exc.code, "message": str(exc)})
        except Exception as exc:  # noqa: BLE001 - runtime boundary
            terminal = ("run.failed", {"message": str(exc)})
        else:
            terminal = self._prompt_outcome(session)
        finally:
            attachments.close()
            await self._finalize_run(session, run_id, captured, terminal)

    async def _plan_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._require_session()
        if session.plan_state.phase != "awaiting_answer":
            self._ensure_no_active_run("任务运行时不能取消规划")
        plan_id = params.get("planId")
        if plan_id is not None and (not isinstance(plan_id, str) or not plan_id):
            raise RpcError("INVALID_PARAMS", "plan.cancel 需要有效 planId")
        if plan_id is None and session.plan_state.phase != "recovery_error":
            raise RpcError("INVALID_PARAMS", "plan.cancel 需要 planId")
        try:
            session.cancel_plan_mode(plan_id)
        except PlanModeError as exc:
            raise RpcError(exc.code, str(exc)) from exc
        return await self._workspace_payload_with_memory()

    async def _plan_execute(self, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_no_active_run("任务运行时不能重复执行计划")
        plan_id = params.get("planId")
        revision = params.get("revision")
        digest = params.get("digest")
        if (
            not isinstance(plan_id, str) or not isinstance(revision, int)
            or not isinstance(digest, str)
        ):
            raise RpcError("INVALID_PARAMS", "plan.execute 需要 planId、revision 和 digest")
        session = self._require_session()
        latest = session.plan_state.latest_revision
        if session.collaboration_mode != "plan" or session.plan_state.phase != "ready" or latest is None:
            raise RpcError("PLAN_NOT_READY", "当前没有可执行的计划")
        if plan_id != latest.plan_id or revision != latest.revision or digest != latest.digest:
            raise RpcError("STALE_PLAN_REVISION", "只能执行最新的 Plan revision")
        run_id = uuid.uuid4().hex
        self._run_id = run_id
        self._run_task = asyncio.create_task(
            self._drive_plan_execution(session, plan_id, revision, digest, run_id)
        )
        return {"accepted": True, "runId": run_id}

    async def _plan_handoff(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create and open a fresh session containing only the confirmed plan.

        The core writes the child, records the source handoff, and atomically
        reattaches this live AgentSession.  No second open/initialization step
        can strand the desktop after the source has been finalized.
        """
        self._ensure_no_active_run("任务运行时不能交接计划")
        plan_id = params.get("planId")
        revision = params.get("revision")
        digest = params.get("digest")
        if (
            not isinstance(plan_id, str) or not isinstance(revision, int)
            or not isinstance(digest, str)
        ):
            raise RpcError("INVALID_PARAMS", "plan.handoff 需要 planId、revision 和 digest")

        session = self._require_session()
        try:
            if self._side_conversations is not None:
                await self._side_conversations.close()
            session.handoff_plan_to_new_session(
                plan_id, revision, digest, attach=True,
            )
        except PlanModeError as exc:
            raise RpcError(exc.code, str(exc)) from exc
        finally:
            # Handoff can reject the revision after closing children. Rebind the
            # still-authoritative session on both success and failure.
            self._workbench = WorkspaceWorkbench(self._require_workspace(), session.session_manager.header.id, get_agent_dir() / "workbench")
            self._side_conversations = SideConversations(session, self._workbench.storage, self._publish, lambda: self._permission_mode)
        payload = await self._workspace_payload_async()
        self._publish("session.changed", payload)
        return payload

    async def _drive_plan_execution(
        self, session: AgentSession, plan_id: str, revision: int,
        digest: str, run_id: str,
    ) -> None:
        self._publish("run.started", {"planExecution": True}, run_id=run_id)
        attachments = _RunAttachmentPersistence(session)
        captured = None
        terminal = None
        try:
            captured = await self._capture_workbench(session, run_id)
            await session.execute_plan(
                plan_id, revision, digest, run_id=run_id, before_complete=attachments.validate,
            )
            if session.plan_state.phase == "failed":
                attachments.validate()
        except (PlanModeError, RpcError) as exc:
            terminal = ("run.failed", {"code": exc.code, "message": str(exc)})
        except asyncio.CancelledError:
            terminal = ("run.cancelled", {})
        except Exception as exc:  # noqa: BLE001 - runtime boundary
            terminal = ("run.failed", {"message": str(exc)})
        else:
            if session.plan_state.phase == "aborted":
                terminal = ("run.cancelled", {})
            elif session.plan_state.phase == "failed":
                terminal = ("run.failed", {"message": "计划执行失败"})
            else:
                terminal = ("run.completed", {"stats": to_jsonable(session.get_stats())})
        finally:
            attachments.close()
            await self._finalize_run(session, run_id, captured, terminal)

    async def _drive_run(
        self, session: AgentSession, text: str, run_id: str,
        *, images: list[ImageContent] | None = None, files: StoredAttachments | None = None,
    ) -> None:
        images = images or []
        attachments = _RunAttachmentPersistence(session, with_files=files is not None)
        captured = None
        terminal = None

        self._publish("run.started", {
            "text": text,
            "images": [{"data": image.data, "mime_type": image.mime_type} for image in images],
            **({"files": files.metadata} if files is not None else {}),
        }, run_id=run_id)
        try:
            captured = await self._capture_workbench(session, run_id)
            message = (
                UserMessage(content=[
                    *([TextContent(text=text)] if text.strip() else []),
                    *images,
                    *(files.content if files is not None else []),
                ], attachments=files.metadata if files is not None else [], source="prompt", message_id=uuid.uuid4().hex[:12])
                if images or files is not None else text
            )
            attachments.track(message)
            await session.prompt(message)
            if session.agent.last_run_status != "cancelled":
                attachments.validate()
        except asyncio.CancelledError:
            terminal = ("run.cancelled", {})
        except (PlanModeError, RpcError) as exc:
            terminal = ("run.failed", {"code": exc.code, "message": str(exc)})
        except Exception as exc:  # noqa: BLE001 - runtime boundary
            terminal = ("run.failed", {"message": str(exc)})
        else:
            terminal = self._prompt_outcome(session)
        finally:
            attachments.close()
            await self._finalize_run(session, run_id, captured, terminal)

    @staticmethod
    def _prompt_outcome(session: AgentSession) -> tuple[str, dict[str, Any]]:
        status = session.agent.last_run_status
        if status == "cancelled":
            return "run.cancelled", {}
        elif status == "failed":
            return "run.failed", {
                "message": session.agent.state.error_message or "模型回合失败",
            }
        return "run.completed", {"stats": to_jsonable(session.get_stats())}

    async def _run_abort(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        if self._session is not None and getattr(self._session, "is_compacting", False):
            self._session.abort_compaction()
            return {"aborted": True}
        if self._session is None or self._run_task is None or self._run_task.done():
            if self._session is not None and self._recovery_edit_entry is not None:
                await self._session.abort()
                return {"aborted": True}
            if self._session is not None and getattr(self._session, "subagents", None) is not None and self._session.subagents.has_active:
                await self._session.subagents.aclose()
                return {"aborted": True}
            return {"aborted": False}
        await self._abort_active_run()
        return {"aborted": True}

    async def _run_steer(self, params: dict[str, Any]) -> dict[str, Any]:
        text = params.get("text")
        if not isinstance(text, str) or not text.strip():
            raise RpcError("INVALID_PARAMS", "run.steer 需要非空 text")
        session = self._require_queueable_run(params)
        session.agent.steer(UserMessage(content=text, source="steer"))
        return {"queued": True}

    async def _run_follow_up(self, params: dict[str, Any]) -> dict[str, Any]:
        text = params.get("text")
        if not isinstance(text, str) or not text.strip():
            raise RpcError("INVALID_PARAMS", "run.followUp 需要非空 text")
        session = self._require_queueable_run(params)
        session.agent.follow_up(UserMessage(content=text, source="follow_up"))
        return {"queued": True}

    def _require_queueable_run(self, params: dict[str, Any]) -> AgentSession:
        session = self._require_session()
        for key in ("runId", "sessionId"):
            if key in params and (not isinstance(params[key], str) or not params[key]):
                raise RpcError("INVALID_PARAMS", f"{key} 必须是非空字符串")
        if self._run_task is None or self._run_task.done() or self._run_id is None:
            raise RpcError("NO_ACTIVE_RUN", "没有可接收补充指令的运行")
        if (
            ("runId" in params and params["runId"] != self._run_id)
            or ("sessionId" in params and params["sessionId"] != session.session_manager.header.id)
        ):
            raise RpcError("STALE_RUN", "运行或会话已变化，请刷新后重试")
        if not session.agent.is_accepting_messages:
            raise RpcError("RUN_NOT_ACCEPTING_MESSAGES", "当前运行正在准备、收尾或停止，不能接收补充指令")
        return session

    async def _before_tool_call(
        self,
        context: BeforeToolCallContext,
        signal: asyncio.Event,
    ) -> BeforeToolCallResult | None:
        if not requires_approval(
            self._permission_mode, context.tool_call.name, context.args,
            self._workspace, _is_default_approval_safe_shell_command,
        ):
            return None
        return await self._request_approval(context, signal)

    async def _permission_set_mode(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._require_session()
        self._ensure_no_active_run("请先停止当前任务，再切换访问权限")
        if self._side_conversations is not None and any(live.status == "running" for live in self._side_conversations.records.values()):
            raise RpcError("SIDE_CHAT_RUNNING", "请先停止侧边对话，再切换访问权限")
        if session.subagents.has_active:
            raise RpcError("SUBAGENT_RUNNING", "请先停止子代理，再切换访问权限")
        mode = params.get("mode")
        if not isinstance(mode, str) or mode not in PERMISSION_MODES:
            raise RpcError("INVALID_PARAMS", "mode 必须是 ask、auto 或 full_access")
        configured_manager = getattr(getattr(session, "_config", None), "settings_manager", None)
        settings_manager = configured_manager or SettingsManager()
        settings = replace(settings_manager.load(), desktop_permission_mode=mode)
        settings_manager.save(settings)
        self._permission_mode = cast(PermissionMode, mode)
        session.set_permission_mode(mode, persist=False)
        payload = {"sessionId": session.session_manager.header.id, "permissionMode": mode}
        self._publish("permission.changed", payload)
        return payload

    async def _before_native_web_search(self, signal: asyncio.Event) -> bool:
        session = self._session
        if session is None or signal.is_set() or not session.web_search_available:
            return False
        if self._permission_mode != "ask":
            return True
        run_id = self._run_id
        if run_id is None:
            return False
        if self._native_search_decision is not None and self._native_search_decision[0] == run_id:
            return self._native_search_decision[1]
        decision = await self._request_approval(None, signal)
        allowed = decision is None
        if signal.is_set():
            raise asyncio.CancelledError
        # Approval cleanup awaits. A stale approval cannot authorize a new
        # session/run, a submitted Plan, or a search switch disabled meanwhile.
        if self._session is not session or self._run_id != run_id or not session.web_search_available:
            return False
        self._native_search_decision = (run_id, allowed)
        return allowed

    def _assistant_entry_id(self, assistant: Any) -> str | None:
        if self._recovery_edit_entry:
            return self._recovery_edit_entry
        if self._session is None or assistant is None:
            return None
        manager = getattr(self._session, "session_manager", None)
        get_branch = getattr(manager, "get_branch", None)
        if not callable(get_branch):
            return None
        for entry in reversed(get_branch()):
            if getattr(entry, "message", None) is assistant:
                return entry.id
        return None

    async def _request_approval(
        self, context: BeforeToolCallContext | None, signal: asyncio.Event,
    ) -> BeforeToolCallResult | None:
        approval_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._approvals[approval_id] = future
        entry_id = self._assistant_entry_id(context.assistant_message) if context is not None else None
        self._publish(
            "approval.requested" if context is not None else "permission.networkRequested",
            {
                "approvalId": approval_id,
                "toolCallId": context.tool_call.id,
                "toolName": context.tool_call.name,
                "args": context.args,
                **({"assistantEntryId": entry_id} if entry_id else {}),
            } if context is not None else {
                "approvalId": approval_id,
                "message": "是否允许本次任务使用联网搜索？",
            },
        )
        signal_task = asyncio.create_task(signal.wait())
        try:
            done, _ = await asyncio.wait(
                {future, signal_task},
                timeout=self._approval_timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                self._publish(
                    "approval.expired",
                    {
                        "approvalId": approval_id,
                        "toolCallId": context.tool_call.id if context else None,
                        **({"assistantEntryId": entry_id} if entry_id else {}),
                    },
                )
                return BeforeToolCallResult(block=True, reason="工具审批已超时", status="timed_out")
            approved = future in done and future.result() and not signal.is_set()
            if approved:
                return None
            reason = "运行已停止" if signal.is_set() else "用户拒绝了工具执行"
            return BeforeToolCallResult(
                block=True, reason=reason, status="cancelled" if signal.is_set() else "blocked",
            )
        finally:
            signal_task.cancel()
            await asyncio.gather(signal_task, return_exceptions=True)
            self._approvals.pop(approval_id, None)
            if context is None:
                self._publish("permission.networkResolved", {"approvalId": approval_id})

    async def _approval_resolve(self, params: dict[str, Any]) -> dict[str, Any]:
        approval_id = params.get("approvalId")
        approved = params.get("approved")
        if not isinstance(approval_id, str) or not isinstance(approved, bool):
            raise RpcError("INVALID_PARAMS", "approval.resolve 需要 approvalId 和 approved")
        future = self._approvals.get(approval_id)
        if future is None or future.done():
            raise RpcError("APPROVAL_NOT_FOUND", "审批已失效或不存在")
        future.set_result(approved)
        return {"resolved": True}

    async def _session_compact(self, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_no_active_run("任务运行时不能手动压缩上下文")
        direction = params.get("direction")
        if direction is not None and (
            not isinstance(direction, str) or not direction.strip() or len(direction) > 2000
        ):
            raise RpcError("INVALID_PARAMS", "下一阶段目标需要 1–2000 个字符")
        session = self._require_session()
        result = (
            await session.compact("pivot", direction=direction)
            if direction is not None else await session.compact("manual")
        )
        if result.get("performed"):
            # Rehydrate the renderer from the same persisted context it will see
            # after a session switch. This replaces the transient progress card
            # with the durable compactionSummary record immediately.
            payload = await self._workspace_payload_with_memory()
            self._publish("session.changed", payload)
        return result

    @staticmethod
    def _subagent_payload(session: AgentSession) -> list[dict[str, Any]]:
        manager = getattr(session, "subagents", None)
        return manager.snapshot() if manager is not None else []

    async def _subagent_list(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        del params
        return self._require_session().subagents.snapshot()

    async def _subagent_status(self, params: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]]:
        task_id = params.get("taskId")
        if task_id is None:
            return self._require_session().subagents.snapshot()
        if not isinstance(task_id, str) or not task_id:
            raise RpcError("INVALID_PARAMS", "subagent.status 的 taskId 无效")
        return self._require_session().subagents.get(task_id)

    async def _subagent_wait(self, params: dict[str, Any]) -> dict[str, Any]:
        task_id = params.get("taskId")
        timeout = params.get("timeoutSeconds", 20)
        if not isinstance(task_id, str) or not task_id:
            raise RpcError("INVALID_PARAMS", "subagent.wait 需要 taskId")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
            raise RpcError("INVALID_PARAMS", "subagent.wait 的 timeoutSeconds 无效")
        return await self._require_session().subagents.wait(task_id, timeout)

    async def _subagent_spawn(self, params: dict[str, Any]) -> dict[str, Any]:
        task = params.get("task")
        purpose = params.get("purpose", "investigate")
        if not isinstance(task, str) or not isinstance(purpose, str):
            raise RpcError("INVALID_PARAMS", "subagent.spawn 需要 task 和可选 purpose")
        return self._require_session().subagents.spawn(task, purpose)

    async def _subagent_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        task_id = params.get("taskId")
        if not isinstance(task_id, str) or not task_id:
            raise RpcError("INVALID_PARAMS", "subagent.cancel 需要 taskId")
        return await self._require_session().subagents.cancel(task_id)

    async def _memory_status(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        overview = await self._require_session().memory_overview()
        if overview is None:
            raise RpcError("MEMORY_UNAVAILABLE", "当前运行未配置长期记忆")
        return self._memory_overview_payload(overview)

    @staticmethod
    def _memory_overview_payload(overview: Any) -> dict[str, Any]:
        return {
            "enabled": overview.enabled,
            "autoExtractEnabled": overview.auto_extract_enabled,
            "userId": overview.user_id,
            "projectId": overview.project_id,
            "globalCount": overview.global_count,
            "projectCount": overview.project_count,
            "conflictCount": overview.conflict_count,
            "pendingCount": overview.pending_count,
            "processingCount": overview.processing_count,
            "readyCount": overview.ready_count,
            "failedCount": overview.failed_count,
            "lastError": overview.last_error,
            "root": overview.root,
        }

    async def _memory_list(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        scope = params.get("scope")
        if scope not in {None, "global", "project"}:
            raise RpcError("INVALID_PARAMS", "memory.list scope 必须是 global 或 project")
        records = await self._require_session().memory_list(scope)
        return [
            {"scope": item_scope, "record": to_jsonable(record)}
            for item_scope, record in records
        ]

    async def _memory_conflicts(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        del params
        conflicts = await self._require_session().memory_conflicts()
        return [
            {"scope": scope, "conflict": to_jsonable(conflict)}
            for scope, conflict in conflicts
        ]

    def _ensure_memory_scope(self, params: dict[str, Any]) -> None:
        session = self._require_session()
        expected_workspace = params.get("workspacePath")
        expected_session = params.get("sessionId")
        if expected_workspace is not None:
            if not isinstance(expected_workspace, str) or not expected_workspace.strip():
                raise RpcError("INVALID_PARAMS", "workspacePath 必须是非空字符串")
            workspace = self._require_workspace()
            if expected_workspace != str(workspace):
                raise RpcError("STALE_WORKSPACE", "当前工作区已切换，请重新确认后再操作长期记忆")
        if expected_session is not None:
            if not isinstance(expected_session, str) or not expected_session.strip():
                raise RpcError("INVALID_PARAMS", "sessionId 必须是非空字符串")
            if expected_session != session.session_manager.header.id:
                raise RpcError("STALE_WORKSPACE", "当前会话已切换，请重新确认后再操作长期记忆")

    async def _memory_forget(self, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_no_active_run("任务运行时不能修改长期记忆")
        self._ensure_memory_scope(params)
        key = params.get("key")
        scope = params.get("scope")
        confirmed = params.get("confirmed")
        if not isinstance(key, str) or not key.strip():
            raise RpcError("INVALID_PARAMS", "memory.forget 需要 key")
        key = key.strip()
        if scope not in {None, "global", "project"}:
            raise RpcError("INVALID_PARAMS", "scope 必须是 global 或 project")
        if confirmed is not True:
            raise RpcError("CONFIRMATION_REQUIRED", "遗忘记忆需要显式确认")
        removed = await self._require_session().memory_forget(key, scope)
        memory = await self._memory_status({})
        self._publish("memory.changed", memory)
        return {"removed": removed, "memory": memory}

    async def _memory_remember(self, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_no_active_run("任务运行时不能修改长期记忆")
        self._ensure_memory_scope(params)
        content = params.get("content")
        scope = params.get("scope", "global")
        if not isinstance(content, str) or not content.strip():
            raise RpcError("INVALID_PARAMS", "memory.remember 需要 content")
        if scope not in {"global", "project"}:
            raise RpcError("INVALID_PARAMS", "scope 必须是 global 或 project")
        try:
            record = await self._require_session().memory_remember(
                content.strip(), scope=scope,
            )
        except (OSError, TypeError, ValueError) as exc:
            raise RpcError("MEMORY_REMEMBER_FAILED", str(exc)) from exc
        memory = await self._memory_status({})
        self._publish("memory.changed", memory)
        return {"record": to_jsonable(record), "memory": memory}

    async def _memory_clear(self, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_no_active_run("任务运行时不能清空长期记忆")
        self._ensure_memory_scope(params)
        all_scopes = params.get("allScopes")
        if not isinstance(all_scopes, bool) or params.get("confirmed") is not True:
            raise RpcError("CONFIRMATION_REQUIRED", "清空记忆需要范围和显式确认")
        count = await self._require_session().memory_clear(all_scopes=all_scopes)
        memory = await self._memory_status({})
        self._publish("memory.changed", memory)
        return {"count": count, "memory": memory}

    async def _memory_set_enabled(self, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_no_active_run("任务运行时不能切换长期记忆")
        self._ensure_memory_scope(params)
        enabled = params.get("enabled")
        if not isinstance(enabled, bool):
            raise RpcError("INVALID_PARAMS", "memory.setEnabled 需要 enabled")
        session = self._require_session()
        manager = session.settings_manager
        try:
            if manager is not None:
                manager.set_value("memory_enabled", "true" if enabled else "false")
            session.set_memory_enabled(enabled)
        except (OSError, TypeError, ValueError) as exc:
            raise RpcError("MEMORY_SETTINGS_FAILED", str(exc)) from exc
        payload = await self._memory_status({})
        self._publish("memory.changed", payload)
        return payload

    async def _memory_set_auto_extract(self, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_no_active_run("任务运行时不能切换自动提取")
        self._ensure_memory_scope(params)
        enabled = params.get("enabled")
        if not isinstance(enabled, bool):
            raise RpcError("INVALID_PARAMS", "memory.setAutoExtract 需要 enabled")
        session = self._require_session()
        manager = session.settings_manager
        try:
            if manager is not None:
                manager.set_value("memory_auto_extract", "true" if enabled else "false")
            session.set_memory_auto_extract(enabled)
        except (OSError, TypeError, ValueError) as exc:
            raise RpcError("MEMORY_SETTINGS_FAILED", str(exc)) from exc
        payload = await self._memory_status({})
        self._publish("memory.changed", payload)
        return payload

    async def _web_search_status(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        return self._web_search_payload(self._require_session())

    def _web_search_payload(self, session: Any) -> dict[str, Any]:
        # Availability is a capability/credential check, not the current enabled
        # state. Otherwise disabling Pro search could make it impossible to enable.
        native = supports_native_web_search(session.model)
        credential_provider = getattr(
            session, "web_search_credential_provider", session.model.provider if native else "zai-coding-cn",
        )
        configured = bool(_resolve_api_key_for(credential_provider))
        enabled = bool(getattr(session, "web_search_enabled", False))
        session_config = getattr(session, "_config", None)
        return {
            "enabled": enabled,
            "backend": getattr(session, "web_search_backend_label",
                               getattr(session_config, "web_search_backend_name", "zhipu-mcp")),
            "available": configured,
            "status": "idle" if enabled and configured else "disabled" if not enabled else "unavailable",
            "errorCode": None if configured else "WEB_SEARCH_NOT_CONFIGURED",
        }

    async def _web_search_set_enabled(self, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_no_active_run("任务运行时不能切换联网检索")
        enabled = params.get("enabled")
        if not isinstance(enabled, bool):
            raise RpcError("INVALID_PARAMS", "webSearch.setEnabled 需要 enabled")
        session = self._require_session()
        manager = session.settings_manager
        try:
            if manager is not None:
                manager.set_value("web_search_enabled", "true" if enabled else "false")
            await session.set_web_search_enabled(enabled)
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            raise RpcError("WEB_SEARCH_SETTINGS_FAILED", str(exc)) from exc
        payload = await self._web_search_status({})
        self._publish_stats()
        self._publish("webSearch.changed", payload)
        return payload

    def _sandbox_payload(self, session: Any, *, refresh: bool = False) -> dict[str, Any]:
        status_fn = getattr(session, "sandbox_status", None)
        if callable(status_fn):
            try:
                status = status_fn(refresh=refresh)
            except TypeError:
                status = status_fn()
            to_payload = getattr(status, "to_payload", None)
            if callable(to_payload):
                return cast(dict[str, Any], to_payload())
        import sys as _sys

        return {
            "enabled": False,
            "active": False,
            "available": False,
            "backend": None,
            "requestedBackend": "auto",
            "filesystemMode": "workspace_write",
            "networkMode": "restricted",
            "writablePaths": [],
            "platform": _sys.platform,
            "shellKind": "unknown",
            "reason": None,
            "errorCode": None,
        }

    async def _sandbox_payload_async(self, session: Any, *, refresh: bool = False) -> dict[str, Any]:
        async_status_fn = getattr(session, "async_sandbox_status", None)
        if callable(async_status_fn):
            status = await cast(Awaitable[Any], async_status_fn(refresh=refresh))
            to_payload = getattr(status, "to_payload", None)
            if callable(to_payload):
                return cast(dict[str, Any], to_payload())
        return await asyncio.to_thread(self._sandbox_payload, session, refresh=refresh)

    async def _sandbox_status(self, params: dict[str, Any]) -> dict[str, Any]:
        refresh = params.get("refresh", False)
        if not isinstance(refresh, bool):
            raise RpcError("INVALID_PARAMS", "refresh 必须是布尔值")
        session = self._require_session()
        return {
            "sessionId": session.session_manager.header.id,
            "sandbox": await self._sandbox_payload_async(session, refresh=refresh),
        }

    async def _sandbox_set_config(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._require_session()
        self._ensure_no_active_run("请先停止当前任务，再调整 Shell 沙箱设置")
        if self._side_conversations is not None and any(
            live.status == "running" for live in self._side_conversations.records.values()
        ):
            raise RpcError("SIDE_CHAT_RUNNING", "请先停止侧边对话，再调整 Shell 沙箱设置")
        if session.subagents.has_active:
            raise RpcError("SUBAGENT_RUNNING", "请先停止子代理，再调整 Shell 沙箱设置")

        current = session.sandbox_policy
        enabled = current.enabled
        filesystem_mode = current.filesystem_mode
        network_mode = current.network_mode
        writable_paths = current.writable_paths
        backend = current.backend
        docker_image = current.docker_image
        refresh = False

        if "enabled" in params:
            raw_enabled = params["enabled"]
            if not isinstance(raw_enabled, bool):
                raise RpcError("INVALID_PARAMS", "enabled 必须是布尔值")
            enabled = raw_enabled
        if "filesystemMode" in params:
            raw_fs = params["filesystemMode"]
            if not isinstance(raw_fs, str):
                raise RpcError("INVALID_PARAMS", "filesystemMode 必须是字符串")
            try:
                filesystem_mode = normalize_sandbox_filesystem_mode(raw_fs)
            except ValueError as exc:
                raise RpcError("INVALID_PARAMS", str(exc)) from exc
        if "networkMode" in params:
            raw_net = params["networkMode"]
            if not isinstance(raw_net, str):
                raise RpcError("INVALID_PARAMS", "networkMode 必须是字符串")
            try:
                network_mode = normalize_sandbox_network_mode(raw_net)
            except ValueError as exc:
                raise RpcError("INVALID_PARAMS", str(exc)) from exc
        if "writablePaths" in params:
            raw_paths = params["writablePaths"]
            if not isinstance(raw_paths, list) or not all(isinstance(p, str) for p in raw_paths):
                raise RpcError("INVALID_PARAMS", "writablePaths 必须是字符串数组")
            writable_paths = tuple(p.strip() for p in raw_paths if p.strip())
        if "backend" in params:
            raw_backend = params["backend"]
            if not isinstance(raw_backend, str):
                raise RpcError("INVALID_PARAMS", "backend 必须是字符串")
            try:
                backend = normalize_sandbox_backend(raw_backend)
            except ValueError as exc:
                raise RpcError("INVALID_PARAMS", str(exc)) from exc
        if "dockerImage" in params:
            raw_image = params["dockerImage"]
            if raw_image is not None and not isinstance(raw_image, str):
                raise RpcError("INVALID_PARAMS", "dockerImage 必须是字符串或 null")
            docker_image = raw_image.strip() or None if isinstance(raw_image, str) else None
        if "refresh" in params:
            raw_refresh = params["refresh"]
            if not isinstance(raw_refresh, bool):
                raise RpcError("INVALID_PARAMS", "refresh 必须是布尔值")
            refresh = raw_refresh

        updated = replace(
            current,
            enabled=enabled,
            filesystem_mode=filesystem_mode,
            network_mode=network_mode,
            writable_paths=writable_paths,
            backend=backend,
            docker_image=docker_image,
        )
        if updated.writable_paths:
            try:
                canonical_ws = resolve_canonical_workspace(str(self._require_workspace()))
                validate_extra_paths(
                    canonical_ws,
                    updated.writable_paths,
                    writable=True,
                )
            except SandboxExecutionError as exc:
                raise RpcError("INVALID_PARAMS", str(exc)) from exc

        should_refresh = (
            refresh
            or (updated.enabled and not current.enabled)
            or (updated.backend != current.backend)
            or (updated.docker_image != current.docker_image)
        )
        try:
            async_setter = getattr(session, "async_set_sandbox_policy", None)
            if callable(async_setter):
                status = await cast(
                    Awaitable[Any],
                    async_setter(updated, persist=True, refresh=should_refresh),
                )
            else:
                status = await asyncio.to_thread(
                    session.set_sandbox_policy,
                    updated,
                    persist=True,
                )
        except PlanModeError as exc:
            raise RpcError(exc.code, str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise RpcError("SANDBOX_SETTINGS_FAILED", str(exc)) from exc

        payload = {
            "sessionId": session.session_manager.header.id,
            "sandbox": status.to_payload(),
        }
        self._publish("sandbox.changed", payload)
        return payload

    async def _dispose_command(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        await self.dispose()
        return {"disposed": True}

    async def dispose(self) -> None:
        await self._stop_active_run()
        for future in self._approvals.values():
            if not future.done():
                future.set_result(False)
        self._approvals.clear()
        await self._dispose_session()

    async def _stop_active_run(self) -> None:
        if self._session is not None and self._run_task is not None and not self._run_task.done():
            await self._abort_active_run()
        self._run_task = None
        self._run_id = None

    async def _abort_active_run(self) -> None:
        """Prefer a balanced agent shutdown, then hard-cancel as a fallback.

        The grace window lets an approval hook return an aborted ToolResult so
        the persisted transcript never ends at a bare assistant tool call.
        """
        if self._session is None or self._run_task is None:
            return
        task = self._run_task
        await self._session.abort()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=0.75)
        except TimeoutError:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
        except asyncio.CancelledError:
            # The run may cancel itself while we await its shutdown. That is
            # not cancellation of the navigation/abort request awaiting it.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    async def _dispose_session(self) -> None:
        if self._side_conversations is not None:
            await self._side_conversations.close()
            self._side_conversations = None
        self._workbench = None
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self._session is not None:
            await self._session.aclose()
            self._session = None

    def _on_session_event(self, event: dict[str, Any]) -> None:
        event_type = str(event.get("type", "agent.event"))
        if event_type == "sandbox_changed":
            return
        if event_type == "memory_queue_changed":
            payload = {
                "pendingCount": event.get("pending_count", 0),
                "processingCount": event.get("processing_count", 0),
                "failedCount": event.get("failed_count", 0),
                "lastError": event.get("last_error"),
            }
            if "ready_count" in event:
                payload["readyCount"] = event["ready_count"]
            self._publish("memory.changed", payload)
            return
        if event_type == "message_update":
            raw = event.get("event") or {}
            payload = {
                "kind": raw.get("type"),
                "contentIndex": raw.get("content_index"),
                "delta": raw.get("delta"),
            }
        else:
            payload = {key: value for key, value in event.items() if key != "type"}
            if event_type == "message_end" and payload.pop("internal_retry", False):
                payload["internalRetry"] = True
            if event_type in {
                "tool_execution_start", "tool_execution_running",
                "tool_execution_update", "tool_execution_end",
            }:
                entry_id = payload.pop("assistant_entry_id", None)
                if isinstance(entry_id, str) and entry_id:
                    payload["assistantEntryId"] = entry_id
        self._publish(event_type, payload)
        if event_type in {"message_end", "turn_end", "agent_end", "auto_compaction_end", "compaction_end"}:
            self._publish_stats()

    def _publish_stats(self) -> None:
        if self._session is not None:
            self._publish("session.statsChanged", {"stats": to_jsonable(self._session.get_stats())})

    def _publish(self, event_type: str, payload: Any, *, run_id: str | None = None) -> None:
        self._seq += 1
        session_id = None
        if self._session is not None:
            session_id = self._session.session_manager.header.id
        self._emit_raw({
            "v": PROTOCOL_VERSION,
            "type": "event",
            "seq": self._seq,
            "timestamp": int(time.time() * 1000),
            "sessionId": session_id,
            "runId": run_id if run_id is not None else self._run_id,
            "event": {"type": event_type, "payload": to_jsonable(payload)},
        })

    def _workspace_payload(self, *, sandbox_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        session = self._require_session()
        memory = {
            "enabled": bool(getattr(session, "memory_enabled", False)),
            "autoExtractEnabled": bool(
                getattr(getattr(session, "memory_service", None), "auto_extract", False)
            ),
            "userId": getattr(getattr(session, "memory_identity", None), "user_id", None),
            "projectId": getattr(getattr(session, "memory_identity", None), "project_id", None),
        }
        return {
            "path": str(self._require_workspace()),
            "sessionId": session.session_manager.header.id,
            "archived": self._current_session_archived(),
            "model": to_jsonable(session.model),
            "thinkingLevel": session.thinking_level,
            "tools": [tool.name for tool in session.tools],
            "messages": to_jsonable(session.state.messages),
            "collaborationMode": session.collaboration_mode,
            "planState": session.plan_state.to_payload(),
            "memory": memory,
            "subagents": self._subagent_payload(session),
            "webSearch": self._web_search_payload(session),
            "sandbox": sandbox_payload if sandbox_payload is not None else self._sandbox_payload(session),
            "permissionMode": self._permission_mode,
            "stats": to_jsonable(session.get_stats()),
            **self._turn_changes_payload(session),
        }

    async def _workspace_payload_async(self) -> dict[str, Any]:
        session = self._require_session()
        sandbox = await self._sandbox_payload_async(session)
        return self._workspace_payload(sandbox_payload=sandbox)

    async def _workspace_payload_with_memory(self) -> dict[str, Any]:
        """Return a workspace snapshot with authoritative persisted memory counts."""
        payload = await self._workspace_payload_async()
        session = self._require_session()
        overview_fn = cast(
            Callable[[], Awaitable[Any]] | None,
            getattr(session, "memory_overview", None),
        )
        if not callable(overview_fn):
            return payload
        overview = await overview_fn()
        if overview is not None:
            payload["memory"] = self._memory_overview_payload(overview)
        return payload

    def _ensure_no_active_run(self, message: str) -> None:
        if self._session is not None and getattr(self._session, "is_compacting", False):
            raise RpcError("COMPACTION_IN_PROGRESS", "上下文压缩中，请先停止压缩")
        if self._recovery_edit_entry is not None:
            raise RpcError("RUN_IN_PROGRESS", message)
        if self._run_task is not None and not self._run_task.done():
            raise RpcError("RUN_IN_PROGRESS", message)

    def _current_session_archived(self) -> bool:
        manager = getattr(self._session, "session_manager", None)
        refresh = getattr(manager, "refresh_archived", None)
        try:
            archived = refresh() if callable(refresh) else getattr(getattr(manager, "header", None), "archived", False)
        except (OSError, ValueError) as exc:
            raise RpcError("SESSION_ARCHIVE_FAILED", "无法读取会话归档状态，请检查会话记录") from exc
        return archived is True

    def _ensure_session_not_archived(self) -> None:
        if self._current_session_archived():
            raise RpcError("SESSION_ARCHIVED", "此会话已归档，请先恢复会话后继续")

    def _require_workspace(self) -> Path:
        if self._workspace is None:
            raise RpcError("WORKSPACE_REQUIRED", "请先打开工作区")
        return self._workspace

    def _require_session(self) -> AgentSession:
        if self._session is None:
            raise RpcError("WORKSPACE_REQUIRED", "请先打开工作区")
        return self._session




def _is_read_only_bash_command(command: str) -> bool:
    """Compatibility alias retained for desktop protocol tests/extensions."""
    return _is_default_approval_safe_shell_command(command, os.getcwd())
