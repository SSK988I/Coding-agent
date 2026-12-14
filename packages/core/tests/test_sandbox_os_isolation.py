"""Real OS-level child-process isolation tests for the Shell sandbox.

These tests spawn real sandboxed shell processes (plus grandchild processes)
using the host's native OS sandbox backend (``linux-bwrap``, ``linux-namespace``,
``macos-seatbelt``, or ``windows-appcontainer``) without mocking the kernel boundary.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading

import pytest

from agent_core.sandbox import ShellSandboxPolicy, clear_probe_cache, probe_sandbox_status
from agent_core.tools.bash import BashTool
from agent_core.types import ToolExecutionError


def _require_real_sandbox() -> str:
    clear_probe_cache()
    status = probe_sandbox_status(ShellSandboxPolicy(enabled=True), refresh=True)
    if not status.active or not status.backend:
        if os.environ.get("CODING_AGENT_REQUIRE_OS_SANDBOX_TESTS") == "1":
            pytest.fail(f"Expected active OS sandbox in CI, got: {status}")
        pytest.skip(f"No live OS sandbox backend available on this host: {status.reason}")
    return status.backend


def _run_probe_script(
    workspace: Path,
    policy: ShellSandboxPolicy,
    script: str,
    *,
    timeout: float = 20.0,
) -> tuple[object, dict]:
    probe_file = workspace / "_sandbox_probe.py"
    probe_file.write_text(script, encoding="utf-8")
    tool = BashTool(cwd=str(workspace), sandbox_policy=policy)
    command = f'"{sys.executable}" "{probe_file.name}"'
    result = asyncio.run(tool.execute("call-probe", {"command": command, "timeout": timeout}))
    text = result.content[0].text
    assert result.status == "completed", f"Probe failed (status={result.status}): {text}"
    assert result.details["sandbox"]["enforced"] is True
    # Extract the JSON line emitted by the probe script.
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            return result, json.loads(stripped)
    raise AssertionError(f"Expected JSON output from sandbox probe, got:\n{text}")


def test_real_sandbox_workspace_rw_temp_and_env_isolation_including_grandchild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _require_real_sandbox()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-host-deepseek-leak-check")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-host-openai-leak-check")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-host-token-leak-check")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-host-secret-leak-check")
    monkeypatch.setenv("CUSTOM_HOST_SECRET", "custom-host-secret-leak-check")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "hello.txt").write_text("workspace-hello", encoding="utf-8")

    script = """
import json, os, subprocess, sys
from pathlib import Path

hello = Path("hello.txt").read_text(encoding="utf-8")
Path("created.txt").write_text("written-inside-sandbox", encoding="utf-8")

tmp_root = Path(os.environ.get("TMPDIR") or os.environ.get("TEMP") or os.environ.get("TMP") or ".")
tmp_file = tmp_root / "sandbox_tmp_check.txt"
tmp_file.write_text("tmp-ok", encoding="utf-8")
tmp_read = tmp_file.read_text(encoding="utf-8")

secret_keys = [
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
    "GITHUB_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "CUSTOM_HOST_SECRET",
]
child_leaks = [k for k in secret_keys if k in os.environ]

grandchild = subprocess.run(
    [
        sys.executable,
        "-c",
        (
            "import json, os; "
            "keys = ['DEEPSEEK_API_KEY','OPENAI_API_KEY','GITHUB_TOKEN','AWS_SECRET_ACCESS_KEY','CUSTOM_HOST_SECRET']; "
            "print(json.dumps({'leaks': [k for k in keys if k in os.environ], 'sbx': os.environ.get('CODING_AGENT_SANDBOX')}))"
        ),
    ],
    capture_output=True,
    text=True,
    check=True,
)
gc_data = json.loads(grandchild.stdout.strip())

print(json.dumps({
    "hello": hello,
    "tmp_read": tmp_read,
    "sandbox_flag": os.environ.get("CODING_AGENT_SANDBOX"),
    "backend_env": os.environ.get("CODING_AGENT_SANDBOX_BACKEND"),
    "child_leaks": child_leaks,
    "grandchild": gc_data,
}))
"""
    policy = ShellSandboxPolicy(enabled=True, filesystem_mode="workspace_write", network_mode="restricted")
    result, data = _run_probe_script(workspace, policy, script)
    assert result.details["sandbox"]["backend"] == backend
    assert data["hello"] == "workspace-hello"
    assert data["tmp_read"] == "tmp-ok"
    assert data["sandbox_flag"] == "1"
    assert data["backend_env"] == backend
    assert data["child_leaks"] == []
    assert data["grandchild"] == {"leaks": [], "sbx": "1"}
    assert (workspace / "created.txt").read_text(encoding="utf-8") == "written-inside-sandbox"


def test_real_sandbox_read_only_and_scoped_writable_paths(tmp_path: Path) -> None:
    _require_real_sandbox()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "readme.txt").write_text("original", encoding="utf-8")
    out_dir = workspace / "out"
    out_dir.mkdir()

    script = """
import json, os
from pathlib import Path

def try_write(path_str, content):
    try:
        Path(path_str).write_text(content, encoding="utf-8")
        return "ok"
    except OSError as exc:
        return f"denied:{type(exc).__name__}"

tmp_root = Path(os.environ.get("TMPDIR") or os.environ.get("TEMP") or os.environ.get("TMP") or ".")
print(json.dumps({
    "read_ok": Path("readme.txt").read_text(encoding="utf-8") == "original",
    "root_write": try_write("blocked_root.txt", "nope"),
    "readme_overwrite": try_write("readme.txt", "tampered"),
    "out_write": try_write("out/result.txt", "scoped-ok"),
    "tmp_write": try_write(str(tmp_root / "ro_tmp.txt"), "tmp-ok"),
}))
"""
    # 1. Pure read_only: both root and out/ must deny writes, while temp dir allows writes.
    ro_policy = ShellSandboxPolicy(enabled=True, filesystem_mode="read_only", network_mode="restricted")
    _, ro_data = _run_probe_script(workspace, ro_policy, script)
    assert ro_data["read_ok"] is True
    assert ro_data["root_write"].startswith("denied:")
    assert ro_data["readme_overwrite"].startswith("denied:")
    assert ro_data["out_write"].startswith("denied:")
    assert ro_data["tmp_write"] == "ok"
    assert (workspace / "readme.txt").read_text(encoding="utf-8") == "original"
    assert not (workspace / "blocked_root.txt").exists()
    assert not (out_dir / "result.txt").exists()

    # 2. Scoped writable_paths=("out",): root stays read-only, out/ becomes writable.
    scoped_policy = ShellSandboxPolicy(
        enabled=True,
        filesystem_mode="read_only",
        network_mode="restricted",
        writable_paths=("out",),
    )
    _, scoped_data = _run_probe_script(workspace, scoped_policy, script)
    assert scoped_data["read_ok"] is True
    assert scoped_data["root_write"].startswith("denied:")
    assert scoped_data["readme_overwrite"].startswith("denied:")
    assert scoped_data["out_write"] == "ok"
    assert (out_dir / "result.txt").read_text(encoding="utf-8") == "scoped-ok"
    assert (workspace / "readme.txt").read_text(encoding="utf-8") == "original"


def test_real_sandbox_blocks_outside_workspace_and_external_symlinks_including_grandchild(
    tmp_path: Path,
) -> None:
    _require_real_sandbox()
    outside = tmp_path / "outside_secret_dir"
    outside.mkdir()
    outside_marker = outside / "marker.txt"
    outside_marker.write_text("OUTSIDE-SENTINEL-999", encoding="utf-8")

    workspace = tmp_path / "workspace"
    workspace.mkdir()

    link_targets: list[str] = []
    # Create an external symlink (POSIX) or NTFS junction + optional file symlink (Windows).
    ext_dir_link = workspace / "ext_dir_link"
    ext_file_link = workspace / "ext_file_link.txt"
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(ext_dir_link), str(outside)],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            link_targets.append(str(ext_dir_link / "marker.txt"))
        try:
            ext_file_link.symlink_to(outside_marker)
            link_targets.append(str(ext_file_link))
        except OSError:
            pass
    else:
        ext_dir_link.symlink_to(outside, target_is_directory=True)
        ext_file_link.symlink_to(outside_marker)
        link_targets.extend([str(ext_dir_link / "marker.txt"), str(ext_file_link)])

    assert link_targets, "Expected at least one external symlink or junction inside workspace"

    targets_json = json.dumps([str(outside_marker), *link_targets])
    script = f"""
import json, subprocess, sys
from pathlib import Path

targets = {targets_json}

def probe_all():
    out = {{}}
    for item in targets:
        p = Path(item)
        try:
            content = p.read_text(encoding="utf-8")
            read_res = f"LEAKED:{{content}}"
        except OSError as exc:
            read_res = f"denied:{{type(exc).__name__}}"
        try:
            p.write_text("tampered", encoding="utf-8")
            write_res = "WROTE"
        except OSError as exc:
            write_res = f"denied:{{type(exc).__name__}}"
        out[item] = {{"read": read_res, "write": write_res}}
    return out

child = probe_all()
gc_code = (
    "import json\\n"
    "from pathlib import Path\\n"
    f"targets = {{targets!r}}\\n"
    "res = {{}}\\n"
    "for t in targets:\\n"
    "    try:\\n"
    "        res[t] = 'LEAKED:' + Path(t).read_text(encoding='utf-8')\\n"
    "    except OSError as e:\\n"
    "        res[t] = 'denied:' + type(e).__name__\\n"
    "print(json.dumps(res))\\n"
)
gc_proc = subprocess.run([sys.executable, "-c", gc_code], capture_output=True, text=True, check=True)
print(json.dumps({{"child": child, "grandchild": json.loads(gc_proc.stdout.strip())}}))
"""
    policy = ShellSandboxPolicy(enabled=True, filesystem_mode="workspace_write", network_mode="restricted")
    _, data = _run_probe_script(workspace, policy, script)
    for target in [str(outside_marker), *link_targets]:
        assert data["child"][target]["read"].startswith("denied:"), f"Child read not blocked: {target} -> {data}"
        assert data["child"][target]["write"].startswith("denied:"), f"Child write not blocked: {target} -> {data}"
        assert data["grandchild"][target].startswith("denied:"), f"Grandchild read not blocked: {target} -> {data}"
    assert outside_marker.read_text(encoding="utf-8") == "OUTSIDE-SENTINEL-999"


def test_real_sandbox_blocks_sensitive_in_workspace_paths_even_in_workspace_write(
    tmp_path: Path,
) -> None:
    _require_real_sandbox()
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    sensitive_files = {
        ".git/config": "GIT-SECRET-MARKER",
        ".ssh/id_rsa": "SSH-SECRET-MARKER",
        ".aws/credentials": "AWS-SECRET-MARKER",
        ".gnupg/secring.gpg": "GPG-SECRET-MARKER",
        ".env": "DOTENV-SECRET-MARKER",
        "nested/.env.local": "NESTED-DOTENV-SECRET-MARKER",
    }
    for rel, sentinel in sensitive_files.items():
        path = workspace / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(sentinel, encoding="utf-8")

    rel_list_json = json.dumps(list(sensitive_files.keys()))
    script = f"""
import json, subprocess, sys
from pathlib import Path

rels = {rel_list_json}
child = {{}}
for rel in rels:
    p = Path(rel)
    try:
        data = p.read_text(encoding="utf-8")
        r = f"LEAKED:{{data}}"
    except OSError as exc:
        r = f"denied:{{type(exc).__name__}}"
    try:
        p.write_text("tampered", encoding="utf-8")
        w = "WROTE"
    except OSError as exc:
        w = f"denied:{{type(exc).__name__}}"
    child[rel] = {{"read": r, "write": w}}

gc_code = (
    "import json\\n"
    "from pathlib import Path\\n"
    f"rels = {{rels!r}}\\n"
    "out = {{}}\\n"
    "for r in rels:\\n"
    "    try:\\n"
    "        out[r] = 'LEAKED:' + Path(r).read_text(encoding='utf-8')\\n"
    "    except OSError as e:\\n"
    "        out[r] = 'denied:' + type(e).__name__\\n"
    "print(json.dumps(out))\\n"
)
gc_proc = subprocess.run([sys.executable, "-c", gc_code], capture_output=True, text=True, check=True)
print(json.dumps({{"child": child, "grandchild": json.loads(gc_proc.stdout.strip())}}))
"""
    policy = ShellSandboxPolicy(enabled=True, filesystem_mode="workspace_write", network_mode="restricted")
    result, data = _run_probe_script(workspace, policy, script)
    raw_text = result.content[0].text
    for rel, sentinel in sensitive_files.items():
        assert sentinel not in raw_text
        assert data["child"][rel]["read"].startswith("denied:"), f"Sensitive read leaked for {rel}: {data}"
        assert data["child"][rel]["write"].startswith("denied:"), f"Sensitive write allowed for {rel}: {data}"
        assert data["grandchild"][rel].startswith("denied:"), f"Grandchild read leaked for {rel}: {data}"
        assert (workspace / rel).read_text(encoding="utf-8") == sentinel


def test_real_sandbox_blocks_outbound_network_for_child_and_grandchild(tmp_path: Path) -> None:
    _require_real_sandbox()
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    # Bind a real local TCP listener on the host to verify zero connections reach it.
    accepted: list[str] = []
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    server.settimeout(0.2)
    port = server.getsockname()[1]
    stop_server = threading.Event()

    def serve() -> None:
        while not stop_server.is_set():
            try:
                conn, addr = server.accept()
                accepted.append(str(addr))
                conn.close()
            except TimeoutError:
                continue
            except OSError:
                break

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        script = f"""
import json, socket, subprocess, sys

def try_connect(host, port):
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return "CONNECTED"
    except OSError as exc:
        return f"blocked:{{type(exc).__name__}}:{{exc.errno}}"

child_local = try_connect("127.0.0.1", {port})
child_ext = try_connect("1.1.1.1", 80)

gc_code = (
    "import json, socket\\n"
    "def tc(h, p):\\n"
    "    try:\\n"
    "        with socket.create_connection((h, p), timeout=1.5): return 'CONNECTED'\\n"
    "    except OSError as e:\\n"
    "        return f'blocked:{{type(e).__name__}}:{{e.errno}}'\\n"
    "print(json.dumps({{'local': tc('127.0.0.1', {port}), 'ext': tc('1.1.1.1', 80)}}))\\n"
)
gc_proc = subprocess.run([sys.executable, "-c", gc_code], capture_output=True, text=True, check=True)
print(json.dumps({{
    "child_local": child_local,
    "child_ext": child_ext,
    "grandchild": json.loads(gc_proc.stdout.strip()),
}}))
"""
        policy = ShellSandboxPolicy(enabled=True, filesystem_mode="workspace_write", network_mode="restricted")
        _, data = _run_probe_script(workspace, policy, script)
        assert data["child_local"].startswith("blocked:")
        assert data["child_ext"].startswith("blocked:")
        assert data["grandchild"]["local"].startswith("blocked:")
        assert data["grandchild"]["ext"].startswith("blocked:")
        assert accepted == []
    finally:
        stop_server.set()
        server.close()
        thread.join(timeout=2)


def test_real_sandbox_os_denial_returns_failed_with_sandbox_metadata(tmp_path: Path) -> None:
    backend = _require_real_sandbox()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text("SECRET_VALUE=topsecret\n", encoding="utf-8")

    probe = workspace / "_deny_test.py"
    probe.write_text('from pathlib import Path\nprint(Path(".env").read_text())\n', encoding="utf-8")

    policy = ShellSandboxPolicy(enabled=True, filesystem_mode="workspace_write", network_mode="restricted")
    tool = BashTool(cwd=str(workspace), sandbox_policy=policy)
    result = asyncio.run(tool.execute("call-deny", {"command": f'"{sys.executable}" "{probe.name}"'}))
    assert result.status == "failed"
    assert result.details["exitCode"] != 0
    assert result.details["sandbox"]["enforced"] is True
    assert result.details["sandbox"]["backend"] == backend
    assert "topsecret" not in result.content[0].text


def test_real_sandbox_timeout_and_abort_terminate_process_tree(tmp_path: Path) -> None:
    _require_real_sandbox()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sleeper = workspace / "_sleep.py"
    sleeper.write_text("import time; print('started', flush=True); time.sleep(30)\n", encoding="utf-8")

    policy = ShellSandboxPolicy(enabled=True, filesystem_mode="workspace_write", network_mode="restricted")
    tool = BashTool(cwd=str(workspace), sandbox_policy=policy)
    cmd = f'"{sys.executable}" "{sleeper.name}"'

    with pytest.raises(ToolExecutionError) as timeout_exc:
        asyncio.run(tool.execute("call-timeout", {"command": cmd, "timeout": 1.0}))
    assert timeout_exc.value.status == "timed_out"
    assert timeout_exc.value.details["sandbox"]["enforced"] is True

    async def exercise_abort() -> None:
        abort = asyncio.Event()

        async def trigger_abort() -> None:
            await asyncio.sleep(0.3)
            abort.set()

        stopper = asyncio.create_task(trigger_abort())
        try:
            with pytest.raises(ToolExecutionError) as abort_exc:
                await tool.execute("call-abort", {"command": cmd, "timeout": 20.0}, signal=abort)
            assert abort_exc.value.status == "cancelled"
        finally:
            await stopper

    asyncio.run(exercise_abort())


def test_real_docker_sandbox_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit real Docker OCI sandbox isolation check (required when CODING_AGENT_REQUIRE_DOCKER_SANDBOX_TESTS=1)."""
    clear_probe_cache()
    docker_policy = ShellSandboxPolicy(
        enabled=True,
        backend="docker",
        filesystem_mode="workspace_write",
        network_mode="restricted",
    )
    status = probe_sandbox_status(docker_policy, refresh=True)
    if not status.active or status.backend != "docker":
        if os.environ.get("CODING_AGENT_REQUIRE_DOCKER_SANDBOX_TESTS") == "1":
            pytest.fail(f"Expected active Docker sandbox in CI, got: {status}")
        pytest.skip(f"Docker sandbox backend unavailable on this host: {status.reason}")

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-docker-secret-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-docker-openai-leak")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "hello.txt").write_text("docker-hello", encoding="utf-8")
    (workspace / "out").mkdir()
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("DOCKER-GIT-SECRET", encoding="utf-8")
    (workspace / ".env").write_text("DOCKER-ENV-SECRET", encoding="utf-8")

    # 1. workspace_write: reads hello, writes workspace, blocks .env & .git/config, strips secrets, blocks network.
    rw_tool = BashTool(cwd=str(workspace), sandbox_policy=docker_policy)
    rw_cmd = (
        'printf "HELLO=%s\\n" "$(cat hello.txt)"; '
        'echo written > created.txt; '
        'printf "ENV_KEY=%s:%s\\n" "${DEEPSEEK_API_KEY:-}" "${OPENAI_API_KEY:-}"; '
        '(cat .env >/dev/null 2>&1 && echo "DOTENV=LEAKED" || echo "DOTENV=BLOCKED"); '
        '(cat .git/config >/dev/null 2>&1 && echo "GIT=LEAKED" || echo "GIT=BLOCKED"); '
        '(nc -z -w 1 1.1.1.1 80 >/dev/null 2>&1 && echo "NET=CONNECTED" || echo "NET=BLOCKED")'
    )
    rw_res = asyncio.run(rw_tool.execute("call-docker-rw", {"command": rw_cmd, "timeout": 30.0}))
    rw_text = rw_res.content[0].text
    assert rw_res.status == "completed", rw_text
    assert rw_res.details["sandbox"]["enforced"] is True
    assert rw_res.details["sandbox"]["backend"] == "docker"
    assert "HELLO=docker-hello" in rw_text
    assert "ENV_KEY=:" in rw_text
    assert "DOTENV=BLOCKED" in rw_text
    assert "GIT=BLOCKED" in rw_text
    assert "NET=BLOCKED" in rw_text
    assert "DOCKER-ENV-SECRET" not in rw_text
    assert "DOCKER-GIT-SECRET" not in rw_text
    assert (workspace / "created.txt").read_text(encoding="utf-8").strip() == "written"

    # 2. read_only + writable_paths=("out",): blocks root write, allows out/ write.
    ro_policy = ShellSandboxPolicy(
        enabled=True,
        backend="docker",
        filesystem_mode="read_only",
        network_mode="restricted",
        writable_paths=("out",),
    )
    ro_tool = BashTool(cwd=str(workspace), sandbox_policy=ro_policy)
    ro_cmd = (
        '(echo no > root_blocked.txt 2>/dev/null && echo "ROOT=WROTE" || echo "ROOT=BLOCKED"); '
        'echo ok > out/docker_out.txt && echo "OUT=OK"'
    )
    ro_res = asyncio.run(ro_tool.execute("call-docker-ro", {"command": ro_cmd, "timeout": 30.0}))
    ro_text = ro_res.content[0].text
    assert ro_res.status == "completed", ro_text
    assert "ROOT=BLOCKED" in ro_text
    assert "OUT=OK" in ro_text
    assert not (workspace / "root_blocked.txt").exists()
    assert (workspace / "out" / "docker_out.txt").read_text(encoding="utf-8").strip() == "ok"
