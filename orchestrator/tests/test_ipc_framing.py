"""How the real daemon cuts its socket into requests: one per line, however the bytes arrive, at a cost that grows with them.
Only system.ping (it ignores what it is given) on a private socket. Skipped when the daemon is not built.
VOICEOS_DAEMON_BIN runs the same checks against another build."""
import ctypes
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time

import pytest

pytestmark = pytest.mark.live
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BIN = os.environ.get("VOICEOS_DAEMON_BIN") or os.path.join(ROOT, "macos-daemon/.build/out/Products/Release/voiceos-daemon")
CAP = 1 << 20                                                              # UnixSocketServer.maxLine


@pytest.fixture(scope="module")
def daemon():
    if not os.path.exists(BIN):
        pytest.skip("daemon not built")
    d = tempfile.mkdtemp(prefix="vo-", dir="/tmp")
    path = os.path.join(d, "d.sock")
    p = subprocess.Popen([BIN], env={**os.environ, "VOICEOS_SOCKET": path, "VOICEOS_OFFLINE": "1"},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(80):
        if os.path.exists(path):
            break
        time.sleep(0.1)
    time.sleep(0.2)
    yield p, path
    p.terminate()
    p.wait(5)
    shutil.rmtree(d, ignore_errors=True)


class Line:
    def __init__(self, path):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(10)
        self.s.connect(path)
        self.f = self.s.makefile("rb")

    def send(self, data):
        self.s.sendall(data)

    def answer(self):
        return json.loads(self.f.readline())

    def pong(self, rid):
        a = self.answer()
        assert a["id"] == rid and a["result"]["pong"], a

    def close(self):
        self.f.close()
        self.s.close()


@pytest.fixture()
def line(daemon):
    c = Line(daemon[1])
    yield c
    c.close()


def ping(rid, pad="", end=b"\n"):
    return json.dumps({"jsonrpc": "2.0", "id": rid, "method": "system.ping", "params": {"pad": pad}}, ensure_ascii=False).encode() + end


def sized(rid, size):
    """A ping whose line, without its newline, is `size` bytes."""
    return ping(rid, "a" * (size - len(ping(rid)) + 1))


def test_a_request_cut_at_any_byte_is_one_request(line):
    whole = ping(1, "é€😀")                                                 # cuts inside characters of 2, 3 and 4 bytes too
    for cut in range(1, len(whole)):
        line.send(whole[:cut])
        time.sleep(0.002)                                                  # so that the daemon reads the two apart
        line.send(whole[cut:])
        line.pong(1)


def test_a_request_dribbled_byte_by_byte(line):
    for b in ping(2, "é€😀") * 2:
        line.send(bytes([b]))
        time.sleep(0.001)
    line.pong(2)
    line.pong(2)


def test_many_requests_in_one_write_are_answered_in_order_and_the_cut_one_waits(line):
    last = ping(200)
    line.send(b"".join(ping(i) for i in range(200)) + last[:20])
    for i in range(200):
        line.pong(i)
    line.s.settimeout(0.2)
    with pytest.raises(TimeoutError):
        line.s.recv(1)                                                     # nothing for the half line
    line.s.settimeout(10)
    line.send(last[20:])
    line.pong(200)


def test_empty_lines_are_nothing_and_a_return_before_the_newline_is_allowed(line):
    line.send(b"\n\n" + ping(1, end=b"\r\n") + b"\n" + ping(2))
    line.pong(1)
    line.pong(2)
    line.send(b"\r\n" + ping(3))                                           # a lone "\r" is not empty: it is not JSON
    assert line.answer()["error"]["code"] == -32700
    line.pong(3)


@pytest.mark.parametrize("size", [8191, 8192, 8193, 65536, 900_000, CAP])
def test_a_big_line_and_the_one_right_behind_it(line, size):
    line.send(sized(1, size) + ping(2))
    line.pong(1)
    line.pong(2)


def test_a_line_over_the_cap_ends_that_connection_and_no_other(daemon, line):
    other = Line(daemon[1])
    try:
        with pytest.raises(OSError):                                       # BrokenPipe or reset while still sending, or:
            line.send(sized(1, CAP + 200_000))
            if not line.f.readline():
                raise ConnectionResetError("closed")
        other.send(ping(5))
        other.pong(5)
    finally:
        other.close()


def test_leaving_in_the_middle_of_a_line(daemon, line):
    gone = Line(daemon[1])
    gone.send(ping(1) + ping(2)[:25])
    gone.pong(1)
    gone.close()
    line.send(ping(3))
    line.pong(3)
    assert daemon[0].poll() is None


def cpu_of(pid):
    """CPU time of a process, in the kernel's own ticks: only ratios of it are used here."""
    buf = (ctypes.c_uint64 * 32)()
    assert ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(pid, 0, buf) == 0
    return buf[2] + buf[3]                                                 # ri_user_time, ri_system_time, after 16 bytes of uuid


def test_the_cost_of_a_request_grows_with_its_size_not_its_square(daemon, line):
    """Four times the bytes: about four times the CPU. It was fifteen when every read searched the whole line again."""
    def cost(size):
        data = sized(1, size)
        before = cpu_of(daemon[0].pid)
        for _ in range(3):
            line.send(data)
            line.pong(1)
        return cpu_of(daemon[0].pid) - before

    small, big = [], []
    for _ in range(7):                                                     # alternating, and the least of each: load only adds
        small.append(cost(250_000))
        big.append(cost(1_000_000))
    assert min(big) < 8 * min(small), f"4x the bytes cost {min(big) / min(small):.1f}x the CPU"
