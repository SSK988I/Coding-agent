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
from dataclasses import dataclass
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
_UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SE_DACL_PROTECTED = 0x1000
_ACL_REVISION = 2
_ACL_REVISION_DS = 4
_ACL_SIZE_INFORMATION_CLASS = 2
_INHERITED_ACE = 0x10
_MAXDWORD = 0xFFFFFFFF
_STANDARD_SID_ACE_TYPES = frozenset((0, 1, 9, 10))
_SID_ALL_APPLICATION_PACKAGES = "S-1-15-2-1"
_SID_ALL_RESTRICTED_APP_PACKAGES = "S-1-15-2-2"

_GRANT_ACCESS = 1
_REVOKE_ACCESS = 4
_NO_INHERITANCE = 0x0
_SUB_CONTAINERS_AND_OBJECTS_INHERIT = 0x3
_TRUSTEE_IS_SID = 0
_TRUSTEE_IS_UNKNOWN = 0

# Explicit rights (deliberately omitting FILE_DELETE_CHILD, WRITE_DAC, and
# WRITE_OWNER so the AppContainer process cannot alter ACLs or delete
# protected sensitive entries via parent directory permissions).
_FILE_READ_EXEC = 0x001200A9  # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE
_FILE_READ_WRITE_EXEC_DELETE = 0x001301BF  # FILE_GENERIC_READ | FILE_GENERIC_WRITE | FILE_GENERIC_EXECUTE | DELETE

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


class _ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("AceCount", ctypes.c_uint32),
        ("AclBytesInUse", ctypes.c_uint32),
        ("AclBytesFree", ctypes.c_uint32),
    ]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_uint8),
        ("AceFlags", ctypes.c_uint8),
        ("AceSize", ctypes.c_uint16),
    ]


@dataclass(frozen=True)
class _ProtectedTarget:
    """Saved DACL state for a sensitive in-workspace file or directory."""

    path: str
    was_protected: bool
    restore_acl_buf: Any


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

        self.advapi32.ConvertStringSidToSidW.argtypes = [
            ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        self.advapi32.ConvertStringSidToSidW.restype = ctypes.c_int

        self.advapi32.IsValidSid.argtypes = [ctypes.c_void_p]
        self.advapi32.IsValidSid.restype = ctypes.c_int

        self.advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.advapi32.EqualSid.restype = ctypes.c_int

        self.advapi32.GetSecurityDescriptorControl.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(ctypes.c_uint32),
        ]
        self.advapi32.GetSecurityDescriptorControl.restype = ctypes.c_int

        self.advapi32.GetAclInformation.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int,
        ]
        self.advapi32.GetAclInformation.restype = ctypes.c_int

        self.advapi32.GetAce.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
        ]
        self.advapi32.GetAce.restype = ctypes.c_int

        self.advapi32.InitializeAcl.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
        ]
        self.advapi32.InitializeAcl.restype = ctypes.c_int

        self.advapi32.AddAce.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
        ]
        self.advapi32.AddAce.restype = ctypes.c_int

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

    @staticmethod
    def last_error() -> int:
        fn = getattr(ctypes, "get_last_error", None)
        if callable(fn):
            val = fn()
            if isinstance(val, int):
                return val
        return 0

    def string_to_sid(self, sid_str: str) -> ctypes.c_void_p:
        sid_ptr = ctypes.c_void_p()
        if not self.advapi32.ConvertStringSidToSidW(sid_str, ctypes.byref(sid_ptr)):
            err = self.last_error()
            raise OSError(err, f"ConvertStringSidToSidW({sid_str}) failed with Win32 error {err}")
        return sid_ptr

    def _clone_acl(
        self,
        src_dacl: ctypes.c_void_p,
        *,
        skip_inherited: bool,
        clear_inherited_flag: bool,
        exclude_sids: tuple[int, ...] = (),
    ) -> Any:
        dacl_addr = int(src_dacl.value or 0)
        if not dacl_addr:
            raise OSError(0, "Cannot protect path with NULL DACL")
        revision = int(ctypes.c_uint8.from_address(dacl_addr).value)
        if revision not in (_ACL_REVISION, _ACL_REVISION_DS):
            revision = _ACL_REVISION

        size_info = _ACL_SIZE_INFORMATION()
        if not self.advapi32.GetAclInformation(
            src_dacl,
            ctypes.byref(size_info),
            ctypes.sizeof(size_info),
            _ACL_SIZE_INFORMATION_CLASS,
        ):
            err = self.last_error()
            raise OSError(err, f"GetAclInformation failed with Win32 error {err}")

        # DWORD-aligned buffer sized for the 8-byte ACL header plus all kept ACEs.
        buf_len = max(8, ((int(size_info.AclBytesInUse) + 3) // 4) * 4)
        acl_buf = ctypes.create_string_buffer(buf_len)
        if not self.advapi32.InitializeAcl(acl_buf, buf_len, revision):
            err = self.last_error()
            raise OSError(err, f"InitializeAcl failed with Win32 error {err}")

        for idx in range(int(size_info.AceCount)):
            ace_ptr = ctypes.c_void_p()
            if not self.advapi32.GetAce(src_dacl, idx, ctypes.byref(ace_ptr)):
                err = self.last_error()
                raise OSError(err, f"GetAce({idx}) failed with Win32 error {err}")
            ace_addr = int(ace_ptr.value or 0)
            if not ace_addr:
                continue
            hdr = _ACE_HEADER.from_address(ace_addr)
            ace_size = int(hdr.AceSize)
            ace_flags = int(hdr.AceFlags)
            if skip_inherited and (ace_flags & _INHERITED_ACE):
                continue
            if exclude_sids and int(hdr.AceType) in _STANDARD_SID_ACE_TYPES and ace_size >= 16:
                ace_sid_ptr = ctypes.c_void_p(ace_addr + 8)
                if self.advapi32.IsValidSid(ace_sid_ptr) and any(
                    self.advapi32.EqualSid(ace_sid_ptr, ctypes.c_void_p(bsid)) for bsid in exclude_sids
                ):
                    continue
            ace_bytes = bytearray(ctypes.string_at(ace_addr, ace_size))
            if clear_inherited_flag:
                ace_bytes[1] &= (~_INHERITED_ACE) & 0xFF
            ace_buf = (ctypes.c_ubyte * ace_size).from_buffer(ace_bytes)
            if not self.advapi32.AddAce(acl_buf, revision, _MAXDWORD, ace_buf, ace_size):
                err = self.last_error()
                raise OSError(err, f"AddAce({idx}) failed with Win32 error {err}")
        return acl_buf

    def protect_sensitive_path(self, path: str, *, exclude_sids: tuple[int, ...]) -> _ProtectedTarget:
        """Break DACL inheritance on *path* and strip any AppContainer package SIDs.

        Windows LowBox / AppContainer access checks ignore ``ACCESS_DENIED_ACE``
        entries for the package SID and instead require a matching ``ALLOW`` ACE
        for either the package SID or ``ALL [RESTRICTED] APPLICATION PACKAGES``.
        Protecting sensitive targets before granting the package SID on the
        workspace root ensures neither the target nor its descendants inherit
        any AppContainer allow ACE while keeping host permissions intact.
        """
        orig_dacl = ctypes.c_void_p()
        orig_sd = ctypes.c_void_p()
        err = self.advapi32.GetNamedSecurityInfoW(
            path,
            _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION,
            None,
            None,
            ctypes.byref(orig_dacl),
            None,
            ctypes.byref(orig_sd),
        )
        if err != 0:
            raise OSError(err, f"GetNamedSecurityInfoW({path}) failed with Win32 error {err}")
        try:
            control = ctypes.c_uint16(0)
            sd_rev = ctypes.c_uint32(0)
            if not self.advapi32.GetSecurityDescriptorControl(
                orig_sd, ctypes.byref(control), ctypes.byref(sd_rev)
            ):
                last_err = self.last_error()
                raise OSError(last_err, f"GetSecurityDescriptorControl({path}) failed with Win32 error {last_err}")
            was_protected = bool(control.value & _SE_DACL_PROTECTED)

            restore_acl_buf = self._clone_acl(
                orig_dacl,
                skip_inherited=not was_protected,
                clear_inherited_flag=False,
            )
            protected_acl_buf = self._clone_acl(
                orig_dacl,
                skip_inherited=False,
                clear_inherited_flag=True,
                exclude_sids=exclude_sids,
            )
            err = self.advapi32.SetNamedSecurityInfoW(
                path,
                _SE_FILE_OBJECT,
                _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
                None,
                None,
                protected_acl_buf,
                None,
            )
            if err != 0:
                raise OSError(err, f"SetNamedSecurityInfoW(protect {path}) failed with Win32 error {err}")
            return _ProtectedTarget(
                path=path,
                was_protected=was_protected,
                restore_acl_buf=restore_acl_buf,
            )
        finally:
            if orig_sd.value:
                self.kernel32.LocalFree(orig_sd)

    def restore_protected_path(self, target: _ProtectedTarget) -> None:
        """Restore the original DACL inheritance state of a protected target."""
        if not os.path.exists(target.path):
            return
        sec_info = _DACL_SECURITY_INFORMATION | (
            _PROTECTED_DACL_SECURITY_INFORMATION
            if target.was_protected
            else _UNPROTECTED_DACL_SECURITY_INFORMATION
        )
        err = self.advapi32.SetNamedSecurityInfoW(
            target.path,
            _SE_FILE_OBJECT,
            sec_info,
            None,
            None,
            target.restore_acl_buf,
            None,
        )
        if err != 0:
            raise OSError(err, f"SetNamedSecurityInfoW(restore {target.path}) failed with Win32 error {err}")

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
        protected_targets: list[_ProtectedTarget],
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
        self._protected_targets = protected_targets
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
            for target in reversed(self._protected_targets):
                try:
                    self._api.restore_protected_path(target)
                except OSError:
                    pass
            self._protected_targets = []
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
        protected_targets: list[_ProtectedTarget] = []
        cap_buffers: list[Any] = []
        h_read_noninherit = ctypes.c_void_p()
        h_write = ctypes.c_void_p()
        h_nul = ctypes.c_void_p()
        h_job = ctypes.c_void_p()
        attr_buf: Any = None
        attr_initialized = False

        try:
            # 1. Break DACL inheritance on in-workspace sensitive targets BEFORE
            #    granting the AppContainer SID on the workspace or writable dirs.
            #    AppContainer access checks ignore ACCESS_DENIED_ACE entries for
            #    package SIDs, so sensitive isolation must rely on the absence
            #    of any ALLOW ACE for this SID and ALL [RESTRICTED] APPLICATION PACKAGES.
            exclude_sid_ptrs: list[ctypes.c_void_p] = []
            try:
                for well_known_str in (_SID_ALL_APPLICATION_PACKAGES, _SID_ALL_RESTRICTED_APP_PACKAGES):
                    exclude_sid_ptrs.append(api.string_to_sid(well_known_str))
                exclude_sids = (sid, *(int(ptr.value or 0) for ptr in exclude_sid_ptrs if ptr.value))
                seen_sensitive: set[str] = set()
                for target in sensitive:
                    if target.is_symlink:
                        continue
                    norm_path = os.path.normcase(target.path)
                    if norm_path in seen_sensitive:
                        continue
                    seen_sensitive.add(norm_path)
                    if not os.path.exists(target.path):
                        continue
                    protected_targets.append(
                        api.protect_sensitive_path(target.path, exclude_sids=exclude_sids)
                    )
            finally:
                for ptr in exclude_sid_ptrs:
                    if ptr.value:
                        api.kernel32.LocalFree(ptr)

            # 2. Grant scoped NTFS ACLs (never granting FILE_DELETE_CHILD, WRITE_DAC,
            #    or WRITE_OWNER). Protected sensitive targets will NOT inherit this SID.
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

            # 3. Build SECURITY_CAPABILITIES (0 capabilities => kernel blocks all network).
            sec_caps = _SECURITY_CAPABILITIES()
            sec_caps.AppContainerSid = sid
            sec_caps.Reserved = 0
            if policy.network_mode == "allowed":
                cap_list = (_SID_AND_ATTRIBUTES * 2)()
                for idx, sid_type in enumerate((_WIN_CAPABILITY_INTERNET_CLIENT_SID, _WIN_CAPABILITY_PRIVATE_NETWORK_SID)):
                    buf = ctypes.create_string_buffer(68)
                    size = ctypes.c_uint32(68)
                    if not api.advapi32.CreateWellKnownSid(sid_type, None, buf, ctypes.byref(size)):
                        raise OSError(api.last_error(), "CreateWellKnownSid failed")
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
                raise OSError(api.last_error(), "CreatePipe failed")
            try:
                cur_proc = api.kernel32.GetCurrentProcess()
                if not api.kernel32.DuplicateHandle(
                    cur_proc, h_read_raw, cur_proc, ctypes.byref(h_read_noninherit),
                    0, 0, _DUPLICATE_SAME_ACCESS,
                ):
                    raise OSError(api.last_error(), "DuplicateHandle failed")
            finally:
                api.kernel32.CloseHandle(h_read_raw)

            h_nul_val = api.kernel32.CreateFileW(
                "NUL", _GENERIC_READ, _FILE_SHARE_READ | _FILE_SHARE_WRITE,
                ctypes.byref(sa), _OPEN_EXISTING, 0, None,
            )
            if not h_nul_val or h_nul_val == ctypes.c_void_p(-1).value:
                raise OSError(api.last_error(), "CreateFileW(NUL) failed")
            h_nul = ctypes.c_void_p(h_nul_val)

            # 5. Prepare PROC_THREAD_ATTRIBUTE_LIST with security capabilities + handle list.
            attr_size = ctypes.c_size_t(0)
            api.kernel32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(attr_size))
            attr_buf = ctypes.create_string_buffer(attr_size.value)
            if not api.kernel32.InitializeProcThreadAttributeList(attr_buf, 2, 0, ctypes.byref(attr_size)):
                raise OSError(api.last_error(), "InitializeProcThreadAttributeList failed")
            attr_initialized = True

            if not api.kernel32.UpdateProcThreadAttribute(
                attr_buf, 0, _PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                ctypes.byref(sec_caps), ctypes.sizeof(sec_caps), None, None,
            ):
                raise OSError(api.last_error(), "UpdateProcThreadAttribute(SECURITY_CAPABILITIES) failed")

            handle_array = (ctypes.c_void_p * 2)(h_nul.value, h_write.value)
            if not api.kernel32.UpdateProcThreadAttribute(
                attr_buf, 0, _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                handle_array, ctypes.sizeof(handle_array), None, None,
            ):
                raise OSError(api.last_error(), "UpdateProcThreadAttribute(HANDLE_LIST) failed")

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
                err = api.last_error()
                raise OSError(err, f"CreateProcessW(AppContainer) failed with Win32 error {err}")

            # 7. Bind child to a Job Object with KILL_ON_JOB_CLOSE before resuming.
            try:
                job_val = api.kernel32.CreateJobObjectW(None, None)
                if not job_val:
                    raise OSError(api.last_error(), "CreateJobObjectW failed")
                h_job = ctypes.c_void_p(job_val)
                limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not api.kernel32.SetInformationJobObject(
                    h_job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                    ctypes.byref(limits), ctypes.sizeof(limits),
                ):
                    raise OSError(api.last_error(), "SetInformationJobObject failed")
                if not api.kernel32.AssignProcessToJobObject(h_job, pi.hProcess):
                    raise OSError(api.last_error(), "AssignProcessToJobObject failed")
                if api.kernel32.ResumeThread(pi.hThread) == 0xFFFFFFFF:
                    raise OSError(api.last_error(), "ResumeThread failed")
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
                protected_targets=protected_targets,
                staging_dir=staging_dir,
                cap_buffers=cap_buffers,
            )
        except SandboxExecutionError:
            self._rollback_init(
                api, attr_initialized, attr_buf, h_write, h_nul, h_read_noninherit, h_job,
                sid, acl_paths, protected_targets, profile_name, staging_dir,
            )
            raise
        except Exception as exc:
            self._rollback_init(
                api, attr_initialized, attr_buf, h_write, h_nul, h_read_noninherit, h_job,
                sid, acl_paths, protected_targets, profile_name, staging_dir,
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
        protected_targets: list[_ProtectedTarget],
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
        for target in reversed(protected_targets):
            try:
                api.restore_protected_path(target)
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
