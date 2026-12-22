"""Pre-warmed LSP client (stdio JSON-RPC) with a ripgrep fallback.

`warm()` starts language servers in the background at launch so the first "go to definition" is a warm call,
not a cold start. If no server is installed, times out, or answers empty, symbol lookup falls back to ripgrep.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

DEFAULT_SERVERS: dict[str, list[str]] = {
    "python": ["pyright-langserver", "--stdio"],
    "typescript": ["typescript-language-server", "--stdio"],
    "swift": ["xcrun", "sourcekit-lsp"],
}
EXT_LANG = {".py": "python", ".ts": "typescript", ".tsx": "typescript", ".js": "typescript", ".swift": "swift"}
DEF_PATTERN = r"(def|class|func|struct|enum|protocol|actor|let|var|function|const|interface|type)\s+{sym}\b"


class LSPError(Exception):
    pass


class LSPClient:
    def __init__(self, cmd: list[str], root: str):
        self.cmd, self.root = cmd, root
        self.proc: asyncio.subprocess.Process | None = None
        self._id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self.ready = False

    async def start(self, timeout: float = 15.0) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            *self.cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)
        self._reader_task = asyncio.create_task(self._read())
        await self.request("initialize", {
            "processId": os.getpid(), "rootUri": Path(self.root).as_uri(),
            "capabilities": {"textDocument": {"definition": {}, "references": {}}, "workspace": {"symbol": {}}}}, timeout)
        await self.notify("initialized", {})
        self.ready = True

    async def _read(self) -> None:
        assert self.proc and self.proc.stdout
        out = self.proc.stdout
        try:
            while True:
                headers = b""
                while not headers.endswith(b"\r\n\r\n"):
                    ch = await out.read(1)
                    if not ch:
                        return
                    headers += ch
                m = re.search(rb"Content-Length:\s*(\d+)", headers, re.I)
                if not m:
                    continue
                body = await out.readexactly(int(m.group(1)))
                msg = json.loads(body)
                if "id" in msg and msg["id"] in self._pending and ("result" in msg or "error" in msg):
                    fut = self._pending.pop(msg["id"])
                    if not fut.done():
                        if "error" in msg:
                            fut.set_exception(LSPError(msg["error"].get("message", "lsp error")))
                        else:
                            fut.set_result(msg.get("result"))
        except (asyncio.IncompleteReadError, asyncio.CancelledError):
            pass
        finally:
            for f in self._pending.values():
                if not f.done():
                    f.set_exception(LSPError("language server exited"))

    async def _write(self, msg: dict[str, Any]) -> None:
        assert self.proc and self.proc.stdin
        data = json.dumps(msg).encode()
        self.proc.stdin.write(f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
        await self.proc.stdin.drain()

    async def request(self, method: str, params: Any, timeout: float = 5.0) -> Any:
        self._id += 1
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[self._id] = fut
        await self._write({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        return await asyncio.wait_for(fut, timeout)

    async def notify(self, method: str, params: Any) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def stop(self) -> None:
        if self.proc and self.proc.returncode is None:
            if self.ready:                      # one that never came up has nothing to say goodbye to
                try:
                    await asyncio.wait_for(self.request("shutdown", None, 2), 2)
                    await self.notify("exit", None)
                except Exception:  # noqa: BLE001
                    pass
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
            await self.proc.wait()
        if self._reader_task:
            self._reader_task.cancel()


class LSPDriver:
    def __init__(self, servers: dict[str, list[str]] | None = None, request_timeout: float = 2.0):
        self.servers = servers or DEFAULT_SERVERS
        self.clients: dict[str, LSPClient] = {}
        self.timeout = request_timeout
        self._warm_tasks: list[asyncio.Task[None]] = []

    def warm(self, root: str, languages: list[str] | None = None) -> None:
        """Fire-and-forget: start available servers in the background."""
        for lang in languages or list(self.servers):
            cmd = self.servers[lang]
            if shutil.which(cmd[0]) is None or lang in self.clients:
                continue
            self._warm_tasks.append(asyncio.create_task(self._start(lang, cmd, root)))

    async def _start(self, lang: str, cmd: list[str], root: str) -> None:
        c = LSPClient(cmd, root)
        try:
            await c.start()
            self.clients[lang] = c
        except asyncio.CancelledError:          # shutting down: it runs in its own process group, so nobody else will stop it
            await c.stop()
            raise
        except Exception:  # noqa: BLE001  fall back to ripgrep
            await c.stop()

    async def wait_warm(self) -> None:
        if self._warm_tasks:
            await asyncio.gather(*self._warm_tasks, return_exceptions=True)

    # -- queries --------------------------------------------------------------------------------
    async def definition(self, path: str, line: int, col: int) -> list[dict[str, Any]]:
        lang = EXT_LANG.get(Path(path).suffix)
        c = self.clients.get(lang or "")
        if not c or not c.ready:
            raise LSPError("no warm server")
        uri = Path(path).resolve().as_uri()
        await c.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": lang, "version": 1, "text": Path(path).read_text(errors="replace")}})
        res = await c.request("textDocument/definition", {"textDocument": {"uri": uri}, "position": {"line": line, "character": col}},
                              self.timeout)
        res = res if isinstance(res, list) else ([res] if res else [])
        return [{"uri": r.get("uri") or r.get("targetUri"), "range": r.get("range") or r.get("targetRange")} for r in res]

    async def find_symbol(self, symbol: str, root: str) -> dict[str, Any]:
        """workspace/symbol on any warm server, else ripgrep definition search, else ripgrep word search."""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", symbol):
            raise LSPError("symbol must be an identifier")
        for lang, c in self.clients.items():
            if c.ready:
                try:
                    res = await c.request("workspace/symbol", {"query": symbol}, self.timeout)
                    if res:
                        return {"ok": True, "source": f"lsp:{lang}", "results": [
                            {"name": r.get("name"), "uri": r.get("location", {}).get("uri"),
                             "range": r.get("location", {}).get("range")} for r in res[:20]]}
                except Exception:  # noqa: BLE001
                    continue
        return await self.ripgrep_symbol(symbol, root)

    async def ripgrep_symbol(self, symbol: str, root: str) -> dict[str, Any]:
        rg = shutil.which("rg")
        if not rg:
            raise LSPError("neither a language server nor ripgrep is available")
        for label, pattern in (("definition", DEF_PATTERN.format(sym=symbol)), ("word", rf"\b{symbol}\b")):
            proc = await asyncio.create_subprocess_exec(
                rg, "--no-heading", "-n", "--max-count", "5", "-e", pattern, "--", root,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 10)
            except asyncio.TimeoutError:
                raise LSPError("the search took too long") from None
            finally:
                if proc.returncode is None:
                    proc.kill()
            lines = out.decode(errors="replace").splitlines()[:20]
            if lines:
                return {"ok": True, "source": f"ripgrep:{label}", "results": lines}
        return {"ok": True, "source": "ripgrep", "results": []}

    async def run(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        root = os.path.expanduser(args.get("root") or args.get("path") or "~/.voice-os/workspace")
        if op in ("find_symbol", "workspace_symbol", "symbol"):
            return await self.find_symbol(args["symbol"], root)
        if op == "definition":
            return {"ok": True, "results": await self.definition(args["path"], int(args["line"]), int(args["col"]))}
        raise LSPError(f"unsupported lsp op {op}")

    async def close(self) -> None:
        for t in self._warm_tasks:
            t.cancel()
        await self.wait_warm()
        for c in self.clients.values():
            await c.stop()
        self.clients.clear()
