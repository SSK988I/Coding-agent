"""Operating-system shell sandbox policy, backends, and preflight manager."""
from agent_core.sandbox.base import SandboxBackend, SandboxProbeResult, SandboxProcess
from agent_core.sandbox.docker_backend import build_docker_args
from agent_core.sandbox.env import build_sandbox_env
from agent_core.sandbox.linux_bwrap import build_bwrap_args
from agent_core.sandbox.macos_seatbelt import build_seatbelt_profile
from agent_core.sandbox.manager import (
    async_probe_sandbox_status,
    async_resolve_sandbox_backend,
    clear_probe_cache,
    probe_sandbox_status,
    resolve_sandbox_backend,
    spawn_sandboxed_shell,
)
from agent_core.sandbox.policy import (
    SANDBOX_BACKENDS,
    SANDBOX_FILESYSTEM_MODES,
    SANDBOX_NETWORK_MODES,
    SENSITIVE_DIR_NAMES,
    SandboxBackendName,
    SandboxExecutionError,
    SandboxFilesystemMode,
    SandboxNetworkMode,
    SandboxStatus,
    SensitiveTarget,
    ShellSandboxPolicy,
    collect_sensitive_paths,
    has_sensitive_segment,
    is_sensitive_name,
    normalize_sandbox_backend,
    normalize_sandbox_filesystem_mode,
    normalize_sandbox_network_mode,
    resolve_canonical_workspace,
    validate_extra_paths,
)
from agent_core.sandbox.windows_appcontainer import (
    build_unicode_env_block,
    build_windows_cmd_command_line,
)

__all__ = [
    "SANDBOX_BACKENDS",
    "SANDBOX_FILESYSTEM_MODES",
    "SANDBOX_NETWORK_MODES",
    "SENSITIVE_DIR_NAMES",
    "SandboxBackend",
    "SandboxBackendName",
    "SandboxExecutionError",
    "SandboxFilesystemMode",
    "SandboxNetworkMode",
    "SandboxProbeResult",
    "SandboxProcess",
    "SandboxStatus",
    "SensitiveTarget",
    "ShellSandboxPolicy",
    "async_probe_sandbox_status",
    "async_resolve_sandbox_backend",
    "build_bwrap_args",
    "build_docker_args",
    "build_sandbox_env",
    "build_seatbelt_profile",
    "build_unicode_env_block",
    "build_windows_cmd_command_line",
    "clear_probe_cache",
    "collect_sensitive_paths",
    "has_sensitive_segment",
    "is_sensitive_name",
    "normalize_sandbox_backend",
    "normalize_sandbox_filesystem_mode",
    "normalize_sandbox_network_mode",
    "probe_sandbox_status",
    "resolve_canonical_workspace",
    "resolve_sandbox_backend",
    "spawn_sandboxed_shell",
    "validate_extra_paths",
]
