"""Immutable shell sandbox policy, status projection, and path validation."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

SandboxFilesystemMode = Literal["read_only", "workspace_write"]
SandboxNetworkMode = Literal["restricted", "allowed"]
SandboxBackendName = Literal[
    "auto",
    "linux-bwrap",
    "linux-namespace",
    "macos-seatbelt",
    "windows-appcontainer",
    "docker",
]

SANDBOX_FILESYSTEM_MODES: frozenset[str] = frozenset({"read_only", "workspace_write"})
SANDBOX_NETWORK_MODES: frozenset[str] = frozenset({"restricted", "allowed"})
SANDBOX_BACKENDS: frozenset[str] = frozenset({
    "auto",
    "linux-bwrap",
    "linux-namespace",
    "macos-seatbelt",
    "windows-appcontainer",
    "docker",
})

SENSITIVE_DIR_NAMES: frozenset[str] = frozenset({".git", ".ssh", ".aws", ".gnupg"})


class SandboxExecutionError(RuntimeError):
    """Structured fail-closed error raised when a sandbox cannot run a command."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        backend: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.backend = backend
        self.details = details or {}


def normalize_sandbox_filesystem_mode(value: str) -> SandboxFilesystemMode:
    aliases: dict[str, SandboxFilesystemMode] = {
        "read_only": "read_only",
        "read-only": "read_only",
        "readonly": "read_only",
        "ro": "read_only",
        "workspace_write": "workspace_write",
        "workspace-write": "workspace_write",
        "workspacewrite": "workspace_write",
        "rw": "workspace_write",
        "write": "workspace_write",
    }
    normalized = aliases.get(value.strip().casefold())
    if normalized is None:
        raise ValueError("沙箱文件模式必须是 read_only 或 workspace_write（支持 ro、rw 别名）")
    return normalized


def normalize_sandbox_network_mode(value: str) -> SandboxNetworkMode:
    aliases: dict[str, SandboxNetworkMode] = {
        "restricted": "restricted",
        "off": "restricted",
        "none": "restricted",
        "deny": "restricted",
        "blocked": "restricted",
        "disabled": "restricted",
        "allowed": "allowed",
        "on": "allowed",
        "allow": "allowed",
        "enabled": "allowed",
    }
    normalized = aliases.get(value.strip().casefold())
    if normalized is None:
        raise ValueError("沙箱网络模式必须是 restricted 或 allowed（支持 off、on、none 别名）")
    return normalized


def normalize_sandbox_backend(value: str) -> SandboxBackendName:
    normalized = value.strip().casefold()
    if normalized not in SANDBOX_BACKENDS:
        allowed = ", ".join(sorted(SANDBOX_BACKENDS))
        raise ValueError(f"沙箱后端必须是以下之一：{allowed}")
    return normalized  # type: ignore[return-value]


def is_sensitive_name(name: str) -> bool:
    """Return True if a single path segment is a sensitive directory or file."""
    lowered = name.casefold()
    return lowered in SENSITIVE_DIR_NAMES or lowered.startswith(".env")


def has_sensitive_segment(path: Path) -> bool:
    """Return True if any path segment matches a protected sensitive name."""
    return any(is_sensitive_name(part) for part in path.parts)


@dataclass(frozen=True)
class ShellSandboxPolicy:
    """Declarative OS-level isolation policy shared by CLI, TUI, and Desktop."""

    enabled: bool = False
    filesystem_mode: SandboxFilesystemMode = "workspace_write"
    network_mode: SandboxNetworkMode = "restricted"
    writable_paths: tuple[str, ...] = ()
    read_only_paths: tuple[str, ...] = ()
    backend: SandboxBackendName = "auto"
    docker_image: str | None = None

    def __post_init__(self) -> None:
        if self.filesystem_mode not in SANDBOX_FILESYSTEM_MODES:
            raise ValueError(f"invalid sandbox filesystem_mode: {self.filesystem_mode}")
        if self.network_mode not in SANDBOX_NETWORK_MODES:
            raise ValueError(f"invalid sandbox network_mode: {self.network_mode}")
        if self.backend not in SANDBOX_BACKENDS:
            raise ValueError(f"invalid sandbox backend: {self.backend}")
        if self.docker_image is not None:
            cleaned = self.docker_image.strip()
            object.__setattr__(self, "docker_image", cleaned or None)
        object.__setattr__(
            self,
            "writable_paths",
            tuple(str(p).strip() for p in self.writable_paths if str(p).strip()),
        )
        object.__setattr__(
            self,
            "read_only_paths",
            tuple(str(p).strip() for p in self.read_only_paths if str(p).strip()),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "filesystemMode": self.filesystem_mode,
            "networkMode": self.network_mode,
            "writablePaths": list(self.writable_paths),
            "readOnlyPaths": list(self.read_only_paths),
            "backend": self.backend,
            "dockerImage": self.docker_image,
        }


@dataclass(frozen=True)
class SandboxStatus:
    """Authoritative runtime projection of sandbox availability and active rules."""

    enabled: bool
    active: bool
    available: bool
    backend: str | None
    requested_backend: SandboxBackendName
    filesystem_mode: SandboxFilesystemMode
    network_mode: SandboxNetworkMode
    writable_paths: tuple[str, ...]
    platform: str
    shell_kind: str
    reason: str | None = None
    error_code: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "active": self.active,
            "available": self.available,
            "backend": self.backend,
            "requestedBackend": self.requested_backend,
            "filesystemMode": self.filesystem_mode,
            "networkMode": self.network_mode,
            "writablePaths": list(self.writable_paths),
            "platform": self.platform,
            "shellKind": self.shell_kind,
            "reason": self.reason,
            "errorCode": self.error_code,
        }


@dataclass(frozen=True)
class SensitiveTarget:
    """A concrete in-workspace sensitive file or directory to mask/deny."""

    path: str
    is_dir: bool
    is_symlink: bool


def _is_path_within(candidate: str, root: str) -> bool:
    try:
        return os.path.commonpath((os.path.normcase(root), os.path.normcase(candidate))) == os.path.normcase(root)
    except ValueError:
        return False


def _host_home_real() -> str | None:
    try:
        home = Path.home()
        return os.path.realpath(str(home))
    except Exception:
        return None


def _is_filesystem_root(path: str) -> bool:
    p = Path(path)
    return p == p.parent


def resolve_canonical_workspace(cwd: str) -> str:
    """Resolve and validate the workspace root for OS sandbox mounting/ACLs."""
    try:
        resolved = os.path.realpath(os.path.abspath(cwd))
    except OSError as exc:
        raise SandboxExecutionError(
            "SANDBOX_INIT_FAILED",
            f"无法解析沙箱工作目录 {cwd}：{exc}",
        ) from exc
    if not os.path.isdir(resolved):
        raise SandboxExecutionError(
            "SANDBOX_INIT_FAILED",
            f"沙箱工作目录不存在或不是目录：{resolved}",
        )
    return resolved


def validate_extra_paths(
    workspace: str,
    raw_paths: tuple[str, ...],
    *,
    writable: bool,
) -> tuple[str, ...]:
    """Normalize and validate additional sandbox writable/read-only paths."""
    home_real = _host_home_real()
    resolved_paths: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        candidate = raw if os.path.isabs(raw) else os.path.join(workspace, raw)
        try:
            real = os.path.realpath(os.path.abspath(candidate))
        except OSError as exc:
            raise SandboxExecutionError(
                "SANDBOX_INVALID_POLICY",
                f"无法解析沙箱路径 {raw}：{exc}",
            ) from exc
        if writable:
            if _is_filesystem_root(real):
                raise SandboxExecutionError(
                    "SANDBOX_INVALID_POLICY",
                    f"禁止将系统根目录设为沙箱可写路径：{raw}",
                )
            if home_real and os.path.normcase(real) == os.path.normcase(home_real):
                raise SandboxExecutionError(
                    "SANDBOX_INVALID_POLICY",
                    f"禁止将宿主用户主目录设为沙箱可写路径：{raw}",
                )
            rel_check = Path(os.path.relpath(real, workspace)) if _is_path_within(real, workspace) else Path(real)
            if has_sensitive_segment(rel_check) or has_sensitive_segment(Path(candidate)):
                raise SandboxExecutionError(
                    "SANDBOX_INVALID_POLICY",
                    f"禁止将敏感路径设为沙箱可写路径：{raw}",
                )
        if not os.path.exists(real):
            raise SandboxExecutionError(
                "SANDBOX_INVALID_POLICY",
                f"沙箱配置的路径不存在：{raw}",
            )
        norm = os.path.normcase(real)
        if norm not in seen:
            seen.add(norm)
            resolved_paths.append(real)
    return tuple(resolved_paths)


def collect_sensitive_paths(root: str) -> list[SensitiveTarget]:
    """Find sensitive files and directories inside *root* without escaping symlinks."""
    targets: list[SensitiveTarget] = []
    seen: set[str] = set()
    canonical_root = os.path.realpath(root)

    def add_target(path: str, *, is_dir: bool, is_symlink: bool) -> None:
        key = os.path.normcase(path)
        if key not in seen:
            seen.add(key)
            targets.append(SensitiveTarget(path=path, is_dir=is_dir, is_symlink=is_symlink))

    for current_root, dirnames, filenames in os.walk(canonical_root, followlinks=False):
        kept_dirs: list[str] = []
        for dname in dirnames:
            full = os.path.join(current_root, dname)
            is_link = os.path.islink(full)
            if is_sensitive_name(dname):
                # If a symlink points outside root, do not touch the external target.
                if is_link:
                    resolved = os.path.realpath(full)
                    if _is_path_within(resolved, canonical_root) and os.path.exists(resolved):
                        add_target(resolved, is_dir=os.path.isdir(resolved), is_symlink=False)
                    add_target(full, is_dir=os.path.isdir(full), is_symlink=True)
                else:
                    add_target(full, is_dir=True, is_symlink=False)
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            if not is_sensitive_name(fname):
                continue
            full = os.path.join(current_root, fname)
            is_link = os.path.islink(full)
            if is_link:
                resolved = os.path.realpath(full)
                if _is_path_within(resolved, canonical_root) and os.path.exists(resolved):
                    add_target(resolved, is_dir=os.path.isdir(resolved), is_symlink=False)
                add_target(full, is_dir=False, is_symlink=True)
            else:
                add_target(full, is_dir=False, is_symlink=False)
    return targets


def runtime_read_only_prefixes(workspace: str) -> tuple[str, ...]:
    """Return read-only Python runtime prefixes needed when Python lives outside system dirs."""
    raw_candidates: list[str] = [
        sys.base_prefix,
        sys.prefix,
        os.path.dirname(os.path.abspath(sys.executable)),
        os.path.dirname(os.path.realpath(sys.executable)),
    ]
    # Include intermediate symlink targets of sys.executable (for example uv's
    # ~/.local/share/uv/python/cpython-3.13-... -> cpython-3.13.18-... alias)
    # so venv symlinks resolve inside fresh Linux mount namespaces.
    exec_path = os.path.abspath(sys.executable)
    seen_links: set[str] = set()
    while os.path.islink(exec_path) and exec_path not in seen_links:
        seen_links.add(exec_path)
        try:
            link_target = os.readlink(exec_path)
        except OSError:
            break
        if not os.path.isabs(link_target):
            link_target = os.path.normpath(os.path.join(os.path.dirname(exec_path), link_target))
        target_dir = os.path.dirname(link_target)
        raw_candidates.append(target_dir)
        if os.path.basename(target_dir).casefold() in {"bin", "scripts"}:
            raw_candidates.append(os.path.dirname(target_dir))
        exec_path = link_target

    home_real = _host_home_real()
    candidates: list[str] = []
    for raw in raw_candidates:
        if not raw:
            continue
        forms = [os.path.abspath(raw)] if sys.platform != "win32" else []
        try:
            forms.append(os.path.realpath(os.path.abspath(raw)))
        except OSError:
            pass
        for path_form in forms:
            if not os.path.isdir(path_form):
                continue
            try:
                real = os.path.realpath(path_form)
            except OSError:
                continue
            if _is_path_within(real, workspace) or _is_path_within(path_form, workspace):
                continue
            if sys.platform == "win32":
                sys_root = os.path.normcase(os.path.realpath(os.environ.get("SystemRoot", r"C:\Windows")))
                prog_files = [
                    os.path.normcase(os.path.realpath(val))
                    for key in ("ProgramFiles", "ProgramFiles(x86)")
                    if (val := os.environ.get(key)) and os.path.exists(val)
                ]
                if any(_is_path_within(real, base) for base in (sys_root, *prog_files)):
                    continue
            else:
                if any(
                    _is_path_within(real, base)
                    for base in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt", "/nix")
                    if os.path.exists(base)
                ):
                    continue
            # Never expose the entire host home directory or filesystem root!
            if home_real and (
                os.path.normcase(real) == os.path.normcase(home_real)
                or os.path.normcase(path_form) == os.path.normcase(home_real)
            ):
                continue
            if _is_filesystem_root(real) or _is_filesystem_root(path_form):
                continue
            candidates.append(path_form)

    # Deduplicate and drop paths nested inside an already-selected prefix.
    unique: list[str] = []
    for path in sorted(set(candidates), key=lambda p: len(p)):
        if not any(os.path.normcase(path).startswith(os.path.normcase(existing) + os.sep) for existing in unique):
            unique.append(path)
    return tuple(unique)
