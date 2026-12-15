import asyncio
import os
import sys

import pytest

from voice_os.drivers.cdp_driver import CDPDriver, CDPError
from voice_os.drivers.lsp_driver import LSPDriver

HERE = os.path.dirname(__file__)


class FakeBrowser:
    """In-memory CDP peer. Records every method so tests can assert what was (not) called."""
    def __init__(self):
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.calls: list[tuple[str, dict]] = []
        self.eval_values: dict[str, object] = {}

    async def send(self, msg):
        self.calls.append((msg["method"], msg.get("params", {})))
        m, p = msg["method"], msg.get("params", {})
        res: dict = {}
        if m == "Target.createTarget": res = {"targetId": "T1"}
        elif m == "Target.attachToTarget": res = {"sessionId": "S1"}
        elif m == "Page.navigate": res = {"frameId": "F1"}
        elif m == "Runtime.evaluate":
            expr = p["expression"]
            val = next((v for k, v in self.eval_values.items() if k in expr), "ok")
            res = {"result": {"type": "string", "value": val}}
        out = {"id": msg["id"], "result": res}
        if msg.get("sessionId"): out["sessionId"] = msg["sessionId"]
        await self.inbox.put(out)
        if m == "Runtime.evaluate" and "MutationObserver" in p["expression"]:
            await self.inbox.put({"method": "Runtime.bindingCalled", "params": {"name": "voiceosMutated", "payload": "1"}})

    async def recv(self):
        return await self.inbox.get()

    async def close(self): pass


async def make_driver():
    fb = FakeBrowser()
    async def factory(): return fb
    return CDPDriver(transport_factory=factory), fb


async def test_new_tab_is_background_and_never_activates():
    d, fb = await make_driver()
    await d.run("new_tab", {"url": "https://github.com"})
    await d.run("navigate", {"url": "https://github.com/x"})
    await d.run("get_title", {})
    methods = [m for m, _ in fb.calls]
    create = next(p for m, p in fb.calls if m == "Target.createTarget")
    assert create["background"] is True
    assert "Target.activateTarget" not in methods and "Page.bringToFront" not in methods
    assert next(p for m, p in fb.calls if m == "Target.attachToTarget")["flatten"] is True


async def test_refuses_non_http_schemes():
    d, _ = await make_driver()
    for url in ("file:///etc/passwd", "javascript:alert(1)", "data:text/html,hi", "chrome://settings"):
        with pytest.raises(CDPError):
            await d.run("navigate", {"url": url})


async def test_get_text_is_flagged_tainted_and_capped():
    d, fb = await make_driver()
    fb.eval_values["innerText"] = "x" * 50000
    r = await d.run("get_text", {})
    assert r["tainted"] and len(r["output"]) <= 20000


async def test_mutation_observer_event_verification():
    d, _ = await make_driver()
    r = await d.run("wait_for_mutation", {"selector": "#status", "timeout": 1})
    assert r["mutated"] is True


async def test_isolated_profile_default_path():
    d = CDPDriver()
    assert d.profile_dir.endswith("/.voice-os/chrome-profile")
    assert "Google/Chrome" not in d.profile_dir


# ---- LSP ----------------------------------------------------------------------------------------
async def test_lsp_warm_server_answers_symbol_queries(tmp_path):
    drv = LSPDriver(servers={"python": [sys.executable, os.path.join(HERE, "fake_lsp_server.py")]})
    import shutil
    orig = shutil.which
    shutil.which = lambda c, *a, **k: sys.executable if c == sys.executable else orig(c, *a, **k)
    try:
        drv.warm(str(tmp_path))
        await drv.wait_warm()
    finally:
        shutil.which = orig
    assert drv.clients["python"].ready
    r = await drv.find_symbol("my_func", str(tmp_path))
    assert r["source"] == "lsp:python" and r["results"][0]["name"] == "my_func"
    await drv.close()


async def test_ripgrep_fallback_when_no_server(tmp_path):
    (tmp_path / "a.py").write_text("def special_helper(x):\n    return x\n\nprint(special_helper(1))\n")
    drv = LSPDriver(servers={})
    r = await drv.find_symbol("special_helper", str(tmp_path))
    assert r["source"] == "ripgrep:definition" and "def special_helper" in r["results"][0]


async def test_fallback_when_server_returns_nothing(tmp_path):
    (tmp_path / "b.py").write_text("nothing_here = 1\n")
    drv = LSPDriver(servers={"python": [sys.executable, os.path.join(HERE, "fake_lsp_server.py")]})
    import shutil
    orig = shutil.which
    shutil.which = lambda c, *a, **k: sys.executable if c == sys.executable else orig(c, *a, **k)
    try:
        drv.warm(str(tmp_path)); await drv.wait_warm()
    finally:
        shutil.which = orig
    r = await drv.find_symbol("nothing_here", str(tmp_path))
    assert r["source"].startswith("ripgrep")
    await drv.close()


async def test_symbol_must_be_identifier(tmp_path):
    from voice_os.drivers.lsp_driver import LSPError
    with pytest.raises(LSPError):
        await LSPDriver(servers={}).find_symbol("a; rm -rf /", str(tmp_path))
