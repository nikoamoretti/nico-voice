"""Async client for the macos-daemon Unix socket (newline-delimited JSON-RPC 2.0).

Refuses to talk to a socket that is not owner-only and owned by the current user.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import stat
import sys
import time
from typing import Any, Awaitable, Callable

Handler = Callable[[dict[str, Any]], Awaitable[None] | None]


class IPCError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


class InsecureSocket(Exception):
    pass


def check_socket_security(path: str) -> None:
    st = os.stat(path)
    if not stat.S_ISSOCK(st.st_mode):
        raise InsecureSocket(f"{path} is not a socket")
    if st.st_uid != os.getuid():
        raise InsecureSocket(f"{path} is owned by uid {st.st_uid}, not {os.getuid()}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise InsecureSocket(f"{path} mode is {oct(stat.S_IMODE(st.st_mode))}, expected 0600")


class DaemonClient:
    def __init__(self, path: str):
        self.path = path
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._handlers: dict[str, list[Handler]] = {}
        self._read_task: asyncio.Task[None] | None = None
        self._latest: dict[str, Any] | None = None
        self.latest_fresh = True          # whether `_latest` was read for a caller about to act
        self._latest_ts = 0.0
        self.connected = False
        self.lost = asyncio.Event()             # the daemon hung up, or we did
        self._running: set[asyncio.Task[Any]] = set()    # handlers still at work: the loop itself only keeps weak references

    async def connect(self, retries: int = 20, delay: float = 0.25) -> None:
        last: Exception | None = None
        for _ in range(retries):
            try:
                check_socket_security(self.path)
                self._reader, self._writer = await asyncio.open_unix_connection(self.path, limit=4 * 1024 * 1024)
                self.connected = True
                self.lost.clear()
                self._read_task = asyncio.create_task(self._read_loop())
                return
            except InsecureSocket:
                raise
            except (FileNotFoundError, ConnectionRefusedError) as e:
                last = e
                await asyncio.sleep(delay)
        raise ConnectionError(f"cannot reach daemon at {self.path}: {last}")

    async def close(self) -> None:
        self.connected = False
        if self._read_task:
            self._read_task.cancel()
        if self._writer:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError("closed"))
        self._pending.clear()

    async def _read_loop(self) -> None:
        assert self._reader
        try:
            while True:
                line = await self._reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "id" in msg and msg["id"] in self._pending:
                    fut = self._pending.pop(msg["id"])
                    if fut.done():
                        continue
                    if "error" in msg:
                        fut.set_exception(IPCError(msg["error"].get("code", -1), msg["error"].get("message", "")))
                    else:
                        fut.set_result(msg.get("result"))
                elif "method" in msg:
                    for h in self._handlers.get(msg["method"], []):
                        self._notify(msg["method"], h, msg.get("params", {}))
        except (asyncio.CancelledError, ConnectionError):
            pass
        finally:
            self.connected = False
            self.lost.set()
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("daemon connection lost"))

    def _notify(self, method: str, handler: Handler, params: dict[str, Any]) -> None:
        """One listener's mistake is reported, and is neither the connection's problem nor the next listener's."""
        try:
            res = handler(params)
        except Exception as e:  # noqa: BLE001
            print(f"{method} handler failed: {type(e).__name__}", file=sys.stderr, flush=True)
            return
        if asyncio.iscoroutine(res):
            t = asyncio.create_task(res)
            self._running.add(t)
            t.add_done_callback(self._running.discard)

    async def call(self, method: str, timeout: float = 10.0, **params: Any) -> Any:
        if not self._writer or not self.connected:
            raise ConnectionError("not connected to the daemon")
        rid = next(self._ids)
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            self._writer.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n").encode())
            await self._writer.drain()
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)

    def on(self, topic: str, handler: Handler) -> None:
        self._handlers.setdefault(topic, []).append(handler)

    async def subscribe(self, topics: list[str]) -> None:
        await self.call("events.subscribe", topics=topics)

    async def snapshot(self, include_tree: bool = True, fresh: bool = False) -> dict[str, Any]:
        """`fresh`: read the controls now. Scrolling moves them without the daemon being told."""
        snap = await self.call("world.get_snapshot", include_tree=include_tree, fresh=fresh)
        self._latest, self._latest_ts, self.latest_fresh = snap, time.monotonic(), fresh
        return snap

    def forget_snapshot(self) -> None:
        """The screen has changed: what was read before says nothing about now."""
        self._latest = None

    def cached_snapshot(self, max_age: float = 0.5) -> dict[str, Any] | None:
        if self._latest and time.monotonic() - self._latest_ts <= max_age:
            return self._latest
        return None

    # Convenience wrappers ---------------------------------------------------
    async def hud(self, title: str, detail: str = "", style: str = "info", auto_hide_s: float | None = None,
                  badge: str | None = None) -> None:
        params: dict[str, Any] = {"title": title, "detail": detail, "style": style}
        if badge is not None:
            params["badge"] = badge
        if auto_hide_s is not None:
            params["auto_hide_s"] = auto_hide_s
        await self.call("hud.update", **params)

    async def earcon(self, name: str) -> None:
        await self.call("earcon.play", name=name)

    async def abort(self, reason: str = "orchestrator") -> Any:
        return await self.call("system.abort", reason=reason)
