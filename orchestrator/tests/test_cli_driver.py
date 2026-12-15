import asyncio
import os
import time

import pytest

from voice_os.drivers.cli_driver import CLIDriver, sandbox_available


async def test_runs_without_shell_and_with_minimal_env(workspace):
    d = CLIDriver(sandbox=False)
    os.environ["VOICEOS_SECRET_TEST"] = "leak"
    try:
        r = await d.run(["/usr/bin/env"], cwd=workspace)
    finally:
        del os.environ["VOICEOS_SECRET_TEST"]
    assert r.ok and "VOICEOS_SECRET_TEST" not in r.stdout and "PATH=" in r.stdout


async def test_no_shell_metacharacters_interpreted(workspace):
    d = CLIDriver(sandbox=False)
    r = await d.run(["/bin/echo", "a; touch pwned && echo b | cat"], cwd=workspace)
    assert r.stdout.strip() == "a; touch pwned && echo b | cat"
    assert not os.path.exists(os.path.join(workspace, "pwned"))


async def test_timeout_kills_process_group(workspace):
    d = CLIDriver(sandbox=False)
    t = time.perf_counter()
    r = await d.run(["/bin/sh", "-c", "sleep 30 & sleep 30"], cwd=workspace, timeout=0.5)
    assert r.timed_out and time.perf_counter() - t < 3


async def test_output_is_capped(workspace):
    d = CLIDriver(sandbox=False)
    r = await d.run(["/usr/bin/head", "-c", "500000", "/dev/zero"], cwd=workspace)
    assert len(r.stdout) <= 64 * 1024


async def test_missing_command(workspace):
    r = await CLIDriver(sandbox=False).run(["definitely-not-a-command-xyz"], cwd=workspace)
    assert r.returncode == 127


async def test_kill_all_terminates_running_children(workspace):
    d = CLIDriver(sandbox=False)
    task = asyncio.create_task(d.run(["/bin/sleep", "30"], cwd=workspace, timeout=60))
    await asyncio.sleep(0.3)
    n = await d.kill_all()
    r = await asyncio.wait_for(task, 3)
    assert n == 1 and r.killed


@pytest.mark.skipif(not sandbox_available(), reason="sandbox-exec not usable here")
async def test_sandbox_blocks_denied_path_even_if_policy_gate_were_bypassed(workspace):
    secret_dir = os.path.join(workspace, "fake-ssh")
    os.makedirs(secret_dir)
    open(os.path.join(secret_dir, "id_rsa"), "w").write("PRIVATE KEY")
    d = CLIDriver(deny_paths=[secret_dir], sandbox=True)
    r = await d.run(["/bin/cat", os.path.join(secret_dir, "id_rsa")], cwd=workspace)
    assert r.sandboxed and r.returncode != 0 and "PRIVATE KEY" not in r.stdout
    ok = await d.run(["/bin/echo", "fine"], cwd=workspace)
    assert ok.ok and ok.stdout.strip() == "fine"


@pytest.mark.skipif(not sandbox_available(), reason="sandbox-exec not usable here")
async def test_sandbox_blocks_network_by_default(workspace):
    d = CLIDriver(sandbox=True)
    r = await d.run(["/usr/bin/curl", "-s", "-m", "3", "https://example.com"], cwd=workspace, timeout=8)
    assert r.returncode != 0
