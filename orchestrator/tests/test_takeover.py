"""The person grabs the mouse: what is running is dropped, nothing is paused, and they can redirect at once."""
import asyncio

from voice_os.main import Orchestrator


async def test_takeover_drops_the_running_task_without_pausing():
    orch = Orchestrator.__new__(Orchestrator)
    orch.paused, orch.live = False, None
    orch.tasks = {"a": asyncio.ensure_future(asyncio.sleep(30))}
    orch.on_user_takeover({"reason": "mouse-move"})
    await asyncio.sleep(0)
    assert orch.tasks["a"].cancelled() and orch.paused is False
