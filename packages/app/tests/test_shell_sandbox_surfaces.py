"""End-to-end tests for CLI, TUI, Session, Plan Mode, Permissions, and Desktop RPC shell sandbox parity."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
import sys

import pytest
from agent_core import AgentContext, BeforeToolCallContext, SessionManager
from agent_core.sandbox import (
    SandboxBackend,
    SandboxProbeResult,
    SandboxProcess,
    ShellSandboxPolicy,
    clear_probe_cache,
    probe_sandbox_status,
)
from agent_core.shell import ShellConfig
from agent_core.types import ToolExecutionError
from agent_llm import AssistantMessage, Model, ModelCost, ToolCall
from agent_tui.utils import visible_width

from coding_agent.cli.args import parse_args
from coding_agent.core.agent_session import AgentSession, AgentSessionConfig
from coding_agent.core.settings import Settings, SettingsManager, sandbox_policy_from_settings
from coding_agent.desktop.protocol import RpcError
from coding_agent.desktop.runtime import DesktopRuntime
from coding_agent.modes.interactive.components.permission_menu import PermissionMenuComponent
from coding_agent.modes.interactive.interactive_mode import InteractiveMode


def _model() -> Model:
    return Model(id="test", cost=ModelCost(input=0, output=0, cache_read=0, cache_write=0))


def _tool_context(name: str, args: dict) -> BeforeToolCallContext:
    call = ToolCall(id="call-1", name=name, arguments=args)
    return BeforeToolCallContext(
        assistant_message=AssistantMessage(content=[call]),
        tool_call=call,
        args=args,
        context=AgentContext(),
    )


def _make_interactive(
    tmp_path: Path,
    *,
    permission_mode: str | None = None,
    sandbox_policy: ShellSandboxPolicy | None = None,
) -> InteractiveMode:
    settings = SettingsManager(tmp_path / "settings.json")
    settings.load()
    session = AgentSession(
        AgentSessionConfig(
            cwd=str(tmp_path),
            session_manager=SessionManager.create(in_memory=True),
            model=_model(),
            settings_manager=settings,
            permission_mode=permission_mode,
            sandbox_policy=sandbox_policy,
        )
    )
    return InteractiveMode(session)


def _require_real_sandbox() -> str:
    clear_probe_cache()
    status = probe_sandbox_status(ShellSandboxPolicy(enabled=True), refresh=True)
    if not status.active or not status.backend:
        if os.environ.get("CODING_AGENT_REQUIRE_OS_SANDBOX_TESTS") == "1":
            pytest.fail(f"Expected active OS sandbox in CI, got: {status}")
        pytest.skip(f"No live OS sandbox backend available on this host: {status.reason}")
    return status.backend


def test_cli_sandbox_arguments_and_validation() -> None:
    parsed = parse_args([
        "--sandbox",
        "--sandbox-mode", "ro",
        "--sandbox-network", "allowed",
        "--sandbox-writable-path", "out",
        "--sandbox-writable-path", "build",
        "--sandbox-backend", "linux-bwrap",
    ])
    assert parsed.sandbox is True
    assert parsed.sandbox_mode == "read_only"
    assert parsed.sandbox_network == "allowed"
    assert parsed.sandbox_writable_paths == ["out", "build"]
    assert parsed.sandbox_backend == "linux-bwrap"

    disabled = parse_args(["--no-sandbox"])
    assert disabled.sandbox is False

    default_args = parse_args([])
    assert default_args.sandbox is None
    assert default_args.sandbox_mode is None

    for bad_argv in (
        ["--sandbox", "--no-sandbox"],
        ["--sandbox-mode", "bad"],
        ["--sandbox-network", "bad"],
        ["--sandbox-backend", "unknown-backend"],
    ):
        with pytest.raises(SystemExit):
            parse_args(bad_argv)


def test_settings_sandbox_persistence_and_validation(tmp_path: Path) -> None:
    manager = SettingsManager(tmp_path / "settings.json")
    loaded = manager.load()
    assert loaded.sandbox_enabled is False
    assert loaded.sandbox_filesystem_mode == "workspace_write"
    assert loaded.sandbox_network_mode == "restricted"
    assert loaded.sandbox_backend == "auto"

    manager.set_value("sandbox_enabled", "true")
    manager.set_value("sandbox_filesystem_mode", "ro")
    manager.set_value("sandbox_network_mode", "on")
    manager.set_value("sandbox_backend", "docker")
    manager.set_value("sandbox_docker_image", "python:3.13-slim")

    reloaded = SettingsManager(tmp_path / "settings.json").load()
    policy = sandbox_policy_from_settings(reloaded)
    assert policy.enabled is True
    assert policy.filesystem_mode == "read_only"
    assert policy.network_mode == "allowed"
    assert policy.backend == "docker"
    assert policy.docker_image == "python:3.13-slim"

    with pytest.raises(ValueError):
        SettingsManager(tmp_path / "bad.json").save(Settings(sandbox_filesystem_mode="invalid"))
    with pytest.raises(ValueError):
        SettingsManager(tmp_path / "bad2.json").save(Settings(sandbox_network_mode="invalid"))
    with pytest.raises(ValueError):
        SettingsManager(tmp_path / "bad3.json").save(Settings(sandbox_backend="invalid"))


def test_plan_mode_still_blocks_bash_even_with_sandbox_and_full_access(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = AgentSession(
            AgentSessionConfig(
                cwd=str(tmp_path),
                model=_model(),
                permission_mode="full_access",
                sandbox_policy=ShellSandboxPolicy(enabled=True),
            )
        )
        try:
            session.enter_plan_mode()
            decision = await session.agent.before_tool_call(
                _tool_context("bash", {"command": "echo hi"}),
                asyncio.Event(),
            )
            assert decision is not None and decision.block
            assert decision.code == "PLAN_POLICY_BLOCKED"
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_distinguishes_approval_block_sandbox_preflight_block_and_os_denial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the three distinct layers: approval block vs sandbox preflight block vs OS denial."""
    backend = _require_real_sandbox()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text("TOP_SECRET_VALUE=123\n", encoding="utf-8")
    probe = workspace / "_read_env.py"
    probe.write_text('from pathlib import Path\nprint(Path(".env").read_text())\n', encoding="utf-8")

    async def scenario() -> None:
        # 1. Approval block (permission_mode="ask", headless -> rejected before BashTool spawns)
        ask_session = AgentSession(
            AgentSessionConfig(
                cwd=str(workspace),
                model=_model(),
                permission_mode="ask",
                sandbox_policy=ShellSandboxPolicy(enabled=True),
            )
        )
        try:
            gate = await ask_session._before_tool_call(
                _tool_context("bash", {"command": "rm -rf build"}),
                asyncio.Event(),
            )
            assert gate is not None and gate.block
            assert gate.code == "PERMISSION_APPROVAL_REQUIRED"
        finally:
            await ask_session.aclose()

        # 2. Full access NEVER lifts active OS sandbox -> OS kernel denial (status="failed", enforced=True)
        full_session = AgentSession(
            AgentSessionConfig(
                cwd=str(workspace),
                model=_model(),
                permission_mode="full_access",
                sandbox_policy=ShellSandboxPolicy(
                    enabled=True,
                    filesystem_mode="read_only",
                    network_mode="restricted",
                ),
            )
        )
        try:
            gate = await full_session._before_tool_call(
                _tool_context("bash", {"command": f'"{sys.executable}" "{probe.name}"'}),
                asyncio.Event(),
            )
            assert gate is None
            bash_tool = next(t for t in full_session.tools if t.name == "bash")
            result = await bash_tool.execute(
                "call-os-deny",
                {"command": f'"{sys.executable}" "{probe.name}"'},
            )
            assert result.status == "failed"
            assert result.details["sandbox"]["enforced"] is True
            assert result.details["sandbox"]["backend"] == backend
            assert "TOP_SECRET_VALUE" not in result.content[0].text
            assert "<shell_sandbox>" in full_session.state.system_prompt
        finally:
            await full_session.aclose()

        # 3. Sandbox preflight block (full_access, unavailable backend -> status="blocked", SANDBOX_UNAVAILABLE)
        clear_probe_cache()

        class UnavailableBackend(SandboxBackend):
            name = "linux-bwrap"
            shell_kind = "bash"

            def probe(self) -> SandboxProbeResult:
                return SandboxProbeResult(self.name, False, self.shell_kind, "backend missing")

            async def spawn(
                self, command: str, *, workspace: str, policy: ShellSandboxPolicy, shell_config: ShellConfig
            ) -> SandboxProcess:
                raise AssertionError("must not spawn")

        monkeypatch.setattr(
            "agent_core.sandbox.manager._platform_candidates",
            lambda _plat, docker_image=None: [UnavailableBackend()],
        )
        broken_session = AgentSession(
            AgentSessionConfig(
                cwd=str(workspace),
                model=_model(),
                permission_mode="full_access",
                sandbox_policy=ShellSandboxPolicy(enabled=True),
            )
        )
        try:
            bash_tool = next(t for t in broken_session.tools if t.name == "bash")
            with pytest.raises(ToolExecutionError) as exc_info:
                await bash_tool.execute("call-preflight", {"command": "echo should-not-run"})
            assert exc_info.value.status == "blocked"
            assert exc_info.value.details["code"] == "SANDBOX_UNAVAILABLE"
            assert exc_info.value.details["sandbox"]["enforced"] is False

            # `!` passthrough (`run_bash`) must ALSO fail closed.
            passthrough = await broken_session.run_bash("echo should-not-run")
            assert "error" in passthrough
            assert passthrough["code"] == "SANDBOX_UNAVAILABLE"
        finally:
            await broken_session.aclose()
            clear_probe_cache()

    asyncio.run(scenario())


def test_tui_sandbox_slash_command_menu_settings_and_footer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_real_sandbox()

    async def scenario() -> None:
        mode = _make_interactive(tmp_path)
        try:
            assert await mode._handle_command("/sandbox status")
            assert await mode._handle_command("/sandbox rw")
            assert mode._session.sandbox_policy.enabled is True
            assert mode._session.sandbox_policy.filesystem_mode == "workspace_write"
            assert SettingsManager(mode._session.settings_manager.path).load().sandbox_enabled is True

            rows = mode._footer.render(120)
            plain = re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(rows))
            assert "sandbox on" in plain
            assert all(visible_width(row) <= 120 for row in rows)

            assert await mode._handle_command("/sandbox ro")
            assert mode._session.sandbox_policy.filesystem_mode == "read_only"
            plain_ro = re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(mode._footer.render(120)))
            assert "sandbox ro" in plain_ro

            assert await mode._handle_command("/sandbox net-on")
            assert mode._session.sandbox_policy.network_mode == "allowed"

            # Interactive menu opens and restores editor on Esc.
            mode.editor.set_text("draft text")
            mode._cmd_sandbox("")
            assert isinstance(mode._current_selector, PermissionMenuComponent)
            mode._current_selector.handle_input("\x1b")
            assert mode._current_selector is None
            assert mode.editor.get_text() == "draft text"

            # Busy guard blocks sandbox mutation during active turn.
            mode._session._is_processing = True
            mode._cmd_sandbox("off")
            assert mode._session.sandbox_policy.enabled is True
            mode._session._is_processing = False

            # Live /settings update applies immediately.
            assert await mode._handle_command("/settings sandbox_enabled false")
            assert mode._session.sandbox_policy.enabled is False

            # Footer indicates unavailable when enabled with broken backend.
            clear_probe_cache()

            class BrokenBackend(SandboxBackend):
                name = "linux-bwrap"
                shell_kind = "bash"

                def probe(self) -> SandboxProbeResult:
                    return SandboxProbeResult(self.name, False, self.shell_kind, "unavailable")

                async def spawn(self, command: str, *, workspace: str, policy: ShellSandboxPolicy, shell_config: ShellConfig) -> SandboxProcess:
                    raise AssertionError("unreachable")

            monkeypatch.setattr(
                "agent_core.sandbox.manager._platform_candidates",
                lambda _plat, docker_image=None: [BrokenBackend()],
            )
            assert await mode._handle_command("/sandbox on")
            plain_unavail = re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(mode._footer.render(120)))
            assert "sandbox unavailable" in plain_unavail
        finally:
            await mode._session.aclose()
            clear_probe_cache()

    asyncio.run(scenario())


def test_desktop_runtime_sandbox_rpc_events_persistence_and_execution_parity(
    tmp_path: Path,
) -> None:
    backend = _require_real_sandbox()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "out").mkdir()
    (workspace / ".git").mkdir()
    (workspace / ".env").write_text("DESKTOP_SECRET=abc\n", encoding="utf-8")

    async def scenario() -> None:
        events: list[dict] = []
        runtime = DesktopRuntime(events.append)
        try:
            ping = await runtime.dispatch("runtime.ping", {})
            assert "shell_sandbox_v1" in ping["capabilities"]

            opened = await runtime.dispatch("workspace.open", {"path": str(workspace), "resume": False})
            assert opened["sandbox"]["enabled"] is False
            assert opened["sandbox"]["available"] is True
            assert opened["sandbox"]["backend"] == backend

            status_res = await runtime.dispatch("sandbox.status", {})
            assert status_res["sessionId"] == opened["sessionId"]
            assert status_res["sandbox"]["enabled"] is False

            updated = await runtime.dispatch(
                "sandbox.setConfig",
                {
                    "enabled": True,
                    "filesystemMode": "read_only",
                    "networkMode": "restricted",
                    "writablePaths": ["out"],
                },
            )
            assert updated["sandbox"]["enabled"] is True
            assert updated["sandbox"]["active"] is True
            assert updated["sandbox"]["filesystemMode"] == "read_only"
            assert updated["sandbox"]["writablePaths"] == ["out"]
            assert any(e["event"]["type"] == "sandbox.changed" for e in events)

            snap = await runtime.dispatch("session.snapshot", {})
            assert snap["sandbox"]["active"] is True
            assert snap["sandbox"]["filesystemMode"] == "read_only"

            # Settings persisted cleanly across fresh DesktopRuntime instances.
            persisted = SettingsManager().load()
            assert persisted.sandbox_enabled is True
            assert persisted.sandbox_filesystem_mode == "read_only"

            # Reject sensitive writablePaths cleanly with INVALID_PARAMS.
            with pytest.raises(RpcError) as bad_path:
                await runtime.dispatch("sandbox.setConfig", {"writablePaths": [".git"]})
            assert bad_path.value.code == "INVALID_PARAMS"

            # Reject invalid types cleanly.
            with pytest.raises(RpcError) as bad_enabled:
                await runtime.dispatch("sandbox.setConfig", {"enabled": "yes"})
            assert bad_enabled.value.code == "INVALID_PARAMS"

            # Reject changes while a run is active.
            runtime._run_task = asyncio.create_task(asyncio.sleep(10))
            try:
                with pytest.raises(RpcError) as busy_err:
                    await runtime.dispatch("sandbox.setConfig", {"enabled": False})
                assert busy_err.value.code == "RUN_IN_PROGRESS"
            finally:
                runtime._run_task.cancel()
                await asyncio.gather(runtime._run_task, return_exceptions=True)
                runtime._run_task = None

            # Desktop full_access still enforces the exact same Python OS sandbox rules!
            await runtime.dispatch("permission.setMode", {"mode": "full_access"})
            probe = workspace / "_desktop_probe.py"
            probe.write_text(
                'from pathlib import Path\n'
                'Path("out/ok.txt").write_text("desktop-scoped", encoding="utf-8")\n'
                'try:\n'
                '    Path("root_blocked.txt").write_text("no", encoding="utf-8")\n'
                '    print("ROOT_WROTE")\n'
                'except OSError:\n'
                '    print("ROOT_DENIED")\n',
                encoding="utf-8",
            )
            bash_tool = next(t for t in runtime._session.tools if t.name == "bash")
            res = await bash_tool.execute("call-desk", {"command": f'"{sys.executable}" "{probe.name}"'})
            assert res.status == "completed"
            assert "ROOT_DENIED" in res.content[0].text
            assert res.details["sandbox"]["enforced"] is True
            assert res.details["sandbox"]["backend"] == backend
            assert (workspace / "out" / "ok.txt").read_text(encoding="utf-8") == "desktop-scoped"
            assert not (workspace / "root_blocked.txt").exists()
        finally:
            await runtime.dispose()

    asyncio.run(scenario())


def test_desktop_writable_paths_persist_per_workspace_and_revalidate_on_reload(
    tmp_path: Path,
) -> None:
    _require_real_sandbox()
    ws_a = tmp_path / "workspace_a"
    ws_a.mkdir()
    (ws_a / "out").mkdir()
    (ws_a / "temp_out").mkdir()
    (ws_a / ".git").mkdir()

    ws_b = tmp_path / "workspace_b"
    ws_b.mkdir()
    (ws_b / "out").mkdir()

    async def scenario() -> None:
        # 1. Configure read_only + writablePaths on Workspace A.
        rt1 = DesktopRuntime(lambda _evt: None)
        try:
            await rt1.dispatch("workspace.open", {"path": str(ws_a), "resume": False})
            res = await rt1.dispatch(
                "sandbox.setConfig",
                {
                    "enabled": True,
                    "filesystemMode": "read_only",
                    "networkMode": "restricted",
                    "writablePaths": ["out", "temp_out"],
                },
            )
            assert res["sandbox"]["writablePaths"] == ["out", "temp_out"]
        finally:
            await rt1.dispose()

        # 2. Opening Workspace B must NOT inherit Workspace A's writablePaths.
        rt_b = DesktopRuntime(lambda _evt: None)
        try:
            opened_b = await rt_b.dispatch("workspace.open", {"path": str(ws_b), "resume": False})
            assert opened_b["sandbox"]["enabled"] is True
            assert opened_b["sandbox"]["filesystemMode"] == "read_only"
            assert opened_b["sandbox"]["writablePaths"] == []
        finally:
            await rt_b.dispose()

        # 3. Remove temp_out and inject a sensitive path into persisted settings;
        #    reopening Workspace A must keep valid "out" and drop missing/unsafe paths.
        (ws_a / "temp_out").rmdir()
        mgr = SettingsManager()
        saved = mgr.load()
        assert len(saved.sandbox_writable_paths_by_workspace) == 1
        ws_key = next(iter(saved.sandbox_writable_paths_by_workspace))
        saved.sandbox_writable_paths_by_workspace[ws_key].append(".git")
        mgr.save(saved)

        rt2 = DesktopRuntime(lambda _evt: None)
        try:
            with pytest.warns(UserWarning):
                opened_a = await rt2.dispatch("workspace.open", {"path": str(ws_a), "resume": False})
            assert opened_a["sandbox"]["enabled"] is True
            assert opened_a["sandbox"]["filesystemMode"] == "read_only"
            assert opened_a["sandbox"]["writablePaths"] == ["out"]

            # Reopened read-only workspace can still write into the restored "out" dir.
            await rt2.dispatch("permission.setMode", {"mode": "full_access"})
            probe = ws_a / "_reopen_probe.py"
            probe.write_text(
                'from pathlib import Path\n'
                'Path("out/reopened.txt").write_text("persisted-ok", encoding="utf-8")\n',
                encoding="utf-8",
            )
            bash_tool = next(t for t in rt2._session.tools if t.name == "bash")
            exec_res = await bash_tool.execute("call-reopen", {"command": f'"{sys.executable}" "{probe.name}"'})
            assert exec_res.status == "completed"
            assert (ws_a / "out" / "reopened.txt").read_text(encoding="utf-8") == "persisted-ok"

            # Clearing writablePaths removes the workspace entry cleanly.
            cleared = await rt2.dispatch("sandbox.setConfig", {"writablePaths": []})
            assert cleared["sandbox"]["writablePaths"] == []
            assert SettingsManager().load().sandbox_writable_paths_by_workspace == {}
        finally:
            await rt2.dispose()

    asyncio.run(scenario())


def test_desktop_rpc_sandbox_probe_does_not_block_event_loop_and_supports_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    clear_probe_cache()
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    probe_ready = [False]

    class SlowRecoveringBackend(SandboxBackend):
        name = "docker"
        shell_kind = "bash"

        def probe(self) -> SandboxProbeResult:
            time.sleep(0.25)
            if probe_ready[0]:
                return SandboxProbeResult(self.name, True, self.shell_kind)
            return SandboxProbeResult(self.name, False, self.shell_kind, "daemon starting")

        async def spawn(
            self, command: str, *, workspace: str, policy: ShellSandboxPolicy, shell_config: ShellConfig
        ) -> SandboxProcess:
            raise AssertionError("unreachable")

    monkeypatch.setattr(
        "agent_core.sandbox.manager._platform_candidates",
        lambda _plat, docker_image=None: [SlowRecoveringBackend()],
    )

    async def scenario() -> None:
        rt = DesktopRuntime(lambda _evt: None)
        try:
            opened = await rt.dispatch("workspace.open", {"path": str(workspace), "resume": False})
            assert opened["sandbox"]["available"] is False

            # Force a fresh slow probe while concurrently dispatching runtime.ping.
            # Because sandbox probing runs in a worker thread, ping completes immediately.
            clear_probe_cache()
            start = time.monotonic()

            async def fast_ping() -> float:
                await asyncio.sleep(0.02)
                t0 = time.monotonic()
                await rt.dispatch("runtime.ping", {})
                return time.monotonic() - t0

            status_task = asyncio.create_task(rt.dispatch("sandbox.status", {"refresh": True}))
            ping_elapsed = await fast_ping()
            status_res = await status_task
            total_elapsed = time.monotonic() - start
            assert total_elapsed >= 0.20
            assert ping_elapsed < 0.12
            assert status_res["sandbox"]["available"] is False

            # Once the environment recovers, explicit refresh immediately reports available=True.
            probe_ready[0] = True
            refreshed = await rt.dispatch("sandbox.status", {"refresh": True})
            assert refreshed["sandbox"]["available"] is True
            assert refreshed["sandbox"]["backend"] == "docker"
        finally:
            await rt.dispose()
            clear_probe_cache()

    asyncio.run(scenario())


def test_tui_settings_single_key_preserves_cli_launch_sandbox_overrides(
    tmp_path: Path,
) -> None:
    _require_real_sandbox()
    (tmp_path / "out").mkdir()

    async def scenario() -> None:
        # Simulate CLI flags (--sandbox --sandbox-mode ro --sandbox-writable-path out)
        # while settings.json on disk still holds default values.
        cli_policy = ShellSandboxPolicy(
            enabled=True,
            filesystem_mode="read_only",
            network_mode="restricted",
            writable_paths=("out",),
            backend="auto",
        )
        mode = _make_interactive(tmp_path, sandbox_policy=cli_policy)
        try:
            assert await mode._handle_command("/settings sandbox_network_mode allowed")
            live = mode._session.sandbox_policy
            assert live.network_mode == "allowed"
            assert live.enabled is True
            assert live.filesystem_mode == "read_only"
            assert live.writable_paths == ("out",)

            # /sandbox refresh also works cleanly.
            assert await mode._handle_command("/sandbox refresh")
        finally:
            await mode._session.aclose()

    asyncio.run(scenario())
