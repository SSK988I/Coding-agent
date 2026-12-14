"""Strict allowlist environment builder for OS-sandboxed shell execution."""
from __future__ import annotations

import os
import sys
from typing import Iterable

from agent_core.sandbox.policy import ShellSandboxPolicy


def _dedupe_path_entries(entries: Iterable[str]) -> str:
    seen: set[str] = set()
    kept: list[str] = []
    for item in entries:
        cleaned = item.strip()
        if not cleaned:
            continue
        key = os.path.normcase(cleaned)
        if key not in seen:
            seen.add(key)
            kept.append(cleaned)
    return os.pathsep.join(kept)


def build_sandbox_env(
    policy: ShellSandboxPolicy,
    *,
    sandbox_home: str,
    sandbox_tmp: str,
    backend_name: str,
    extra_path_dirs: Iterable[str] = (),
    platform: str | None = None,
) -> dict[str, str]:
    """Construct a curated allowlist environment with zero host credentials.

    Host ``os.environ`` is never copied wholesale so API keys, tokens, cloud
    credentials, SSH agent sockets, and host home paths cannot leak to the
    sandboxed shell or any of its child processes.
    """
    target_platform = platform or sys.platform
    env: dict[str, str] = {
        "CI": "1",
        "GIT_PAGER": "cat",
        "GIT_TERMINAL_PROMPT": "0",
        "PAGER": "cat",
        "TERM": "dumb",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "CODING_AGENT_SANDBOX": "1",
        "CODING_AGENT_SANDBOX_BACKEND": backend_name,
        "CODING_AGENT_SANDBOX_FS": policy.filesystem_mode,
        "CODING_AGENT_SANDBOX_NET": policy.network_mode,
    }

    if target_platform == "win32":
        sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
        system32 = os.path.join(sys_root, "System32")
        comspec = os.path.join(system32, "cmd.exe")
        path_parts = [
            *extra_path_dirs,
            system32,
            sys_root,
            os.path.join(system32, "Wbem"),
            os.path.join(system32, "WindowsPowerShell", "v1.0"),
        ]
        env.update({
            "SystemRoot": sys_root,
            "WINDIR": sys_root,
            "ComSpec": comspec,
            "OS": os.environ.get("OS", "Windows_NT"),
            "PATHEXT": os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
            "PROCESSOR_ARCHITECTURE": os.environ.get("PROCESSOR_ARCHITECTURE", "AMD64"),
            "NUMBER_OF_PROCESSORS": os.environ.get("NUMBER_OF_PROCESSORS", "1"),
            "PATH": _dedupe_path_entries(path_parts),
            "USERPROFILE": sandbox_home,
            "HOME": sandbox_home,
            "APPDATA": os.path.join(sandbox_home, "AppData", "Roaming"),
            "LOCALAPPDATA": os.path.join(sandbox_home, "AppData", "Local"),
            "TEMP": sandbox_tmp,
            "TMP": sandbox_tmp,
            "TMPDIR": sandbox_tmp,
        })
        return env

    # POSIX (Linux / macOS / Docker Linux container)
    default_path_parts = [
        *extra_path_dirs,
        "/usr/local/sbin",
        "/usr/local/bin",
        "/usr/sbin",
        "/usr/bin",
        "/sbin",
        "/bin",
    ]
    if target_platform == "darwin":
        default_path_parts.insert(0, "/opt/homebrew/bin")
    env.update({
        "PATH": _dedupe_path_entries(default_path_parts),
        "HOME": sandbox_home,
        "TMPDIR": sandbox_tmp,
        "TMP": sandbox_tmp,
        "TEMP": sandbox_tmp,
        "LANG": os.environ.get("LANG", "C.UTF-8") if target_platform != "darwin" else "en_US.UTF-8",
    })
    tz = os.environ.get("TZ")
    if tz:
        env["TZ"] = tz
    return env
