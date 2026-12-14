"""InteractiveMode — TUI chat interface.

Holds the TUI instance, manages the component tree, dispatches agent events
to UI updates, and handles slash commands.

Component tree:
    TUI
      ├─ chat_container      # message stream + tool cards
      ├─ status_container    # Loader spinner or empty spacer
      └─ editor              # input box (Editor component)

"""
from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

from agent_llm import ToolResultMessage
from agent_core import BeforeToolCallContext, BeforeToolCallResult
from agent_tui.components.select_list import SelectItem
from agent_tui import (
    Component,
    Container,
    Editor,
    Markdown,
    ProcessTerminal,
    Spacer,
    TUI,
    Text,
    get_markdown_theme,
    load_theme,
    matches_key,
)
from agent_tui.autocomplete import CombinedAutocompleteProvider

from coding_agent.core.agent_session import AgentSession
from coding_agent.core.config import get_auth_path, VERSION
from coding_agent.core.credentials import CredentialStore
from coding_agent.core.retry import RetryPolicy
from coding_agent.core.plan_mode import (
    PlanModeError,
    PlanQuestion,
    PlanQuestionOption,
    PlanRevision,
    call_hook,
)
from coding_agent.core.permissions import requires_approval, is_approval_safe_shell_command, normalize_permission_mode
from coding_agent.core.settings import SettingsManager
from coding_agent.modes.interactive.components.permission_menu import PermissionMenuComponent
from coding_agent.core.slash_commands import (
    BUILTIN_SLASH_COMMANDS,
    BuiltinSlashCommand,
    get_active_commands,
)
from coding_agent.modes.interactive.components.assistant_message import (
    AssistantMessageComponent,
)
from coding_agent.modes.interactive.components.footer import FooterComponent
from coding_agent.modes.interactive.components.login_dialog import (
    LoginDialogComponent,
)
from coding_agent.modes.interactive.components.model_selector import (
    ModelSelectorComponent,
)
from coding_agent.modes.interactive.components.plan_actions import (
    PlanActionsComponent,
    PlanModeMenuComponent,
)
from coding_agent.modes.interactive.components.plan_question import PlanQuestionComponent
from coding_agent.modes.interactive.components.status_indicator import (
    StatusIndicator,
    WorkingStatusIndicator,
    CompactionStatusIndicator,
    RetryStatusIndicator,
)
from coding_agent.modes.interactive.components.tool_execution import ToolExecutionComponent
from coding_agent.modes.interactive.components.user_message import UserMessageComponent
from coding_agent.modes.interactive.components.welcome import WelcomeComponent
from coding_agent.memory.types import MemoryScope

# ─── Authentication storage ───────────────────────────────────────────────

AUTH_FILE = get_auth_path()


def _credential_store_for(owner: Any) -> CredentialStore:
    """Resolve a store for full InteractiveMode and lightweight embedded instances."""
    store = getattr(owner, "_credential_store", None)
    if store is None or store.path != AUTH_FILE:
        store = CredentialStore(AUTH_FILE)
        owner._credential_store = store
    return store

_EDIT_RECOVERY_COMMANDS = (
    BuiltinSlashCommand("check-edits", "核对当前分支待恢复的编辑"),
    BuiltinSlashCommand("retry-edit", "按原编辑卡片的两个标识重试该次编辑"),
)


def _recovered_edit_results(session: AgentSession) -> dict[tuple[str, str], ToolResultMessage]:
    resolver = getattr(session, "recovered_edit_results", None)
    if callable(resolver):
        resolved = resolver()
        if isinstance(resolved, dict):
            return resolved
    results = {}
    for message in getattr(getattr(session, "state", None), "messages", ()):
        if not isinstance(message, ToolResultMessage) or message.tool_name != "edit" or not isinstance(message.details, dict):
            continue
        entry_id = message.details.get("assistantEntryId")
        if isinstance(entry_id, str) and entry_id:
            results[entry_id, message.tool_call_id] = message
    return results


class InteractiveMode:
    """Interactive TUI mode for the coding agent.

    Owns the TUI, component tree, and agent event -> UI mapping.
    """

    def __init__(self, session: AgentSession) -> None:
        self._session = session

        # ── Prompt templates (for /name args expansion) ─────────────────
        self._prompt_templates = getattr(session._config, "prompt_templates", None) or []

        # ── Theme ────────────────────────────────────────────────────────
        try:
            self.theme = load_theme(session.theme_name)
        except (FileNotFoundError, KeyError, ValueError):
            self.theme = load_theme("dark")
        self.md_theme = get_markdown_theme(self.theme)

        # ── Credentials ──────────────────────────────────────────────────
        self._credential_store = CredentialStore(AUTH_FILE)
        self._credentials = self._load_credentials()
        self._api_key: str | None = self._get_stored_key()

        # ── TUI + component tree ─────────────────────────────────────────
        self.terminal = ProcessTerminal()
        self.tui = TUI(self.terminal)
        self.chat_container = Container()
        self.status_container = Container()
        self.editor = Editor(self.tui, padding_x=1)
        self._footer = FooterComponent(session, self.theme)

        self.editor.on_submit = self._on_submit_callback
        self.tui.add_child(self.chat_container)
        self.tui.add_child(self.status_container)
        self.tui.add_child(self.editor)
        self.tui.add_child(self._footer)
        self.tui.set_focus(self.editor)

        # ── State ────────────────────────────────────────────────────────
        self._running = True
        self._is_responding = False

        # ── Streaming state ───────────────────────────────────────────────
        #: The streaming AssistantMessageComponent for the current turn, or None.
        self._streaming_component: AssistantMessageComponent | None = None
        #: Tool cards awaiting results, keyed by tool_call_id.
        self._pending_tools: dict[str, ToolExecutionComponent] = {}
        #: Alias kept for legacy code paths / clarity.
        self._tool_cards = self._pending_tools
        #: Historical tool cards keyed by (assistant_entry_id, tool_call_id) for in-place recovery updates.
        self._recovery_cards: dict[tuple[str, str], ToolExecutionComponent] = {}
        #: User message already rendered on screen before session_manager persists it.
        self._pending_user_message: str | None = None

        # ── Status indicator (working / compaction) ──────────────────────
        self._active_status_indicator: StatusIndicator | None = None

        # ── Interrupt state ───────────────────────────────────────────────
        #: Timestamp of the last Ctrl+C press; a second press within 500 ms quits.
        self._last_sigint_time: float = 0.0
        #: Strong refs for fire-and-forget background tasks (prevents GC).
        self._background_tasks: set = set()

        # ── Selector swap state ──────────────────────────────────────────
        #: The currently-mounted selector/dialog replacing the editor, or None.
        #: Either a ModelSelectorComponent or a LoginDialogComponent (duck-typed
        #: via handle_input + render + focused).
        self._current_selector: Any = None
        self._displayed_plan_key: tuple[Any, ...] | None = None
        self._is_submitting_plan = False
        self._subagent_cards: dict[str, Any] = {}
        self._session_unsubscribe = self._session.on_event(self._on_session_event)
        self._permission_lock = asyncio.Lock()
        self._permission_native_decision: tuple[asyncio.Event, bool] | None = None
        self._prior_tool_hook = session._config.before_tool_call
        self._prior_native_search_hook = session._config.before_native_web_search
        mode = session.permission_mode or (session.settings_manager or SettingsManager()).load().tui_permission_mode
        session.set_permission_mode(normalize_permission_mode(mode), persist=False)
        session._config.before_tool_call = self._before_tool_call
        session._config.before_native_web_search = self._before_native_web_search

    async def _before_tool_call(
        self, context: BeforeToolCallContext, signal: asyncio.Event,
    ) -> BeforeToolCallResult | None:
        previous = await call_hook(self._prior_tool_hook, context, signal)
        if previous is not None and previous.block:
            return previous
        if not requires_approval(
            self._session.permission_mode or "ask", context.tool_call.name, context.args,
            Path(self._session.cwd), is_approval_safe_shell_command,
        ):
            return previous
        detail = context.args.get("command", context.args.get("path", context.args.get("query", "")))
        allowed = await self._ask_permission(f"工具审批 · {context.tool_call.name}", str(detail), signal)
        return None if allowed else BeforeToolCallResult(
            block=True, reason="运行已停止" if signal.is_set() else "用户未批准工具执行",
            status="cancelled" if signal.is_set() else "blocked",
        )

    async def _before_native_web_search(self, signal: asyncio.Event) -> bool:
        session = self._session
        if signal.is_set() or not session.web_search_available:
            return False
        if self._prior_native_search_hook is not None and not await self._prior_native_search_hook(signal):
            return False
        if self._session is not session or signal.is_set() or not session.web_search_available:
            return False
        if session.permission_mode != "ask":
            return True
        run_signal = session.agent.signal or signal
        if self._permission_native_decision is not None and self._permission_native_decision[0] is run_signal:
            return self._permission_native_decision[1]
        allowed = await self._ask_permission("联网审批", "是否允许本次任务使用联网搜索？拒绝后继续处理已有内容。", signal)
        if self._session is not session or signal.is_set() or not session.web_search_available:
            return False
        self._permission_native_decision = (run_signal, allowed)
        return allowed

    async def _ask_permission(self, title: str, detail: str, signal: asyncio.Event) -> bool:
        async with self._permission_lock:
            if signal.is_set():
                return False
            future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            def resolve(value: str) -> None:
                if not future.done():
                    future.set_result(value == "allow")
            detail = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", detail)[:2000]
            selector = PermissionMenuComponent(self.theme, title, detail, [
                SelectItem(value="deny", label="拒绝本次", description="不执行该操作"),
                SelectItem(value="allow", label="允许本次", description="仅批准这一次请求"),
            ], resolve, lambda: resolve("deny"))
            self._swap_editor_for(selector)
            stopped = asyncio.create_task(signal.wait())
            try:
                done, _ = await asyncio.wait({future, stopped}, timeout=120, return_when=asyncio.FIRST_COMPLETED)
                return future in done and future.result() and not signal.is_set()
            finally:
                stopped.cancel()
                await asyncio.gather(stopped, return_exceptions=True)
                if not future.done():
                    future.cancel()
                if self._current_selector is selector:
                    self._restore_editor()

    def _cmd_permissions(self, arg: str = "") -> None:
        if self._is_responding or self._session.is_processing or self._session.subagents.has_active:
            self._add_system_message("请先停止当前任务或子代理，再切换访问权限。")
            return
        if not arg.strip():
            def select(value: str) -> None:
                self._restore_editor()
                self._cmd_permissions(value)
            self._swap_editor_for(PermissionMenuComponent(
                self.theme, "访问权限", "Alt+P 快速切换 bypass permissions", [
                    SelectItem(value="ask", label="请求批准", description="外部编辑、联网和风险操作需要确认"),
                    SelectItem(value="auto", label="帮我批准", description="仅对检测到的风险操作请求批准"),
                    SelectItem(value="full_access", label="bypass permissions on", description="跳过工具审批"),
                ], select, self._restore_editor, selected=self._session.permission_mode,
            ))
            return
        try:
            mode = normalize_permission_mode(arg)
            self._session.set_permission_mode(mode)
        except (OSError, ValueError, PlanModeError) as exc:
            self._add_system_message(f"权限切换失败：{exc}")
            return
        self._add_system_message("bypass permissions on" if mode == "full_access"
                                 else "bypass permissions off · " + ("帮我批准" if mode == "auto" else "请求批准"))
        self._refresh_footer()

    def _cmd_sandbox(self, arg: str = "") -> None:
        from dataclasses import replace as dc_replace
        from agent_core.sandbox import (
            normalize_sandbox_backend,
            normalize_sandbox_filesystem_mode,
            normalize_sandbox_network_mode,
        )

        raw = arg.strip()
        lowered = raw.lower()
        if lowered in {"status", "refresh"}:
            status = self._session.sandbox_status(refresh=True)
            state_label = (
                f"已启用（运行中：{status.backend}）" if status.active
                else f"已启用但不可用（{status.reason or status.error_code}）" if status.enabled
                else f"已关闭（可用后端：{status.backend or '无'}）"
            )
            fs_label = "只读（read_only）" if status.filesystem_mode == "read_only" else "工作区可写（workspace_write）"
            net_label = "限制出站（restricted）" if status.network_mode == "restricted" else "允许出站（allowed）"
            lines = [
                f"Shell 操作系统沙箱：{state_label}",
                f"- 文件权限：{fs_label}",
                f"- 出站网络：{net_label}",
                f"- 平台 / Shell：{status.platform} / {status.shell_kind}",
            ]
            if status.writable_paths:
                lines.append(f"- 额外可写路径：{', '.join(status.writable_paths)}")
            if status.reason:
                lines.append(f"- 诊断：{status.reason}")
            self._add_assistant_text("\n".join(lines))
            self._refresh_footer()
            return

        status = self._session.sandbox_status()

        if self._is_responding or self._session.is_processing or self._session.subagents.has_active:
            self._add_system_message("请先停止当前任务或子代理，再调整 Shell 沙箱设置。")
            return

        if not raw:
            subtitle = (
                f"当前：{'已启用' if status.enabled else '已关闭'} · "
                f"后端：{status.backend or '不可用'} · "
                f"网络：{'断网' if status.network_mode == 'restricted' else '允许出站'}"
            )
            def select(value: str) -> None:
                self._restore_editor()
                self._cmd_sandbox(value)
            selected = (
                "off" if not status.enabled
                else "ro" if status.filesystem_mode == "read_only"
                else "rw"
            )
            self._swap_editor_for(PermissionMenuComponent(
                self.theme, "Shell 操作系统沙箱", subtitle, [
                    SelectItem(value="off", label="关闭沙箱", description="Shell 命令按宿主系统权限运行"),
                    SelectItem(value="rw", label="工作区可写（推荐）", description="仅工作区与临时目录可写，默认断网并屏蔽敏感路径"),
                    SelectItem(value="ro", label="工作区只读", description="工作区只读、仅临时目录可写，默认断网"),
                    SelectItem(
                        value="net-on" if status.network_mode == "restricted" else "net-off",
                        label="允许沙箱出站联网" if status.network_mode == "restricted" else "恢复沙箱默认断网",
                        description="仅切换沙箱内出站网络策略，保持文件与凭据隔离",
                    ),
                ], select, self._restore_editor, selected=selected,
            ))
            return

        current = self._session.sandbox_policy
        should_refresh = False
        try:
            if lowered in {"on", "enable", "true"}:
                updated = dc_replace(current, enabled=True)
                should_refresh = True
            elif lowered in {"off", "disable", "false"}:
                updated = dc_replace(current, enabled=False)
            elif lowered in {"ro", "read_only", "read-only", "readonly"}:
                updated = dc_replace(current, enabled=True, filesystem_mode="read_only")
                should_refresh = not current.enabled
            elif lowered in {"rw", "workspace_write", "workspace-write"}:
                updated = dc_replace(current, enabled=True, filesystem_mode="workspace_write")
                should_refresh = not current.enabled
            elif lowered in {"net-off", "net-restricted", "offline"}:
                updated = dc_replace(current, network_mode="restricted")
            elif lowered in {"net-on", "net-allowed", "online"}:
                updated = dc_replace(current, network_mode="allowed")
            elif lowered.startswith("mode "):
                mode_val = normalize_sandbox_filesystem_mode(raw.split(None, 1)[1])
                updated = dc_replace(current, enabled=True, filesystem_mode=mode_val)
                should_refresh = not current.enabled
            elif lowered.startswith("network "):
                net_val = normalize_sandbox_network_mode(raw.split(None, 1)[1])
                updated = dc_replace(current, network_mode=net_val)
            elif lowered.startswith("backend "):
                backend_val = normalize_sandbox_backend(raw.split(None, 1)[1])
                updated = dc_replace(current, backend=backend_val)
                should_refresh = True
            else:
                self._add_system_message(
                    "用法：/sandbox [status|refresh|on|off|ro|rw|net-off|net-on|backend <name>]"
                )
                return
            next_status = self._session.set_sandbox_policy(updated, refresh=should_refresh)
        except (OSError, ValueError, PlanModeError) as exc:
            self._add_system_message(f"沙箱设置更新失败：{exc}")
            return

        if not next_status.enabled:
            self._add_system_message("Shell 沙箱已关闭。")
        elif next_status.active:
            fs_text = "只读" if next_status.filesystem_mode == "read_only" else "工作区可写"
            net_text = "断网" if next_status.network_mode == "restricted" else "允许联网"
            self._add_system_message(
                f"Shell 沙箱已启用（后端：{next_status.backend}，文件：{fs_text}，网络：{net_text}）。"
            )
        else:
            self._add_system_message(
                f"Shell 沙箱已启用，但当前环境不可用（{next_status.reason or next_status.error_code}），"
                "Shell 执行将被阻止直至可用或关闭沙箱。"
            )
        self._refresh_footer()

    def _on_session_event(self, event: dict) -> None:
        """Refresh display facts at session boundaries, not on every delta."""
        if event.get("type") in {
            "agent_start", "agent_end", "message_end", "turn_end",
            "compaction_start", "compaction_end", "auto_compaction_start", "auto_compaction_end",
            "bash_execution", "collaboration_mode_changed", "plan_state_changed", "plan.stateChanged",
            "sandbox_changed",
        }:
            self._footer.invalidate()
            self.tui.request_render()
        if event.get("type") == "subagent.stateChanged":
            self._render_subagents(event.get("tasks", []))

    def _render_subagents(self, tasks: list[dict] | None = None) -> None:
        from coding_agent.modes.interactive.components.subagent import SubagentComponent
        if tasks is None:
            tasks = self._session.subagents.snapshot()
        cards = self._subagent_cards
        active_ids = {task["taskId"] for task in tasks}
        for task_id in list(cards):
            if task_id not in active_ids:
                self.chat_container.remove_child(cards.pop(task_id))
        for task in tasks:
            task_id = task["taskId"]
            if task_id in cards:
                cards[task_id].update(task)
            else:
                cards[task_id] = SubagentComponent(task)
                self._add_to_chat(cards[task_id])
        self.tui.request_render()

    def _spawn(self, coro):
        """Schedule a fire-and-forget coroutine, keeping a strong reference.

        The asyncio loop only holds a weak reference to tasks, so an unreferenced
        task can be garbage-collected mid-flight. We track it until completion.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return None
        task = loop.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._on_background_task_done)
        return task

    def _on_background_task_done(self, task: asyncio.Task[Any]) -> None:
        """Release a fire-and-forget task and surface unexpected failures."""
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        if error is None:
            return
        try:
            self._add_system_message(self.theme.fg("error", f"错误：{error}"))
            self.tui.request_render()
        except Exception:
            # The UI may already be tearing down.  The exception was still
            # retrieved above, so asyncio will not emit an orphan-task warning.
            pass

    # ── Interrupt handling ─────────────────────────────────────────────────

    def _on_escape(self) -> bool | None:
        """Esc handler wired into the editor.

        Aborts streaming when responding; aborts an in-flight compaction when a
        compaction indicator is active. Returns True to consume the key.
        """
        if self._is_responding:
            self._spawn(self._session.abort())
            return True
        active = self._active_status_indicator
        if active is not None and getattr(active, "kind", None) == "compaction":
            self._session.abort_compaction()
            return True
        if getattr(self._session, "subagents", None) is not None and self._session.subagents.has_active:
            self._spawn(self._session.subagents.aclose())
            return True
        return None

    def _clear_editor(self) -> None:
        """Clear the editor text after a single Ctrl+C."""
        self.editor.set_text("")
        self.tui.request_render()

    # ── Autocomplete (slash command names) ──────────────────────────────

    def _setup_autocomplete(self) -> None:
        """Build the slash-command-name autocomplete provider and wire it.

        Command-name prefix matching only (``/`` → list commands, ``/th`` →
        filter). Per-command argument completion is NOT wired here:
        ``/model`` uses an inline selector (see :meth:`_open_model_selector`)
        and ``/thinking`` was removed in favor of the Alt+T hotkey.

        Prompt templates (``/tplname args``) and skill invocations
        (``/skill:name``) are appended so they appear in completion and are
        dispatched by :meth:`_on_submit` / :meth:`_handle_skill_command`.
        """

        from coding_agent.modes.interactive.autocomplete_manager import AutocompleteManager

        # Clone so we don't mutate the shared BUILTIN_SLASH_COMMANDS list.
        commands = [
            BuiltinSlashCommand(name=cmd.name, description=cmd.description, active=cmd.active)
            for cmd in (*get_active_commands(), *_EDIT_RECOVERY_COMMANDS)
        ]
        # Prompt templates: surfaced as /name for completion + expansion.
        for tpl in self._prompt_templates:
            # Avoid clashing with a real builtin command of the same name.
            if not any(c.name == tpl.name for c in commands):
                commands.append(BuiltinSlashCommand(
                    name=tpl.name,
                    description=tpl.description or "提示词模板",
                ))
        # Skills: surfaced as /skill:<name> for explicit invocation.
        for skill in self._skills_for_command():
            cmd_name = f"skill:{skill.name}"
            if not any(c.name == cmd_name for c in commands):
                commands.append(BuiltinSlashCommand(
                    name=cmd_name,
                    description=skill.description or "技能",
                ))
        provider = CombinedAutocompleteProvider(commands)
        self._autocomplete = AutocompleteManager(self.tui, self.editor, provider)

    def _skills_for_command(self) -> list:
        """Return the skills available for ``/skill:name`` invocation."""
        return getattr(self._session._config, "skills", None) or []

    # ── Bash passthrough (the ! command) ──────────────────────────────────

    async def _handle_bash_command(self, command: str, excluded: bool) -> None:
        """Run a shell command directly via session.run_bash and render the result.

        Shows the command, runs it, renders the output as a code block, and
        records the result in the session. No streaming output or border color.
        """
        prefix = "!!" if excluded else "!"
        self._add_assistant_text(f"`{prefix} {command}`")

        self._show_status_indicator(WorkingStatusIndicator(self.tui, "running...", self.theme))
        try:
            result = await self._session.run_bash(command, exclude_from_context=excluded)
        finally:
            self._clear_status_indicator()
            self.tui.request_render()

        if "error" in result:
            self._add_system_message(self.theme.fg("error", f"错误：{result['error']}"))
            return

        output = result.get("output", "") or "(no output)"
        exit_code = result.get("exit_code", 0)
        truncated = result.get("truncated", False)
        timed_out = result.get("timed_out", False)

        # Render as a fenced code block + status footer.
        block = f"```\n{output.rstrip()}\n```"
        footer_parts: list[str] = []
        if exit_code != 0:
            footer_parts.append(self.theme.fg("error", f"exit {exit_code}"))
        if timed_out:
            footer_parts.append(self.theme.fg("warning", "timed out"))
        if truncated:
            footer_parts.append(self.theme.fg("dim", "truncated"))
        if excluded:
            footer_parts.append(self.theme.fg("dim", "excluded from context"))
        footer = " · ".join(footer_parts)
        if footer:
            block += f"\n\n{footer}"
        self._add_assistant_text(block)

    # ── Submit (stdin thread -> main loop) ────────────────────────────────

    def _on_submit_callback(self, text: str) -> None:
        """Called from stdin reader thread. Hop to event loop."""
        loop = self.tui._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._schedule_submit, text)

    def _schedule_submit(self, text: str) -> None:
        self._spawn(self._on_submit(text))

    async def _on_submit(self, text: str) -> None:
        """Handle user input submission."""
        if not text.strip() or self._is_responding:
            return

        # Check for slash commands.
        if text.startswith("/"):
            if await self._handle_command(text):
                return
            # Prompt template expansion: /name args → template content.
            if self._prompt_templates:
                from coding_agent.core.prompt_templates import expand_prompt_template
                expanded = expand_prompt_template(text, self._prompt_templates)
                if expanded != text:
                    # Show the expanded prompt as the user message, then run it.
                    self._pending_user_message = expanded
                    self._add_user_message(expanded)
                    self._is_responding = True
                    self.editor.disable_submit = True
                    try:
                        await self._respond(expanded)
                    finally:
                        self._pending_user_message = None
                        self._is_responding = False
                        self.editor.disable_submit = False
                        self._refresh_footer()
                    return
            self._add_user_message(text)
            err = f"未知命令：`{text}`\n\n输入 `/help` 查看可用命令。"
            self._add_assistant_text(err)
            return

        # Bash passthrough: "!cmd" runs a shell command directly (no LLM).
        # "!!cmd" excludes the result from LLM context (display-only).
        stripped = text.lstrip()
        if stripped.startswith("!"):
            is_excluded = stripped.startswith("!!")
            command = stripped[2:].strip() if is_excluded else stripped[1:].strip()
            if command:
                if self._is_responding:
                    self._add_system_message("命令执行中，请先按 Esc 中断当前响应。")
                    return
                await self._handle_bash_command(command, is_excluded)
                return
            # Bare "!" with no command → fall through to normal message.

        # Normal message.
        self._pending_user_message = text
        self._add_user_message(text)
        self._is_responding = True
        self.editor.disable_submit = True
        try:
            await self._respond(text)
        finally:
            self._pending_user_message = None
            self._is_responding = False
            self.editor.disable_submit = False
            self._refresh_footer()

    # ── Agent response ────────────────────────────────────────────────────

    async def _respond(self, prompt: Any) -> None:
        """Drive one agent prompt cycle with streaming UI updates.

        Uses the single-component model: one ``AssistantMessageComponent``
        created on ``message_start`` and rebuilt on every ``message_update``.
        No incremental delta accumulation — the full partial message drives
        each re-render, so the layout stays stable.
        """
        key = self._effective_api_key()
        if not key and not self._session._config.get_api_key:
            self._pending_user_message = None
            env_var = self._provider_env_var_for_current_session() or "(provider env var)"
            self._add_system_message(
                f"未配置 API key。用 /login 登录或设置 {env_var} 环境变量。")
            return

        # Streaming state is created lazily by _handle_message_start; reset it.
        self._streaming_component = None
        self._pending_tools.clear()

        # Subscribe to agent events for this turn.
        unsub = self._session.on_event(self._on_agent_event)

        try:
            await self._session.prompt(prompt)
        except Exception as e:
            self._add_system_message(self.theme.fg("error", f"错误：{e}"))
        finally:
            unsub()
            self._pending_user_message = None
            # If the run aborted before any message_start, drop any orphan.
            if self._streaming_component is not None:
                self.chat_container.remove_child(self._streaming_component)
                self._streaming_component = None
            self._pending_tools.clear()
            self._clear_status_indicator()
            # prompt() removes temporary memory context after agent_end.
            self._footer.invalidate()
            self.tui.request_render()

    # ── Agent event -> UI mapping ─────────────────────────────────────────

    def _on_agent_event(self, event: dict) -> None:
        """Map agent events to TUI component updates (single dispatch)."""
        etype = event.get("type")

        if etype == "edit_recovery_updated":
            self._handle_edit_recovery_updated(event)
        elif etype == "agent_start":
            self._pending_tools.clear()
            label = (
                "正在整理并提交计划…（Esc 停止）"
                if getattr(self, "_is_submitting_plan", False) else "Working..."
            )
            self._show_status_indicator(WorkingStatusIndicator(self.tui, label, self.theme))
        elif etype == "message_start":
            self._clear_status_indicator("retry")
            self._handle_message_start(event)
        elif etype == "message_update":
            self._handle_message_update(event)
        elif etype == "message_end":
            self._handle_message_end(event)
        elif etype == "tool_execution_start":
            self._handle_tool_start(event)
        elif etype == "tool_execution_running":
            card = self._pending_tools.get(event.get("tool_call_id", ""))
            if card is not None:
                card.set_status("running")
                self.tui.request_render()
        elif etype == "tool_execution_end":
            self._handle_tool_end(event)
        elif etype == "agent_end":
            self._clear_status_indicator("working")
        elif etype == "compaction_start":
            self._handle_compaction_start(event)
        elif etype == "compaction_end":
            self._handle_compaction_end(event)
        elif etype == "compaction_needed":
            # Soft hint from AgentSession that overflow occurred; the actual
            # compaction_start will follow if one runs.
            pass
        elif etype == "retry":
            self._show_status_indicator(RetryStatusIndicator(
                self.tui,
                int(event.get("attempt", 1)),
                int(event.get("max_retries", 1)),
                float(event.get("delay", 0)),
                self.theme,
            ))
        elif etype == "plan_question_requested":
            pass  # Compatibility event; controls use only full snapshots.
        elif etype == "plan_ready":
            pass
        elif etype in {"plan_state_changed", "plan.stateChanged"}:
            # The runtime owns all transitions.  Frontends only re-render the
            # authoritative snapshot already applied to ``session.plan_state``.
            self._refresh_footer()
            self._update_editor_border_color()
            self._render_plan_state_controls()
        elif etype == "plan_validation_failed":
            self._add_system_message(
                f"Plan 校验失败 [{event.get('code', 'INVALID_PLAN_SPEC')}]："
                f"{event.get('message', '')}"
            )
        elif etype in {
            "collaboration_mode_changed", "plan_execution_started",
            "plan_execution_completed", "plan_execution_failed", "plan_execution_aborted",
        }:
            pass

    # 16 ms matches the TUI render interval. Duplicated as a
    # literal to avoid a cross-package import for one constant; the value is
    # stable and the throttle it gates is purely a streaming visual concern.
    _STREAM_RENDER_MIN_INTERVAL_S = 0.016

    def _render_streaming_delta(self) -> None:
        """Render a streaming delta NOW, unconditionally (diagnostic version).

        Replaces the throttle-aware version below. Hypothesis being tested: the
        throttle fallback (request_render under 16ms) gets starved by asyncio
        during dense SSE bursts, collapsing the whole burst into one final
        frame. Forcing render_now on every delta should yield visible per-batch
        streaming. If this fixes "一次性输出完", the throttle logic is the
        culprit and we'll design a better fix.

        Original throttle logic (preserved for restoration):
            if self.tui._last_render_at == 0.0:
                self.tui.render_now()
                return
            elapsed = time.monotonic() - self.tui._last_render_at
            if elapsed >= self._STREAM_RENDER_MIN_INTERVAL_S:
                self.tui.render_now()
            else:
                self.tui.request_render()
        """
        self.tui.render_now()

    def _handle_message_start(self, event: dict) -> None:
        """Create the streaming AssistantMessageComponent for an assistant turn."""
        msg = event.get("message")
        if msg is None:
            return
        role = getattr(msg, "role", None)
        if role == "user":
            # Echo of the user's own message — already shown by _add_user_message.
            return
        if role != "assistant":
            return
        # Create the single streaming component.
        self._streaming_component = AssistantMessageComponent(
            markdown_theme=self.md_theme,
            theme=self.theme,
            output_pad=1,
        )
        self._add_to_chat(self._streaming_component)
        self._streaming_component.update_content(msg)
        self._render_streaming_delta()

    def _handle_message_update(self, event: dict) -> None:
        """Rebuild the streaming component from the full partial message.

        Also surface new tool-call blocks as ``ToolExecutionComponent`` instances.
        """
        msg = event.get("message")
        if msg is None or getattr(msg, "role", None) != "assistant":
            return
        if self._streaming_component is None:
            # Late update without a start — create on demand.
            self._handle_message_start(event)
            return
        # ── DIAGNOSTIC: log text length on UI arrival ───────────────────
        import os as _os
        import time as _t
        _log = _os.environ.get("CODING_AGENT_STREAM_DEBUG")
        if _log:
            _txt_len = 0
            for _b in getattr(msg, "content", []) or []:
                if getattr(_b, "type", None) == "text":
                    _txt_len += len(getattr(_b, "text", "") or "")
                elif getattr(_b, "type", None) == "thinking":
                    _txt_len += len(getattr(_b, "thinking", "") or "")
            with open(_log, "a", encoding="utf-8") as f:
                f.write(f"{_t.perf_counter():.6f} UI_RECV textlen={_txt_len}\n")
        # ────────────────────────────────────────────────────────────────
        self._streaming_component.update_content(msg)

        # Surface tool-call blocks that are not tracked yet.
        for block in getattr(msg, "content", []) or []:
            if getattr(block, "type", None) == "toolCall":
                if getattr(block, "name", "") == "request_user_input":
                    continue
                tc_id = getattr(block, "id", "") or ""
                if tc_id and tc_id not in self._pending_tools:
                    card = ToolExecutionComponent(
                        tool_name=getattr(block, "name", ""),
                        tool_call_id=tc_id,
                        args=getattr(block, "arguments", {}) or {},
                        theme=self.theme,
                    )
                    self._pending_tools[tc_id] = card
                    self._add_to_chat(card)
        self._render_streaming_delta()

    def _handle_message_end(self, event: dict) -> None:
        """Finalize the streaming component and flush pending tool errors."""
        msg = event.get("message")
        if msg is None:
            return
        role = getattr(msg, "role", None)
        if role == "user":
            self._pending_user_message = None
            return
        if role != "assistant":
            return
        if self._streaming_component is not None:
            self._streaming_component.update_content(msg)

        stop_reason = getattr(msg, "stop_reason", None)
        if stop_reason in ("aborted", "error") and self._pending_tools:
            # Push an error result onto every still-pending tool card.
            err_text = getattr(msg, "error_message", "") or (
                "Aborted after retries" if stop_reason == "aborted" else "Request failed"
            )
            for card in self._pending_tools.values():
                card.set_result(err_text, is_error=True, status="uncertain")
            self._pending_tools.clear()
            self.tui.request_render()

        # The streaming component becomes part of chat history as-is.
        self._streaming_component = None

    def _handle_tool_start(self, event: dict) -> None:
        """Create (or reuse) a tool card when tool execution begins."""
        if event.get("tool_name") == "request_user_input":
            return
        tc_id = event.get("tool_call_id", "")
        card = self._pending_tools.get(tc_id)
        if card is None:
            card = ToolExecutionComponent(
                tool_name=event.get("tool_name", ""),
                tool_call_id=tc_id,
                args=event.get("args", {}) or {},
                theme=self.theme,
            )
            self._pending_tools[tc_id] = card
            self._add_to_chat(card)
        card.set_status(event.get("status", "running"))
        self.tui.request_render()

    def _handle_tool_end(self, event: dict) -> None:
        """Update the tool card with the execution result."""
        if event.get("tool_name") == "request_user_input":
            return
        tc_id = event.get("tool_call_id", "")
        card = self._pending_tools.get(tc_id)
        if card is not None:
            card.set_result(event.get("result"), event.get("is_error", False), event.get("status"))
            self._pending_tools.pop(tc_id, None)
            entry_id = event.get("assistant_entry_id")
            if isinstance(entry_id, str) and entry_id and tc_id:
                recovery_cards = getattr(self, "_recovery_cards", None)
                if isinstance(recovery_cards, dict):
                    recovery_cards[(entry_id, tc_id)] = card
            self.tui.request_render()

    def _handle_edit_recovery_updated(self, event: dict) -> None:
        """Update checked edit cards in-place, falling back to rebuild only if untracked."""
        results = event.get("results") or []
        if not results:
            return
        cards = getattr(self, "_recovery_cards", None)
        archived = getattr(getattr(self._session.session_manager, "header", None), "archived", False)
        if isinstance(cards, dict) and all(
            isinstance(result, ToolResultMessage)
            and isinstance(result.details, dict)
            and isinstance(result.details.get("assistantEntryId"), str)
            and (result.details["assistantEntryId"], result.tool_call_id) in cards
            for result in results
        ):
            for result in results:
                key = (result.details["assistantEntryId"], result.tool_call_id)
                cards[key].set_result(result, result.is_error, allow_recovery=not archived)
            self.tui.request_render()
            return
        self._rebuild_chat_from_messages()

    def _handle_compaction_start(self, event: dict) -> None:
        """Show the compaction spinner."""
        reason = event.get("reason", "manual")
        self._show_status_indicator(CompactionStatusIndicator(self.tui, reason, self.theme))

    def _handle_compaction_end(self, event: dict) -> None:
        """Clear the compaction spinner and rebuild chat from the session."""
        self._clear_status_indicator("compaction")
        if event.get("aborted"):
            self._add_system_message("上下文压缩已取消，原上下文保留。")
            return
        if event.get("error"):
            self._add_system_message(f"上下文压缩失败：{event['error']}")
            return
        preview = event.get("summary_preview", "")
        reason = event.get("reason", "unknown")
        # Rebuild the chat from the compacted session history.
        self._rebuild_chat_from_messages()
        if preview:
            self._add_system_message(f"Context compacted ({reason}): {preview}")
        else:
            self._add_system_message(f"Context compacted ({reason}).")

    # ── Status indicator management ───────────────────────────────────────

    def _show_status_indicator(self, indicator: StatusIndicator) -> None:
        """Replace any active status indicator with ``indicator`` and start it."""
        if self._active_status_indicator is not None:
            try:
                self._active_status_indicator.dispose()
            except Exception:
                pass
        self._active_status_indicator = indicator
        self.status_container.clear()
        self.status_container.add_child(indicator)
        indicator.start()
        self.tui.request_render()

    def _clear_status_indicator(self, kind: str | None = None) -> None:
        """Clear the active indicator, optionally only if its kind matches."""
        active = self._active_status_indicator
        if active is None:
            return
        if kind is not None and getattr(active, "kind", None) != kind:
            return
        try:
            active.dispose()
        except Exception:
            pass
        self._active_status_indicator = None
        self.status_container.clear()
        self.tui.request_render()

    # ── Chat rebuild (after compaction) ──────────────────────────────────

    def _rebuild_chat_from_messages(self) -> None:
        """Clear the chat and re-render finalized messages from the session.

        Used after compaction rewrites the session history.
        """
        self.chat_container.clear()
        self._displayed_plan_key = None
        self._pending_tools.clear()
        self._streaming_component = None
        recovery_card_map: dict[tuple[str, str], ToolExecutionComponent] = {}
        try:
            entries = self._session.session_manager.get_branch()
        except Exception:
            entries = []
        from agent_core.session.types import SessionMessageEntry
        restored_tools: dict[str, ToolExecutionComponent] = {}
        recovered = _recovered_edit_results(self._session)
        recovery_cards: list[tuple[ToolExecutionComponent, ToolResultMessage]] = []
        for entry in entries:
            if not isinstance(entry, SessionMessageEntry) or entry.message is None:
                continue
            msg = entry.message
            role = getattr(msg, "role", None)
            if role == "user":
                content = getattr(msg, "content", "")
                if isinstance(content, list):
                    text = " ".join(getattr(b, "text", "") for b in content if getattr(b, "type", None) == "text")
                else:
                    text = str(content or "")
                if text.strip():
                    self._add_user_message(text)
            elif role == "assistant":
                comp = AssistantMessageComponent(
                    message=msg, markdown_theme=self.md_theme, theme=self.theme, output_pad=1,
                )
                self._add_to_chat(comp)
                for block in getattr(msg, "content", []):
                    if getattr(block, "type", None) != "toolCall" or block.name == "request_user_input":
                        continue
                    card = ToolExecutionComponent(block.name, block.id, block.arguments, theme=self.theme)
                    card.set_result("未找到执行结果；不能据此判断是否产生了副作用。", status="uncertain")
                    restored_tools[block.id] = card
                    if isinstance(entry.id, str) and entry.id and isinstance(block.id, str) and block.id:
                        recovery_card_map[(entry.id, block.id)] = card
                    if (projected := recovered.get((entry.id, block.id))) is not None:
                        recovery_cards.append((card, projected))
                    self._add_to_chat(card)
            elif isinstance(msg, ToolResultMessage) and msg.tool_name != "request_user_input":
                card = restored_tools.get(msg.tool_call_id)
                if card is None:
                    card = ToolExecutionComponent(msg.tool_name, msg.tool_call_id, {}, theme=self.theme)
                    self._add_to_chat(card)
                card.set_result(msg, msg.is_error)
        self._recovery_cards = recovery_card_map
        archived = getattr(getattr(self._session.session_manager, "header", None), "archived", False)
        for card, result in recovery_cards:
            card.set_result(result, result.is_error, allow_recovery=not archived)
        pending_user = getattr(self, "_pending_user_message", None)
        if isinstance(pending_user, str) and pending_user.strip():
            self._add_user_message(pending_user)
        if hasattr(self, "_subagent_cards"):
            self._subagent_cards.clear()
            self._render_subagents()
        self.tui.request_render()

    # ── Slash commands ────────────────────────────────────────────────────

    async def _handle_command(self, text: str) -> bool:
        """Dispatch a built-in slash command. Returns True if handled."""
        trimmed = text.strip()
        parts = trimmed.split(maxsplit=1)
        cmd_name = parts[0][1:]  # strip leading /
        if cmd_name in {"check-edits", "retry-edit"}:
            if self._session.session_manager.refresh_archived():
                self._add_system_message("已归档会话仅供查看。")
                return True
            self._is_responding = True
            try:
                identity = parts[1].split() if len(parts) == 2 else []
                if cmd_name == "check-edits" and not identity:
                    await self._session.refresh_edit_recovery()
                    self._rebuild_chat_from_messages()
                elif len(identity) != 2:
                    self._add_system_message(f"请使用原编辑卡片中的 /{cmd_name} 命令。")
                elif cmd_name == "check-edits":
                    await self._session.refresh_edit_recovery(assistant_entry_id=identity[0], tool_call_id=identity[1])
                    self._rebuild_chat_from_messages()
                else:
                    result = await self._session.retry_edit(assistant_entry_id=identity[0], tool_call_id=identity[1])
                    self._rebuild_chat_from_messages()
                    if result.status != "completed" and result.content:
                        self._add_system_message(getattr(result.content[0], "text", "原编辑尚未完成"))
            except Exception as exc:
                self._add_system_message(f"处理原编辑失败：{exc}")
            finally:
                self._is_responding = False
            return True

        # /skill:name — explicit skill invocation. Reads the SKILL.md content
        # and sends it as a user message so the model applies it this turn.
        if cmd_name.startswith("skill:"):
            handled = await self._handle_skill_command(cmd_name, " ".join(parts[1:]) if len(parts) > 1 else "")
            if handled:
                return True

        cmd = next((c for c in BUILTIN_SLASH_COMMANDS if c.name == cmd_name), None)
        if cmd is None or not cmd.active:
            # /thinking was removed in favor of the Alt+T hotkey — point
            # users at the new path instead of reporting "unknown command".
            if cmd_name == "thinking":
                self._add_system_message(
                    "`/thinking` 已改为快捷键：按 **Alt+T** 循环切换思考级别。"
                )
                return True
            return False

        if cmd_name == "help":
            self._cmd_help()
        elif cmd_name == "clear":
            self._cmd_clear()
        elif cmd_name == "model":
            self._open_model_selector(" ".join(parts[1:]) if len(parts) > 1 else "")
        elif cmd_name == "login":
            self._open_login_dialog()
        elif cmd_name == "logout":
            self._cmd_logout()
        elif cmd_name == "compact":
            await self._cmd_compact(" ".join(parts[1:]) if len(parts) > 1 else None)
        elif cmd_name == "subagents":
            await self._cmd_subagents(" ".join(parts[1:]) if len(parts) > 1 else "")
        elif cmd_name == "quit":
            self._cmd_quit()
        elif cmd_name == "session":
            self._cmd_session()
        elif cmd_name == "name":
            self._cmd_name(" ".join(parts[1:]) if len(parts) > 1 else "")
        elif cmd_name == "new":
            self._cmd_new()
        elif cmd_name == "plan":
            self._cmd_plan()
        elif cmd_name == "permissions":
            self._cmd_permissions(" ".join(parts[1:]) if len(parts) > 1 else "")
        elif cmd_name == "sandbox":
            self._cmd_sandbox(" ".join(parts[1:]) if len(parts) > 1 else "")
        elif cmd_name == "cancel-plan":
            self._cancel_plan()
        elif cmd_name == "execute-plan":
            await self._execute_latest_plan()
        elif cmd_name == "tree":
            self._cmd_tree()
        elif cmd_name == "export":
            self._cmd_export(" ".join(parts[1:]) if len(parts) > 1 else "")
        elif cmd_name == "copy":
            self._cmd_copy()
        elif cmd_name == "hotkeys":
            self._cmd_hotkeys()
        elif cmd_name == "settings":
            self._cmd_settings(" ".join(parts[1:]) if len(parts) > 1 else "")
        elif cmd_name == "memory":
            await self._cmd_memory(" ".join(parts[1:]) if len(parts) > 1 else "")
        else:
            return False
        return True

    async def _handle_skill_command(self, cmd_name: str, extra: str) -> bool:
        """Handle ``/skill:name [args]`` by loading and sending the skill body.

        Reads the SKILL.md content and sends it as a user turn so the model
        applies the skill instructions for this request. Returns False (so the
        caller falls through to "unknown command") when the name matches no
        loaded skill.
        """
        name = cmd_name[len("skill:"):]
        skill = next((s for s in self._skills_for_command() if s.name == name), None)
        if skill is None:
            return False
        try:
            from pathlib import Path
            body = Path(skill.file_path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            self._add_system_message(self.theme.fg("error", f"无法读取技能文件：{e}"))
            return True
        # Strip frontmatter so only the instructional body is sent.
        from coding_agent.core.skills import parse_frontmatter
        _fm, body_content = parse_frontmatter(body)
        prompt = body_content.strip()
        if extra:
            prompt = f"{prompt}\n\n{extra}"
        if not prompt:
            self._add_system_message(f"技能 `{name}` 的内容为空。")
            return True
        display_text = f"应用技能 `{name}`：\n\n{prompt}"
        self._pending_user_message = display_text
        self._add_user_message(display_text)
        self._is_responding = True
        self.editor.disable_submit = True
        try:
            await self._respond(prompt)
        finally:
            self._pending_user_message = None
            self._is_responding = False
            self.editor.disable_submit = False
            self._refresh_footer()
        return True

    def _cmd_help(self) -> None:
        active = (*get_active_commands(), *_EDIT_RECOVERY_COMMANDS)
        lines = ["**可用命令：**\n"]
        for cmd in active:
            lines.append(f"- `/{cmd.name}` — {cmd.description}")
        # Prompt templates (user/project-discovered).
        if self._prompt_templates:
            lines.append("\n**提示词模板：**\n")
            for tpl in self._prompt_templates:
                desc = tpl.description or "提示词模板"
                hint = f" {tpl.argument_hint}" if tpl.argument_hint else ""
                lines.append(f"- `/{tpl.name}{hint}` — {desc}")
        # Skills available for explicit /skill:name invocation.
        skills = self._skills_for_command()
        if skills:
            lines.append("\n**技能：**\n")
            for skill in skills:
                lines.append(f"- `/skill:{skill.name}` — {skill.description or '技能'}")
        self._add_assistant_text("\n".join(lines))

    def _cmd_clear(self) -> None:
        self._session.agent.reset()
        self._footer.invalidate()
        self.chat_container.clear()
        self._displayed_plan_key = None
        self._tool_cards.clear()
        self._recovery_cards = {}
        self._pending_user_message = None
        self._print_welcome()
        self._add_system_message("对话已清空。")
        self._render_plan_state_controls()

    def _cmd_plan(self) -> None:
        state = self._session.plan_state
        phase = str(getattr(state, "phase", "idle"))
        mode = getattr(state, "mode", None)
        if mode is None:
            mode = getattr(
                self._session, "collaboration_mode",
                "plan" if phase in {"drafting", "awaiting_answer", "ready"} else "default",
            )

        # Recovery and live execution states own the command even though the
        # reducer may project them with Default collaboration mode.
        if phase in {"executing", "uncertain", "recovery_error"}:
            self._render_plan_state_controls()
            return

        # A second /plan while already planning is an explicit request to open
        # the state-specific actions. The first /plan from Default only enters
        # Plan Mode and leaves the editor available for the user's objective.
        if mode == "plan":
            if phase == "drafting":
                self._mount_plan_phase_menu(phase)
            elif phase == "awaiting_answer":
                self._mount_plan_phase_menu(phase)
            elif phase == "ready":
                self._render_plan_state_controls()
            else:
                self._close_plan_controls()
            return

        try:
            self._session.enter_plan_mode()
        except PlanModeError as exc:
            self._add_system_message(f"切换失败 [{exc.code}]：{exc}")
            return
        self._refresh_footer()
        self._update_editor_border_color()
        self._add_system_message("已进入计划模式。")
        self._restore_editor()

    async def _cmd_compact(self, direction: str | None = None) -> None:
        if self._is_responding:
            return
        self._is_responding = True
        self.editor.disable_submit = True
        unsub = self._session.on_event(self._on_agent_event)
        self._add_system_message(
            f"正在面向下一阶段整理上下文：{direction}（Esc 取消）"
            if direction else "正在压缩上下文…（Esc 取消）"
        )
        try:
            result = (
                await self._session.compact("pivot", direction=direction)
                if direction is not None else await self._session.compact("manual")
            )
            if not result["performed"]:
                self._add_system_message(result.get("error") or "无需压缩。")
        except Exception as exc:
            self._add_system_message(f"上下文压缩失败：{exc}")
        finally:
            unsub()
            self._is_responding = False
            self.editor.disable_submit = False
            self._clear_status_indicator("compaction")
            self._refresh_footer()
            self._render_plan_state_controls()

    async def _cmd_subagents(self, args: str) -> None:
        parts = args.split(maxsplit=1)
        action = parts[0] if parts else "list"
        value = parts[1] if len(parts) > 1 else ""
        try:
            if action in {"spawn", "review"}:
                self._session.subagents.spawn(value, "review" if action == "review" else "investigate")
            elif action == "cancel":
                await self._session.subagents.cancel(value)
            elif action in {"show", "status"}:
                task = self._session.subagents.get(value)
                self._add_assistant_text(task.get("output") or task.get("error") or task["status"])
            elif action == "wait":
                await self._session.subagents.wait(value)
            elif action != "list":
                self._add_system_message("用法：/subagents list | spawn <任务> | review <任务> | status <id> | wait <id> | show <id> | cancel <id>")
                return
            self._render_subagents()
            if not self._session.subagents.snapshot():
                self._add_system_message("暂无只读子代理。用 /subagents spawn <任务说明> 启动调查。")
        except Exception as exc:
            self._add_system_message(f"子代理操作失败：{exc}")

    def _cmd_quit(self) -> None:
        self._add_system_message("再见！")
        self._running = False

    def _cmd_session(self) -> None:
        # 用 Text 组件 + ANSI 直接拼（不走 Markdown），避免 Markdown list 项
        # 对超长 inline code 不做 wrap、且 list 后段紧贴下一段的问题。
        # - Name 仅在已设置时显示（来自最新 session_info entry）
        # - Cache Read/Write 仅 >0 时显示
        # - Cost 段仅 cost>0 时显示
        # - 数字千分位
        bold = self.theme.bold

        def dim(text: str) -> str:
            return self.theme.fg("dim", text)

        stats = self._session.get_stats()
        metrics = stats.metrics
        name = self._session.session_manager.get_name()

        lines: list[str] = [bold("Session Info"), ""]
        if name:
            lines.append(f"{dim('Name:')} {name}")
        lines.append(f"{dim('File:')} {stats.session_file or 'In-memory'}")
        lines.append(f"{dim('ID:')} {stats.session_id}")
        lines += ["", bold("Messages")]
        lines.append(f"{dim('User:')} {stats.user_messages}")
        lines.append(f"{dim('Assistant:')} {stats.assistant_messages}")
        lines.append(f"{dim('Tool Calls:')} {stats.tool_calls}")
        lines.append(f"{dim('Tool Results:')} {stats.tool_results}")
        lines.append(f"{dim('Total:')} {stats.total_messages}")
        lines += ["", bold("Tokens")]
        lines.append(f"{dim('累计输入（含缓存）:')} {metrics.input_tokens:,}")
        lines.append(f"{dim('未命中缓存的输入:')} {stats.tokens.input:,}")
        lines.append(f"{dim('Output:')} {stats.tokens.output:,}")
        if stats.tokens.cache_read > 0:
            lines.append(f"{dim('Cache Read:')} {stats.tokens.cache_read:,}")
        if stats.tokens.cache_write > 0:
            lines.append(f"{dim('Cache Write:')} {stats.tokens.cache_write:,}")
        lines.append(f"{dim('Total:')} {stats.tokens.total:,}")
        cache_rate = metrics.cache_hit_rate
        cache_label = f"{cache_rate:.1f}%" if cache_rate is not None else "—（暂无用量或供应商未完整提供缓存统计）"
        lines.append(f"{dim('缓存命中率（当前分支累计）:')} {cache_label}")
        used = metrics.context_tokens
        limit = metrics.context_window
        context_label = f"{used:,}" if used is not None else "—"
        if used is not None and metrics.context_estimated:
            context_label = f"约 {context_label}"
        context_label += f" / {limit:,}" if limit else " / —"
        pct = metrics.context_percent
        if pct is not None:
            context_label += f"（{pct:.1f}%）"
        lines.append(f"{dim('上下文容量使用:')} {context_label}")
        if stats.cost > 0:
            lines += ["", bold("Cost")]
            lines.append(f"{dim('Total:')} {stats.cost:.4f}")

        self._add_to_chat(Text("\n".join(lines), padding_x=1, padding_y=0))
        self.tui.request_render()

    # ── Model selector ──

    def _provider_for_current_session(self):
        """Return the provider factory matching the current session's model.

        Falls back to DeepSeek when the session has no model yet (shouldn't
        happen post-startup, but keeps the selector usable in early states).
        """
        from agent_llm import deepseek_provider, zhipu_provider
        pname = self._session.model.provider if self._session.model else "deepseek"
        if pname == "zai-coding-cn":
            return zhipu_provider
        return deepseek_provider

    def _provider_env_var_for_current_session(self) -> str | None:
        """First env var the current provider reads its API key from."""
        from coding_agent.cli.main import _provider_env_var
        return _provider_env_var(self._provider_for_current_session()())

    def _available_models(self) -> list:
        """Return models the user can run with the current credentials.

        Filters the global catalog down to models whose provider has auth
        configured (stored key OR env var), so /model only shows providers
        the user has authenticated against, not every built-in provider.
        """
        from coding_agent.core.providers import get_configured_models
        return get_configured_models(
            stored_keys=self._credentials,
            env=dict(os.environ),
        )

    def _open_model_selector(self, search: str) -> None:
        """Open the inline model selector, replacing the editor in the tree.

        Lists every model from every **configured** provider — providers the user has either
        stored a key for via /login OR has an env var set. Unconfigured
        providers are hidden so the user can't accidentally switch to a
        model that will fail with "no API key".

        If ``search`` exactly matches a model id, switch directly without
        opening the selector. Otherwise
        mount the :class:`ModelSelectorComponent` pre-seeded with the search
        text as the filter.
        """
        try:
            models = self._available_models()
        except Exception:
            self._add_system_message("无法获取模型列表。")
            return
        if not models:
            self._add_system_message(
                "没有可用模型。用 /login 配置一个 provider 的 API key。"
            )
            return

        current_id = self._session.model.id if self._session.model else None

        # Exact-match shortcut: don't open the selector at all.
        term = search.strip()
        if term:
            from coding_agent.core.providers import normalize_model_id
            exact = next((m for m in models if m.id == normalize_model_id(m.provider, term)), None)
            if exact is not None:
                self._session.set_model(exact)
                self._refresh_footer()
                self._update_editor_border_color()
                return

        selector = ModelSelectorComponent(
            self.theme,
            models,
            current_id,
            on_select=self._on_model_selected,
            on_cancel=self._on_selector_cancelled,
            initial_filter=term,
            # The selector uses the static border color and does NOT
            # recolor with thinking level (only the editor does).
        )
        self._swap_editor_for(selector)

    def _on_model_selected(self, model_id: str) -> None:
        """Selector callback: apply the picked model and restore the editor.

        Re-resolves the model from the configured catalog so picking a
        model from a different configured provider works.

        ``_restore_editor`` MUST run even if model application throws —
        otherwise the selector stays mounted and the editor never comes
        back (symptom: selector "关不掉", list keeps growing as user
        presses arrow keys on the orphaned component).
        """
        try:
            try:
                models = self._available_models()
            except Exception:
                models = []
            from coding_agent.core.providers import normalize_model_id
            chosen = next((m for m in models if m.id == normalize_model_id(m.provider, model_id)), None)
            if chosen is not None:
                self._session.set_model(chosen)
                self._refresh_footer()
                self._update_editor_border_color()
        finally:
            self._restore_editor()

    def _on_selector_cancelled(self) -> None:
        """Selector callback (Esc/Ctrl+C): just restore the editor."""
        self._restore_editor()

    def _cmd_tree(self) -> None:
        """打开会话树选择器（``/tree``）。"""
        from coding_agent.modes.interactive.components.tree_selector import (
            TreeSelectorComponent,
        )
        selector = TreeSelectorComponent(
            theme=self.theme,
            session_manager=self._session.session_manager,
            on_select=self._on_tree_selected,
            on_cancel=self._on_selector_cancelled,
        )
        self._swap_editor_for(selector)

    def _on_tree_selected(self, entry_id: str) -> None:
        """切换到指定分支：持久化叶指针 + 重载 agent 上下文 + 重建聊天 UI。

        与 ``/compact`` 完成后的重建走同一条路径（``load_messages`` +
        ``_rebuild_chat_from_messages``），只是触发源不同。``set_leaf_id``
        会把切换持久化到 JSONL，下次重启会话能恢复到这个分支。
        """
        try:
            sm = self._session.session_manager
            sm.set_leaf_id(entry_id)
            ctx = sm.build_session_context()
            self._session.load_branch_messages(ctx.messages)
            self._session.refresh_plan_state_from_branch()
            self._rebuild_chat_from_messages()
            self._refresh_footer()
            self._update_editor_border_color()
            self._add_system_message("已切换到所选分支。")
        finally:
            self._restore_editor()
        self._render_plan_state_controls()

    def _swap_editor_for(self, selector: Any) -> None:
        """Replace the editor with ``selector`` in the TUI tree.

        Works for any component with ``handle_input`` + ``render`` + ``focused``
        (ModelSelectorComponent, LoginDialogComponent, ProviderSelectorComponent).

        Mounts the new component in the editor slot (just above the footer).
        The footer is a stable anchor at the bottom of the tree, so we always
        ``insert_before(footer, ...)`` — this works whether the editor itself
        is currently mounted (first swap) or a previous selector/dialog is
        (subsequent swaps from Esc-back navigation). The previously-mounted
        component is removed first; without that, the old dialogs would
        stack up in the tree (because ``insert_after`` falls back to append
        when the editor isn't found, leaving stale children behind).
        """
        # Hide any autocomplete popup first — it's keyed to the editor.
        ac = getattr(self, "_autocomplete", None)
        if ac is not None:
            ac._close_popup()  # type: ignore[attr-defined]
        # Remove whatever's currently at the editor slot: the editor on first
        # entry, or a previously-swapped selector/dialog on subsequent swaps.
        prev = self._current_selector or self.editor
        self.tui.remove_child(prev)
        self._current_selector = selector
        self.tui.insert_before(self._footer, selector)
        self.tui.set_focus(selector)
        self.tui.request_render()

    def _restore_editor(self) -> None:
        """Put the editor back after a selector closes."""
        selector = getattr(self, "_current_selector", None)
        if selector is not None:
            self.tui.remove_child(selector)
            self._current_selector = None
        if self.editor not in self.tui.children:
            # Re-insert the editor above the footer (which sits at the bottom).
            self.tui.insert_before(self._footer, self.editor)
        self.tui.set_focus(self.editor)
        self.tui.request_render()

    def _open_plan_question(self, event: dict) -> None:
        raw = event.get("question") or {}
        try:
            question = PlanQuestion(
                question_id=str(raw["questionId"]),
                header=str(raw["header"]), question=str(raw["question"]),
                options=tuple(
                    PlanQuestionOption(
                        label=str(option["label"]),
                        description=str(option["description"]),
                    )
                    for option in raw.get("options", [])
                ),
                allow_custom=bool(raw.get("allowCustom", True)),
            )
        except (KeyError, TypeError):
            self._add_system_message("收到无效的 Plan 问题事件。")
            return

        self._mount_plan_question(question)

    def _mount_plan_question(self, question: PlanQuestion) -> None:
        """Mount a pending question from either a live event or restored state."""

        def on_answer(answer: str) -> None:
            self._restore_editor()
            self._spawn(self._answer_plan_question(question.question_id, answer))

        def on_cancel() -> None:
            self._restore_editor()
            self._spawn(self._session.abort())
            self._add_system_message("已停止当前运行；Plan 问题已保留，可恢复后继续回答。")

        self._swap_editor_for(
            PlanQuestionComponent(self.theme, question, on_answer, on_cancel)
        )

    async def _answer_plan_question(self, question_id: str, answer: str) -> None:
        # A live question continues inside the already-subscribed `_respond`
        # task.  A restored/deferred question starts a fresh Core prompt here,
        # so this method must temporarily subscribe and lock the editor itself.
        resumed = getattr(self._session, "_question_future", None) is None
        unsub: Callable[[], None] | None = None
        if resumed:
            self._is_responding = True
            self.editor.disable_submit = True
            unsub = self._session.on_event(self._on_agent_event)
        try:
            await self._session.answer_plan_question(question_id, answer)
        except PlanModeError as exc:
            self._add_system_message(f"回答失败 [{exc.code}]：{exc}")
        except Exception as exc:
            self._add_system_message(f"回答失败：{exc}")
        finally:
            if resumed:
                if unsub is not None:
                    unsub()
                self._is_responding = False
                self.editor.disable_submit = False
                self._refresh_footer()
                self._render_plan_state_controls()

    def _show_plan_ready(self, event: dict) -> None:
        raw = event.get("plan") or {}
        try:
            plan_id = str(raw["planId"])
            revision = int(raw["revision"])
            restored = self._session.plan_state.latest_revision
            if (
                restored is not None
                and restored.plan_id == plan_id
                and restored.revision == revision
                and restored.digest == str(raw["digest"])
            ):
                plan = restored
            else:
                plan = PlanRevision(
                    plan_id=plan_id, revision=revision,
                    title=str(raw["title"]), markdown=str(raw["markdown"]),
                    digest=str(raw["digest"]),
                    source_message_id=str(raw.get("sourceMessageId", "")),
                    schema_version=int(raw.get("schemaVersion", 0)),
                    submitted_by_tool_call_id=str(raw.get("submittedByToolCallId", "")),
                    origin_session_id=(
                        str(raw["originSessionId"])
                        if raw.get("originSessionId") is not None else None
                    ),
                )
        except (KeyError, TypeError, ValueError):
            self._add_system_message("收到无效的 Plan revision 事件。")
            return
        self._mount_plan_ready(plan)

    def _mount_plan_ready(self, plan: PlanRevision) -> None:
        """Mount actions for an immutable ready revision without duplicating it."""
        key = (self._session.session_manager.header.id, plan.plan_id, plan.revision, plan.digest)
        if getattr(self, "_displayed_plan_key", None) != key:
            self._add_assistant_text(
                f"**PLAN · revision {plan.revision} · `{plan.digest[:12]}`**\n\n"
                f"{plan.title}\n\n{plan.markdown}"
            )
            self._displayed_plan_key = key

        def on_action(action: str) -> None:
            self._restore_editor()
            if action == "supplement":
                self._add_system_message("请补充你的想法或修改要求；当前方案不会自动执行。")
            elif action == "cancel":
                self._cancel_plan()
            elif action == "execute":
                self._spawn(self._execute_latest_plan())
            elif action == "handoff":
                self._handoff_latest_plan()
            elif action == "review":
                self._spawn(self._cmd_subagents(
                    "review 只读复核下列计划：检查遗漏、风险和代码依据，不执行、不修改或提交计划。\n" + plan.markdown
                ))

        self._swap_editor_for(
            PlanActionsComponent(
                self.theme, plan, on_action, self._restore_editor,
                can_handoff=self._session.plan_state.can_handoff,
            )
        )

    def _render_plan_state_controls(self) -> None:
        """Rehydrate the correct Plan control from authoritative Core state.

        This is deliberately called after startup, branch/session switches and
        full-state events.  It contains no transition logic; callbacks invoke
        ``AgentSession`` APIs and let the runtime publish the next snapshot.
        """
        state = getattr(self._session, "plan_state", None)
        if state is None:
            return
        phase = str(getattr(state, "phase", "idle"))
        question = getattr(state, "pending_question", None)
        latest = getattr(state, "latest_revision", None)
        if getattr(state, "legacy_candidate", False):
            key = (self._session.session_manager.header.id, state.active_plan_id, "legacy")
            if getattr(self, "_displayed_plan_key", None) != key:
                self._add_system_message(
                    "检测到旧版计划候选文本，尚未形成可执行 revision。"
                    "请继续规划，并通过 submit_plan 重新提交后再确认执行。"
                )
                self._displayed_plan_key = key

        if phase == "awaiting_answer" and question is not None:
            self._mount_plan_question(question)
            return
        if phase == "ready" and latest is not None:
            self._mount_plan_ready(latest)
            return
        if phase == "drafting":
            # Drafting is the normal Plan editor state. The action menu is
            # opened only by an explicit /plan command, not on resume/events.
            self._close_plan_controls()
            return
        if phase in {"executing", "uncertain", "recovery_error"}:
            self._mount_plan_phase_menu(phase)
            return
        self._close_plan_controls()

    def _mount_plan_phase_menu(self, phase: str) -> None:
        def on_action(action: str) -> None:
            self._restore_editor()
            if action == "continue":
                self._add_system_message("继续输入需求、约束或修改意见。")
            elif action == "submit":
                self._spawn(self._request_plan_submission())
            elif action == "answer":
                question = self._session.plan_state.pending_question
                if question is None:
                    self._add_system_message("当前没有待回答的 Plan 问题。")
                else:
                    self._mount_plan_question(question)
            elif action == "details":
                self._show_plan_recovery_details()
            elif action == "stop":
                self._spawn(self._session.abort())
                self._add_system_message("已请求停止当前 Plan 执行回合。")
            elif action == "replan":
                self._restart_plan_after_recovery()
            elif action == "cancel":
                self._cancel_plan()

        self._swap_editor_for(
            PlanModeMenuComponent(self.theme, phase, on_action, self._restore_editor)
        )

    def _close_plan_controls(self) -> None:
        selector = getattr(self, "_current_selector", None)
        if isinstance(selector, (PlanActionsComponent, PlanModeMenuComponent, PlanQuestionComponent)):
            self._restore_editor()

    async def _request_plan_submission(self) -> None:
        """Ask the model to submit the discussion through the control tool."""
        if self._is_responding:
            self._add_system_message("任务运行中，请先按 Esc 停止。")
            return
        if self._session.plan_state.phase != "drafting":
            self._render_plan_state_controls()
            return
        prompt = (
            "请基于当前讨论整理一份决策完备的实施计划，并仅通过 submit_plan "
            "控制工具提交；不要执行计划。"
        )
        self._pending_user_message = prompt
        self._add_user_message(prompt)
        self._is_responding = True
        self._is_submitting_plan = True
        self.editor.disable_submit = True
        try:
            # Show progress at the click boundary, before authentication,
            # context preparation or the first agent event can delay feedback.
            self._show_status_indicator(WorkingStatusIndicator(
                self.tui, "正在整理并提交计划…（Esc 停止）", self.theme,
            ))
            await self._respond(prompt)
        finally:
            self._pending_user_message = None
            self._is_responding = False
            self._is_submitting_plan = False
            self.editor.disable_submit = False
            self._clear_status_indicator()
            self._refresh_footer()
            self._render_plan_state_controls()
            if self._session.plan_state.phase == "drafting":
                self._add_system_message(
                    "本轮尚未提交计划。请继续补充需求，或通过 /plan 再次整理并提交。"
                )

    def _show_plan_recovery_details(self) -> None:
        state = self._session.plan_state
        details = [f"Plan 状态：`{state.phase}`"]
        if state.active_plan_id:
            details.append(f"planId：`{state.active_plan_id}`")
        latest_run = getattr(state, "latest_run", None)
        run_id = getattr(latest_run, "run_id", None)
        if run_id:
            details.append(f"runId：`{run_id}`")
        error = getattr(state, "recovery_error", None)
        if error:
            if isinstance(error, dict):
                code = error.get("code", "PLAN_RECOVERY_ERROR")
                message = error.get("message", "")
            else:
                code = getattr(error, "code", "PLAN_RECOVERY_ERROR")
                message = getattr(error, "message", str(error))
            details.append(f"恢复错误：`{code}` {message}")
        details.append("不会自动重试，也不会把未知终态当作成功。")
        self._add_assistant_text("\n\n".join(details))

    def _restart_plan_after_recovery(self) -> None:
        """Start a new episode through Core; never retry the old run."""
        try:
            if self._session.collaboration_mode == "plan":
                self._session.cancel_plan_mode(self._session.plan_state.active_plan_id)
            self._session.enter_plan_mode()
        except PlanModeError as exc:
            self._add_system_message(f"重新规划失败 [{exc.code}]：{exc}")
            return
        self._refresh_footer()
        self._update_editor_border_color()
        self._add_system_message("已开始新的 Plan Episode；旧执行不会自动重试。")
        self._render_plan_state_controls()

    def _cancel_plan(self) -> None:
        try:
            self._session.cancel_plan_mode(self._session.plan_state.active_plan_id)
        except PlanModeError as exc:
            self._add_system_message(f"取消失败 [{exc.code}]：{exc}")
            return
        self._refresh_footer()
        self._update_editor_border_color()
        self._add_system_message("已取消规划，未执行计划。")

    async def _execute_latest_plan(self) -> None:
        latest = self._session.plan_state.latest_revision
        if latest is None:
            self._add_system_message("当前没有可执行的 Plan revision。")
            return
        if self._is_responding:
            self._add_system_message("任务运行中，请先按 Esc 停止。")
            return
        self._is_responding = True
        self.editor.disable_submit = True
        unsub = self._session.on_event(self._on_agent_event)
        try:
            await self._session.execute_plan(
                latest.plan_id, latest.revision, latest.digest,
            )
        except PlanModeError as exc:
            self._add_system_message(f"执行失败 [{exc.code}]：{exc}")
        except Exception as exc:
            self._add_system_message(f"执行失败：{exc}")
        finally:
            unsub()
            self._is_responding = False
            self.editor.disable_submit = False
            self._refresh_footer()
            self._update_editor_border_color()

    def _handoff_latest_plan(self) -> None:
        """Move the latest revision into a clean, linked session for review."""
        latest = self._session.plan_state.latest_revision
        if latest is None:
            self._add_system_message("当前没有可交接的 Plan revision。")
            return
        try:
            manager = self._session.handoff_plan_to_new_session(
                latest.plan_id, latest.revision, latest.digest,
            )
        except PlanModeError as exc:
            self._add_system_message(f"交接失败 [{exc.code}]：{exc}")
            return
        except Exception as exc:
            self._add_system_message(f"交接失败：{exc}")
            return

        self.chat_container.clear()
        self._displayed_plan_key = None
        self._tool_cards.clear()
        self._print_welcome()
        self._refresh_footer()
        self._update_editor_border_color()
        self._add_system_message(
            f"Plan 已交接到新会话 {manager.header.id}；请再次复核后执行。"
        )
        self._render_plan_state_controls()

    # ── Collaboration / thinking cycles ────────────────────────────────────

    def _cycle_collaboration_mode(self) -> None:
        if self._is_responding:
            self._add_system_message("任务运行中，请先按 Esc 停止。")
            return
        if self._session.collaboration_mode == "default":
            self._cmd_plan()
        else:
            self._cancel_plan()

    def _cycle_thinking(self) -> None:
        """Advance to the next thinking level the current model supports."""
        from coding_agent.core.defaults import VALID_THINKING_LEVELS

        model = self._session.model
        if model is None or not getattr(model, "reasoning", False):
            self._add_system_message("当前模型不支持思考级别。")
            return

        # Restrict to levels the model actually maps (thinking_level_map),
        # but always include "off" as the cycle's starting point so the user
        # can return to no-reasoning. off is not in the map (it means "unset").
        level_map = getattr(model, "thinking_level_map", None) or {}
        supported = ["off"] + [
            lvl for lvl in VALID_THINKING_LEVELS
            if lvl != "off" and level_map.get(lvl) is not None
        ]
        if len(supported) <= 1:
            self._add_system_message("当前模型只有一个可用思考级别。")
            return

        current = self._session.thinking_level or "off"
        idx = supported.index(current) if current in supported else 0
        nxt = supported[(idx + 1) % len(supported)]
        # "off" is represented at the session level as None (no reasoning).
        self._session.set_thinking_level(None if nxt == "off" else nxt)  # type: ignore[arg-type]
        self._refresh_footer()
        self._update_editor_border_color()


    def _login_provider_options(self) -> list:
        """Build ProviderOption rows for the /login selector.

        Lists every registered provider with its current auth state so the
        user can see at a glance which providers are ready to use. Only API-key
        providers are included.
        """
        from coding_agent.cli.main import _resolve_env_api_key
        from coding_agent.core.providers import ALL_PROVIDER_FACTORIES
        from coding_agent.modes.interactive.components.provider_selector import ProviderOption

        options: list = []
        for factory in ALL_PROVIDER_FACTORIES:
            try:
                p = factory()
            except Exception:
                continue
            if self._get_stored_key_for(p.id):
                state = "configured"
            elif _resolve_env_api_key(p):
                # Any advertised env var set → "env" (walks all aliases, not
                # just the canonical first one).
                state = "env"
            else:
                state = ""
            options.append(ProviderOption(id=p.id, name=p.name, auth_state=state))
        return options

    def _open_login_dialog(self) -> None:
        """Open the login flow: provider selector → API-key dialog.

        Two steps:
          1. Pick which provider to authenticate against.
          2. Type the API key.

        The provider selector is what makes /login work for providers that
        aren't the current session's provider — e.g. logging in to GLM
        while still in a DeepSeek session.

        Esc behavior: pressing Esc in the key dialog returns to the
        provider selector (not the main editor) so the user can pick a
        different provider without restarting /login. Esc in the selector
        itself exits the flow.
        """
        from coding_agent.modes.interactive.components.provider_selector import (
            ProviderSelectorComponent,
        )

        options = self._login_provider_options()
        if not options:
            self._add_system_message("没有可配置的 provider。")
            return

        # Single-provider shortcut: skip the selector, go straight to the key
        # dialog (preserves the old UX when only one provider exists).
        if len(options) == 1:
            self._open_key_dialog_for(options[0].id, options[0].name)
            return

        current_id = self._session.model.provider if self._session.model else None

        def mount_selector() -> None:
            """(Re)mount the provider selector. Called on entry and on Esc-back."""

            def on_select(provider_id: str) -> None:
                name = next((o.name for o in options if o.id == provider_id), provider_id)
                # Pass mount_selector as the Esc-back target so the key dialog
                # returns here instead of the main editor.
                self._open_key_dialog_for(provider_id, name, on_cancel=mount_selector)

            def on_cancel() -> None:
                self._restore_editor()

            selector = ProviderSelectorComponent(
                self.theme,
                options,
                current_id,
                on_select,
                on_cancel,
                title="登录 provider",
            )
            self._swap_editor_for(selector)

        mount_selector()

    def _open_key_dialog_for(
        self,
        provider_id: str,
        provider_name: str,
        *,
        on_cancel: "Callable[[], None] | None" = None,
    ) -> None:
        """Step 2 of /login: the actual API-key input dialog for one provider.

        Replaces whatever is mounted (the selector or the editor) with the
        key dialog. On submit, persists via :meth:`_save_key_for` so the
        saved credential is keyed to ``provider_id`` — not the current
        session's provider (which may differ if the user is logging in to
        a different provider than the session is running).

        Args:
            on_cancel: optional Esc handler. When the dialog was reached
                via the provider selector, this remounts the selector so
                Esc navigates back up the flow instead of exiting to the
                main editor. When None (single-provider shortcut), Esc
                restores the main editor.
        """
        cancel_handler = on_cancel or self._restore_editor

        def on_submit(key: str) -> None:
            key = (key or "").strip()
            if key:
                self._save_key_for(provider_id, key)
                self._complete_provider_authentication(provider_id, provider_name)
            self._restore_editor()

        dialog = LoginDialogComponent(
            self.theme,
            provider_name,
            on_submit,
            cancel_handler,
        )
        self._swap_editor_for(dialog)

    def _complete_provider_authentication(self, provider_id: str, provider_name: str) -> None:
        """Switch to the just-authenticated provider's default model.

        The selected provider becomes active immediately after authentication. Because
        the user explicitly picked it in the /login selector, switching providers is
        intentional. If it already matches the current provider, the model is unchanged.

        On failure (no models, no default configured), surface a message
        telling the user to use /model.
        """
        from coding_agent.core.providers import get_default_model_for_provider

        # Same provider as current session → keep current model, just confirm.
        if self._session.model and self._session.model.provider == provider_id:
            self._add_system_message(
                f"已保存 {provider_name} 的 API key（凭据保存在 {AUTH_FILE}）。"
            )
            return

        default = get_default_model_for_provider(provider_id)
        if default is None:
            self._add_system_message(
                f"已保存 {provider_name} 的 API key，但该 provider 没有可用模型。"
                f"用 /model 手动选择。"
            )
            return
        try:
            self._session.set_model(default)
            self._refresh_footer()
            self._update_editor_border_color()
            self._add_system_message(
                f"已保存 {provider_name} 的 API key，已切换到 {default.id}。"
            )
        except Exception as e:
            self._add_system_message(
                f"已保存 {provider_name} 的 API key，但切换默认模型失败：{e}。用 /model 手动选择。"
            )

    def _cmd_logout(self) -> None:
        """List stored credentials and let the user pick one to remove.

        Only providers with a stored credential are listed (env-var-
        only providers can't be "logged out" — the env var isn't ours to
        delete). If only one credential is stored, remove it directly.
        """
        if not self._credentials:
            self._add_system_message(
                "没有已存凭据。/logout 只会移除 /login 保存的凭据；"
                "环境变量和 models.json 配置不受影响。"
            )
            return

        from coding_agent.core.providers import ALL_PROVIDER_FACTORIES
        from coding_agent.modes.interactive.components.provider_selector import (
            ProviderOption,
            ProviderSelectorComponent,
        )

        # Build display names for any stored provider id.
        name_by_id: dict[str, str] = {}
        for factory in ALL_PROVIDER_FACTORIES:
            try:
                p = factory()
                name_by_id[p.id] = p.name
            except Exception:
                continue

        options = [
            ProviderOption(id=pid, name=name_by_id.get(pid, pid), auth_state="configured")
            for pid in self._credentials
            if isinstance(pid, str)
        ]

        # Single-credential shortcut: no selector.
        if len(options) == 1:
            target = options[0]
            if self._remove_key_for(target.id):
                self._add_system_message(f"已移除 {target.name} 的凭据。")
            else:
                self._add_system_message("没有已存凭据")
            return

        current_id = self._session.model.provider if self._session.model else None

        def on_select(provider_id: str) -> None:
            name = name_by_id.get(provider_id, provider_id)
            if self._remove_key_for(provider_id):
                self._add_system_message(f"已移除 {name} 的凭据。")
            else:
                self._add_system_message("没有已存凭据")
            self._restore_editor()

        def on_cancel() -> None:
            self._restore_editor()

        selector = ProviderSelectorComponent(
            self.theme,
            options,
            current_id,
            on_select,
            on_cancel,
            title="登出 provider",
        )
        self._swap_editor_for(selector)

    def _cmd_name(self, name: str) -> None:
        if name.strip():
            self._session.session_manager.set_name(name.strip())
            self._add_system_message(f"会话名称已设为：{name.strip()}")
        else:
            self._add_system_message("用法：/name <名称>")

    def _cmd_new(self) -> None:
        manager = self._session.new_session()
        self.chat_container.clear()
        self._displayed_plan_key = None
        self._tool_cards.clear()
        self._recovery_cards = {}
        self._pending_user_message = None
        self._print_welcome()
        self._refresh_footer()
        self._update_editor_border_color()
        self._add_system_message(f"已创建新会话：{manager.header.id}")
        self._render_plan_state_controls()

    def _cmd_settings(self, arg: str) -> None:
        """Show settings or persist ``/settings <key> <value>``."""
        manager = self._session.settings_manager
        if manager is None:
            self._add_system_message("当前运行未配置持久化设置管理器。")
            return
        value = arg.strip()
        if not value:
            from dataclasses import asdict
            lines = [f"设置文件：`{manager.path}`"]
            lines.extend(f"- `{key}`: `{item}`" for key, item in asdict(manager.settings).items())
            lines.append("\n修改：`/settings <key> <value>`（大多数设置下次启动生效）")
            self._add_assistant_text("\n".join(lines))
            return
        pieces = value.split(maxsplit=1)
        if len(pieces) != 2:
            self._add_system_message("用法：/settings <key> <value>")
            return
        if pieces[0] == "tui_permission_mode":
            self._cmd_permissions(pieces[1])
            return
        if pieces[0].startswith("sandbox_") and (
            self._is_responding or self._session.is_processing or self._session.subagents.has_active
        ):
            self._add_system_message("请先停止当前任务或子代理，再调整 Shell 沙箱设置。")
            return
        try:
            settings = manager.set_value(pieces[0], pieces[1])
            self._session.retry_policy = RetryPolicy(
                enabled=settings.auto_retry,
                max_retries=settings.max_retries,
                initial_delay=settings.retry_initial_delay,
                max_delay=settings.retry_max_delay,
            )
            if pieces[0] == "memory_enabled":
                self._session.set_memory_enabled(settings.memory_enabled)
            elif pieces[0] == "memory_auto_extract":
                self._session.set_memory_auto_extract(settings.memory_auto_extract)
            elif pieces[0].startswith("sandbox_"):
                from dataclasses import replace as dc_replace

                sandbox_field_map = {
                    "sandbox_enabled": "enabled",
                    "sandbox_filesystem_mode": "filesystem_mode",
                    "sandbox_network_mode": "network_mode",
                    "sandbox_backend": "backend",
                    "sandbox_docker_image": "docker_image",
                }
                policy_field = sandbox_field_map.get(pieces[0])
                if policy_field is not None:
                    updated_policy = dc_replace(
                        self._session.sandbox_policy,
                        **{policy_field: getattr(settings, pieces[0])},
                    )
                    self._session.set_sandbox_policy(
                        updated_policy,
                        persist=False,
                        refresh=pieces[0] in {"sandbox_enabled", "sandbox_backend", "sandbox_docker_image"},
                    )
                self._refresh_footer()
        except (OSError, TypeError, ValueError, PlanModeError) as exc:
            self._add_system_message(f"设置更新失败：{exc}")
            return
        if pieces[0].startswith("sandbox_"):
            self._add_system_message(f"已保存并立即生效 `{pieces[0]}`。")
            return
        self._add_system_message(f"已保存 `{pieces[0]}`；必要时重启后生效。")

    async def _cmd_memory(self, arg: str) -> None:
        """Inspect and mutate file-backed long-term memory."""
        import shlex

        try:
            parts = shlex.split(arg)
        except ValueError as exc:
            self._add_system_message(f"记忆命令参数错误：{exc}")
            return
        action = parts[0].lower() if parts else "status"
        manager = self._session.settings_manager

        if action in {"on", "off"}:
            enabled = action == "on"
            try:
                if manager is not None:
                    manager.set_value("memory_enabled", "true" if enabled else "false")
                self._session.set_memory_enabled(enabled)
            except (OSError, TypeError, ValueError) as exc:
                self._add_system_message(f"长期记忆设置失败：{exc}")
                return
            self._add_system_message(f"长期记忆已{'开启' if enabled else '关闭'}。")
            return

        if action == "auto":
            if len(parts) != 2 or parts[1].lower() not in {"on", "off"}:
                self._add_system_message("用法：/memory auto on|off")
                return
            enabled = parts[1].lower() == "on"
            try:
                if manager is not None:
                    manager.set_value(
                        "memory_auto_extract", "true" if enabled else "false",
                    )
                self._session.set_memory_auto_extract(enabled)
            except (OSError, TypeError, ValueError) as exc:
                self._add_system_message(f"自动提取设置失败：{exc}")
                return
            self._add_system_message(f"长期记忆自动提取已{'开启' if enabled else '关闭'}。")
            return

        if action == "status":
            overview = await self._session.memory_overview()
            if overview is None:
                self._add_system_message("当前运行未配置长期记忆。")
                return
            lines = [
                "**长期记忆状态**\n",
                f"- 状态：`{'on' if overview.enabled else 'off'}`",
                f"- 自动提取：`{'on' if overview.auto_extract_enabled else 'off'}`",
                f"- 用户：`{overview.user_id}`",
                f"- 项目：`{overview.project_id or 'none'}`",
                f"- 全局记忆：`{overview.global_count}`",
                f"- 项目记忆：`{overview.project_count}`",
                f"- 待解决冲突：`{overview.conflict_count}`",
                (
                    "- 提取任务："
                    f"待处理 `{overview.pending_count}` / "
                    f"处理中 `{overview.processing_count}` / "
                    f"已完成 `{overview.ready_count}` / "
                    f"失败 `{overview.failed_count}`"
                ),
            ]
            if overview.last_error:
                lines.append(f"- 最近错误：`{overview.last_error}`")
            lines.append(f"- 目录：`{overview.root}`")
            self._add_assistant_text("\n".join(lines))
            return

        if action == "remember":
            values = parts[1:]
            delimiter = values.index("--") if "--" in values else len(values)
            option_side = list(values[:delimiter])
            literal_side = values[delimiter + 1:] if delimiter < len(values) else []
            remember_scope: MemoryScope = "global"
            scope_flags: dict[str, MemoryScope] = {
                "--global": "global", "--project": "project",
            }
            if option_side and option_side[-1] in scope_flags:
                remember_scope = scope_flags[option_side.pop()]
                if option_side and option_side[-1] in scope_flags:
                    self._add_system_message(
                        "用法：/memory remember <内容> [--global|--project]"
                    )
                    return
            content = " ".join([*option_side, *literal_side]).strip()
            if not content:
                self._add_system_message(
                    "用法：/memory remember <内容> [--global|--project]"
                )
                return
            try:
                record = await self._session.memory_remember(
                    content, scope=remember_scope,
                )
            except (OSError, TypeError, ValueError) as exc:
                self._add_system_message(f"记忆写入失败：{exc}")
                return
            if record is None:
                self._add_system_message("该内容未产生新的长期记忆。")
                return
            self._add_system_message(
                f"已记住（{remember_scope}）：`{record.id}`。"
                f"可用 `/memory forget {record.id}` 遗忘。"
            )
            return

        if action == "list":
            scope = None
            if "--global" in parts:
                scope = "global"
            elif "--project" in parts:
                scope = "project"
            records = await self._session.memory_list(scope)
            if not records:
                self._add_system_message("没有匹配的长期记忆。")
                return
            lines = ["**长期记忆**\n"]
            for item_scope, record in records:
                lines.append(
                    f"- `{record.key}` (`{record.id}`) = `{record.value}` "
                    f"（{record.kind}/{item_scope}，状态 {record.status}，"
                    f"来源 {record.authority}，更新于 {record.updated_at}）"
                )
            self._add_assistant_text("\n".join(lines))
            return

        if action == "conflicts":
            conflicts = await self._session.memory_conflicts()
            if not conflicts:
                self._add_system_message("当前没有待解决的记忆冲突。")
                return
            lines = ["**记忆冲突**\n"]
            for scope, conflict in conflicts:
                values = " / ".join(
                    f"{item.value} (`{item.id}`)" for item in conflict.candidates
                )
                lines.append(f"- `{conflict.key}`（{scope}）：{values}")
            self._add_assistant_text("\n".join(lines))
            return

        if action == "forget":
            values = [item for item in parts[1:] if not item.startswith("--")]
            if not values:
                self._add_system_message("用法：/memory forget <id-or-key> [--global|--project] --confirm")
                return
            if "--confirm" not in parts:
                selected_scope = (
                    " --global" if "--global" in parts
                    else " --project" if "--project" in parts
                    else ""
                )
                self._add_system_message(
                    f"该操作会遗忘 `{values[0]}`。确认请执行："
                    f"`/memory forget {values[0]}{selected_scope} --confirm`"
                )
                return
            scope = "global" if "--global" in parts else ("project" if "--project" in parts else None)
            removed = await self._session.memory_forget(values[0], scope)
            self._add_system_message("记忆已遗忘并写入墓碑。" if removed else "未找到该记忆。")
            return

        if action == "clear":
            all_scopes = "--all" in parts
            project = "--project" in parts
            if not all_scopes and not project:
                self._add_system_message("用法：/memory clear --project|--all --confirm")
                return
            if "--confirm" not in parts:
                target = "--all" if all_scopes else "--project"
                self._add_system_message(
                    f"该操作会批量遗忘记忆。确认请执行：`/memory clear {target} --confirm`"
                )
                return
            count = await self._session.memory_clear(all_scopes=all_scopes)
            self._add_system_message(f"已遗忘 {count} 条记忆，并保留墓碑记录。")
            return

        self._add_system_message(
            "用法：/memory status|list|conflicts|remember|forget|clear|auto|on|off"
        )

    def _cmd_export(self, arg: str) -> None:
        """Export the current session to HTML (default) or JSONL."""
        sm = self._session.session_manager
        session_path = getattr(sm, "path", None)
        if session_path is None or not Path(str(session_path)).exists():
            self._add_system_message("当前会话未持久化（in-memory），无法导出。")
            return

        # Output path from the arg, or alongside the session (.html).
        if arg.strip():
            output_path = Path(arg.strip())
        else:
            output_path = Path(str(session_path)).with_suffix(".html")

        if output_path.suffix.lower() == ".jsonl":
            import shutil
            shutil.copyfile(str(session_path), output_path)
            self._add_system_message(f"已导出 JSONL：`{output_path}`")
            return

        # HTML export.
        from coding_agent.cli.main import _render_session_html
        try:
            html = _render_session_html(sm)
            output_path.write_text(html, encoding="utf-8")
            self._add_system_message(f"已导出 HTML：`{output_path}`")
        except Exception as e:
            self._add_system_message(self.theme.fg("error", f"导出失败：{e}"))

    def _cmd_copy(self) -> None:
        """Copy the last assistant message text to the clipboard."""
        last_text = self._last_assistant_text()
        if not last_text:
            self._add_system_message("没有可复制的助手消息。")
            return
        try:
            import subprocess
            # Try clipboard-commands across platforms (clip on Windows,
            # pbcopy on macOS, xclip/wl-copy elsewhere).
            if sys.platform == "win32":
                subprocess.run(["clip"], input=last_text.encode("utf-8"), check=False)
            elif sys.platform == "darwin":
                subprocess.run(["pbcopy"], input=last_text.encode("utf-8"), check=False)
            else:
                for cmd in (["xclip", "-selection", "clipboard"], ["wl-copy"]):
                    try:
                        subprocess.run(cmd, input=last_text.encode("utf-8"), check=True)
                        break
                    except (FileNotFoundError, subprocess.CalledProcessError):
                        continue
                else:
                    raise RuntimeError("no clipboard utility found")
            self._add_system_message(f"已复制 {len(last_text)} 字符到剪贴板。")
        except Exception as e:
            self._add_system_message(self.theme.fg("error", f"复制失败：{e}"))

    def _cmd_hotkeys(self) -> None:
        """Show keyboard shortcuts (generated from the keybinding table)."""
        from coding_agent.core.keybindings import all_hotkeys
        lines = ["**Keyboard shortcuts**\n"]
        last_category = None
        for category, keys, desc in all_hotkeys():
            if category != last_category:
                lines.append(f"\n**{category}**\n")
                last_category = category
            lines.append(f"- `{keys}` — {desc}")
        self._add_assistant_text("\n".join(lines))

    def _last_assistant_text(self) -> str:
        """Return the concatenated text of the last assistant message."""
        try:
            entries = self._session.session_manager.get_branch()
        except Exception:
            return ""
        from agent_core.session.types import SessionMessageEntry
        for entry in reversed(entries):
            if not isinstance(entry, SessionMessageEntry) or entry.message is None:
                continue
            msg = entry.message
            if getattr(msg, "role", None) != "assistant":
                continue
            chunks = []
            for block in getattr(msg, "content", []) or []:
                if getattr(block, "type", None) == "text":
                    chunks.append(getattr(block, "text", ""))
            text = "\n".join(chunks).strip()
            if text:
                return text
        return ""

    # ── Credential persistence ────────────────────────────────────────────

    def _load_credentials(self) -> dict:
        return _credential_store_for(self).load()

    def _get_stored_key(self) -> str | None:
        provider_id = self._session.model.provider
        return self._get_stored_key_for(provider_id)

    def _get_stored_key_for(self, provider_id: str) -> str | None:
        """Read a stored API key for an arbitrary provider (not just current)."""
        cred = self._credentials.get(provider_id)
        if isinstance(cred, dict) and cred.get("type") == "api_key":
            key = cred.get("key")
            if isinstance(key, str) and key:
                return key
        return None

    def _save_key(self, key: str) -> None:
        provider_id = self._session.model.provider
        self._save_key_for(provider_id, key)

    def _save_key_for(self, provider_id: str, key: str) -> None:
        """Persist an API key for an arbitrary provider (multi-provider /login).

        If the saved provider is the current session's provider, also update
        the in-memory ``self._api_key`` cache so the next request picks it up
        without a restart.
        """
        self._credentials[provider_id] = {"type": "api_key", "key": key}
        _credential_store_for(self).save(self._credentials)
        if self._session.model and self._session.model.provider == provider_id:
            self._api_key = key

    def _remove_key(self) -> bool:
        provider_id = self._session.model.provider
        return self._remove_key_for(provider_id)

    def _remove_key_for(self, provider_id: str) -> bool:
        """Remove a stored credential for an arbitrary provider (multi-provider /logout)."""
        if provider_id in self._credentials:
            del self._credentials[provider_id]
            try:
                _credential_store_for(self).save(self._credentials)
            except OSError:
                return False
            if self._session.model and self._session.model.provider == provider_id:
                self._api_key = None
            return True
        if self._session.model and self._session.model.provider == provider_id:
            self._api_key = None
        return False

    def _effective_api_key(self) -> str | None:
        if self._api_key:
            return self._api_key
        # Walk every env var the current provider advertises; this matches
        # the CLI's _resolve_env_api_key so interactive and print modes agree.
        from coding_agent.cli.main import _resolve_env_api_key
        try:
            return _resolve_env_api_key(self._provider_for_current_session()())
        except Exception:
            return None

    # ── Chat helpers ─────────────────────────────────────────────────────

    def _add_user_message(self, text: str) -> None:
        box = UserMessageComponent(
            text,
            markdown_theme=self.md_theme,
            bg_fn=lambda t: self.theme.bg("userMessageBg", t),
        )
        self._add_to_chat(box)

    def _add_assistant_text(self, text: str) -> None:
        container = Container()
        container.add_child(Spacer(1))
        container.add_child(Markdown(text, padding_x=1, padding_y=0, theme=self.md_theme))
        self._add_to_chat(container)

    def _add_system_message(self, text: str) -> None:
        styled = self.theme.italic(self.theme.fg("dim", text))
        self._add_to_chat(Text(styled, padding_x=1, padding_y=0))

    def _add_to_chat(self, component: Component) -> None:
        self.chat_container.add_child(component)
        self.tui.request_render()

    def _refresh_footer(self) -> None:
        """Called after model/thinking/turn changes to keep footer current."""
        self._footer.invalidate()
        self._footer.refresh_git_branch()
        self.tui.request_render()

    # ── Editor border color ─────────────────────────────────────────────────

    #: Thinking level → theme color token.
    _THINKING_COLOR_TOKEN = {
        "off": "thinkingOff",
        "minimal": "thinkingMinimal",
        "low": "thinkingLow",
        "medium": "thinkingMedium",
        "high": "thinkingHigh",
        "xhigh": "thinkingXhigh",
    }

    def _border_color_fn(self) -> "Callable[[str], str]":
        """The border-color closure for the current thinking level."""
        if self._session.collaboration_mode == "plan":
            return lambda s: self.theme.fg("warning", s)
        level = self._session.thinking_level or "off"
        token = self._THINKING_COLOR_TOKEN.get(level, "thinkingOff")
        return lambda s: self.theme.fg(token, s)

    def _update_editor_border_color(self) -> None:
        """Recolor the editor's frame to match the current thinking level.

        off→dark gray, high→purple (#b294bb), xhigh→bright purple (#d183e8),
        etc. The editor renders its border by passing ``─`` glyphs through
        ``_border_color_fn``, so swapping that function recolors the frame.
        """
        self.editor._border_color_fn = self._border_color_fn()  # type: ignore[attr-defined]
        self.tui.request_render()

    # ── Welcome ──────────────────────────────────────────────────────────

    def _print_welcome(self) -> None:
        self._add_to_chat(WelcomeComponent(self._session, self.theme, VERSION))

    # ── Main loop ────────────────────────────────────────────────────────

    async def run(self, initial_prompt: Any = None, initial_display_text: str = "") -> None:
        """Start the interactive TUI and run the event loop.

        Interrupt model:
          - Esc is the real interrupt key: aborts streaming, or aborts an
            in-flight compaction when a compaction indicator is active.
          - Ctrl+C clears the editor text; a second Ctrl+C within 500ms quits.
          - Ctrl+D exits when the editor is empty; otherwise
            forward-deletes one char.
        """
        if _recovered_edit_results(self._session):
            self._rebuild_chat_from_messages()
        else:
            self._print_welcome()
        self.tui.start()

        # Color the editor's frame to reflect the initial thinking level.
        self._update_editor_border_color()

        # Esc interrupt (wired into the focused editor).
        self.editor.on_escape = self._on_escape

        self._register_input_listeners()

        # Autocomplete (slash command names).
        self._setup_autocomplete()

        # Send initial message if provided.
        if initial_prompt is not None:
            self._is_responding = True
            self.editor.disable_submit = True
            display_text = initial_display_text or "[image attachment]"
            self._pending_user_message = display_text
            self._add_user_message(display_text)
            try:
                await self._respond(initial_prompt)
            finally:
                self._pending_user_message = None
                self._is_responding = False
                self.editor.disable_submit = False

        # Rehydrate branch-local Plan controls after all startup work.  This
        # also reflects any state transition caused by an initial prompt.
        self._render_plan_state_controls()

        # Event loop.
        self._render_subagents()
        while self._running:
            await asyncio.sleep(0.05)

        self._session_unsubscribe()
        self.tui.stop()

    def _register_input_listeners(self) -> None:
        """Register the TUI-level input listeners (extracted from run() for
        testability).

        Listeners (run in registration order before the focused component):
          1. Ctrl+C (app.clear): single tap clears the editor, double-tap
             within 500ms quits.
          2. Ctrl+D (app.exit): on an empty editor, exits immediately; on a
             non-empty editor, falls through so the editor forward-deletes.
          3. Shift+Tab / Alt+M (app.mode.cycle): cycles collaboration mode.
          4. Alt+P (app.permissions.toggle): toggles bypass permissions.
          5. Alt+T (app.thinking.cycle): cycles thinking level.
        """
        from coding_agent.core.keybindings import get_keybinding

        # ── 1. Ctrl+C: clear / double-tap-to-quit ───────────────────────
        clear_keys = get_keybinding("app.clear")

        def on_input(data: str) -> dict | None:
            if matches_key(data, clear_keys):  # type: ignore[arg-type]
                selector = getattr(self, "_current_selector", None)
                if isinstance(selector, PermissionMenuComponent):
                    selector.handle_input(data)
                    return {"consume": True}
                now = time.monotonic()
                if now - self._last_sigint_time < 0.5:
                    # Double-tap within 500ms → quit.
                    self._running = False
                else:
                    # Single tap → clear the editor.
                    self._last_sigint_time = now
                    self._clear_editor()
                return {"consume": True}
            return None

        self.tui.add_input_listener(on_input)

        # ── 2. Ctrl+D: exit when empty, else fall through to editor ─────
        #. When the editor has text,
        # Ctrl+D falls through to the editor which forward-deletes.
        exit_keys = get_keybinding("app.exit")

        def on_exit(data: str) -> dict | None:
            if exit_keys and matches_key(data, exit_keys):  # type: ignore[arg-type]
                if not self.editor.get_text():
                    # Empty editor → exit immediately (no double-tap needed,
                    # unlike Ctrl+C).
                    self._add_system_message("再见！")
                    self._running = False
                    return {"consume": True}
                # Non-empty → let the editor forward-delete (return None so
                # the editor's handle_input sees ctrl+d).
            return None

        self.tui.add_input_listener(on_exit)

        # ── 3. Shift+Tab / Alt+M: cycle collaboration mode ──────────────
        # Only active when no selector is open (otherwise the selector owns
        # nav keys).
        mode_keys = get_keybinding("app.mode.cycle")

        def on_mode_cycle(data: str) -> dict | None:
            if getattr(self, "_current_selector", None) is not None:
                return None
            if mode_keys and matches_key(data, mode_keys):  # type: ignore[arg-type]
                self._cycle_collaboration_mode()
                return {"consume": True}
            return None

        self.tui.add_input_listener(on_mode_cycle)
        permission_keys = get_keybinding("app.permissions.toggle")
        def on_permission_toggle(data: str) -> dict | None:
            if getattr(self, "_current_selector", None) is None and matches_key(data, permission_keys):  # type: ignore[arg-type]
                self._cmd_permissions("off" if self._session.permission_mode == "full_access" else "on")
                return {"consume": True}
            return None
        self.tui.add_input_listener(on_permission_toggle)

        # ── 4. Alt+T: cycle thinking level ───────────────────────────────
        cycle_keys = get_keybinding("app.thinking.cycle")

        def on_thinking_cycle(data: str) -> dict | None:
            if getattr(self, "_current_selector", None) is not None:
                return None
            if cycle_keys and matches_key(data, cycle_keys):  # type: ignore[arg-type]
                self._cycle_thinking()
                return {"consume": True}
            return None

        self.tui.add_input_listener(on_thinking_cycle)

    def stop(self) -> None:
        self._running = False
