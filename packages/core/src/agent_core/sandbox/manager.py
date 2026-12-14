"""Backend registry, platform auto-selection, cached probing, and execution entrypoint."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
import shutil
import sys
import threading
import time
from typing import Callable

from agent_core.sandbox.base import SandboxBackend, SandboxProbeResult, SandboxProcess
from agent_core.sandbox.docker_backend import DockerSandboxBackend
from agent_core.sandbox.linux_bwrap import LinuxBwrapBackend
from agent_core.sandbox.linux_namespace import LinuxNamespaceBackend
from agent_core.sandbox.macos_seatbelt import MacOSSeatbeltBackend
from agent_core.sandbox.policy import (
    SandboxBackendName,
    SandboxExecutionError,
    SandboxStatus,
    ShellSandboxPolicy,
)
from agent_core.sandbox.windows_appcontainer import WindowsAppContainerBackend
from agent_core.shell import ShellConfig

_CacheKey = tuple[str, str, str | None, str | None, str | None]

# Failed probes expire after a short TTL so recovering the host environment
# (e.g. starting Docker daemon, pulling an image, installing bwrap) takes effect
# without restarting the process, while avoiding repeated 5s probes on every poll.
_FAILURE_PROBE_TTL_SECONDS = 15.0


@dataclass(frozen=True)
class _ProbeCacheEntry:
    result: SandboxProbeResult
    recorded_at: float


_PROBE_CACHE: dict[_CacheKey, _ProbeCacheEntry] = {}
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_KEY_LOCKS: dict[_CacheKey, threading.Lock] = {}


def clear_probe_cache() -> None:
    """Clear cached backend preflight probes (useful for tests)."""
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()
        _PROBE_KEY_LOCKS.clear()


def _platform_candidates(platform_name: str, docker_image: str | None = None) -> list[SandboxBackend]:
    if platform_name.startswith("linux"):
        return [LinuxBwrapBackend(), LinuxNamespaceBackend(), DockerSandboxBackend(image=docker_image)]
    if platform_name == "darwin":
        return [MacOSSeatbeltBackend(), DockerSandboxBackend(image=docker_image)]
    if platform_name == "win32":
        return [WindowsAppContainerBackend(), DockerSandboxBackend(image=docker_image)]
    return []


def _backend_by_name(name: SandboxBackendName, docker_image: str | None = None) -> SandboxBackend | None:
    factories: dict[str, Callable[[], SandboxBackend]] = {
        "linux-bwrap": LinuxBwrapBackend,
        "linux-namespace": LinuxNamespaceBackend,
        "macos-seatbelt": MacOSSeatbeltBackend,
        "windows-appcontainer": WindowsAppContainerBackend,
        "docker": lambda: DockerSandboxBackend(image=docker_image),
    }
    factory = factories.get(name)
    return factory() if factory is not None else None


def _is_entry_fresh(entry: _ProbeCacheEntry, now: float) -> bool:
    if entry.result.available:
        return True
    return (now - entry.recorded_at) < _FAILURE_PROBE_TTL_SECONDS


def _probe_cached(backend: SandboxBackend, *, docker_image: str | None = None, refresh: bool = False) -> SandboxProbeResult:
    cache_key: _CacheKey = (
        sys.platform,
        backend.name,
        docker_image if backend.name == "docker" else None,
        shutil.which("bwrap") if backend.name == "linux-bwrap" else (
            shutil.which("unshare") if backend.name == "linux-namespace" else (
                shutil.which("docker") if backend.name == "docker" else None
            )
        ),
        os.environ.get("PATH") if backend.name in {"linux-bwrap", "linux-namespace", "docker"} else None,
    )
    now = time.monotonic()
    with _PROBE_CACHE_LOCK:
        if not refresh:
            cached = _PROBE_CACHE.get(cache_key)
            if cached is not None and _is_entry_fresh(cached, now):
                return cached.result
        key_lock = _PROBE_KEY_LOCKS.setdefault(cache_key, threading.Lock())

    with key_lock:
        if not refresh:
            now_locked = time.monotonic()
            with _PROBE_CACHE_LOCK:
                cached = _PROBE_CACHE.get(cache_key)
                if cached is not None and _is_entry_fresh(cached, now_locked):
                    return cached.result
        result = backend.probe()
        recorded_at = time.monotonic()
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE[cache_key] = _ProbeCacheEntry(result=result, recorded_at=recorded_at)
        return result


def resolve_sandbox_backend(
    policy: ShellSandboxPolicy,
    *,
    refresh: bool = False,
) -> tuple[SandboxBackend | None, SandboxProbeResult]:
    """Resolve and preflight-check the OS sandbox backend for *policy*."""
    if policy.backend != "auto":
        backend = _backend_by_name(policy.backend, docker_image=policy.docker_image)
        if backend is None:
            return None, SandboxProbeResult(
                policy.backend, False, "bash",
                f"未知的沙箱后端：{policy.backend}",
            )
        probe = _probe_cached(backend, docker_image=policy.docker_image, refresh=refresh)
        return (backend if probe.available else None), probe

    candidates = _platform_candidates(sys.platform, docker_image=policy.docker_image)
    if not candidates:
        return None, SandboxProbeResult(
            "auto", False, "bash",
            f"当前操作系统平台（{sys.platform}）暂不支持操作系统级 Shell 沙箱",
        )

    failures: list[str] = []
    for candidate in candidates:
        probe = _probe_cached(candidate, docker_image=policy.docker_image, refresh=refresh)
        if probe.available:
            return candidate, probe
        if probe.reason:
            failures.append(f"{candidate.name}: {probe.reason}")

    summary = "；".join(failures) if failures else f"当前平台（{sys.platform}）没有可用的沙箱隔离后端"
    return None, SandboxProbeResult("auto", False, "bash", summary)


def _build_sandbox_status(
    policy: ShellSandboxPolicy,
    backend: SandboxBackend | None,
    probe: SandboxProbeResult,
    *,
    default_shell_kind: str = "bash",
) -> SandboxStatus:
    available = backend is not None and probe.available
    error_code: str | None = None
    if not available:
        if not _platform_candidates(sys.platform, docker_image=policy.docker_image) and policy.backend == "auto":
            error_code = "SANDBOX_UNSUPPORTED_PLATFORM"
        elif policy.backend != "auto" and (
            (policy.backend.startswith("linux-") and not sys.platform.startswith("linux"))
            or (policy.backend == "macos-seatbelt" and sys.platform != "darwin")
            or (policy.backend == "windows-appcontainer" and sys.platform != "win32")
        ):
            error_code = "SANDBOX_UNSUPPORTED_PLATFORM"
        else:
            error_code = "SANDBOX_UNAVAILABLE"

    effective_shell_kind = (
        backend.shell_kind if (policy.enabled and available and backend is not None) else default_shell_kind
    )
    return SandboxStatus(
        enabled=policy.enabled,
        active=bool(policy.enabled and available),
        available=available,
        backend=backend.name if available and backend is not None else None,
        requested_backend=policy.backend,
        filesystem_mode=policy.filesystem_mode,
        network_mode=policy.network_mode,
        writable_paths=policy.writable_paths,
        platform=sys.platform,
        shell_kind=effective_shell_kind,
        reason=None if available else probe.reason,
        error_code=None if available else error_code,
    )


def probe_sandbox_status(
    policy: ShellSandboxPolicy,
    *,
    default_shell_kind: str = "bash",
    refresh: bool = False,
) -> SandboxStatus:
    """Compute the authoritative status payload for CLI, TUI, and Desktop."""
    backend, probe = resolve_sandbox_backend(policy, refresh=refresh)
    return _build_sandbox_status(policy, backend, probe, default_shell_kind=default_shell_kind)


async def async_resolve_sandbox_backend(
    policy: ShellSandboxPolicy,
    *,
    refresh: bool = False,
) -> tuple[SandboxBackend | None, SandboxProbeResult]:
    """Run :func:`resolve_sandbox_backend` in a worker thread without blocking the event loop."""
    return await asyncio.to_thread(resolve_sandbox_backend, policy, refresh=refresh)


async def async_probe_sandbox_status(
    policy: ShellSandboxPolicy,
    *,
    default_shell_kind: str = "bash",
    refresh: bool = False,
) -> SandboxStatus:
    """Run :func:`probe_sandbox_status` in a worker thread without blocking the event loop."""
    return await asyncio.to_thread(
        probe_sandbox_status,
        policy,
        default_shell_kind=default_shell_kind,
        refresh=refresh,
    )


async def spawn_sandboxed_shell(
    command: str,
    *,
    workspace: str,
    policy: ShellSandboxPolicy,
    shell_config: ShellConfig,
) -> SandboxProcess:
    """Fail-closed entrypoint that spawns *command* inside the resolved OS sandbox."""
    if not policy.enabled:
        raise SandboxExecutionError("SANDBOX_INVALID_POLICY", "沙箱未启用")

    backend, probe = await async_resolve_sandbox_backend(policy)
    status = _build_sandbox_status(policy, backend, probe, default_shell_kind=shell_config.shell_kind)
    if backend is None or not probe.available:
        code = status.error_code or "SANDBOX_UNAVAILABLE"
        reason = probe.reason or "未找到可用的操作系统沙箱后端"
        raise SandboxExecutionError(
            code,
            f"Shell 沙箱已启用，但当前环境无法提供操作系统级隔离，已阻止执行：{reason}",
            backend=policy.backend if policy.backend != "auto" else None,
            details={"sandbox": status.to_payload()},
        )

    return await backend.spawn(
        command,
        workspace=workspace,
        policy=policy,
        shell_config=shell_config,
    )
