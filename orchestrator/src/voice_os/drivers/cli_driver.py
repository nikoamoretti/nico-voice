"""Sandboxed subprocess runner. Never uses a shell: argv only, minimal env, own process group, output caps,
hard timeout, and a macOS sandbox-exec profile that blocks denied paths and the network. A command that should be sandboxed and
cannot be is refused, never run bare."""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import time
from dataclasses import dataclass, field

# The real developer tools come before /usr/bin: /usr/bin/git is only a launcher, and whenever its cache is stale it reads
# /System, which the sandbox denies ("unable to determine the version of the host OS").
SAFE_PATH = "/opt/homebrew/bin:/usr/local/bin:/Library/Developer/CommandLineTools/usr/bin:/usr/bin:/bin:/usr/sbin:/sbin"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
OUT_CAP = 64 * 1024
FLOOD_CAP = 16 * 1024 * 1024


@dataclass
class CLIResult:
    returncode: int
    stdout: str
    stderr: str
    ms: float
    timed_out: bool = False
    sandboxed: bool = False
    killed: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def as_dict(self) -> dict:
        return {"ok": self.ok, "returncode": self.returncode, "output": self.stdout, "stderr": self.stderr[:2000],
                "ms": self.ms, "timed_out": self.timed_out, "sandboxed": self.sandboxed}


def sandbox_available() -> bool:
    """For tests that need a working sandbox. The driver does not ask: a slow answer must not decide that it runs without one."""
    try:
        r = subprocess.run([SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"], capture_output=True, timeout=5)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def sbpl_profile(deny_paths: list[str], allow_network: bool) -> str:
    rules = ["(version 1)", "(allow default)"]
    for p in deny_paths:
        real = os.path.realpath(os.path.expanduser(p)).replace('"', "")
        rules.append(f'(deny file-read* file-write* (subpath "{real}"))')
    if not allow_network:
        rules.append("(deny network-outbound (remote ip))")
    return "\n".join(rules)


@dataclass
class CLIDriver:
    deny_paths: list[str] = field(default_factory=list)
    default_cwd: str = "~/.voice-os/workspace"
    sandbox: bool = True
    _live: set[asyncio.subprocess.Process] = field(default_factory=set)

    def env(self) -> dict[str, str]:
        return {"PATH": SAFE_PATH, "HOME": os.path.expanduser("~"), "LANG": "en_US.UTF-8", "TERM": "dumb",
                "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat"}

    async def run(self, argv: list[str], cwd: str | None = None, timeout: float = 15.0,
                  allow_network: bool = False, stdin: str | None = None) -> CLIResult:
        argv = [os.path.expanduser(a) if a.startswith("~") else a for a in argv]
        cwd = os.path.expanduser(cwd or self.default_cwd)
        os.makedirs(cwd, exist_ok=True)
        sandboxed = self.sandbox                                     # if sandbox-exec cannot start, neither does the command
        env = self.env()
        if sandboxed and argv == ["date", "+%H:%M"]:
            # /etc/localtime is denied. Pass only the current offset to the clock alias.
            # POSIX TZ signs are opposite to tm_gmtoff. Recompute for travel and DST.
            offset = time.localtime().tm_gmtoff
            hours, minutes = divmod(abs(offset) // 60, 60)
            env["TZ"] = f"UTC{'-' if offset >= 0 else '+'}{hours}:{minutes:02d}"
        full = [SANDBOX_EXEC, "-p", sbpl_profile(self.deny_paths, allow_network), *argv] if sandboxed else argv
        t0 = time.perf_counter()
        try:
            proc = await asyncio.create_subprocess_exec(
                *full, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
        except FileNotFoundError:
            if sandboxed:
                return CLIResult(126, "", f"not run: the macOS sandbox ({SANDBOX_EXEC}) is missing", (time.perf_counter() - t0) * 1000)
            return CLIResult(127, "", f"command not found: {argv[0]}", (time.perf_counter() - t0) * 1000, sandboxed=sandboxed)
        self._live.add(proc)
        timed_out = flooded = False

        async def drain(stream: asyncio.StreamReader | None) -> bytes:
            nonlocal flooded
            kept, total = bytearray(), 0
            while stream:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if len(kept) < OUT_CAP:
                    kept += chunk[: OUT_CAP - len(kept)]
                if total > FLOOD_CAP:
                    flooded = True
                    self._killpg(proc, signal.SIGKILL)
                    break
            return bytes(kept)

        async def feed() -> None:
            if stdin is not None and proc.stdin:
                proc.stdin.write(stdin.encode())
                await proc.stdin.drain()
                proc.stdin.close()

        try:
            out, err, _ = await asyncio.wait_for(asyncio.gather(drain(proc.stdout), drain(proc.stderr), feed()), timeout)
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            timed_out = True
            self._killpg(proc, signal.SIGKILL)
            out = err = b""
            await proc.wait()
        finally:
            if proc.returncode is None:                  # cancelled: it goes with the task, while we still know it
                self._killpg(proc, signal.SIGKILL)
            self._live.discard(proc)
            tr = getattr(proc, "_transport", None)       # release the pipe transport now, not at garbage collection
            if tr is not None:
                tr.close()
        rc = proc.returncode if proc.returncode is not None else -9
        return CLIResult(rc, out.decode(errors="replace"), err.decode(errors="replace"),
                         (time.perf_counter() - t0) * 1000, timed_out, sandboxed, killed=flooded or rc in (-9, -15))

    @staticmethod
    def _killpg(proc: asyncio.subprocess.Process, sig: int) -> None:
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    async def kill_all(self, grace: float = 0.3) -> int:
        """Kill-switch hook: SIGTERM every live process group, SIGKILL survivors."""
        procs = list(self._live)
        for p in procs:
            self._killpg(p, signal.SIGTERM)
        if procs:
            await asyncio.sleep(grace)
        for p in procs:
            if p.returncode is None:
                self._killpg(p, signal.SIGKILL)
        return len(procs)
