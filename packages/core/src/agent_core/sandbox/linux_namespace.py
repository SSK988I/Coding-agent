"""Linux native unprivileged namespace sandbox backend (zero external sandbox binary)."""
from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile

from agent_core.sandbox.base import SandboxBackend, SandboxProbeResult, SandboxProcess, SubprocessSandboxProcess
from agent_core.sandbox.env import build_sandbox_env
from agent_core.sandbox.policy import (
    SandboxBackendName,
    SandboxExecutionError,
    ShellSandboxPolicy,
    collect_sensitive_paths,
    resolve_canonical_workspace,
    runtime_read_only_prefixes,
    validate_extra_paths,
)
from agent_core.shell import ShellConfig

_RUNNER_PATH = os.path.realpath(os.path.join(os.path.dirname(__file__), "_linux_ns_runner.py"))
_SUPPORTED_ARCHES = frozenset({"x86_64", "amd64", "aarch64", "arm64", "riscv64"})


class LinuxNamespaceBackend(SandboxBackend):
    """OS-level isolation using Linux user/mount/net/pid/ipc namespaces + pivot_root."""

    name: SandboxBackendName = "linux-namespace"
    shell_kind: str = "bash"

    def probe(self) -> SandboxProbeResult:
        if not sys.platform.startswith("linux"):
            return SandboxProbeResult(self.name, False, self.shell_kind, "仅支持 Linux 平台")
        arch = platform.machine().lower()
        if arch not in _SUPPORTED_ARCHES:
            return SandboxProbeResult(self.name, False, self.shell_kind, f"不支持的 Linux 架构：{arch}")
        unshare_bin = shutil.which("unshare")
        if not unshare_bin:
            return SandboxProbeResult(self.name, False, self.shell_kind, "未找到 unshare 命令（需要 util-linux）")
        if not os.path.isfile(_RUNNER_PATH):
            return SandboxProbeResult(self.name, False, self.shell_kind, "沙箱启动脚本缺失")

        # Real preflight check: verify unprivileged user+mount+net+pid+ipc namespace
        # creation AND pivot_root + nested userns work on this host (Ubuntu 24.04
        # AppArmor may restrict unprivileged user namespaces).
        staging = tempfile.mkdtemp(prefix="coding-agent-sbx-probe-")
        try:
            newroot = os.path.join(staging, "root")
            workspace = os.path.join(staging, "ws")
            os.makedirs(newroot, exist_ok=True)
            os.makedirs(workspace, exist_ok=True)
            spec = {
                "newroot": newroot,
                "workspace": workspace,
                "filesystem_mode": "read_only",
                "read_only_paths": list(runtime_read_only_prefixes(workspace)),
                "writable_paths": [],
                "sensitive_targets": [],
                "sandbox_tmp": "/tmp/sandbox-tmp",
                "sandbox_home": "/tmp/sandbox-home",
                "argv": ["/bin/sh", "-c", "true"],
                "env": build_sandbox_env(
                    ShellSandboxPolicy(enabled=True, filesystem_mode="read_only"),
                    sandbox_home="/tmp/sandbox-home",
                    sandbox_tmp="/tmp/sandbox-tmp",
                    backend_name=self.name,
                ),
            }
            launcher_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "CODING_AGENT_SBX_SPEC": json.dumps(spec),
            }
            proc = subprocess.run(
                [
                    unshare_bin,
                    "--user", "--map-root-user", "--mount", "--net", "--pid", "--ipc", "--fork",
                    sys.executable, "-I", _RUNNER_PATH,
                ],
                env=launcher_env,
                capture_output=True,
                text=True,
                timeout=8,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip() or f"exit={proc.returncode}"
                return SandboxProbeResult(
                    self.name, False, self.shell_kind,
                    f"Linux 命名空间沙箱预检失败（可能受 AppArmor/内核限制，建议安装 bubblewrap）：{detail}",
                )
            return SandboxProbeResult(self.name, True, self.shell_kind)
        except (OSError, subprocess.SubprocessError) as exc:
            return SandboxProbeResult(self.name, False, self.shell_kind, f"Linux 命名空间沙箱不可用：{exc}")
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    async def spawn(
        self,
        command: str,
        *,
        workspace: str,
        policy: ShellSandboxPolicy,
        shell_config: ShellConfig,
    ) -> SandboxProcess:
        unshare_bin = shutil.which("unshare")
        if not unshare_bin:
            raise SandboxExecutionError("SANDBOX_UNAVAILABLE", "未找到 unshare 命令", backend=self.name)

        canonical_ws = resolve_canonical_workspace(workspace)
        writable_paths = validate_extra_paths(canonical_ws, policy.writable_paths, writable=True)
        extra_ro = validate_extra_paths(canonical_ws, policy.read_only_paths, writable=False)
        ro_paths = list(dict.fromkeys((*runtime_read_only_prefixes(canonical_ws), *extra_ro)))

        sensitive = collect_sensitive_paths(canonical_ws)
        for extra_w in writable_paths:
            if os.path.isdir(extra_w):
                sensitive.extend(collect_sensitive_paths(extra_w))

        staging = tempfile.mkdtemp(prefix="coding-agent-sbx-")
        newroot = os.path.join(staging, "root")
        os.makedirs(newroot, exist_ok=True)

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

        shell_argv = [shell_config.shell, *shell_config.args, command]
        spec = {
            "newroot": newroot,
            "workspace": canonical_ws,
            "filesystem_mode": policy.filesystem_mode,
            "read_only_paths": ro_paths,
            "writable_paths": list(writable_paths),
            "sensitive_targets": [
                {"path": t.path, "is_dir": t.is_dir, "is_symlink": t.is_symlink}
                for t in sensitive
            ],
            "sandbox_tmp": sandbox_tmp,
            "sandbox_home": sandbox_home,
            "argv": shell_argv,
            "env": clean_env,
        }

        unshare_args = [unshare_bin, "--user", "--map-root-user", "--mount", "--pid", "--ipc", "--fork"]
        if policy.network_mode == "restricted":
            unshare_args.append("--net")
        unshare_args.extend([sys.executable, "-I", _RUNNER_PATH])

        launcher_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CODING_AGENT_SBX_SPEC": json.dumps(spec),
        }

        try:
            proc = await asyncio.create_subprocess_exec(
                *unshare_args,
                cwd=canonical_ws,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=launcher_env,
                start_new_session=True,
            )
        except OSError as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise SandboxExecutionError(
                "SANDBOX_INIT_FAILED",
                f"启动 Linux 命名空间沙箱失败：{exc}",
                backend=self.name,
            ) from exc

        return SubprocessSandboxProcess(
            proc,
            backend_name=self.name,
            shell_kind=self.shell_kind,
            on_cleanup=lambda: shutil.rmtree(staging, ignore_errors=True),
        )
