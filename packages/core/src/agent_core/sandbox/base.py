"""Backend interface and unified async sandboxed process wrapper."""
from __future__ import annotations

import asyncio
import os
import signal as os_signal
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from agent_core.sandbox.policy import SandboxBackendName, ShellSandboxPolicy
from agent_core.shell import ShellConfig


@dataclass(frozen=True)
class SandboxProbeResult:
    """Result of probing whether a sandbox backend can execute on this host."""

    backend: SandboxBackendName
    available: bool
    shell_kind: str
    reason: str | None = None


class SandboxProcess(ABC):
    """Unified handle for an OS-sandboxed shell process tree."""

    backend_name: str
    shell_kind: str

    @property
    @abstractmethod
    def returncode(self) -> int | None:
        """Process exit code once terminated, else None."""

    @abstractmethod
    async def read_chunk(self, size: int = 8192) -> bytes:
        """Read the next chunk of combined stdout/stderr (b'' on EOF)."""

    @abstractmethod
    async def wait(self) -> int:
        """Wait for process completion and return exit code."""

    @abstractmethod
    async def terminate_tree(self) -> None:
        """Force-terminate the sandboxed process and every descendant."""

    @abstractmethod
    async def cleanup(self) -> None:
        """Release ephemeral temp directories, ACLs, profiles, or containers."""


class SubprocessSandboxProcess(SandboxProcess):
    """SandboxProcess backed by an ``asyncio.subprocess.Process``."""

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        *,
        backend_name: str,
        shell_kind: str,
        on_cleanup: Callable[[], Awaitable[None] | None] | None = None,
        on_terminate: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        self._proc = proc
        self.backend_name = backend_name
        self.shell_kind = shell_kind
        self._on_cleanup = on_cleanup
        self._on_terminate = on_terminate
        self._cleaned = False

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    async def read_chunk(self, size: int = 8192) -> bytes:
        if self._proc.stdout is None:
            return b""
        return await self._proc.stdout.read(size)

    async def wait(self) -> int:
        return await self._proc.wait()

    async def terminate_tree(self) -> None:
        if self._on_terminate is not None:
            maybe = self._on_terminate()
            if maybe is not None:
                await maybe
        if self._proc.returncode is not None:
            return
        if sys.platform == "win32" and self._proc.pid:
            killer: asyncio.subprocess.Process | None = None
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/PID", str(self._proc.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=3.0)
            except (OSError, TimeoutError):
                if killer is not None and killer.returncode is None:
                    try:
                        killer.kill()
                    except ProcessLookupError:
                        pass
        elif self._proc.pid:
            killpg = getattr(os, "killpg", None)
            sigkill = getattr(os_signal, "SIGKILL", None)
            if killpg is not None and sigkill is not None:
                try:
                    killpg(self._proc.pid, sigkill)
                except (ProcessLookupError, PermissionError):
                    pass
        if self._proc.returncode is None:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(self._proc.wait(), timeout=3.0)
        except TimeoutError:
            pass

    async def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        if self._on_cleanup is not None:
            maybe = self._on_cleanup()
            if maybe is not None:
                await maybe


class SandboxBackend(ABC):
    """Abstract OS-level isolation backend."""

    name: SandboxBackendName
    shell_kind: str = "bash"

    @abstractmethod
    def probe(self) -> SandboxProbeResult:
        """Verify synchronously that this backend works on the current host."""

    @abstractmethod
    async def spawn(
        self,
        command: str,
        *,
        workspace: str,
        policy: ShellSandboxPolicy,
        shell_config: ShellConfig,
    ) -> SandboxProcess:
        """Spawn *command* inside an isolated OS sandbox."""

    def __repr__(self) -> str:
        return f"<{type(self).__name__} name={self.name!r}>"


def _suppress_unused(*_args: Any) -> None:
    return None
