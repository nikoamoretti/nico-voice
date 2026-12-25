import asyncio
import os
import time

import pytest

from voice_os.drivers import cli_driver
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


def fake_sandbox(tmp_path, script):
    exe = tmp_path / "sandbox-exec"
    exe.write_text("#!/bin/sh\n" + script)
    exe.chmod(0o755)
    return str(exe)


async def test_a_mac_too_busy_to_answer_never_loses_the_sandbox(workspace, tmp_path, monkeypatch):
    """Whatever goes wrong in starting processes, a command that should be sandboxed goes through sandbox-exec or not at all."""
    monkeypatch.setattr(cli_driver, "SANDBOX_EXEC", fake_sandbox(tmp_path, 'echo "through the sandbox"\n'))

    def busy(*a, **k):
        raise cli_driver.subprocess.TimeoutExpired("sandbox-exec", 5)

    monkeypatch.setattr(cli_driver.subprocess, "run", busy)
    d = CLIDriver(sandbox=True)
    for _ in range(2):
        r = await d.run(["/bin/echo", "bare"], cwd=workspace)
        assert r.sandboxed and r.stdout.strip() == "through the sandbox"


async def test_without_sandbox_exec_the_command_is_refused(workspace, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_driver, "SANDBOX_EXEC", str(tmp_path / "gone"))
    mark = os.path.join(workspace, "ran")
    r = await CLIDriver(sandbox=True).run(["/usr/bin/touch", mark], cwd=workspace)
    assert not r.ok and not r.sandboxed and "sandbox" in r.stderr
    assert not os.path.exists(mark)


async def test_a_sandbox_that_will_not_start_does_not_run_the_command(workspace, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_driver, "SANDBOX_EXEC", fake_sandbox(tmp_path, "echo 'sandbox_apply: denied' >&2; exit 71\n"))
    mark = os.path.join(workspace, "ran")
    r = await CLIDriver(sandbox=True).run(["/usr/bin/touch", mark], cwd=workspace)
    assert not r.ok and "sandbox" in r.stderr and not os.path.exists(mark)


async def test_running_without_a_sandbox_stays_an_explicit_choice(workspace, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_driver, "SANDBOX_EXEC", str(tmp_path / "gone"))
    r = await CLIDriver(sandbox=False).run(["/bin/echo", "fine"], cwd=workspace)
    assert r.ok and not r.sandboxed and r.stdout.strip() == "fine"


@pytest.mark.skipif(not sandbox_available(), reason="sandbox-exec not usable here")
@pytest.mark.parametrize("zone", ["UTC-5:45", "UTC+3:30"])
async def test_time_alias_keeps_local_clock_without_access_to_etc(workspace, monkeypatch, zone):
    try:
        with monkeypatch.context() as m:
            m.setenv("TZ", zone)
            time.tzset()
            before = time.strftime("%H:%M")
            result = await CLIDriver(deny_paths=["/etc"]).run(["date", "+%H:%M"], cwd=workspace)
            assert result.ok and result.sandboxed
            assert result.stdout.strip() in {before, time.strftime("%H:%M")}
    finally:
        time.tzset()
