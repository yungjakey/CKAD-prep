import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
NAME = "kind-custom"
WORK = ["wkld-dev", "wkld-stg", "wkld-prd"]


@pytest.mark.parametrize("current", [None, "wkld-dev", NAME])
def test_shared_lifecycle(tmp_path, current):
    harness = tmp_path / "harness"
    shared = tmp_path / ".kube/config"
    shared.parent.mkdir()
    auth = {
        "apiVersion": "client.authentication.k8s.io/v1", "command": "kubelogin", "args": ["get-token"],
        "interactiveMode": "Never", "env": None, "provideClusterInfo": False,
    }
    foreign = {
        "clusters": [{"name": n, "cluster": {"server": f"https://{n}.invalid"}} for n in WORK],
        "contexts": [{"name": n, "context": {"cluster": n, "user": "sso"}} for n in WORK],
        "users": [{"name": "sso", "user": {"exec": auth}}],
    }
    config = {"apiVersion": "v1", "kind": "Config", **foreign}
    if current:
        config["current-context"] = current
    shared.write_text(yaml.safe_dump(config))
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("requires kubectl for offline config edits")
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "REAL_KUBECTL": kubectl,
        "CKAD_CLUSTER_NAME": "custom",
        "CKAD_KUBECONFIG": str(harness),
    }
    # Only file-local config commands reach kubectl. Stub all cluster operations.
    mocks = {
        "docker": "exit 0",
        "helm": "exit 0",
        "kubectl": """if [ "$1" = --kubeconfig ]; then
  case "$2" in "$HOME"/*) ;; *) exit 1 ;; esac
  [ "$3" = config ] || exit 1
  exec "$REAL_KUBECTL" "$@"
fi""",
        "kind": 'case "$1 $2" in "get clusters") echo "$EXISTING";; "get nodes") echo node;; esac',
    }
    for cmd, body in mocks.items():
        path = tmp_path / cmd
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o700)

    def run(script, existing, **overrides):
        subprocess.run(
            ["bash", SCRIPTS / script], check=True, timeout=15, env={**env, "EXISTING": existing, **overrides}
        )

    def check(entries):
        actual = yaml.safe_load(shared.read_text())
        assert (actual.get("current-context") or None) == current
        for key in foreign:
            assert {e["name"]: e for e in actual[key]} == {
                e["name"]: e for e in foreign[key] + entries.get(key, [])
            }

    for existing, port in [("", 1001), ("custom", 2002)]:
        entries = {
            "clusters": [
                {
                    "name": NAME,
                    "cluster": {"server": f"https://localhost:{port}", "certificate-authority-data": "Y2E="},
                }
            ],
            "users": [
                {"name": NAME, "user": {"client-certificate-data": "Y2VydA==", "client-key-data": "a2V5"}}
            ],
            "contexts": [{"name": NAME, "context": {"cluster": NAME, "user": NAME}}],
        }
        harness.write_text(yaml.safe_dump({"apiVersion": "v1", "kind": "Config", **entries}))
        run("setup.sh", existing)
        check(entries)
    run("cleanup.sh", "")
    run("cleanup.sh", "custom", CKAD_SHARED_KUBECONFIG="")
    check(entries)
    run("cleanup.sh", "custom")
    check({})
    alternate = tmp_path / "new/config"
    run("setup.sh", "custom", CKAD_SHARED_KUBECONFIG=str(alternate))
    assert os.stat(alternate).st_mode & 0o777 == 0o600
