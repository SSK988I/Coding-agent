"""macOS Seatbelt (sandbox-exec) OS sandbox backend."""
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
    ShellSandboxPolicy,
    resolve_canonical_workspace,
    runtime_read_only_prefixes,
    validate_extra_paths,
)
from agent_core.shell import ShellConfig

_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_SYSTEM_READ_PREFIXES = (
    "/usr",
    "/bin",
    "/sbin",
    "/System",
    "/Library",
    "/private/etc",
    "/etc",
    "/private/var/db",
    "/private/var/run",
    "/private/var/select",
    "/dev",
    "/opt/homebrew",
    "/opt/local",
    "/Applications/Xcode.app",
)
_ROOT_TRAVERSAL_LITERALS = (
    "/",
    "/var",
    "/etc",
    "/tmp",
    "/private",
    "/private/var",
    "/private/tmp",
)
_ERE_META = frozenset(".^$*+?()[]{}|\\")


def _sbpl_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _ere_escape(value: str) -> str:
    """Escape only POSIX ERE metacharacters (avoiding Python re.escape's ``\\-``)."""
    return "".join(f"\\{ch}" if ch in _ERE_META else ch for ch in value)


def build_seatbelt_profile(
    *,
    workspace: str,
    policy: ShellSandboxPolicy,
    sandbox_home: str,
    sandbox_tmp: str,
    ro_paths: tuple[str, ...],
    writable_paths: tuple[str, ...],
) -> str:
    """Compile a macOS Seatbelt (SBPL) profile enforcing *policy*.

    In SBPL, the last matching rule takes precedence. Sensitive-path denies are
    placed after workspace allow rules so `.git`, `.ssh`, `.aws`, `.gnupg`, and
    `.env*` remain unreadable and unwritable even in `workspace_write` mode.
    Seatbelt evaluates canonicalized paths in the kernel, so symlinks pointing
    outside the workspace are denied automatically.
    """
    lines: list[str] = [
        "(version 1)",
        "(deny default)",
        "(allow process*)",
        "(allow signal (target same-sandbox))",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
        "(allow ipc-posix-shm*)",
        "(allow ipc-posix-sem)",
        "(allow ipc-sysv-sem)",
        "(allow pseudo-tty)",
        "(allow file-read-metadata)",
        "(allow file-map-executable)",
        '(allow file-ioctl (subpath "/dev"))',
    ]

    # Root symlink/directory traversal literals (never subpaths of /var or /tmp).
    root_literals = " ".join(f"(literal {_sbpl_quote(p)})" for p in _ROOT_TRAVERSAL_LITERALS)
    lines.append(f"(allow file-read* {root_literals})")

    # Read-only OS & runtime directories.
    read_subpaths = [p for p in _SYSTEM_READ_PREFIXES if os.path.exists(p)]
    read_subpaths.extend(ro_paths)
    if read_subpaths:
        subpaths = " ".join(f"(subpath {_sbpl_quote(p)})" for p in dict.fromkeys(read_subpaths))
        lines.append(f"(allow file-read* {subpaths})")

    lines.append('(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty"))')

    # Isolated sandbox temp & home directories (read + write).
    lines.append(
        f"(allow file-read* file-write* (subpath {_sbpl_quote(sandbox_tmp)}) (subpath {_sbpl_quote(sandbox_home)}))"
    )

    # Workspace access.
    lines.append(f"(allow file-read* (subpath {_sbpl_quote(workspace)}))")
    if policy.filesystem_mode == "workspace_write":
        lines.append(f"(allow file-write* (subpath {_sbpl_quote(workspace)}))")

    # Task-scoped additional writable directories.
    for extra in writable_paths:
        lines.append(f"(allow file-read* file-write* (subpath {_sbpl_quote(extra)}))")

    # Always deny sensitive entries inside workspace & writable roots (last wins).
    # macOS APFS is commonly case-insensitive, so use POSIX ERE character classes.
    protected_roots = [workspace, *writable_paths]
    for root in dict.fromkeys(protected_roots):
        base = _ere_escape(root.rstrip("/"))
        pattern = (
            f"^{base}(/.*)?/(\\.[gG][iI][tT]|\\.[sS][sS][hH]|\\.[aA][wW][sS]"
            "|\\.[gG][nN][uU][pP][gG]|\\.[eE][nN][vV][^/]*)(/.*)?$"
        )
        escaped_pattern = pattern.replace('"', '\\"')
        lines.append(f'(deny file-read* file-write* (regex #"{escaped_pattern}"))')

    # Network boundary.
    if policy.network_mode == "allowed":
        lines.append("(allow network*)")
        lines.append("(allow system-socket)")
    else:
        lines.append("(deny network*)")

    return "\n".join(lines) + "\n"


class MacOSSeatbeltBackend(SandboxBackend):
    """OS-level isolation on macOS using built-in ``/usr/bin/sandbox-exec``."""

    name: SandboxBackendName = "macos-seatbelt"
    shell_kind: str = "bash"

    def probe(self) -> SandboxProbeResult:
        if sys.platform != "darwin":
            return SandboxProbeResult(self.name, False, self.shell_kind, "仅支持 macOS 平台")
        if not os.path.isfile(_SANDBOX_EXEC):
            return SandboxProbeResult(self.name, False, self.shell_kind, "未找到 /usr/bin/sandbox-exec")

        staging = tempfile.mkdtemp(prefix="coding-agent-seatbelt-probe-")
        try:
            real_staging = os.path.realpath(staging)
            ws = os.path.join(real_staging, "ws")
            sbx_tmp = os.path.join(real_staging, "tmp")
            sbx_home = os.path.join(real_staging, "home")
            os.makedirs(ws, exist_ok=True)
            os.makedirs(sbx_tmp, exist_ok=True)
            os.makedirs(sbx_home, exist_ok=True)
            profile_path = os.path.join(real_staging, "profile.sb")
            profile = build_seatbelt_profile(
                workspace=ws,
                policy=ShellSandboxPolicy(enabled=True, filesystem_mode="read_only", network_mode="restricted"),
                sandbox_home=sbx_home,
                sandbox_tmp=sbx_tmp,
                ro_paths=(),
                writable_paths=(),
            )
            with open(profile_path, "w", encoding="utf-8") as stream:
                stream.write(profile)
            proc = subprocess.run(
                [_SANDBOX_EXEC, "-f", profile_path, "/bin/sh", "-c", "true"],
                cwd=ws,
                capture_output=True,
                text=True,
                timeout=8,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip() or f"exit={proc.returncode}"
                return SandboxProbeResult(self.name, False, self.shell_kind, f"sandbox-exec 预检失败：{detail}")
            return SandboxProbeResult(self.name, True, self.shell_kind)
        except (OSError, subprocess.SubprocessError) as exc:
            return SandboxProbeResult(self.name, False, self.shell_kind, f"sandbox-exec 不可用：{exc}")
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
        if not os.path.isfile(_SANDBOX_EXEC):
            raise SandboxExecutionError("SANDBOX_UNAVAILABLE", "未找到 /usr/bin/sandbox-exec", backend=self.name)

        canonical_ws = resolve_canonical_workspace(workspace)
        writable_paths = validate_extra_paths(canonical_ws, policy.writable_paths, writable=True)
        extra_ro = validate_extra_paths(canonical_ws, policy.read_only_paths, writable=False)
        ro_paths = tuple(dict.fromkeys((*runtime_read_only_prefixes(canonical_ws), *extra_ro)))

        staging = tempfile.mkdtemp(prefix="coding-agent-seatbelt-")
        real_staging = os.path.realpath(staging)
        sbx_tmp = os.path.join(real_staging, "tmp")
        sbx_home = os.path.join(real_staging, "home")
        profile_path = os.path.join(real_staging, "profile.sb")
        try:
            os.makedirs(sbx_tmp, mode=0o700, exist_ok=True)
            os.makedirs(sbx_home, mode=0o700, exist_ok=True)
            profile = build_seatbelt_profile(
                workspace=canonical_ws,
                policy=policy,
                sandbox_home=sbx_home,
                sandbox_tmp=sbx_tmp,
                ro_paths=ro_paths,
                writable_paths=writable_paths,
            )
            with open(profile_path, "w", encoding="utf-8") as stream:
                stream.write(profile)

            extra_path_dirs = [
                os.path.dirname(os.path.abspath(sys.executable)),
                os.path.dirname(os.path.realpath(sys.executable)),
                os.path.dirname(os.path.abspath(shell_config.shell)),
            ]
            clean_env = build_sandbox_env(
                policy,
                sandbox_home=sbx_home,
                sandbox_tmp=sbx_tmp,
                backend_name=self.name,
                extra_path_dirs=extra_path_dirs,
                platform="darwin",
            )
            proc = await asyncio.create_subprocess_exec(
                _SANDBOX_EXEC, "-f", profile_path,
                shell_config.shell, *shell_config.args, command,
                cwd=canonical_ws,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=clean_env,
                start_new_session=True,
            )
        except OSError as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise SandboxExecutionError(
                "SANDBOX_INIT_FAILED",
                f"启动 macOS Seatbelt 沙箱失败：{exc}",
                backend=self.name,
            ) from exc

        return SubprocessSandboxProcess(
            proc,
            backend_name=self.name,
            shell_kind=self.shell_kind,
            on_cleanup=lambda: shutil.rmtree(staging, ignore_errors=True),
        )
