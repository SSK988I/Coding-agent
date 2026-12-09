# ADR 0003: Centralize Operating-System Shell Sandbox Isolation

- Status: Accepted
- Date: 2026-12-08

## Context

`BashTool` controls the initial working directory (`cwd`), Plan Mode removes
shell registration and blocks execution, and `coding_agent.core.permissions`
governs whether a command requires interactive approval. Once a command is
allowed to run — whether through approval, `auto`, `full_access`, or `!`
passthrough — the shell process and every child process it spawns inherit the
host user's full filesystem permissions, environment variables (including API
keys and tokens), and unrestricted outbound network access.

String-level command filtering cannot enforce filesystem, symlink, child-process,
or network boundaries. True containment requires operating-system isolation
primitives enforced by the kernel around the shell process tree.

## Decision

1. **Single Python execution seam in `agent_core.sandbox`**:
   `agent_core.sandbox` owns the immutable `ShellSandboxPolicy`, strict allowlist
   environment construction, sensitive-path discovery, backend probing, and
   OS-level execution backends. `BashTool.execute()` and `BashTool.run_raw()`
   route through this seam whenever `sandbox_policy.enabled` is `True`. All
   clients (CLI, TUI, Desktop main chat, Desktop side conversations, and `!`
   passthrough) therefore enforce identical rules.

2. **Orthogonal layering (Plan != Approval != OS Sandbox)**:
   - Plan Mode remains an independent capability gate; enabling the sandbox never
     registers or unlocks `bash` in Plan Mode.
   - Approval modes (`ask`, `auto`, `full_access`) remain independent; approving
     a command or selecting `full_access` never disables or relaxes an active OS
     sandbox.
   - Approval blocks (`status="blocked"`, `PERMISSION_*` / `PLAN_POLICY_BLOCKED`),
     sandbox preflight/initialization blocks (`status="blocked"`, `SANDBOX_*`),
     and OS kernel denials inside an executing sandboxed command
     (`status="failed"`, non-zero exit code, `details["sandbox"]["enforced"]=True`)
     remain explicitly distinguishable.

3. **Fail-closed behavior**:
   When the sandbox is enabled, a missing backend, failed preflight self-check,
   initialization failure, invalid policy (such as attempting to make sensitive
   paths writable), or unsupported platform MUST block command execution with a
   structured `SANDBOX_*` error. Execution never silently falls back to an
   unsandboxed host shell.

4. **Multi-backend OS isolation with zero third-party Python dependencies**:
   Backends use OS-native isolation primitives via Python stdlib (`ctypes`,
   `asyncio`, `subprocess`), plus optional OCI container isolation:
   - **Linux**: `linux-bwrap` (Bubblewrap) -> `linux-namespace` (unprivileged
     `user` + `mount` + `net` + `pid` + `ipc` namespaces, `pivot_root`, RO system
     mounts, sensitive-path `0o000` over-mounts, nested non-root UID `65534`,
     full capability drop, and `PR_SET_NO_NEW_PRIVS`) -> `docker`.
   - **macOS**: `macos-seatbelt` (`/usr/bin/sandbox-exec` SBPL profile with
     `(deny default)`, `(deny network*)`, and late-bound sensitive-path denies)
     -> `docker`.
   - **Windows**: `windows-appcontainer` (Win32 AppContainer via `userenv.dll` /
     `advapi32.dll` / `kernel32.dll`, Low Integrity + ephemeral AppContainer SID,
     zero network capabilities by default, scoped NTFS DACLs without
     `FILE_DELETE_CHILD` / `WRITE_DAC` / `WRITE_OWNER`, protected DACL
     inheritance breaks on in-workspace sensitive targets excluding the package
     SID and `ALL [RESTRICTED] APPLICATION PACKAGES` with cleanup restoration,
     `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`, Job Object process-tree termination,
     and `cmd.exe /d /s /c`) -> `docker`.

5. **Curated allowlist environment & sensitive-path masking**:
   Sandboxed commands never inherit the host environment. Only minimal runtime
   variables plus an isolated per-invocation `HOME` and `TMPDIR`/`TEMP` are
   supplied. In-workspace sensitive entries (`.git`, `.ssh`, `.aws`, `.gnupg`,
   `.env*`) and host user directories remain inaccessible even in
   `workspace_write` mode.

## Consequences

- Shell commands and all descendant processes inherit OS-enforced filesystem,
  network, identity, and environment boundaries across supported platforms.
- External symlinks inside the workspace cannot escape the sandbox because
  external paths either do not exist in the mount namespace (Linux/Docker) or
  fail kernel path/DACL checks (macOS Seatbelt / Windows AppContainer).
- On Windows AppContainer, MSYS2/Git Bash cannot initialize its shared-memory
  namespace; the sandbox therefore executes via native `cmd.exe` and surfaces
  `shellKind: "system"` in status and prompt hints.
- Built-in Python file tools (`read`, `write`, `edit`), MCP servers, and hooks
  are not wrapped in the shell sandbox in v1; they retain their existing
  workspace/approval boundaries.

## Alternatives rejected

- **Shell command-string allowlists or wrapper scripts:** easily bypassed via
  interpreters (`python`, `node`), symlinks, subshells, or environment tricks.
- **Silent fallback to unsandboxed execution when a backend is missing:** breaks
  fail-closed security expectations and hides misconfiguration from users.
- **Windows write-restricted tokens without AppContainer:** cannot restrict reads
  outside the workspace or block outbound networking without admin-provisioned
  sandbox users and Windows Firewall rules.
- **Denylist filtering of host environment variables:** inevitably misses custom
  secret variable names and leaks credentials to child processes.
