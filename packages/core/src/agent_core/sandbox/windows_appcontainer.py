"""Windows native AppContainer + Job Object + scoped NTFS DACL sandbox backend."""
from __future__ import annotations

import asyncio
import ctypes
import os
import shutil
import sys
import tempfile
import threading
import uuid
from typing import Any

from agent_core.sandbox.base import SandboxBackend, SandboxProbeResult, SandboxProcess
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

# Win32 constants
_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_GRANT_ACCESS = 1
_DENY_ACCESS = 3
_REVOKE_ACCESS = 4
_NO_INHERITANCE = 0x0
_SUB_CONTAINERS_AND_OBJECTS_INHERIT = 0x3
_TRUSTEE_IS_SID = 0
_TRUSTEE_IS_UNKNOWN = 0

# Explicit rights (deliberately omitting WRITE_DAC and WRITE_OWNER so the
# AppContainer process cannot alter ACLs to bypass sensitive-path DENY ACEs).
_FILE_READ_EXEC = 0x001200A9  # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE
_FILE_READ_WRITE_EXEC_DELETE = 0x001301FF  # READ | WRITE | EXECUTE | DELETE | FILE_DELETE_CHILD
_FILE_ALL_ACCESS = 0x001F01FF

_SE_GROUP_ENABLED = 0x00000004
_WIN_CAPABILITY_INTERNET_CLIENT_SID = 78
_WIN_CAPABILITY_PRIVATE_NETWORK_SID = 80

_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009

_STARTF_USESHOWWINDOW = 0x00000001
_STARTF_USESTDHANDLES = 0x00000100
_SW_HIDE = 0

_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_NO_WINDOW = 0x08000000

_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_DUPLICATE_SAME_ACCESS = 0x00000002
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_INFINITE = 0xFFFFFFFF
_HRESULT_ALREADY_EXISTS = -2147024713  # 0x800700B7 as signed 32-bit


def build_windows_cmd_command_line(comspec: str, command: str) -> str:
    """Build a ``cmd.exe /d /s /c`` command line preserving inner quotes."""
    return f'"{comspec}" /d /s /c "{command}"'


def build_unicode_env_block(env: dict[str, str]) -> bytes:
    """Encode a Win32 ``CREATE_UNICODE_ENVIRONMENT`` double-NUL UTF-16LE block."""
    items = [f"{key}={value}" for key, value in sorted(env.items(), key=lambda pair: pair[0].upper())]
    block = "\0".join(items) + "\0\0"
    return block.encode("utf-16-le")


# ── Win32 ctypes structures (safe to define on all platforms) ─────────────


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", ctypes.c_uint32),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int),
    ]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", ctypes.c_uint32),
    ]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.c_void_p),
        ("CapabilityCount", ctypes.c_uint32),
        ("Reserved", ctypes.c_uint32),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p),
        ("lpTitle", ctypes.c_wchar_p),
        ("dwX", ctypes.c_uint32),
        ("dwY", ctypes.c_uint32),
        ("dwXSize", ctypes.c_uint32),
        ("dwYSize", ctypes.c_uint32),
        ("dwXCountChars", ctypes.c_uint32),
        ("dwYCountChars", ctypes.c_uint32),
        ("dwFillAttribute", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("wShowWindow", ctypes.c_uint16),
        ("cbReserved2", ctypes.c_uint16),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p),
        ("hStdError", ctypes.c_void_p),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_uint32),
        ("dwThreadId", ctypes.c_uint32),
    ]


class _TRUSTEE_W(ctypes.Structure):
    _fields_ = [
        ("pMultipleTrustee", ctypes.c_void_p),
        ("MultipleTrusteeOperation", ctypes.c_int),
        ("TrusteeForm", ctypes.c_int),
        ("TrusteeType", ctypes.c_int),
        ("ptstrName", ctypes.c_void_p),
    ]


class _EXPLICIT_ACCESS_W(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", ctypes.c_uint32),
        ("grfAccessMode", ctypes.c_int),
        ("grfInheritance", ctypes.c_uint32),
        ("Trustee", _TRUSTEE_W),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _Win32Api:
    """Lazy-bound Win32 API facade initialized only on Windows."""

    def __init__(self) -> None:
        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            raise SandboxExecutionError("SANDBOX_UNAVAILABLE", "当前平台不支持 Win32 DLL 接口")
        self.kernel32: Any = win_dll("kernel32", use_last_error=True)
        self.advapi32: Any = win_dll("advapi32", use_last_error=True)
        self.userenv: Any = win_dll("userenv", use_last_error=True)

        # userenv.dll
        self.userenv.CreateAppContainerProfile.argtypes = [
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
            ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
        ]
        self.userenv.CreateAppContainerProfile.restype = ctypes.c_long

        self.userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
            ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        self.userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long

        self.userenv.DeleteAppContainerProfile.argtypes = [ctypes.c_wchar_p]
        self.userenv.DeleteAppContainerProfile.restype = ctypes.c_long

        # advapi32.dll
        self.advapi32.FreeSid.argtypes = [ctypes.c_void_p]
        self.advapi32.FreeSid.restype = ctypes.c_void_p

        self.advapi32.CreateWellKnownSid.argtypes = [
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
        ]
        self.advapi32.CreateWellKnownSid.restype = ctypes.c_int

        self.advapi32.GetNamedSecurityInfoW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_int, ctypes.c_uint32,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        self.advapi32.GetNamedSecurityInfoW.restype = ctypes.c_uint32

        self.advapi32.SetEntriesInAclW.argtypes = [
            ctypes.c_uint32, ctypes.POINTER(_EXPLICIT_ACCESS_W),
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        self.advapi32.SetEntriesInAclW.restype = ctypes.c_uint32

        self.advapi32.SetNamedSecurityInfoW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_int, ctypes.c_uint32,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        self.advapi32.SetNamedSecurityInfoW.restype = ctypes.c_uint32

        # kernel32.dll
        self.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self.kernel32.LocalFree.restype = ctypes.c_void_p

        self.kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self.kernel32.CloseHandle.restype = ctypes.c_int

        self.kernel32.GetCurrentProcess.argtypes = []
        self.kernel32.GetCurrentProcess.restype = ctypes.c_void_p

        self.kernel32.CreatePipe.argtypes = [
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(_SECURITY_ATTRIBUTES), ctypes.c_uint32,
        ]
        self.kernel32.CreatePipe.restype = ctypes.c_int

        self.kernel32.DuplicateHandle.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32,
        ]
        self.kernel32.DuplicateHandle.restype = ctypes.c_int

        self.kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.POINTER(_SECURITY_ATTRIBUTES), ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ]
        self.kernel32.CreateFileW.restype = ctypes.c_void_p

        self.kernel32.InitializeProcThreadAttributeList.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_size_t),
        ]
        self.kernel32.InitializeProcThreadAttributeList.restype = ctypes.c_int

        self.kernel32.UpdateProcThreadAttribute.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t,
            ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p,
        ]
        self.kernel32.UpdateProcThreadAttribute.restype = ctypes.c_int

        self.kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        self.kernel32.DeleteProcThreadAttributeList.restype = None

        self.kernel32.CreateProcessW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_wchar_p,
            ctypes.c_void_p, ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        self.kernel32.CreateProcessW.restype = ctypes.c_int

        self.kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        self.kernel32.CreateJobObjectW.restype = ctypes.c_void_p

        self.kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
        ]
        self.kernel32.SetInformationJobObject.restype = ctypes.c_int

        self.kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.kernel32.AssignProcessToJobObject.restype = ctypes.c_int

        self.kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self.kernel32.TerminateJobObject.restype = ctypes.c_int

        self.kernel32.ResumeThread.argtypes = [ctypes.c_void_p]
        self.kernel32.ResumeThread.restype = ctypes.c_uint32

        self.kernel32.ReadFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ]
        self.kernel32.ReadFile.restype = ctypes.c_int

        self.kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self.kernel32.WaitForSingleObject.restype = ctypes.c_uint32

        self.kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        self.kernel32.GetExitCodeProcess.restype = ctypes.c_int

    def apply_acl(self, path: str, sid: int, *, mode: int, permissions: int, inherit: int) -> None:
        old_dacl = ctypes.c_void_p()
        sd = ctypes.c_void_p()
        err = self.advapi32.GetNamedSecurityInfoW(
            path, _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
            None, None, ctypes.byref(old_dacl), None, ctypes.byref(sd),
        )
        if err != 0:
            raise OSError(err, f"GetNamedSecurityInfoW({path}) failed with Win32 error {err}")
        new_dacl = ctypes.c_void_p()
        try:
            ea = _EXPLICIT_ACCESS_W()
            ea.grfAccessPermissions = permissions
            ea.grfAccessMode = mode
            ea.grfInheritance = inherit
            ea.Trustee.pMultipleTrustee = None
            ea.Trustee.MultipleTrusteeOperation = 0
            ea.Trustee.TrusteeForm = _TRUSTEE_IS_SID
            ea.Trustee.TrusteeType = _TRUSTEE_IS_UNKNOWN
            ea.Trustee.ptstrName = sid
            err = self.advapi32.SetEntriesInAclW(1, ctypes.byref(ea), old_dacl, ctypes.byref(new_dacl))
            if err != 0:
                raise OSError(err, f"SetEntriesInAclW({path}) failed with Win32 error {err}")
            err = self.advapi32.SetNamedSecurityInfoW(
                path, _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
                None, None, new_dacl, None,
            )
            if err != 0:
                raise OSError(err, f"SetNamedSecurityInfoW({path}) failed with Win32 error {err}")
        finally:
            if new_dacl.value:
                self.kernel32.LocalFree(new_dacl)
            if sd.value:
                self.kernel32.LocalFree(sd)


class _WindowsAppContainerProcess(SandboxProcess):
    """Async SandboxProcess wrapping a Win32 AppContainer child + Job Object."""

    backend_name = "windows-appcontainer"
    shell_kind = "system"

    def __init__(
        self,
        api: _Win32Api,
        *,
        h_process: int,
        h_job: int,
        h_read: int,
        profile_name: str,
        sid: int,
        acl_paths: list[str],
        staging_dir: str,
        cap_buffers: list[Any],
    ) -> None:
        self._api = api
        self._h_process: int | None = h_process
        self._h_job: int | None = h_job
        self._h_read: int | None = h_read
        self._profile_name = profile_name
        self._sid: int | None = sid
        self._acl_paths = acl_paths
        self._staging_dir = staging_dir
        self._cap_buffers = cap_buffers
        self._returncode: int | None = None
        self._cleaned = False
        self._eof = False
        self._lock = threading.Lock()

    @property
    def returncode(self) -> int | None:
        return self._returncode

    def _read_blocking(self, size: int) -> bytes:
        with self._lock:
            handle = self._h_read
        if not handle:
            return b""
        buf = ctypes.create_string_buffer(size)
        bytes_read = ctypes.c_uint32(0)
        ok = self._api.kernel32.ReadFile(handle, buf, size, ctypes.byref(bytes_read), None)
        if not ok or bytes_read.value == 0:
            return b""
        return buf.raw[: bytes_read.value]

    async def read_chunk(self, size: int = 8192) -> bytes:
        if self._eof:
            return b""
        data = await asyncio.to_thread(self._read_blocking, size)
        if not data:
            self._eof = True
        return data

    def _wait_blocking(self) -> int:
        if self._returncode is not None:
            return self._returncode
        handle = self._h_process
        if not handle:
            self._returncode = -1
            return -1
        self._api.kernel32.WaitForSingleObject(handle, _INFINITE)
        code = ctypes.c_uint32(0)
        if self._api.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            # Convert unsigned 32-bit exit code to signed int if > 0x7FFFFFFF only when needed;
            # keep standard Win32 exit code semantics.
            self._returncode = int(code.value)
        else:
            self._returncode = -1
        return self._returncode

    async def wait(self) -> int:
        return await asyncio.to_thread(self._wait_blocking)

    def _terminate_blocking(self) -> None:
        if self._h_job:
            self._api.kernel32.TerminateJobObject(self._h_job, 1)
        if self._h_process:
            self._api.kernel32.WaitForSingleObject(self._h_process, 3000)

    async def terminate_tree(self) -> None:
        await asyncio.to_thread(self._terminate_blocking)

    def _cleanup_blocking(self) -> None:
        with self._lock:
            h_read = self._h_read
            self._h_read = None
        if h_read:
            self._api.kernel32.CloseHandle(h_read)
        if self._h_job:
            self._api.kernel32.TerminateJobObject(self._h_job, 1)
            self._api.kernel32.CloseHandle(self._h_job)
            self._h_job = None
        if self._h_process:
            self._api.kernel32.WaitForSingleObject(self._h_process, 3000)
            self._api.kernel32.CloseHandle(self._h_process)
            self._h_process = None
        if self._sid:
            for path in reversed(self._acl_paths):
                if os.path.exists(path):
                    try:
                        self._api.apply_acl(
                            path, self._sid,
                            mode=_REVOKE_ACCESS,
                            permissions=0,
                            inherit=_NO_INHERITANCE,
                        )
                    except OSError:
                        pass
            self._api.advapi32.FreeSid(self._sid)
            self._sid = None
        self._api.userenv.DeleteAppContainerProfile(self._profile_name)
        shutil.rmtree(self._staging_dir, ignore_errors=True)

    async def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        await asyncio.to_thread(self._cleanup_blocking)


class WindowsAppContainerBackend(SandboxBackend):
    """OS-level isolation on Windows using Win32 AppContainer + Job Objects + NTFS ACLs."""

    name: SandboxBackendName = "windows-appcontainer"
    shell_kind: str = "system"

    def probe(self) -> SandboxProbeResult:
        if sys.platform != "win32":
            return SandboxProbeResult(self.name, False, self.shell_kind, "仅支持 Windows 平台")
        staging = tempfile.mkdtemp(prefix="coding-agent-ac-probe-")
        try:
            proc = self._spawn_sync(
                "echo ok",
                workspace=staging,
                policy=ShellSandboxPolicy(enabled=True, filesystem_mode="read_only", network_mode="restricted"),
                include_runtime_prefixes=False,
            )
            try:
                chunks: list[bytes] = []
                while True:
                    chunk = proc._read_blocking(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                rc = proc._wait_blocking()
            finally:
                proc._cleanup_blocking()
            out = b"".join(chunks).decode("utf-8", errors="replace").strip()
            if rc != 0 or "ok" not in out.lower():
                return SandboxProbeResult(
                    self.name, False, self.shell_kind,
                    f"Windows AppContainer 预检失败（exit={rc}）：{out}",
                )
            return SandboxProbeResult(self.name, True, self.shell_kind)
        except Exception as exc:
            return SandboxProbeResult(self.name, False, self.shell_kind, f"Windows AppContainer 不可用：{exc}")
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _spawn_sync(
        self,
        command: str,
        *,
        workspace: str,
        policy: ShellSandboxPolicy,
        include_runtime_prefixes: bool = True,
    ) -> _WindowsAppContainerProcess:
        api = _Win32Api()
        canonical_ws = resolve_canonical_workspace(workspace)
        writable_paths = validate_extra_paths(canonical_ws, policy.writable_paths, writable=True)
        extra_ro = validate_extra_paths(canonical_ws, policy.read_only_paths, writable=False)
        runtime_ro = runtime_read_only_prefixes(canonical_ws) if include_runtime_prefixes else ()

        sensitive = collect_sensitive_paths(canonical_ws)
        for extra_w in writable_paths:
            if os.path.isdir(extra_w):
                sensitive.extend(collect_sensitive_paths(extra_w))

        profile_name = f"CodingAgent.Sbx.{os.getpid()}.{uuid.uuid4().hex[:12]}"
        sid_ptr = ctypes.c_void_p()
        hr = api.userenv.CreateAppContainerProfile(
            profile_name, "Coding Agent Sandbox", "Ephemeral shell sandbox",
            None, 0, ctypes.byref(sid_ptr),
        )
        if hr == _HRESULT_ALREADY_EXISTS:
            hr = api.userenv.DeriveAppContainerSidFromAppContainerName(profile_name, ctypes.byref(sid_ptr))
        if hr != 0 or not sid_ptr.value:
            raise SandboxExecutionError(
                "SANDBOX_INIT_FAILED",
                f"创建 Windows AppContainer 配置文件失败（HRESULT={hr:#x}）",
                backend=self.name,
            )
        sid = int(sid_ptr.value)

        staging_dir = tempfile.mkdtemp(prefix="coding-agent-ac-")
        sbx_tmp = os.path.join(staging_dir, "tmp")
        sbx_home = os.path.join(staging_dir, "home")
        os.makedirs(sbx_tmp, exist_ok=True)
        os.makedirs(os.path.join(sbx_home, "AppData", "Local"), exist_ok=True)
        os.makedirs(os.path.join(sbx_home, "AppData", "Roaming"), exist_ok=True)

        acl_paths: list[str] = []
        cap_buffers: list[Any] = []
        h_read_noninherit = ctypes.c_void_p()
        h_write = ctypes.c_void_p()
        h_nul = ctypes.c_void_p()
        h_job = ctypes.c_void_p()
        attr_buf: Any = None
        attr_initialized = False

        try:
            # 1. Grant scoped NTFS ACLs (never granting WRITE_DAC or WRITE_OWNER).
            api.apply_acl(
                staging_dir, sid,
                mode=_GRANT_ACCESS,
                permissions=_FILE_READ_WRITE_EXEC_DELETE,
                inherit=_SUB_CONTAINERS_AND_OBJECTS_INHERIT,
            )
            acl_paths.append(staging_dir)

            ws_perms = _FILE_READ_EXEC if policy.filesystem_mode == "read_only" else _FILE_READ_WRITE_EXEC_DELETE
            api.apply_acl(
                canonical_ws, sid,
                mode=_GRANT_ACCESS,
                permissions=ws_perms,
                inherit=_SUB_CONTAINERS_AND_OBJECTS_INHERIT,
            )
            acl_paths.append(canonical_ws)

            for ro_path in runtime_ro:
                inherit = _SUB_CONTAINERS_AND_OBJECTS_INHERIT if os.path.isdir(ro_path) else _NO_INHERITANCE
                try:
                    api.apply_acl(ro_path, sid, mode=_GRANT_ACCESS, permissions=_FILE_READ_EXEC, inherit=inherit)
                except OSError as exc:
                    # System-managed Python installs (e.g. hostedtoolcache) may deny WRITE_DAC
                    # while already granting read/execute to ALL APPLICATION PACKAGES / Users.
                    if exc.errno == 5:
                        continue
                    raise
                acl_paths.append(ro_path)

            for ro_path in extra_ro:
                if ro_path in runtime_ro:
                    continue
                inherit = _SUB_CONTAINERS_AND_OBJECTS_INHERIT if os.path.isdir(ro_path) else _NO_INHERITANCE
                api.apply_acl(ro_path, sid, mode=_GRANT_ACCESS, permissions=_FILE_READ_EXEC, inherit=inherit)
                acl_paths.append(ro_path)

            for rw_path in writable_paths:
                inherit = _SUB_CONTAINERS_AND_OBJECTS_INHERIT if os.path.isdir(rw_path) else _NO_INHERITANCE
                api.apply_acl(
                    rw_path, sid,
                    mode=_GRANT_ACCESS,
                    permissions=_FILE_READ_WRITE_EXEC_DELETE,
                    inherit=inherit,
                )
                acl_paths.append(rw_path)

            # 2. Apply explicit DENY_ACCESS ACEs on in-workspace sensitive targets.
            for target in sensitive:
                if target.is_symlink:
                    continue
                if not os.path.exists(target.path):
                    continue
                inherit = _SUB_CONTAINERS_AND_OBJECTS_INHERIT if target.is_dir else _NO_INHERITANCE
                api.apply_acl(
                    target.path, sid,
                    mode=_DENY_ACCESS,
                    permissions=_FILE_ALL_ACCESS,
                    inherit=inherit,
                )
                acl_paths.append(target.path)

            # 3. Build SECURITY_CAPABILITIES (0 capabilities => kernel blocks all network).
            def _last_err() -> int:
                fn = getattr(ctypes, "get_last_error", None)
                if callable(fn):
                    val = fn()
                    if isinstance(val, int):
                        return val
                return 0

            sec_caps = _SECURITY_CAPABILITIES()
            sec_caps.AppContainerSid = sid
            sec_caps.Reserved = 0
            if policy.network_mode == "allowed":
                cap_list = (_SID_AND_ATTRIBUTES * 2)()
                for idx, sid_type in enumerate((_WIN_CAPABILITY_INTERNET_CLIENT_SID, _WIN_CAPABILITY_PRIVATE_NETWORK_SID)):
                    buf = ctypes.create_string_buffer(68)
                    size = ctypes.c_uint32(68)
                    if not api.advapi32.CreateWellKnownSid(sid_type, None, buf, ctypes.byref(size)):
                        raise OSError(_last_err(), "CreateWellKnownSid failed")
                    cap_buffers.append(buf)
                    cap_list[idx].Sid = ctypes.addressof(buf)
                    cap_list[idx].Attributes = _SE_GROUP_ENABLED
                cap_buffers.append(cap_list)
                sec_caps.Capabilities = ctypes.addressof(cap_list)
                sec_caps.CapabilityCount = 2
            else:
                sec_caps.Capabilities = None
                sec_caps.CapabilityCount = 0

            # 4. Create stdout/stderr pipe + NUL stdin handle (only those two handles inherited).
            sa = _SECURITY_ATTRIBUTES()
            sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
            sa.lpSecurityDescriptor = None
            sa.bInheritHandle = 1

            h_read_raw = ctypes.c_void_p()
            if not api.kernel32.CreatePipe(ctypes.byref(h_read_raw), ctypes.byref(h_write), ctypes.byref(sa), 0):
                raise OSError(_last_err(), "CreatePipe failed")
            try:
                cur_proc = api.kernel32.GetCurrentProcess()
                if not api.kernel32.DuplicateHandle(
                    cur_proc, h_read_raw, cur_proc, ctypes.byref(h_read_noninherit),
                    0, 0, _DUPLICATE_SAME_ACCESS,
                ):
                    raise OSError(_last_err(), "DuplicateHandle failed")
            finally:
                api.kernel32.CloseHandle(h_read_raw)

            h_nul_val = api.kernel32.CreateFileW(
                "NUL", _GENERIC_READ, _FILE_SHARE_READ | _FILE_SHARE_WRITE,
                ctypes.byref(sa), _OPEN_EXISTING, 0, None,
            )
            if not h_nul_val or h_nul_val == ctypes.c_void_p(-1).value:
                raise OSError(_last_err(), "CreateFileW(NUL) failed")
            h_nul = ctypes.c_void_p(h_nul_val)

            # 5. Prepare PROC_THREAD_ATTRIBUTE_LIST with security capabilities + handle list.
            attr_size = ctypes.c_size_t(0)
            api.kernel32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(attr_size))
            attr_buf = ctypes.create_string_buffer(attr_size.value)
            if not api.kernel32.InitializeProcThreadAttributeList(attr_buf, 2, 0, ctypes.byref(attr_size)):
                raise OSError(_last_err(), "InitializeProcThreadAttributeList failed")
            attr_initialized = True

            if not api.kernel32.UpdateProcThreadAttribute(
                attr_buf, 0, _PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                ctypes.byref(sec_caps), ctypes.sizeof(sec_caps), None, None,
            ):
                raise OSError(_last_err(), "UpdateProcThreadAttribute(SECURITY_CAPABILITIES) failed")

            handle_array = (ctypes.c_void_p * 2)(h_nul.value, h_write.value)
            if not api.kernel32.UpdateProcThreadAttribute(
                attr_buf, 0, _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                handle_array, ctypes.sizeof(handle_array), None, None,
            ):
                raise OSError(_last_err(), "UpdateProcThreadAttribute(HANDLE_LIST) failed")

            # 6. Build curated environment & cmd.exe /d /s /c command line.
            extra_path_dirs = [
                os.path.dirname(os.path.abspath(sys.executable)),
                os.path.dirname(os.path.realpath(sys.executable)),
            ]
            clean_env = build_sandbox_env(
                policy,
                sandbox_home=sbx_home,
                sandbox_tmp=sbx_tmp,
                backend_name=self.name,
                extra_path_dirs=extra_path_dirs,
                platform="win32",
            )
            comspec = clean_env["ComSpec"]
            cmdline = build_windows_cmd_command_line(comspec, command)
            cmdline_buf = ctypes.create_unicode_buffer(cmdline)
            env_block = build_unicode_env_block(clean_env)
            env_buf = ctypes.create_string_buffer(env_block)

            si = _STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
            si.StartupInfo.dwFlags = _STARTF_USESTDHANDLES | _STARTF_USESHOWWINDOW
            si.StartupInfo.wShowWindow = _SW_HIDE
            si.StartupInfo.hStdInput = h_nul.value
            si.StartupInfo.hStdOutput = h_write.value
            si.StartupInfo.hStdError = h_write.value
            si.lpAttributeList = ctypes.addressof(attr_buf)

            pi = _PROCESS_INFORMATION()
            flags = (
                _EXTENDED_STARTUPINFO_PRESENT
                | _CREATE_UNICODE_ENVIRONMENT
                | _CREATE_NO_WINDOW
                | _CREATE_SUSPENDED
            )
            if not api.kernel32.CreateProcessW(
                comspec,
                cmdline_buf,
                None,
                None,
                1,
                flags,
                env_buf,
                canonical_ws,
                ctypes.byref(si),
                ctypes.byref(pi),
            ):
                err = _last_err()
                raise OSError(err, f"CreateProcessW(AppContainer) failed with Win32 error {err}")

            # 7. Bind child to a Job Object with KILL_ON_JOB_CLOSE before resuming.
            try:
                job_val = api.kernel32.CreateJobObjectW(None, None)
                if not job_val:
                    raise OSError(_last_err(), "CreateJobObjectW failed")
                h_job = ctypes.c_void_p(job_val)
                limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not api.kernel32.SetInformationJobObject(
                    h_job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                    ctypes.byref(limits), ctypes.sizeof(limits),
                ):
                    raise OSError(_last_err(), "SetInformationJobObject failed")
                if not api.kernel32.AssignProcessToJobObject(h_job, pi.hProcess):
                    raise OSError(_last_err(), "AssignProcessToJobObject failed")
                if api.kernel32.ResumeThread(pi.hThread) == 0xFFFFFFFF:
                    raise OSError(_last_err(), "ResumeThread failed")
            except Exception:
                if h_job.value:
                    api.kernel32.TerminateJobObject(h_job, 1)
                api.kernel32.CloseHandle(pi.hThread)
                api.kernel32.CloseHandle(pi.hProcess)
                raise

            api.kernel32.CloseHandle(pi.hThread)
            api.kernel32.CloseHandle(h_write)
            h_write = ctypes.c_void_p()
            api.kernel32.CloseHandle(h_nul)
            h_nul = ctypes.c_void_p()
            if attr_initialized:
                api.kernel32.DeleteProcThreadAttributeList(attr_buf)
                attr_initialized = False

            return _WindowsAppContainerProcess(
                api,
                h_process=int(pi.hProcess or 0),
                h_job=int(h_job.value or 0),
                h_read=int(h_read_noninherit.value or 0),
                profile_name=profile_name,
                sid=sid,
                acl_paths=acl_paths,
                staging_dir=staging_dir,
                cap_buffers=cap_buffers,
            )
        except SandboxExecutionError:
            self._rollback_init(
                api, attr_initialized, attr_buf, h_write, h_nul, h_read_noninherit, h_job,
                sid, acl_paths, profile_name, staging_dir,
            )
            raise
        except Exception as exc:
            self._rollback_init(
                api, attr_initialized, attr_buf, h_write, h_nul, h_read_noninherit, h_job,
                sid, acl_paths, profile_name, staging_dir,
            )
            raise SandboxExecutionError(
                "SANDBOX_INIT_FAILED",
                f"初始化 Windows AppContainer 沙箱失败：{exc}",
                backend=self.name,
            ) from exc

    @staticmethod
    def _rollback_init(
        api: _Win32Api,
        attr_initialized: bool,
        attr_buf: Any,
        h_write: ctypes.c_void_p,
        h_nul: ctypes.c_void_p,
        h_read: ctypes.c_void_p,
        h_job: ctypes.c_void_p,
        sid: int,
        acl_paths: list[str],
        profile_name: str,
        staging_dir: str,
    ) -> None:
        if attr_initialized and attr_buf is not None:
            api.kernel32.DeleteProcThreadAttributeList(attr_buf)
        for handle in (h_write, h_nul, h_read, h_job):
            if handle.value:
                api.kernel32.CloseHandle(handle)
        for path in reversed(acl_paths):
            if os.path.exists(path):
                try:
                    api.apply_acl(path, sid, mode=_REVOKE_ACCESS, permissions=0, inherit=_NO_INHERITANCE)
                except OSError:
                    pass
        api.advapi32.FreeSid(sid)
        api.userenv.DeleteAppContainerProfile(profile_name)
        shutil.rmtree(staging_dir, ignore_errors=True)

    async def spawn(
        self,
        command: str,
        *,
        workspace: str,
        policy: ShellSandboxPolicy,
        shell_config: ShellConfig,
    ) -> SandboxProcess:
        del shell_config
        if sys.platform != "win32":
            raise SandboxExecutionError("SANDBOX_UNSUPPORTED_PLATFORM", "Windows AppContainer 仅支持 Windows", backend=self.name)
        return await asyncio.to_thread(self._spawn_sync, command, workspace=workspace, policy=policy)
