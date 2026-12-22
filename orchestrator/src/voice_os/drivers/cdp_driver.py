"""Extension-free Chrome DevTools Protocol driver on an isolated profile.

* Dedicated user-data-dir (~/.voice-os/chrome-profile): never the user's real profile or cookies.
* Transport is `--remote-debugging-pipe` (fds 3/4, NUL-delimited JSON): no TCP port is opened at all.
* Tabs are created with Target.createTarget(background=true) and driven through flattened sessions. We never
  call Target.activateTarget or Page.bringToFront, so the browser cannot steal focus.
* Verification uses in-page MutationObservers reported through Runtime.addBinding, not screenshots.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
from typing import Any, Protocol
from urllib.parse import urlparse

CHROME_CANDIDATES = [
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
]   # never the user's own Google Chrome: a hidden headless copy stops the real one from opening
MAX_TEXT = 20000


class CDPTransport(Protocol):
    async def send(self, msg: dict[str, Any]) -> None: ...
    async def recv(self) -> dict[str, Any] | None: ...
    async def close(self) -> None: ...


class PipeTransport:
    """Launches the browser with --remote-debugging-pipe and speaks NUL-framed JSON over fds 3 and 4."""

    def __init__(self, binary: str, profile_dir: str, headless: bool = True):
        self.binary, self.profile_dir, self.headless = binary, os.path.expanduser(profile_dir), headless
        self.proc: asyncio.subprocess.Process | None = None
        self._w: int | None = None
        self._reader: asyncio.StreamReader | None = None
        self._buf = b""

    async def start(self) -> None:
        os.makedirs(self.profile_dir, mode=0o700, exist_ok=True)
        r_cmd, w_cmd = os.pipe()    # we write w_cmd, browser reads fd 3
        r_resp, w_resp = os.pipe()  # browser writes fd 4, we read r_resp

        def child_setup() -> None:
            os.dup2(r_cmd, 3)
            os.dup2(w_resp, 4)

        flags = [f"--user-data-dir={self.profile_dir}", "--remote-debugging-pipe", "--no-first-run",
                 "--no-default-browser-check", "--disable-sync", "--disable-background-networking",
                 "--password-store=basic", "--disable-extensions", "about:blank"]
        if self.headless:
            flags.insert(0, "--headless=new")
        self.proc = await asyncio.create_subprocess_exec(
            self.binary, *flags, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL, pass_fds=(r_cmd, w_resp), preexec_fn=child_setup, start_new_session=True)
        os.close(r_cmd)
        os.close(w_resp)
        self._w = w_cmd
        loop = asyncio.get_running_loop()
        self._reader = asyncio.StreamReader()
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(self._reader), os.fdopen(r_resp, "rb", 0))

    async def send(self, msg: dict[str, Any]) -> None:
        assert self._w is not None
        os.write(self._w, json.dumps(msg).encode() + b"\0")

    async def recv(self) -> dict[str, Any] | None:
        assert self._reader
        while b"\0" not in self._buf:
            chunk = await self._reader.read(65536)
            if not chunk:
                return None
            self._buf += chunk
        raw, _, self._buf = self._buf.partition(b"\0")
        return json.loads(raw)

    async def close(self) -> None:
        if self._w is not None:
            try:
                os.close(self._w)
            except OSError:
                pass
            self._w = None
        if self.proc and self.proc.returncode is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except asyncio.TimeoutError:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


class CDPError(Exception):
    pass


class CDPClient:
    def __init__(self, transport: CDPTransport):
        self.t = transport
        self._id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._events: list[tuple[str, asyncio.Queue[dict[str, Any]]]] = []
        self._task: asyncio.Task[None] | None = None
        self.dead = False                       # the browser went away: nothing sent now would ever be answered

    def start(self) -> None:
        self._task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        try:
            await self._read()
        finally:
            self.dead = True
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(CDPError("browser closed"))

    async def _read(self) -> None:
        while True:
            msg = await self.t.recv()
            if msg is None:
                return
            if "id" in msg and msg["id"] in self._pending:
                fut = self._pending.pop(msg["id"])
                if not fut.done():
                    if "error" in msg:
                        fut.set_exception(CDPError(msg["error"].get("message", str(msg["error"]))))
                    else:
                        fut.set_result(msg.get("result", {}))
            elif "method" in msg:
                for name, q in self._events:
                    if name == msg["method"]:
                        q.put_nowait(msg.get("params", {}))

    async def call(self, method: str, params: dict[str, Any] | None = None, session: str | None = None,
                   timeout: float = 10.0) -> dict[str, Any]:
        if self.dead:
            raise CDPError("browser closed")
        self._id += 1
        mid = self._id
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        msg: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        try:
            await self.t.send(msg)
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(mid, None)

    def unlisten(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._events = [(name, x) for name, x in self._events if x is not q]

    def listen(self, method: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._events.append((method, q))
        return q

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
        await self.t.close()


class CDPDriver:
    def __init__(self, transport_factory: Any = None, profile_dir: str = "~/.voice-os/chrome-profile",
                 binary: str | None = None, headless: bool = True):
        self.profile_dir = os.path.expanduser(profile_dir)
        self.binary = binary
        self.headless = headless
        self._factory = transport_factory
        self.client: CDPClient | None = None
        self.sessions: dict[str, str] = {}  # target id -> session id
        self.current: str | None = None

    @staticmethod
    def find_browser() -> str | None:
        for c in CHROME_CANDIDATES:
            if os.path.exists(c):
                return c
        return shutil.which("chromium") or shutil.which("chrome")

    async def ensure_browser(self) -> dict[str, Any]:
        if self.client and self.client.dead:
            await self.close()                  # start a new browser; the old one's tabs went with it
        if self.client:
            return {"ok": True, "already": True}
        if self._factory:
            transport = await self._factory()
        else:
            binary = self.binary or self.find_browser()
            if not binary:
                raise CDPError("no Chromium/Chrome binary found")
            transport = PipeTransport(binary, self.profile_dir, self.headless)
            await transport.start()
        self.client = CDPClient(transport)
        self.client.start()
        return {"ok": True, "profile": self.profile_dir, "headless": self.headless}

    async def _cdp(self) -> CDPClient:
        await self.ensure_browser()
        assert self.client
        return self.client

    async def new_tab(self, url: str = "about:blank") -> dict[str, Any]:
        self._check_url(url)
        c = await self._cdp()
        tgt = await c.call("Target.createTarget", {"url": url, "background": True})  # background: no focus theft
        tid = tgt["targetId"]
        att = await c.call("Target.attachToTarget", {"targetId": tid, "flatten": True})
        self.sessions[tid] = att["sessionId"]
        self.current = tid
        return {"ok": True, "target": tid}

    async def _session(self) -> tuple[CDPClient, str]:
        c = await self._cdp()
        if not self.current:
            await self.new_tab()
        assert self.current
        return c, self.sessions[self.current]

    @staticmethod
    def _check_url(url: str) -> None:
        if url == "about:blank":
            return
        if urlparse(url).scheme not in ("http", "https"):
            raise CDPError(f"refusing non-http(s) URL scheme in {url[:40]!r}")

    async def evaluate(self, expression: str) -> Any:
        c, s = await self._session()
        r = await c.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True}, session=s)
        if "exceptionDetails" in r:
            raise CDPError(r["exceptionDetails"].get("text", "script error"))
        return r.get("result", {}).get("value")

    async def navigate(self, url: str) -> dict[str, Any]:
        self._check_url(url)
        c, s = await self._session()
        r = await c.call("Page.navigate", {"url": url}, session=s)
        return {"ok": "errorText" not in r, "frame": r.get("frameId"), "error": r.get("errorText")}

    async def get_title(self) -> dict[str, Any]:
        return {"ok": True, "output": str(await self.evaluate("document.title"))[:500], "tainted": True}

    async def get_url(self) -> dict[str, Any]:
        return {"ok": True, "output": str(await self.evaluate("location.href"))[:2000], "tainted": True}

    async def get_text(self, selector: str | None = None) -> dict[str, Any]:
        sel = json.dumps(selector) if selector else "null"
        txt = await self.evaluate(f"(function(s){{var e=s?document.querySelector(s):document.body;return e?e.innerText:'';}})({sel})")
        return {"ok": True, "output": str(txt or "")[:MAX_TEXT], "tainted": True}

    async def click(self, selector: str) -> dict[str, Any]:
        ok = await self.evaluate(f"(function(s){{var e=document.querySelector(s);if(!e)return false;e.click();return true;}})({json.dumps(selector)})")
        return {"ok": bool(ok)}

    async def type_text(self, selector: str, text: str) -> dict[str, Any]:
        ok = await self.evaluate(
            "(function(s,t){var e=document.querySelector(s);if(!e)return false;e.focus&&e.focus();e.value=t;"
            "e.dispatchEvent(new Event('input',{bubbles:true}));return true;})(" + json.dumps(selector) + "," + json.dumps(text) + ")")
        return {"ok": bool(ok)}

    async def close_tab(self) -> dict[str, Any]:
        c = await self._cdp()
        if not self.current:
            return {"ok": True, "output": "no tab"}
        await c.call("Target.closeTarget", {"targetId": self.current})
        self.sessions.pop(self.current, None)
        self.current = next(iter(self.sessions), None)
        return {"ok": True}

    async def reload(self) -> dict[str, Any]:
        c, s = await self._session()
        await c.call("Page.reload", {}, session=s)
        return {"ok": True}

    async def wait_for_mutation(self, selector: str = "body", timeout: float = 3.0) -> dict[str, Any]:
        """Event-driven verification: resolves when the DOM under `selector` changes (no polling, no screenshot)."""
        c, s = await self._session()
        await c.call("Runtime.addBinding", {"name": "voiceosMutated"}, session=s)
        q = c.listen("Runtime.bindingCalled")
        await self.evaluate(
            "(function(s){var t=document.querySelector(s)||document.body;var o=new MutationObserver(function(){"
            "window.voiceosMutated('1');o.disconnect();});o.observe(t,{subtree:true,childList:true,attributes:true,characterData:true});})("
            + json.dumps(selector) + ")")
        try:
            await asyncio.wait_for(q.get(), timeout)
            return {"ok": True, "mutated": True}
        except asyncio.TimeoutError:
            return {"ok": True, "mutated": False}
        finally:
            c.unlisten(q)

    async def run(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        match op:
            case "ensure_browser": return await self.ensure_browser()
            case "new_tab": return await self.new_tab(args.get("url", "about:blank"))
            case "navigate" | "goto": return await self.navigate(args["url"])
            case "get_title": return await self.get_title()
            case "get_url": return await self.get_url()
            case "get_text" | "get_html" | "read_dom" | "query": return await self.get_text(args.get("selector"))
            case "click": return await self.click(args["selector"])
            case "type" | "fill": return await self.type_text(args["selector"], args.get("text", ""))
            case "close_tab": return await self.close_tab()
            case "reload": return await self.reload()
            case "wait_for_mutation": return await self.wait_for_mutation(args.get("selector", "body"), float(args.get("timeout", 3)))
            case "eval" | "evaluate" | "run_js":
                return {"ok": True, "output": str(await self.evaluate(args.get("expression") or args.get("script") or ""))[:MAX_TEXT], "tainted": True}
            case _: raise CDPError(f"unsupported cdp op {op}")

    async def close(self) -> None:
        if self.client:
            await self.client.close()
            self.client = None
        self.sessions.clear()
        self.current = None
