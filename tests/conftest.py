"""Shared fixtures.

Every test gets its own CKAD_HOME, so running the suite never touches the
developer's real ~/.ckad. Live tests are opt-in: `pytest --live`.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from ckad import cluster
from ckad.exercises import Exercise


def pytest_addoption(parser):
    parser.addoption("--live", action="store_true", default=False,
                     help="run tests that need a real cluster")
    parser.addoption("--live-context", default=None,
                     help="context for live tests (default $CKAD_CONTEXT or kind-ckad-prep)")


def pytest_configure(config):
    config.addinivalue_line("markers", "live: needs a reachable Kubernetes cluster")
    config.addinivalue_line("markers", "slow: takes more than a few seconds")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--live"):
        return
    skip = pytest.mark.skip(reason="needs --live and a cluster")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def ckad_home(tmp_path, monkeypatch, request):
    """Redirect all session state into the test's tmp dir."""
    home = tmp_path / "ckad-home"
    home.mkdir()
    monkeypatch.setenv("CKAD_HOME", str(home))
    if not request.config.getoption("--live"):
        monkeypatch.setenv("KUBECONFIG", os.devnull)
        monkeypatch.setenv("CKAD_KUBECONFIG", os.devnull)
    return home


@pytest.fixture
def make_exercise():
    def _make(id="ex-00", **overrides):
        defaults = dict(
            id=id, domain="core_concepts", domain_name="Core Concepts", weight=13,
            title=f"Title {id}", task=f"Task {id}",
            solution=("echo solved",), verify=("echo ok",), cleanup=("echo cleaned",),
        )
        defaults.update(overrides)
        return Exercise(**defaults)
    return _make


@pytest.fixture
def fake_shell():
    """A shell that returns scripted results and records what it was asked to run."""
    class Shell:
        def __init__(self):
            self.calls: list[str] = []
            self.responses: dict[str, tuple[str, str, int]] = {}
            self.default = ("", "", 0)
            self.sequence: list[tuple[str, str, int]] = []

        def __call__(self, cmd, timeout=30):
            self.calls.append(cmd)
            if self.sequence:
                return self.sequence.pop(0)
            for needle, resp in self.responses.items():
                if needle in cmd:
                    return resp
            return self.default

    return Shell()


# -- live fixtures --

@pytest.fixture(scope="session")
def live_context(request):
    # tests call kubectl directly too: point them at ckad's kubeconfig, not the user's
    os.environ["KUBECONFIG"] = cluster.base_kubeconfig()
    ctx = request.config.getoption("--live-context") or cluster.target_context()
    try:
        return cluster.require_context(ctx)
    except cluster.ClusterError as e:
        pytest.skip(f"no live cluster: {e}")


@pytest.fixture
def live_session_id(live_context):
    import time
    sid = f"pytest-{int(time.time() * 1000) % 100000000}"
    yield sid
    for ns in cluster.session_namespaces(live_context, sid):
        subprocess.run(
            ["kubectl", "--context", live_context, "delete", "ns", ns, "--wait=false", "--ignore-not-found"],
            capture_output=True, check=False,
        )
