"""The JSON protocol an external driver speaks."""

import argparse
import contextlib
import io
import json

import pytest

from ckad import agent, cluster
from ckad import session as sess


@pytest.fixture
def fake_cluster(monkeypatch, tmp_path):
    """No real kubectl: namespaces are recorded, kubeconfigs are stubs."""
    state = {"namespaces": [], "deleted": []}
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("apiVersion: v1\nkind: Config\n")

    monkeypatch.setattr(cluster, "require_context", lambda ctx=None, **k: "kind-ckad-prep")
    monkeypatch.setattr(cluster, "target_context", lambda ctx=None: "kind-ckad-prep")
    monkeypatch.setattr(cluster, "inspect", lambda ctx: cluster.ClusterInfo(
        ctx, "v1.36.1", ("node-a",), True, True))
    monkeypatch.setattr(cluster, "ensure_namespace",
                        lambda ctx, ns, labels=None: state["namespaces"].append(ns) or True)
    monkeypatch.setattr(cluster, "delete_namespaces",
                        lambda ctx, names, wait=False: state["deleted"].extend(names))
    monkeypatch.setattr(cluster, "session_namespaces", lambda ctx, sid: [])
    monkeypatch.setattr(cluster, "sandbox_kubeconfig",
                        lambda ctx, ns=None: contextlib.nullcontext(kubeconfig))
    return state


@pytest.fixture
def corpus(monkeypatch, make_exercise):
    """Two exercises whose checks are plain shell, so submit works offline."""
    exercises = [
        make_exercise(id="ex-a", verify=("true",), solution=("true",),
                      cleanup=("echo done",), hints=("first hint", "second hint")),
        make_exercise(id="ex-b", verify=({"cmd": "echo Running", "equals": "Running"},),
                      solution=("true",), cleanup=("echo done",)),
    ]
    monkeypatch.setattr(agent, "load_exercises", lambda domain=None, ids=None: list(exercises))
    monkeypatch.setattr(agent, "by_id", lambda: {e.id: e for e in exercises})
    monkeypatch.setattr(agent, "select", lambda exs, count, seed=None: exs[:count])
    return exercises


def call(func, **kwargs) -> tuple[dict, int]:
    """Invoke an agent command and parse its JSON."""
    defaults = dict(session=None, count=2, domain=None, ids=None, all=False, seed=None,
                    context=None, hints=False, timeout=5.0, command=[], cmd=[],
                    no_retry=True, retry_on_fail=False, apply=False, trace=False)
    defaults.update(kwargs)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = func(argparse.Namespace(**defaults))
    return json.loads(buf.getvalue()), code


class TestStart:
    def test_creates_a_session(self, fake_cluster, corpus):
        out, code = call(agent.cmd_start)
        assert code == agent.EXIT_OK
        assert out["ok"] and out["count"] == 2
        assert sess.exists(out["session"])

    def test_records_mode_and_context(self, fake_cluster, corpus):
        out, _ = call(agent.cmd_start)
        s = sess.load(out["session"])
        assert s["mode"] == "agent" and s["context"] == "kind-ckad-prep"

    def test_reports_cluster_facts(self, fake_cluster, corpus):
        out, _ = call(agent.cmd_start)
        assert out["cluster"]["server_version"] == "v1.36.1"

    def test_explicit_ids(self, fake_cluster, corpus):
        out, _ = call(agent.cmd_start, ids="ex-b")
        assert out["exercises"] == ["ex-b"]

    def test_no_match_is_an_error(self, fake_cluster, corpus):
        out, code = call(agent.cmd_start, ids="nope")
        assert code == agent.EXIT_ERROR and not out["ok"]

    def test_cluster_failure_is_reported_not_raised(self, corpus, monkeypatch):
        def boom(ctx=None, **k):
            raise cluster.ClusterError("no cluster")

        monkeypatch.setattr(cluster, "require_context", boom)
        out, code = call(agent.cmd_start)
        assert code == agent.EXIT_ERROR and "no cluster" in out["error"]


class TestTask:
    def test_returns_the_current_exercise(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, _ = call(agent.cmd_task, session=start["session"])
        assert out["exercise"]["id"] == "ex-a"
        assert out["index"] == 1 and out["total"] == 2

    def test_never_leaks_the_solution(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, _ = call(agent.cmd_task, session=start["session"])
        assert "solution" not in json.dumps(out["exercise"])

    def test_hints_withheld_by_default(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, _ = call(agent.cmd_task, session=start["session"])
        assert out["exercise"]["hints"] == []
        assert out["exercise"]["hints_available"] == 2

    def test_hints_flag_reveals_and_is_counted(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, _ = call(agent.cmd_task, session=start["session"], hints=True)
        assert out["exercise"]["hints"]
        assert sess.load(start["session"])["exercises"][0]["hints_used"] == 1

    def test_defaults_to_the_latest_active_session(self, fake_cluster, corpus):
        call(agent.cmd_start)
        out, _ = call(agent.cmd_task)
        assert out["exercise"]["id"] == "ex-a"

    def test_no_session_is_an_error(self, fake_cluster, corpus, capsys):
        code = agent.dispatch(argparse.Namespace(func=agent.cmd_task, session=None, hints=False))
        assert code == agent.EXIT_ERROR
        assert "no active session" in json.loads(capsys.readouterr().out)["error"]

    def test_finished_session_reports_the_score(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        call(agent.cmd_submit, session=start["session"])
        call(agent.cmd_submit, session=start["session"])
        out, _ = call(agent.cmd_task, session=start["session"])
        assert out["exercise"] is None and out["status"] == "completed"


class TestExec:
    def test_runs_a_command_and_returns_output(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, code = call(agent.cmd_exec, session=start["session"], command=["echo", "hello"])
        assert code == agent.EXIT_OK
        assert out["stdout"] == "hello" and out["rc"] == 0

    def test_nonzero_exit_is_reported(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, code = call(agent.cmd_exec, session=start["session"], command=["exit", "7"])
        assert code == agent.EXIT_FAIL and out["rc"] == 7

    def test_leading_separator_is_stripped(self, fake_cluster, corpus):
        # argparse.REMAINDER hands back the "--" itself; shelling it out would fail
        start, _ = call(agent.cmd_start)
        out, code = call(agent.cmd_exec, session=start["session"],
                         command=["--", "echo", "hello"])
        assert code == agent.EXIT_OK
        assert out["cmd"] == "echo hello"
        assert out["stdout"] == "hello"

    def test_empty_command_is_rejected(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, code = call(agent.cmd_exec, session=start["session"], command=[])
        assert code == agent.EXIT_ERROR

    def test_bare_separator_is_rejected(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        _, code = call(agent.cmd_exec, session=start["session"], command=["--"])
        assert code == agent.EXIT_ERROR

    def test_exec_is_traced(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        call(agent.cmd_exec, session=start["session"], command=["echo", "hi"])
        trace = sess.load(start["session"])["trace"]
        assert any(t["event"] == "exec" for t in trace)

    def test_namespace_is_created_for_the_exercise(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        call(agent.cmd_exec, session=start["session"], command=["true"])
        assert sess.namespace_for(start["session"], "ex-a") in fake_cluster["namespaces"]


class TestSubmit:
    def test_passing_submit_advances(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, code = call(agent.cmd_submit, session=start["session"])
        assert code == agent.EXIT_OK and out["passed"]
        assert out["score"]["passed"] == 1
        out2, _ = call(agent.cmd_task, session=start["session"])
        assert out2["exercise"]["id"] == "ex-b"

    def test_failing_submit_reports_the_reason(self, fake_cluster, corpus, monkeypatch, make_exercise):
        failing = make_exercise(id="ex-a", verify=({"cmd": "false", "timeout": 0},), cleanup=())
        monkeypatch.setattr(agent, "by_id", lambda: {"ex-a": failing})
        start, _ = call(agent.cmd_start, ids="ex-a")
        out, code = call(agent.cmd_submit, session=start["session"])
        assert code == agent.EXIT_FAIL and not out["passed"]
        assert out["failed"] and "rc=1" in out["failed"][0]["reason"]

    def test_retry_on_fail_keeps_the_exercise_open(self, fake_cluster, corpus, monkeypatch, make_exercise):
        failing = make_exercise(id="ex-a", verify=({"cmd": "false", "timeout": 0},), cleanup=())
        monkeypatch.setattr(agent, "by_id", lambda: {"ex-a": failing})
        start, _ = call(agent.cmd_start, ids="ex-a")
        call(agent.cmd_submit, session=start["session"], retry_on_fail=True)
        s = sess.load(start["session"])
        assert s["exercises"][0]["result"] is None
        assert s["exercises"][0]["attempts"] == 1

    def test_commands_can_be_supplied_inline(self, fake_cluster, corpus, tmp_path):
        start, _ = call(agent.cmd_start)
        marker = tmp_path / "ran"
        out, _ = call(agent.cmd_submit, session=start["session"], cmd=[f"touch {marker}"])
        assert marker.exists()
        assert out["commands"][0]["rc"] == 0

    def test_last_submit_completes_the_session(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        call(agent.cmd_submit, session=start["session"])
        out, _ = call(agent.cmd_submit, session=start["session"])
        assert out["status"] == "completed"

    def test_namespace_is_torn_down_after_passing(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        call(agent.cmd_submit, session=start["session"])
        assert sess.namespace_for(start["session"], "ex-a") in fake_cluster["deleted"]


class TestSkipHintSolution:
    def test_skip_marks_failed_and_advances(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, _ = call(agent.cmd_skip, session=start["session"])
        assert out["skipped"] == "ex-a"
        assert sess.load(start["session"])["exercises"][0]["result"] == "failed"

    def test_hints_come_one_at_a_time(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        first, _ = call(agent.cmd_hint, session=start["session"])
        second, _ = call(agent.cmd_hint, session=start["session"])
        assert first["hint"] == "first hint"
        assert second["hint"] == "second hint"

    def test_running_out_of_hints_is_graceful(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        call(agent.cmd_hint, session=start["session"])
        call(agent.cmd_hint, session=start["session"])
        out, _ = call(agent.cmd_hint, session=start["session"])
        assert out["hint"] is None and not out["ok"]

    def test_solution_marks_the_exercise_assisted(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, _ = call(agent.cmd_solution, session=start["session"])
        assert out["solution"] == ["true"]
        assert sess.load(start["session"])["exercises"][0]["solution_shown"] is True

    def test_solution_apply_executes_it(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, _ = call(agent.cmd_solution, session=start["session"], apply=True)
        assert out["applied"][0]["rc"] == 0


class TestStatusAndReport:
    def test_status_lists_every_exercise(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, _ = call(agent.cmd_status, session=start["session"])
        assert [e["id"] for e in out["exercises"]] == ["ex-a", "ex-b"]
        assert out["current"] == "ex-a"

    def test_report_exits_zero_when_all_pass(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        call(agent.cmd_submit, session=start["session"])
        call(agent.cmd_submit, session=start["session"])
        out, code = call(agent.cmd_report, session=start["session"])
        assert code == agent.EXIT_OK and out["score"]["passed"] == 2

    def test_report_exits_nonzero_on_failure(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        call(agent.cmd_skip, session=start["session"])
        out, code = call(agent.cmd_report, session=start["session"])
        assert code == agent.EXIT_FAIL
        assert out["failed_exercises"][0]["id"] == "ex-a"

    def test_report_can_include_the_trace(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, _ = call(agent.cmd_report, session=start["session"], trace=True)
        assert out["trace"] and out["trace"][0]["event"] == "start"

    def test_end_kills_the_session(self, fake_cluster, corpus):
        start, _ = call(agent.cmd_start)
        out, _ = call(agent.cmd_end, session=start["session"])
        assert out["status"] == "killed"
        assert sess.load(start["session"])["status"] == "killed"


class TestDispatch:
    def test_missing_session_becomes_an_error_payload(self, fake_cluster, corpus, capsys):
        code = agent.dispatch(argparse.Namespace(func=agent.cmd_task, session="nope", hints=False))
        assert code == agent.EXIT_ERROR
        assert not json.loads(capsys.readouterr().out)["ok"]


class TestSetupRunsOnce:
    def test_exec_and_submit_do_not_rerun_setup(self, fake_cluster, monkeypatch, make_exercise):
        # a setup that resets state (delete ns, recreate a deployment) must not
        # run again between the candidate's commands
        ex = make_exercise(id="ex-s", setup=("printf x >> setup.log",), verify=("true",),
                           solution=("true",), cleanup=("echo done",))
        monkeypatch.setattr(agent, "load_exercises", lambda domain=None, ids=None: [ex])
        monkeypatch.setattr(agent, "by_id", lambda: {ex.id: ex})
        monkeypatch.setattr(agent, "select", lambda exs, count, seed=None: exs[:count])
        start, rc = call(agent.cmd_start, count=1)
        assert rc == 0
        sid = start["session"]
        call(agent.cmd_exec, session=sid, command=["true"])
        call(agent.cmd_exec, session=sid, command=["true"])
        call(agent.cmd_submit, session=sid)
        assert (sess.workdir_for(sid, ex.id) / "setup.log").read_text() == "x"

