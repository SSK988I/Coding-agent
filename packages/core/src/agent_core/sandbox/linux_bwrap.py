"""Linux Bubblewrap (bwrap) OS sandbox backend."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile

from agent_core.sandbox.base import SandboxBackend, SandboxProbeResult, SandboxProcess, SubprocessSandboxProcess
from agent_core.sandbox.env import build_sandbox_env
from agent_core.sandbox.policy import (
    SandboxBackendName,
    SandboxExecutionError,
    SensitiveTarget,
    ShellSandboxPolicy,
    collect_sensitive_paths,
    resolve_canonical_workspace,
    runtime_read_only_prefixes,
    validate_extra_paths,
)
from agent_core.shell import ShellConfig

_SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/nix", "/opt", "/etc")


def _cleanup_staging(staging: str, mask_dir: str | None, mask_file: str | None) -> None:
    for path, mode in ((mask_dir, 0o700), (mask_file, 0o600)):
        if path and os.path.exists(path):
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    shutil.rmtree(staging, ignore_errors=True)


def build_bwrap_args(
    bwrap_bin: str,
    *,
    command: str,
    workspace: str,
    policy: ShellSandboxPolicy,
    shell_config: ShellConfig,
    ro_paths: list[str],
    writable_paths: tuple[str, ...],
    sensitive_targets: list[SensitiveTarget],
    mask_dir: str,
    mask_file: str,
    clean_env: dict[str, str],
    sandbox_tmp: str = "/tmp/sandbox-tmp",
    sandbox_home: str = "/tmp/sandbox-home",
) -> list[str]:
    """Build deterministic ``bwrap`` invocation arguments for *policy*."""
    args: list[str] = [
        bwrap_bin,
        "--unshare-user",
        "--unshare-ipc",
        "--unshare-pid",
        "--unshare-uts",
        "--unshare-cgroup",
        "--uid", "65534",
        "--gid", "65534",
        "--die-with-parent",
        "--new-session",
    ]
    if policy.network_mode == "restricted":
        args.append("--unshare-net")

    args.extend(["--tmpfs", "/"])

    for sys_dir in _SYSTEM_DIRS:
        if not os.path.lexists(sys_dir):
            continue
        if os.path.islink(sys_dir):
            args.extend(["--symlink", os.readlink(sys_dir), sys_dir])
        elif os.path.isdir(sys_dir):
            args.extend(["--ro-bind", sys_dir, sys_dir])

    args.extend([
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--dir", sandbox_tmp,
        "--dir", sandbox_home,
    ])

    for path in ro_paths:
        if os.path.exists(path):
            args.extend(["--ro-bind", path, path])

    if policy.filesystem_mode == "read_only":
        args.extend(["--ro-bind", workspace, workspace])
    else:
        args.extend(["--bind", workspace, workspace])

    for path in writable_paths:
        if os.path.exists(path):
            args.extend(["--bind", path, path])

    for target in sensitive_targets:
        if target.is_symlink:
            continue
        if target.is_dir:
            args.extend(["--ro-bind", mask_dir, target.path])
        else:
            args.extend(["--ro-bind", mask_file, target.path])

    args.append("--clearenv")
    for key, value in sorted(clean_env.items()):
        args.extend(["--setenv", key, value])

    args.extend(["--chdir", workspace, "--", shell_config.shell, *shell_config.args, command])
    return args


class LinuxBwrapBackend(SandboxBackend):
    """OS-level isolation using Bubblewrap (``bwrap``), recommended on Ubuntu 24.04+."""

    name: SandboxBackendName = "linux-bwrap"
    shell_kind: str = "bash"

    def probe(self) -> SandboxProbeResult:
        if not sys.platform.startswith("linux"):
            return SandboxProbeResult(self.name, False, self.shell_kind, "仅支持 Linux 平台")
        bwrap_bin = shutil.which("bwrap")
        if not bwrap_bin:
            return SandboxProbeResult(self.name, False, self.shell_kind, "未安装 bubblewrap (bwrap)")

        staging = tempfile.mkdtemp(prefix="coding-agent-bwrap-probe-")
        mask_dir = os.path.join(staging, "mask_dir")
        mask_file = os.path.join(staging, "mask_file")
        probe_ws = os.path.join(staging, "ws")
        try:
            os.makedirs(probe_ws, exist_ok=True)
            os.makedirs(os.path.join(probe_ws, ".git"), exist_ok=True)
            with open(os.path.join(probe_ws, ".env"), "w", encoding="utf-8") as stream:
                stream.write("SECRET=1\n")
            os.makedirs(mask_dir, mode=0o000, exist_ok=True)
            os.chmod(mask_dir, 0o000)
            fd = os.open(mask_file, os.O_CREAT | os.O_WRONLY, 0o000)
            os.close(fd)
            os.chmod(mask_file, 0o000)

            probe_policy = ShellSandboxPolicy(enabled=True, filesystem_mode="read_only", network_mode="restricted")
            clean_env = build_sandbox_env(
                probe_policy,
                sandbox_home="/tmp/sandbox-home",
                sandbox_tmp="/tmp/sandbox-tmp",
                backend_name=self.name,
                platform="linux",
            )
            args = build_bwrap_args(
                bwrap_bin,
                command="true",
                workspace=probe_ws,
                policy=probe_policy,
                shell_config=ShellConfig(
                    shell="/bin/sh",
                    args=("-c",),
                    command_transport="argv",
                    shell_kind="bash",
                ),
                ro_paths=[],
                writable_paths=(),
                sensitive_targets=collect_sensitive_paths(probe_ws),
                mask_dir=mask_dir,
                mask_file=mask_file,
                clean_env=clean_env,
            )
            proc = subprocess.run(args, capture_output=True, text=True, timeout=8)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip() or f"exit={proc.returncode}"
                return SandboxProbeResult(self.name, False, self.shell_kind, f"bwrap 预检失败：{detail}")
            return SandboxProbeResult(self.name, True, self.shell_kind)
        except (OSError, subprocess.SubprocessError) as exc:
            return SandboxProbeResult(self.name, False, self.shell_kind, f"bwrap 不可用：{exc}")
        finally:
            _cleanup_staging(staging, mask_dir, mask_file)

    async def spawn(
        self,
        command: str,
        *,
        workspace: str,
        policy: ShellSandboxPolicy,
        shell_config: ShellConfig,
    ) -> SandboxProcess:
        bwrap_bin = shutil.which("bwrap")
        if not bwrap_bin:
            raise SandboxExecutionError("SANDBOX_UNAVAILABLE", "未安装 bubblewrap (bwrap)", backend=self.name)

        canonical_ws = resolve_canonical_workspace(workspace)
        writable_paths = validate_extra_paths(canonical_ws, policy.writable_paths, writable=True)
        extra_ro = validate_extra_paths(canonical_ws, policy.read_only_paths, writable=False)
        ro_paths = list(dict.fromkeys((*runtime_read_only_prefixes(canonical_ws), *extra_ro)))

        sensitive = collect_sensitive_paths(canonical_ws)
        for extra_w in writable_paths:
            if os.path.isdir(extra_w):
                sensitive.extend(collect_sensitive_paths(extra_w))

        staging = tempfile.mkdtemp(prefix="coding-agent-bwrap-")
        mask_dir = os.path.join(staging, "mask_dir")
        mask_file = os.path.join(staging, "mask_file")
        try:
            os.makedirs(mask_dir, mode=0o000, exist_ok=True)
            os.chmod(mask_dir, 0o000)
            fd = os.open(mask_file, os.O_CREAT | os.O_WRONLY, 0o000)
            os.close(fd)
            os.chmod(mask_file, 0o000)

            sandbox_tmp = "/tmp/sandbox-tmp"
            sandbox_home = "/tmp/sandbox-home"
            extra_path_dirs = [
                os.path.dirname(os.path.abspath(sys.executable)),
                os.path.dirname(os.path.realpath(sys.executable)),
                os.path.dirname(os.path.abspath(shell_config.shell)),
            ]
            clean_env = build_sandbox_env(
                policy,
                sandbox_home=sandbox_home,
                sandbox_tmp=sandbox_tmp,
                backend_name=self.name,
                extra_path_dirs=extra_path_dirs,
                platform="linux",
            )
            args = build_bwrap_args(
                bwrap_bin,
                command=command,
                workspace=canonical_ws,
                policy=policy,
                shell_config=shell_config,
                ro_paths=ro_paths,
                writable_paths=writable_paths,
                sensitive_targets=sensitive,
                mask_dir=mask_dir,
                mask_file=mask_file,
                clean_env=clean_env,
                sandbox_tmp=sandbox_tmp,
                sandbox_home=sandbox_home,
            )
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=canonical_ws,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            _cleanup_staging(staging, mask_dir, mask_file)
            raise SandboxExecutionError(
                "SANDBOX_INIT_FAILED",
                f"启动 bwrap 沙箱失败：{exc}",
                backend=self.name,
            ) from exc

        return SubprocessSandboxProcess(
            proc,
            backend_name=self.name,
            shell_kind=self.shell_kind,
            on_cleanup=lambda: _cleanup_staging(staging, mask_dir, mask_file),
        )
