"""OCI container (Docker) OS sandbox backend."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import uuid

from agent_core.sandbox.base import SandboxBackend, SandboxProbeResult, SandboxProcess, SubprocessSandboxProcess
from agent_core.sandbox.env import build_sandbox_env
from agent_core.sandbox.policy import (
    SandboxBackendName,
    SandboxExecutionError,
    SensitiveTarget,
    ShellSandboxPolicy,
    collect_sensitive_paths,
    resolve_canonical_workspace,
    validate_extra_paths,
)
from agent_core.shell import ShellConfig

_PREFERRED_LOCAL_IMAGES = (
    "python:3.13-slim",
    "python:3.12-slim",
    "ubuntu:24.04",
    "debian:bookworm-slim",
    "alpine:latest",
)


def _find_local_docker_image(docker_bin: str, configured: str | None) -> str | None:
    if configured:
        try:
            inspect = subprocess.run(
                [docker_bin, "image", "inspect", configured],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return configured if inspect.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None
    try:
        proc = subprocess.run(
            [docker_bin, "images", "--format", "{{.Repository}}:{{.Tag}}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return None
        available = [line.strip() for line in proc.stdout.splitlines() if line.strip() and "<none>" not in line]
        for preferred in _PREFERRED_LOCAL_IMAGES:
            if preferred in available:
                return preferred
        return available[0] if available else None
    except (OSError, subprocess.SubprocessError):
        return None


def build_docker_args(
    docker_bin: str,
    *,
    container_name: str,
    image: str,
    command: str,
    workspace: str,
    policy: ShellSandboxPolicy,
    writable_paths: tuple[str, ...],
    ro_paths: tuple[str, ...],
    sensitive_targets: list[SensitiveTarget],
    mask_file: str,
    clean_env: dict[str, str],
) -> list[str]:
    """Build deterministic ``docker run`` arguments enforcing *policy*."""
    container_ws = "/workspace"
    args: list[str] = [
        docker_bin,
        "run",
        "--rm",
        "--init",
        "--name", container_name,
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--pids-limit=256",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
    ]
    getuid_fn = getattr(os, "getuid", None)
    getgid_fn = getattr(os, "getgid", None)
    if callable(getuid_fn) and callable(getgid_fn):
        args.extend(["--user", f"{getuid_fn()}:{getgid_fn()}"])
    if policy.network_mode == "restricted":
        args.append("--network=none")

    ws_mount = f"type=bind,src={workspace},dst={container_ws}"
    if policy.filesystem_mode == "read_only":
        ws_mount += ",readonly"
    args.extend(["--mount", ws_mount])

    for idx, extra in enumerate(ro_paths):
        dst = _map_container_path(extra, workspace, container_ws, fallback_prefix=f"/sandbox-ro/{idx}")
        args.extend(["--mount", f"type=bind,src={extra},dst={dst},readonly"])

    for idx, extra in enumerate(writable_paths):
        dst = _map_container_path(extra, workspace, container_ws, fallback_prefix=f"/sandbox-rw/{idx}")
        args.extend(["--mount", f"type=bind,src={extra},dst={dst}"])

    for target in sensitive_targets:
        if target.is_symlink:
            continue
        dst = _map_container_path(target.path, workspace, container_ws, fallback_prefix=None)
        if dst is None:
            continue
        if target.is_dir:
            args.extend(["--mount", f"type=tmpfs,dst={dst},readonly,tmpfs-size=0,tmpfs-mode=0000"])
        else:
            args.extend(["--mount", f"type=bind,src={mask_file},dst={dst},readonly"])

    for key, value in sorted(clean_env.items()):
        args.extend(["-e", f"{key}={value}"])

    args.extend(["-w", container_ws, image, "/bin/sh", "-c", command])
    return args


def _map_container_path(host_path: str, workspace: str, container_ws: str, *, fallback_prefix: str | None) -> str | None:
    try:
        rel = os.path.relpath(host_path, workspace)
    except ValueError:
        return fallback_prefix
    if rel == ".":
        return container_ws
    if not rel.startswith("..") and not os.path.isabs(rel):
        posix_rel = rel.replace("\\", "/")
        return f"{container_ws}/{posix_rel}"
    return fallback_prefix


def _cleanup_docker_staging(staging: str, mask_file: str) -> None:
    if os.path.exists(mask_file):
        try:
            os.chmod(mask_file, 0o600)
        except OSError:
            pass
    shutil.rmtree(staging, ignore_errors=True)


class DockerSandboxBackend(SandboxBackend):
    """Cross-platform OCI container isolation backend using Docker."""

    name: SandboxBackendName = "docker"
    shell_kind: str = "bash"

    def __init__(self, image: str | None = None) -> None:
        self._configured_image = image

    def probe(self) -> SandboxProbeResult:
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return SandboxProbeResult(self.name, False, self.shell_kind, "未安装 docker CLI")
        try:
            info = subprocess.run([docker_bin, "info"], capture_output=True, text=True, timeout=5)
            if info.returncode != 0:
                detail = (info.stderr or info.stdout).strip()[:200] or f"exit={info.returncode}"
                return SandboxProbeResult(self.name, False, self.shell_kind, f"Docker daemon 不可用：{detail}")
            image = _find_local_docker_image(docker_bin, self._configured_image)
            if not image:
                return SandboxProbeResult(
                    self.name, False, self.shell_kind,
                    "未找到可用的本地 Docker 镜像（请配置 sandbox_docker_image 或先拉取镜像）",
                )
            return SandboxProbeResult(self.name, True, self.shell_kind)
        except (OSError, subprocess.SubprocessError) as exc:
            return SandboxProbeResult(self.name, False, self.shell_kind, f"Docker 沙箱不可用：{exc}")

    async def spawn(
        self,
        command: str,
        *,
        workspace: str,
        policy: ShellSandboxPolicy,
        shell_config: ShellConfig,
    ) -> SandboxProcess:
        del shell_config
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise SandboxExecutionError("SANDBOX_UNAVAILABLE", "未安装 docker CLI", backend=self.name)
        image = await asyncio.to_thread(
            _find_local_docker_image,
            docker_bin,
            policy.docker_image or self._configured_image,
        )
        if not image:
            raise SandboxExecutionError(
                "SANDBOX_UNAVAILABLE",
                "未配置或未在本地找到可用的 Docker 沙箱镜像",
                backend=self.name,
            )

        canonical_ws = resolve_canonical_workspace(workspace)
        writable_paths = validate_extra_paths(canonical_ws, policy.writable_paths, writable=True)
        ro_paths = validate_extra_paths(canonical_ws, policy.read_only_paths, writable=False)
        sensitive = collect_sensitive_paths(canonical_ws)

        staging = tempfile.mkdtemp(prefix="coding-agent-docker-sbx-")
        mask_file = os.path.join(staging, "blocked")
        container_name = f"coding-agent-sbx-{uuid.uuid4().hex[:12]}"
        try:
            fd = os.open(mask_file, os.O_CREAT | os.O_WRONLY, 0o000)
            os.close(fd)
            if sys.platform != "win32":
                os.chmod(mask_file, 0o000)

            clean_env = build_sandbox_env(
                policy,
                sandbox_home="/tmp",
                sandbox_tmp="/tmp",
                backend_name=self.name,
                platform="linux",
            )
            args = build_docker_args(
                docker_bin,
                container_name=container_name,
                image=image,
                command=command,
                workspace=canonical_ws,
                policy=policy,
                writable_paths=writable_paths,
                ro_paths=ro_paths,
                sensitive_targets=sensitive,
                mask_file=mask_file,
                clean_env=clean_env,
            )
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=canonical_ws,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=(sys.platform != "win32"),
            )
        except OSError as exc:
            _cleanup_docker_staging(staging, mask_file)
            raise SandboxExecutionError(
                "SANDBOX_INIT_FAILED",
                f"启动 Docker 沙箱容器失败：{exc}",
                backend=self.name,
            ) from exc

        async def _force_remove_container() -> None:
            try:
                killer = await asyncio.create_subprocess_exec(
                    docker_bin, "rm", "-f", container_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=5.0)
            except (OSError, TimeoutError):
                pass

        return SubprocessSandboxProcess(
            proc,
            backend_name=self.name,
            shell_kind=self.shell_kind,
            on_terminate=_force_remove_container,
            on_cleanup=lambda: _cleanup_docker_staging(staging, mask_file),
        )
