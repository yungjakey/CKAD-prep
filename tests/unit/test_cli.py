"""CLI smoke tests: argument wiring and the dry-run interactive loop."""

import json
import subprocess
import sys

import pytest

from ckad import cli
from ckad import session as sess
from ckad.exercises import Action


def run_cli(*args, home, expect_code=None, kubeconfig=None) -> subprocess.CompletedProcess:
    import os
    env = dict(os.environ, CKAD_HOME=str(home), NO_COLOR="1")
    if kubeconfig is not None:
        # CKAD_KUBECONFIG beats the machine's own ~/.kube/ckad-prep.yaml
        env["KUBECONFIG"] = env["CKAD_KUBECONFIG"] = str(kubeconfig)
    p = subprocess.run([sys.executable, "-m", "ckad", *args],
                       capture_output=True, text=True, env=env)
    if expect_code is not None:
        assert p.returncode == expect_code, f"rc={p.returncode}\n{p.stdout}\n{p.stderr}"
    return p


class TestParser:
    def test_builds(self):
        assert cli.build_parser().prog == "ckad"

    @pytest.mark.parametrize("argv", [
        ["run", "-n", "3"], ["validate", "--live"], ["doctor"], ["list", "exercises"],
        ["agent", "start", "-n", "2"], ["agent", "submit"], ["kill", "sid"],
    ])
    def test_accepts_documented_invocations(self, argv):
        cli.build_parser().parse_args(argv)

    def test_rejects_unknown_list_target(self):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["list", "nonsense"])


class TestHelp:
    def test_help_exits_zero(self, ckad_home):
        p = run_cli("--help", home=ckad_home, expect_code=0)
        assert "CKAD practice" in p.stdout

    @pytest.mark.parametrize("cmd", ["run", "validate", "agent", "doctor", "list"])
    def test_subcommand_help(self, cmd, ckad_home):
        run_cli(cmd, "--help", home=ckad_home, expect_code=0)


class TestListExercises:
    def test_json_output_is_parseable(self, ckad_home):
        p = run_cli("list", "exercises", "--json", home=ckad_home, expect_code=0)
        data = json.loads(p.stdout)
        assert len(data) > 50
        assert "solution" not in data[0]

    def test_domain_filter(self, ckad_home):
        p = run_cli("list", "exercises", "-d", "config", "--json", home=ckad_home, expect_code=0)
        assert {e["domain"] for e in json.loads(p.stdout)} == {"configuration"}

    def test_unknown_domain_exits_two(self, ckad_home):
        run_cli("list", "exercises", "-d", "nonsense", home=ckad_home, expect_code=2)


class TestValidateOffline:
    def test_lint_only_needs_no_cluster(self, ckad_home):
        p = run_cli("validate", "--json", home=ckad_home, expect_code=0)
        assert "lint" in json.loads(p.stdout)

    def test_lint_findings_have_rules(self, ckad_home):
        p = run_cli("validate", "--json", home=ckad_home, expect_code=0)
        findings = json.loads(p.stdout)["lint"]
        assert all(f["rule"] for f in findings)


class TestDryRunSession:
    def test_scripted_run_completes(self, ckad_home):
        p = run_cli("run", "-n", "2", "--seed", "1", "--dry-run",
                    "--actions", "enter,enter", home=ckad_home, expect_code=0)
        assert "passed" in p.stdout

    def test_session_is_recorded(self, ckad_home, monkeypatch):
        monkeypatch.setenv("CKAD_HOME", str(ckad_home))
        run_cli("run", "-n", "2", "--seed", "1", "--dry-run",
                "--actions", "enter,enter", home=ckad_home, expect_code=0)
        sessions = sess.list_all()
        assert len(sessions) == 1
        assert sessions[0]["status"] == "completed"
        assert sessions[0]["mode"] == "interactive"

    def test_quit_stops_early(self, ckad_home, monkeypatch):
        monkeypatch.setenv("CKAD_HOME", str(ckad_home))
        run_cli("run", "-n", "3", "--seed", "1", "--dry-run",
                "--actions", "q", home=ckad_home, expect_code=0)
        assert sess.list_all()[0]["status"] == "active"

    def test_skip_marks_failed(self, ckad_home, monkeypatch):
        monkeypatch.setenv("CKAD_HOME", str(ckad_home))
        run_cli("run", "-n", "2", "--seed", "1", "--dry-run",
                "--actions", "n,n", home=ckad_home, expect_code=0)
        assert all(e["result"] == "failed" for e in sess.list_all()[0]["exercises"])

    def test_hint_then_verify(self, ckad_home, monkeypatch):
        monkeypatch.setenv("CKAD_HOME", str(ckad_home))
        run_cli("run", "-n", "1", "--seed", "1", "--dry-run",
                "--actions", "h,enter", home=ckad_home, expect_code=0)
        assert sess.list_all()[0]["exercises"][0]["result"] == "passed"

    def test_solution_is_marked_assisted(self, ckad_home, monkeypatch):
        monkeypatch.setenv("CKAD_HOME", str(ckad_home))
        run_cli("run", "-n", "1", "--seed", "1", "--dry-run",
                "--actions", "s,enter", home=ckad_home, expect_code=0)
        assert sess.list_all()[0]["exercises"][0]["solution_shown"] is True

    def test_exhausted_actions_quit_cleanly(self, ckad_home):
        run_cli("run", "-n", "5", "--seed", "1", "--dry-run",
                "--actions", "enter", home=ckad_home, expect_code=0)


class TestSessionCommands:
    def test_list_sessions_when_empty(self, ckad_home):
        p = run_cli("list", "sessions", home=ckad_home, expect_code=0)
        assert "No sessions" in p.stdout

    def test_results_json(self, ckad_home, monkeypatch):
        monkeypatch.setenv("CKAD_HOME", str(ckad_home))
        run_cli("run", "-n", "1", "--seed", "1", "--dry-run", "--actions", "enter",
                home=ckad_home, expect_code=0)
        sid = sess.list_all()[0]["id"]
        p = run_cli("results", sid, "--json", home=ckad_home, expect_code=0)
        assert json.loads(p.stdout)["score"]["total"] == 1

    def test_results_for_missing_session_exits_two(self, ckad_home):
        run_cli("results", "nope", home=ckad_home, expect_code=2)

    def test_delete_requires_confirmation_or_yes(self, ckad_home, monkeypatch):
        monkeypatch.setenv("CKAD_HOME", str(ckad_home))
        run_cli("run", "-n", "1", "--seed", "1", "--dry-run", "--actions", "enter",
                home=ckad_home, expect_code=0)
        sid = sess.list_all()[0]["id"]
        run_cli("delete", sid, "-y", home=ckad_home, expect_code=0)
        assert sess.list_all() == []


@pytest.fixture
def kubeconfig_with_prod(tmp_path):
    """A kubeconfig holding a local and a production-looking context.

    The guard's behaviour must be tested against a known kubeconfig, not
    whatever the machine happens to have -- a CI runner has none at all.
    """
    path = tmp_path / "kubeconfig"
    path.write_text(
        "apiVersion: v1\n"
        "kind: Config\n"
        "current-context: kind-ckad-prep\n"
        "clusters:\n"
        "- name: kind-ckad-prep\n"
        "  cluster: {server: https://127.0.0.1:6443}\n"
        "- name: prod-cluster\n"
        "  cluster: {server: https://prod.example.invalid}\n"
        "contexts:\n"
        "- name: kind-ckad-prep\n"
        "  context: {cluster: kind-ckad-prep, user: kind}\n"
        "- name: prod-cluster\n"
        "  context: {cluster: prod-cluster, user: sso}\n"
        "users:\n"
        "- name: kind\n"
        "  user: {}\n"
        "- name: sso\n"
        "  user: {}\n"
    )
    return path


class TestGuardsInTheCli:
    def test_run_refuses_a_remote_context(self, ckad_home, kubeconfig_with_prod):
        p = run_cli("--context", "prod-cluster", "run", "-n", "1",
                    home=ckad_home, kubeconfig=kubeconfig_with_prod)
        assert p.returncode == 2
        assert "non-local" in p.stdout

    def test_run_refuses_an_unknown_context(self, ckad_home, kubeconfig_with_prod):
        p = run_cli("--context", "kind-nope", "run", "-n", "1",
                    home=ckad_home, kubeconfig=kubeconfig_with_prod)
        assert p.returncode == 2
        assert "not found" in p.stdout

    def test_empty_kubeconfig_is_refused(self, ckad_home, tmp_path):
        empty = tmp_path / "empty"
        empty.write_text("apiVersion: v1\nkind: Config\n")
        p = run_cli("run", "-n", "1", home=ckad_home, kubeconfig=empty)
        assert p.returncode == 2
        assert "no kubectl contexts" in p.stdout

    def test_agent_start_emits_json_on_failure(self, ckad_home):
        p = run_cli("--context", "definitely-not-a-context", "agent", "start", home=ckad_home)
        assert p.returncode == 2
        assert json.loads(p.stdout)["ok"] is False


class TestMockCommand:
    def test_parser_accepts_mock_flags(self):
        cli.build_parser().parse_args(
            ["mock", "-n", "5", "--duration", "30", "--seed", "1", "--json", "--no-review"])

    @pytest.mark.parametrize("pin", [False, True])
    def test_json_mode_emits_only_json(self, ckad_home, monkeypatch, make_exercise, pin):
        # the human rendering must not pollute the machine output
        import json as _json

        from ckad import cluster
        from ckad import mock as mock_mod

        written = []
        monkeypatch.setattr(cluster, "require_context", lambda ctx=None, **k: "kind-x")
        monkeypatch.setattr(cluster, "target_context", lambda ctx=None: "kind-x")
        monkeypatch.setattr(cluster, "write_kubeconfig", lambda ctx, path, ns=None: written.append(ns))
        monkeypatch.setattr(cluster, "ensure_namespace", lambda *a, **k: True)
        monkeypatch.setattr(cluster, "delete_namespaces", lambda *a, **k: None)
        monkeypatch.setattr(cluster, "sandbox_kubeconfig",
                            lambda ctx, ns=None: __import__("contextlib").nullcontext(None))
        tasks = [mock_mod.Task(make_exercise(id=f"m-{k}", verify=("false",), cleanup=()), weight=50)
                 for k in range(2)]
        monkeypatch.setattr(mock_mod, "compose", lambda **kw: tasks)

        import argparse
        import contextlib
        import io
        args = argparse.Namespace(context=None, count=2, duration=5, seed=1, json=True,
                                  no_review=True, actions="n,n", check_timeout=5.0,
                                  pin_namespace=pin, host_workflow=False)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.cmd_mock(args)
        payload = _json.loads(buf.getvalue())
        assert payload["tasks"] == 2
        assert payload["score"] == 0
        # as in the exam, the candidate's kubeconfig names no namespace unless asked to
        assert len(written) == 2
        assert all(ns for ns in written) if pin else written == [None, None]


class TestReadAction:
    def test_unknown_action_reprompts_instead_of_submitting(self, capsys):
        assert cli.read_action(iter(["typo", "q"])) is Action.QUIT
        out = capsys.readouterr().out
        assert "unknown action typo: enter=verify h=hint s=solution n=skip q=quit" in out

    def test_unknown_then_valid_action_is_taken(self, capsys):
        assert cli.read_action(iter(["typo", "enter"])) is Action.ENTER
        assert "unknown action typo" in capsys.readouterr().out


class TestHintMessages:
    def test_exercise_without_hints_says_so(self, capsys, make_exercise):
        ex = make_exercise(id="no-hints", hints=())
        sess.create("agent-hints", None, [ex.id])
        cli.run_session([ex], "agent-hints", "dry-run", dry_run=True,
                        actions=iter(["h", "n"]))
        out = capsys.readouterr().out
        assert "no hints for this exercise" in out
        assert "no further hints" not in out

    def test_exhausted_hints_says_no_further_hints(self, capsys, make_exercise):
        ex = make_exercise(id="one-hint", hints=("only hint",))
        sess.create("agent-hints", None, [ex.id])
        cli.run_session([ex], "agent-hints", "dry-run", dry_run=True,
                        actions=iter(["h", "h", "n"]))
        out = capsys.readouterr().out
        assert "no further hints" in out
        assert "no hints for this exercise" not in out


class TestResultsSessionFallback:
    def test_uses_current_session_pointer(self, ckad_home, capsys):
        import argparse
        sess.create("current", None, ["a"])
        sess.create("newer", None, ["a"])
        newer = sess.load("newer")
        newer["created"] = "2099-01-01T00:00:00"
        sess.save(newer)
        sess.set_current("current")
        cli.cmd_results(argparse.Namespace(session_id=None, json=True))
        assert json.loads(capsys.readouterr().out)["session"]["id"] == "current"

    def test_falls_back_to_most_recent_session(self, ckad_home, capsys):
        import argparse
        sess.create("old", None, ["a"])
        old = sess.load("old")
        old["created"] = "2025-01-01T00:00:00"
        sess.save(old)
        sess.create("new", None, ["a"])
        new = sess.load("new")
        new["created"] = "2025-06-01T00:00:00"
        sess.save(new)
        cli.cmd_results(argparse.Namespace(session_id=None, json=True))
        assert json.loads(capsys.readouterr().out)["session"]["id"] == "new"

    def test_no_sessions_prints_notice(self, ckad_home, capsys):
        import argparse
        assert cli.cmd_results(argparse.Namespace(session_id=None, json=False)) == 0
        assert "No sessions" in capsys.readouterr().out
