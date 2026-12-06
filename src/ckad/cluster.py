"""Cluster targeting and blast-radius control.

Every kubectl command an exercise runs is pinned to one context, executed
against a *minified* kubeconfig that contains only that context. A session can
therefore never reach a cluster it was not pointed at -- even if an exercise
(or a solver) runs `kubectl config use-context`, the other contexts are not
present in the sandbox kubeconfig.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_CONTEXT = "kind-ckad-prep"
DEFAULT_CLUSTER = "ckad-prep"

# contexts that are unambiguously a local throwaway cluster
LOCAL_PREFIXES = ("kind-", "k3d-", "colima", "rancher-desktop")
LOCAL_EXACT = ("minikube", "docker-desktop")


class ClusterError(RuntimeError):
    """Refusing to run: no usable, safe cluster target."""


def base_kubeconfig() -> str:
    """Use the simulator's kubeconfig unless CKAD_KUBECONFIG selects another."""
    return os.environ.get("CKAD_KUBECONFIG") or str(Path.home() / ".kube" / "ckad-prep.yaml")


def _sh(cmd: list[str], timeout: float = 20.0) -> tuple[str, str, int]:
    env = {**os.environ, "KUBECONFIG": base_kubeconfig()}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           check=False, errors="replace", env=env)
        return r.stdout.strip(), r.stderr.strip(), r.returncode
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return "", str(e), -1


def target_context(explicit: str | None = None) -> str:
    return explicit or os.environ.get("CKAD_CONTEXT") or DEFAULT_CONTEXT


def list_contexts() -> list[str]:
    out, _, rc = _sh(["kubectl", "config", "get-contexts", "-o", "name"])
    return out.splitlines() if rc == 0 else []


def current_context() -> str | None:
    out, _, rc = _sh(["kubectl", "config", "current-context"])
    return out or None if rc == 0 else None


def is_local(context: str) -> bool:
    return context.startswith(LOCAL_PREFIXES) or context in LOCAL_EXACT


def allow_remote() -> bool:
    return os.environ.get("CKAD_ALLOW_REMOTE", "").lower() in ("1", "true", "yes")


def require_context(explicit: str | None = None, check_reachable: bool = True) -> str:
    """Resolve and validate the target context, or raise ClusterError.

    Guards, in order: kubectl present -> context exists -> context is a local
    cluster (unless CKAD_ALLOW_REMOTE=1) -> API server answers.
    """
    if shutil.which("kubectl") is None:
        raise ClusterError("kubectl not found on PATH")

    ctx = target_context(explicit)
    contexts = list_contexts()
    if not contexts:
        raise ClusterError(f"no kubectl contexts found in {base_kubeconfig()}; run scripts/setup.sh "
                           "or set CKAD_KUBECONFIG")
    if ctx not in contexts:
        raise ClusterError(
            f"context {ctx!r} not found. Run scripts/setup.sh to create the "
            f"'{DEFAULT_CLUSTER}' kind cluster, or set CKAD_CONTEXT. "
            f"Available: {', '.join(contexts)}"
        )
    if not is_local(ctx) and not allow_remote():
        raise ClusterError(
            f"refusing to run against non-local context {ctx!r}: exercises create and "
            f"delete namespaces. Set CKAD_ALLOW_REMOTE=1 only if you are certain."
        )
    if check_reachable:
        _, err, rc = _sh(["kubectl", "--context", ctx, "version", "-o", "json"], timeout=25)
        if rc != 0:
            detail = err.splitlines()[0] if err else f"rc={rc}"
            raise ClusterError(f"context {ctx!r} is unreachable: {detail}")
    return ctx


@dataclass(frozen=True)
class ClusterInfo:
    context: str
    server_version: str
    nodes: tuple[str, ...]
    has_metrics: bool
    has_ingress: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "context": self.context,
            "server_version": self.server_version,
            "nodes": list(self.nodes),
            "metrics_server": self.has_metrics,
            "ingress_controller": self.has_ingress,
        }


def inspect(context: str) -> ClusterInfo:
    k = ["kubectl", "--context", context]
    # `kubectl version` accepts only yaml/json output, never jsonpath
    raw, _, rc = _sh(k + ["version", "-o", "json"])
    ver = ""
    if rc == 0:
        with contextlib.suppress(json.JSONDecodeError, KeyError, TypeError):
            ver = json.loads(raw).get("serverVersion", {}).get("gitVersion", "")
    nodes, _, _ = _sh(k + ["get", "nodes", "-o", "jsonpath={.items[*].metadata.name}"])
    _, _, m_rc = _sh(k + ["get", "deploy", "metrics-server", "-n", "kube-system", "-o", "name"])
    _, _, i_rc = _sh(k + ["get", "ns", "ingress-nginx", "-o", "name"])
    return ClusterInfo(
        context=context,
        server_version=ver or "unknown",
        nodes=tuple(nodes.split()) if nodes else (),
        has_metrics=m_rc == 0,
        has_ingress=i_rc == 0,
    )


@contextmanager
def sandbox_kubeconfig(context: str, namespace: str | None = None) -> Iterator[Path]:
    """Yield a kubeconfig holding ONLY `context`, defaulted to `namespace`.

    Commands run with KUBECONFIG set to this file need no `-n` munging: plain
    `kubectl get po` lands in the session namespace.
    """
    raw, err, rc = _sh(["kubectl", "config", "view", "--raw", "--minify", "--context", context])
    if rc != 0 or not raw:
        raise ClusterError(f"could not export kubeconfig for {context!r}: {err}")

    tmp = Path(tempfile.mkdtemp(prefix="ckad-kubeconfig-"))
    path = tmp / "config"
    path.write_text(raw)
    path.chmod(0o600)
    try:
        if namespace:
            _, err, rc = _sh([
                "kubectl", "--kubeconfig", str(path), "config",
                "set-context", context, "--namespace", namespace,
            ])
            if rc != 0:
                raise ClusterError(f"could not pin namespace {namespace!r}: {err}")
        yield path
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def shell_env(kubeconfig: Path, workdir: Path | None = None) -> dict[str, str]:
    """Environment for an exercise command: pinned kubeconfig, private helm state.

    `helm repo add/remove` writes to the user's ~/.config/helm, so an exercise
    would otherwise change the repos configured on the machine. Point helm at
    the exercise's own directory, seeded from the user's repo list so charts
    they have already added still resolve.
    """
    env = dict(os.environ)
    env["KUBECONFIG"] = str(kubeconfig)
    if workdir is not None:
        helm_home = workdir / ".helm"
        helm_home.mkdir(parents=True, exist_ok=True)
        repos = helm_home / "repositories.yaml"
        if not repos.exists():
            source = _user_helm_repositories()
            if source is not None:
                shutil.copyfile(source, repos)
        env["HELM_REPOSITORY_CONFIG"] = str(repos)
        env["HELM_REPOSITORY_CACHE"] = str(helm_home / "cache")
        env["HELM_REGISTRY_CONFIG"] = str(helm_home / "registry.json")
    return env


def _user_helm_repositories() -> Path | None:
    candidates = [
        Path(os.environ["HELM_REPOSITORY_CONFIG"]) if os.environ.get("HELM_REPOSITORY_CONFIG") else None,
        Path.home() / "Library" / "Preferences" / "helm" / "repositories.yaml",
        Path.home() / ".config" / "helm" / "repositories.yaml",
    ]
    return next((c for c in candidates if c and c.exists()), None)


# -- namespace lifecycle --

def ensure_namespace(
    context: str,
    ns: str,
    labels: dict[str, str] | None = None,
    wait_terminating: float = 120.0,
) -> bool:
    """Create `ns` if needed and label it.

    A namespace deleted with --wait=false lingers in Terminating, where it still
    answers `kubectl get` but accepts no new objects. Treating that as "present"
    silently drops everything written into it, so wait for it to go first.
    """
    k = ["kubectl", "--context", context]
    deadline = time.monotonic() + wait_terminating
    phase, _, rc = _sh(k + ["get", "ns", ns, "-o", "jsonpath={.status.phase}"])
    while rc == 0 and phase == "Terminating":
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)
        phase, _, rc = _sh(k + ["get", "ns", ns, "-o", "jsonpath={.status.phase}"])

    if rc != 0:
        _, err, rc = _sh(k + ["create", "ns", ns], timeout=30)
        if rc != 0 and "already exists" not in err:
            return False
    for key, val in (labels or {}).items():
        _sh(k + ["label", "ns", ns, f"{key}={val}", "--overwrite"])
    return True


def delete_namespaces(context: str, names: list[str], wait: bool = False) -> None:
    if not names:
        return
    cmd = ["kubectl", "--context", context, "delete", "ns", *names,
           "--ignore-not-found", f"--wait={'true' if wait else 'false'}"]
    _sh(cmd, timeout=120 if wait else 30)


def session_namespaces(context: str, session_id: str) -> list[str]:
    out, _, rc = _sh([
        "kubectl", "--context", context, "get", "ns",
        "-l", f"ckad-session={session_id}", "-o", "name",
    ])
    if rc != 0 or not out:
        return []
    return [line.split("/", 1)[-1] for line in out.splitlines()]


def write_kubeconfig(context: str, path: Path, namespace: str | None = None) -> Path:
    """Persist a single-context kubeconfig at `path` (for interactive shells)."""
    raw, err, rc = _sh(["kubectl", "config", "view", "--raw", "--minify", "--context", context])
    if rc != 0 or not raw:
        raise ClusterError(f"could not export kubeconfig for {context!r}: {err}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw)
    path.chmod(0o600)
    if namespace:
        _sh(["kubectl", "--kubeconfig", str(path), "config",
             "set-context", context, "--namespace", namespace])
    return path
