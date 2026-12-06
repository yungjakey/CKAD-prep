"""Context guarding: the framework must never touch a cluster it wasn't pointed at."""

import os
from pathlib import Path

import pytest

from ckad import cluster
from ckad.cluster import ClusterError


@pytest.fixture
def fake_kubectl(monkeypatch):
    """Stub cluster._sh so no real kubectl runs."""
    state = {"contexts": ["kind-ckad-prep", "prod-cluster", "k3d-dev-cluster"],
             "reachable": True, "calls": []}

    def _sh(cmd, timeout=20.0):
        state["calls"].append(cmd)
        if "get-contexts" in cmd:
            return "\n".join(state["contexts"]), "", 0
        if "current-context" in cmd:
            return "k3d-dev-cluster", "", 0
        if "version" in cmd:
            return ("v1.36.1", "", 0) if state["reachable"] else ("", "connection refused", 1)
        if "config" in cmd and "view" in cmd:
            return "apiVersion: v1\nkind: Config\n", "", 0
        return "", "", 0

    monkeypatch.setattr(cluster, "_sh", _sh)
    monkeypatch.setattr(cluster.shutil, "which", lambda t: f"/usr/bin/{t}")
    return state


class TestTargetContext:
    def test_default(self, monkeypatch):
        monkeypatch.delenv("CKAD_CONTEXT", raising=False)
        assert cluster.target_context() == cluster.DEFAULT_CONTEXT

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("CKAD_CONTEXT", "kind-other")
        assert cluster.target_context() == "kind-other"

    def test_explicit_wins(self, monkeypatch):
        monkeypatch.setenv("CKAD_CONTEXT", "kind-other")
        assert cluster.target_context("kind-explicit") == "kind-explicit"


class TestIsLocal:
    @pytest.mark.parametrize("ctx", ["kind-ckad-prep", "k3d-dev", "minikube",
                                     "docker-desktop", "colima", "rancher-desktop"])
    def test_local_contexts(self, ctx):
        assert cluster.is_local(ctx)

    @pytest.mark.parametrize("ctx", ["prod-cluster", "staging-cluster", "arn:aws:eks:eu-west-1:1:cluster/prod",
                                     "gke_project_zone_cluster", "production"])
    def test_remote_contexts(self, ctx):
        assert not cluster.is_local(ctx)


class TestRequireContext:
    def test_accepts_local_context(self, fake_kubectl, monkeypatch):
        monkeypatch.setenv("CKAD_CONTEXT", "kind-ckad-prep")
        assert cluster.require_context() == "kind-ckad-prep"

    def test_rejects_unknown_context(self, fake_kubectl, monkeypatch):
        monkeypatch.setenv("CKAD_CONTEXT", "kind-does-not-exist")
        with pytest.raises(ClusterError, match="not found"):
            cluster.require_context()

    def test_refuses_remote_context(self, fake_kubectl, monkeypatch):
        monkeypatch.delenv("CKAD_ALLOW_REMOTE", raising=False)
        with pytest.raises(ClusterError, match="refusing to run against non-local"):
            cluster.require_context("prod-cluster")

    def test_remote_allowed_with_explicit_opt_in(self, fake_kubectl, monkeypatch):
        monkeypatch.setenv("CKAD_ALLOW_REMOTE", "1")
        assert cluster.require_context("prod-cluster") == "prod-cluster"

    def test_reports_unreachable_cluster(self, fake_kubectl):
        fake_kubectl["reachable"] = False
        with pytest.raises(ClusterError, match="unreachable"):
            cluster.require_context("kind-ckad-prep")

    def test_skipping_reachability_check(self, fake_kubectl):
        fake_kubectl["reachable"] = False
        assert cluster.require_context("kind-ckad-prep", check_reachable=False) == "kind-ckad-prep"

    def test_requires_kubectl(self, fake_kubectl, monkeypatch):
        monkeypatch.setattr(cluster.shutil, "which", lambda t: None)
        with pytest.raises(ClusterError, match="kubectl not found"):
            cluster.require_context("kind-ckad-prep")

    def test_empty_kubeconfig(self, fake_kubectl):
        fake_kubectl["contexts"] = []
        with pytest.raises(ClusterError, match="no kubectl contexts"):
            cluster.require_context("kind-ckad-prep")

    def test_error_lists_available_contexts(self, fake_kubectl):
        with pytest.raises(ClusterError, match="prod-cluster"):
            cluster.require_context("kind-nope")


class TestAllowRemote:
    @pytest.mark.parametrize("value,expected", [
        ("1", True), ("true", True), ("YES", True),
        ("0", False), ("", False), ("no", False),
    ])
    def test_parsing(self, monkeypatch, value, expected):
        monkeypatch.setenv("CKAD_ALLOW_REMOTE", value)
        assert cluster.allow_remote() is expected


class TestSandboxKubeconfig:
    def test_writes_minified_config(self, fake_kubectl):
        with cluster.sandbox_kubeconfig("kind-ckad-prep", "ns-1") as path:
            assert path.exists()
            assert "kind: Config" in path.read_text()
            joined = " ".join(" ".join(c) for c in fake_kubectl["calls"])
            assert "--minify" in joined
            assert "ns-1" in joined
        assert not path.exists()   # cleaned up on exit

    def test_kubeconfig_is_not_world_readable(self, fake_kubectl):
        with cluster.sandbox_kubeconfig("kind-ckad-prep") as path:
            assert path.stat().st_mode & 0o077 == 0

    def test_cleans_up_on_exception(self, fake_kubectl):
        seen = None
        with pytest.raises(RuntimeError), cluster.sandbox_kubeconfig("kind-ckad-prep") as path:
            seen = path
            raise RuntimeError("boom")
        assert not seen.exists()

    def test_shell_env_points_at_the_sandbox(self, fake_kubectl):
        with cluster.sandbox_kubeconfig("kind-ckad-prep") as path:
            assert cluster.shell_env(path)["KUBECONFIG"] == str(path)


class TestWriteKubeconfig:
    def test_persists_to_path(self, fake_kubectl, tmp_path):
        target = tmp_path / "nested" / "kubeconfig"
        cluster.write_kubeconfig("kind-ckad-prep", target, "ns-9")
        assert target.exists()
        assert target.stat().st_mode & 0o077 == 0


class TestNamespaceHelpers:
    def test_session_namespaces_parses_names(self, fake_kubectl, monkeypatch):
        monkeypatch.setattr(cluster, "_sh",
                            lambda cmd, timeout=20.0: ("namespace/ckad-a-one\nnamespace/ckad-a-two", "", 0))
        assert cluster.session_namespaces("kind-ckad-prep", "a") == ["ckad-a-one", "ckad-a-two"]

    def test_delete_namespaces_noop_on_empty(self, fake_kubectl):
        before = len(fake_kubectl["calls"])
        cluster.delete_namespaces("kind-ckad-prep", [])
        assert len(fake_kubectl["calls"]) == before


class TestTerminatingNamespaces:
    """A namespace deleted with --wait=false still answers `get` but takes no writes."""

    def test_waits_for_a_terminating_namespace_then_creates(self, fake_kubectl, monkeypatch):
        phases = ["Terminating", "Terminating"]
        created = []

        def _sh(cmd, timeout=20.0):
            if "get" in cmd and "ns" in cmd:
                if phases:
                    return phases.pop(0), "", 0
                return "", "NotFound", 1          # gone at last
            if "create" in cmd:
                created.append(cmd)
            return "", "", 0

        monkeypatch.setattr(cluster, "_sh", _sh)
        monkeypatch.setattr(cluster.time, "sleep", lambda s: None)
        assert cluster.ensure_namespace("kind-ckad-prep", "ns-1") is True
        assert created, "must create the namespace once the old one is gone"

    def test_gives_up_when_it_never_terminates(self, fake_kubectl, monkeypatch):
        monkeypatch.setattr(cluster, "_sh", lambda cmd, timeout=20.0: ("Terminating", "", 0))
        monkeypatch.setattr(cluster.time, "sleep", lambda s: None)
        assert cluster.ensure_namespace("kind-ckad-prep", "ns-1", wait_terminating=0) is False

    def test_active_namespace_is_reused(self, fake_kubectl, monkeypatch):
        created = []

        def _sh(cmd, timeout=20.0):
            if "create" in cmd:
                created.append(cmd)
            if "get" in cmd:
                return "Active", "", 0
            return "", "", 0

        monkeypatch.setattr(cluster, "_sh", _sh)
        assert cluster.ensure_namespace("kind-ckad-prep", "ns-1") is True
        assert created == []


class TestHelmIsolation:
    """`helm repo add` must not rewrite the repos configured on the machine."""

    def test_helm_points_at_the_exercise_directory(self, fake_kubectl, tmp_path):
        env = cluster.shell_env(tmp_path / "kubeconfig", tmp_path / "work")
        assert env["HELM_REPOSITORY_CONFIG"].startswith(str(tmp_path / "work"))
        assert env["HELM_REPOSITORY_CACHE"].startswith(str(tmp_path / "work"))
        assert env["HELM_REGISTRY_CONFIG"].startswith(str(tmp_path / "work"))

    def test_user_repositories_are_seeded_not_shared(self, fake_kubectl, tmp_path, monkeypatch):
        user = tmp_path / "userhelm" / "repositories.yaml"
        user.parent.mkdir(parents=True)
        user.write_text("repositories:\n- name: bitnami\n")
        monkeypatch.setenv("HELM_REPOSITORY_CONFIG", str(user))

        env = cluster.shell_env(tmp_path / "kubeconfig", tmp_path / "work")
        copy = Path(env["HELM_REPOSITORY_CONFIG"])
        assert copy != user
        assert "bitnami" in copy.read_text()

        copy.write_text("repositories: []\n")          # an exercise removes a repo
        assert "bitnami" in user.read_text(), "the user's repo list was modified"

    def test_no_workdir_leaves_helm_alone(self, fake_kubectl, tmp_path):
        env = cluster.shell_env(tmp_path / "kubeconfig")
        assert "HELM_REPOSITORY_CONFIG" not in env or env.get("HELM_REPOSITORY_CONFIG") == os.environ.get("HELM_REPOSITORY_CONFIG")

    def test_missing_user_config_is_fine(self, fake_kubectl, tmp_path, monkeypatch):
        monkeypatch.setenv("HELM_REPOSITORY_CONFIG", str(tmp_path / "nope.yaml"))
        monkeypatch.setattr(cluster.Path, "home", staticmethod(lambda: tmp_path / "nohome"))
        env = cluster.shell_env(tmp_path / "kubeconfig", tmp_path / "work")
        assert env["HELM_REPOSITORY_CONFIG"].startswith(str(tmp_path / "work"))


class TestBaseKubeconfig:
    def test_env_wins(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CKAD_KUBECONFIG", str(tmp_path / "x"))
        assert cluster.base_kubeconfig() == str(tmp_path / "x")

    @pytest.mark.parametrize("exists", [False, True])
    def test_own_path_even_when_missing(self, monkeypatch, tmp_path, exists):
        monkeypatch.delenv("CKAD_KUBECONFIG", raising=False)
        monkeypatch.setenv("KUBECONFIG", str(tmp_path / "unrelated.yaml"))
        monkeypatch.setattr(cluster.Path, "home", staticmethod(lambda: tmp_path))
        own = tmp_path / ".kube" / "ckad-prep.yaml"
        if exists:
            own.parent.mkdir()
            own.write_text("{}")
        assert cluster.base_kubeconfig() == str(own)
