"""Solvers, command sanitizing, and blast-radius guards."""

import pytest

from ckad import cluster
from ckad import session as sess
from ckad.harness import (
    Attempt,
    CommandResult,
    ExerciseRun,
    Harness,
    NoopSolver,
    ScriptSolver,
    SolutionSolver,
    guards_protected_namespace,
    is_runnable,
    needs_human,
    sanitize,
)


@pytest.fixture
def run(make_exercise):
    return ExerciseRun(
        exercise=make_exercise(), session_id="s1", namespace="ckad-s1-ex-00",
        context="kind-ckad-prep", kubeconfig=None,
    )


class TestSanitize:
    @pytest.mark.parametrize("cmd,expected", [
        ("kubectl run x --image=nginx -it --rm -- sh", "kubectl run x --image=nginx -i --rm -- sh"),
        ("kubectl run x -ti --rm", "kubectl run x -i --rm"),
        ("kubectl exec pod --tty -- sh", "kubectl exec pod -- sh"),
    ])
    def test_tty_flags_removed(self, cmd, expected):
        assert " ".join(sanitize(cmd).split()) == expected

    def test_does_not_mangle_similar_flags(self):
        assert sanitize("kubectl get po --output=wide") == "kubectl get po --output=wide"

    def test_does_not_touch_it_inside_words(self):
        assert sanitize("kubectl get po -l app=monitoring") == "kubectl get po -l app=monitoring"


class TestIsRunnable:
    @pytest.mark.parametrize("cmd", ["vim pod.yaml", "vi x", "nano f", "watch kubectl get po", "ssh node01"])
    def test_interactive_commands_rejected(self, cmd):
        assert not is_runnable(cmd)

    @pytest.mark.parametrize("cmd", ["kubectl get po", "helm install x y"])
    def test_normal_commands_accepted(self, cmd):
        assert is_runnable(cmd)

    def test_blank_and_comments_rejected(self):
        assert not is_runnable("")
        assert not is_runnable("# just a note")


class TestProtectedNamespaceGuard:
    @pytest.mark.parametrize("ns", ["default", "kube-system", "kube-public", "kube-node-lease"])
    def test_detects_protected_targets(self, ns):
        assert guards_protected_namespace(f"kubectl delete ns {ns}") == ns

    def test_detects_long_flag_form(self):
        assert guards_protected_namespace("kubectl delete namespace kube-system --force") == "kube-system"

    def test_detects_comma_separated_list(self):
        assert guards_protected_namespace("kubectl delete ns mine,kube-system") == "kube-system"

    def test_detects_all_namespaces(self):
        assert guards_protected_namespace("kubectl delete po --all-namespaces") == "--all-namespaces"

    def test_allows_exercise_namespaces(self):
        assert guards_protected_namespace("kubectl delete ns mynamespace") is None

    def test_ignores_non_delete_commands(self):
        assert guards_protected_namespace("kubectl get ns kube-system") is None


class TestNoopSolver:
    def test_runs_nothing(self, run):
        assert NoopSolver().solve(run) == []


class TestSolutionSolver:
    def test_runs_each_solution_line(self, run, make_exercise, monkeypatch):
        ex = make_exercise(solution=("kubectl create ns a", "kubectl run web --image=nginx"))
        run.exercise = ex
        calls = []
        monkeypatch.setattr(run, "shell", lambda c, t=60: (calls.append(c), ("", "", 0))[1])
        results = SolutionSolver().solve(run)
        assert len(results) == 2
        # each line is run on its own, after the `k` alias definition
        assert [c.splitlines()[-1] for c in calls] == list(ex.solution)
        assert all(c.startswith("k()") for c in calls)

    def test_continues_past_a_failing_line(self, run, make_exercise, monkeypatch):
        # solution blocks often list alternatives; one failing must not stop the rest
        run.exercise = make_exercise(solution=("bad", "good"))
        monkeypatch.setattr(run, "shell",
                            lambda c, t=60: (("", "boom", 1) if c.endswith("bad") else ("ok", "", 0)))
        results = SolutionSolver().solve(run)
        assert [r.rc for r in results] == [1, 0]

    def test_skips_interactive_lines(self, run, make_exercise, monkeypatch):
        run.exercise = make_exercise(solution=("vim pod.yaml", "kubectl apply -f pod.yaml"))
        monkeypatch.setattr(run, "shell", lambda c, t=60: ("", "", 0))
        results = SolutionSolver().solve(run)
        assert results[0].skipped == "interactive"
        assert results[1].skipped is None


class TestScriptSolver:
    def test_runs_supplied_commands(self, run, monkeypatch):
        calls = []
        monkeypatch.setattr(run, "shell", lambda c, t=60: (calls.append(c), ("", "", 0))[1])
        ScriptSolver(["kubectl get po", "kubectl get svc"]).solve(run)
        assert calls == ["kubectl get po", "kubectl get svc"]

    def test_blocks_protected_namespace_deletion(self, run, monkeypatch):
        calls = []
        monkeypatch.setattr(run, "shell", lambda c, t=60: (calls.append(c), ("", "", 0))[1])
        results = ScriptSolver(["kubectl delete ns kube-system"]).solve(run)
        assert calls == []
        assert "blocked" in results[0].skipped
        assert results[0].rc == 1

    def test_named_solver_appears_in_results(self, run, monkeypatch):
        monkeypatch.setattr(run, "shell", lambda c, t=60: ("", "", 0))
        assert ScriptSolver([], name="agent").name == "agent"


class TestExerciseRunShell:
    def test_executes_real_commands(self, run):
        stdout, _, rc = run.shell("echo hello")
        assert (stdout, rc) == ("hello", 0)

    def test_unsandboxed_run_never_inherits_user_kubeconfig(self, run, monkeypatch):
        import os
        monkeypatch.delenv("KUBECONFIG", raising=False)
        stdout, _, rc = run.shell('printf "%s" "$KUBECONFIG"')
        assert (stdout, rc) == (os.devnull, 0)

    def test_reports_failures(self, run):
        _, _, rc = run.shell("exit 3")
        assert rc == 3

    def test_times_out(self, run):
        _, stderr, rc = run.shell("sleep 5", timeout=0.2)
        assert rc == 124 and "timeout" in stderr

    def test_dry_run_executes_nothing(self, run, tmp_path):
        run.dry_run = True
        marker = tmp_path / "touched"
        run.shell(f"touch {marker}")
        assert not marker.exists()

    def test_stdin_is_closed(self, run):
        # a solution line that reads stdin must not hang the harness
        stdout, _, rc = run.shell("cat")
        assert rc == 0 and stdout == ""

    def test_serializes_without_secrets(self, run):
        d = run.to_dict()
        assert d["namespace"] == "ckad-s1-ex-00"
        assert "solution" not in d


class TestHarness:
    def test_prepare_returns_namespace(self, make_exercise, monkeypatch):
        created = {}
        monkeypatch.setattr(cluster, "ensure_namespace",
                            lambda ctx, ns, labels=None: created.update(ns=ns, labels=labels) or True)
        h = Harness("s1", context="kind-ckad-prep")
        ns = h.prepare(make_exercise())
        assert ns == sess.namespace_for("s1", "ex-00")
        assert created["labels"]["ckad-session"] == "s1"

    def test_dry_run_prepare_creates_nothing(self, make_exercise, monkeypatch):
        monkeypatch.setattr(cluster, "ensure_namespace",
                            lambda *a, **k: pytest.fail("must not create namespaces in dry run"))
        Harness("s1", dry_run=True).prepare(make_exercise())

    def test_verify_with_no_checks_fails(self, make_exercise, run):
        run.exercise = make_exercise(verify=())
        passed, results = Harness("s1", dry_run=True).verify(run)
        assert passed is False and results == []

    def test_verify_runs_the_checks(self, make_exercise, run):
        run.exercise = make_exercise(verify=("true",))
        passed, results = Harness("s1").verify(run)
        assert passed and results[0].status == "pass"

    def test_verify_detects_failure(self, make_exercise, run):
        run.exercise = make_exercise(verify=({"cmd": "false", "timeout": 0},))
        passed, results = Harness("s1").verify(run)
        assert not passed and results[0].status == "fail"

    def test_teardown_skips_protected_cleanup(self, make_exercise, run, monkeypatch):
        run.exercise = make_exercise(cleanup=("kubectl delete ns kube-system",))
        calls = []
        monkeypatch.setattr(run, "shell", lambda c, t=45: (calls.append(c), ("", "", 0))[1])
        monkeypatch.setattr(cluster, "delete_namespaces", lambda ctx, names, wait=False: None)
        Harness("s1").teardown(run)
        assert calls == []

    def test_teardown_deletes_the_session_namespace(self, run, monkeypatch):
        deleted = []
        monkeypatch.setattr(run, "shell", lambda c, t=45: ("", "", 0))
        monkeypatch.setattr(cluster, "delete_namespaces",
                            lambda ctx, names, wait=False: deleted.extend(names))
        Harness("s1").teardown(run)
        assert deleted == ["ckad-s1-ex-00"]

    def test_keep_namespaces_skips_teardown(self, run, monkeypatch):
        monkeypatch.setattr(cluster, "delete_namespaces",
                            lambda *a, **k: pytest.fail("must not delete when --keep"))
        Harness("s1", keep_namespaces=True).teardown(run)

    def test_run_exercise_dry_run_end_to_end(self, make_exercise):
        attempt = Harness("s1", dry_run=True).run_exercise(make_exercise(), SolutionSolver())
        assert attempt.passed is True           # dry-run checks are not executed
        assert attempt.solver == "solution"
        assert attempt.to_dict()["exercise"] == "ex-00"

    def test_run_exercise_records_cluster_errors(self, make_exercise, monkeypatch):
        monkeypatch.setattr(cluster, "ensure_namespace", lambda *a, **k: True)

        def boom(ctx, ns=None):
            raise cluster.ClusterError("no cluster")

        monkeypatch.setattr(cluster, "sandbox_kubeconfig", boom)
        attempt = Harness("s1").run_exercise(make_exercise(), NoopSolver())
        assert attempt.passed is False
        assert "no cluster" in attempt.error


class TestAttemptSerialization:
    def test_to_dict_shape(self):
        a = Attempt("ex-00", "core_concepts", "noop", False,
                    commands=[CommandResult("kubectl get po", 1, "", "boom")])
        d = a.to_dict()
        assert d["solver"] == "noop"
        assert d["commands"][0]["stderr"] == "boom"

    def test_long_output_is_truncated(self):
        d = CommandResult("x", 0, "y" * 5000).to_dict()
        assert len(d["stdout"]) <= 400


class TestNeedsHuman:
    """Solutions written for a person cannot be replayed -- that is not the same as broken."""

    def test_plain_kubectl_solution_is_replayable(self, make_exercise):
        ex = make_exercise(solution=("kubectl create deploy web --image=nginx",))
        assert needs_human(ex) is None

    def test_tty_command(self, make_exercise):
        assert "tty" in needs_human(make_exercise(solution=("vim pod.yaml",)))

    def test_container_shell(self, make_exercise):
        ex = make_exercise(solution=("kubectl exec -it web -- /bin/sh",))
        assert "shell inside a container" in needs_human(ex)

    def test_manifest_written_but_never_applied(self, make_exercise):
        ex = make_exercise(solution=("kubectl run web --image=nginx -o yaml --dry-run=client > pod.yaml",))
        assert "edit by hand" in needs_human(ex)

    def test_manifest_written_and_applied_is_fine(self, make_exercise):
        ex = make_exercise(solution=(
            "kubectl run web --image=nginx -o yaml --dry-run=client > pod.yaml",
            "kubectl create -f pod.yaml",
        ))
        assert needs_human(ex) is None

    def test_prose_captured_as_a_solution_line(self, make_exercise):
        ex = make_exercise(solution=("you could also just use kubectl scale",))
        assert "prose or captured output" in needs_human(ex)

    def test_command_output_captured_as_a_solution_line(self, make_exercise):
        ex = make_exercise(solution=("Error from server (Forbidden): pods is forbidden",))
        assert "prose or captured output" in needs_human(ex)

    def test_variable_set_in_an_earlier_line_is_replayable(self, make_exercise):
        # the solver runs such a block in one shell, so this is not a blocker
        ex = make_exercise(solution=('export ns="-n web"', "kubectl get po $ns"))
        assert needs_human(ex) is None

    def test_comments_and_blanks_are_ignored(self, make_exercise):
        ex = make_exercise(solution=("# create it", "", "kubectl create deploy web --image=nginx"))
        assert needs_human(ex) is None


class TestWorkdir:
    def test_commands_run_in_the_exercise_workdir(self, make_exercise, tmp_path):
        # exercises write manifests; they must not land in the user's cwd
        h = Harness("s1", context="kind-x")
        run = h.make_run(make_exercise())
        run.shell("echo hi > written.txt")
        assert (run.workdir / "written.txt").exists()

    def test_workdir_is_per_exercise(self, make_exercise):
        h = Harness("s1", context="kind-x")
        assert h.make_run(make_exercise(id="a")).workdir != h.make_run(make_exercise(id="b")).workdir

    def test_workdir_is_reported(self, make_exercise):
        run = Harness("s1", context="kind-x").make_run(make_exercise())
        assert run.to_dict()["workdir"].endswith("ex-00")


class TestSetup:
    def test_setup_creates_prerequisite_files(self, make_exercise):
        ex = make_exercise(setup=("printf 'a=b' > config.txt",))
        h = Harness("s1", context="kind-x")
        run = h.make_run(ex)
        results = h.setup(run)
        assert results[0].rc == 0
        assert (run.workdir / "config.txt").read_text() == "a=b"

    def test_setup_runs_before_the_solver(self, make_exercise):
        ex = make_exercise(
            setup=("printf 'a=b' > config.txt",),
            solution=("cat config.txt > seen.txt",),
            verify=("true",),
        )
        h = Harness("s1", context="kind-x", dry_run=False)
        run = h.make_run(ex)
        h.setup(run)
        SolutionSolver().solve(run)
        assert (run.workdir / "seen.txt").read_text() == "a=b"

    def test_setup_cannot_touch_protected_namespaces(self, make_exercise):
        ex = make_exercise(setup=("kubectl delete ns kube-system",))
        h = Harness("s1", context="kind-x")
        run = h.make_run(ex)
        calls = []
        run.shell = lambda c, t=60: (calls.append(c), ("", "", 0))[1]
        assert h.setup(run) == []
        assert calls == []

    def test_no_setup_is_a_noop(self, make_exercise):
        h = Harness("s1", context="kind-x")
        assert h.setup(h.make_run(make_exercise())) == []


class TestMappingChecks:
    def test_verify_accepts_mapping_specs(self, make_exercise, run):
        # the corpus stores these frozen; Harness must thaw them, not parse raw tuples
        run.exercise = make_exercise(verify=({"cmd": "echo Running", "equals": "Running"},))
        passed, results = Harness("s1").verify(run)
        assert passed and results[0].status == "pass"

    def test_verify_mixes_string_and_mapping_specs(self, make_exercise, run):
        run.exercise = make_exercise(verify=("true", {"cmd": "echo 2", "equals": "2"}))
        passed, results = Harness("s1").verify(run)
        assert passed and len(results) == 2

    def test_mapping_expectation_can_fail(self, make_exercise, run):
        run.exercise = make_exercise(verify=({"cmd": "echo Pending", "equals": "Running", "timeout": 0},))
        passed, _ = Harness("s1").verify(run)
        assert not passed


class TestCheckTimeoutCap:
    """A sweep must not wait out practice-sized timeouts on every failing check."""

    def test_cap_lowers_a_generous_timeout(self, make_exercise, run):
        run.exercise = make_exercise(verify=({"cmd": "false", "equals": "x", "timeout": 120},))
        h = Harness("s1", max_check_timeout=0)
        import time
        t0 = time.monotonic()
        passed, results = h.verify(run)
        assert not passed
        assert time.monotonic() - t0 < 5, "the cap was not applied"
        assert results[0].attempts == 1

    def test_cap_does_not_raise_a_shorter_timeout(self, make_exercise, run):
        run.exercise = make_exercise(verify=({"cmd": "true", "timeout": 2},))
        h = Harness("s1", max_check_timeout=120)
        assert h.verify(run)[0] is True

    def test_no_cap_by_default(self, make_exercise):
        assert Harness("s1").max_check_timeout is None


class TestUnscoreable:
    def test_verify_returns_no_checks(self, make_exercise, run):
        run.exercise = make_exercise(scoreable=False, verify=({"cmd": "false", "timeout": 0},))
        passed, results = Harness("s1").verify(run)
        assert passed is True and results == []

    def test_scoreable_by_default(self, make_exercise):
        assert make_exercise().scoreable is True


class TestSolutionShellState:
    """Solutions are written as a session: a variable set on one line is used later."""

    @pytest.fixture(autouse=True)
    def _workdir(self, run, tmp_path):
        run.workdir = tmp_path

    def test_variable_survives_across_lines(self, make_exercise, run):
        run.exercise = make_exercise(solution=(
            'export ns="-n web"',
            'echo "got $ns" > seen.txt',
        ))
        results = SolutionSolver().solve(run)
        assert len(results) == 1, "the block must share one shell"
        assert (run.workdir / "seen.txt").read_text().strip() == "got -n web"

    def test_plain_solutions_still_report_per_line(self, make_exercise, run):
        run.exercise = make_exercise(solution=("true", "false"))
        results = SolutionSolver().solve(run)
        assert [r.rc for r in results] == [0, 1]

    def test_k_alias_resolves(self, make_exercise, run, monkeypatch):
        # the corpus is written the way the exam is sat, with k aliased to kubectl
        run.exercise = make_exercise(solution=("k version --client -o json > out.json",))
        SolutionSolver().solve(run)
        assert (run.workdir / "out.json").exists()

    def test_k_alias_resolves_inside_a_block(self, make_exercise, run):
        run.exercise = make_exercise(solution=(
            "export flags=--client",
            "k version $flags -o json > out.json",
        ))
        SolutionSolver().solve(run)
        assert (run.workdir / "out.json").exists()

    def test_interactive_lines_still_skipped(self, make_exercise, run):
        run.exercise = make_exercise(solution=("vim x.yaml", "true"))
        results = SolutionSolver().solve(run)
        assert results[0].skipped == "interactive"


class TestShellSessionDetection:
    def test_bare_shell_is_interactive(self, make_exercise):
        ex = make_exercise(solution=("kubectl exec -it web -- /bin/sh",))
        assert "shell inside a container" in needs_human(ex)

    def test_shell_with_a_command_is_replayable(self, make_exercise):
        # `-- /bin/sh -c "cmd"` runs and exits; nothing interactive about it
        ex = make_exercise(solution=('kubectl exec web -- /bin/sh -c "cat /etc/passwd > /tmp/x"',))
        assert needs_human(ex) is None

    def test_exec_with_a_plain_command_is_replayable(self, make_exercise):
        assert needs_human(make_exercise(solution=("kubectl exec web -- ls /etc",))) is None


class TestManifestDeliverable:
    def test_manifest_written_and_checked_is_the_deliverable(self, make_exercise):
        # "create the YAML ... no need to create the pod"
        ex = make_exercise(
            solution=("kubectl run nginx --dry-run=client -o yaml > pod.yaml",),
            verify=("grep runAsUser pod.yaml",),
        )
        assert needs_human(ex) is None

    def test_manifest_written_and_ignored_still_needs_a_human(self, make_exercise):
        ex = make_exercise(
            solution=("kubectl run nginx --dry-run=client -o yaml > pod.yaml",),
            verify=("kubectl get po nginx -o name",),
        )
        assert "edit by hand" in needs_human(ex)


class TestKustomizeManifests:
    def test_apply_k_consumes_the_manifest(self, make_exercise):
        ex = make_exercise(solution=("cat > deployment.yaml <<EOF\nx\nEOF", "kubectl apply -k ."))
        assert needs_human(ex) is None

    def test_kubectl_kustomize_consumes_the_manifest(self, make_exercise):
        ex = make_exercise(solution=("cat > deployment.yaml <<EOF\nx\nEOF", "kubectl kustomize ."))
        assert needs_human(ex) is None

    def test_a_skeleton_left_unused_still_needs_a_human(self, make_exercise):
        ex = make_exercise(solution=("kubectl run web --dry-run=client -o yaml > pod.yaml",))
        assert "edit by hand" in needs_human(ex)
