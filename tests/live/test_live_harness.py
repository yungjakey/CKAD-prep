"""Live tests. Opt in with `pytest --live`; they need a reachable cluster."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from ckad import cluster
from ckad import session as sess
from ckad.checks import Check, run_check
from ckad.exercises import Exercise
from ckad.harness import Harness, NoopSolver, ScriptSolver, SolutionSolver

pytestmark = pytest.mark.live


@pytest.fixture
def deployment_exercise():
    """A self-contained exercise with checks that actually assert something."""
    return Exercise(
        id="live-deploy", domain="pod_design", domain_name="Pod Design", weight=20,
        title="Create a deployment named web with 2 replicas",
        task="Create a deployment named web running nginx with 2 replicas",
        solution=(
            "kubectl create deployment web --image=nginx --replicas=2",
        ),
        verify=(
            {"cmd": "kubectl get deploy web -o name", "contains": "deployment.apps/web"},
            {"cmd": "kubectl get deploy web -o jsonpath={.spec.replicas}", "equals": "2", "timeout": 30},
        ),
        cleanup=("kubectl delete deploy web --ignore-not-found",),
    )


class TestClusterAccess:
    def test_context_is_reachable(self, live_context):
        assert live_context

    def test_inspect_reports_nodes(self, live_context):
        info = cluster.inspect(live_context)
        assert info.nodes
        assert info.server_version.startswith("v")


class TestSandboxKubeconfig:
    def test_contains_only_the_target_context(self, live_context):
        with cluster.sandbox_kubeconfig(live_context) as kubeconfig:
            out = subprocess.run(
                ["kubectl", "--kubeconfig", str(kubeconfig), "config", "get-contexts", "-o", "name"],
                capture_output=True, text=True, check=True,
            ).stdout.split()
        assert out == [live_context], "the sandbox must not expose other clusters"

    def test_default_namespace_is_pinned(self, live_context):
        with cluster.sandbox_kubeconfig(live_context, "ckad-sandbox-probe") as kubeconfig:
            out = subprocess.run(
                ["kubectl", "--kubeconfig", str(kubeconfig), "config", "view", "--minify",
                 "-o", "jsonpath={.contexts[0].context.namespace}"],
                capture_output=True, text=True, check=True,
            ).stdout
        assert out == "ckad-sandbox-probe"

    def test_commands_land_in_the_pinned_namespace(self, live_context, live_session_id):
        ns = sess.namespace_for(live_session_id, "probe")
        cluster.ensure_namespace(live_context, ns, sess.ns_labels(live_session_id, "probe"))
        with cluster.sandbox_kubeconfig(live_context, ns) as kubeconfig:
            env = cluster.shell_env(kubeconfig)
            subprocess.run("kubectl create configmap probe --from-literal=a=b",
                           shell=True, env=env, capture_output=True, check=True)
            out = subprocess.run(
                f"kubectl get cm probe -n {ns} -o name",
                shell=True, capture_output=True, text=True, check=False,
            ).stdout
        assert "configmap/probe" in out


class TestVacuousPassRegression:
    """The defect this framework was built to catch."""

    def test_bare_get_exits_zero_in_an_empty_namespace(self, live_context, live_session_id):
        """kubectl itself succeeds -- which is why exit-code-only checks are unsafe."""
        ns = sess.namespace_for(live_session_id, "empty")
        cluster.ensure_namespace(live_context, ns, sess.ns_labels(live_session_id, "empty"))
        r = subprocess.run(["kubectl", "--context", live_context, "get", "po", "-n", ns],
                           capture_output=True, text=True)
        assert r.returncode == 0

    def test_query_check_fails_in_an_empty_namespace(self, live_context, live_session_id):
        ns = sess.namespace_for(live_session_id, "empty2")
        cluster.ensure_namespace(live_context, ns, sess.ns_labels(live_session_id, "empty2"))
        with cluster.sandbox_kubeconfig(live_context, ns) as kubeconfig:
            run = Harness(live_session_id, context=live_context).make_run(
                Exercise("x", "d", "D", 0, "t", "t"), kubeconfig=kubeconfig)
            result = run_check(Check.from_spec("kubectl get po -o name"), run.shell)
        assert result.status == "fail", "an empty namespace must not satisfy a query check"


class TestHarnessAgainstCluster:
    def test_solution_replay_passes(self, live_context, live_session_id, deployment_exercise):
        h = Harness(live_session_id, context=live_context)
        attempt = h.run_exercise(deployment_exercise, SolutionSolver())
        assert attempt.passed, [c.to_dict() for c in attempt.checks if not c.ok]

    def test_noop_control_fails(self, live_context, live_session_id, deployment_exercise):
        # retry=False: nothing was created, so waiting cannot change the outcome
        h = Harness(live_session_id, context=live_context, retry=False)
        attempt = h.run_exercise(deployment_exercise, NoopSolver())
        assert not attempt.passed, "checks pass without doing the work -- they are vacuous"

    def test_wrong_answer_fails(self, live_context, live_session_id, deployment_exercise):
        h = Harness(live_session_id, context=live_context, retry=False)
        wrong = ScriptSolver(["kubectl create deployment web --image=nginx --replicas=1"])
        attempt = h.run_exercise(deployment_exercise, wrong)
        assert not attempt.passed, "one replica must not satisfy a two-replica check"

    def test_teardown_removes_the_namespace(self, live_context, live_session_id, deployment_exercise):
        h = Harness(live_session_id, context=live_context)
        h.run_exercise(deployment_exercise, SolutionSolver())
        ns = sess.namespace_for(live_session_id, deployment_exercise.id)
        r = subprocess.run(["kubectl", "--context", live_context, "get", "ns", ns, "-o",
                            "jsonpath={.status.phase}"], capture_output=True, text=True)
        assert r.returncode != 0 or r.stdout in ("", "Terminating")

    @pytest.mark.slow
    def test_checks_wait_for_readiness(self, live_context, live_session_id):
        """A check must tolerate a pod that is not Running yet."""
        ex = Exercise(
            id="live-ready", domain="core_concepts", domain_name="Core", weight=13,
            title="run nginx", task="run nginx",
            solution=("kubectl run web --image=nginx --restart=Never",),
            verify=({"cmd": "kubectl get po web -o jsonpath={.status.phase}",
                     "equals": "Running", "timeout": 90, "interval": 2},),
            cleanup=("kubectl delete po web --ignore-not-found",),
        )
        attempt = Harness(live_session_id, context=live_context).run_exercise(ex, SolutionSolver())
        assert attempt.passed, [c.to_dict() for c in attempt.checks if not c.ok]
        assert attempt.checks[0].attempts > 1, "the check should have waited, not passed instantly"


class TestAgentLoopLive:
    """Drive the JSON protocol end to end, the way an external agent would."""

    def _cli(self, ckad_home, *args, context: str):
        import os
        env = dict(os.environ, CKAD_HOME=str(ckad_home), NO_COLOR="1", CKAD_CONTEXT=context)
        p = subprocess.run([sys.executable, "-m", "ckad", *args],
                           capture_output=True, text=True, env=env)
        return json.loads(p.stdout or "{}"), p.returncode

    def test_start_task_exec_submit(self, live_context, ckad_home):
        start, rc = self._cli(ckad_home, "agent", "start", "--ids", "core_concepts-00",
                              context=live_context)
        assert rc == 0, start
        sid = start["session"]

        task, rc = self._cli(ckad_home, "agent", "task", "-s", sid, context=live_context)
        assert rc == 0 and task["exercise"]["id"] == "core_concepts-00"
        assert "solution" not in json.dumps(task)

        out, rc = self._cli(ckad_home, "agent", "exec", "-s", sid, "--",
                            "kubectl create namespace mynamespace", context=live_context)
        assert rc == 0, out
        out, rc = self._cli(ckad_home, "agent", "exec", "-s", sid, "--",
                            "kubectl run nginx --image=nginx --restart=Never -n mynamespace",
                            context=live_context)
        assert rc == 0, out

        result, rc = self._cli(ckad_home, "agent", "submit", "-s", sid, context=live_context)
        assert rc == 0, result["checks"]
        assert result["passed"]

        report, rc = self._cli(ckad_home, "agent", "report", "-s", sid, context=live_context)
        assert rc == 0 and report["score"]["passed"] == 1

        self._cli(ckad_home, "agent", "end", "-s", sid, context=live_context)

    def test_submitting_nothing_fails(self, live_context, ckad_home):
        start, _ = self._cli(ckad_home, "agent", "start", "--ids", "pod_design-00",
                             context=live_context)
        sid = start["session"]
        result, rc = self._cli(ckad_home, "agent", "submit", "-s", sid, "--no-retry",
                               context=live_context)
        self._cli(ckad_home, "agent", "end", "-s", sid, context=live_context)
        assert rc == 1 and not result["passed"]
