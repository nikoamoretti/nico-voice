import os
import pytest

from voice_os.config import load_config
from voice_os.safety.policy_gate import PolicyGate, TaskContext


@pytest.fixture(scope="session")
def cfg():
    return load_config()


@pytest.fixture()
def gate(cfg):
    return PolicyGate(cfg)


@pytest.fixture()
def ctx():
    return TaskContext(task_id="t1", utterance="open my notes")


@pytest.fixture()
def workspace(tmp_path_factory):
    """A scratch dir under the allowed workspace root so path checks pass."""
    base = os.path.expanduser("~/.voice-os/workspace")
    os.makedirs(base, exist_ok=True)
    d = os.path.join(base, f"pytest-{os.getpid()}")
    os.makedirs(d, exist_ok=True)
    yield d
    import shutil
    shutil.rmtree(d, ignore_errors=True)
