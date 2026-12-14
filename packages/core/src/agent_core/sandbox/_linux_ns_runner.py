"""Self-contained Linux namespace sandbox launcher executed inside ``unshare``.

Invoked as::

    unshare --user --map-root-user --mount [--net] --pid --ipc --fork \\
        <python> -I /path/to/_linux_ns_runner.py

Reads its launch specification from the ``CODING_AGENT_SBX_SPEC`` environment
variable (immediately removed), builds a minimal read-only rootfs via
``tmpfs`` + ``pivot_root``, mounts the workspace and isolated ``/tmp``, masks
sensitive paths, enters a nested non-root user namespace (UID/GID 65534),
drops all Linux capabilities, enables ``PR_SET_NO_NEW_PRIVS``, and ``execve``s
the target shell with a strictly curated environment.
"""
from __future__ import annotations

import ctypes
import json
import os
import platform
import sys

MS_RDONLY = 1
MS_NOSUID = 2
MS_NODEV = 4
MS_NOEXEC = 8
MS_REMOUNT = 32
MS_NOATIME = 1024
MS_NODIRATIME = 2048
MS_BIND = 4096
MS_REC = 16384
MS_PRIVATE = 1 << 18
MS_RELATIME = 1 << 21
MS_STRICTATIME = 1 << 24

LOCKABLE_MOUNT_FLAGS = (
    MS_NOSUID | MS_NODEV | MS_NOEXEC | MS_NOATIME | MS_NODIRATIME | MS_RELATIME | MS_STRICTATIME
)
MNT_DETACH = 2
CLONE_NEWUSER = 0x10000000
PR_CAPBSET_DROP = 24
PR_SET_NO_NEW_PRIVS = 38
LINUX_CAPABILITY_VERSION_3 = 0x20080522

_SYSCALL_NUMBERS: dict[str, tuple[int, int]] = {
    # (SYS_pivot_root, SYS_capset)
    "x86_64": (155, 126),
    "amd64": (155, 126),
    "aarch64": (41, 91),
    "arm64": (41, 91),
    "riscv64": (41, 91),
}

_SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/nix", "/opt", "/etc")
_DEV_NODES = ("null", "zero", "full", "random", "urandom")


class _CapHeader(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]


class _CapData(ctypes.Structure):
    _fields_ = [
        ("effective", ctypes.c_uint32),
        ("permitted", ctypes.c_uint32),
        ("inheritable", ctypes.c_uint32),
    ]


def _mount(libc: ctypes.CDLL, src: str | None, tgt: str, fstype: str | None, flags: int, data: str | None = None) -> None:
    rc = libc.mount(
        src.encode() if src is not None else None,
        tgt.encode(),
        fstype.encode() if fstype is not None else None,
        ctypes.c_ulong(flags),
        data.encode() if data is not None else None,
    )
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"mount({src!r}, {tgt!r}, {fstype!r}, {flags:#x}): {os.strerror(err)}")


def _remount_ro(libc: ctypes.CDLL, target: str) -> None:
    statvfs_fn = getattr(os, "statvfs", None)
    if not callable(statvfs_fn):
        raise OSError("os.statvfs is unavailable on this platform")
    st = statvfs_fn(target)
    f_flag = getattr(st, "f_flag", 0)
    preserved = int(f_flag) & LOCKABLE_MOUNT_FLAGS
    _mount(libc, None, target, None, MS_BIND | MS_REMOUNT | MS_RDONLY | preserved)


def _bind_path(libc: ctypes.CDLL, newroot: str, host_path: str, *, read_only: bool) -> str:
    dst = os.path.join(newroot, host_path.lstrip("/"))
    if os.path.isdir(host_path):
        os.makedirs(dst, exist_ok=True)
        _mount(libc, host_path, dst, None, MS_BIND | MS_REC)
    else:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if not os.path.exists(dst):
            open(dst, "wb").close()
        _mount(libc, host_path, dst, None, MS_BIND)
    if read_only:
        _remount_ro(libc, dst)
    return dst


def main() -> int:
    raw_spec = os.environ.pop("CODING_AGENT_SBX_SPEC", None)
    if not raw_spec:
        sys.stderr.write("sandbox runner error: missing CODING_AGENT_SBX_SPEC\n")
        return 126
    spec = json.loads(raw_spec)
    arch = platform.machine().lower()
    if arch not in _SYSCALL_NUMBERS:
        sys.stderr.write(f"sandbox runner error: unsupported Linux architecture {arch}\n")
        return 126
    sys_pivot_root, sys_capset = _SYSCALL_NUMBERS[arch]

    libc = ctypes.CDLL(None, use_errno=True)
    newroot: str = spec["newroot"]
    workspace: str = spec["workspace"]
    filesystem_mode: str = spec["filesystem_mode"]
    ro_paths: list[str] = spec.get("read_only_paths", [])
    rw_paths: list[str] = spec.get("writable_paths", [])
    sensitive_targets: list[dict] = spec.get("sensitive_targets", [])
    sandbox_tmp: str = spec["sandbox_tmp"]
    sandbox_home: str = spec["sandbox_home"]
    argv: list[str] = spec["argv"]
    clean_env: dict[str, str] = spec["env"]

    # 1. Isolate mount propagation and create an empty tmpfs rootfs.
    _mount(libc, None, "/", None, MS_REC | MS_PRIVATE)
    _mount(libc, "tmpfs", newroot, "tmpfs", MS_NOSUID | MS_NODEV, "size=64m,mode=0755")

    # 2. Mount read-only OS runtime trees (preserving top-level symlinks).
    for sys_dir in _SYSTEM_DIRS:
        if not os.path.lexists(sys_dir):
            continue
        dst = os.path.join(newroot, sys_dir.lstrip("/"))
        if os.path.islink(sys_dir):
            os.symlink(os.readlink(sys_dir), dst)
        elif os.path.isdir(sys_dir):
            os.makedirs(dst, exist_ok=True)
            _mount(libc, sys_dir, dst, None, MS_BIND | MS_REC)
            try:
                _remount_ro(libc, dst)
            except OSError:
                # Some stacked/submount entries inside /etc or /opt may reject
                # remount inside unprivileged userns; non-root UID 65534 + host
                # DAC still prevent writes to system-owned directories.
                pass

    # 3. Mount fresh /proc, minimal /dev, and private /tmp.
    os.makedirs(os.path.join(newroot, "proc"), exist_ok=True)
    _mount(libc, "proc", os.path.join(newroot, "proc"), "proc", MS_NOSUID | MS_NODEV)

    os.makedirs(os.path.join(newroot, "tmp"), exist_ok=True)
    _mount(libc, "tmpfs", os.path.join(newroot, "tmp"), "tmpfs", MS_NOSUID | MS_NODEV, "size=256m,mode=1777")
    os.makedirs(os.path.join(newroot, sandbox_tmp.lstrip("/")), mode=0o700, exist_ok=True)
    os.makedirs(os.path.join(newroot, sandbox_home.lstrip("/")), mode=0o700, exist_ok=True)

    dev_dir = os.path.join(newroot, "dev")
    os.makedirs(dev_dir, mode=0o755, exist_ok=True)
    for node in _DEV_NODES:
        src = f"/dev/{node}"
        if os.path.exists(src):
            dst = os.path.join(dev_dir, node)
            open(dst, "wb").close()
            _mount(libc, src, dst, None, MS_BIND)
    for link_name, target in (
        ("fd", "/proc/self/fd"),
        ("stdin", "/proc/self/fd/0"),
        ("stdout", "/proc/self/fd/1"),
        ("stderr", "/proc/self/fd/2"),
    ):
        os.symlink(target, os.path.join(dev_dir, link_name))
    shm_dir = os.path.join(dev_dir, "shm")
    os.makedirs(shm_dir, mode=0o1777, exist_ok=True)
    _mount(libc, "tmpfs", shm_dir, "tmpfs", MS_NOSUID | MS_NODEV, "size=64m,mode=1777")

    # 4. Bind-mount read-only runtime/extra prefixes (never whole host $HOME).
    for path in ro_paths:
        if os.path.exists(path):
            _bind_path(libc, newroot, path, read_only=True)

    # 5. Bind-mount workspace (RO or RW) and any task-scoped writable paths.
    _bind_path(libc, newroot, workspace, read_only=(filesystem_mode == "read_only"))
    for path in rw_paths:
        if os.path.exists(path):
            _bind_path(libc, newroot, path, read_only=False)

    # 6. Mask sensitive files and directories inside mounted workspace/writable trees.
    mask_dir = os.path.join(newroot, ".sbx-mask")
    os.makedirs(mask_dir, mode=0o700, exist_ok=True)
    mask_file = os.path.join(mask_dir, "blocked")
    fd = os.open(mask_file, os.O_CREAT | os.O_WRONLY, 0o000)
    os.close(fd)
    os.chmod(mask_file, 0o000)

    for entry in sensitive_targets:
        host_target: str = entry["path"]
        is_dir: bool = bool(entry["is_dir"])
        is_symlink: bool = bool(entry["is_symlink"])
        if is_symlink:
            # Symlinks to outside workspace are already dangling (ENOENT) inside
            # newroot; in-workspace symlink targets are masked via their real path.
            continue
        dst = os.path.join(newroot, host_target.lstrip("/"))
        if not os.path.lexists(dst):
            continue
        if is_dir:
            _mount(libc, "tmpfs", dst, "tmpfs", MS_RDONLY | MS_NOSUID | MS_NODEV, "size=0,mode=0000")
        else:
            _mount(libc, mask_file, dst, None, MS_BIND)
            _remount_ro(libc, dst)

    # 7. Switch root via pivot_root and detach host root completely.
    oldroot = os.path.join(newroot, ".oldroot")
    os.makedirs(oldroot, exist_ok=True)
    if libc.syscall(sys_pivot_root, newroot.encode(), oldroot.encode()) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"pivot_root: {os.strerror(err)}")
    os.chdir(workspace)
    if libc.umount2(b"/.oldroot", MNT_DETACH) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"umount2: {os.strerror(err)}")
    os.rmdir("/.oldroot")

    # 8. Enter nested unprivileged user namespace mapped to nobody (65534:65534).
    if libc.unshare(CLONE_NEWUSER) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"nested unshare(CLONE_NEWUSER): {os.strerror(err)}")
    with open("/proc/self/setgroups", "w", encoding="ascii") as stream:
        stream.write("deny\n")
    with open("/proc/self/uid_map", "w", encoding="ascii") as stream:
        stream.write("65534 0 1\n")
    with open("/proc/self/gid_map", "w", encoding="ascii") as stream:
        stream.write("65534 0 1\n")

    # 9. Drop all Linux capabilities and prevent any privilege re-acquisition.
    for cap in range(64):
        libc.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0)
    header = _CapHeader(LINUX_CAPABILITY_VERSION_3, 0)
    data = (_CapData * 2)()
    if libc.syscall(sys_capset, ctypes.byref(header), ctypes.byref(data)) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"capset: {os.strerror(err)}")
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS): {os.strerror(err)}")

    # 10. Replace process image with target shell under curated environment.
    os.execve(argv[0], argv, clean_env)
    return 127


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        sys.stderr.write(f"sandbox init failed: {exc}\n")
        raise SystemExit(126)
