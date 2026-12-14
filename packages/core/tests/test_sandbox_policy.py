"""Unit tests for OS shell sandbox policy, environment filtering, builders, and fail-closed errors."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from agent_core.sandbox import (
    SandboxExecutionError,
    SandboxProbeResult,
    ShellSandboxPolicy,
    build_bwrap_args,
    build_docker_args,
    build_sandbox_env,
    build_seatbelt_profile,
    build_unicode_env_block,
    build_windows_cmd_command_line,
    clear_probe_cache,
    collect_sensitive_paths,
    has_sensitive_segment,
    is_sensitive_name,
    normalize_sandbox_backend,
    normalize_sandbox_filesystem_mode,
    normalize_sandbox_network_mode,
    probe_sandbox_status,
    validate_extra_paths,
)
from agent_core.sandbox.base import SandboxBackend, SandboxProcess
from agent_core.shell import ShellConfig
from agent_core.tools.bash import BashTool
from agent_core.types import ToolExecutionError


def test_policy_normalizers_and_aliases() -> None:
    assert normalize_sandbox_filesystem_mode("rw") == "workspace_write"
    assert normalize_sandbox_filesystem_mode("workspace-write") == "workspace_write"
    assert normalize_sandbox_filesystem_mode("ro") == "read_only"
    assert normalize_sandbox_filesystem_mode("readonly") == "read_only"
    assert normalize_sandbox_network_mode("off") == "restricted"
    assert normalize_sandbox_network_mode("none") == "restricted"
    assert normalize_sandbox_network_mode("on") == "allowed"
    assert normalize_sandbox_network_mode("allow") == "allowed"
    assert normalize_sandbox_backend("AUTO") == "auto"
    assert normalize_sandbox_backend("linux-bwrap") == "linux-bwrap"
    assert normalize_sandbox_backend("windows-appcontainer") == "windows-appcontainer"

    with pytest.raises(ValueError):
        normalize_sandbox_filesystem_mode("invalid")
    with pytest.raises(ValueError):
        normalize_sandbox_network_mode("invalid")
    with pytest.raises(ValueError):
        normalize_sandbox_backend("invalid")


def test_policy_dataclass_validation_and_payload() -> None:
    policy = ShellSandboxPolicy(
        enabled=True,
        filesystem_mode="read_only",
        network_mode="restricted",
        writable_paths=(" out ", "", "build"),
        read_only_paths=(" docs ",),
        backend="auto",
        docker_image="  python:3.13-slim  ",
    )
    payload = policy.to_payload()
    assert payload == {
        "enabled": True,
        "filesystemMode": "read_only",
        "networkMode": "restricted",
        "writablePaths": ["out", "build"],
        "readOnlyPaths": ["docs"],
        "backend": "auto",
        "dockerImage": "python:3.13-slim",
    }

    with pytest.raises(ValueError):
        ShellSandboxPolicy(filesystem_mode="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ShellSandboxPolicy(network_mode="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ShellSandboxPolicy(backend="bad")  # type: ignore[arg-type]


def test_sensitive_name_and_segment_matching() -> None:
    for name in (".git", ".GIT", ".ssh", ".aws", ".gnupg", ".env", ".env.local", ".ENV.production"):
        assert is_sensitive_name(name)
    for safe in ("src", "env.py", "myenv", ".gitignore", "README.md"):
        assert not is_sensitive_name(safe)
    assert has_sensitive_segment(Path("nested/.env.prod"))
    assert has_sensitive_segment(Path("repo/.git/config"))
    assert not has_sensitive_segment(Path("repo/src/main.py"))


def test_validate_extra_paths_allows_safe_subdir_and_rejects_sensitive_or_root(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    out_dir = workspace / "out"
    out_dir.mkdir()
    (workspace / ".git").mkdir()
    (workspace / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (workspace / ".ssh").mkdir()

    resolved = validate_extra_paths(str(workspace), ("out",), writable=True)
    assert resolved == (os.path.realpath(out_dir),)

    for forbidden in (".git", ".env", ".ssh", str(Path(workspace).anchor), str(Path.home()), "missing-dir"):
        with pytest.raises(SandboxExecutionError) as exc_info:
            validate_extra_paths(str(workspace), (forbidden,), writable=True)
        assert exc_info.value.code == "SANDBOX_INVALID_POLICY"


def test_collect_sensitive_paths_finds_nested_targets_without_following_external_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".env").write_text("OUTSIDE=1\n", encoding="utf-8")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (workspace / ".ssh").mkdir()
    (workspace / ".aws").mkdir()
    (workspace / ".gnupg").mkdir()
    (workspace / ".env").write_text("ROOT=1\n", encoding="utf-8")
    sub = workspace / "sub"
    sub.mkdir()
    (sub / ".env.local").write_text("SUB=1\n", encoding="utf-8")
    (sub / "normal.txt").write_text("ok\n", encoding="utf-8")

    try:
        (workspace / "ext_link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pass

    targets = collect_sensitive_paths(str(workspace))
    by_rel = {
        os.path.relpath(t.path, os.path.realpath(workspace)).replace("\\", "/"): t
        for t in targets
    }
    assert ".git" in by_rel and by_rel[".git"].is_dir
    assert ".ssh" in by_rel and by_rel[".ssh"].is_dir
    assert ".aws" in by_rel and by_rel[".aws"].is_dir
    assert ".gnupg" in by_rel and by_rel[".gnupg"].is_dir
    assert ".env" in by_rel and not by_rel[".env"].is_dir
    assert "sub/.env.local" in by_rel and not by_rel["sub/.env.local"].is_dir
    # Must not descend into external symlinked directories.
    assert not any("outside" in t.path for t in targets)


@pytest.mark.parametrize("target_platform", ["linux", "darwin", "win32"])
def test_build_sandbox_env_strict_allowlist_strips_host_secrets(
    monkeypatch: pytest.MonkeyPatch,
    target_platform: str,
) -> None:
    secrets = {
        "DEEPSEEK_API_KEY": "sk-deepseek-secret",
        "OPENAI_API_KEY": "sk-openai-secret",
        "ZHIPU_API_KEY": "zp-secret",
        "GITHUB_TOKEN": "ghp_secret",
        "GH_TOKEN": "gho_secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "AWS_SESSION_TOKEN": "aws-session",
        "NPM_TOKEN": "npm-secret",
        "CUSTOM_PRIVATE_TOKEN": "custom-secret",
    }
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)

    policy = ShellSandboxPolicy(enabled=True, filesystem_mode="workspace_write", network_mode="restricted")
    env = build_sandbox_env(
        policy,
        sandbox_home="/tmp/sbx-home",
        sandbox_tmp="/tmp/sbx-tmp",
        backend_name="test-backend",
        extra_path_dirs=["/custom/bin"],
        platform=target_platform,
    )
    for key in secrets:
        assert key not in env
        assert all(val != secrets[key] for val in env.values())

    assert env["CODING_AGENT_SANDBOX"] == "1"
    assert env["CODING_AGENT_SANDBOX_BACKEND"] == "test-backend"
    assert env["CODING_AGENT_SANDBOX_NET"] == "restricted"
    if target_platform == "win32":
        assert env["USERPROFILE"] == "/tmp/sbx-home"
        assert env["TEMP"] == "/tmp/sbx-tmp"
        assert env["TMP"] == "/tmp/sbx-tmp"
        assert "ComSpec" in env
    else:
        assert env["HOME"] == "/tmp/sbx-home"
        assert env["TMPDIR"] == "/tmp/sbx-tmp"
        assert "/custom/bin" in env["PATH"]


def test_build_bwrap_args_mounts_network_and_sensitive_masks(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".git").mkdir()
    (workspace / ".env").write_text("SECRET=1\n", encoding="utf-8")
    out_dir = workspace / "out"
    out_dir.mkdir()
    mask_dir = tmp_path / "mask_dir"
    mask_dir.mkdir()
    mask_file = tmp_path / "mask_file"
    mask_file.write_text("", encoding="utf-8")

    policy = ShellSandboxPolicy(enabled=True, filesystem_mode="read_only", network_mode="restricted")
    args = build_bwrap_args(
        "/usr/bin/bwrap",
        command="echo hi",
        workspace=str(workspace),
        policy=policy,
        shell_config=ShellConfig(shell="/bin/bash", args=("-c",), command_transport="argv", shell_kind="bash"),
        ro_paths=[],
        writable_paths=(str(out_dir),),
        sensitive_targets=collect_sensitive_paths(str(workspace)),
        mask_dir=str(mask_dir),
        mask_file=str(mask_file),
        clean_env={"HOME": "/tmp/sandbox-home", "PATH": "/usr/bin:/bin"},
    )
    assert "--unshare-user" in args
    assert "--unshare-pid" in args
    assert "--unshare-ipc" in args
    assert "--unshare-net" in args
    assert "--die-with-parent" in args
    assert "--clearenv" in args
    assert "--uid" in args and "65534" in args
    assert ["--ro-bind", str(workspace), str(workspace)] == _find_triple(args, "--ro-bind", str(workspace))
    assert ["--bind", str(out_dir), str(out_dir)] == _find_triple(args, "--bind", str(out_dir))
    assert str(mask_dir) in args
    assert str(mask_file) in args

    allowed_net_args = build_bwrap_args(
        "/usr/bin/bwrap",
        command="echo hi",
        workspace=str(workspace),
        policy=ShellSandboxPolicy(enabled=True, filesystem_mode="workspace_write", network_mode="allowed"),
        shell_config=ShellConfig(shell="/bin/bash", args=("-c",), command_transport="argv", shell_kind="bash"),
        ro_paths=[],
        writable_paths=(),
        sensitive_targets=[],
        mask_dir=str(mask_dir),
        mask_file=str(mask_file),
        clean_env={"PATH": "/usr/bin:/bin"},
    )
    assert "--unshare-net" not in allowed_net_args
    assert ["--bind", str(workspace), str(workspace)] == _find_triple(allowed_net_args, "--bind", str(workspace))


def _find_triple(args: list[str], flag: str, target: str) -> list[str]:
    for idx in range(len(args) - 2):
        if args[idx] == flag and args[idx + 2] == target:
            return args[idx:idx + 3]
    return []


def test_build_seatbelt_profile_rules(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    profile_restricted = build_seatbelt_profile(
        workspace=str(workspace),
        policy=ShellSandboxPolicy(enabled=True, filesystem_mode="read_only", network_mode="restricted"),
        ro_paths=(),
        writable_paths=(),
        sandbox_tmp=str(tmp_path / "tmp"),
        sandbox_home=str(tmp_path / "home"),
    )
    assert "(deny default)" in profile_restricted
    assert "(deny network*)" in profile_restricted
    assert "(deny file-read* file-write*" in profile_restricted
    assert "[eE][nN][vV]" in profile_restricted
    assert "[gG][iI][tT]" in profile_restricted

    profile_allowed = build_seatbelt_profile(
        workspace=str(workspace),
        policy=ShellSandboxPolicy(enabled=True, filesystem_mode="workspace_write", network_mode="allowed"),
        ro_paths=(),
        writable_paths=(),
        sandbox_tmp=str(tmp_path / "tmp"),
        sandbox_home=str(tmp_path / "home"),
    )
    assert "(allow network*)" in profile_allowed
    assert "(allow file-write*" in profile_allowed


def test_build_docker_args_hardening(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (workspace / ".git").mkdir()
    mask_file = tmp_path / "mask_file"
    mask_file.write_text("", encoding="utf-8")

    args = build_docker_args(
        "/usr/bin/docker",
        image="python:3.13-slim",
        container_name="coding-agent-sbx-test",
        command="echo ok",
        workspace=str(workspace),
        policy=ShellSandboxPolicy(enabled=True, filesystem_mode="read_only", network_mode="restricted"),
        writable_paths=(),
        ro_paths=(),
        sensitive_targets=collect_sensitive_paths(str(workspace)),
        mask_file=str(mask_file),
        clean_env={"PATH": "/usr/bin:/bin"},
    )
    assert "--read-only" in args
    assert "--cap-drop=ALL" in args
    assert "--security-opt=no-new-privileges:true" in args
    assert "--pids-limit=256" in args
    assert "--network=none" in args
    assert any("dst=/workspace,readonly" in a for a in args)
    assert any("/workspace/.env" in a for a in args)


def test_windows_command_line_and_unicode_env_block() -> None:
    cmdline = build_windows_cmd_command_line(r"C:\Windows\System32\cmd.exe", '"python.exe" -c "print(1)"')
    assert cmdline == r'"C:\Windows\System32\cmd.exe" /d /s /c ""python.exe" -c "print(1)""'

    block = build_unicode_env_block({"b": "2", "A": "1"})
    decoded = block.decode("utf-16-le")
    assert decoded == "A=1\x00b=2\x00\x00"


def test_fail_closed_when_backend_unavailable_never_runs_host_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_probe_cache()

    class BrokenBackend(SandboxBackend):
        name = "linux-bwrap"
        shell_kind = "bash"

        def probe(self) -> SandboxProbeResult:
            return SandboxProbeResult(self.name, False, self.shell_kind, "missing bwrap binary")

        async def spawn(self, command: str, *, workspace: str, policy: ShellSandboxPolicy, shell_config: ShellConfig) -> SandboxProcess:
            raise AssertionError("spawn must not be invoked when probe fails")

    monkeypatch.setattr(
        "agent_core.sandbox.manager._platform_candidates",
        lambda _plat, docker_image=None: [BrokenBackend()],
    )

    policy = ShellSandboxPolicy(enabled=True, backend="auto")
    status = probe_sandbox_status(policy, refresh=True)
    assert status.enabled is True
    assert status.active is False
    assert status.available is False
    assert status.error_code == "SANDBOX_UNAVAILABLE"
    assert status.reason and "missing bwrap" in status.reason

    marker = tmp_path / "must_not_exist.txt"
    tool = BashTool(cwd=str(tmp_path), sandbox_policy=policy)

    with pytest.raises(ToolExecutionError) as exc_info:
        asyncio.run(tool.execute("call-1", {"command": f"echo escaped > {marker}"}))
    assert exc_info.value.status == "blocked"
    assert exc_info.value.details["code"] == "SANDBOX_UNAVAILABLE"
    assert exc_info.value.details["sandbox"]["enforced"] is False
    assert not marker.exists()

    raw = asyncio.run(tool.run_raw(f"echo escaped > {marker}"))
    assert raw.exit_code == -1
    assert raw.error_code == "SANDBOX_UNAVAILABLE"
    assert not marker.exists()
    clear_probe_cache()


def test_fail_closed_on_unsupported_platform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_probe_cache()
    monkeypatch.setattr("agent_core.sandbox.manager.sys.platform", "freebsd14")

    policy = ShellSandboxPolicy(enabled=True, backend="auto")
    status = probe_sandbox_status(policy, refresh=True)
    assert status.active is False
    assert status.error_code == "SANDBOX_UNSUPPORTED_PLATFORM"

    tool = BashTool(cwd=str(tmp_path), sandbox_policy=policy)
    with pytest.raises(ToolExecutionError) as exc_info:
        asyncio.run(tool.execute("call-1", {"command": "echo hi"}))
    assert exc_info.value.status == "blocked"
    assert exc_info.value.details["code"] == "SANDBOX_UNSUPPORTED_PLATFORM"
    clear_probe_cache()


def test_fail_closed_on_backend_init_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_probe_cache()

    class InitFailingBackend(SandboxBackend):
        name = "linux-namespace"
        shell_kind = "bash"

        def probe(self) -> SandboxProbeResult:
            return SandboxProbeResult(self.name, True, self.shell_kind)

        async def spawn(self, command: str, *, workspace: str, policy: ShellSandboxPolicy, shell_config: ShellConfig) -> SandboxProcess:
            raise SandboxExecutionError("SANDBOX_INIT_FAILED", "simulated init error", backend=self.name)

    monkeypatch.setattr(
        "agent_core.sandbox.manager._platform_candidates",
        lambda _plat, docker_image=None: [InitFailingBackend()],
    )

    tool = BashTool(cwd=str(tmp_path), sandbox_policy=ShellSandboxPolicy(enabled=True))
    with pytest.raises(ToolExecutionError) as exc_info:
        asyncio.run(tool.execute("call-1", {"command": "echo hi"}))
    assert exc_info.value.status == "blocked"
    assert exc_info.value.details["code"] == "SANDBOX_INIT_FAILED"
    assert exc_info.value.details["sandbox"]["enforced"] is False
    clear_probe_cache()


def test_failed_probe_cache_expires_after_ttl_and_supports_explicit_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.sandbox import manager as sbx_manager

    clear_probe_cache()
    clock = [100.0]
    probe_calls = 0
    available = [False]

    class RecoveringBackend(SandboxBackend):
        name = "docker"
        shell_kind = "bash"

        def probe(self) -> SandboxProbeResult:
            nonlocal probe_calls
            probe_calls += 1
            if available[0]:
                return SandboxProbeResult(self.name, True, self.shell_kind)
            return SandboxProbeResult(self.name, False, self.shell_kind, "docker daemon stopped")

        async def spawn(
            self, command: str, *, workspace: str, policy: ShellSandboxPolicy, shell_config: ShellConfig
        ) -> SandboxProcess:
            raise AssertionError("unreachable")

    monkeypatch.setattr(sbx_manager.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        sbx_manager,
        "_backend_by_name",
        lambda name, docker_image=None: RecoveringBackend() if name == "docker" else None,
    )

    policy = ShellSandboxPolicy(enabled=True, backend="docker")
    try:
        # 1. First failed probe is cached while within TTL.
        first = probe_sandbox_status(policy)
        assert first.available is False
        assert probe_calls == 1

        clock[0] += sbx_manager._FAILURE_PROBE_TTL_SECONDS / 2
        available[0] = True
        within_ttl = probe_sandbox_status(policy)
        assert within_ttl.available is False
        assert probe_calls == 1

        # 2. Once TTL expires, the backend is re-probed and automatically recovers.
        clock[0] += sbx_manager._FAILURE_PROBE_TTL_SECONDS + 1.0
        recovered = probe_sandbox_status(policy)
        assert recovered.available is True
        assert recovered.active is True
        assert recovered.backend == "docker"
        assert probe_calls == 2

        # 3. Explicit refresh bypasses a fresh failure cache immediately.
        clear_probe_cache()
        available[0] = False
        failed_again = probe_sandbox_status(policy)
        assert failed_again.available is False
        assert probe_calls == 3

        available[0] = True
        refreshed = probe_sandbox_status(policy, refresh=True)
        assert refreshed.available is True
        assert probe_calls == 4
    finally:
        clear_probe_cache()
