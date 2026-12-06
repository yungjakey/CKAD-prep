"""The exam-style terminal: a real bash driven through a pipe, and the flows around it."""
import argparse
import contextlib
import subprocess
import time

import pytest

from ckad import cli, cluster, terminal
from ckad import mock as mock_mod
from ckad import session as sess
from ckad.terminal import Move


def drive(tmp_path, commands: str, mode="practice", deadline=None, **options) -> Move:
    """Run the real shell with `commands` on stdin."""
    p = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    p.stdin.write(commands)
    p.stdin.close()
    try:
        return terminal.spawn(
            tmp_path, tmp_path / "state", mode=mode, label="t", task="do the thing",
            kubeconfig=tmp_path / "kubeconfig", tasks="  1  pending  a\n", deadline=deadline,
            stdin=p.stdout, **options)
    finally:
        p.wait()


class TestShell:
    @pytest.mark.parametrize("cmd,want", [
        ("submit\n", Move("submit")),
        ("check\n", Move("check")),
        ("goto 3\n", Move("goto", "3")),
        ("exit\n", Move("")),
    ])
    def test_commands_leave_with_a_move(self, tmp_path, cmd, want):
        mode = "mock" if cmd.startswith("goto") else "practice"
        assert drive(tmp_path, cmd, mode=mode) == want

    def test_end_of_input_is_leaving_without_a_command(self, tmp_path):
        assert drive(tmp_path, "") == Move("")

    def test_k_is_kubectl_and_the_task_file_is_there(self, tmp_path):
        out = drive(tmp_path, 'alias k | grep -q kubectl && [ "$(task)" = "do the thing" ] && submit\n')
        assert out == Move("submit")

    def test_mode_limits_the_commands(self, tmp_path):
        # practice has no goto; the shell reports it unknown and input ends
        assert drive(tmp_path, "goto 2\n", mode="practice") == Move("")

    def test_kubeconfig_and_workdir_are_set(self, tmp_path):
        cmd = f'[ "$KUBECONFIG" = "{tmp_path}/kubeconfig" ] && [ "$PWD" = "{tmp_path}" ] && submit\n'
        assert drive(tmp_path, cmd) == Move("submit")

    def test_helm_state_is_scoped_to_the_task(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HELM_REPOSITORY_CONFIG", str(tmp_path / "unrelated.yaml"))
        cmd = '[ "$HELM_REPOSITORY_CONFIG" = "$PWD/.helm/repositories.yaml" ] && submit\n'
        assert drive(tmp_path, cmd) == Move("submit")

    def test_a_passed_deadline_ends_the_shell(self, tmp_path):
        t0 = time.monotonic()
        assert drive(tmp_path, "sleep 30\n", mode="mock", deadline=time.time() - 1) == Move("timeout")
        assert time.monotonic() - t0 < 10

    def test_mock_host_switch_keeps_the_pinned_kubeconfig(self, tmp_path):
        commands = (
            'ssh no-host.invalid\n'
            'ssh worker-1\n'
            '[ "$CKAD_LOCATION" = worker-1 ] || quit\n'
            f'[ "$KUBECONFIG" = "{tmp_path}/kubeconfig" ] || quit\n'
            'exit\n'
            '[ "$CKAD_LOCATION" = base ] || quit\n'
            'ssh worker-1\n'
            'submit\n'
        )
        assert drive(tmp_path, commands, mode="mock", host="worker-1") == Move("submit")

    def test_timer_alert_is_emitted_once_across_shells(self, tmp_path, capfd):
        alerts = [5]
        for _ in range(2):
            assert drive(tmp_path, "sleep 0.05\nsubmit\n", mode="mock", deadline=time.time() + 299,
                         alerts=alerts) == Move("submit")
        assert capfd.readouterr().err.count("5 minutes remaining") == 1

    def test_history_survives_between_shells(self, tmp_path):
        drive(tmp_path, "echo first-command\nsubmit\n")
        assert "first-command" in (tmp_path / "state" / "history").read_text()


class TestTasksTable:
    def test_marks_the_current_task(self):
        out = terminal.tasks_table([(1, "answered", "a"), (2, "pending", "b")], current=2)
        assert out.splitlines()[1].startswith(">  2  pending")


class TestNextOpen:
    def test_skips_answered_and_wraps_to_flagged(self):
        assert cli.next_open(["flagged", "answered", "pending"], 0) == 2
        assert cli.next_open(["flagged", "answered", "answered"], 2) == 0

    def test_none_left(self):
        assert cli.next_open(["answered", "skipped"], 0) == -1


@pytest.fixture
def offline_cluster(monkeypatch):
    monkeypatch.setattr(cluster, "require_context", lambda ctx=None, **k: "kind-x")
    monkeypatch.setattr(cluster, "target_context", lambda ctx=None: "kind-x")
    monkeypatch.setattr(cluster, "write_kubeconfig", lambda *a, **k: None)
    monkeypatch.setattr(cluster, "ensure_namespace", lambda *a, **k: True)
    monkeypatch.setattr(cluster, "delete_namespaces", lambda *a, **k: None)
    monkeypatch.setattr(cluster, "sandbox_kubeconfig",
                        lambda ctx, ns=None: contextlib.nullcontext(None))


def scripted(monkeypatch, moves):
    seen = []

    def fake_spawn(workdir, state_dir, **kw):
        seen.append(kw["label"])
        return moves.pop(0)
    monkeypatch.setattr(terminal, "spawn", fake_spawn)
    return seen


class TestMockInTerminal:
    def test_flag_return_and_grade_at_the_end(self, ckad_home, monkeypatch, offline_cluster,
                                               make_exercise):
        exs = [make_exercise(id=f"t-{k}", verify=("true",), solution=("true",)) for k in range(3)]
        tasks = [mock_mod.Task(exercise=e, weight=100 / 3) for e in exs]
        sid = "mock-test"
        sess.create(sid, None, [e.id for e in exs], mode="mock")
        seen = scripted(monkeypatch, [Move("flag"), Move("submit"), Move("goto", "1"),
                                      Move("submit"), Move("submit")])
        monkeypatch.setattr("builtins.input", lambda *_: "y")
        args = argparse.Namespace(pin_namespace=False, no_review=True, host_workflow=False)
        from ckad.harness import Harness
        rc = cli.mock_in_terminal(args, tasks, Harness(sid, context="kind-x"), sid, "kind-x",
                                  600, ckad_home / "kc")
        # task 1 flagged, 2 answered, back to 1 via goto, then 3
        assert seen == ["task 1/3", "task 2/3", "task 3/3", "task 1/3", "task 3/3"]
        assert rc == 0
        assert all(t.passed for t in tasks)

    def test_unopened_tasks_score_nothing(self, ckad_home, monkeypatch, offline_cluster,
                                          make_exercise):
        exs = [make_exercise(id=f"u-{k}", verify=("true",), solution=("true",)) for k in range(2)]
        tasks = [mock_mod.Task(exercise=e, weight=50) for e in exs]
        sess.create("mock-u", None, [e.id for e in exs], mode="mock")
        scripted(monkeypatch, [Move("quit")])
        args = argparse.Namespace(pin_namespace=False, no_review=True, host_workflow=False)
        from ckad.harness import Harness
        cli.mock_in_terminal(args, tasks, Harness("mock-u", context="kind-x"), "mock-u",
                             "kind-x", 600, ckad_home / "kc")
        assert tasks[0].passed is True and tasks[1].passed is None


class TestPracticeInTerminal:
    def test_hint_check_then_submit(self, ckad_home, monkeypatch, make_exercise, capsys):
        ex = make_exercise(id="p-1", verify=("true",), solution=("true",), hints=("look closer",))
        sess.create("p", None, [ex.id])
        scripted(monkeypatch, [Move("hint"), Move("check"), Move(""), Move("submit")])
        cli.run_session([ex], "p", "dry-run", dry_run=True, use_terminal=True)
        out = capsys.readouterr().out
        assert "look closer" in out and "left the terminal without a command" in out
        assert sess.load("p")["exercises"][0]["result"] == "passed"


class TestBashMajor:
    def test_reports_a_version(self):
        assert terminal.bash_major() >= 3

    def test_missing_shell_is_zero(self, monkeypatch):
        monkeypatch.setenv("CKAD_SHELL", "/nonexistent/bash")
        assert terminal.bash_major() == 0

