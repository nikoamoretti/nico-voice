"""The daemon walks the tree of controls only when it is asked (`WorldStateDaemon`), so what the orchestrator asks for is what the
gate judges. A click, a key or typing is judged on a tree read now; an element id on the tree as last read, and pressed only if it
still has that name. The count of tree reads per tool is the number of walks a request costs."""
import pytest

from voice_os.ipc_client import DaemonClient

from fakes import FakeDaemon
from skydive_rig import make_rig


class Reads(FakeDaemon):
    """A daemon with nothing remembered, that says which reads were asked of it."""
    def __init__(self, **kw):
        super().__init__(**kw)
        self.reads: list[tuple[bool, bool]] = []                # (tree, fresh)

    def cached_snapshot(self, _age=0.5): return None

    async def snapshot(self, include_tree=True, fresh=False):
        self.reads.append((include_tree, fresh))
        return self.snap()

    def trees(self): return [fresh for tree, fresh in self.reads if tree]


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    return make_rig(cfg, tmp_path, monkeypatch, daemon=Reads())


JUDGED = [("click_xy", {"x": 500, "y": 500}), ("drag_xy", {"x1": 1, "y1": 1, "x2": 9, "y2": 9}), ("click_text", {"text": "Send"}),
          ("click_control", {"what": "Send"}), ("click_number", {"number": 12}), ("type_text", {"text": "a", "press_enter": True}),
          ("press_hotkey", {"keys": "return"})]


@pytest.mark.parametrize("name,args", JUDGED)
async def test_what_the_gate_judges_is_read_now_and_once(rig, name, args):
    await rig.mgr.router.to_step(name, args, "c1", rig.orch.new_task("t", "click send"))
    assert rig.daemon.trees() == [True]


async def test_an_element_id_is_read_as_last_listed_and_the_listing_now(rig):
    task = rig.orch.new_task("t", "press it")
    await rig.mgr.router.list_controls(task)
    await rig.mgr.router.to_step("ax_action", {"element_id": "e1", "action": "press"}, "c1", task)
    assert rig.daemon.trees() == [True, False]


@pytest.mark.parametrize("name,args", [("open_app", {"app_name": "Safari"}), ("scroll_xy", {"x": 1, "y": 1, "dy": -100}),
                                       ("browser_nav", {"action": "back"}), ("read_page", {}), ("switch_tab", {"direction": "next"})])
async def test_the_other_tools_read_no_tree(rig, name, args):
    await rig.mgr.router.to_step(name, args, "c1", rig.orch.new_task("t", "go"))
    assert rig.daemon.trees() == []


async def test_the_numbered_picture_and_the_desktop_tasks_look_read_now(rig):
    await rig.mgr._with_numbers(b"not a picture")
    await rig.mgr.router._world()                               # what `run_desktop_task` reads before each action
    assert rig.daemon.trees() == [True, True]


async def test_an_element_with_no_name_is_pressed_only_if_it_still_has_none(rig):
    """The number is from the tree the model was read. A nameless control that now says something else must be refused."""
    rig.daemon.tree = [{"id": "e1", "role": "AXButton", "label": "", "enabled": True, "focused": False, "frame": [1, 1, 9, 9]}]
    task = rig.orch.new_task("t", "press it")
    step = await rig.mgr.router.to_step("ax_action", {"element_id": "e1", "action": "press"}, "c1", task)
    await rig.orch.run_step(task, step, {"cmd": None, "args": step.args}, {})
    (sent,) = [p for m, p in rig.daemon.calls if m == "ax.perform"]
    assert sent["expect_label"] == ""


class Client(DaemonClient):
    def __init__(self):
        super().__init__("/nowhere")
        self.asked: list[bool] = []

    async def call(self, method, timeout=10.0, **params):
        self.asked.append(params["fresh"])
        return {"tree": [], "frontmost": {"name": "X"}}


async def test_a_tree_remembered_from_an_older_read_does_not_answer_for_a_fresh_one(rig):
    rig.orch.daemon = client = Client()
    await rig.orch.world(tree=True, fresh=False)                # as for an element id: the tree as last read, however long ago
    await rig.orch.world(tree=True, fresh=True)                 # a click right after it
    await rig.orch.world(tree=True, fresh=True)                 # one read now is good for the next moment, as before
    await rig.orch.world(tree=True, fresh=False)
    assert client.asked == [False, True]


async def test_a_number_handed_to_another_control_since_the_listing_is_refused(rig):
    """The daemon walks again for an old tree, so e1 can be something else by the time the model uses the number it was given."""
    task = rig.orch.new_task("t", "press it")
    await rig.mgr.router.list_controls(task)
    listed = rig.daemon.snap()["tree"][0]["label"]
    assert (await rig.mgr.router.to_step("ax_action", {"element_id": "e1", "action": "press"}, "c1", task)).args["label"] == listed
    rig.daemon.snap = lambda old=rig.daemon.snap: {**old(), "tree": [{**old()["tree"][0], "label": "Delete all"}]}
    refused = await rig.mgr.router.to_step("ax_action", {"element_id": "e1", "action": "press"}, "c2", task)
    assert not refused.ok and "the screen changed" in refused.error
