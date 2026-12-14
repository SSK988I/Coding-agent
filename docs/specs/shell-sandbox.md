# Shell OS Sandbox Isolation

Operating-system sandboxing places a kernel-enforced boundary around Shell tool
commands (`bash`) and every child process they spawn. The shared Python runtime
(`agent_core.sandbox` + `coding_agent.core.AgentSession`) owns sandbox policy,
backend selection, preflight verification, and enforcement so CLI, TUI, Desktop
main chat, Desktop side conversations, and `!` passthrough all apply the exact
same execution rules.

## Separation from Approval and Plan Policy

Three independent layers govern Shell execution:

1. **Plan Mode (`plan_access`)**: removes `bash` from tool registration and
   blocks execution with `status="blocked"`, `code="PLAN_POLICY_BLOCKED"`.
   Enabling the sandbox never enables `bash` inside Plan Mode.
2. **Approval Policy (`ask` / `auto` / `full_access`)**: determines whether a
   tool call requires explicit user confirmation. Denials return
   `status="blocked"` (`PERMISSION_DENIED` / `PERMISSION_APPROVAL_REQUIRED`)
   before any shell process starts. Approving a command or selecting
   `full_access` never disables or relaxes an active sandbox.
3. **OS Sandbox (`ShellSandboxPolicy`)**: applies after Plan and approval checks
   pass.
   - If the sandbox is enabled and the backend is missing, initialization fails,
     the policy is invalid, or the platform is unsupported, execution is blocked
     before launch with `status="blocked"` and `details.code` in
     `{"SANDBOX_UNAVAILABLE", "SANDBOX_INIT_FAILED", "SANDBOX_INVALID_POLICY", "SANDBOX_UNSUPPORTED_PLATFORM"}`.
   - When a sandboxed command executes and hits an OS-enforced boundary (reading
     outside the workspace, following an external symlink, accessing `.git` or
     `.env*`, writing in `read_only` mode, or opening a blocked outbound socket),
     the kernel rejects the syscall and the tool returns `status="failed"` with
     non-zero `details.exitCode` and `details.sandbox.enforced == True`.

## Policy Model

| Field | Values | Default | Behavior |
| --- | --- | --- | --- |
| `enabled` | `bool` | `false` | Enables OS-level sandboxing for `BashTool` (`execute` and `run_raw`). |
| `filesystem_mode` | `workspace_write` \| `read_only` | `workspace_write` | Controls whether the workspace root is writable or read-only. An isolated per-invocation temporary directory is always writable and cleaned up on exit. |
| `network_mode` | `restricted` \| `allowed` | `restricted` | `restricted` blocks outbound network access at the OS layer for the command and all child processes. |
| `writable_paths` | `tuple[str, ...]` | `()` | Optional additional writable directories (for example, opening a specific output directory while the workspace is `read_only`). Sensitive paths and host roots are rejected (`SANDBOX_INVALID_POLICY`). |
| `read_only_paths` | `tuple[str, ...]` | `()` | Optional additional read-only paths. |
| `backend` | `auto` \| `linux-bwrap` \| `linux-namespace` \| `macos-seatbelt` \| `windows-appcontainer` \| `docker` | `auto` | Auto-selects the highest-priority preflight-verified backend on the current host, or pins a specific backend. |
| `docker_image` | `str \| null` | `null` | Optional container image used by the `docker` backend. |

## Isolation Scope (v1)

When enabled, every supported backend enforces:

- **Workspace & temp boundary**: Only the canonical workspace path, an isolated
  per-invocation temp/home directory, optional approved `writable_paths` /
  `read_only_paths`, and read-only OS/runtime libraries (including the active
  Python installation prefix when needed) are accessible. Paths outside the
  workspace — including host `$HOME` / `%USERPROFILE%` and symlinks inside the
  workspace pointing outside — are inaccessible (`ENOENT`, `EPERM`, or
  `ERROR_ACCESS_DENIED`).
- **Sensitive workspace entries**: `.git`, `.ssh`, `.aws`, `.gnupg`, and `.env*`
  (files or directories, case-insensitive, at any depth inside the workspace)
  remain unreadable and unwritable even in `workspace_write` mode.
- **Outbound network isolation**: Disabled by default (`network_mode="restricted"`)
  at the OS kernel layer and inherited by all descendant processes.
- **Low-privilege identity**: Non-root unprivileged UID `65534` with zero
  capabilities and `PR_SET_NO_NEW_PRIVS` (Linux), unprivileged Seatbelt child
  (macOS), Low Integrity ephemeral AppContainer SID without `FILE_DELETE_CHILD`
  / `WRITE_DAC` / `WRITE_OWNER` (Windows), or `--user` + `--cap-drop=ALL` +
  `no-new-privileges` (Docker).
- **Curated allowlist environment**: Host environment variables are never copied
  into the sandbox. API keys, tokens, SSH agent sockets, cloud credentials, and
  host profile paths are omitted; `HOME`/`USERPROFILE` and `TMPDIR`/`TEMP`/`TMP`
  point to the isolated sandbox temp space.
- **Process tree cleanup**: Timeouts, cancellation signals, and completion
  terminate the entire sandboxed process tree (PID namespace / `--die-with-parent`
  on Linux, process group kill on macOS, Win32 Job Object `KILL_ON_JOB_CLOSE` on
  Windows, `docker rm -f` on Docker).

### Explicitly Out of Scope in v1

- Built-in Python file tools (`read`, `write`, `edit`), MCP servers, and hooks
  run outside the shell sandbox and remain governed by their existing workspace
  and approval boundaries.
- Per-domain HTTP/HTTPS allowlist proxying (v1 provides binary `restricted` vs
  `allowed` OS network isolation).
- Git Bash / MSYS2 inside Windows AppContainer (MSYS2 shared-memory object
  creation fails inside AppContainer; `windows-appcontainer` runs native
  `cmd.exe` and reports `shellKind: "system"`).

## Platform Support Matrix & Dependencies

| Platform | Default Backend Priority | Dependencies | Notes |
| --- | --- | --- | --- |
| **Linux / WSL2** | `linux-bwrap` -> `linux-namespace` -> `docker` | `bubblewrap` (`bwrap`) recommended on Ubuntu 24.04+ (ships AppArmor profile); otherwise standard `util-linux` `unshare` (when unprivileged user namespaces are allowed) or Docker daemon. | Uses mount + user + net + pid + ipc namespaces, `pivot_root`, `0o000` sensitive-path over-mounts, UID `65534`, zero capabilities, `NO_NEW_PRIVS`. |
| **Windows 10/11 & Server 2022+** | `windows-appcontainer` -> `docker` | Built-in Win32 AppContainer (`userenv.dll`, `advapi32.dll`, `kernel32.dll`). No admin rights or external binaries required. | Runs native `cmd.exe /d /s /c` in an ephemeral Low Integrity AppContainer with scoped NTFS DACLs, protected DACL inheritance breaks on sensitive paths (excluding the package SID and `ALL [RESTRICTED] APPLICATION PACKAGES`, restored on cleanup), zero network capabilities when restricted, and Job Object cleanup. |
| **macOS** | `macos-seatbelt` -> `docker` | Built-in `/usr/bin/sandbox-exec`. No external binaries required. | Uses SBPL `(deny default)` profile with `(deny network*)` and late-bound `(deny file-read* file-write* ...)` on sensitive paths; kernel resolves symlinks before matching. |
| **Cross-platform OCI** | `docker` | Reachable Docker daemon + local/configured image (`sandbox_docker_image`). | `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--pids-limit=256`, `--network=none` (when restricted). |
| **Other platforms** | Fail closed (`SANDBOX_UNSUPPORTED_PLATFORM`) | N/A | Blocks execution with explicit diagnostic message. |

## Enabling & Inspecting Sandbox Status

### Persisted Settings (`settings.json`)

- `sandbox_enabled`: `bool` (default `false`)
- `sandbox_filesystem_mode`: `"workspace_write"` | `"read_only"` (default `"workspace_write"`)
- `sandbox_network_mode`: `"restricted"` | `"allowed"` (default `"restricted"`)
- `sandbox_backend`: `"auto"` | backend name (default `"auto"`)
- `sandbox_docker_image`: `string | null` (default `null`)
- `sandbox_writable_paths_by_workspace`: `dict[str, list[str]]` (default `{}`) —
  per-workspace persisted `writablePaths`, automatically re-validated against
  workspace boundaries and sensitive-path rules on reload (missing or unsafe
  entries are dropped with a warning).

### CLI Flags (launch-scoped override; does not overwrite `settings.json`)

- `--sandbox` / `--no-sandbox`
- `--sandbox-mode read_only|workspace_write` (aliases: `ro`, `rw`)
- `--sandbox-network restricted|allowed` (aliases: `off`, `on`, `none`)
- `--sandbox-writable-path <path>` (repeatable)
- `--sandbox-backend auto|linux-bwrap|linux-namespace|macos-seatbelt|windows-appcontainer|docker`

### TUI (`/sandbox` & Footer)

- `/sandbox`: opens an interactive menu showing current sandbox status and
  allowing switching between off, `workspace_write`, `read_only`, and network
  `restricted` / `allowed`.
- `/sandbox status|refresh|on|off|ro|rw|net-off|net-on|backend <name>`: inspects,
  refreshes backend availability, or updates sandbox settings directly when the
  session is idle. Updating a single `sandbox_*` key via `/settings` only
  changes that field on the active session policy without discarding other CLI
  launch overrides.
- The TUI footer displays `sandbox on` / `sandbox ro` when active, or
  `sandbox unavailable` (highlighted) when enabled but no backend is available.

### Desktop RPC & UI

- Backend preflight probes execute off the asyncio event loop (`asyncio.to_thread`),
  and failed probes expire after a short TTL (15s) so host fixes (such as starting
  Docker or pulling an image) recover automatically without restarting the app.
- `sandbox.status`: accepts `{refresh?: bool}` and returns `{sessionId, sandbox}`.
- `sandbox.setConfig`: accepts `{enabled?, filesystemMode?, networkMode?, writablePaths?, backend?, dockerImage?, refresh?}`
  when no run, compaction, side conversation, or subagent is active; persists
  settings (including per-workspace `writablePaths`) before updating live state,
  emits `sandbox.changed`, and returns `{sessionId, sandbox}`.
- `workspace.open`, `session.new`, `session.open`, and `session.snapshot`
  include `sandbox` (`enabled`, `active`, `available`, `backend`,
  `requestedBackend`, `filesystemMode`, `networkMode`, `writablePaths`,
  `platform`, `shellKind`, `reason`).
- The Desktop composer renders `SandboxPicker` beside `PermissionPicker` so
  users can inspect active backend/availability and toggle sandbox settings
  without mixing them with approval modes.
