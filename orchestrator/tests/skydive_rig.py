"""One wired-up Skydive session against the fake daemon and fake Gemini. Loop timers never fire by themselves."""
import asyncio
import base64

from voice_os.live.coord_mapper import DisplayGeometry
from voice_os.main import build, build_live

from fakes import FakeDaemon, frame_meta
from live_fakes import Clock, FakeConnector

APPS = ["Google Chrome", "Safari", "Notes", "Slack", "Finder", "Cursor"]


async def spin(n=60):
    for _ in range(n):
        await asyncio.sleep(0)


def chunk(fill=1, n=640):
    return {"pcm_b64": base64.b64encode(bytes([fill, 0]) * n).decode(), "rate": 16000}


async def not_on_disk(_name):
    return None


def make_rig(cfg, tmp_path, monkeypatch, *, frames=None, decider=None, front="Google Chrome", title="Example Domain", tree=None,
             supervised=True, daemon=None):
    monkeypatch.setenv("GEMINI_API_KEY", "test-not-real")
    asked = []

    async def no(diff):
        asked.append(diff)
        return False

    daemon = daemon or FakeDaemon(frames=frames, front=front, title=title, tree=tree)
    o = build(cfg, daemon, confirm_decider=decider or no, use_llama=False, traces_path=str(tmp_path / "t.db"),
              snapshot_dir=str(tmp_path / "snaps"), supervised=supervised)
    conn, clock = FakeConnector(), Clock()
    sleeps = []

    async def fast_sleep(s):
        sleeps.append(s)
        await asyncio.sleep(0)

    async def never(_):
        await asyncio.Event().wait()

    m = build_live(o, cfg, connector=conn, clock=clock, sleep=fast_sleep, ticker=never)
    m.apps = APPS
    m.router.find_app = not_on_disk
    m.router.set_geometry(DisplayGeometry(0, 0, 1440, 900, 2.0))
    return type("Rig", (), dict(orch=o, daemon=daemon, mgr=m, conn=conn, clock=clock, asked=asked, sleeps=sleeps))


__all__ = ["APPS", "spin", "chunk", "make_rig", "frame_meta"]
